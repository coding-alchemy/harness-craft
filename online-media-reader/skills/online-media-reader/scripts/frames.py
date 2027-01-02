#!/usr/bin/env python3
"""按登记原帧分组、保存逐条判定，并在确认齐全后通过正式入口提交。"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from stat import S_ISREG
from typing import Optional

from omr.model import OMRError
from omr.review import REVIEW_INPUT_VERSION, require_review_base
from omr.workspace import RunWorkspace, regular_file, write_json_atomic


def next_group(cues: list, confirmed: int, limit: int) -> list:
    group = []
    for cue in cues[confirmed:]:
        count = len(cue["frames"])
        if group and count > limit:
            break
        group.append(cue)
        limit -= count
    return group


def frame_map(frames):
    if not isinstance(frames, list):
        raise OMRError("缺少实收帧数组。")
    by_path = {}
    for row in frames:
        path = row.get("path") if isinstance(row, dict) else None
        if not isinstance(path, str) or not path or path in by_path:
            raise OMRError(f"实收帧路径无效或重复：{path!r}")
        digest = row.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise OMRError(f"实收帧摘要无效：{path}")
        by_path[path] = digest
    return by_path


def verify_frame(run, number, path, digest):
    if hashlib.sha256(regular_file(run / path)[0]).hexdigest() != digest:
        raise OMRError(f"字幕 {number} 的原帧与实收摘要不符：{path}")


def checked_item(cue, decision, receipts, run=None):
    """消费本条的实收帧。新增或订正时读原图，已存项留待正式提交前重读。"""
    number = cue["id"]
    reason = decision.get("reason")
    action = decision.get("decision")
    if not isinstance(reason, str) or not reason.strip():
        raise OMRError(f"字幕 {number} 缺少判定理由。")
    item = {"id": number, "decision": action, "reason": reason}
    if action == "correct":
        text, use = decision.get("text"), decision.get("use")
        if not isinstance(text, str) or not text.strip():
            raise OMRError(f"字幕 {number} 缺少完整替换文句。")
        if (
            not isinstance(use, list) or not use
            or any(type(i) is not int or not 1 <= i <= len(cue["frames"]) for i in use)
            or len(set(use)) != len(use)
        ):
            raise OMRError(f"字幕 {number} 的证据帧序号无效或重复：{use!r}")
        item.update(text=text, use=use)
    elif action != "keep" or "text" in decision or "use" in decision:
        raise OMRError(f"字幕 {number} 须明确保留或纠正，保留时不能携带纠正。")

    item["frames"] = []
    for path in cue["frames"]:
        if path not in receipts:
            raise OMRError(f"字幕 {number} 缺少实收帧：{path}")
        digest = receipts.pop(path)
        if run is not None:
            verify_frame(run, number, path, digest)
        item["frames"].append({"path": path, "sha256": digest})
    return item


def saved_items(path, origin, cues):
    try:
        raw, _ = regular_file(path)
    except FileNotFoundError:
        return []
    try:
        saved = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise OMRError(f"无法读取临时记录 {path}：{exc}") from None
    if not isinstance(saved, dict) or any(saved.get(k) != v for k, v in origin.items()):
        raise OMRError(f"临时记录不属于本次运行或输入：{path}")
    items = saved.get("items")
    if not isinstance(items, list) or len(items) > len(cues):
        raise OMRError(f"临时记录条目无效：{path}")
    for cue, item in zip(cues, items):
        if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] != cue["id"]:
            raise OMRError(f"{path} 中字幕 {cue['id']} 的编号无效。")
        receipts = frame_map(item.get("frames"))
        if checked_item(cue, item, receipts) != item or receipts:
            raise OMRError(f"{path} 中字幕 {cue['id']} 的记录与登记不一致。")
    return items


def apply_batch(run, origin, cues, items, batch):
    received = batch.get("received")
    if not isinstance(received, dict) or any(received.get(k) != v for k, v in origin.items()):
        raise OMRError("实收回包不属于本次运行或输入。")
    decisions = batch.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        raise OMRError("本组缺少判定。")
    receipts = frame_map(received.get("frames"))
    seen = set()
    for decision in decisions:
        number = decision.get("id") if isinstance(decision, dict) else None
        if type(number) is not int or not 1 <= number <= len(cues) or number in seen:
            raise OMRError(f"字幕编号无效或重复：{number!r}")
        revise = decision.get("revise", False)
        existing = number <= len(items)
        if revise is not existing or number > len(items) + 1:
            raise OMRError(f"字幕 {number} 应连续新增，替换已有判定须指定 revise: true。")
        item = checked_item(cues[number - 1], decision, receipts, run)
        if existing:
            items[number - 1] = item
        else:
            items.append(item)
        seen.add(number)
    if receipts:
        raise OMRError(f"实收帧不属于本组：{next(iter(receipts))}")


def write_temporary(path, data):
    # write_json_atomic 会打开同名 .part。只允许重用独占的普通暂存文件。
    part = path.with_name(path.name + ".part")
    try:
        info = part.lstat()
    except FileNotFoundError:
        pass
    else:
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OMRError(f"临时写入路径已被占用：{part}")
    write_json_atomic(path, data)


def contains_directory(parent, child):
    return any(parent.samefile(directory) for directory in (child, *child.parents))


def record(run: Path, folder: Path, batch: Optional[dict]) -> tuple[list, dict]:
    workspace = RunWorkspace.load(run)
    payload, persisted = require_review_base(workspace)
    if payload.get("version") != REVIEW_INPUT_VERSION:
        raise OMRError(f"复核输入版本不兼容：{payload.get('version')!r}")
    if persisted is not None:
        raise OMRError("已有正式纠正，请用原请求通过 review.py 恢复。")
    source = {k: payload[k] for k in ("version", "content", "cues")}
    encoded = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    origin = {"run_dir": str(workspace.run_dir), "input_sha256": hashlib.sha256(encoded).hexdigest()}
    folder = folder.resolve()
    if (
        not folder.is_dir() or contains_directory(workspace.run_dir, folder)
        or contains_directory(folder, workspace.result_path.resolve().parent)
    ):
        raise OMRError(f"请使用正式交付之外的独占临时目录：{folder}")
    path = folder / "decisions.json"
    cues = payload["cues"]
    items = saved_items(path, origin, cues)
    state = {**origin, "items": items}
    if batch is not None:
        apply_batch(workspace.run_dir, origin, cues, items, batch)
        write_temporary(path, state)
    return cues, state


def submit_review(run: Path, folder: Path, batch: Optional[dict]) -> int:
    cues, state = record(run, folder, batch)
    items = state["items"]
    # record 已逐项核对编号并保证连续，首个缺口之后不可能有有效判定。
    if len(items) < len(cues):
        raise OMRError(f"字幕 {cues[len(items)]['id']} 尚未确认，无法提交。")

    corrections = []
    for item in items:
        frames = item["frames"]
        for frame in frames:
            verify_frame(run, item["id"], frame["path"], frame["sha256"])
        if item["decision"] == "correct":
            corrections.append({
                "cue_id": item["id"], "text": item["text"],
                "evidence_frames": [frames[i - 1]["path"] for i in item["use"]],
            })
    path = folder / "request.json"
    write_temporary(path, {"reviewed_cue_ids": [item["id"] for item in items], "corrections": corrections})
    entry = Path(__file__).resolve().with_name("review.py")
    return subprocess.run([sys.executable, entry, run, "--corrections", path]).returncode


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("folder", type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--next", type=int)
    action.add_argument("--submit", action="store_true")
    args = parser.parse_args(argv)
    if args.next is not None and args.next < 1:
        parser.error("--next 需要正整数")
    try:
        raw = sys.stdin.buffer.read()
        batch = None
        if raw:
            batch = json.loads(raw.decode("utf-8"))
            if not isinstance(batch, dict):
                raise OMRError("输入必须是一份 JSON 对象。")
        if args.submit:
            return submit_review(args.run, args.folder, batch)
        cues, state = record(args.run, args.folder, batch)
        confirmed = len(state["items"])
        print(json.dumps({
            "run_dir": state["run_dir"], "input_sha256": state["input_sha256"],
            "confirmed": confirmed, "remaining": len(cues) - confirmed,
            "cues": next_group(cues, confirmed, args.next),
        }, ensure_ascii=False))
    except (OMRError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        print(f"{args.run}：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
