# -*- coding: utf-8 -*-
"""一次读取的固定目录、运行清单、持久证据与原子结果交付。"""

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from stat import S_ISREG
from typing import Optional
from urllib.parse import parse_qs, urlparse

from .model import OMRError, ReviewState, WorkspaceFinalizationError
from .render import source_preamble

INDEX = "evidence/index.json"
REVIEW_INPUT = "review/input.json"
SUBTITLE_SNAPSHOT = "evidence/subtitle-cues.json"
ASSEMBLY_EVIDENCE = "assembly_evidence"
_UNBOUND = object()


def identity(info):
    return [info.st_dev, info.st_ino]


def regular_file(path):
    info = path.lstat()
    if not S_ISREG(info.st_mode):
        raise OMRError(f"必须是普通文件：{path}")
    with path.open("rb") as stream:
        if identity(os.fstat(stream.fileno())) != identity(info):
            raise OMRError(f"文件在读取前已改变：{path}")
        return stream.read(), identity(info)


def require_path(parent, value, expected, label):
    """按原链接检查实际文件，已清理的 work/../ 不能借 resolve() 恢复。"""
    if not isinstance(value, str) or not value:
        raise OMRError(f"{label}缺少有效路径。")
    # 转成 Path 也会丢失文件名后的斜杠，先按原字符串检查。
    candidate = os.path.join(parent, value)
    if not os.path.isfile(candidate) or Path(candidate).resolve() != expected:
        raise OMRError(f"{label}与本次材料不一致：{candidate}")


def content_id_from_url(platform, url):
    """从规范 URL 提取不含标题的内容 ID，无法提取时使用稳定匿名标识。"""
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    patterns = {
        "douyin": r"/(?:video|note)/([^/?#]+)",
        "bilibili": r"/video/([^/?#]+)",
        "xiaohongshu": r"/(?:explore|discovery/item)/([^/?#]+)",
    }
    match = re.search(patterns.get(platform, r"$^"), parsed.path)
    value = match.group(1) if match else ""
    if platform == "douyin" and not value:
        value = (query.get("modal_id") or [""])[0]
    value = re.sub(r"[^0-9A-Za-z._-]", "-", value).strip("-.")
    if value:
        return value
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:10]
    return f"unknown-{digest}"


def _available_path(parent, basename):
    candidate = parent / basename
    suffix = 2
    while candidate.exists():
        candidate = parent / f"{basename}-{suffix}"
        suffix += 1
    return candidate


def _under_system_temp(path):
    """输出根落在 /tmp、其真实路径或平台系统临时根之下（含符号链接）时为真。"""
    resolved = Path(path).resolve()
    roots = {Path("/tmp").resolve(), Path("/private/tmp").resolve()}
    roots.add(Path(tempfile.gettempdir()).resolve())
    return any(resolved == root or root in resolved.parents for root in roots)


def _require_persistent_output(path, what):
    if _under_system_temp(path):
        raise OMRError(
            f"{what}位于系统临时目录（{Path(path).resolve()}）；"
            "持久结果与证据禁止写入 /tmp 等会被自动清理的位置，"
            "请从持久目录运行命令或改用持久磁盘上的输出路径。"
        )


def write_json_atomic(path, payload):
    """JSON 落盘统一走 .part 暂存后原子替换。"""
    part = path.with_name(path.name + ".part")
    try:
        part.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)


@dataclass
class RunWorkspace:
    media_root: Path
    platform: str
    input_url: str
    timestamp: str
    run_dir: Path
    output_override: Optional[Path] = None
    canonical_url: str = ""
    content_id: str = "unknown"
    status: str = "running"
    stage: str = "initializing"
    processing_path: str = ""
    evidence_path: Optional[str] = None
    review: ReviewState = ReviewState()
    error: Optional[str] = None
    assembly_evidence: object = _UNBOUND

    @classmethod
    def create(cls, cwd, platform, input_url, output=None):
        _require_persistent_output(Path(cwd) / ".media", "持久输出目录")
        media_root = (Path(cwd) / ".media").resolve()
        media_root.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S%z")
        run_dir = _available_path(media_root, f"{platform}-unknown-{timestamp}")
        run_dir.mkdir()
        (run_dir / "work").mkdir()
        output_override = None
        if output:
            raw_output = Path(output)
            output_override = (
                raw_output if raw_output.is_absolute() else Path(cwd) / raw_output
            ).resolve()
            _require_persistent_output(output_override, "显式输出路径")
        workspace = cls(
            media_root=media_root,
            platform=platform,
            input_url=input_url,
            timestamp=timestamp,
            run_dir=run_dir,
            output_override=output_override,
        )
        workspace.write_manifest()
        return workspace

    @classmethod
    def load(cls, run_dir, *, state=None):
        """从既有 manifest.json 恢复运行状态，供复核入口续用交付边界。"""
        run_dir = Path(run_dir).resolve()
        if state is None:
            state = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        result_path = Path(state["result_path"])
        output_override = (
            result_path if result_path.resolve() != (run_dir / "content.md") else None
        )
        workspace = cls(
            media_root=run_dir.parent,
            platform=state["platform"],
            input_url=state["input_url"],
            timestamp="",
            run_dir=run_dir,
            output_override=output_override,
            canonical_url=state.get("canonical_url", ""),
            content_id=state.get("content_id", "unknown"),
            status=state.get("status", "running"),
            stage=state.get("stage", ""),
            processing_path=state.get("processing_path", ""),
            evidence_path=state.get("evidence_path"),
            review=ReviewState.from_dict(state),
            error=state.get("error"),
            assembly_evidence=state.get(ASSEMBLY_EVIDENCE, _UNBOUND),
        )
        if not workspace.result_path.is_absolute() or state["result_path"] != str(workspace.result_path):
            raise OMRError("运行清单的正文位置无效。")
        if "evidence_path" in state and not (isinstance(workspace.evidence_path, str) and workspace.evidence_path):
            raise OMRError("清单证据索引缺少有效路径。")
        corrections_file = run_dir / "review" / "corrections.json"
        interrupted_review_cleanup = (
            workspace.status == "success"
            and workspace.stage == "complete"
            and workspace.review.status in {"reviewed", "unavailable"}
            and workspace.review.path
            and workspace.work_dir.exists()
            and corrections_file.is_file()
        )
        if interrupted_review_cleanup:
            workspace.status = "error"
            workspace.stage = "cleanup"
            workspace.error = "检测到上次复核在工作目录清理完成前中断。"
            workspace.review = ReviewState.pending(workspace.review.path)
        return workspace

    @property
    def work_dir(self):
        return self.run_dir / "work"

    @property
    def artifacts_dir(self):
        return self.run_dir / "artifacts"

    @property
    def result_path(self):
        return self.output_override or (self.run_dir / "content.md")

    @property
    def evidence_dir(self):
        return self.run_dir / "evidence"

    @property
    def has_evidence_binding(self):
        return self.assembly_evidence is not _UNBOUND

    def require_review_directory(self):
        path = self.review.path
        if not isinstance(path, str) or not path:
            raise OMRError("复核目录路径无效。")
        directory = self.run_dir / path
        if not directory.is_dir() or directory.resolve() != self.run_dir / "review":
            raise OMRError("复核目录不属于本次运行。")

    def check_video_index(self, data):
        """核对有可用主轨的视频索引，含未绑定但声明了索引的历史复核。"""
        if self.evidence_path is not None:
            require_path(self.run_dir, self.evidence_path, self.run_dir / INDEX, "清单证据索引")
        index = json.loads(data)
        if not isinstance(index, dict) or type(index.get("version")) is not int or index["version"] != 1:
            raise OMRError("本次证据索引的格式无效。")
        require_path(self.run_dir, index.get("result_path"), self.result_path, "索引正文")
        entries = index.get("entries")
        kind, material = ("review", REVIEW_INPUT) if self.review.path is not None else ("subtitle", SUBTITLE_SNAPSHOT)
        if not (
            isinstance(entries, list) and len(entries) == 1
            and isinstance(entries[0], dict) and entries[0].get("kind") == kind
        ):
            raise OMRError("证据索引的材料类型或数量与主轨不一致。")
        require_path(self.run_dir, entries[0].get("path"), self.run_dir / material, "索引材料")
        return index

    def read_assembly_evidence(self):
        """复核与整理共用同一对原始材料，校验、解析和版本记录使用同一份字节。"""
        primary = REVIEW_INPUT if self.review.path is not None else SUBTITLE_SNAPSHOT
        paths = (INDEX, primary)
        binding = self.assembly_evidence
        if self.has_evidence_binding and (not isinstance(binding, dict) or binding.keys() != set(paths)):
            raise OMRError("运行清单中的同轮证据绑定无效或不完整。")
        contents, digests = {}, {}
        for path in paths:
            contents[path], _ = regular_file(self.run_dir / path)
            digests[path] = hashlib.sha256(contents[path]).hexdigest()
            if self.has_evidence_binding and binding[path] != digests[path]:
                raise OMRError(f"清单中的同轮证据绑定与实际文件不匹配：{path}")
        return self.check_video_index(contents[INDEX]), contents[primary], digests

    def evidence_link(self):
        """正文中可用的证据索引链接；未发布证据时为 None。"""
        if not self.evidence_path:
            return None
        if self.output_override is None:
            return self.evidence_path
        return os.path.relpath(self.run_dir / self.evidence_path, self.result_path.parent)

    def write_evidence_atomic(self, rel, text):
        """证据文件 .part 暂存后原子替换；目标被占用或写入失败时报结构化错误。"""
        target = self.evidence_dir / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise OMRError(f"证据目录创建失败：{exc}") from None
        if target.exists():
            raise OMRError(f"证据写入失败：目标已被占用：{target}")
        part = target.with_name(target.name + ".part")
        try:
            part.write_text(text, encoding="utf-8")
            part.replace(target)
        except OSError as exc:
            raise OMRError(f"证据写入失败：{exc}") from None
        finally:
            part.unlink(missing_ok=True)

    def copy_evidence_file(self, src, rel):
        """原始图片等二进制证据同文件系统原子发布；源缺失即报错，不静默跳图。"""
        src = Path(src)
        target = self.evidence_dir / rel
        if not src.is_file():
            raise OMRError(f"证据发布失败：源材料缺失：{src}")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise OMRError(f"证据目录创建失败：{exc}") from None
        if target.exists():
            raise OMRError(f"证据写入失败：目标已被占用：{target}")
        part = target.with_name(target.name + ".part")
        try:
            shutil.copyfile(src, part)
            part.replace(target)
        except OSError as exc:
            raise OMRError(f"证据写入失败：{exc}") from None
        finally:
            part.unlink(missing_ok=True)

    def publish_evidence(self, manifest, work_dir):
        """按白名单快照发布脚本证据，材料齐备后发布索引；失败即结构化报错。

        有复核包时引用原始 cue 与证据帧；无复核包时发布现有首轨 cue 白名单快照；
        图文发布逐图原图与 OCR 原始识别结果。
        """
        entries = []
        if manifest.content_type == "image_gallery":
            snap_images = []
            for item in manifest.image_items:
                suffix = Path(urlparse(item.url).path).suffix
                suffix = suffix if re.fullmatch(r"\.[0-9A-Za-z]{1,8}", suffix) else ".img"
                rel = f"images/{item.index:03d}{suffix}"
                self.copy_evidence_file(work_dir / "images" / f"{item.index:03d}{suffix}", rel)
                entries.append(
                    {"kind": "ocr", "path": f"evidence/{rel}", "image_index": item.index}
                )
                snap_images.append(
                    {"index": item.index, "url": item.url, "ocr_text": item.ocr_text or ""}
                )
            self.write_evidence_atomic(
                "ocr-snapshot.json",
                json.dumps({"images": snap_images}, ensure_ascii=False, indent=2) + "\n",
            )
        elif manifest.subtitle_tracks and not manifest.review.path:
            track = manifest.subtitle_tracks[0]
            snapshot = {
                "track": {"language": track.language, "kind": track.kind},
                "cues": [
                    {"start": cue.start, "end": cue.end, "text": cue.text}
                    for cue in track.cues
                    if isinstance(cue.text, str)
                ],
            }
            self.write_evidence_atomic(
                "subtitle-cues.json",
                json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
            )
            note = (
                f"主轨原文（{track.label()}）" if manifest.primary_track is not None
                else f"原在线{track.label()}（可能不完整）"
            )
            entries.append(
                {
                    "kind": "subtitle",
                    "path": SUBTITLE_SNAPSHOT,
                    "note": note,
                }
            )
        if manifest.review.path:
            entries.append(
                {
                    "kind": "review",
                    "path": REVIEW_INPUT,
                    "note": "ASR 原始 cue 与画面证据帧（相对运行目录）",
                }
            )
        index = {
            "version": 1,
            "result_path": (
                str(self.result_path) if self.output_override else "content.md"
            ),
            "entries": entries,
        }
        if manifest.content_type == "video" and manifest.primary_track is not None and not manifest.review.path:
            preamble = source_preamble(manifest).encode("utf-8")
            index["source_preamble"] = {"size": len(preamble), "sha256": hashlib.sha256(preamble).hexdigest()}
        self.write_evidence_atomic(
            "index.json", json.dumps(index, ensure_ascii=False, indent=2) + "\n"
        )
        self.evidence_path = INDEX
        if manifest.content_type == "video" and manifest.primary_track is not None:
            # 此时证据刚由本轮发布。后续清单写回只传递原值。
            self.assembly_evidence = {
                path: hashlib.sha256((self.run_dir / path).read_bytes()).hexdigest()
                for path in (INDEX, entries[0]["path"])
            }

    @property
    def manifest_path(self):
        return self.run_dir / "manifest.json"

    def bind_manifest(self, manifest):
        """取得规范 URL 后确定最终目录名，并修正目录内 Cookie 路径。"""
        self.canonical_url = manifest.canonical_url
        self.content_id = content_id_from_url(self.platform, manifest.canonical_url)
        old_dir = self.run_dir
        basename = f"{self.platform}-{self.content_id}-{self.timestamp}"
        target = _available_path(self.media_root, basename)
        old_cookie = Path(manifest.cookie_file) if manifest.cookie_file else None
        old_dir.rename(target)
        self.run_dir = target
        if old_cookie:
            try:
                relative_cookie = old_cookie.relative_to(old_dir)
            except ValueError:
                pass
            else:
                manifest.cookie_file = str(target / relative_cookie)
        self.write_manifest(manifest)

    def set_stage(self, stage, manifest=None):
        self.stage = stage
        self.write_manifest(manifest)

    def deliver(self, markdown):
        destination = self.result_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        part = (
            self.work_dir / "content.md.part"
            if self.output_override is None
            else destination.with_name(destination.name + ".part")
        )
        try:
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_text(markdown, encoding="utf-8")
            part.replace(destination)
        finally:
            part.unlink(missing_ok=True)

    def complete(self, manifest):
        self.cleanup_cookies(manifest)
        self.status = "success"
        self.stage = "complete"
        self.error = None
        self.write_manifest(manifest)
        if self.work_dir.exists():
            try:
                shutil.rmtree(self.work_dir)
            except (OSError, KeyboardInterrupt) as exc:
                self.status = "error"
                self.stage = "cleanup"
                detail = "用户中断" if isinstance(exc, KeyboardInterrupt) else str(exc)
                self.error = f"工作目录清理失败：{detail}"
                if (
                    self.review.status in {"reviewed", "unavailable"}
                    and self.review.path
                ):
                    self.review = ReviewState.pending(self.review.path)
                try:
                    self.write_manifest()
                except OSError as state_error:
                    self.error = f"{self.error}；运行清单写入失败：{state_error}"
                if isinstance(exc, KeyboardInterrupt):
                    raise
                raise WorkspaceFinalizationError(self.error) from exc

    def fail(self, error, manifest=None):
        self.cleanup_cookies(manifest)
        self.status = "error"
        self.error = str(error)
        self.write_manifest(manifest)

    def start_review_attempt(self):
        """开始一次复核尝试；只重置内存态，持久状态由成功或失败出口更新。"""
        self.status = "running"
        self.stage = "reviewing"
        self.error = None

    def record_review_failure(self, error, stage):
        """记录当前复核失败；已完成终态不改写，已记录的同一失败直接复用。"""
        try:
            durable = type(self).load(self.run_dir)
        except (OSError, ValueError, KeyError, OMRError):
            return None
        same_recorded_failure = (
            durable.status == "error"
            and self.status == "error"
            and durable.stage == self.stage
            and durable.error == self.error
        )
        if same_recorded_failure:
            return durable.failure_payload()
        if not durable.review.required:
            return None
        durable.stage = stage
        durable.fail(error)
        return durable.failure_payload()

    def cleanup_cookies(self, manifest=None):
        if manifest is not None and manifest.cookie_file:
            Path(manifest.cookie_file).unlink(missing_ok=True)
            manifest.cookie_file = None
        if self.work_dir.exists():
            for path in self.work_dir.rglob("cookies.txt"):
                path.unlink(missing_ok=True)

    def artifact_paths(self):
        if not self.artifacts_dir.exists():
            return []
        return [
            str(path.resolve())
            for path in sorted(self.artifacts_dir.rglob("*"))
            if path.is_file()
        ]

    def state_payload(self):
        payload = {
            "input_url": self.input_url,
            "canonical_url": self.canonical_url,
            "platform": self.platform,
            "content_id": self.content_id,
            "status": self.status,
            "stage": self.stage,
            "processing_path": self.processing_path,
            "result_path": str(self.result_path),
            "artifact_paths": self.artifact_paths(),
        }
        if self.evidence_path:
            payload["evidence_path"] = self.evidence_path
        if self.has_evidence_binding:
            payload[ASSEMBLY_EVIDENCE] = self.assembly_evidence
        payload.update(self.review.to_dict())
        if self.error is not None:
            payload["error"] = self.error
        return payload

    def success_payload(self):
        payload = {
            "status": "success",
            "stage": self.stage,
            "result_path": str(self.result_path),
            "processing_path": self.processing_path,
            "review_required": self.review.required,
            "run_dir": str(self.run_dir),
        }
        payload.update(self.review.to_dict())
        return payload

    def failure_payload(self):
        return {
            "status": "error",
            "stage": self.stage,
            "error": self.error,
            "run_dir": str(self.run_dir),
        }

    def write_manifest(self, manifest=None):
        if manifest is not None:
            self.canonical_url = manifest.canonical_url
            self.processing_path = manifest.processing_path
            self.review = manifest.review
        write_json_atomic(self.manifest_path, self.state_payload())
