import io
import os
import uuid

import requests
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from fish_audio_sdk import ReferenceAudio, Session, TTSRequest
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

import server_limits
from auth import verify_app_key


def client_address(request: Request) -> str:
    """Адрес самого пользователя: Render передаёт его в заголовке CF-Connecting-IP."""
    address = request.headers.get("cf-connecting-ip")
    if address:
        return address.strip()
    return request.client.host if request.client else "unknown"


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

limiter = Limiter(key_func=client_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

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


# Обработчики ниже объявлены через def, а не async def: FastAPI выполняет их в
# отдельных потоках, и долгий ответ ElevenLabs не останавливает весь сервер.


@app.post("/generate", dependencies=[Depends(verify_app_key)])
@limiter.limit("20/hour")
def generate(
    request: Request,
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
@limiter.limit("20/hour")
def generate_emotional(
    request: Request,
    files: list[UploadFile] = File(...),
    emotional_audio: UploadFile = File(...),
):
    """
    ElevenLabs Voice Changer.

    Голос из files (до 7 записей одного человека) клонируется только на время
    запроса: clone -> speech-to-speech -> delete. Клон удаляется и после ошибки,
    иначе он занял бы место в тарифе ElevenLabs.
    """
    if not ELEVENLABS_API_KEY:
        raise HTTPException(status_code=500, detail="ElevenLabs API key not configured")

    with server_limits.work_slot():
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

    print(f"Generated emotional voice: {len(audio_bytes)} bytes")
    return mp3_response(audio_bytes, "generated_emotional.mp3")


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
