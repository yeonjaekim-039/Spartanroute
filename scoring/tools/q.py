"""Read-only query runner for profiling the collector DB.

Usage:
    python scoring/tools/q.py scoring/sql/profile.sql

Statements in the file are separated by a doubled semicolon (never put one in a comment).
Connects to the SSH tunnel on 127.0.0.1 (pinned with hostaddr so a different local
Postgres can't answer on 'localhost'). Password comes from ~/.pgpass.
Override with PGPORT / PGDATABASE / PGUSER env vars.

Every session is read-only with a 120 s statement timeout.
"""
import os
import sys
import time

import psycopg

conn = psycopg.connect(
    host="localhost",
    hostaddr="127.0.0.1",
    port=int(os.environ.get("PGPORT", "5434")),
    dbname=os.environ.get("PGDATABASE", "spartanroute"),
    user=os.environ.get("PGUSER", "spartanroute"),
    options="-c default_transaction_read_only=on -c statement_timeout=120000",
)
conn.read_only = True

sql = open(sys.argv[1]).read()
for stmt in [s.strip() for s in sql.split(";;") if s.strip()]:
    lines = stmt.splitlines()
    title = lines[0] if stmt.startswith("--") else stmt[:60]
    print(f"\n=== {title}")
    t = time.time()
    with conn.cursor() as cur:
        try:
            cur.execute(stmt)
        except psycopg.Error as e:
            conn.rollback()
            print(f"ERROR: {e}".strip())
            continue
        if cur.description:
            cols = [d.name for d in cur.description]
            rows = cur.fetchall()
            w = [
                max(len(str(c)), *(len(str(r[i])) for r in rows)) if rows else len(c)
                for i, c in enumerate(cols)
            ]
            print(" | ".join(c.ljust(w[i]) for i, c in enumerate(cols)))
            for r in rows:
                print(" | ".join(str(v).ljust(w[i]) for i, v in enumerate(r)))
        conn.rollback()  # end the read-only transaction between statements
    print(f"({time.time() - t:.1f}s)")
conn.close()
