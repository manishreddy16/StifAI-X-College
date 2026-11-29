"""Fail-closed production eligibility for registry-backed retrieval evidence."""

from __future__ import annotations

import json
import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Any

from api import db
from api import retrieval_quality as quality
from api.artifact_storage import S3ArtifactStorage, StorageError
from api.source_registry import canonicalize_url

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = ROOT / "data" / "source_registry" / "snapshot.json"
GENERATION_MARKER_PATH = ROOT / "data" / ".active_artifact_generation.json"


def _requires_verified_source_registry() -> bool:
    return os.getenv("STIF_ENV", "").strip().lower() in {"staging", "prod", "production"}


def _snapshot(index_status: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    raw = SNAPSHOT_PATH.read_bytes()
    try:
        payload = json.loads(raw)
        marker = json.loads(GENERATION_MARKER_PATH.read_text(encoding="utf-8"))
        generation = marker.get("generation") if isinstance(marker, dict) else None
        index_rel = marker.get("index_path") if isinstance(marker, dict) else None
        index_digest = marker.get("index_sha256") if isinstance(marker, dict) else None
        snapshot_digest = marker.get("snapshot_sha256") if isinstance(marker, dict) else None
        if not isinstance(marker, dict) or marker.get("version") != 1:
            raise StorageError("Invalid local artifact generation marker")
        if (not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation)
                or payload.get("generation") != generation
                or not isinstance(index_rel, str)
                or index_rel not in {"index_fast/chunks.jsonl", "index/chunks.jsonl"}
                or not isinstance(index_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", index_digest)
                or not isinstance(snapshot_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_digest)
                or hashlib.sha256(raw).hexdigest() != snapshot_digest):
            raise StorageError("Invalid source snapshot generation")
        bound_index_path = (ROOT / "data" / Path(index_rel)).resolve()
        data_root = (ROOT / "data").resolve()
        if not bound_index_path.is_relative_to(data_root):
            raise StorageError("Invalid source snapshot index binding")
        if index_status is not None:
            if (index_status.get("sha256") != index_digest
                    or not index_status.get("source")
                    or Path(index_status["source"]).resolve() != bound_index_path):
                raise StorageError("The loaded retrieval state differs from its registry snapshot generation")
        elif hashlib.sha256(bound_index_path.read_bytes()).hexdigest() != index_digest:
            raise StorageError("The local index differs from its registry snapshot generation")
        validated = S3ArtifactStorage._validate_registry_snapshot(raw, generation)
    except (ValueError, TypeError, AttributeError, StorageError):
        raise ValueError("The active source registry snapshot is invalid.") from None
    records = {item["source_id"]: item for item in validated["sources"]}
    if len(records) != len(validated["sources"]):
        raise ValueError("The active source registry snapshot has duplicate identities.")
    return records


def _identity_matches(ref: dict[str, Any]) -> bool:
    source_id, digest = ref.get("source_id"), ref.get("content_hash")
    url, recorded_canonical = ref.get("url"), ref.get("canonical_url")
    if (not isinstance(source_id, str) or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest) or not isinstance(url, str)
            or not isinstance(recorded_canonical, str)):
        return False
    try:
        canonical = canonicalize_url(url)
    except Exception:
        return False
    # The actual database-issued identity is carried through the index and
    # matched to both snapshot and live registry records below. URL alone
    # never grants approval.
    return bool(source_id.strip()) and recorded_canonical == canonical


def prepare_verified_hit_filter(query: str | None = None, *, index_status: dict[str, Any] | None = None):
    """Build a request-scoped filter from one snapshot and one live DB read.

    Applying this callback during ranking prevents ineligible rows from
    consuming the retrieval candidate limit or diversity slots.
    """
    if not _requires_verified_source_registry():
        return None
    requested_years = set(quality.extract_academic_years(query or ""))
    try:
        snapshot = _snapshot(index_status)
        with db.session() as conn:
            rows = conn.execute(
                "SELECT source_id, canonical_url, content_hash, verification_status, is_active, academic_year "
                "FROM source_registry"
            ).fetchall()
        current = {row["source_id"]: dict(zip(row.keys(), (row[k] for k in row.keys()))) for row in rows}
    except Exception as exc:
        LOGGER.error("Registry eligibility unavailable (error_type=%s).", type(exc).__name__)
        return lambda _hit: None

    def filter_hit(hit: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(hit, dict):
            return None
        refs = hit.get("source_refs")
        if not isinstance(refs, list):
            refs = [hit]
        eligible_refs = []
        for ref in refs:
            if not isinstance(ref, dict) or not _identity_matches(ref):
                continue
            source_id = ref["source_id"]
            frozen, live = snapshot.get(source_id), current.get(source_id)
            if (not frozen or not live or frozen.get("verification_status") != "VERIFIED"
                    or frozen.get("is_active") is not True
                    or live.get("verification_status") != "VERIFIED" or not bool(live.get("is_active"))
                    or not ref.get("content_hash") or ref["content_hash"] != frozen.get("content_hash")
                    or ref["content_hash"] != live.get("content_hash")
                    or frozen.get("academic_year") != live.get("academic_year")
                    or (requested_years and frozen.get("academic_year") not in requested_years)
                    or frozen.get("canonical_url") != live.get("canonical_url")
                    or ref.get("canonical_url") != live.get("canonical_url")):
                continue
            eligible_refs.append({**ref, "academic_year": frozen.get("academic_year")})
        if not eligible_refs:
            return None
        clone = dict(hit)
        clone["source_refs"] = eligible_refs
        # A deduplicated chunk's primary source may be unapproved. Public
        # citation helpers must use only the surviving references.
        clone.update({key: eligible_refs[0].get(key) for key in
                      ("source_id", "content_hash", "url", "title", "doc_id") if key in eligible_refs[0]})
        return clone

    return filter_hit


def filter_verified_hits(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compatibility helper for filtering already retrieved rows in isolation."""
    filter_hit = prepare_verified_hit_filter()
    return hits if filter_hit is None else [row for hit in hits if (row := filter_hit(hit)) is not None]
