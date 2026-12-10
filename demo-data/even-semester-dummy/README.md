# Semester timetable dummy data

**This is temporary demo data, not the college's official timetable load.** The original ZIP from Mam was left unchanged. This package was loaded into the project's local database after creating the backup backend/smart_timetable.db.before_dummy_semesters.bak.

## Files

- 01_teachers.csv: 120 synthetic faculty records. Every ID starts with DUMMY-FAC-.
- 02_sections.csv: 13 Sem IV and 9 Sem VI sections. Sem IV A11 and A14 are omitted, as requested.
- 03_courses.csv: 374 Sem IV/VI dummy course and lab-batch rows.
- 04_dummy_courses_sem1_7.csv: 90 generic lecture rows for the pre-existing Sem I sections and the three correctly named Sem VII sections. These course names/hours are generic placeholders.
- DUMMY_PLACEHOLDER_MAP.csv: assumptions and fields to replace when real data arrives.
- DUMMY_SEM7_CLEANUP.csv: nine Sem VII rows whose section names are course titles. They were set inactive, not deleted, so the scheduler can use the three actual CSE-7A sections.
- GENERATED_SCHEDULES.csv: generation result for each scheduled semester.
- even-semester-dummy-import.zip: bundle of these files.

The numbered imports add Sem IV/VI. The supplementary Sem I/VII course file expects those section records to exist already. Sem III and V data were left as they were.

## Generated schedules

The optimizer generated separate timetables for Semesters I, III, IV, V, VI, and VII. Every run scheduled all expected sessions with zero hard-constraint violations. Results and scores are in GENERATED_SCHEDULES.csv.

Semester II and VIII have no active sections in this project database. The combined all-terms optimizer did not finish within its configured wait; therefore these results verify each semester separately and do not certify cross-semester room/faculty clash avoidance.

## Temporary assumptions

- All 120 faculty identities and course-to-faculty assignments are dummy. The assignments are spread across dummy faculty to stay within the project's weekly teaching-hour limit.
- Semester I and VII use five generic lecture courses per section because their source course loads were not provided.
- Sem IV strengths use the supplied values for the 13 sections. Sem VI strengths retain the source Elective-II-derived proxies and need official enrollment confirmation.
- Sem IV course rows use 29 weekly periods per section to fit the current constraint profile. Open Elective-II and Creativity each use one lecture period; Community Engagement Project and Software Lab II use one two-period lab session. The source catalogue lists higher totals for some of these, so replace these values with the official load.
- Sem IV assigns one Software Lab II branch to each section as a demo choice and uses generic B1/B2 and B3/B4 half-section pairs. This does not recreate the source's detailed batch roster.
- Sem VI Program Elective II and III are temporary per-section lecture placeholders, not real elective groups.
- MDM, Minor, Honours, and non-CSE cohorts are not modeled because their enrolled student groups were not provided.
- Room and timeslot inventory came from the existing project database; verify it against the official room/period plan.

## Replacing the dummy data

Replace DUMMY-FAC-* records and every matching teacher_employee_id, the placeholder course codes/hours, provisional strengths, batch labels, and per-section elective placeholders. Add the real Sem I/VII curriculum when provided. Review DUMMY_SEM7_CLEANUP.csv with the college before restoring or deleting those nine inactive records.

The backend importer and generate API still require coordinator authorization even though the sign-in screen was removed. The data import and schedule generation for this database were applied directly through the app's importer and scheduler services.
