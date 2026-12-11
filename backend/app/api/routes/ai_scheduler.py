"""API routes for AI NLP constraint parsing, intelligent rescheduling, preview/approve/reject, and rollback."""
from typing import List

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.schemas.ai_constraints import (
    ApprovePreviewResponse,
    NLPParseRequest,
    NLPParseResponse,
    PreviewGenerateOrRescheduleRequest,
    PreviewResultResponse,
    RollbackResponse,
    ScheduleVersionItem,
)
from app.services.nlp_constraint_parser import parse_natural_language_constraints
from app.services.rescheduler_service import (
    approve_preview,
    get_import,
    store_import,
    list_schedule_versions,
    preview_ai_generate_or_reschedule,
    reject_preview,
    rollback_to_schedule,
)

from app.api.routes.imports import _parse_xlsx, MAX_IMPORT_BYTES
from app.services.timetable_import import imported_timetable

router = APIRouter(prefix="/api/ai", tags=["ai-scheduler"])


@router.post("/import-timetable")
def import_excel_timetable(file: UploadFile = File(...), db: Session = Depends(get_db)):
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(422, "Choose an Excel .xlsx workbook.")
    content = file.file.read(MAX_IMPORT_BYTES + 1)
    if len(content) > MAX_IMPORT_BYTES:
        raise HTTPException(413, "Choose an Excel workbook under 10 MB.")
    try:
        sessions, semesters = imported_timetable(db, _parse_xlsx(content))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        "import_id": store_import(sessions, semesters),
        "semesters": semesters,
        "session_count": len(sessions),
    }


@router.post("/parse-constraints", response_model=NLPParseResponse)
def parse_constraints_endpoint(req: NLPParseRequest, db: Session = Depends(get_db)):
    try:
        imported = get_import(req.import_id) if req.import_id else None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return parse_natural_language_constraints(
        db=db,
        instruction=req.instruction,
        mode=req.mode,
        semester=req.semester,
        semesters=imported["semesters"] if imported else req.semesters,
        course_ids={s.course_id for s in imported["sessions"]} if imported else None,
    )


@router.post("/preview", response_model=PreviewResultResponse)
def preview_ai_schedule_endpoint(
    req: PreviewGenerateOrRescheduleRequest,
    db: Session = Depends(get_db),
):
    try:
        return preview_ai_generate_or_reschedule(db=db, req=req)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/approve/{preview_id}", response_model=ApprovePreviewResponse)
def approve_preview_endpoint(preview_id: str, db: Session = Depends(get_db)):
    try:
        return approve_preview(db=db, preview_id=preview_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/reject/{preview_id}")
def reject_preview_endpoint(preview_id: str):
    discarded = reject_preview(preview_id)
    return {"status": "REJECTED", "discarded": discarded}


@router.get("/versions", response_model=List[ScheduleVersionItem])
def list_versions_endpoint(db: Session = Depends(get_db)):
    return list_schedule_versions(db=db)


@router.post("/rollback/{schedule_id}", response_model=RollbackResponse)
def rollback_endpoint(schedule_id: int, db: Session = Depends(get_db)):
    try:
        return rollback_to_schedule(db=db, schedule_id=schedule_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

