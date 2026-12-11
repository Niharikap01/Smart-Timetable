"""Pydantic schemas for AI NLP constraint parsing, rescheduling, preview, and rollback."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


ConstraintSeverity = Literal["HARD", "SOFT"]
ConstraintMode = Literal["fresh", "reschedule"]
SemesterNumber = Annotated[int, Field(ge=1, le=12)]
ParsedConstraintType = Literal[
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
]


class ParsedConstraint(BaseModel):
    id: str = ""
    type: ParsedConstraintType
    severity: ConstraintSeverity = "HARD"
    weight: float = Field(default=10.0, ge=0.0, le=1000.0)
    teacher_id: Optional[int] = None
    teacher_name: Optional[str] = None
    course_id: Optional[int] = None
    course_code: Optional[str] = None
    course_name: Optional[str] = None
    section_id: Optional[int] = None
    section_name: Optional[str] = None
    room_id: Optional[int] = None
    room_number: Optional[str] = None
    days: List[str] = Field(default_factory=list)
    slot_indices: List[int] = Field(default_factory=list)
    target_day: Optional[str] = None
    target_slot_index: Optional[int] = None
    target_room_id: Optional[int] = None
    target_room_number: Optional[str] = None
    value: Optional[int] = None
    description: str = ""


class NLPParseRequest(BaseModel):
    instruction: str = Field(..., min_length=3, max_length=2000)
    mode: ConstraintMode = "reschedule"
    semester: Optional[int] = Field(default=None, ge=1, le=12)
    schedule_id: Optional[int] = None
    semesters: Optional[List[SemesterNumber]] = Field(default=None, min_length=1, max_length=12)
    import_id: Optional[str] = None


class NLPParseResponse(BaseModel):
    valid: bool
    mode: ConstraintMode
    constraints: List[ParsedConstraint] = Field(default_factory=list)
    validation_errors: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    summary: str = ""
    raw_instruction: str = ""
    parser_source: str = "gemini"


class PreviewGenerateOrRescheduleRequest(BaseModel):
    mode: ConstraintMode = "reschedule"
    instruction: Optional[str] = None
    constraints: List[ParsedConstraint] = Field(default_factory=list)
    schedule_id: Optional[int] = None
    semester: Optional[int] = Field(default=None, ge=1, le=12)
    semesters: Optional[List[SemesterNumber]] = Field(default=None, min_length=1, max_length=12)
    import_id: Optional[str] = None
    timeout_seconds: int = Field(default=30, gt=0, le=300)
    enable_optimization: bool = True


class SessionSnapshot(BaseModel):
    session_id: Optional[int] = None
    course_id: int
    course_code: str
    course_name: str
    section_id: int
    section_name: str
    semester: Optional[int] = None
    teacher_id: int
    teacher_name: str
    room_id: int
    room_number: str
    day: str
    slot_index: int
    start_time: str
    end_time: str
    session_number: int = 1
    duration: int = 1
    batch_label: Optional[str] = None


class SessionChange(BaseModel):
    change_type: Literal["moved", "room_changed", "added", "removed", "unchanged"]
    course_id: int
    course_code: str
    course_name: str
    section_id: int
    section_name: str
    teacher_id: int
    teacher_name: str
    session_number: int
    old_day: Optional[str] = None
    old_slot_index: Optional[int] = None
    old_time: Optional[str] = None
    old_room_id: Optional[int] = None
    old_room_number: Optional[str] = None
    new_day: Optional[str] = None
    new_slot_index: Optional[int] = None
    new_time: Optional[str] = None
    new_room_id: Optional[int] = None
    new_room_number: Optional[str] = None
    reason: Optional[str] = None


class PreviewResultResponse(BaseModel):
    status: str
    mode: ConstraintMode
    preview_id: Optional[str] = None
    base_schedule_id: Optional[int] = None
    message: Optional[str] = None
    scope_warning: Optional[str] = None
    generation_time_ms: int = 0
    hard_constraint_violations: int = 0
    soft_constraint_score: float = 0.0
    sessions_scheduled: int = 0
    sessions_expected: int = 0
    moved_count: int = 0
    room_changed_count: int = 0
    unchanged_count: int = 0
    unlock_stage_used: Optional[str] = None
    affected_reasons: List[str] = Field(default_factory=list)
    bottlenecks: List[str] = Field(default_factory=list)
    parsed_constraints: List[ParsedConstraint] = Field(default_factory=list)
    old_sessions: List[SessionSnapshot] = Field(default_factory=list)
    new_sessions: List[SessionSnapshot] = Field(default_factory=list)
    changes: List[SessionChange] = Field(default_factory=list)


class ApprovePreviewResponse(BaseModel):
    status: str
    schedule_id: int
    previous_schedule_id: Optional[int] = None
    version: Optional[str] = None
    message: str


class ScheduleVersionItem(BaseModel):
    id: int
    generated_at: datetime
    status: str
    algorithm: str
    version: Optional[str] = None
    soft_constraint_score: Optional[float] = None
    hard_constraint_violations: int = 0
    is_stale: bool = False
    session_count: int = 0
    is_current: bool = False


class RollbackResponse(BaseModel):
    status: str
    restored_from_schedule_id: int
    new_schedule_id: int
    version: str
    message: str

