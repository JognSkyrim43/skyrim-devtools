# SPDX-License-Identifier: GPL-3.0-or-later
"""Copy native/ into a local pc-build workspace and stamp build_id.h the way tools/pc-build does.

Usage: python tools/sync_native.py <repo> <workspace name>; prints the build id. Used by tools/deploy-local.ps1
when the game runs on this PC (no SSH test PC)."""
import hashlib, shutil, subprocess, sys
from pathlib import Path
repo = Path(sys.argv[1]); name = sys.argv[2]
dest = Path.home() / ".local/skyrim-devtools/pc-build" / name / "src"
files = {}
for directory in ("native",):
    for path in sorted((repo / directory).rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            files[path.relative_to(repo).as_posix()] = hashlib.sha1(path.read_bytes()).hexdigest()
git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True).stdout.strip()
sha = git("rev-parse", "--short=10", "HEAD") or "nogit"
dirty = "-dirty" if git("status", "--porcelain", "--", "native") else ""
digest = hashlib.sha1("".join(f"{f}={d}" for f, d in sorted(files.items())).encode()).hexdigest()[:10]
bid = f"{sha}{dirty}:{digest}"
dest.mkdir(parents=True, exist_ok=True)
for rel in files:
    target = dest / rel.removeprefix("native/")
    target.parent.mkdir(parents=True, exist_ok=True)
    src = repo / rel
    if not target.exists() or target.read_bytes() != src.read_bytes():
        shutil.copyfile(src, target)
stamp = f'#define DEVTOOLS_BUILD_ID "{bid}"\n'
h = dest / "build_id.h"
if not h.exists() or h.read_text() != stamp:
    h.write_text(stamp)
print(bid)
