# -*- coding: utf-8 -*-
"""三个平台适配器共用的 HTTP 访问与错误报告工具。"""

import json
import math
import re
import shutil
import subprocess
from http.client import HTTPException, IncompleteRead
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from .model import AccessRestrictedError, OMRError

UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

UA_DESKTOP = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def make_opener():
    opener = build_opener()
    opener.addheaders = [("User-Agent", UA)]
    return opener


def request(url):
    return Request(url, headers={"User-Agent": UA})


def _set_response_timeout(response, timeout):
    """把当前剩余时间下推到底层 socket；测试替身可以没有 socket。"""
    fp = getattr(response, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    for candidate in (sock, raw, fp):
        setter = getattr(candidate, "settimeout", None)
        if setter:
            setter(max(timeout, 0.001))
            return


def _check_range(status, ranges, size):
    # 收齐一个分段也可能缺少其余内容。请求完整资源时，范围必须从 0 覆盖到末尾。
    if status != 206 and not ranges:
        return
    if (
        not size or len(ranges) != 1
        or not re.fullmatch(rf"bytes 0+-0*{size - 1}/0*{size}", ranges[0].strip(), re.I)
    ):
        raise OSError(f"HTTP {status} 资源不完整")


def check_complete_response(response, size):
    """先排除本次响应提前结束，再按实际字节数核对整个资源。"""
    remaining = getattr(response, "length", None)
    if isinstance(remaining, int) and remaining > 0:
        raise OSError(f"响应读取中断：尚缺 {remaining} 字节")
    headers = getattr(response, "headers", None)
    ranges = headers.get_all("Content-Range", []) if headers else []
    _check_range(getattr(response, "status", None), ranges, size)


def _read_body_until(response, deadline, timeout, url):
    """分块读取响应，并在每次底层读取前重新应用绝对截止时间。"""
    read1 = getattr(response, "read1", None)
    if read1 is None:
        return response.read()

    chunks = []
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError(f"页面访问超过 {math.ceil(timeout)} 秒：{url}")
        _set_response_timeout(response, remaining)
        chunk = read1(64 * 1024)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def open_text(opener, req, timeout, started=None, *, check_error=None):
    """在一个墙钟截止时间内完成打开与正文读取。"""
    started = monotonic() if started is None else started
    deadline = started + timeout
    url = getattr(req, "full_url", str(req))

    def read_text(response):
        data = _read_body_until(response, deadline, timeout, url)
        if monotonic() > deadline:
            raise TimeoutError(f"页面访问超过 {math.ceil(timeout)} 秒：{url}")
        check_complete_response(response, len(data))
        return data.decode("utf-8", "replace")

    try:
        with opener.open(req, timeout=timeout) as response:
            return read_text(response)
    except HTTPError as exc:
        # urllib 把错误正文保存在 fp。先让平台识别明确限制，其余情况保留原状态码。
        if check_error is not None and exc.fp is not None:
            try:
                with exc:
                    check_error(read_text(exc.fp))
            except (HTTPException, OSError, ValueError):
                pass
        raise
    except IncompleteRead as exc:
        raise OSError(f"响应读取中断：{exc}") from exc


def fetch_text(url, ua=None, referer=None, timeout=30, *, check_error=None):
    """取 URL 文本。B站等按 TLS 指纹拦截 Python 客户端（412）时退回 curl。"""
    started = monotonic()
    headers = {"User-Agent": ua or UA}
    if referer:
        headers["Referer"] = referer
    req = Request(url, headers=headers)
    try:
        return open_text(build_opener(), req, timeout, started=started, check_error=check_error)
    except HTTPError as exc:
        if exc.code != 412:
            raise
        remaining = timeout - (monotonic() - started)
        if remaining <= 0:
            raise TimeoutError(f"页面访问超过 {math.ceil(timeout)} 秒：{url}")
        return _curl_text(url, headers, remaining, check_error=check_error)


def _curl_text(url, headers, timeout, *, check_error=None):
    if shutil.which("curl") is None:
        raise OMRError(
            "平台接口拒绝了 Python 客户端（HTTP 412），需要 curl 作为备用 HTTP 通道。"
            "请安装 curl 后重试。", exit_code=3,
        )
    max_time = max(timeout, 0.001)
    # -L 跟随重定向，只取最终状态。响应头单独输出，正文按原始字节计数。
    argv = ["curl", "-sL", "--max-time", f"{max_time:.3f}",
            "--write-out", "\n%{http_code}%{stderr}%{header_json}", url]
    for key, value in headers.items():
        argv += ["-H", f"{key}: {value}"]
    try:
        result = subprocess.run(argv, capture_output=True, timeout=max_time)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"页面访问超过 {math.ceil(max_time)} 秒：{url}") from exc
    if result.returncode == 28:
        raise TimeoutError(f"页面访问超过 {math.ceil(max_time)} 秒：{url}")
    if result.returncode != 0:
        raise OMRError(f"页面访问失败（curl 退出码 {result.returncode}）：{url}", exit_code=4)
    data, separator, code = result.stdout.rpartition(b"\n")
    if not separator or len(code) != 3 or not code.isdigit():
        raise OSError("curl 未返回 HTTP 状态码")
    status = int(code)
    text = data.decode("utf-8", "replace")
    if not 200 <= status < 300:
        if check_error is not None:
            try:
                check_error(text)
            except ValueError:
                pass
        raise HTTPError(url, status, "页面访问失败", {}, None)
    # 旧版 curl 没有 header_json，仍可处理普通响应，206 必须有完整范围。
    metadata = json.loads(result.stderr) if result.stderr.startswith(b"{") else {}
    _check_range(status, metadata.get("content-range", []), len(data))
    return text


def fail_closed(markers, html, platform):
    """页面包含限制标记时立即失败，不重试、不绕过。"""
    for marker in markers:
        if marker in html:
            raise AccessRestrictedError(
                f"{platform}页面要求：{marker}。受限制内容不支持自动处理，已停止。",
                exit_code=4,
            )


def parse_embedded_json(html, pattern, what):
    """从页面提取嵌入 JSON；解析失败时明确报告，不产生貌似完整的结果。"""
    m = re.search(pattern, html, re.S)
    if not m:
        raise OMRError(f"无法从{what}提取数据，页面结构可能已变化。", exit_code=4)
    try:
        return json.loads(m.group(1))
    except ValueError:
        raise OMRError(f"{what}数据解析失败，页面结构可能已变化。", exit_code=4)


def last_error_line(stderr):
    lines = (stderr or "").strip().splitlines()
    return lines[-1] if lines else "未知错误"
