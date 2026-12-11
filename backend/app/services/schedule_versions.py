"""Shared selection and retention rules for saved timetable versions."""
from sqlalchemy.orm import Session

from app.models import GeneratedSchedule, Section, TimetableSession
from app.models.timetable import ScheduleStatus

MAX_SCHEDULE_VERSIONS = 5


def latest_sessions_by_semester(db: Session, semesters=None):
    rows = (
        db.query(TimetableSession, Section.semester)
        .join(GeneratedSchedule, TimetableSession.generated_schedule_id == GeneratedSchedule.id)
        .join(Section, TimetableSession.section_id == Section.id)
        .filter(GeneratedSchedule.status == ScheduleStatus.VALID, GeneratedSchedule.is_stale.is_(False))
        .order_by(GeneratedSchedule.generated_at.desc(), GeneratedSchedule.id.desc())
    )
    if semesters is not None:
        rows = rows.filter(Section.semester.in_(semesters))

    latest_ids = {}
    for session, semester in rows:
        current_id = latest_ids.setdefault(semester, session.generated_schedule_id)
        if session.generated_schedule_id == current_id:
            yield session, semester


def prune_schedule_versions(db: Session) -> None:
    """Trim history in the same transaction as a save."""
    db.flush()
    schedules = (
        db.query(GeneratedSchedule.id, GeneratedSchedule.status, GeneratedSchedule.is_stale)
        .order_by(GeneratedSchedule.generated_at.desc(), GeneratedSchedule.id.desc())
        .with_for_update()
        .all()
    )
    retained = [s for s in schedules if s.status == ScheduleStatus.VALID][:MAX_SCHEDULE_VERSIONS]
    retained_ids = {s.id for s in retained}
    expired = [s.id for s in schedules if s.id not in retained_ids]
    if not expired:
        return

    # Legacy semester-only runs can be the last saved timetable for a semester.
    # Carry those current sessions into the oldest retained active version.
    oldest_active = next((s for s in reversed(retained) if not s.is_stale), None)
    if oldest_active:
        for session, _ in latest_sessions_by_semester(db):
            if session.generated_schedule_id not in retained_ids:
                session.generated_schedule_id = oldest_active.id
        db.flush()

    db.query(TimetableSession).filter(TimetableSession.generated_schedule_id.in_(expired)).delete(synchronize_session=False)
    db.query(GeneratedSchedule).filter(GeneratedSchedule.id.in_(expired)).delete(synchronize_session=False)
