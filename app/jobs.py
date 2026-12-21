"""Enkle bakgrunnsjobber (AI-kategorisering og AI-analyse).

AI-kall mot en lokal modell kan ta minutter, så de kjøres i en egen tråd mens
siden viser fremdrift. Bare én jobb av hver type kjører om gangen.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Callable

from sqlalchemy.orm import Session

log = logging.getLogger("myfinance.jobs")
_lock = threading.Lock()
_status: dict[str, dict] = {}


def status(name: str) -> dict:
    with _lock:
        return dict(_status.get(name) or {"running": False})


def _update(name: str, **values) -> None:
    with _lock:
        _status.setdefault(name, {}).update(values)


def start(name: str, work: Callable[[Session, Callable[[int, int, str], None]], dict],
          session_factory: Callable[[], Session] | None = None, background: bool = True) -> bool:
    """Starter jobben. Returnerer False hvis den allerede kjører."""
    with _lock:
        if (_status.get(name) or {}).get("running"):
            return False
        _status[name] = {"running": True, "done": 0, "total": 0, "message": "Starter …",
                         "started_at": datetime.now().isoformat(timespec="seconds"), "result": None, "error": None}

    if session_factory is None:
        from .db import SessionLocal

        session_factory = SessionLocal

    def progress(done: int, total: int, message: str) -> None:
        _update(name, done=done, total=total, message=message)

    def run() -> None:
        session = session_factory()
        try:
            result = work(session, progress)
            _update(name, result=result, message="Ferdig")
        except Exception as exc:  # noqa: BLE001  (vises til brukeren)
            log.exception("Jobben «%s» feilet", name)
            _update(name, error=str(exc) or exc.__class__.__name__, message="Feilet")
        finally:
            session.close()
            _update(name, running=False, finished_at=datetime.now().isoformat(timespec="seconds"))

    if background:
        threading.Thread(target=run, name=f"job-{name}", daemon=True).start()
    else:
        run()
    return True
