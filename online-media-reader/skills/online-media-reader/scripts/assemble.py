#!/usr/bin/env python3
"""读取、组装和发布同一次运行的唯一阅读稿。"""

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from itertools import chain, zip_longest
from pathlib import Path
from stat import S_ISREG
from urllib.parse import unquote, urlsplit

from omr.model import OMRError, SubtitleCue, SubtitleTrack
from omr.render import _continuous_transcript, source_preamble, timeline_lines
from omr.review import (
    REVIEW_INPUT_VERSION,
    ZERO_CORRECTIONS_REASON,
    _apply_to_track,
    _load_input,
    _load_persisted,
)
from omr.workspace import INDEX, RunWorkspace, identity, regular_file, require_path

CORRECTIONS = "review/corrections.json"
RAW_HEADING = "## 原始字幕\n\n".encode()
HEADINGS = ("一句话概括", "完整版内容", "完整字幕")
CHAPTER_HEADING = re.compile(
    rb"(?m)^ {0,3}##[ \t]+(" + "|".join(HEADINGS).encode() + rb")(?:[ \t]+#+)?[ \t]*\r?$"
)
SOURCE_FIELD = re.compile(
    r"(?m)^- (平台|内容类型|原始 URL|规范 URL|作者|发布时间|时长|处理路径|证据索引)：(.*)$".encode()
)
PART_NAMES = ("summary", "article", "transcript")
DRAFT_PREFIX = ".omr-draft-"


class Skipped(Exception):
    """该运行沿用基础报告交付。"""


def require(condition, message):
    if not condition:
        raise OMRError(message)


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def source_marker(workspace, content_type):
    prefix = (
        f"- 平台：{workspace.platform}\n"
        f"- 内容类型：{content_type}\n"
        f"- 原始 URL：{workspace.input_url}\n"
        f"- 规范 URL：{workspace.canonical_url}\n"
    ).encode()
    return re.compile(rb"(?m)^" + re.escape(prefix))


def source_start(workspace, body):
    """沿用渲染器的固定来源字段及跳过条件。"""
    for content_type in ("video", "image_gallery"):
        match = source_marker(workspace, content_type).search(body)
        if match:
            break
    require(match, "正文平台、内容类型或 URL 与本次来源不一致。")
    if content_type == "image_gallery":
        raise Skipped("图文保留基础报告。")
    if workspace.processing_path.startswith("未获得文字"):
        raise Skipped("未获得可用主轨全文。")
    return match


def source_index_end(workspace, body, start, path_end, end):
    # 未经前缀核实的来源字段必须唯一。处理路径后只剩同段索引，可前后附复核说明。
    seen = set()
    index = None
    for field in SOURCE_FIELD.finditer(body, start, end):
        label = field[1].decode("utf-8")
        if label in seen or (field.start() >= path_end and label != "证据索引"):
            raise OMRError(f"正文来源区出现重复或冲突的{label}（重复标记字节位置：{field.start()}）。")
        seen.add(label)
        if label == "证据索引":
            index = field
    require(
        index is not None and index.start() >= path_end and b"\n\n" not in body[path_end - 1:index.start()],
        f"处理路径所在段落缺少本次交付的证据索引链接（字节位置：{path_end} 至 {end}）。",
    )
    link = index[2].decode("utf-8")
    require_path(workspace.result_path.parent, link, workspace.run_dir / INDEX, "正文证据索引")
    return index.end() + 1


def terminal_track(workspace, entry, material_bytes):
    run_dir = workspace.run_dir
    review = workspace.review
    frame_count = correction_count = None
    preamble = None
    if review.path is not None:
        require(review.status in ("reviewed", "unavailable"), "复核包与运行终态冲突。")
        workspace.require_review_directory()
        payload = _load_input(run_dir, input_bytes=material_bytes)
        require(payload["version"] == REVIEW_INPUT_VERSION, "复核输入的版本不受支持。")
        manifest = payload["manifest"]
        track = manifest.primary_track
        require(
            (manifest.platform, manifest.original_url, manifest.canonical_url)
            == (workspace.platform, workspace.input_url, workspace.canonical_url)
            and manifest.processing_path in ("", track.label()),
            "复核输入的来源与本次运行不一致。",
        )
        preamble = source_preamble(manifest).encode("utf-8")
        record = _load_persisted(run_dir, payload)
        require(record and record["result"] == review.status, "持久纠正记录与复核终态不一致。")
        frames = [frame for cue in payload["cues"] for frame in cue["frames"]]
        frame_count = len(frames)
        review_digests = {path: sha(regular_file(run_dir / path)[0]) for path in [CORRECTIONS, *frames]}
        if review.status == "reviewed":
            corrections = record["corrections"]
            correction_count = len(corrections)
            reason = None if corrections else ZERO_CORRECTIONS_REASON
            if corrections:
                _apply_to_track(manifest, corrections)
        else:
            reason = record["reason"]
        require(review.reason == reason, "复核原因与持久纠正记录不一致。")
        paths = (manifest.processing_path or track.label(),)
    else:
        require(review.status != "reviewed", "已复核运行缺少复核包。")
        require(not (run_dir / "review").exists(), "本次运行有未声明的复核包。")
        review_digests = {}
        snapshot = json.loads(material_bytes)
        track = SubtitleTrack(**snapshot["track"], cues=[SubtitleCue(**cue) for cue in snapshot["cues"]])
        require(
            entry.get("note") == f"主轨原文（{track.label()}）",
            "证据索引没有登记可用主轨。",
        )
        if review.status == "unavailable":
            require(track.kind == "asr" and bool(review.reason), "缺少不可复核的 ASR 轨或原因。")
            paths = (track.label(),)
        else:
            require(track.kind in ("manual", "auto") and review.reason is None, "平台主轨与复核终态不一致。")
            paths = (track.label(), f"{track.label()} + 原音核验（ASR）", f"{track.label()}（原音核验无结果）")
    require(workspace.processing_path in paths, "材料所示处理路径与运行清单不一致。")
    require(
        isinstance(track.language, str) and bool(track.language) and "\n" not in track.language
        and all(
            isinstance(cue.text, str)
            and all(type(t) in (int, float) and math.isfinite(t) for t in (cue.start, cue.end))
            and 0 <= cue.start <= cue.end
            for cue in track.cues
        ),
        "主轨语言、原文或时间范围无效。",
    )
    return track, review_digests, frame_count, correction_count, preamble


def locate_sections(workspace, block, proof, body, *, assembled=False):
    # 旧证据仍能发现来源冲突。只有同轮绑定才允许跳过前缀中的同名行。
    if proof is not None:
        size, expected_sha = proof
        prefix = body[:size]
        require(
            len(prefix) == size and prefix.endswith(b"\n") and sha(prefix) == expected_sha,
            f"来源字段与同版证据不一致，无法定位派生章节（预期来源尾部字节位置：{size}）。",
        )
    first_marker = None
    if proof is not None and workspace.has_evidence_binding:
        beginning = chapter_start = proof[0]
    else:
        first_marker = source_start(workspace, body)
        beginning = first_marker.end()
        chapter_start = 0
    raw_heading = re.compile(rb"(?m)^" + re.escape(RAW_HEADING))
    matches = [match.start() for match in raw_heading.finditer(body, beginning)]
    locations = [
        start for start in matches
        if body.startswith(block + b"\n\n", start) or body[start:] == block.rstrip() + b"\n"
    ]
    require(len(locations) == 1, f"原始字幕或首轨时间轴不一致，无法定位唯一原文（标题字节位置：{matches}）。")
    tail = locations[0]
    processing = re.compile(rb"(?m)^" + re.escape(f"- 处理路径：{workspace.processing_path}\n".encode()))
    path_field = processing.search(body, beginning, tail)
    require(
        path_field and (proof is None or path_field.start() == proof[0]),
        f"处理路径或派生章节位置不明确（从字节位置 {beginning} 核对来源字段）。",
    )
    if first_marker is not None and proof is not None:
        duplicate = first_marker.re.search(body, beginning, path_field.start())
        if duplicate:
            raise OMRError(f"正文来源区有多个相同的平台与 URL 标记（重复标记字节位置：{duplicate.start()}）。")
    chapters = list(CHAPTER_HEADING.finditer(body, chapter_start, tail))
    head_end = chapters[0].start() if chapters else tail
    require(
        path_field.end() <= head_end,
        f"无法确定索引前同名行属于来源字段还是旧派生章节（标题字节位置：{head_end}，"
        f"处理路径末尾字节位置：{path_field.end()}）。",
    )
    fields_start = 0 if proof is None else path_field.end()
    after_link = source_index_end(workspace, body, fields_start, path_field.end(), head_end)
    require(
        (not assembled and not chapters) or tuple(match[1].decode() for match in chapters) == HEADINGS,
        f"旧派生章节边界不明确（标题字节位置：{[match.start() for match in chapters]}）。",
    )
    return head_end, tail, after_link


def read_source(run_dir, *, assembled=False):
    run_dir = Path(run_dir).resolve()
    manifest_bytes, _ = regular_file(run_dir / "manifest.json")
    state = json.loads(manifest_bytes)
    workspace = RunWorkspace.load(run_dir, state=state)
    require(
        (workspace.status, workspace.stage) == (state.get("status"), state.get("stage")) == ("success", "complete")
        and not workspace.work_dir.exists() and not workspace.work_dir.is_symlink(),
        f"基础交付或清理未完成（{workspace.status}/{workspace.stage}）。",
    )
    require(
        state.get("review_status") == workspace.review.status != "pending",
        "缺少明确的画面复核终态。",
    )
    require(
        all(isinstance(x, str) and bool(x) for x in (
            workspace.platform, workspace.input_url, workspace.canonical_url, workspace.processing_path,
        )),
        "运行清单缺少来源或处理路径。",
    )
    result = workspace.result_path
    body, file_id = regular_file(result)
    source_start(workspace, body)
    index, primary, evidence = workspace.read_assembly_evidence()
    track, review_digests, frames, corrections, preamble = terminal_track(workspace, index["entries"][0], primary)
    evidence.update(review_digests)
    proof = (len(preamble), sha(preamble)) if preamble is not None else None
    if "source_preamble" in index:
        match = index["source_preamble"]
        require(
            isinstance(match, dict) and type(match.get("size")) is int and match["size"] > 0
            and isinstance(match.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", match["sha256"]),
            "索引中的来源边界证据无效。",
        )
        indexed = match["size"], match["sha256"]
        require(proof is None or proof == indexed, "索引与复核包中的来源边界证据冲突。")
        proof = indexed
    raw = _continuous_transcript(track).encode()
    require(bool(raw), "证据未提供可用的原始字幕全文。")
    lines = timeline_lines(track, flatten=False)
    timeline = "\n".join([f"## {track.label()}（{track.language}）", "", *lines]).encode()
    layout = workspace, RAW_HEADING + raw + b"\n\n" + timeline, proof
    head_end, tail, after_link = locate_sections(*layout, body, assembled=assembled)
    start = tail + len(RAW_HEADING)
    evidence_version = [("manifest.json", sha(manifest_bytes)), *sorted(evidence.items())]
    facts = {
        "run_dir": str(run_dir),
        "result_path": str(result),
        "platform": workspace.platform,
        "input_url": workspace.input_url,
        "canonical_url": workspace.canonical_url,
        "processing_path": workspace.processing_path,
        "review_status": workspace.review.status,
        "review_reason": workspace.review.reason,
        "cue_count": len(lines),
        "frame_count": frames,
        "correction_count": corrections,
        "primary_matches": True,
    }
    base = compact(dict(facts, file_id=file_id, body_sha=sha(body), evidence_sha=sha(compact(evidence_version).encode())))
    header = dict(
        facts, status="ok", source_text=body[:head_end].decode("utf-8"),
        base=base, start=start, end=start + len(raw),
    )
    return header, body, tail, after_link, layout


def source(run_dir: Path) -> tuple[dict, bytes]:
    try:
        header, body, _, _, _ = read_source(run_dir)
    except Skipped as exc:
        return {"status": "skipped", "reason": str(exc)}, b""
    return header, body[header["start"]:header["end"]]


# Unicode 空格分隔符和制表符。跨行的空白不属于数值词符。
HORIZONTAL_SPACE = re.compile(r"[\t \u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
# 保留网址、英文词界、缩写、数字间符号和所有非断句字符。
TRANSCRIPT_TOKENS = re.compile(
    r"(?:https?://|www\.)[A-Za-z0-9./?&=#%~_@:+!$*,';()\[\]-]+(?<![.,!?;:])"
    r"|(?:[A-Za-z]\.){2,}"
    rf"|[+\-$¥￥]{HORIZONTAL_SPACE.pattern}*\.[0-9]+|\.[0-9]+(?={HORIZONTAL_SPACE.pattern}*[%％])"
    r"|[0-9]+(?:[.,:][0-9]+)+"
    r"|[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*"
    r"|[^\s，。、！？；：,.!?;:…“”‘’《》]"
)
SEPARATORS = str.maketrans(",.!?;:", "，。！？；：")
TOP_HEADING = re.compile(r"(?m)^ {0,3}#{1,2}(?:[ \t]|\r?$)|^\S[^\n]*\r?\n {0,3}(?:=+|-+)\s*$")


def excerpt(text, position):
    return text[max(0, position - 14):position + 14]


def check_transcript(original, transcript):
    questions = []
    before = after = 0
    original_tokens = TRANSCRIPT_TOKENS.finditer(original)
    edited_tokens = TRANSCRIPT_TOKENS.finditer(transcript)
    # 末尾仍做一次间隔比较。长度差由 zip_longest 显式检查。
    for left, right in chain(zip_longest(original_tokens, edited_tokens), [(None, None)]):
        source_pos = left.start() if left else len(original)
        target_pos = right.start() if right else len(transcript)
        # 只有带符号的前导小数词符可包含空白，词符之间的空白另行检查。
        source_token = HORIZONTAL_SPACE.sub("", left[0]) if left else None
        target_token = HORIZONTAL_SPACE.sub("", right[0]) if right else None
        if source_token != target_token:
            raise OMRError(
                f"完整字幕词字或符号不同（位置从 1 起）：原文 {source_pos + 1} "
                f"{excerpt(original, source_pos)!r}；片段 {target_pos + 1} "
                f"{excerpt(transcript, target_pos)!r}。"
            )
        source_gap = original[before:source_pos]
        target_gap = transcript[after:target_pos]
        before_number = left is not None and left[0][0].isdigit()
        # 普通数字前的点号可能表示小数或断句，归一化前比较是否直接连着数字。
        changed_point = before_number and source_gap.endswith(".") != target_gap.endswith(".")
        old_gap = "".join(source_gap.split()).translate(SEPARATORS)
        new_gap = "".join(target_gap.split()).translate(SEPARATORS)
        if changed_point or (old_gap != new_gap and (
            (old_gap and new_gap) or any(char in old_gap + new_gap for char in "…“”‘’《》？！：")
            or ("。" in old_gap + new_gap and before_number)
        )):
            questions.append({
                "source_position": before + 1,
                "transcript_position": after + 1,
                "source_context": excerpt(original, before),
                "transcript_context": excerpt(transcript, after),
            })
        if left and right:
            before, after = left.end(), right.end()
    return questions


def read_part(path):
    text = path.read_bytes().decode("utf-8").strip("\r\n")
    require(text.strip() and not TOP_HEADING.search(text), f"片段为空或包含一级、二级标题：{path.name}")
    return text


def remove_owned(path, file_id):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if S_ISREG(info.st_mode) and identity(info) == file_id:
        path.unlink()


def prepare(run_dir: Path, base: str, parts: Path) -> tuple[dict, bytes]:
    header, body, tail_start, after_link, layout = read_source(run_dir)
    require(header["base"] == base, "原稿或证据版本已过期。请重新读取全文和来源。")
    fragments = [read_part(parts / f"{name}.md") for name in PART_NAMES]
    questions = check_transcript(body[header["start"]:header["end"]].decode(), fragments[2])
    head = header["source_text"].encode()
    note_path = parts / "review-note.md"
    if note_path.exists():
        note = read_part(note_path)
        require(
            header["review_status"] in ("reviewed", "unavailable") and len(note.splitlines()) == 1,
            "复核说明仅可在适用的来源区补入单行。",
        )
        require(
            note.strip().removeprefix("- ").strip() not in {
                line.strip().removeprefix("- ").strip() for line in header["source_text"].splitlines()
            },
            "同一复核说明已在来源区，不能重复插入。",
        )
        head = head[:after_link] + (note + "\n").encode() + head[after_link:]
    require(head.endswith(b"\n"), "来源区与派生章节的边界不明确。")
    middle = "".join(f"## {heading}\n\n{text}\n\n" for heading, text in zip(HEADINGS, fragments)).encode()
    expected = head + middle + body[tail_start:]
    result = Path(header["result_path"])
    fd, filename = tempfile.mkstemp(prefix=DRAFT_PREFIX, suffix=".md", dir=result.parent)
    path = Path(filename)
    file_id = None
    try:
        with os.fdopen(fd, "wb") as stream:
            file_id = identity(os.fstat(stream.fileno()))
            stream.write(expected)
        actual, actual_id = regular_file(path)
        require(
            actual_id == file_id and actual == expected,
            "临时稿读回与计划的头尾字节或章节内容不一致。",
        )
        head_end, tail, _ = locate_sections(*layout, actual, assembled=True)
        require((head_end, tail) == (len(head), len(head) + len(middle)), "临时稿派生章节与本轮片段边界不一致。")
        version = compact({
            "base": base,
            "draft_path": str(path),
            "file_id": file_id,
            "body_sha": sha(actual),
            "protected_bytes": True,
            "sections": list(HEADINGS),
        })
        return {
            "status": "ok", "draft_path": str(path), "draft_version": version,
            "start": 0, "end": len(actual), "questions": questions,
        }, actual
    except BaseException:
        if file_id is not None:
            remove_owned(path, file_id)
        raise


# 核对记录使用行内或引用式 Markdown 链接，位置从 verification.md 解析。
NOTE_LINKS = re.compile(r"\[[^\]\n]+\]\((<[^>\n]+>|[^)\n]+)\)|(?m:^[ \t]{0,3}\[[^\]\n]+\]:[ \t]+(\S+))")


def check_record_links(path, run_dir, text):
    for match in NOTE_LINKS.finditer(text):
        link = (match[1] or match[2]).strip().removeprefix("<").removesuffix(">")
        url = urlsplit(link)
        require(not url.scheme and not url.netloc and not url.query and url.path, f"核对记录引用了非本次材料：{link}")
        target = os.path.join(path.parent, unquote(url.path))
        require(
            os.path.isfile(target) and any(
                run_dir / root in Path(target).resolve().parents for root in ("evidence", "review")
            ),
            f"核对记录引用的材料不属于本次运行或无法打开：{link}",
        )
        with open(target, "rb") as stream:
            stream.read(1)


def check_notes(notes):
    require(isinstance(notes, dict) and notes.get("approved") is True, "本轮整稿缺少核准。")
    for key, label in (("sources", "逐段来源核对"), ("semantic", "整稿语义核对")):
        text = notes.get(key)
        require(isinstance(text, str) and bool(text.strip()), f"缺少本轮{label}。")
    require(
        isinstance(notes.get("gaps"), list) and all(isinstance(gap, str) and gap.strip() for gap in notes["gaps"]),
        "缺口需用文字列表填写。",
    )


def verification_record(base, version, notes):
    has_review = base["frame_count"] is not None
    links = (
        ["[复核输入及原帧登记](../review/input.json)", "[持久纠正记录](../review/corrections.json)"]
        if has_review else ["[主轨字幕快照](subtitle-cues.json)"]
    )
    failures, unchecked, deferred = [], [], []
    for gap in notes["gaps"]:
        if gap.startswith("经批准暂缓："):
            deferred.append(gap.removeprefix("经批准暂缓：").strip())
        elif gap.startswith("失败："):
            failures.append(gap.removeprefix("失败：").strip())
        else:
            unchecked.append(gap.removeprefix("未验：").strip())

    def count(key):
        value = base[key]
        return "不适用" if value is None else str(value)

    return "\n".join([
        "# 阅读稿核对记录", "",
        "## 本次材料和检查", "",
        f"- 正文版本：`{version['body_sha']}`",
        f"- 证据版本：`{base['evidence_sha']}`",
        f"- 处理路径：{base['processing_path']}",
        f"- 复核终态：`{base['review_status']}`",
        f"- 复核说明：{base['review_reason'] or '无附加说明'}",
        f"- 最终主轨非空片段数：{base['cue_count']}",
        f"- 登记帧数：{count('frame_count')}（材料登记）",
        f"- 纠正数：{count('correction_count')}",
        f"- 派生章节：{' → '.join(version['sections'])}，各一次。",
        "- 原始字幕和首轨时间轴与终态材料同源。头部按规则保留，仅容许补充适用说明。",
        "- 原始字幕至文末逐字节保留。附轨按原稿字节核对。",
        "- [本次证据索引](index.json)",
        *(f"- {link}" for link in links), "",
        "## 模型本轮核对", "",
        "### 逐段来源核对", "", notes["sources"].strip(), "",
        "### 整稿语义核对", "", notes["semantic"].strip(), "",
        "## 核验状态", "",
        "- 通过：已核准本次整稿，必需项见本轮核对。",
        f"- 失败：{'；'.join(failures) or '未报告'}",
        f"- 未验：{'；'.join(unchecked) or '未报告适用缺口'}",
        f"- 经批准暂缓：{'；'.join(deferred) or '无登记'}", "",
    ])


def write_record(path, content):
    fd, filename = tempfile.mkstemp(prefix=".omr-verification-", suffix=".md", dir=path.parent)
    temporary = Path(filename)
    file_id = None
    try:
        with os.fdopen(fd, "wb") as stream:
            file_id = identity(os.fstat(stream.fileno()))
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if file_id is not None:
            remove_owned(temporary, file_id)


def publish(run_dir: Path, draft_version: str, review_notes: dict, *, record_only: bool = False) -> dict:
    row = {"status": "error", "replaced": False, "record_ready": False, "result_path": None}
    stage = "校验版本"
    path = None
    replacing = False
    try:
        run_dir = run_dir.resolve()
        version = json.loads(draft_version)
        base = json.loads(version["base"])
        result = Path(base["result_path"])
        draft = Path(version["draft_path"])
        file_id = version["file_id"]
        require(
            base["run_dir"] == str(run_dir)
            and result.is_absolute() and draft.parent == result.parent
            and draft.name.startswith(DRAFT_PREFIX) and draft.suffix == ".md" and draft != result
            and isinstance(file_id, list) and len(file_id) == 2 and all(type(n) is int for n in file_id),
            "稿件版本未绑定本次运行及同目录的临时文件。",
        )
        path = draft
        row["result_path"] = str(result)
        require(version["protected_bytes"] is True and version["sections"] == list(HEADINGS), "缺少稿件保护区或章节检查。")
        record = run_dir / "evidence/verification.md"
        stage = "校验整稿核准"
        check_notes(review_notes)
        content = verification_record(base, version, review_notes)
        check_record_links(record, run_dir, content)

        if not record_only:
            stage = "替换前复验"
            current, _, _, _, layout = read_source(run_dir)
            require(current["base"] == version["base"], "原稿或证据版本已过期。")
            body, actual_id = regular_file(draft)
            require(actual_id == file_id and sha(body) == version["body_sha"], "临时稿的文件身份或内容已改变。")
            locate_sections(*layout, body, assembled=True)
            stage = "替换正式正文"
            replacing = True
            os.replace(draft, result)
            row["replaced"] = True

        stage = "核对已发布正文和证据"
        current, _, _, _, _ = read_source(run_dir, assembled=True)
        published_base = dict(base, file_id=file_id, body_sha=version["body_sha"])
        require(current["base"] == compact(published_base), "当前正文或证据与核准的发布版本不一致。")
        stage = "整体写入核对记录"
        write_record(record, content.encode())
        stage = "回查交付文件和材料"
        written, _ = regular_file(record)
        body, actual_id = regular_file(result)
        require(
            written == content.encode() and actual_id == file_id and sha(body) == version["body_sha"],
            "核对记录或正式正文在回查时不一致。",
        )
        check_record_links(record, run_dir, written.decode())
        row.update(status="ok", record_ready=True, record_path=str(record))
    except (OMRError, Skipped, OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, KeyboardInterrupt) as exc:
        if replacing and not row["replaced"]:
            # 中断可能发生在 replace 已完成而状态尚未写入时。
            try:
                current_body, current_id = regular_file(result)
                row["replaced"] = current_id == file_id and sha(current_body) == version["body_sha"]
            except (OMRError, OSError):
                pass
        recovery = (
            "保留当前正文。若正文、证据及本轮意见仍属同一核准稿，使用 --record-only 补写复查。"
            if row["replaced"] or record_only else "重新读取当前材料，组装并独立复读后再核准。"
        )
        row.update(stage=stage, error=str(exc) or "操作中断。", recovery=recovery)
    finally:
        if path is not None and not record_only and not row["replaced"]:
            try:
                remove_owned(path, file_id)
            except OSError as exc:
                row["error"] += f" 无法清理本次临时稿：{exc}"
    return row


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("source", help="读取终态原文及其版本").add_argument("run_dir", type=Path)
    prepare_parser = commands.add_parser("prepare", help="组装并读回同目录临时稿")
    prepare_parser.add_argument("run_dir", type=Path)
    prepare_parser.add_argument("--base", required=True)
    prepare_parser.add_argument("--parts", required=True, type=Path)
    publish_parser = commands.add_parser("publish", help="发布核准稿或仅补写核对记录")
    publish_parser.add_argument("run_dir", type=Path)
    publish_parser.add_argument("--draft-version", required=True)
    publish_parser.add_argument("--record-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "source":
            header, body = source(args.run_dir)
        elif args.action == "prepare":
            header, body = prepare(args.run_dir, args.base, args.parts)
        else:
            try:
                notes = json.loads(sys.stdin.read())
            except (ValueError, OSError, KeyboardInterrupt):
                notes = None
            header = publish(args.run_dir, args.draft_version, notes, record_only=args.record_only)
            body = b""
    except KeyboardInterrupt:
        header, body = {"status": "error", "error": "操作中断，请检查当前原稿和本次材料。"}, b""
    except (OMRError, Skipped, OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        header, body = {"status": "error", "error": str(exc)}, b""
    try:
        print(compact(header), flush=True)
        if body:
            sys.stdout.buffer.write(body)
            sys.stdout.buffer.flush()
    except (OSError, KeyboardInterrupt):
        if args.action == "prepare" and header["status"] == "ok":
            version = json.loads(header["draft_version"])
            remove_owned(Path(version["draft_path"]), version["file_id"])
        return 1
    return int(header["status"] == "error")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
