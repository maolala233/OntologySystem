#!/usr/bin/env python3
"""Generate distributed skill packages from canonical sources.

Canonical SKILL.md lives beside the backend service:
  src/backend/app/services/ontology_platform_skill.md
Canonical scripts/references live in skills/ontology-platform-retrieval.
Run without --check to update both distribution trees; --check exits 1 on drift.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CANON_SKILL = ROOT / "src/backend/app/services/ontology_platform_skill.md"
SOURCE_SKILL = ROOT / "skills/ontology-platform-retrieval"
DIST_DIRS = [ROOT / ".dsh/skills/ontology-platform-retrieval"]
TARGETS = [SOURCE_SKILL / "SKILL.md", *(d / "SKILL.md" for d in DIST_DIRS)]


def sync(check: bool = False) -> int:
    canonical = CANON_SKILL.read_text(encoding="utf-8")
    drift = []
    for target in TARGETS:
        if not target.exists() or target.read_text(encoding="utf-8") != canonical:
            if check:
                drift.append(str(target.relative_to(ROOT)))
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(canonical, encoding="utf-8")
                print("synced", target.relative_to(ROOT))
    for folder in ("scripts", "references"):
        src = SOURCE_SKILL / folder
        if not src.exists():
            continue
        for path in sorted(src.glob("*")):
            if not path.is_file() or path.name == "__pycache__" or path.suffix == ".pyc":
                continue
            for dist in DIST_DIRS:
                dest = dist / folder / path.name
                same = dest.exists() and dest.read_bytes() == path.read_bytes()
                if not same:
                    if check:
                        drift.append(str(dest.relative_to(ROOT)))
                    else:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(path, dest)
                        print("copied", dest.relative_to(ROOT))
    if check and drift:
        print("skill drift:\n  " + "\n  ".join(drift), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(sync("--check" in sys.argv))
