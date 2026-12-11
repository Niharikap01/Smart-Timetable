"""Enforce minimum academic-day coverage for each student batch (H43)."""
from collections import defaultdict
from typing import List

from .base import Constraint, ConstraintResult, ScheduleAssignment
from app.scheduler.batches import assignment_batch_keys


class DailyBatchCoverageConstraint(Constraint):
    code = "C25"
    name = "Each scheduled batch day has minimum academic coverage"

    def check(self, candidate: ScheduleAssignment, existing: List[ScheduleAssignment], config: dict) -> ConstraintResult:
        # Coverage is a property of the completed batch-day and is checked by
        # validate_full after the solver has selected every required session.
        return ConstraintResult(True, self.code)

    def validate_full(self, assignments: List[ScheduleAssignment], config: dict) -> List[ConstraintResult]:
        batch_days = defaultdict(lambda: {"theory": 0, "long_practical": False})
        for assignment in assignments:
            for key in assignment_batch_keys(assignment):
                entry = batch_days[(*key, assignment.day)]
                if assignment.course_type == "lecture":
                    entry["theory"] += assignment.duration
                if assignment.course_type == "lab" and assignment.duration >= 2:
                    entry["long_practical"] = True

        results = []
        for (section_id, batch, day), coverage in batch_days.items():
            if coverage["theory"] < 2 and not coverage["long_practical"]:
                results.append(ConstraintResult(False, self.code,
                    f"Section {section_id} batch B{batch} has scheduled classes on {day} but lacks two theory hours or one continuous two-hour practical."))
        return results
