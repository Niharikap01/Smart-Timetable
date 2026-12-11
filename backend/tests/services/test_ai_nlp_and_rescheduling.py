"""Tests for AI NLP constraint parsing, fresh AI generation, intelligent rescheduling, preview/approve/reject, and rollback."""
from datetime import time
from io import BytesIO
from zipfile import ZipFile
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database.session import Base, get_db
from app.main import app
from app.models import (
    Course,
    CourseType,
    DayOfWeek,
    FacultyType,
    Room,
    RoomType,
    Section,
    Teacher,
    Timeslot,
)
from app.services.nlp_constraint_parser import parse_natural_language_constraints


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    # Seed minimal valid department data
    t1 = Teacher(id=1, name="Dr. Sharma", employee_id="EMP01", email="sharma@example.edu", faculty_type=FacultyType.REGULAR, active=True)
    t2 = Teacher(id=2, name="Prof. Verma", employee_id="EMP02", email="verma@example.edu", faculty_type=FacultyType.REGULAR, active=True)
    db.add_all([t1, t2])

    s1 = Section(id=1, name="CSE-5A", program="CSE", year=3, semester=5, strength=50, active=True)
    s2 = Section(id=2, name="CSE-5B", program="CSE", year=3, semester=5, strength=45, active=True)
    db.add_all([s1, s2])

    r1 = Room(id=1, room_number="DT-301", room_type=RoomType.LECTURE, capacity=60, active=True)
    r2 = Room(id=2, room_number="DT-302", room_type=RoomType.LECTURE, capacity=60, active=True)
    r3 = Room(id=3, room_number="LAB-1", room_type=RoomType.LAB, capacity=60, active=True)
    db.add_all([r1, r2, r3])

    days = [DayOfWeek.MONDAY, DayOfWeek.TUESDAY, DayOfWeek.WEDNESDAY, DayOfWeek.THURSDAY, DayOfWeek.FRIDAY]
    ts_id = 1
    for d in days:
        for slot_idx in range(6):
            db.add(Timeslot(
                id=ts_id,
                day=d,
                slot_index=slot_idx,
                start_time=time(8 + slot_idx, 0),
                end_time=time(9 + slot_idx, 0),
                is_reserved=False,
            ))
            ts_id += 1

    c1 = Course(
        id=1, course_code="CS301", course_name="Database Systems",
        course_type=CourseType.LECTURE, weekly_sessions=2, duration=1,
        section_id=1, teacher_id=1, required_room_type=RoomType.LECTURE, active=True,
    )
    c2 = Course(
        id=2, course_code="CS302", course_name="Operating Systems",
        course_type=CourseType.LECTURE, weekly_sessions=2, duration=1,
        section_id=1, teacher_id=2, required_room_type=RoomType.LECTURE, active=True,
    )
    c3 = Course(
        id=3, course_code="CS303", course_name="Computer Networks",
        course_type=CourseType.LECTURE, weekly_sessions=2, duration=1,
        section_id=2, teacher_id=1, required_room_type=RoomType.LECTURE, active=True,
    )
    db.add_all([c1, c2, c3])
    db.commit()

    def _override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    try:
        yield db
    finally:
        app.dependency_overrides.clear()
        db.close()


def test_nlp_parser_resolves_entities_and_rejects_unknown(db_session):
    mock_gemini_ok = {
        "summary": "Dr. Sharma unavailable on Monday morning; prefer avoiding Friday afternoon.",
        "constraints": [
            {
                "type": "teacher_unavailable",
                "severity": "HARD",
                "teacher_name": "Sharma",
                "days": ["Monday"],
                "slot_indices": [0, 1],
                "description": "Dr. Sharma unavailable Monday P1-P2",
            },
            {
                "type": "avoid_slot",
                "severity": "SOFT",
                "weight": 15,
                "section_name": "CSE-5A",
                "days": ["Friday"],
                "slot_indices": [5],
                "description": "Prefer no late Friday slot for CSE-5A",
            },
        ],
        "unresolvable_notes": [],
    }
    with patch("app.services.nlp_constraint_parser._call_gemini_api", return_value=mock_gemini_ok):
        res = parse_natural_language_constraints(
            db_session,
            "Dr. Sharma is unavailable on Monday morning, and prefer no Friday 13:00 class for CSE-5A.",
            mode="reschedule",
        )
    assert res.valid is True
    assert len(res.constraints) == 2
    assert res.constraints[0].teacher_id == 1
    assert res.constraints[0].severity == "HARD"
    assert res.constraints[1].section_id == 1
    assert res.constraints[1].severity == "SOFT"

    # Unknown teacher should fail validation clearly
    mock_gemini_bad = {
        "summary": "Unknown teacher",
        "constraints": [
            {
                "type": "teacher_unavailable",
                "severity": "HARD",
                "teacher_name": "Dr. NonExistent",
                "days": ["Monday"],
                "slot_indices": [],
                "description": "Dr. NonExistent unavailable",
            }
        ],
    }
    with patch("app.services.nlp_constraint_parser._call_gemini_api", return_value=mock_gemini_bad):
        bad_res = parse_natural_language_constraints(db_session, "Dr. NonExistent is on leave Monday.")
    assert bad_res.valid is False
    assert any("Unknown teacher" in e for e in bad_res.validation_errors)


def test_fresh_ai_generation_and_intelligent_rescheduling_workflow(db_session):
    client = TestClient(app)

    # 1. Fresh generation via AI preview with a hard constraint (Dr. Sharma unavailable Monday)
    fresh_req = {
        "mode": "fresh",
        "semester": 5,
        "timeout_seconds": 15,
        "enable_optimization": True,
        "constraints": [
            {
                "id": "c1",
                "type": "teacher_unavailable",
                "severity": "HARD",
                "teacher_id": 1,
                "teacher_name": "Dr. Sharma",
                "days": ["Monday"],
                "slot_indices": [0, 1, 2, 3, 4, 5],
                "description": "Dr. Sharma unavailable on Monday",
            }
        ],
    }
    fresh_preview = client.post("/api/ai/preview", json=fresh_req)
    assert fresh_preview.status_code == 200
    fp_data = fresh_preview.json()
    assert fp_data["status"] == "VALID"
    assert fp_data["sessions_scheduled"] == 6
    assert all(
        not (s["teacher_id"] == 1 and s["day"] == "Monday")
        for s in fp_data["new_sessions"]
    )

    # Approve fresh schedule -> saves v1
    approve_1 = client.post(f"/api/ai/approve/{fp_data['preview_id']}")
    assert approve_1.status_code == 200
    v1_id = approve_1.json()["schedule_id"]

    # Pick an existing session from v1 to force a targeted rescheduling (room unavailable)
    target_session = fp_data["new_sessions"][0]
    resched_req = {
        "mode": "reschedule",
        "schedule_id": v1_id,
        "timeout_seconds": 15,
        "constraints": [
            {
                "id": "c2",
                "type": "room_unavailable",
                "severity": "HARD",
                "room_id": target_session["room_id"],
                "room_number": target_session["room_number"],
                "days": [target_session["day"]],
                "slot_indices": [target_session["slot_index"]],
                "description": f"Room {target_session['room_number']} unavailable on {target_session['day']} slot {target_session['slot_index']}",
            }
        ],
    }
    resched_preview = client.post("/api/ai/preview", json=resched_req)
    assert resched_preview.status_code == 200
    rp_data = resched_preview.json()
    assert rp_data["status"] == "VALID"
    assert rp_data["unlock_stage_used"] in (
        "stage_1_strict_lock",
        "stage_2_neighborhood_unlock",
        "stage_3_full_min_perturbation",
    )
    # The blocked room+day+slot must not appear in new_sessions
    assert all(
        not (
            s["room_id"] == target_session["room_id"]
            and s["day"] == target_session["day"]
            and s["slot_index"] == target_session["slot_index"]
        )
        for s in rp_data["new_sessions"]
    )
    # Minimum perturbation: most sessions remain unchanged
    assert rp_data["unchanged_count"] >= 4

    # Approve rescheduled version -> saves v2
    approve_2 = client.post(f"/api/ai/approve/{rp_data['preview_id']}")
    assert approve_2.status_code == 200
    v2_id = approve_2.json()["schedule_id"]
    assert v2_id != v1_id

    # Verify versions list shows both v2 (active) and v1
    versions = client.get("/api/ai/versions").json()
    assert len(versions) == 2
    assert versions[0]["id"] == v2_id and versions[0]["is_current"] is True
    assert versions[1]["id"] == v1_id and versions[1]["is_current"] is False

    # Test reject preview does not create a new version
    reject_preview = client.post("/api/ai/preview", json={
        "mode": "reschedule",
        "schedule_id": v2_id,
        "timeout_seconds": 15,
        "constraints": [
            {
                "id": "c3",
                "type": "teacher_unavailable",
                "severity": "HARD",
                "teacher_id": 2,
                "days": ["Tuesday"],
                "slot_indices": [0, 1, 2, 3, 4, 5],
                "description": "Prof. Verma unavailable Tuesday",
            }
        ],
    }).json()
    assert reject_preview["status"] == "VALID"
    rej = client.post(f"/api/ai/reject/{reject_preview['preview_id']}")
    assert rej.status_code == 200
    assert len(client.get("/api/ai/versions").json()) == 2

    # Test Rollback to v1
    rb = client.post(f"/api/ai/rollback/{v1_id}")
    assert rb.status_code == 200
    rb_data = rb.json()
    assert rb_data["restored_from_schedule_id"] == v1_id
    versions_after = client.get("/api/ai/versions").json()
    assert len(versions_after) == 3
    assert versions_after[0]["id"] == rb_data["new_schedule_id"]
    assert versions_after[0]["is_current"] is True


def test_infeasible_reschedule_returns_explanation(db_session):
    client = TestClient(app)
    # Generate baseline v1
    fp = client.post("/api/ai/preview", json={"mode": "fresh", "semester": 5, "timeout_seconds": 15, "constraints": []}).json()
    assert fp["status"] == "VALID"
    v1_id = client.post(f"/api/ai/approve/{fp['preview_id']}").json()["schedule_id"]

    # Block Dr. Sharma on ALL days -> infeasible!
    infeasible = client.post("/api/ai/preview", json={
        "mode": "reschedule",
        "schedule_id": v1_id,
        "timeout_seconds": 10,
        "constraints": [
            {
                "id": "c_inf",
                "type": "teacher_unavailable",
                "severity": "HARD",
                "teacher_id": 1,
                "days": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
                "slot_indices": [0, 1, 2, 3, 4, 5],
                "description": "Dr. Sharma unavailable all week",
            }
        ],
    })
    assert infeasible.status_code == 200
    data = infeasible.json()
    assert data["status"] == "INFEASIBLE"
    assert len(data["bottlenecks"]) > 0


def test_excel_reschedule_both_semesters_and_keep_five_versions(db_session):
    from app.models import GeneratedSchedule, TimetableSession

    db_session.get(Section, 1).semester = 4
    db_session.get(Section, 2).semester = 6
    db_session.commit()
    client = TestClient(app)
    for semester in (4, 6):
        response = client.post("/api/ai/preview", json={"mode": "fresh", "semester": semester})
        preview = response.json()
        assert preview["status"] == "VALID", preview
        assert client.post(f'/api/ai/approve/{preview["preview_id"]}').status_code == 200

    command = {"type": "room_unavailable", "room_id": 1, "days": ["Monday"]}
    combined = client.post("/api/ai/preview", json={
        "semesters": [4, 6], "constraints": [command],
    }).json()
    assert combined["status"] == "VALID", combined
    assert {s["semester"] for s in combined["old_sessions"]} == {4, 6}
    assert {s["semester"] for s in combined["new_sessions"]} == {4, 6}
    assert client.post(f'/api/ai/reject/{combined["preview_id"]}').status_code == 200

    rows = [
        ("Section", "Course Code", "Day", "Slot Index", "Room Number", "Session Number"),
        ("CSE-5A", "CS301", "Monday", 0, "DT-301", 1),
        ("CSE-5A", "CS301", "Tuesday", 0, "DT-301", 2),
        ("CSE-5A", "CS302", "Monday", 1, "DT-302", 1),
        ("CSE-5A", "CS302", "Tuesday", 1, "DT-302", 2),
        ("CSE-5B", "CS303", "Monday", 1, "DT-301", 1),
        ("CSE-5B", "CS303", "Tuesday", 1, "DT-301", 2),
    ]
    workbook = BytesIO()
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    sheet_rows = []
    for row_id, row in enumerate(rows, start=1):
        cells = ''.join(
            f'<c r="{col}{row_id}" t="inlineStr"><is><t>{value}</t></is></c>'
            for col, value in zip("ABCDEF", row)
        )
        sheet_rows.append(f'<row r="{row_id}">{cells}</row>')
    with ZipFile(workbook, "w") as archive:
        archive.writestr("xl/workbook.xml",
            f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets>'
            '<sheet name="Timetable" sheetId="1" r:id="rId1"/></sheets></workbook>')
        archive.writestr("xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>')
        archive.writestr("xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{ns}"><sheetData>{"".join(sheet_rows)}</sheetData></worksheet>')

    uploaded = client.post("/api/ai/import-timetable", files={"file": ("timetable.xlsx", workbook.getvalue())})
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["semesters"] == [4, 6]
    assert db_session.query(GeneratedSchedule).count() == 2
    imported = client.post("/api/ai/preview", json={
        "import_id": uploaded.json()["import_id"], "constraints": [command],
    }).json()
    assert imported["status"] == "VALID", imported
    assert imported["old_sessions"][0]["day"] == "Monday"
    assert imported["old_sessions"][0]["room_number"] == "DT-301"
    assert all(s["day"] != "Monday" or s["room_id"] != 1 for s in imported["new_sessions"])
    approved = client.post(f'/api/ai/approve/{imported["preview_id"]}').json()
    assert approved["status"] == "APPROVED"
    for _ in range(5):
        assert client.post(f'/api/ai/rollback/{approved["schedule_id"]}').status_code == 200

    versions = client.get("/api/ai/versions").json()
    assert len(versions) == db_session.query(GeneratedSchedule).count() == 5
    assert [v["id"] for v in versions] == sorted((v["id"] for v in versions), reverse=True)
    assert db_session.query(TimetableSession).count() == 30
    assert len(client.get("/api/timetable/section/1").json()) == 4
    assert len(client.get("/api/timetable/section/2").json()) == 2
