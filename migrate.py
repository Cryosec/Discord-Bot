"""Apply the SQL files of migrations/ to the bot database, each one once.

    python migrate.py            back up the database, then apply the new migrations
    python migrate.py --backup   only back up

The container runs it at every start. The table schema_migrations holds the
names of the files already applied. Files run in name order, so start a name
with the date. Rules for a migration: additive, idempotent, statements separated
by ";" at the end of a line, and the code must work also before it runs.

Backups go to $BACKUP_DIR (default /config/backups), the newest 10 are kept.
Without a good backup nothing is applied.
"""
import gzip
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent / "migrations"
KEEP_BACKUPS = 10
WAIT_SECONDS = 60


def settings():
    from dotenv import load_dotenv
    load_dotenv()
    missing = [k for k in ("DB_USERNAME", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_NAME") if not os.getenv(k)]
    if missing:
        raise SystemExit(f"Missing variables in .env: {', '.join(missing)}")
    return {"user": os.environ["DB_USERNAME"], "password": os.environ["DB_PASSWORD"],
            "host": os.environ["DB_HOST"], "port": int(os.environ["DB_PORT"]),
            "database": os.environ["DB_NAME"]}


def statements(sql: str) -> list:
    """Statements of a file. Whole-line comments are dropped."""
    lines = [line for line in sql.splitlines() if not line.lstrip().startswith("--")]
    parts, current = [], []
    for line in lines:
        current.append(line)
        if line.rstrip().endswith(";"):
            parts.append("\n".join(current).strip().rstrip(";"))
            current = []
    parts.append("\n".join(current).strip())
    return [p for p in parts if p]


def connect(db, wait=WAIT_SECONDS):
    """Connect, and wait for a server that is still starting."""
    import mariadb
    deadline = time.monotonic() + wait
    while True:
        try:
            return mariadb.connect(**db, connect_timeout=5)
        except mariadb.Error as err:
            if time.monotonic() >= deadline:
                raise
            print(f"Database not ready ({err}), waiting...")
            time.sleep(3)


def pending(cursor, files) -> list:
    cursor.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                   "name VARCHAR(190) NOT NULL PRIMARY KEY, "
                   "applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    cursor.execute("SELECT name FROM schema_migrations")
    done = {row[0] for row in cursor.fetchall()}
    return [f for f in sorted(files) if f.name not in done]


def backup(db, folder: Path) -> Path:
    """Dump the database to a compressed file. Raises if the dump fails."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{db['database']}-{datetime.now():%Y%m%d-%H%M%S}.sql.gz"
    partial = target.with_suffix(".part")
    command = ["mariadb-dump", "--single-transaction", "-h", db["host"], "-P", str(db["port"]),
               "-u", db["user"], db["database"]]
    try:
        # The password goes in the environment: arguments are visible in ps
        with subprocess.Popen(command, stdout=subprocess.PIPE,
                              env={**os.environ, "MYSQL_PWD": db["password"]}) as dump:
            with gzip.open(partial, "wb") as out:
                shutil.copyfileobj(dump.stdout, out)
        if dump.returncode != 0:
            raise RuntimeError(f"mariadb-dump failed with code {dump.returncode}")
        partial.chmod(0o600)
        partial.rename(target)
    finally:
        partial.unlink(missing_ok=True)
    for old in sorted(folder.glob(f"{db['database']}-*.sql.gz"))[:-KEEP_BACKUPS]:
        old.unlink()
    return target


def main(argv) -> int:
    db = settings()
    folder = Path(os.getenv("BACKUP_DIR", "/config/backups"))
    if "--backup" in argv:
        print(f"Backup: {backup(db, folder)}")
        return 0
    conn = connect(db)
    try:
        cursor = conn.cursor()
        files = pending(cursor, MIGRATIONS.glob("*.sql"))
        if not files:
            print("Database schema is up to date.")
            return 0
        print(f"Backup: {backup(db, folder)}")
        for file in files:
            print(f"Applying {file.name}")
            for statement in statements(file.read_text(encoding="utf-8")):
                cursor.execute(statement)
            cursor.execute("INSERT INTO schema_migrations (name) VALUES (?)", (file.name,))
            conn.commit()
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as error:
        print(f"ERROR: {error}")
        sys.exit(1)
