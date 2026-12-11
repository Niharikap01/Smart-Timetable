"""A selected semester must avoid rooms already booked by saved semesters."""
import pytest

from app.scheduler.csp_solver import CSPSolver, SolverConfig
from app.scheduler.domain import RoomInfo
from app.scheduler.session_expander import expand_sessions


def _config():
    return SolverConfig(
        timeout_seconds=5,
        max_restarts=1,
        days=["Monday"],
        slots_per_day=2,
        constraint_config={
            "reserved_slots": set(),
            "recess_slots": set(),
            "honours_slots": set(),
            "HONOURS_RESERVED_ENABLED": False,
            "teacher_unavailable": set(),
            "room_unavailable": {(1, "Monday", 0)},
            "MAX_CONSECUTIVE_PERIODS": 2,
            "MAX_SECTION_DAILY_HOURS": 2,
            "MAX_LECTURE_PERIODS_PER_DAY": 2,
            "MAX_TEACHER_DAILY_HOURS": 2,
            "MAX_SECTION_START_SLOT": 1,
            "valid_room_ids": {1, 2},
            "expected_sessions_per_course": {1: 1},
        },
    )


def _sessions():
    return expand_sessions([{
        "id": 1,
        "course_code": "CS401",
        "course_name": "Networks",
        "course_type": "lecture",
        "weekly_sessions": 1,
        "duration": 1,
        "section_id": 4,
        "teacher_id": 40,
        "required_room_type": "lecture",
        "section_strength": 40,
        "faculty_type": "regular",
        "priority": 5,
    }])


def _rooms():
    return [
        RoomInfo(1, "DT-101", "lecture", 60),
        RoomInfo(2, "DT-102", "lecture", 60),
    ]


@pytest.mark.parametrize("algorithm", ["csp", "cp-sat"])
def test_solver_avoids_room_booked_by_another_semester(algorithm):
    config = _config()
    if algorithm == "cp-sat":
        pytest.importorskip("ortools")
        from app.scheduler.cp_sat_solver import CPSATSolver
        result = CPSATSolver(config).solve(_sessions(), _rooms())
    else:
        result = CSPSolver(config).solve(_sessions(), _rooms())

    assert result.status == "VALID"
    assert result.sessions_scheduled == 1
    assignment = result.assignments[0]
    assert (assignment.room_id, assignment.day, assignment.slot_index) != (1, "Monday", 0)
