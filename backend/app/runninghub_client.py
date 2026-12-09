from __future__ import annotations

import http.client
import json
import logging
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

from app.models import GenerationRequest
from app.settings_store import SettingsStore

BASE_URL = "https://www.runninghub.cn/openapi/v2"
CANCEL_URL = "https://www.runninghub.cn/task/openapi/cancel"
TIMEOUT = 30
FILE_RETRIES = 3
MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024
SUBMIT_WINDOW_SECONDS = 60
FILE_HOST_SUFFIXES = (
    ".myqcloud.com",
    ".runninghub.cn",
    ".runninghubai.com",
    ".volces.com",
)
ALLOWED_BINARY_TYPES = {"text/plain", "application/octet-stream"}

logger = logging.getLogger(__name__)

_WIN_PATH = re.compile(r"(?i)\b[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n]+\\)*[^\\/:*?\"<>|\r\n]*")
_BEARER_TOKEN = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:api[_-]?key|token|secret|password|authorization|signature|sig)\b[\"']?\s*[:=]\s*[\"']?)"
    r"(?:bearer\s+)?([^\s,;&\"'}\]]+)"
)


def _sanitize_response_detail(text: str) -> str:
    """第三方响应体可能回显凭据或本地路径，写入错误信息前先脱敏。"""
    text = _BEARER_TOKEN.sub(lambda match: f"{match.group(1)}<redacted>", text)
    text = _SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}<redacted>", text)
    return _WIN_PATH.sub("<path>", text)



def _unsent_reason(exc: BaseException) -> str | None:
    """连接尚未建立就失败时，可以确认请求没有到达 RunningHub，属于可安全重试的失败。"""
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError)):
        return str(reason)
    return None


class RunningHubError(RuntimeError):
    pass


class UnknownSubmissionError(RunningHubError):
    pass


class RunningHubPermanentError(RunningHubError):
    """鉴权失败、工作流不存在等重试也无法恢复的错误。"""


class SubmitRateLimitError(RunningHubError):
    pass


class UnsafeDownloadError(RunningHubError):
    pass


def runninghub_error_message(message: object) -> str:
    text = str(message)
    if text.lower() == "workflow not exists":
        return "RunningHub 工作流不存在或当前账号无权使用，请在设置中填写该账号可用的 Workflow ID"
    return text


def is_permanent_error(exc: Exception) -> bool:
    """区分重试无意义的永久错误（401/403/404 等 4xx、鉴权、工作流不存在）。"""
    if isinstance(exc, RunningHubPermanentError):
        return True
    text = str(exc)
    match = re.search(r"HTTP (\d{3})", text)
    if match:
        code = int(match.group(1))
        return 400 <= code < 500 and code not in (408, 429)
    lowered = text.lower()
    return (
        "workflow not exists" in lowered
        or "工作流不存在" in text
        or "未设置 RunningHub API Key" in text
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "重定向已禁止", headers, fp)


def node_info_list(request: GenerationRequest) -> list[dict[str, object]]:
    if request.cot == "off":
        plan_abc = False
        abc_value = ""
    else:
        plan_abc = not request.abc.strip()
        abc_value = "" if plan_abc else request.abc
    mode = "melody" if request.cot == "melody" else "full"
    items: list[tuple[str, str, object]] = [
        ("56", "value", request.style),
        ("57", "value", request.lyrics),
        ("49", "value", plan_abc),
        ("47", "value", abc_value),
        ("44", "mode", mode),
        ("48", "mode", mode),
        ("41", "format", "mp3"),
    ]
    if request.lm_seed is not None:
        items.append(("55", "seed", request.lm_seed))
    items.extend(
        [
            ("58", "seed", request.seed),
            ("52", "steps", request.steps),
            ("52", "cfg", request.cfg),
            ("48", "max_duration", request.duration_seconds),
        ]
    )
    return [
        {"nodeId": node, "fieldName": field, "fieldValue": value}
        for node, field, value in items
    ]


def validate_download_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password:
        raise UnsafeDownloadError("无效的文件地址")
    if not any(host == suffix[1:] or host.endswith(suffix) for suffix in FILE_HOST_SUFFIXES):
        raise UnsafeDownloadError(f"不允许的文件来源: {host}")


def safe_filename(url: str) -> str:
    name = urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")
    return name[:120] or "result.mp3"


class RunningHubClient:
    def __init__(
        self,
        settings: SettingsStore,
        *,
        submit_per_minute: int = 6,
        download_opener=None,
        sleep=time.sleep,
    ) -> None:
        self.settings = settings
        self.submit_per_minute = max(1, min(submit_per_minute, 120))
        self._submit_hits: deque[float] = deque()
        self._submit_lock = threading.Lock()
        self._download_opener = download_opener or urllib.request.build_opener(_NoRedirectHandler())
        self._sleep = sleep

    def _credentials(self) -> tuple[str, str]:
        runninghub = self.settings.secrets().runninghub
        if not runninghub.api_key:
            raise RunningHubPermanentError("未设置 RunningHub API Key，请先完成服务配置")
        return runninghub.api_key, runninghub.workflow_id

    def _check_submit_rate(self) -> None:
        now = time.monotonic()
        with self._submit_lock:
            while self._submit_hits and now - self._submit_hits[0] >= SUBMIT_WINDOW_SECONDS:
                self._submit_hits.popleft()
            if len(self._submit_hits) >= self.submit_per_minute:
                raise SubmitRateLimitError("提交过于频繁，请稍后再试")
            self._submit_hits.append(now)

    @staticmethod
    def _read_json_response(response) -> dict:
        try:
            data = json.loads(response.read().decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RunningHubError("RunningHub 返回格式异常") from exc
        if not isinstance(data, dict):
            raise RunningHubError("RunningHub 返回格式异常")
        return data

    def _post_url(self, url: str, payload: dict, key: str, *, submitting: bool = False) -> dict:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return self._read_json_response(response)
        except urllib.error.HTTPError as exc:
            detail = _sanitize_response_detail(
                exc.read().decode("utf-8", errors="replace")
            )[:500]
            message = f"RunningHub HTTP {exc.code}: {detail}"
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                raise RunningHubPermanentError(message) from exc
            raise RunningHubError(message) from exc
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            if submitting:
                unsent = _unsent_reason(exc)
                if unsent is not None:
                    logger.warning("RunningHub 提交未发出：%s", unsent)
                    raise RunningHubError(
                        f"提交失败：无法连接 RunningHub（{unsent}），任务未提交"
                    ) from exc
                logger.warning("RunningHub 提交结果未知", exc_info=True)
                raise UnknownSubmissionError(
                    f"提交结果未知（{exc}），已停止自动重试，请核对云端任务"
                ) from exc
            raise RunningHubError("RunningHub 连接失败，请稍后重试") from exc
        except RunningHubError as exc:
            if submitting:
                logger.warning("RunningHub 提交响应无法确认", exc_info=True)
                raise UnknownSubmissionError(
                    f"提交响应无法确认（{exc}），已停止自动重试，请核对云端任务"
                ) from exc
            raise

    def submit(self, request: GenerationRequest) -> dict:
        key, workflow_id = self._credentials()
        self._check_submit_rate()
        payload = {
            "addMetadata": False,
            "nodeInfoList": node_info_list(request),
            "instanceType": "default",
        }
        data = self._post_url(
            f"{BASE_URL}/run/workflow/{workflow_id}", payload, key, submitting=True
        )
        task_id = data.get("taskId")
        if not task_id:
            message = runninghub_error_message(
                data.get("errorMessage") or data.get("errorCode") or "云端未返回任务 ID"
            )
            raise RunningHubError(message)
        return {
            "task_id": str(task_id),
            "status": str(data.get("status") or "RUNNING"),
            "error": str(data.get("errorMessage") or ""),
        }

    def query(self, task_id: str) -> dict:
        key, _ = self._credentials()
        data = self._post_url(f"{BASE_URL}/query", {"taskId": task_id}, key)
        results = []
        for item in data.get("results") or []:
            if isinstance(item, dict):
                results.append(
                    {
                        "nodeId": str(item.get("nodeId") or ""),
                        "outputType": str(item.get("outputType") or ""),
                        "url": str(item.get("url") or ""),
                    }
                )
        # 部分接口把计费字段放在根层，与 usage 对象并存，统一合并供用量统计使用
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        merged_usage = dict(usage)
        for key in ("consumeMoney", "consumeCoins", "thirdPartyConsumeMoney", "taskCostTime"):
            if key in data and key not in merged_usage:
                merged_usage[key] = data.get(key)
        return {
            "task_id": str(data.get("taskId") or task_id),
            "status": str(data.get("status") or ""),
            "error_code": str(data.get("errorCode") or ""),
            "error": str(data.get("errorMessage") or ""),
            "results": results,
            "usage": merged_usage,
        }

    def cancel(self, task_id: str) -> dict:
        key, _ = self._credentials()
        reason = ""
        try:
            data = self._post_url(CANCEL_URL, {"apiKey": key, "taskId": task_id}, key)
            code = data.get("code")
            if code in (None, 0, 200, "0", "200") and data.get("data") is not False:
                return {"ok": True, "task_id": task_id, "method": "openapi"}
            reason = str(data.get("msg") or data.get("errorCode") or code)
        except RunningHubError as exc:
            reason = str(exc)
        # 不再回退到把 apiKey 拼进 URL 的接口：密钥只走请求体与 Authorization 头。
        raise RunningHubError(f"云端拒绝取消（{reason or '排队取消失败'}）")

    def download(self, url: str) -> bytes:
        validate_download_url(url)
        host = urllib.parse.urlparse(url).hostname or "未知来源"
        request = urllib.request.Request(url, headers={"User-Agent": "yue2-karaoke-station/1.0"})
        last_error: Exception | None = None
        for attempt in range(FILE_RETRIES + 1):
            try:
                with self._download_opener.open(request, timeout=60) as response:
                    content_type = (response.headers.get_content_type() or "").lower()
                    if not (content_type.startswith("audio/") or content_type in ALLOWED_BINARY_TYPES):
                        raise UnsafeDownloadError(f"不允许的文件类型: {content_type}")
                    length = response.headers.get("Content-Length")
                    if length and int(length) > MAX_DOWNLOAD_BYTES:
                        raise UnsafeDownloadError("音频超过 256MB 上限")
                    body = response.read(MAX_DOWNLOAD_BYTES + 1)
                if not body:
                    raise UnsafeDownloadError("音频内容为空")
                if len(body) > MAX_DOWNLOAD_BYTES:
                    raise UnsafeDownloadError("音频超过 256MB 上限")
                return body
            except urllib.error.HTTPError as exc:
                if 300 <= exc.code < 400:
                    raise UnsafeDownloadError(f"不允许重定向 (HTTP {exc.code})") from exc
                if exc.code >= 500 and attempt < FILE_RETRIES:
                    last_error = exc
                    self._sleep(0.5 * (attempt + 1))
                    continue
                raise RunningHubError(
                    f"下载失败: HTTP {exc.code}（来源 {host}，已尝试 {attempt + 1} 次）"
                ) from exc
            except UnsafeDownloadError:
                raise
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt < FILE_RETRIES:
                    self._sleep(0.5 * (attempt + 1))
                    continue
        reason = getattr(last_error, "reason", last_error)
        raise RunningHubError(
            f"下载失败: {reason}（来源 {host}，已尝试 {FILE_RETRIES + 1} 次）"
        )
