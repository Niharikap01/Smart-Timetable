from typing import List
from .base import Constraint, ConstraintResult, ScheduleAssignment


class RoomConflictConstraint(Constraint):
    code = "C03"
    name = "No room double-booking"

    def check(self, candidate: ScheduleAssignment, existing: List[ScheduleAssignment], config: dict) -> ConstraintResult:
        unavailable = config.get("room_unavailable", set())
        for slot in range(candidate.slot_index, candidate.slot_index + candidate.duration):
            if (candidate.room_id, candidate.day, slot) in unavailable:
                return ConstraintResult(
                    valid=False, constraint=self.code,
                    message=f"Room {candidate.room_id} is already booked by another semester on {candidate.day} slot {slot}",
                )
        for a in existing:
            if a.room_id == candidate.room_id and a.day == candidate.day:
                if candidate.shared_room_group_id and a.shared_room_group_id == candidate.shared_room_group_id:
                    continue
                cand_slots = set(range(candidate.slot_index, candidate.slot_index + candidate.duration))
                exist_slots = set(range(a.slot_index, a.slot_index + a.duration))
                if cand_slots & exist_slots:
                    return ConstraintResult(
                        valid=False, constraint=self.code,
                        message=f"Room {candidate.room_id} already occupied at {a.day} slot {a.slot_index}",
                    )
        return ConstraintResult(valid=True, constraint=self.code)

    def validate_full(self, assignments: List[ScheduleAssignment], config: dict) -> List[ConstraintResult]:
        results = []
        unavailable = config.get("room_unavailable", set())
        for assignment in assignments:
            for slot in range(assignment.slot_index, assignment.slot_index + assignment.duration):
                if (assignment.room_id, assignment.day, slot) in unavailable:
                    results.append(ConstraintResult(
                        valid=False, constraint=self.code,
                        message=f"Room {assignment.room_id} is already booked by another semester on {assignment.day} slot {slot}",
                    ))
        for i, a in enumerate(assignments):
            for b in assignments[i + 1:]:
                if a.room_id == b.room_id and a.day == b.day:
                    if a.shared_room_group_id and a.shared_room_group_id == b.shared_room_group_id:
                        continue
                    a_slots = set(range(a.slot_index, a.slot_index + a.duration))
                    b_slots = set(range(b.slot_index, b.slot_index + b.duration))
                    if a_slots & b_slots:
                        results.append(ConstraintResult(
                            valid=False, constraint=self.code,
                            message=f"Room {a.room_id} double-booked on {a.day} slot {a.slot_index}",
                        ))
        return results
