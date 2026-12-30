import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from tools.state_copy import main, restore_state_copy

from lexinform.adapters.sqlite_repo import MIGRATIONS, SCHEMA_VERSION


def local_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dump: str) -> str:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    git = [
        "git",
        "-c",
        "commit.gpgSign=false",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
    ]
    subprocess.run([*git, "init", "-q"], check=True)
    (tmp_path / "lexinform.sql").write_text(dump, encoding="utf-8")
    subprocess.run([*git, "add", "lexinform.sql"], check=True)
    subprocess.run([*git, "commit", "-qm", "snapshot"], check=True)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/state", "HEAD"], check=True)
    return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()


def test_restore_migrates_a_pinned_dump_into_independent_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dump = (
        MIGRATIONS[0]
        + """
        INSERT INTO runs (started_at, since, mode, ok)
        VALUES ('2026-09-01T05:00:00+00:00', '2026-08-31T05:00:00+00:00', 'run', 1);
    """
    )
    revision = local_state(tmp_path, monkeypatch, dump)
    configured = tmp_path / "configured.db"
    configured.write_bytes(b"untouched")
    monkeypatch.setenv("LEXINFORM_DB_PATH", str(configured))
    (tmp_path / "lexinform.sql").write_text("uncommitted", encoding="utf-8")

    main()
    output = capsys.readouterr()
    first = Path(output.out.strip())
    second_revision, second = restore_state_copy()

    assert revision in output.err and revision == second_revision
    assert first.parent != second.parent
    for database in (first, second):
        assert database.parent.stat().st_mode & 0o077 == 0
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
            assert connection.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
            assert connection.execute("SELECT mode FROM runs").fetchall() == [("run",)]
    assert configured.read_bytes() == b"untouched"


def test_invalid_dump_leaves_no_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_state(tmp_path, monkeypatch, "invalid SQL")

    with pytest.raises(sqlite3.Error):
        restore_state_copy()

    assert not list(tmp_path.glob("lexinform-state-*"))
