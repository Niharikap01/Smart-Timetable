"""Phase 9: Generate candidate (timeslot, room) pairs with pre-filtering."""
from typing import Dict, List, Optional, Set, Tuple
from app.scheduler.domain import SchedulingSession, RoomInfo, Candidate, GroupCandidate
from app.scheduler.batches import group_capacity, teacher_ids

# A college building can contain many interchangeable lecture rooms.  Giving
# the solver all 90 DT classrooms for every one-hour lecture creates hundreds
# of thousands of equivalent choices without improving timetable quality.
# Keeping a representative, best-fitting pool removes this symmetry while
# still leaving substantially more concurrent rooms than a semester needs.
MAX_CANDIDATE_ROOMS_PER_TYPE = 16
LARGE_PROGRAM_ELECTIVE_ROOMS = {"DT-301", "DT-701", "DT-702"}


def _best_fitting_rooms(
    session: SchedulingSession,
    rooms: List[RoomInfo],
    room_limits: Optional[Dict[str, int]] = None,
    include_all: bool = False,
) -> List[RoomInfo]:
    matching = [
        room for room in rooms
        if room.room_type == session.required_room_type
        and room.capacity >= max(group_capacity(session.section_strength, session.batch_label), session.program_elective_student_count)
    ]
    if session.program_elective_group_id is not None:
        large_rooms = {room for room in LARGE_PROGRAM_ELECTIVE_ROOMS}
        matching = [
            room for room in matching
            if ((room.room_number or "").replace(" ", "").upper() in large_rooms)
            == (session.program_elective_student_count > 70)
        ]
    limit = (room_limits or {}).get(session.required_room_type, MAX_CANDIDATE_ROOMS_PER_TYPE)
    matching = sorted(
        matching,
        key=lambda room: (room.capacity - max(group_capacity(session.section_strength, session.batch_label), session.program_elective_student_count), room.room_id),
    )
    return matching if include_all else matching[:min(MAX_CANDIDATE_ROOMS_PER_TYPE, max(1, limit))]


def _room_is_busy(room: RoomInfo, day: str, start_slot: int, duration: int, room_unavailable: Set[Tuple[int, str, int]]) -> bool:
    return any(
        (room.room_id, day, slot) in room_unavailable
        for slot in range(start_slot, start_slot + duration)
    )


def generate_candidates(
    session: SchedulingSession,
    rooms: List[RoomInfo],
    days: List[str],
    slots_per_day: int,
    reserved_slots: Set[Tuple[str, int]],
    recess_slots: Set[Tuple[str, int]],
    honours_slots: Set[Tuple[str, int]],
    honours_enabled: bool,
    teacher_unavailable: Set[Tuple[int, str, int]],
    room_limits: Optional[Dict[str, int]] = None,
    room_unavailable: Optional[Set[Tuple[int, str, int]]] = None,
) -> List[Candidate]:
    """Pre-filter rooms and timeslots to create valid candidates for a session."""
    # Room pre-filtering: type match + capacity
    room_unavailable = room_unavailable or set()
    valid_rooms = _best_fitting_rooms(session, rooms, room_limits, include_all=bool(room_unavailable))

    candidates = []
    for day in days:
        for start_slot in range(slots_per_day):
            end_slot = start_slot + session.duration
            if end_slot > slots_per_day:
                continue

            # Check all slots in the range
            slot_range = range(start_slot, end_slot)
            blocked = False
            for s in slot_range:
                if (day, s) in reserved_slots:
                    blocked = True
                    break
                if _is_recess_slot(recess_slots, session.section_id, day, s):
                    blocked = True
                    break
                if honours_enabled and (day, s) in honours_slots:
                    blocked = True
                    break
                if any((teacher_id, day, s) in teacher_unavailable for teacher_id in teacher_ids(session.teacher_id, session.teacher_ids)):
                    blocked = True
                    break
            if blocked:
                continue

            available_rooms = [
                room for room in valid_rooms
                if not _room_is_busy(room, day, start_slot, session.duration, room_unavailable)
            ]
            if room_unavailable:
                available_rooms = available_rooms[:MAX_CANDIDATE_ROOMS_PER_TYPE]
            for room in available_rooms:
                candidates.append(Candidate(
                    day=day,
                    slot_index=start_slot,
                    room_id=room.room_id,
                    room_type=room.room_type,
                    room_capacity=room.capacity,
                    room_number=room.room_number,
                ))

    return candidates


def _slot_blocked(
    day: str,
    start_slot: int,
    duration: int,
    slots_per_day: int,
    reserved_slots: Set[Tuple[str, int]],
    recess_slots: Set[Tuple[str, int]],
    honours_slots: Set[Tuple[str, int]],
    honours_enabled: bool,
    section_id: int,
    teacher_id: int | tuple[int, ...],
    teacher_unavailable: Set[Tuple[int, str, int]],
) -> bool:
    end_slot = start_slot + duration
    if end_slot > slots_per_day:
        return True
    for s in range(start_slot, end_slot):
        if (day, s) in reserved_slots:
            return True
        if _is_recess_slot(recess_slots, section_id, day, s):
            return True
        if honours_enabled and (day, s) in honours_slots:
            return True
        teacher_ids_to_check = teacher_id if isinstance(teacher_id, (tuple, list, set)) else (teacher_id,)
        if any((faculty_id, day, s) in teacher_unavailable for faculty_id in teacher_ids_to_check):
            return True
    return False


def _is_recess_slot(recess_slots: Set[Tuple], section_id: int, day: str, slot_index: int) -> bool:
    """Support both global and section-specific recess registrations.

    The coordinator import stores a section-specific recess as
    ``(section_id, day, slot_index)``.  Older templates use the global
    two-item form ``(day, slot_index)``.  Candidate creation must understand
    both forms; otherwise a later validator would reject a slot that the
    solver was allowed to choose.
    """
    return (
        (section_id, day, slot_index) in recess_slots
        or (day, slot_index) in recess_slots
    )


def _assign_distinct_rooms(
    members: List[SchedulingSession],
    rooms_by_member: List[List[RoomInfo]],
    idx: int = 0,
    used: Optional[Set[int]] = None,
) -> Optional[Dict[str, RoomInfo]]:
    """Small backtracking search: pick one room per member, all rooms
    distinct (members run in parallel, at the same time), each satisfying
    that member's own room-type/capacity requirement. Group sizes are tiny
    (2-4 in practice) so brute force is fine.
    """
    if used is None:
        used = set()
    if idx == len(members):
        return {}
    for room in rooms_by_member[idx]:
        if room.room_id in used:
            continue
        used.add(room.room_id)
        rest = _assign_distinct_rooms(members, rooms_by_member, idx + 1, used)
        if rest is not None:
            rest[members[idx].session_id] = room
            return rest
        used.discard(room.room_id)
    return None


def generate_unit_candidates(
    unit: List[SchedulingSession],
    rooms: List[RoomInfo],
    days: List[str],
    slots_per_day: int,
    reserved_slots: Set[Tuple[str, int]],
    recess_slots: Set[Tuple[str, int]],
    honours_slots: Set[Tuple[str, int]],
    honours_enabled: bool,
    teacher_unavailable: Set[Tuple[int, str, int]],
    room_limits: Optional[Dict[str, int]] = None,
    room_unavailable: Optional[Set[Tuple[int, str, int]]] = None,
) -> List[GroupCandidate]:
    """Generate (day, slot) candidates for a whole unit. For a lone session
    this is equivalent to generate_candidates, just re-shaped into a
    GroupCandidate. For a real link-group, every member must fit the same
    (day, slot) and get its own distinct room.
    """
    room_unavailable = room_unavailable or set()
    if len(unit) == 1:
        s = unit[0]
        cands = generate_candidates(
            s, rooms, days, slots_per_day, reserved_slots, recess_slots,
            honours_slots, honours_enabled, teacher_unavailable, room_limits, room_unavailable,
        )
        return [
            GroupCandidate(
                day=c.day, slot_index=c.slot_index,
                room_assignments={s.session_id: RoomInfo(c.room_id, c.room_number, c.room_type, c.room_capacity)},
            )
            for c in cands
        ]

    # All linked members share a common time range.
    durations = {m.duration for m in unit}
    if len(durations) != 1:
        return []
    duration = durations.pop()

    # A linked lab block still represents separate classes when the members
    # serve different batch pairs. If one instructor appears on both classes,
    # the pair cannot legally run in parallel. Program electives are the
    # exception: their repeated course rows represent one physical shared
    # class and may legitimately share the same instructor.
    shared_class_id = unit[0].shared_room_group_id
    is_one_shared_class = shared_class_id is not None and all(
        member.shared_room_group_id == shared_class_id for member in unit
    )
    if not is_one_shared_class:
        for index, member in enumerate(unit):
            member_faculty = set(teacher_ids(member.teacher_id, member.teacher_ids))
            if any(
                member_faculty & set(teacher_ids(other.teacher_id, other.teacher_ids))
                for other in unit[index + 1:]
            ):
                return []

    shared_room_ids = {member.shared_room_group_id for member in unit}
    shared_room_class = len(shared_room_ids) == 1 and None not in shared_room_ids

    if shared_room_class:
        # Program-elective sections attend one physical class together, so
        # they need one common room that meets the full group enrollment.
        large_rooms = LARGE_PROGRAM_ELECTIVE_ROOMS
        matching_rooms = [
            room for room in rooms
            if all(
                room.room_type == member.required_room_type
                and room.capacity >= max(group_capacity(member.section_strength, member.batch_label), member.program_elective_student_count)
                and ((room.room_number or "").replace(" ", "").upper() in large_rooms)
                == (member.program_elective_student_count > 70)
                for member in unit
            )
        ]
        room_limit = (room_limits or {}).get(unit[0].required_room_type, MAX_CANDIDATE_ROOMS_PER_TYPE)
        common_rooms = sorted(
            matching_rooms,
            key=lambda room: (
                room.capacity - max(max(group_capacity(member.section_strength, member.batch_label), member.program_elective_student_count) for member in unit),
                room.room_id,
            ),
        )
        if not room_unavailable:
            common_rooms = common_rooms[:min(MAX_CANDIDATE_ROOMS_PER_TYPE, max(1, room_limit))]
        room_assignments = {}
        out: List[GroupCandidate] = []
        for day in days:
            for start_slot in range(slots_per_day):
                blocked = any(
                    _slot_blocked(
                        day, start_slot, duration, slots_per_day,
                        reserved_slots, recess_slots, honours_slots, honours_enabled,
                        member.section_id, teacher_ids(member.teacher_id, member.teacher_ids), teacher_unavailable,
                    )
                    for member in unit
                )
                if blocked:
                    continue
                available_rooms = [
                    room for room in common_rooms
                    if not _room_is_busy(room, day, start_slot, duration, room_unavailable)
                ]
                if room_unavailable:
                    available_rooms = available_rooms[:MAX_CANDIDATE_ROOMS_PER_TYPE]
                for room in available_rooms:
                    room_assignments = {member.session_id: room for member in unit}
                    out.append(GroupCandidate(day=day, slot_index=start_slot, room_assignments=room_assignments))
        return out

    rooms_by_member = []
    for m in unit:
        valid = _best_fitting_rooms(m, rooms, room_limits, include_all=bool(room_unavailable))
        rooms_by_member.append(valid)
        if not valid:
            return []

    out: List[GroupCandidate] = []
    for day in days:
        for start_slot in range(slots_per_day):
            blocked = any(
                _slot_blocked(
                    day, start_slot, duration, slots_per_day,
                    reserved_slots, recess_slots, honours_slots, honours_enabled,
                    m.section_id, teacher_ids(m.teacher_id, m.teacher_ids), teacher_unavailable,
                )
                for m in unit
            )
            if blocked:
                continue
            available_rooms_by_member = [
                [room for room in member_rooms if not _room_is_busy(room, day, start_slot, duration, room_unavailable)]
                for member_rooms in rooms_by_member
            ]
            room_assignments = _assign_distinct_rooms(unit, available_rooms_by_member)
            if room_assignments is None:
                continue
            out.append(GroupCandidate(day=day, slot_index=start_slot, room_assignments=room_assignments))
    return out
