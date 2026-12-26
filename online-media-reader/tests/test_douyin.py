# -*- coding: utf-8 -*-
"""Ticket 03：抖音 URL 规范化、匿名 Cookie 格式与权限、摘要分离和失败关闭。

外部命令边界用假可执行文件替换；不访问真实网络。
"""

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from urllib.request import HTTPCookieProcessor

import pytest

MODULE_DIR = Path(__file__).resolve().parent.parent / "skills" / "online-media-reader"
SCRIPTS = MODULE_DIR / "scripts"
ENTRY = SCRIPTS / "read.py"

sys.path.insert(0, str(SCRIPTS))

from omr.adapters import douyin as douyin_adapter  # noqa: E402
from omr.model import OMRError  # noqa: E402
from test_video_pipeline import make_fakes, run_entry, calls  # noqa: E402


NO_SUBTITLE_FIXTURE = {
    "platform": "douyin",
    "original_url": "https://www.douyin.com/video/7000000000000000001",
    "canonical_url": "https://www.douyin.com/video/7000000000000000001",
    "content_type": "video",
    "title": "固定样本：抖音无字幕视频",
    "author": "示例作者",
    "published_at": "2026-08-10",
    "duration": 10,
    "subtitle_tracks": [],
    "media_items": [],
    "image_items": [],
    "summary": "AI 生成的章节要点摘要",
}

SUMMARY_FIXTURE = {
    "platform": "douyin",
    "original_url": "https://www.douyin.com/video/7000000000000000002",
    "canonical_url": "https://www.douyin.com/video/7000000000000000002",
    "content_type": "video",
    "title": "固定样本：带 AI 摘要视频",
    "author": "示例作者",
    "published_at": "2026-08-11",
    "duration": 10,
    "subtitle_tracks": [
        {
            "language": "zh-CN",
            "kind": "manual",
            "cues": [{"start": 0.0, "end": 10.0, "text": "人工字幕正文内容。"}],
        }
    ],
    "media_items": [],
    "image_items": [],
    "summary": "AI 生成的章节要点摘要",
}


def test_both_url_forms_resolve_to_same_video():
    detail = douyin_adapter.normalize_url("https://www.douyin.com/video/7000000000000000001")
    modal = douyin_adapter.normalize_url(
        "https://www.douyin.com/user/profile/MS4wLjABAAAA?modal_id=7000000000000000001"
    )
    assert detail == modal == ("7000000000000000001", "https://www.douyin.com/video/7000000000000000001")


def test_official_short_link_expands_with_probe_budget(monkeypatch):
    used = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return "https://www.douyin.com/video/7000000000000000001"

    class Opener:
        def open(self, request, timeout):
            used["method"] = request.get_method()
            used["timeout"] = timeout
            return Response()

    class Budget:
        def remaining(self):
            return 12.5

    monkeypatch.setattr(douyin_adapter, "build_opener", lambda: Opener())

    result = douyin_adapter.normalize_url(
        "https://v.douyin.com/AbCdEf0/", budget=Budget()
    )

    assert result == (
        "7000000000000000001",
        "https://www.douyin.com/video/7000000000000000001",
    )
    assert used == {"method": "HEAD", "timeout": 12.5}


def test_router_data_selects_requested_video_id():
    def item(video_id, title):
        return {"aweme_id": video_id, "desc": title, "video": {}}

    html = (
        "<script>window._ROUTER_DATA = "
        + json.dumps(
            {
                "loaderData": {
                    "video/page": {
                        "videoInfoRes": {
                            "item_list": [
                                item("7000000000000000002", "错误缓存"),
                                item("7000000000000000001", "目标视频"),
                            ]
                        }
                    }
                }
            }
        )
        + "</script>"
    )

    selected = douyin_adapter._extract_item(html, "7000000000000000001")

    assert selected["desc"] == "目标视频"
    assert douyin_adapter._extract_item(html, "7000000000000000099") is None


def test_cookie_jar_format_and_permissions(work_root):
    jar = work_root / "cookies.txt"
    douyin_adapter.browser_session.write_cookie_jar(
        [{"name": "ttwid", "value": "abc123", "domain": ".douyin.com"}], jar
    )
    text = jar.read_text(encoding="utf-8")
    assert text.startswith("# Netscape HTTP Cookie File")
    assert ".douyin.com\tTRUE\t/\tFALSE\t0\tttwid\tabc123" in text
    mode = stat.S_IMODE(jar.stat().st_mode)
    assert mode == 0o600


def test_cookie_file_is_created_private_before_secret_is_written(
    monkeypatch, work_root
):
    browser_session = douyin_adapter.browser_session
    original_open = browser_session.os.open
    created_modes = []

    def recording_open(path, flags, mode=0o777):
        created_modes.append(mode)
        return original_open(path, flags, mode)

    monkeypatch.setattr(browser_session.os, "open", recording_open)

    browser_session.write_cookie_jar(
        [{"name": "ttwid", "value": "secret", "domain": ".douyin.com"}],
        work_root / "cookies.txt",
    )

    assert created_modes == [0o600]


def test_cookie_opener_loads_browser_cookie_jar(work_root):
    jar = work_root / "cookies.txt"
    douyin_adapter.browser_session.write_cookie_jar(
        [{"name": "ttwid", "value": "abc123", "domain": ".douyin.com"}], jar
    )

    opener = douyin_adapter.cookie_opener(jar)

    processor = next(h for h in opener.handlers if isinstance(h, HTTPCookieProcessor))
    assert [cookie.name for cookie in processor.cookiejar] == ["ttwid"]


def test_fetch_converts_douyin_duration_from_milliseconds(monkeypatch, work_root):
    router_data = {
        "loaderData": {
            "note_(id)/page": {
                "videoInfoRes": {
                    "item_list": [
                        {
                            "aweme_id": "7000000000000000003",
                            "desc": "时长单位样本",
                            "video": {"duration": 12500},
                        }
                    ]
                }
            }
        }
    }
    html = (
        "<script>window._ROUTER_DATA = "
        + json.dumps(router_data)
        + "</script>"
    ).encode()

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return html

    class Opener:
        def open(self, request, timeout):
            return Response()

    monkeypatch.setattr(douyin_adapter, "make_opener", lambda: Opener())

    manifest = douyin_adapter.fetch(
        "https://www.douyin.com/video/7000000000000000003", work_root
    )

    assert manifest.duration == 12.5


def test_router_data_fail_closed_on_login_and_captcha():
    for marker in ("验证码", "登录后查看", "私密账号"):
        html = f"<html><body>{marker}</body></html>"
        try:
            douyin_adapter.parse_router_data(html)
        except OMRError as exc:
            assert marker in str(exc) or "无法访问" in str(exc)
        else:
            raise AssertionError(f"含 {marker} 的页面应失败关闭")


def test_summary_stays_out_of_subtitles(work_root):
    fixture = work_root / "summary.json"
    fixture.write_text(json.dumps(SUMMARY_FIXTURE, ensure_ascii=False), encoding="utf-8")
    out = work_root / "out.md"
    result = run_entry(
        "https://www.douyin.com/video/7000000000000000002",
        out,
        work_root,
        fixture=str(fixture),
    )
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "处理路径：人工字幕" in text
    assert "人工字幕正文内容。" in text
    assert "平台摘要" in text
    assert "AI 生成的章节要点摘要" in text
    # 摘要不进入字幕正文
    assert text.index("人工字幕正文内容。") < text.index("AI 生成的章节要点摘要")


def test_douyin_no_subtitle_uses_shared_asr(work_root):
    cookie = work_root / "cookies.txt"
    cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    fixture = work_root / "nosub.json"
    fixture.write_text(
        json.dumps(
            dict(NO_SUBTITLE_FIXTURE, cookie_file=str(cookie)), ensure_ascii=False
        ),
        encoding="utf-8",
    )
    out = work_root / "out.md"
    result = run_entry(
        "https://www.douyin.com/video/7000000000000000001",
        out,
        work_root,
        fixture=str(fixture),
    )
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "处理路径：语音转写（ASR）" in text
    assert "转写第一句。" in text
    invoked = calls(work_root)
    assert any(c.startswith("yt-dlp") for c in invoked)
    assert not cookie.exists()
    run_dir = Path(json.loads(result.stdout)["run_dir"])
    assert not (run_dir / "work").exists()


# ---------------------------------------------------------- gallery-and-durable-evidence ticket 03

GALLERY_NOTE_ID = "7422510759139183906"


def _gallery_item(note_id=GALLERY_NOTE_ID, image_count=2, with_images=True):
    item = {
        "aweme_id": note_id,
        "aweme_type": 2,
        "desc": "固定样本：抖音图文标题\n第二行说明",
        "author": {"nickname": "示例图文作者"},
        "create_time": 1750000000,
        "music": {},
        "video": {},
    }
    if with_images:
        item["images"] = [
            {
                "url_list": [f"https://p3-sign.douyinpic.com/img-{i}-a"],
                "download_url_list": [f"https://p3-sign.douyinpic.com/img-{i}-dl"],
            }
            for i in range(1, image_count + 1)
        ]
    return item


def _gallery_html(item, note_id=GALLERY_NOTE_ID, preceding_items=()):
    data = {
        "loaderData": {
            f"note_({note_id})/page": {"videoInfoRes": {"item_list": [*preceding_items, item]}}
        }
    }
    return "<script>window._ROUTER_DATA = " + json.dumps(data) + "</script>"


def test_note_url_normalizes_keeping_note_form():
    vid, canonical = douyin_adapter.normalize_url(
        f"https://www.douyin.com/note/{GALLERY_NOTE_ID}"
    )
    assert vid == GALLERY_NOTE_ID
    assert canonical == f"https://www.douyin.com/note/{GALLERY_NOTE_ID}"


def _stub_short_note(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return f"https://www.douyin.com/note/{GALLERY_NOTE_ID}"

    class Opener:
        def open(self, request, timeout):
            return Response()

    monkeypatch.setattr(douyin_adapter, "build_opener", lambda: Opener())


def test_short_link_expanding_to_note_keeps_note_form(monkeypatch):
    _stub_short_note(monkeypatch)
    vid, canonical = douyin_adapter.normalize_url("https://v.douyin.com/AbCdEf0/")
    assert vid == GALLERY_NOTE_ID
    assert canonical == f"https://www.douyin.com/note/{GALLERY_NOTE_ID}"


def test_workspace_content_id_parses_note_url():
    sys.path.insert(0, str(SCRIPTS))
    from omr.workspace import content_id_from_url

    assert (
        content_id_from_url("douyin", f"https://www.douyin.com/note/{GALLERY_NOTE_ID}")
        == GALLERY_NOTE_ID
    )


def test_router_accepts_note_detail_and_existing_video_entries():
    from omr.router import detect_platform

    assert detect_platform(f"https://www.douyin.com/note/{GALLERY_NOTE_ID}") == "douyin"
    assert detect_platform("https://www.douyin.com/video/7000000000000000001") == "douyin"
    assert (
        detect_platform("https://www.douyin.com/user/self?modal_id=7000000000000000001")
        == "douyin"
    )


def test_gallery_item_routes_to_image_gallery(monkeypatch, work_root):
    monkeypatch.setattr(
        douyin_adapter, "_direct_html",
        lambda canonical, timeout=30: _gallery_html(_gallery_item()),
    )
    manifest = douyin_adapter.fetch(
        f"https://www.douyin.com/note/{GALLERY_NOTE_ID}", work_root
    )

    assert manifest.content_type == "image_gallery"
    assert [img.index for img in manifest.image_items] == [1, 2]
    assert manifest.image_items[0].url == "https://p3-sign.douyinpic.com/img-1-a"
    assert all(img.ocr_text is None for img in manifest.image_items)
    assert manifest.subtitle_tracks == []
    assert manifest.media_sources.audio is None and manifest.media_sources.muxed is None
    assert manifest.duration is None


def test_gallery_via_modal_id_entry_routes_to_image_gallery(monkeypatch, work_root):
    monkeypatch.setattr(
        douyin_adapter, "_direct_html",
        lambda canonical, timeout=30: _gallery_html(_gallery_item()),
    )
    manifest = douyin_adapter.fetch(
        "https://www.douyin.com/user/profile/abc?modal_id=" + GALLERY_NOTE_ID,
        work_root,
    )
    assert manifest.content_type == "image_gallery"
    assert manifest.image_items[0].url == "https://p3-sign.douyinpic.com/img-1-a"


def test_gallery_item_without_images_fails_closed(monkeypatch):
    monkeypatch.setattr(
        douyin_adapter, "_direct_html",
        lambda canonical, timeout=30: _gallery_html(_gallery_item(with_images=False)),
    )
    try:
        douyin_adapter.fetch(
            f"https://www.douyin.com/note/{GALLERY_NOTE_ID}", Path(".")
        )
    except OMRError as exc:
        assert "图文" in str(exc)
    else:
        raise AssertionError("已知图文缺图必须明确失败")


def test_gallery_download_uses_image_url_not_video(monkeypatch, work_root):
    """分流后不进入视频媒体提取：media_sources 保持为空（无 playwm/合成流）。"""
    monkeypatch.setattr(
        douyin_adapter, "_direct_html",
        lambda canonical, timeout=30: _gallery_html(_gallery_item()),
    )
    manifest = douyin_adapter.fetch(
        f"https://www.douyin.com/note/{GALLERY_NOTE_ID}", work_root
    )
    assert manifest.media_sources == douyin_adapter.MediaSources()


_NOTE = f"https://www.douyin.com/note/{GALLERY_NOTE_ID}"
_SHORT = "https://v.douyin.com/AbCdEf0/"
_VIDEO = f"https://www.douyin.com/video/{GALLERY_NOTE_ID}"
_MODAL = f"https://www.douyin.com/user/self?modal_id={GALLERY_NOTE_ID}"


@pytest.mark.parametrize("url", [_NOTE, _SHORT, _VIDEO, _MODAL])
def test_cr04_route(url, monkeypatch, work_root, capsys):
    import read

    _stub_short_note(monkeypatch)
    monkeypatch.chdir(work_root)
    monkeypatch.setattr(douyin_adapter, "_direct_html", lambda *_a, **_kw: "")

    def timeout(*_args, **_kwargs):
        raise TimeoutError("timeout")

    monkeypatch.setattr(douyin_adapter.browser_session, "anonymous_cookie_jar", timeout)
    if url in (_VIDEO, _MODAL):
        assert read.main([url, "--probe-only"]) == 0
        decision = json.loads(capsys.readouterr().out)
        assert (decision["status"], decision["decision"]) == ("inaccessible", "use_asr")
        manifest = douyin_adapter.fetch(url, work_root)
        assert manifest.content_type == "video"
        assert manifest.subtitle_probe.status == "inaccessible"
        return

    video_calls = []

    def load_video(*_args, **_kwargs):
        video_calls.append(True)
        pytest.fail("图文失败不得进入视频路径")

    monkeypatch.setattr(read, "process", load_video)
    for probe_only in (True, False):
        args = [url, "--probe-only"] if probe_only else [url]
        rc = read.main(args)
        captured = capsys.readouterr()
        assert rc == 4, (captured.out, captured.err)
        error = json.loads(captured.err)
        assert error["stage"] == ("probing" if probe_only else "fetching")
        assert "图文" in error["error"] and "timeout" in error["error"]
        assert not video_calls
        if probe_only:
            assert error["run_dir"] is None
        else:
            manifest = json.loads((Path(error["run_dir"]) / "manifest.json").read_text())
            assert manifest["stage"] == "fetching"
            assert manifest["error"] == error["error"]
        assert not list(work_root.rglob("cookies.txt"))


@pytest.mark.parametrize("url", [_NOTE, _SHORT, _VIDEO, _MODAL])
def test_cr04_candidates(url, monkeypatch, work_root, capsys):
    import read

    _stub_short_note(monkeypatch)
    monkeypatch.chdir(work_root)
    item = _gallery_item(image_count=3)
    item["video"] = {"duration": 1000, "play_addr": {"url_list": ["ignored"]}}
    item["music"] = {"play_url": {"url_list": ["ignored"]}}
    monkeypatch.setattr(douyin_adapter, "_direct_html",
                        lambda *_a, **_kw: _gallery_html(item, preceding_items=(None, "坏条目")))

    for second in ({"url_list": [" ", "B"]}, {"download_url_list": ["B"]}):
        item["images"][1] = second
        gallery = douyin_adapter.fetch(url, work_root)
        assert [(i.index, i.url) for i in gallery.image_items] == [
            (1, "https://p3-sign.douyinpic.com/img-1-a"), (2, "B"),
            (3, "https://p3-sign.douyinpic.com/img-3-a"),
        ]
        assert gallery.media_sources == douyin_adapter.MediaSources()
        assert read.main([url, "--probe-only"]) == 0
        assert json.loads(capsys.readouterr().out)["decision"] == "use_ocr"

    for second in (None, {"url_list": [None, " "], "download_url_list": [""]}):
        item["images"][1] = second
        for probe_only in (True, False):
            with pytest.raises(OMRError, match="第 2 张") as exc:
                douyin_adapter.fetch(url, work_root, probe_only=probe_only)
            assert exc.value.exit_code == 4

    for broken_gallery in ([], {"url_list": ["B"]}, "B"):
        item["images"] = broken_gallery
        with pytest.raises(OMRError, match="缺少有效图集") as exc:
            douyin_adapter.fetch(url, work_root)
        assert exc.value.exit_code == 4


@pytest.mark.parametrize("scenario", [
    "gallery", "id_only", "video_field", "wrong_id", "budget",
    "restricted_direct", "restricted_ssr",
])
def test_cr04_route_after_shell(scenario, monkeypatch, work_root, capsys):
    import read

    monkeypatch.chdir(work_root)
    requests = []
    item = _gallery_item()
    if scenario == "wrong_id":
        item["aweme_id"] = "123"
    elif scenario in {"id_only", "video_field"}:
        item = {"aweme_id": GALLERY_NOTE_ID}
        if scenario == "video_field":
            item.update(aweme_type=0, video={"duration": 1000})

    def direct(*_args, **_kwargs):
        requests.append("direct")
        return "登录后查看" if scenario == "restricted_direct" else ""

    def browser(_url, workdir, **_kwargs):
        requests.append("browser")
        cookie = workdir / "cookies.txt"
        cookie.write_text("# Netscape HTTP Cookie File\n")
        return cookie

    def ssr(_opener, req, _timeout, *, check_error):
        assert req.full_url == _NOTE
        requests.append("ssr")
        if scenario == "restricted_ssr":
            return "登录后查看"
        return _gallery_html(item)

    if scenario == "budget":
        class Budget:
            elapsed_ms = 30000

            def remaining(self):
                if requests:
                    raise douyin_adapter.ProbeDeadlineExceeded("预算已耗尽")
                return 30

        monkeypatch.setattr(douyin_adapter, "SubtitleProbeBudget", Budget)

    monkeypatch.setattr(douyin_adapter, "_direct_html", direct)
    monkeypatch.setattr(douyin_adapter.browser_session, "anonymous_cookie_jar", browser)
    monkeypatch.setattr(douyin_adapter, "open_text", ssr)
    monkeypatch.setattr(read, "process", lambda *_a, **_kw: pytest.fail("不应处理媒体"))

    for probe_only in ((True,) if scenario == "gallery" else (True, False)):
        requests.clear()
        rc = read.main([_NOTE, "--probe-only"] if probe_only else [_NOTE])
        captured = capsys.readouterr()
        if scenario == "gallery":
            assert rc == 0
            assert json.loads(captured.out)["decision"] == "use_ocr"
        else:
            assert rc == 4, (captured.out, captured.err)
            error = json.loads(captured.err)
            assert error["stage"] == ("probing" if probe_only else "fetching")
            expected = {
                "budget": "预算", "restricted_direct": "登录后查看",
                "restricted_ssr": "登录后查看",
                "wrong_id": "未返回", "id_only": "无法判定", "video_field": "无法判定",
            }
            assert expected[scenario] in error["error"]
            if not scenario.startswith("restricted"):
                assert "无法取得抖音图文信息" in error["error"]
        expected_requests = ["direct"]
        if scenario not in {"budget", "restricted_direct"}:
            expected_requests += ["browser", "ssr"]
        assert requests == expected_requests
        assert not list(work_root.rglob("cookies.txt"))


@pytest.mark.parametrize("probe_only", [True, False])
def test_cr04_route_direct_unclassified_then_anonymous_gallery(
    probe_only, monkeypatch, work_root
):
    # A matching ID and video fields do not establish the content type.
    partial = {"aweme_id": GALLERY_NOTE_ID, "video": {"duration": 1000}}
    monkeypatch.setattr(douyin_adapter, "_direct_html",
                        lambda *_a, **_kw: _gallery_html(partial))
    requests = []

    def browser(_url, workdir, **_kwargs):
        requests.append("browser")
        cookie = workdir / "cookies.txt"
        cookie.write_text("# Netscape HTTP Cookie File\n")
        return cookie

    def ssr(_opener, req, _timeout, *, check_error):
        requests.append(req.full_url)
        return _gallery_html(_gallery_item())

    monkeypatch.setattr(douyin_adapter.browser_session, "anonymous_cookie_jar", browser)
    monkeypatch.setattr(douyin_adapter, "open_text", ssr)

    gallery = douyin_adapter.fetch(_NOTE, work_root, probe_only=probe_only)

    assert requests == ["browser", _NOTE]
    assert gallery.content_type == "image_gallery"
    assert [image.index for image in gallery.image_items] == [1, 2]
    assert gallery.media_sources == douyin_adapter.MediaSources()
