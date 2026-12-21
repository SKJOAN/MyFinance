from fastapi.testclient import TestClient

from app.db import get_session
from app.main import app


def make_client(session):
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def test_upload_and_list(session, sample_csv):
    client = make_client(session)
    r = client.post("/import", files={"files": ("x.csv", sample_csv, "text/csv")})
    assert r.status_code == 200
    assert "8 nye, 0 fantes fra før" in r.text
    r = client.get("/transaksjoner?q=matbutikk")
    assert r.status_code == 200
    assert "2 transaksjoner" in r.text
    r = client.get("/")
    assert r.status_code == 200
    assert "2026-11" in r.text


def test_upload_bad_file(session):
    client = make_client(session)
    r = client.post("/import", files={"files": ("x.csv", b"foo;bar\n1;2\n", "text/csv")})
    assert r.status_code == 400
    assert "Uventede kolonner" in r.text


def test_settings_page_saves_and_keeps_key(session, monkeypatch):
    from app.ai import load_ai_config

    client = make_client(session)
    r = client.get("/innstillinger")
    assert r.status_code == 200
    r = client.post("/innstillinger", data={"provider": "anthropic", "model": "claude-x", "anthropic_api_key": "sk-ant-123456789"})
    assert r.status_code == 200
    assert "…6789" in r.text
    # Tomt felt beholder nøkkelen
    client.post("/innstillinger", data={"provider": "anthropic", "model": "claude-y"})
    cfg = load_ai_config(session)
    assert cfg.anthropic_api_key == "sk-ant-123456789" and cfg.model == "claude-y"
    # Sletting
    client.post("/innstillinger", data={"provider": "ollama", "model": "m", "slett_nokler": "anthropic"})
    assert load_ai_config(session).anthropic_api_key == ""


def test_dashboard_chart_data(session, sample_csv):
    client = make_client(session)
    client.post("/import", files={"files": ("x.csv", sample_csv, "text/csv")})
    r = client.get("/")
    assert 'id="monthChart"' in r.text
    assert '"month": "2026-11"' in r.text


def test_name_account_numbers(session):
    client = make_client(session)
    csv = b"Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n02.01.2026;Til:12345678901;;;-100;;\n03.01.2026;Butikk;;;-5;;\n"
    r = client.post("/import", files={"files": ("x.csv", csv, "text/csv")})
    assert "uten navn" not in r.text
    r = client.get("/kontonumre")
    assert "1234.56.78901" in r.text
    r = client.post("/kontonumre", data={"navn_12345678901": "Sparekonto"})
    assert "Navnene er lagret" in r.text
    r = client.get("/transaksjoner")
    assert ">Sparekonto</span>" in r.text
    r = client.get("/transaksjoner?q=spare")
    assert "1 transaksjoner" in r.text


def test_import_does_not_ask_for_name_and_rename_after(session, sample_csv):
    client = make_client(session)
    r = client.get("/import")
    assert 'name="account' not in r.text
    client.post("/import", files={"files": ("x.csv", sample_csv, "text/csv")})
    r = client.get("/kontonumre")
    assert 'value="Brukskonto"' in r.text
    r = client.post("/kontonumre", data={"konto_1": "Lønnskonto"})
    assert r.status_code == 200
    r = client.get("/transaksjoner")
    assert "Lønnskonto" in r.text
    # Ny import havner på samme konto
    r = client.post("/import", files={"files": ("x.csv", sample_csv, "text/csv")})
    assert "0 nye, 8 fantes fra før → Lønnskonto" in r.text
    r = client.post("/kontonumre", data={"konto_1": ""})
    assert r.status_code == 400


HEADER = "Dato;Omtale;Rentedato;Inn;Ut;Til konto;Fra konto\n"


def test_bulk_import_several_files(session, sample_csv):
    client = make_client(session)
    other = (HEADER + "05.01.2026;Annen konto;;;-10;;\n").encode()
    bad = b"foo;bar\n"
    r = client.post(
        "/import",
        data={"target_1": "ny"},
        files=[
            ("files", ("a.csv", sample_csv, "text/csv")),
            ("files", ("b.csv", other, "text/csv")),
            ("files", ("c.csv", bad, "text/csv")),
        ],
    )
    assert r.status_code == 200
    assert "a.csv: 8 nye" in r.text and "→ Brukskonto" in r.text
    assert "b.csv: 1 nye" in r.text and "→ Konto 2" in r.text and "ny konto" in r.text
    assert "c.csv: Uventede kolonner" in r.text


def test_auto_matches_account_by_overlap(session):
    client = make_client(session)
    a1 = (HEADER + "01.01.2026;Butikk;;;-10;;\n").encode()
    b1 = (HEADER + "01.01.2026;Strøm;;;-500;;\n").encode()
    client.post("/import", files=[("files", ("a1.csv", a1, "text/csv"))])
    client.post("/import", data={"target_0": "ny"}, files=[("files", ("b1.csv", b1, "text/csv"))])
    # Nye eksporter som overlapper hver sin konto, lastet opp samtidig
    a2 = (HEADER + "02.01.2026;Butikk;;;-20;;\n01.01.2026;Butikk;;;-10;;\n").encode()
    b2 = (HEADER + "02.01.2026;Strøm;;;-600;;\n01.01.2026;Strøm;;;-500;;\n").encode()
    r = client.post("/import", files=[("files", ("a2.csv", a2, "text/csv")), ("files", ("b2.csv", b2, "text/csv"))])
    assert "a2.csv: 1 nye, 1 fantes fra før → Brukskonto" in r.text
    assert "b2.csv: 1 nye, 1 fantes fra før → Konto 2" in r.text


def test_version_shown(session):
    client = make_client(session)
    assert "versjon" in client.get("/import").text
    assert "version" in client.get("/api/health").json()
