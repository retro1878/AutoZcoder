"""Every dashboard module must parse as an ES module (a stray newline in a
string once blanked the Server page; plain `node --check x.js` misses it)."""
import shutil
import subprocess
import re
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


_IMPORT = re.compile(r'^\s*import\s+(?:[^"\']+\s+from\s+)?["\'](\.{1,2}/[^"\']+)["\']',
                     re.M)


def test_every_relative_import_resolves():
    """`node --check` parses one file alone, so it cannot see an import path
    that points at nothing. The browser can: the whole page dies with
    "Failed to fetch dynamically imported module" (generator.js on
    2026-12-20: a new module in views/generator/ used ../core/ instead of
    ../../core/). Resolve every relative specifier against the tree."""
    bad = []
    for f in sorted(ROOT.rglob("*.js")):
        for spec in _IMPORT.findall(f.read_text(encoding="utf-8")):
            if not (f.parent / spec).resolve().is_file():
                bad.append(f"{f.relative_to(ROOT)} -> {spec}")
    assert not bad, bad
