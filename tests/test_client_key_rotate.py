"""Dashboard client-key rotation: config.yaml and the live key both change."""
import yaml
from fastapi.testclient import TestClient

from zcode_gateway.app import create_app
from zcode_gateway.config import Config


def test_rotate_client_key(tmp_path):
    cfg = Config(server={"host": "127.0.0.1", "admin_key": "adm-test",
                         "client_keys": [{"key": "cli-old", "name": "local"}]},
                 accounts={"source": "accounts_dir", "dir": str(tmp_path / "accounts")},
                 store={"sqlite_path": str(tmp_path / "gw.db")}, logging={"capture": False})
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")))
    cfg._config_file = path
    adm = {"Authorization": "Bearer adm-test"}
    app = create_app(cfg)
    with TestClient(app) as c:
        app.state.app_state.catalog = None      # no network refresh
        assert c.get("/v1/models", headers={"Authorization": "Bearer cli-old"}).status_code == 200
        r = c.post("/admin/dash/client-keys/rotate", json={"name": "local"}, headers=adm)
        assert r.status_code == 200
        new = r.json()["key"]
        assert new.startswith("gw-") and len(new) == 51
        assert yaml.safe_load(path.read_text())["server"]["client_keys"][0]["key"] == new
        assert c.get("/v1/models", headers={"Authorization": "Bearer cli-old"}).status_code == 401
        assert c.get("/v1/models", headers={"Authorization": f"Bearer {new}"}).status_code == 200
        assert c.post("/admin/dash/client-keys/rotate", json={"name": "nope"},
                      headers=adm).status_code == 404
        assert c.post("/admin/dash/client-keys/rotate", json={"name": "local"},
                      headers={"Authorization": f"Bearer {new}"}).status_code in (401, 403)
