import asyncio
import json
import os
import re
import sys
import time
import types
from contextlib import asynccontextmanager
from uuid import UUID

from dotenv import load_dotenv
from prometheus_client import Counter, Histogram
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

load_dotenv()

MAPPING_FILE = os.getenv("MAPPING_FILE", "mapping.json")
REGISTRY_DSN = os.getenv(
    "REGISTRY_DSN",
    "postgresql://travel_user:travel_secret_pass@postgres_00:5432/postgres",
)

SHARD_REQUESTS_TOTAL = Counter(
    "traveler_shard_requests_total",
    "Total database requests routed to a specific shard",
    ["shard_key", "dbname", "host"],
)

SHARD_QUERY_DURATION = Histogram(
    "traveler_shard_query_duration_seconds",
    "Duration of shard database operations in seconds",
    ["shard_key", "host"],
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
)

shard_pools: dict[str, AsyncConnectionPool] = {}
shard_configs: dict[str, dict] = {}
_reload_lock = asyncio.Lock()


def _convert_sql(query: str) -> str:
    return re.sub(r'\$(\d+)', r'%s', query)


class CompatConnection:
    def __init__(self, conn: psycopg.AsyncConnection):
        self._conn = conn

    async def fetch(self, query: str, *args):
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(_convert_sql(query), args)
            return await cur.fetchall()

    async def fetchrow(self, query: str, *args):
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(_convert_sql(query), args)
            return await cur.fetchone()

    async def fetchval(self, query: str, *args):
        async with self._conn.cursor() as cur:
            await cur.execute(_convert_sql(query), args)
            row = await cur.fetchone()
            return row[0] if row else None

    async def execute(self, query: str, *args):
        async with self._conn.cursor() as cur:
            await cur.execute(_convert_sql(query), args)
            return cur.statusmessage or ""

    def transaction(self):
        return self._conn.transaction()


_compat_asyncpg = types.ModuleType("asyncpg")
_compat_asyncpg.Connection = CompatConnection
_compat_asyncpg.CheckViolationError = psycopg.errors.CheckViolation
_compat_asyncpg.DataError = psycopg.errors.DataError
_compat_asyncpg.IntegrityConstraintViolationError = psycopg.errors.IntegrityError
_compat_asyncpg.InsufficientPrivilegeError = psycopg.errors.InsufficientPrivilege
sys.modules["asyncpg"] = _compat_asyncpg


def get_shard_key(entity_id: UUID | str) -> str:
    return str(entity_id).replace("-", "")[-1].lower()


def _build_conninfo(cfg: dict) -> str:
    return (
        f"postgresql://{cfg['user']}:{cfg['password']}"
        f"@{cfg['host']}:{cfg['port']}/{cfg['dbname']}"
    )


async def load_mapping_from_registry() -> dict[str, dict]:
    try:
        async with await psycopg.AsyncConnection.connect(REGISTRY_DSN, row_factory=dict_row) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT shard_key, host, port, host_port, dbname, db_user, db_password "
                    "FROM shard_registry ORDER BY shard_key;"
                )
                rows = await cur.fetchall()
                if rows:
                    return {
                        r["shard_key"]: {
                            "host": r["host"],
                            "port": r["port"],
                            "host_port": r["host_port"],
                            "dbname": r["dbname"],
                            "user": r["db_user"],
                            "password": r["db_password"],
                        }
                        for r in rows
                    }
    except Exception as exc:
        print(f"[WARN] Registry unavailable ({exc}), falling back to {MAPPING_FILE}")

    with open(MAPPING_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


async def _init_single_pool(cfg: dict) -> AsyncConnectionPool:
    pool = AsyncConnectionPool(
        conninfo=_build_conninfo(cfg),
        min_size=2,
        max_size=6,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": None},
    )
    await pool.open()
    return pool


async def create_pool():
    global shard_pools, shard_configs
    mapping = await load_mapping_from_registry()
    shard_configs = mapping
    keys = list(mapping.keys())
    pools = await asyncio.gather(*(_init_single_pool(mapping[k]) for k in keys))
    shard_pools = dict(zip(keys, pools))
    print(f"Initialized {len(shard_pools)} shard connection pools from replicated shard_registry!")


async def close_pool():
    global shard_pools
    if shard_pools:
        await asyncio.gather(*(p.close() for p in shard_pools.values()))
        shard_pools.clear()
        print("All shard connection pools closed!")


async def reload_mapping_if_needed(shard_key: str | None = None):
    global shard_pools, shard_configs
    async with _reload_lock:
        new_mapping = await load_mapping_from_registry()
        keys_to_check = [shard_key] if shard_key else list(new_mapping.keys())
        for key in keys_to_check:
            new_cfg = new_mapping.get(key)
            old_cfg = shard_configs.get(key)
            if new_cfg and new_cfg != old_cfg:
                old_pool = shard_pools.get(key)
                shard_pools[key] = await _init_single_pool(new_cfg)
                shard_configs[key] = new_cfg
                if old_pool:
                    await old_pool.close()
                print(f"Reloaded pool for shard '{key}' -> {new_cfg['host']}/{new_cfg['dbname']}")


@asynccontextmanager
async def get_shard_connection(shard_key: str):
    pool = shard_pools[shard_key]
    cfg = shard_configs.get(shard_key, {})
    dbname = cfg.get("dbname", f"db_{shard_key}")
    host = cfg.get("host", "unknown")

    SHARD_REQUESTS_TOTAL.labels(shard_key=shard_key, dbname=dbname, host=host).inc()
    start_time = time.perf_counter()
    try:
        async with pool.connection() as conn:
            yield CompatConnection(conn)
    finally:
        SHARD_QUERY_DURATION.labels(shard_key=shard_key, host=host).observe(
            time.perf_counter() - start_time
        )