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
