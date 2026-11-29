#!/bin/bash
set -e

for db in $SHARD_DBS; do
    echo "Creating database $db..."
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "postgres" <<-EOSQL
        CREATE DATABASE $db;
EOSQL
    echo "Applying init_db.sql to $db..."
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$db" -f /init_db.sql
done