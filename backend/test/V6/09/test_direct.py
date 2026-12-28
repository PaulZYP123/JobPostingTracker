from pathlib import Path
from contextlib import nullcontext
import psycopg


def test_shared_replays(cluster, monkeypatch):
    root = Path(__file__).resolve().parents[3] / "services/crud-api"
    monkeypatch.syspath_prepend(str(root))
    import direct_bridge as direct

    monkeypatch.setattr(direct.transaction, "atomic", nullcontext)
    calls = []
    def handle(req):
        calls.append(req.actor)
        return 201, {"id": len(calls)}

    def request(user, value):
        with psycopg.connect(host=cluster, user="tester", dbname="postgres") as db:
            monkeypatch.setattr(direct, "connection", db)
            db.execute((root / "cloudrun/direct.sql").read_text())
            bridge = direct.DirectBridge()
            bridge.handler = handle
            return bridge.dispatch(operation="test", method="POST", path="/subscriptions",
                                   actor={"user_id": user}, body={"value": value},
                                   path_params={}, query_params={}, idempotency_key="same")

    assert request(1, "a").status_code == 201
    replay = request(1, "a")
    assert replay.replayed and replay.body == {"id": 1}
    assert request(1, "b").status_code == 409
    assert request(2, "a").body == {"id": 2}
    assert len(calls) == 2


def test_direct_profile_patch_with_nested_receipt(cluster, monkeypatch):
    """The bridge and the mutation receipt use separate database connections."""
    from databases.db import DatabaseConfig
    from databases.users.repository import UserRepository
    from databases.write_receipts import execute_once

    root = Path(__file__).resolve().parents[3] / "services/crud-api"
    monkeypatch.syspath_prepend(str(root))
    import direct_bridge as direct

    monkeypatch.setenv("PGOPTIONS", "-c lock_timeout=1000")
    cfg = DatabaseConfig(cluster, 5432, "tester", "", "postgres", "postgres")
    UserRepository(cfg)
    monkeypatch.setattr(direct.transaction, "atomic", nullcontext)
    calls = []

    def mutate(req):
        calls.append(req.body)
        return 200, req.body

    def handle(req):
        return execute_once(cfg, direct.AdapterStreamWorker._resolve_idempotency_key(req),
                            direct.compute_request_fingerprint(req), mutate, req)

    bridge = direct.DirectBridge()
    bridge.handler = handle
    for retry in (False, True):
        with psycopg.connect(host=cluster, user="tester", dbname="postgres") as db:
            monkeypatch.setattr(direct, "connection", db)
            db.execute((root / "cloudrun/direct.sql").read_text())
            result = bridge.dispatch(operation="users_update", method="PATCH", path="/users/one",
                                     actor={"user_id": "one"}, body={"notification_turned_on": False},
                                     path_params={}, query_params={}, idempotency_key="profile")
            assert result.status_code == 200 and result.replayed == retry
    assert calls == [{"notification_turned_on": False}]
