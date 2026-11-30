"""Database-backed source registry and explicit review lifecycle."""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from api import db
from api.errors import Conflict, NotFound, ValidationFailed

STATUSES = ("OFFICIAL_UNVERIFIED", "VERIFIED", "OUTDATED", "CONFLICTING", "REJECTED")
_ALLOWED = {
    "OFFICIAL_UNVERIFIED": {"VERIFIED", "OUTDATED", "CONFLICTING", "REJECTED"},
    "VERIFIED": {"OFFICIAL_UNVERIFIED", "OUTDATED", "CONFLICTING", "REJECTED"},
    "OUTDATED": {"OFFICIAL_UNVERIFIED", "CONFLICTING", "REJECTED"},
    "CONFLICTING": {"VERIFIED", "OUTDATED", "REJECTED", "OFFICIAL_UNVERIFIED"},
    # Rejection can only be reopened for review; it cannot jump directly to verified.
    "REJECTED": {"OFFICIAL_UNVERIFIED"},
}
_TRACKING = {"fbclid", "gclid"}


def canonicalize_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except (ValueError, AttributeError):
        host = ""
        parsed = urlsplit("")
    if parsed.scheme.lower() not in {"http", "https"} or host not in {"svce.edu.in", "www.svce.edu.in"}:
        raise ValidationFailed({"canonical_url": "Use an HTTP(S) URL on svce.edu.in."})
    if parsed.username or parsed.password:
        raise ValidationFailed({"canonical_url": "Credentials are not allowed in source URLs."})
    if port not in (None, 80, 443):
        raise ValidationFailed({"canonical_url": "Nonstandard URL ports are not allowed."})
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in _TRACKING]
    query.sort()
    return urlunsplit(("https", "svce.edu.in", path, urlencode(query, doseq=True), ""))


def _now() -> datetime:
    return db.db_timestamp(db.utcnow())


def _record_history(conn, *, source_id, old_status, new_status, action, reviewer_id=None,
                    reviewer_email=None, notes="", content_hash=None, now=None):
    conn.execute(
        """INSERT INTO source_review_history
           (source_id, from_status, to_status, action, reviewer_id, reviewer_email, notes, content_hash, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (source_id, old_status, new_status, action, reviewer_id, reviewer_email, notes, content_hash, now or _now()),
    )


def _get(conn, source_id: str):
    row = conn.execute("SELECT * FROM source_registry WHERE source_id = ?", (source_id,)).fetchone()
    if row is None:
        raise NotFound("Source was not found.")
    return dict(zip(row.keys(), (row[k] for k in row.keys())))


def register_discovery(conn, observations: list[dict], *, active_urls: set[str] | None = None,
                       now: datetime | None = None) -> dict:
    """Record crawled SVCE URLs. Crawling never grants VERIFIED status."""
    timestamp = db.db_timestamp(now or db.utcnow())
    created = changed = checked = deactivated = reactivated = 0
    source_bindings: dict[str, dict[str, str | None]] = {}
    active_canonical = {canonicalize_url(url) for url in active_urls} if active_urls is not None else None
    with db.transaction(conn, immediate=True):
        for item in observations:
            url = canonicalize_url(str(item.get("url", "")))
            title = str(item.get("title") or "")[:500]
            digest = item.get("content_hash")
            if digest and not re.fullmatch(r"[0-9a-f]{64}", str(digest)):
                digest = None
            successful = bool(item.get("success"))
            category = "pdf" if urlsplit(url).path.lower().endswith(".pdf") else "web"
            conn.lock_key("stif-source-registry:" + url)
            existing = conn.execute("SELECT * FROM source_registry WHERE canonical_url = ?", (url,)).fetchone()
            if existing is None:
                source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, url))
                conn.execute(
                    """INSERT INTO source_registry
                       (source_id, canonical_url, page_title, source_category, content_hash,
                        first_discovered_at, last_successfully_checked_at, last_content_change_at,
                        verification_status, is_active, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OFFICIAL_UNVERIFIED', TRUE, ?, ?)""",
                    (source_id, url, title, category, digest, timestamp,
                     timestamp if successful else None, timestamp if digest else None, timestamp, timestamp),
                )
                _record_history(conn, source_id=source_id, old_status=None, new_status="OFFICIAL_UNVERIFIED",
                                action="DISCOVERED", notes="Discovered by ingestion; not verified.",
                                content_hash=digest, now=timestamp)
                created += 1
                checked += int(successful)
                source_bindings[url] = {
                    "source_id": source_id,
                    "content_hash": digest,
                    "academic_year": None,
                    "verification_status": "OFFICIAL_UNVERIFIED",
                }
                continue
            old_hash = existing["content_hash"]
            old_status = existing["verification_status"]
            was_active = bool(existing["is_active"])
            hash_changed = bool(digest and old_hash and digest != old_hash)
            new_status = "OFFICIAL_UNVERIFIED" if hash_changed and old_status == "VERIFIED" else old_status
            conn.execute(
                """UPDATE source_registry SET page_title = CASE WHEN ? = '' THEN page_title ELSE ? END,
                   source_category = ?, content_hash = COALESCE(?, content_hash),
                   last_successfully_checked_at = CASE WHEN ? THEN ? ELSE last_successfully_checked_at END,
                   last_content_change_at = CASE WHEN ? THEN ? ELSE last_content_change_at END,
                   verification_status = ?, reviewer_id = CASE WHEN ? THEN NULL ELSE reviewer_id END,
                   reviewer_email = CASE WHEN ? THEN NULL ELSE reviewer_email END,
                   reviewed_at = CASE WHEN ? THEN NULL ELSE reviewed_at END,
                   is_active = TRUE, updated_at = ? WHERE source_id = ?""",
                (title, title, category, digest, successful, timestamp, hash_changed, timestamp,
                 new_status, hash_changed and old_status == "VERIFIED", hash_changed and old_status == "VERIFIED",
                 hash_changed and old_status == "VERIFIED", timestamp, existing["source_id"]),
            )
            if hash_changed:
                action = "CONTENT_CHANGED_REVIEW_REQUIRED" if old_status == "VERIFIED" else "CONTENT_CHANGED"
                _record_history(conn, source_id=existing["source_id"], old_status=old_status, new_status=new_status,
                                action=action, notes="Source content hash changed during ingestion.",
                                content_hash=digest, now=timestamp)
                changed += 1
            if not was_active:
                reactivated += 1
                _record_history(conn, source_id=existing["source_id"], old_status=old_status,
                                new_status=old_status, action="SOURCE_REACTIVATED",
                                notes="Source was rediscovered by ingestion.", content_hash=digest, now=timestamp)
            checked += int(successful)
            source_bindings[url] = {"source_id": existing["source_id"],
                                    "content_hash": digest or old_hash,
                                    "academic_year": existing["academic_year"],
                                    "verification_status": new_status}
        if active_canonical is not None:
            rows = conn.execute("SELECT source_id, canonical_url, verification_status FROM source_registry WHERE is_active = TRUE").fetchall()
            for row in rows:
                if row["canonical_url"] not in active_canonical:
                    conn.execute("UPDATE source_registry SET is_active = FALSE, updated_at = ? WHERE source_id = ?",
                                 (timestamp, row["source_id"]))
                    _record_history(conn, source_id=row["source_id"], old_status=row["verification_status"],
                                    new_status=row["verification_status"], action="SOURCE_DEACTIVATED",
                                    notes="Absent from confirmed complete discovery.", now=timestamp)
                    deactivated += 1
    return {"created": created, "content_changed": changed, "successfully_checked": checked,
            "deactivated": deactivated, "reactivated": reactivated,
            "source_bindings": source_bindings}


def list_sources(conn, *, status: str | None = None, active: bool | None = None,
                 page: int = 1, page_size: int = 20) -> dict:
    if status is not None and status not in STATUSES:
        raise ValidationFailed({"status": "Unknown verification status."})
    where, params = [], []
    if status:
        where.append("verification_status = ?"); params.append(status)
    if active is not None:
        where.append("is_active = ?"); params.append(active)
    clause = " WHERE " + " AND ".join(where) if where else ""
    total = conn.execute("SELECT COUNT(*) AS n FROM source_registry" + clause, params).fetchone()["n"]
    rows = conn.execute("SELECT * FROM source_registry" + clause +
                        " ORDER BY updated_at DESC, source_id LIMIT ? OFFSET ?",
                        [*params, page_size, (page - 1) * page_size]).fetchall()
    return {"items": [dict(zip(r.keys(), (r[k] for k in r.keys()))) for r in rows],
            "page": page, "page_size": page_size, "total": total}


def get_source(conn, source_id: str) -> dict:
    source = _get(conn, source_id)
    history = conn.execute("SELECT * FROM source_review_history WHERE source_id = ? ORDER BY id", (source_id,)).fetchall()
    source["history"] = [dict(zip(r.keys(), (r[k] for k in r.keys()))) for r in history]
    return source


def review_source(conn, source_id: str, *, target: str, reviewer_id: int,
                  reviewer_email: str, notes: str, academic_year: str | None = None,
                  action: str | None = None) -> dict:
    if target not in STATUSES:
        raise ValidationFailed({"status": "Unknown verification status."})
    if target in {"OUTDATED", "CONFLICTING", "REJECTED"} and not notes.strip():
        raise ValidationFailed({"reason": "A reason is required for this decision."})
    if target == "VERIFIED" and not notes.strip():
        raise ValidationFailed({"evidence_notes": "Evidence notes are required for approval."})
    with db.transaction(conn, immediate=True):
        conn.lock_key("stif-source-review:" + source_id)
        current = _get(conn, source_id)
        old = current["verification_status"]
        if target not in _ALLOWED[old]:
            raise Conflict(f"Transition from {old} to {target} is not allowed.", code="invalid_source_transition")
        if old == "REJECTED" and target != "OFFICIAL_UNVERIFIED":
            raise Conflict("Rejected sources must be explicitly reopened before review.", code="reopen_required")
        now = _now()
        status_action = action or ("REOPENED" if target == "OFFICIAL_UNVERIFIED" else "REVIEW_DECISION")
        conn.execute(
            """UPDATE source_registry SET verification_status = ?, reviewer_id = ?, reviewer_email = ?,
               reviewed_at = ?, evidence_notes = ?, reason = ?, academic_year = COALESCE(?, academic_year), updated_at = ?
               WHERE source_id = ?""",
            (target, reviewer_id, reviewer_email, now,
             notes if target == "VERIFIED" else current["evidence_notes"],
             notes if target in {"OUTDATED", "CONFLICTING", "REJECTED"} else "",
             academic_year, now, source_id),
        )
        _record_history(conn, source_id=source_id, old_status=old, new_status=target,
                        action=status_action, reviewer_id=reviewer_id, reviewer_email=reviewer_email,
                        notes=notes, content_hash=current["content_hash"], now=now)
    return _get(conn, source_id)
