"""创作助手工具 schema（纯数据），与工具实现分开维护。"""

_GENERATION_PROPERTIES = {
    "title": {"type": "string", "description": "简短歌名"},
    "style": {
        "type": "string",
        "description": "英文风格：曲风、配器、人声、语言、BPM",
    },
    "lyrics": {
        "type": "string",
        "description": "完整歌词，带 [Verse]/[Chorus] 等段落标记；纯器乐只写段落标记",
    },
    "duration_seconds": {
        "type": "number",
        "minimum": 15,
        "maximum": 300,
        "description": "固定填 300（5 分钟上限）",
    },
    "cot": {"type": "string", "enum": ["full", "melody", "off"]},
    "steps": {"type": "integer", "minimum": 4, "maximum": 64},
    "cfg": {"type": "number", "minimum": 1.0, "maximum": 5.0},
    "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647},
    "abc": {"type": "string", "description": "可选 ABC 乐谱，通常留空"},
    "lm_seed": {"type": ["integer", "null"], "minimum": 0, "maximum": 2147483647},
    "lyrics_from_song": {
        "type": "string",
        "description": "可选：沿用曲库某首歌最新 LRC 的歌词，填歌名或歌曲 ID",
    },
}

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "generate_music",
            "description": (
                "准备生成提案并展示「开始生成」按钮；不提交、不扣费。"
                "用户有明确生成意图且参数齐备时调用；已有歌曲重做用 regenerate_song。"
            ),
            "parameters": {
                "type": "object",
                "properties": _GENERATION_PROPERTIES,
                "required": ["title", "style"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_status",
            "description": "查询真实任务状态；回答进度或失败原因前先调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "可选任务 ID"},
                    "song": {"type": "string", "description": "歌名、歌曲 ID 或第 N 首；留空返回最近任务"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_generation",
            "description": "取消指定或当前排队的生成任务，结果以真实状态为准。",
            "parameters": {
                "type": "object",
                "properties": {"job_id": {"type": "string", "description": "可选任务 ID"}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_song",
            "description": "发送播放事件；song 可为歌名、歌曲 ID 或第 N 首，留空播放最新歌曲。",
            "parameters": {
                "type": "object",
                "properties": {"song": {"type": "string"}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "stop_playback",
            "description": "发送停止播放事件。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_song_info",
            "description": "读取曲库真实歌名、状态、时长与歌词状态，不得猜测。",            "parameters": {
                "type": "object",
                "properties": {"song": {"type": "string", "description": "留空则返回曲库摘要"}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "regenerate_song",
            "description": (
                "为已有歌曲准备重做提案；不提交、不扣费。默认沿用最近参数并换种子，"
                "新版本命名为“原名 (编号)”，不覆盖旧歌。用户要求重做/再出一版时调用；"
                "本轮已确认的新歌词或风格必须通过参数传入。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "song": {"type": "string", "description": "歌名、歌曲 ID 或第 N 首"},
                    "lyrics": {
                        "type": "string",
                        "description": "本轮确认的新歌词；未修改时不要传",
                    },
                    "style": {
                        "type": "string",
                        "description": "本轮确认的新英文风格；未修改时不要传",
                    },
                    "duration_seconds": {
                        "type": "number",
                        "minimum": 15,
                        "maximum": 300,
                        "description": "无需传；系统固定使用 300 秒（5 分钟上限）",
                    },
                    "lyrics_from_song": {
                        "type": "string",
                        "description": "可选：沿用另一首歌最新 LRC 的歌词重做，填歌名或 ID",
                    },
                },
                "required": ["song"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "retry_lyrics_alignment",
            "description": "重跑指定歌曲的本地歌词对齐；不提交生成任务、不产生费用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "song": {"type": "string", "description": "歌名、歌曲 ID 或第 N 首"},
                },
                "required": ["song"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_song_lrc",
            "description": (
                "读取歌曲歌词：current=当前 LRC（带时间戳，默认），original=生成时原始歌词。"
                "修改时间轴前先用 current。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "song": {"type": "string", "description": "歌名、歌曲 ID 或第 N 首"},
                    "source": {
                        "type": "string",
                        "enum": ["current", "original"],
                        "description": "current=当前显示的 LRC（默认）；original=生成时提交的原始歌词",
                    },
                },
                "required": ["song"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_song_lrc",
            "description": (
                "用完整 LRC 覆盖歌曲歌词；本地保存，不生成、不扣费。"
                "先 get_song_lrc 读原文，只改用户要求的部分，不捏造时间戳。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "song": {"type": "string", "description": "歌名、歌曲 ID 或第 N 首"},
                    "lrc": {
                        "type": "string",
                        "description": "完整 LRC 文本，每行格式为 [mm:ss.xx]歌词，时间戳必须不递减",
                    },
                },
                "required": ["song", "lrc"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_NAMES = {item["function"]["name"] for item in TOOL_SCHEMAS}
