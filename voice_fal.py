"""Трансформация через fal.ai (Chatterbox HD).

Голос в аккаунте не создаётся: образец и оригинал отправляются вместе.
Своей очереди здесь нет: лишние запросы ждут в очереди fal.ai.
"""
import asyncio
import base64
import ctypes
import gc
import json
import os
import subprocess
import tempfile
import time

import httpx
from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

import server_limits

FAL_KEY = os.environ.get("FAL_KEY", "").strip()
FAL_QUEUE = os.environ.get("FAL_QUEUE", "https://queue.fal.run")
FAL_MODEL = os.environ.get("FAL_MODEL", "resemble-ai/chatterboxhd/speech-to-speech")

# Приложение до версии 3.0 ждёт ответа 180 секунд, сервер должен ответить чуть раньше.
TOTAL_SECONDS = 165
# Модель слушает только начало оригинала, поэтому длинный отрывок не нужен.
REFERENCE_SECONDS = 20
MIN_REFERENCE_SECONDS = 3
# Большие записи держат в памяти только несколько запросов. Остальные ждут, но не
# отклоняются, а ожидание ответа fal.ai памяти почти не занимает.
_audio_work = asyncio.Semaphore(2)

# Эти форматы fal.ai принимает сам: образец уходит без потери качества.
_ACCEPTED = {
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
    ".ogg": "audio/ogg", ".aac": "audio/aac",
}
MAX_DIRECT_BYTES = 1536 * 1024

# Убирает тишину в начале и длинные паузы, чтобы в отрывок попал голос.
_NO_SILENCE = (
    "silenceremove=start_periods=1:start_threshold=-45dB"
    ":stop_periods=-1:stop_duration=0.4:stop_threshold=-45dB"
)



def _return_memory() -> None:
    """Большие блоки сразу возвращаются системе: на Render памяти всего 512 МБ."""
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.mallopt(-3, 256 * 1024)  # M_MMAP_THRESHOLD
        libc.mallopt(-8, 2)  # M_ARENA_MAX
    except (OSError, AttributeError):
        pass


_return_memory()
_client = None


def _shared_client():
    """Одно подключение на всех: отдельное на каждый запрос занимает много памяти."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=30, follow_redirects=True,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20))
    return _client


async def transform(files: list, emotional_audio, total_seconds: float = TOTAL_SECONDS) -> bytes:
    deadline = time.monotonic() + total_seconds
    headers = {
        "Authorization": f"Key {FAL_KEY}",
        # Записи голоса не хранятся в истории fal.ai, готовый файл живёт 10 минут.
        "X-Fal-Store-IO": "0",
        "X-Fal-Object-Lifecycle-Preference": json.dumps({"expiration_duration_seconds": 600}),
    }
    day, seconds = None, 0.0
    try:
        client = _shared_client()
        async with _audio_work:
            body, seconds = await run_in_threadpool(_prepare, files, emotional_audio)
            day = server_limits.sample_seconds.take(seconds)
            job = await _submit(client, headers, body)
            del body
            # Ответы httpx ссылаются сами на себя и без этого долго держат записи в памяти.
            gc.collect()
        try:
            await _wait(client, job, headers, deadline)
        except asyncio.CancelledError:
            # Пользователь отменил трансформацию: убираем её и из очереди fal.ai.
            await _cancel(client, job, headers)
            raise
        async with _audio_work:
            result = await _download(client, job, headers)
            gc.collect()
            return result
    except HTTPException as error:
        if day is not None and error.status_code != 504:
            server_limits.sample_seconds.give_back(day, seconds)
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        if day is not None:
            server_limits.sample_seconds.give_back(day, seconds)
        print(f"fal.ai error: {type(error).__name__}: {error}")
        raise HTTPException(status_code=500, detail="Voice service error") from error


def _prepare(files: list, emotional_audio) -> tuple:
    """Проверяет записи и собирает из них тело запроса."""
    data = server_limits.read_upload(emotional_audio)
    seconds = server_limits.check_sample(data)
    extension = os.path.splitext(emotional_audio.filename or "")[1].lower()
    if extension in _ACCEPTED and len(data) <= MAX_DIRECT_BYTES:
        sample = _data_uri(data, _ACCEPTED[extension])
    else:
        sample = _data_uri(
            _ffmpeg(data, ["-ac", "1", "-ar", "24000", "-b:a", "128k", "-f", "mp3"]), "audio/mpeg")

    voiced, plain = b"", b""
    for upload in files[:7]:
        data = server_limits.read_upload(upload)
        server_limits.check_original(data)
        if len(voiced) < REFERENCE_SECONDS * 48000:
            voiced += _pcm(data, _NO_SILENCE)
            # Очень тихую запись фильтр может принять за тишину: тогда берём её целиком.
            if len(voiced) < MIN_REFERENCE_SECONDS * 48000 and not plain:
                plain = _pcm(data, "anull")

    pcm = voiced if len(voiced) >= MIN_REFERENCE_SECONDS * 48000 else plain
    if not pcm:
        raise HTTPException(status_code=415, detail="Cannot read the original recording")
    reference = _ffmpeg(
        pcm[:REFERENCE_SECONDS * 48000], ["-f", "wav"],
        source=["-f", "s16le", "-ar", "24000", "-ac", "1"])
    body = json.dumps({
        "source_audio_url": sample,
        "target_voice_audio_url": _data_uri(reference, "audio/wav"),
        "high_quality_audio": True,
    }).encode()
    return body, seconds


def _pcm(data: bytes, audio_filter: str) -> bytes:
    return _ffmpeg(data, [
        "-af", audio_filter, "-t", str(REFERENCE_SECONDS),
        "-ac", "1", "-ar", "24000", "-f", "s16le"])


def _ffmpeg(data: bytes, output: list, source: list | None = None) -> bytes:
    # Записи m4a читаются только из файла, а не из потока.
    with tempfile.NamedTemporaryFile() as file:
        file.write(data)
        file.flush()
        try:
            result = subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", *(source or []), "-i", file.name,
                 "-vn", *output, "pipe:1"],
                capture_output=True, timeout=60)
        except subprocess.TimeoutExpired as error:
            raise HTTPException(status_code=504, detail="Audio processing timeout") from error
    if result.returncode != 0:
        print(f"ffmpeg error: {result.stderr.decode(errors='replace')[:500]}")
        raise HTTPException(status_code=415, detail="Cannot read the recording")
    return result.stdout


async def _submit(client, headers: dict, body: bytes) -> dict:
    response = await client.post(
        f"{FAL_QUEUE}/{FAL_MODEL}", content=body,
        headers={**headers, "Content-Type": "application/json"})
    _check(response, "submit")
    data = response.json()
    print(f"fal.ai job {data['request_id']}: queued")
    # Сам ответ хранит весь отправленный запрос, поэтому берём только нужные поля.
    return {key: data[key] for key in ("request_id", "status_url", "response_url", "cancel_url")}


async def _download(client, job: dict, headers: dict) -> bytes:
    response = await client.get(job["response_url"], headers=headers)
    _check(response, "result")
    # Ключ в запросе файла не нужен.
    audio = await client.get(response.json()["audio"]["url"])
    _check(audio, "download")
    print(f"fal.ai job {job['request_id']}: done, {len(audio.content)} bytes")
    # Приложение хранит результаты как mp3.
    return await run_in_threadpool(_ffmpeg, audio.content, ["-b:a", "192k", "-f", "mp3"])


async def _wait(client, job: dict, headers: dict, deadline: float) -> None:
    pause = 1.0
    failures = 0
    while time.monotonic() < deadline:
        await asyncio.sleep(pause)
        pause = min(pause * 1.2, 5.0)
        try:
            response = await client.get(job["status_url"], headers=headers)
            response.raise_for_status()
            status = response.json()
        except (httpx.HTTPError, ValueError) as error:
            # Короткий сбой связи не должен губить уже оплаченную работу.
            failures += 1
            if failures >= 5:
                raise
            print(f"fal.ai status retry: {type(error).__name__}")
            continue
        failures = 0
        if status.get("status") == "COMPLETED":
            if status.get("error"):
                print(f"fal.ai job failed: {str(status['error'])[:1000]}")
                raise HTTPException(status_code=500, detail="Voice service error")
            return

    print(f"fal.ai job {job['request_id']}: timeout")
    await _cancel(client, job, headers)
    raise HTTPException(status_code=504, detail="Voice service timeout")


async def _cancel(client, job: dict, headers: dict) -> None:
    print(f"fal.ai job {job['request_id']}: cancelling")
    try:
        await client.put(job["cancel_url"], headers=headers)
    except httpx.HTTPError as error:
        print(f"fal.ai cancel failed: {type(error).__name__}")


def _check(response, step: str) -> None:
    if response.is_success:
        return
    print(f"fal.ai {step} error {response.status_code}: {response.text[:1000]}")
    busy = response.status_code == 429
    raise HTTPException(status_code=503 if busy else 500, detail="Voice service error")


def _data_uri(data: bytes, content_type: str) -> str:
    return f"data:{content_type};base64,{base64.b64encode(data).decode()}"
