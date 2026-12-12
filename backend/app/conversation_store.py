from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from app.assistant_context import MEMORY_KEYS

_ID = re.compile(r"^[a-z0-9-]{1,64}$")
MAX_MESSAGES = 200
MAX_CONTENT = 20000
MAX_MEMORY_FACTS = 12


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ConversationStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.index_path = directory / "index.json"
        self._lock = threading.RLock()

    def _path(self, conversation_id: str) -> Path | None:
        if not _ID.fullmatch(conversation_id):
            return None
        return self.directory / f"{conversation_id}.json"

    @staticmethod
    def _write(path: Path, payload: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.stem}-",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(payload, temporary, ensure_ascii=False, indent=2)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    @staticmethod
    def _read(path: Path) -> dict | list | None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return None

    @staticmethod
    def _entry(conversation: dict) -> dict:
        return {
            "id": conversation["id"],
            "title": conversation["title"],
            "created_at": conversation["created_at"],
            "updated_at": conversation["updated_at"],
            "count": len(conversation.get("messages") or []),
        }

    def _update_index_locked(self, conversation: dict) -> None:
        raw = self._read(self.index_path)
        entries = raw if isinstance(raw, list) else []
        entries = [
            item for item in entries
            if isinstance(item, dict) and item.get("id") != conversation["id"]
        ]
        entries.append(self._entry(conversation))
        entries.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
        self._write(self.index_path, entries)

    def create(self, title: str = "") -> dict:
        now = utc_now()
        conversation = {
            "id": f"{int(datetime.now(timezone.utc).timestamp() * 1000)}-{secrets.token_hex(3)}",
            "title": " ".join(title.split())[:40] or "新对话",
            "created_at": now,
            "updated_at": now,
            "messages": [],
        }
        with self._lock:
            path = self._path(conversation["id"])
            assert path is not None
            self._write(path, conversation)
            self._update_index_locked(conversation)
        return conversation

    def get(self, conversation_id: str) -> dict | None:
        path = self._path(conversation_id)
        if path is None:
            return None
        with self._lock:
            payload = self._read(path)
        if not isinstance(payload, dict) or payload.get("id") != conversation_id:
            return None
        return payload

    def list(self) -> list[dict]:
        with self._lock:
            raw = self._read(self.index_path)
            entries = raw if isinstance(raw, list) else []
            alive = []
            for item in entries:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                    continue
                path = self._path(item["id"])
                if path is not None and path.is_file():
                    alive.append(item)
            if not alive and self.directory.is_dir():
                for path in self.directory.glob("*.json"):
                    if path.name == self.index_path.name:
                        continue
                    payload = self._read(path)
                    if isinstance(payload, dict) and payload.get("id") == path.stem:
                        alive.append(self._entry(payload))
                alive.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
            return alive

    def append_turn(
        self,
        conversation_id: str,
        *,
        request_id: str,
        user_text: str,
    ) -> tuple[dict, bool]:
        with self._lock:
            conversation = self.get(conversation_id)
            if conversation is None:
                raise LookupError(conversation_id)
            messages = conversation.get("messages")
            if not isinstance(messages, list):
                messages = []
                conversation["messages"] = messages
            duplicate = any(
                isinstance(message, dict)
                and message.get("role") == "user"
                and message.get("request_id") == request_id
                for message in messages
            )
            if not duplicate:
                now = utc_now()
                messages.append(
                    {
                        "id": f"user-{secrets.token_hex(8)}",
                        "role": "user",
                        "content": user_text[:MAX_CONTENT],
                        "request_id": request_id,
                        "created_at": now,
                    }
                )
                if len(messages) == 1 and conversation.get("title") == "新对话":
                    conversation["title"] = " ".join(user_text.split())[:40] or "新对话"
                conversation["updated_at"] = now
                conversation["messages"] = messages[-MAX_MESSAGES:]
                path = self._path(conversation_id)
                assert path is not None
                self._write(path, conversation)
                self._update_index_locked(conversation)
            return conversation, not duplicate

    def append_assistant(
        self,
        conversation_id: str,
        content: str,
        message_id: str,
        *,
        tools: list[dict] | None = None,
    ) -> dict | None:
        if not content.strip() and not tools:
            return self.get(conversation_id)
        with self._lock:
            conversation = self.get(conversation_id)
            if conversation is None:
                return None
            messages = conversation.get("messages")
            if not isinstance(messages, list):
                messages = []
            if any(isinstance(item, dict) and item.get("id") == message_id for item in messages):
                return conversation
            now = utc_now()
            message: dict = {
                "id": message_id,
                "role": "assistant",
                "content": content[:MAX_CONTENT],
                "created_at": now,
            }
            if tools:
                message["tools"] = tools[:20]
            messages.append(message)
            conversation["messages"] = messages[-MAX_MESSAGES:]
            conversation["updated_at"] = now
            path = self._path(conversation_id)
            assert path is not None
            self._write(path, conversation)
            self._update_index_locked(conversation)
            return conversation

    def mark_tool_submitted(        self,
        conversation_id: str,
        tool_call_id: str,
        *,
        job_id: str,
        job_status: str,
        detail: str,
    ) -> None:
        """用户点击「开始生成」后回写工具记录：清掉提案、登记任务，避免刷新后重复提交。"""
        with self._lock:
            conversation = self.get(conversation_id)
            if conversation is None:
                return
            messages = conversation.get("messages")
            if not isinstance(messages, list):
                return
            changed = False
            for message in messages:
                if not isinstance(message, dict):
                    continue
                tools = message.get("tools")
                if not isinstance(tools, list):
                    continue
                for tool in tools:
                    if isinstance(tool, dict) and tool.get("tool_call_id") == tool_call_id:
                        tool["job_id"] = job_id
                        tool["state"] = job_status
                        tool["detail"] = detail
                        tool.pop("proposal", None)
                        changed = True
            if not changed:
                return
            conversation["updated_at"] = utc_now()
            path = self._path(conversation_id)
            assert path is not None
            self._write(path, conversation)
            self._update_index_locked(conversation)

    def get_memory(self, conversation_id: str) -> dict:
        """读取会话偏好；无记忆时返回空事实列表。"""
        conversation = self.get(conversation_id)
        if conversation is None:
            raise LookupError(conversation_id)
        raw = conversation.get("memory")
        facts = raw.get("facts") if isinstance(raw, dict) else []
        clean = [
            fact
            for fact in facts or []
            if isinstance(fact, dict)
            and fact.get("key") in MEMORY_KEYS
            and str(fact.get("value") or "").strip()
        ]
        return {
            "facts": clean[:MAX_MEMORY_FACTS],
            "updated_at": raw.get("updated_at") if isinstance(raw, dict) else None,
        }

    def merge_memory(self, conversation_id: str, updates: dict[str, str]) -> dict:
        """按 key 合并偏好；同 key 覆盖，最多保留 12 条。"""
        if not updates:
            return self.get_memory(conversation_id)
        with self._lock:
            conversation = self.get(conversation_id)
            if conversation is None:
                raise LookupError(conversation_id)
            current = self.get_memory(conversation_id)["facts"]
            by_key = {fact["key"]: fact for fact in current}
            now = utc_now()
            for key, value in updates.items():
                text = str(value or "").strip()
                if key not in MEMORY_KEYS or not text:
                    continue
                by_key[key] = {"key": key, "value": text[:80], "updated_at": now}
            facts = list(by_key.values())[-MAX_MEMORY_FACTS:]
            conversation["memory"] = {"updated_at": now, "facts": facts}
            conversation["updated_at"] = now
            path = self._path(conversation_id)
            assert path is not None
            self._write(path, conversation)
            self._update_index_locked(conversation)
            return {"facts": facts, "updated_at": now}

    def clear_memory(self, conversation_id: str) -> bool:
        """清除会话偏好，不删除对话本身。"""
        with self._lock:
            conversation = self.get(conversation_id)
            if conversation is None:
                return False
            if "memory" not in conversation:
                return True
            conversation.pop("memory", None)
            conversation["updated_at"] = utc_now()
            path = self._path(conversation_id)
            assert path is not None
            self._write(path, conversation)
            self._update_index_locked(conversation)
            return True

    def delete(self, conversation_id: str) -> bool:
        """删除单个会话。返回是否成功删除。"""
        if not _ID.fullmatch(conversation_id):
            return False
        with self._lock:
            path = self._path(conversation_id)
            if path is None or not path.is_file():
                return False
            path.unlink(missing_ok=True)
            # 同步更新 index
            raw = self._read(self.index_path)
            entries = raw if isinstance(raw, list) else []
            entries = [
                item for item in entries
                if isinstance(item, dict) and item.get("id") != conversation_id
            ]
            self._write(self.index_path, entries)
            return True

    def delete_all(self) -> int:
        """删除所有会话，返回删除数量。"""
        deleted = 0
        with self._lock:
            for path in list(self.directory.glob("*.json")):
                if path.name == self.index_path.name:
                    continue
                path.unlink(missing_ok=True)
                deleted += 1
            # 清空 index
            self._write(self.index_path, [])
        return deleted
