"""Two small repairs that each came from the ops list.

1. The claim history card had no way to forget what it had recorded, and the
   list only grows. `clear_claim_history` truncates the JSONL in place; the
   DELETE endpoint is admin-gated like every other dash mutation.
2. `opencode_shim.mjs` ended with a top-level `void request`, where `request`
   was never defined. The line sits after the stdin loop, so it ran only when
   the gateway closed the shim — and then Bun raised `ReferenceError` and the
   process died on an unhandled error instead of exiting cleanly.

The shim test runs the real file under Bun and skips where Bun is absent."""
import json
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from zcode_gateway.generator import GeneratorManager
from zcode_gateway.opencode_shim import SHIM, bun_path

needs_bun = pytest.mark.skipif(bun_path() is None, reason="bun is not installed")


def _write_history(mgr, n):
    with mgr._claim_history_path().open("a", encoding="utf-8") as f:
        for i in range(n):
            f.write(json.dumps({"ts": time.time() - n + i, "email": f"a{i}@x.y", "kind": "start",
                                "mode": "proxy", "state": "done", "landed": True}) + "\n")


def test_clear_claim_history_reports_the_count_and_leaves_an_empty_file(tmp_path):
    mgr = GeneratorManager(tmp_path, data_dir=tmp_path)
    _write_history(mgr, 5)
    assert len(mgr.claim_history()) == 5
    assert mgr.clear_claim_history() == 5
    assert mgr.claim_history() == []
    # truncated in place, not removed: a concurrent reader never sees a missing file
    assert mgr._claim_history_path().exists()
    assert mgr.clear_claim_history() == 0                 # idempotent
    _write_history(mgr, 2)                                # and recording continues afterwards
    assert len(mgr.claim_history()) == 2


def test_clear_claim_history_with_no_file_is_zero(tmp_path):
    mgr = GeneratorManager(tmp_path, data_dir=tmp_path)
    assert mgr.clear_claim_history() == 0


def test_claims_history_delete_endpoint_requires_admin_and_clears(tmp_path):
    from zcode_gateway.app import create_app
    from zcode_gateway.config import load_config

    conf = tmp_path / "config.yaml"
    conf.write_text("server:\n  host: 127.0.0.1\n  admin_key: test-admin-key\n", encoding="utf-8")
    cfg = load_config(conf)
    cfg.update.enabled = False
    cfg.pool.balance_poll_seconds = 0
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.delete("/admin/dash/claims/history").status_code in (401, 403)
        r = client.delete("/admin/dash/claims/history", headers={"Authorization": "Bearer test-admin-key"})
        assert r.status_code == 200 and r.json()["cleared"] >= 0
        assert client.get("/admin/dash/claims/history", headers={"Authorization": "Bearer test-admin-key"}).json()["rows"] == []


@needs_bun
def test_shim_exits_cleanly_when_stdin_closes():
    """The gateway closes the shim by closing its stdin. That path must end
    with exit 0. With the dangling `void request` Bun raised ReferenceError
    and the process exited 1."""
    r = subprocess.run([bun_path(), str(SHIM)], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"shim exited {r.returncode}: {r.stderr[-400:]}"
    assert "ReferenceError" not in r.stderr


def test_shim_source_has_no_dangling_void_of_an_undefined_name():
    """Cheap guard that runs without Bun: the file ends after the loop and
    declares no bare `void <identifier>` statement."""
    src = SHIM.read_text(encoding="utf-8")
    assert "void request" not in src
    assert src.rstrip().endswith("}")
