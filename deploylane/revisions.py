"""Local store of immutable, content-addressed deploy revisions.

Layout under `.deploylane/`:

  revisions/<revision>/manifest.json   deterministic, hashes to <revision>
  revisions/<revision>/meta.json       created_at + local source paths
  revisions/<revision>/files/<name>    exact bytes pushed to the server

A revision is written once and never modified. Saving the same bundle again
is a no-op, so revision ids are stable across machines and over time.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from .bundle import Bundle, BundleFile, canonical_json, sha256_bytes, sha256_text

REVISIONS_DIR = "revisions"


class RevisionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Revision:
    id: str
    created_at: str
    bundle: Bundle


def _root(base: Path) -> Path:
    return base / REVISIONS_DIR


def save_revision(base: Path, bundle: Bundle) -> str:
    """Persist a bundle. Returns its revision id. Idempotent."""
    rev = bundle.revision
    rev_dir = _root(base) / rev
    if (rev_dir / "manifest.json").exists():
        return rev

    files_dir = rev_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    for f in bundle.files:
        dst = files_dir / f.name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(f.content)

    meta = {
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": {f.name: f.source for f in bundle.files},
    }
    (rev_dir / "meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    # Written last: its presence marks the revision as complete.
    (rev_dir / "manifest.json").write_text(canonical_json(bundle.manifest()) + "\n", encoding="utf-8")
    return rev


def _load(rev_dir: Path) -> Revision:
    rev = rev_dir.name
    try:
        manifest: Dict[str, Any] = json.loads((rev_dir / "manifest.json").read_text(encoding="utf-8"))
        meta: Dict[str, Any] = json.loads((rev_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RevisionError(f"Revision {rev[:12]} is unreadable: {e}") from e

    if sha256_text(canonical_json(manifest)) != rev:
        raise RevisionError(f"Revision {rev[:12]} is corrupt: manifest does not hash to its id.")

    sources = meta.get("sources") or {}
    files: List[BundleFile] = []
    for entry in manifest.get("files") or []:
        name = str(entry["name"])
        try:
            content = (rev_dir / "files" / name).read_bytes()
        except OSError as e:
            raise RevisionError(f"Revision {rev[:12]} is missing file '{name}'.") from e
        if sha256_bytes(content) != entry["sha256"]:
            raise RevisionError(f"Revision {rev[:12]} is corrupt: '{name}' does not match its hash.")
        files.append(BundleFile(name=name, source=str(sources.get(name, "")), content=content))

    files.sort(key=lambda f: f.name)
    return Revision(id=rev, created_at=str(meta.get("created_at", "")), bundle=Bundle(files=tuple(files)))


def list_revisions(base: Path) -> List[Revision]:
    """All complete revisions, oldest first. Corrupt ones are skipped."""
    root = _root(base)
    if not root.exists():
        return []
    out: List[Revision] = []
    for rev_dir in root.iterdir():
        if not (rev_dir / "manifest.json").exists():
            continue
        try:
            out.append(_load(rev_dir))
        except RevisionError:
            continue
    out.sort(key=lambda r: (r.created_at, r.id))
    return out


def get_revision(base: Path, prefix: str) -> Revision:
    """Load one revision by id or unique id prefix. Verifies its integrity."""
    prefix = (prefix or "").strip().lower()
    if not prefix:
        raise RevisionError("Revision id is empty.")
    root = _root(base)
    matches = sorted(
        d for d in (root.iterdir() if root.exists() else [])
        if d.name.startswith(prefix) and (d / "manifest.json").exists()
    )
    if not matches:
        raise RevisionError(f"No revision matches '{prefix}'.")
    if len(matches) > 1:
        raise RevisionError(f"'{prefix}' is ambiguous: matches {len(matches)} revisions. Use a longer prefix.")
    return _load(matches[0])


def restore_revision(base: Path, revision: Revision) -> List[str]:
    """Write a revision's files back to their local source paths.

    Returns the relative paths that were written.
    """
    written: List[str] = []
    for f in revision.bundle.files:
        if not f.source:
            raise RevisionError(f"Revision {revision.id[:12]} has no source path for '{f.name}'.")
        dst = base / f.source
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(f.content)
        written.append(f.source)
    return written
