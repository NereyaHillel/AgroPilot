import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import boto3
import pytest
import sqlalchemy
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from support import database_from_url

from db import Conn, connect_url, get_db, sqlalchemy_url
from main import app
from seed_registry_pg import SCHEMA_AND_SEED, TABLES, seed

SERVICE_DIR = Path(__file__).resolve().parents[1]
IN_MEMORY = "sqlite:///:memory:"
# Read at import, before _no_env_file_database replaces it. A .env file is not consulted.
SESSION_DATABASE_URL = os.environ.get("DATABASE_URL") or IN_MEMORY


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    on_postgres = bool(os.environ.get("TEST_DATABASE_URL"))
    skip_sqlite = pytest.mark.skip(reason="TEST_DATABASE_URL is set")
    skip_postgres = pytest.mark.skip(reason="TEST_DATABASE_URL is not set")
    for item in items:
        if on_postgres and "sqlite_only" in item.keywords:
            item.add_marker(skip_sqlite)
        if not on_postgres and "postgres_only" in item.keywords:
            item.add_marker(skip_postgres)


@pytest.fixture(autouse=True)
def _no_env_file_database(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A set DATABASE_URL wins over .env, so no test can reach the database a .env file names.
    # The file does not exist, so a test that uses it by mistake gets a 503, not real data.
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'no-database.db'}")


@pytest.fixture(autouse=True)
def _no_real_aws(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # No test can reach a real bucket, even on a laptop with ~/.aws/credentials or a role:
    # no keys, no profile, no config file (it could name an endpoint moto does not intercept),
    # no instance metadata. Outside moto any S3 call fails with NoCredentialsError, offline.
    for name in [name for name in os.environ if name.startswith("AWS_")]:
        monkeypatch.delenv(name)
    missing = str(tmp_path / "no-aws-file")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", missing)
    monkeypatch.setenv("AWS_CONFIG_FILE", missing)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    # A set variable wins over .env, so .env cannot name the real bucket either.
    monkeypatch.setenv("AWS_S3_BUCKET", "")
    monkeypatch.setenv("AWS_REGION", "")
    # boto3.client() reuses one default session, which caches the first credentials it finds.
    # Without a fresh one per test, keys a test set (say for a dead endpoint) would sign the
    # next test's requests and send them to real AWS.
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)


@pytest.fixture(autouse=True)
def _restore_dependencies() -> Iterator[None]:
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def seeded_db(tmp_path: Path) -> Path:
    # A fresh seed per test, so nothing ever writes to the real registry.db.
    path = tmp_path / "registry.db"
    subprocess.run(
        ["bash", str(SERVICE_DIR / "seed_registry.sh"), str(path)],
        check=True,
        capture_output=True,
    )
    return path


@pytest.fixture
def db_url(request: pytest.FixtureRequest) -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        return f"sqlite:///{request.getfixturevalue('seeded_db')}"
    # Only ever drop tables in the test database, never the one DATABASE_URL names.
    name = sqlalchemy.engine.make_url(url).database
    assert "test" in name, f"refusing to drop tables in {name!r}"
    engine = sqlalchemy.create_engine(sqlalchemy_url(url))
    with engine.begin() as conn:
        conn.exec_driver_sql(f"DROP TABLE IF EXISTS {', '.join(TABLES)} CASCADE")
        seed(conn)
    engine.dispose()
    return url


def _connect_for_session(url: str) -> Conn:
    if url != IN_MEMORY:
        # The fixture drops tables, so never accept a development or production database.
        name = Path(sqlalchemy.engine.make_url(url).database or "").name
        assert "test" in name, f"refusing to drop tables in {name!r}"
        return connect_url(url)
    # db.connect_url only opens existing files, so repeat its SQLite settings here.
    engine = sqlalchemy.create_engine(
        "sqlite://", poolclass=StaticPool, isolation_level="AUTOCOMMIT"
    )
    conn = engine.connect()
    conn.exec_driver_sql("PRAGMA foreign_keys = ON")
    return conn


def _drop_tables(conn: Conn) -> None:
    for table in TABLES:
        conn.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")


@pytest.fixture
def session() -> Iterator[Conn]:
    """A connection to a database with empty tables: repository.py takes a Connection, not a Session."""
    conn = _connect_for_session(SESSION_DATABASE_URL)
    try:
        _drop_tables(conn)
        schema = SCHEMA_AND_SEED.partition("INSERT INTO")[0]
        for statement in filter(str.strip, schema.split(";")):
            conn.exec_driver_sql(statement)
        yield conn
        _drop_tables(conn)
    finally:
        conn.close()
        conn.engine.dispose()


@pytest.fixture
def client(db_url: str) -> TestClient:
    app.dependency_overrides[get_db] = database_from_url(db_url)
    return TestClient(app)
