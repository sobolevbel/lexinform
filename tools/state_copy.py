"""Restore a private working copy from the local origin/state ref."""

import argparse
import shutil
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from lexinform.adapters.sqlite_repo import SCHEMA_VERSION, SqliteBillRepository


def restore_state_copy() -> tuple[str, Path]:
    git = ["git", "--no-lazy-fetch"]
    revision = subprocess.check_output(
        [*git, "rev-parse", "--verify", "refs/remotes/origin/state^{commit}"], text=True
    ).strip()
    blob = f"{revision}:lexinform.sql"
    dump = subprocess.check_output([*git, "cat-file", "blob", blob]).decode("utf-8")
    root = Path(tempfile.mkdtemp(prefix="lexinform-state-"))
    database = root / "state.db"
    try:
        with closing(SqliteBillRepository(database)) as repo:
            repo.restore(dump)
            if repo.schema_version != SCHEMA_VERSION:
                raise ValueError(f"Expected schema {SCHEMA_VERSION}, got {repo.schema_version}")
    except BaseException:
        shutil.rmtree(root)
        raise
    return revision, database


def main() -> None:
    revision, database = restore_state_copy()
    print(f"Restored origin/state {revision} at schema {SCHEMA_VERSION}", file=sys.stderr)
    print(database)


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    main()
