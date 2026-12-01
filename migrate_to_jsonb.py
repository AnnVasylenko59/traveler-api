import asyncio
import json
import psycopg
from psycopg.rows import dict_row

MIGRATION_SQL = """
ALTER TABLE travel_plans
    ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb;

UPDATE travel_plans
SET metadata = jsonb_strip_nulls(
    jsonb_build_object(
        'description', description,
        'currency', currency,
        'is_public', is_public
    )
) || metadata
WHERE metadata = '{}'::jsonb;

CREATE INDEX IF NOT EXISTS idx_travel_plans_metadata_gin
    ON travel_plans USING GIN (metadata jsonb_path_ops);

ALTER TABLE locations
    ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb;

UPDATE locations
SET metadata = jsonb_strip_nulls(
    jsonb_build_object(
        'address', address,
        'notes', notes
    )
) || metadata
WHERE metadata = '{}'::jsonb;

CREATE INDEX IF NOT EXISTS idx_locations_metadata_gin
    ON locations USING GIN (metadata jsonb_path_ops);
"""

HOST_TO_CONTAINER = {
    "postgres_00": "traveler_pg_00",
    "postgres_01": "traveler_pg_01",
    "postgres_02": "traveler_pg_02",
    "postgres_03": "traveler_pg_03",
}


def load_mapping() -> dict:
    try:
        with psycopg.connect(
            "postgresql://travel_user:travel_secret_pass@127.0.0.1:5433/postgres",
            row_factory=dict_row,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT shard_key, host, port, host_port, dbname, db_user, db_password "
                    "FROM shard_registry ORDER BY shard_key;"
                )
                rows = cur.fetchall()
                if rows:
                    return {
                        r["shard_key"]: {
                            "host": r["host"],
                            "host_port": r["host_port"],
                            "dbname": r["dbname"],
                            "user": r["db_user"],
                            "password": r["db_password"],
                        }
                        for r in rows
                    }
    except Exception:
        pass

    with open("mapping.json", "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    import subprocess

    mapping = load_mapping()

    for shard_key, cfg in sorted(mapping.items()):
        host = cfg["host"]
        dbname = cfg["dbname"]
        user = cfg["user"]

        if int(cfg["host_port"]) == 5432 and host in HOST_TO_CONTAINER:
            container = HOST_TO_CONTAINER[host]
            subprocess.run(
                ["docker", "exec", "-i", container, "psql", "-U", user, "-d", dbname, "-v", "ON_ERROR_STOP=1"],
                input=MIGRATION_SQL,
                text=True,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            res = subprocess.run(
                ["docker", "exec", container, "psql", "-U", user, "-d", dbname, "-tA", "-c", "SELECT COUNT(*) FROM travel_plans;"],
                text=True,
                capture_output=True,
                check=True,
            )
            count = res.stdout.strip()
            print(f"[OK] Shard '{shard_key}' ({dbname} @ {container}) migrated to JSONB (rows: {count})")
        else:
            dsn = (
                f"postgresql://{user}:{cfg['password']}"
                f"@127.0.0.1:{cfg['host_port']}/{dbname}"
            )
            with psycopg.connect(dsn, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(MIGRATION_SQL)
                    cur.execute("SELECT COUNT(*) FROM travel_plans;")
                    count = cur.fetchone()[0]
            print(f"[OK] Shard '{shard_key}' ({dbname} @ :{cfg['host_port']}) migrated to JSONB (rows: {count})")


if __name__ == "__main__":
    main()