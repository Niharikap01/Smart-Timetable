"""Reject avoidable faculty idle gaps (H49/H50)."""
from collections import defaultdict
from typing import List

from .base import Constraint, ConstraintResult, ScheduleAssignment
from app.scheduler.batches import teacher_ids


class TeacherGapsConstraint(Constraint):
    code = "C26"
    name = "Faculty assignments have no avoidable internal idle gaps"

    def check(self, candidate: ScheduleAssignment, existing: List[ScheduleAssignment], config: dict) -> ConstraintResult:
        # A gap can be filled by a later candidate, so this is a completed
        # timetable check rather than an incremental candidate rejection.
        return ConstraintResult(True, self.code)

    def validate_full(self, assignments: List[ScheduleAssignment], config: dict) -> List[ConstraintResult]:
        occupied = defaultdict(set)
        for assignment in assignments:
            for faculty_id in teacher_ids(assignment.teacher_id, assignment.teacher_ids):
                occupied[(faculty_id, assignment.day)].update(
                    range(assignment.slot_index, assignment.slot_index + assignment.duration)
                )

        unavailable = config.get("teacher_unavailable", set())
        reserved = config.get("reserved_slots", set())
        teacher_breaks = config.get("teacher_break_slots", set())
        results = []
        for (faculty_id, day), slots in occupied.items():
            if len(slots) < 2:
                continue
            for slot in range(min(slots) + 1, max(slots)):
                if (
                    slot not in slots
                    and (faculty_id, day, slot) not in unavailable
                    and (day, slot) not in reserved
                    and (day, slot) not in teacher_breaks
                ):
                    results.append(ConstraintResult(False, self.code,
                        f"Faculty {faculty_id} has an avoidable idle gap at {day} slot {slot}."))
                    break
        return results
