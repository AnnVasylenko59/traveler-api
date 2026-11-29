import argparse
import json
import sys
import time
import urllib.request
import psycopg

REGISTRY_DSN = "host=postgres_00 port=5432 dbname=postgres user=travel_user password=travel_secret_pass"


def build_conninfo(cfg: dict, dbname: str | None = None) -> str:
    db = dbname or cfg["dbname"]
    return (
        f"host={cfg['host']} port={cfg['port']} dbname={db} "
        f"user={cfg['user']} password={cfg['password']}"
    )


def load_registry() -> dict[str, dict]:
    with psycopg.connect(REGISTRY_DSN) as conn:
        rows = conn.execute(
            "SELECT shard_key, host, port, host_port, dbname, db_user, db_password FROM shard_registry;"
        ).fetchall()
        return {
            r[0]: {
                "host": r[1],
                "port": r[2],
                "host_port": r[3],
                "dbname": r[4],
                "user": r[5],
                "password": r[6],
            }
            for r in rows
        }


def rebalance_shard(
    shard_key: str,
    target_host: str,
    target_host_port: int,
    mapping_file: str = "/app/mapping.json",
    schema_file: str = "/app/init_db.sql",
    api_url: str = "http://127.0.0.1:8000",
):
    mapping = load_registry()
    if shard_key not in mapping:
        print(f"[ERROR] Shard '{shard_key}' not found in shard_registry")
        sys.exit(1)

    src_cfg = mapping[shard_key]
    dbname = src_cfg["dbname"]
    pub_name = f"pub_rebalance_{shard_key}"
    sub_name = f"sub_rebalance_{shard_key}"

    if src_cfg["host"] == target_host and src_cfg["host_port"] == target_host_port:
        print(f"[ERROR] Shard '{shard_key}' is already on {target_host}:{target_host_port}")
        sys.exit(1)

    target_cfg = {
        "host": target_host,
        "port": 5432,
        "host_port": target_host_port,
        "dbname": dbname,
        "user": src_cfg["user"],
        "password": src_cfg["password"],
    }

    print(f"=== Rebalancing shard '{shard_key}' ({dbname}): {src_cfg['host']} -> {target_host} ===")

    print(f"[1/6] Creating database '{dbname}' on {target_host}...")
    with psycopg.connect(build_conninfo(target_cfg, "postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {dbname} WITH (FORCE);")
        conn.execute(f"CREATE DATABASE {dbname};")

    print(f"[2/6] Applying schema from '{schema_file}' to target '{dbname}'...")
    with open(schema_file, "r", encoding="utf-8") as f:
        schema_sql = f.read()
    with psycopg.connect(build_conninfo(target_cfg), autocommit=True) as conn:
        conn.execute(schema_sql)

    print(f"[3/6] Starting logical replication ({pub_name} -> {sub_name})...")
    with psycopg.connect(build_conninfo(src_cfg), autocommit=True) as src_conn:
        src_conn.execute(f"DROP PUBLICATION IF EXISTS {pub_name};")
        src_conn.execute(f"CREATE PUBLICATION {pub_name} FOR ALL TABLES;")

    internal_src_connstr = build_conninfo(src_cfg)
    with psycopg.connect(build_conninfo(target_cfg), autocommit=True) as tgt_conn:
        tgt_conn.execute(
            f"CREATE SUBSCRIPTION {sub_name} "
            f"CONNECTION '{internal_src_connstr}' PUBLICATION {pub_name};"
        )

    print("[4/6] Waiting for initial table synchronization...")
    with psycopg.connect(build_conninfo(target_cfg), autocommit=True) as tgt_conn:
        for _ in range(60):
            rows = tgt_conn.execute("SELECT srsubstate FROM pg_subscription_rel;").fetchall()
            if rows and all(r[0] == "r" for r in rows):
                break
            time.sleep(0.5)
        else:
            print("[ERROR] Timeout waiting for logical replication sync!")
            sys.exit(1)

    print(f"[5/6] Updating replicated shard_registry and hot-reloading API...")
    with psycopg.connect(REGISTRY_DSN, autocommit=True) as reg_conn:
        reg_conn.execute(
            """
            UPDATE shard_registry
            SET host = %s, port = %s, host_port = %s, updated_at = NOW()
            WHERE shard_key = %s;
            """,
            (target_host, 5432, target_host_port, shard_key),
        )

    mapping[shard_key] = target_cfg
    with open(mapping_file, "w", encoding="utf-8") as f:
        json.dump(mapping, f, indent=2)

    req = urllib.request.Request(
        f"{api_url}/internal/reload-mapping?shard_key={shard_key}",
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        print(f"      API response: {resp.read().decode('utf-8')}")

    time.sleep(1.0)

    print(f"[6/6] Cleaning up replication slots and dropping old '{dbname}' on {src_cfg['host']}...")
    with psycopg.connect(build_conninfo(target_cfg), autocommit=True) as tgt_conn:
        tgt_conn.execute(f"DROP SUBSCRIPTION {sub_name};")

    with psycopg.connect(build_conninfo(src_cfg), autocommit=True) as src_conn:
        src_conn.execute(f"DROP PUBLICATION IF EXISTS {pub_name};")

    with psycopg.connect(build_conninfo(src_cfg, "postgres"), autocommit=True) as src_pg:
        src_pg.execute(f"DROP DATABASE IF EXISTS {dbname} WITH (FORCE);")

    print(f"[OK] Shard '{shard_key}' ({dbname}) successfully moved to {target_host}!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Live shard rebalancing via logical replication")
    parser.add_argument("--shard", required=True, help="Shard hex key (0-f)")
    parser.add_argument("--target-host", required=True, help="Target PostgreSQL service name")
    parser.add_argument("--target-host-port", type=int, required=True, help="Target host port")
    args = parser.parse_args()

    rebalance_shard(args.shard, args.target_host, args.target_host_port)
