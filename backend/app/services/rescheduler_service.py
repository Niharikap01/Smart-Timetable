"""Intelligent Timetable Rescheduling, Preview/Approve/Reject, and Version Rollback."""
from __future__ import annotations

import copy
import logging
import threading
import time as clock
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any, Collection, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    Course,
    GeneratedSchedule,
    ProgramElective,
    ProgramElectiveGroup,
    ReservedSlot,
    Room,
    Section,
    Teacher,
    TeacherAvailability,
    Timeslot,
    TimetableSession,
)
from app.models.timetable import ScheduleStatus
from app.scheduler.batches import teacher_ids as course_teacher_ids
from app.scheduler.conflict_checker import check_candidate, validate_schedule
from app.scheduler.constraints.base import ScheduleAssignment
from app.scheduler.cp_sat_solver import CPSATSolver
from app.scheduler.csp_solver import SolverConfig
from app.scheduler.domain import RoomInfo
from app.scheduler.optimizer import compute_soft_score
from app.scheduler.session_expander import expand_sessions
from app.schemas.ai_constraints import (
    ApprovePreviewResponse,
    ParsedConstraint,
    PreviewGenerateOrRescheduleRequest,
    PreviewResultResponse,
    RollbackResponse,
    ScheduleVersionItem,
    SessionChange,
    SessionSnapshot,
)
from app.services.constraint_profiles import get_current_profile
from app.services.nlp_constraint_parser import parse_natural_language_constraints
from app.services.timetable_editor import (
    assignments_for_sessions,
    _constraint_config,
    latest_valid_schedule,
    refresh_vacancy_cache,
)

from app.services.schedule_versions import (
    MAX_SCHEDULE_VERSIONS, latest_sessions_by_semester, prune_schedule_versions,
)

logger = logging.getLogger(__name__)

_PREVIEW_LOCK = threading.Lock()
_PREVIEW_STORE: Dict[str, Dict[str, Any]] = {}
_MAX_PREVIEWS = 50


def _store_preview(preview_id: str, payload: Dict[str, Any]) -> None:
    with _PREVIEW_LOCK:
        if len(_PREVIEW_STORE) >= _MAX_PREVIEWS:
            oldest_key = next(iter(_PREVIEW_STORE))
            _PREVIEW_STORE.pop(oldest_key, None)
        _PREVIEW_STORE[preview_id] = payload


def _pop_preview(preview_id: str) -> Optional[Dict[str, Any]]:
    with _PREVIEW_LOCK:
        return _PREVIEW_STORE.pop(preview_id, None)


def store_import(sessions: List[TimetableSession], semesters: List[int]) -> str:
    import_id = f"import-{uuid.uuid4().hex}"
    _store_preview(import_id, {"sessions": sessions, "semesters": semesters})
    return import_id


def get_import(import_id: str) -> dict:
    with _PREVIEW_LOCK:
        data = _PREVIEW_STORE.get(import_id)
    if not data or "sessions" not in data:
        raise ValueError("This Excel import expired. Import the workbook again.")
    return data


def _apply_parsed_constraints_to_config(
    base_config: dict,
    constraints: List[ParsedConstraint],
    days: List[str],
    slots_per_day: int,
) -> Tuple[dict, Dict[str, Any]]:
    """Merge validated AI constraints into a copy of constraint_config."""
    cfg = copy.deepcopy(base_config)
    teacher_unavail: Set[Tuple[int, str, int]] = set(cfg.get("teacher_unavailable", set()))
    room_unavail: Set[Tuple[int, str, int]] = set(cfg.get("room_unavailable", set()))
    section_unavail: Set[Tuple[int, str, int]] = set(cfg.get("section_unavailable", set()))
    ai_hard: List[dict] = list(cfg.get("ai_hard_constraints", []))
    ai_soft: List[dict] = list(cfg.get("ai_soft_constraints", []))
    shift_targets: List[dict] = []

    all_slots = list(range(slots_per_day))
    for c in constraints:
        c_days = c.days or days
        c_slots = c.slot_indices or all_slots
        rule_dict = c.model_dump()

        if c.type == "teacher_unavailable" and c.teacher_id is not None:
            if c.severity == "HARD":
                for d in c_days:
                    for s in c_slots:
                        teacher_unavail.add((c.teacher_id, d, s))
            else:
                ai_soft.append({**rule_dict, "type": "avoid_slot", "days": c_days, "slot_indices": c_slots})
        elif c.type == "room_unavailable" and c.room_id is not None:
            if c.severity == "HARD":
                for d in c_days:
                    for s in c_slots:
                        room_unavail.add((c.room_id, d, s))
            else:
                ai_soft.append(rule_dict)
        elif c.type == "section_unavailable" and c.section_id is not None:
            if c.severity == "HARD":
                for d in c_days:
                    for s in c_slots:
                        section_unavail.add((c.section_id, d, s))
            else:
                ai_soft.append({**rule_dict, "type": "avoid_slot", "days": c_days, "slot_indices": c_slots})
        elif c.type in ("shift_session", "pin_session"):
            shift_targets.append(rule_dict)
            if c.severity == "HARD":
                ai_hard.append(rule_dict)
            else:
                ai_soft.append(rule_dict)
        elif c.type == "max_daily_hours" and c.value:
            if c.teacher_id is None and c.section_id is None:
                cfg["MAX_SECTION_DAILY_HOURS"] = c.value
                cfg["MAX_TEACHER_DAILY_HOURS"] = c.value
            elif c.teacher_id is not None:
                cfg["MAX_TEACHER_DAILY_HOURS"] = min(cfg.get("MAX_TEACHER_DAILY_HOURS", 7), c.value)
            elif c.section_id is not None:
                cfg["MAX_SECTION_DAILY_HOURS"] = min(cfg.get("MAX_SECTION_DAILY_HOURS", 6), c.value)
        elif c.type == "max_consecutive_periods" and c.value:
            cfg["MAX_CONSECUTIVE_PERIODS"] = c.value
        else:
            if c.severity == "HARD":
                ai_hard.append(rule_dict)
            else:
                ai_soft.append(rule_dict)

    cfg["teacher_unavailable"] = teacher_unavail
    cfg["room_unavailable"] = room_unavail
    cfg["section_unavailable"] = section_unavail
    cfg["ai_hard_constraints"] = ai_hard
    cfg["ai_soft_constraints"] = ai_soft

    meta = {
        "shift_targets": shift_targets,
        "room_unavailable": room_unavail,
        "section_unavailable": section_unavail,
    }
    return cfg, meta


def _identify_affected_sessions(
    existing_assignments: List[ScheduleAssignment],
    new_cfg: dict,
) -> Tuple[Set[str], List[str]]:
    """Use the existing conflict_checker + new constraint targets to find affected sessions."""
    affected_ids: Set[str] = set()
    reasons: List[str] = []

    # 1. Run existing full schedule validator
    full_violations = validate_schedule(existing_assignments, new_cfg)
    for v in full_violations:
        if v.message and v.message not in reasons:
            reasons.append(v.message)
        if isinstance(v.details, dict) and v.details.get("session_id") is not None:
            affected_ids.add(str(v.details["session_id"]))

    # 2. Check each session individually with check_candidate + AI-specific blocks
    room_unavail = new_cfg.get("room_unavailable", set())
    section_unavail = new_cfg.get("section_unavailable", set())
    ai_hard = new_cfg.get("ai_hard_constraints", [])

    for idx, a in enumerate(existing_assignments):
        others = existing_assignments[:idx] + existing_assignments[idx + 1:]
        cand_violations = check_candidate(a, others, new_cfg)
        if cand_violations:
            affected_ids.add(str(a.session_id))
            for cv in cand_violations:
                if cv.message and cv.message not in reasons:
                    reasons.append(cv.message)

        occupied = range(a.slot_index, a.slot_index + a.duration)
        if any((a.room_id, a.day, s) in room_unavail for s in occupied):
            affected_ids.add(str(a.session_id))
            msg = f"Room {a.room_number or a.room_id} is unavailable on {a.day} slot {a.slot_index}."
            if msg not in reasons:
                reasons.append(msg)

        if any((a.section_id, a.day, s) in section_unavail for s in occupied):
            affected_ids.add(str(a.session_id))
            msg = f"Section {a.section_id} is blocked on {a.day} slot {a.slot_index}."
            if msg not in reasons:
                reasons.append(msg)

        for rule in ai_hard:
            if rule.get("teacher_id") is not None and rule["teacher_id"] not in (a.teacher_ids or [a.teacher_id]):
                continue
            if rule.get("course_id") is not None and rule["course_id"] != a.course_id:
                continue
            if rule.get("section_id") is not None and rule["section_id"] != a.section_id:
                continue

            rtype = rule.get("type")
            if rtype in ("shift_session", "pin_session"):
                t_day = rule.get("target_day")
                t_slot = rule.get("target_slot_index")
                t_room = rule.get("target_room_id")
                if (t_day and a.day != t_day) or (t_slot is not None and a.slot_index != t_slot) or (t_room and a.room_id != t_room):
                    affected_ids.add(str(a.session_id))
                    desc = rule.get("description") or "Session shift/pin requested"
                    if desc not in reasons:
                        reasons.append(desc)
            elif rtype == "avoid_day" and a.day in (rule.get("days") or ()):
                affected_ids.add(str(a.session_id))
            elif rtype == "avoid_slot":
                r_days = rule.get("days") or ()
                r_slots = set(rule.get("slot_indices") or ())
                if (not r_days or a.day in r_days) and any(s in r_slots for s in occupied):
                    affected_ids.add(str(a.session_id))
            elif rtype == "room_preference":
                pref_room = rule.get("room_id") or rule.get("target_room_id")
                if pref_room and a.room_id != pref_room:
                    affected_ids.add(str(a.session_id))

    return affected_ids, reasons


def _load_scheduling_inputs(
    db: Session,
    semesters: Optional[Collection[int]] = None,
    course_ids_filter: Optional[Set[int]] = None,
) -> Tuple[list, List[RoomInfo], dict, list]:
    """Load courses, expanded sessions, RoomInfo list, and lookup maps."""
    section_q = db.query(Section).filter(Section.active.is_(True))
    course_q = db.query(Course).filter(Course.active.is_(True))
    if semesters is not None:
        section_q = section_q.filter(Section.semester.in_(semesters))
        course_q = course_q.join(Section).filter(Section.semester.in_(semesters))
    if course_ids_filter is not None:
        course_q = course_q.filter(Course.id.in_(course_ids_filter))

    sections = section_q.all()
    courses = course_q.all()
    teachers = db.query(Teacher).filter(Teacher.active.is_(True)).all()
    rooms_db = db.query(Room).filter(Room.active.is_(True)).all()
    timeslots = db.query(Timeslot).all()

    active_elective_ids = {
        c.program_elective_group_id for c in courses if c.program_elective_group_id is not None
    }
    elective_groups = (
        db.query(ProgramElectiveGroup)
        .filter(ProgramElectiveGroup.id.in_(active_elective_ids))
        .all()
        if active_elective_ids
        else []
    )
    elective_group_map = {g.id: g for g in elective_groups}
    section_map = {s.id: s for s in sections}
    teacher_map = {t.id: t for t in teachers}

    enriched = []
    for c in courses:
        sec = section_map.get(c.section_id)
        c_teacher_ids = course_teacher_ids(c.teacher_id, c.teacher_ids)
        faculty = {tid: teacher_map.get(tid) for tid in c_teacher_ids}
        tch = faculty.get(c.teacher_id)
        if not sec or not tch or any(m is None for m in faculty.values()):
            continue
        enriched.append({
            "id": c.id,
            "course_code": c.course_code,
            "course_name": c.course_name,
            "course_type": c.course_type.value if hasattr(c.course_type, "value") else c.course_type,
            "weekly_sessions": c.weekly_sessions,
            "duration": c.duration,
            "section_id": c.section_id,
            "teacher_id": c.teacher_id,
            "teacher_ids": c_teacher_ids,
            "teacher_faculty_types": {
                tid: (m.faculty_type.value if hasattr(m.faculty_type, "value") else m.faculty_type)
                for tid, m in faculty.items()
            },
            "batch_label": c.batch_label,
            "required_room_type": c.required_room_type.value if hasattr(c.required_room_type, "value") else c.required_room_type,
            "section_strength": sec.strength,
            "faculty_type": tch.faculty_type.value if hasattr(tch.faculty_type, "value") else "regular",
            "priority": c.priority,
            "link_group": c.link_group,
            "program_elective_group_id": c.program_elective_group_id,
            "program_elective_student_count": (
                elective_group_map[c.program_elective_group_id].student_count
                if c.program_elective_group_id in elective_group_map else 0
            ),
        })

    sessions = expand_sessions(enriched)
    room_infos = [
        RoomInfo(r.id, r.room_number, r.room_type.value if hasattr(r.room_type, "value") else r.room_type, r.capacity)
        for r in rooms_db
    ]
    lookups = {
        "courses": {c.id: c for c in courses},
        "sections": section_map,
        "teachers": teacher_map,
        "rooms": {r.id: r for r in rooms_db},
        "timeslots": timeslots,
    }
    return sessions, room_infos, lookups, timeslots


def _to_snapshot(
    a: ScheduleAssignment,
    lookups: dict,
    ts_map: dict,
    db_session_id: Optional[int] = None,
) -> SessionSnapshot:
    course = lookups["courses"].get(a.course_id)
    section = lookups["sections"].get(a.section_id)
    teacher = lookups["teachers"].get(a.teacher_id)
    room = lookups["rooms"].get(a.room_id)
    ts = ts_map.get((a.day, a.slot_index))
    st = ts.start_time.strftime("%H:%M") if ts and hasattr(ts.start_time, "strftime") else f"{8 + a.slot_index:02d}:00"
    last = ts_map.get((a.day, a.slot_index + a.duration - 1))
    et = last.end_time.strftime("%H:%M") if last and hasattr(last.end_time, "strftime") else f"{8 + a.slot_index + a.duration:02d}:00"

    return SessionSnapshot(
        session_id=db_session_id,
        course_id=a.course_id,
        course_code=course.course_code if course else f"C-{a.course_id}",
        course_name=course.course_name if course else "",
        section_id=a.section_id,
        section_name=section.name if section else f"Sec-{a.section_id}",
        semester=section.semester if section else None,
        teacher_id=a.teacher_id,
        teacher_name=teacher.name if teacher else f"T-{a.teacher_id}",
        room_id=a.room_id,
        room_number=room.room_number if room else (a.room_number or f"R-{a.room_id}"),
        day=a.day,
        slot_index=a.slot_index,
        start_time=st,
        end_time=et,
        session_number=a.session_number,
        duration=a.duration,
        batch_label=a.batch_label,
    )


def _compute_diff(
    old_snaps: List[SessionSnapshot],
    new_snaps: List[SessionSnapshot],
) -> Tuple[List[SessionChange], int, int, int]:
    old_by_key = {(s.course_id, s.section_id, s.session_number): s for s in old_snaps}
    new_by_key = {(s.course_id, s.section_id, s.session_number): s for s in new_snaps}

    changes: List[SessionChange] = []
    moved_count = 0
    room_changed_count = 0
    unchanged_count = 0

    for key, new_s in new_by_key.items():
        old_s = old_by_key.get(key)
        if old_s is None:
            moved_count += 1
            changes.append(SessionChange(
                change_type="added",
                course_id=new_s.course_id,
                course_code=new_s.course_code,
                course_name=new_s.course_name,
                section_id=new_s.section_id,
                section_name=new_s.section_name,
                teacher_id=new_s.teacher_id,
                teacher_name=new_s.teacher_name,
                session_number=new_s.session_number,
                new_day=new_s.day,
                new_slot_index=new_s.slot_index,
                new_time=f"{new_s.start_time}-{new_s.end_time}",
                new_room_id=new_s.room_id,
                new_room_number=new_s.room_number,
            ))
            continue

        time_changed = (old_s.day != new_s.day) or (old_s.slot_index != new_s.slot_index)
        room_changed = old_s.room_id != new_s.room_id
        if time_changed:
            ctype = "moved"
            moved_count += 1
        elif room_changed:
            ctype = "room_changed"
            room_changed_count += 1
        else:
            ctype = "unchanged"
            unchanged_count += 1

        changes.append(SessionChange(
            change_type=ctype,  # type: ignore[arg-type]
            course_id=new_s.course_id,
            course_code=new_s.course_code,
            course_name=new_s.course_name,
            section_id=new_s.section_id,
            section_name=new_s.section_name,
            teacher_id=new_s.teacher_id,
            teacher_name=new_s.teacher_name,
            session_number=new_s.session_number,
            old_day=old_s.day,
            old_slot_index=old_s.slot_index,
            old_time=f"{old_s.start_time}-{old_s.end_time}",
            old_room_id=old_s.room_id,
            old_room_number=old_s.room_number,
            new_day=new_s.day,
            new_slot_index=new_s.slot_index,
            new_time=f"{new_s.start_time}-{new_s.end_time}",
            new_room_id=new_s.room_id,
            new_room_number=new_s.room_number,
        ))

    return changes, moved_count, room_changed_count, unchanged_count


def preview_ai_generate_or_reschedule(
    db: Session,
    req: PreviewGenerateOrRescheduleRequest,
) -> PreviewResultResponse:
    """Run fresh generation or minimum-perturbation rescheduling in preview mode (no DB write)."""
    started = clock.monotonic()
    constraints = list(req.constraints or [])
    scope = set(req.semesters or ([req.semester] if req.semester is not None else []))
    imported = get_import(req.import_id) if req.import_id else None
    if imported:
        if req.mode != "reschedule":
            raise ValueError("Choose Reschedule Existing Timetable to use an Excel import.")
        scope = set(imported["semesters"])

    if not constraints and req.instruction:
        parsed = parse_natural_language_constraints(
            db, req.instruction, mode=req.mode, semesters=scope or None,
            course_ids={s.course_id for s in imported["sessions"]} if imported else None,
        )
        if not parsed.valid:
            return PreviewResultResponse(
                status="INVALID_INSTRUCTION",
                mode=req.mode,
                message="; ".join(parsed.validation_errors) or "Invalid natural language instruction.",
                bottlenecks=parsed.validation_errors,
                parsed_constraints=parsed.constraints,
            )
        constraints = parsed.constraints

    if len(scope) < 2:
        return _preview_schedule(db, req, scope, imported, constraints)

    # Try shared resource constraints first. The legacy semester timetables can
    # have more simultaneous lab demand than the inventory allows across terms.
    joint_request = req.model_copy(update={"timeout_seconds": max(1, req.timeout_seconds * 0.4)})
    joint = _preview_schedule(db, joint_request, scope, imported, constraints)
    if joint.status == "VALID" or not joint.bottlenecks:
        return joint

    results = []
    payloads = []
    for semester in sorted(scope):
        remaining = req.timeout_seconds - (clock.monotonic() - started)
        if remaining <= 0:
            return joint
        separate_request = req.model_copy(update={"timeout_seconds": remaining / (len(scope) - len(results))})
        result = _preview_schedule(db, separate_request, {semester}, imported, constraints)
        if result.status != "VALID":
            result.message = f"Semester {semester}: {result.message}"
            return result
        payloads.append(_pop_preview(result.preview_id))
        results.append(result)

    old_sessions = [session for result in results for session in result.old_sessions]
    new_sessions = [session for result in results for session in result.new_sessions]
    assignments = [a for payload in payloads for a in payload["assignments"]]
    changes, moved, room_changed, unchanged = _compute_diff(old_sessions, new_sessions)
    score = sum(result.soft_constraint_score * result.sessions_scheduled for result in results) / len(new_sessions)
    duration = int((clock.monotonic() - started) * 1000)
    preview_id = uuid.uuid4().hex[:16]
    _store_preview(preview_id, {
        "mode": req.mode,
        "base_schedule_id": None,
        "assignments": assignments,
        "soft_score": score,
        "generation_time_ms": duration,
        "algorithm": "GOOGLE_OR_TOOLS_CP_SAT_PER_SEMESTER",
        "version": "Excel Reschedule" if imported else "AI Per-Semester Schedule",
        "constraints": [c.model_dump() for c in constraints],
    })
    return PreviewResultResponse(
        status="VALID", mode=req.mode, preview_id=preview_id,
        message="Each semester satisfies its own scheduling rules.",
        scope_warning="The shared solve could not find a timetable. Semesters were solved separately and may share rooms or faculty at the same time.",
        generation_time_ms=duration, soft_constraint_score=score,
        sessions_scheduled=len(new_sessions),
        sessions_expected=sum(result.sessions_expected for result in results),
        moved_count=moved, room_changed_count=room_changed, unchanged_count=unchanged,
        unlock_stage_used="per_semester",
        parsed_constraints=constraints, old_sessions=old_sessions, new_sessions=new_sessions, changes=changes,
    )


def _preview_schedule(
    db: Session,
    req: PreviewGenerateOrRescheduleRequest,
    scope: Set[int],
    imported: Optional[dict],
    constraints: List[ParsedConstraint],
) -> PreviewResultResponse:
    started = clock.monotonic()
    base_cfg, days, slots_per_day = _constraint_config(db)
    new_cfg, _meta = _apply_parsed_constraints_to_config(base_cfg, constraints, days, slots_per_day)
    new_cfg["PREFER_BALANCED_DAYS"] = req.enable_optimization

    # ── FRESH GENERATION WITH AI CONSTRAINTS ────────────────────────────────
    if req.mode == "fresh":
        sessions, room_infos, lookups, timeslots = _load_scheduling_inputs(db, semesters=scope or None)
        if not sessions:
            return PreviewResultResponse(
                status="FAILED",
                mode="fresh",
                message="No active courses/sessions found for the selected scope.",
                parsed_constraints=constraints,
            )
        covered = {lookups["sections"][s.section_id].semester for s in sessions}
        if scope - covered:
            return PreviewResultResponse(
                status="FAILED", mode="fresh", parsed_constraints=constraints,
                message=f"No active course sessions for semester(s) {', '.join(map(str, sorted(scope - covered)))}.",
            )
        new_cfg["expected_sessions_per_course"] = {
            c.id: c.weekly_sessions for c in lookups["courses"].values()
        }
        active_pe_ids = {
            c.program_elective_group_id for c in lookups["courses"].values()
            if c.program_elective_group_id is not None
        }
        new_cfg["program_elective_group_sections"] = {
            gid: secs for gid, secs in new_cfg.get("program_elective_group_sections", {}).items()
            if gid in active_pe_ids
        }
        new_cfg["program_elective_weekly_sessions"] = {
            gid: cnt for gid, cnt in new_cfg.get("program_elective_weekly_sessions", {}).items()
            if gid in active_pe_ids
        }
        solver_cfg = SolverConfig(
            timeout_seconds=req.timeout_seconds,
            max_restarts=settings.SCHEDULER_MAX_RESTARTS,
            debug=settings.SCHEDULER_DEBUG,
            days=days,
            slots_per_day=slots_per_day,
            constraint_config=new_cfg,
        )
        result = CPSATSolver(solver_cfg).solve(sessions, room_infos)
        ts_map = {(ts.day.value if hasattr(ts.day, "value") else ts.day, ts.slot_index): ts for ts in timeslots}
        if result.status != "VALID":
            return PreviewResultResponse(
                status=result.status,
                mode="fresh",
                message="Could not generate a valid timetable satisfying all hard constraints and AI rules.",
                generation_time_ms=int((clock.monotonic() - started) * 1000),
                sessions_expected=result.sessions_expected,
                bottlenecks=result.bottlenecks,
                parsed_constraints=constraints,
            )

        new_snaps = [_to_snapshot(a, lookups, ts_map) for a in result.assignments]
        soft_score = compute_soft_score(result.assignments, config=new_cfg)
        preview_id = uuid.uuid4().hex[:16]
        _store_preview(preview_id, {
            "mode": "fresh",
            "base_schedule_id": None,
            "assignments": result.assignments,
            "soft_score": soft_score,
            "generation_time_ms": result.generation_time_ms,
            "algorithm": f"{result.algorithm}_AI",
            "version": "AI-Fresh",
            "constraints": [c.model_dump() for c in constraints],
        })
        changes, moved_count, room_changed_count, unchanged_count = _compute_diff([], new_snaps)
        return PreviewResultResponse(
            status="VALID",
            mode="fresh",
            preview_id=preview_id,
            message="Fresh timetable generated with AI constraints. Review and approve to save.",
            generation_time_ms=int((clock.monotonic() - started) * 1000),
            hard_constraint_violations=0,
            soft_constraint_score=soft_score,
            sessions_scheduled=len(new_snaps),
            sessions_expected=result.sessions_expected,
            moved_count=moved_count,
            room_changed_count=room_changed_count,
            unchanged_count=unchanged_count,
            unlock_stage_used="fresh_generation",
            parsed_constraints=constraints,
            old_sessions=[],
            new_sessions=new_snaps,
            changes=changes,
        )

    # ── INTELLIGENT RESCHEDULING MODE ───────────────────────────────────────
    base_schedule_id = None
    if imported:
        section_ids = {sid for (sid,) in db.query(Section.id).filter(Section.semester.in_(scope))}
        source_sessions = [s for s in imported["sessions"] if s.section_id in section_ids]
    elif req.schedule_id:
        source_rows = (
            db.query(TimetableSession, Section.semester)
            .join(Section)
            .join(GeneratedSchedule)
            .filter(
                GeneratedSchedule.id == req.schedule_id,
                GeneratedSchedule.status == ScheduleStatus.VALID,
                GeneratedSchedule.is_stale.is_(False),
            )
            .all()
        )
        source_sessions = [session for session, semester in source_rows if not scope or semester in scope]
        if scope - {semester for _, semester in source_rows}:
            source_sessions = []
        base_schedule_id = req.schedule_id
    else:
        source_rows = list(latest_sessions_by_semester(db, scope or None))
        missing = scope - {semester for _, semester in source_rows}
        if missing:
            return PreviewResultResponse(
                status="FAILED", mode="reschedule", parsed_constraints=constraints,
                message=f"Generate or import a timetable for semester(s) {', '.join(map(str, sorted(missing)))} first.",
            )
        source_sessions = [session for session, _ in source_rows]
        schedule_ids = {session.generated_schedule_id for session in source_sessions}
        if len(schedule_ids) == 1:
            base_schedule_id = next(iter(schedule_ids))

    if not source_sessions:
        return PreviewResultResponse(
            status="FAILED", mode="reschedule", parsed_constraints=constraints,
            message="No valid timetable sessions found for the selected scope. Generate or import a timetable first.",
        )

    existing_assignments, _ = assignments_for_sessions(db, source_sessions)
    course_ids_in_schedule = {a.course_id for a in existing_assignments}
    sessions, room_infos, lookups, timeslots = _load_scheduling_inputs(
        db, course_ids_filter=course_ids_in_schedule,
    )
    existing_keys = {(a.course_id, a.session_number) for a in existing_assignments}
    solver_keys = {(a.course_id, a.session_number) for a in sessions}
    if imported and existing_keys != solver_keys:
        raise ValueError("Course data changed after import. Import the Excel workbook again.")
    version = "Excel Reschedule" if imported else (
        f"Reschedule-from-{base_schedule_id}" if base_schedule_id else "Multi-semester Reschedule"
    )
    ts_map = {(ts.day.value if hasattr(ts.day, "value") else ts.day, ts.slot_index): ts for ts in timeslots}
    new_cfg["expected_sessions_per_course"] = {
        c.id: c.weekly_sessions for c in lookups["courses"].values()
    }
    active_pe_ids = {
        c.program_elective_group_id for c in lookups["courses"].values()
        if c.program_elective_group_id is not None
    }
    new_cfg["program_elective_group_sections"] = {
        gid: secs for gid, secs in new_cfg.get("program_elective_group_sections", {}).items()
        if gid in active_pe_ids
    }
    new_cfg["program_elective_weekly_sessions"] = {
        gid: cnt for gid, cnt in new_cfg.get("program_elective_weekly_sessions", {}).items()
        if gid in active_pe_ids
    }

    # Build previous slot & room maps
    prev_slots_by_key: Dict[Tuple[int, int, int], Tuple[str, int]] = {}
    prev_rooms_by_key: Dict[Tuple[int, int, int], int] = {}
    assignment_by_sid: Dict[str, ScheduleAssignment] = {}
    for a in existing_assignments:
        key = (a.course_id, a.section_id, a.session_number)
        prev_slots_by_key[key] = (a.day, a.slot_index)
        prev_rooms_by_key[key] = a.room_id
        assignment_by_sid[str(a.session_id)] = a

    old_snaps = [
        _to_snapshot(a, lookups, ts_map, db_session_id=int(a.session_id) if str(a.session_id).isdigit() else None)
        for a in existing_assignments
    ]

    affected_sids, affected_reasons = _identify_affected_sessions(
        existing_assignments, new_cfg
    )

    # Gradual unlocking stages
    affected_keys = {
        (assignment_by_sid[sid].course_id, assignment_by_sid[sid].section_id, assignment_by_sid[sid].session_number)
        for sid in affected_sids if sid in assignment_by_sid
    }
    affected_sections = {assignment_by_sid[sid].section_id for sid in affected_sids if sid in assignment_by_sid}
    affected_teachers = {
        tid
        for sid in affected_sids if sid in assignment_by_sid
        for tid in (assignment_by_sid[sid].teacher_ids or [assignment_by_sid[sid].teacher_id])
    }

    # Stage 0: No hard violations and no affected sessions and no soft constraints
    if not affected_keys and not affected_reasons and not new_cfg.get("ai_soft_constraints"):
        preview_id = uuid.uuid4().hex[:16]
        _store_preview(preview_id, {
            "mode": "reschedule",
            "base_schedule_id": base_schedule_id,
            "assignments": existing_assignments,
            "soft_score": compute_soft_score(existing_assignments, config=new_cfg),
            "generation_time_ms": int((clock.monotonic() - started) * 1000),
            "algorithm": "GOOGLE_OR_TOOLS_CP_SAT_RESCHEDULE",
            "version": version,
            "constraints": [c.model_dump() for c in constraints],
        })
        changes, moved_count, room_changed_count, unchanged_count = _compute_diff(old_snaps, old_snaps)
        return PreviewResultResponse(
            status="VALID",
            mode="reschedule",
            preview_id=preview_id,
            base_schedule_id=base_schedule_id,
            message="Existing timetable already satisfies all requested constraints with 0 changes.",
            generation_time_ms=int((clock.monotonic() - started) * 1000),
            hard_constraint_violations=0,
            soft_constraint_score=compute_soft_score(existing_assignments, config=new_cfg),
            sessions_scheduled=len(old_snaps),
            sessions_expected=len(sessions),
            moved_count=moved_count,
            room_changed_count=room_changed_count,
            unchanged_count=unchanged_count,
            unlock_stage_used="stage_0_no_changes_needed",
            affected_reasons=affected_reasons,
            parsed_constraints=constraints,
            old_sessions=old_snaps,
            new_sessions=old_snaps,
            changes=changes,
        )

    stages = []
    if affected_keys:
        # Stage 1: Lock all unaffected sessions
        stages.append((
            "stage_1_strict_lock",
            {k: v for k, v in prev_slots_by_key.items() if k not in affected_keys},
        ))
        # Stage 2: Unlock affected + same section/teacher neighborhood
        neighborhood_unlocked = {
            (a.course_id, a.section_id, a.session_number)
            for a in existing_assignments
            if (a.course_id, a.section_id, a.session_number) in affected_keys
            or a.section_id in affected_sections
            or any(t in affected_teachers for t in (a.teacher_ids or [a.teacher_id]))
        }
        stages.append((
            "stage_2_neighborhood_unlock",
            {k: v for k, v in prev_slots_by_key.items() if k not in neighborhood_unlocked},
        ))
    # Stage 3: Full unlock with minimum perturbation + AddHint
    stages.append(("stage_3_full_min_perturbation", {}))

    best_result = None
    used_stage = None
    last_bottlenecks: List[str] = []
    per_stage_timeout = float(req.timeout_seconds) / len(stages)

    for stage_name, locked_slots in stages:
        stage_cfg = dict(new_cfg)
        stage_cfg["locked_unit_slots"] = locked_slots
        stage_cfg["warm_start_slots"] = prev_slots_by_key
        stage_cfg["previous_unit_rooms"] = prev_rooms_by_key
        stage_cfg["minimize_perturbation"] = True
        stage_cfg["PREFER_BALANCED_DAYS"] = False  # Keep perturbation minimal rather than rebalancing

        solver_cfg = SolverConfig(
            timeout_seconds=per_stage_timeout,
            max_restarts=settings.SCHEDULER_MAX_RESTARTS,
            debug=settings.SCHEDULER_DEBUG,
            days=days,
            slots_per_day=slots_per_day,
            constraint_config=stage_cfg,
        )
        res = CPSATSolver(solver_cfg).solve(sessions, room_infos)
        if res.status == "VALID":
            best_result = res
            used_stage = stage_name
            break
        last_bottlenecks = res.bottlenecks or last_bottlenecks

    if best_result is None:
        return PreviewResultResponse(
            status="INFEASIBLE",
            mode="reschedule",
            base_schedule_id=base_schedule_id,
            message="No feasible rescheduling found without violating hard timetable constraints.",
            generation_time_ms=int((clock.monotonic() - started) * 1000),
            sessions_expected=len(sessions),
            affected_reasons=affected_reasons,
            bottlenecks=last_bottlenecks or [
                "All gradual unlocking stages failed to satisfy the new constraints alongside existing hard rules."
            ],
            parsed_constraints=constraints,
            old_sessions=old_snaps,
        )

    new_snaps = [_to_snapshot(a, lookups, ts_map) for a in best_result.assignments]
    changes, moved_count, room_changed_count, unchanged_count = _compute_diff(old_snaps, new_snaps)
    soft_score = compute_soft_score(best_result.assignments, config=new_cfg)

    preview_id = uuid.uuid4().hex[:16]
    _store_preview(preview_id, {
        "mode": "reschedule",
        "base_schedule_id": base_schedule_id,
        "assignments": best_result.assignments,
        "soft_score": soft_score,
        "generation_time_ms": int((clock.monotonic() - started) * 1000),
        "algorithm": "GOOGLE_OR_TOOLS_CP_SAT_RESCHEDULE",
        "version": version,
        "constraints": [c.model_dump() for c in constraints],
    })

    return PreviewResultResponse(
        status="VALID",
        mode="reschedule",
        preview_id=preview_id,
        base_schedule_id=base_schedule_id,
        message=(
            f"Rescheduled successfully using {used_stage}: "
            f"{moved_count} session(s) moved, {room_changed_count} room change(s), {unchanged_count} unchanged."
        ),
        generation_time_ms=int((clock.monotonic() - started) * 1000),
        hard_constraint_violations=0,
        soft_constraint_score=soft_score,
        sessions_scheduled=len(new_snaps),
        sessions_expected=len(sessions),
        moved_count=moved_count,
        room_changed_count=room_changed_count,
        unchanged_count=unchanged_count,
        unlock_stage_used=used_stage,
        affected_reasons=affected_reasons,
        parsed_constraints=constraints,
        old_sessions=old_snaps,
        new_sessions=new_snaps,
        changes=changes,
    )


def approve_preview(db: Session, preview_id: str) -> ApprovePreviewResponse:
    """Publish a preview and retain the latest five saved versions."""
    if preview_id.startswith("import-"):
        raise KeyError("Generate a timetable preview before approving.")
    data = _pop_preview(preview_id)
    if not data:
        raise KeyError("Preview not found or already approved/rejected.")

    constraint_profile = get_current_profile(db)
    timeslots = db.query(Timeslot).all()
    ts_map = {
        (ts.day.value if hasattr(ts.day, "value") else ts.day, ts.slot_index): ts
        for ts in timeslots
    }

    schedule = GeneratedSchedule(
        generated_at=datetime.utcnow(),
        status=ScheduleStatus.VALID,
        hard_constraint_violations=0,
        soft_constraint_score=data["soft_score"],
        generation_time_ms=data["generation_time_ms"],
        algorithm=data["algorithm"],
        version=data["version"],
        constraint_profile_version=constraint_profile.version,
        constraint_config_snapshot={
            **dict(constraint_profile.config),
            "ai_constraints": data.get("constraints", []),
        },
        is_stale=False,
    )
    db.add(schedule)
    db.flush()

    for a in data["assignments"]:
        ts = ts_map.get((a.day, a.slot_index))
        last_ts = ts_map.get((a.day, a.slot_index + a.duration - 1))
        if ts is None or last_ts is None:
            raise ValueError("The timetable periods changed after this preview. Generate a new preview.")
        db.add(TimetableSession(
            course_id=a.course_id,
            section_id=a.section_id,
            teacher_id=a.teacher_id,
            room_id=a.room_id,
            timeslot_id=ts.id,
            day=a.day,
            start_time=ts.start_time,
            end_time=last_ts.end_time,
            session_number=a.session_number,
            generated_schedule_id=schedule.id,
        ))
    prune_schedule_versions(db)
    db.commit()
    refresh_vacancy_cache(db, schedule)

    return ApprovePreviewResponse(
        status="APPROVED",
        schedule_id=schedule.id,
        previous_schedule_id=data.get("base_schedule_id"),
        version=schedule.version,
        message=f"Saved schedule #{schedule.id}. Previous version(s) preserved for rollback.",
    )


def reject_preview(preview_id: str) -> bool:
    """Discard a pending preview without modifying the database."""
    return _pop_preview(preview_id) is not None


def list_schedule_versions(db: Session) -> List[ScheduleVersionItem]:
    """Return the five most recent successful versions, newest first."""
    schedules = (
        db.query(GeneratedSchedule)
        .filter(GeneratedSchedule.status == ScheduleStatus.VALID)
        .order_by(GeneratedSchedule.generated_at.desc(), GeneratedSchedule.id.desc())
        .limit(MAX_SCHEDULE_VERSIONS)
        .all()
    )
    current = latest_valid_schedule(db)
    current_id = current.id if current else None

    items = []
    for s in schedules:
        count = db.query(TimetableSession).filter(TimetableSession.generated_schedule_id == s.id).count()
        items.append(ScheduleVersionItem(
            id=s.id,
            generated_at=s.generated_at,
            status=s.status.value if hasattr(s.status, "value") else str(s.status),
            algorithm=s.algorithm,
            version=s.version,
            soft_constraint_score=s.soft_constraint_score,
            hard_constraint_violations=s.hard_constraint_violations,
            is_stale=bool(s.is_stale),
            session_count=count,
            is_current=(s.id == current_id),
        ))
    return items


def rollback_to_schedule(db: Session, schedule_id: int) -> RollbackResponse:
    """Restore a previous valid schedule version non-destructively as the new active schedule."""
    target = db.get(GeneratedSchedule, schedule_id)
    if not target or target.status != ScheduleStatus.VALID:
        raise ValueError(f"Valid schedule #{schedule_id} not found.")

    source_sessions = (
        db.query(TimetableSession)
        .filter(TimetableSession.generated_schedule_id == target.id)
        .all()
    )
    if not source_sessions:
        raise ValueError(f"Schedule #{schedule_id} has no sessions to restore.")

    version_label = f"Rollback to #{schedule_id}"
    restored = GeneratedSchedule(
        generated_at=datetime.utcnow(),
        status=ScheduleStatus.VALID,
        hard_constraint_violations=target.hard_constraint_violations,
        soft_constraint_score=target.soft_constraint_score,
        generation_time_ms=0,
        algorithm=target.algorithm,
        version=version_label,
        constraint_profile_version=target.constraint_profile_version,
        constraint_config_snapshot=target.constraint_config_snapshot,
        is_stale=False,
    )
    db.add(restored)
    db.flush()

    for s in source_sessions:
        db.add(TimetableSession(
            course_id=s.course_id,
            section_id=s.section_id,
            teacher_id=s.teacher_id,
            room_id=s.room_id,
            timeslot_id=s.timeslot_id,
            day=s.day,
            start_time=s.start_time,
            end_time=s.end_time,
            session_number=s.session_number,
            generated_schedule_id=restored.id,
        ))
    prune_schedule_versions(db)
    db.commit()
    refresh_vacancy_cache(db, restored)

    return RollbackResponse(
        status="ROLLED_BACK",
        restored_from_schedule_id=schedule_id,
        new_schedule_id=restored.id,
        version=version_label,
        message=f"Restored timetable from version #{schedule_id} as active schedule #{restored.id}.",
    )
