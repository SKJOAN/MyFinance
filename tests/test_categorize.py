from decimal import Decimal

from sqlalchemy import func, select

from app import categorize
from app.ai import AIError
from app.models import Category, CategoryRule, Transaction
from tests.helpers import FakeAI, build_household


def test_merchant_name_strips_noise():
    mn = categorize.merchant_name
    assert mn("VISA VARE *1234 15.11 NOK 245,00 REMA 1000 SOGNDAL") == "rema 1000 sogndal"
    assert mn("Nettgiro til: Fjordkraft AS Betal. dato: 15.11.2026") == "fjordkraft as"
    assert mn("  NETFLIX.COM ") == "netflix.com"
    assert mn("12345678901") != ""


def test_categorize_all_uses_rules_per_merchant(session):
    build_household(session, months=4)
    ai = FakeAI()
    result = categorize.categorize_all(session, ai, batch_size=3)
    assert result["failed"] == 0 and result["done"] == result["merchants"]
    names = {c.name for c in session.scalars(select(Category))}
    assert {"Dagligvarer", "Strøm", "Abonnementer", "Lønn"} <= names
    assert session.scalar(select(Category).where(Category.name == "Lønn")).kind == "inntekt"
    # Alle REMA-kjøp har samme mottaker og samme kategori
    rema = session.scalars(select(Transaction).where(Transaction.description.contains("REMA"))).all()
    assert len({t.category_id for t in rema}) == 1 and rema[0].category.name == "Dagligvarer"
    # Overføringer får ingen kategori
    transfer = session.scalar(select(Transaction).where(Transaction.is_transfer.is_(True)))
    assert transfer.category_id is None
    # Andre gang er alt kjent, AI-en spørres ikke
    calls = ai.calls
    categorize.categorize_all(session, ai)
    assert ai.calls == calls
    assert categorize.summary(session)["pending"] == 0


def test_manual_correction_wins_over_ai(session):
    build_household(session, months=3)
    ai = FakeAI()
    categorize.categorize_all(session, ai)
    tx = session.scalar(select(Transaction).where(Transaction.description == "HBO Max"))
    film = categorize.get_or_create_category(session, "Film og TV", "fast", created_by="manual")
    categorize.set_transaction_category(session, tx, film, "alle")
    hbo = session.scalars(select(Transaction).where(Transaction.description == "HBO Max")).all()
    assert all(t.category_id == film.id for t in hbo)
    assert session.get(CategoryRule, "ut:hbo max").source == "manual"
    # Nullstilling av AI-kategorier beholder rettingen
    categorize.reset_ai(session)
    assert session.get(CategoryRule, "ut:hbo max").category_id == film.id
    assert session.scalar(select(func.count()).select_from(CategoryRule).where(CategoryRule.source == "ai")) == 0
    # Enkeltretting gjelder bare én post
    one = hbo[0]
    categorize.set_transaction_category(session, one, None, "en")
    assert one.category_id is None and one.category_source == "manual"
    categorize.apply_rules(session)
    assert one.category_id is None


def test_rename_merges_categories(session):
    a = categorize.get_or_create_category(session, "Mat", "variabel")
    b = categorize.get_or_create_category(session, "Dagligvarer", "variabel")
    session.add(CategoryRule(merchant="ut:rema", category_id=a.id, source="ai"))
    session.commit()
    msg = categorize.rename_category(session, a.id, "dagligvarer")
    assert "slått sammen" in msg
    assert session.get(CategoryRule, "ut:rema").category_id == b.id
    assert session.get(Category, a.id) is None


def test_parse_json_variants():
    assert categorize.parse_json('{"a": 1}') == {"a": 1}
    assert categorize.parse_json('Svar: ```json\n{"a": 2}\n```') == {"a": 2}
    try:
        categorize.parse_json("ingen json her")
    except AIError:
        pass
    else:
        raise AssertionError


def test_failing_ai_stops_without_crash(session):
    build_household(session, months=2)

    class Down(FakeAI):
        def complete(self, *a, **k):
            raise AIError("Får ikke kontakt med Ollama")

    down = Down()
    result = categorize.categorize_all(session, down, batch_size=2)
    assert result["done"] == 0 and "kontakt" in result["errors"][0]
    assert result["failed"] == result["merchants"] and down.calls == 0  # stoppet etter første bunke


def test_bad_answers_are_retried_in_smaller_batches(session):
    build_household(session, months=2)

    class Flaky(FakeAI):
        def complete(self, prompt, system=None, **k):
            self.calls += 1
            if prompt.count(" mottaker ") > 4:
                return "Beklager, det ble for mye"  # store bunker feiler
            return "<think>{tenker}</think>" + super().complete(prompt, system, **k)

    flaky = Flaky()
    result = categorize.categorize_all(session, flaky, batch_size=20)
    assert result["done"] == result["merchants"] and result["failed"] == 0


def test_garbage_answers_give_readable_error(session):
    build_household(session, months=2)

    class Garbage(FakeAI):
        def complete(self, *a, **k):
            return "Jeg vet ikke"

    result = categorize.categorize_all(session, Garbage(), batch_size=3)
    assert result["done"] == 0
    assert "ikke JSON" in result["errors"][0] and "Jeg vet ikke" in result["errors"][0]


def test_timeout_message():
    import httpx

    from app.ai import AIConfig, build_provider

    def handler(req):
        raise httpx.ReadTimeout("timed out", request=req)

    p = build_provider(AIConfig(provider="ollama", model="m", ollama_url="http://ollama:11434"),
                       client=httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        p.complete("hei")
    except AIError as exc:
        assert "svarte ikke innen" in str(exc) and "mindre modell" in str(exc)
    else:
        raise AssertionError


def test_web_category_flow(session, run_jobs, monkeypatch):
    from app import main
    from tests.test_web import make_client

    build_household(session, months=3)
    monkeypatch.setattr(main, "build_provider", lambda config, *a, **k: FakeAI())
    client = make_client(session)
    r = client.post("/kategorier/kjor", follow_redirects=False)
    assert "Innstillinger" in r.headers["location"]  # ingen modell valgt ennå
    client.post("/innstillinger", data={"provider": "ollama", "model": "qwen", "ollama_url": "http://x"})
    r = client.post("/kategorier/kjor")
    assert r.status_code == 200
    r = client.get("/kategorier")
    assert "Dagligvarer" in r.text and "rema 1000 sogndal" in r.text
    assert client.get("/api/kategorisering/status").json()["pending"] == 0
    # Retting fra transaksjonslisten
    tx = session.scalar(select(Transaction).where(Transaction.description == "Spotify AB"))
    r = client.post(f"/transaksjoner/{tx.id}/kategori", data={"ny_kategori": "Musikk", "tilbake": "/transaksjoner?q=spotify"})
    assert r.status_code == 200 and "Musikk" in r.text
    assert tx.category.name == "Musikk"
    r = client.get("/transaksjoner?kategori=%d" % tx.category_id)
    assert "3 transaksjoner" in r.text


def test_error_is_shown_on_page(session, run_jobs, monkeypatch):
    from app import main
    from tests.test_web import make_client

    build_household(session, months=2)

    class Down(FakeAI):
        def complete(self, *a, **k):
            raise AIError("Ollama (lokal) svarte ikke innen 600 sekunder (tidsavbrudd).")

    monkeypatch.setattr(main, "build_provider", lambda config, *a, **k: Down())
    client = make_client(session)
    client.post("/innstillinger", data={"provider": "ollama", "model": "qwen", "ollama_url": "http://x"})
    client.post("/kategorier/kjor")
    r = client.get("/kategorier")
    assert "AI-kategoriseringen feilet" in r.text and "svarte ikke innen 600 sekunder" in r.text
    assert "Siste AI-kategorisering feilet" in client.get("/analyse").text
