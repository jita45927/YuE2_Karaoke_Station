"""创作助手工具 schema（纯数据），与工具实现分开维护。"""

_GENERATION_PROPERTIES = {
    "title": {"type": "string", "description": "简短歌名"},
    "style": {
        "type": "string",
        "description": "英文风格标签：曲风、配器、人声、语言、情绪、BPM 与制作质感",
    },
    "lyrics": {
        "type": "string",
        "description": "完整中文歌词，分行并带 [Verse]/[Chorus] 等段落标记；纯器乐留空",
    },
    "duration_seconds": {
        "type": "number",
        "minimum": 15,
        "maximum": 300,
        "description": "固定填 300（5 分钟上限）；系统会强制使用 300，唱到词尾会自然收尾",
    },
    "cot": {"type": "string", "enum": ["full", "melody", "off"]},
    "steps": {"type": "integer", "minimum": 4, "maximum": 64},
    "cfg": {"type": "number", "minimum": 1.0, "maximum": 5.0},
    "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647},
    "abc": {"type": "string", "description": "可选 ABC 乐谱；通常留空由云端规划"},
    "lm_seed": {"type": ["integer", "null"], "minimum": 0, "maximum": 2147483647},
    "lyrics_from_song": {
        "type": "string",
        "description": (
            "可选：当用户要求“用曲库里某首歌（尤其是手动改过 LRC 的版本）的歌词来生成”时，"
            "填歌名或歌曲 ID。系统会读取该歌当前最新的 LRC、去掉时间戳，强制校验 lyrics 正文与之一致；"
            "不一致会自动改用 LRC 里的最新歌词，避免用过时或未修改的歌词生成。"
        ),
    },
}

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "generate_music",
            "description": (
                "准备一次 RunningHub API 音乐生成提案并展示「开始生成」按钮；本工具不会真正登记、"
                "不会扣费，只有用户点击按钮后才会提交。只有用户明确说提交、开始生成、"
                "生成吧、直接生成、来一版、跑一版、出一版、重跑一版，或直接要一首歌/随便来一首时才调用。"
                "讨论方案、询问方法或否定生成时禁止调用。用户要求写歌词、起歌名或押韵时，"
                "即使句子里有“生成/重新生成”，也必须先输出歌词草稿并等待确认，"
                "等下一条明确提交指令再调用。"
                "曲库里已有歌曲要重做时改用 regenerate_song，不要用本工具重复同名歌名。"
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
            "description": "读取真实生成任务状态；可按任务 ID 或歌名查询。回答进度、失败原因前必须先调用，并依据 diagnosis 说明失败环节与应对策略。",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "可选任务 ID"},
                    "song": {"type": "string", "description": "歌名、歌曲 ID 或第 N 首；留空则返回最近任务"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_generation",
            "description": "取消指定或当前正在排队的 RunningHub 任务，结果以真实任务状态为准。",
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
            "description": "发送播放事件；song 可为歌名、歌曲 ID 或第 N 首，留空播放最新可播放歌曲。",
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
            "description": "读取曲库真实歌名、状态、时长与歌词状态，不得猜测。",
            "parameters": {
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
                "为曲库里已有的一首歌准备重做提案（不提交、不扣费）：默认沿用该歌曲最近一次任务的参数，换新种子，"
                "由用户点击「开始生成」按钮后才真正提交 RunningHub。"
                "系统会自动把新版本命名为“原名 (编号)”，旧歌曲保持不变，绝不覆盖原名。"
                "如果本轮已经和用户确认过修改后的歌词、风格或时长，必须把确认值通过 lyrics/style/duration_seconds 传入，"
                "不能只传 song 让系统沿用旧参数。"
                "用户说重新生成/重跑/再出一版/再来一版某首已有歌曲时调用；song 可为歌名、歌曲 ID 或第 N 首。"
                "只是讨论、修改歌词或对齐歌词时不要调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "song": {"type": "string", "description": "歌名、歌曲 ID 或第 N 首"},
                    "lyrics": {
                        "type": "string",
                        "description": "本轮确认的新歌词（含 [Verse]/[Chorus] 等段落标记）；未修改时不要传",
                    },
                    "style": {
                        "type": "string",
                        "description": "本轮确认的新英文风格（含 BPM）；未修改时不要传",
                    },
                    "duration_seconds": {
                        "type": "number",
                        "minimum": 15,
                        "maximum": 300,
                        "description": "无需传；系统固定使用 300 秒（5 分钟上限）",
                    },
                    "lyrics_from_song": {
                        "type": "string",
                        "description": (
                            "可选：要沿用另一首歌当前最新 LRC 的歌词重做时，填歌名或歌曲 ID。"
                            "系统读取该歌 LRC 去掉时间戳，强制校验 lyrics 正文一致，不一致自动改用最新 LRC 歌词。"
                        ),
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
            "description": (
                "重新计算指定歌曲的歌词时间轴（本地对齐，不提交 RunningHub 任务、不产生费用）。"
                "用户说重新计算/重新对齐某首歌的歌词、歌词对齐失败要重试、对不太准要重跑时调用。"
                "song 可为歌名、歌曲 ID 或第 N 首，不能猜测。"
            ),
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
                "读取指定歌曲的歌词文本与歌词状态。source=current（默认）返回当前显示的 LRC（.lrc，带时间戳）；"
                "source=original 返回生成时提交的原始歌词（lyrics.txt，只有正文、无时间戳）。"
                "用户要求查看、修改、修正歌词时间轴，或询问歌词为何是估算时先用 current；"
                "用户说“原歌词/原始歌词/旧歌词”时用 original。"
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
                "用新的完整 LRC 文本覆盖指定歌曲的歌词文件（本地保存，不提交 RunningHub、不产生费用）。"
                "用户明确要求修改/修正 LRC、删除【估算】标记或调整时间轴时调用；"
                "必须先 get_song_lrc 读取原文，只改用户要求的部分，不要捏造未提供的时间戳。"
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
