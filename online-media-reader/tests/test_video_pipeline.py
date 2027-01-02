# -*- coding: utf-8 -*-
"""Ticket 02：通过统一入口验证字幕优先、按需下载转写、--keep-media 与依赖检查。

外部命令边界用假可执行文件替换（临时 PATH），调用记录写入临时日志；
测试不访问真实网络，不产生仓库内残留。
"""

import io
import json
import os
import shlex
import stat
import subprocess
import sys
import textwrap
import types
from http.client import HTTPResponse
from pathlib import Path

import pytest

MODULE_DIR = Path(__file__).resolve().parent.parent / "skills" / "online-media-reader"
sys.path.insert(0, str(MODULE_DIR / "scripts"))

from omr import pipeline, whisper_runner
from omr.model import ContentManifest, OMRError
from omr.pipeline import _transcription_context as context
from omr.subtitles import track_from_asr_segments

ENTRY = MODULE_DIR / "scripts" / "read.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

FAKE_YTDLP = """#!/bin/sh
printf 'yt-dlp %s\\n' "$*" >> "$OMR_CALLLOG"
printf 'media' > "$4"
"""

FAKE_FFMPEG = """#!/bin/sh
printf 'ffmpeg %s\\n' "$*" >> "$OMR_CALLLOG"
for _last in "$@"; do :; done
printf 'media' > "$_last"
"""

FAKE_OCR = """#!/bin/sh
printf 'ocr %s\\n' "$*" >> "$OMR_CALLLOG"
text=$(cat "$1")
printf '{"text": "%s"}' "$text"
"""

FAKE_WHISPER = """#!/bin/sh
printf 'whisper %s\\n' "$*" >> "$OMR_CALLLOG"
cat <<'JSON'
[{"start": 0.0, "end": 3.0, "text": "转写第一句。"},
 {"start": 4.0, "end": 9.0, "text": "转写第二句。"}]
JSON
"""

ASR_FIXTURE = {
    "platform": "bilibili",
    "original_url": "https://www.bilibili.com/video/BV1noSubs0",
    "canonical_url": "https://www.bilibili.com/video/BV1noSubs0",
    "content_type": "video",
    "title": "固定样本：无字幕视频",
    "author": "示例UP主",
    "published_at": "2026-08-05",
    "duration": 10,
    "subtitle_tracks": [],
    "media_items": [],
    "image_items": [],
    "summary": None,
}

INCOMPLETE_FIXTURE = {
    "platform": "bilibili",
    "original_url": "https://www.bilibili.com/video/BV1partial0",
    "canonical_url": "https://www.bilibili.com/video/BV1partial0",
    "content_type": "video",
    "title": "固定样本：不完整字幕视频",
    "author": "示例UP主",
    "published_at": "2026-08-06",
    "duration": 60,
    "subtitle_tracks": [
        {
            "language": "zh-CN",
            "kind": "auto",
            "cues": [{"start": 0.0, "end": 6.0, "text": "仅有的少量自动字幕。"}],
        }
    ],
    "media_items": [],
    "image_items": [],
    "summary": None,
}


def write_fixture(work_root, name, data):
    path = work_root / name
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def make_fakes(work_root):
    bindir = work_root / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in [
        ("yt-dlp", FAKE_YTDLP),
        ("ffmpeg", FAKE_FFMPEG),
        ("fake-whisper", FAKE_WHISPER),
        ("fake-ocr", FAKE_OCR),
    ]:
        script = bindir / name
        script.write_text(textwrap.dedent(body), encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return bindir


def run_entry(url, output, work_root, fixture=None, extra_args=None, fakes=True, calllog=None):
    env = dict(os.environ)
    env.pop("OMR_FIXTURE", None)
    env.pop("OMR_WHISPER_BIN", None)
    env.pop("OMR_OCR_BIN", None)
    if fixture is not None:
        env["OMR_FIXTURE"] = fixture
    if fakes:
        bindir = make_fakes(work_root)
        env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
        env["OMR_WHISPER_BIN"] = str(bindir / "fake-whisper")
        env["OMR_OCR_BIN"] = str(bindir / "fake-ocr")
        log = calllog or (work_root / "calls.log")
        env["OMR_CALLLOG"] = str(log)
    return subprocess.run(
        [sys.executable, str(ENTRY), url, "--output", str(output)] + (extra_args or []),
        capture_output=True,
        text=True,
        env=env,
        cwd=work_root,
    )


def calls(work_root):
    log = work_root / "calls.log"
    if not log.exists():
        return []
    return [line for line in log.read_text().splitlines() if line.strip()]


def test_reliable_subtitle_used_without_download(work_root):
    out = work_root / "out.md"
    result = run_entry(
        "https://www.bilibili.com/video/BV1sample00",
        out,
        work_root,
        fixture=str(FIXTURES / "bilibili_subtitle.json"),
    )
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "人工字幕" in text
    assert "处理路径：人工字幕" in text
    assert calls(work_root) == []
    assert list(work_root.glob("*.mp4")) == list(work_root.glob("*.m4a")) == []


def test_missing_subtitle_triggers_asr(work_root):
    fixture = write_fixture(work_root, "no_subs.json", ASR_FIXTURE)
    out = work_root / "out.md"
    result = run_entry("https://www.bilibili.com/video/BV1noSubs0", out, work_root, fixture=fixture)
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "语音转写（ASR）" in text
    assert "处理路径：语音转写（ASR）" in text
    assert "转写第一句。" in text
    assert "00:00:04" in text
    invoked = calls(work_root)
    assert any(c.startswith("yt-dlp") for c in invoked)
    assert any(c.startswith("whisper") for c in invoked)
    # 无 --keep-media：不残留媒体
    assert list(work_root.glob("*.mp4")) == []


def test_asr_renders_continuous_and_timed_transcripts(work_root):
    fixture = write_fixture(work_root, "no_subs_cont.json", ASR_FIXTURE)
    out = work_root / "out.md"
    result = run_entry("https://www.bilibili.com/video/BV1noSubs0", out, work_root, fixture=fixture)
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "## 原始字幕\n\n转写第一句。转写第二句。\n\n" in text
    assert "- [00:00:04 → 00:00:09] 转写第二句。" in text


def test_verify_audio_renders_single_continuous_transcript_from_first_track(work_root):
    out = work_root / "out.md"
    result = run_entry(
        "https://www.bilibili.com/video/BV1sample00",
        out,
        work_root,
        fixture=str(FIXTURES / "bilibili_subtitle.json"),
        extra_args=["--verify-audio"],
    )
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert text.count("## 原始字幕") == 1
    assert "## 原始字幕\n\n第一句固定样本字幕。第二句固定样本字幕。\n\n" in text


def test_incomplete_subtitle_lists_original_and_warns(work_root):
    fixture = write_fixture(work_root, "partial.json", INCOMPLETE_FIXTURE)
    out = work_root / "out.md"
    result = run_entry("https://www.bilibili.com/video/BV1partial0", out, work_root, fixture=fixture)
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "处理路径：语音转写（ASR）" in text
    assert "自动字幕" in text
    assert "仅有的少量自动字幕。" in text
    assert "人工核对" in text
    # ASR 为主要正文（在前），原字幕单列在后
    assert text.index("转写第一句。") < text.index("仅有的少量自动字幕。")


def test_keep_media_downloads_without_asr(work_root):
    out = work_root / "out.md"
    result = run_entry(
        "https://www.bilibili.com/video/BV1sample00",
        out,
        work_root,
        fixture=str(FIXTURES / "bilibili_subtitle.json"),
        extra_args=["--keep-media"],
    )
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "处理路径：人工字幕" in text
    assert "ASR" not in text
    invoked = calls(work_root)
    assert any(c.startswith("yt-dlp") for c in invoked)
    assert not any(c.startswith("whisper") for c in invoked)
    run_dir = Path(json.loads(result.stdout)["run_dir"])
    assert (run_dir / "artifacts" / "source.mp4").is_file()


def test_verify_audio_transcribes_reliable_subtitle_without_keeping_media(work_root):
    out = work_root / "out.md"
    result = run_entry(
        "https://www.bilibili.com/video/BV1sample00",
        out,
        work_root,
        fixture=str(FIXTURES / "bilibili_subtitle.json"),
        extra_args=["--verify-audio"],
    )
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "处理路径：人工字幕 + 原音核验（ASR）" in text
    assert text.index("第一句固定样本字幕。") < text.index("转写第一句。")
    assert "在线字幕与转写结果可能存在实质差异" in text
    invoked = calls(work_root)
    assert any(c.startswith("yt-dlp") for c in invoked)
    assert any(c.startswith("whisper") for c in invoked)
    assert not [p for p in work_root.iterdir() if p.suffix in (".mp4", ".m4a", ".wav")]


def test_verify_audio_keeps_reliable_subtitle_when_asr_is_empty(monkeypatch, work_root):
    import sys as _sys

    _sys.path.insert(0, str(MODULE_DIR / "scripts"))
    from omr import pipeline
    from omr.model import ContentManifest, SubtitleCue, SubtitleTrack

    manifest = ContentManifest(
        platform="bilibili",
        original_url="u",
        canonical_url="u",
        content_type="video",
        title="t",
        duration=10,
        subtitle_tracks=[
            SubtitleTrack(
                language="zh-CN",
                kind="manual",
                cues=[SubtitleCue(start=0, end=10, text="可靠字幕")],
            )
        ],
    )
    monkeypatch.setattr(
        pipeline.media, "download_media", lambda u, d, mode, cookies=None: d.write_bytes(b"x")
    )
    monkeypatch.setattr(pipeline.media, "extract_audio", lambda a, b: b.write_bytes(b"x"))
    monkeypatch.setattr(pipeline.media, "transcribe_audio", lambda a, m, **kwargs: [])

    pipeline.process(manifest, work_root, work_root / "artifacts", verify_audio=True)

    assert [track.kind for track in manifest.subtitle_tracks] == ["manual"]
    assert manifest.processing_path == "人工字幕（原音核验无结果）"


def test_keep_media_saves_media_even_with_unreliable_subtitle(work_root):
    fixture = write_fixture(work_root, "partial_keep.json", dict(INCOMPLETE_FIXTURE, cookie_file=None))
    out = work_root / "keep.md"
    result = run_entry(
        "https://www.bilibili.com/video/BV1partial0",
        out,
        work_root,
        fixture=fixture,
        extra_args=["--keep-media"],
    )
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    assert "处理路径：语音转写（ASR）" in text
    run_dir = Path(json.loads(result.stdout)["run_dir"])
    assert (run_dir / "artifacts" / "source.mp4").is_file()


def test_cookie_file_deleted_after_media_located(monkeypatch, work_root):
    import sys as _sys

    _sys.path.insert(0, str(MODULE_DIR / "scripts"))
    from omr import pipeline
    from omr.model import ContentManifest

    cookie = work_root / "cookies.txt"
    cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    manifest = ContentManifest(
        platform="douyin",
        original_url="u", canonical_url="u", content_type="video",
        title="t", duration=60, cookie_file=str(cookie),
    )
    saved = {}

    def fake_download(url, dest, mode, cookies=None):
        saved["cookies"] = cookies
        dest.write_bytes(b"x")

    monkeypatch.setattr(pipeline.media, "download_media", fake_download)
    monkeypatch.setattr(
        pipeline.media, "extract_audio", lambda a, b: b.write_bytes(b"x")
    )
    monkeypatch.setattr(
        pipeline.media,
        "transcribe_audio",
        lambda a, m, **kwargs: [{"start": 0.0, "end": 5.0, "text": "转写句。"}],
    )
    monkeypatch.setattr(
        pipeline.media, "extract_frame", lambda *_args: _args[2].write_bytes(b"frame")
    )
    pipeline.process(manifest, work_root, work_root / "artifacts")
    assert saved["cookies"] == str(cookie), "yt-dlp 应收到匿名 Cookie"
    assert not cookie.exists(), "媒体定位完成后 Cookie 应尽早删除"
    assert manifest.cookie_file is None


def test_douyin_media_branch_creates_cookie_on_demand(monkeypatch, work_root):
    import sys as _sys

    _sys.path.insert(0, str(MODULE_DIR / "scripts"))
    from omr import pipeline
    from omr.model import ContentManifest

    cookie = work_root / "cookies.txt"
    manifest = ContentManifest(
        platform="douyin",
        original_url="u",
        canonical_url="https://www.douyin.com/video/1",
        content_type="video",
        title="t",
        duration=10,
    )
    used = {}

    def fake_cookie_jar(url, workdir):
        used["cookie_url"] = url
        cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        return cookie

    def fake_download(url, dest, mode, cookies=None):
        used["download_cookie"] = cookies
        dest.write_bytes(b"x")

    monkeypatch.setattr(pipeline.browser_session, "anonymous_cookie_jar", fake_cookie_jar)
    monkeypatch.setattr(pipeline.media, "download_media", fake_download)
    monkeypatch.setattr(pipeline.media, "extract_audio", lambda a, b: b.write_bytes(b"x"))
    monkeypatch.setattr(
        pipeline.media,
        "transcribe_audio",
        lambda a, m, **kwargs: [{"start": 0.0, "end": 5.0, "text": "转写句。"}],
    )

    pipeline.process(manifest, work_root, work_root / "artifacts")

    assert used == {
        "cookie_url": manifest.canonical_url,
        "download_cookie": str(cookie),
    }
    assert not cookie.exists()


def test_douyin_direct_media_does_not_require_browser(monkeypatch, work_root):
    import sys as _sys

    _sys.path.insert(0, str(MODULE_DIR / "scripts"))
    from omr import pipeline
    from omr.model import ContentManifest, MediaSources

    manifest = ContentManifest(
        platform="douyin",
        original_url="u",
        canonical_url="u",
        content_type="video",
        title="直连媒体",
        media_sources=MediaSources(
            audio="https://cdn/audio.mp4",
            muxed="https://cdn/video.mp4",
            referer="https://www.douyin.com/",
        ),
    )
    monkeypatch.setattr(
        pipeline.browser_session,
        "anonymous_cookie_jar",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("已有直连媒体时不应启动浏览器")
        ),
    )
    monkeypatch.setattr(
        pipeline.media,
        "download_direct",
        lambda _url, dest, **_kwargs: dest.write_bytes(b"media"),
    )
    monkeypatch.setattr(
        pipeline.media,
        "extract_audio",
        lambda _source, dest: dest.write_bytes(b"audio"),
    )
    monkeypatch.setattr(
        pipeline.media,
        "transcribe_audio",
        lambda *_args, **_kwargs: [{"start": 0, "end": 1, "text": "正文"}],
    )

    pipeline.process(manifest, work_root, work_root / "artifacts")

    assert manifest.processing_path == "语音转写（ASR）"


@pytest.fixture
def douyin_keep_media(monkeypatch, work_root):
    sys.path.insert(0, str(MODULE_DIR / "scripts"))
    from omr import pipeline
    from omr.model import ContentManifest, MediaSources

    url = "https://cdn/video.mp4"
    manifest = ContentManifest(
        platform="douyin",
        original_url="u",
        canonical_url="u",
        content_type="video",
        title="合成流",
        media_sources=MediaSources(audio=url, muxed=url, referer="https://www.douyin.com/"),
    )
    workdir = work_root / "run/work"
    workdir.mkdir(parents=True)
    artifacts = workdir.parent / "artifacts"
    downloads, audio_sources, frame_sources = [], [], []

    def extract_audio(source, dest, *, require_complete=False):
        if require_complete:
            assert source == workdir / "source.mp4"
            assert not (artifacts / "source.mp4").exists()
            assert not manifest.media_items
        audio_sources.append(source)
        dest.write_bytes(b"audio")

    def extract_frame(source, _time, dest):
        frame_sources.append(source)
        dest.write_bytes(b"frame")

    monkeypatch.setattr(pipeline.media, "extract_audio", extract_audio)
    monkeypatch.setattr(pipeline.media, "extract_frame", extract_frame)
    monkeypatch.setattr(
        pipeline.media,
        "transcribe_audio",
        lambda *_args, **_kwargs: [{"start": 0, "end": 1, "text": "正文"}],
    )
    return manifest, workdir, artifacts, downloads, audio_sources, frame_sources


@pytest.fixture
def fake_douyin_keep_media(monkeypatch, douyin_keep_media):
    from omr import pipeline

    _, _, _, downloads, _, _ = douyin_keep_media

    def download(url, dest, referer=None, **_options):
        downloads.append((url, referer))
        dest.write_bytes(b"media")

    monkeypatch.setattr(pipeline.media, "download_direct", download)
    return douyin_keep_media


def test_douyin_kept_muxed_source_is_downloaded_once(fake_douyin_keep_media):
    from omr import pipeline

    manifest, workdir, artifacts, downloads, audio_sources, frame_sources = fake_douyin_keep_media
    pipeline.process(manifest, workdir, artifacts, keep_media=True)

    kept = artifacts / "source.mp4"
    sources = manifest.media_sources
    assert downloads == [(sources.muxed, sources.referer)]
    assert audio_sources == [workdir / "source.mp4"]
    assert {Path(source) for source in frame_sources} == {kept}
    review_input = workdir.parent / "review/input.json"
    assert manifest.review.required and review_input.is_file()
    frame, = json.loads(review_input.read_text(encoding="utf-8"))["cues"][0]["frames"]
    assert (workdir.parent / frame).stat().st_size > 0
    assert manifest.media_items == [{"path": str(kept)}]
    assert kept.read_bytes() == b"media" and not (workdir / "source.mp4").exists()


def test_douyin_distinct_sources_stay_separate(fake_douyin_keep_media):
    from omr import pipeline
    from omr.model import MediaSources

    manifest, workdir, artifacts, downloads, audio_sources, frame_sources = fake_douyin_keep_media
    manifest.media_sources = MediaSources(
        audio="https://cdn/audio.m4a",
        muxed=manifest.media_sources.muxed,
        referer=manifest.media_sources.referer,
    )
    pipeline.process(manifest, workdir, artifacts, keep_media=True)

    sources = manifest.media_sources
    assert len(downloads) == 2
    assert set(downloads) == {(sources.audio, sources.referer), (sources.muxed, sources.referer)}
    assert audio_sources == [workdir / "source.m4a"]
    assert frame_sources == [artifacts / "source.mp4"]


@pytest.mark.parametrize("failure", ["download", "extract", "publish"])
def test_kept_muxed_failure_stops_before_asr(monkeypatch, fake_douyin_keep_media, failure):
    from omr import pipeline
    from omr.model import OMRError

    manifest, workdir, artifacts, downloads, audio_sources, frame_sources = fake_douyin_keep_media
    if failure == "download":
        def fail_download(url, dest, referer=None, **_options):
            downloads.append((url, referer))
            dest.write_bytes(b"incomplete")
            dest.with_suffix(".mp4.part").write_bytes(b"incomplete")
            raise OMRError("下载中断")

        monkeypatch.setattr(pipeline.media, "download_direct", fail_download)
        error, message = OMRError, "下载中断"
    elif failure == "extract":
        def fail_extract(source, dest, *, require_complete):
            assert require_complete and source == workdir / "source.mp4"
            assert not (artifacts / "source.mp4").exists()
            assert not manifest.media_items
            audio_sources.append(source)
            dest.write_bytes(b"incomplete")
            raise OMRError("音频提取失败")

        monkeypatch.setattr(pipeline.media, "extract_audio", fail_extract)
        error, message = OMRError, "音频提取失败"
    else:
        def fail_publish(_source, _target):
            raise OSError("发布失败")

        monkeypatch.setattr(Path, "replace", fail_publish)
        error, message = OSError, "发布失败"

    monkeypatch.setattr(pipeline.media, "transcribe_audio", lambda *_args, **_kwargs: pytest.fail("不应转写"))
    with pytest.raises(error, match=message):
        pipeline.process(manifest, workdir, artifacts, keep_media=True)
    assert downloads == [(manifest.media_sources.muxed, manifest.media_sources.referer)]
    assert audio_sources == ([] if failure == "download" else [workdir / "source.mp4"])
    assert not frame_sources and not manifest.media_items
    assert not (artifacts / "source.mp4").exists()
    assert not list(workdir.iterdir())


@pytest.mark.parametrize(
    "status, headers, wire_body, error",
    [
        pytest.param(200, b"Content-Length: 50\r\n", b"media", "响应体不完整", id="early-eof"),
        pytest.param(
            200, b"Content-Length: 50, 50\r\n", b"media", "响应体不完整", id="combined-short-200",
        ),
        pytest.param(
            200, b"Content-Length: 5\r\nContent-Length: 50\r\n",
            b"media", "响应体不完整", id="conflicting-short-200",
        ),
        pytest.param(200, b"Content-Length: 5\r\n", b"media", None, id="complete"),
        pytest.param(200, b"Content-Length: 5, 05\r\n", b"media", None, id="combined-complete-200"),
        pytest.param(200, b"", b"media", None, id="unknown-length"),
        pytest.param(
            200, b"Content-Range: bytes 0-4/50\r\nContent-Length: 5\r\n", b"media",
            "资源不完整", id="partial-range-on-200",
        ),
        pytest.param(
            200, b"Content-Range: bytes 0-4/5\r\nContent-Length: 5\r\n", b"media",
            None, id="full-range-on-200",
        ),
        pytest.param(
            200, b"Transfer-Encoding: chunked\r\n", b"5\r\nmedia\r\n0\r\n\r\n", None, id="chunked",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/50\r\nContent-Length: 5\r\n", b"media",
            "资源不完整", id="prefix",
        ),
        pytest.param(206, b"Content-Range: bytes 1-5/6\r\n", b"media", "资源不完整", id="suffix"),
        pytest.param(206, b"Content-Range: bytes 0-4/*\r\n", b"media", "资源不完整", id="unknown-total"),
        pytest.param(206, b"", b"media", "资源不完整", id="missing-range"),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\nContent-Range: bytes 1-5/6\r\n",
            b"media", "资源不完整", id="duplicate-ranges",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5, bytes 1-5/6\r\n", b"media",
            "资源不完整", id="combined-ranges",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\nContent-Type: multipart/byteranges; boundary=x\r\n",
            b"media", "资源不完整", id="multipart-with-range",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\nContent-Type: video/mp4\r\n"
            b"Content-Type: multipart/byteranges; boundary=x\r\n",
            b"media", "资源不完整", id="duplicate-content-type",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\n"
            b"Content-Type: video/mp4; name=x, multipart/byteranges; boundary=x\r\n",
            b"media", "资源不完整", id="combined-content-type",
        ),
        pytest.param(
            206, b'Content-Range: bytes 0-4/5\r\nContent-Type: video/mp4; name="a,b"\r\n',
            b"media", None, id="quoted-content-type-parameter",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\nContent-Length: 5\r\nContent-Length: 6\r\n",
            b"media", "资源不完整", id="conflicting-length-headers",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\nContent-Length: 5, 6\r\n",
            b"media", "资源不完整", id="conflicting-length-list",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\nContent-Length: +5\r\n",
            b"media", "资源不完整", id="invalid-length",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\nContent-Length: 5\r\nContent-Length: 5\r\n",
            b"media", None, id="equal-length-headers",
        ),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\nContent-Length: 5, 05\r\n",
            b"media", None, id="equal-length-list",
        ),
        pytest.param(206, b"Content-Range: bytes 0-49/50\r\n", b"media", "资源不完整", id="short-range-body"),
        pytest.param(206, b"Content-Range: bytes 0-3/4\r\n", b"media", "资源不完整", id="long-range-body"),
        pytest.param(
            206, b"Content-Range: bytes 0-4/5\r\nContent-Length: 5\r\n", b"media", None, id="full-range",
        ),
        pytest.param(
            206, b"Content-Range: Bytes 00-04/05\r\nTransfer-Encoding: chunked\r\n",
            b"5\r\nmedia\r\n0\r\n\r\n", None, id="full-range-chunked",
        ),
    ],
)
def test_douyin_kept_muxed_http_body(
    monkeypatch, douyin_keep_media, status, headers, wire_body, error
):
    from omr import pipeline
    from omr.model import OMRError

    manifest, workdir, artifacts, downloads, audio_sources, frame_sources = douyin_keep_media

    def open_response(request, *, timeout):
        downloads.append((request.full_url, request.get_header("Referer")))
        assert request.get_header("Range") is None
        raw = f"HTTP/1.1 {status}\r\n".encode() + headers + b"\r\n" + wire_body
        response = HTTPResponse(types.SimpleNamespace(makefile=lambda _mode: io.BytesIO(raw)))
        response.begin()
        return response

    monkeypatch.setattr(pipeline.media, "urlopen", open_response)
    kept = artifacts / "source.mp4"
    if error:
        monkeypatch.setattr(
            pipeline.media, "transcribe_audio", lambda *_args, **_kwargs: pytest.fail("不应转写")
        )
        with pytest.raises(OMRError, match=error):
            pipeline.process(manifest, workdir, artifacts, keep_media=True)
        assert not audio_sources and not frame_sources and not manifest.media_items
        assert not kept.exists() and not list(workdir.iterdir())
        assert not manifest.review.required and not (workdir.parent / "review/input.json").exists()
    else:
        pipeline.process(manifest, workdir, artifacts, keep_media=True)
        assert kept.read_bytes() == b"media"
        assert audio_sources == [workdir / "source.mp4"] and frame_sources == [kept]
        assert manifest.review.required
    assert downloads == [(manifest.media_sources.muxed, manifest.media_sources.referer)]


def test_blank_asr_segments_are_treated_as_no_result(monkeypatch, work_root):
    import sys as _sys

    _sys.path.insert(0, str(MODULE_DIR / "scripts"))
    from omr import pipeline
    from omr.model import ContentManifest

    manifest = ContentManifest(
        platform="bilibili",
        original_url="u",
        canonical_url="u",
        content_type="video",
        title="空白转写",
    )
    monkeypatch.setattr(
        pipeline.media,
        "download_media",
        lambda _url, dest, **_kwargs: dest.write_bytes(b"media"),
    )
    monkeypatch.setattr(
        pipeline.media,
        "extract_audio",
        lambda _source, dest: dest.write_bytes(b"audio"),
    )
    monkeypatch.setattr(
        pipeline.media,
        "transcribe_audio",
        lambda *_args, **_kwargs: [{"start": 0, "end": 1, "text": "   "}],
    )

    pipeline.process(manifest, work_root, work_root / "artifacts")

    assert manifest.subtitle_tracks == []
    assert manifest.processing_path == "未获得文字（转写无结果）"
    assert manifest.cookie_file is None


def test_missing_dependency_fails_only_when_needed(work_root):
    out = work_root / "out.md"
    # 字幕可靠：无下载依赖也应成功
    result = run_entry(
        "https://www.bilibili.com/video/BV1sample00",
        out,
        work_root,
        fixture=str(FIXTURES / "bilibili_subtitle.json"),
        fakes=False,
    )
    assert result.returncode == 0, result.stderr
    # 需要下载但 PATH 中没有 yt-dlp：明确失败并指出缺失能力
    fixture = write_fixture(work_root, "no_subs2.json", ASR_FIXTURE)
    empty_bin = work_root / "emptybin"
    empty_bin.mkdir()
    out2 = work_root / "out2.md"
    env_clean = dict(os.environ)
    env_clean["PATH"] = str(empty_bin)
    env_clean["OMR_FIXTURE"] = fixture
    env_clean.pop("OMR_WHISPER_BIN", None)
    result = subprocess.run(
        [sys.executable, str(ENTRY), "https://www.bilibili.com/video/BV1noSubs0",
         "--output", str(out2)],
        capture_output=True, text=True, env=env_clean, cwd=work_root,
    )
    assert result.returncode == 3
    assert "yt-dlp" in result.stderr
    assert not out2.exists()


def test_chinese_asr_receives_language_and_page_context(work_root):
    fixture = write_fixture(work_root, "zh-context.json", ASR_FIXTURE)
    out = work_root / "out.md"

    result = run_entry(
        "https://www.bilibili.com/video/BV1noSubs0",
        out,
        work_root,
        fixture=fixture,
    )

    assert result.returncode == 0, result.stderr
    whisper = next(c for c in calls(work_root) if c.startswith("whisper"))
    assert "--language zh" in whisper
    assert "--initial-prompt" in whisper
    assert "固定样本：无字幕视频" in whisper
    assert "示例UP主" in whisper
    assert "--download-root" in whisper
    assert str(work_root / ".media" / "tools" / "faster-whisper") in whisper


def test_asr_dependencies_select_verified_pair():
    spec = MODULE_DIR / "requirements.txt"
    lines = [line.strip() for line in spec.read_text().splitlines()]
    assert {line for line in lines if line.startswith(("faster-whisper", "av=="))} == {
        "faster-whisper==1.2.1",
        "av==14.2.0",
    }


def test_whisper_dependency_check_does_not_require_downloader(monkeypatch):
    from omr import media

    monkeypatch.setattr(media.shutil, "which", lambda _name: None)
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace())
    media.require_transcribe_deps()


@pytest.fixture
def whisper_received(monkeypatch):
    received = {}

    class Segment:
        start = 0
        end = 1
        text = "舆情"

    class FakeModel:
        def __init__(self, model_name, download_root=None):
            received["model"] = model_name
            received["download_root"] = download_root

        def transcribe(self, audio_path, **kwargs):
            received["audio"] = audio_path
            received.update(kwargs)
            return [Segment()], None

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        types.SimpleNamespace(WhisperModel=FakeModel),
    )
    return received


def test_whisper_runner_forwards_language_and_prompt(
    monkeypatch, capsys, work_root, whisper_received
):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "whisper-runner",
            "audio.wav",
            "small",
            "--download-root",
            str(work_root / ".media" / "tools" / "faster-whisper"),
            "--language",
            "zh",
            "--initial-prompt",
            "标题：舆情监测；作者：书醒时刻",
        ],
    )

    whisper_runner.main()

    assert whisper_received == {
        "model": "small",
        "download_root": str(work_root / ".media" / "tools" / "faster-whisper"),
        "audio": "audio.wav",
        "language": "zh",
        "initial_prompt": "标题：舆情监测；作者：书醒时刻",
    }
    assert json.loads(capsys.readouterr().out)[0]["text"] == "舆情"


def test_cr02_origin(monkeypatch, work_root, whisper_received):
    from omr.adapters import douyin
    from test_douyin import _gallery_html

    url = "https://www.douyin.com/video/123"
    item = {"aweme_id": "123", "video": {"duration": 10000}, "author": {"nickname": "小林"}}
    monkeypatch.setattr(
        douyin, "_direct_html", lambda *_args, **_kwargs: _gallery_html(item, "123")
    )
    generated = douyin.fetch(url, work_root)
    item["desc"] = "抖音视频 123\n第二行"
    real = douyin.fetch(url, work_root)
    assert generated.title == real.title == "抖音视频 123"
    assert context(generated) == ("zh", "作者：小林")
    assert context(real) == ("zh", "标题：抖音视频 123；作者：小林")
    assert "title_is_placeholder" not in generated.to_dict()
    assert generated.to_dict() == real.to_dict()
    restored = ContentManifest.from_dict(real.to_dict())
    assert restored.title == real.title
    assert restored.title_is_placeholder is False
    assert context(restored) == context(real)

    item.pop("desc")
    item.pop("author")
    placeholder_only = douyin.fetch(url, work_root)
    assert context(placeholder_only) == (None, None)

    bindir = make_fakes(work_root)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("OMR_WHISPER_BIN", str(bindir / "fake-whisper"))
    monkeypatch.setenv("OMR_CALLLOG", str(work_root / "calls.log"))
    monkeypatch.setattr(pipeline, "_ensure_media_access", lambda *_args: None)
    monkeypatch.setattr(pipeline, "_prepare_review_evidence", lambda *_args: None)
    workdir = work_root / ".media" / "run" / "work"
    workdir.mkdir(parents=True)

    for manifest, prompt in [
        (generated, "作者：小林"),
        (real, "标题：抖音视频 123；作者：小林"),
        (placeholder_only, None),
    ]:
        pipeline.process(manifest, workdir, workdir.parent / "artifacts")
        argv = whisper_argv(work_root)
        expected = {
            "audio": str(workdir / "audio.wav"),
            "model": "small",
            "download_root": str(work_root / ".media" / "tools" / "faster-whisper"),
        }
        if prompt:
            assert argv[-4:] == ["--language", "zh", "--initial-prompt", prompt]
            expected.update(language="zh", initial_prompt=prompt)
        else:
            assert "--language" not in argv and "--initial-prompt" not in argv
        whisper_received.clear()
        monkeypatch.setattr(sys, "argv", argv)
        whisper_runner.main()
        assert whisper_received == expected


def test_cr02_adapter_fallbacks(monkeypatch, work_root):
    from omr.adapters import bilibili, douyin, xiaohongshu
    from omr.model import OMRError
    from test_douyin import _gallery_html

    item = {"aweme_id": "123", "images": [{"url_list": ["https://example.invalid/image"]}]}
    monkeypatch.setattr(douyin, "_direct_html", lambda *_a, **_k: _gallery_html(item, "123"))
    gallery = douyin.fetch("https://www.douyin.com/note/123", work_root)
    assert gallery.title == "抖音图文 123"
    assert gallery.title_is_placeholder and context(gallery) == (None, None)

    def unavailable(*_args, **_kwargs):
        raise OMRError("unavailable")

    monkeypatch.setattr(douyin, "_direct_html", lambda *_a, **_k: "")
    monkeypatch.setattr(douyin.browser_session, "anonymous_cookie_jar", unavailable)
    monkeypatch.setattr(bilibili, "_get_json", unavailable)
    monkeypatch.setattr(xiaohongshu, "fetch_text", unavailable)
    monkeypatch.setattr(xiaohongshu.browser_session, "render_state", unavailable)
    note_id = "65abcdef0123456789abcdef"
    xhs_url = f"https://www.xiaohongshu.com/explore/{note_id}"
    for adapter, url, title in [
        (douyin, "https://www.douyin.com/video/123", "抖音视频 123"),
        (bilibili, "https://www.bilibili.com/video/BV1abcdefghj", "B站视频 BV1abcdefghj"),
        (xiaohongshu, xhs_url, f"小红书笔记 {note_id}"),
    ]:
        fallback = adapter.fetch(url, work_root, probe_only=True)
        assert fallback.title == title
        assert fallback.title_is_placeholder and context(fallback) == (None, None)

    note = {"type": "video"}
    monkeypatch.setattr(
        xiaohongshu.browser_session, "render_state", lambda *_a, **_k: {note_id: note}
    )
    generated = xiaohongshu.fetch(xhs_url, work_root)
    note["desc"] = f"小红书笔记 {note_id}\n中文第二行"
    real = xiaohongshu.fetch(xhs_url, work_root)
    assert generated.title == real.title == f"小红书笔记 {note_id}"
    assert generated.title_is_placeholder and context(generated) == (None, None)
    assert not real.title_is_placeholder
    assert context(real) == ("zh", f"标题：小红书笔记 {note_id}")


def test_cr02_context_limit():
    m = ContentManifest("douyin", "u", "u", "video", "a" * 250, "小林")
    assert context(m) == ("zh", ("标题：" + "a" * 250)[:240])


def whisper_argv(work_root):
    # The fake logs shell-spaced arguments, with the free-form prompt last.
    logged = [line for line in calls(work_root) if line.startswith("whisper ")][-1]
    prefix, separator, prompt = logged.partition(" --initial-prompt ")
    return shlex.split(prefix) + ([separator.strip(), prompt] if separator else [])


@pytest.mark.parametrize(
    "title,author,verify_audio,prompt",
    [
        ("World News", "ABC", False, None),
        ("  ", "", False, None),
        (" AI\t课程 ", " ABC ", False, "标题：AI 课程；作者：ABC"),
        ("World News", "ABC", True, None),
    ],
)
def test_cr02_model_options(
    work_root, monkeypatch, whisper_received, title, author, verify_audio, prompt
):
    data = dict(ASR_FIXTURE, title=title, author=author)
    extra_args = []
    expected_model = "small"
    if verify_audio:
        data["subtitle_tracks"] = [
            {"language": "en", "kind": "manual",
             "cues": [{"start": 0.0, "end": 10.0, "text": "World News"}]}
        ]
        extra_args = ["--verify-audio", "--whisper-model", "base"]
        expected_model = "base"
    expected_context = ("zh", prompt) if prompt else (None, None)
    fixture = write_fixture(work_root, "language.json", data)
    out = work_root / "out.md"
    result = run_entry(data["original_url"], out, work_root, fixture, extra_args)
    assert result.returncode == 0, result.stderr
    if verify_audio:
        assert "人工字幕 + 原音核验（ASR）" in out.read_text()
    argv = whisper_argv(work_root)
    monkeypatch.setattr(sys, "argv", argv)
    whisper_runner.main()
    if prompt:
        assert argv[-4:] == ["--language", "zh", "--initial-prompt", prompt]
        assert whisper_received["language"] == "zh"
        assert whisper_received["initial_prompt"] == prompt
    else:
        assert "--language" not in argv and "--initial-prompt" not in argv
        assert "language" not in whisper_received and "initial_prompt" not in whisper_received
    assert context(ContentManifest.from_dict(data)) == expected_context
    assert whisper_received["model"] == expected_model
    assert whisper_received["download_root"] == str(work_root / ".media" / "tools" / "faster-whisper")


@pytest.mark.parametrize(
    ("times", "reason"),
    [
        ({"start": 10, "end": 2}, "结束时间早于开始时间"),
        ({"start": 2, "end": -1}, "不能为负数"),
        ({"start": -1, "end": 3}, "不能为负数"),
        ({"start": 2, "end": 2}, "起止时间相同"),
        ({"start": 0, "end": 3}, "开始时间早于上一段"),
        ({"end": 3}, "缺少 start"),
        ({"start": 2}, "缺少 end"),
        ({"start": True, "end": 3}, "start.*布尔值"),
        ({"start": 2, "end": False}, "end.*布尔值"),
        ({"start": "二", "end": 3}, "start.*数字"),
        ({"start": 2, "end": None}, "end.*数字"),
        ({"start": 2, "end": 10**400}, "end.*溢出"),
        ({"start": float("nan"), "end": 3}, "start.*有限"),
        ({"start": 2, "end": float("inf")}, "end.*有限"),
        ({"start": float("-inf"), "end": 3}, "start.*有限"),
    ],
)
def test_cr03_invalid(times, reason):
    first = dict(start=1, end=3, text="甲")
    with pytest.raises(OMRError, match="第 2 段.*" + reason) as exc:
        track_from_asr_segments([first, dict(times, text="乙")])
    assert exc.value.exit_code == 1


def test_cr03_positions():
    rows = [dict(start=0, end=4, text="甲"), dict(text="  "),
            dict(start=3, end=2, text="乙")]
    with pytest.raises(OMRError, match="第 3 段"):
        track_from_asr_segments(rows)
    rows[2]["end"] = "8"
    rows.extend([dict(start="3", end="5.5", text="丙"), dict(text=42),
                 dict(start=900, end=901, text="丁")])
    cues = track_from_asr_segments(rows).cues
    assert [(c.start, c.end, c.text) for c in cues] == [
        (0, 4, "甲"), (3, 8, "乙"), (3, 5.5, "丙"), (900, 901, "丁"),
    ]


@pytest.mark.parametrize("verify", [False, True], ids=["primary", "verify"])
@pytest.mark.parametrize("outcome", ["damaged", "valid", "empty"])
def test_cr03_delivery(monkeypatch, work_root, verify, outcome):
    rows = [dict(start=0, end=4, text="甲"), dict(text="  "),
            dict(start=3, end={"damaged": 2, "valid": "8", "empty": None}[outcome], text="乙")]
    if outcome == "empty":
        rows = [dict(text="  "), dict(text=None)]
    script = FAKE_WHISPER.split("cat <<'JSON'")[0]
    script += "cat <<'JSON'\n" + json.dumps(rows, ensure_ascii=False) + "\nJSON\n"
    monkeypatch.setattr(sys.modules[__name__], "FAKE_WHISPER", script)
    fixture = (
        str(FIXTURES / "bilibili_subtitle.json")
        if verify else write_fixture(work_root, "asr.json", ASR_FIXTURE)
    )
    url = (
        "https://www.bilibili.com/video/BV1sample00"
        if verify else ASR_FIXTURE["original_url"]
    )
    args = ["--verify-audio"] if verify else []
    if outcome == "damaged":
        args.append("--keep-media")
    out = work_root / "out.md"
    if outcome == "damaged":
        prior = run_entry(
            "https://www.bilibili.com/video/BV1sample00", out, work_root,
            fixture=str(FIXTURES / "bilibili_subtitle.json"), fakes=False,
        )
        assert prior.returncode == 0, prior.stderr
        prior_evidence = Path(json.loads(prior.stdout)["run_dir"]) / "evidence"
        prior_files = {p: p.read_bytes() for p in prior_evidence.rglob("*") if p.is_file()}
        assert prior_evidence / "index.json" in prior_files
        before = out.read_bytes()

    result = run_entry(url, out, work_root, fixture=fixture, extra_args=args)
    frame_calls = [c for c in calls(work_root) if " -frames:v " in c]
    if outcome == "damaged":
        assert result.returncode == 1
        error = json.loads(result.stderr)
        run = Path(error["run_dir"])
        assert error["stage"] == "processing"
        assert "第 3 段" in error["error"]
        assert out.read_bytes() == before
        assert {p: p.read_bytes() for p in prior_evidence.rglob("*") if p.is_file()} == prior_files
        manifest = json.loads((run / "manifest.json").read_text())
        assert manifest["status"] == "error"
        assert manifest["stage"] == error["stage"]
        assert manifest["error"] == error["error"]
        assert not (run / "review/input.json").exists()
        assert not (run / "evidence/index.json").exists()
        assert (run / "artifacts/source.mp4").read_bytes() == b"media"
        assert not frame_calls
        return

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    run = Path(payload["run_dir"])
    text = out.read_text(encoding="utf-8")
    review_input = run / "review/input.json"
    assert (run / "evidence/index.json").is_file()
    if verify:
        assert "## 原始字幕\n\n第一句固定样本字幕。第二句固定样本字幕。\n\n" in text
        if outcome == "valid":
            assert text.count("## 原始字幕") == 1
            assert text.index("第一句固定样本字幕。") < text.index("## 语音转写（ASR）（asr）")
            assert "- [00:00:03 → 00:00:08] 乙" in text
        else:
            assert "原音核验无结果" in text
    elif outcome == "valid":
        assert "## 原始字幕\n\n甲乙\n\n" in text
        cues = json.loads(review_input.read_text())["cues"]
        assert [(c["id"], c["start"], c["end"], c["original_text"], len(c["frames"])) for c in cues] == [
            (1, 0, 4, "甲", 1), (2, 3, 8, "乙", 3),
        ]
        positions = {"0001-p50": "2.000", "0002-p25": "4.250",
                     "0002-p50": "5.500", "0002-p75": "6.750"}
        assert [Path(f).stem for f in cues[0]["frames"]] == ["cue-0001-p50"]
        assert [Path(f).stem for f in cues[1]["frames"]] == [
            "cue-0002-p25", "cue-0002-p50", "cue-0002-p75",
        ]
        for frame in [f for c in cues for f in c["frames"]]:
            assert (run / frame).read_bytes() == b"media"
            timestamp = positions[Path(frame).stem.removeprefix("cue-")]
            assert any(f" -ss {timestamp} " in call and call.endswith(str(run / frame))
                       for call in frame_calls)
        assert payload["review_required"] is True
        return
    else:
        assert "未获得文字（转写无结果）" in text
        assert "## 原始字幕" not in text
    assert payload["review_status"] == "not_required"
    assert not review_input.exists()
    assert not frame_calls
