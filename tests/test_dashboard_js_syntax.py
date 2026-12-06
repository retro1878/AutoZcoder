"""Every dashboard module must parse as an ES module (a stray newline in a
string once blanked the Server page; plain `node --check x.js` misses it)."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "zcode_gateway" / "dashboard" / "assets" / "js"


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_dashboard_js_parses_as_esm(tmp_path):
    bad = []
    for f in sorted(ROOT.rglob("*.js")):
        copy = tmp_path / "m.mjs"
        copy.write_bytes(f.read_bytes())
        r = subprocess.run(["node", "--check", str(copy)], capture_output=True, text=True)
        if r.returncode:
            bad.append(f"{f.relative_to(ROOT)}: {r.stderr.strip().splitlines()[-1:]}")
    assert not bad, bad
