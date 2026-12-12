from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class GenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    style: str = Field(default="", max_length=4000)
    lyrics: str = Field(default="", max_length=20000)
    duration_seconds: float = Field(ge=15, le=300)
    cot: Literal["full", "melody", "off"] = "full"
    steps: int = Field(ge=4, le=64)
    cfg: float = Field(ge=1.0, le=5.0)
    seed: int = Field(ge=0, le=2147483647)
    abc: str = Field(default="", max_length=20000)
    lm_seed: int | None = Field(default=None, ge=0, le=2147483647)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("title must not be empty")
        return value


class CreateGenerationJobRequest(GenerationRequest):
    request_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


class GenerationJob(BaseModel):
    id: str
    song_id: str
    provider: Literal["runninghub", "local"] = "runninghub"
    provider_task_id: str | None = None
    status: Literal[
        "queued",
        "submitting",
        "running",
        "succeeded",
        "failed",
        "download_failed",
        "cancelled",
        "unknown",
    ]
    request_id: str | None = None
    request: GenerationRequest
    # 批量提交的批次标识：同一批次共享 batch_id，按 batch_index 串行执行
    batch_id: str | None = None
    batch_index: int | None = None
    batch_size: int | None = None
    # 云端已生成但下载失败时保留结果地址，重试下载无需重新生成
    audio_url: str | None = None
    progress: float | None = None
    status_message: str | None = None
    error: str | None = None
    query_failures: int = 0
    created_at: str
    updated_at: str


class Song(BaseModel):
    id: str
    title: str
    status: Literal["generating", "ready", "failed", "unknown"]
    lyrics_status: Literal[
        "missing", "pending", "processing", "ready", "estimated", "instrumental", "failed"
    ]
    duration_seconds: float | None = None
    audio_url: str | None = None
    lyrics_url: str | None = None
    created_at: str
    updated_at: str
    error: str | None = None
    lyrics_error: str | None = None
    # 生成中任务的实时进度与阶段，供歌曲列表显示
    progress: float | None = None
    status_message: str | None = None
    # 云端已生成但音频下载失败：前端据此提供「重试下载」，不重新生成
    can_retry_download: bool = False


class LyricsLine(BaseModel):
    start_seconds: float
    text: str
    estimated: bool = False
    confidence: float | None = None


class LyricTimingUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    line_index: int = Field(ge=0)
    start_seconds: float = Field(ge=0)


class LyricTextUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    line_index: int = Field(ge=0)
    text: str = Field(max_length=1000)

    @field_validator("text")
    @classmethod
    def clean_text(cls, value: str) -> str:
        value = value.strip()
        if "\n" in value or "\r" in value:
            raise ValueError("歌词行不能包含换行")
        return value


class LyricLineInsert(BaseModel):
    model_config = {"extra": "forbid"}

    after_index: int = Field(ge=-1)
    text: str = Field(min_length=1, max_length=1000)

    @field_validator("text")
    @classmethod
    def clean_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("歌词内容不能为空")
        if "\n" in value or "\r" in value:
            raise ValueError("歌词行不能包含换行")
        return value


class LyricsState(BaseModel):
    song_id: str
    status: Literal[
        "missing", "pending", "processing", "ready", "estimated", "instrumental", "failed"
    ]
    lines: list[LyricsLine] = Field(default_factory=list)
    low_confidence_line_indexes: list[int] = Field(default_factory=list)
    stats: dict[str, Any] | None = None
    backend: dict[str, Any] | None = None
    error: str | None = None
    updated_at: str | None = None


UsagePeriod = Literal["3d", "week", "month", "3month", "all"]


class CloudUsageStats(BaseModel):
    tasks: int = 0
    tasks_with_usage: int = 0
    consume_coins: float = 0.0
    consume_money: float = 0.0
    third_party_money: float = 0.0
    task_cost_seconds: float = 0.0


class LlmUsageStats(BaseModel):
    calls: int = 0
    calls_with_usage: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class UsageStatsResponse(BaseModel):
    period: UsagePeriod
    start: str | None = None
    end: str
    timezone: str = "Asia/Shanghai"
    cloud: CloudUsageStats
    llm: LlmUsageStats
