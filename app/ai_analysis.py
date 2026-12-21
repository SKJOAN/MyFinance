"""AI-vurdering av økonomien (sammendrag sendes til valgt AI, svaret lagres)."""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import analysis
from .ai import PROVIDERS, AIError, build_provider, load_ai_config
from .models import AppSetting, CategoryRule, Transaction

AI_TEXT_KEY = "analyse.ai_tekst"
AI_META_KEY = "analyse.ai_meta"
FINGERPRINT_KEY = "analyse.fingeravtrykk"


def bundle(session: Session) -> dict:
    data = analysis.load(session)
    stats = analysis.category_stats(data)
    recurrings = analysis.recurring(data)
    tip_list = analysis.tips(data, recurrings, stats)
    budget = analysis.budget_proposal(session, data)
    return {"data": data, "stats": stats, "recurring": recurrings, "tips": tip_list, "budget": budget}


def fingerprint(session: Session) -> str:
    """Endres når transaksjoner eller kategorier endres, så analysen bare lages på nytt ved behov."""
    tx = session.execute(select(func.count(), func.max(Transaction.id), func.count(Transaction.category_id))).one()
    rules = session.execute(select(func.count(), func.max(CategoryRule.updated_at))).one()
    return f"{tx[0]}:{tx[1]}:{tx[2]}:{rules[0]}:{rules[1]}"


def _set(session: Session, key: str, value: str) -> None:
    row = session.get(AppSetting, key)
    if row:
        row.value = value
    else:
        session.add(AppSetting(key=key, value=value))


def get_setting(session: Session, key: str, default: str | None = None) -> str | None:
    row = session.get(AppSetting, key)
    return row.value if row and row.value is not None else default


def needs_update(session: Session) -> bool:
    return get_setting(session, FINGERPRINT_KEY) != fingerprint(session)


def run(session: Session, progress, provider=None) -> dict:
    config = load_ai_config(session)
    provider = provider or build_provider(config)
    label = PROVIDERS[config.provider].label if config.provider in PROVIDERS else config.provider
    progress(0, 1, f"Spør {label} ({config.model}) …")
    b = bundle(session)
    if not b["data"].rows:
        raise AIError("Ingen transaksjoner å analysere.")
    answer = provider.complete(
        analysis.ai_prompt(b["data"], b["stats"], b["recurring"], b["tips"], b["budget"]),
        system="Du er en nøktern norsk privatøkonom. Du svarer på norsk bokmål.",
    )
    if not answer.strip():
        raise AIError("AI-en ga et tomt svar.")
    meta = {"model": config.model, "provider": label, "at": datetime.now().strftime("%d.%m.%Y %H:%M")}
    _set(session, AI_TEXT_KEY, answer.strip())
    _set(session, AI_META_KEY, json.dumps(meta, ensure_ascii=False))
    _set(session, FINGERPRINT_KEY, fingerprint(session))
    session.commit()
    progress(1, 1, "Ferdig")
    return {"chars": len(answer)}
