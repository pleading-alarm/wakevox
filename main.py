import asyncio
import io
import os
import uuid

import requests
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fish_audio_sdk import ReferenceAudio, Session, TTSRequest

import attempts
import jobs
import server_limits
import voice_fal
from auth import verify_app_key


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

FISH_API_KEY = os.environ.get("FISH_API_KEY", "")
ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
ELEVENLABS_BASE = os.environ.get("ELEVENLABS_BASE", "https://api.elevenlabs.io/v1")

MAX_PROMPT_LENGTH = 1000

GENERATE_TEXT = (
    "[crying] Please... [sobbing] wake up... [weeping] I beg you... "
    "[moaning] I'm so sorry... [exhale] I was wrong... [crying] I love you so much... "
    "[sobbing] Please... [whispering] don't leave me... [crying] wake up..."
)


@app.middleware("http")
async def reject_large_requests(request: Request, call_next):
    """Слишком большой запрос отклоняется до того, как сервер начнёт его принимать."""
    if request.method == "POST":
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            return JSONResponse({"detail": "Content-Length required"}, status_code=411)
        if int(length) > server_limits.MAX_REQUEST_BYTES:
            return JSONResponse({"detail": "Request is too large"}, status_code=413)
    return await call_next(request)


@app.get("/")
async def root():
    return {"status": "ok"}


@app.api_route("/privacy", methods=["GET", "HEAD"])
async def privacy():
    """Политика конфиденциальности: ссылка на неё нужна приложению и Google Play."""
    page = os.path.join(os.path.dirname(os.path.abspath(__file__)), "privacy-policy.html")
    return FileResponse(page, media_type="text/html")


# Обращения к Fish Audio и ElevenLabs выполняются в отдельных потоках,
# поэтому их долгий ответ не останавливает весь сервер.


@app.post("/generate", dependencies=[Depends(verify_app_key)])
def generate(
    prompt: str = Form(...),
    files: list[UploadFile] = File(...),
    emotion: list[UploadFile] = File(None),
):
    """Озвучка текста через Fish Audio (используется старым приложением)."""
    if not FISH_API_KEY:
        raise HTTPException(status_code=500, detail="API key not configured")
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise HTTPException(status_code=413, detail="Text is too long")

    with server_limits.work_slot():
        uploads = files[:2] + (emotion or [])[:2]
        references = [
            ReferenceAudio(audio=server_limits.read_upload(upload), text="") for upload in uploads
        ]
        day = server_limits.text_requests.take(1)
        try:
            session = Session(FISH_API_KEY)
            audio_bytes = b"".join(session.tts(TTSRequest(
                text=prompt if prompt.strip() else GENERATE_TEXT,
                references=references,
                format="mp3",
            ), backend="s2-pro"))
        except Exception as error:
            server_limits.text_requests.give_back(day, 1)
            print(f"Fish Audio error: {error}")
            raise HTTPException(status_code=502, detail="Voice service error") from error

    print(f"Generated: {len(audio_bytes)} bytes")
    return mp3_response(audio_bytes, "generated.mp3")


@app.post("/generate_emotional", dependencies=[Depends(verify_app_key)])
async def generate_emotional(
    files: list[UploadFile] = File(...),
    emotional_audio: UploadFile = File(...),
):
    """Приложение до версии 3.0: ответ приходит в том же запросе."""
    if voice_fal.FAL_KEY:
        audio_bytes = await voice_fal.transform(files, emotional_audio)
    else:
        audio_bytes = await run_in_threadpool(elevenlabs_transform, files, emotional_audio)
    print(f"Generated emotional voice: {len(audio_bytes)} bytes")
    return mp3_response(audio_bytes, "generated_emotional.mp3")


# Приложение 3.0: записи принимаются сразу, дальше телефон спрашивает, готово ли.


@app.get("/jobs/attempts", dependencies=[Depends(verify_app_key)])
def check_attempts(
    x_device_id: str | None = Header(default=None),
    x_access_code: str | None = Header(default=None),
):
    """Приложение 3.1 спрашивает до отправки записей. Ответ 402: нужна оплата."""
    attempts.check(x_device_id, x_access_code)
    return PlainTextResponse("ok")


@app.post("/jobs", dependencies=[Depends(verify_app_key)])
async def create_job(
    job_id: str = Form(...),
    files: list[UploadFile] = File(...),
    emotional_audio: UploadFile = File(...),
    x_device_id: str | None = Header(default=None),
    x_access_code: str | None = Header(default=None),
):
    return job_status(await jobs.create(
        job_id, files, emotional_audio, transform_job, x_device_id, x_access_code))


@app.get("/jobs/{job_id}", dependencies=[Depends(verify_app_key)])
async def get_job(job_id: str):
    return job_status(jobs.find(job_id))


@app.get("/jobs/{job_id}/result", dependencies=[Depends(verify_app_key)])
async def get_job_result(job_id: str):
    job = jobs.find(job_id)
    if job.status != jobs.READY:
        raise HTTPException(status_code=409, detail="Job is not ready")
    return FileResponse(job.result, media_type="audio/mpeg")


@app.delete("/jobs/{job_id}", dependencies=[Depends(verify_app_key)])
async def delete_job(job_id: str):
    """Телефон получил результат или пользователь отменил трансформацию."""
    await jobs.cancel(job_id)
    return PlainTextResponse("removed")


def job_status(job) -> PlainTextResponse:
    """Ответ для телефона: waiting, ready или failed с кодом ошибки."""
    text = f"{job.status} {job.code}" if job.status == jobs.FAILED else job.status
    return PlainTextResponse(text)


_elevenlabs_turn = asyncio.Semaphore(server_limits.MAX_CONCURRENT)


async def transform_job(files: list, emotional_audio, seconds: float) -> bytes:
    """Если на Render задан FAL_KEY, работает fal.ai, иначе ElevenLabs."""
    if voice_fal.FAL_KEY:
        return await voice_fal.transform(files, emotional_audio, seconds)
    async with _elevenlabs_turn:
        return await run_in_threadpool(elevenlabs_work, files, emotional_audio)


def elevenlabs_transform(files: list[UploadFile], emotional_audio: UploadFile) -> bytes:
    with server_limits.work_slot():
        return elevenlabs_work(files, emotional_audio)


def elevenlabs_work(files: list, emotional_audio) -> bytes:
    """
    ElevenLabs Voice Changer.

    Голос из files (до 7 записей одного человека) клонируется только на время
    запроса: clone -> speech-to-speech -> delete. Клон удаляется и после ошибки,
    иначе он занял бы место в тарифе ElevenLabs.
    """
    if not ELEVENLABS_API_KEY:
        raise HTTPException(status_code=500, detail="ElevenLabs API key not configured")

    # Всё проверяем до обращения к платному сервису.
    sample = server_limits.read_upload(emotional_audio)
    seconds = server_limits.check_sample(sample)
    clone_parts = []
    for upload in files[:7]:
        original = server_limits.read_upload(upload)
        server_limits.check_original(original)
        clone_parts.append(("files", audio_part(upload, original, "reference.m4a")))

    day = server_limits.sample_seconds.take(seconds)
    try:
        audio_bytes = change_voice(
            clone_parts, audio_part(emotional_audio, sample, "emotion.m4a"))
    except requests.HTTPError as error:
        server_limits.sample_seconds.give_back(day, seconds)
        print(f"ElevenLabs error {error.response.status_code}: {error.response.text[:1000]}")
        busy = error.response.status_code == 429
        raise HTTPException(
            status_code=503 if busy else 500, detail="Voice service error") from error
    except requests.Timeout as error:
        # Сервис мог успеть выполнить работу, поэтому секунды не возвращаем.
        print(f"ElevenLabs timeout: {error}")
        raise HTTPException(status_code=504, detail="Voice service timeout") from error
    except Exception as error:
        server_limits.sample_seconds.give_back(day, seconds)
        print(f"Error: {error}")
        raise HTTPException(status_code=500, detail="Voice service error") from error

    return audio_bytes


def change_voice(clone_parts: list, sample_part: tuple) -> bytes:
    headers = {"xi-api-key": ELEVENLABS_API_KEY}
    voice_id = None
    try:
        # 1) Временный клон голоса
        response = requests.post(
            f"{ELEVENLABS_BASE}/voices/add",
            headers=headers,
            data={"name": f"wakevox_temp_{uuid.uuid4().hex[:10]}"},
            files=clone_parts,
            timeout=45,
        )
        response.raise_for_status()
        voice_id = response.json()["voice_id"]
        print(f"Cloned temporary voice: {voice_id}")

        # 2) Слова и эмоция образца голосом клона. Модель указана явно:
        # модель по умолчанию рассчитана на английский.
        response = requests.post(
            f"{ELEVENLABS_BASE}/speech-to-speech/{voice_id}",
            headers=headers,
            data={"model_id": "eleven_multilingual_sts_v2"},
            files={"audio": sample_part},
            timeout=80,
        )
        response.raise_for_status()
        return response.content
    finally:
        if voice_id:
            delete_voice(voice_id, headers)


def delete_voice(voice_id: str, headers: dict) -> None:
    """Две попытки: неудалённый клон занимает место в тарифе."""
    for _ in range(2):
        try:
            response = requests.delete(
                f"{ELEVENLABS_BASE}/voices/{voice_id}", headers=headers, timeout=5)
            if response.ok or response.status_code == 404:
                print(f"Deleted temp voice {voice_id}")
                return
            print(f"WARNING: delete {voice_id}: status {response.status_code}")
        except requests.RequestException as error:
            print(f"WARNING: delete {voice_id}: {error}")
    print(f"ERROR: temp voice {voice_id} was not deleted, remove it in ElevenLabs")


def audio_part(upload: UploadFile, data: bytes, default_name: str) -> tuple:
    return (
        upload.filename or default_name,
        data,
        upload.content_type or "application/octet-stream",
    )


def mp3_response(audio_bytes: bytes, name: str) -> StreamingResponse:
    return StreamingResponse(
        io.BytesIO(audio_bytes),
        media_type="audio/mpeg",
        headers={"Content-Disposition": f"attachment; filename={name}"},
    )
