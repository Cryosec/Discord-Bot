"""Tests for migrate.py and dev/setup_guild.py (no database or Discord connection)."""
import gzip
import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import migrate

ROOT = Path(__file__).resolve().parents[1]
DB = {"user": "u", "password": "secret", "host": "h", "port": 3306, "database": "n"}

_spec = importlib.util.spec_from_file_location("setup_guild", ROOT / "dev" / "setup_guild.py")
setup_guild = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(setup_guild)


def test_every_migration_file_has_statements():
    for file in migrate.MIGRATIONS.glob("*.sql"):
        parts = migrate.statements(file.read_text(encoding="utf-8"))
        assert parts, file.name
        assert not any(p.startswith("--") or p.endswith(";") for p in parts)


def test_statements_are_split_at_the_end_of_a_line():
    sql = "-- a; b\nALTER TABLE a\n  ADD b INT;\n\nINSERT INTO a VALUES ('x; y');\nSELECT 2"
    assert migrate.statements(sql) == ["ALTER TABLE a\n  ADD b INT", "INSERT INTO a VALUES ('x; y')", "SELECT 2"]


def test_pending_skips_applied_files_and_sorts():
    cursor = MagicMock()
    cursor.fetchall.return_value = [("2.sql",)]
    assert [f.name for f in migrate.pending(cursor, [Path("3.sql"), Path("2.sql"), Path("1.sql")])] == ["1.sql", "3.sql"]


@pytest.fixture
def run(monkeypatch, tmp_path):
    """main() with a fake connection. Returns the executed SQL."""
    conn = MagicMock()
    cursor = conn.cursor.return_value
    cursor.fetchall.return_value = []
    (tmp_path / "1.sql").write_text("CREATE TABLE a (b INT);")
    monkeypatch.setattr(migrate, "MIGRATIONS", tmp_path)
    monkeypatch.setattr(migrate, "settings", lambda: DB)
    monkeypatch.setattr(migrate, "connect", lambda db: conn)
    return lambda: (migrate.main([]), [c.args[0] for c in cursor.execute.call_args_list])[1]


def test_backup_runs_before_a_migration(run, monkeypatch):
    backup = MagicMock()
    monkeypatch.setattr(migrate, "backup", backup)
    assert "CREATE TABLE a (b INT)" in run()
    backup.assert_called_once()


def test_nothing_is_applied_without_a_backup(run, monkeypatch):
    monkeypatch.setattr(migrate, "backup", MagicMock(side_effect=RuntimeError("disk full")))
    with pytest.raises(RuntimeError):
        run()


def _fake_dump(monkeypatch, code):
    calls = []
    real = subprocess.Popen

    def popen(command, stdout, env):
        calls.append((command, env))
        return real(["sh", "-c", f"echo dump; exit {code}"], stdout=stdout)

    monkeypatch.setattr(migrate.subprocess, "Popen", popen)
    return calls


def test_backup_is_compressed_and_hides_the_password(monkeypatch, tmp_path):
    calls = _fake_dump(monkeypatch, 0)
    target = migrate.backup(DB, tmp_path)
    assert gzip.open(target).read() == b"dump\n"
    command, env = calls[0]
    assert "secret" not in " ".join(command)
    assert env["MYSQL_PWD"] == "secret"


def test_a_failed_dump_leaves_no_file(monkeypatch, tmp_path):
    _fake_dump(monkeypatch, 2)
    with pytest.raises(RuntimeError):
        migrate.backup(DB, tmp_path)
    assert not list(tmp_path.iterdir())


def test_only_the_newest_backups_are_kept(monkeypatch, tmp_path):
    _fake_dump(monkeypatch, 0)
    for i in range(15):
        (tmp_path / f"n-20200101-0000{i:02}.sql.gz").touch()
    newest = migrate.backup(DB, tmp_path)
    left = sorted(tmp_path.iterdir())
    assert len(left) == migrate.KEEP_BACKUPS and left[-1] == newest


# --- Config of the test bot ---

PROD, OLD_ROLE = 111111111111111111, 222222222222222222
SOURCE = f'''GUILD = {PROD}
MOD_ID = {OLD_ROLE}
GA_ACCESS = [
    {OLD_ROLE},
    1,
]
WAR_MSG = "see <#{OLD_ROLE}>"
RED = 0xFF0000
'''


def test_rewrite_leaves_no_production_id():
    text = setup_guild.rewrite(SOURCE, {"GUILD": 333333333333333333, "MOD_ID": 444444444444444444,
                                        "GA_ACCESS": [], "AUTOMOD_DRY_RUN": True})
    scope = {}
    exec(text, scope)  # pylint: disable=exec-used
    assert str(PROD) not in text and str(OLD_ROLE) not in text
    assert (scope["GUILD"], scope["MOD_ID"], scope["GA_ACCESS"]) == (333333333333333333, 444444444444444444, [])
    assert scope["RED"] == 0xFF0000 and scope["AUTOMOD_DRY_RUN"] is True


@pytest.mark.parametrize("env_guild, bot_guilds, text", [
    (str(PROD), [], "is the production server"),
    ("333333333333333333", [str(PROD)], "member of the production server"),
    ("333333333333333333", [], "Invite it"),
])
def test_setup_stops_before_any_change(monkeypatch, tmp_path, env_guild, bot_guilds, text):
    monkeypatch.setattr(setup_guild, "CONFIG", tmp_path)
    (tmp_path / ".env").write_text(f"DISCORD_TOKEN=t\nDISCORD_GUILD_ID={env_guild}\n")
    (tmp_path / "prod.py").write_text(SOURCE)

    def discord(token, method, path, body=None):
        assert method == "GET"
        return [{"id": g} for g in bot_guilds] if path.endswith("guilds") else {"id": "9", "owner": {"id": "8"}}

    monkeypatch.setattr(setup_guild, "discord", discord)
    with pytest.raises(SystemExit) as stop:
        setup_guild.main([str(tmp_path / "prod.py")])
    assert text in str(stop.value)
    assert not (tmp_path / "config.py").exists()
