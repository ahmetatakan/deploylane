"""Deterministic deploy bundles.

A bundle is the exact set of files that `deploy push` places on a server for
one target. It is built by a pure function of the local files, and its
revision id is a content hash: the same files always give the same revision,
on any machine, for any target.

The server `.env` is deliberately not part of a bundle: it holds runtime state
(ACTIVE_COLOR, image tags) and secrets, and is never overwritten by a push.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .deployspec import DeployTarget

MANIFEST_VERSION = 1

# Sync actions, see classify()
CREATE = "create"
UPDATE = "update"
UNCHANGED = "unchanged"
CONFLICT = "conflict"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def canonical_json(data: Any) -> str:
    """Serialize to JSON with a single stable byte representation."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def hash_matches(current: Optional[str], recorded: Optional[str]) -> bool:
    """Compare a full sha256 with a recorded one.

    State files written by older versions store a 16-char prefix, so a
    recorded hash matches when the current hash starts with it.
    """
    if not current or not recorded:
        return False
    return current.startswith(recorded)


@dataclass(frozen=True)
class BundleFile:
    name: str      # server-side filename, relative to deploy_dir
    source: str    # local path relative to .deploylane/, e.g. "compose/plain.yml"
    content: bytes

    @property
    def sha256(self) -> str:
        return sha256_bytes(self.content)

    @property
    def text(self) -> str:
        return self.content.decode("utf-8")


@dataclass(frozen=True)
class Bundle:
    files: Tuple[BundleFile, ...]  # sorted by name

    def manifest(self) -> Dict[str, Any]:
        return {
            "version": MANIFEST_VERSION,
            "files": [
                {"name": f.name, "sha256": f.sha256, "bytes": len(f.content)}
                for f in self.files
            ],
        }

    @property
    def revision(self) -> str:
        """Content address of the bundle: sha256 of its canonical manifest."""
        return sha256_text(canonical_json(self.manifest()))

    def hashes(self) -> Dict[str, str]:
        return {f.name: f.sha256 for f in self.files}

    def get(self, name: str) -> Optional[BundleFile]:
        return next((f for f in self.files if f.name == name), None)


def compose_source(base: Path, strategy: str) -> Path:
    """Local compose file for a strategy, falling back to plain.yml."""
    src = base / "compose" / f"{strategy}.yml"
    if not src.exists():
        src = base / "compose" / "plain.yml"
    return src


def build_bundle(base: Path, target: DeployTarget) -> Bundle:
    """Build the bundle for one target from the files under `.deploylane/`.

    Files that do not exist locally are left out.
    """
    strategy = (target.strategy or "plain").strip() or "plain"
    candidates = [
        (target.compose_file, compose_source(base, strategy)),
        (target.deploy_script, base / "scripts" / "deploy.sh"),
    ]
    files = []
    for name, src in candidates:
        if not src.exists():
            continue
        files.append(BundleFile(
            name=name,
            source=src.relative_to(base).as_posix(),
            content=src.read_bytes(),
        ))
    files.sort(key=lambda f: f.name)
    return Bundle(files=tuple(files))


def classify(local: str, remote: Optional[str], base: Optional[str]) -> str:
    """Three-way decision for one file. All arguments are sha256 hashes.

    local   what push would write
    remote  what is on the server now (None: file absent)
    base    what the server had at the last pull or push (None: never synced)

      remote absent            -> CREATE
      remote == local          -> UNCHANGED
      remote == base           -> UPDATE    (server untouched since last sync)
      otherwise                -> CONFLICT  (server changed behind our back,
                                             or was never synced)
    """
    if remote is None:
        return CREATE
    if remote == local:
        return UNCHANGED
    if hash_matches(remote, base):
        return UPDATE
    return CONFLICT
