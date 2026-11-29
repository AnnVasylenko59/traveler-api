import json
import psycopg

NODES = [
    ("postgres_00", 5432),
    ("postgres_01", 5433),
    ("postgres_02", 5434),
    ("postgres_03", 5435),
]

DDL = """
CREATE TABLE IF NOT EXISTS shard_registry (
    shard_key VARCHAR(4) PRIMARY KEY,
    host VARCHAR(100) NOT NULL,
    port INT NOT NULL,
    host_port INT NOT NULL,
    dbname VARCHAR(100) NOT NULL,
    db_user VARCHAR(100) NOT NULL,
    db_password VARCHAR(100) NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

with open("/app/mapping.json", "r", encoding="utf-8") as f:
    mapping = json.load(f)

# 1. Створюємо таблицю реєстру на всіх 4 вузлах і видаляємо старі підписки
for idx, (host, _) in enumerate(NODES):
    conninfo = f"host={host} port=5432 dbname=postgres user=travel_user password=travel_secret_pass"
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute(DDL)
        if idx > 0:
            conn.execute("DROP SUBSCRIPTION IF EXISTS sub_shard_registry;")
            conn.execute(f"DROP SUBSCRIPTION IF EXISTS sub_shard_registry_0{idx};")

# 2. Заповнюємо реєстр на майстер-вузлі postgres_00
master_conn = "host=postgres_00 port=5432 dbname=postgres user=travel_user password=travel_secret_pass"
with psycopg.connect(master_conn, autocommit=True) as conn:
    for key, cfg in mapping.items():
        conn.execute(
            """
            INSERT INTO shard_registry (shard_key, host, port, host_port, dbname, db_user, db_password)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (shard_key) DO UPDATE SET
                host = EXCLUDED.host,
                port = EXCLUDED.port,
                host_port = EXCLUDED.host_port,
                dbname = EXCLUDED.dbname,
                updated_at = NOW();
            """,
            (key, cfg["host"], cfg["port"], cfg["host_port"], cfg["dbname"], cfg["user"], cfg["password"]),
        )
    conn.execute("DROP PUBLICATION IF EXISTS pub_shard_registry;")
    conn.execute("CREATE PUBLICATION pub_shard_registry FOR TABLE shard_registry;")

# 3. Підписуємо postgres_01..03 з унікальними іменами підписок
for idx, (host, _) in enumerate(NODES[1:], start=1):
    sub_name = f"sub_shard_registry_0{idx}"
    sub_conn = f"host={host} port=5432 dbname=postgres user=travel_user password=travel_secret_pass"
    with psycopg.connect(sub_conn, autocommit=True) as conn:
        conn.execute(
            f"CREATE SUBSCRIPTION {sub_name} "
            f"CONNECTION '{master_conn}' PUBLICATION pub_shard_registry;"
        )

print("[OK] Replicated shard_registry initialized across all 4 PostgreSQL nodes!")
