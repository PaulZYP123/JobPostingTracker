"""Private socket-only Redis fixture for Task 4 resumable pagination tests."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import pytest
import redis


@pytest.fixture(scope="session")
def redis_url():
    server = shutil.which("redis-server")
    if not server:
        pytest.skip("Install redis-server for V6 Task 4 Redis checkpoint tests")
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        sock = Path(root) / "redis.sock"
        proc = subprocess.Popen(
            [
                server, "--port", "0", "--unixsocket", str(sock), "--unixsocketperm", "700",
                "--save", "", "--appendonly", "no", "--dir", root,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        url = f"unix://{sock}"
        client = redis.Redis.from_url(url, decode_responses=True)
        try:
            for _ in range(100):
                try:
                    if client.ping():
                        break
                except redis.RedisError:
                    time.sleep(0.05)
            else:
                raise RuntimeError("Private redis-server did not start in time")
            yield url
        finally:
            client.close()
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
