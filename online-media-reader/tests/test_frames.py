"""从辅助入口核对分组、逐条判定和失败后的本轮状态。"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Optional

import pytest

import test_assembly
import test_review
import test_video_pipeline
from test_assembly import asr_run, files_under
from test_review import ENTRY, VALID_CORRECTIONS, _bump_input_version, edit_json


@pytest.fixture
def folder(work_root):
    path = work_root / "scratch"
    path.mkdir()
    return path


def frames(run: Path, folder: Path, *args: str, batch: Optional[dict] = None) -> subprocess.CompletedProcess:
    entry = ENTRY.with_name("frames.py")
    assert entry.is_file()
    return subprocess.run(
        [sys.executable, str(entry), str(run), str(folder), *args],
        input=b"" if batch is None else json.dumps(batch).encode("ascii"),
        capture_output=True,
        cwd=run.parent.parent,
    )


def next_page(run, folder, limit=1, batch=None):
    result = frames(run, folder, "--next", str(limit), batch=batch)
    assert result.returncode == 0, result.stderr.decode()
    return json.loads(result.stdout)


def assert_refused(result):
    assert result.returncode == 1 and result.stderr and not result.stdout, result


def test_next_budget(work_root, folder, monkeypatch):
    monkeypatch.setattr(
        test_video_pipeline, "FAKE_WHISPER", test_video_pipeline.FAKE_WHISPER.replace('"end": 3.0', '"end": 4.0'),
    )
    _, run = asr_run(work_root)
    before = files_under(run)
    one = next_page(run, folder, 3)
    both = next_page(run, folder, 4)
    assert (one["confirmed"], one["remaining"]) == (0, 2)
    assert one["cues"] == both["cues"][:1]
    assert [len(c["frames"]) for c in both["cues"]] == [1, 3]
    data = json.loads(before[run / "review/input.json"])
    assert both["cues"] == data["cues"] and both["cues"][0]["end"] == 4
    assert both["run_dir"] == str(run.resolve())
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert both["input_sha256"] == hashlib.sha256(canonical).hexdigest()
    assert frames(run, folder, "--next", "0").returncode == 2
    assert not list(folder.iterdir()) and files_under(run) == before


@pytest.mark.parametrize("state", ["unfinished", "binding", "version", "terminal", "empty-object"])
def test_next_refused(work_root, folder, state):
    _, run = asr_run(work_root, VALID_CORRECTIONS if state == "terminal" else None)
    if state == "unfinished":
        edit_json(run / "manifest.json", lambda m: m.update(status="running", stage="delivering"))
    elif state == "binding":
        path = run / "review/input.json"
        path.write_bytes(path.read_bytes() + b"\n")
    elif state == "version":
        _bump_input_version(run)
    before = files_under(run)
    for _ in range(2):
        result = frames(run, folder, "--next", "1", batch={} if state == "empty-object" else None)
        assert_refused(result)
        assert files_under(run) == before and not list(folder.iterdir())


def batch_for(run: Path, group: dict, decisions: list) -> dict:
    """在测试内模拟本组图像回包。"""
    return {
        "received": {
            "run_dir": group["run_dir"], "input_sha256": group["input_sha256"],
            "frames": [
                {"path": path, "sha256": hashlib.sha256((run / path).read_bytes()).hexdigest()}
                for cue in group["cues"] for path in cue["frames"]
            ],
        },
        "decisions": decisions,
    }


KEEP = {"id": 1, "decision": "keep", "reason": '保留“原话”，包含 "引号"\n以及反斜线\\。'}
CORRECT = {"id": 2, "decision": "correct", "reason": "末帧显示逐字字幕", "text": "画面纠正第二句。", "use": [3]}


def test_record_group(work_root, folder):
    _, run = asr_run(work_root)
    before = files_under(run)
    first = batch_for(run, next_page(run, folder), [KEEP])
    page = next_page(run, folder, batch=first)
    assert page["confirmed"] == 1 and len(page["cues"][0]["frames"]) == 3
    last = batch_for(run, page, [CORRECT])
    done = next_page(run, folder, batch=last)
    assert (done["confirmed"], done["remaining"], done["cues"]) == (2, 0, [])
    state = json.loads((folder / "decisions.json").read_bytes())
    assert state == {
        "run_dir": done["run_dir"], "input_sha256": done["input_sha256"],
        "items": [
            {**KEEP, "frames": first["received"]["frames"]},
            {**CORRECT, "frames": last["received"]["frames"]},
        ],
    }
    assert files_under(run) == before


@pytest.mark.parametrize("case", ["foreign-receipt", "foreign-record", "stale-receipt", "stale-record"])
def test_group_origin(work_root, folder, case):
    _, run = asr_run(work_root)
    _, other = asr_run(work_root)
    before = {p: files_under(p) for p in (run, other)}
    first = batch_for(run, next_page(run, folder), [KEEP])
    foreign = batch_for(other, next_page(other, folder), [KEEP])
    assert first["received"]["frames"] == foreign["received"]["frames"] and run != other
    batch = first
    if case == "foreign-receipt":
        batch = foreign
    elif case == "stale-receipt":
        batch["received"]["input_sha256"] = "0" * 64
    else:
        if case == "foreign-record":
            next_page(other, folder, batch=foreign)
        else:
            next_page(run, folder, batch=first)
            edit_json(folder / "decisions.json", lambda data: data.update(input_sha256="0" * 64))
        batch = None
    saved = files_under(folder)
    assert_refused(frames(run, folder, "--next", "1", batch=batch))
    assert files_under(folder) == saved
    assert all(files_under(p) == original for p, original in before.items())


@pytest.mark.parametrize("case", [
    "skip", "duplicate-id", "bool-id", "no-reason", "missing-frame", "duplicate-frame",
    "foreign-frame", "wrong-digest", "empty-text", "no-use", "duplicate-use", "zero-use",
    "beyond-use", "bool-use", "keep-correction", "old-id",
])
def test_group_invalid(work_root, folder, case):
    _, run = asr_run(work_root)
    before = files_under(run)
    group = next_page(run, folder, 4)
    batch = batch_for(run, group, [dict(KEEP), dict(CORRECT)])
    decisions = batch["decisions"]
    receipts = batch["received"]["frames"]
    last = decisions[-1]
    if case == "skip":
        decisions.pop(0)
        receipts.pop(0)
    elif case == "duplicate-id":
        decisions.append(dict(last, revise=True))
    elif case == "bool-id":
        decisions[0]["id"] = True
    elif case == "no-reason":
        del last["reason"]
    elif case == "missing-frame":
        receipts.pop()
    elif case == "duplicate-frame":
        receipts.append(receipts[-1])
    elif case == "foreign-frame":
        decisions.pop(0)
        receipts.pop()
        next_page(run, folder, batch=batch_for(run, next_page(run, folder), [KEEP]))
    elif case == "wrong-digest":
        receipts[-1]["sha256"] = "0" * 64
    elif case == "empty-text":
        last["text"] = " "
    elif case.endswith("-use"):
        last["use"] = {
            "no-use": [], "duplicate-use": [1, 1], "zero-use": [0], "beyond-use": [4], "bool-use": [True],
        }[case]
    elif case == "keep-correction":
        last["decision"] = "keep"
    elif case == "old-id":
        next_page(run, folder, batch=batch_for(run, next_page(run, folder), [KEEP]))
    saved = files_under(folder)
    result = frames(run, folder, "--next", "1", batch=batch)
    assert_refused(result)
    assert files_under(folder) == saved and files_under(run) == before


def test_group_retry(work_root, folder):
    _, run = asr_run(work_root)
    before = files_under(run)
    part = folder / "decisions.json.part"
    record = folder / "decisions.json"
    first = batch_for(run, next_page(run, folder), [KEEP])
    page = next_page(run, folder, batch=first)
    last = batch_for(run, page, [CORRECT])
    first_item = {**KEEP, "frames": first["received"]["frames"]}
    last_item = {**CORRECT, "frames": last["received"]["frames"]}

    def read_items():
        data = json.loads(record.read_bytes())
        assert (data["run_dir"], data["input_sha256"]) == (page["run_dir"], page["input_sha256"])
        return data["items"]

    def fail_write(batch):
        saved = record.read_bytes()
        part.mkdir()
        result = frames(run, folder, "--next", "1", batch=batch)
        assert_refused(result)
        assert record.read_bytes() == saved and files_under(run) == before
        part.rmdir()

    def check_done():
        done = next_page(run, folder)
        assert (done["confirmed"], done["remaining"], done["cues"]) == (2, 0, [])

    fail_write(last)
    assert next_page(run, folder)["confirmed"] == 1 and read_items() == [first_item]
    # 丢弃保存成功的回包，模拟发送端只知道操作结果不明。
    assert frames(run, folder, "--next", "1", batch=last).returncode == 0
    check_done()
    assert read_items() == [first_item, last_item]
    saved = record.read_bytes()
    assert_refused(frames(run, folder, "--next", "1", batch=last))
    assert record.read_bytes() == saved and files_under(run) == before

    revised = {"id": 2, "decision": "keep", "reason": "重看末帧，画面文案不属于本句"}
    revision = batch_for(run, page, [dict(revised, revise=True)])
    fail_write(revision)
    check_done()
    assert read_items() == [first_item, last_item]
    assert frames(run, folder, "--next", "1", batch=revision).returncode == 0
    check_done()
    assert read_items() == [first_item, {**revised, "frames": revision["received"]["frames"]}]
    assert files_under(run) == before


@pytest.mark.parametrize("case", ["run-folder", "external-body", "linked-part"])
def test_record_keeps_formal_files(work_root, folder, case):
    unsafe = work_root / "unsafe"
    unsafe.mkdir()
    args = ["--output", str(unsafe / "decisions.json.part")] if case == "external-body" else []
    payload, run = asr_run(work_root, args=args)
    body = Path(payload["result_path"])
    batch = batch_for(run, next_page(run, folder), [KEEP])
    if case == "run-folder":
        unsafe = run / "review"
    elif case == "linked-part":
        (unsafe / "decisions.json.part").symlink_to(body)
    before, saved, original = files_under(run), files_under(unsafe), body.read_bytes()
    assert_refused(frames(run, unsafe, "--next", "1", batch=batch))
    if case != "linked-part":
        if case == "run-folder":
            alternate = run.with_name(run.name.swapcase()) / "review"
        else:
            alternate = unsafe.with_name(unsafe.name.swapcase())
        alternate.mkdir(exist_ok=True, parents=True)
        if alternate.samefile(unsafe):
            assert_refused(frames(run, alternate, "--next", "1"))
            assert_refused(frames(run, alternate, "--next", "1", batch=batch))
        else:
            assert next_page(run, alternate, batch=batch)["confirmed"] == 1
    assert files_under(run) == before and files_under(unsafe) == saved and body.read_bytes() == original


@pytest.mark.parametrize("zero", [True, False])
def test_submit_equivalent(work_root, folder, zero):
    _, direct = asr_run(work_root)
    _, run = asr_run(work_root)
    assert direct != run
    before = {p: files_under(p) for p in (direct, run)}
    changes = [] if zero else [{
        "cue_id": 2, "text": "画面纠正第二句。",
        "evidence_frames": ["review/frames/cue-0002-p75.jpg"],
    }]
    request = {"reviewed_cue_ids": [1, 2], "corrections": changes}
    baseline = test_review.submit(direct, request, work_root)
    assert baseline.returncode == 0, baseline.stderr
    first = batch_for(run, next_page(run, folder), [KEEP])
    page = next_page(run, folder, batch=first)
    last = batch_for(run, page, [dict(KEEP, id=2) if zero else CORRECT])
    result = frames(run, folder, "--submit", batch=last)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["review_status"] == "reviewed"
    assert json.loads((folder / "request.json").read_bytes()) == request
    for name in ("review/corrections.json", "content.md"):
        assert (run / name).read_bytes() == (direct / name).read_bytes()
    states = []
    for p in (direct, run):
        original = before[p]
        cues = json.loads(original[p / "review/input.json"])["cues"]
        originals = ["evidence/index.json", "review/input.json"] + [f for c in cues for f in c["frames"]]
        for name in originals:
            assert (p / name).read_bytes() == original[p / name]
        state = json.loads((p / "manifest.json").read_bytes())
        assert state["assembly_evidence"] == json.loads(original[p / "manifest.json"])["assembly_evidence"]
        assert Path(state["result_path"]) == p / "content.md" and Path(state["review_path"]) == p / "review"
        states.append(state)
    for key in ("status", "stage", "review_status", "review_reason", "processing_path", "evidence_path"):
        assert states[0].get(key) == states[1].get(key)
    assert_refused(frames(run, folder, "--submit"))
    for name in ("decisions.json", "request.json"):
        (folder / name).unlink()
    rc, meta, raw = test_assembly.invoke(run, "source")
    assert rc == 0 and meta["correction_count"] == len(changes)
    second = "转写第二句。" if zero else "画面纠正第二句。"
    assert raw.decode() == "转写第一句。" + second
    assert "[00:00:04 → 00:00:09] " + second in (run / "content.md").read_text(encoding="utf-8")


def test_submit_incomplete(work_root, folder):
    _, run = asr_run(work_root)
    first = batch_for(run, next_page(run, folder), [KEEP])
    next_page(run, folder, batch=first)
    before = files_under(run)
    result = frames(run, folder, "--submit")
    assert_refused(result)
    assert files_under(run) == before and not (folder / "request.json").exists()


def test_submit_changed_frame(work_root, folder):
    _, run = asr_run(work_root)
    first = batch_for(run, next_page(run, folder), [KEEP])
    page = next_page(run, folder, batch=first)
    next_page(run, folder, batch=batch_for(run, page, [CORRECT]))
    changed = "review/frames/cue-0002-p25.jpg"
    (run / changed).write_bytes(b"changed frame")
    before = files_under(run)
    result = frames(run, folder, "--submit")
    assert_refused(result)
    assert changed in result.stderr.decode()
    assert files_under(run) == before and not (folder / "request.json").exists()
    revision = batch_for(run, page, [dict(CORRECT, revise=True)])
    result = frames(run, folder, "--submit", batch=revision)
    assert result.returncode == 0, result.stderr
    changes = json.loads((folder / "request.json").read_bytes())["corrections"]
    assert changes == [{"cue_id": 2, "text": CORRECT["text"], "evidence_frames": ["review/frames/cue-0002-p75.jpg"]}]


def test_resume_original_request(work_root, folder):
    from omr.workspace import RunWorkspace

    _, run = asr_run(work_root)
    batch = batch_for(run, next_page(run, folder, 4), [KEEP, CORRECT])
    next_page(run, folder, batch=batch)
    result = frames(run, folder, "--submit")
    assert result.returncode == 0, result.stderr
    (run / "work").mkdir()
    assert RunWorkspace.load(run).stage == "cleanup"
    assert (folder / "request.json").is_file()
    before, saved = files_under(run), files_under(folder)
    for args in (("--next", "1"), ("--submit",)):
        result = frames(run, folder, *args)
        assert_refused(result)
        assert "原请求" in result.stderr.decode() and "review.py" in result.stderr.decode()
        assert files_under(run) == before and files_under(folder) == saved and (run / "work").is_dir()


def test_submit_legacy(work_root, folder):
    _, run = asr_run(work_root)
    manifest = run / "manifest.json"
    state = json.loads(manifest.read_bytes())
    del state["evidence_path"], state["assembly_evidence"]
    manifest.write_text(json.dumps(state), encoding="utf-8")
    assert "- 证据索引：evidence/index.json" in (run / "content.md").read_text(encoding="utf-8")
    batch = batch_for(run, next_page(run, folder, 4), [KEEP, dict(KEEP, id=2)])
    result = frames(run, folder, "--submit", batch=batch)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["review_status"] == "reviewed"
    state = json.loads(manifest.read_bytes())
    assert "assembly_evidence" not in state and "evidence_path" not in state
