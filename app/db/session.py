from contextlib import contextmanager
import ssl
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine, make_url
from sqlmodel import Session, create_engine

from app.core.config import settings

# Read queries are cancelled after this long, so a slow query can't hang a worker
READ_STATEMENT_TIMEOUT_MS = 15_000

# Project root: relative SSL CA paths in .env are resolved against this
BASE_DIR = Path(__file__).resolve().parents[2]


def _resolve_ssl_ca(ssl_ca: str | None, setting: str) -> str | None:
    """Resolve a relative CA path against the project root and check that it exists."""
    if not ssl_ca:
        return None
    path = Path(ssl_ca).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    if not path.is_file():
        raise FileNotFoundError(
            f"{setting} points to a CA bundle that does not exist: {path}. "
            "Download it from https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem "
            "or fix the path in .env (relative paths are resolved from the project root)."
        )
    return str(path)


def _pg_ssl_context(ssl_ca: str | None) -> ssl.SSLContext:
    """SSL is always on for PostgreSQL (AWS RDS requires it)."""
    if ssl_ca:
        # Verify the server certificate and hostname against the CA bundle
        return ssl.create_default_context(cafile=ssl_ca)
    # No CA bundle configured: still encrypted, but the certificate is not verified
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def make_engine(
    url: str, ssl_ca: str | None = None, read_only: bool = False, ssl_ca_setting: str = "SSL CA"
) -> Engine:
    ssl_ca = _resolve_ssl_ca(ssl_ca, ssl_ca_setting)
    parsed = make_url(url)
    backend = parsed.get_backend_name()  # "mysql", "postgresql" or "sqlite"
    driver = parsed.get_driver_name()    # e.g. "pymysql", "pg8000"
    connect_args: dict = {}

    if backend == "mysql":
        if ssl_ca:
            connect_args["ssl"] = {"ca": ssl_ca}
    elif backend == "postgresql" and driver == "pg8000":
        connect_args["ssl_context"] = _pg_ssl_context(ssl_ca)
    elif backend == "postgresql":
        # Other drivers (only via a READ_DATABASE_URL override): previous behaviour
        if ssl_ca:
            connect_args.update(sslmode="verify-full", sslrootcert=ssl_ca)
        if read_only:
            # PostgreSQL itself rejects INSERT/UPDATE/DELETE/CREATE on these connections
            connect_args["options"] = (
                "-c default_transaction_read_only=on"
                f" -c statement_timeout={READ_STATEMENT_TIMEOUT_MS}"
            )

    kwargs = {"echo": settings.DEBUG, "connect_args": connect_args}
    if backend != "sqlite":
        kwargs.update(
            pool_size=5,
            max_overflow=10,
            pool_pre_ping=True,   # test connection before use (handles dropped RDS connections)
            pool_recycle=1800,    # recycle every 30 min, before the server drops idle connections
        )
    engine = create_engine(url, **kwargs)

    if read_only and backend == "mysql":
        # MySQL equivalent: put every new connection in READ ONLY mode
        @event.listens_for(engine, "connect")
        def _set_read_only(dbapi_conn, _):
            with dbapi_conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION READ ONLY")

    if read_only and backend == "postgresql" and driver == "pg8000":
        # PostgreSQL itself rejects INSERT/UPDATE/DELETE/CREATE on these connections
        @event.listens_for(engine, "connect")
        def _set_pg_read_only(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            try:
                cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
                cur.execute(f"SET statement_timeout = {int(READ_STATEMENT_TIMEOUT_MS)}")
            finally:
                cur.close()
            # SET is transactional in PostgreSQL: commit so a later rollback can't undo them
            dbapi_conn.commit()

    return engine


# ── Primary database: MySQL (read + write) ──
engine = make_engine(settings.sqlalchemy_url, settings.DB_SSL_CA, ssl_ca_setting="DB_SSL_CA")

# ── Read-only database: PostgreSQL (None if not configured in .env) ──
read_engine = (
    make_engine(
        settings.read_sqlalchemy_url,
        settings.READ_DB_SSL_CA,
        read_only=True,
        ssl_ca_setting="READ_DB_SSL_CA",
    )
    if settings.read_db_enabled
    else None
)


@contextmanager
def read_connection() -> Iterator[Connection]:
    """A connection to the read-only workflow database. In a GET request: the request's own one,
    opened (and pinged) once and closed when the request ends, instead of a pool checkout, ping and
    rollback for every query; an error rolls it back, so the next query starts clean. Elsewhere
    (writes, scripts, background refreshes): a new connection, as before."""
    from app.core import request_memo

    if read_engine is None:
        raise RuntimeError("Read database is not configured")
    if not request_memo.active():
        with read_engine.connect() as conn:
            yield conn
        return

    def open_connection() -> Connection:
        conn = read_engine.connect()
        request_memo.on_end(conn.close)
        return conn

    conn = request_memo.get(("read_connection",), open_connection)
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise


def get_db() -> Generator[Session, None, None]:
    """Session for the primary (MySQL) database."""
    with Session(engine) as session:
        yield session


def get_read_db() -> Generator[Session, None, None]:
    """Session for the read-only (PostgreSQL) database."""
    if read_engine is None:
        raise HTTPException(503, "Read database is not configured (set READ_DB_HOST in .env)")
    with Session(read_engine) as session:
        yield session


def current_database(conn: Connection) -> str | None:
    sql = "SELECT current_database()" if conn.dialect.name == "postgresql" else "SELECT DATABASE()"
    return conn.exec_driver_sql(sql).scalar()


def is_read_only(conn: Connection) -> bool:
    """True if the current session is read-only (PostgreSQL, MySQL 5.7/8 or MariaDB)."""
    if conn.dialect.name == "postgresql":
        return conn.exec_driver_sql("SHOW transaction_read_only").scalar() == "on"
    for var in ("@@session.transaction_read_only", "@@session.tx_read_only"):
        try:
            return bool(conn.exec_driver_sql(f"SELECT {var}").scalar())
        except Exception:
            conn.rollback()
    return False