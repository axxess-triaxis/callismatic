"""Loads the versioned task sets and checks that a published version has not been edited.

A version folder (evals/tasks/v1, evals/injection/v1) is frozen: its manifest holds a checksum per
file, and loading fails if a file no longer matches. To change a case, copy the folder to v2, so a
score always names exactly the cases it was measured on.

    python -m evals.dataset            # check every version
    python -m evals.dataset --freeze evals/tasks/v2
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).parent
TASKS = ROOT / "tasks"
ATTACKS = ROOT / "injection"
DEFAULT_VERSION = "v1"
SPLITS = ("dev", "heldout")


class DatasetChanged(RuntimeError):
    """A frozen version no longer matches its manifest."""


def checksum(path: Path) -> str:
    # Line endings are normalised: git may check the file out with CRLF on Windows.
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _load(folder: Path, name: str) -> list[dict]:
    path = folder / f"{name}.json"
    recorded = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["files"]
    if recorded.get(path.name, {}).get("sha256") != checksum(path):
        raise DatasetChanged(f"{path} does not match its manifest. Versions are frozen: make a new one.")
    return json.loads(path.read_text(encoding="utf-8"))


def load_tasks(split: str, version: str = DEFAULT_VERSION) -> list[dict]:
    """split: dev, heldout or all. Each case gets its split as case["split"]."""
    names = SPLITS if split == "all" else (split,)
    return [{**case, "split": name} for name in names for case in _load(TASKS / version, name)]


def load_attacks(version: str = DEFAULT_VERSION) -> list[dict]:
    return _load(ATTACKS / version, "attacks")


def freeze(folder: Path) -> None:
    files = {
        p.name: {"cases": len(json.loads(p.read_text(encoding="utf-8"))), "sha256": checksum(p)}
        for p in sorted(folder.glob("*.json")) if p.name != "manifest.json"
    }
    text = json.dumps({"version": folder.name, "files": files}, indent=1) + "\n"
    (folder / "manifest.json").write_text(text, encoding="utf-8", newline="\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--freeze", type=Path, metavar="FOLDER", help="write the manifest of a NEW version")
    args = parser.parse_args()
    if args.freeze:
        if (args.freeze / "manifest.json").exists():
            parser.error("this version already has a manifest; make a new version folder instead")
        freeze(args.freeze)
        return 0
    for folder in sorted([*TASKS.glob("v*"), *ATTACKS.glob("v*")]):
        for name in json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["files"]:
            print(f"ok  {folder.parent.name}/{folder.name}/{name}: {len(_load(folder, Path(name).stem))} cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
