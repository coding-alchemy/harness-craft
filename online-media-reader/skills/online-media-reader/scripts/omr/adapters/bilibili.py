# -*- coding: utf-8 -*-
"""B站适配器：长短链接规范化、当前分 P 元数据与字幕轨读取。

只处理 URL 指向的当前视频或分 P；不访问账号内容。页面结构变化导致的
提取失败会以明确错误报告，与“确认无字幕”区分。
"""

import datetime
import json
import math
import re
from urllib.parse import urlparse, parse_qs
from urllib.request import Request, build_opener

from ..model import (
    AccessRestrictedError,
    ContentManifest,
    MediaSources,
    OMRError,
    SubtitleCue,
    SubtitleProbe,
    SubtitleTrack,
)
from ..platform_http import UA_DESKTOP, fetch_text
from ..router import official_host
from ..subtitles import (
    ProbeDeadlineExceeded,
    SubtitleProbeBudget,
    probe_for_track,
    run_probe_request,
    subtitle_priority,
)

VIEW_API = "https://api.bilibili.com/x/web-interface/view"
PLAYER_API = "https://api.bilibili.com/x/player/wbi/v2"
PLAYURL_API = "https://api.bilibili.com/x/player/playurl"


def _request_json(url, timeout):
    text = fetch_text(
        url, ua=UA_DESKTOP, referer="https://www.bilibili.com/",
        timeout=timeout, check_error=_checked_json,
    )
    return _checked_json(text)


def _get_json(url, timeout=30):
    try:
        return _request_json(url, timeout)
    except ValueError:
        raise OMRError("B站接口返回数据解析失败，页面结构可能已变化。", exit_code=4)
    except OSError:
        raise OMRError("B站接口访问失败。访问失败不等同于确认无字幕。", exit_code=4)


def resolve_short_link(url, timeout=30):
    """展开 b23.tv 短链接，返回最终 URL。"""
    head = Request(url, headers={"User-Agent": UA_DESKTOP}, method="HEAD")
    with build_opener().open(head, timeout=timeout) as resp:
        return resp.geturl()


def normalize_url(url, budget=None):
    if urlparse(url).hostname == "b23.tv":
        timeout = budget.remaining() if budget else 30
        url = resolve_short_link(url, timeout)
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not official_host(host, "bilibili.com"):
        raise OMRError(f"B站链接展开结果不是 bilibili.com：{url}", exit_code=4)
    m = re.search(r"/(BV[0-9A-Za-z]{10,})", parsed.path)
    if not m:
        raise OMRError(f"无法从链接中识别视频 BV 号：{url}", exit_code=4)
    bvid = m.group(1)
    page = int((parse_qs(parsed.query).get("p") or ["1"])[0])
    canonical = f"https://www.bilibili.com/video/{bvid}"
    if page > 1:
        canonical += f"?p={page}"
    return bvid, page, canonical


def fetch(url, workdir, probe_only=False):
    budget = SubtitleProbeBudget()
    try:
        bvid, page, canonical = normalize_url(url, budget=budget)
    except ProbeDeadlineExceeded as exc:
        return _inaccessible_manifest(url, url, "unknown", str(exc), budget)

    try:
        view = _get_json(f"{VIEW_API}?bvid={bvid}", timeout=budget.remaining())
    except AccessRestrictedError:
        raise
    except (ProbeDeadlineExceeded, OMRError) as exc:
        return _inaccessible_manifest(url, canonical, bvid, str(exc), budget)
    if view.get("code") != 0:
        raise OMRError(f"B站视频信息获取失败：{view.get('message', '未知错误')}", exit_code=4)
    data = view["data"]
    if _bvid_mismatches(data, bvid):
        raise OMRError("B站元数据的视频 ID 与请求不匹配。", exit_code=4)
    pages = data.get("pages", [])
    if not (1 <= page <= max(len(pages), 1)):
        raise OMRError(f"分 P 超出范围：p={page}", exit_code=4)
    page_data = pages[page - 1] if pages else data
    if pages and _number_mismatches(page_data.get("page"), page):
        raise OMRError("B站元数据返回的分 P 与请求不匹配。", exit_code=4)
    cid = page_data["cid"]
    duration = page_data.get("duration") or data.get("duration")

    tracks, subtitle_probe = _probe_subtitle_tracks(
        bvid, cid, duration, page=page, budget=budget
    )
    media_sources = MediaSources() if probe_only else _resolve_media_sources(bvid, cid)

    return ContentManifest(
        platform="bilibili",
        original_url=url,
        canonical_url=canonical,
        content_type="video",
        title=data.get("title", ""),
        author=(data.get("owner") or {}).get("name", ""),
        published_at=datetime.date.fromtimestamp(data["pubdate"]).isoformat()
        if data.get("pubdate") else "",
        duration=duration,
        subtitle_tracks=tracks,
        subtitle_probe=subtitle_probe,
        media_sources=media_sources,
    )


def _resolve_media_sources(bvid, cid):
    """经 playurl 接口验证的直连媒体地址（B站对 yt-dlp 网页访问返回 412）。"""
    try:
        payload = _get_json(
            f"{PLAYURL_API}?bvid={bvid}&cid={cid}&fnval=16&qn=64"
        )
    except AccessRestrictedError:
        raise
    except OMRError:
        return MediaSources()
    dash = (payload.get("data") or {}).get("dash") or {}
    audios = dash.get("audio") or []
    videos = dash.get("video") or []
    if not audios:
        return MediaSources()

    def item_url(item):
        return item.get("baseUrl") or (item.get("backupUrl") or [""])[0]

    def best_url(items):
        return item_url(max(items, key=lambda i: i.get("bandwidth") or 0))

    def review_url(items):
        bounded = [item for item in items if 0 < (item.get("height") or 0) <= 480]
        if bounded:
            return best_url(bounded)
        return item_url(min(items, key=lambda i: i.get("bandwidth") or 0))

    return MediaSources(
        audio=best_url(audios),
        video=best_url(videos) if videos else None,
        review_video=review_url(videos) if videos else None,
        referer="https://www.bilibili.com/",
    )


def _bvid_mismatches(data, bvid):
    found = data.get("bvid")
    return isinstance(found, str) and bool(found.strip()) and found.strip() != bvid


def _number_mismatches(found, expected):
    # 可比的分 P 标识既可能是整数，也可能是数字字符串。
    value = str(found).strip()
    if not (value.isascii() and value.isdecimal()):
        return False
    return value.lstrip("0") != str(expected).strip().lstrip("0")


def _checked_json(text):
    payload = json.loads(text)
    message = payload.get("message") if isinstance(payload, dict) else None
    # 只识别顶层消息中独立的观看限制，允许前后附带提示。
    restriction = (
        r"(?:该|此|本|当前)?视频(?:需要登录后观看|仅限登录用户观看|仅限大会员观看|仅限付费用户观看"
        r"|需要验证码后观看|需要验证(?:码)?才能观看|为私密视频"
        r"|仅限(?:中国大陆|港澳台|指定)地区观看|因地区限制无法观看)"
    )
    if isinstance(message, str) and re.search(rf"(?<!\w){restriction}(?!\w)", message):
        raise AccessRestrictedError(message, exit_code=4)
    return payload


def _subtitle_kind(sub):
    return (
        "auto"
        if sub.get("ai_type") == 1 or sub.get("lan", "").startswith("ai-")
        else "manual"
    )


def _probe_json(url, budget):
    return run_probe_request(lambda timeout: _request_json(url, timeout), budget)


def _subtitle_seconds(value):
    if isinstance(value, bool):
        raise ValueError("布尔值不是字幕时间")
    seconds = float(value)
    if not math.isfinite(seconds):
        raise ValueError("字幕时间必须有限")
    return seconds


def _probe_subtitle_tracks(bvid, cid, duration, *, page, budget):
    def unavailable(status, reason):
        return [], SubtitleProbe(
            status=status, reason=reason, elapsed_ms=budget.elapsed_ms
        )

    try:
        player = _probe_json(f"{PLAYER_API}?bvid={bvid}&cid={cid}", budget)
    except AccessRestrictedError:
        raise
    except (ProbeDeadlineExceeded, OMRError, OSError) as exc:
        return unavailable("inaccessible", str(exc) or "字幕接口访问失败")
    except ValueError:
        return unavailable("invalid", "字幕接口返回的数据无法解析")

    if not isinstance(player, dict) or type(player.get("code")) is not int:
        return unavailable("invalid", "字幕接口响应格式无效")
    if player["code"] != 0:
        return unavailable("inaccessible", f"字幕接口返回：{player.get('message', '未知错误')}")

    data = player.get("data")
    if not isinstance(data, dict):
        return unavailable("invalid", "字幕列表格式无效")
    if (
        _bvid_mismatches(data, bvid)
        or _number_mismatches(data.get("cid"), cid)
        or _number_mismatches(data.get("page_no"), page)
    ):
        return unavailable("invalid", "B站播放器响应的视频 ID 或分 P 与请求不匹配")
    subtitle = data.get("subtitle")
    subtitles = subtitle.get("subtitles") if isinstance(subtitle, dict) else None
    candidates = [
        sub for sub in subtitles
        if isinstance(sub, dict)
        and isinstance(sub.get("subtitle_url"), str)
        and sub["subtitle_url"].strip()
        and isinstance(sub.get("lan", ""), str)
    ] if isinstance(subtitles, list) else []
    if not candidates:
        if data.get("need_login_subtitle") == 1:
            return unavailable("inaccessible", "仅字幕需登录后访问")
        if subtitles == []:
            return unavailable("absent", "平台没有返回独立字幕轨")
        return unavailable("invalid", "字幕列表格式无效")

    selected = min(
        candidates,
        key=lambda sub: subtitle_priority(sub.get("lan", ""), _subtitle_kind(sub)),
    )
    url = selected["subtitle_url"].strip()
    if url.startswith("//"):
        url = "https:" + url
    try:
        payload = _probe_json(url, budget)
    except AccessRestrictedError:
        raise
    except (ProbeDeadlineExceeded, OMRError, OSError) as exc:
        return unavailable("inaccessible", str(exc) or "字幕正文访问失败")
    except ValueError:
        return unavailable("invalid", "字幕正文格式无效")

    body = payload.get("body") if isinstance(payload, dict) else None
    if not isinstance(body, list):
        return unavailable("invalid", "字幕正文格式无效")

    try:
        cues = [
            SubtitleCue(
                start=_subtitle_seconds(c["from"]),
                end=_subtitle_seconds(c["to"]),
                text=c["content"],
            )
            for c in body
            if isinstance(c, dict)
            and isinstance(c.get("content"), str)
            and c["content"].strip()
        ]
    except (KeyError, TypeError, ValueError, OverflowError):
        return unavailable("invalid", "字幕正文格式无效")

    track = SubtitleTrack(
        language=selected.get("lan", ""), kind=_subtitle_kind(selected), cues=cues
    )
    return [track], probe_for_track(track, duration, budget.elapsed_ms)


def _inaccessible_manifest(original_url, canonical, bvid, reason, budget):
    return ContentManifest(
        platform="bilibili",
        original_url=original_url,
        canonical_url=canonical,
        content_type="video",
        title=f"B站视频 {bvid}",
        title_is_placeholder=True,
        subtitle_probe=SubtitleProbe(
            status="inaccessible",
            reason=reason or "无法在探测预算内取得字幕元数据",
            elapsed_ms=budget.elapsed_ms,
        ),
    )
