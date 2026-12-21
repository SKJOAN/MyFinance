"""Datamodell.

Kategorier lages av AI-en (eller brukeren). En CategoryRule knytter en mottaker
(normalisert omtale) til en kategori, slik at hver mottaker bare må vurderes én gang.
"""
import datetime as dt
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    # Kontonummeret fila er eksportert fra. Finnes ikke i Sparebank 1-eksporten,
    # så det utledes fra overføringer mellom kontoene eller settes av brukeren.
    account_number: Mapped[str | None] = mapped_column(String(11))
    # "bank" for vanlige kontoer, "kredittkort" for kort. Kortkjøp er de reelle
    # utgiftene; innbetalinger til kortet er overføringer.
    kind: Mapped[str] = mapped_column(String(20), default="bank", server_default="bank")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())

    @property
    def is_card(self) -> bool:
        return self.kind == "kredittkort"


class AppSetting(Base):
    """Enkle nøkkel/verdi-innstillinger som redigeres i appen (f.eks. AI-oppsett)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


class AccountAlias(Base):
    """Navn brukeren har gitt et kontonummer (f.eks. "Sparekonto barn")."""

    __tablename__ = "account_aliases"

    account_number: Mapped[str] = mapped_column(String(11), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))


class TransferRule(Base):
    """Regel som gjør at poster regnes som overføring mellom egne kontoer.

    kind="tekst": omtalen er lik value (uten forskjell på store/små bokstaver),
    f.eks. «Pia Askevold Skjørten» når hun overfører fra sin egen konto.
    kind="konto": posten nevner kontonummeret value, f.eks. en sparekonto som ikke er importert.
    """

    __tablename__ = "transfer_rules"
    __table_args__ = (UniqueConstraint("kind", "value", name="uq_transfer_rule"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))
    value: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
    # "ai" eller "manual"
    created_by: Mapped[str] = mapped_column(String(20), default="manual")
    # Type kategori: "inntekt", "fast" (faste utgifter), "variabel" eller "sparing".
    # Brukes til budsjettforslag og til å skille inntekter fra utgifter.
    kind: Mapped[str] = mapped_column(String(20), default="variabel", server_default="variabel")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())


class CategoryRule(Base):
    """Mottaker -> kategori. Gjenbrukes for nye transaksjoner fra samme mottaker.

    source="ai" kan overskrives når AI-en kjøres på nytt, "manual" er rettet av brukeren
    og vinner alltid.
    """

    __tablename__ = "category_rules"

    merchant: Mapped[str] = mapped_column(String(200), primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    source: Mapped[str] = mapped_column(String(20), default="ai")
    # Kvalitetssikring: AI-en har kontrollert regelen på nytt, og eventuelt flagget den
    # som usikker med en kommentar (note) som brukeren kan se på Kategorier-siden.
    checked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    uncertain: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    note: Mapped[str | None] = mapped_column(String(300))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    category: Mapped[Category] = relationship()


class Budget(Base):
    """Månedsbudsjett per kategori, satt av brukeren (gjerne fra forslaget)."""

    __tablename__ = "budgets"

    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"), primary_key=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))


class ImportBatch(Base):
    __tablename__ = "import_batches"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    filename: Mapped[str] = mapped_column(String(255))
    imported_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    rows_total: Mapped[int] = mapped_column(Integer, default=0)
    rows_inserted: Mapped[int] = mapped_column(Integer, default=0)
    rows_skipped: Mapped[int] = mapped_column(Integer, default=0)

    account: Mapped[Account] = relationship()


class DeletedDuplicate(Base):
    """En post brukeren har slettet som duplikat. Importen hopper over den neste gang."""

    __tablename__ = "deleted_duplicates"
    __table_args__ = (UniqueConstraint("account_id", "dedupe_key", "occurrence", name="uq_deleted_dup"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    dedupe_key: Mapped[str] = mapped_column(String(64))
    occurrence: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        # Samme transaksjon kan forekomme flere ganger samme dag (f.eks. to like
        # overføringer). "occurrence" nummererer like rader innen én fil, slik at
        # ekte duplikater beholdes mens overlappende eksporter ikke dobbeltføres.
        UniqueConstraint("account_id", "dedupe_key", "occurrence", name="uq_tx_dedupe"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    import_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"))
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    interest_date: Mapped[dt.date | None] = mapped_column(Date)
    description: Mapped[str] = mapped_column(String(500))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    to_account: Mapped[str | None] = mapped_column(String(50))
    from_account: Mapped[str | None] = mapped_column(String(50))
    dedupe_key: Mapped[str] = mapped_column(String(64))
    occurrence: Mapped[int] = mapped_column(Integer, default=1)

    # Overføring mellom egne kontoer. Holdes utenfor inntekter og utgifter,
    # ellers telles samme penger både som utgift på én konto og inntekt på en annen.
    is_transfer: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    # Kategori, satt av AI ("ai"), via mottakerregel eller rettet av brukeren ("manual")
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), index=True)
    category_source: Mapped[str | None] = mapped_column(String(20))  # "ai" / "manual"

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())

    account: Mapped[Account] = relationship()
    category: Mapped[Category | None] = relationship()
