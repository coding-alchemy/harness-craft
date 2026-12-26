# -*- coding: utf-8 -*-
"""Ticket 04：小红书图片 OCR 顺序、空结果、视频共用管线与依赖分支隔离。

图片用 file:// 本地固定样本，OCR 用假命令替换；不访问真实网络。
"""

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import Mock

import pytest

MODULE_DIR = Path(__file__).resolve().parent.parent / "skills" / "online-media-reader"
SCRIPTS = MODULE_DIR / "scripts"
ENTRY = SCRIPTS / "read.py"

sys.path.insert(0, str(SCRIPTS))

from omr.adapters import xiaohongshu as xhs_adapter  # noqa: E402
from omr.model import OMRError  # noqa: E402
from test_video_pipeline import run_entry, calls  # noqa: E402

VIDEO_FIXTURE = {
    "platform": "xiaohongshu",
    "original_url": "https://www.xiaohongshu.com/explore/65video000000000000vide0",
    "canonical_url": "https://www.xiaohongshu.com/explore/65video000000000000vide0",
    "content_type": "video",
    "title": "固定样本：小红书视频",
    "author": "示例博主",
    "published_at": "2026-08-20",
    "duration": 10,
    "subtitle_tracks": [],
    "media_items": [],
    "image_items": [],
    "summary": None,
}


def gallery_fixture(work_root):
    img1 = work_root / "img1.txt"
    img1.write_text("第一张图片 中英文 OCR 文本", encoding="utf-8")
    img2 = work_root / "img2.txt"
    img2.write_text("\n", encoding="utf-8")
    return {
        "platform": "xiaohongshu",
        "original_url": "https://www.xiaohongshu.com/explore/65galler000000000000gal0",
        "canonical_url": "https://www.xiaohongshu.com/explore/65galler000000000000gal0",
        "content_type": "image_gallery",
        "title": "固定样本：小红书图文",
        "author": "示例博主",
        "published_at": "2026-08-21",
        "duration": None,
        "subtitle_tracks": [],
        "media_items": [],
        "image_items": [
            {"index": 1, "url": img1.as_uri()},
            {"index": 2, "url": img2.as_uri()},
        ],
        "summary": None,
    }


def test_gallery_ocr_in_order_with_empty_marker(work_root):
    fixture = work_root / "gallery.json"
    fixture.write_text(json.dumps(gallery_fixture(work_root), ensure_ascii=False), encoding="utf-8")
    out = work_root / "out.md"
    result = run_entry(
        "https://www.xiaohongshu.com/explore/65galler000000000000gal0",
        out,
        work_root,
        fixture=str(fixture),
    )
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "处理路径：图片 OCR" in text
    assert "### 第 1 张" in text and "### 第 2 张" in text
    assert text.index("第 1 张") < text.index("第 2 张")
    assert "第一张图片 中英文 OCR 文本" in text
    assert "未识别到文字" in text
    # 不包含画面描述类小节
    assert "画面" not in text


def test_video_uses_shared_asr_without_ocr_dependency(work_root):
    fixture = work_root / "video.json"
    fixture.write_text(json.dumps(VIDEO_FIXTURE, ensure_ascii=False), encoding="utf-8")
    out = work_root / "out.md"
    env_result = run_entry(
        "https://www.xiaohongshu.com/explore/65video000000000000vide0",
        out,
        work_root,
        fixture=str(fixture),
    )
    assert env_result.returncode == 0, env_result.stderr
    text = out.read_text(encoding="utf-8")
    assert "处理路径：语音转写（ASR）" in text
    assert "转写第一句。" in text
    # 视频分支不需要 OCR：OCR 命令未被调用
    assert not any(c.startswith("ocr") for c in calls(work_root))


def test_missing_paddleocr_fails_image_branch_only(work_root):
    fixture = work_root / "gallery.json"
    fixture.write_text(json.dumps(gallery_fixture(work_root), ensure_ascii=False), encoding="utf-8")
    out = work_root / "out.md"
    # 不提供假 OCR（OMR_OCR_BIN 未设置，宿主机也无 paddleocr 时失败并指出能力）
    env = dict(os.environ)
    env["OMR_FIXTURE"] = str(fixture)
    env.pop("OMR_OCR_BIN", None)
    from test_video_pipeline import make_fakes
    bindir = make_fakes(work_root)
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["OMR_WHISPER_BIN"] = str(bindir / "fake-whisper")
    env["OMR_CALLLOG"] = str(work_root / "calls.log")
    result = subprocess.run(
        [sys.executable, str(ENTRY),
         "https://www.xiaohongshu.com/explore/65galler000000000000gal0",
         "--output", str(out)],
        capture_output=True, text=True, env=env,
        cwd=work_root,
    )
    try:
        import paddleocr  # noqa: F401
        installed = True
    except ImportError:
        installed = False
    if not installed:
        assert result.returncode == 3
        assert "PaddleOCR" in result.stderr


def test_initial_state_fail_closed_on_restrictions():
    for marker in ("扫码登录", "访问验证", "笔记不存在"):
        html = f"<html><body>{marker}</body></html>"
        try:
            xhs_adapter.parse_initial_state(html)
        except OMRError as exc:
            assert marker in str(exc) or "无法访问" in str(exc)
        else:
            raise AssertionError(f"含 {marker} 的页面应失败关闭")


def test_ssr_image_list_maps_to_ordered_image_items(monkeypatch, work_root):
    note_id = "65abcdef0123456789abcdef"
    state = {
        "note": {
            "noteDetailMap": {
                note_id: {
                    "note": {
                        "type": "normal",
                        "title": "SSR 图文",
                        "user": {"nickname": "SSR 作者"},
                        "imageList": [
                            {
                                "url": "https://cdn/low-1.webp",
                                "infoList": [
                                    {"url": "https://cdn/high-1.webp"}
                                ],
                            },
                            {"url": "https://cdn/image-2.webp"},
                        ],
                    }
                }
            }
        }
    }
    html = (
        "<script>window.__INITIAL_STATE__ = "
        + json.dumps(state)
        + "</script>"
    )
    monkeypatch.setattr(
        xhs_adapter, "fetch_text", lambda _url, timeout=30, **_kwargs: html
    )
    monkeypatch.setattr(
        xhs_adapter.browser_session,
        "render_state",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("SSR 已有数据时不应启动浏览器")
        ),
    )

    manifest = xhs_adapter.fetch(
        f"https://www.xiaohongshu.com/explore/{note_id}", work_root
    )

    assert [item.index for item in manifest.image_items] == [1, 2]
    assert [item.url for item in manifest.image_items] == [
        "https://cdn/high-1.webp",
        "https://cdn/image-2.webp",
    ]
    assert manifest.author == "SSR 作者"


def test_image_gallery_without_images_is_reported_as_extraction_failure(
    monkeypatch, work_root
):
    note_id = "65abcdef0123456789abcdea"
    state = {
        "note": {
            "noteDetailMap": {
                note_id: {"note": {"type": "normal", "title": "空图文"}}
            }
        }
    }
    html = (
        "<script>window.__INITIAL_STATE__ = "
        + json.dumps(state)
        + "</script>"
    )
    monkeypatch.setattr(
        xhs_adapter, "fetch_text", lambda _url, timeout=30, **_kwargs: html
    )

    with pytest.raises(OMRError, match="未返回图片"):
        xhs_adapter.fetch(
            f"https://www.xiaohongshu.com/explore/{note_id}", work_root
        )


def test_entry_does_not_render_after_restriction(monkeypatch, work_root):
    import read as read_entry

    monkeypatch.chdir(work_root)
    monkeypatch.delenv("OMR_FIXTURE", raising=False)
    monkeypatch.setattr(
        xhs_adapter,
        "fetch_text",
        lambda url, timeout=30, **_kwargs: "<html><body>访问验证</body></html>",
    )

    def unexpected_render(*args):
        raise AssertionError("识别到访问限制后不应启动浏览器重试")

    monkeypatch.setattr(xhs_adapter.browser_session, "render_state", unexpected_render)

    out = work_root / "restricted.md"
    result = read_entry.main(
        [
            "https://www.xiaohongshu.com/explore/65galler000000000000gal0",
            "--output",
            str(out),
        ]
    )

    assert result == 4
    assert not out.exists()


def test_browser_fallback_fails_closed_when_rendered_page_requires_login(
    monkeypatch, work_root
):
    note_id = "65abcdef0123456789abcded"
    monkeypatch.setattr(
        xhs_adapter,
        "fetch_text",
        lambda _url, **_kwargs: (_ for _ in ()).throw(
            OMRError("SSR 空壳", exit_code=4)
        ),
    )
    monkeypatch.setattr(
        xhs_adapter.browser_session,
        "render_state",
        lambda *_args, **_kwargs: {
            "__accessRestriction": "扫码登录",
            note_id: {
                "type": "normal",
                "title": "不应采用",
                "imageUrls": ["https://cdn/image.webp"],
            },
        },
    )

    with pytest.raises(OMRError, match="扫码登录"):
        xhs_adapter.fetch(
            f"https://www.xiaohongshu.com/explore/{note_id}", work_root
        )


def test_probe_only_browser_fallback_uses_remaining_30_second_budget(
    monkeypatch, work_root
):
    note_id = "65abcdef0123456789abcdec"

    class Budget:
        elapsed_ms = 10000

        def __init__(self):
            self.remaining_values = iter([30, 20])

        def remaining(self):
            return next(self.remaining_values)

    monkeypatch.setattr(
        xhs_adapter, "SubtitleProbeBudget", Budget, raising=False
    )
    monkeypatch.setattr(
        xhs_adapter,
        "fetch_text",
        lambda _url, timeout, **_kwargs: (_ for _ in ()).throw(
            OMRError("SSR 空壳", exit_code=4)
        ),
    )
    used = {}

    def render(_url, _expr, timeout_ms):
        used["timeout_ms"] = timeout_ms
        return {
            note_id: {
                "type": "video",
                "title": "探测视频",
                "nickname": "作者",
                "imageUrls": [],
            }
        }

    monkeypatch.setattr(xhs_adapter.browser_session, "render_state", render)

    manifest = xhs_adapter.fetch(
        f"https://www.xiaohongshu.com/explore/{note_id}",
        work_root,
        probe_only=True,
    )

    assert used["timeout_ms"] == 20000
    assert manifest.content_type == "video"
    assert manifest.subtitle_probe.status == "absent"


def test_image_download_failure_is_reported_without_traceback(work_root):
    data = gallery_fixture(work_root)
    data["image_items"][0]["url"] = (work_root / "missing.webp").as_uri()
    fixture = work_root / "missing-image.json"
    fixture.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    out = work_root / "out.md"

    result = run_entry(
        "https://www.xiaohongshu.com/explore/65galler000000000000gal0",
        out,
        work_root,
        fixture=str(fixture),
    )

    assert result.returncode == 4
    assert "图片下载失败" in result.stderr
    assert "Traceback" not in result.stderr
    assert not out.exists()


def test_ocr_runner_uses_run_workdir_and_local_model_cache(work_root):
    image = work_root / "source.webp"
    image.write_bytes(b"fake image")
    fake_modules = work_root / "fake-modules"
    fake_modules.mkdir()
    (fake_modules / "paddleocr.py").write_text(
        textwrap.dedent(
            """
            import os
            from pathlib import Path

            class PaddleOCR:
                def __init__(self, **kwargs):
                    root = Path(os.environ["OMR_EXPECTED_ROOT"])
                    assert Path(os.environ["PADDLE_PDX_CACHE_HOME"]) == root / ".media" / "tools" / "paddleocr"

                def predict(self, path):
                    assert path.endswith(".jpg")
                    root = Path(os.environ["OMR_EXPECTED_ROOT"])
                    converted = Path(path)
                    assert root / ".media" in converted.parents
                    assert "work" in converted.parts
                    return [{"rec_texts": ["识别文本"]}]
            """
        ),
        encoding="utf-8",
    )
    fake_pil = fake_modules / "PIL"
    fake_pil.mkdir()
    (fake_pil / "__init__.py").write_text("from . import Image\n", encoding="utf-8")
    (fake_pil / "Image.py").write_text(
        textwrap.dedent(
            """
            class FakeImage:
                width = 10
                height = 10

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def convert(self, mode):
                    return self

                def save(self, path, format):
                    path.write_bytes(b"converted image")

            def open(path):
                return FakeImage()
            """
        ),
        encoding="utf-8",
    )
    temp_root = work_root / "system-temp"
    temp_root.mkdir()
    runner = work_root / "run-ocr"
    ocr_runner = SCRIPTS / "omr" / "ocr_runner.py"
    runner.write_text(
        f"#!{sys.executable}\n"
        "import runpy, sys\n"
        f"runner = {str(ocr_runner)!r}\n"
        "sys.argv = [runner, *sys.argv[1:]]\n"
        "runpy.run_path(runner, run_name='__main__')\n",
        encoding="utf-8",
    )
    runner.chmod(runner.stat().st_mode | stat.S_IEXEC)
    data = gallery_fixture(work_root)
    data["image_items"] = [{"index": 1, "url": image.as_uri()}]
    fixture = work_root / "ocr-cleanup.json"
    fixture.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    out = work_root / "ocr.md"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(fake_modules)
    env["TMPDIR"] = str(temp_root)
    env["OMR_FIXTURE"] = str(fixture)
    env["OMR_OCR_BIN"] = str(runner)
    env["OMR_EXPECTED_ROOT"] = str(work_root)

    result = subprocess.run(
        [
            sys.executable,
            str(ENTRY),
            "https://www.xiaohongshu.com/explore/65galler000000000000gal0",
            "--output",
            str(out),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=work_root,
    )

    assert result.returncode == 0, result.stderr
    assert "识别文本" in out.read_text(encoding="utf-8")
    assert list(temp_root.iterdir()) == []


@pytest.fixture(params=["ssr-old", "browser-old", "ssr-new", "browser-new", "ssr-both", "browser-both"])
def cr05_note(request, monkeypatch):
    note_id = "65abcdef0123456789abcdef"
    url = f"https://www.xiaohongshu.com/explore/{note_id}"

    transport, layout = request.param.split("-")

    def install(note, expected_projection=None, *, malformed_neighbor=False,
                old_note=None, mobile_fields=None, restriction="", mobile_note_id=note_id):
        state = {}
        if layout != "new":
            state["note"] = {"noteDetailMap": {note_id: {
                "note": note if old_note is None else old_note,
            }}}
        if malformed_neighbor and "note" in state:
            state["note"]["noteDetailMap"]["unrelated"] = {
                "note": {"imageList": "malformed"}
            }
        if layout != "old":
            mobile_note = {"noteId": mobile_note_id, **note}
            state["noteData"] = {
                "data": {"noteData": mobile_note},
                **(mobile_fields or {}),
            }

        def render(_url, extract_expr, timeout_ms):
            projected = page.evaluate(extract_expr)
            if projected:
                selected = projected.get(note_id) or (
                    projected.get("__noteData", {}).get("data", {}).get("noteData", {})
                )
                if "imageUrls" in selected:
                    assert selected["imageUrls"] == expected_projection
            return projected

        if transport == "browser":
            page.set_content(f"<p>{restriction}</p>")
            page.evaluate("s => { window.__INITIAL_STATE__ = s }", state)
            html = "<html></html>"
            monkeypatch.setattr(xhs_adapter.browser_session, "render_state", render)
        else:
            monkeypatch.setattr(
                xhs_adapter.browser_session, "render_state", lambda *_args, **_kwargs: None
            )
            html = f"{restriction}<script>window.__INITIAL_STATE__ = {json.dumps(state)}</script>"
        monkeypatch.setattr(xhs_adapter, "fetch_text", lambda _url, timeout, **_kwargs: html)
        return url

    if transport == "browser":
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            with playwright.chromium.launch() as browser:
                page = browser.new_page()
                yield install
    else:
        yield install


@pytest.mark.parametrize(
    "image_fields, projected, message",
    [
        ({"imageList": [{"url": "A"}, None, {"url": "C"}]}, ["A", None, "C"], "第 2 张"),
        ({"imageList": [{"url": "A"}, {"infoList": [None]}]}, ["A", None], "第 2 张"),
        ({"imageList": [{"url": " ", "infoList": [{"url": " "}]}]}, [None], "第 1 张"),
        ({"imageList": "ABC"}, None, "未返回图片"),
        ({}, None, "未返回图片"),
    ],
)
def test_cr05_positions(cr05_note, work_root, image_fields, projected, message):
    url = cr05_note({"type": "normal", **image_fields}, projected)
    for probe_only in (False, True):
        with pytest.raises(OMRError, match=message) as error:
            xhs_adapter.fetch(url, work_root, probe_only=probe_only)
        assert error.value.exit_code == 4


@pytest.fixture
def cr05_read(monkeypatch, work_root, capsys):
    import read
    from test_video_pipeline import make_fakes

    monkeypatch.chdir(work_root)
    monkeypatch.delenv("OMR_FIXTURE", raising=False)
    bindir = make_fakes(work_root)
    monkeypatch.setenv("PATH", str(bindir), prepend=os.pathsep)
    monkeypatch.setenv("OMR_WHISPER_BIN", str(bindir / "fake-whisper"))
    monkeypatch.setenv("OMR_OCR_BIN", str(bindir / "fake-ocr"))
    monkeypatch.setenv("OMR_CALLLOG", str(work_root / "calls.log"))

    def run(url, *args):
        result = read.main([url, *args])
        output = capsys.readouterr()
        assert result == 0, output.err
        return Path(json.loads(output.out)["run_dir"])

    return run


@pytest.mark.parametrize("covers", [[{"url": "cover"}], [None], "cover"])
def test_cr05_cover(cr05_note, cr05_read, work_root, covers):
    url = cr05_note({"type": "video", "imageList": covers}, None)
    video = xhs_adapter.fetch(url, work_root)
    assert video.content_type == "video" and video.image_items == []

    run_dir = cr05_read(url)
    body = (run_dir / "content.md").read_text(encoding="utf-8")
    assert "图片 OCR" not in body and "未识别到文字" not in body
    evidence = run_dir / "evidence"
    assert not (evidence / "ocr-snapshot.json").exists()
    index = json.loads((evidence / "index.json").read_text(encoding="utf-8"))
    assert all(entry["kind"] != "ocr" for entry in index["entries"])
    assert not any(call.startswith("ocr") for call in calls(work_root))


def test_cr05_empty_image(cr05_note, cr05_read, work_root):
    addresses = []
    for number, content in enumerate(("A", "\n", "C"), start=1):
        image = work_root / f"img{number}.txt"
        image.write_text(content, encoding="utf-8")
        addresses.append(image.as_uri())
    url = cr05_note({"type": "normal", "imageList": [
        {"url": addresses[0]},
        {"url": addresses[1], "infoList": [{"url": " "}]},
        {"url": addresses[2]},
    ]}, addresses, malformed_neighbor=True)
    gallery = xhs_adapter.fetch(url, work_root)
    assert [(image.index, image.url) for image in gallery.image_items] == list(
        enumerate(addresses, start=1)
    )

    run_dir = cr05_read(url)
    evidence = run_dir / "evidence"
    snapshot = json.loads((evidence / "ocr-snapshot.json").read_text(encoding="utf-8"))
    assert [(img["index"], img["ocr_text"]) for img in snapshot["images"]] == [
        (1, "A"), (2, ""), (3, "C")
    ]
    index = json.loads((evidence / "index.json").read_text(encoding="utf-8"))
    assert [entry["image_index"] for entry in index["entries"]] == [1, 2, 3]
    assert [(evidence / "images" / f"{i:03}.txt").read_text(encoding="utf-8")
            for i in (1, 2, 3)] == ["A", "\n", "C"]
    body = (run_dir / "content.md").read_text(encoding="utf-8")
    assert body.index("第 1 张") < body.index("第 2 张") < body.index("第 3 张")
    assert "未识别到文字" in body


@pytest.mark.parametrize(
    "preferred, expected",
    [("\u0085", "fallback"), ("\ufeff", "\ufeff")],
)
def test_cr05_url_whitespace(cr05_note, work_root, preferred, expected):
    url = cr05_note({"type": "normal", "imageList": [
        {"url": "fallback", "infoList": [{"url": preferred}]},
    ]}, [expected])
    manifest = xhs_adapter.fetch(url, work_root)
    assert [image.url for image in manifest.image_items] == [expected]


def test_cr05_missing_image_entry(cr05_note, monkeypatch, work_root, capsys):
    url = cr05_note({"type": "normal", "imageList": [
        {"url": "A"}, None, {"url": "C"},
    ]}, ["A", None, "C"])
    assert_cr05_fetch_failure(url, "第 2 张", monkeypatch, work_root, capsys)


def assert_cr05_fetch_failure(url, message, monkeypatch, work_root, capsys):
    import read

    monkeypatch.chdir(work_root)
    monkeypatch.delenv("OMR_FIXTURE", raising=False)

    def unexpected_process(*args, **kwargs):
        pytest.fail("取数失败不得进入媒体处理")

    monkeypatch.setattr(read, "process", unexpected_process)
    media_root = work_root / ".media"
    prior_evidence = media_root / "prior-run" / "evidence"
    prior_evidence.mkdir(parents=True)
    old_index = prior_evidence / "index.json"
    old_index.write_bytes(b'{"entries":[]}')
    output = work_root / "reading.md"
    output.write_bytes(b"Previous reading\n")

    for probe_only in (True, False):
        args = [url, "--output", str(output)]
        if probe_only:
            args.append("--probe-only")
        result = read.main(args)
        captured = capsys.readouterr()
        assert result == 4, captured
        assert captured.out == ""
        error = json.loads(captured.err)
        assert error["status"] == "error"
        assert message in error["error"]
        if probe_only:
            assert error["stage"] == "probing"
            assert error["run_dir"] is None
            assert list(media_root.iterdir()) == [prior_evidence.parent]
        else:
            assert error["stage"] == "fetching"
            run_dir = Path(error["run_dir"])
            manifest = json.loads((run_dir / "manifest.json").read_text())
            assert (manifest["status"], manifest["stage"], manifest["error"]) == (
                "error", "fetching", error["error"]
            )
            assert not (run_dir / "content.md").exists()
            assert not (run_dir / "evidence").exists()
        assert output.read_bytes() == b"Previous reading\n"
        assert old_index.read_bytes() == b'{"entries":[]}'
        assert not list(work_root.rglob("cookies.txt"))


@pytest.mark.parametrize("cr05_note", ["ssr-new"], indirect=True)
def test_cr05_id_mismatch_survives_probe_deadline(cr05_note, monkeypatch, work_root, capsys):
    url = cr05_note({"type": "normal", "imageList": [{"url": "image"}]},
                    ["image"], mobile_note_id="different")
    remaining = Mock(side_effect=[30, xhs_adapter.ProbeDeadlineExceeded("预算已耗尽")])
    render = Mock(side_effect=OMRError("浏览器超时", exit_code=4))
    monkeypatch.setattr(xhs_adapter.SubtitleProbeBudget, "remaining", remaining)
    monkeypatch.setattr(xhs_adapter.browser_session, "render_state", render)

    assert_cr05_fetch_failure(url, "笔记 ID 不匹配", monkeypatch, work_root, capsys)
    assert remaining.call_count == 2
    render.assert_called_once()


@pytest.mark.parametrize("cr05_note", ["ssr-both", "browser-both"], indirect=True)
@pytest.mark.parametrize(
    "case",
    ["old", "new", "wrong_id", "has_error", "unknown_type", "malformed", "restricted"],
)
def test_cr05_supplement_selection(cr05_note, case, monkeypatch, work_root, capsys):
    old = {"type": "normal", "title": "旧标题", "imageList": [{"url": "old"}]}
    new = {
        "type": "live" if case == "unknown_type" else "normal",
        "desc": "真实描述首行\n后续描述",
        "user": {"nickName": "新结构作者"},
        "imageList": [{"url": "new"}],
    }
    url = cr05_note(
        new, ["old" if case == "old" else "new"],
        old_note=old if case in ("old", "restricted") else {},
        mobile_note_id="different" if case == "wrong_id" else "65abcdef0123456789abcdef",
        mobile_fields={"hasError": True} if case == "has_error"
        else {"data": []} if case == "malformed" else None,
        restriction="扫码登录" if case == "restricted" else "",
    )
    messages = {
        "wrong_id": "笔记 ID 不匹配",
        "has_error": "页面标记笔记数据错误",
        "unknown_type": "无法识别笔记类型",
        "malformed": "未返回笔记信息",
        "restricted": "扫码登录",
    }
    if case in messages:
        assert_cr05_fetch_failure(url, messages[case], monkeypatch, work_root, capsys)
        return

    for probe_only in (False, True):
        manifest = xhs_adapter.fetch(url, work_root, probe_only=probe_only)
        assert manifest.content_type == "image_gallery"
        assert [image.url for image in manifest.image_items] == [case]
        assert manifest.title == ("旧标题" if case == "old" else "真实描述首行")
        assert manifest.author == ("" if case == "old" else "新结构作者")
        assert not manifest.title_is_placeholder


@pytest.mark.parametrize("cr05_note", ["ssr-new"], indirect=True)
@pytest.mark.parametrize("keep", [False, True], ids=["first", "keep-copy"])
@pytest.mark.parametrize("status, wire, reason", [
    (200, b"Content-Length: 4\r\n\r\nab", "响应读取中断"),
    (206, b"Content-Range: bytes 0-1/4\r\nContent-Length: 2\r\n\r\nab", "资源不完整"),
])
def test_cr05_short_media(cr05_note, monkeypatch, work_root, capsys, keep, status, wire, reason):
    import read
    from omr import media
    from test_subtitle_probe import http_response

    monkeypatch.chdir(work_root)
    monkeypatch.delenv("OMR_FIXTURE", raising=False)
    stream = {
        "format": "mp4", "videoCodec": "h264", "audioCodec": "aac", "audioChannels": 2,
        "masterUrl": "https://sns-v28.rednotecdn.com/video/main.mp4",
    }
    url = cr05_note({"type": "video", "video": {"media": {"stream": {"h264": [stream]}}}})
    responses = [http_response(wire, status)]
    if keep:
        responses.insert(0, http_response(b"Content-Range: bytes 0-3/4\r\n\r\nabcd", 206))
    download = Mock(side_effect=responses)
    monkeypatch.setattr(media, "urlopen", download)
    monkeypatch.setattr(media, "extract_audio", lambda *_: pytest.fail("不应处理残缺媒体"))
    output = work_root / "reading.md"
    output.write_text("旧稿")
    args = [url, "--output", str(output)] + (["--keep-media"] if keep else [])
    assert read.main(args) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["stage"] == "processing" and reason in error["error"]
    run = Path(error["run_dir"])
    assert download.call_count == len(responses)
    assert output.read_text() == "旧稿"
    assert not (run / "evidence/index.json").exists()
    assert not (run / "artifacts/source.mp4").exists()


@pytest.mark.parametrize("cr05_note", ["ssr-new", "browser-new"], indirect=True)
@pytest.mark.parametrize("case", ["master", "backup", "keep", "fallback", "group_order"])
def test_cr05_supplement_video(cr05_note, case, cr05_read, monkeypatch, work_root, capsys):
    from io import BytesIO

    import read
    from omr import media

    master = "http://sns-v28.rednotecdn.com/video/main.mp4?sample=one%2Btwo&other=3"
    backup = "http://sns-v29.rednotecdn.com/video/backup.mp4?sample=three"
    ineligible = "https://rednotecdn.com.example.org/video/wrong.mp4"
    malformed = "http://sns-v28..rednotecdn.com/video/main.mp4"
    expected = (backup if case in ("backup", "group_order") else master).replace(
        "http:", "https:", 1
    )
    video = {
        "type": "video",
        "desc": "视频真实描述\n后续描述",
        "user": {"nickName": "视频作者"},
        "imageList": [{"url": "cover"}],
        "video": {"media": {"stream": {"h264": [
            {
                "format": "mp4", "videoCodec": "h264",
                "masterUrl": "https://sns-v28.rednotecdn.com/video/silent.mp4",
            },
            {
                "format": "mp4", "videoCodec": "h264", "audioCodec": "aac",
                "audioChannels": 2,
                "masterUrl": {"backup": malformed, "fallback": ineligible}.get(case, master),
                "backupUrls": [
                    "file:///tmp/local.mp4", ineligible,
                    backup if case != "fallback" else ineligible,
                ],
            },
        ]}}},
    }
    if case == "group_order":
        groups = video["video"]["media"]["stream"]
        video["video"]["media"]["stream"] = {"h265": [{
            "format": "mp4", "videoCodec": "h265", "audioCodec": "aac",
            "audioChannels": 2, "masterUrl": backup,
        }], **groups}
    url = cr05_note(video)
    requests = []

    def open_media(request, timeout):
        requests.append((request.full_url, request.get_header("Referer")))
        assert case != "fallback" and request.full_url == expected
        return BytesIO(b"controlled-muxed-media")

    monkeypatch.setattr(media, "urlopen", open_media)
    assert read.main([url, "--probe-only"]) == 0
    probe = json.loads(capsys.readouterr().out)
    assert probe["decision"] == "use_asr"
    assert probe["status"] == "absent" and probe["reason"] and probe["elapsed_ms"] >= 0
    assert requests == calls(work_root) == []
    assert not (work_root / ".media").exists()

    extra_args = ("--keep-media",) if case == "keep" else ()
    run_dir = cr05_read(url, *extra_args)
    body = (run_dir / "content.md").read_text()
    assert "视频真实描述" in body and "视频作者" in body and "转写第一句" in body
    assert "图片 OCR" not in body
    assert not (run_dir / "evidence" / "ocr-snapshot.json").exists()
    index = json.loads((run_dir / "evidence" / "index.json").read_text())
    assert all(entry["kind"] != "ocr" for entry in index["entries"])
    assert (run_dir / "review" / "input.json").is_file()
    assert not (run_dir / "work").exists()
    command_log = calls(work_root)
    assert sum(call.startswith("whisper ") for call in command_log) == 1
    assert any(call.startswith("ffmpeg ") and "source.m4a -vn " in call for call in command_log)
    assert any("-frames:v" in call and ("source.mp4" if case == "keep" else "source.m4a") in call
               for call in command_log)
    assert not any(call.startswith("ocr ") for call in command_log)
    assert sum(call.startswith("yt-dlp ") for call in command_log) == (case == "fallback")
    assert requests == [(expected, "https://www.xiaohongshu.com/")] * {
        "fallback": 0, "keep": 2,
    }.get(case, 1)
    if case == "keep":
        assert (run_dir / "artifacts" / "source.mp4").read_bytes() == b"controlled-muxed-media"
