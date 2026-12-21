from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str):
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs = {"connect_args": {"check_same_thread": False}}
    return create_engine(url, **kwargs)


engine = make_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def get_session():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


# Kolonner lagt til etter at tabellen først ble laget. create_all lager bare nye
# tabeller, så disse legges til her hvis de mangler (enkel migrering).
ADDED_COLUMNS = [
    ("accounts", "account_number", "VARCHAR(11)"),
    ("transactions", "is_transfer", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("accounts", "kind", "VARCHAR(20) NOT NULL DEFAULT 'bank'"),
    ("categories", "kind", "VARCHAR(20) NOT NULL DEFAULT 'variabel'"),
    ("category_rules", "checked", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("category_rules", "uncertain", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("category_rules", "note", "VARCHAR(300)"),
]


def init_db(bind=None) -> None:
    from sqlalchemy import inspect, text

    from . import models  # noqa: F401  (registrerer tabellene)

    bind = bind or engine
    Base.metadata.create_all(bind=bind)
    inspector = inspect(bind)
    with bind.begin() as conn:
        for table, column, ddl in ADDED_COLUMNS:
            if column not in {c["name"] for c in inspector.get_columns(table)}:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
