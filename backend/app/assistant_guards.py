"""模型无关的生成参数守门。

只做“最低可接受质量”约束，不替代 LLM 创作：
- 非纯器乐歌曲必须有正文歌词（只有段落标记视为无效）；
- 纯器乐歌曲必须只含段落标记、cot=full；
- 用户明确要求的 BPM/人声/曲风必须落到 style；
- style 至少包含两个可识别维度。

严格行数下限（如 12 行）放在模型专属 overlay 里，避免误伤正常短歌。
"""
from __future__ import annotations

import re

MIN_VOCAL_BODY_LINES = 1
SOFT_VOCAL_BODY_LINES = 8
INSTRUMENTAL_PATTERN = re.compile(r"纯器乐|纯音乐|无人声|不要人声|instrumental", re.I)

_GENRES = {
    "folk": ["folk"],
    "民谣": ["folk"],
    "rap": ["rap", "hip hop", "hip-hop", "hiphop"],
    "说唱": ["rap", "hip hop", "hip-hop", "hiphop"],
    "city pop": ["city pop", "city-pop"],
    "城市流行": ["city pop", "city-pop"],
    "rock": ["rock"],
    "摇滚": ["rock"],
    "jazz": ["jazz"],
    "爵士": ["jazz"],
    "electronic": ["electronic", "edm", "house", "techno", "synthwave"],
    "电子": ["electronic", "edm", "house", "techno", "synthwave"],
    "classical": ["classical", "orchestral"],
    "古典": ["classical", "orchestral"],
    "blues": ["blues"],
    "蓝调": ["blues"],
    "country": ["country"],
    "乡村": ["country"],
    "r&b": ["r&b", "rnb", "rhythm and blues"],
    "rnb": ["r&b", "rnb", "rhythm and blues"],
    "节奏布鲁斯": ["r&b", "rnb", "rhythm and blues"],
    "ambient": ["ambient"],
    "氛围": ["ambient"],
    "pop": ["pop"],
    "流行": ["pop"],
}

_GENRE_TOKENS = [
    "pop", "rock", "folk", "ballad", "jazz", "rap", "hip hop", "hip-hop",
    "hiphop", "electronic", "edm", "house", "techno", "synthwave", "classical",
    "orchestral", "blues", "country", "r&b", "rnb", "ambient", "city pop",
    "city-pop", "metal", "punk", "soul", "funk", "reggae", "disco", "world",
    "instrumental",
]
_INSTRUMENT_TOKENS = [
    "piano", "guitar", "drum", "bass", "string", "synth", "sax", "violin",
    "cello", "flute", "trumpet", "organ", "percussion", "keyboard", "pad",
    "brass", "harp", "ukulele", "banjo", "sitar",
]
_VOCAL_TOKENS = ["vocal", "voice", "female", "male", "choir", "singer", "女声", "男声"]
_LANGUAGE_TOKENS = [
    "mandarin", "cantonese", "chinese", "english", "japanese", "korean",
    "spanish", "french", "german", "portuguese", "italian", "中文", "英文",
    "日语", "韩语", "粤语",
]
_MOOD_TOKENS = [
    "soft", "warm", "dark", "bright", "aggressive", "dreamy", "melancholic",
    "energetic", "cinematic", "nostalgic", "tender", "lonely", "intimate",
    "rebellious", "confident", "soothing", "epic", "gentle", "sad", "happy",
]
_PRODUCTION_TOKENS = [
    "production", "mix", "reverb", "analog", "tape", "lo-fi", "lofi", "hi-fi",
    "clean", "polished", "distorted", "acoustic", "electric",
]
_BPM_PATTERN = re.compile(r"\b(\d{2,3})\s*(?:bpm|拍)\b|\b(?:bpm|速度|节拍)\s*(?:到|为|是|提到|改成|设成)?\s*(\d{2,3})\b", re.I)


def body_lyrics_lines(lyrics: str) -> int:
    return sum(
        1
        for line in str(lyrics or "").splitlines()
        if line.strip() and not line.strip().startswith("[")
    )


def is_instrumental_request(user_text: str, style: str) -> bool:
    return bool(INSTRUMENTAL_PATTERN.search(str(user_text or "")) or INSTRUMENTAL_PATTERN.search(str(style or "")))


def style_dimensions(style: str) -> set[str]:
    lowered = str(style or "").lower()
    dimensions: set[str] = set()
    if any(token in lowered for token in _GENRE_TOKENS):
        dimensions.add("genre")
    if any(token in lowered for token in _INSTRUMENT_TOKENS):
        dimensions.add("instrument")
    if any(token in lowered for token in _VOCAL_TOKENS):
        dimensions.add("vocal")
    if any(token in lowered for token in _LANGUAGE_TOKENS):
        dimensions.add("language")
    if any(token in lowered for token in _MOOD_TOKENS):
        dimensions.add("mood")
    if any(token in lowered for token in _PRODUCTION_TOKENS):
        dimensions.add("production")
    if _BPM_PATTERN.search(lowered):
        dimensions.add("bpm")
    return dimensions


def extract_user_constraints(user_text: str) -> dict:
    text = str(user_text or "")
    lowered = text.lower()
    bpms = set()
    for match in _BPM_PATTERN.finditer(text):
        value = match.group(1) or match.group(2)
        if value and 40 <= int(value) <= 200:
            bpms.add(int(value))
    gender = ""
    # 按出现顺序取最后一次未被否定的性别要求：
    # “不要女声了，改男声”应得到 male，而不是因为先看到“女声”就判成 female。
    for match in re.finditer(
        r"(?P<negation>不要|别|不用|去掉|不想要)?\s*"
        r"(?P<role>女声|女歌手|女生|女嗓|男声|男歌手|男生|男嗓)"
        r"(?![^。！？!?\n]{0,2}(?:不要|别|不用|去掉))",
        text,
    ):
        if match.group("negation"):
            continue
        gender = "female" if match.group("role").startswith("女") else "male"
    genres: list[tuple[str, list[str]]] = []
    for keyword, tokens in _GENRES.items():
        if re.search(re.escape(keyword), lowered, re.I):
            if not any(existing == tokens for _label, existing in genres):
                genres.append((keyword, tokens))
    return {"bpms": sorted(bpms), "gender": gender, "genres": genres}


def validate_generation_contract(
    *, lyrics: str, style: str, cot: str, user_text: str
) -> tuple[list[str], list[str]]:
    """返回 (硬性问题, 软性提醒)。硬性问题会被工具拒绝并触发一次自动重试。"""
    issues: list[str] = []
    warnings: list[str] = []
    style_text = str(style or "")
    lyrics_text = str(lyrics or "")
    body_lines = body_lyrics_lines(lyrics_text)
    instrumental = is_instrumental_request(user_text, style_text)

    if instrumental:
        if body_lines > 0:
            issues.append("用户要求纯器乐，lyrics 不应包含正文歌词；只保留段落标记模板")
        if not lyrics_text.strip():
            issues.append(
                "纯器乐歌曲 lyrics 为空；你必须填写段落标记模板："
                "[Intro]\n[Build-up]\n[Drop]\n[Breakdown]\n[Drop 2]\n[Outro]"
            )
        if str(cot or "").lower() != "full":
            issues.append(f"纯器乐歌曲 cot 必须为 full（当前 cot={cot}）")
    else:
        if body_lines < MIN_VOCAL_BODY_LINES:
            issues.append(
                "有声乐歌曲的 lyrics 不能为空或只有段落标记；"
                "你必须自己补全至少一段 [Verse]/[Chorus] 正文歌词后重新调用工具，"
                "禁止向用户索要歌词"
            )
        elif body_lines < SOFT_VOCAL_BODY_LINES:
            warnings.append(
                f"歌词正文仅 {body_lines} 行，可能不足以撑满时长；建议补到 {SOFT_VOCAL_BODY_LINES} 行以上"
            )

    if not re.search(r"[A-Za-z]{3,}", style_text):
        issues.append("style 必须使用英文标签，不能只写中文主题词")
    dimensions = style_dimensions(style_text)
    if len(dimensions) < 2:
        issues.append(
            "style 过于简单：至少需要 2 个维度（曲风/配器/人声/语言/情绪/BPM/制作），"
            f"当前仅识别到 {sorted(dimensions) or '无'}"
        )

    constraints = extract_user_constraints(user_text)
    for bpm in constraints["bpms"]:
        if not re.search(rf"(?<!\d){bpm}(?!\d)", style_text):
            issues.append(f"用户明确要求 BPM {bpm}，但 style 未包含该 BPM")
    if constraints["gender"]:
        tokens = ["female", "woman", "women", "girl"] if constraints["gender"] == "female" else ["male", "man", "men", "boy"]
        if not any(token in style_text.lower() for token in tokens):
            issues.append(f"用户明确要求{('女声' if constraints['gender'] == 'female' else '男声')}，但 style 未包含对应人声标签")
    for label, tokens in constraints["genres"]:
        if not any(token in style_text.lower() for token in tokens):
            issues.append(f"用户明确要求「{label}」，但 style 未包含对应曲风标签")

    return issues, warnings


# ── 本地引擎上下文预算自审 ────────────────────────────────────────────
# yue-server 的生成预算约 30 token/秒；完整 CoT 评分阶段最多再占 4096 token。
# 与 yue2_engine.MAX_SEQ_TOKENS 一起决定歌词最多能写多长。
GENERATION_TOKENS_PER_SECOND = 30
FULL_COT_SCORE_TOKENS = 4096
PROMPT_OVERHEAD_TOKENS = 256
CONTEXT_SAFETY_TOKENS = 256
_CJK_CHAR = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff]")


def _estimate_tokens(text: str) -> int:
    """保守估算 token：CJK 按 1 字 1 token，其他字符按 3 字符 1 token。"""
    cjk = len(_CJK_CHAR.findall(text))
    other = len(text) - cjk
    return cjk + (other + 2) // 3


def context_budget_issue(
    *,
    style: str,
    lyrics: str,
    cot: str,
    duration_seconds: float,
    max_seq_tokens: int,
) -> str | None:
    """检查歌词与参数组合是否会超出本地引擎上下文；会超出时返回自审提示。

    返回提示时调用方应让助手自行压缩歌词后重试，而不是把提案和生成按钮展示给用户。
    """
    duration = max(0.0, float(duration_seconds or 0))
    generation_budget = int(round(duration * GENERATION_TOKENS_PER_SECOND))
    # cot=off 不跑 CoT 评分；full/melody 保守按完整评分预算计算
    score_budget = (
        0 if str(cot or "").lower() == "off" else FULL_COT_SCORE_TOKENS
    )
    style_text = str(style or "")
    lyrics_text = str(lyrics or "")
    prompt_tokens = (
        PROMPT_OVERHEAD_TOKENS
        + _estimate_tokens(style_text)
        + _estimate_tokens(lyrics_text)
    )
    total = prompt_tokens + score_budget + generation_budget + CONTEXT_SAFETY_TOKENS
    if total <= max_seq_tokens:
        return None

    allowed_prompt = (
        max_seq_tokens - score_budget - generation_budget - CONTEXT_SAFETY_TOKENS
    )
    allowed_lyrics = max(
        0, allowed_prompt - PROMPT_OVERHEAD_TOKENS - _estimate_tokens(style_text)
    )
    lyrics_tokens = _estimate_tokens(lyrics_text)
    body_lines = [
        line
        for line in lyrics_text.splitlines()
        if line.strip() and not line.strip().startswith("[")
    ]
    if lyrics_tokens > 0 and body_lines:
        ratio = min(1.0, allowed_lyrics / lyrics_tokens)
        target_lines = max(2, int(len(body_lines) * ratio) - 1)
        target = f"正文歌词压缩到约 {target_lines} 行以内（当前 {len(body_lines)} 行）"
    else:
        target = f"正文歌词压缩到约 {allowed_lyrics} 个字符以内"
    return (
        f"歌词与参数会超出本地引擎上下文（预计 {total}/{max_seq_tokens} token）："
        f"{duration:.0f} 秒生成预算约 {generation_budget} token"
        f"，完整 CoT 评分最多 {score_budget} token。"
        f"请自行压缩歌词，{target}，保留 [Verse]/[Chorus] 等段落标记；"
        "也可以把 cot 改为 off。压缩后立即重新调用工具，"
        "并确保回复中展示的歌词与工具参数一致；"
        "不要向用户索要歌词，也不要在回复中继续展示超长版本。"
    )

