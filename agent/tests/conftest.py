"""Fixtures: a throwaway Postgres (Docker, same image as ops-db) with a fresh database per test.

Set AGENT_TEST_DATABASE_URL to use an existing server instead (it must allow CREATE DATABASE).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from agent.store import Store

IMAGE = "postgres:18.7-alpine3.23"


@pytest.fixture(scope="session")
def pg_server() -> Iterator[str]:
    url = os.environ.get("AGENT_TEST_DATABASE_URL")
    if url:
        yield url
        return
    if not shutil.which("docker"):
        pytest.skip("needs Docker (or AGENT_TEST_DATABASE_URL)")
    name = f"agent-test-pg-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_PASSWORD=test",
            "-p",
            "127.0.0.1::5432",
            IMAGE,
        ],
        check=True,
        capture_output=True,
    )
    try:
        port = (
            subprocess.run(
                ["docker", "port", name, "5432/tcp"], check=True, capture_output=True, text=True
            )
            .stdout.split(":")[-1]
            .strip()
        )
        url = f"postgresql://postgres:test@127.0.0.1:{port}/postgres"
        deadline = time.time() + 60
        while True:
            try:
                with psycopg.connect(url, connect_timeout=2) as conn:
                    conn.execute("select 1")
                break
            except psycopg.OperationalError:
                if time.time() > deadline:
                    raise
                time.sleep(0.5)
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.fixture
def db_url(pg_server: str) -> Iterator[str]:
    """A fresh database for one test."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(pg_server, autocommit=True) as conn:
        conn.execute(f"create database {name}")
    yield pg_server.rsplit("/", 1)[0] + f"/{name}"
    with psycopg.connect(pg_server, autocommit=True) as conn:
        conn.execute(f"drop database {name} with (force)")


class Harness:
    """Pools, store and checkpointers on one test database (use inside asyncio.run)."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.pools: list[AsyncConnectionPool] = []
        self.store: Store | None = None

    async def __aenter__(self) -> Harness:
        pool = AsyncConnectionPool(self.url, min_size=1, max_size=4, open=False)
        await pool.open(wait=True)
        self.pools.append(pool)
        self.store = Store(pool)
        await self.store.migrate()
        return self

    async def saver(self) -> AsyncPostgresSaver:
        """A new checkpointer with its own pool (a second one = a restarted orchestrator)."""
        pool = AsyncConnectionPool(
            self.url,
            min_size=1,
            max_size=4,
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        )
        await pool.open(wait=True)
        self.pools.append(pool)
        saver = AsyncPostgresSaver(pool)
        await saver.setup()
        return saver

    async def __aexit__(self, *exc: object) -> None:
        for pool in self.pools:
            await pool.close()


@pytest.fixture
def harness(db_url: str) -> Harness:
    return Harness(db_url)
