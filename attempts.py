"""Учёт трансформаций: первые несколько бесплатно, дальше нужна оплата или код доступа.

Записывается только скрытый код телефона и номер задания, самих записей голоса здесь нет.

Настройки на Render, раздел Environment:
DATABASE_URL   адрес базы Postgres. Без неё счёт хранится во временном файле и
               начинается заново при каждом перезапуске сервера;
ACCESS_CODE    код для проверки приложения. Удалить переменную перед выпуском:
               поле для кода пропадёт из окна оплаты само;
FREE_ATTEMPTS  сколько трансформаций бесплатно (по умолчанию 3).
"""
import hmac
import os
import re
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager

from fastapi import HTTPException

import server_limits

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
ACCESS_CODE = os.environ.get("ACCESS_CODE", "").strip()
FREE_ATTEMPTS = server_limits._number("FREE_ATTEMPTS", 3)
SQLITE_PATH = os.environ.get(
    "ATTEMPTS_FILE", os.path.join(tempfile.gettempdir(), "attempts.sqlite3"))

# Код короткий, поэтому подбирать его перебором нельзя.
MAX_WRONG_CODES = 30
WRONG_CODES_SECONDS = 3600

_DEVICE = re.compile(r"[0-9a-f]{64}")
_wrong_codes = []
_prepare_lock = threading.Lock()
_prepared = False


def check(device: str | None, code: str | None) -> None:
    """Можно ли начать трансформацию. Вызывается до отправки записей."""
    if device is None or _code_accepted(device, code):
        return
    with _database() as run:
        if _used(run, device) >= FREE_ATTEMPTS:
            raise _payment_required()


def reserve(job_id: str, device: str | None, code: str | None) -> None:
    """Занимает бесплатную попытку. С верным кодом попытка не тратится."""
    # Приложение до версии 3.1 не присылает код телефона и работает без учёта.
    if device is None or _code_accepted(device, code):
        return
    with _database() as run:
        _lock_device(run, device)
        if _used(run, device) >= FREE_ATTEMPTS:
            raise _payment_required()
        run("INSERT INTO free_attempts (job_id, device, finished, created) VALUES (?, ?, 0, ?)",
            job_id, device, int(time.time()))


def finish(job_id: str) -> None:
    """Голос готов: попытка потрачена."""
    with _database() as run:
        run("UPDATE free_attempts SET finished = 1 WHERE job_id = ?", job_id)


def give_back(job_id: str) -> None:
    """Неудачная или отменённая трансформация попытку не тратит."""
    with _database() as run:
        run("DELETE FROM free_attempts WHERE job_id = ?", job_id)


def _payment_required() -> HTTPException:
    # По слову code приложение понимает, показывать ли поле для кода.
    return HTTPException(
        status_code=402, detail="payment or code" if ACCESS_CODE else "payment")


def _code_accepted(device: str, code: str | None) -> bool:
    if not _DEVICE.fullmatch(device):
        raise HTTPException(status_code=400, detail="Wrong device id")
    if not code or not ACCESS_CODE:
        return False
    now = time.time()
    _wrong_codes[:] = [moment for moment in _wrong_codes if moment > now - WRONG_CODES_SECONDS]
    if len(_wrong_codes) >= MAX_WRONG_CODES:
        print("WARNING: too many wrong access codes")
        raise HTTPException(status_code=429, detail="Too many wrong codes")
    if hmac.compare_digest(code.strip().encode("utf-8"), ACCESS_CODE.encode("utf-8")):
        return True
    _wrong_codes.append(now)
    raise _payment_required()


def _used(run, device: str) -> int:
    return run("SELECT COUNT(*) FROM free_attempts WHERE device = ?", device).fetchone()[0]


def _lock_device(run, device: str) -> None:
    """Два запроса с одного телефона не должны занять одну и ту же попытку."""
    if DATABASE_URL:
        run("SELECT pg_advisory_xact_lock(hashtext(?))", device)
    else:
        run("BEGIN IMMEDIATE")


@contextmanager
def _database():
    """Открывает базу и сохраняет изменения, если не было ошибки."""
    try:
        connection = _connect()
        try:
            def run(sql, *values):
                return connection.execute(
                    sql.replace("?", "%s") if DATABASE_URL else sql, values)

            _prepare(connection, run)
            yield run
            connection.commit()
        finally:
            connection.close()
    except HTTPException:
        raise
    except Exception as error:
        # Текст ошибки не печатаем целиком: в нём может оказаться адрес базы.
        print(f"ERROR: attempts database: {type(error).__name__}")
        raise HTTPException(status_code=503, detail="Database is not available") from error


def _connect():
    if DATABASE_URL:
        import psycopg
        return psycopg.connect(DATABASE_URL, connect_timeout=15)
    return sqlite3.connect(SQLITE_PATH, timeout=30)


def _prepare(connection, run) -> None:
    """Один раз после запуска создаёт таблицу и возвращает попытки прерванных заданий."""
    global _prepared
    if _prepared:
        return
    with _prepare_lock:
        if _prepared:
            return
        if not DATABASE_URL:
            print("WARNING: DATABASE_URL is not set, attempts are reset on every restart")
        run("CREATE TABLE IF NOT EXISTS free_attempts ("
            "job_id TEXT PRIMARY KEY, device TEXT NOT NULL, "
            "finished INTEGER NOT NULL, created BIGINT NOT NULL)")
        run("CREATE INDEX IF NOT EXISTS free_attempts_device ON free_attempts (device)")
        # Задания живут только в памяти: после перезапуска незаконченных уже нет.
        run("DELETE FROM free_attempts WHERE finished = 0")
        connection.commit()
        _prepared = True
