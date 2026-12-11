"""AI-Based NLP Constraint Parser using Google Gemini API + DB entity resolution & validation."""
from __future__ import annotations

import json
import logging
import os
import re
import time as clock
import uuid
from datetime import time
from typing import Any, Dict, List, Optional, Tuple

from dotenv import dotenv_values
import httpx
from sqlalchemy.orm import Session

from app.core.config import BACKEND_DIR, settings
from app.models import Course, Room, Section, Teacher, Timeslot
from app.schemas.ai_constraints import (
    ConstraintMode,
    NLPParseResponse,
    ParsedConstraint,
)

logger = logging.getLogger(__name__)

VALID_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
DAY_ALIASES = {
    "mon": "Monday", "monday": "Monday",
    "tue": "Tuesday", "tues": "Tuesday", "tuesday": "Tuesday",
    "wed": "Wednesday", "wednesday": "Wednesday",
    "thu": "Thursday", "thur": "Thursday", "thurs": "Thursday", "thursday": "Thursday",
    "fri": "Friday", "friday": "Friday",
    "sat": "Saturday", "saturday": "Saturday",
}

ALLOWED_TYPES = {
    "teacher_unavailable",
    "room_unavailable",
    "section_unavailable",
    "shift_session",
    "pin_session",
    "avoid_day",
    "prefer_day",
    "avoid_slot",
    "prefer_slot",
    "max_daily_hours",
    "max_consecutive_periods",
    "room_preference",
}


def load_db_context(db: Session, semester: Optional[int] = None, semesters=None, course_ids=None) -> Dict[str, Any]:
    """Load active teachers, sections, courses, rooms, and timeslots for entity resolution."""
    teachers = db.query(Teacher).filter(Teacher.active.is_(True)).all()
    section_q = db.query(Section).filter(Section.active.is_(True))
    course_q = db.query(Course).filter(Course.active.is_(True))
    scope = semesters if semesters is not None else ([semester] if semester is not None else None)
    if scope is not None:
        section_q = section_q.filter(Section.semester.in_(scope))
        course_q = course_q.join(Section).filter(Section.semester.in_(scope))
    if course_ids is not None:
        course_q = course_q.filter(Course.id.in_(course_ids))
        section_q = section_q.filter(Section.id.in_(course_q.with_entities(Course.section_id).scalar_subquery()))
    sections = section_q.all()
    courses = course_q.all()
    rooms = db.query(Room).filter(Room.active.is_(True)).all()
    timeslots = db.query(Timeslot).all()

    slot_map: Dict[int, Dict[str, str]] = {}
    days_present = set()
    for ts in timeslots:
        day_val = ts.day.value if hasattr(ts.day, "value") else str(ts.day)
        days_present.add(day_val)
        st = ts.start_time.strftime("%H:%M") if hasattr(ts.start_time, "strftime") else str(ts.start_time)[:5]
        et = ts.end_time.strftime("%H:%M") if hasattr(ts.end_time, "strftime") else str(ts.end_time)[:5]
        if ts.slot_index not in slot_map:
            slot_map[ts.slot_index] = {"slot_index": ts.slot_index, "start_time": st, "end_time": et}

    ordered_days = [d for d in VALID_DAYS if d in days_present] or list(VALID_DAYS)
    ordered_slots = [slot_map[idx] for idx in sorted(slot_map)]

    return {
        "teachers": [
            {"id": t.id, "name": t.name, "employee_id": t.employee_id}
            for t in teachers
        ],
        "sections": [
            {"id": s.id, "name": s.name, "semester": s.semester, "program": s.program}
            for s in sections
        ],
        "courses": [
            {
                "id": c.id,
                "course_code": c.course_code,
                "course_name": c.course_name,
                "section_id": c.section_id,
                "teacher_id": c.teacher_id,
                "course_type": c.course_type.value if hasattr(c.course_type, "value") else str(c.course_type),
            }
            for c in courses
        ],
        "rooms": [
            {
                "id": r.id,
                "room_number": r.room_number,
                "room_type": r.room_type.value if hasattr(r.room_type, "value") else str(r.room_type),
                "capacity": r.capacity,
            }
            for r in rooms
        ],
        "days": ordered_days,
        "slots": ordered_slots,
    }


def _build_gemini_prompt(instruction: str, mode: ConstraintMode, context: Dict[str, Any]) -> str:
    """Build a structured prompt with DB entities and strict JSON schema instructions."""
    compact_context = {
        "teachers": [{"id": t["id"], "name": t["name"], "employee_id": t["employee_id"]} for t in context["teachers"][:120]],
        "sections": [{"id": s["id"], "name": s["name"], "semester": s["semester"]} for s in context["sections"][:60]],
        "courses": [
            {"id": c["id"], "code": c["course_code"], "name": c["course_name"], "section_id": c["section_id"], "teacher_id": c["teacher_id"]}
            for c in context["courses"][:150]
        ],
        "rooms": [{"id": r["id"], "room_number": r["room_number"], "type": r["room_type"]} for r in context["rooms"][:80]],
        "days": context["days"],
        "slots": context["slots"],
    }

    return f"""You are a constraint extraction engine for a university timetable scheduling system.
Convert the user's natural language instruction into structured JSON constraints using ONLY the database entities provided below.

Mode: {mode}
Database Entities:
{json.dumps(compact_context, ensure_ascii=False)}

Allowed constraint types:
1. "teacher_unavailable": Teacher cannot teach on specified days/slot_indices. Requires teacher_id or teacher_name, days (list), slot_indices (list; empty means all slots on those days).
2. "room_unavailable": Room cannot be used on specified days/slot_indices. Requires room_id or room_number, days (list), slot_indices (list; empty means all slots on those days).
3. "section_unavailable": Section cannot have classes on specified days/slot_indices. Requires section_id or section_name, days (list), slot_indices (list).
4. "shift_session": Move/reschedule a course/session to a target day and/or target_slot_index (and optional target_room_id/target_room_number). Requires course_id or course_code (and section_id/section_name if specified), target_day, target_slot_index.
5. "pin_session": Fix a course/session at a specific target_day and target_slot_index (and optional target_room_id).
6. "avoid_day": Teacher, course, or section should avoid (HARD or SOFT) specific days.
7. "prefer_day": Teacher, course, or section prefers (SOFT) specific days.
8. "avoid_slot": Teacher, course, or section should avoid (HARD or SOFT) specific slot_indices (e.g. "no classes after 3 PM" -> slot_indices for 15:00+).
9. "prefer_slot": Teacher, course, or section prefers (SOFT) specific slot_indices (e.g. "morning" -> slots before 12:00).
10. "max_daily_hours": Override maximum daily hours (value: integer) for a teacher, section, or globally.
11. "max_consecutive_periods": Override maximum consecutive periods (value: integer).
12. "room_preference": Require (HARD) or prefer (SOFT) a specific room for a course or section.

Severity classification:
- "HARD": words like must, cannot, unavailable, blocked, maintenance, absent, on leave, shift to, move to, required, never, no classes.
- "SOFT": words like prefer, ideally, try to, avoid if possible, would like, minimize.

Return strictly a JSON object with this exact shape:
{{
  "summary": "Brief 1-sentence summary of the parsed request",
  "constraints": [
    {{
      "type": "...",
      "severity": "HARD" | "SOFT",
      "weight": 10.0,
      "teacher_id": null or int,
      "teacher_name": null or string,
      "course_id": null or int,
      "course_code": null or string,
      "course_name": null or string,
      "section_id": null or int,
      "section_name": null or string,
      "room_id": null or int,
      "room_number": null or string,
      "days": ["Monday"],
      "slot_indices": [0, 1],
      "target_day": null or string,
      "target_slot_index": null or int,
      "target_room_id": null or int,
      "target_room_number": null or string,
      "value": null or int,
      "description": "Human-readable description"
    }}
  ],
  "unresolvable_notes": ["Any entity or part of the instruction that could not be matched to the database"]
}}

User instruction:
\"\"\"{instruction}\"\"\"
"""


def _get_gemini_api_key() -> str:
    """Resolve GEMINI_API_KEY from env, settings, or backend/.env dynamically."""
    env_val = (os.getenv("GEMINI_API_KEY") or "").strip()
    if env_val and env_val != "your_gemini_api_key_here":
        return env_val
    cfg_val = (settings.GEMINI_API_KEY or "").strip()
    if cfg_val and cfg_val != "your_gemini_api_key_here":
        return cfg_val
    dotenv_path = BACKEND_DIR / ".env"
    if dotenv_path.exists():
        vals = dotenv_values(dotenv_path)
        file_val = (vals.get("GEMINI_API_KEY") or "").strip()
        if file_val and file_val != "your_gemini_api_key_here":
            return file_val
    return ""


def _get_gemini_model() -> str:
    """Resolve GEMINI_MODEL from env, backend/.env, or settings dynamically."""
    env_val = (os.getenv("GEMINI_MODEL") or "").strip()
    if env_val:
        return env_val
    dotenv_path = BACKEND_DIR / ".env"
    if dotenv_path.exists():
        vals = dotenv_values(dotenv_path)
        file_val = (vals.get("GEMINI_MODEL") or "").strip()
        if file_val:
            return file_val
    return (settings.GEMINI_MODEL or "gemini-3.5-flash-lite").strip()


def _call_gemini_api(prompt: str) -> Dict[str, Any]:
    """Call Google Gemini generateContent REST API and return parsed JSON."""
    api_key = _get_gemini_api_key()
    if not api_key:
        raise ValueError(
            "GEMINI_API_KEY is not configured. Set GEMINI_API_KEY in backend/.env to enable AI NLP constraint parsing."
        )

    model = _get_gemini_model()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            with httpx.Client(timeout=25.0) as client:
                resp = client.post(url, params={"key": api_key}, json=payload)
                if resp.status_code in (500, 502, 503, 504) and attempt < 2:
                    clock.sleep(0.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                data = resp.json()
                last_exc = None
                break
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text[:300] if exc.response is not None else str(exc)
            raise RuntimeError(f"Gemini API HTTP {exc.response.status_code}: {detail}") from exc
        except httpx.RequestError as exc:
            last_exc = exc
            if attempt < 2:
                clock.sleep(0.5 * (attempt + 1))
                continue
            raise RuntimeError(f"Gemini API network error: {exc}") from exc

    if last_exc is not None:
        raise RuntimeError(f"Gemini API network error: {last_exc}") from last_exc

    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"Unexpected Gemini API response structure: {data}") from exc

    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Gemini returned invalid JSON: {cleaned[:250]}") from exc


def _normalize_token(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _resolve_teacher(
    teacher_id: Optional[int], teacher_name: Optional[str], teachers: List[Dict[str, Any]]
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    by_id = {t["id"]: t for t in teachers}
    if teacher_id is not None and teacher_id in by_id:
        return by_id[teacher_id], None
    if not teacher_name:
        return None, None

    q = teacher_name.strip().lower()
    q_norm = _normalize_token(teacher_name)
    for t in teachers:
        if t["name"].strip().lower() == q or (t.get("employee_id") or "").strip().lower() == q:
            return t, None
    matches = [
        t for t in teachers
        if q in t["name"].lower() or q_norm in _normalize_token(t["name"])
    ]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        names = ", ".join(m["name"] for m in matches[:5])
        return None, f"Ambiguous teacher '{teacher_name}'; matched: {names}."
    return None, f"Unknown teacher '{teacher_name}'. Check faculty records."


def _resolve_section(
    section_id: Optional[int], section_name: Optional[str], sections: List[Dict[str, Any]]
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    by_id = {s["id"]: s for s in sections}
    if section_id is not None and section_id in by_id:
        return by_id[section_id], None
    if not section_name:
        return None, None

    q = section_name.strip().lower()
    q_norm = _normalize_token(section_name)
    for s in sections:
        if s["name"].strip().lower() == q or _normalize_token(s["name"]) == q_norm:
            return s, None
    matches = [s for s in sections if q in s["name"].lower() or q_norm in _normalize_token(s["name"])]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        names = ", ".join(m["name"] for m in matches[:5])
        return None, f"Ambiguous section '{section_name}'; matched: {names}."
    return None, f"Unknown section '{section_name}'. Check section records."


def _resolve_course(
    course_id: Optional[int],
    course_code: Optional[str],
    course_name: Optional[str],
    section_id: Optional[int],
    courses: List[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    by_id = {c["id"]: c for c in courses}
    if course_id is not None and course_id in by_id:
        return by_id[course_id], None
    if not course_code and not course_name:
        return None, None

    pool = [c for c in courses if section_id is None or c["section_id"] == section_id]
    if course_code:
        code_norm = _normalize_token(course_code)
        exact = [c for c in pool if _normalize_token(c["course_code"]) == code_norm]
        if len(exact) == 1:
            return exact[0], None
        if len(exact) > 1:
            return exact[0], None
    if course_name:
        q = course_name.strip().lower()
        q_norm = _normalize_token(course_name)
        exact_n = [c for c in pool if c["course_name"].strip().lower() == q or _normalize_token(c["course_name"]) == q_norm]
        if exact_n:
            return exact_n[0], None
        partial = [c for c in pool if q in c["course_name"].lower() or q_norm in _normalize_token(c["course_name"])]
        if len(partial) == 1:
            return partial[0], None
        if len(partial) > 1:
            return partial[0], None

    label = course_code or course_name
    return None, f"Unknown course '{label}'{' for the specified section' if section_id else ''}."


def _resolve_room(
    room_id: Optional[int], room_number: Optional[str], rooms: List[Dict[str, Any]]
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    by_id = {r["id"]: r for r in rooms}
    if room_id is not None and room_id in by_id:
        return by_id[room_id], None
    if not room_number:
        return None, None

    q = room_number.strip().lower()
    q_norm = _normalize_token(room_number)
    for r in rooms:
        if r["room_number"].strip().lower() == q or _normalize_token(r["room_number"]) == q_norm:
            return r, None
    matches = [r for r in rooms if q in r["room_number"].lower() or q_norm in _normalize_token(r["room_number"])]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        names = ", ".join(m["room_number"] for m in matches[:5])
        return None, f"Ambiguous room '{room_number}'; matched: {names}."
    return None, f"Unknown room '{room_number}'. Check room inventory."


def _resolve_days(raw_days: Any, valid_days: List[str]) -> Tuple[List[str], List[str]]:
    if not raw_days:
        return [], []
    if isinstance(raw_days, str):
        raw_days = [raw_days]
    resolved: List[str] = []
    errors: List[str] = []
    for d in raw_days:
        key = str(d).strip().lower()
        if key in ("all", "every day", "everyday"):
            return list(valid_days), []
        if key in ("weekdays", "weekday"):
            return [day for day in valid_days if day != "Saturday"], []
        canonical = DAY_ALIASES.get(key)
        if canonical and canonical in valid_days:
            if canonical not in resolved:
                resolved.append(canonical)
        else:
            errors.append(f"Invalid day '{d}'. Valid days are: {', '.join(valid_days)}.")
    return resolved, errors


def _resolve_slots(raw_slots: Any, slots_meta: List[Dict[str, Any]]) -> Tuple[List[int], List[str]]:
    if raw_slots is None or raw_slots == []:
        return [], []
    if not isinstance(raw_slots, list):
        raw_slots = [raw_slots]
    valid_indices = {s["slot_index"] for s in slots_meta}
    resolved: List[int] = []
    errors: List[str] = []
    for item in raw_slots:
        if isinstance(item, int):
            if item in valid_indices:
                if item not in resolved:
                    resolved.append(item)
            else:
                errors.append(f"Invalid slot index {item}. Valid indices: {sorted(valid_indices)}.")
        else:
            s_str = str(item).strip()
            if s_str.isdigit():
                idx = int(s_str)
                if idx in valid_indices:
                    if idx not in resolved:
                        resolved.append(idx)
                else:
                    errors.append(f"Invalid slot index {idx}.")
            else:
                # Match by start_time prefix e.g. "09:00" or "9:00"
                m = re.match(r"^(\d{1,2}):(\d{2})$", s_str)
                if m:
                    hhmm = f"{int(m.group(1)):02d}:{m.group(2)}"
                    matched = [s["slot_index"] for s in slots_meta if s["start_time"] == hhmm]
                    if matched:
                        for idx in matched:
                            if idx not in resolved:
                                resolved.append(idx)
                    else:
                        errors.append(f"No timeslot starts at '{s_str}'.")
                else:
                    errors.append(f"Unrecognized slot specifier '{item}'.")
    return sorted(resolved), errors


def resolve_and_validate_constraints(
    raw_constraints: List[Dict[str, Any]],
    context: Dict[str, Any],
) -> Tuple[List[ParsedConstraint], List[str], List[str]]:
    """Resolve entity references against DB records and validate every constraint."""
    validated: List[ParsedConstraint] = []
    errors: List[str] = []
    warnings: List[str] = []

    all_slot_indices = [s["slot_index"] for s in context["slots"]]

    for idx, raw in enumerate(raw_constraints, start=1):
        ctype = str(raw.get("type") or "").strip()
        if ctype not in ALLOWED_TYPES:
            errors.append(f"Constraint #{idx}: Unsupported constraint type '{ctype}'.")
            continue

        severity = str(raw.get("severity") or "HARD").upper()
        if severity not in ("HARD", "SOFT"):
            warnings.append(f"Constraint #{idx}: Unknown severity '{severity}', defaulted to HARD.")
            severity = "HARD"

        weight = float(raw.get("weight") or 10.0)
        if weight < 0:
            weight = 10.0

        teacher, err = _resolve_teacher(raw.get("teacher_id"), raw.get("teacher_name"), context["teachers"])
        if err:
            errors.append(f"Constraint #{idx}: {err}")
            continue

        section, err = _resolve_section(raw.get("section_id"), raw.get("section_name"), context["sections"])
        if err:
            errors.append(f"Constraint #{idx}: {err}")
            continue

        course, err = _resolve_course(
            raw.get("course_id"),
            raw.get("course_code"),
            raw.get("course_name"),
            section["id"] if section else None,
            context["courses"],
        )
        if err:
            errors.append(f"Constraint #{idx}: {err}")
            continue

        room, err = _resolve_room(raw.get("room_id"), raw.get("room_number"), context["rooms"])
        if err:
            errors.append(f"Constraint #{idx}: {err}")
            continue

        target_room, err = _resolve_room(
            raw.get("target_room_id"), raw.get("target_room_number"), context["rooms"]
        )
        if err:
            errors.append(f"Constraint #{idx}: {err}")
            continue

        days, day_errs = _resolve_days(raw.get("days"), context["days"])
        errors.extend(f"Constraint #{idx}: {e}" for e in day_errs)
        if day_errs:
            continue

        slot_indices, slot_errs = _resolve_slots(raw.get("slot_indices"), context["slots"])
        errors.extend(f"Constraint #{idx}: {e}" for e in slot_errs)
        if slot_errs:
            continue

        target_day = None
        if raw.get("target_day"):
            td_list, td_errs = _resolve_days([raw["target_day"]], context["days"])
            if td_errs:
                errors.extend(f"Constraint #{idx}: {e}" for e in td_errs)
                continue
            target_day = td_list[0] if td_list else None

        target_slot_index = None
        if raw.get("target_slot_index") is not None:
            ts_list, ts_errs = _resolve_slots([raw["target_slot_index"]], context["slots"])
            if ts_errs:
                errors.extend(f"Constraint #{idx}: {e}" for e in ts_errs)
                continue
            target_slot_index = ts_list[0] if ts_list else None

        # Type-specific validation
        if ctype == "teacher_unavailable":
            if not teacher:
                errors.append(f"Constraint #{idx}: 'teacher_unavailable' requires a valid teacher.")
                continue
            if not days:
                days = list(context["days"])
            if not slot_indices:
                slot_indices = list(all_slot_indices)
        elif ctype == "room_unavailable":
            if not room:
                errors.append(f"Constraint #{idx}: 'room_unavailable' requires a valid room.")
                continue
            if not days:
                days = list(context["days"])
            if not slot_indices:
                slot_indices = list(all_slot_indices)
        elif ctype == "section_unavailable":
            if not section:
                errors.append(f"Constraint #{idx}: 'section_unavailable' requires a valid section.")
                continue
            if not days:
                days = list(context["days"])
            if not slot_indices:
                slot_indices = list(all_slot_indices)
        elif ctype in ("shift_session", "pin_session"):
            if not course and not teacher and not section:
                errors.append(f"Constraint #{idx}: '{ctype}' requires a valid course, section, or teacher.")
                continue
            if target_day is None and target_slot_index is None and target_room is None:
                errors.append(f"Constraint #{idx}: '{ctype}' requires target_day, target_slot_index, or target_room.")
                continue
        elif ctype in ("avoid_day", "prefer_day"):
            if not days:
                errors.append(f"Constraint #{idx}: '{ctype}' requires at least one valid day.")
                continue
        elif ctype in ("avoid_slot", "prefer_slot"):
            if not slot_indices:
                errors.append(f"Constraint #{idx}: '{ctype}' requires at least one valid slot_index.")
                continue
        elif ctype in ("max_daily_hours", "max_consecutive_periods"):
            val = raw.get("value")
            if not isinstance(val, int) or val <= 0 or val > 10:
                errors.append(f"Constraint #{idx}: '{ctype}' requires an integer value between 1 and 10.")
                continue
        elif ctype == "room_preference":
            if not room and not target_room:
                errors.append(f"Constraint #{idx}: 'room_preference' requires a valid room.")
                continue
            if not room and target_room:
                room = target_room

        pc = ParsedConstraint(
            id=str(raw.get("id") or f"c_{uuid.uuid4().hex[:8]}"),
            type=ctype,  # type: ignore[arg-type]
            severity=severity,  # type: ignore[arg-type]
            weight=weight,
            teacher_id=teacher["id"] if teacher else None,
            teacher_name=teacher["name"] if teacher else None,
            course_id=course["id"] if course else None,
            course_code=course["course_code"] if course else None,
            course_name=course["course_name"] if course else None,
            section_id=section["id"] if section else (course["section_id"] if course else None),
            section_name=section["name"] if section else None,
            room_id=room["id"] if room else None,
            room_number=room["room_number"] if room else None,
            days=days,
            slot_indices=slot_indices,
            target_day=target_day,
            target_slot_index=target_slot_index,
            target_room_id=target_room["id"] if target_room else None,
            target_room_number=target_room["room_number"] if target_room else None,
            value=raw.get("value"),
            description=str(raw.get("description") or f"{ctype} ({severity})"),
        )
        validated.append(pc)

    return validated, errors, warnings


def _local_rule_fallback(
    instruction: str, mode: ConstraintMode, context: Dict[str, Any]
) -> Dict[str, Any]:
    """Deterministic fallback parser when GEMINI_API_KEY is not configured."""
    text = instruction.strip()
    lower = text.lower()
    is_soft = any(w in lower for w in ("prefer", "ideally", "try to", "avoid if possible", "would like"))
    severity = "SOFT" if is_soft else "HARD"

    # Extract days mentioned
    days: List[str] = []
    for alias, canonical in DAY_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", lower) and canonical in context["days"]:
            if canonical not in days:
                days.append(canonical)

    # Extract slot indices from time expressions
    slots_meta = context["slots"]
    slot_indices: List[int] = []
    if "morning" in lower:
        slot_indices = [s["slot_index"] for s in slots_meta if s["start_time"] < "12:00"]
    elif "afternoon" in lower:
        slot_indices = [s["slot_index"] for s in slots_meta if s["start_time"] >= "12:00"]

    after_m = re.search(r"after\s+(\d{1,2})(?::(\d{2}))?", lower)
    before_m = re.search(r"before\s+(\d{1,2})(?::(\d{2}))?", lower)
    at_m = re.search(r"\b(?:at|to)\s+(\d{1,2})(?::(\d{2}))?", lower)
    if after_m:
        hh = f"{int(after_m.group(1)):02d}:{after_m.group(2) or '00'}"
        slot_indices = [s["slot_index"] for s in slots_meta if s["start_time"] >= hh]
    elif before_m:
        hh = f"{int(before_m.group(1)):02d}:{before_m.group(2) or '00'}"
        slot_indices = [s["slot_index"] for s in slots_meta if s["end_time"] <= hh or s["start_time"] < hh]
    elif at_m and not slot_indices:
        hh = f"{int(at_m.group(1)):02d}:{at_m.group(2) or '00'}"
        slot_indices = [s["slot_index"] for s in slots_meta if s["start_time"] == hh]

    # Match entities present in instruction
    matched_teacher = next(
        (t for t in context["teachers"] if t["name"].lower() in lower or _normalize_token(t["name"]) in _normalize_token(lower)),
        None,
    )
    if not matched_teacher:
        # Match last name token (e.g. "Sharma")
        for t in context["teachers"]:
            parts = [p.lower() for p in re.split(r"\s+", t["name"]) if len(p) >= 4 and p.lower() not in ("prof.", "prof", "miss", "mrs.")]
            if any(re.search(rf"\b{re.escape(p)}\b", lower) for p in parts):
                matched_teacher = t
                break

    matched_room = next(
        (r for r in context["rooms"] if r["room_number"].lower() in lower or _normalize_token(r["room_number"]) in _normalize_token(lower)),
        None,
    )
    matched_section = next(
        (s for s in context["sections"] if s["name"].lower() in lower or _normalize_token(s["name"]) in _normalize_token(lower)),
        None,
    )
    matched_course = next(
        (
            c for c in context["courses"]
            if (c["course_code"].lower() in lower or c["course_name"].lower() in lower)
            and (matched_section is None or c["section_id"] == matched_section["id"])
        ),
        None,
    )

    constraints: List[Dict[str, Any]] = []
    if any(w in lower for w in ("shift", "move", "reschedule")) and matched_course:
        constraints.append({
            "type": "shift_session",
            "severity": severity,
            "course_id": matched_course["id"],
            "section_id": matched_section["id"] if matched_section else matched_course["section_id"],
            "target_day": days[0] if days else None,
            "target_slot_index": slot_indices[0] if slot_indices else None,
            "target_room_id": matched_room["id"] if matched_room else None,
            "description": text,
        })
    elif matched_room and any(w in lower for w in ("unavailable", "maintenance", "blocked", "closed", "free")):
        constraints.append({
            "type": "room_unavailable",
            "severity": severity,
            "room_id": matched_room["id"],
            "days": days,
            "slot_indices": slot_indices,
            "description": text,
        })
    elif matched_teacher and any(w in lower for w in ("unavailable", "leave", "absent", "busy", "cannot", "no class")):
        constraints.append({
            "type": "teacher_unavailable",
            "severity": severity,
            "teacher_id": matched_teacher["id"],
            "days": days,
            "slot_indices": slot_indices,
            "description": text,
        })
    elif is_soft or any(w in lower for w in ("no class", "avoid")):
        if slot_indices:
            constraints.append({
                "type": "avoid_slot",
                "severity": severity,
                "teacher_id": matched_teacher["id"] if matched_teacher else None,
                "section_id": matched_section["id"] if matched_section else None,
                "course_id": matched_course["id"] if matched_course else None,
                "days": days,
                "slot_indices": slot_indices,
                "description": text,
            })
        elif days:
            constraints.append({
                "type": "avoid_day",
                "severity": severity,
                "teacher_id": matched_teacher["id"] if matched_teacher else None,
                "section_id": matched_section["id"] if matched_section else None,
                "course_id": matched_course["id"] if matched_course else None,
                "days": days,
                "description": text,
            })

    return {
        "summary": "Parsed with local rule-based fallback (set GEMINI_API_KEY in backend/.env for full Gemini NLP).",
        "constraints": constraints,
        "unresolvable_notes": [] if constraints else [
            "GEMINI_API_KEY is not configured and the local fallback could not match a known teacher, room, course, or section in your instruction."
        ],
    }


def parse_natural_language_constraints(
    db: Session,
    instruction: str,
    mode: ConstraintMode = "reschedule",
    semester: Optional[int] = None,
    *,
    semesters=None,
    course_ids=None,
) -> NLPParseResponse:
    """Parse a natural language instruction via Gemini API and validate against DB."""
    context = load_db_context(db, semester, semesters, course_ids)
    prompt = _build_gemini_prompt(instruction, mode, context)
    parser_source = "gemini"
    extra_warnings: List[str] = []

    try:
        gemini_result = _call_gemini_api(prompt)
    except ValueError:
        # GEMINI_API_KEY not configured -> use local fallback so UI/testing still works,
        # while warning the user to configure GEMINI_API_KEY for full Gemini AI parsing.
        parser_source = "local_fallback"
        extra_warnings.append(
            "GEMINI_API_KEY is not set in backend/.env — used local rule-based fallback parser. Add GEMINI_API_KEY in backend/.env for full Gemini AI parsing."
        )
        gemini_result = _local_rule_fallback(instruction, mode, context)
    except RuntimeError as exc:
        err_msg = str(exc)
        is_transient = any(
            marker in err_msg
            for marker in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "network error")
        )
        if is_transient:
            fallback_result = _local_rule_fallback(instruction, mode, context)
            if fallback_result.get("constraints"):
                parser_source = "local_fallback"
                extra_warnings.append(
                    f"Gemini API temporarily unavailable ({err_msg}) — used local rule-based fallback parser."
                )
                gemini_result = fallback_result
            else:
                return NLPParseResponse(
                    valid=False,
                    mode=mode,
                    constraints=[],
                    validation_errors=[err_msg],
                    warnings=[],
                    summary="",
                    raw_instruction=instruction,
                    parser_source="gemini",
                )
        else:
            return NLPParseResponse(
                valid=False,
                mode=mode,
                constraints=[],
                validation_errors=[err_msg],
                warnings=[],
                summary="",
                raw_instruction=instruction,
                parser_source="gemini",
            )

    raw_constraints = gemini_result.get("constraints") or []
    unresolvable_notes = [str(n) for n in (gemini_result.get("unresolvable_notes") or []) if str(n).strip()]

    if not raw_constraints:
        errors = unresolvable_notes or [
            "Could not extract any actionable timetable constraints from the instruction."
        ]
        return NLPParseResponse(
            valid=False,
            mode=mode,
            constraints=[],
            validation_errors=errors,
            warnings=extra_warnings,
            summary=str(gemini_result.get("summary") or ""),
            raw_instruction=instruction,
            parser_source=parser_source,
        )

    validated, errors, warnings = resolve_and_validate_constraints(raw_constraints, context)
    warnings = [*extra_warnings, *warnings]
    if unresolvable_notes:
        warnings.extend(unresolvable_notes)

    is_valid = len(errors) == 0 and len(validated) > 0
    return NLPParseResponse(
        valid=is_valid,
        mode=mode,
        constraints=validated,
        validation_errors=errors,
        warnings=warnings,
        summary=str(gemini_result.get("summary") or ""),
        raw_instruction=instruction,
        parser_source=parser_source,
    )
