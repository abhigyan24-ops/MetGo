"""
PostgreSQL / TimescaleDB session management via SQLAlchemy.
"""

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from tenacity import retry, stop_after_attempt, wait_fixed
import logging

from app.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

# Used by the hosted demo when its Postgres database is missing. The app seeds
# itself on startup, so an empty file is enough to run the full demo.
DEMO_DATABASE_URL = "sqlite:///./metgo-demo.db"  # recreated on each deploy


def with_driver(url: str) -> str:
    """Hosts hand out postgres:// or postgresql:// URLs. Name the driver we install."""
    scheme, rest = url.split("://", 1)
    return f"postgresql+psycopg2://{rest}" if scheme in ("postgres", "postgresql") else url


def build_engine(url: str):
    echo = settings.app_env == "development"
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False}, echo=echo)
    return create_engine(with_driver(url), pool_pre_ping=True, pool_size=10, max_overflow=20, echo=echo)


def choose_engine():
    """Use the configured database. Only the hosted demo may fall back to SQLite."""
    configured = build_engine(settings.database_url)
    if settings.deployment_mode != "render" or settings.database_url.startswith("sqlite"):
        return configured
    try:
        with configured.connect() as conn:
            conn.execute(text("SELECT 1"))
        return configured
    except OperationalError as exc:
        logger.error("Postgres is unreachable, so the demo is using SQLite: %s", exc)
        configured.dispose()
        return build_engine(DEMO_DATABASE_URL)


engine = choose_engine()

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


class Base(DeclarativeBase):
    """Shared declarative base for all SQLAlchemy models."""
    pass


def get_db():
    """
    FastAPI dependency that yields a database session and guarantees cleanup.

    Usage:
        @router.get("/items")
        def list_items(db: Session = Depends(get_db)):
            ...
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@retry(stop=stop_after_attempt(5), wait=wait_fixed(2))
def check_db_connection() -> None:
    """Verify the database is reachable — used at startup."""
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    logger.info("PostgreSQL connection OK")


def create_timescale_hypertables(conn) -> None:
    """
    Convert time-series tables to TimescaleDB hypertables after creation.
    Safe to call multiple times (IF NOT EXISTS guard).
    TimescaleDB is the free Community Edition run via Docker.
    """
    hypertable_statements = [
        # Mileage snapshots — one row per train per day
        """
        SELECT create_hypertable(
            'mileage_snapshots', 'recorded_at',
            if_not_exists => TRUE
        );
        """,
        # Fitness cert countdown events
        """
        SELECT create_hypertable(
            'cert_events', 'event_at',
            if_not_exists => TRUE
        );
        """,
    ]
    for stmt in hypertable_statements:
        try:
            conn.execute(text(stmt))
            conn.commit()
        except Exception as exc:
            # Non-fatal: TimescaleDB extension may not be loaded yet
            logger.warning("Hypertable creation skipped: %s", exc)
