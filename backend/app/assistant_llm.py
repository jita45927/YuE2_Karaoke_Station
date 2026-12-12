from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

from app.settings_store import LlmSettings, normalize_llm_base_url

READ_TIMEOUT = 120
MAX_STREAM_SECONDS = 180
MAX_ATTEMPTS = 3
RETRY_STATUS = {429, 500, 502, 503, 504}


class LlmError(RuntimeError):
    pass


def chat_url(base_url: str) -> str:
    try:
        base = normalize_llm_base_url(base_url).rstrip("/")
    except ValueError as exc:
        raise LlmError(f"大模型接口地址不合法：{exc}") from exc
    if not base:
        raise LlmError("未配置大模型接口地址，请先完成服务设置")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _error_message(status: int, detail: str) -> str:
    message = ""
    code = ""
    try:
        payload = json.loads(detail)
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            message = str(error.get("message") or "")
            code = str(error.get("code") or "")
        elif isinstance(error, str):
            message = error
    except ValueError:
        pass
    if status in {401, 403}:
        hint = f"：{message}" if message else "，请检查服务设置"
        return f"大模型 API Key 无效或无权访问当前模型{hint}"
    if status == 429:
        return f"大模型请求被限流：{message or '请稍后重试'}"
    fallback = message or detail[:200] or code
    if not fallback:
        fallback = "接口未返回错误详情，请检查接口地址、模型名称和密钥权限"
    return f"大模型接口返回 HTTP {status}：{fallback}"


def _normalize_usage(raw: Any) -> dict[str, int] | None:
    """把不同供应商的 usage 字段归一为 prompt/completion/total tokens。"""
    if not isinstance(raw, dict):
        return None

    def number(*keys: str) -> int:
        for key in keys:
            value = raw.get(key)
            if isinstance(value, bool) or value is None:
                continue
            try:
                return max(0, int(float(value)))
            except (TypeError, ValueError):
                continue
        return 0

    prompt = number("prompt_tokens", "input_tokens")
    completion = number("completion_tokens", "output_tokens")
    total = number("total_tokens")
    if total <= 0:
        total = prompt + completion
    if prompt == 0 and completion == 0 and total == 0:
        return None
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def _whole_message(body: str) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise LlmError("大模型返回了无法解析的内容") from exc
    if isinstance(payload, dict) and payload.get("error"):
        error = payload["error"]
        message = error.get("message") if isinstance(error, dict) else error
        raise LlmError(f"大模型接口报错：{message}")
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise LlmError("大模型返回格式异常")
    message = choices[0].get("message") or {}
    calls = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        calls.append(
            {
                "id": str(call.get("id") or f"call_{len(calls)}"),
                "name": str(function.get("name") or ""),
                "arguments": str(function.get("arguments") or "{}"),
            }
        )
    return {
        "content": str(message.get("content") or ""),
        "tool_calls": [call for call in calls if call["name"]],
        "usage": _normalize_usage(payload.get("usage")),
    }


def _collect_calls(slots: dict[int, dict[str, str]]) -> list[dict[str, str]]:
    calls = []
    for index in sorted(slots):
        slot = slots[index]
        if slot["name"]:
            calls.append(
                {
                    "id": slot["id"] or f"call_{index}",
                    "name": slot["name"],
                    "arguments": slot["arguments"] or "{}",
                }
            )
    return calls


class OpenAICompatibleClient:
    def __init__(self, opener: Any = None, sleep=time.sleep) -> None:
        self._opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._sleep = sleep

    def stream(
        self,
        settings: LlmSettings,
        messages: list[dict],
        tools: list[dict],
        tool_choice: Any = None,
        max_tokens: int = 1600,
    ) -> Iterator[dict[str, Any]]:
        payload: dict[str, Any] = {
            "model": settings.model,
            "messages": messages,
            "stream": True,
            "temperature": 0.7,
            "max_tokens": int(max_tokens),
            "tools": tools,
            "tool_choice": tool_choice or "auto",
            # 兼容 OpenAI 协议：请求在最后一个分块返回 token 用量
            "stream_options": {"include_usage": True},
        }
        base_lower = settings.base_url.lower()
        if "deepseek" in base_lower:
            payload["thinking"] = {"type": "disabled"}
        if "runninghub" in base_lower and "deepseek" in settings.model.lower():
            # RunningHub 托管的 DeepSeek 用 reasoning_effort 控制思考模式，关闭后首字更快
            payload["reasoning_effort"] = "none"

        def build_request() -> urllib.request.Request:
            return urllib.request.Request(
                chat_url(settings.base_url),
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                    "Authorization": f"Bearer {settings.api_key}",
                },
            )

        request = build_request()

        response = None
        last_error = "大模型接口请求失败"
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = self._opener.open(request, timeout=READ_TIMEOUT)
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                lowered = detail.lower()
                if (
                    exc.code in {400, 422}
                    and "max_tokens" in payload
                    and "max_tokens" in lowered
                ):
                    # 个别第三方实现不认识 max_tokens：去掉后立即重试一次
                    payload.pop("max_tokens", None)
                    request = build_request()
                    continue
                if (
                    exc.code in {400, 422}
                    and "stream_options" in payload
                    and ("stream_options" in lowered or "include_usage" in lowered)
                ):
                    # 个别第三方实现不认识 stream_options：去掉后立即重试一次
                    payload.pop("stream_options", None)
                    request = build_request()
                    continue
                if (
                    exc.code in {400, 422}
                    and payload.get("tool_choice") not in (None, "auto")
                    and ("tool_choice" in lowered or "tool choice" in lowered)
                ):
                    # 接口不支持强制工具调用时回退 auto，避免整轮失败
                    payload["tool_choice"] = "auto"
                    request = build_request()
                    continue
                last_error = _error_message(exc.code, detail)
                if exc.code not in RETRY_STATUS or attempt + 1 >= MAX_ATTEMPTS:
                    raise LlmError(last_error) from exc
            except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
                last_error = f"大模型接口无法连接：{getattr(exc, 'reason', exc)}"
                if attempt + 1 >= MAX_ATTEMPTS:
                    raise LlmError(last_error) from exc
            self._sleep(0.5 * (attempt + 1))
        if response is None:
            raise LlmError(last_error)

        with response:
            content_type = (response.headers.get_content_type() or "").lower()
            if content_type and "event-stream" not in content_type:
                body = response.read().decode("utf-8", errors="replace")
                result = _whole_message(body)
                if result["content"]:
                    yield {"type": "text", "text": result["content"]}
                yield {"type": "done", **result}
                return

            content: list[str] = []
            slots: dict[int, dict[str, str]] = {}
            usage: dict[str, int] | None = None
            started = time.monotonic()
            for raw in response:
                if time.monotonic() - started > MAX_STREAM_SECONDS:
                    raise LlmError("大模型响应超时，请稍后重试")
                line = raw.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("error") and not chunk.get("choices"):
                    error = chunk["error"]
                    message = error.get("message") if isinstance(error, dict) else error
                    raise LlmError(f"大模型接口报错：{message}")
                # usage-only 最终块的 choices 为空，必须在判空前捕获
                normalized = _normalize_usage(chunk.get("usage"))
                if normalized is not None:
                    usage = normalized
                choices = chunk.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                choice = choices[0] if isinstance(choices[0], dict) else {}
                delta = choice.get("delta") or {}
                text = delta.get("content")
                if isinstance(text, str) and text:
                    content.append(text)
                    yield {"type": "text", "text": text}
                tool_calls = delta.get("tool_calls")
                if isinstance(tool_calls, list):
                    for call in tool_calls:
                        if not isinstance(call, dict):
                            continue
                        try:
                            index = int(call.get("index") or 0)
                        except (TypeError, ValueError):
                            index = 0
                        slot = slots.setdefault(index, {"id": "", "name": "", "arguments": ""})
                        if call.get("id"):
                            slot["id"] = str(call["id"])
                        function = call.get("function") or {}
                        if not isinstance(function, dict):
                            continue
                        if function.get("name"):
                            slot["name"] += str(function["name"])
                        if function.get("arguments"):
                            slot["arguments"] += str(function["arguments"])
            yield {
                "type": "done",
                "content": "".join(content),
                "tool_calls": _collect_calls(slots),
                "usage": usage,
            }

    def complete_json(
        self,
        settings: LlmSettings,
        messages: list[dict],
        max_tokens: int = 220,
    ) -> dict[str, Any]:
        """非流式 JSON 输出，用于生成「下一步建议」这类可整体丢弃的附加内容。"""
        payload: dict[str, Any] = {
            "model": settings.model,
            "messages": messages,
            "stream": False,
            "temperature": 0.3,
            "max_tokens": int(max_tokens),
            "response_format": {"type": "json_object"},
        }
        base_lower = settings.base_url.lower()
        if "deepseek" in base_lower:
            payload["thinking"] = {"type": "disabled"}
        if "runninghub" in base_lower and "deepseek" in settings.model.lower():
            payload["reasoning_effort"] = "none"

        def build_request() -> urllib.request.Request:
            return urllib.request.Request(
                chat_url(settings.base_url),
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {settings.api_key}",
                },
            )

        request = build_request()
        response = None
        last_error = "大模型接口请求失败"
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = self._opener.open(request, timeout=READ_TIMEOUT)
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                lowered = detail.lower()
                if (
                    exc.code in {400, 422}
                    and "max_tokens" in payload
                    and "max_tokens" in lowered
                ):
                    payload.pop("max_tokens", None)
                    request = build_request()
                    continue
                if (
                    exc.code in {400, 422}
                    and "response_format" in payload
                    and ("response_format" in lowered or "json" in lowered)
                ):
                    # 个别实现不支持 JSON 模式：去掉后重试，由调用方做解析兜底
                    payload.pop("response_format", None)
                    request = build_request()
                    continue
                last_error = _error_message(exc.code, detail)
                if exc.code not in RETRY_STATUS or attempt + 1 >= MAX_ATTEMPTS:
                    raise LlmError(last_error) from exc
            except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
                last_error = f"大模型接口无法连接：{getattr(exc, 'reason', exc)}"
                if attempt + 1 >= MAX_ATTEMPTS:
                    raise LlmError(last_error) from exc
            self._sleep(0.5 * (attempt + 1))
        if response is None:
            raise LlmError(last_error)
        with response:
            body = response.read().decode("utf-8", errors="replace")
        result = _whole_message(body)
        return {"content": result["content"], "usage": result["usage"]}
