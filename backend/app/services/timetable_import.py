"""Resolve timetable worksheet rows against the department's scheduling data."""
from collections import defaultdict

from sqlalchemy.orm import Session

from app.models import Course, Room, Section, Teacher, Timeslot, TimetableSession
from app.scheduler.batches import normalize_batch_label
from app.services.nlp_constraint_parser import DAY_ALIASES

REQUIRED_COLUMNS = {"section", "course_code", "day", "slot_index", "room_number", "session_number"}


def imported_timetable(db: Session, rows: list[tuple[int, dict[str, str]]]):
    if not REQUIRED_COLUMNS.issubset(rows[0][1]):
        missing = ", ".join(sorted(REQUIRED_COLUMNS - rows[0][1].keys()))
        raise ValueError(f"Missing Excel columns: {missing}.")

    sections = {s.id: s for s in db.query(Section).filter_by(active=True)}
    rooms = {r.room_number.casefold(): r for r in db.query(Room).filter_by(active=True)}
    teachers = {t.id for t in db.query(Teacher).filter_by(active=True)}
    slots = {(t.day.value, t.slot_index): t for t in db.query(Timeslot)}
    offerings = defaultdict(list)
    for course in db.query(Course).filter_by(active=True):
        if course.section_id in sections:
            key = (sections[course.section_id].name.casefold(), course.course_code.casefold())
            offerings[key].append(course)

    sessions = []
    occurrences = defaultdict(set)
    weekly_sessions = {}
    for row_number, row in rows:
        try:
            key = (row["section"].casefold(), row["course_code"].casefold())
            candidates = offerings[key]
            if row.get("batch_label"):
                batch = normalize_batch_label(row["batch_label"])
                candidates = [c for c in candidates if normalize_batch_label(c.batch_label) == batch]
            if len(candidates) != 1:
                raise ValueError("Choose an active section and course code. Include Batch Label if the offering is ambiguous.")
            course = candidates[0]
            if not {course.teacher_id, *(course.teacher_ids or [])}.issubset(teachers):
                raise ValueError("The course has inactive or missing faculty.")
            room = rooms.get(row["room_number"].casefold())
            if not room:
                raise ValueError("Room Number must match an active room.")
            try:
                slot_index = int(row["slot_index"])
                session_number = int(row["session_number"])
            except ValueError as exc:
                raise ValueError("Slot Index and Session Number must be whole numbers.") from exc
            day = DAY_ALIASES.get(row["day"].casefold())
            slot = slots.get((day, slot_index))
            last_slot = slots.get((day, slot_index + course.duration - 1))
            if not slot or not last_slot:
                raise ValueError("Day and zero-based Slot Index must identify a configured period for the whole session.")
            if not 1 <= session_number <= course.weekly_sessions or session_number in occurrences[course.id]:
                raise ValueError("Session Number must be unique for the offering and within its weekly session count.")
        except ValueError as exc:
            raise ValueError(f"Excel row {row_number}: {exc}") from exc

        occurrences[course.id].add(session_number)
        weekly_sessions[course.id] = (row_number, course.weekly_sessions)
        sessions.append(TimetableSession(
            id=-row_number, course_id=course.id, section_id=course.section_id,
            teacher_id=course.teacher_id, room_id=room.id, timeslot_id=slot.id,
            day=slot.day, start_time=slot.start_time, end_time=last_slot.end_time,
            session_number=session_number,
        ))

    for course_id, (row_number, expected) in weekly_sessions.items():
        if len(occurrences[course_id]) != expected:
            raise ValueError(f"Excel row {row_number}: include all {expected} weekly sessions for this offering.")

    return sessions, sorted({sections[s.section_id].semester for s in sessions})
