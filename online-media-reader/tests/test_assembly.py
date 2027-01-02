"""Verify assembly through the installed entry point and real report files."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from test_evidence import (
    EMPTY_WHISPER,
    RELIABLE_FIXTURE,
    run_default,
    run_unavailable_asr,
)
from test_review import ENTRY, VALID_CORRECTIONS, bind_fixture_file, edit_json, run_read, submit
from test_video_pipeline import ASR_FIXTURE, INCOMPLETE_FIXTURE, write_fixture
from test_xiaohongshu import gallery_fixture


def invoke(run_dir: Path, action: str, *args: str, stdin: bytes = b""):
    entry = ENTRY.with_name("assemble.py")
    assert entry.is_file()
    result = subprocess.run(
        [sys.executable, str(entry), action, str(run_dir), *args],
        input=stdin,
        capture_output=True,
        cwd=run_dir.parent.parent,
    )
    metadata, _, body = result.stdout.partition(b"\n")
    assert metadata, result.stderr.decode()
    return result.returncode, json.loads(metadata), body


def asr_run(work_root, request=None, *, args=(), **metadata):
    fixture = write_fixture(work_root, "asr.json", dict(ASR_FIXTURE, **metadata))
    payload, run_dir = run_read(work_root, fixture, list(args))
    if request is not None:
        completed = submit(run_dir, request, work_root)
        assert completed.returncode == 0, completed.stderr
        payload = json.loads(completed.stdout)
        (work_root / "submitted.json").unlink()
    return payload, run_dir


def reliable_run(work_root, *, args=(), **metadata):
    sample = dict(json.loads(RELIABLE_FIXTURE.read_bytes()), **metadata)
    fixture = write_fixture(work_root, "reliable.json", sample)
    return run_read(work_root, fixture, list(args), url=sample["original_url"])


def files_under(run_dir):
    return {path: path.read_bytes() for path in run_dir.rglob("*") if path.is_file()}


@pytest.mark.parametrize("zero", [False, True])
def test_source_reviewed(work_root, zero):
    request = dict(VALID_CORRECTIONS, corrections=[]) if zero else VALID_CORRECTIONS
    payload, run_dir = asr_run(work_root, request)
    before = files_under(run_dir)
    rc, h, raw = invoke(run_dir, "source")
    assert rc == 0 and h["base"] and h["review_status"] == "reviewed", h
    assert (h["cue_count"], h["frame_count"], h["correction_count"]) == (2, 4, 0 if zero else 1)
    assert raw.decode() == ("转写第一句。" if zero else "画面纠正第一句。") + "转写第二句。"
    assert h["processing_path"] == ("语音转写（ASR）" if zero else "语音转写（ASR）+ 画面字幕校对")
    content = Path(h["result_path"]).read_bytes()
    assert raw == content[h["start"]:h["end"]]
    assert "[00:00:04 → 00:00:09] 转写第二句。" in content.decode()
    assert h["review_reason"] == payload.get("review_reason")
    assert files_under(run_dir) == before


@pytest.mark.parametrize("scenario", ["reliable", "no-package", "with-package"])
def test_source_tracks(work_root, run_unavailable_asr, capsys, scenario):
    if scenario == "reliable":
        payload, run_dir = reliable_run(work_root, args=["--verify-audio"])
        expected = "第一句固定样本字幕。第二句固定样本字幕。"
    elif scenario == "with-package":
        payload, run_dir = asr_run(work_root, {"result": "unavailable", "reason": "无法本地查看原帧"})
        expected = "转写第一句。转写第二句。"
    else:
        assert run_unavailable_asr() == 0
        payload = json.loads(capsys.readouterr().out)
        run_dir = Path(payload["run_dir"])
        expected = "转写第一句。转写第二句。"
    rc, h, raw = invoke(run_dir, "source")
    assert rc == 0 and raw.decode() == expected, h
    assert h["review_status"] == payload["review_status"]
    assert h["review_reason"] == payload.get("review_reason")
    assert h["correction_count"] is None
    assert h["frame_count"] == (4 if scenario == "with-package" else None)


@pytest.mark.parametrize("scenario", ["empty", "partial", "gallery"])
def test_source_skipped(work_root, scenario):
    if scenario == "gallery":
        sample, url = gallery_fixture(work_root), "https://www.xiaohongshu.com/explore/65galler000000000000gal0"
    else:
        sample = INCOMPLETE_FIXTURE if scenario == "partial" else ASR_FIXTURE
        url = sample["original_url"]
    report = run_default(url, work_root, write_fixture(work_root, "sample.json", sample), EMPTY_WHISPER)
    assert report.returncode == 0, report.stderr
    run_dir = Path(json.loads(report.stdout)["run_dir"])
    assert "assembly_evidence" not in json.loads((run_dir / "manifest.json").read_bytes())
    before = files_under(run_dir)
    rc, h, raw = invoke(run_dir, "source")
    assert rc == 0 and h["status"] == "skipped" and "base" not in h and not raw, h
    assert files_under(run_dir) == before


@pytest.mark.parametrize("note_position", ["absent", "before-index", "after-index"])
def test_source_index(work_root, note_position):
    out = work_root / "external" / "report.md"
    out.parent.mkdir()
    payload, run_dir = asr_run(
        work_root, VALID_CORRECTIONS, args=["--output", str(out)],
        author="示例UP主\n\n## 原始字幕\n\n作者提供的文案",
    )
    edit_json(run_dir / "manifest.json", lambda data: data.pop("evidence_path"))
    head, tail = out.read_text().rsplit("## 原始字幕\n", 1)
    note = "- 画面复核：已逐帧复核。\n"
    if note_position == "before-index":
        head = head.replace("- 证据索引：", note + "- 证据索引：", 1)
    elif note_position == "after-index":
        head = head.rstrip("\n") + "\n" + note + "\n"
    out.write_text(head + "## 原始字幕\n" + tail)
    rc, h, raw = invoke(run_dir, "source")
    assert rc == 0 and h["source_text"] == head and "../" in head, h
    assert raw == out.read_bytes()[h["start"]:h["end"]]
    assert payload["result_path"] == str(out)


@pytest.mark.parametrize("scenario", [
    "missing-index", "missing-both-index-links", "index-outside-source", "conflicting-index", "invalid-link", "wrong-result",
    "pending", "cleanup", "missing-frame", "wrong-id", "wrong-frame",
    "wrong-time", "wrong-source", "missing-terminal-state",
])
def test_source_refused(work_root, scenario):
    request = None if scenario == "pending" else VALID_CORRECTIONS
    payload, run_dir = asr_run(work_root, request)
    result = Path(payload["result_path"])
    index = run_dir / "evidence/index.json"
    manifest = run_dir / "manifest.json"
    review_input = run_dir / "review/input.json"
    if scenario == "missing-index":
        index.unlink()
    elif scenario == "missing-both-index-links":
        index.unlink()
        edit_json(manifest, lambda data: data.pop("evidence_path"))
        result.write_text(result.read_text().replace("- 证据索引：evidence/index.json\n", ""))
    elif scenario == "index-outside-source":
        link = "- 证据索引：evidence/index.json\n"
        result.write_text(result.read_text().replace(link, "\n" + link))
    elif scenario == "conflicting-index":
        link = "- 证据索引：evidence/index.json\n"
        result.write_text(result.read_text().replace(link, link + "- 证据索引：other.json\n"))
    elif scenario == "invalid-link":
        result.write_text(result.read_text().replace("证据索引：evidence/", "证据索引：work/../evidence/"))
    elif scenario == "wrong-result":
        edit_json(index, lambda data: data.update(result_path="other.md"))
        bind_fixture_file(run_dir, index)
    elif scenario == "cleanup":
        (run_dir / "work").mkdir()
    elif scenario == "missing-frame":
        (run_dir / "review/frames/cue-0002-p25.jpg").unlink()
    elif scenario == "wrong-id":
        edit_json(review_input, lambda data: data["cues"][0].update(id=3))
        bind_fixture_file(run_dir, review_input)
    elif scenario == "wrong-frame":
        edit_json(
            run_dir / "review/corrections.json",
            lambda data: data["corrections"][0].update(evidence_frames=["review/frames/cue-0002-p50.jpg"]),
        )
    elif scenario == "wrong-time":
        result.write_text(result.read_text().replace("00:00:09", "00:00:08"))
    elif scenario == "wrong-source":
        edit_json(review_input, lambda data: data["content"].update(original_url="https://example.com"))
        bind_fixture_file(run_dir, review_input)
    elif scenario == "missing-terminal-state":
        edit_json(manifest, lambda data: data.pop("review_status"))
    before = files_under(run_dir)
    rc, h, raw = invoke(run_dir, "source")
    assert rc == 1 and h["status"] == "error" and h["error"] and "base" not in h and not raw, h
    details = {"wrong-result": "索引正文", "wrong-id": "登记与 ASR 主轨", "wrong-source": "复核输入的来源"}
    if scenario in details:
        assert details[scenario] in h["error"], h
    assert files_under(run_dir) == before


def write_parts(root, transcript, *, summary="这段视频介绍固定样本。", article="示例视频先提供第一句字幕，再提供第二句字幕。", note=None):
    parts = root / "parts"
    parts.mkdir(exist_ok=True)
    for name, content in (("transcript", transcript), ("summary", summary), ("article", article), ("review-note", note)):
        path = parts / f"{name}.md"
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(content, encoding="utf-8")
    return parts


def take_source(run_dir):
    rc, header, raw = invoke(run_dir, "source")
    assert rc == 0 and header["status"] == "ok", header
    return header, raw


def assemble_draft(run_dir, header, parts):
    return invoke(run_dir, "prepare", "--base", header["base"], "--parts", str(parts))


@pytest.mark.parametrize("external", [False, True])
def test_prepare_boundaries(work_root, external):
    import re

    sample = json.loads(RELIABLE_FIXTURE.read_bytes())
    sample["subtitle_tracks"][0]["cues"][0]["text"] = "第一句\n\n固定样本字幕。"
    output = work_root / "report.md"
    _, run_dir = reliable_run(
        work_root, args=["--verify-audio", "--output", str(output)] if external else ["--verify-audio"],
        author="作者\n\n## 原始字幕\n\n作者的话", summary="平台的摘要",
        subtitle_tracks=sample["subtitle_tracks"],
    )
    first_header, raw = take_source(run_dir)
    result = Path(first_header["result_path"])
    head = first_header["source_text"].encode()
    tail = result.read_bytes()[len(head):]
    assert b"\n\n" in tail and "平台的摘要" in tail.decode() and "转写第二句。" in tail.decode()
    for revise in (False, True):
        transcript = raw.decode() if revise else "第一句固定样本字幕。\n\n第二句固定样本字幕。"
        summary = "这份材料有两句固定字幕。" if revise else "这份样本用两句话演示字幕。"
        article = "### 字幕\n\n样本以第一句开头，再提供第二句。" if revise else "样本使用第一、第二句固定字幕。"
        if revise:
            middle = "## 一句话概括\n\n旧概括。\n\n## 完整版内容\n\n旧文章。\n\n## 旧小节\n\n旧内容。\n\n## 完整字幕\n\n旧字幕。\n\n"
            result.write_bytes(head + middle.encode() + tail)
        before = result.read_bytes()
        header, _ = take_source(run_dir)
        parts = write_parts(work_root, transcript, summary=summary, article=article)
        rc, row, body = assemble_draft(run_dir, header, parts)
        assert rc == 0 and row["draft_version"], row
        draft = Path(row["draft_path"])
        assert draft.parent == result.parent
        assert result.read_bytes() == before and body == draft.read_bytes()
        assert (row["start"], row["end"]) == (0, len(body))
        assert body.startswith(head) and body.endswith(tail)
        middle = body[len(head):-len(tail)].decode()
        assert [s.strip("\r\n") for s in re.split(r"(?m)^(## .+)$", middle)] == [
            "", "## 一句话概括", summary, "## 完整版内容", article, "## 完整字幕", transcript,
        ]
        draft.unlink()


@pytest.mark.parametrize(("change", "expected"), [
    ("breaks", "ok"), ("sign", "error"), ("word", "error"), ("order", "error"),
    ("url", "error"), ("end", "error"), ("extra-end", "error"),
    ("abbreviation", "error"), ("ambiguity", "ok"), ("url-punctuation", "ok"),
    ("leading-percent", "error"), ("leading-price", "error"),
    ("leading-point-sentence", "question"), ("leading-point-drop", "question"),
    ("leading-point-space", "ok"), ("leading-point-separated", "question"),
])
def test_prepare_symbols(work_root, change, expected):
    first = "若利率为 -0.1%，可能……我、我跟他看 U.S. 的 https://example.org/a-b?x=1&y=2，"
    second = "原文说 3 kg，费率 -.5%，金额 $.50，金额为.50元。"
    sample = json.loads(RELIABLE_FIXTURE.read_bytes())
    for cue, text in zip(sample["subtitle_tracks"][0]["cues"], (first, second)):
        cue["text"] = text
    _, run_dir = reliable_run(work_root, subtitle_tracks=sample["subtitle_tracks"])
    base, raw = take_source(run_dir)
    assert raw.decode() == first + second
    transcript = {
        "breaks": first.rstrip("，") + "。\n\n" + second,
        "sign": first.replace("-0.1%", "0.1%") + second,
        "word": first.replace("跟他", "跟他们") + second,
        "order": second + first,
        "url": first.replace("a-b", "ab") + second,
        "end": first,
        "extra-end": first + second + "附加句。",
        "abbreviation": first.replace("U.S.", "US") + second,
        "ambiguity": first.replace("可能……", "可能，") + second,
        "url-punctuation": first.rstrip("，") + ". " + second,
        "leading-percent": first + second.replace("-.5%", "-5%"),
        "leading-price": first + second.replace("$.50", "$50"),
        "leading-point-sentence": first + second.replace("为.50", "为。50"),
        "leading-point-drop": first + second.replace("为.50", "为50"),
        "leading-point-space": first + second.replace("为.50", "为 .50"),
        "leading-point-separated": first + second.replace("为.50", "为. 50"),
    }[change]
    result = Path(base["result_path"])
    original = result.read_bytes()
    rc, row, body = assemble_draft(run_dir, base, write_parts(work_root, transcript))
    assert row["status"] == ("ok" if expected == "question" else expected), row
    assert result.read_bytes() == original
    if expected == "error":
        assert rc == 1 and "位置" in row["error"] and not body
        assert not list(run_dir.glob(".omr-draft-*.md"))
    else:
        assert rc == 0 and transcript in body.decode()
        if change == "ambiguity":
            assert row["questions"]
        if expected == "question":
            assert len(row["questions"]) == 1, row
            question, = row["questions"]
            assert question["source_position"] == raw.decode().index("为.50") + 2
            assert "金额为.50元" in question["source_context"]
        if change == "leading-point-space":
            assert not row["questions"]


@pytest.mark.parametrize(("source", "replacement", "allowed"), [
    ("$.50", "$ .50", True), ("$ .50", "$.50", True),
    ("-.8元", "- .8元", True), ("- .8元", "-.8元", True),
    ("+.8", "+ .8", True), ("- .5%", "-.5%", True),
    ("¥.50", "¥ .50", True), ("￥ .50", "￥.50", True),
    ("$ .50", "$ 50", False), ("+ .8", "+ 8", False),
    ("- .8元", "- 8元", False), ("¥ .50", "¥ 50", False),
    ("￥\u3000.50", "￥.50", True), ("￥.50", "￥\u3000.50", True),
    ("￥\u3000.50", "￥\u300050", False),
    ("$\u00a0.50", "$.50", True), ("$.50", "$\u00a0.50", True),
    ("$\u00a0.50", "$\u00a050", False),
    ("-.8元", "-\t.8元", True), ("-\t.8元", "-.8元", True),
    ("$.50", "$\n.50", False), ("￥.50", "￥\u2028.50", False),
])
def test_prepare_signed_decimal_spacing(work_root, source, replacement, allowed):
    sample = json.loads(RELIABLE_FIXTURE.read_bytes())
    sample["subtitle_tracks"][0]["cues"][0]["text"] = f"本次读数为{source}。"
    _, run_dir = reliable_run(work_root, subtitle_tracks=sample["subtitle_tracks"])
    base, raw = take_source(run_dir)
    result = Path(base["result_path"])
    original = result.read_bytes()
    transcript = raw.decode().replace(source, replacement)
    rc, reply, body = assemble_draft(run_dir, base, write_parts(work_root, transcript))
    assert result.read_bytes() == original
    if allowed:
        assert rc == 0 and not reply["questions"] and transcript in body.decode(), reply
    else:
        assert rc == 1 and "位置" in reply["error"] and repr(source)[1:-1] in reply["error"], reply
        assert not body and not list(result.parent.glob(".omr-draft-*.md"))


@pytest.mark.parametrize("scenario", ["stale", "empty", "heading", "setext", "duplicate-note", "ambiguous-boundary", "bad-draft-source"])
def test_prepare_refused(work_root, scenario):
    payload, run_dir = asr_run(work_root, {"result": "unavailable", "reason": "无法查看原帧"})
    result = Path(payload["result_path"])
    note = "- 画面复核：未完成，无法查看原帧。"
    if scenario == "duplicate-note":
        result.write_text(result.read_text().replace("\n\n## 原始字幕", "\n" + note + "\n\n## 原始字幕"))
    if scenario == "ambiguous-boundary":
        result.write_text(result.read_text().replace("## 原始字幕", "## 一句话概括\n\n旧文\n\n## 原始字幕"))
        before = result.read_bytes()
        rc, h, _ = invoke(run_dir, "source")
        assert rc == 1 and h["error"] and result.read_bytes() == before
        return
    base, raw = take_source(run_dir)
    if scenario == "stale":
        result.write_bytes(result.read_bytes() + b"\n")
    before = result.read_bytes()
    article = {"empty": "  ", "heading": "## 越级小标题", "setext": "越级小标题\n==="}.get(scenario, "转写先后提供两句话。")
    notes = {"duplicate-note": note, "bad-draft-source": "- 证据索引：missing.json"}
    parts = write_parts(work_root, raw.decode(), article=article, note=notes.get(scenario))
    rc, h, _ = assemble_draft(run_dir, base, parts)
    assert rc == 1 and h["error"], h
    assert result.read_bytes() == before
    assert not list(run_dir.glob(".omr-draft-*.md"))


@pytest.mark.parametrize(("request_data", "note"), [
    ({"result": "unavailable", "reason": "无法读取本机图片"}, "- 画面复核：未完成，无法读取本机图片。"),
    (VALID_CORRECTIONS, "- 画面复核：已逐帧查看，依据可归属的画面字幕校正一条。"),
])
def test_prepare_review_note_and_probe(work_root, request_data, note):
    sample = json.loads(RELIABLE_FIXTURE.read_bytes())
    sample["subtitle_tracks"][0]["cues"][0]["end"] = 0
    payload, run_dir = asr_run(work_root, request_data, subtitle_tracks=sample["subtitle_tracks"])
    base, raw = take_source(run_dir)
    original_head = base["source_text"].encode()
    assert "> 在线字幕探测" in original_head.decode()
    parts = write_parts(work_root, raw.decode(), note=note)
    rc, row, body = assemble_draft(run_dir, base, parts)
    assert rc == 0 and body.count(note.encode()) == 1, row
    assert body.replace(note.encode() + b"\n", b"", 1).startswith(original_head)
    result = Path(payload["result_path"])
    original = result.read_bytes()
    assert body.endswith(original[len(original_head):]) and result.read_bytes() == original
    result.write_bytes(body)
    current, _ = take_source(run_dir)
    (parts / "review-note.md").unlink()
    rc, row, body = assemble_draft(run_dir, current, parts)
    assert rc == 0 and body.count(note.encode()) == 1, row


def test_prepare_can_read_back_a_truncated_long_draft(work_root):
    sample = json.loads(RELIABLE_FIXTURE.read_bytes())
    paragraph = "如果这个前提成立，也许可以继续。若条件不成立，先不要更改 -0.1% 的设定。\n" * 150
    sample["subtitle_tracks"][0]["cues"][0]["text"] = paragraph
    _, run_dir = reliable_run(work_root, subtitle_tracks=sample["subtitle_tracks"])
    base, raw = take_source(run_dir)
    parts = write_parts(work_root, raw.decode(), article=paragraph * 2)
    rc, row, body = assemble_draft(run_dir, base, parts)
    assert rc == 0 and len(body) > 50_000, row
    with Path(row["draft_path"]).open("rb") as draft:
        kept = body[:1023]
        draft.seek(row["start"] + len(kept))
        rest = b"".join(iter(lambda: draft.read(4096), b""))
    assert (kept + rest).decode() == body.decode()
    assert len(kept) + len(rest) == row["end"]


@pytest.mark.parametrize("phase", ["header", "write", "flush"])
def test_prepare_closed_pipe(work_root, phase):
    payload, run_dir = reliable_run(work_root)
    header, raw = take_source(run_dir)
    result = Path(payload["result_path"])
    record = run_dir / "evidence/verification.md"
    record.write_text("旧核对记录。")
    before, old_record = result.read_bytes(), record.read_bytes()
    # Keep the body small for the flush case, and pipe-sized for a blocked write.
    article = "正文段落。" * (1 if phase == "flush" else 20000)
    parts = write_parts(work_root, raw.decode(), article=article)
    args = [str(ENTRY.with_name("assemble.py")), "prepare", str(run_dir), "--base", header["base"], "--parts", str(parts)]
    if phase == "flush":
        args = ["-c", """
import runpy
import sys

stream = sys.stdout

class Pipe:
    def write(self, data):
        size = stream.buffer.write(data)
        sys.stdin.read(1)
        return size

    def flush(self):
        stream.buffer.flush()

class Output:
    buffer = Pipe()
    write = stream.write
    flush = stream.flush

sys.stdout = Output()
sys.argv = sys.argv[1:]
sys.path.insert(0, sys.argv[0].rsplit('/', 1)[0])
runpy.run_path(sys.argv[0], run_name='__main__')
""", *args]
    substitute = None
    with subprocess.Popen([sys.executable, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        if phase != "header":
            # Stop the child after the header so the parent can close the pipe
            # before allowing the buffered body to write or flush.
            metadata = child.stdout.readline()
            row = json.loads(metadata)
            assert row["status"] == "ok", row
            if phase == "write":
                draft = Path(row["draft_path"])
                rep = draft.with_suffix(".replacement")
                rep.write_bytes(b"replacement")
                rep.replace(draft)
                substitute = draft
        child.stdout.close()
        child.stdin.close()
        assert child.wait(timeout=30) != 0
    assert result.read_bytes() == before and record.read_bytes() == old_record
    assert list(result.parent.glob(".omr-draft-*.md")) == ([substitute] if substitute else [])
    if substitute:
        assert substitute.read_bytes() == b"replacement"


def publication_notes(**changes):
    return {
        "approved": True,
        "sources": "逐段核对第一句和第二句，见[索引](index.json)。",
        "semantic": "按原文逐句核对完整字幕，文章和概括均与原文一致。已独立复读本轮整稿。",
        "gaps": [],
        **changes,
    }


def approved_draft(work_root, *, asr=False, external=False, author=None, **fragments):
    output = work_root / "阅读稿.md"
    args = ["--output", str(output)] if external else []
    metadata = {"author": author} if author is not None else {}
    if asr:
        payload, run_dir = asr_run(work_root, VALID_CORRECTIONS, args=args, **metadata)
    else:
        payload, run_dir = reliable_run(work_root, args=args, **metadata)
    header, raw = take_source(run_dir)
    if asr:
        fragments.setdefault("note", "- 画面复核：已查看登记原帧，依据画面校正一条。")
    rc, draft, body = assemble_draft(run_dir, header, write_parts(work_root, raw.decode(), **fragments))
    assert rc == 0, draft
    record = run_dir / "evidence/verification.md"
    record.write_text("旧核对结论，已过期。\n", encoding="utf-8")
    return run_dir, Path(payload["result_path"]), draft, body, record


def publish_draft(run_dir, draft, notes, *flags):
    return invoke(
        run_dir, "publish", "--draft-version", draft["draft_version"], *flags,
        stdin=json.dumps(notes, ensure_ascii=False).encode(),
    )


def call_publish_in_process(monkeypatch, capsys, run_dir, draft, notes, replace):
    from io import StringIO
    import os
    import assemble

    replaces = []
    real_replace = os.replace

    def track_replace(source, target):
        replaces.append(Path(target))
        replace(source, target, real_replace)

    with monkeypatch.context() as patch:
        patch.setattr(assemble.os, "replace", track_replace)
        patch.setattr(sys, "stdin", StringIO(json.dumps(notes, ensure_ascii=False)))
        rc = assemble.main(["publish", str(run_dir), "--draft-version", draft["draft_version"]])
        row = json.loads(capsys.readouterr().out)
    return rc, row, replaces


def test_publish_article_source_field(work_root):
    article = "转写提到这个例子。\n\n- 处理路径：人工字幕"
    run_dir, result, draft, body, _ = approved_draft(work_root, article=article)
    rc, row, _ = publish_draft(run_dir, draft, publication_notes())
    assert rc == 0 and row["replaced"] and row["record_ready"], row
    current, _ = take_source(run_dir)
    assert current["source_text"].count("- 处理路径：人工字幕") == 1
    assert result.read_bytes() == body and article.encode() in body


@pytest.mark.parametrize("asr", [False, True])
def test_conflicting_source_fields_around_index(work_root, asr):
    author = "原作者\n- 处理路径：图片 OCR"
    article = "文中示例\n\n- 作者：另一人"
    run, result, draft, body, _ = approved_draft(work_root, asr=asr, author=author, article=article)
    assert publish_draft(run, draft, publication_notes())[0] == 0
    assert author.encode() in body and article.encode() in body
    link = "- 证据索引：evidence/index.json\n".encode()
    assert link in body
    for field in ("处理路径：图片 OCR", "平台：其他平台", "原始 URL：https://example.invalid", "作者：另一人"):
        line = f"- {field}\n".encode()
        for replacement in (line + link, link + line):
            result.write_bytes(body.replace(link, replacement, 1))
            before = files_under(run)
            rc, row, output = invoke(run, "source")
            assert rc == 1 and "重复标记字节位置" in row["error"] and not output, (field, row)
            assert files_under(run) == before


@pytest.mark.parametrize("asr", [False, True])
def test_refuse_duplicate_source_marker_outside_verified_fields(work_root, asr):
    run_dir, result, draft, _, record = approved_draft(work_root, asr=asr)
    assert publish_draft(run_dir, draft, publication_notes())[0] == 0
    base, raw = take_source(run_dir)
    body = result.read_bytes()
    platform = body.index("- 平台：".encode())
    author = body.index("- 作者：".encode())
    summary = body.index("## 一句话概括\n".encode())
    result.write_bytes(body[:summary] + body[platform:author] + b"\n" + body[summary:])
    before = files_under(run_dir)
    parts = write_parts(work_root, raw.decode())
    for rc, row, output in (invoke(run_dir, "source"), assemble_draft(run_dir, base, parts)):
        assert rc == 1 and "重复标记字节位置" in row["error"] and not output, row
    assert record.is_file() and files_under(run_dir) == before
    assert not list(result.parent.glob(".omr-draft-*.md"))


@pytest.mark.parametrize("layout", [
    "two-fields", "whole-list", "missing-last-chapter", "after-author", "after-author-missing-last",
])
def test_refuse_published_chapters_before_source_fields(work_root, layout):
    run_dir, result, draft, _, record = approved_draft(work_root, article="旧文段落。")
    assert publish_draft(run_dir, draft, publication_notes())[0] == 0
    base, raw = take_source(run_dir)
    heading = "## 一句话概括".encode()
    head, chapters_and_tail = result.read_bytes().split(heading, 1)
    start_field = {
        "whole-list": "- 平台：",
        "after-author": "- 发布时间：",
        "after-author-missing-last": "- 发布时间：",
    }.get(layout, "- 处理路径：")
    start = head.index(start_field.encode())
    fields = head[start:].rstrip(b"\n") + b"\n"
    raw_heading = "## 原始字幕\n".encode()
    if layout in ("missing-last-chapter", "after-author-missing-last"):
        chapters_and_tail = (chapters_and_tail.split("## 完整字幕\n".encode(), 1)[0]
                             + raw_heading + chapters_and_tail.split(raw_heading, 1)[1])
    damaged = head[:start] + b"\n" + heading + chapters_and_tail.replace(
        raw_heading, fields + b"\n" + raw_heading, 1,
    )
    result.write_bytes(damaged)
    before = files_under(run_dir)
    original_record = record.read_bytes()
    parts = write_parts(work_root, raw.decode(), article="新文段落。")
    for rc, reply, body in (invoke(run_dir, "source"), assemble_draft(run_dir, base, parts)):
        assert rc == 1 and "派生章节" in reply["error"] and "位置" in reply["error"], reply
        assert "base" not in reply and "draft_version" not in reply and not body
    assert files_under(run_dir) == before
    assert result.read_bytes() == damaged and record.read_bytes() == original_record
    assert not list(result.parent.glob(".omr-draft-*.md"))


@pytest.mark.parametrize("asr", [False, True])
def test_identical_body_has_distinct_source_boundaries(work_root, asr):
    original = work_root / "original"
    original.mkdir()
    run, report, draft, _, record = approved_draft(original, asr=asr, note=None, article="本次旧章。")
    assert publish_draft(run, draft, publication_notes())[0] == 0
    body = report.read_text()
    head, rest = body.split("## 一句话概括\n", 1)
    fields, middle = head[head.index("- 发布时间："):], "## 一句话概括\n" + rest
    chapters, raw = middle.split("## 原始字幕\n", 1)
    damaged = head.removesuffix(fields) + "\n" + chapters + fields + "## 原始字幕\n" + raw
    author = damaged.split("- 作者：", 1)[1].split("\n- 发布时间：", 1)[0]
    report.write_text(damaged)
    before = record.read_bytes()
    original_rc, error, _ = invoke(run, "source")
    assert original_rc == 1 and "字节位置" in error["error"], error
    assert report.read_text() == damaged and record.read_bytes() == before
    assert not list(report.parent.glob(".omr-draft-*.md"))

    rendered = work_root / "rendered"
    rendered.mkdir()
    if asr:
        payload, rendered_run = asr_run(rendered, VALID_CORRECTIONS, author=author)
    else:
        payload, rendered_run = reliable_run(rendered, author=author)
    assert Path(payload["result_path"]).read_bytes() == report.read_bytes()
    header, _ = take_source(rendered_run)
    assert "本次旧章。" in header["source_text"]
    material = "review/input.json" if asr else "evidence/index.json"
    (run / material).write_bytes((rendered_run / material).read_bytes())
    before_files = files_under(run)
    rc, reply, output = invoke(run, "source")
    assert rc == 1 and material in reply["error"] and "同轮证据绑定" in reply["error"] and not output
    assert files_under(run) == before_files


@pytest.mark.parametrize("asr", [False, True])
@pytest.mark.parametrize("metadata_field", ["title", "author"])
def test_source_multiline_field_with_heading(work_root, asr, metadata_field):
    field = "第一行\n\n## 完整字幕\n\n最后一行"
    metadata = {metadata_field: field, "published_at": None, "duration": None}
    if asr:
        _, run = asr_run(work_root, VALID_CORRECTIONS, **metadata)
    else:
        _, run = reliable_run(work_root, **metadata)
    header, _ = take_source(run)
    assert field in header["source_text"]


@pytest.mark.parametrize("proof", ["legacy", "wrong-digest", "null"])
def test_source_preamble_evidence(work_root, proof):
    _, run = reliable_run(work_root)
    index = run / "evidence/index.json"
    declared = json.loads(index.read_bytes())["source_preamble"]
    if proof == "legacy":
        edit_json(run / "manifest.json", lambda data: data.pop("assembly_evidence"))
        edit_json(index, lambda data: data.pop("source_preamble"))
        take_source(run)
        return
    invalid = {**declared, "sha256": "0" * 64} if proof == "wrong-digest" else None
    edit_json(index, lambda data: data.update(source_preamble=invalid))
    # 在索引归属已确认的条件下，继续独立验证来源前缀。
    bind_fixture_file(run, index)
    before = files_under(run)
    rc, row, raw = invoke(run, "source")
    assert rc == 1 and "来源" in row["error"] and "base" not in row and not raw
    assert files_under(run) == before


@pytest.mark.parametrize("case", ["asr", "before-platform", "before-path"])
def test_source_legacy_partial_metadata(work_root, case):
    if case == "asr":
        _, run = asr_run(work_root, VALID_CORRECTIONS, author="作者甲", published_at=None)
        source = run / "review/input.json"
        edit_json(source, lambda data: data["content"].pop("published_at"))
    else:
        _, run = reliable_run(work_root, author="作者甲")
        edit_json(run / "evidence/index.json", lambda data: data.pop("source_preamble"))
    edit_json(run / "manifest.json", lambda data: data.pop("assembly_evidence"))
    header, _ = take_source(run)
    if case == "asr":
        edit_json(source, lambda data: data["content"].update(author="另一人"))
    else:
        result = Path(header["result_path"])
        text = result.read_text(encoding="utf-8")
        marker = "- 平台：" if case == "before-platform" else "- 处理路径："
        result.write_text(text.replace(marker, "- 作者：另一人\n" + marker, 1), encoding="utf-8")
    before = files_under(run)
    rc, reply, raw = invoke(run, "source")
    assert rc == 1 and "字节位置" in reply["error"] and not raw
    assert files_under(run) == before


@pytest.mark.parametrize("asr", [False, True])
def test_source_legacy_checks_available_preamble(work_root, asr):
    if asr:
        _, run = asr_run(work_root, VALID_CORRECTIONS, author="作者甲\n第二行")
    else:
        _, run = reliable_run(work_root, author="作者甲\n第二行")
    edit_json(run / "manifest.json", lambda data: data.pop("assembly_evidence"))
    header, _ = take_source(run)
    result = Path(header["result_path"])
    original = result.read_bytes()
    assert "作者甲" in header["source_text"]
    result.write_bytes(original.replace("作者甲".encode(), "作者乙".encode(), 1))
    before = files_under(run)
    rc, reply, raw = invoke(run, "source")
    assert rc == 1 and "来源字段与同版证据不一致" in reply["error"] and not raw
    assert files_under(run) == before


@pytest.mark.parametrize("asr", [False, True])
def test_source_legacy_ambiguous_multiline_field(work_root, asr):
    author = "第一行\n\n## 完整字幕\n\n最后一行"
    if asr:
        _, run = asr_run(work_root, VALID_CORRECTIONS, author=author)
    else:
        _, run = reliable_run(work_root, author=author)
    take_source(run)
    edit_json(run / "manifest.json", lambda data: data.pop("assembly_evidence"))
    before = files_under(run)
    rc, row, raw = invoke(run, "source")
    assert rc == 1 and "属于来源字段还是旧派生章节" in row["error"] and not raw
    assert files_under(run) == before


@pytest.mark.parametrize("asr", [False, True])
@pytest.mark.parametrize("change", ["primary", "missing", "null"])
def test_source_bindings_are_required_when_declared(work_root, asr, change):
    if asr:
        _, run = asr_run(work_root, VALID_CORRECTIONS)
        material = "review/input.json"
    else:
        _, run = reliable_run(work_root)
        material = "evidence/subtitle-cues.json"
    state = run / "manifest.json"
    assert json.loads(state.read_bytes())["assembly_evidence"] == {
        path: hashlib.sha256((run / path).read_bytes()).hexdigest()
        for path in ("evidence/index.json", material)
    }
    if change == "primary":
        primary = run / material
        primary.write_bytes(primary.read_bytes() + b"\n")
    elif change == "missing":
        edit_json(state, lambda data: data["assembly_evidence"].pop(material))
    else:
        edit_json(state, lambda data: data.update(assembly_evidence=None))
    before = files_under(run)
    rc, reply, output = invoke(run, "source")
    assert rc == 1 and "同轮证据绑定" in reply["error"] and not output
    assert files_under(run) == before


@pytest.mark.parametrize("change", ["report", "frame", "draft", "same-byte-draft-substitute"])
def test_publish_stale(work_root, change):
    run_dir, result, draft, body, record = approved_draft(work_root, asr=change == "frame")
    path = Path(draft["draft_path"])
    old_record = record.read_bytes()
    if change == "report":
        result.write_bytes(result.read_bytes() + b"\n")
    elif change == "frame":
        frame = run_dir / "review/frames/cue-0001-p50.jpg"
        frame.write_bytes(frame.read_bytes() + b"altered")
    elif change == "draft":
        path.write_bytes(body + b"\n")
    else:
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(body)
        replacement.replace(path)
        substitute_id = path.stat().st_ino
    current = result.read_bytes()
    rc, row, _ = publish_draft(run_dir, draft, publication_notes())
    assert rc == 1 and not row["replaced"] and not row["record_ready"], row
    assert result.read_bytes() == current and record.read_bytes() == old_record
    if change == "same-byte-draft-substitute":
        assert path.stat().st_ino == substitute_id and path.read_bytes() == body
    else:
        assert not path.exists()


@pytest.mark.parametrize("scenario", ["unapproved", "missing-sources", "bad-link", "file-as-directory", "interrupt", "replace-failed", "bad-layout"])
def test_publish_rejected(work_root, monkeypatch, capsys, scenario):
    run_dir, result, draft, _, record = approved_draft(work_root)
    before, old_record = result.read_bytes(), record.read_bytes()
    notes = publication_notes()
    if scenario in ("interrupt", "replace-failed"):
        def refuse(source, target, real_replace):
            assert Path(target) == result
            if scenario == "interrupt":
                raise KeyboardInterrupt
            raise OSError("injected report replacement failure")
        rc, row, calls = call_publish_in_process(monkeypatch, capsys, run_dir, draft, notes, refuse)
        assert calls == [result]
    else:
        if scenario == "unapproved":
            notes["approved"] = False
        elif scenario == "missing-sources":
            del notes["sources"]
        elif scenario == "bad-layout":
            from hashlib import sha256

            version = json.loads(draft["draft_version"])
            path = Path(version["draft_path"])
            body = path.read_bytes().replace("## 完整版内容".encode(), "## 一句话概括".encode())
            path.write_bytes(body)
            version["body_sha"] = sha256(body).hexdigest()
            draft["draft_version"] = json.dumps(version)
        elif scenario == "file-as-directory":
            notes["sources"] = "[错误索引](index.json/.)"
        else:
            notes["sources"] = "[越界引用](../manifest.json)"
        rc, row, _ = publish_draft(run_dir, draft, notes)
    assert rc == 1 and not row["replaced"] and not row["record_ready"], row
    assert result.read_bytes() == before and record.read_bytes() == old_record
    assert not Path(draft["draft_path"]).exists()


@pytest.mark.parametrize("change", ["same", "report", "evidence"])
def test_publish_record_only(work_root, monkeypatch, capsys, change):
    author = "示例作者\n## 完整字幕\n作者补充"
    run_dir, result, draft, body, record = approved_draft(
        work_root, author=author, article="原文中的列表：\n\n- 处理路径：人工字幕"
    )
    before = record.read_bytes()
    notes = publication_notes(gaps=["失败：历史记录写入演练。", "未验：原音。", "经批准暂缓：独立外部核验。"])

    def fail_record(source, target, real_replace):
        if Path(target) == record:
            raise OSError("injected verification record failure")
        real_replace(source, target)

    rc, row, calls = call_publish_in_process(monkeypatch, capsys, run_dir, draft, notes, fail_record)
    assert calls == [result, record]
    assert rc == 1 and row["replaced"] and not row["record_ready"], row
    assert result.read_bytes() == body and record.read_bytes() == before
    assert not Path(draft["draft_path"]).exists()
    assert set(p.name for p in record.parent.iterdir()) == {"index.json", "subtitle-cues.json", "verification.md"}

    if change == "report":
        result.write_bytes(body + b"\n")
    elif change == "evidence":
        index = run_dir / "evidence/index.json"
        index.write_bytes(index.read_bytes() + b"\n")
    identity = result.stat().st_ino
    current = result.read_bytes()
    rc, row, _ = publish_draft(run_dir, draft, notes, "--record-only")
    assert result.stat().st_ino == identity and result.read_bytes() == current
    assert not row["replaced"] and not Path(draft["draft_path"]).exists()
    if change == "same":
        assert rc == 0 and row["record_ready"], row
        current_head, _ = take_source(run_dir)
        assert f"- 作者：{author}\n" in current_head["source_text"]
        text = record.read_text()
        assert notes["semantic"] in text
        assert "- 失败：历史记录写入演练。" in text
        assert "- 未验：原音。" in text
        assert "- 经批准暂缓：独立外部核验。" in text
        assert "- 通过：" in text
    else:
        assert rc == 1 and not row["record_ready"] and record.read_bytes() == before, row


@pytest.mark.parametrize("external", [False, True])
def test_publish_verified(work_root, external):
    separator = "\n\n" if external else "\n"
    author = separator.join(("示例作者", "## 完整字幕", "作者补充"))
    run_dir, result, draft, body, record = approved_draft(work_root, asr=True, external=external, author=author)
    head, _ = take_source(run_dir)
    protected = result.read_bytes()[len(head["source_text"].encode()):]
    assert f"- 作者：{author}\n" in head["source_text"]
    frame_link = "../review/frames/cue-0002-p50.jpg"
    old_reference = f"[仍适用的原帧]({frame_link})"
    old_drill = "旧稿保留演练含一次写入失败，本轮独立复读通过。"
    old_gap = "待听校的样本缺口仍有记录。"
    record.write_text(f"旧实体结论\n{old_reference}\n[过期帧](../review/frames/stale.jpg)\n{old_drill}\n{old_gap}\n")
    old_failure = "历史替换失败演练已核实保留旧稿。"
    notes = publication_notes(sources=f"逐段对照 {old_reference} 和最新原文。", semantic=old_drill, gaps=[f"失败：{old_failure}", old_gap])
    rc, row, _ = publish_draft(run_dir, draft, notes)
    assert rc == 0 and row["replaced"] and row["record_ready"], row
    assert result.read_bytes() == body and body.endswith(protected)
    assert "- 画面复核：" in body.decode()
    assert not Path(draft["draft_path"]).exists()
    text = record.read_text()
    for part in (old_reference, old_drill, old_gap, old_failure, "画面字幕校对", "非空", "登记帧", "纠正数"):
        assert part in text
    assert "旧实体结论" not in text and "stale.jpg" not in text
    assert "登记帧数：4" in text and "纠正数：1" in text
    for link in ("index.json", "../review/input.json", "../review/corrections.json", frame_link):
        assert f"({link})" in text and (record.parent / link).is_file()

    expected_head, _ = take_source(run_dir)
    # 重整时三项逐次更新，始终由同一结果路径交付。
    for turn in (1, 2):
        if turn == 1:
            head_text = expected_head["source_text"]
            old = result.read_text().removeprefix(head_text).replace("## 一句话概括\n", "   ## 一句话概括\n").replace(
                "## 完整版内容\n", "## 完整版内容 ##\n"
            ).replace("## 完整字幕\n", "## 完整字幕  \n")
            result.write_text(head_text + old)
        header, raw = take_source(run_dir)
        assert header["source_text"] == expected_head["source_text"]
        source_head = header["source_text"].encode()
        summary, article = f"第 {turn} 次重整概括。", f"第 {turn} 次重整全文。"
        rc, draft, updated = assemble_draft(run_dir, header, write_parts(
            work_root, raw.decode(), summary=summary, article=article
        ))
        assert rc == 0, draft
        notes = publication_notes(sources=notes["sources"], semantic=f"第 {turn} 轮复读。{old_drill}", gaps=notes["gaps"])
        rc, row, _ = publish_draft(run_dir, draft, notes)
        assert rc == 0 and row["record_ready"] and row["replaced"], row
        middle = f"## 一句话概括\n\n{summary}\n\n## 完整版内容\n\n{article}\n\n## 完整字幕\n\n{raw.decode()}\n\n"
        assert result.read_bytes() == updated == source_head + middle.encode() + protected
        assert source_head.count("- 画面复核：".encode()) == 1 and b"###" not in source_head
        text = record.read_text()
        assert notes["semantic"] in text and "各一次" in text
        assert old_reference in text and (record.parent / frame_link).is_file()
        assert f"- 失败：{old_failure}" in text.splitlines() and f"- 未验：{old_gap}" in text.splitlines()
        if turn == 2:
            assert "第 1 轮复读" not in text
        assert not list(result.parent.glob(".omr-draft-*.md"))
    assert (run_dir / "content.md").is_file() != external
    assert list(record.parent.glob("verification*.md")) == [record]
