import { useEffect, useMemo, useRef, useState } from 'react';
import {
  approveAiPreview,
  getScheduleVersions,
  getTimeslots,
  importAiTimetable,
  parseAiConstraints,
  previewAiSchedule,
  rejectAiPreview,
  rollbackScheduleVersion,
} from '../services/api';

const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const SEMESTERS = [1, 2, 3, 4, 5, 6, 7, 8];
const EXAMPLE_PROMPTS = [
  'Dr. Sharma is unavailable on Monday morning before 11:00.',
  'Room DT-301 is under maintenance on Friday.',
  'Shift CS301 for CSE-V-A to Wednesday at 10:00.',
  'Prefer no classes after 15:00 on Friday for Semester 5.',
];

export default function AiSchedulerPage() {
  const [mode, setMode] = useState('reschedule');
  const [semester, setSemester] = useState('4-and-6');
  const [timeoutSeconds, setTimeoutSeconds] = useState(90);
  const [instruction, setInstruction] = useState('');

  const fileInput = useRef(null);
  const [imported, setImported] = useState(null);
  const [importing, setImporting] = useState(false);

  const [parsing, setParsing] = useState(false);
  const [parsedResult, setParsedResult] = useState(null);
  const [showJson, setShowJson] = useState(false);

  const [previewing, setPreviewing] = useState(false);
  const [preview, setPreview] = useState(null);
  const [changeFilter, setChangeFilter] = useState('changed');
  const [gridSectionId, setGridSectionId] = useState('');

  const [versions, setVersions] = useState([]);
  const [timeslots, setTimeslots] = useState([]);
  const [busyAction, setBusyAction] = useState(false);
  const [banner, setBanner] = useState(null); // { type: 'success'|'error'|'info', text: string }

  const loadVersions = async () => {
    try {
      const res = await getScheduleVersions();
      setVersions(res.data || []);
    } catch {
      setVersions([]);
    }
  };

  useEffect(() => {
    getScheduleVersions().then(({ data }) => setVersions(data || [])).catch(() => setVersions([]));
    getTimeslots()
      .then((res) => setTimeslots(res.data || []))
      .catch(() => setTimeslots([]));
  }, []);

  const isWorking = importing || parsing || previewing || busyAction;
  const scope = imported
    ? { import_id: imported.import_id }
    : { semesters: semester === '4-and-6' ? [4, 6] : semester === 'all' ? null : [Number(semester)] };

  const resetResults = () => {
    setParsedResult(null);
    setPreview(null);
    setBanner(null);
  };

  const updateInstruction = (value) => {
    setInstruction(value);
    resetResults();
  };

  const handleImport = async (event) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    setImporting(true);
    resetResults();
    try {
      const { data } = await importAiTimetable(file);
      setImported({ ...data, filename: file.name });
      setMode('reschedule');
    } catch (e) {
      setBanner({ type: 'error', text: e.response?.data?.detail || 'Timetable import failed.' });
    } finally {
      setImporting(false);
    }
  };

  const handleParse = async () => {
    if (!instruction.trim()) return;
    setParsing(true);
    setBanner(null);
    setParsedResult(null);
    setPreview(null);
    try {
      const res = await parseAiConstraints({
        instruction: instruction.trim(),
        mode,
        ...scope,
      });
      setParsedResult(res.data);
      if (!res.data.valid) {
        setBanner({
          type: 'error',
          text: res.data.validation_errors?.join(' ') || 'Could not validate the instruction.',
        });
      } else {
        setParsing(false);
        await handlePreview(res.data);
      }
    } catch (e) {
      setBanner({
        type: 'error',
        text: e.response?.data?.detail || 'Failed to parse natural language instruction.',
      });
    }
    setParsing(false);
  };

  const handlePreview = async (parsed) => {
    setPreviewing(true);
    setBanner(null);
    setPreview(null);
    try {
      const payload = {
        mode,
        constraints: parsed.constraints,
        ...scope,
        timeout_seconds: timeoutSeconds,
        enable_optimization: true,
      };
      const res = await previewAiSchedule(payload);
      setPreview(res.data);
      if (res.data.status !== 'VALID') {
        setBanner({
          type: 'error',
          text: res.data.message || 'Unable to find a feasible timetable.',
        });
      } else {
        const firstSection = res.data.new_sessions?.[0]?.section_id;
        if (firstSection) setGridSectionId(String(firstSection));
      }
    } catch (e) {
      setBanner({
        type: 'error',
        text: e.response?.data?.detail || 'Preview generation failed.',
      });
    }
    setPreviewing(false);
  };

  const handleApprove = async () => {
    if (!preview?.preview_id) return;
    setBusyAction(true);
    try {
      const res = await approveAiPreview(preview.preview_id);
      setBanner({ type: 'success', text: res.data.message });
      setPreview(null);
      await loadVersions();
    } catch (e) {
      setBanner({ type: 'error', text: e.response?.data?.detail || 'Failed to save schedule.' });
    }
    setBusyAction(false);
  };

  const handleReject = async () => {
    if (!preview?.preview_id) {
      setPreview(null);
      return;
    }
    setBusyAction(true);
    try {
      await rejectAiPreview(preview.preview_id);
      setBanner({ type: 'info', text: 'Proposed changes rejected. Active timetable was not modified.' });
      setPreview(null);
    } catch {
      setPreview(null);
    }
    setBusyAction(false);
  };

  const handleRollback = async (scheduleId) => {
    setBusyAction(true);
    setBanner(null);
    try {
      const res = await rollbackScheduleVersion(scheduleId);
      setBanner({ type: 'success', text: res.data.message });
      await loadVersions();
    } catch (e) {
      setBanner({ type: 'error', text: e.response?.data?.detail || 'Rollback failed.' });
    }
    setBusyAction(false);
  };

  const filteredChanges = useMemo(() => {
    if (!preview?.changes) return [];
    if (changeFilter === 'changed') {
      return preview.changes.filter((c) => c.change_type !== 'unchanged');
    }
    return preview.changes;
  }, [preview, changeFilter]);

  const availableSections = useMemo(() => {
    if (!preview?.new_sessions) return [];
    const seen = new Map();
    for (const s of preview.new_sessions) {
      if (!seen.has(s.section_id)) seen.set(s.section_id, { name: s.section_name, semester: s.semester });
    }
    return [...seen.entries()]
      .map(([id, section]) => ({ id, ...section }))
      .sort((a, b) => a.semester - b.semester || a.name.localeCompare(b.name, undefined, { numeric: true }));
  }, [preview]);

  const changedSessionKeys = useMemo(() => {
    const keys = new Set();
    for (const c of preview?.changes || []) {
      if (c.change_type !== 'unchanged') {
        keys.add(`${c.course_id}:${c.section_id}:${c.session_number}`);
      }
    }
    return keys;
  }, [preview]);

  const slotLabelsByIndex = useMemo(() => {
    const map = new Map();
    for (const ts of timeslots) {
      if (!map.has(ts.slot_index)) {
        const st = String(ts.start_time || '').slice(0, 5);
        const et = String(ts.end_time || '').slice(0, 5);
        if (st && et) map.set(ts.slot_index, `${st}-${et}`);
      }
    }
    return map;
  }, [timeslots]);

  const renderSectionGrid = (sessionsList, title, highlightChanged) => {
    const sid = Number(gridSectionId);
    const sectionSessions = (sessionsList || []).filter((s) => s.section_id === sid);
    const maxSlot = Math.max(
      7,
      ...sectionSessions.map((s) => s.slot_index + (s.duration || 1) - 1),
      ...[...slotLabelsByIndex.keys()],
      0,
    );
    const slotIndices = Array.from({ length: maxSlot + 1 }, (_, i) => i);
    const getSlotLabel = (idx) => {
      if (slotLabelsByIndex.has(idx)) return slotLabelsByIndex.get(idx);
      const fromSnap = sectionSessions.find((s) => s.slot_index === idx);
      if (fromSnap?.start_time && fromSnap?.end_time) return `${fromSnap.start_time}-${fromSnap.end_time}`;
      const startHour = 8 + idx;
      return `${String(startHour).padStart(2, '0')}:00-${String(startHour + 1).padStart(2, '0')}:00`;
    };

    return (
      <div className="card" style={{ flex: '1 1 100%', overflowX: 'auto' }}>
        <h4 style={{ marginTop: 0, marginBottom: '0.75rem' }}>{title}</h4>
        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8rem' }}>
          <thead>
            <tr>
              <th style={{ border: '1px solid var(--border)', padding: '6px', background: 'var(--surface-subtle)', textAlign: 'left', minWidth: '90px' }}>
                Day / Time
              </th>
              {slotIndices.map((slotIdx) => (
                <th key={slotIdx} style={{ border: '1px solid var(--border)', padding: '6px', background: 'var(--surface-subtle)', whiteSpace: 'nowrap' }}>
                  {getSlotLabel(slotIdx)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {DAYS.map((day) => (
              <tr key={day}>
                <th scope="row" style={{ border: '1px solid var(--border)', padding: '6px', fontWeight: 600, background: 'var(--surface-subtle)', textAlign: 'left' }}>
                  {day}
                </th>
                {slotIndices.map((slotIdx) => {
                  const items = sectionSessions.filter(
                    (s) => s.day === day && slotIdx >= s.slot_index && slotIdx < s.slot_index + (s.duration || 1)
                  );
                  return (
                    <td
                      key={`${day}-${slotIdx}`}
                      style={{
                        border: '1px solid var(--border)',
                        padding: '4px',
                        verticalAlign: 'top',
                        minWidth: '88px',
                        background: items.some((s) =>
                          highlightChanged && changedSessionKeys.has(`${s.course_id}:${s.section_id}:${s.session_number}`)
                        )
                          ? '#fef3c7'
                          : 'transparent',
                      }}
                    >
                      {items.map((s) => (
                        <div key={`${s.course_id}-${s.session_number}`} style={{ marginBottom: '2px' }}>
                          <strong>{s.course_code}</strong>
                          <div style={{ color: 'var(--text-secondary)' }}>{s.room_number}</div>
                        </div>
                      ))}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  };

  return (
    <div>
      <div className="page-header">
        <h1>AI Scheduler &amp; Rescheduling</h1>
      </div>

      {banner && (
        <div
          className={`alert ${banner.type === 'error' ? 'alert-error' : banner.type === 'success' ? 'alert-success' : 'alert-info'}`}
          style={{ marginBottom: '1.25rem' }}
        >
          {banner.text}
        </div>
      )}

      <div className="card" style={{ marginBottom: '1.5rem' }}>
        <div style={{ display: 'flex', gap: '0.75rem', flexWrap: 'wrap', alignItems: 'center', marginBottom: '0.75rem' }}>
          <input ref={fileInput} type="file" accept=".xlsx" hidden onChange={handleImport} />
          <button type="button" className="btn" disabled={isWorking} onClick={() => fileInput.current?.click()}>
            {importing ? 'Importing…' : 'Import Excel Timetable'}
          </button>
          {imported && (
            <>
              <span>{imported.filename} · Semester {imported.semesters.join(' and ')} · {imported.session_count} sessions</span>
              <button type="button" className="btn" disabled={isWorking} onClick={() => { setImported(null); resetResults(); }}>
                Use Saved Timetable
              </button>
            </>
          )}
        </div>
        <details style={{ marginBottom: '1rem' }}>
          <summary>Excel format</summary>
          <p>Use the first worksheet of an .xlsx file with these headers: Section, Course Code, Day, Slot Index, Room Number, Session Number. Add Batch Label for batch offerings with the same course code.</p>
          <p>Use one row per weekly occurrence, including labs. Slot Index starts at 0, and Session Number starts at 1 for each course offering. Include every row you want published for the imported semesters.</p>
        </details>
        <h3 style={{ marginTop: 0, marginBottom: '1rem' }}>Natural Language Instruction</h3>

        <div className="form-grid" style={{ marginBottom: '1rem' }}>
          <div className="form-group">
            <label>Operation Mode</label>
            <select value={mode} disabled={isWorking || !!imported} onChange={(e) => { setMode(e.target.value); resetResults(); }}>
              <option value="reschedule">Reschedule Existing Timetable (Minimum Perturbation)</option>
              <option value="fresh">Generate Fresh Timetable with AI Constraints</option>
            </select>
          </div>

          <div className="form-group">
            <label>Semester Scope</label>
            <select value={imported ? 'imported' : semester} disabled={isWorking || !!imported} onChange={(e) => { setSemester(e.target.value); resetResults(); }}>
              {imported && <option value="imported">Imported semesters {imported.semesters.join(' and ')}</option>}
              <option value="4-and-6">Semesters 4 and 6</option>
              {SEMESTERS.map((s) => (
                <option key={s} value={s}>Semester {s}</option>
              ))}
              <option value="all">All Semesters</option>
            </select>
          </div>

          <div className="form-group">
            <label>Solver Timeout (seconds)</label>
            <input
              type="number"
              min={5}
              max={180}
              disabled={isWorking}
              value={timeoutSeconds}
              onChange={(e) => setTimeoutSeconds(Number(e.target.value) || 90)}
            />
          </div>
        </div>

        <div className="form-group" style={{ marginBottom: '0.75rem' }}>
          <label>Describe your constraint or rescheduling request</label>
          <textarea
            rows={3}
            value={instruction}
            disabled={isWorking}
            onChange={(e) => updateInstruction(e.target.value)}
            placeholder="e.g., Dr. Sharma is unavailable on Monday morning. Shift CS301 for CSE-V-A to Wednesday 10:00, and prefer no classes after 16:00."
            style={{ width: '100%', padding: '0.65rem', borderRadius: '6px', border: '1px solid var(--border)' }}
          />
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', marginBottom: '1rem' }}>
          {EXAMPLE_PROMPTS.map((ex) => (
            <button
              key={ex}
              type="button"
              className="btn"
              style={{ fontSize: '0.78rem', padding: '0.3rem 0.65rem' }}
              disabled={isWorking}
              onClick={() => updateInstruction(ex)}
            >
              {ex}
            </button>
          ))}
        </div>

        <div style={{ display: 'flex', gap: '0.75rem', flexWrap: 'wrap' }}>
          <button
            type="button"
            className="btn btn-primary"
            onClick={handleParse}
            disabled={isWorking || instruction.trim().length < 3}
          >
            {parsing ? 'Parsing instruction…' : previewing ? 'Generating timetable…' : 'Parse & Preview Timetable'}
          </button>
        </div>
      </div>

      {parsedResult && (
        <div className="card" style={{ marginBottom: '1.5rem' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.75rem' }}>
            <h3 style={{ margin: 0 }}>
              Parsed Constraints ({parsedResult.constraints?.length || 0})
            </h3>
            <button type="button" className="btn" onClick={() => setShowJson((v) => !v)}>
              {showJson ? 'Hide JSON' : 'View JSON'}
            </button>
          </div>
          {parsedResult.summary && <p style={{ color: 'var(--text-secondary)' }}>{parsedResult.summary}</p>}
          {parsedResult.warnings?.length > 0 && (
            <div className="alert alert-info" style={{ marginBottom: '0.75rem' }}>
              {parsedResult.warnings.map((w, i) => <div key={i}>{w}</div>)}
            </div>
          )}
          <div style={{ display: 'grid', gap: '0.5rem' }}>
            {(parsedResult.constraints || []).map((c, idx) => (
              <div
                key={c.id || idx}
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  padding: '0.6rem 0.8rem',
                  border: '1px solid var(--border)',
                  borderRadius: '6px',
                  background: 'var(--surface-subtle)',
                }}
              >
                <div>
                  <span
                    className={`badge ${c.severity === 'HARD' ? 'badge-occupied' : 'badge-free'}`}
                    style={{ marginRight: '0.5rem' }}
                  >
                    {c.severity}
                  </span>
                  <strong>{c.type}</strong> — {c.description}
                  <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)', marginTop: '2px' }}>
                    {c.teacher_name && `Teacher: ${c.teacher_name} · `}
                    {c.course_code && `Course: ${c.course_code} · `}
                    {c.section_name && `Section: ${c.section_name} · `}
                    {c.room_number && `Room: ${c.room_number} · `}
                    {c.days?.length > 0 && `Days: ${c.days.join(', ')} · `}
                    {c.slot_indices?.length > 0 && `Slots: ${c.slot_indices.map((s) => `P${s + 1}`).join(', ')}`}
                  </div>
                </div>
              </div>
            ))}
          </div>
          {showJson && (
            <pre style={{ marginTop: '0.75rem', padding: '0.75rem', background: '#0b1f33', color: '#e9f0f6', borderRadius: '6px', overflowX: 'auto', fontSize: '0.8rem' }}>
              {JSON.stringify(parsedResult.constraints, null, 2)}
            </pre>
          )}
        </div>
      )}

      {preview && (
        <div
          className="card"
          style={{
            marginBottom: '1.5rem',
            borderLeft: `4px solid ${preview.status === 'VALID' ? 'var(--success)' : 'var(--danger)'}`,
          }}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem', marginBottom: '1rem' }}>
            <h3 style={{ margin: 0 }}>
              {preview.status === 'VALID' ? 'Preview Ready — Review Changes' : `Preview ${preview.status}`}
            </h3>
            {preview.status === 'VALID' && preview.preview_id && (
              <div style={{ display: 'flex', gap: '0.75rem' }}>
                <button type="button" className="btn btn-primary" onClick={handleApprove} disabled={isWorking}>
                  Approve &amp; Save Version
                </button>
                <button type="button" className="btn" onClick={handleReject} disabled={isWorking}>
                  Reject
                </button>
              </div>
            )}
          </div>

          {preview.scope_warning && (
            <div className="alert alert-info" role="status" style={{ marginBottom: '1rem' }}>
              {preview.scope_warning}
            </div>
          )}

          <div className="stats-grid" style={{ marginBottom: '1rem' }}>
            <div className="stat-card"><div className="label">Moved Sessions</div><div className="value">{preview.moved_count}</div></div>
            <div className="stat-card"><div className="label">Room Changes</div><div className="value">{preview.room_changed_count}</div></div>
            <div className="stat-card"><div className="label">Unchanged</div><div className="value">{preview.unchanged_count}</div></div>
            <div className="stat-card"><div className="label">Soft Score</div><div className="value">{preview.soft_constraint_score?.toFixed(1) ?? '—'}</div></div>
            <div className="stat-card"><div className="label">Time</div><div className="value">{preview.generation_time_ms}ms</div></div>
          </div>

          {preview.unlock_stage_used && (
            <p style={{ fontSize: '0.85rem', color: 'var(--text-secondary)' }}>
              <strong>Optimization stage:</strong> {preview.unlock_stage_used}
            </p>
          )}

          {preview.affected_reasons?.length > 0 && (
            <div className="alert alert-info" style={{ marginBottom: '1rem' }}>
              <strong>Affected sessions detected by conflict checker:</strong>
              <ul style={{ margin: '0.35rem 0 0 1.25rem' }}>
                {preview.affected_reasons.map((r, i) => <li key={i}>{r}</li>)}
              </ul>
            </div>
          )}

          {preview.bottlenecks?.length > 0 && (
            <div className="alert alert-error" style={{ marginBottom: '1rem' }}>
              <strong>Why this could not be solved:</strong>
              <ul style={{ margin: '0.35rem 0 0 1.25rem' }}>
                {preview.bottlenecks.map((b, i) => <li key={i}>{b}</li>)}
              </ul>
            </div>
          )}

          {preview.status === 'VALID' && (
            <>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.75rem' }}>
                <h4 style={{ margin: 0 }}>Session Changes</h4>
                <select value={changeFilter} onChange={(e) => setChangeFilter(e.target.value)} style={{ width: 'auto' }}>
                  <option value="changed">Changed Only ({preview.moved_count + preview.room_changed_count})</option>
                  <option value="all">All Sessions ({preview.changes?.length || 0})</option>
                </select>
              </div>

              <div style={{ overflowX: 'auto', marginBottom: '1.25rem' }}>
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.88rem' }}>
                  <thead>
                    <tr style={{ background: 'var(--surface-subtle)' }}>
                      <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Status</th>
                      <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Course</th>
                      <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Section</th>
                      <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Old Slot &amp; Room</th>
                      <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>New Slot &amp; Room</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredChanges.length === 0 ? (
                      <tr>
                        <td colSpan={5} style={{ padding: '12px', textAlign: 'center', color: 'var(--text-secondary)' }}>
                          No sessions changed.
                        </td>
                      </tr>
                    ) : (
                      filteredChanges.map((c, idx) => (
                        <tr
                          key={idx}
                          style={{
                            background: c.change_type === 'moved' ? '#fef3c7' : c.change_type === 'room_changed' ? '#e0f2fe' : 'transparent',
                          }}
                        >
                          <td style={{ padding: '8px', border: '1px solid var(--border)' }}>
                            <span className={`badge ${c.change_type === 'unchanged' ? 'badge-free' : 'badge-occupied'}`}>
                              {c.change_type}
                            </span>
                          </td>
                          <td style={{ padding: '8px', border: '1px solid var(--border)' }}>
                            <strong>{c.course_code}</strong> ({c.teacher_name})
                          </td>
                          <td style={{ padding: '8px', border: '1px solid var(--border)' }}>{c.section_name}</td>
                          <td style={{ padding: '8px', border: '1px solid var(--border)' }}>
                            {c.old_day ? `${c.old_day} ${c.old_time} · ${c.old_room_number}` : '—'}
                          </td>
                          <td style={{ padding: '8px', border: '1px solid var(--border)' }}>
                            <strong>{c.new_day} {c.new_time} · {c.new_room_number}</strong>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>

              {availableSections.length > 0 && (
                <div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem', marginBottom: '0.75rem' }}>
                    <strong>Compare Weekly Grid for Section:</strong>
                    <select value={gridSectionId} onChange={(e) => setGridSectionId(e.target.value)} style={{ width: 'auto' }}>
                      {availableSections.map((s) => (
                        <option key={s.id} value={s.id}>{s.semester ? `Semester ${s.semester} · ` : ''}{s.name}</option>
                      ))}
                    </select>
                  </div>
                  <div style={{ display: 'flex', gap: '1rem', flexWrap: 'wrap' }}>
                    {preview.old_sessions?.length > 0 && renderSectionGrid(preview.old_sessions, 'Previous Timetable', false)}
                    {renderSectionGrid(preview.new_sessions, 'Updated Timetable (Highlighted = Changed)', true)}
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      )}

      <div className="card">
        <h3 style={{ marginTop: 0, marginBottom: '0.75rem' }}>Latest 5 Timetable Versions</h3>
        {versions.length === 0 ? (
          <p style={{ color: 'var(--text-secondary)' }}>No saved timetable versions yet.</p>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.88rem' }}>
              <thead>
                <tr style={{ background: 'var(--surface-subtle)' }}>
                  <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Version</th>
                  <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Created</th>
                  <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Algorithm</th>
                  <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Sessions</th>
                  <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Soft Score</th>
                  <th style={{ padding: '8px', border: '1px solid var(--border)', textAlign: 'left' }}>Action</th>
                </tr>
              </thead>
              <tbody>
                {versions.map((v) => (
                  <tr key={v.id}>
                    <td style={{ padding: '8px', border: '1px solid var(--border)' }}>
                      <strong>#{v.id}</strong> {v.version || 'Standard'}
                      {v.is_current && (
                        <span className="badge badge-free" style={{ marginLeft: '0.5rem' }}>ACTIVE</span>
                      )}
                    </td>
                    <td style={{ padding: '8px', border: '1px solid var(--border)' }}>
                      {new Date(v.generated_at).toLocaleString()}
                    </td>
                    <td style={{ padding: '8px', border: '1px solid var(--border)' }}>{v.algorithm}</td>
                    <td style={{ padding: '8px', border: '1px solid var(--border)' }}>{v.session_count}</td>
                    <td style={{ padding: '8px', border: '1px solid var(--border)' }}>
                      {v.soft_constraint_score != null ? v.soft_constraint_score.toFixed(1) : '—'}
                    </td>
                    <td style={{ padding: '8px', border: '1px solid var(--border)' }}>
                      {!v.is_current && (
                        <button
                          type="button"
                          className="btn"
                          onClick={() => handleRollback(v.id)}
                          disabled={isWorking}
                          style={{ fontSize: '0.8rem', padding: '0.25rem 0.65rem' }}
                        >
                          Rollback to #{v.id}
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

