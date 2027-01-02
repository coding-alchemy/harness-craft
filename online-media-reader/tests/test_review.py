# -*- coding: utf-8 -*-
"""Ticket 02：ASR 画面证据与复核入口。

取帧时点、媒体复用与降级在模块边界测试；复核文件合同、非法纠正、
原子重渲染通过真实统一入口与复核入口（假外部命令）验证。
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

MODULE_DIR = Path(__file__).resolve().parent.parent / "skills" / "online-media-reader"
ENTRY = MODULE_DIR / "scripts" / "read.py"
REVIEW_ENTRY = MODULE_DIR / "scripts" / "review.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

sys.path.insert(0, str(MODULE_DIR / "scripts"))

from test_video_pipeline import ASR_FIXTURE, make_fakes, write_fixture  # noqa: E402


# ---------------------------------------------------------------- 取帧时点


def test_short_cue_gets_single_midpoint_frame():
    from omr.review import frame_positions

    assert frame_positions(0.0, 1.0) == [("p50", 0.5)]
    assert frame_positions(2.0, 6.0) == [("p50", 4.0)]


def test_four_second_boundary_is_midpoint_only():
    from omr.review import frame_positions

    assert frame_positions(1.0, 5.0) == [("p50", 3.0)]


def test_long_cue_gets_quarter_mid_and_three_quarter_frames():
    from omr.review import frame_positions

    assert frame_positions(0.0, 8.0) == [("p25", 2.0), ("p50", 4.0), ("p75", 6.0)]
    assert frame_positions(4.0, 9.0) == [("p25", 5.25), ("p50", 6.5), ("p75", 7.75)]


# ---------------------------------------------------------------- 证据准备


def asr_manifest(cues=None):
    from omr.model import ContentManifest, SubtitleCue, SubtitleTrack

    return ContentManifest(
        platform="bilibili",
        original_url="u",
        canonical_url="u",
        content_type="video",
        title="复核样本",
        duration=10,
        subtitle_tracks=[
            SubtitleTrack(
                language="asr",
                kind="asr",
                cues=cues
                or [
                    SubtitleCue(start=0.0, end=3.0, text="转写第一句。"),
                    SubtitleCue(start=4.0, end=9.0, text="转写第二句。"),
                ],
            )
        ],
        processing_path="语音转写（ASR）",
    )


def fake_frames(record):
    from omr.model import OMRError

    def extract(source, timestamp, dest):
        record.setdefault("sources", set()).add(str(source))
        record.setdefault("timestamps", []).append(round(timestamp, 3))
        dest.write_bytes(b"frame")

    return extract


def workspace_layout(work_root):
    run_dir = work_root / "run"
    workdir = run_dir / "work"
    workdir.mkdir(parents=True)
    artifacts = run_dir / "artifacts"
    return run_dir, workdir, artifacts


def test_media_sources_choose_one_review_url():
    from omr.model import MediaSources

    assert MediaSources(
        video="https://cdn/best",
        review_video="https://cdn/review",
        muxed="https://cdn/muxed",
    ).review_url == "https://cdn/review"
    assert MediaSources(muxed="https://cdn/muxed").review_url == "https://cdn/muxed"
    assert MediaSources(video="https://cdn/video").review_url == "https://cdn/video"


def test_prepare_writes_input_json_with_relative_frames(monkeypatch, work_root):
    from omr import review

    manifest = asr_manifest()
    run_dir, workdir, artifacts = workspace_layout(work_root)
    monkeypatch.setattr(
        review.media,
        "download_media",
        lambda _url, dest, mode, cookies=None: dest.write_bytes(b"video"),
    )
    record = {}
    monkeypatch.setattr(review.media, "extract_frame", fake_frames(record))

    review.prepare(manifest, run_dir, workdir, artifacts)

    payload = json.loads((run_dir / "review" / "input.json").read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert [c["id"] for c in payload["cues"]] == [1, 2]
    assert payload["cues"][0]["original_text"] == "转写第一句。"
    assert payload["cues"][0]["frames"] == ["review/frames/cue-0001-p50.jpg"]
    assert payload["cues"][1]["frames"] == [
        "review/frames/cue-0002-p25.jpg",
        "review/frames/cue-0002-p50.jpg",
        "review/frames/cue-0002-p75.jpg",
    ]
    for cue in payload["cues"]:
        for frame in cue["frames"]:
            path = run_dir / frame
            assert path.is_file(), frame
            assert path.parent == run_dir / "review" / "frames"
    assert payload["content"]["title"] == "复核样本"
    assert payload["content"]["processing_path"] == "语音转写（ASR）"


def test_prepare_skips_empty_cues_in_stable_numbering(monkeypatch, work_root):
    from omr import review
    from omr.model import SubtitleCue

    manifest = asr_manifest(
        [
            SubtitleCue(start=0.0, end=1.0, text="有字。"),
            SubtitleCue(start=1.0, end=2.0, text="   "),
            SubtitleCue(start=2.0, end=3.0, text="也有字。"),
        ]
    )
    run_dir, workdir, artifacts = workspace_layout(work_root)
    monkeypatch.setattr(
        review.media,
        "download_media",
        lambda _url, dest, mode, cookies=None: dest.write_bytes(b"video"),
    )
    monkeypatch.setattr(review.media, "extract_frame", fake_frames({}))

    review.prepare(manifest, run_dir, workdir, artifacts)

    payload = json.loads((run_dir / "review" / "input.json").read_text(encoding="utf-8"))
    assert [c["id"] for c in payload["cues"]] == [1, 2]
    assert payload["cues"][1]["original_text"] == "也有字。"


def test_prepare_reuses_keep_media_artifact_without_new_download(monkeypatch, work_root):
    from omr import review

    manifest = asr_manifest()
    run_dir, workdir, artifacts = workspace_layout(work_root)
    keep = artifacts / "source.mp4"
    keep.parent.mkdir(parents=True)
    keep.write_bytes(b"kept media")
    record = {}
    monkeypatch.setattr(review.media, "extract_frame", fake_frames(record))
    monkeypatch.setattr(
        review.media,
        "download_media",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("应复用已保留媒体")),
    )
    monkeypatch.setattr(
        review.media,
        "download_direct",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("应复用已保留媒体")),
    )

    review.prepare(manifest, run_dir, workdir, artifacts)

    assert record["sources"] == {str(keep)}
    assert keep.is_file()


def test_prepare_prefers_direct_muxed_stream(monkeypatch, work_root):
    from omr import review
    from omr.model import MediaSources

    manifest = asr_manifest()
    manifest.media_sources = MediaSources(
        muxed="https://cdn/muxed.mp4", referer="https://page"
    )
    run_dir, workdir, artifacts = workspace_layout(work_root)
    record = {}
    monkeypatch.setattr(review.media, "extract_frame", fake_frames(record))
    monkeypatch.setattr(
        review.media,
        "download_direct",
        lambda url, dest, referer=None: (dest.write_bytes(b"muxed"), record.setdefault("urls", set()).add(url)),
    )
    monkeypatch.setattr(
        review.media,
        "download_media",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("有直连合成流时不应使用下载器")),
    )

    review.prepare(manifest, run_dir, workdir, artifacts)

    assert record["urls"] == {"https://cdn/muxed.mp4"}
    assert record["sources"] == {str(workdir / "review-source.mp4")}
    assert not (workdir / "review-source.mp4").exists(), "复核视频取帧后应删除"


@pytest.mark.parametrize(
    "video_urls,expected_url",
    [
        ({"video": "https://cdn/video.m4s"}, "https://cdn/video.m4s"),
        (
            {
                "video": "https://cdn/best-video.m4s",
                "review_video": "https://cdn/review-video.m4s",
            },
            "https://cdn/review-video.m4s",
        ),
    ],
    ids=["video-fallback", "review-video"],
)
def test_prepare_uses_resolved_direct_video_before_downloader(
    monkeypatch, work_root, video_urls, expected_url
):
    from omr import review
    from omr.model import MediaSources

    manifest = asr_manifest()
    manifest.media_sources = MediaSources(
        audio="https://cdn/audio.m4s",
        referer="https://www.bilibili.com/",
        **video_urls,
    )
    run_dir, workdir, artifacts = workspace_layout(work_root)
    record = {}

    def fake_direct(url, dest, referer=None):
        record["direct"] = (url, referer)
        dest.write_bytes(b"video")

    monkeypatch.setattr(review.media, "download_direct", fake_direct)
    monkeypatch.setattr(review.media, "extract_frame", fake_frames(record))
    monkeypatch.setattr(
        review.media,
        "download_media",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("已有页面验证的直连视频时不应调用 yt-dlp")
        ),
    )

    review.prepare(manifest, run_dir, workdir, artifacts)

    assert record["direct"] == (
        expected_url,
        "https://www.bilibili.com/",
    )
    assert record["sources"] == {str(workdir / "review-source.mp4")}
    assert not (workdir / "review-source.mp4").exists()


def test_prepare_downloads_minimal_video_when_only_audio(monkeypatch, work_root):
    from omr import review

    manifest = asr_manifest()
    run_dir, workdir, artifacts = workspace_layout(work_root)
    record = {}

    def fake_download(url, dest, mode, cookies=None):
        record["mode"] = mode
        dest.write_bytes(b"video")

    monkeypatch.setattr(review.media, "download_media", fake_download)
    monkeypatch.setattr(review.media, "extract_frame", fake_frames(record))

    review.prepare(manifest, run_dir, workdir, artifacts)

    assert record["mode"] == "review"
    assert not (workdir / "review-source.mp4").exists(), "复核视频取帧后应删除"
    assert (run_dir / "review" / "frames" / "cue-0001-p50.jpg").is_file()


def test_prepare_reuses_transcription_media_when_it_contains_video(monkeypatch, work_root):
    from omr import review

    manifest = asr_manifest()
    run_dir, workdir, artifacts = workspace_layout(work_root)
    transcription_media = workdir / "source.m4a"
    transcription_media.write_bytes(b"muxed audio download")
    record = {}
    monkeypatch.setattr(review.media, "extract_frame", fake_frames(record))
    monkeypatch.setattr(
        review.media,
        "download_media",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("已有含视频媒体不应再下载")),
    )
    monkeypatch.setattr(
        review.media,
        "download_direct",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("已有含视频媒体不应再下载")),
    )

    review.prepare(manifest, run_dir, workdir, artifacts)

    assert record["sources"] == {str(transcription_media)}
    assert transcription_media.is_file()
    assert not (workdir / "review" / "frames" / ".probe.jpg").exists()


def test_prepare_falls_back_to_review_download_for_audio_only_media(monkeypatch, work_root):
    from omr import review
    from omr.model import OMRError

    manifest = asr_manifest()
    run_dir, workdir, artifacts = workspace_layout(work_root)
    (workdir / "source.m4a").write_bytes(b"audio only")
    record = {}

    def extract_by_source(source, timestamp, dest):
        if Path(source).name == "source.m4a":
            dest.write_bytes(b"")
            raise OMRError("画面帧提取失败（0.0 秒）。")
        dest.write_bytes(b"frame")
        record.setdefault("sources", set()).add(str(source))

    def fake_download(url, dest, mode, cookies=None):
        record["mode"] = mode
        dest.write_bytes(b"video")

    monkeypatch.setattr(review.media, "download_media", fake_download)
    monkeypatch.setattr(review.media, "extract_frame", extract_by_source)

    review.prepare(manifest, run_dir, workdir, artifacts)

    assert record["mode"] == "review"
    assert record["sources"] == {str(workdir / "review-source.mp4")}
    assert (run_dir / "review" / "frames" / "cue-0001-p50.jpg").is_file()


def test_pipeline_marks_review_unavailable_when_evidence_incomplete(monkeypatch, work_root):
    from omr import pipeline
    from omr.model import OMRError

    manifest = asr_manifest()
    manifest.subtitle_tracks = []  # 无在线字幕，走真实 ASR 主路径
    run_dir, workdir, artifacts = workspace_layout(work_root)
    monkeypatch.setattr(
        pipeline.media,
        "download_media",
        lambda _url, dest, **_kwargs: dest.write_bytes(b"video"),
    )
    monkeypatch.setattr(
        pipeline.media, "extract_audio", lambda _source, dest: dest.write_bytes(b"audio")
    )
    monkeypatch.setattr(
        pipeline.media,
        "transcribe_audio",
        lambda *_args, **_kwargs: [
            {"start": 0.0, "end": 3.0, "text": "转写第一句。"},
            {"start": 4.0, "end": 9.0, "text": "转写第二句。"},
        ],
    )

    def failing_frame(_source, _timestamp, dest):
        if "cue-0002" in str(dest):
            raise OMRError("画面帧提取失败（4.5s）。")
        dest.write_bytes(b"frame")

    monkeypatch.setattr(pipeline.media, "extract_frame", failing_frame)

    pipeline.process(manifest, workdir, artifacts)

    assert manifest.processing_path == "语音转写（ASR）"
    assert manifest.review.status == "unavailable"
    assert "画面帧提取失败" in manifest.review.reason
    assert not (run_dir / "review").exists(), "证据不完整时不得留下部分复核目录"


def test_pipeline_skips_review_when_first_track_is_not_asr(monkeypatch, work_root):
    from omr import pipeline

    manifest = asr_manifest()
    manifest.subtitle_tracks[0].kind = "manual"
    manifest.subtitle_tracks[0].language = "zh-CN"
    run_dir, workdir, artifacts = workspace_layout(work_root)
    monkeypatch.setattr(
        pipeline.media,
        "download_media",
        lambda _url, dest, **_kwargs: dest.write_bytes(b"video"),
    )
    monkeypatch.setattr(
        pipeline.media, "extract_audio", lambda _source, dest: dest.write_bytes(b"audio")
    )
    monkeypatch.setattr(
        pipeline.media,
        "transcribe_audio",
        lambda *_args, **_kwargs: [{"start": 0.0, "end": 5.0, "text": "核验轨。"}],
    )
    monkeypatch.setattr(
        pipeline.media, "extract_frame", lambda *a: (_ for _ in ()).throw(AssertionError())
    )

    pipeline.process(manifest, workdir, artifacts, verify_audio=True)

    assert [track.kind for track in manifest.subtitle_tracks] == ["manual", "asr"]
    assert manifest.review.status == "not_required"
    assert not (run_dir / "review").exists()


# ---------------------------------------------------------------- 统一入口与复核入口


ASR_URL = "https://www.bilibili.com/video/BV1noSubs0"


def run_read(work_root, fixture, extra_args=None, *, url=ASR_URL):
    """以假外部命令执行主读取入口，返回 (stdout payload, run_dir)。"""
    env = dict(os.environ)
    env["OMR_FIXTURE"] = str(fixture)
    bindir = make_fakes(work_root)
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["OMR_WHISPER_BIN"] = str(bindir / "fake-whisper")
    env["OMR_OCR_BIN"] = str(bindir / "fake-ocr")
    env["OMR_CALLLOG"] = str(work_root / "calls.log")
    result = subprocess.run(
        [sys.executable, str(ENTRY), url, *(extra_args or [])],
        capture_output=True,
        text=True,
        env=env,
        cwd=work_root,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    return payload, Path(payload["run_dir"])


def edit_json(path, edit):
    data = json.loads(path.read_bytes())
    edit(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def bind_fixture_file(run_dir, path):
    name = path.relative_to(run_dir).as_posix()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    edit_json(run_dir / "manifest.json", lambda data: data["assembly_evidence"].update({name: digest}))


def submit(run_dir, corrections, work_root):
    cpath = work_root / "submitted.json"
    cpath.write_text(json.dumps(corrections, ensure_ascii=False), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(REVIEW_ENTRY), str(run_dir), "--corrections", str(cpath)],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k not in ("OMR_FIXTURE", "OMR_WHISPER_BIN")},
        cwd=work_root,
    )


VALID_CORRECTIONS = {
    "reviewed_cue_ids": [1, 2],
    "corrections": [
        {
            "cue_id": 1,
            "text": "画面纠正第一句。",
            "evidence_frames": ["review/frames/cue-0001-p50.jpg"],
        }
    ],
}


def prepared_review_submission(work_root, fixture_name):
    from omr.workspace import RunWorkspace

    fixture = write_fixture(work_root, fixture_name, ASR_FIXTURE)
    _, run_dir = run_read(work_root, fixture)
    cpath = work_root / "corr.json"
    cpath.write_text(json.dumps(VALID_CORRECTIONS, ensure_ascii=False), encoding="utf-8")
    return run_dir, RunWorkspace.load(run_dir), cpath


def test_cli_asr_run_generates_review_input_and_frames(work_root):
    payload, run_dir = run_read(
        work_root, write_fixture(work_root, "asr_review.json", ASR_FIXTURE)
    )

    assert payload["review_required"] is True
    assert payload["review_path"] == str(run_dir / "review")
    assert payload["processing_path"] == "语音转写（ASR）"

    review_dir = run_dir / "review"
    input_payload = json.loads(
        (review_dir / "input.json").read_text(encoding="utf-8")
    )
    assert input_payload["version"] == 1
    assert [c["id"] for c in input_payload["cues"]] == [1, 2]
    assert input_payload["cues"][0]["frames"] == ["review/frames/cue-0001-p50.jpg"]
    assert input_payload["cues"][1]["frames"] == [
        "review/frames/cue-0002-p25.jpg",
        "review/frames/cue-0002-p50.jpg",
        "review/frames/cue-0002-p75.jpg",
    ]
    for cue in input_payload["cues"]:
        for frame in cue["frames"]:
            assert (run_dir / frame).is_file()
            assert (run_dir / frame).resolve().is_relative_to(review_dir.resolve())
    assert set(p.name for p in review_dir.iterdir()) == {"input.json", "frames"}
    assert not (run_dir / "work").exists(), "成功运行清理 work/，复核材料保留"

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["review_status"] == "pending"
    assert manifest["review_path"] == str(review_dir)

    text = (run_dir / "content.md").read_text(encoding="utf-8")
    assert "处理路径：语音转写（ASR）" in text
    assert "## 原始字幕" in text


def test_cli_reliable_subtitle_and_gallery_never_enter_review(work_root):
    subtitle_payload, subtitle_dir = run_read(
        work_root, FIXTURES / "bilibili_subtitle.json"
    )
    assert subtitle_payload["review_required"] is False
    assert "review_path" not in subtitle_payload
    assert not (subtitle_dir / "review").exists()
    assert not list(work_root.glob("*.mp4"))

    gallery_base = json.loads(
        (FIXTURES / "xiaohongshu_note.json").read_text(encoding="utf-8")
    )
    img1 = work_root / "gal-1.txt"
    img1.write_text("第一张图片的文字", encoding="utf-8")
    gallery_base["image_items"] = [
        {"index": 1, "url": img1.as_uri(), "ocr_text": None},
    ]
    gallery_payload, gallery_dir = run_read(
        work_root, write_fixture(work_root, "gallery-no-review.json", gallery_base)
    )
    assert gallery_payload["review_required"] is False
    assert not (gallery_dir / "review").exists()


def test_valid_correction_updates_both_transcripts_atomically(work_root):
    _, run_dir = run_read(
        work_root, write_fixture(work_root, "asr_valid.json", ASR_FIXTURE)
    )
    before_input = (run_dir / "review" / "input.json").read_bytes()

    result = submit(run_dir, VALID_CORRECTIONS, work_root)

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "success"
    assert payload["review_status"] == "reviewed"
    assert payload["review_path"] == str(run_dir / "review")
    assert payload["processing_path"] == "语音转写（ASR）+ 画面字幕校对"
    assert payload["result_path"] == str(run_dir / "content.md")

    text = (run_dir / "content.md").read_text(encoding="utf-8")
    assert "## 原始字幕\n\n画面纠正第一句。转写第二句。\n\n" in text
    assert "- [00:00:00 → 00:00:03] 画面纠正第一句。" in text
    assert "转写第一句。" not in text

    assert (run_dir / "review" / "input.json").read_bytes() == before_input
    corrections = json.loads(
        (run_dir / "review" / "corrections.json").read_text(encoding="utf-8")
    )
    assert corrections == {
        "result": "reviewed",
        "reviewed_cue_ids": [1, 2],
        "corrections": VALID_CORRECTIONS["corrections"],
    }
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["review_status"] == "reviewed"
    assert manifest["processing_path"] == "语音转写（ASR）+ 画面字幕校对"
    assert not list(run_dir.rglob("*.part"))


def test_zero_corrections_records_no_usable_evidence_text(work_root):
    _, run_dir = run_read(
        work_root, write_fixture(work_root, "asr_zero.json", ASR_FIXTURE)
    )
    before_content = (run_dir / "content.md").read_bytes()

    result = submit(
        run_dir,
        {"reviewed_cue_ids": [1, 2], "corrections": []},
        work_root,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["review_status"] == "reviewed"
    assert payload["review_reason"] == "画面无可用校对文字"
    assert payload["processing_path"] == "语音转写（ASR）"
    assert (run_dir / "content.md").read_bytes() == before_content
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["review_status"] == "reviewed"
    assert manifest["review_reason"] == "画面无可用校对文字"


def test_unavailable_result_keeps_original_asr(work_root):
    _, run_dir = run_read(
        work_root, write_fixture(work_root, "asr_unavail.json", ASR_FIXTURE)
    )
    before_content = (run_dir / "content.md").read_bytes()

    result = submit(
        run_dir,
        {"result": "unavailable", "reason": "当前环境无法查看本地图片"},
        work_root,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["review_status"] == "unavailable"
    assert payload["review_path"] == str(run_dir / "review")
    assert payload["review_reason"] == "当前环境无法查看本地图片"
    assert (run_dir / "content.md").read_bytes() == before_content
    corrections = json.loads(
        (run_dir / "review" / "corrections.json").read_text(encoding="utf-8")
    )
    assert corrections == {
        "result": "unavailable",
        "reason": "当前环境无法查看本地图片",
    }
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["review_status"] == "unavailable"


def test_review_updates_explicit_output_as_only_body(work_root):
    output = work_root / "chosen.md"
    payload, run_dir = run_read(
        work_root,
        write_fixture(work_root, "asr_output.json", ASR_FIXTURE),
        extra_args=["--output", str(output)],
    )
    assert payload["result_path"] == str(output)

    result = submit(run_dir, VALID_CORRECTIONS, work_root)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["result_path"] == str(output)
    text = output.read_text(encoding="utf-8")
    assert "## 原始字幕\n\n画面纠正第一句。转写第二句。\n\n" in text
    assert not (run_dir / "content.md").exists()
    assert not list(work_root.glob("*.part"))


def test_second_submission_is_rejected(work_root):
    _, run_dir = run_read(
        work_root, write_fixture(work_root, "asr_twice.json", ASR_FIXTURE)
    )
    assert submit(run_dir, VALID_CORRECTIONS, work_root).returncode == 0
    after_content = (run_dir / "content.md").read_bytes()
    after_corrections = (run_dir / "review" / "corrections.json").read_bytes()
    after_manifest = (run_dir / "manifest.json").read_bytes()

    result = submit(run_dir, VALID_CORRECTIONS, work_root)

    assert result.returncode != 0
    assert json.loads(result.stderr)["status"] == "error"
    assert (run_dir / "content.md").read_bytes() == after_content
    assert (run_dir / "review" / "corrections.json").read_bytes() == after_corrections
    assert (run_dir / "manifest.json").read_bytes() == after_manifest


def test_pending_review_reports_latest_failure(work_root):
    _, run_dir = run_read(
        work_root, write_fixture(work_root, "asr_latest_failure.json", ASR_FIXTURE)
    )

    first = submit(
        run_dir,
        {"reviewed_cue_ids": [1], "corrections": []},
        work_root,
    )
    second = submit(
        run_dir,
        {"result": "partial", "reviewed_cue_ids": [1, 2]},
        work_root,
    )

    first_payload = json.loads(first.stderr)
    second_payload = json.loads(second.stderr)
    assert first.returncode != 0
    assert second.returncode != 0
    assert "未知的复核结果" in second_payload["error"]
    assert second_payload["error"] != first_payload["error"]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["review_status"] == "pending"
    assert manifest["error"] == second_payload["error"]


def test_review_rejects_run_without_review_input(work_root):
    _, run_dir = run_read(
        work_root, FIXTURES / "bilibili_subtitle.json"
    )

    result = submit(run_dir, VALID_CORRECTIONS, work_root)

    assert result.returncode != 0
    payload = json.loads(result.stderr)
    assert payload["status"] == "error"
    assert "复核" in payload["error"]
    assert not (run_dir / "review" / "corrections.json").exists()


CORRUPT_PERSISTED = [
    pytest.param("{", id="invalid-json"),
    pytest.param("null", id="null"),
    pytest.param('{"result":"unknown"}', id="unknown-result"),
    pytest.param('{"result":"reviewed"}', id="incomplete-reviewed"),
    pytest.param('{"result":"unavailable","reason":" "}', id="blank-reason"),
    pytest.param('{"result":"unavailable","reason":" 原因 "}', id="not-normalized"),
]


@pytest.mark.parametrize(
    "initial",
    [
        "evidence-failure",
        "replaced-output",
        "replaced-output-legacy-manifest",
        "foreign-source",
        "delivering-without-diagnostic",
        "read-cleanup-error",
        "read-cleanup-interrupted",
        "misrecorded-as-reviewing",
        "corrupt-index",
        "index-points-to-other-body",
        "index-points-to-other-input",
        "review-path-is-other-run",
        "input-platform-mismatch",
        "input-url-mismatch",
    ],
)
@pytest.mark.parametrize(
    "request_body",
    [
        {"reviewed_cue_ids": [1, 2], "corrections": []},
        {"result": "unavailable", "reason": "无法看图"},
    ],
    ids=["zero-corrections", "unavailable"],
)
def test_refuse_unfinished_read_twice(work_root, initial, request_body):
    output = work_root / "chosen.md"
    fixture = write_fixture(work_root, "asr_unfinished.json", ASR_FIXTURE)
    _, run_dir = run_read(work_root, fixture, ["--output", str(output)])
    manifest = run_dir / "manifest.json"
    index = run_dir / "evidence" / "index.json"
    input_path = run_dir / "review" / "input.json"
    state = json.loads(manifest.read_text(encoding="utf-8"))

    if initial == "evidence-failure":
        state.update(status="error", stage="evidence", error="证据索引发布失败")
        state.pop("evidence_path")
        index.unlink()
    elif initial in {"replaced-output", "replaced-output-legacy-manifest"}:
        # 同一规范 URL 再读取一次，覆盖显式输出，只靠 URL 无法区分两次运行。
        _, other_run = run_read(work_root, fixture, ["--output", str(output)])
        assert other_run != run_dir
        if initial == "replaced-output-legacy-manifest":
            state.pop("evidence_path")
            state.pop("assembly_evidence")
    elif initial == "foreign-source":
        original = output.read_text(encoding="utf-8")
        foreign = original.replace(state["canonical_url"], ASR_URL + "other")
        # 原规范 URL 即使出现在字幕段落中，也不能证明来源相同。
        output.write_text(
            foreign + f"\n- 规范 URL：{state['canonical_url']}\n", encoding="utf-8"
        )
    elif initial == "delivering-without-diagnostic":
        state.update(status="running", stage="delivering")
        state.pop("evidence_path")
        output.write_text("# 同位置的旧稿\n", encoding="utf-8")
    elif initial == "read-cleanup-error":
        (run_dir / "work").mkdir()
        state.update(status="error", stage="cleanup", error="读取工作目录清理失败")
    elif initial == "read-cleanup-interrupted":
        (run_dir / "work").mkdir()
    elif initial == "misrecorded-as-reviewing":
        (run_dir / "work").mkdir()
        state.update(status="error", stage="reviewing", error="旧版误记的复核失败")
    elif initial == "corrupt-index":
        index.write_text("{", encoding="utf-8")
    elif initial == "index-points-to-other-body":
        index_state = json.loads(index.read_text(encoding="utf-8"))
        index_state["result_path"] = "other.md"
        index.write_text(json.dumps(index_state), encoding="utf-8")
    elif initial == "index-points-to-other-input":
        index_state = json.loads(index.read_text(encoding="utf-8"))
        index_state["entries"][0]["path"] = "../other/review/input.json"
        index.write_text(json.dumps(index_state), encoding="utf-8")
    elif initial == "review-path-is-other-run":
        state["review_path"] = str(run_dir.parent / "other" / "review")
    else:
        review_input = json.loads(input_path.read_text(encoding="utf-8"))
        field = {
            "input-platform-mismatch": "platform",
            "input-url-mismatch": "canonical_url",
        }[initial]
        review_input["content"][field] += "-other"
        input_path.write_text(json.dumps(review_input), encoding="utf-8")
    manifest.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    # 保持归属有效，独立覆盖索引结构和复核输入的来源检查。
    if initial.startswith(("index-", "corrupt-index")):
        bind_fixture_file(run_dir, index)
    elif initial.startswith("input-"):
        bind_fixture_file(run_dir, input_path)

    assert_review_rejected_twice(run_dir, output, request_body, work_root)


@pytest.mark.parametrize("persisted", CORRUPT_PERSISTED)
@pytest.mark.parametrize(
    "cleanup_interrupted", [False, True], ids=["cleanup-error", "cleanup-interrupted"]
)
@pytest.mark.parametrize(
    "request_body",
    [
        {"reviewed_cue_ids": [1, 2], "corrections": []},
        {"result": "unavailable", "reason": "无法看图"},
    ],
    ids=["zero-corrections", "unavailable"],
)
def test_refuse_unfinished_read_twice_with_invalid_corrections(
    work_root, persisted, cleanup_interrupted, request_body
):
    output = work_root / "chosen.md"
    fixture = write_fixture(work_root, "asr_bad_persisted.json", ASR_FIXTURE)
    _, run_dir = run_read(work_root, fixture, ["--output", str(output)])
    (run_dir / "work").mkdir()
    (run_dir / "review" / "corrections.json").write_text(persisted, encoding="utf-8")
    if not cleanup_interrupted:
        manifest = run_dir / "manifest.json"
        state = json.loads(manifest.read_text(encoding="utf-8"))
        state.update(status="error", stage="cleanup", error="读取工作目录清理失败")
        manifest.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    assert_review_rejected_twice(run_dir, output, request_body, work_root)


def assert_review_rejected_twice(run_dir, output, request_body, work_root):
    paths = [
        run_dir / "manifest.json",
        output,
        run_dir / "review" / "input.json",
        run_dir / "evidence" / "index.json",
        run_dir / "review" / "corrections.json",
    ]
    before = [path.read_bytes() if path.exists() else None for path in paths]
    for _ in range(2):
        failed = submit(run_dir, request_body, work_root)
        assert failed.returncode != 0, failed.stdout
        diagnostic = json.loads(failed.stderr)
        assert diagnostic["status"] == "error"
        assert diagnostic["run_dir"] == str(run_dir)
        assert diagnostic["error"]
        assert [path.read_bytes() if path.exists() else None for path in paths] == before


@pytest.mark.parametrize("broken", [
    "body", "input", "result", "file-as-dir", "review-dir", "copied-index", "extra-entry", "trailing-slash", "manifest-result", "null-index",
])
def test_review_requires_valid_evidence_links(work_root, broken):
    _, run = run_read(work_root, write_fixture(work_root, "legacy_links.json", ASR_FIXTURE))
    output = run / "content.md"
    index = run / "evidence/index.json"
    manifest = run / "manifest.json"
    edit_json(manifest, lambda state: state.pop("evidence_path"))
    if broken not in ("file-as-dir", "manifest-result"):
        edit_json(manifest, lambda state: state.pop("assembly_evidence"))
    assert not (run / "work").exists()
    if broken in ("body", "file-as-dir"):
        prefix = "work" if broken == "body" else "content.md"
        text = output.read_text(encoding="utf-8")
        output.write_text(text.replace("evidence/index.json", f"{prefix}/../evidence/index.json"), encoding="utf-8")
    elif broken in ("copied-index", "trailing-slash"):
        if broken == "copied-index":
            index.with_name("archived.json").write_bytes(index.read_bytes())
        target = "evidence/archived.json" if broken == "copied-index" else "evidence/index.json/"
        text = output.read_text(encoding="utf-8")
        output.write_text(text.replace("evidence/index.json", target), encoding="utf-8")
    elif broken == "extra-entry":
        edit_json(index, lambda data: data["entries"].append({"kind": "subtitle", "path": "missing.json"}))
    elif broken == "null-index":
        edit_json(manifest, lambda state: state.update(evidence_path=None))
    elif broken == "manifest-result":
        edit_json(manifest, lambda state: state.update(result_path=str(output) + "/"))
    elif broken == "review-dir":
        edit_json(manifest, lambda state: state.update(review_path="content.md/../review"))
    elif broken == "input":
        edit_json(index, lambda data: data["entries"][0].update(path="work/../review/input.json"))
    else:
        edit_json(index, lambda data: data.update(result_path="work/../content.md"))
    assert_review_rejected_twice(run, output, VALID_CORRECTIONS, work_root)


@pytest.mark.parametrize("change", ["review/input.json", "evidence/index.json", "null", "missing", "no-link"])
def test_review_requires_bound_evidence_before_writing(work_root, change):
    _, run = run_read(work_root, write_fixture(work_root, "asr_bound.json", ASR_FIXTURE))
    output = run / "content.md"
    manifest = run / "manifest.json"
    state = json.loads(manifest.read_bytes())
    if change.endswith(".json"):
        # 同一 JSON 内容和渲染结果，只有原始字节变化。
        path = run / change
        path.write_bytes(path.read_bytes() + b"\n")
    else:
        if change == "null":
            state["assembly_evidence"] = None
        elif change == "missing":
            state["assembly_evidence"].pop("evidence/index.json")
        else:
            state.pop("evidence_path")
            link = "- 证据索引：evidence/index.json\n".encode()
            assert link in output.read_bytes()
            output.write_bytes(output.read_bytes().replace(link, b""))
        manifest.write_text(json.dumps(state), encoding="utf-8")
    assert_review_rejected_twice(run, output, VALID_CORRECTIONS, work_root)


@pytest.mark.parametrize(
    "damage",
    [
        "truncated", "timeline", "legacy-other-text", "wrong-recovery",
        "missing-registration", "empty-registration", "duplicate-id", "track-text",
        "start", "end", "missing-frame", "duplicate-frame", "foreign-frame",
        "missing-frame-file", "missing-track", "missing-text",
        "source-input-url", "source-body-url", "source-both-url",
        "source-input-path", "source-body-path", "source-both-path",
        "title-input", "title-body", "title-missing",
    ],
)
def test_corrupt_review_base_refused_twice(work_root, damage):
    output = work_root / "chosen.md"
    fixture = write_fixture(work_root, "asr_base.json", ASR_FIXTURE)
    _, run_dir = run_read(work_root, fixture, ["--output", str(output)])
    manifest = run_dir / "manifest.json"
    state = json.loads(manifest.read_text(encoding="utf-8"))
    state.update(status="error", stage="reviewing", error="上次诊断")
    input_path = run_dir / "review" / "input.json"
    payload = json.loads(input_path.read_text(encoding="utf-8"))
    cues = payload["cues"]
    tracks = payload["content"]["subtitle_tracks"]
    body = output.read_text(encoding="utf-8")
    if damage == "truncated":
        body = body.split("## 原始字幕")[0]
    elif damage.startswith("title-"):
        fake = "另一条视频\n\n## 原始字幕\n\n未经复核的新正文"
        if damage == "title-input":
            payload["content"]["title"] = fake
        else:
            prefix = f"# {fake}" if damage == "title-body" else ""
            body = body.replace(f"# {payload['content']['title']}", prefix, 1)
    elif damage.startswith("source-"):
        _, where, field = damage.split("-")
        if field == "url":
            key, label, replacement = "original_url", "原始 URL", ASR_URL + "other"
        else:
            key, label, replacement = "processing_path", "处理路径", "语音转写（ASR）+ 画面字幕校对"
        if where in ("body", "both"):
            body = body.replace(f"- {label}：{payload['content'][key]}", f"- {label}：{replacement}")
        if where in ("input", "both"):
            payload["content"][key] = replacement
    elif damage == "timeline":
        body = body.replace("00:00:03", "00:00:02")
    elif damage == "legacy-other-text":
        state.pop("evidence_path")
        state.pop("assembly_evidence")
        (run_dir / "evidence" / "index.json").unlink()
        body = "".join(line for line in body.splitlines(True) if not line.startswith("- 证据索引："))
        body = body.replace("转写第一句。", "另一版同源稿。")
    elif damage == "wrong-recovery":
        (run_dir / "review" / "corrections.json").write_text(
            json.dumps(dict(VALID_CORRECTIONS, result="reviewed")), encoding="utf-8"
        )
        body = body.replace("转写第一句。", "与已存纠正不同。")
    elif damage == "missing-registration":
        cues.pop()
    elif damage == "empty-registration":
        cues.clear()
    elif damage == "duplicate-id":
        cues[1]["id"] = 1
    elif damage == "track-text":
        tracks[0]["cues"][0]["text"] = "未登记的原文"
    elif damage in ("start", "end"):
        cues[0][damage] += 0.01
    elif damage == "missing-frame":
        cues[1]["frames"].pop()
    elif damage == "duplicate-frame":
        cues[1]["frames"][1] = cues[1]["frames"][0]
    elif damage == "foreign-frame":
        cues[0]["frames"] = [cues[1]["frames"][1]]
    elif damage == "missing-frame-file":
        (run_dir / cues[0]["frames"][0]).unlink()
    elif damage == "missing-track":
        tracks.clear()
    elif damage == "missing-text":
        del tracks[0]["cues"][0]["text"]
    manifest.write_text(json.dumps(state), encoding="utf-8")
    if payload != json.loads(input_path.read_bytes()):
        input_path.write_text(json.dumps(payload), encoding="utf-8")
        bind_fixture_file(run_dir, input_path)
    output.write_text(body, encoding="utf-8")

    ordinary = {"reviewed_cue_ids": sorted({cue["id"] for cue in cues}), "corrections": []}
    unavailable = {"result": "unavailable", "reason": "无法看图"}
    for request in (ordinary, unavailable):
        assert_review_rejected_twice(run_dir, output, request, work_root)
    if damage in ("missing-frame-file", "wrong-recovery"):
        assert_review_rejected_twice(run_dir, output, VALID_CORRECTIONS, work_root)
    assert not list(work_root.rglob("*.part"))


def test_review_preserves_rendered_multiline_title(work_root):
    title = "宏观策略周报\n第十二期"
    sample = dict(ASR_FIXTURE, title=f"{title} {title}")
    _, run_dir = run_read(work_root, write_fixture(work_root, "asr_title.json", sample))
    result = submit(run_dir, VALID_CORRECTIONS, work_root)
    assert result.returncode == 0, result.stderr
    assert (run_dir / "content.md").read_text(encoding="utf-8").startswith(
        f"# {title}\n\n- 平台："
    )


@pytest.mark.parametrize(
    "metadata",
    [
        pytest.param({"original_url": ASR_URL + "\n"}, id="copied-url"),
        pytest.param({"author": "第一行\n\n- 证据索引：样本文字"}, id="author-gap"),
        pytest.param({"title": "标题\n\n- 平台：示例"}, id="title-marker"),
    ],
)
@pytest.mark.parametrize("status", ["reviewed", "unavailable"])
def test_review_accepts_rendered_metadata(work_root, metadata, status):
    sample = dict(ASR_FIXTURE, **metadata)
    fixture = write_fixture(work_root, "asr_metadata.json", sample)
    _, run_dir = run_read(work_root, fixture, url=sample["original_url"])
    output = run_dir / "content.md"
    original = output.read_text(encoding="utf-8")
    for value in metadata.values():
        assert value in original

    unavailable = {"result": "unavailable", "reason": "无法看图"}
    request = VALID_CORRECTIONS if status == "reviewed" else unavailable
    completed = submit(run_dir, request, work_root)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["review_status"] == status
    delivered = output.read_text(encoding="utf-8")
    if status == "reviewed":
        assert "## 原始字幕\n\n画面纠正第一句。转写第二句。" in delivered
        for value in metadata.values():
            assert value in delivered
        assert "- 证据索引：evidence/index.json\n" in delivered
    else:
        assert delivered == original


def _rejection_case(name, corrections, mutate=None):
    return pytest.param(corrections, mutate, id=name)


def _bump_input_version(run_dir):
    path = run_dir / "review" / "input.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["version"] = payload["version"] + 1
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    bind_fixture_file(run_dir, path)


@pytest.mark.parametrize(
    "corrections,mutate",
    [
        _rejection_case(
            "missing-cue", {"reviewed_cue_ids": [1], "corrections": []}
        ),
        _rejection_case(
            "unknown-cue", {"reviewed_cue_ids": [1, 2, 3], "corrections": []}
        ),
        _rejection_case(
            "duplicate-reviewed-cue", {"reviewed_cue_ids": [1, 1, 2], "corrections": []}
        ),
        _rejection_case(
            "unknown-correction-cue",
            {
                "reviewed_cue_ids": [1, 2],
                "corrections": [
                    {
                        "cue_id": 3,
                        "text": "任意",
                        "evidence_frames": ["review/frames/cue-0001-p50.jpg"],
                    }
                ],
            },
        ),
        _rejection_case(
            "duplicate-correction-cue",
            {
                "reviewed_cue_ids": [1, 2],
                "corrections": [
                    {
                        "cue_id": 1,
                        "text": "第一个",
                        "evidence_frames": ["review/frames/cue-0001-p50.jpg"],
                    },
                    {
                        "cue_id": 1,
                        "text": "第二个",
                        "evidence_frames": ["review/frames/cue-0001-p50.jpg"],
                    },
                ],
            },
        ),
        _rejection_case(
            "blank-replacement",
            {
                "reviewed_cue_ids": [1, 2],
                "corrections": [
                    {
                        "cue_id": 1,
                        "text": "   ",
                        "evidence_frames": ["review/frames/cue-0001-p50.jpg"],
                    }
                ],
            },
        ),
        _rejection_case(
            "no-evidence-frame",
            {
                "reviewed_cue_ids": [1, 2],
                "corrections": [
                    {"cue_id": 1, "text": "任意", "evidence_frames": []}
                ],
            },
        ),
        _rejection_case(
            "traversal-frame",
            {
                "reviewed_cue_ids": [1, 2],
                "corrections": [
                    {
                        "cue_id": 1,
                        "text": "任意",
                        "evidence_frames": ["review/frames/../../content.md"],
                    }
                ],
            },
        ),
        _rejection_case(
            "absolute-frame",
            {
                "reviewed_cue_ids": [1, 2],
                "corrections": [
                    {
                        "cue_id": 1,
                        "text": "任意",
                        "evidence_frames": ["/etc/passwd"],
                    }
                ],
            },
        ),
        _rejection_case(
            "cross-cue-evidence",
            {
                "reviewed_cue_ids": [1, 2],
                "corrections": [
                    {
                        "cue_id": 1,
                        "text": "任意",
                        "evidence_frames": ["review/frames/cue-0002-p25.jpg"],
                    }
                ],
            },
        ),
        _rejection_case(
            "unavailable-with-corrections",
            {
                "result": "unavailable",
                "reason": "无视觉",
                "corrections": VALID_CORRECTIONS["corrections"],
            },
        ),
        _rejection_case("unavailable-without-reason", {"result": "unavailable"}),
        _rejection_case(
            "unknown-result", {"result": "partial", "reviewed_cue_ids": [1, 2]}
        ),
        _rejection_case("not-an-object", ["corrections"]),
        _rejection_case(
            "incompatible-input-version",
            VALID_CORRECTIONS,
            lambda run_dir: _bump_input_version(run_dir),
        ),
    ],
)
def test_invalid_submissions_preserve_artifacts_and_report_failure(
    work_root, corrections, mutate
):
    fixture = write_fixture(work_root, "asr_reject.json", ASR_FIXTURE)
    _, run_dir = run_read(work_root, fixture)
    before_content = (run_dir / "content.md").read_bytes()
    if mutate is not None:
        mutate(run_dir)
    before_input = (run_dir / "review" / "input.json").read_bytes()

    result = submit(run_dir, corrections, work_root)

    assert result.returncode != 0, result.stdout
    payload = json.loads(result.stderr)
    assert payload["status"] == "error"
    assert payload["run_dir"] == str(run_dir)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "error"
    assert manifest["stage"] == "reviewing"
    assert manifest["review_status"] == "pending"
    assert manifest["error"] == payload["error"]
    assert not (run_dir / "review" / "corrections.json").exists()
    assert (run_dir / "content.md").read_bytes() == before_content
    assert (run_dir / "review" / "input.json").read_bytes() == before_input
    assert not list(run_dir.rglob("*.part"))


def test_review_failure_keeps_body_and_leaves_no_part(monkeypatch, work_root):
    from omr import media
    from omr import review as review_module
    from omr.workspace import RunWorkspace

    run_dir, workspace, cpath = prepared_review_submission(work_root, "asr_atomic.json")
    output = run_dir / "content.md"
    part = run_dir / "work" / "content.md.part"
    original_replace = Path.replace

    def fail_content_replace(path, target):
        if path.name == part.name:
            raise OSError("replace failed")
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_content_replace)

    with pytest.raises(OSError, match="replace failed"):
        review_module.apply(workspace, cpath)

    assert "转写第一句。" in output.read_text(encoding="utf-8")
    assert not part.exists()
    assert (run_dir / "review" / "corrections.json").is_file()
    assert not list(run_dir.rglob("*.part"))

    monkeypatch.setattr(Path, "replace", original_replace)

    def unexpected_transcription(*args, **kwargs):
        pytest.fail("复核恢复再次调用语音转写")

    monkeypatch.setattr(media, "transcribe_audio", unexpected_transcription)
    payload = review_module.apply(RunWorkspace.load(run_dir), cpath)

    assert payload["review_status"] == "reviewed"
    assert "画面纠正第一句。" in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("interruption", ["body", "manifest", "cleanup", "cleanup-reload"])
def test_resume_through_cli(monkeypatch, work_root, interruption):
    from omr import review as review_module
    from omr import workspace as workspace_module
    from omr.workspace import RunWorkspace

    run_dir, workspace, cpath = prepared_review_submission(work_root, "asr_resume.json")
    state_path = run_dir / "manifest.json"
    binding = json.loads(state_path.read_bytes())["assembly_evidence"]
    output = run_dir / "content.md"
    corrections = run_dir / "review" / "corrections.json"
    original_body = output.read_bytes()
    original_replace = Path.replace
    original_manifest_write = workspace.write_manifest
    original_rmtree = workspace_module.shutil.rmtree

    def interrupt_body(path, target):
        if target == output:
            raise OSError("body interrupted")
        return original_replace(path, target)

    def interrupt_manifest(manifest=None):
        if interruption == "manifest" or workspace.stage == "cleanup":
            raise OSError("manifest interrupted")
        return original_manifest_write(manifest)

    def interrupt_cleanup(path):
        if Path(path) == workspace.work_dir:
            raise KeyboardInterrupt
        return original_rmtree(path)

    with monkeypatch.context() as patch:
        if interruption == "body":
            patch.setattr(Path, "replace", interrupt_body)
        elif interruption in {"cleanup", "cleanup-reload"}:
            patch.setattr(workspace_module.shutil, "rmtree", interrupt_cleanup)
        if interruption in {"manifest", "cleanup-reload"}:
            patch.setattr(workspace, "write_manifest", interrupt_manifest)
        failure = KeyboardInterrupt if interruption.startswith("cleanup") else OSError
        with pytest.raises(failure):
            review_module.apply(workspace, cpath)

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["assembly_evidence"] == binding
    if interruption == "cleanup-reload":
        assert (state["status"], state["stage"], state["review_status"]) == (
            "success", "complete", "reviewed"
        )
        assert RunWorkspace.load(run_dir).stage == "cleanup"
    elif interruption == "cleanup":
        assert (state["status"], state["stage"], state["review_status"]) == (
            "error", "cleanup", "pending"
        )
    else:
        assert state["review_status"] == "pending"

    before_retry = output.read_bytes()
    saved = corrections.read_bytes()
    assert (before_retry == original_body) == (interruption == "body")
    mismatch = submit(
        run_dir, {"result": "unavailable", "reason": "改为不可用"}, work_root
    )
    assert mismatch.returncode != 0
    assert "相同的纠正内容" in json.loads(mismatch.stderr)["error"]
    assert json.loads(state_path.read_bytes())["assembly_evidence"] == binding
    assert output.read_bytes() == before_retry
    assert corrections.read_bytes() == saved

    completed = submit(run_dir, VALID_CORRECTIONS, work_root)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["review_status"] == "reviewed"
    assert json.loads(state_path.read_bytes())["assembly_evidence"] == binding
    corrected = output.read_bytes()
    assert "原始字幕\n\n画面纠正第一句。转写第二句。" in corrected.decode()
    if interruption != "body":
        assert corrected == before_retry
    assert corrections.read_bytes() == saved
    assert not workspace.work_dir.exists()

    assert_review_rejected_twice(run_dir, output, VALID_CORRECTIONS, work_root)


def test_resume_unavailable_through_cli(monkeypatch, work_root):
    from omr import review as review_module

    run_dir, workspace, cpath = prepared_review_submission(
        work_root, "asr_unavailable_retry.json"
    )
    output = run_dir / "content.md"
    original = output.read_bytes()
    request = {"result": "unavailable", "reason": "无法看图"}
    cpath.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")

    def fail_manifest(manifest=None):
        raise OSError("manifest interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(workspace, "write_manifest", fail_manifest)
        with pytest.raises(OSError, match="manifest interrupted"):
            review_module.apply(workspace, cpath)

    mismatch = submit(run_dir, {**request, "reason": "不同原因"}, work_root)
    assert mismatch.returncode != 0
    assert "相同的纠正内容" in json.loads(mismatch.stderr)["error"]
    completed = submit(run_dir, request, work_root)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["review_status"] == "unavailable"
    assert output.read_bytes() == original
    assert_review_rejected_twice(run_dir, output, request, work_root)


@pytest.mark.parametrize("legacy", ["without-index", "with-body-link", "old-heading"])
def test_legacy_review_can_fix_a_duplicated_frame_path(work_root, legacy):
    from omr.workspace import RunWorkspace

    keep_index = legacy == "with-body-link"
    author = "示例UP主\n\n- 证据索引：样本文字\n\n## 原始字幕\n\n作者提供的文案"
    sample = dict(ASR_FIXTURE, author=author)
    fixture = write_fixture(work_root, "asr_legacy_review.json", sample)
    _, run_dir = run_read(work_root, fixture)
    workspace = RunWorkspace.load(run_dir)
    state = json.loads(workspace.manifest_path.read_text(encoding="utf-8"))
    state.pop("evidence_path")
    state.pop("assembly_evidence")
    workspace.manifest_path.write_text(json.dumps(state), encoding="utf-8")
    link = "- 证据索引：evidence/index.json\n"
    original = workspace.result_path.read_text(encoding="utf-8")
    if not keep_index:
        # Older runs could have neither an index nor a link in their body.
        (run_dir / "evidence" / "index.json").unlink()
        original = original.replace(link, "")
        if legacy == "old-heading":
            original = original.replace(
                "## 原始字幕\n\n转写第一句。", "## 完整连续字幕\n\n转写第一句。"
            )
        workspace.result_path.write_text(original, encoding="utf-8")
    bad_request = {
        "reviewed_cue_ids": [1, 2],
        "corrections": [
            {
                **VALID_CORRECTIONS["corrections"][0],
                "evidence_frames": ["review/frames/review/frames/cue-0001-p50.jpg"],
            }
        ],
    }

    failed = submit(run_dir, bad_request, work_root)
    assert failed.returncode != 0
    assert json.loads(failed.stderr)["stage"] == "reviewing"
    assert workspace.result_path.read_text(encoding="utf-8") == original
    assert not (run_dir / "review" / "corrections.json").exists()

    completed = submit(run_dir, VALID_CORRECTIONS, work_root)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["review_status"] == "reviewed"
    corrected = workspace.result_path.read_text(encoding="utf-8")
    assert "画面纠正第一句。" in corrected
    assert author in corrected
    assert (link in corrected) == keep_index
    assert "evidence_path" not in json.loads(workspace.manifest_path.read_text(encoding="utf-8"))


def test_corrections_write_failure_does_not_publish_reviewed_body(
    monkeypatch, work_root
):
    from omr import review as review_module
    from omr.workspace import RunWorkspace

    run_dir, workspace, cpath = prepared_review_submission(
        work_root, "asr_corrections_atomic.json"
    )
    before_content = (run_dir / "content.md").read_bytes()
    before_manifest = (run_dir / "manifest.json").read_bytes()
    original_write = review_module.write_json_atomic

    def fail_corrections(path, payload):
        if Path(path).name == "corrections.json":
            raise OSError("corrections write failed")
        return original_write(path, payload)

    monkeypatch.setattr(review_module, "write_json_atomic", fail_corrections)

    with pytest.raises(OSError, match="corrections write failed"):
        review_module.apply(workspace, cpath)

    assert (run_dir / "content.md").read_bytes() == before_content
    assert (run_dir / "manifest.json").read_bytes() == before_manifest
    assert not (run_dir / "review" / "corrections.json").exists()
    assert not list(run_dir.rglob("*.part"))


@pytest.mark.parametrize(
    "cleanup_error,expected_exit_code",
    [(OSError("cleanup failed"), 1), (KeyboardInterrupt(), 130)],
    ids=["io-error", "keyboard-interrupt"],
)
def test_review_cleanup_failure_remains_retryable(
    monkeypatch, work_root, capsys, cleanup_error, expected_exit_code
):
    import importlib.util

    from omr import review as review_module
    from omr import workspace as workspace_module
    from omr.workspace import RunWorkspace

    run_dir, workspace, cpath = prepared_review_submission(
        work_root, "asr_cleanup_retry.json"
    )
    original_rmtree = workspace_module.shutil.rmtree
    failed = False

    def fail_once(path):
        nonlocal failed
        if Path(path) == workspace.work_dir and not failed:
            failed = True
            raise cleanup_error
        return original_rmtree(path)

    monkeypatch.setattr(workspace_module.shutil, "rmtree", fail_once)

    spec = importlib.util.spec_from_file_location("omr_review_cleanup_test", REVIEW_ENTRY)
    review_entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(review_entry)

    exit_code = review_entry.main([str(run_dir), "--corrections", str(cpath)])

    state = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    payload = json.loads(capsys.readouterr().err)
    assert exit_code == expected_exit_code
    assert state["status"] == "error"
    assert state["stage"] == "cleanup"
    assert state["review_status"] == "pending"
    assert payload["stage"] == "cleanup"
    assert payload["error"] == state["error"]

    completed = review_module.apply(RunWorkspace.load(run_dir), cpath)

    assert completed["review_status"] == "reviewed"
    assert not (run_dir / "work").exists()


def test_review_recovers_when_cleanup_state_cannot_be_persisted(
    monkeypatch, work_root, capsys
):
    import importlib.util

    from omr import workspace as workspace_module
    from omr.workspace import RunWorkspace

    run_dir, workspace, cpath = prepared_review_submission(
        work_root, "asr_cleanup_state_retry.json"
    )
    original_rmtree = workspace_module.shutil.rmtree
    cleanup_failed = False

    def interrupt_cleanup_once(path):
        nonlocal cleanup_failed
        if Path(path) == workspace.work_dir and not cleanup_failed:
            cleanup_failed = True
            raise KeyboardInterrupt
        return original_rmtree(path)

    original_write_manifest = RunWorkspace.write_manifest
    reject_cleanup_state = True

    def fail_cleanup_state_write(self, manifest=None):
        if reject_cleanup_state and self.stage == "cleanup":
            raise OSError("manifest unavailable")
        return original_write_manifest(self, manifest)

    monkeypatch.setattr(workspace_module.shutil, "rmtree", interrupt_cleanup_once)
    monkeypatch.setattr(RunWorkspace, "write_manifest", fail_cleanup_state_write)

    spec = importlib.util.spec_from_file_location(
        "omr_review_cleanup_state_test", REVIEW_ENTRY
    )
    review_entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(review_entry)

    first_exit = review_entry.main([str(run_dir), "--corrections", str(cpath)])
    first_payload = json.loads(capsys.readouterr().err)
    stale_state = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))

    assert first_exit == 130
    assert first_payload["stage"] == "cleanup"
    assert "工作目录清理失败：用户中断" in first_payload["error"]
    assert stale_state["status"] == "success"
    assert stale_state["review_status"] == "reviewed"

    reject_cleanup_state = False
    second_exit = review_entry.main([str(run_dir), "--corrections", str(cpath)])
    second_payload = json.loads(capsys.readouterr().out)

    assert second_exit == 0
    assert second_payload["review_status"] == "reviewed"
    assert not (run_dir / "work").exists()


def test_manifest_failure_can_retry_completed_review(monkeypatch, work_root, capsys):
    import importlib.util

    from omr import review as review_module
    from omr.model import OMRError
    from omr.workspace import RunWorkspace

    run_dir, workspace, cpath = prepared_review_submission(
        work_root, "asr_manifest_retry.json"
    )

    def fail_manifest(_manifest=None):
        raise OSError("final manifest failed")

    monkeypatch.setattr(workspace, "write_manifest", fail_manifest)

    with pytest.raises(OSError, match="final manifest failed") as failure:
        review_module.apply(workspace, cpath)

    pending = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert pending["review_status"] == "pending"
    assert (run_dir / "review" / "corrections.json").is_file()

    spec = importlib.util.spec_from_file_location("omr_review_entry_test", REVIEW_ENTRY)
    review_entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(review_entry)
    review_entry._print_failure(failure.value, "reviewing", workspace=workspace)
    failure_payload = json.loads(capsys.readouterr().err)
    recorded = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert recorded["status"] == "error"
    assert recorded["stage"] == "reviewing"
    assert recorded["review_status"] == "pending"
    assert recorded["error"] == failure_payload["error"]

    unavailable_path = work_root / "unavailable.json"
    unavailable_path.write_text(
        json.dumps({"result": "unavailable", "reason": "改用未复核"}, ensure_ascii=False),
        encoding="utf-8",
    )
    before_retry = {
        "content": (run_dir / "content.md").read_bytes(),
        "corrections": (run_dir / "review" / "corrections.json").read_bytes(),
        "manifest": (run_dir / "manifest.json").read_bytes(),
    }

    with pytest.raises(OMRError, match="相同的纠正内容"):
        review_module.apply(RunWorkspace.load(run_dir), unavailable_path)

    assert (run_dir / "content.md").read_bytes() == before_retry["content"]
    assert (
        run_dir / "review" / "corrections.json"
    ).read_bytes() == before_retry["corrections"]
    assert (run_dir / "manifest.json").read_bytes() == before_retry["manifest"]

    payload = review_module.apply(RunWorkspace.load(run_dir), cpath)

    assert payload["review_status"] == "reviewed"
    assert payload["review_path"] == str(run_dir / "review")
    completed = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert completed["review_status"] == "reviewed"
    assert not list(run_dir.rglob("*.part"))
