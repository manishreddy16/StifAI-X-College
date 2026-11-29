"""Administrator endpoints. Every route here requires an authenticated user with the admin role."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from api import enquiry_service as es
from api import source_registry as sr
from api.auth_service import AuthUser
from api.web_common import get_conn, no_store, require_admin, require_csrf_header

router = APIRouter(prefix="/api/v1/admin", tags=["admin"],
                   dependencies=[Depends(require_csrf_header), Depends(no_store), Depends(require_admin)])


class EnquiryUpdate(BaseModel):
    status: str | None = Field(default=None, max_length=40)
    admin_notes: str | None = Field(default=None, max_length=20000)


class ProgrammeCreate(BaseModel):
    name: str = Field(default="", max_length=400)


class ProgrammeUpdate(BaseModel):
    is_active: Any = None


class SourceReview(BaseModel):
    evidence_notes: str = Field(default="", max_length=10000)
    reason: str = Field(default="", max_length=5000)
    academic_year: str | None = Field(default=None, min_length=4, max_length=20)


@router.get("/stats")
def stats(conn=Depends(get_conn)):
    return es.stats(conn)


@router.get("/enquiries")
def list_enquiries(status: str | None = None, programme_id: int | None = None, q: str | None = Query(default=None, max_length=200),
                   page: int = Query(default=1, ge=1, le=100000), page_size: int = Query(default=20, ge=1, le=es.MAX_PAGE_SIZE),
                   conn=Depends(get_conn)):
    return es.list_enquiries(conn, status=status or None, programme_id=programme_id, q=q, page=page, page_size=page_size)


@router.get("/enquiries/{enquiry_id}")
def get_enquiry(enquiry_id: int, conn=Depends(get_conn)):
    return {"enquiry": es.get_enquiry(conn, enquiry_id)}


@router.patch("/enquiries/{enquiry_id}")
def update_enquiry(enquiry_id: int, body: EnquiryUpdate, conn=Depends(get_conn)):
    return {"enquiry": es.update_enquiry(conn, enquiry_id, status=body.status, admin_notes=body.admin_notes)}


@router.get("/programmes")
def programmes(conn=Depends(get_conn)):
    return {"items": es.list_programmes(conn, active_only=False)}


@router.post("/programmes", status_code=201)
def add_programme(body: ProgrammeCreate, conn=Depends(get_conn)):
    return {"programme": es.add_programme(conn, body.name)}


@router.patch("/programmes/{programme_id}")
def update_programme(programme_id: int, body: ProgrammeUpdate, conn=Depends(get_conn)):
    if body.is_active not in (True, False):
        from api.errors import ValidationFailed
        raise ValidationFailed({"is_active": "Send true or false."})
    return {"programme": es.set_programme_active(conn, programme_id, body.is_active)}


@router.get("/sources")
def list_sources(status: str | None = None, active: bool | None = None,
                 page: int = Query(default=1, ge=1, le=100000),
                 page_size: int = Query(default=20, ge=1, le=100), conn=Depends(get_conn)):
    return sr.list_sources(conn, status=status, active=active, page=page, page_size=page_size)


@router.get("/sources/{source_id}")
def get_source(source_id: str, conn=Depends(get_conn)):
    return {"source": sr.get_source(conn, source_id)}


@router.get("/sources/{source_id}/history")
def source_history(source_id: str, conn=Depends(get_conn)):
    source = sr.get_source(conn, source_id)
    return {"source_id": source_id, "items": source["history"]}


def _decide_source(source_id: str, target: str, body: SourceReview, reviewer: AuthUser, conn):
    notes = body.evidence_notes if target == "VERIFIED" else body.reason
    return {"source": sr.review_source(
        conn, source_id, target=target, reviewer_id=reviewer.id, reviewer_email=reviewer.email,
        notes=notes, academic_year=body.academic_year,
    )}


@router.post("/sources/{source_id}/verify")
def verify_source(source_id: str, body: SourceReview, reviewer: AuthUser = Depends(require_admin), conn=Depends(get_conn)):
    return _decide_source(source_id, "VERIFIED", body, reviewer, conn)


@router.post("/sources/{source_id}/outdated")
def mark_source_outdated(source_id: str, body: SourceReview, reviewer: AuthUser = Depends(require_admin), conn=Depends(get_conn)):
    return _decide_source(source_id, "OUTDATED", body, reviewer, conn)


@router.post("/sources/{source_id}/conflict")
def mark_source_conflicting(source_id: str, body: SourceReview, reviewer: AuthUser = Depends(require_admin), conn=Depends(get_conn)):
    return _decide_source(source_id, "CONFLICTING", body, reviewer, conn)


@router.post("/sources/{source_id}/reject")
def reject_source(source_id: str, body: SourceReview, reviewer: AuthUser = Depends(require_admin), conn=Depends(get_conn)):
    return _decide_source(source_id, "REJECTED", body, reviewer, conn)


@router.post("/sources/{source_id}/reopen")
def reopen_source(source_id: str, body: SourceReview, reviewer: AuthUser = Depends(require_admin), conn=Depends(get_conn)):
    if not body.reason.strip():
        from api.errors import ValidationFailed
        raise ValidationFailed({"reason": "A reason is required to reopen a source."})
    result = sr.review_source(conn, source_id, target="OFFICIAL_UNVERIFIED", reviewer_id=reviewer.id,
                              reviewer_email=reviewer.email, notes=body.reason, academic_year=body.academic_year,
                              action="REOPENED")
    return {"source": result}
