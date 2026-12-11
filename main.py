"""Safe CCTV stream collector entry point.

The legacy script performed network work at import time, swallowed every
download error, and overwrote playlists even when no source succeeded.  The
implementation below keeps the pipeline bounded and publishes atomically.

Each run also feeds the previously published playlist back in as a candidate
source and re-probes it, so a stream that still works keeps being published
after the upstream source that advertised it drops it -- see
read_previous_playlist().  Publishing therefore no longer requires a successful
download, but it still requires a stream that passed validation in this run.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import tempfile
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from my_tv_collect.stream_check import (
    HIGH_RESOLUTION,
    LOW_RESOLUTION,
    OK,
    StreamInfo,
    check_stream_content,
    check_stream_frame,
    check_stream_quality,
    probe_stream_info,
)
from my_tv_collect.utils import convert_m3u_to_txt, is_vod_playlist, standardize_channel_name

SOURCE_URLS = [
    # kimwang1978/collect-txt（2026-11 核验，统计口径为通过 parse_channels 后的新增条目）：
    #   bbxx365.txt       -> 新增 6773 条 / 21 个新频道，央视付费频道与山东频道的主力增量
    #   others_output.txt -> 在 bbxx365 之后仍新增 186 条 / 11 个新频道，英语频道增量最强
    "https://raw.githubusercontent.com/kimwang1978/collect-txt/refs/heads/main/bbxx365.txt",
    "https://raw.githubusercontent.com/kimwang1978/collect-txt/refs/heads/main/others_output.txt",
    "https://raw.githubusercontent.com/suxuang/myIPTV/refs/heads/main/ipv4.m3u",
    "https://raw.githubusercontent.com/Supprise0901/TVBox_live/main/live.txt",
    "https://raw.githubusercontent.com/Guovin/iptv-api/gd/output/ipv4/result.m3u",
    "https://guovin.github.io/iptv-api/ipv4.m3u",
    "https://raw.githubusercontent.com/ssili126/tv/main/itvlist.txt",
    "https://m3u.ibert.me/txt/fmml_ipv6.txt",
    "https://m3u.ibert.me/txt/ycl_iptv.txt",
    "https://m3u.ibert.me/txt/y_g.txt",
    "https://raw.githubusercontent.com/gaotianliuyun/gao/master/list.txt",
    "https://raw.githubusercontent.com/zwc456baby/iptv_alive/master/live.txt",
    "https://gitlab.com/p2v5/wangtv/-/raw/main/lunbo.txt",
    "https://gitlab.com/p2v5/wangtv/-/raw/main/wang-tvlive.txt",
    "https://raw.githubusercontent.com/iptv-org/iptv/refs/heads/master/streams/cn.m3u",
    "https://raw.githubusercontent.com/wwb521/live/main/tv.m3u",
    "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.txt",
    "https://raw.githubusercontent.com/hujingguang/ChinaIPTV/main/cnTV_AutoUpdate.m3u8",
    "https://raw.githubusercontent.com/zuomy2021/tv/refs/heads/main/iptv.txt",
    "https://raw.githubusercontent.com/best-fan/iptv-sources/master/cn_all.m3u8",
    "https://raw.githubusercontent.com/frankwuzp/iptv-cn/main/tv-ipv4-cmcc.m3u",
    "https://raw.githubusercontent.com/CCSH/IPTV/refs/heads/main/live.m3u",
    # 山东省级及济南频道专项源（最近核验更新于 2026-07）
    "https://raw.githubusercontent.com/sggc/SDU-IPTV-PRO/main/SDM-Unicast.m3u",
    # 港澳台频道清单（公开 GitHub 源，内容为 M3U）
    "https://raw.githubusercontent.com/whherui/IPTV/main/%E5%8F%B0%E6%B9%BE%E9%A6%99%E6%B8%AF%E6%BE%B3%E9%97%A8.txt",
    "https://raw.githubusercontent.com/s14685/tv/main/iptvhk.txt",
    # 英语频道清单（iptv-org 官方聚合，含 CNN/BBC/ABC/CBS/NBC/FOX/HBO/探索/国家地理等免费公开源）
    "https://iptv-org.github.io/iptv/index.m3u",
    # iptv-org 原始分国家源：streams/ 目录是仓库原始数据（每频道多条备用地址），
    # 而 index.m3u / countries/ / languages/ 是过滤后的发布集（每频道约一条）。
    # 因此 streams/*.m3u 相对 index.m3u 是增量，发布集文件则是其子集。
    # streams/us.m3u 为 CNN/ESPN/ABC/FOXNEWS/Bloomberg/Golf Channel 提供额外备用地址。
    "https://raw.githubusercontent.com/iptv-org/iptv/refs/heads/master/streams/us.m3u",
    # TVBox 聚合源（2026-11 核验：与 iptv-org 聚合源零重叠）
    "https://raw.githubusercontent.com/cony8888/tvbox-ipv4-live/main/live-ipv4.m3u",
    "https://cdn.jsdelivr.net/gh/Lightconer/TVBox-Sources@main/output/live.m3u",
    # 以下源经 2026-11 核验后排除，勿重复添加（统计口径为通过 parse_channels 后的新增条目）：
    #   iptv-org .../streams/en.m3u          -> HTTP 404；streams/ 按国家码命名，无语言码
    #   iptv-org .../languages/eng.m3u       -> 属发布集，相对 index.m3u 新增 0
    #   iptv-org .../countries/cn.m3u        -> 属发布集，相对现有源新增 0
    #   iptv-org .../streams/{uk,ca,au}.m3u  -> 新增仅 1 / 0 / 2 条，不值得额外抓取
    #   YueChan/Live/main/IPTV.m3u           -> 96 条全为 rtp://239.x.x.x 组播地址，公网不可达，
    #                                            只会在 ffmpeg 探测阶段超时失败
    #   kimwang1978 .../work/央视.txt        -> 3808 条全部已含于 bbxx365.txt，边际新增 0
    #   kimwang1978 .../work/港澳台.txt      -> 171 条全部已含于 bbxx365.txt，边际新增 0
    #   kimwang1978 .../work/纪录片.txt      -> 全文仅 61 行，边际新增 0（唯一条目已由上游源覆盖）
    # 新增的两个源同时带入上游的垃圾频道名，已由 is_cctv_channel 拦截，勿加入
    # CCTV_NAMED_CHANNELS：CCTV22/32/42/52/62/72/82/92（上游笔误，各 1 条死链）、
    # CCTV电视塔东/南（中央电视塔摄像头）、CCTVCCTN国际、CCTV★移动传媒、裸 CCTV（源自 CC-TV）。
]

HKTW_CHANNELS = {"凤凰香港", "凤凰香港台", "凤凰中文", "凤凰资讯", "凤凰资讯台", "翡翠台", "TVB翡翠台", "无线新闻台", "TVB新闻", "TVB News"}

# Public free-to-air/ad-supported English streams only; names go through
# standardize_channel_name() (upper-cased, resolution tags and whitespace
# stripped) before matching here. Deliberately excludes region-locked rebrands
# (Latin America, en Espanol/Deportes, Asia/Europe local versions) and
# unrecognized small broadcasters -- only well-known flagship feeds are kept.
ENGLISH_CHANNELS = {
    "CNN",
    "BBCNEWS", "BBCWORLDNEWS", "BBCAMERICA", "BBCEARTH",
    "ABC", "ABCNEWS", "ABCNEWSLIVE",
    "CBS", "CBSNEWS24/7",
    "NBC", "NBCNEWSNOW",
    "FOX", "FOXNEWS", "FOXNEWSCHANNEL", "FOXBUSINESS", "FOXBUSINESSNETWORK",
    "HBO", "HBO2", "HBO3", "HBOSIGNATURE", "HBOHITS", "HBOHITSEAST", "HBOMOVIES",
    "DISCOVERY", "探索", "探索发现", "探索亚洲",
    "NATIONALGEOGRAPHIC", "NATIONALGEOGRAPHICWILD", "国家地理", "国家地理野生",
    "BLOOMBERGTV", "BLOOMBERGTVASIA",
    "HISTORY", "HISTORYCHANNEL",
    "AMC", "FX",
    "FS1", "FS2", "FOXSPORTS1", "FOXSPORTS2",
    "ESPN", "ESPNU", "ESPNEWS",
    # US sports networks confirmed present as free-to-air feeds in the
    # iptv-org aggregate source (tvg-id suffixed ".us"). "MLB" is that
    # source's literal display name for the MLB Network feed, not a typo.
    "NFLNETWORK", "NBATV", "NHLNETWORK", "MLB",
    "GOLFCHANNEL", "TENNISCHANNEL", "PGATOUR",
    "ACCNETWORK", "BIGTENNETWORK", "SECNETWORK",
    "CBSSPORTSHQ", "CBSSPORTSGOLAZONETWORK",
}

SATELLITE_CHANNELS = {
    "浙江卫视", "北京卫视", "东方卫视",
    "江苏卫视", "湖南卫视", "山东卫视",
}

CHC_CHANNELS = {"CHC影迷电影", "CHC家庭影院", "CHC动作电影"}

# Real CCTV specialty channels, i.e. the 央视付费/数字频道 and the foreign-language
# international feeds. Named CCTV channels are matched against this allowlist
# instead of "CCTV + any Chinese text", which let unrelated streams in: public
# playlists label the Beijing TV tower webcams 中央电视塔东/南, and
# standardize_channel_name() rewrites 中央 -> CCTV, so they arrived here as
# CCTV电视塔东/南 and were published as though they were CCTV channels.
# Variant spellings (CCTV兵器, CCTV文化, CCTV新影老故事, ...) are folded onto
# these canonical names inside standardize_channel_name() before they get here.
CCTV_NAMED_CHANNELS = {
    "CCTV第1剧场", "CCTV风云剧场", "CCTV怀旧剧场", "CCTV风云音乐", "CCTV风云足球",
    "CCTV高尔夫网球", "CCTV台球", "CCTV世界地理", "CCTV兵器科技", "CCTV女性时尚",
    "CCTV文化精品", "CCTV老故事", "CCTV发现之旅", "CCTV卫生健康", "CCTV电视指南",
    "CCTV中学生", "CCTV梨园", "CCTV新科动漫", "CCTV中视购物",
    "CCTV俄语", "CCTV法语", "CCTV西班牙语", "CCTV阿拉伯语", "CCTV娱乐",
}

# Numbered CCTV channels: CCTV1..CCTV17 plus the standalone 5+/4K/8K feeds and
# the CCTV+ news-agency feed. Bounded deliberately -- see is_cctv_channel().
CCTV_NUMBERED_SUFFIXES = {str(number) for number in range(1, 18)} | {"5+", "4K", "8K", "+"}

# Keep common current and legacy source names: public playlists are not
# consistent about including the province/city prefix or the latest callsign.
SHANDONG_CHANNELS = {
    "山东齐鲁", "齐鲁", "齐鲁频道",
    "山东新闻", "山东文旅", "山东影视",
    "山东综艺", "山东生活", "山东体育休闲", "山东体育",
    "山东农科", "山东少儿", "山东公共", "山东教育",
    "山东国际", "山东读书",
}
JINAN_CHANNELS = {
    "济南新闻综合", "济南综合",
    "济南都市", "济南经济生活", "济南生活",
    "济南影视", "济南文化娱乐", "济南娱乐",
    "济南文旅体育", "济南体育休闲",
    "济南公共", "济南移动", "济南科教", "济南图文",
}
SELECTED_LOCAL_CHANNELS = SHANDONG_CHANNELS | JINAN_CHANNELS
OVERRIDES_PATH = Path(__file__).with_name("config") / "stream_overrides.json"

# Ranking keys accepted by --sort-by, highest first.  "resolution" ranks by the
# frame-height rung from StreamInfo.tier, "speed" by the realtime decode ratio
# from check_stream_quality().
SORT_KEYS = ("resolution", "speed")
DEFAULT_SORT_BY = ("resolution", "speed")


class StreamResult(NamedTuple):
    """One candidate's verdict, plus whatever the probe learned about it."""

    url: str
    valid: bool
    speed: float = 0.0
    reason: str = OK
    info: StreamInfo = StreamInfo()


def parse_resolution(value):
    """Parse a "WIDTHxHEIGHT" limit into a pixel count; 0 means no limit.

    Limits are compared by frame area rather than by width and height
    separately, so a 4:3 HD feed (1440x1080) is not rejected by a 1280x720
    floor just because it is narrower than the floor's width.
    """
    text = str(value).strip().lower()
    if text in {"", "0", "none"}:
        return 0
    match = re.fullmatch(r"(\d+)\s*x\s*(\d+)", text)
    if not match:
        raise ValueError(f"resolution must look like 1280x720, got {value!r}")
    return int(match.group(1)) * int(match.group(2))


def parse_sort_by(value):
    """Parse the --sort-by list into a tuple of ranking keys."""
    keys = tuple(part.strip().lower() for part in str(value).split(",") if part.strip())
    if not keys:
        raise ValueError("--sort-by needs at least one key")
    unknown = [key for key in keys if key not in SORT_KEYS]
    if unknown:
        raise ValueError(f"unknown --sort-by key(s) {', '.join(unknown)}; "
                         f"choose from {', '.join(SORT_KEYS)}")
    if len(set(keys)) != len(keys):
        raise ValueError(f"--sort-by lists a key twice: {value!r}")
    return keys


def load_stream_overrides(path=OVERRIDES_PATH):
    if not path.exists():
        return {}
    entries = json.loads(path.read_text(encoding="utf-8"))
    return {(entry["channel"], entry["url"]): entry for entry in entries}

def read_previous_playlist(path):
    """Return the last published playlist text, or "" when it is unavailable.

    The published .txt uses the same "name,url" layout as the upstream .txt
    sources, so it can be fed straight back through parse_channels(). Nothing
    from it is trusted: every carried-over URL is re-probed by stable_channels()
    exactly like a freshly fetched one, so a stream that has since died is
    dropped as usual. What this buys is independence from the upstream sources
    -- a stream that still works keeps being published even after the source
    that first advertised it drops it or goes offline.
    """
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def previous_stream_pairs(previous_text):
    """(channel, url) pairs published by the previous run."""
    if not previous_text.strip():
        return set()
    return {(name, url)
            for name, urls in parse_channels([previous_text]).items()
            for url in urls}


def fetch_source(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "collect-tv-txt/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")

def source_lines(text):
    if "#EXTINF" in text:
        text = convert_m3u_to_txt(text)
    return [line.strip() for line in text.splitlines() if line.strip()]

def is_cctv_channel(name):
    """True only for genuine CCTV channel names.

    parse_channels used to accept any standardized name starting with "CCTV",
    an unbounded prefix match that let unrelated broadcasters in: iptv-org's
    public index lists an Indian regional channel as "CCTV Kunnamkulam"
    (tvg-id "CCTVKunnamkulam.in"), which normalizes to CCTVKUNNAMKULAM and
    was published as though it were a CCTV feed.

    Tightening that to "digits, or CCTV + any Chinese text" was still too
    loose on both halves, and the 2026-11 sources show why:

      * the digit form allowed any one- or two-digit number, so the upstream
        typos CCTV22/32/42/52/62/72/82/92 (one dead URL each) were published
        as channels -- real numbered CCTV channels stop at 17. The bound also
        rejects bare "CCTV", whose only occurrences come from an unrelated
        broadcaster labelled "CC-TV"; a stream labelled just "CCTV" names no
        identifiable channel anyway.
      * "CCTV + Chinese" allowed 中央电视塔东/南 (Beijing TV tower webcams,
        rewritten to CCTV电视塔东/南 by the 中央 -> CCTV substitution),
        CCTVCCTN国际 and CCTV★移动传媒.

    So both halves are now explicit: a numbered suffix from
    CCTV_NUMBERED_SUFFIXES, or a name in CCTV_NAMED_CHANNELS. A genuinely new
    CCTV channel therefore has to be added to that set on purpose, which is
    how every other channel group in this file already works.
    """
    if not name.startswith("CCTV"):
        return False
    return name[4:] in CCTV_NUMBERED_SUFFIXES or name in CCTV_NAMED_CHANNELS


def parse_channels(texts, satellite_channels=SATELLITE_CHANNELS,
                   local_channels=SELECTED_LOCAL_CHANNELS, chc_channels=CHC_CHANNELS):
    channels, seen = defaultdict(list), defaultdict(set)
    for text in texts:
        for line in source_lines(text):
            if "#genre#" in line or "," not in line or "://" not in line:
                continue
            raw_name, url = (part.strip() for part in line.split(",", 1))
            name, url = standardize_channel_name(raw_name), url.split("$", 1)[0].strip()
            if (is_cctv_channel(name) or name in HKTW_CHANNELS or name in ENGLISH_CHANNELS or
                    name in satellite_channels or name in local_channels or
                    name in chc_channels) and url and url not in seen[name]:
                seen[name].add(url); channels[name].append(url)
    return quarantine_cross_channel_urls(channels)


def quarantine_cross_channel_urls(channels):
    """Remove exact URLs assigned to more than one standardized channel name."""
    url_channels = defaultdict(set)
    for name, urls in channels.items():
        for url in urls:
            url_channels[url].add(name)

    conflicts = {url: names for url, names in url_channels.items() if len(names) > 1}
    for url, names in sorted(conflicts.items()):
        print(f"quarantined conflicting URL {url}: {', '.join(sorted(names))}")

    return {
        name: [url for url in urls if url not in conflicts]
        for name, urls in channels.items()
        if any(url not in conflicts for url in urls)
    }


def parse_cctv_channels(texts):
    """Backward-compatible name for consumers of the original parser."""
    return parse_channels(texts, satellite_channels=set(), local_channels=set(), chc_channels=set())

def validate_stream(channel, url, decode_seconds, connect_grace,
                    content_check_seconds=8, overrides=None,
                    min_pixels=0, max_pixels=0):
    override = (overrides or {}).get((channel, url), {})
    decision = override.get("decision")
    if decision in {"reject", "quarantine"}:
        return StreamResult(url, False, 0.0, f"MANUAL_{decision.upper()}")

    if decision is None and is_vod_playlist(url):
        return StreamResult(url, False, 0.0, "VOD_PLAYLIST")

    info = probe_stream_info(url, connect_grace=connect_grace)
    if not info.has_video:
        return StreamResult(url, False, 0.0, info.error, info)

    # Frame size filters only when a limit was asked for AND ffprobe actually
    # reported a size: a stream whose headers omit the frame size is still
    # playable, so an unknown resolution is never grounds on its own to drop
    # one.  Both limits default to off -- see the --min-resolution help.
    if info.pixels:
        if min_pixels and info.pixels < min_pixels:
            return StreamResult(url, False, 0.0, f"{LOW_RESOLUTION}_{info.resolution}", info)
        if max_pixels and info.pixels > max_pixels:
            return StreamResult(url, False, 0.0, f"{HIGH_RESOLUTION}_{info.resolution}", info)

    choppy, speed, error = check_stream_quality(url, decode_seconds=decode_seconds,
                                                  connect_grace=connect_grace, retries=0)
    if choppy or error != OK:
        if decision == "allow_if_frame":
            has_frame, frame_error = check_stream_frame(url, connect_grace=connect_grace)
            return StreamResult(url, has_frame, speed,
                                "MANUAL_ALLOW" if has_frame else frame_error, info)
        return StreamResult(url, False, speed, error, info)
    if decision == "allow_if_frame":
        return StreamResult(url, True, speed, "MANUAL_ALLOW", info)
    acceptable, content_error = check_stream_content(
        url, sample_seconds=content_check_seconds, connect_grace=connect_grace,
    )
    return StreamResult(url, acceptable, speed, content_error, info)


def ranking_key(sort_by=DEFAULT_SORT_BY):
    """Build a StreamResult sort key for `sorted(..., reverse=True)`."""
    def key(result):
        ranks = {"resolution": result.info.tier, "speed": result.speed}
        # The URL is a last, arbitrary-but-stable tiebreak, so two equally good
        # streams keep a deterministic order between runs.
        return tuple(ranks[name] for name in sort_by) + (result.url,)
    return key


def report_resolutions(results_by_channel):
    """Print how many validated streams landed in each frame-height rung.

    The resolution filters ship disabled because a 1280x720 floor would
    silently drop the 720x576 and 1024x576 feeds that many 地方台 still use.
    This histogram is the data a threshold should be picked from.
    """
    tiers = defaultdict(int)
    for results in results_by_channel.values():
        for result in results:
            tiers[result.info.tier] += 1
    if not tiers:
        return
    summary = ", ".join(
        f"{tier}p: {count}" if tier else f"unknown: {count}"
        for tier, count in sorted(tiers.items(), reverse=True)
    )
    print(f"resolution of validated streams -- {summary}")

def stable_channels(channels, max_candidates=30, max_streams=10, workers=24,
                    decode_seconds=3, connect_grace=3, content_check_seconds=8,
                    overrides=None, min_pixels=0, max_pixels=0,
                    sort_by=DEFAULT_SORT_BY):
    overrides = load_stream_overrides() if overrides is None else overrides
    candidates = [(name, url) for name, urls in channels.items()
                  for url in urls[:max_candidates]]
    stable = defaultdict(list)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(candidates)) or 1) as pool:
        futures = {pool.submit(validate_stream, name, url, decode_seconds, connect_grace,
                               content_check_seconds, overrides,
                               min_pixels, max_pixels): name
                   for name, url in candidates}
        for future in concurrent.futures.as_completed(futures):
            try:
                result = future.result()
            except Exception as exc:
                print(f"stream check failed: {exc}"); continue
            if result.valid:
                stable[futures[future]].append(result)
            else:
                print(f"quarantined {futures[future]} {result.url}: {result.reason}")
    report_resolutions(stable)
    key = ranking_key(sort_by)
    return {name: [result.url for result in sorted(results, key=key, reverse=True)[:max_streams]]
            for name, results in stable.items() if results}

def render_outputs(channels, timestamp=None):
    timestamp = timestamp or datetime.now()
    txt = ["更新时间,#genre#", f"{timestamp:%Y%m%d-%H-%M-%S},url"]
    m3u = ["#EXTM3U"]
    def key(name):
        suffix = name[4:]
        return (int(suffix) if suffix.isdigit() else (6 if suffix == "5+" else 10000), name)
    cctv = sorted((name for name in channels if is_cctv_channel(name)), key=key)
    hktw = sorted((name for name in channels if name in HKTW_CHANNELS), key=key)
    satellite = sorted(name for name in channels if name in SATELLITE_CHANNELS)
    shandong = sorted(name for name in channels if name in SHANDONG_CHANNELS)
    jinan = sorted(name for name in channels if name in JINAN_CHANNELS)
    english = sorted(name for name in channels if name in ENGLISH_CHANNELS)
    chc = sorted(name for name in channels if name in CHC_CHANNELS)
    grouped_names = [
        ("央视频道", cctv), ("卫视频道", satellite),
        ("山东频道", shandong), ("济南频道", jinan), ("港澳台", hktw),
        ("英语频道", english), ("CHC频道", chc),
    ]
    for group, names in grouped_names:
        if not names:
            continue
        txt.append(""); txt.append(f"{group},#genre#")
        for name in names:
            for url in channels[name]:
                txt.append(f"{name},{url}")
                m3u.extend((f'#EXTINF:-1 group-title="{group}",{name}', url))
    return "\n".join(txt) + "\n", "\n".join(m3u) + "\n"

def atomic_write(path, content):
    path = Path(path).resolve(); fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content); handle.flush(); os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try: os.unlink(tmp)
        except FileNotFoundError: pass
        raise

def collect(args):
    previous_text = "" if args.ignore_previous else read_previous_playlist(args.output_txt)
    previous_pairs = previous_stream_pairs(previous_text)
    if previous_pairs:
        print(f"re-checking {len(previous_pairs)} streams from the previous playlist")

    texts = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(args.source_workers, len(SOURCE_URLS))) as pool:
        futures = {pool.submit(fetch_source, url, args.source_timeout): url for url in SOURCE_URLS}
        for future in concurrent.futures.as_completed(futures):
            url = futures[future]
            try:
                text = future.result()
                if text.strip(): texts.append(text); print(f"fetched {url}")
                else: print(f"ignored empty source: {url}")
            except Exception as exc: print(f"source failed: {url}: {exc}")
    if not texts:
        # A re-probed carry-over playlist is still a validated result, so it is
        # enough to publish from on its own; only a run with no material at all
        # fails and leaves the previous output in place.
        if not previous_pairs:
            raise RuntimeError("all source downloads failed; existing output was preserved")
        print("all source downloads failed; publishing whatever still works in the previous playlist")

    # The previous playlist is parsed first so its URLs keep their place inside
    # the per-channel --max-candidates window instead of being truncated away by
    # whichever upstream source happened to be fetched first.
    channels = parse_channels([previous_text, *texts] if previous_text.strip() else texts)
    if not channels: raise RuntimeError("sources contained no selected streams; existing output was preserved")
    result = stable_channels(channels, args.max_candidates, args.max_streams, args.stream_workers,
                             args.decode_seconds, args.connect_grace,
                             args.content_check_seconds, load_stream_overrides(),
                             args.min_pixels, args.max_pixels, args.sort_by)
    if not result: raise RuntimeError("no stable selected streams found; existing output was preserved")
    if previous_pairs:
        kept = sum(1 for name, urls in result.items() for url in urls if (name, url) in previous_pairs)
        print(f"carried over {kept}/{len(previous_pairs)} streams from the previous playlist")
    return result

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-timeout", type=float, default=10); parser.add_argument("--source-workers", type=int, default=12)
    parser.add_argument("--stream-workers", type=int, default=24); parser.add_argument("--decode-seconds", type=float, default=3)
    parser.add_argument("--connect-grace", type=float, default=3); parser.add_argument("--max-candidates", type=int, default=30)
    parser.add_argument("--content-check-seconds", type=float, default=8,
                        help="seconds sampled for black/frozen-picture detection; 0 disables it")
    parser.add_argument("--max-streams", type=int, default=10); parser.add_argument("--output-txt", type=Path, default=Path("merged_output.txt"))
    parser.add_argument("--output-m3u", type=Path, default=Path("merged_output.m3u"))
    parser.add_argument("--ignore-previous", action="store_true",
                        help="do not re-check the previously published --output-txt; "
                             "build the playlist from the upstream sources only")
    parser.add_argument("--min-resolution", default="0",
                        help="drop streams whose frame area is below this size, e.g. "
                             "1280x720; 0 (the default) publishes every resolution, "
                             "because a 720p floor would drop the 576-line feeds many "
                             "地方台 still use -- read the run's resolution histogram first")
    parser.add_argument("--max-resolution", default="0",
                        help="drop streams whose frame area is above this size, e.g. "
                             "3840x2160; 0 (the default) disables the limit")
    parser.add_argument("--sort-by", default=",".join(DEFAULT_SORT_BY),
                        help="comma-separated ranking keys, best first; choose from "
                             f"{', '.join(SORT_KEYS)}")
    args = parser.parse_args(argv)
    try:
        args.min_pixels = parse_resolution(args.min_resolution)
        args.max_pixels = parse_resolution(args.max_resolution)
        args.sort_by = parse_sort_by(args.sort_by)
    except ValueError as exc:
        parser.error(str(exc))
    if args.min_pixels and args.max_pixels and args.max_pixels < args.min_pixels:
        parser.error(f"--max-resolution {args.max_resolution} is smaller than "
                     f"--min-resolution {args.min_resolution}, which would drop every stream")
    try:
        channels = collect(args); txt, m3u = render_outputs(channels)
        atomic_write(args.output_txt, txt)
        atomic_write(args.output_m3u, m3u)
        # Keep the historical consumer path in sync with the published result.
        atomic_write(Path("my_tv_collect") / "my_itvlist.m3u", m3u)
    except (RuntimeError, ValueError) as exc:
        print(f"Collection failed: {exc}"); return 1
    print(f"Published {sum(map(len, channels.values()))} stable streams across {len(channels)} channels"); return 0

if __name__ == "__main__":
    raise SystemExit(main())
