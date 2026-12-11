"""Hard C27 rule: at most one lab block for each section per day."""
import pytest

from app.scheduler.constraints.base import ScheduleAssignment
from app.scheduler.constraints.c27_one_lab_per_section_day import OneLabPerSectionPerDayConstraint


def _lab(session_id, slot, *, section=5, day="Monday", batch=None, course_id=1):
    return ScheduleAssignment(
        session_id=session_id,
        course_id=course_id,
        section_id=section,
        teacher_id=10 + course_id,
        room_id=20 + course_id,
        day=day,
        slot_index=slot,
        duration=2,
        course_type="lab",
        batch_label=batch,
    )


def test_second_lab_block_for_same_section_day_is_rejected():
    rule = OneLabPerSectionPerDayConstraint()
    first = _lab("lab-1", 0)
    second = _lab("lab-2", 2, course_id=2)

    result = rule.check(second, [first], {})

    assert not result.valid
    assert result.constraint == "C27"


def test_parallel_batch_labs_at_same_start_are_one_lab_block():
    rule = OneLabPerSectionPerDayConstraint()
    first = _lab("lab-b12", 0, batch="B1/B2")
    parallel = _lab("lab-b34", 0, batch="B3/B4", course_id=2)

    assert rule.check(parallel, [first], {}).valid
    assert rule.validate_full([first, parallel], {}) == []


def test_rule_is_per_section_and_per_day():
    rule = OneLabPerSectionPerDayConstraint()
    first = _lab("lab-1", 0)

    assert rule.check(_lab("other-section", 2, section=6), [first], {}).valid
    assert rule.check(_lab("next-day", 2, day="Tuesday"), [first], {}).valid


def test_full_validation_reports_two_lab_blocks_for_one_section_day():
    rule = OneLabPerSectionPerDayConstraint()
    violations = rule.validate_full(
        [_lab("lab-1", 0), _lab("lab-2", 2, course_id=2)],
        {},
    )

    assert len(violations) == 1
    assert violations[0].constraint == "C27"


def _solver_config(days):
    from app.scheduler.csp_solver import SolverConfig

    return SolverConfig(
        timeout_seconds=5,
        max_restarts=1,
        days=days,
        slots_per_day=4,
        constraint_config={
            "reserved_slots": set(),
            "recess_slots": set(),
            "allowed_break_slots": set(),
            "honours_slots": set(),
            "HONOURS_RESERVED_ENABLED": False,
            "teacher_unavailable": set(),
            "MAX_CONSECUTIVE_PERIODS": 3,
            "MAX_SECTION_DAILY_HOURS": 6,
            "MAX_LECTURE_PERIODS_PER_DAY": 5,
            "MAX_TEACHER_DAILY_HOURS": 4,
            "MAX_SECTION_START_SLOT": 3,
            "valid_room_ids": {1, 2},
        },
    )


def _two_lab_courses():
    return [
        {
            "id": course_id,
            "course_code": f"LAB{course_id}",
            "course_name": f"Lab {course_id}",
            "course_type": "lab",
            "weekly_sessions": 1,
            "duration": 2,
            "section_id": 5,
            "teacher_id": 10 + course_id,
            "required_room_type": "lab",
            "section_strength": 30,
            "faculty_type": "regular",
            "priority": 8,
        }
        for course_id in (1, 2)
    ]


def _rooms():
    from app.scheduler.domain import RoomInfo

    return [
        RoomInfo(1, "LAB-1", "lab", 40),
        RoomInfo(2, "LAB-2", "lab", 40),
    ]


@pytest.mark.parametrize("algorithm", ["csp", "cp-sat"])
def test_solver_places_labs_on_separate_days_for_the_same_section(algorithm):
    from app.scheduler.csp_solver import CSPSolver
    from app.scheduler.session_expander import expand_sessions

    config = _solver_config(["Monday", "Tuesday"])
    sessions = expand_sessions(_two_lab_courses())
    if algorithm == "cp-sat":
        pytest.importorskip("ortools")
        from app.scheduler.cp_sat_solver import CPSATSolver
        result = CPSATSolver(config).solve(sessions, _rooms())
    else:
        result = CSPSolver(config).solve(sessions, _rooms())

    assert result.status == "VALID"
    lab_days = {assignment.day for assignment in result.assignments if assignment.course_type == "lab"}
    assert len(lab_days) == 2


@pytest.mark.parametrize("algorithm", ["csp", "cp-sat"])
def test_solver_rejects_two_labs_for_same_section_when_only_one_day_is_available(algorithm):
    from app.scheduler.csp_solver import CSPSolver
    from app.scheduler.session_expander import expand_sessions

    config = _solver_config(["Monday"])
    sessions = expand_sessions(_two_lab_courses())
    if algorithm == "cp-sat":
        pytest.importorskip("ortools")
        from app.scheduler.cp_sat_solver import CPSATSolver
        result = CPSATSolver(config).solve(sessions, _rooms())
    else:
        result = CSPSolver(config).solve(sessions, _rooms())

    assert result.status != "VALID"
