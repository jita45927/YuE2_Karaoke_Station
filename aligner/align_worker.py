"""Python 3.11 歌词对齐 worker：demucs + faster-whisper + 字符级 DP。

仅处理已经生成的本地音频，不包含任何音乐生成逻辑。后端通过子进程调用本文件，
避免后端解释器与 torch 系依赖相互影响。默认使用 CPU/int8。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional, Sequence

_HAN_RANGES = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF))
DEMUCS_MODEL_NAME = "htdemucs"
DEMUCS_HF_REPO = "adefossez/HTDemucs"
DEMUCS_HF_FILES = ("htdemucs.yaml", "955717e8.safetensors")
DEMUCS_CHECKPOINT_NAME = "955717e8-8726e21a.th"
DEMUCS_CHECKPOINT_URL = (
    "https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/955717e8-8726e21a.th"
)
DEMUCS_CHECKPOINT_SHA_PREFIX = "8726e21a"
DEMUCS_CHECKPOINT_MIN_BYTES = 50 * 1024 * 1024
ALLOWED_HF_ENDPOINTS = (
    "https://www.modelscope.cn",
    "https://hf-mirror.com",
    "https://huggingface.co",
)
DEFAULT_HF_ENDPOINT = "https://hf-mirror.com"
DOWNLOAD_CHUNK = 1024 * 256
DOWNLOAD_TIMEOUT = 30


def log(message: str) -> None:
    print(f"[aligner] {message}", flush=True)


def _is_han(char: str) -> bool:
    code = ord(char)
    return any(low <= code <= high for low, high in _HAN_RANGES)


def units(text: str) -> list[str]:
    """中文按字、英文数字按词切分，标点和空白不参与对齐。"""
    result: list[str] = []
    buffer: list[str] = []
    for char in text or "":
        if _is_han(char):
            if buffer:
                result.append("".join(buffer))
                buffer = []
            result.append(char)
        elif char.isalnum() or char in "'’":
            buffer.append(char)
        else:
            if buffer:
                result.append("".join(buffer))
                buffer = []
    if buffer:
        result.append("".join(buffer))
    return result


def parse_lyrics(lyrics_text: str) -> list[tuple[int, str, str]]:
    """返回 (逻辑行号, 对齐单元, 原文)，跳过 [Verse] 等段落标签。"""
    flat: list[tuple[int, str, str]] = []
    line_index = 0
    for raw in (lyrics_text or "").splitlines():
        text = raw.strip()
        if not text:
            continue
        if text.startswith("[") and text.endswith("]"):
            continue
        for unit in units(text):
            flat.append((line_index, unit, text))
        line_index += 1
    return flat


def _prompt_from_lyrics(lyrics_text: str) -> str:
    parts: list[str] = []
    total = 0
    for raw in (lyrics_text or "").splitlines():
        text = raw.strip()
        if not text or (text.startswith("[") and text.endswith("]")):
            continue
        parts.append(text)
        total += len(text)
        if total >= 200:
            break
    return "，".join(parts)[:220]


def _marker_path(vocals_out: Path) -> Path:
    return Path(str(vocals_out) + ".demucs.json")


def _can_reuse(vocals_out: Path, audio: Path, model_name: str) -> bool:
    marker = _marker_path(vocals_out)
    if not vocals_out.is_file() or not marker.is_file():
        return False
    try:
        info = json.loads(marker.read_text(encoding="utf-8"))
        stat = audio.stat()
        return (
            info.get("source") == str(audio)
            and info.get("model") == model_name
            and int(info.get("source_size", -1)) == stat.st_size
            and abs(float(info.get("source_mtime", 0.0)) - stat.st_mtime) < 1.0
        )
    except (OSError, ValueError, TypeError):
        return False


def _torch_checkpoint_dir() -> Path:
    home = os.getenv("TORCH_HOME") or str(Path.home() / ".cache" / "torch")
    return Path(home).expanduser() / "hub" / "checkpoints"


def _hf_snapshot_ready() -> bool:
    try:
        from huggingface_hub import try_to_load_from_cache
    except Exception:
        return False
    try:
        for name in DEMUCS_HF_FILES:
            cached = try_to_load_from_cache(DEMUCS_HF_REPO, name)
            if not isinstance(cached, str) or not Path(cached).is_file():
                return False
            size = Path(cached).stat().st_size
            # 权重文件必须足够大；yaml 配置文件本身只有几十字节
            if size <= 0 or (name.endswith((".safetensors", ".bin", ".th")) and size < 1024 * 1024):
                return False
        return True
    except Exception:
        return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_model_sha256(path: Path, expected_prefix: str = "") -> tuple[bool, str]:
    """完整 SHA256 校验；旁路 .sha256 缺失时写入首次信任值，后续不匹配即拒绝。"""
    try:
        digest = _sha256_file(path)
    except OSError as exc:
        return False, f"无法读取模型文件 {path.name}：{exc}"
    if expected_prefix and not digest.startswith(expected_prefix.lower()):
        return False, f"模型文件 {path.name} 的 SHA256 前缀不匹配，可能下载到了错误文件"
    sidecar = path.with_name(path.name + ".sha256")
    try:
        if sidecar.is_file():
            content = sidecar.read_text(encoding="utf-8", errors="replace").split()
            expected = content[0].lower() if content else ""
            if expected and expected != digest:
                return False, (
                    f"模型文件 {path.name} 的 SHA256 校验失败，文件可能已损坏，请删除后重试"
                )
            if expected == digest:
                return True, ""
        sidecar.write_text(digest + "\n", encoding="utf-8")
    except OSError:
        # 旁路文件写失败不应阻止首次信任加载
        pass
    return True, ""


def resolve_hf_endpoint(value: str | None = None) -> str:
    """只接受白名单内的 HuggingFace 端点，其余回退到项目默认镜像。"""
    candidate = (value if value is not None else os.getenv("KARAOKE_HF_ENDPOINT", "")).strip()
    candidate = candidate.rstrip("/")
    if not candidate:
        return DEFAULT_HF_ENDPOINT
    if candidate in ALLOWED_HF_ENDPOINTS:
        return candidate
    log("忽略不在白名单内的 HF_ENDPOINT，已回退到默认镜像")
    return DEFAULT_HF_ENDPOINT


def _download_checkpoint(target: Path) -> None:
    """带超时、断点续传和哈希校验的模型下载，避免无限挂起。"""
    import urllib.request

    target.parent.mkdir(parents=True, exist_ok=True)
    for stale in target.parent.glob(DEMUCS_CHECKPOINT_NAME + ".*.partial"):
        stale.unlink(missing_ok=True)
    partial = target.with_suffix(target.suffix + ".download")
    attempt = 0
    while attempt < 3:
        attempt += 1
        offset = partial.stat().st_size if partial.is_file() else 0
        headers = {"User-Agent": "yue2-karaoke-station/1.0"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        request = urllib.request.Request(DEMUCS_CHECKPOINT_URL, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
                mode = "ab" if offset and getattr(response, "status", 200) == 206 else "wb"
                if mode == "wb":
                    offset = 0
                total = response.headers.get("Content-Length")
                total = int(total) + offset if total and total.isdigit() else 0
                with partial.open(mode) as output:
                    downloaded = offset
                    last_report = downloaded
                    while True:
                        chunk = response.read(DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        output.write(chunk)
                        downloaded += len(chunk)
                        if downloaded - last_report >= 8 * 1024 * 1024:
                            last_report = downloaded
                            if total:
                                log(
                                    f"下载人声分离模型 {downloaded * 100 // total}%"
                                    f"（{downloaded // (1024 * 1024)}/{total // (1024 * 1024)} MB）"
                                )
                            else:
                                log(f"下载人声分离模型 {downloaded // (1024 * 1024)} MB")
            if partial.stat().st_size >= DEMUCS_CHECKPOINT_MIN_BYTES:
                os.replace(partial, target)
                ok, reason = verify_model_sha256(
                    target, expected_prefix=DEMUCS_CHECKPOINT_SHA_PREFIX
                )
                if not ok:
                    target.unlink(missing_ok=True)
                    raise RuntimeError(f"人声分离模型校验失败：{reason}")
                return
            raise RuntimeError("人声分离模型下载不完整")
        except (OSError, RuntimeError) as exc:
            if attempt >= 3:
                raise RuntimeError(f"人声分离模型下载失败：{exc}") from exc
            log(f"模型下载中断，重试 {attempt}/3：{exc}")
            time.sleep(2 * attempt)


def ensure_demucs_model() -> Path:
    """确保 htdemucs 权重在本地可用，缺失时有限时下载，绝不无限等待。"""
    checkpoint = _torch_checkpoint_dir() / DEMUCS_CHECKPOINT_NAME
    if checkpoint.is_file() and checkpoint.stat().st_size >= DEMUCS_CHECKPOINT_MIN_BYTES:
        ok, reason = verify_model_sha256(checkpoint)
        if not ok:
            raise RuntimeError(reason)
        log(f"人声分离模型已缓存：{checkpoint}")
        return checkpoint
    log("首次使用需准备 htdemucs 人声分离模型")
    # 国内镜像优先：只接受白名单端点，其余回退默认镜像
    os.environ["HF_ENDPOINT"] = resolve_hf_endpoint()
    # Xet CDN 在部分国内网络不可达，禁用后走普通 HTTP 下载
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    try:
        from huggingface_hub import snapshot_download

        log(f"优先从国内镜像下载人声分离模型（{os.environ['HF_ENDPOINT']}）")
        snapshot_download(
            repo_id=DEMUCS_HF_REPO,
            allow_patterns=list(DEMUCS_HF_FILES),
            max_workers=2,
        )
        if _hf_snapshot_ready():
            log("人声分离模型已从 HuggingFace 缓存就绪")
            return checkpoint
        log("HuggingFace 缓存不完整，改走备用下载地址")
    except Exception as exc:
        log(f"HuggingFace 下载不可用，改用备用地址：{exc}")
    _download_checkpoint(checkpoint)
    log(f"人声分离模型下载完成：{checkpoint}")
    return checkpoint


def separate_vocals(audio: Path, vocals_out: Path, model_name: str, device: str = "cpu") -> None:
    started = time.time()
    workdir = Path(tempfile.mkdtemp(prefix="karaoke_demucs_"))
    temporary_vocals: Path | None = None
    try:
        ensure_demucs_model()
        command = [
            sys.executable,
            "-m",
            "demucs",
            "--two-stems=vocals",
            "-n",
            model_name,
            "-d",
            device,
            "-o",
            str(workdir),
            str(audio),
        ]
        log(f"demucs 开始：{audio.name}（{device}，模型 {model_name}）")
        environment = os.environ.copy()
        environment["HF_HUB_OFFLINE"] = "1"
        environment.setdefault("HF_HUB_ETAG_TIMEOUT", "15")
        environment.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")
        timeout = float(os.getenv("KARAOKE_DEMUCS_TIMEOUT_SECONDS", "1800"))
        try:
            process = subprocess.run(
                command,
                capture_output=True,
                text=True,
                errors="replace",
                env=environment,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"人声分离超时（超过 {timeout:.0f} 秒），详见日志 {vocals_out}"
            ) from exc
        if process.returncode != 0:
            raise RuntimeError(f"demucs 失败: {(process.stderr or process.stdout or '')[-1200:]}")
        produced = workdir / model_name / audio.stem / "vocals.wav"
        if not produced.is_file():
            raise RuntimeError(f"demucs 未产出 vocals.wav: {produced}")
        vocals_out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=vocals_out.parent, prefix=vocals_out.name + ".", suffix=".tmp", delete=False
        ) as temporary:
            temporary_vocals = Path(temporary.name)
        shutil.copyfile(produced, temporary_vocals)
        os.replace(temporary_vocals, vocals_out)
        temporary_vocals = None
        stat = audio.stat()
        _marker_path(vocals_out).write_text(
            json.dumps(
                {
                    "source": str(audio),
                    "source_size": stat.st_size,
                    "source_mtime": stat.st_mtime,
                    "model": model_name,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        log(f"demucs 完成，用时 {time.time() - started:.1f}s -> {vocals_out}")
    finally:
        if temporary_vocals is not None:
            temporary_vocals.unlink(missing_ok=True)
        shutil.rmtree(workdir, ignore_errors=True)


_DLL_HANDLES: list[Any] = []


def _enable_torch_cuda_dlls() -> None:
    """Windows 下 ctranslate2 需要 torch 自带的 CUDA 运行库目录。"""
    if os.name != "nt":
        return
    try:
        import torch
    except Exception:
        return
    lib = Path(torch.__file__).resolve().parent / "lib"
    if not lib.is_dir():
        return
    current = os.environ.get("PATH", "")
    if str(lib) not in current.split(os.pathsep):
        os.environ["PATH"] = str(lib) + os.pathsep + current
    try:
        _DLL_HANDLES.append(os.add_dll_directory(str(lib)))
    except OSError:
        pass


TRANSCRIBE_CLIP_SECONDS = 30.0
TRANSCRIBE_CLIP_OVERLAP_SECONDS = 2.0
TRANSCRIBE_CLIP_MIN_SECONDS = 45.0


def _wav_duration(path: Path) -> float:
    import wave

    try:
        with wave.open(str(path)) as handle:
            rate = handle.getframerate()
            return handle.getnframes() / rate if rate else 0.0
    except (OSError, wave.Error):
        return 0.0


def clip_timestamps_arg(ranges: list[tuple[float, float]]) -> str | list[float]:
    """faster-whisper 的 clip_timestamps 参数；无分窗时必须为空列表而非 None。"""
    return ",".join(f"{begin},{end}" for begin, end in ranges) if ranges else []


def _clip_ranges(duration: float) -> list[tuple[float, float]]:
    """把长音频切成有重叠的识别窗口，避免单次解码在后段陷入重复幻觉。"""
    step = TRANSCRIBE_CLIP_SECONDS - TRANSCRIBE_CLIP_OVERLAP_SECONDS
    ranges: list[tuple[float, float]] = []
    start = 0.0
    while start < duration:
        ranges.append((round(start, 3), round(min(start + TRANSCRIBE_CLIP_SECONDS, duration), 3)))
        start += step
    return ranges


def transcribe(
    vocals: Path,
    model_size: str,
    device: str,
    compute_type: str,
    language: Optional[str],
    initial_prompt: Optional[str] = None,
) -> tuple[list[tuple[str, float, float]], dict[str, Any]]:
    """faster-whisper 词级识别；一个词含多个中文单元时均分该词时间。

    长音频按 30 秒窗口（2 秒重叠）分窗识别，时间戳仍是整首歌的绝对时间。
    """
    if device == "cuda":
        _enable_torch_cuda_dlls()
    from faster_whisper import WhisperModel

    log(f"加载 faster-whisper 模型 {model_size}（{device}/{compute_type}）")
    model = WhisperModel(model_size, device=device, compute_type=compute_type)
    duration = _wav_duration(vocals)
    ranges = _clip_ranges(duration) if duration > TRANSCRIBE_CLIP_MIN_SECONDS else []
    if len(ranges) > 1:
        log(f"分窗识别：{len(ranges)} 个窗口（{TRANSCRIBE_CLIP_SECONDS:.0f}s/窗，重叠 {TRANSCRIBE_CLIP_OVERLAP_SECONDS:.0f}s）")
    # faster-whisper 1.2.1 在 clip_timestamps=None 时会遍历 None 崩溃；
    # 短视频没有分窗时必须传空列表，让它回退为整段识别。
    clip_timestamps = clip_timestamps_arg(ranges)
    segments, info = model.transcribe(
        str(vocals),
        language=language,
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 100},
        condition_on_previous_text=False,
        initial_prompt=initial_prompt or None,
        beam_size=5,
        clip_timestamps=clip_timestamps,
    )
    recognized: list[tuple[str, float, float]] = []
    texts: list[str] = []
    for segment in segments:
        texts.append(segment.text.strip())
        for word in segment.words or []:
            word_units = units(word.word)
            if not word_units:
                continue
            start = max(0.0, float(word.start))
            end = max(start, float(word.end))
            # 重叠区由后一个窗口负责，避免同一句被识别两次
            if any(end_ - TRANSCRIBE_CLIP_OVERLAP_SECONDS <= start < end_ for _, end_ in ranges[:-1]):
                continue
            step = (end - start) / len(word_units)
            for index, unit in enumerate(word_units):
                unit_start = start + index * step
                recognized.append((unit, unit_start, unit_start + step))
    meta = {
        "language": getattr(info, "language", language),
        "language_probability": round(float(getattr(info, "language_probability", 0.0)), 4),
        "asr_text": "".join(texts)[:600],
        "compute_type": compute_type,
    }
    log(f"识别完成：{len(recognized)} 个对齐单元，语言 {meta['language']}")
    return recognized, meta


ACTIVITY_HOP_SECONDS = 0.02
ACTIVITY_MERGE_GAP_SECONDS = 1.2
ACTIVITY_MIN_DURATION_SECONDS = 0.2


def _merge_active_frames(
    active: Sequence[bool],
    hop: float,
    *,
    merge_gap: float = ACTIVITY_MERGE_GAP_SECONDS,
    min_duration: float = ACTIVITY_MIN_DURATION_SECONDS,
) -> list[tuple[float, float]]:
    """把逐帧活动标记合并为连续演唱区间，短停顿并入同一句，长间奏被切分。"""
    segments: list[tuple[float, float]] = []
    start: float | None = None
    last: float = 0.0
    for index, flag in enumerate(active):
        moment = index * hop
        if flag:
            if start is None:
                start = moment
            last = moment
        elif start is not None and moment - last > merge_gap:
            if last + hop - start >= min_duration:
                segments.append((round(start, 3), round(last + hop, 3)))
            start = None
    if start is not None and last + hop - start >= min_duration:
        segments.append((round(start, 3), round(last + hop, 3)))
    return segments


def vocal_activity_segments(vocals: Path) -> list[tuple[float, float]]:
    """以 20ms RMS 估计演唱区间；长伴奏段落不会被误当作歌词覆盖范围。"""
    import wave

    samplerate = 0
    total = 0
    try:
        with wave.open(str(vocals)) as handle:
            samplerate = handle.getframerate()
            total = handle.getnframes()
            channels = handle.getnchannels()
            raw = handle.readframes(total)
    except (OSError, wave.Error) as exc:
        log(f"读取人声失败，跳过活动区间估计: {exc}")
        return []
    if not samplerate or not total:
        return []

    import numpy as np

    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    hop = max(1, int(samplerate * ACTIVITY_HOP_SECONDS))
    frames = len(samples) // hop
    if frames == 0:
        return []
    blocks = samples[: frames * hop].reshape(frames, hop)
    energy = np.sqrt((blocks**2).mean(axis=1))
    threshold = max(0.008, float(np.percentile(energy, 95)) * 0.15)
    active = [bool(value) for value in energy > threshold]
    return _merge_active_frames(active, hop / samplerate)


ASR_SILENCE_FILTER_GAP_SECONDS = 2.0


def _silent_gaps(
    segments: Sequence[tuple[float, float]],
    min_gap: float = ASR_SILENCE_FILTER_GAP_SECONDS,
) -> list[tuple[float, float]]:
    """返回前奏以及相邻演唱区间之间的长静音段；1.2s 内的短停顿已被合并，不会出现。"""
    gaps: list[tuple[float, float]] = []
    if not segments:
        return gaps
    lead = float(segments[0][0])
    if lead >= min_gap:
        gaps.append((0.0, lead))
    for (_, previous_end), (next_start, _) in zip(segments, segments[1:]):
        begin = float(previous_end)
        finish = float(next_start)
        if finish - begin >= min_gap:
            gaps.append((begin, finish))
    return gaps


def filter_silent_asr(
    asr_chars: Sequence[tuple[str, float, float]],
    activity_segments: Sequence[tuple[float, float]],
    *,
    min_gap: float = ASR_SILENCE_FILTER_GAP_SECONDS,
) -> list[tuple[str, float, float]]:
    """丢弃落在长间奏静音区的识别词。

    whisper 在长间奏里容易按 initial_prompt 幻觉出后面的歌词，这些词会让字符级 DP
    把整句锚定到间奏期，LRC 开始时间就会远早于真正演唱的时间。人声轨在间奏期基本
    静音，逐帧能量得到的演唱区间足以识别这类幻觉；短停顿里的词不受影响。
    """
    gaps = _silent_gaps(activity_segments, min_gap)
    if not gaps or not asr_chars:
        return list(asr_chars)

    def in_silence(start: float, end: float) -> bool:
        middle = (float(start) + float(end)) / 2
        return any(begin <= middle <= finish for begin, finish in gaps)

    return [item for item in asr_chars if not in_silence(item[1], item[2])]


def _silence_exit(moment: float, gaps: Sequence[tuple[float, float]]) -> float:
    """时间点落在长静音段内时推到该静音段结束（下一段演唱开始）处。"""
    for begin, finish in gaps:
        if begin <= moment <= finish:
            return finish
    return moment


def _clip_activity(
    segments: Sequence[tuple[float, float]], left: float, right: float
) -> list[tuple[float, float]]:
    windows: list[tuple[float, float]] = []
    for segment_start, segment_end in segments:
        start = max(float(segment_start), left)
        end = min(float(segment_end), right)
        if end - start > 0.05:
            windows.append((start, end))
    return windows


def _distribute_over_activity(
    left: float,
    right: float,
    count: int,
    segments: Sequence[tuple[float, float]],
) -> list[tuple[float, float, float]] | None:
    """把未命中的歌词单元均匀铺进真实演唱区间，跳过伴奏空白。

    返回 None 表示活动信息不足，由调用方回退到普通插值。
    """
    windows = _clip_activity(segments, left, right)
    if count <= 0 or not windows:
        return None
    # 一句未命中的歌词通常只落在同一个演唱段落里；明显短于最长窗口的碎片多半是
    # 前一句人声的尾巴，留着会把整句铺到间奏之前，导致开始时间过早
    longest = max(end - start for start, end in windows)
    windows = [window for window in windows if window[1] - window[0] >= longest * 0.25]
    capacity = sum(end - start for start, end in windows)
    if capacity < count * 0.08:
        return None
    step = capacity / count

    def at(offset: float) -> float:
        remaining = max(0.0, offset)
        for start, end in windows:
            span = end - start
            if remaining <= span:
                return start + remaining
            remaining -= span
        return windows[-1][1]

    starts = [at(index * step) for index in range(count)]
    result: list[tuple[float, float, float]] = []
    for index, start in enumerate(starts):
        window_end = next(
            end for begin, end in windows if begin - 1e-6 <= start <= end + 1e-6
        )
        if index + 1 < len(starts):
            end = min(starts[index + 1], window_end)
        else:
            end = window_end
        result.append((start, max(end, start + 0.05), 0.45))
    return result


def _lcs_char_matches(left: str, right: str) -> list[tuple[int, int]]:
    """字符级 LCS 动态规划，返回歌词字符与识别字符的匹配下标。"""
    rows = [[0] * (len(right) + 1)]
    for left_char in left:
        previous = rows[-1]
        current = [0]
        for column, right_char in enumerate(right, start=1):
            if left_char == right_char:
                current.append(previous[column - 1] + 1)
            else:
                current.append(max(previous[column], current[-1]))
        rows.append(current)
    matches: list[tuple[int, int]] = []
    left_index, right_index = len(left), len(right)
    while left_index and right_index:
        if (
            left[left_index - 1] == right[right_index - 1]
            and rows[left_index][right_index] == rows[left_index - 1][right_index - 1] + 1
        ):
            matches.append((left_index - 1, right_index - 1))
            left_index -= 1
            right_index -= 1
        elif rows[left_index - 1][right_index] >= rows[left_index][right_index - 1]:
            left_index -= 1
        else:
            right_index -= 1
    matches.reverse()
    return matches


def _anchored_matches(matches: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """只保留连续至少两个字符的匹配；孤立单字大多是误配，会把整句时间拖偏。"""
    anchored: list[tuple[int, int]] = []
    run: list[tuple[int, int]] = []
    for pair in matches:
        if run and pair[0] == run[-1][0] + 1 and pair[1] == run[-1][1] + 1:
            run.append(pair)
            continue
        if len(run) >= 2:
            anchored.extend(run)
        run = [pair]
    if len(run) >= 2:
        anchored.extend(run)
    return anchored


def align_to_lyrics(
    lyric_units: Sequence[tuple[int, str, str]],
    asr_chars: Sequence[tuple[str, float, float]],
    activity_start: Optional[float] = None,
    activity_end: Optional[float] = None,
    activity_segments: Sequence[tuple[float, float]] | None = None,
) -> list[dict[str, Any]]:
    """把识别结果 DP 对齐到歌词；未命中单元只在相邻真实时间或演唱区间内插值。"""
    if not lyric_units:
        return []
    lyric_text = "".join(unit for _, unit, _ in lyric_units)
    asr_text = "".join(char for char, _, _ in asr_chars)
    lyric_owners = [
        unit_index
        for unit_index, (_, unit, _) in enumerate(lyric_units)
        for _ in unit
    ]
    asr_owners = [
        asr_index for asr_index, (unit, _, _) in enumerate(asr_chars) for _ in unit
    ]
    spans: list[tuple[float, float, float] | None] = [None] * len(lyric_units)
    for lyric_char_index, asr_char_index in _anchored_matches(
        _lcs_char_matches(lyric_text, asr_text)
    ):
        unit_index = lyric_owners[lyric_char_index]
        _, start, end = asr_chars[asr_owners[asr_char_index]]
        previous = spans[unit_index]
        if previous is None:
            spans[unit_index] = (start, end, 0.9)
        else:
            spans[unit_index] = (min(previous[0], start), max(previous[1], end), 0.9)

    index = 0
    while index < len(spans):
        if spans[index] is not None:
            index += 1
            continue
        end_index = index
        while end_index < len(spans) and spans[end_index] is None:
            end_index += 1
        if index > 0:
            left = spans[index - 1][1]  # type: ignore[index]
        elif asr_chars:
            first_asr = asr_chars[0][1]
            if activity_start is not None and 0.0 <= first_asr - activity_start <= 6.0:
                left = max(0.0, activity_start)
            else:
                left = first_asr
        else:
            left = 0.0
        if end_index < len(spans):
            right = spans[end_index][0]  # type: ignore[index]
        elif asr_chars:
            last_asr = asr_chars[-1][2]
            if activity_end is not None and 0.0 <= activity_end - last_asr <= 40.0:
                right = max(activity_end, left)
            else:
                right = last_asr
        else:
            right = left
        count = end_index - index
        placement = (
            _distribute_over_activity(left, right, count, activity_segments)
            if activity_segments
            else None
        )
        if placement is not None:
            for offset, span in enumerate(placement):
                spans[index + offset] = span
        elif right > left and right - left >= 0.05 * count:
            step = (right - left) / count
            for offset in range(count):
                spans[index + offset] = (
                    left + offset * step,
                    left + (offset + 1) * step,
                    0.45,
                )
        else:
            for offset in range(count):
                spans[index + offset] = (
                    left + offset * 0.15,
                    left + (offset + 1) * 0.15,
                    0.3,
                )
        index = end_index

    words: list[dict[str, Any]] = []
    previous_end = 0.0
    silent_gaps = _silent_gaps(activity_segments) if activity_segments else []
    for position, (line_index, unit, line_text) in enumerate(lyric_units):
        span = spans[position] or (previous_end, previous_end + 0.15, 0.3)
        # 起点若落在长间奏的静音区，说明是幻觉识别或插值跨进了间奏，
        # 推进到静音结束处，避免这句歌词的开始时间远早于实际演唱
        start = _silence_exit(max(float(span[0]), previous_end), silent_gaps)
        end = max(float(span[1]), start + 0.02)
        words.append(
            {
                "word": unit,
                "start": round(start, 3),
                "end": round(end, 3),
                "confidence": span[2],
                "line": line_index,
                "line_text": line_text,
                "index": position,
            }
        )
        previous_end = end
    return words


def main() -> int:
    parser = argparse.ArgumentParser(description="本地 CPU 歌词对齐 worker")
    parser.add_argument("--audio")
    parser.add_argument("--lyrics")
    parser.add_argument("--vocals-out")
    parser.add_argument("--words-out")
    parser.add_argument("--model", default="small")
    parser.add_argument("--demucs-model", default="htdemucs")
    parser.add_argument("--device", default="cpu", choices=("cpu", "cuda"))
    parser.add_argument("--compute-type", default="int8")
    parser.add_argument("--language", default="zh")
    parser.add_argument("--reuse-vocals", action="store_true")
    parser.add_argument("--no-separate", action="store_true")
    parser.add_argument("--prepare-models", action="store_true")
    args = parser.parse_args()

    if args.prepare_models:
        log(f"准备 {DEMUCS_MODEL_NAME} 人声分离模型")
        ensure_demucs_model()
        log("人声分离模型准备完成")
        return 0
    if not args.audio or not args.lyrics or not args.words_out:
        parser.error("--audio、--lyrics 与 --words-out 为必需参数")

    audio = Path(args.audio).expanduser().resolve()
    lyrics_file = Path(args.lyrics).expanduser().resolve()
    if not audio.is_file():
        raise SystemExit(f"音频不存在: {audio}")
    lyrics_text = lyrics_file.read_text(encoding="utf-8")
    log(f"计算设备：{args.device}（compute_type={args.compute_type}）")
    started = time.time()
    separation = "none"
    vocals_path = audio
    if not args.no_separate:
        if not args.vocals_out:
            raise SystemExit("未指定 --vocals-out，无法保存分离结果")
        target = Path(args.vocals_out).expanduser().resolve()
        if args.reuse_vocals and _can_reuse(target, audio, args.demucs_model):
            log(f"复用人声缓存 {target}")
        else:
            separate_vocals(audio, target, args.demucs_model, args.device)
        vocals_path = target
        separation = "demucs"

    asr_chars, meta = transcribe(
        vocals_path,
        args.model,
        args.device,
        args.compute_type,
        args.language,
        initial_prompt=_prompt_from_lyrics(lyrics_text),
    )
    activity_segments = vocal_activity_segments(vocals_path)
    raw_asr_count = len(asr_chars)
    asr_chars = filter_silent_asr(asr_chars, activity_segments)
    if len(asr_chars) != raw_asr_count:
        log(
            f"丢弃长间奏静音区的 {raw_asr_count - len(asr_chars)} 个疑似幻觉识别词"
        )
    activity_start = activity_segments[0][0] if activity_segments else 0.0
    activity_end = activity_segments[-1][1] if activity_segments else 0.0
    log(
        f"人声活动区间：{activity_start:.2f}-{activity_end:.2f}s"
        f"（{len(activity_segments)} 段）"
    )
    lyric_units = parse_lyrics(lyrics_text)
    words = align_to_lyrics(
        lyric_units,
        asr_chars,
        activity_start,
        activity_end,
        activity_segments,
    )
    matched = sum(1 for word in words if float(word["confidence"]) >= 0.9)
    per_line: dict[int, list[int]] = {}
    for word in words:
        bucket = per_line.setdefault(int(word["line"]), [0, 0])
        bucket[1] += 1
        if float(word["confidence"]) >= 0.9:
            bucket[0] += 1
    low_confidence = sorted(
        line for line, (hit, total) in per_line.items() if total and hit / total < 0.35
    )
    if low_confidence:
        log(f"低置信行（命中<35%）：{low_confidence}")
    payload = {
        "backend": {
            "separation": separation,
            "alignment": "faster_whisper_dp",
            "model": args.model,
            "device": args.device,
            "compute_type": meta.get("compute_type", args.compute_type),
            "degraded": False,
            "language": meta.get("language"),
            "language_probability": meta.get("language_probability"),
        },
        "stats": {
            "lyric_chars": len(lyric_units),
            "asr_chars": len(asr_chars),
            "matched": matched,
            "coverage": round(matched / len(lyric_units), 4) if lyric_units else 0.0,
            "elapsed_seconds": round(time.time() - started, 1),
            "asr_text": meta.get("asr_text", ""),
            "vocal_activity": [round(activity_start, 2), round(activity_end, 2)],
            "vocal_segments": [
                [round(start, 2), round(end, 2)] for start, end in activity_segments
            ],
            "low_confidence_lines": low_confidence,
        },
        "words": words,
    }
    target = Path(args.words_out).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"对齐写入 {target}：{len(words)} 个单元，命中 {matched}，用时 {time.time() - started:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
