# -*- coding: utf-8 -*-
"""ASR 画面复核：提取证据帧、保存原始 cue、校验证据化纠正并重渲染。

复核核对已交付正文的来源，用主入口生成的 review/input.json 重渲染。
"""

import json
import math
import shutil
from dataclasses import replace
from pathlib import Path
from stat import S_ISREG

from . import media
from .model import ContentManifest, OMRError, ReviewState, SubtitleProbe
from .render import render_markdown
from .workspace import INDEX, require_path, write_json_atomic

REVIEW_INPUT_VERSION = 1

REVIEWED_PROCESSING_PATH = "语音转写（ASR）+ 画面字幕校对"
ZERO_CORRECTIONS_REASON = "画面无可用校对文字"


def frame_positions(start, end):
    """cue 的取帧时点：不超过 4 秒取中点；超过 4 秒取四分之一、中点和四分之三点。"""
    duration = end - start
    if duration <= 4:
        return [("p50", start + duration / 2)]
    return [
        ("p25", start + duration / 4),
        ("p50", start + duration / 2),
        ("p75", start + duration * 3 / 4),
    ]


def _numbered_non_empty_cues(track):
    """按稳定编号枚举第一主轨的非空 cue。"""
    cue_id = 0
    for cue in track.cues:
        if isinstance(cue.text, str) and cue.text.strip():
            cue_id += 1
            yield cue_id, cue


def _registrations(track):
    """准备和准入共用同一编号、原文、时点和帧路径规则。"""
    for cue_id, cue in _numbered_non_empty_cues(track):
        positions = frame_positions(cue.start, cue.end)
        yield {
            "id": cue_id,
            "start": cue.start,
            "end": cue.end,
            "original_text": cue.text,
            "frames": [f"review/frames/cue-{cue_id:04d}-{label}.jpg" for label, _ in positions],
        }, positions


def _has_video_stream(source, frames_dir):
    """无 ffprobe 依赖的含视频探测：能否从该媒体提出一帧。"""
    probe = frames_dir / ".probe.jpg"
    try:
        media.extract_frame(source, 0.0, probe)
        return True
    except OMRError:
        return False
    finally:
        probe.unlink(missing_ok=True)


def _acquire_video_source(manifest, workdir, artifacts_dir, frames_dir):
    """优先复用已取得或保留的含视频媒体；只有音频时取得最小可用视频流。

    返回 (媒体路径, 是否为复核临时下载)；失败抛 OMRError 由调用方降级。
    """
    keep_copy = Path(artifacts_dir) / "source.mp4"
    if keep_copy.is_file():  # --keep-media 已验证的媒体直接复用
        return keep_copy, False
    transcription_media = Path(workdir) / "source.m4a"
    if transcription_media.is_file() and _has_video_stream(
        transcription_media, frames_dir
    ):
        # 转写下载回退到合成流时音频文件本身含视频，直接复用
        return transcription_media, False
    review_video = Path(workdir) / "review-source.mp4"
    sources = manifest.media_sources
    if sources.review_url:
        media.download_direct(sources.review_url, review_video, referer=sources.referer)
    else:
        media.download_media(
            manifest.canonical_url,
            review_video,
            mode="review",
            cookies=manifest.cookie_file,
        )
    return review_video, True


def prepare(manifest, run_dir, workdir, artifacts_dir):
    """为 ASR 主轨的全部非空 cue 生成证据帧和 review/input.json。

    成功后把 manifest 标记为待复核；证据不完整时清理复核目录并抛出
    OMRError，由调用方降级为复核不可用。
    """
    run_dir = Path(run_dir)
    review_dir = run_dir / "review"
    frames_dir = review_dir / "frames"
    source = None
    temporary = False
    try:
        frames_dir.mkdir(parents=True, exist_ok=True)
        source, temporary = _acquire_video_source(
            manifest, workdir, artifacts_dir, frames_dir
        )
        cues_payload = []
        for entry, positions in _registrations(manifest.subtitle_tracks[0]):
            for relative, (_, timestamp) in zip(entry["frames"], positions):
                media.extract_frame(source, timestamp, run_dir / relative)
            cues_payload.append(entry)
        write_json_atomic(
            review_dir / "input.json",
            {
                "version": REVIEW_INPUT_VERSION,
                "content": manifest.to_dict(),
                "cues": cues_payload,
            },
        )
    except BaseException:
        shutil.rmtree(review_dir, ignore_errors=True)
        raise
    finally:
        if temporary:
            source.unlink(missing_ok=True)
    manifest.review = ReviewState.pending(review_dir)
    return review_dir


# ---------------------------------------------------------------- 复核入口


def _load_input(run_dir, *, input_bytes=None):
    input_path = run_dir / "review" / "input.json"
    try:
        if not input_path.is_file():
            raise OMRError(
                "该运行目录没有画面复核输入（review/input.json 不存在）；"
                "只有 ASR 为主文字源且证据完整的运行才能复核。"
            )
        text = input_path.read_text(encoding="utf-8") if input_bytes is None else input_bytes.decode("utf-8")
        payload = json.loads(text)
    except (OSError, ValueError) as exc:
        raise OMRError(f"无法读取复核输入 review/input.json：{exc}") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), dict):
        raise OMRError("复核输入 review/input.json 结构不完整。")
    manifest = ContentManifest.from_dict(payload["content"])
    track = manifest.primary_track
    if manifest.content_type != "video" or track is None or track.kind != "asr":
        raise OMRError("复核输入缺少视频 ASR 主轨。")
    cues = payload.get("cues")
    if not isinstance(cues, list) or not cues or any(
        not isinstance(cue, dict)
        or not _is_cue_id(cue.get("id"))
        or any(type(cue.get(key)) not in (int, float) for key in ("start", "end"))
        for cue in cues
    ):
        raise OMRError("复核输入的字幕登记不完整。")
    for cue in track.cues:
        if (
            not isinstance(cue.text, str)
            or any(type(t) not in (int, float) or not math.isfinite(t) for t in (cue.start, cue.end))
            or not 0 <= cue.start <= cue.end
        ):
            raise OMRError("复核输入的主轨原文或时间范围无效。")
    if cues != [entry for entry, _ in _registrations(track)]:
        raise OMRError("复核输入的字幕或帧登记与 ASR 主轨不一致。")
    if (run_dir / "review" / "frames").is_symlink():
        raise OMRError("复核帧目录不能是符号链接。")
    for cue in cues:
        for frame in cue["frames"]:
            info = (run_dir / frame).lstat()
            if not S_ISREG(info.st_mode) or not info.st_size:
                raise OMRError(f"复核证据帧无效：{frame}")
    payload["manifest"] = manifest
    return payload


def _reject(message):
    raise OMRError(f"纠正项校验失败：{message}")


def _is_cue_id(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_unavailable(submitted):
    if "reviewed_cue_ids" in submitted or "corrections" in submitted:
        _reject("unavailable 结果不能附带 reviewed_cue_ids 或纠正项。")
    reason = submitted.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        _reject("unavailable 结果必须说明原因。")
    return {"result": "unavailable", "reason": reason.strip()}


def _validate_reviewed(submitted, payload):
    registered = {cue["id"]: cue for cue in payload["cues"]}
    if "reviewed_cue_ids" not in submitted or "corrections" not in submitted:
        _reject("正常复核必须同时包含 reviewed_cue_ids 和 corrections。")
    reviewed = submitted["reviewed_cue_ids"]
    if not isinstance(reviewed, list) or not all(_is_cue_id(i) for i in reviewed):
        _reject("reviewed_cue_ids 必须是 cue 编号列表。")
    if len(set(reviewed)) != len(reviewed):
        _reject("reviewed_cue_ids 存在重复编号。")
    if set(reviewed) != set(registered):
        _reject(
            "reviewed_cue_ids 必须覆盖且仅覆盖 input.json 的全部 cue "
            f"（期望 {sorted(registered)}，收到 {sorted(set(reviewed))}）。"
        )
    corrections = submitted["corrections"]
    if not isinstance(corrections, list):
        _reject("corrections 必须是列表。")
    corrected = {}
    for item in corrections:
        if not isinstance(item, dict):
            _reject("每条纠正必须是对象。")
        cue_id = item.get("cue_id")
        if not _is_cue_id(cue_id) or cue_id not in registered:
            _reject(f"纠正引用了未知 cue 编号：{cue_id!r}。")
        if cue_id in corrected:
            _reject(f"cue {cue_id} 存在重复纠正。")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            _reject(f"cue {cue_id} 的替换文本不能为空。")
        frames = item.get("evidence_frames")
        if not isinstance(frames, list) or not frames:
            _reject(f"cue {cue_id} 必须提供至少一个证据帧。")
        for frame in frames:
            if not isinstance(frame, str) or not frame:
                _reject(f"cue {cue_id} 的证据帧路径无效。")
            # 登记已逐项匹配本次生成的安全路径及实际文件。
            if frame not in registered[cue_id]["frames"]:
                _reject(f"cue {cue_id} 的证据帧不属于该 cue：{frame}")
        corrected[cue_id] = {"cue_id": cue_id, "text": text, "evidence_frames": frames}
    return {
        "result": "reviewed",
        "reviewed_cue_ids": sorted(registered),
        "corrections": [corrected[cue_id] for cue_id in sorted(corrected)],
    }


def _load_persisted(run_dir, payload):
    path = run_dir / "review" / "corrections.json"
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OMRError(f"无法访问待恢复的纠正文件：{exc}") from None
    if not S_ISREG(mode):
        raise OMRError("待恢复的纠正文件必须是普通文件。")
    try:
        persisted = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OMRError(f"无法读取待恢复的纠正文件：{exc}") from None
    if not isinstance(persisted, dict):
        raise OMRError("待恢复的纠正文件必须是 JSON 对象。")
    if persisted.get("result") == "reviewed":
        normalized = _validate_reviewed(persisted, payload)
    elif persisted.get("result") == "unavailable":
        normalized = _validate_unavailable(persisted)
    else:
        raise OMRError("待恢复的纠正文件包含未知的复核结果。")
    if normalized != persisted:
        raise OMRError("待恢复的纠正文件与规范化后的记录不一致。")
    return normalized


def _normalize_newlines(body):
    return body.replace("\r\n", "\n").replace("\r", "\n")


def _match_review_body(body, manifest, link):
    if link is None:
        # 旧清单可能只在正文保留索引。在渲染出的来源区末尾读取链接。
        prelude = replace(
            manifest, subtitle_tracks=[], image_items=[], summary=None,
            processing_path=manifest.processing_path or manifest.primary_track.label(),
        )
        source = render_markdown(replace(prelude, subtitle_probe=SubtitleProbe()))
        link_prefix = _normalize_newlines(source) + "- 证据索引："
        if body.startswith(link_prefix):
            link = body[len(link_prefix):].partition("\n")[0]
            if not link:
                return None

    rendered = render_markdown(manifest, evidence_link=link)
    expected = _normalize_newlines(rendered)
    if body == expected:
        return rendered, link
    if link is None:
        # 证据索引引入前，连续全文使用旧标题。略过来源和探测说明里的同名文字。
        prefix = _normalize_newlines(render_markdown(prelude)).rstrip()
        content = expected[len(prefix):].lstrip()
        heading = "## 原始字幕\n\n"
        if content.startswith(heading):
            start = len(expected) - len(content)
            if body == expected[:start] + "## 完整连续字幕\n\n" + content[len(heading):]:
                return rendered, link
    return None


def _require_review_body(workspace, payload, persisted):
    try:
        body = workspace.result_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise OMRError(f"无法读取本次基础正文：{exc}") from None

    link = workspace.evidence_link()
    manifest = payload["manifest"]
    match = _match_review_body(body, manifest, link)
    if persisted and persisted.get("corrections"):
        # 正式纠正先于正文发布。中断时可能仍是原稿，也可能已完成替换。
        _apply_to_track(manifest, persisted["corrections"])
        if match is None:
            match = _match_review_body(body, manifest, link)
        else:
            _, link = match
            match = render_markdown(manifest, evidence_link=link), link
    if match is None:
        raise OMRError("基础正文的标题、来源、证据索引链接、字幕或时间轨与本次交付不一致。")
    rendered, link = match
    if link is not None:
        index_path = workspace.run_dir / INDEX
        require_path(workspace.result_path.parent, link, index_path, "正文证据索引")
        if not workspace.has_evidence_binding:
            workspace.check_video_index(index_path.read_bytes())
    elif workspace.has_evidence_binding:
        raise OMRError("基础正文缺少已绑定的证据索引链接。")
    payload["evidence_link"] = link
    payload["rendered"] = rendered


def require_review_base(workspace):
    """只读核对可进入复核的基础交付，返回输入和可用于恢复的正式纠正。"""
    if not workspace.review.required:
        raise OMRError("该运行没有待处理的画面复核。")
    state = workspace.status, workspace.stage
    if state not in (("success", "complete"), ("error", "reviewing"), ("error", "cleanup")):
        raise OMRError(f"基础交付未完成（{workspace.status}/{workspace.stage}），无法复核。")

    run_dir = workspace.run_dir
    try:
        workspace.require_review_directory()
        # 已绑定的原件必须在首次使用前一起核实。旧运行可能只有复核包。
        input_bytes = None
        if workspace.has_evidence_binding:
            _, input_bytes, _ = workspace.read_assembly_evidence()
        payload = _load_input(run_dir, input_bytes=input_bytes)
        manifest = payload["manifest"]
        if (
            not workspace.canonical_url
            or manifest.platform != workspace.platform
            or manifest.original_url != workspace.input_url
            or manifest.canonical_url != workspace.canonical_url
            or manifest.processing_path not in ("", manifest.primary_track.label())
        ):
            raise OMRError("复核输入的来源与本次运行不一致。")
        persisted = _load_persisted(run_dir, payload)
        if persisted is None and (
            workspace.stage == "cleanup" or workspace.work_dir.exists()
        ):
            raise OMRError("基础读取的工作目录清理未完成，无法复核。")
        _require_review_body(workspace, payload, persisted)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise OMRError(f"无法核实本次复核的基础交付：{exc}") from None
    return payload, persisted


def _apply_to_track(manifest, corrections):
    """按稳定编号把完整替换应用到第一轨的非空 cue。"""
    manifest.processing_path = REVIEWED_PROCESSING_PATH
    replacements = {item["cue_id"]: item["text"] for item in corrections}
    for cue_id, cue in _numbered_non_empty_cues(manifest.subtitle_tracks[0]):
        if cue_id in replacements:
            cue.text = replacements[cue_id]


def apply(workspace, corrections_path, *, base=None):
    """校验并应用结构化纠正，原子更新唯一正文；返回成功 payload。

    input.json 一经生成不被改写；任何校验失败都不动正文、原始输入和
    正式纠正文件。已验证纠正先于正文交付原子保存；任一步失败时持久化
    状态仍为 pending，允许以相同纠正内容幂等重试完成交付。
    """
    run_dir = workspace.run_dir
    corrections_path = Path(corrections_path)
    corrections_file = run_dir / "review" / "corrections.json"
    payload, persisted = require_review_base(workspace) if base is None else base
    if payload.get("version") != REVIEW_INPUT_VERSION:
        raise OMRError(
            f"复核输入版本不兼容：期望 {REVIEW_INPUT_VERSION}，"
            f"收到 {payload.get('version')!r}。"
        )
    try:
        submitted = json.loads(corrections_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OMRError(f"无法读取纠正文件：{exc}") from None
    if not isinstance(submitted, dict):
        _reject("纠正文件必须是一个 JSON 对象。")
    if submitted.get("result") == "unavailable":
        normalized = _validate_unavailable(submitted)
    elif "result" in submitted:
        _reject(f"未知的复核结果：{submitted['result']!r}（只接受 reviewed 或 unavailable）。")
    else:
        normalized = _validate_reviewed(submitted, payload)
    if persisted is not None and normalized != persisted:
        raise OMRError("上次复核未完成终态写入；请使用相同的纠正内容重试。")

    manifest = payload["manifest"]
    review_path = run_dir / "review"
    rendered = None
    if normalized["result"] == "unavailable":
        manifest.review = ReviewState.unavailable(normalized["reason"], review_path)
    else:
        corrections = normalized["corrections"]
        if corrections and persisted is None:
            _apply_to_track(manifest, corrections)
            rendered = render_markdown(manifest, evidence_link=payload["evidence_link"])
        else:
            rendered = payload["rendered"]
        reason = None if corrections else ZERO_CORRECTIONS_REASON
        manifest.review = ReviewState.reviewed(review_path, reason)
    write_json_atomic(corrections_file, normalized)
    if rendered is not None:
        workspace.deliver(rendered)
    workspace.complete(manifest)
    return workspace.success_payload()
