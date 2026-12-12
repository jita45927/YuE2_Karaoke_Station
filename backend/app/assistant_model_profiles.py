"""按模型追加的提示词 overlay。

共享 base prompt 保持模型无关；这里只放“某个模型反复做不好”的短规则，
避免为了弱模型污染所有模型的提示词。
"""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class ModelProfile:
    name: str
    addendum: str = ""


GLM_ADDENDUM = """【当前模型补充规则】
1. 有声乐歌曲必须在 lyrics 写至少 12 行正文，不能只写 [Verse]/[Chorus] 段落标记；用户没有提供歌词时由你自己补全，禁止回复“请提供歌词”。
2. style 必须是英文逗号标签，至少包含曲风、配器、人声、语言、情绪、BPM 中的 2 项；用户说了女声/男声/BPM/民谣/说唱等，必须写进 style。
3. generate_music / regenerate_song 报错时，按错误提示修正参数并立即重新调用一次；不要先向用户索要本应由你补全的歌词或风格。
4. 不得声称已提交或给出任务号；只有用户点击按钮后产生真实任务，才能说提交成功。
5. 歌词状态只能引用工具返回的 song_lyrics_status / lyrics_status_label，不得猜测“待对齐/对齐中/估算”。
6. 不得口头声称“提案已生成/按钮已出现”；只有真正调用 generate_music / regenerate_song 后才算展示提案。用户说没看到按钮时，立即重新调用工具出提案，不要只道歉或解释。"""


def detect_profile(model: str, override: str = "") -> ModelProfile:
    choice = (override or os.environ.get("YUE2_MODEL_PROFILE") or "auto").strip().lower()
    if choice == "none":
        return ModelProfile(name="none")
    if choice == "glm":
        return ModelProfile(name="glm", addendum=GLM_ADDENDUM)
    lowered = str(model or "").lower()
    if any(token in lowered for token in ("glm", "zhipu", "chatglm")):
        return ModelProfile(name="glm", addendum=GLM_ADDENDUM)
    return ModelProfile(name="none")
