# -*- coding: utf-8 -*-
"""PaddleOCR 图片文字识别处理器（唯一 OCR 后端，简体中文模型）。

经 argv 调用独立 runner，便于测试用假命令替换（OMR_OCR_BIN）。
只识别文字，不生成画面描述。
"""

import json
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from .model import OMRError
from .platform_http import last_error_line

OCR_RUNNER = Path(__file__).resolve().parent / "ocr_runner.py"

# worker 崩溃后可能卡在崩溃处理器内永不退出（真实样本已复现），
# 每张图限时终止并报错，错误信息带图片文件名以便定位编号。
DEFAULT_TIMEOUT_SECONDS = 600


def require_ocr():
    if "paddleocr" not in sys.modules and importlib.util.find_spec("paddleocr") is None:
        raise OMRError(
            "缺少 PaddleOCR，无法识别图片文字。请安装 paddleocr 后重试。", exit_code=3
        )


def ocr_image(image_path, workdir, model_cache,
              timeout_seconds=DEFAULT_TIMEOUT_SECONDS):
    """识别单张图片，返回文本或无文字结果；识别失败时抛出异常。"""
    ocr_bin = os.environ.get("OMR_OCR_BIN")
    name = Path(image_path).name
    if ocr_bin:
        argv = [ocr_bin, str(image_path)]
    else:
        require_ocr()
        argv = [sys.executable, str(OCR_RUNNER), str(image_path)]
    argv += ["--workdir", str(workdir), "--model-cache", str(model_cache)]
    try:
        result = subprocess.run(argv, capture_output=True, text=True,
                                timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        raise OMRError(
            f"图片 OCR 失败（{name}）：worker 超过 {timeout_seconds} 秒未返回，已终止。"
        ) from exc
    except OSError as exc:
        raise OMRError(f"图片 OCR 失败（{name}）：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise OMRError(f"图片 OCR 失败（{name}）：输出无效，无法解码。") from exc
    if result.returncode != 0:
        raise OMRError(
            f"图片 OCR 失败（{name}）：{last_error_line(result.stderr)}"
        )
    try:
        payload = json.loads(result.stdout)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise OMRError(f"图片 OCR 失败（{name}）：输出无效，无法解析 JSON。") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        raise OMRError(f"图片 OCR 失败（{name}）：输出无效，须包含字符串 text。")
    text = payload["text"]
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise OMRError(f"图片 OCR 失败（{name}）：输出无效，文字无法编码为 UTF-8。") from exc
    return text.strip() or None
