"""Задания для приложения 3.0: записи приняты сразу, результат забирают позже.

Приложение само придумывает номер задания (случайный UUID), поэтому повторная
отправка после обрыва связи не запускает трансформацию второй раз.
Задания хранятся до перезапуска сервера.
"""
import asyncio
import os
import re
import shutil
import tempfile
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

import attempts
import server_limits

WAITING, READY, FAILED = "waiting", "ready", "failed"

# Сколько задание может ждать и сколько хранится готовый результат.
MAX_JOB_SECONDS = server_limits._number("MAX_JOB_MINUTES", 30) * 60
KEEP_SECONDS = 3600
# Защита от переполнения диска, а не ограничение для пользователей.
MIN_FREE_BYTES = 500 * 1024 * 1024

_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_jobs = {}


class Job:
    def __init__(self):
        self.status = WAITING
        self.code = 0
        self.folder = tempfile.mkdtemp(prefix="job_")
        self.task = None

    @property
    def result(self) -> str:
        return os.path.join(self.folder, "result.mp3")


def check_id(job_id: str) -> None:
    if not _ID.fullmatch(job_id):
        raise HTTPException(status_code=400, detail="Wrong job id")


def find(job_id: str) -> Job:
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


async def create(
        job_id: str, files: list, sample, transform,
        device: str | None = None, code: str | None = None) -> Job:
    """transform получает записи и возвращает готовый mp3."""
    check_id(job_id)
    if job_id in _jobs:
        return _jobs[job_id]
    if shutil.disk_usage(tempfile.gettempdir()).free < MIN_FREE_BYTES:
        print("ERROR: not enough disk space for new jobs")
        raise HTTPException(status_code=503, detail="Server is busy")

    job = _jobs[job_id] = Job()
    try:
        await run_in_threadpool(attempts.reserve, job_id, device, code)
    except BaseException:
        remove(job_id)
        raise
    try:
        stored = await run_in_threadpool(_store, job.folder, [sample, *files[:7]])
    except BaseException:
        remove(job_id)
        await _give_back(job_id)
        raise
    # Пока файлы сохранялись, приложение могло отменить задание.
    if _jobs.get(job_id) is not job:
        await _give_back(job_id)
        raise HTTPException(status_code=404, detail="Job was cancelled")
    job.task = asyncio.create_task(_run(job_id, job, stored, transform))
    return job


async def cancel(job_id: str) -> None:
    """Приложение забрало результат или пользователь отменил трансформацию."""
    job = remove(job_id)
    if job is not None and job.status != READY:
        await _give_back(job_id)


async def _give_back(job_id: str) -> None:
    try:
        await run_in_threadpool(attempts.give_back, job_id)
    except HTTPException:
        # Попытка вернётся при следующем запуске сервера.
        print("WARNING: attempt was not given back")


def remove(job_id: str) -> Job | None:
    """Отменяет задание, если оно ещё не готово, и удаляет его записи."""
    job = _jobs.pop(job_id, None)
    if job is None:
        return None
    if job.task is not None and not job.task.done():
        job.task.cancel()
    shutil.rmtree(job.folder, ignore_errors=True)
    return job


def _store(folder: str, uploads: list) -> list:
    stored = []
    for number, upload in enumerate(uploads):
        path = os.path.join(folder, str(number))
        with open(path, "wb") as file:
            file.write(server_limits.read_upload(upload))
        stored.append((path, upload.filename, upload.content_type))
    return stored


async def _run(job_id: str, job: Job, stored: list, transform) -> None:
    opened = []
    code = 500
    try:
        for path, name, content_type in stored:
            opened.append(SimpleNamespace(
                file=open(path, "rb"), filename=name, content_type=content_type))
        # Запас в минуту: сам сервис голоса должен успеть сообщить об ошибке первым.
        audio = await asyncio.wait_for(
            transform(opened[1:], opened[0], MAX_JOB_SECONDS), MAX_JOB_SECONDS + 60)
        await run_in_threadpool(_write, job.result, audio)
        try:
            await run_in_threadpool(attempts.finish, job_id)
        except HTTPException:
            # Готовый голос важнее учёта.
            print("WARNING: attempt was not recorded")
        job.status = READY
        print(f"Job ready: {len(audio)} bytes, jobs in memory: {len(_jobs)}")
    except HTTPException as error:
        code = error.status_code
        print(f"Job failed: {error.status_code} {error.detail}")
    except (asyncio.TimeoutError, TimeoutError):
        code = 504
        print("Job failed: timeout")
    except Exception as error:
        print(f"Job failed: {type(error).__name__}: {error}")
    finally:
        for upload in opened:
            upload.file.close()
        for path, _, _ in stored:
            if os.path.exists(path):
                os.remove(path)
    if job.status != READY:
        # Сначала возвращаем попытку: телефон может сразу попробовать ещё раз.
        await _give_back(job_id)
        job.code = code
        job.status = FAILED
    asyncio.get_running_loop().call_later(KEEP_SECONDS, _expire, job_id, job)


def _write(path: str, audio: bytes) -> None:
    with open(path, "wb") as file:
        file.write(audio)


def _expire(job_id: str, job: Job) -> None:
    if _jobs.get(job_id) is job:
        remove(job_id)
