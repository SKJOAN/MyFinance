import os

os.environ.setdefault("DATABASE_URL", "sqlite://")

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402

from app.db import init_db  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def sample_csv() -> bytes:
    return (FIXTURES / "sparebank1_eksempel.csv").read_bytes()


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    init_db(engine)
    s = sessionmaker(bind=engine, expire_on_commit=False)()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def no_background_jobs(monkeypatch):
    """Bakgrunnsjobber (AI) startes ikke av seg selv i testene. Tester som trenger dem
    kjører jobben synkront med run_jobs-fiksturen."""
    from app import jobs

    real_start = jobs.start
    monkeypatch.setattr(jobs, "start", lambda *a, **k: False)
    return real_start


@pytest.fixture
def run_jobs(monkeypatch, session, no_background_jobs):
    from app import jobs
    from app.main import app

    jobs._status.clear()
    monkeypatch.setattr(app.state, "job_session_factory", lambda: session, raising=False)
    monkeypatch.setattr(app.state, "jobs_background", False, raising=False)
    monkeypatch.setattr(jobs, "start", no_background_jobs)
    yield
    jobs._status.clear()
