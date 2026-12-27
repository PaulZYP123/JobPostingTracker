"""Start a private socket-only PostgreSQL server, never the configured application DB."""
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest


def _pg_bin(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for bin_dir in sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True):
        candidate = bin_dir / name
        if candidate.is_file():
            return str(candidate)
    return None


@pytest.fixture(scope="session")
def cluster():
    initdb = _pg_bin("initdb")
    pg_ctl = _pg_bin("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("Put PostgreSQL server bin directory on PATH for V6 database tests")
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        data = Path(root) / "data"
        subprocess.run([initdb, "-D", data, "-U", "tester", "-A", "trust",
                        "--no-locale", "-E", "UTF8"], check=True)
        subprocess.run([pg_ctl, "-D", data, "-l", Path(root) / "server.log",
                        "-o", f"-k {root} -h ''", "-w", "start"], check=True)
        try:
            yield root
        finally:
            subprocess.run([pg_ctl, "-D", data, "-m", "fast", "-w", "stop"], check=True)
