import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.alignment_service import LyricsAlignmentService
from app.alignment_setup import AlignmentSetupService
from app.assistant_service import (
    AssistantChatRequest,
    AssistantError,
    AssistantService,
    ConversationCreateRequest,
    ConversationNotFoundError,
)
from app.job_service import GenerationJobService, JobConflictError, JobNotFoundError
from app.library import SongLibrary
from app.models import CreateGenerationJobRequest, GenerationJob, LyricsState, Song
from app.runninghub_client import RunningHubClient, RunningHubError
from app.settings_store import ServiceSettings, SettingsStore, SettingsUpdate


class HealthResponse(BaseModel):
    status: str = "ok"
    service: str = "karaoke-backend"


def create_app(
    settings_store: SettingsStore | None = None,
    *,
    data_dir: Path | None = None,
    job_service: GenerationJobService | None = None,
    runninghub_client: RunningHubClient | None = None,
    alignment_service: LyricsAlignmentService | None = None,
    alignment_setup_service: AlignmentSetupService | None = None,
    assistant_service: AssistantService | None = None,
    auto_setup: bool = False,
) -> FastAPI:
    data_dir = data_dir or Path(
        os.getenv(
            "KARAOKE_DATA_DIR",
            Path(__file__).resolve().parents[2] / "data",
        )
    )
    store = settings_store or SettingsStore(data_dir / "settings.json")
    jobs = job_service or GenerationJobService(data_dir, store, runninghub_client)
    setup = alignment_setup_service or AlignmentSetupService(data_dir)
    alignment = alignment_service or LyricsAlignmentService(
        data_dir,
        readiness_gate=setup.is_ready if auto_setup else None,
    )
    jobs.set_on_audio_ready(alignment.enqueue)
    library = SongLibrary(data_dir, jobs)
    assistant = assistant_service or AssistantService(data_dir, store, jobs, library)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if auto_setup:
            setup.start()
        alignment.start()
        jobs.start()
        try:
            yield
        finally:
            jobs.close()
            alignment.close()
            setup.close()

    application = FastAPI(
        title="YuE2 Karaoke Station Local API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.state.job_service = jobs
    application.state.song_library = library
    application.state.lyrics_alignment = alignment
    application.state.alignment_setup = setup
    application.state.assistant_service = assistant
    application.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:5173",
            "http://localhost:5173",
            "null",
        ],
        allow_credentials=False,
        allow_methods=["GET", "PUT", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Range"],
        expose_headers=["Accept-Ranges", "Content-Range", "Content-Length", "X-Conversation-Id"],
    )

    @application.get("/api/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse()

    @application.get("/api/alignment/setup")
    def get_alignment_setup() -> dict:
        return setup.snapshot()

    @application.post("/api/alignment/setup/retry")
    def retry_alignment_setup() -> dict:
        return setup.retry()

    @application.get("/api/settings", response_model=ServiceSettings)
    def get_settings() -> ServiceSettings:
        return store.get_public()

    @application.put("/api/settings", response_model=ServiceSettings)
    def put_settings(patch: SettingsUpdate) -> ServiceSettings:
        return store.update(patch)

    @application.post("/api/generation/jobs", response_model=GenerationJob)
    def create_generation_job(body: CreateGenerationJobRequest) -> GenerationJob:
        return jobs.create(body)

    @application.get("/api/generation/jobs", response_model=list[GenerationJob])
    def list_generation_jobs() -> list[GenerationJob]:
        return jobs.list()

    @application.get("/api/generation/jobs/{job_id}", response_model=GenerationJob)
    def get_generation_job(job_id: str) -> GenerationJob:
        try:
            return jobs.get(job_id)
        except JobNotFoundError as exc:
            raise HTTPException(status_code=404, detail="生成任务不存在") from exc

    @application.post("/api/generation/jobs/{job_id}/cancel", response_model=GenerationJob)
    def cancel_generation_job(job_id: str) -> GenerationJob:
        try:
            return jobs.cancel(job_id)
        except JobNotFoundError as exc:
            raise HTTPException(status_code=404, detail="生成任务不存在") from exc
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RunningHubError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @application.get("/api/songs", response_model=list[Song])
    def list_songs() -> list[Song]:
        return library.list()

    @application.get("/api/songs/{song_id}", response_model=Song)
    def get_song(song_id: str) -> Song:
        return library.get(song_id)

    @application.get("/api/songs/{song_id}/audio")
    def get_song_audio(song_id: str, range: str | None = Header(default=None)):
        return library.audio(song_id, range)

    @application.get("/api/songs/{song_id}/lyrics/state", response_model=LyricsState)
    def get_song_lyrics_state(song_id: str) -> LyricsState:
        return library.lyrics_state(song_id)

    @application.get("/api/songs/{song_id}/lyrics")
    def get_song_lyrics(song_id: str):
        return library.lyrics(song_id)

    @application.post("/api/songs/{song_id}/lyrics/retry")
    def retry_song_lyrics(song_id: str) -> dict:
        try:
            queued = alignment.retry(song_id)
        except (OSError, ValueError, JobNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="歌曲不存在或歌词文件不可用") from exc
        return {"ok": True, "queued": queued}

    @application.get("/api/assistant/conversations")
    def list_assistant_conversations() -> dict:
        return {"conversations": assistant.conversations.list()}

    @application.post("/api/assistant/conversations")
    def create_assistant_conversation(body: ConversationCreateRequest | None = None) -> dict:
        return assistant.conversations.create(body.title if body else "")

    @application.get("/api/assistant/conversations/{conversation_id}")
    def get_assistant_conversation(conversation_id: str) -> dict:
        conversation = assistant.conversations.get(conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        return conversation

    @application.post("/api/assistant/chat")
    def assistant_chat(body: AssistantChatRequest) -> StreamingResponse:
        try:
            prepared = assistant.prepare(body)
        except ConversationNotFoundError as exc:
            raise HTTPException(status_code=404, detail="会话不存在") from exc
        except AssistantError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        def events():
            for event in assistant.stream(prepared):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Conversation-Id": prepared.conversation_id,
            },
        )

    return application


app = create_app(auto_setup=True)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(os.getenv("KARAOKE_BACKEND_PORT", "8765")),
    )
