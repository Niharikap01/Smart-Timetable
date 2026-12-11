from types import SimpleNamespace

import app.services.schedule_versions as schedule_versions
from app.services.scheduler_service import _saved_other_semester_resource_reservations


def _saved_session(semester, room_id, teacher_ids, day, slot_index, duration):
    return SimpleNamespace(
        day=day,
        timeslot=SimpleNamespace(slot_index=slot_index),
        course=SimpleNamespace(duration=duration),
        room_id=room_id,
        teacher_ids=teacher_ids,
    ), semester


def test_only_other_latest_semesters_are_reserved(monkeypatch):
    saved = [
        _saved_session(4, 12, [101], "Tuesday", 1, 1),
        _saved_session(6, 103, [202, 203], "Monday", 2, 2),
    ]
    monkeypatch.setattr(schedule_versions, "latest_sessions_by_semester", lambda db: iter(saved))

    room_unavailable, teacher_unavailable = _saved_other_semester_resource_reservations(
        db=None, semester=4,
    )

    assert room_unavailable == {(103, "Monday", 2), (103, "Monday", 3)}
    assert teacher_unavailable == {
        (202, "Monday", 2), (202, "Monday", 3),
        (203, "Monday", 2), (203, "Monday", 3),
    }


def test_full_department_generation_does_not_reserve_saved_semesters(monkeypatch):
    def unexpected_query(_db):
        raise AssertionError("Full-department runs schedule all semesters together")

    monkeypatch.setattr(schedule_versions, "latest_sessions_by_semester", unexpected_query)

    assert _saved_other_semester_resource_reservations(db=None, semester=None) == (set(), set())
