# -*- coding: utf-8 -*-
"""字幕探测总预算、候选选择、失败回退和只探测入口。"""

import json
import os
import subprocess
import sys
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

MODULE_DIR = Path(__file__).resolve().parent.parent / "skills" / "online-media-reader"
SCRIPTS = MODULE_DIR / "scripts"
ENTRY = SCRIPTS / "read.py"

sys.path.insert(0, str(SCRIPTS))

from omr import pipeline, platform_http  # noqa: E402
from omr.adapters import bilibili, douyin, xiaohongshu  # noqa: E402
from omr.model import MediaSources, SubtitleCue, SubtitleTrack  # noqa: E402
from omr.subtitles import (  # noqa: E402
    ProbeDeadlineExceeded,
    SubtitleProbeBudget,
    assess_track,
    parse_webvtt,
    subtitle_priority,
)


class Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload.encode("utf-8")


def bilibili_view():
    return {
        "code": 0,
        "data": {
            "title": "探测样本",
            "owner": {"name": "UP"},
            "pubdate": 0,
            "duration": 10,
            "pages": [{"cid": 123}],
        },
    }


def test_probe_budget_is_one_shared_30_second_deadline():
    ticks = iter([100.0, 105.0, 129.5, 130.0, 130.0])
    budget = SubtitleProbeBudget(30, clock=lambda: next(ticks))

    assert budget.remaining() == pytest.approx(25.0)
    assert budget.remaining() == pytest.approx(0.5)
    with pytest.raises(ProbeDeadlineExceeded):
        budget.remaining()
    assert budget.elapsed_ms == 30000


def test_subtitle_coverage_merges_overlaps_and_checks_tail_gap():
    track = SubtitleTrack(
        language="zh-CN",
        kind="manual",
        cues=[
            SubtitleCue(start=0, end=50, text="前半段"),
            SubtitleCue(start=0, end=50, text="重复前半段"),
        ],
    )

    reliable, issues = assess_track(track, duration=100)

    assert reliable is False
    assert "覆盖率 50% 低于 80%" in issues
    assert "存在 50 秒尾部覆盖缺口" in issues


def test_subtitle_range_beyond_video_duration_is_invalid():
    track = SubtitleTrack(
        language="zh-CN",
        kind="manual",
        cues=[SubtitleCue(start=0, end=200, text="错误的超长字幕")],
    )

    reliable, issues = assess_track(track, duration=100)

    assert reliable is False
    assert "字幕时间范围超出视频时长" in issues


def test_unknown_duration_still_rejects_obvious_internal_gap():
    track = SubtitleTrack(
        language="zh-CN",
        kind="manual",
        cues=[
            SubtitleCue(start=0, end=1, text="第一句"),
            SubtitleCue(start=1000, end=1001, text="第二句"),
        ],
    )

    reliable, issues = assess_track(track, duration=None)

    assert reliable is False
    assert "存在 999 秒覆盖缺口" in issues


def test_blank_cues_do_not_count_toward_subtitle_coverage():
    track = SubtitleTrack(
        language="zh-CN",
        kind="manual",
        cues=[
            SubtitleCue(start=0, end=1, text="唯一正文"),
            SubtitleCue(start=1, end=100, text="   "),
        ],
    )

    reliable, issues = assess_track(track, duration=100)

    assert reliable is False
    assert "覆盖率 1% 低于 80%" in issues
    assert "存在 99 秒尾部覆盖缺口" in issues


@pytest.mark.parametrize(
    ("duration", "cue", "minimum"),
    [
        (600, SubtitleCue(start=0, end=600, text="嗯"), 20),
        (None, SubtitleCue(start=0, end=1, text="广告"), 4),
    ],
)
def test_sparse_subtitle_text_is_not_reliable(duration, cue, minimum):
    track = SubtitleTrack(language="zh-CN", kind="manual", cues=[cue])

    reliable, issues = assess_track(track, duration=duration)

    assert reliable is False
    assert f"字幕文本少于 {minimum} 个字符" in issues


def test_ai_zh_is_ranked_as_chinese_automatic_subtitle():
    assert subtitle_priority("ai-zh", "auto") < subtitle_priority(
        "en-US", "manual"
    )


def test_http_412_fallback_uses_only_remaining_request_budget(monkeypatch):
    class RejectedOpener:
        def open(self, request, timeout):
            raise HTTPError(request.full_url, 412, "blocked", {}, None)

    ticks = iter([100.0, 110.0])
    monkeypatch.setattr(platform_http, "build_opener", lambda: RejectedOpener())
    monkeypatch.setattr(platform_http, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(platform_http.shutil, "which", lambda name: name)
    curl = Mock(return_value=subprocess.CompletedProcess(
        [], 0, "文\n206".encode(), b'{"content-range":["bytes 0-2/3"]}'
    ))
    monkeypatch.setattr(platform_http.subprocess, "run", curl)

    assert platform_http.fetch_text("https://example.com", timeout=30) == "文"
    argv = curl.call_args.args[0]
    assert float(argv[argv.index("--max-time") + 1]) == curl.call_args.kwargs["timeout"] == 20


def http_response(wire, status=200):
    sock = Mock()
    sock.makefile.return_value = BytesIO(f"HTTP/1.1 {status} Result\r\n".encode() + wire)
    response = HTTPResponse(sock)
    response.begin()
    return response


@pytest.mark.parametrize("wire", [
    b"\r\nabc",
    b"Content-Length: 3\r\n\r\nabc",
    b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n",
])
def test_http_complete_body(wire):
    opener = Mock()
    opener.open.return_value = http_response(wire)
    assert platform_http.open_text(opener, "https://example.com", 30) == "abc"


@pytest.mark.parametrize("content_range", [
    None, "bytes 0-2/6", "bytes 3-5/6", "bytes 0-5/6", "bytes 0-2/*", "bytes 0-2/3",
])
def test_http_206_requires_the_whole_resource(content_range):
    wire = f"Content-Range: {content_range}\r\n".encode() if content_range else b""
    opener = Mock()
    opener.open.return_value = http_response(wire + b"\r\nabc", 206)
    if content_range == "bytes 0-2/3":
        assert platform_http.open_text(opener, "https://example.com", 30) == "abc"
    else:
        with pytest.raises(OSError, match="资源不完整"):
            platform_http.open_text(opener, "https://example.com", 30)


@pytest.mark.parametrize("adapter, url, marker, fallback", [
    (douyin, "https://www.douyin.com/note/123", "登录后查看", "anonymous_cookie_jar"),
    (xiaohongshu, "https://www.xiaohongshu.com/explore/abc", "仅登录后可见", "render_state"),
])
def test_http_restricted_page_stops_before_browser(
    monkeypatch, work_root, adapter, url, marker, fallback,
):
    from omr.model import AccessRestrictedError

    opener = Mock()
    opener.open.side_effect = HTTPError(url, 403, "Forbidden", {}, BytesIO(marker.encode()))
    monkeypatch.setattr(platform_http, "build_opener", lambda: opener)
    monkeypatch.setattr(adapter.browser_session, fallback, Mock(side_effect=AssertionError))
    with pytest.raises(AccessRestrictedError, match=marker):
        adapter.fetch(url, work_root, probe_only=True)


def test_http_response_body_read_obeys_absolute_deadline(monkeypatch):
    class SlowResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read1(self, _size):
            return b"x"

    class SlowOpener:
        def open(self, _request, timeout):
            assert timeout == 30
            return SlowResponse()

    ticks = iter([0.0, 0.0, 10.0, 31.0])
    monkeypatch.setattr(platform_http, "build_opener", lambda: SlowOpener())
    monkeypatch.setattr(platform_http, "monotonic", lambda: next(ticks))

    with pytest.raises(TimeoutError, match="超过 30 秒"):
        platform_http.fetch_text("https://example.com", timeout=30)


def test_bilibili_probe_downloads_only_best_subtitle(monkeypatch, work_root):
    monkeypatch.setattr(bilibili, "_get_json", lambda url, timeout=30: bilibili_view())
    requested = []

    def fake_fetch_text(url, timeout=30, **_kwargs):
        requested.append((url, timeout))
        if url.startswith(bilibili.PLAYER_API):
            return json.dumps(
                {
                    "code": 0,
                    "data": {
                        "subtitle": {
                            "subtitles": [
                                {
                                    "lan": "zh-CN",
                                    "ai_type": 1,
                                    "subtitle_url": "https://subs/zh-auto",
                                },
                                {
                                    "lan": "en-US",
                                    "ai_type": 0,
                                    "subtitle_url": "https://subs/en-manual",
                                },
                                {
                                    "lan": "zh-CN",
                                    "ai_type": 0,
                                    "subtitle_url": "https://subs/zh-manual",
                                },
                            ]
                        }
                    },
                }
            )
        if url == "https://subs/zh-manual":
            return json.dumps(
                {"body": [{"from": 0, "to": 10, "content": "完整人工字幕"}]}
            )
        raise AssertionError(f"不应请求字幕：{url}")

    monkeypatch.setattr(bilibili, "fetch_text", fake_fetch_text)

    manifest = bilibili.fetch(
        "https://www.bilibili.com/video/BV1sample000", work_root, probe_only=True
    )

    assert manifest.subtitle_probe.status == "usable"
    assert [url for url, _ in requested] == [
        f"{bilibili.PLAYER_API}?bvid=BV1sample000&cid=123",
        "https://subs/zh-manual",
    ]
    assert all(0 < timeout <= 30 for _, timeout in requested)


def test_bilibili_uses_selected_page_duration_for_subtitle_quality(
    monkeypatch, work_root
):
    view = bilibili_view()
    view["data"]["duration"] = 100
    view["data"]["pages"] = [
        {"cid": 111, "duration": 90},
        {"cid": 222, "duration": 10},
    ]
    monkeypatch.setattr(bilibili, "_get_json", lambda url, timeout=30: view)

    def fake_fetch_text(url, **_kwargs):
        if url.startswith(bilibili.PLAYER_API):
            assert "cid=222" in url
            return json.dumps(
                {
                    "code": 0,
                    "data": {
                        "subtitle": {
                            "subtitles": [
                                {
                                    "lan": "zh-CN",
                                    "ai_type": 0,
                                    "subtitle_url": "https://subs/page-2",
                                }
                            ]
                        }
                    },
                }
            )
        return json.dumps(
            {"body": [{"from": 0, "to": 10, "content": "第二分 P 字幕"}]}
        )

    monkeypatch.setattr(bilibili, "fetch_text", fake_fetch_text)

    manifest = bilibili.fetch(
        "https://www.bilibili.com/video/BV1sample000?p=2",
        work_root,
        probe_only=True,
    )

    assert manifest.duration == 10
    assert manifest.subtitle_probe.status == "usable"


def test_douyin_probe_downloads_only_best_subtitle(monkeypatch, work_root):
    item = {
        "aweme_id": "7000000000000000003",
        "desc": "探测样本",
        "video": {
            "duration": 10000,
            "cla_info": {
                "caption_infos": [
                    {
                        "lang": "zh-CN",
                        "caption_format": "webvtt",
                        "url": "https://subs/zh-auto",
                    },
                    {
                        "lang": "zh-CN",
                        "caption_format": "webvtt",
                        "is_manual": True,
                        "url": "https://subs/zh-manual",
                    },
                ]
            },
        },
    }
    router_data = {
        "loaderData": {"note_(id)/page": {"videoInfoRes": {"item_list": [item]}}}
    }
    html = f'<script>window._ROUTER_DATA = {json.dumps(router_data)}</script>'
    monkeypatch.setattr(douyin, "_direct_html", lambda url, timeout=30: html)
    requested = []

    class Opener:
        def open(self, req, timeout):
            requested.append((req.full_url, timeout))
            if req.full_url != "https://subs/zh-manual":
                raise AssertionError(f"不应请求字幕：{req.full_url}")
            return Response("WEBVTT\n\n00:00:00.000 --> 00:00:10.000\n完整人工字幕")

    monkeypatch.setattr(douyin, "make_opener", lambda: Opener())

    manifest = douyin.fetch(
        "https://www.douyin.com/video/7000000000000000003", work_root, probe_only=True
    )

    assert manifest.subtitle_probe.status == "usable"
    assert [url for url, _ in requested] == ["https://subs/zh-manual"]
    assert 0 < requested[0][1] <= 30


def test_douyin_probe_uses_browser_path_and_shared_remaining_budget(
    monkeypatch, work_root
):
    item = {
        "aweme_id": "7000000000000000003",
        "desc": "浏览器探测样本",
        "video": {
            "duration": 10000,
            "cla_info": {
                "caption_infos": [
                    {
                        "lang": "zh-CN",
                        "caption_format": "webvtt",
                        "is_manual": True,
                        "url": "https://subs/manual",
                    }
                ]
            },
        },
    }
    router_data = {
        "loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [item]}}}
    }
    html = f'<script>window._ROUTER_DATA = {json.dumps(router_data)}</script>'
    used = []

    class FakeBudget:
        seconds = 30
        elapsed_ms = 15000

        def __init__(self):
            self.values = iter([30, 25, 20, 15])

        def remaining(self):
            value = next(self.values)
            used.append(("budget", value))
            return value

    monkeypatch.setattr(douyin, "SubtitleProbeBudget", FakeBudget)
    monkeypatch.setattr(
        douyin,
        "_direct_html",
        lambda _url, timeout=30: used.append(("direct", timeout)) or "",
    )

    def fake_cookie_jar(_url, workdir, timeout_ms=30000):
        used.append(("browser", timeout_ms))
        cookie = workdir / "cookies.txt"
        cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        return cookie

    monkeypatch.setattr(
        douyin.browser_session, "anonymous_cookie_jar", fake_cookie_jar
    )

    class Opener:
        def open(self, req, timeout):
            used.append(("open", req.full_url, timeout))
            if req.full_url == "https://subs/manual":
                return Response(
                    "WEBVTT\n\n00:00:00.000 --> 00:00:10.000\n完整人工字幕"
                )
            return Response(html)

    monkeypatch.setattr(douyin, "cookie_opener", lambda _cookie: Opener())

    manifest = douyin.fetch(
        "https://www.douyin.com/video/7000000000000000003",
        work_root,
        probe_only=True,
    )

    assert manifest.subtitle_probe.status == "usable"
    assert ("direct", 30) in used
    assert ("browser", 25000) in used
    assert ("open", manifest.canonical_url, 20) in used
    assert ("open", "https://subs/manual", 15) in used

    normal_workdir = work_root / "normal"
    normal_workdir.mkdir()
    normal = douyin.fetch(
        "https://www.douyin.com/video/7000000000000000003",
        normal_workdir,
        probe_only=False,
    )
    assert normal.subtitle_probe.status == manifest.subtitle_probe.status == "usable"


def test_douyin_probe_browser_failure_returns_asr_decision(monkeypatch, work_root):
    from omr.model import OMRError

    monkeypatch.setattr(douyin, "_direct_html", lambda _url, timeout=30: "")
    monkeypatch.setattr(
        douyin.browser_session,
        "anonymous_cookie_jar",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OMRError("匿名浏览器访问失败：timeout", exit_code=4)
        ),
    )

    manifest = douyin.fetch(
        "https://www.douyin.com/video/7000000000000000003",
        work_root,
        probe_only=True,
    )

    assert manifest.subtitle_probe.status == "inaccessible"
    assert "timeout" in manifest.subtitle_probe.reason

    normal = douyin.fetch(
        "https://www.douyin.com/video/7000000000000000003",
        work_root,
        probe_only=False,
    )
    assert normal.subtitle_probe.status == "inaccessible"
    assert "timeout" in normal.subtitle_probe.reason


def test_anonymous_browser_launch_and_navigation_share_timeout(
    monkeypatch, work_root
):
    from omr import browser_session

    used = {}

    class Page:
        def goto(self, _url, wait_until, timeout):
            used["goto"] = (wait_until, timeout)

    class Context:
        def new_page(self):
            return Page()

        def cookies(self):
            return []

    class Browser:
        def new_context(self):
            return Context()

        def close(self):
            pass

    class Chromium:
        def launch(self, headless, timeout=None):
            used["launch"] = (headless, timeout)
            return Browser()

    class Playwright:
        chromium = Chromium()

        def stop(self):
            pass

    ticks = iter([100.0, 105.0, 110.0])
    monkeypatch.setattr(browser_session, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(browser_session, "_chromium", lambda: Playwright())

    cookies = browser_session._collect_cookies(
        "https://www.douyin.com/", timeout_ms=30000
    )

    assert cookies == []
    assert used["launch"] == (True, 25000)
    assert used["goto"] == ("domcontentloaded", 20000)


def test_anonymous_browser_driver_is_bounded_by_parent_timeout(
    monkeypatch, work_root
):
    from omr import browser_session
    from omr.model import OMRError

    def timeout(*_args, **kwargs):
        assert kwargs["timeout"] == 30
        raise subprocess.TimeoutExpired("browser-runner", 30)

    monkeypatch.setattr(browser_session.subprocess, "run", timeout)

    with pytest.raises(OMRError, match="共享字幕探测预算"):
        browser_session.anonymous_cookie_jar(
            "https://www.douyin.com/", work_root, timeout_ms=30000
        )


def test_anonymous_browser_runner_returns_private_cookie_file(
    monkeypatch, work_root
):
    from omr import browser_session

    payload = {
        "cookies": [
            {
                "name": "ttwid",
                "value": "value",
                "domain": ".douyin.com",
            }
        ]
    }

    def success(argv, **kwargs):
        assert argv[1] == str(browser_session.BROWSER_RUNNER)
        assert kwargs["timeout"] == 30
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps(payload), stderr=""
        )

    monkeypatch.setattr(browser_session.subprocess, "run", success)

    cookie = browser_session.anonymous_cookie_jar(
        "https://www.douyin.com/", work_root, timeout_ms=30000
    )

    assert "ttwid\tvalue" in cookie.read_text(encoding="utf-8")
    assert cookie.stat().st_mode & 0o777 == 0o600


def test_bilibili_null_caption_text_returns_invalid_probe(monkeypatch, work_root):
    monkeypatch.setattr(bilibili, "_get_json", lambda url, timeout=30: bilibili_view())

    def fake_fetch_text(url, timeout=30, **_kwargs):
        if url.startswith(bilibili.PLAYER_API):
            return json.dumps(
                {
                    "code": 0,
                    "data": {
                        "subtitle": {
                            "subtitles": [
                                {
                                    "lan": "zh-CN",
                                    "ai_type": 0,
                                    "subtitle_url": "https://subs/damaged",
                                }
                            ]
                        }
                    },
                }
            )
        return json.dumps(
            {"body": [{"from": 0, "to": 10, "content": None}]}
        )

    monkeypatch.setattr(bilibili, "fetch_text", fake_fetch_text)

    manifest = bilibili.fetch(
        "https://www.bilibili.com/video/BV1sample000",
        work_root,
        probe_only=True,
    )

    assert manifest.subtitle_probe.status == "invalid"
    assert "字幕文本为空" in manifest.subtitle_probe.reason

    monkeypatch.setattr(
        pipeline.media,
        "download_media",
        lambda _url, dest, **_kwargs: dest.write_bytes(b"media"),
    )
    monkeypatch.setattr(
        pipeline.media,
        "extract_audio",
        lambda _source, dest: dest.write_bytes(b"audio"),
    )
    monkeypatch.setattr(
        pipeline.media,
        "transcribe_audio",
        lambda *_args, **_kwargs: [
            {"start": 0, "end": 1, "text": "ASR 正文"}
        ],
    )
    pipeline.process(manifest, work_root, work_root / "artifacts")

    from omr.render import render_markdown

    markdown = render_markdown(manifest)
    assert "ASR 正文" in markdown
    assert "] None" not in markdown


def test_bilibili_non_object_caption_cue_is_ignored(monkeypatch, work_root):
    monkeypatch.setattr(
        bilibili, "_get_json", lambda url, timeout=30: bilibili_view()
    )

    def fake_fetch_text(url, timeout=30, **_kwargs):
        if url.startswith(bilibili.PLAYER_API):
            return json.dumps(
                {
                    "code": 0,
                    "data": {
                        "subtitle": {
                            "subtitles": [
                                {
                                    "lan": "zh-CN",
                                    "ai_type": 0,
                                    "subtitle_url": "https://subs/mixed",
                                }
                            ]
                        }
                    },
                }
            )
        return json.dumps(
            {
                "body": [
                    None,
                    {"from": 0, "to": 10, "content": "完整正文"},
                ]
            }
        )

    monkeypatch.setattr(bilibili, "fetch_text", fake_fetch_text)

    manifest = bilibili.fetch(
        "https://www.bilibili.com/video/BV1sample000",
        work_root,
        probe_only=True,
    )

    assert manifest.subtitle_probe.status == "usable"
    assert [cue.text for cue in manifest.subtitle_tracks[0].cues] == ["完整正文"]


def test_webvtt_cue_identifier_is_not_included_in_text():
    cues = parse_webvtt(
        "WEBVTT\n\ncue-id\n00:00:00.000 --> 00:00:01.000\n正文\n"
    )

    assert [cue.text for cue in cues] == ["正文"]


@pytest.mark.parametrize("identifier", [
    "WEBVTT", "STYLE", "REGION", "00:09.000 -> 00:10.000", "9.000 10.000",
])
def test_cr01_webvtt_cue_identifier(identifier):
    cue, = parse_webvtt(
        f"WEBVTT\n\n{identifier}\n00:00:00.000 --> 00:00:04.000\n完整正文\n"
    )
    assert (cue.start, cue.end, cue.text) == (0, 4, "完整正文")


@pytest.mark.parametrize("sep", [",", "."])
@pytest.mark.parametrize("vtt_metadata", [False, True])
def test_cr01_fraction(sep, vtt_metadata):
    prefix = "1"
    settings = ""
    if vtt_metadata:
        prefix = (
            "WEBVTT\nKind: captions\n\n"
            "NOTE ignore timing inside comments\n00:00 --> 00:09\ncomment\n\n"
            "STYLE\n::cue { color: lime }\n\n"
            "cue-id"
        )
        settings = " align:start"
    cue, = parse_webvtt(
        f"{prefix}\n00:00:01{sep}125 --> 00:00:04{sep}875{settings}\n甲乙\n丙丁"
    )
    assert (cue.start, cue.end, cue.text) == (1.125, 4.875, "甲乙 丙丁")


@pytest.mark.parametrize("timing", [
    "00:09,000 --> 00:00:10,00x",
    "00:09.000 --> 00:00:10.000align:start",
    "00:09.000 --> 00:00:10.000 trailing",
    "00:09.000 -->",
    "--> 00:10.000",
    "00:60.000 --> 01:01.000",
    "00:60:01 --> 01:01:02",
    "00:09.000 --> inf",
    "00:09,000 -> 00:10,000",
    "00:09.000 -- > 00:10.000",
    "9.000 -> 10.000",
    "00:09.000 00:10.000",
    "00:09.000, 00:10.000",
    "00:09.000 to 00:10.000",
])
def test_cr01_bad_tail(timing):
    good = "00:00.000 --> 00:09.000\n合格前段\n\n"
    with pytest.raises(ValueError):
        parse_webvtt(good + timing + "\n坏段")


def test_cr01_timing_position():
    cues = parse_webvtt(
        "ignored\nsecond line\n00:01 --> 00:05\nignored\n\n"
        "1 --> 4,875\n甲乙\n正文有 --> 符号"
    )
    assert [(cue.start, cue.end, cue.text) for cue in cues] == [
        (1, 4.875, "甲乙 正文有 --> 符号")
    ]


@pytest.mark.parametrize(
    "duration, caption, interval, status, decision, asr_calls",
    [
        (4, "00:00:01,000 --> 00:00:04,000\n合格正文", (1, 4), "invalid", "use_asr", 1),
        (4, "00:00:01.000 --> 00:00:04.000\n合格正文", (1, 4), "invalid", "use_asr", 1),
        (
            10,
            "00:00.000 --> 00:09.000\n合格前段\n\n00:09,000 --> 00:00:10,00x\n坏段",
            None,
            "invalid",
            "use_asr",
            1,
        ),
        (
            10,
            "1\n00:00:00,000 --> 00:00:09,000\n合格前段\n\n2\n00:00:09,000 -> 00:00:10,000\n坏段",
            None,
            "invalid",
            "use_asr",
            1,
        ),
        (4, "00:00:00.000 --> 00:00:04.000\n合格正文", (0, 4), "usable", "use_subtitle", 0),
        (10, b"Content-Length: 72\r\n\r\n" + "0 --> 9\n合格前段\n\n".encode(),
         None, "inaccessible", "use_asr", 1),
        (10, b"Content-Range: bytes 0-21/72\r\n\r\n" + "0 --> 9\n合格前段\n\n".encode(),
         None, "inaccessible", "use_asr", 1),
    ],
)
def test_cr01_source(
    monkeypatch, work_root, capsys, duration, caption, interval, status, decision, asr_calls
):
    import read
    from omr import browser_session, media
    from test_video_pipeline import calls, make_fakes

    item = {
        "aweme_id": "7000000000000000003",
        "desc": "探测样本",
        "video": {
            "duration": duration * 1000,
            "cla_info": {
                "caption_infos": [
                    {"lang": "zh-CN", "caption_format": "webvtt", "url": "https://subs/zh"}
                ]
            },
        },
    }
    router = {"loaderData": {"note_(id)/page": {"videoInfoRes": {"item_list": [item]}}}}
    html = f'<script>window._ROUTER_DATA = {json.dumps(router)}</script>'
    monkeypatch.setattr(douyin, "_direct_html", lambda url, timeout=30: html)

    class Opener:
        def open(self, req, timeout):
            assert req.full_url == "https://subs/zh"
            return http_response(caption) if isinstance(caption, bytes) else Response(caption)

    monkeypatch.setattr(douyin, "make_opener", Opener)
    tracks, probe = douyin._load_caption_tracks(item, duration=duration)
    assert probe.status == status
    if interval is None:
        assert tracks == []
    else:
        assert [(cue.start, cue.end) for cue in tracks[0].cues] == [interval]
        if status == "invalid":
            assert "75%" in probe.reason

    cookie_files = []

    def anonymous_cookie_jar(_url, workdir):
        cookie = workdir / "controlled-cookies.txt"
        cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        cookie_files.append(cookie)
        return cookie

    monkeypatch.setattr(browser_session, "anonymous_cookie_jar", anonymous_cookie_jar)
    monkeypatch.chdir(work_root)
    monkeypatch.delenv("OMR_FIXTURE", raising=False)
    bindir = make_fakes(work_root)
    monkeypatch.setenv("PATH", str(bindir), prepend=os.pathsep)
    monkeypatch.setenv("OMR_WHISPER_BIN", str(bindir / "fake-whisper"))
    monkeypatch.setenv("OMR_OCR_BIN", str(bindir / "fake-ocr"))
    monkeypatch.setenv("OMR_CALLLOG", str(work_root / "calls.log"))
    transcribe = Mock(wraps=media.transcribe_audio)
    monkeypatch.setattr(media, "transcribe_audio", transcribe)
    url = "https://www.douyin.com/video/7000000000000000003"

    assert read.main([url, "--probe-only"]) == 0
    probe_json = json.loads(capsys.readouterr().out)
    assert probe_json["status"] == status
    assert probe_json["decision"] == decision
    assert probe_json["reason"] == probe.reason
    assert probe_json["elapsed_ms"] >= 0
    assert transcribe.call_count == 0
    assert not calls(work_root)
    assert not cookie_files

    assert read.main([url]) == 0
    result_json = json.loads(capsys.readouterr().out)
    expected_path = pipeline.ASR_LABEL if asr_calls else tracks[0].label()
    assert result_json["processing_path"] == expected_path
    assert result_json["review_required"] == bool(asr_calls)
    assert transcribe.call_count == asr_calls
    assert len(cookie_files) == asr_calls
    assert all(not cookie.exists() for cookie in cookie_files)
    if interval is None:
        markdown = Path(result_json["result_path"]).read_text(encoding="utf-8")
        assert "合格前段" not in markdown


def test_render_state_is_bounded_by_parent_timeout(monkeypatch):
    from omr import browser_session
    from omr.model import OMRError

    def timeout(*_args, **kwargs):
        assert kwargs["timeout"] == 30
        raise subprocess.TimeoutExpired("browser-runner", 30)

    monkeypatch.setattr(browser_session.subprocess, "run", timeout)

    with pytest.raises(OMRError, match="浏览器渲染超过 30 秒预算"):
        browser_session.render_state(
            "https://www.xiaohongshu.com/", "() => null", timeout_ms=30000
        )


def test_bilibili_short_link_expansion_shares_probe_budget(monkeypatch, work_root):
    budget = SubtitleProbeBudget(30, clock=lambda: 100.0)
    remaining = iter([20.0, 10.0])
    monkeypatch.setattr(budget, "remaining", lambda: next(remaining))
    monkeypatch.setattr(bilibili, "SubtitleProbeBudget", lambda: budget)
    used = {}

    def resolve(_url, timeout):
        used["short"] = timeout
        return "https://www.bilibili.com/video/BV1sample000"

    def get_json(_url, timeout=30):
        used["view"] = timeout
        return bilibili_view()

    monkeypatch.setattr(bilibili, "resolve_short_link", resolve)
    monkeypatch.setattr(bilibili, "_get_json", get_json)
    monkeypatch.setattr(
        bilibili,
        "_probe_subtitle_tracks",
        lambda *_args, **_kwargs: ([], bilibili.SubtitleProbe(status="absent")),
    )

    bilibili.fetch("https://b23.tv/abcDEF0", work_root, probe_only=True)

    assert used == {"short": 20.0, "view": 10.0}


def test_bilibili_media_sources_keep_best_and_bounded_review_video(monkeypatch):
    monkeypatch.setattr(
        bilibili,
        "_get_json",
        lambda _url: {
            "data": {
                "dash": {
                    "audio": [
                        {"bandwidth": 128_000, "baseUrl": "https://cdn/audio.m4s"}
                    ],
                    "video": [
                        {
                            "height": 720,
                            "bandwidth": 3_000_000,
                            "baseUrl": "https://cdn/720p.m4s",
                        },
                        {
                            "height": 480,
                            "bandwidth": 2_000_000,
                            "baseUrl": "https://cdn/480p.m4s",
                        },
                        {
                            "height": 360,
                            "bandwidth": 800_000,
                            "baseUrl": "https://cdn/360p.m4s",
                        },
                    ],
                }
            }
        },
    )

    sources = bilibili._resolve_media_sources("BV1sample000", 123)

    assert sources.video == "https://cdn/720p.m4s"
    assert sources.review_video == "https://cdn/480p.m4s"


def test_bilibili_subtitle_failure_falls_back_to_asr(monkeypatch, work_root):
    monkeypatch.setattr(bilibili, "_get_json", lambda url, timeout=30: bilibili_view())
    attempts = []

    def unavailable(*args, **kwargs):
        attempts.append(args[0])
        raise TimeoutError("字幕接口超时")

    monkeypatch.setattr(bilibili, "fetch_text", unavailable)
    monkeypatch.setattr(bilibili, "_resolve_media_sources", lambda *args: MediaSources())
    manifest = bilibili.fetch(
        "https://www.bilibili.com/video/BV1sample000", work_root
    )
    assert len(attempts) == 2
    assert manifest.subtitle_probe.status == "inaccessible"

    monkeypatch.setattr(
        pipeline.media,
        "download_media",
        lambda url, dest, mode, cookies=None: dest.write_bytes(b"media"),
    )
    monkeypatch.setattr(
        pipeline.media, "extract_audio", lambda source, dest: dest.write_bytes(b"audio")
    )
    monkeypatch.setattr(
        pipeline.media,
        "transcribe_audio",
        lambda audio, model, **kwargs: [{"start": 0, "end": 5, "text": "ASR 正文"}],
    )

    pipeline.process(manifest, work_root, work_root / "artifacts")

    assert manifest.processing_path == "语音转写（ASR）"
    assert manifest.subtitle_tracks[0].cues[0].text == "ASR 正文"


def test_probe_only_outputs_json_without_media_or_asr(work_root):
    fixture = work_root / "subtitle.json"
    fixture.write_text(
        json.dumps(
            {
                "platform": "bilibili",
                "original_url": "https://www.bilibili.com/video/BV1sample00",
                "canonical_url": "https://www.bilibili.com/video/BV1sample00",
                "content_type": "video",
                "title": "探测样本",
                "duration": 10,
                "subtitle_tracks": [
                    {
                        "language": "zh-CN",
                        "kind": "manual",
                        "cues": [{"start": 0, "end": 10, "text": "完整字幕"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    calllog = work_root / "calls.log"
    env = dict(os.environ)
    env["OMR_FIXTURE"] = str(fixture)
    env["OMR_CALLLOG"] = str(calllog)

    result = subprocess.run(
        [
            sys.executable,
            str(ENTRY),
            "https://www.bilibili.com/video/BV1sample00",
            "--probe-only",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=work_root,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "decision": "use_subtitle",
        "status": "usable",
        "reason": "字幕已下载并通过质量检查",
        "elapsed_ms": 0,
    }
    assert not calllog.exists()
    assert list(work_root.glob("*.md")) == []

    data = json.loads(fixture.read_text(encoding="utf-8"))
    data["subtitle_tracks"] = []
    fixture.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(ENTRY),
            "https://www.bilibili.com/video/BV1sample00",
            "--probe-only",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=work_root,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["decision"] == "use_asr"
    assert json.loads(result.stdout)["status"] == "absent"
    assert not (work_root / ".media").exists()


_CR07_URL = "https://www.bilibili.com/video/BV1sample000?p=2"
_CR07_FIRST = "https://subs/first"
_CR07_CUE = {"from": 0, "to": 10, "content": "登录正文"}
_CR07_BODY = {"body": [None, {"content": " "}, _CR07_CUE]}
_CR07_CANDIDATES = [
    {"lan": "en", "subtitle_url": "https://subs/second"},
    {"lan": "zh", "subtitle_url": "//subs/first"},
]


def _cr07_player(subtitles, login=0, **identity):
    return {"code": 0, "data": {
        "need_login_subtitle": login, "subtitle": {"subtitles": subtitles},
        **identity,
    }}


@pytest.fixture
def cr07_entry(monkeypatch, work_root):
    import read
    from omr import media
    from test_video_pipeline import make_fakes

    monkeypatch.chdir(work_root)
    monkeypatch.delenv("OMR_FIXTURE", raising=False)
    bindir = make_fakes(work_root)
    monkeypatch.setenv("PATH", str(bindir), prepend=os.pathsep)
    monkeypatch.setenv("OMR_CALLLOG", str(work_root / "calls.log"))
    transcribe = Mock(return_value=[{"start": 0, "end": 10, "text": "转写内容"}])
    downloader = Mock(wraps=media.download_media)
    direct = Mock(side_effect=AssertionError("没有直连音轨"))
    monkeypatch.setattr(media, "transcribe_audio", transcribe)
    monkeypatch.setattr(media, "download_media", downloader)
    monkeypatch.setattr(media, "download_direct", direct)
    view = bilibili_view()
    view["data"].update(title="登录样本（该视频需要登录后观看）", duration=90, pages=[
        {"cid": 111, "duration": 90},
        {"cid": 222, "duration": 10},
    ])
    responses = {bilibili.VIEW_API: view, bilibili.PLAYURL_API: {"code": 0}}
    requests = []

    def open_response(req, timeout):
        url = req.full_url
        requests.append((url, timeout))
        value = responses[url.split("?")[0]]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, bytes):
            return http_response(value)
        return Response(value() if callable(value) else json.dumps(value))

    opener = Mock()
    opener.open.side_effect = open_response
    monkeypatch.setattr(platform_http, "build_opener", lambda: opener)
    return read.main, responses, requests, transcribe, downloader, direct


@pytest.mark.parametrize(
    "player, body, fetch_body, status, reason",
    [
        (_cr07_player([]), None, False, "absent", "没有返回"),
        (_cr07_player([], 1), None, False, "inaccessible", "仅字幕"),
        ({"code": -1, "message": "普通错误"}, None, False, "inaccessible", "普通错误"),
        ({"code": -1, "message": "部分视频需要登录后观看"}, None, False, "inaccessible", "部分视频"),
        (TimeoutError("超时"), None, False, "inaccessible", "超时"),
        (b"Transfer-Encoding: chunked\r\n\r\n5\r\n{}", None, False, "inaccessible", "响应读取中断"),
        (b"Content-Length: 8\r\n\r\n{}", None, False, "inaccessible", "响应读取中断"),
        (lambda: "{", None, False, "invalid", "无法解析"),
        (None, None, False, "invalid", "格式"),
        ({}, None, False, "invalid", "格式"),
        ({"code": False}, None, False, "invalid", "格式"),
        ({"code": "0"}, None, False, "invalid", "格式"),
        ({"code": 0, "data": {"subtitle": []}}, None, False, "invalid", "格式"),
        (_cr07_player(_CR07_CANDIDATES, bvid="BV1wrong000"),
         None, False, "invalid", "与请求不匹配"),
        *[
            (_cr07_player(_CR07_CANDIDATES, **identity), None, False, "invalid", "与请求不匹配")
            for identity in [{"cid": "111"}, {"cid": " 111 "}, {"page_no": 1},
                             {"page_no": " 01 ", "cid": 222}]
        ],
        (_cr07_player([None, {"subtitle_url": " "}, {"subtitle_url": 7},
                       {"lan": 7, "subtitle_url": "//subs/first"}]),
         None, False, "invalid", "格式"),
        *[
            (_cr07_player(_CR07_CANDIDATES), bad, True, "invalid", "格式")
            for bad in [lambda: "{", None, [], {}, {"body": {}}, *[
                {"body": [_CR07_CUE, {"to": 10, "content": "损坏尾段", **value}]}
                for value in [{}, {"from": True}, {"from": 10**350},
                              {"from": "NaN"}, {"from": "inf"}]
            ]]
        ],
        (_cr07_player(_CR07_CANDIDATES), {"body": [{}]}, True, "invalid", "字幕文本为空"),
        (_cr07_player(_CR07_CANDIDATES), b'Transfer-Encoding: chunked\r\n\r\n10\r\n{"body": [',
         True, "inaccessible", "响应读取中断"),
        (_cr07_player(_CR07_CANDIDATES),
         {"body": [{**_CR07_CUE, "to": 4}]}, True, "invalid", "40%"),
        (_cr07_player([None, {"subtitle_url": " "}, *_CR07_CANDIDATES],
                      bvid="BV1sample000", cid=" 222 ", page_no="02"),
         _CR07_BODY, True, "usable", "通过质量检查"),
    ],
)
def test_cr07_response(cr07_entry, capsys, player, body, fetch_body, status, reason):
    from test_video_pipeline import calls

    main, responses, requests, transcribe, downloader, direct = cr07_entry
    responses.update({bilibili.PLAYER_API: player, _CR07_FIRST: body})
    player_url = f"{bilibili.PLAYER_API}?bvid=BV1sample000&cid=222"
    expected = [f"{bilibili.VIEW_API}?bvid=BV1sample000", player_url]
    if isinstance(player, (TimeoutError, bytes)):
        expected.append(player_url)
    if fetch_body:
        expected.append(_CR07_FIRST)
        if isinstance(body, bytes):
            expected.append(_CR07_FIRST)

    assert main([_CR07_URL, "--probe-only"]) == 0
    decision = json.loads(capsys.readouterr().out)
    assert (decision["status"], decision["decision"]) == (
        status, "use_subtitle" if status == "usable" else "use_asr",
    )
    assert reason in decision["reason"]
    assert [url for url, _ in requests] == expected
    assert all(0 < timeout <= 30 for _, timeout in requests)
    assert not transcribe.called and not downloader.called and not direct.called
    requests.clear()

    assert main([_CR07_URL]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [url for url, _ in requests] == [
        *expected, f"{bilibili.PLAYURL_API}?bvid=BV1sample000&cid=222&fnval=16&qn=64",
    ]
    assert all(0 < timeout <= 30 for _, timeout in requests)
    asr_calls = int(status != "usable")
    assert transcribe.call_count == downloader.call_count == asr_calls
    assert not direct.called
    assert sum(line.startswith("yt-dlp ") for line in calls(Path.cwd())) == asr_calls
    assert (result["processing_path"] == pipeline.ASR_LABEL) == bool(asr_calls)
    markdown = Path(result["result_path"]).read_text(encoding="utf-8")
    assert ("转写内容" if asr_calls else "登录正文") in markdown
    if status in {"invalid", "inaccessible"}:
        assert decision["reason"] in markdown


@pytest.mark.parametrize("probe_only", [False, True])
@pytest.mark.parametrize("identity", ["bvid", "page"])
def test_cr07_view_identity_mismatch(cr07_entry, capsys, probe_only, identity):
    main, responses, requests, transcribe, downloader, direct = cr07_entry
    view = responses[bilibili.VIEW_API]["data"]
    if identity == "bvid":
        view["bvid"] = "BV1wrong000"
    else:
        view["bvid"] = "BV1sample000"
        view["pages"][1]["page"] = 1

    assert main([_CR07_URL, *(["--probe-only"] if probe_only else [])]) == 4
    captured = capsys.readouterr()
    assert not captured.out
    error = json.loads(captured.err)
    assert error["stage"] == ("probing" if probe_only else "fetching")
    assert "与请求不匹配" in error["error"]
    assert [url for url, _ in requests] == [f"{bilibili.VIEW_API}?bvid=BV1sample000"]
    assert not transcribe.called and not downloader.called and not direct.called


@pytest.mark.parametrize("valid_body", [False, True])
def test_cr07_login_with_url(cr07_entry, capsys, valid_body):
    main, responses, requests, *_ = cr07_entry
    responses.update({
        bilibili.PLAYER_API: {
            **_cr07_player(_CR07_CANDIDATES, 1),
            "message": "提示：该视频的字幕需要登录后观看",
        },
        _CR07_FIRST: _CR07_BODY if valid_body else None,
    })
    assert main([_CR07_URL, "--probe-only"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == (
        "usable" if valid_body else "invalid"
    )
    assert [url for url, _ in requests if url.startswith("https://subs/")] == [
        _CR07_FIRST,
    ]


@pytest.mark.parametrize("probe_only, endpoint", [
    (probe_only, endpoint)
    for probe_only in [False, True]
    for endpoint in [bilibili.VIEW_API, bilibili.PLAYER_API, _CR07_FIRST, bilibili.PLAYURL_API]
    if not (probe_only and endpoint == bilibili.PLAYURL_API)
])
@pytest.mark.parametrize("signal", [
    "exception", "login", "login_with_suffix", "login_with_prompt",
    "region", "private", "captcha", "ordinary", "http_denied",
])
def test_cr07_restricted(cr07_entry, capsys, probe_only, endpoint, signal):
    from omr.model import AccessRestrictedError, OMRError

    main, responses, requests, transcribe, downloader, direct = cr07_entry
    responses.update({
        bilibili.PLAYER_API: _cr07_player(_CR07_CANDIDATES),
        _CR07_FIRST: _CR07_BODY,
    })
    responses[endpoint] = {
        "exception": AccessRestrictedError("视频受限", exit_code=4),
        "http_denied": HTTPError(endpoint, 403, "Forbidden", {},
                                 BytesIO('{"message":"该视频需要登录后观看"}'.encode())),
        "login": {"code": -1, "message": "该视频需要登录后观看"},
        "login_with_suffix": {"code": -1, "message": "该视频需要登录后观看，请先完成账号登录。"},
        "login_with_prompt": {"code": -1, "message": "提示：当前视频需要登录后观看（请先登录）"},
        "region": {"code": -1, "message": "该视频仅限中国大陆地区观看"},
        "private": {"code": -1, "message": "该视频为私密视频"},
        "captcha": {"code": -1, "message": "该视频需要验证码后观看"},
        "ordinary": OMRError("普通错误", exit_code=4),
    }[signal]
    rc = main([_CR07_URL, *(["--probe-only"] if probe_only else [])])
    captured = capsys.readouterr()
    if signal == "ordinary":
        assert rc == 0
        if probe_only:
            assert json.loads(captured.out)["status"] == "inaccessible"
        return
    assert rc == 4
    error = json.loads(captured.err)
    assert error["stage"] == ("probing" if probe_only else "fetching")
    assert requests[-1][0].split("?")[0] == endpoint
    assert not captured.out
    assert not direct.called and not downloader.called and not transcribe.called


@pytest.mark.parametrize("endpoint", [bilibili.PLAYER_API, _CR07_FIRST])
@pytest.mark.parametrize("code, body, expected", [
    (403, b'{"message":"Forbidden"}', "inaccessible"),
    (412, b"<html>blocked</html>", "inaccessible"),
    (200, b"<html>blocked</html>", "invalid"),
    (503, b"busy", "inaccessible"),
    (503, '{"message":"该视频为私密视频"}'.encode(), "error"),
])
def test_cr07_curl_final_status(cr07_entry, monkeypatch, capsys, endpoint, code, body, expected):
    main, responses, requests, *_ = cr07_entry
    responses[bilibili.PLAYER_API] = _cr07_player(_CR07_CANDIDATES)
    responses[endpoint] = HTTPError(endpoint, 412, "blocked", {}, None)
    monkeypatch.setattr(platform_http.shutil, "which", lambda name: name)
    curl = Mock(return_value=subprocess.CompletedProcess(
        [], 0, body + f"\n{code}".encode(), b"{}"
    ))
    monkeypatch.setattr(platform_http.subprocess, "run", curl)
    rc = main([_CR07_URL, "--probe-only"])
    captured = capsys.readouterr()
    assert curl.call_count == (2 if code == 503 and expected == "inaccessible" else 1)
    assert requests[-1][0].startswith(endpoint)
    if expected == "error":
        assert rc == 4 and "私密视频" in captured.err
    else:
        result = json.loads(captured.out)
        assert rc == 0 and result["status"] == expected
        assert result["decision"] == "use_asr"
        if expected == "inaccessible":
            assert str(code) in result["reason"]


@pytest.mark.parametrize("code", [412, 503])
def test_cr07_restriction_precedes_retry(cr07_entry, monkeypatch, capsys, code):
    main, responses, requests, *_ = cr07_entry
    monkeypatch.setattr(platform_http, "_curl_text", Mock(side_effect=AssertionError))
    body = BytesIO('{"message":"该视频为私密视频"}'.encode())
    responses[bilibili.PLAYER_API] = HTTPError(bilibili.PLAYER_API, code, "error", {}, body)
    assert main([_CR07_URL, "--probe-only"]) == 4
    assert "私密视频" in capsys.readouterr().err
    assert len(requests) == 2


@pytest.mark.parametrize("wire", [
    b"\r\nnot JSON",
    b"\r\n" + '{"message":"仅字幕需要登录"}'.encode(),
    b"Content-Length: 200\r\n\r\n" + '{"message":"该视频为私密视频"}'.encode(),
])
def test_cr07_unconfirmed_error_keeps_http_status(cr07_entry, capsys, wire):
    main, responses, requests, *_ = cr07_entry
    responses[bilibili.PLAYER_API] = HTTPError(
        bilibili.PLAYER_API, 403, "Forbidden", {}, http_response(wire)
    )
    assert main([_CR07_URL, "--probe-only"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "inaccessible" and "403" in result["reason"]
    assert len(requests) == 2


def test_cr07_body_timeout_exhausts_shared_budget(cr07_entry, monkeypatch, capsys):
    main, responses, requests, *_ = cr07_entry
    now = [0]
    monkeypatch.setattr(
        bilibili, "SubtitleProbeBudget", lambda: SubtitleProbeBudget(clock=lambda: now[0])
    )

    view = responses[bilibili.VIEW_API]

    def view_response():
        now[0] += 10
        return json.dumps(view)

    def player_response():
        now[0] += 10
        return json.dumps(_cr07_player(_CR07_CANDIDATES))

    def body_response():
        now[0] += 10
        raise TimeoutError("正文超时")

    responses.update({
        bilibili.VIEW_API: view_response,
        bilibili.PLAYER_API: player_response,
        _CR07_FIRST: body_response,
    })
    assert main([_CR07_URL, "--probe-only"]) == 0
    decision = json.loads(capsys.readouterr().out)
    assert (decision["status"], decision["decision"]) == ("inaccessible", "use_asr")
    assert "30 秒总预算" in decision["reason"]
    assert [(url.split("?")[0], timeout) for url, timeout in requests] == [
        (bilibili.VIEW_API, 30), (bilibili.PLAYER_API, 20), (_CR07_FIRST, 10),
    ]
