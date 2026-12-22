"""Kveldsjobb: kategoriserer nye mottakere, kvalitetssikrer kategoriene og lager ny
AI-vurdering, slik at alt er ferdig om morgenen. Kjøres bare når det er noe å gjøre.

Tidspunktet settes i appen (Innstillinger) og tolkes i norsk tid.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from . import ai_analysis, categorize, jobs, quality
from .ai import AIError, load_ai_config
from .models import AppSetting

log = logging.getLogger("myfinance.natt")
TZ = ZoneInfo("Europe/Oslo")
JOB = "natt"
DEFAULT_TIME = "23:00"
KEYS = {"enabled": "natt.aktiv", "time": "natt.tid", "last_date": "natt.sist_dato", "result": "natt.resultat"}


def now() -> datetime:
    return datetime.now(TZ)


def _get(session: Session, key: str, default: str | None = None) -> str | None:
    return ai_analysis.get_setting(session, key, default)


def _set(session: Session, key: str, value: str) -> None:
    row = session.get(AppSetting, key)
    if row:
        row.value = value
    else:
        session.add(AppSetting(key=key, value=value))
    session.commit()


def settings(session: Session) -> dict:
    raw = _get(session, KEYS["result"])
    return {
        "enabled": _get(session, KEYS["enabled"], "1") == "1",
        "time": _get(session, KEYS["time"], DEFAULT_TIME),
        "last_date": _get(session, KEYS["last_date"]),
        "result": json.loads(raw) if raw else None,
    }


def save_settings(session: Session, enabled: bool, time: str) -> str | None:
    try:
        hour, minute = map(int, time.strip().split(":"))
        assert 0 <= hour < 24 and 0 <= minute < 60
    except (ValueError, AssertionError):
        return "Ugyldig klokkeslett. Bruk TT:MM, for eksempel 23:00."
    _set(session, KEYS["enabled"], "1" if enabled else "0")
    _set(session, KEYS["time"], f"{hour:02d}:{minute:02d}")
    return None


def is_due(session: Session, at: datetime | None = None) -> bool:
    s = settings(session)
    at = at or now()
    if not s["enabled"] or s["last_date"] == at.date().isoformat():
        return False
    return at.strftime("%H:%M") >= s["time"]


ProviderFactory = Callable[[Session], object]


def run(session: Session, progress, provider_factory: ProviderFactory) -> dict:
    """Selve kveldsjobben. Hvert steg kjøres bare når det trengs."""
    started = now()
    result: dict = {"started": started.strftime("%d.%m.%Y %H:%M"), "steps": [], "errors": []}

    def finish() -> dict:
        result["finished"] = now().strftime("%H:%M")
        _set(session, KEYS["result"], json.dumps(result, ensure_ascii=False))
        return result

    config = load_ai_config(session)
    if not config.is_configured:
        result["steps"].append("Hoppet over: ingen AI-modell valgt.")
        return finish()
    try:
        provider = provider_factory(session)
    except AIError as exc:
        result["errors"].append(str(exc))
        return finish()

    categorize.apply_rules(session)
    pending = categorize.pending_merchants(session)
    if pending:
        r = categorize.categorize_all(session, provider, progress)
        result["steps"].append(f"Kategoriserte {r['done']} av {r['merchants']} nye mottakere.")
        result["errors"] += r["errors"]
    else:
        result["steps"].append("Ingen nye mottakere å kategorisere.")

    if quality.specific_categories(session, include_kept=False):
        g = quality.generalize(session, provider, progress, only_new=True)
        if g["merged"]:
            result["steps"].append(f"Samlet {len(g['merged'])} smale kategorier i brede: " + ", ".join(g["merged"][:10])
                                   + (" …" if len(g["merged"]) > 10 else "") + ".")
        result["errors"] += g["errors"]

    if quality.unchecked_rules(session):
        q = quality.quality_check(session, provider, progress)
        text = f"Kvalitetssikret {q['checked']} mottakere: {q['changed']} rettet, {q['uncertain']} flagget som usikre."
        if q.get("merged"):
            text += " Slått sammen: " + ", ".join(q["merged"]) + "."
        if q.get("retyped"):
            text += " Ny type: " + ", ".join(q["retyped"]) + "."
        result["steps"].append(text)
        result["errors"] += q["errors"]
    else:
        result["steps"].append("Alle kategorier er allerede kvalitetssikret.")

    if ai_analysis.needs_update(session):
        try:
            ai_analysis.run(session, progress, provider)
            result["steps"].append("Laget ny AI-vurdering.")
        except AIError as exc:
            session.rollback()
            result["errors"].append(f"AI-vurdering: {exc}")
    else:
        result["steps"].append("AI-vurderingen er oppdatert fra før.")
    result["errors"] = list(dict.fromkeys(result["errors"]))[:4]
    for e in result["errors"]:
        log.warning("Kveldsjobb: %s", e)
    return finish()


def start_job(session: Session, provider_factory: ProviderFactory, **job_args) -> bool:
    if jobs.status("kategorisering").get("running") or jobs.status("analyse").get("running"):
        return False
    _set(session, KEYS["last_date"], now().date().isoformat())
    return jobs.start(JOB, lambda s, p: run(s, p, provider_factory), **job_args)


def start_scheduler(session_factory, provider_factory: ProviderFactory, interval: int = 60) -> threading.Thread:
    """Sjekker hvert minutt om kveldsjobben skal kjøres."""
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval):
            try:
                with session_factory() as session:
                    if is_due(session) and not jobs.status(JOB).get("running"):
                        log.info("Starter kveldsjobben")
                        start_job(session, provider_factory, session_factory=session_factory)
            except Exception:  # noqa: BLE001  (planleggeren skal aldri stoppe)
                log.exception("Feil i planleggeren for kveldsjobben")

    thread = threading.Thread(target=loop, name="kveldsjobb", daemon=True)
    thread.stop = stop  # type: ignore[attr-defined]
    thread.start()
    return thread
