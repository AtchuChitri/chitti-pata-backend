from collections.abc import AsyncIterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings

# libpq-style query params that asyncpg does not understand.
_LIBPQ_ONLY_PARAMS = {"sslmode", "channel_binding"}


def _prepare_url(raw_url: str) -> tuple[str, dict]:
    """Accept a URL as copied from Neon and make it work with SQLAlchemy + asyncpg.

    - postgres:// / postgresql:// -> postgresql+asyncpg://
    - drops sslmode / channel_binding (asyncpg rejects them) and enables SSL via connect_args
    """
    raw_url = raw_url.strip()
    if raw_url.startswith("psql"):  # Neon's "copy" box gives: psql 'postgresql://...'
        raw_url = raw_url[4:].strip()
    raw_url = raw_url.strip("'\"").strip()
    parts = urlsplit(raw_url)
    scheme = parts.scheme
    if scheme in ("postgres", "postgresql"):
        scheme = "postgresql+asyncpg"

    query = parse_qsl(parts.query, keep_blank_values=True)
    sslmode = next((v for k, v in query if k == "sslmode"), None)
    query = [(k, v) for k, v in query if k not in _LIBPQ_ONLY_PARAMS]

    host = parts.hostname or ""
    is_local = host in ("localhost", "127.0.0.1", "::1")
    needs_ssl = sslmode not in (None, "disable") or (sslmode is None and not is_local)

    url = urlunsplit((scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return url, ({"ssl": True} if needs_ssl else {})


_url, _connect_args = _prepare_url(get_settings().DATABASE_URL)

# pool_pre_ping + pool_recycle: Neon suspends idle computes and drops idle connections.
engine = create_async_engine(
    _url,
    connect_args=_connect_args,
    pool_pre_ping=True,
    pool_recycle=300,
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_db() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
