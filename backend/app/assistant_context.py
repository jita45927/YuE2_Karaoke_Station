"""助手上下文组装：意图路由、分项 token 估算与预算压缩。

本模块只负责“这一轮该带哪些上下文、带多少”，不负责工具执行与模型调用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

# 单次请求的上下文软预算。超过后优先压缩历史，再降级帮助与知识。
MAX_CONTEXT_TOKENS = 13000

SectionName = Literal["system", "tools", "help", "knowledge", "jobs", "memory", "history"]


@dataclass
class ContextSection:
    name: SectionName
    text: str
    tokens: int
    required: bool = False


@dataclass
class ContextPlan:
    messages: list[dict]
    sections: list[ContextSection] = field(default_factory=list)
    total_tokens: int = 0
    truncated: list[str] = field(default_factory=list)

    def usage(self) -> dict:
        """返回可直接写入 usage 流水的分项 token。"""
        values = {section.name: section.tokens for section in self.sections}
        return {
            "system_tokens": values.get("system", 0),
            "tool_tokens": values.get("tools", 0),
            "knowledge_tokens": values.get("knowledge", 0),
            "jobs_tokens": values.get("jobs", 0),
            "history_tokens": values.get("history", 0),
            "memory_tokens": values.get("memory", 0),
            "total_tokens": self.total_tokens,
            "truncated": list(self.truncated),
        }


_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff]")

# 明确指向“软件怎么用/怎么排查”的词
_STRONG_HELP = re.compile(
    r"(怎么|如何|在哪|哪里|设置|配置|报错|日志|支持|限制|收费|价格|安装|下载|登录|"
    r"api|模型|对齐|更新|界面|按钮|功能|选项|路径|教程|文档)",
    re.IGNORECASE,
)
# 单独出现时可能只是描述任务状态，需要结合动作判断
_WEAK_HELP = re.compile(r"(失败|无法|不能|为什么|异常|出错)")
_ACTION = re.compile(
    r"(生成|重做|再出|来一版|播放|停止|下一首|继续|取消|重新对齐|改歌词|修改歌词|查询|看看)"
)


def estimate_tokens(text: str) -> int:
    """保守估算 token：CJK 按 1 字 1 token，其他字符按 4 字符 1 token。"""
    value = str(text or "")
    cjk = len(_CJK.findall(value))
    other = len(value) - cjk
    return cjk + (other + 3) // 4


def detect_help_intent(user_text: str) -> bool:
    """判断用户是否在问软件使用、设置或报错排查。"""
    text = str(user_text or "").strip()
    if not text:
        return False
    if _STRONG_HELP.search(text):
        return True
    if _WEAK_HELP.search(text) and not _ACTION.search(text):
        return True
    return False


HELP_SUMMARY = """【能力摘要】
你是 YuE2 点歌台的音乐创作助手：可以设计歌名、英文风格、歌词与参数，调用工具查询任务、播放歌曲、读取或修改歌词、重跑对齐；生成提案需要用户点击「开始生成」后才会提交。你不能代替用户提交付费任务，也不要编造任务号、进度或界面按钮。"""

MEMORY_KEYS = ("language", "genre", "vocal_gender", "energy", "duration", "avoid")
_MEMORY_LABELS = {
    "language": "语言",
    "genre": "曲风",
    "vocal_gender": "人声",
    "energy": "能量/BPM",
    "duration": "常用时长",
    "avoid": "避免",
}
_MEMORY_PERSIST = re.compile(r"(以后|每次|固定|都|长期|一直)")
_AVOID = re.compile(r"(?:不要|别|避免|不想)([^，。；\n]{1,16})")
_DURATION = re.compile(r"(?:固定|以后|每次)[^0-9]{0,8}(\d{2,3})\s*秒")


def extract_preferences(text: str) -> dict[str, str]:
    """只从明确表达中提取会话偏好，避免把一次性描述当成长期记忆。"""
    value = str(text or "").strip()
    updates: dict[str, str] = {}
    persistent = bool(_MEMORY_PERSIST.search(value))
    if persistent:
        for language in ("中文", "英文", "日语", "粤语"):
            if language in value and language not in updates.values():
                updates["language"] = language
        for gender in ("女声", "男声"):
            if gender in value:
                updates["vocal_gender"] = gender
        for energy in ("快歌", "慢歌", "高能量", "低能量"):
            if energy in value:
                updates["energy"] = energy
        duration = _DURATION.search(value)
        if duration:
            updates["duration"] = f"{duration.group(1)} 秒"
    # “这次要男声”也允许覆盖既有偏好
    if "这次" in value:
        for gender in ("女声", "男声"):
            if gender in value:
                updates["vocal_gender"] = gender
    avoid = _AVOID.search(value)
    if avoid:
        updates["avoid"] = avoid.group(1).strip()
    return updates


def format_memory(facts: list[dict]) -> str:
    """把偏好事实压成不超过 300 token 的提示块。"""
    lines = []
    for fact in facts:
        if not isinstance(fact, dict):
            continue
        key = str(fact.get("key") or "")
        value = str(fact.get("value") or "").strip()
        if key in MEMORY_KEYS and value:
            lines.append(f"{_MEMORY_LABELS.get(key, key)}={value}")
    if not lines:
        return ""
    return "【会话偏好】用户长期偏好（本轮明确要求可覆盖）：" + "；".join(lines)


def _history_tokens(history: list[dict]) -> int:
    return sum(estimate_tokens(str(item.get("content") or "")) for item in history)


def _last_user_index(history: list[dict]) -> int:
    for index in range(len(history) - 1, -1, -1):
        if history[index].get("role") == "user":
            return index
    return -1


def _removable_candidates(history: list[dict]) -> list[int]:
    """优先删除最早的非系统历史，最后才删较早的系统摘要/事实。"""
    last_user = _last_user_index(history)
    plain: list[int] = []
    system: list[int] = []
    for index, item in enumerate(history):
        if index == last_user:
            continue
        if item.get("role") == "system":
            system.append(index)
        else:
            plain.append(index)
    return plain + system


def _build_messages(
    *,
    system_prompt: str,
    extra_system: list[str],
    help_text: str,
    knowledge: str,
    jobs_context: str,
    memory: str,
    history: list[dict],
) -> list[dict]:
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend({"role": "system", "content": text} for text in extra_system if text)
    if help_text:
        messages.append({"role": "system", "content": help_text})
    if knowledge:
        messages.append({"role": "system", "content": knowledge})
    if jobs_context:
        messages.append({"role": "system", "content": jobs_context})
    if memory:
        messages.append({"role": "system", "content": memory})
    messages.extend(history)
    return messages


def build_context(
    *,
    system_prompt: str,
    extra_system: list[str],
    help_text: str,
    knowledge: str,
    jobs_context: str,
    history: list[dict],
    memory: str = "",
    tool_tokens: int = 0,
    max_tokens: int = MAX_CONTEXT_TOKENS,
    help_full: bool = False,
) -> ContextPlan:
    """按预算组装上下文；超限时先压缩历史，再降级帮助与知识。"""
    current_history = list(history)
    current_help = str(help_text or "")
    current_knowledge = str(knowledge or "")
    truncated: list[str] = []

    def totals() -> tuple[int, int]:
        history_tokens = _history_tokens(current_history)
        fixed = (
            estimate_tokens(system_prompt)
            + sum(estimate_tokens(text) for text in extra_system)
            + estimate_tokens(current_help)
            + estimate_tokens(current_knowledge)
            + estimate_tokens(jobs_context)
            + estimate_tokens(memory)
            + int(tool_tokens)
        )
        return fixed, history_tokens

    fixed, history_tokens = totals()
    while fixed + history_tokens > max_tokens:
        candidates = _removable_candidates(current_history)
        if not candidates:
            break
        del current_history[candidates[0]]
        if "history" not in truncated:
            truncated.append("history")
        fixed, history_tokens = totals()

    if fixed + history_tokens > max_tokens and help_full and current_help != HELP_SUMMARY:
        current_help = HELP_SUMMARY
        if "help" not in truncated:
            truncated.append("help")
        fixed, history_tokens = totals()

    if fixed + history_tokens > max_tokens and current_knowledge:
        current_knowledge = ""
        if "knowledge" not in truncated:
            truncated.append("knowledge")
        fixed, history_tokens = totals()

    sections = [
        ContextSection(
            "system",
            system_prompt,
            estimate_tokens(system_prompt)
            + sum(estimate_tokens(text) for text in extra_system),
            True,
        ),
        ContextSection("tools", "", int(tool_tokens), True),
        ContextSection("help", current_help, estimate_tokens(current_help), bool(current_help)),
        ContextSection(
            "knowledge", current_knowledge, estimate_tokens(current_knowledge), False
        ),
        ContextSection("jobs", jobs_context, estimate_tokens(jobs_context), False),
        ContextSection("memory", memory, estimate_tokens(memory), False),
        ContextSection("history", "", history_tokens, False),
    ]
    total = sum(section.tokens for section in sections)
    return ContextPlan(
        messages=_build_messages(
            system_prompt=system_prompt,
            extra_system=extra_system,
            help_text=current_help,
            knowledge=current_knowledge,
            jobs_context=jobs_context,
            memory=memory,
            history=current_history,
        ),
        sections=sections,
        total_tokens=total,
        truncated=truncated,
    )
