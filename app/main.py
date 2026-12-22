from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import UploadFile as StarletteUploadFile
from sqlalchemy import String, case, func, or_, select, text
from sqlalchemy.orm import Session

from . import accounts, ai_analysis, analysis, categorize, datamgmt, duplicates, identify, jobs, nightly, quality
from .ai import PROVIDERS, AIError, build_provider, load_ai_config, save_ai_config
from .config import settings
from .db import get_session, init_db
from .importer import import_csv
from .models import Account, AppSetting, Category, CategoryRule, ImportBatch, Transaction, TransferRule
from .sparebank1 import CsvFormatError

BASE_DIR = Path(__file__).parent
PAGE_SIZE = 100


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    # Merk overføringer i data som fantes før denne funksjonen kom
    from .db import SessionLocal

    with SessionLocal() as session:
        identify.mark_transfers(session)
        categorize.apply_rules(session)
    nightly.start_scheduler(SessionLocal, _provider_for)
    yield


app = FastAPI(title="MyFinance", lifespan=lifespan)
# Bakgrunnsjobber bruker egne databasesesjoner. Testene kan bytte disse ut.
app.state.job_session_factory = None
app.state.jobs_background = True
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def nok(value) -> str:
    if value is None:
        return ""
    s = f"{Decimal(value):,.2f}"
    return s.replace(",", " ").replace(".", ",")


templates.env.filters["nok"] = nok
templates.env.globals["app_version"] = settings.version
templates.env.globals["app_branch"] = settings.branch
templates.env.filters["kontonr"] = accounts.format_number
templates.env.globals["numbers_in"] = accounts.numbers_in
templates.env.filters["dato"] = lambda d: d.strftime("%d.%m.%Y") if d else ""
templates.env.filters["kr"] = lambda v: f"{float(v or 0):,.0f}".replace(",", "\u00a0")
templates.env.filters["markdown"] = analysis.simple_markdown
templates.env.filters["mottaker"] = categorize.display_merchant
templates.env.filters["pen"] = analysis.pretty
templates.env.globals["category_kinds"] = categorize.KINDS


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, session: Session = Depends(get_session)):
    month = func.substr(func.cast(Transaction.date, String), 1, 7)
    rows = session.execute(
        select(
            month.label("month"),
            func.sum(case((Transaction.amount > 0, Transaction.amount), else_=0)).label("inn"),
            func.sum(case((Transaction.amount < 0, Transaction.amount), else_=0)).label("ut"),
            func.count().label("antall"),
        )
        .where(Transaction.is_transfer.is_(False))
        .group_by("month")
        .order_by(month.desc())
        .limit(24)
    ).all()
    stats = session.execute(
        select(func.count(), func.min(Transaction.date), func.max(Transaction.date))
    ).one()
    transfers = dict(
        session.execute(
            select(month, func.sum(case((Transaction.amount > 0, Transaction.amount), else_=0)))
            .where(Transaction.is_transfer.is_(True))
            .group_by(month)
        ).all()
    )
    transfer_count, transfer_sum = session.execute(
        select(func.count(), func.sum(case((Transaction.amount > 0, Transaction.amount), else_=0)))
        .where(Transaction.is_transfer.is_(True))
    ).one()
    chart = [
        {"month": r.month, "inn": float(r.inn or 0), "ut": float(-(r.ut or 0)), "antall": r.antall,
         "overfort": float(transfers.get(r.month) or 0)}
        for r in reversed(rows)
    ]
    config = load_ai_config(session)
    since = (stats[2] - timedelta(days=365)) if stats[2] else date.today()
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "months": rows,
            "chart": chart,
            "transfers": transfers,
            "transfer_count": transfer_count,
            "transfer_sum": transfer_sum or 0,
            "top_in": identify.top_counterparties(session, since, "inn"),
            "top_out": identify.top_counterparties(session, since, "ut"),
            "since": since,
            "count": stats[0],
            "first": stats[1],
            "last": stats[2],
            "ai": config,
            "ai_label": PROVIDERS[config.provider].label if config.provider in PROVIDERS else config.provider,
        },
    )


@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request, session: Session = Depends(get_session)):
    return templates.TemplateResponse(request, "import.html", _import_context(session))


@app.post("/import", response_class=HTMLResponse)
async def import_upload(request: Request, session: Session = Depends(get_session)):
    """Importerer én eller flere CSV-filer. Hver fil importeres for seg, så en feil
    i én fil stopper ikke de andre. Konto velges automatisk om ikke annet er valgt."""
    form = await request.form()
    files = [f for f in form.getlist("files") if isinstance(f, StarletteUploadFile) and f.filename]
    limit = settings.max_upload_mb * 1024 * 1024
    results, errors = [], []
    for index, upload in enumerate(files):
        name = upload.filename or f"fil {index + 1}"
        data = await upload.read(limit + 1)
        if len(data) > limit:
            errors.append((name, f"Filen er større enn {settings.max_upload_mb} MB."))
            continue
        try:
            target = str(form.get(f"target_{index}", "auto"))
            results.append(import_csv(session, data, name, target=target))
        except CsvFormatError as exc:
            session.rollback()
            errors.append((name, str(exc)))
    ctx = {"results": results, "errors": errors}
    if results:
        ctx["identified"] = identify.assign_account_numbers(session)
        identify.mark_transfers(session)
        categorize.apply_rules(session)
        ctx["ai_started"] = _start_categorization(session, only_if_pending=True)
        ctx["possible_duplicates"] = len(duplicates.find_duplicates(session, {r.batch_id for r in results}))
    if not files:
        ctx["error"] = "Ingen fil valgt."
    ctx.update(_import_context(session))
    status = 400 if files == [] or (errors and not results) else 200
    return templates.TemplateResponse(request, "import.html", ctx, status_code=status)


@app.get("/duplikater", response_class=HTMLResponse)
def duplicates_page(request: Request, session: Session = Depends(get_session)):
    pairs = duplicates.find_duplicates(session)
    return templates.TemplateResponse(
        request,
        "duplicates.html",
        {"pairs": pairs, "window": duplicates.DATE_WINDOW, "overlaps": duplicates.overlapping_batches(session)},
    )


@app.post("/duplikater/slett")
def duplicates_delete(slett: int = Form(...), session: Session = Depends(get_session)):
    if not duplicates.delete_transaction(session, slett):
        return _back("/duplikater", "Fant ikke posten.", error=True)
    identify.mark_transfers(session)
    return _back("/duplikater", "Duplikaten er slettet og hoppes over ved neste import.")


@app.post("/duplikater/slett-alle")
def duplicates_delete_all(session: Session = Depends(get_session)):
    pairs = duplicates.find_duplicates(session)
    for pair in pairs:
        duplicates.delete_transaction(session, pair.extra.id)
    identify.mark_transfers(session)
    return _back("/duplikater", f"{len(pairs)} duplikater slettet.")


@app.post("/duplikater/behold")
def duplicates_keep(a: int = Form(...), b: int = Form(...), session: Session = Depends(get_session)):
    duplicates.ignore_pair(session, a, b)
    return _back("/duplikater", "Begge postene beholdes, og paret vises ikke igjen.")


def _import_context(session: Session) -> dict:
    batches = session.scalars(select(ImportBatch).order_by(ImportBatch.id.desc()).limit(20)).all()
    account_list = session.scalars(select(Account).order_by(Account.id)).all()
    return {
        "batches": batches,
        "account_list": account_list,
        "guesses": identify.guess_for_batches(session),
        "tops": {b.id: identify.top_numbers(session, b.id) for b in batches},
        "own": identify.own_numbers(session),
    }


@app.post("/import/fordel")
def import_distribute(session: Session = Depends(get_session)):
    changes = identify.distribute_batches(session)
    identify.mark_transfers(session)
    categorize.apply_rules(session)
    if not changes:
        return _back("/import", "Fant ingen importer som kunne knyttes sikkert til et kontonummer.", error=True)
    return _back("/import", "Kontoer funnet: " + "; ".join(changes))


@app.get("/transaksjoner", response_class=HTMLResponse)
def transactions(
    request: Request,
    q: str = "",
    fra: date | None = None,
    til: date | None = None,
    overforinger: str = "vis",
    kategori: str = "",
    side: int = 1,
    session: Session = Depends(get_session),
):
    stmt = select(Transaction)
    if kategori == "ingen":
        stmt = stmt.where(Transaction.category_id.is_(None), Transaction.is_transfer.is_(False))
    elif kategori.isdigit():
        stmt = stmt.where(Transaction.category_id == int(kategori))
    if overforinger == "skjul":
        stmt = stmt.where(Transaction.is_transfer.is_(False))
    elif overforinger == "bare":
        stmt = stmt.where(Transaction.is_transfer.is_(True))
    if q:
        like = f"%{q}%"
        conditions = [Transaction.description.ilike(like), Transaction.to_account.ilike(like)]
        # Søk på navn gitt til et kontonummer treffer også transaksjoner med det nummeret
        numbers = accounts.numbers_matching_name(session, q)
        if accounts.normalize(q):
            numbers.append(accounts.normalize(q))
        for number in numbers:
            conditions += [Transaction.to_account == number, Transaction.from_account == number]
            conditions += [Transaction.description.contains(v) for v in accounts.description_variants(number)]
        stmt = stmt.where(or_(*conditions))
    if fra:
        stmt = stmt.where(Transaction.date >= fra)
    if til:
        stmt = stmt.where(Transaction.date <= til)

    sub = stmt.subquery()
    total, total_sum, transfer_sum = session.execute(
        select(
            func.count(),
            func.sum(case((sub.c.is_transfer.is_(False), sub.c.amount), else_=0)),
            func.sum(case((sub.c.is_transfer.is_(True), sub.c.amount), else_=0)),
        )
    ).one()
    side = max(side, 1)
    rows = session.scalars(
        stmt.order_by(Transaction.date.desc(), Transaction.id.desc())
        .offset((side - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
    ).all()
    return templates.TemplateResponse(
        request,
        "transactions.html",
        {
            "rows": rows,
            "aliases": accounts.load_aliases(session),
            "own": identify.own_numbers(session),
            "q": q,
            "fra": fra,
            "til": til,
            "side": side,
            "total": total,
            "total_sum": total_sum,
            "transfer_sum": transfer_sum,
            "overforinger": overforinger,
            "kategori": kategori,
            "categories": session.scalars(select(Category).order_by(Category.name)).all(),
            "pages": max(1, -(-total // PAGE_SIZE)),
        },
    )


@app.get("/api/health")
def health(session: Session = Depends(get_session)):
    session.execute(text("SELECT 1"))
    return {"status": "ok", "version": settings.version, "branch": settings.branch}


# ---------- Flytte og slette ----------

def _back(path: str, message: str, error: bool = False) -> RedirectResponse:
    from urllib.parse import urlencode

    return RedirectResponse(f"{path}?{urlencode({'feil' if error else 'melding': message})}", status_code=303)


@app.post("/import/{batch_id}/flytt")
def import_move(batch_id: int, konto: str = Form(...), session: Session = Depends(get_session)):
    try:
        account, moved, removed = datamgmt.move_batch(session, batch_id, konto)
    except ValueError as exc:
        return _back("/import", str(exc), error=True)
    identify.mark_transfers(session)
    categorize.apply_rules(session)
    msg = f"Flyttet {moved} transaksjoner til {account.name}."
    if removed:
        msg += f" {removed} fantes der fra før og ble fjernet som duplikater."
    return _back("/import", msg)


@app.post("/import/{batch_id}/slett")
def import_delete(batch_id: int, session: Session = Depends(get_session)):
    try:
        count = datamgmt.delete_batch(session, batch_id)
    except ValueError as exc:
        return _back("/import", str(exc), error=True)
    identify.mark_transfers(session)
    categorize.apply_rules(session)
    return _back("/import", f"Importen er slettet ({count} transaksjoner).")


@app.post("/kontoer/{account_id}/slett")
def account_delete(account_id: int, session: Session = Depends(get_session)):
    try:
        count = datamgmt.delete_account(session, account_id)
    except ValueError as exc:
        return _back("/kontonumre", str(exc), error=True)
    identify.mark_transfers(session)
    categorize.apply_rules(session)
    return _back("/kontonumre", f"Kontoen er slettet ({count} transaksjoner).")


# ---------- Data: eksport, gjenoppretting og sletting ----------

@app.get("/data", response_class=HTMLResponse)
def data_page(request: Request, session: Session = Depends(get_session)):
    counts = {
        "transaksjoner": session.scalar(select(func.count()).select_from(Transaction)),
        "kontoer": session.scalar(select(func.count()).select_from(Account)),
        "importer": session.scalar(select(func.count()).select_from(ImportBatch)),
    }
    return templates.TemplateResponse(request, "data.html", {"counts": counts})


@app.get("/data/backup.json")
def data_backup(session: Session = Depends(get_session)):
    import json

    body = json.dumps(datamgmt.export_backup(session), ensure_ascii=False, indent=1)
    name = f"myfinance-backup-{date.today().isoformat()}.json"
    return Response(body, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/data/transaksjoner.csv")
def data_csv(session: Session = Depends(get_session)):
    name = f"myfinance-transaksjoner-{date.today().isoformat()}.csv"
    return Response(datamgmt.export_transactions_csv(session), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/data/gjenopprett")
async def data_restore(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    upload = form.get("fil")
    if not isinstance(upload, StarletteUploadFile) or not upload.filename:
        return _back("/data", "Velg en backup-fil.", error=True)
    try:
        result = datamgmt.restore_backup(session, await upload.read())
    except (ValueError, KeyError) as exc:
        session.rollback()
        return _back("/data", f"Kunne ikke gjenopprette: {exc}", error=True)
    identify.mark_transfers(session)
    categorize.apply_rules(session)
    return _back("/data", f"Gjenopprettet {result['transactions']} transaksjoner på {result['accounts']} kontoer.")


@app.post("/data/slett-alt")
def data_delete_all(bekreft: str = Form(""), session: Session = Depends(get_session)):
    if bekreft.strip().upper() != "SLETT":
        return _back("/data", "Skriv SLETT for å bekrefte.", error=True)
    datamgmt.delete_all(session)
    return _back("/data", "Alle transaksjoner, importer og kontoer er slettet. AI-innstillingene er beholdt.")


# ---------- Overføringsregler ----------

@app.post("/overforingsregler")
def transfer_rule_add(kind: str = Form(...), value: str = Form(...), tilbake: str = Form("/"),
                      session: Session = Depends(get_session)):
    back = tilbake if tilbake.startswith("/") else "/"
    try:
        identify.add_rule(session, kind, value)
    except ValueError as exc:
        return _back(back, str(exc), error=True)
    count = identify.mark_transfers(session)
    categorize.apply_rules(session)
    shown = accounts.format_number(value) if kind == "konto" else value
    return _back(back, f"«{shown}» regnes nå som overføring mellom egne kontoer. {count} poster er merket som overføring.")


@app.post("/overforingsregler/{rule_id}/slett")
def transfer_rule_remove(rule_id: int, session: Session = Depends(get_session)):
    identify.remove_rule(session, rule_id)
    identify.mark_transfers(session)
    categorize.apply_rules(session)
    return _back("/kontonumre", "Regelen er fjernet.")


# ---------- Kontonumre ----------

@app.get("/kontonumre", response_class=HTMLResponse)
def account_numbers(request: Request, session: Session = Depends(get_session)):
    return templates.TemplateResponse(request, "accounts.html", _accounts_context(session))


def _accounts_context(session: Session, **extra) -> dict:
    return {
        "usage": accounts.account_usage(session),
        "own_accounts": session.scalars(select(Account).order_by(Account.id)).all(),
        "account_guesses": identify.guess_for_accounts(session),
        "rules": session.scalars(select(TransferRule).order_by(TransferRule.kind, TransferRule.value)).all(),
        "rule_numbers": {r.value for r in session.scalars(select(TransferRule).where(TransferRule.kind == "konto"))},
        "own": identify.own_numbers(session),
        **extra,
    }


@app.post("/kontonumre", response_class=HTMLResponse)
async def account_numbers_save(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    names = {k.removeprefix("navn_"): str(v) for k, v in form.items() if k.startswith("navn_")}
    own = {int(k.removeprefix("konto_")): str(v) for k, v in form.items() if k.startswith("konto_")}
    error = accounts.rename_accounts(session, own)
    if not error:
        for k, v in form.items():
            if not k.startswith("nummer_"):
                continue
            account = session.get(Account, int(k.removeprefix("nummer_")))
            if account is None:
                continue
            number, error = identify.validate_number(session, account.id, str(v))
            if error:
                break
            account.account_number = number
    if error:
        session.rollback()
        return templates.TemplateResponse(request, "accounts.html", _accounts_context(session, error=error), status_code=400)
    accounts.save_aliases(session, names)
    identify.mark_transfers(session)
    categorize.apply_rules(session)
    return templates.TemplateResponse(request, "accounts.html", _accounts_context(session, saved=True))


# ---------- AI-innstillinger ----------

def _mask(key: str) -> str:
    return f"…{key[-4:]}" if len(key) > 8 else ("lagret" if key else "")


def _settings_context(session: Session, provider: str | None = None, **extra) -> dict:
    config = load_ai_config(session)
    selected = provider if provider in PROVIDERS else config.provider
    models: list[str] = []
    models_error = None
    try:
        models = build_provider(config, selected).list_models()
    except AIError as exc:
        models_error = str(exc)
    return {
        "config": config,
        "providers": PROVIDERS,
        "selected": selected,
        "models": models,
        "models_error": models_error,
        "masked": {k: _mask(config.api_key_for(k)) for k in ("anthropic", "openai", "gemini")},
        "natt": nightly.settings(session),
        "natt_job": jobs.status(nightly.JOB),
        **extra,
    }


@app.get("/innstillinger", response_class=HTMLResponse)
def settings_page(request: Request, leverandor: str | None = None, session: Session = Depends(get_session)):
    return templates.TemplateResponse(request, "settings.html", _settings_context(session, leverandor))


@app.post("/innstillinger", response_class=HTMLResponse)
def settings_save(
    request: Request,
    provider: str = Form(...),
    model: str = Form(""),
    ollama_url: str = Form(""),
    anthropic_api_key: str = Form(""),
    openai_api_key: str = Form(""),
    gemini_api_key: str = Form(""),
    slett_nokler: list[str] = Form([]),
    handling: str = Form("lagre"),
    session: Session = Depends(get_session),
):
    if provider not in PROVIDERS:
        return templates.TemplateResponse(
            request, "settings.html", _settings_context(session, error="Ukjent leverandør."), status_code=400
        )
    config = load_ai_config(session)
    previous_provider = config.provider
    config.provider = provider
    config.model = model.strip()
    if ollama_url.strip():
        config.ollama_url = ollama_url.strip().rstrip("/")
    # Tomt nøkkelfelt betyr "behold eksisterende nøkkel".
    for name, value in (
        ("anthropic", anthropic_api_key),
        ("openai", openai_api_key),
        ("gemini", gemini_api_key),
    ):
        if value.strip():
            setattr(config, f"{name}_api_key", value.strip())
        if name in slett_nokler:
            setattr(config, f"{name}_api_key", "")
    if provider != previous_provider and handling == "hent":
        config.model = ""
    save_ai_config(session, config)

    extra: dict = {"saved": True}
    if handling == "test":
        try:
            import time

            from .categorize import parse_json

            started = time.monotonic()
            # Samme vei som kategoriseringen bruker: JSON-svar
            answer = build_provider(config).complete(
                'Svar med JSON på formen {"svar": "OK"}.', system="Du er en assistent i en norsk budsjettapp.", json=True
            )
            seconds = time.monotonic() - started
            data = parse_json(answer)
            extra["test_ok"] = f"{str(data.get('svar', answer.strip()))[:200]} (svarte på {seconds:.0f} sekunder, JSON virker)"
        except AIError as exc:
            extra["test_error"] = str(exc)
    return templates.TemplateResponse(request, "settings.html", _settings_context(session, **extra))


@app.get("/api/ai/status")
def ai_status(session: Session = Depends(get_session)):
    config = load_ai_config(session)
    result = {"provider": config.provider, "model": config.model or None, "reachable": False, "error": None}
    try:
        models = build_provider(config).list_models()
        result["reachable"] = True
        result["model_available"] = bool(config.model) and config.model in models
    except AIError as exc:
        result["error"] = str(exc)
    return JSONResponse(result)


# ---------- Kategorisering ----------

def _job_args() -> dict:
    return {"session_factory": app.state.job_session_factory, "background": app.state.jobs_background}


def _categorization_work(session: Session, progress) -> dict:
    config = load_ai_config(session)
    provider = build_provider(config)
    return categorize.categorize_all(session, provider, progress)


def _start_categorization(session: Session, only_if_pending: bool = False) -> bool:
    """Starter AI-kategorisering i bakgrunnen hvis AI er satt opp."""
    if not load_ai_config(session).is_configured:
        return False
    if only_if_pending and not categorize.pending_merchants(session):
        return False
    return jobs.start("kategorisering", _categorization_work, **_job_args())


def _provider_for(session: Session):
    return build_provider(load_ai_config(session))


@app.get("/kategorier", response_class=HTMLResponse)
def categories_page(request: Request, q: str = "", usikre: str = "", session: Session = Depends(get_session)):
    cats = session.scalars(select(Category).order_by(Category.name)).all()
    rules_q = select(CategoryRule).order_by(CategoryRule.uncertain.desc(), CategoryRule.merchant)
    if q:
        rules_q = rules_q.where(CategoryRule.merchant.ilike(f"%{q.casefold()}%"))
    if usikre:
        rules_q = rules_q.where(CategoryRule.uncertain.is_(True))
    rules = session.scalars(rules_q.limit(300)).all()
    config = load_ai_config(session)
    return templates.TemplateResponse(request, "categories.html", {
        "categories": cats,
        "usage": categorize.category_usage(session),
        "rules": rules,
        "rule_count": session.scalar(select(func.count()).select_from(CategoryRule)),
        "uncertain_count": session.scalar(select(func.count()).select_from(CategoryRule)
                                          .where(CategoryRule.uncertain.is_(True))),
        "unchecked_count": len(quality.unchecked_rules(session)),
        "specific_count": len(quality.specific_categories(session)),
        "usikre": usikre,
        "natt": nightly.settings(session),
        "natt_job": jobs.status(nightly.JOB),
        "q": q,
        "summary": categorize.summary(session),
        "pending": len(categorize.pending_merchants(session)),
        "job": jobs.status("kategorisering"),
        "ai": config,
        "ai_label": PROVIDERS[config.provider].label if config.provider in PROVIDERS else config.provider,
    })


@app.post("/kategorier/kjor")
def categories_run(session: Session = Depends(get_session)):
    if not load_ai_config(session).is_configured:
        return _back("/kategorier", "Velg AI-leverandør og modell under Innstillinger først.", error=True)
    if not _start_categorization(session):
        return _back("/kategorier", "Kategoriseringen kjører allerede.")
    return _back("/kategorier", "AI-kategoriseringen er startet.")


@app.get("/api/kategorisering/status")
def categories_status(session: Session = Depends(get_session)):
    return JSONResponse({**categorize.summary(session), "job": jobs.status("kategorisering")})


@app.post("/kategorier/ny")
def category_create(navn: str = Form(...), type: str = Form("variabel"), session: Session = Depends(get_session)):
    try:
        cat = categorize.get_or_create_category(session, navn, type, created_by="manual")
    except ValueError as exc:
        return _back("/kategorier", str(exc), error=True)
    session.commit()
    return _back("/kategorier", f"Kategorien «{cat.name}» finnes nå.")


@app.post("/kategorier/nullstill")
def categories_reset(session: Session = Depends(get_session)):
    count = categorize.reset_ai(session)
    return _back("/kategorier", f"Fjernet {count} kategoriseringer gjort av AI-en. Dine egne rettinger er beholdt.")


def _quality_work(session: Session, progress) -> dict:
    result = quality.quality_check(session, _provider_for(session), progress)
    return {"merchants": result["checked"], "done": result["checked"], "changed": result["changed"],
            "uncertain": result["uncertain"], "merged": result.get("merged", []), "errors": result["errors"],
            "kind": "kvalitet"}


@app.post("/kategorier/kvalitet")
def categories_quality(session: Session = Depends(get_session)):
    if not load_ai_config(session).is_configured:
        return _back("/kategorier", "Velg AI-leverandør og modell under Innstillinger først.", error=True)
    if not jobs.start("kategorisering", _quality_work, **_job_args()):
        return _back("/kategorier", "AI-en jobber allerede med kategoriene.")
    return _back("/kategorier", "Kvalitetssikringen er startet.")


def _generalize_work(session: Session, progress) -> dict:
    result = quality.generalize(session, _provider_for(session), progress)
    return {"merchants": 0, "done": len(result["merged"]), "merged": result["merged"], "kept": result["kept"],
            "errors": result["errors"], "kind": "generell"}


@app.post("/kategorier/generelle")
def categories_generalize(session: Session = Depends(get_session)):
    if not load_ai_config(session).is_configured:
        return _back("/kategorier", "Velg AI-leverandør og modell under Innstillinger først.", error=True)
    if not jobs.start("kategorisering", _generalize_work, **_job_args()):
        return _back("/kategorier", "AI-en jobber allerede med kategoriene.")
    return _back("/kategorier", "AI-en samler nå de smale kategoriene i brede.")


@app.post("/kategorier/regel/ok")
def category_rule_ok(mottaker: str = Form(...), session: Session = Depends(get_session)):
    rule = session.get(CategoryRule, mottaker)
    if rule:
        rule.source, rule.checked, rule.uncertain, rule.note = "manual", True, False, None
        session.commit()
    return _back("/kategorier?usikre=1" if session.scalar(
        select(func.count()).select_from(CategoryRule).where(CategoryRule.uncertain.is_(True))) else "/kategorier",
        f"«{categorize.display_merchant(mottaker)}» er godkjent.")


@app.post("/kategorier/regel")
def category_rule_set(mottaker: str = Form(...), kategori: str = Form(""), session: Session = Depends(get_session)):
    rule = session.get(CategoryRule, mottaker)
    if kategori.isdigit() and session.get(Category, int(kategori)):
        categorize.set_rule(session, mottaker, session.get(Category, int(kategori)), "manual")
    elif rule:
        session.delete(rule)
    session.commit()
    categorize.apply_rules(session)
    return _back("/kategorier", f"Kategorien for «{categorize.display_merchant(mottaker)}» er lagret.")


@app.post("/kategorier/{category_id}")
def category_update(category_id: int, navn: str = Form(...), type: str = Form(""),
                    session: Session = Depends(get_session)):
    try:
        msg = categorize.rename_category(session, category_id, navn, type)
    except ValueError as exc:
        return _back("/kategorier", str(exc), error=True)
    return _back("/kategorier", msg)


@app.post("/kategorier/{category_id}/slett")
def category_delete(category_id: int, session: Session = Depends(get_session)):
    try:
        categorize.delete_category(session, category_id)
    except ValueError as exc:
        return _back("/kategorier", str(exc), error=True)
    return _back("/kategorier", "Kategorien er slettet. Transaksjonene er uten kategori til AI-en kjøres igjen.")


@app.post("/transaksjoner/{tx_id}/kategori")
def transaction_category(tx_id: int, kategori: str = Form(""), ny_kategori: str = Form(""),
                         omfang: str = Form("alle"), tilbake: str = Form("/transaksjoner"),
                         session: Session = Depends(get_session)):
    back = tilbake if tilbake.startswith("/") else "/transaksjoner"
    tx = session.get(Transaction, tx_id)
    if tx is None:
        return _back(back, "Fant ikke transaksjonen.", error=True)
    if tx.is_transfer:
        return _back(back, "Overføringer mellom egne kontoer får ikke kategori.", error=True)
    category = None
    try:
        if ny_kategori.strip():
            kind = "inntekt" if tx.amount > 0 else "variabel"
            category = categorize.get_or_create_category(session, ny_kategori, kind, created_by="manual")
        elif kategori.isdigit():
            category = session.get(Category, int(kategori))
    except ValueError as exc:
        return _back(back, str(exc), error=True)
    count = categorize.set_transaction_category(session, tx, category, "en" if omfang == "en" else "alle")
    name = category.name if category else "ingen kategori"
    if omfang == "en":
        msg = f"Transaksjonen har fått {name}."
    else:
        msg = f"Alle poster fra «{categorize.display_merchant(categorize.merchant_key(tx))}» har fått {name} ({count} endret)."
    sep = "&" if "?" in back else "?"
    from urllib.parse import urlencode

    return RedirectResponse(f"{back}{sep}{urlencode({'melding': msg})}#t{tx.id}", status_code=303)


# ---------- Analyse ----------

AI_TEXT_KEY = ai_analysis.AI_TEXT_KEY
AI_META_KEY = ai_analysis.AI_META_KEY
_analysis_bundle = ai_analysis.bundle


def _ai_analysis_work(session: Session, progress) -> dict:
    return ai_analysis.run(session, progress, build_provider(load_ai_config(session)))


@app.get("/analyse", response_class=HTMLResponse)
def analysis_page(request: Request, session: Session = Depends(get_session)):
    import json

    b = _analysis_bundle(session)
    data = b["data"]
    meta_row = session.get(AppSetting, AI_META_KEY)
    text_row = session.get(AppSetting, AI_TEXT_KEY)
    stats = b["stats"]
    months12 = analysis.available_months(data, 12)
    return templates.TemplateResponse(request, "analysis.html", {
        **b,
        "monthly": analysis.monthly_chart(data),
        "cat_chart": [{"id": s.id if s.id is not None else "ingen", "name": s.name, "monthly": round(s.monthly, 2),
                       "recent": round(s.recent, 2), "change": s.change} for s in stats],
        "period": (analysis.month_range(months12[0])[0], analysis.month_range(months12[-1])[1]) if months12 else None,
        "summary": categorize.summary(session),
        "ai": load_ai_config(session),
        "ai_text": text_row.value if text_row else None,
        "ai_meta": json.loads(meta_row.value) if meta_row and meta_row.value else None,
        "job": jobs.status("analyse"),
        "cat_job": jobs.status("kategorisering"),
        "area_labels": {**{k: v["label"] for k, v in analysis.AREAS.items()}, "gebyr": "Gebyrer"},
    })


@app.post("/analyse/ai")
def analysis_ai(session: Session = Depends(get_session)):
    if not load_ai_config(session).is_configured:
        return _back("/analyse", "Velg AI-leverandør og modell under Innstillinger først.", error=True)
    if not jobs.start("analyse", _ai_analysis_work, **_job_args()):
        return _back("/analyse", "AI-analysen kjører allerede.")
    return _back("/analyse", "AI-analysen er startet. Siden oppdateres når den er ferdig.")


@app.get("/api/analyse/status")
def analysis_status():
    return JSONResponse(jobs.status("analyse"))


# ---------- Budsjett ----------

@app.get("/budsjett", response_class=HTMLResponse)
def budget_page(request: Request, session: Session = Depends(get_session)):
    data = analysis.load(session)
    budget = analysis.budget_proposal(session, data)
    chart = [
        {"id": line.id if line.id is not None else "ingen", "name": line.name,
         "budget": float(line.budget if line.budget is not None else line.proposal), "spent": round(line.spent_now, 2)}
        for line in budget["lines"] if line.kind != "sparing"
    ]
    return templates.TemplateResponse(request, "budget.html", {"b": budget, "chart": chart,
                                                               "summary": categorize.summary(session)})


@app.post("/budsjett")
async def budget_save(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    amounts = {int(k.removeprefix("belop_")): str(v) for k, v in form.items()
               if k.startswith("belop_") and k.removeprefix("belop_").isdigit()}
    analysis.save_budget(session, amounts)
    return _back("/budsjett", "Budsjettet er lagret.")


@app.post("/budsjett/forslag")
def budget_use_proposal(session: Session = Depends(get_session)):
    data = analysis.load(session)
    proposal = analysis.budget_proposal(session, data)
    analysis.save_budget(session, {line.id: str(line.proposal) for line in proposal["lines"]
                                   if line.id is not None and line.proposal})
    return _back("/budsjett", "Budsjettforslaget er tatt i bruk. Du kan justere beløpene under.")


# ---------- Kveldsjobb ----------

@app.post("/innstillinger/natt")
def nightly_save(aktiv: str = Form(""), tid: str = Form(nightly.DEFAULT_TIME), session: Session = Depends(get_session)):
    error = nightly.save_settings(session, aktiv == "1", tid)
    if error:
        return _back("/innstillinger", error, error=True)
    return _back("/innstillinger", "Kveldsjobben er lagret." if aktiv == "1" else "Kveldsjobben er slått av.")


@app.post("/natt/kjor")
def nightly_run_now(session: Session = Depends(get_session)):
    if not load_ai_config(session).is_configured:
        return _back("/innstillinger", "Velg AI-leverandør og modell først.", error=True)
    if not nightly.start_job(session, _provider_for, **_job_args()):
        return _back("/innstillinger", "AI-en jobber allerede. Prøv igjen når den er ferdig.", error=True)
    return _back("/innstillinger", "Kveldsjobben er startet nå.")


@app.get("/api/natt/status")
def nightly_status(session: Session = Depends(get_session)):
    return JSONResponse({**nightly.settings(session), "job": jobs.status(nightly.JOB)})
