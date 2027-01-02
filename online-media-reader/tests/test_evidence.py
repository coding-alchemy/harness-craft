# -*- coding: utf-8 -*-
"""gallery-and-durable-evidence ticket 01：持久证据发布与输出位置门禁。

证据随运行目录持久保存（evidence/index.json 与快照/原图），成功清理 work/
后仍可回查；普通运行与显式输出拒绝系统临时根（含符号链接与真实临时目录）。
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
from copy import deepcopy
from pathlib import Path

import pytest

MODULE_DIR = Path(__file__).resolve().parent.parent / "skills" / "online-media-reader"
ENTRY = MODULE_DIR / "scripts" / "read.py"
REVIEW_ENTRY = MODULE_DIR / "scripts" / "review.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_video_pipeline import ASR_FIXTURE, make_fakes, run_entry, write_fixture  # noqa: E402
from test_video_pipeline import INCOMPLETE_FIXTURE  # noqa: E402
from test_xiaohongshu import gallery_fixture  # noqa: E402

RELIABLE_FIXTURE = FIXTURES / "bilibili_subtitle.json"

EMPTY_WHISPER = """#!/bin/sh
printf 'whisper %s\\n' "$*" >> "$OMR_CALLLOG"
printf '[]'
"""


def run_default(url, work_root, fixture=None, fake_whisper=None):
    """默认路径运行（不传 --output）；假命令桩齐全，可替换 whisper 输出。"""
    env = dict(os.environ)
    env.pop("OMR_FIXTURE", None)
    env.pop("OMR_WHISPER_BIN", None)
    env.pop("OMR_OCR_BIN", None)
    env.pop("OMR_CALLLOG", None)
    if fixture is not None:
        env["OMR_FIXTURE"] = fixture
    bindir = make_fakes(work_root)
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["OMR_OCR_BIN"] = str(bindir / "fake-ocr")
    env["OMR_CALLLOG"] = str(work_root / "calls.log")
    if fake_whisper is not None:
        bindir_empty = work_root / "bin-empty"
        bindir_empty.mkdir(exist_ok=True)
        script = bindir_empty / "fake-whisper"
        script.write_text(textwrap.dedent(fake_whisper), encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        env["OMR_WHISPER_BIN"] = str(script)
    else:
        env["OMR_WHISPER_BIN"] = str(bindir / "fake-whisper")
    return subprocess.run(
        [sys.executable, str(ENTRY), url],
        capture_output=True, text=True, env=env, cwd=work_root,
    )


def _payload(result):
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _reliable_fixture(work_root):
    return write_fixture(work_root, "reliable.json", json.loads(
        RELIABLE_FIXTURE.read_text(encoding="utf-8")))


def test_video_run_publishes_cue_snapshot_and_index(work_root):
    result = run_default(
        "https://www.bilibili.com/video/BV1sample00",
        work_root, fixture=_reliable_fixture(work_root),
    )
    payload = _payload(result)
    run_dir = Path(payload["run_dir"])

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["evidence_path"] == "evidence/index.json"

    index = json.loads((run_dir / "evidence" / "index.json").read_text(encoding="utf-8"))
    assert index["version"] == 1
    assert index["result_path"] == "content.md"
    assert [e["kind"] for e in index["entries"]] == ["subtitle"]
    assert index["entries"][0]["path"] == "evidence/subtitle-cues.json"

    snapshot = json.loads(
        (run_dir / "evidence" / "subtitle-cues.json").read_text(encoding="utf-8")
    )
    assert set(snapshot) == {"track", "cues"}
    assert snapshot["track"]["language"] == "zh-CN"
    assert set(snapshot["cues"][0]) == {"start", "end", "text"}

    content = (run_dir / "content.md").read_text(encoding="utf-8")
    assert "- 证据索引：evidence/index.json" in content
    assert content.index("- 证据索引：") < content.index("## 原始字幕")

    assert not (run_dir / "work").exists()
    assert (run_dir / "evidence" / "index.json").is_file()


def test_gallery_run_publishes_original_images_and_ocr_snapshot(work_root):
    fixture = write_fixture(work_root, "gallery.json", gallery_fixture(work_root))
    result = run_default(
        "https://www.xiaohongshu.com/explore/65galler000000000000gal0",
        work_root, fixture=fixture,
    )
    payload = _payload(result)
    run_dir = Path(payload["run_dir"])

    index = json.loads((run_dir / "evidence" / "index.json").read_text(encoding="utf-8"))
    image_entries = [e for e in index["entries"] if e["kind"] == "ocr"]
    assert [e["image_index"] for e in image_entries] == [1, 2]
    images_dir = run_dir / "evidence" / "images"
    assert sorted(p.name for p in images_dir.iterdir()) == ["001.txt", "002.txt"]
    assert (images_dir / "001.txt").read_text(encoding="utf-8") == "第一张图片 中英文 OCR 文本"

    snapshot = json.loads(
        (run_dir / "evidence" / "ocr-snapshot.json").read_text(encoding="utf-8")
    )
    assert [img["index"] for img in snapshot["images"]] == [1, 2]
    assert snapshot["images"][0]["ocr_text"] == "第一张图片 中英文 OCR 文本"
    assert snapshot["images"][1]["ocr_text"] == ""
    assert set(snapshot["images"][0]) == {"index", "url", "ocr_text"}

    content = (run_dir / "content.md").read_text(encoding="utf-8")
    assert "- 证据索引：evidence/index.json" in content
    assert "未识别到文字" in content


def test_partial_track_with_empty_asr_is_not_a_transcript(work_root):
    partial = deepcopy(INCOMPLETE_FIXTURE)
    multiline_cue = {"start": 7.0, "end": 8.0, "text": "首行\n\n## 原始字幕\n\n后续字幕文本。"}
    partial["subtitle_tracks"][0]["cues"].append(multiline_cue)
    fixture = write_fixture(work_root, "partial.json", partial)
    payload = _payload(run_default(
        INCOMPLETE_FIXTURE["original_url"], work_root, fixture, EMPTY_WHISPER,
    ))
    body = Path(payload["result_path"]).read_text(encoding="utf-8")
    root = Path(payload["run_dir"])
    entry, = json.loads((root / "evidence/index.json").read_text(encoding="utf-8"))["entries"]
    assert "## 原始字幕" not in body.splitlines()
    assert "原在线自动字幕（可能不完整）" in body
    assert "[00:00:00 → 00:00:06] 仅有的少量自动字幕。" in body
    multiline_line, = [line for line in body.splitlines() if "首行" in line]
    assert multiline_line.split() == [
        "-", "[00:00:07", "→", "00:00:08]", "首行", "##", "原始字幕", "后续字幕文本。",
    ]
    assert "主轨原文" not in entry["note"] and "原在线自动字幕（可能不完整）" in entry["note"]
    snapshot = json.loads((root / entry["path"]).read_text(encoding="utf-8"))
    assert snapshot["track"]["kind"] == "auto"
    assert snapshot["cues"] == partial["subtitle_tracks"][0]["cues"]
    assert not payload["review_required"] and not (root / "review").exists()
    assert not (root / "work").exists()


def test_no_transcript_run_publishes_minimal_index(work_root):
    result = run_default(
        "https://www.bilibili.com/video/BV1noSubs0",
        work_root,
        fixture=write_fixture(work_root, "asr.json", ASR_FIXTURE),
        fake_whisper=EMPTY_WHISPER,
    )
    payload = _payload(result)
    assert payload["processing_path"] == "未获得文字（转写无结果）"
    run_dir = Path(payload["run_dir"])

    index = json.loads((run_dir / "evidence" / "index.json").read_text(encoding="utf-8"))
    assert index["result_path"] == "content.md"
    assert index["entries"] == []
    assert not (run_dir / "evidence" / "subtitle-cues.json").exists()
    content = (run_dir / "content.md").read_text(encoding="utf-8")
    assert content.count("- 证据索引：evidence/index.json") == 1


def test_asr_run_references_review_instead_of_duplicate_snapshot(work_root):
    result = run_default(
        "https://www.bilibili.com/video/BV1noSubs0",
        work_root,
        fixture=write_fixture(work_root, "asr.json", ASR_FIXTURE),
    )
    payload = _payload(result)
    assert payload["review_required"] is True
    run_dir = Path(payload["run_dir"])

    index = json.loads((run_dir / "evidence" / "index.json").read_text(encoding="utf-8"))
    kinds = {e["kind"] for e in index["entries"]}
    assert kinds == {"review"}
    assert index["entries"][0]["path"] == "review/input.json"
    assert not (run_dir / "evidence" / "subtitle-cues.json").exists()


@pytest.fixture
def run_unavailable_asr(monkeypatch, work_root):
    monkeypatch.syspath_prepend(str(MODULE_DIR / "scripts"))
    import read as read_entry
    from omr import media
    from omr.model import OMRError

    monkeypatch.chdir(work_root)
    monkeypatch.setenv("OMR_FIXTURE", write_fixture(work_root, "asr.json", ASR_FIXTURE))
    bindir = make_fakes(work_root)
    monkeypatch.setenv("PATH", str(bindir), prepend=os.pathsep)
    monkeypatch.setenv("OMR_WHISPER_BIN", str(bindir / "fake-whisper"))
    monkeypatch.setenv("OMR_CALLLOG", str(work_root / "calls.log"))

    def failing_frame(_source, _timestamp, dest):
        if dest.name.startswith("cue-0002"):
            raise OMRError("画面帧提取失败（第 2 条）。")
        dest.write_bytes(b"frame")

    monkeypatch.setattr(media, "extract_frame", failing_frame)
    return lambda: read_entry.main([ASR_FIXTURE["original_url"]])


def test_unavailable_asr_retains_cues(run_unavailable_asr, capsys):
    assert run_unavailable_asr() == 0
    payload = json.loads(capsys.readouterr().out)
    run_dir = Path(payload["run_dir"])
    assert payload["review_status"] == "unavailable"
    assert not payload["review_required"]
    assert "画面帧提取失败" in payload["review_reason"]
    assert not (run_dir / "work").exists() and not (run_dir / "review").exists()

    index = json.loads((run_dir / "evidence/index.json").read_text(encoding="utf-8"))
    entry, = index["entries"]
    assert (entry["kind"], entry["path"]) == ("subtitle", "evidence/subtitle-cues.json")
    snapshot = json.loads((run_dir / entry["path"]).read_text(encoding="utf-8"))
    assert snapshot["track"]["kind"] == "asr"
    assert set(snapshot["track"]) == {"language", "kind"}
    assert snapshot["cues"] == [
        {"start": 0, "end": 3, "text": "转写第一句。"},
        {"start": 4, "end": 9, "text": "转写第二句。"},
    ]


@pytest.mark.parametrize("filename", ["subtitle-cues.json", "index.json"])
def test_unavailable_asr_write_error(
    run_unavailable_asr, capsys, monkeypatch, work_root, filename,
):
    original_replace = Path.replace

    def failing_replace(part, target):
        evidence_dir = target.parent
        if (
            target.name == filename
            and evidence_dir.name == "evidence"
            and evidence_dir.parent.parent == work_root / ".media"
        ):
            raise OSError(f"模拟发布失败：{filename}")
        return original_replace(part, target)

    monkeypatch.setattr(Path, "replace", failing_replace)
    rc = run_unavailable_asr()
    captured = capsys.readouterr()
    assert rc != 0 and not captured.out
    error = json.loads(captured.err)
    run_dir = Path(error["run_dir"])
    state = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert error["stage"] == state["stage"] == "evidence"
    assert error["status"] == state["status"] == "error"
    assert error["error"] == state["error"]
    assert "证据写入失败" in error["error"]
    assert filename in error["error"]
    assert not (run_dir / "evidence/index.json").exists()
    assert not list((run_dir / "evidence").rglob("*.part"))


def test_explicit_output_links_evidence_by_actual_location(work_root):
    out = work_root / "explicit" / "report.md"
    result = run_entry(
        "https://www.bilibili.com/video/BV1sample00",
        out,
        work_root,
        fixture=_reliable_fixture(work_root),
        fakes=False,
    )
    payload = _payload(result)
    run_dir = Path(payload["run_dir"])
    content = out.read_text(encoding="utf-8")
    line = next(l for l in content.splitlines() if l.startswith("- 证据索引："))
    link = line.split("：", 1)[1].strip()
    assert not os.path.isabs(link)
    assert (out.parent / link).resolve() == (run_dir / "evidence" / "index.json").resolve()
    assert not (run_dir / "content.md").exists()
    index = json.loads((run_dir / "evidence" / "index.json").read_text(encoding="utf-8"))
    assert index["result_path"] == str(out)


def test_review_rerender_keeps_evidence_entry(work_root):
    result = run_default(
        "https://www.bilibili.com/video/BV1noSubs0",
        work_root,
        fixture=write_fixture(work_root, "asr.json", ASR_FIXTURE),
    )
    payload = _payload(result)
    run_dir = Path(payload["run_dir"])

    corrections = work_root / "corrections.json"
    corrections.write_text(
        json.dumps({"reviewed_cue_ids": [1, 2], "corrections": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    review = subprocess.run(
        [sys.executable, str(REVIEW_ENTRY), str(run_dir), "--corrections", str(corrections)],
        capture_output=True, text=True,
    )
    assert review.returncode == 0, review.stderr

    content = (run_dir / "content.md").read_text(encoding="utf-8")
    assert content.count("- 证据索引：evidence/index.json") == 1
    assert json.loads((run_dir / "evidence" / "index.json").read_text(encoding="utf-8"))


def test_default_run_rejects_system_temp_root(work_root):
    with tempfile.TemporaryDirectory() as tmp:
        tmp_cwd = Path(tmp) / "run-here"
        tmp_cwd.mkdir()
        result = subprocess.run(
            [sys.executable, str(ENTRY), "https://www.bilibili.com/video/BV1sample00"],
            capture_output=True, text=True, cwd=tmp_cwd,
            env={**os.environ, "OMR_FIXTURE": _reliable_fixture(work_root)},
        )
    assert result.returncode != 0
    payload = json.loads(result.stderr)
    assert "临时" in payload["error"]
    assert not (tmp_cwd / ".media").exists()


def test_default_run_rejects_symlinked_temp_root(work_root):
    real = Path(tempfile.mkdtemp())
    try:
        link = work_root / "linked"
        link.symlink_to(real, target_is_directory=True)
        result = subprocess.run(
            [sys.executable, str(ENTRY), "https://www.bilibili.com/video/BV1sample00"],
            capture_output=True, text=True, cwd=link,
            env={**os.environ, "OMR_FIXTURE": _reliable_fixture(work_root)},
        )
        assert result.returncode != 0
        payload = json.loads(result.stderr)
        assert "临时" in payload["error"]
        assert not (real / ".media").exists()
    finally:
        for child in real.iterdir():
            child.unlink()
        real.rmdir()


def test_explicit_output_in_temp_root_is_rejected(work_root):
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "report.md"
        result = run_entry(
            "https://www.bilibili.com/video/BV1sample00",
            out,
            work_root,
            fixture=_reliable_fixture(work_root),
            fakes=False,
        )
    assert result.returncode != 0
    payload = json.loads(result.stderr)
    assert "临时" in payload["error"]
    assert not out.exists()


def test_old_manifest_without_evidence_path_still_loads(work_root):
    sys.path.insert(0, str(MODULE_DIR / "scripts"))
    from omr.workspace import RunWorkspace  # noqa: E402

    run_dir = work_root / "bilibili-legacy-20260101T000000+0800"
    run_dir.mkdir(parents=True)
    (run_dir / "content.md").write_text("# 旧报告\n", encoding="utf-8")
    manifest = {
        "input_url": "https://www.bilibili.com/video/BVold0000",
        "canonical_url": "https://www.bilibili.com/video/BVold0000",
        "platform": "bilibili",
        "content_id": "BVold0000",
        "status": "success",
        "stage": "complete",
        "processing_path": "人工字幕",
        "result_path": str(run_dir / "content.md"),
    }
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )

    workspace = RunWorkspace.load(run_dir)
    assert workspace.evidence_path is None
    assert workspace.result_path == run_dir / "content.md"


def test_evidence_write_failure_is_a_structured_error(work_root):
    sys.path.insert(0, str(MODULE_DIR / "scripts"))
    from omr.model import OMRError  # noqa: E402
    from omr.workspace import RunWorkspace  # noqa: E402

    workspace = RunWorkspace.create(work_root, "bilibili",
                                    "https://www.bilibili.com/video/BV1sample00")
    workspace.evidence_dir.mkdir(parents=True, exist_ok=True)
    (workspace.evidence_dir / "index.json").write_text("占位", encoding="utf-8")
    try:
        try:
            workspace.write_evidence_atomic(
                "index.json", json.dumps({"version": 1}, ensure_ascii=False)
            )
        except OMRError as exc:
            assert "证据" in str(exc)
        else:
            raise AssertionError("写入到目录占位文件应失败")
    finally:
        (workspace.evidence_dir / "index.json").unlink()


@pytest.mark.parametrize(("platform", "url"), [
    ("douyin", "https://www.douyin.com/note/123"),
    ("xiaohongshu", "https://www.xiaohongshu.com/explore/abc"),
])
@pytest.mark.parametrize(("failure", "operation", "reason", "code", "index"), [
    ("download", "下载", "No such file or directory", 4, 2),
    pytest.param("truncated", "下载", "IncompleteRead", 4, 2, id="truncated"),
    ("partial", "下载", "资源不完整", 4, 2),
    ("nonzero", "OCR", "模型加载失败", 1, 2),
    ("timeout", "OCR", "600 秒", 1, 2),
    ("{}", "OCR", "输出无效", 1, 2),
    ("null", "OCR", "输出无效", 1, 2),
    ('{"text":null}', "OCR", "输出无效", 1, 2),
    ("model:None", "OCR", "OCR 模型未返回图片识别结果", 1, 2),
    ("model:[{}]", "OCR", "无效的 rec_texts", 1, 2),
    ("model:[{'rec_texts': None}]", "OCR", "无效的 rec_texts", 1, 2),
    ("invalid", "OCR", "输出无效", 1, 2),
    pytest.param(r'{"text":"\ud800"}', "OCR", "输出无效", 1, 2, id="surrogate"),
    ("dependency", "OCR", "缺少 PaddleOCR", 3, 1),
    ("launch", "OCR", "worker unavailable", 1, 2),
    ("interrupt", "", "用户中断", 130, 2),
])
def test_cr06_image_error(work_root, monkeypatch, capsys, platform, url,
                          failure, operation, reason, code, index):
    sys.path.insert(0, str(MODULE_DIR / "scripts"))
    import read
    from omr import media, ocr

    fixture = gallery_fixture(work_root)
    cookie = work_root / "fixture-cookies.txt"
    cookie.write_text("secret", encoding="utf-8")
    fixture.update(platform=platform, original_url=url, canonical_url=url, cookie_file=str(cookie))
    fixture["image_items"].append({"index": 3, "url": fixture["image_items"][0]["url"]})
    monkeypatch.setenv("OMR_FIXTURE", write_fixture(work_root, "gallery.json", fixture))
    monkeypatch.chdir(work_root)
    calls = []
    model_failure = failure.startswith("model:")
    run_worker = subprocess.run

    def worker(argv, **kwargs):
        filename = Path(argv[2] if model_failure else argv[1]).name
        calls.append(filename)
        if model_failure:
            return run_worker(argv, **kwargs)
        if filename in {"001.txt", "003.txt"}:
            return subprocess.CompletedProcess(argv, 0, '{"text":"第一张"}', "")
        assert filename == "002.txt"
        if failure == "nonzero":
            return subprocess.CompletedProcess(argv, 1, "", "初始化\n模型加载失败\n")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if failure == "launch":
            raise FileNotFoundError("worker unavailable")
        if failure == "interrupt":
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(argv, 0, failure, "")

    monkeypatch.setattr(ocr.subprocess, "run", worker)
    if model_failure:
        from PIL import Image

        for name in ("img1.txt", "img2.txt"):
            Image.new("RGB", (16, 16)).save(work_root / name, format="PNG")
        model_result = failure.removeprefix("model:")
        (work_root / "paddleocr.py").write_text(textwrap.dedent(f"""\
            from pathlib import Path

            class PaddleOCR:
                def __init__(self, **kwargs):
                    pass

                def predict(self, image):
                    if Path(image).stem == "002":
                        return {model_result}
                    return [{{"rec_texts": ["第一张"]}}]
            """), encoding="utf-8")
        monkeypatch.syspath_prepend(str(work_root))
        monkeypatch.setenv("PYTHONPATH", str(work_root))
        monkeypatch.delenv("OMR_OCR_BIN", raising=False)
    elif failure == "dependency":
        monkeypatch.delenv("OMR_OCR_BIN", raising=False)
        monkeypatch.delitem(sys.modules, "paddleocr", raising=False)
        monkeypatch.setattr(ocr.importlib.util, "find_spec", lambda name: None)
    else:
        monkeypatch.setenv("OMR_OCR_BIN", "fake-ocr")
    if failure == "download":
        (work_root / "img2.txt").unlink()
    elif failure in ("truncated", "partial"):
        from test_subtitle_probe import http_response

        urlopen = media.urlopen

        def open_image(image_url, **kwargs):
            if image_url == fixture["image_items"][1]["url"]:
                if failure == "partial":
                    return http_response(b"Content-Range: bytes 0-4/10\r\n\r\nshort", 206)
                return http_response(b"Content-Length: 10\r\n\r\nshort")
            return urlopen(image_url, **kwargs)

        monkeypatch.setattr(media, "urlopen", open_image)

    old = work_root / "old"
    evidence = old / "evidence"
    evidence.mkdir(parents=True)
    old_index = evidence / "index.json"
    old_index.write_bytes(b'{"entries":[]}')
    out = old / "content.md"
    out.write_bytes(b"old report\n")
    rc = read.main([url, "--output", str(out)])
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)
    assert rc == code and err["stage"] == "processing"
    expected = [reason] if failure == "interrupt" else [f"第 {index} 张", operation, reason]
    assert all(part in err["error"] for part in expected), err
    if failure != "dependency":
        assert calls == (["001.txt"] if operation == "下载" else ["001.txt", "002.txt"])
    else:
        assert calls == []
    run = Path(err["run_dir"])
    saved = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    assert all(saved[k] == err[k] for k in ("status", "stage", "error"))
    assert out.read_bytes() == b"old report\n"
    assert old_index.read_bytes() == b'{"entries":[]}'
    if operation == "OCR" and index == 2:
        assert "002.txt" in err["error"]
    assert not (run / "work/images/003.txt").exists()
    assert not (run / "content.md").exists()
    assert not (run / "evidence/index.json").exists()
    assert not (run / "review/input.json").exists()
    assert not list(run.rglob("*cookie*"))
    assert not cookie.exists()
