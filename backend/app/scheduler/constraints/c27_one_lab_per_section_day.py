"""Limit each section to one laboratory block per day."""
from collections import defaultdict
from typing import List

from .base import Constraint, ConstraintResult, ScheduleAssignment


def _is_lab(assignment: ScheduleAssignment) -> bool:
    return str(getattr(assignment.course_type, "value", assignment.course_type)).lower() == "lab"


class OneLabPerSectionPerDayConstraint(Constraint):
    """A section may have one lab start time per day, including parallel batches."""

    code = "C27"
    name = "At most one lab block per section per day"

    def check(
        self,
        candidate: ScheduleAssignment,
        existing: List[ScheduleAssignment],
        config: dict,
    ) -> ConstraintResult:
        if not _is_lab(candidate):
            return ConstraintResult(True, self.code)

        other_starts = {
            assignment.slot_index
            for assignment in existing
            if _is_lab(assignment)
            and assignment.section_id == candidate.section_id
            and assignment.day == candidate.day
            and assignment.slot_index != candidate.slot_index
        }
        valid = not other_starts
        previous = min(other_starts) if other_starts else None
        return ConstraintResult(
            valid,
            self.code,
            (
                f"Section {candidate.section_id} already has a lab block on "
                f"{candidate.day} at slot {previous}; only one is allowed per day."
                if not valid else ""
            ),
        )

    def validate_full(
        self,
        assignments: List[ScheduleAssignment],
        config: dict,
    ) -> List[ConstraintResult]:
        starts_by_section_day = defaultdict(set)
        for assignment in assignments:
            if _is_lab(assignment):
                starts_by_section_day[(assignment.section_id, assignment.day)].add(
                    assignment.slot_index
                )

        results = []
        for (section_id, day), starts in starts_by_section_day.items():
            if len(starts) > 1:
                slots = ", ".join(str(slot) for slot in sorted(starts))
                results.append(ConstraintResult(
                    False,
                    self.code,
                    f"Section {section_id} has multiple lab blocks on {day} starting at slots {slots}; only one is allowed per day.",
                ))
        return results
