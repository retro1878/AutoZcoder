# Cutting a release

The path every 3.2.0.x release has taken since 3.2.0.4. Two machines are
involved: the workstation that holds the repo, and the build box that holds
the live gateway (Docker, Bun, and the previous release's verified source
tree). Nothing here is specific to one host: substitute the SSH alias the
operator's config already has.

The order is the point. Each step is a gate that stops the next one, and the
deploy itself has its own rollback; the two failures that have actually
happened on this path (a stale bytecode bundle, a version checked 4 s after
restart) were both caught by a step below, not by luck.

## 1. Commit the work

- Behaviour change first, release commit second. A release commit is exactly
  three things: `zcode_gateway/__init__.py`, `scripts/packaging/exe_version.txt`
  (four spots: filevers, prodvers, FileVersion, ProductVersion), and
  `docs/releases/X.Y.Z.W.md`.
- Before bumping: full suite green. The two PowerShell-fixture tests that
  fail on a workstation without the matching PowerShell are pre-existing:
  deselect them and say so in the commit message.
- Write release notes with the measured before/after numbers. If the notes
  are written through a shell heredoc, backticks are eaten: generate the
  file from Python, or read the result before committing.

## 2. Push, then build the artifacts from the tag

    git push <remote> deploy

- Artifacts come from the **pushed** tag, never the working tree:
  `vX.Y.Z.W-overlay.tar` (every file changed since the previous release),
  `vX.Y.Z.W.sha1` (`git ls-tree -r <tag>`: one blob hash per tracked file),
  and `build_py.tar` (`zcode_gateway/_build.py` with `COMMIT = "<sha>"`).
- Upload, then compare the sha256 of each artifact on both ends.

## 3. Assemble and verify the source tree on the build box

- Derive `assemble_X.sh`, `build_X.sh` and `deploy_X.sh` from the previous
  release's copies (version, base tree, tag) with sed, and read the diff
  before running anything. `deploy_X.sh` gets its `EXPECTED_NEW` only after
  the build (step 5): the value it inherits is the previous binary's hash.
- The rsync from the previous tree **must exclude `__pycache__`**. The overlay
  tar carries epoch timestamps, so a copied .pyc is newer than its .py and
  Python silently bundles the previous release (3.2.0.12's first build
  reported 3.2.0.11 for exactly this reason).
- The tree matches when it reports ok = N-1, missing = 0, differs = 1, the
  one difference being `zcode_gateway/_build.py`.

## 4. Build

- `build_X.sh` runs PyInstaller inside `python:3.12-bookworm` (the live
  binary's Python), compiles the captcha-mint sidecar on the host with Bun,
  then checks `ldd` and runs the packaging smoke test
  (`scripts/smoke/frozen_local.py`).
- Launch it detached (`setsid nohup ... < /dev/null &`) and poll the log.
  Done is `=== RESULT build=0 ldd=0 smoke=0 ===` followed by `DONE`.
- Never `pkill -f <script>` from inside the SSH command that mentions the
  script: the pattern matches that command's own shell and kills the
  session. Match the process some other way.

## 5. Pre-deploy probe (the build is what it claims to be)

    python3 scripts/smoke/predeploy.py \
        --binary <tree>/.local/dist/ZcodeGateway --version X.Y.Z.W --build <sha>

- Starts that exact binary on a scratch port with a throwaway config and
  checks the reported version **and** build stamp, /health, and a chat
  request carried all the way to the pool. It must print `probe ok`;
  `MISMATCH` means a stale build or stale bytecode and the deploy must not
  proceed.
- Make sure no earlier probe is still listening on the probe port
  (`ss -Hltn | grep 18499`): a leftover 3.2.0.11 probe answered the
  3.2.0.12 probe for three runs before anyone noticed.

## 6. Deploy

- `EXPECTED_NEW` in `deploy_X.sh` is the sha256 from the build's
  `checksums-linux.sha256`; `EXPECT_VER` is the release version.
- Order, every step a gate: back up the binary and config to
  `/root/azc-pre-X.Y.Z.W-<utc>`; no generator worker running; socket gate
  (two consecutive readings of zero transferring connections, 3 s apart);
  swap by `mv`; `systemctl restart`; wait up to 60 s for the version
  endpoint (startup takes several seconds; checking once after 4 s caused
  the 2026-12-22 rollback); `NRestarts=0`; the version equals
  `EXPECT_VER`; a real chat request returns 200. Any failure rolls back
  to the backup.
- A generator worker in flight aborts the script **before any change**:
  wait for it to finish and rerun. A restart can take over a minute: the
  service's graceful shutdown waits up to `TimeoutStopSec` for streams.
- The old process logs one `CancelledError ... graceful shutdown exceeded`
  traceback when that timer expires. It belongs to the old PID; check the
  new one separately.

## 7. Verify live, then clean up

    curl -sk https://127.0.0.1:8443/health
    curl -sk https://127.0.0.1:8443/

- Confirm `version` and `build` on the root endpoint, `systemctl is-active`,
  `NRestarts=0`, and no tracebacks or 500s from the **new** PID.
- Exercise whatever the release changed against real data, not a test
  fixture (3.2.0.12's analytics fix only showed on the 83k-row ledger).
- Keep the backup directory the successful run created; remove only the
  duplicate an aborted first attempt leaves behind, after confirming the
  two are byte-identical.
- **Check the disk.** Each build tree under `/opt/autozcoder/py-build/` is about
  1 GB (a venv and the PyInstaller output) and nothing removes them. After
  ten releases the box was at 98 % full with 849 MB free: one more build
  would have failed mid-write, and a SQLite ledger in WAL mode on a full
  disk is a corruption risk. Keep the current tree and the one before it
  (the next release's rsync base) and remove the rest:
  `df -h /` at every Gate 7.

## GitHub Actions

`release.yml` builds on `v*` tags and runs `frozen_local.py` itself. The Docker
path above exists because that workflow's build jobs were refused on the
account's artifact storage quota (2026-12-22); if it runs again it is the
preferred producer of the binary, and steps 5 to 7 stay the same with the
downloaded artifact in place of the build tree.
