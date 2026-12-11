"""Enforce the RBU weekday and Saturday operating frames (H20/H21)."""
from typing import List

from .base import Constraint, ConstraintResult, ScheduleAssignment


class InstitutionalDayFrameConstraint(Constraint):
    code = "C23"
    name = "Assignments fit the institutional working-day frame"

    @staticmethod
    def _limit(day: str, config: dict) -> int:
        limits = config.get("max_slot_index_by_day", {})
        if day in limits:
            return int(limits[day])
        # Time slots are one hour in the current timetable model.
        return 4 if day == "Saturday" else 6

    def check(self, candidate: ScheduleAssignment, existing: List[ScheduleAssignment], config: dict) -> ConstraintResult:
        last = candidate.slot_index + candidate.duration - 1
        limit = self._limit(candidate.day, config)
        if last > limit:
            return ConstraintResult(False, self.code,
                f"Session {candidate.session_id} ends at slot {last}, beyond the {candidate.day} frame (slot {limit}).")
        return ConstraintResult(True, self.code)

    def validate_full(self, assignments: List[ScheduleAssignment], config: dict) -> List[ConstraintResult]:
        results = []
        for assignment in assignments:
            last = assignment.slot_index + assignment.duration - 1
            limit = self._limit(assignment.day, config)
            if last > limit:
                results.append(ConstraintResult(False, self.code,
                    f"Session {assignment.session_id} ends at slot {last}, beyond the {assignment.day} frame (slot {limit})."))
        return results
