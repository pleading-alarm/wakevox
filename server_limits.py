"""Ограничения сервера: размер, длина и очередь. Дневной предел по умолчанию выключен.

Числа можно менять на Render в разделе Environment, не трогая код.
"""
import os
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager

from fastapi import HTTPException


def _number(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        print(f"WARNING: {name} is not a number, using {default}")
        return default


MAX_FILE_MB = _number("MAX_FILE_MB", 5)
MAX_SAMPLE_SECONDS = _number("MAX_SAMPLE_SECONDS", 60)
MAX_ORIGINAL_SECONDS = _number("MAX_ORIGINAL_SECONDS", 300)
MAX_CONCURRENT = _number("MAX_CONCURRENT", 3)
MAX_WAITING = _number("MAX_WAITING", 15)
WAIT_SECONDS = _number("WAIT_SECONDS", 40)
# 0 означает «без дневного предела».
DAILY_LIMIT_MINUTES = _number("DAILY_LIMIT_MINUTES", 0)
DAILY_TEXT_REQUESTS = _number("DAILY_TEXT_REQUESTS", 0)

MAX_FILES = 8  # 7 оригиналов и образец
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
MAX_REQUEST_BYTES = MAX_FILES * MAX_FILE_BYTES + 1024 * 1024
# Запись, остановленная ровно по таймеру, бывает на доли секунды длиннее.
DURATION_TOLERANCE = 2


def read_upload(upload) -> bytes:
    """Читает файл, но не больше разрешённого размера."""
    data = upload.file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail=f"File is larger than {MAX_FILE_MB} MB")
    if not data:
        raise HTTPException(status_code=400, detail="Empty audio file")
    return data


def audio_seconds(data: bytes) -> float | None:
    """Длина записи в секундах. None, если узнать её не удалось."""
    try:
        with tempfile.NamedTemporaryFile() as file:
            file.write(data)
            file.flush()
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", file.name],
                capture_output=True, text=True, timeout=20,
            )
        seconds = float(result.stdout.strip())
        return seconds if seconds > 0 else None
    except FileNotFoundError:
        print("WARNING: ffprobe is not installed, duration is not checked")
        return None
    except (ValueError, subprocess.SubprocessError):
        return None


def check_original(data: bytes) -> None:
    seconds = audio_seconds(data)
    if seconds is not None and seconds > MAX_ORIGINAL_SECONDS + DURATION_TOLERANCE:
        raise HTTPException(status_code=413, detail="Original recording is too long")


def check_sample(data: bytes) -> float:
    """Возвращает длину образца: по ней сервис считает стоимость."""
    seconds = audio_seconds(data)
    if seconds is None:
        raise HTTPException(status_code=415, detail="Cannot read the sample recording")
    if seconds > MAX_SAMPLE_SECONDS + DURATION_TOLERANCE:
        raise HTTPException(status_code=413, detail="Sample recording is too long")
    return seconds


class DailyLimit:
    """Общий предел на сутки (UTC) для всех пользователей. Сбрасывается при перезапуске."""

    def __init__(self, name: str, maximum: float):
        self.name = name
        self.maximum = maximum
        self._lock = threading.Lock()
        self._day = None
        self._used = 0.0

    def _roll(self) -> int:
        day = int(time.time() // 86400)
        if day != self._day:
            self._day = day
            self._used = 0.0
        return day

    def take(self, amount: float) -> int:
        with self._lock:
            day = self._roll()
            if self.maximum > 0 and self._used + amount > self.maximum:
                print(f"DAILY LIMIT REACHED: {self.name}, {self._used:.0f} of {self.maximum:.0f}")
                raise HTTPException(status_code=429, detail="Daily limit reached")
            self._used += amount
            limit = f"{self.maximum:.0f}" if self.maximum > 0 else "no limit"
            print(f"Daily usage: {self.name}, {self._used:.0f} of {limit}")
            return day

    def give_back(self, day: int, amount: float) -> None:
        """Неудачная попытка не расходует дневной предел."""
        with self._lock:
            if self._roll() == day:
                self._used = max(0.0, self._used - amount)


sample_seconds = DailyLimit("voice changer seconds", DAILY_LIMIT_MINUTES * 60)
text_requests = DailyLimit("text requests", DAILY_TEXT_REQUESTS)

_working = threading.BoundedSemaphore(MAX_CONCURRENT)
_accepted = threading.BoundedSemaphore(MAX_CONCURRENT + MAX_WAITING)


@contextmanager
def work_slot():
    """Одновременно работает несколько запросов, остальные недолго ждут очереди."""
    if not _accepted.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="Server is busy")
    try:
        if not _working.acquire(timeout=WAIT_SECONDS):
            raise HTTPException(status_code=503, detail="Server is busy")
        try:
            yield
        finally:
            _working.release()
    finally:
        _accepted.release()
