import argparse
import asyncio
import json
import sys
import psycopg


def load_mapping(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_conninfo(cfg: dict, use_localhost: bool = True) -> str:
    host = "127.0.0.1" if use_localhost else cfg["host"]
    port = cfg["host_port"] if use_localhost else cfg["port"]
    return f"postgresql://{cfg['user']}:{cfg['password']}@{host}:{port}/{cfg['dbname']}"


async def apply_migration(sql_file: str, mapping_file: str, use_localhost: bool):
    with open(sql_file, "r", encoding="utf-8") as f:
        sql_script = f.read()

    mapping = load_mapping(mapping_file)
    shard_keys = sorted(mapping.keys())

    connections: dict[str, psycopg.AsyncConnection] = {}
    transactions: dict[str, psycopg.AsyncTransaction] = {}

    print(f"[*] Connecting to {len(shard_keys)} shards...")
    try:
        # 1. Відкриваємо з'єднання та стартуємо транзакцію на кожному з 16 шардів
        for key in shard_keys:
            cfg = mapping[key]
            conn = await psycopg.AsyncConnection.connect(
                get_conninfo(cfg, use_localhost),
                autocommit=False,
            )
            connections[key] = conn
            tx = conn.transaction()
            await tx.__aenter__()
            transactions[key] = tx

        # 2. Виконуємо DML/DDL скрипт у межах відкритої транзакції на кожній БД
        for key in shard_keys:
            cfg = mapping[key]
            async with connections[key].cursor() as cur:
                await cur.execute(sql_script)
            print(f"  [+] Shard '{key}' ({cfg['host']}/{cfg['dbname']}): executed OK")

        # 3. Якщо всі 16 пройшли без помилок — фіксуємо транзакції (COMMIT)
        print("[*] All 16 shards succeeded. Committing transactions...")
        for key in reversed(shard_keys):
            await transactions[key].__aexit__(None, None, None)
        print("[OK] Migration committed across all 16 databases!")

    except Exception as exc:
        print(f"\n[!] Error occurred: {exc}")
        print("[*] Rolling back transactions on ALL shards...")
        exc_info = sys.exc_info()
        for key in reversed(shard_keys):
            if key in transactions:
                try:
                    await transactions[key].__aexit__(*exc_info)
                    print(f"  [-] Shard '{key}': rolled back")
                except Exception as rb_err:
                    print(f"  [!] Rollback error on shard '{key}': {rb_err}")
        sys.exit(1)

    finally:
        for conn in connections.values():
            await conn.close()


def main():
    parser = argparse.ArgumentParser(description="Transactional DML/DDL runner across 16 PostgreSQL shards")
    parser.add_argument("sql_file", help="Path to .sql file to execute")
    parser.add_argument("--mapping", default="mapping.json", help="Path to mapping.json")
    parser.add_argument("--docker-internal", action="store_true", help="Use internal Docker hostnames instead of localhost")
    args = parser.parse_args()

    asyncio.run(apply_migration(args.sql_file, args.mapping, not args.docker_internal))


if __name__ == "__main__":
    main()