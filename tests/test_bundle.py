"""Tests for deterministic bundles and the revision store."""
from __future__ import annotations

from pathlib import Path

import pytest

from deploylane.bundle import (
    CONFLICT, CREATE, UNCHANGED, UPDATE,
    build_bundle, canonical_json, classify, hash_matches, sha256_text,
)
from deploylane.deployspec import DeployTarget
from deploylane.revisions import (
    RevisionError, get_revision, list_revisions, restore_revision, save_revision,
)


def _base(tmp_path: Path, compose: str = "services: {}\n", script: str = "#!/bin/sh\n") -> Path:
    base = tmp_path / ".deploylane"
    (base / "compose").mkdir(parents=True)
    (base / "scripts").mkdir()
    (base / "compose" / "plain.yml").write_text(compose)
    (base / "scripts" / "deploy.sh").write_text(script)
    return base


def _target(**kw) -> DeployTarget:
    return DeployTarget(name="prod", host="h", user="u", deploy_dir="/srv/app", **kw)


# ─── determinism ──────────────────────────────────────────────────────────────

def test_same_files_give_same_revision_anywhere(tmp_path):
    a = build_bundle(_base(tmp_path / "a"), _target())
    b = build_bundle(_base(tmp_path / "b"), _target())
    assert a.revision == b.revision
    assert len(a.revision) == 64


def test_revision_is_independent_of_target_identity(tmp_path):
    base = _base(tmp_path)
    prod = build_bundle(base, _target())
    staging = build_bundle(base, DeployTarget(name="staging", host="other", user="x", deploy_dir="/x"))
    assert prod.revision == staging.revision


def test_any_content_change_changes_revision(tmp_path):
    base = _base(tmp_path)
    before = build_bundle(base, _target()).revision
    (base / "compose" / "plain.yml").write_text("services: {}\n\n")
    assert build_bundle(base, _target()).revision != before


def test_server_filename_is_part_of_revision(tmp_path):
    base = _base(tmp_path)
    default = build_bundle(base, _target())
    renamed = build_bundle(base, _target(compose_file="compose.prod.yml"))
    assert default.revision != renamed.revision
    assert renamed.get("compose.prod.yml") is not None


def test_bundle_uses_strategy_compose_with_plain_fallback(tmp_path):
    base = _base(tmp_path)
    assert build_bundle(base, _target(strategy="bluegreen")).get("docker-compose.yml").source == "compose/plain.yml"
    (base / "compose" / "bluegreen.yml").write_text("services: {bg: {}}\n")
    assert build_bundle(base, _target(strategy="bluegreen")).get("docker-compose.yml").source == "compose/bluegreen.yml"


def test_manifest_is_sorted_and_canonical(tmp_path):
    bundle = build_bundle(_base(tmp_path), _target())
    names = [f["name"] for f in bundle.manifest()["files"]]
    assert names == sorted(names)
    assert canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'


# ─── three-way classification ─────────────────────────────────────────────────

L, R, B = sha256_text("local"), sha256_text("remote"), sha256_text("base")


def test_classify_create_when_remote_absent():
    assert classify(L, None, None) == CREATE


def test_classify_unchanged_when_remote_equals_local():
    assert classify(L, L, None) == UNCHANGED
    assert classify(L, L, B) == UNCHANGED


def test_classify_update_when_server_untouched_since_last_sync():
    assert classify(L, B, B) == UPDATE


def test_classify_conflict_when_server_drifted():
    assert classify(L, R, B) == CONFLICT


def test_classify_conflict_when_never_synced():
    assert classify(L, R, None) == CONFLICT


def test_hash_matches_accepts_legacy_16_char_prefix():
    assert hash_matches(B, B[:16])
    assert not hash_matches(B, L[:16])
    assert not hash_matches(B, None)
    assert not hash_matches(B, "")


# ─── revision store ───────────────────────────────────────────────────────────

def test_save_is_idempotent_and_roundtrips(tmp_path):
    base = _base(tmp_path)
    bundle = build_bundle(base, _target())
    rev = save_revision(base, bundle)
    assert save_revision(base, bundle) == rev == bundle.revision

    loaded = get_revision(base, rev[:10])
    assert loaded.id == rev
    assert loaded.bundle.revision == rev
    assert [r.id for r in list_revisions(base)] == [rev]


def test_restore_writes_exact_bytes_back(tmp_path):
    base = _base(tmp_path, compose="v1\n")
    rev = save_revision(base, build_bundle(base, _target()))
    (base / "compose" / "plain.yml").write_text("v2\n")

    restore_revision(base, get_revision(base, rev))

    assert (base / "compose" / "plain.yml").read_text() == "v1\n"
    assert build_bundle(base, _target()).revision == rev


def test_tampered_revision_is_rejected(tmp_path):
    base = _base(tmp_path)
    rev = save_revision(base, build_bundle(base, _target()))
    (base / "revisions" / rev / "files" / "docker-compose.yml").write_text("tampered\n")

    with pytest.raises(RevisionError, match="corrupt"):
        get_revision(base, rev)
    assert list_revisions(base) == []


def test_unknown_and_ambiguous_prefix(tmp_path):
    base = _base(tmp_path)
    with pytest.raises(RevisionError, match="No revision"):
        get_revision(base, "abc")
    save_revision(base, build_bundle(base, _target()))
    (base / "compose" / "plain.yml").write_text("other\n")
    save_revision(base, build_bundle(base, _target()))
    with pytest.raises(RevisionError):
        get_revision(base, "")
