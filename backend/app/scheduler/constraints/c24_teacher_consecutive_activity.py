"""Enforce the activity-specific consecutive faculty rule (H22)."""
from collections import defaultdict
from typing import List

from .base import Constraint, ConstraintResult, ScheduleAssignment
from app.scheduler.batches import teacher_ids


class TeacherConsecutiveActivityConstraint(Constraint):
    code = "C24"
    name = "Faculty consecutive teaching follows the activity rule"

    @staticmethod
    def _violations(assignments: List[ScheduleAssignment], unavailable: set) -> List[ConstraintResult]:
        by_teacher_day = defaultdict(dict)
        for assignment in assignments:
            for faculty_id in teacher_ids(assignment.teacher_id, assignment.teacher_ids):
                for slot in range(assignment.slot_index, assignment.slot_index + assignment.duration):
                    # Parallel rows for one shared course count as one teaching
                    # hour for that instructor.
                    by_teacher_day[(faculty_id, assignment.day)].setdefault(slot, {})[assignment.session_id] = assignment

        results = []
        for (faculty_id, day), occupied in by_teacher_day.items():
            teach_slots = sorted(slot for slot in occupied if (faculty_id, day, slot) not in unavailable)
            for first, second in zip(teach_slots, teach_slots[1:]):
                if second != first + 1:
                    continue
                first_rows, second_rows = occupied[first], occupied[second]
                first_types = {row.course_type for row in first_rows.values()}
                second_types = {row.course_type for row in second_rows.values()}
                allowed = (
                    ("lecture" in first_types and "lecture" in second_types)
                    or ("lecture" in first_types and "lab" in second_types)
                    or any(
                        session_id in second_rows
                        and row.course_type == "lab"
                        for session_id, row in first_rows.items()
                    )
                )
                # A third consecutive hour is always forbidden, even if each
                # adjacent pair would otherwise be an allowed combination.
                if second + 1 in occupied and (faculty_id, day, second + 1) not in unavailable:
                    results.append(ConstraintResult(False, "C24",
                        f"Faculty {faculty_id} has more than two consecutive teaching hours on {day}."))
                    break
                if not allowed:
                    results.append(ConstraintResult(False, "C24",
                        f"Faculty {faculty_id} has a disallowed consecutive activity pair on {day} at slots {first}-{second}."))
                    break
        return results

    def check(self, candidate: ScheduleAssignment, existing: List[ScheduleAssignment], config: dict) -> ConstraintResult:
        violations = self._violations([*existing, candidate], config.get("teacher_unavailable", set()))
        return violations[0] if violations else ConstraintResult(True, self.code)

    def validate_full(self, assignments: List[ScheduleAssignment], config: dict) -> List[ConstraintResult]:
        return self._violations(assignments, config.get("teacher_unavailable", set()))
