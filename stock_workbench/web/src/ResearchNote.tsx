import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError, messageOf, request } from './api';
import { dateTime } from './domain';

type Note = { text: string; updated_at: string | null; version: number };
const MAX_NOTE_LENGTH = 20_000;

function NoteText({ value }: { value: string }) {
  const parts = value.split(/(https?:\/\/[^\s<>"'“”。，；）]+[^\s<>"'“”。，；）).,!?;:])/gi);
  return <p className="research-note-text">{parts.map((part, index) => {
    if (index % 2 === 0 || !URL.canParse(part)) return part;
    return <a key={index} href={part} target="_blank" rel="noreferrer">{part}</a>;
  })}</p>;
}

export default function ResearchNote({ code, unauthorized, onDirtyChange }: {
  code: string;
  unauthorized: () => void;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const [note, setNote] = useState<Note | null>(null);
  const [draft, setDraft] = useState('');
  const [editing, setEditing] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [conflict, setConflict] = useState(false);
  const [reviewingLatest, setReviewingLatest] = useState(false);
  const [saved, setSaved] = useState(false);
  const active = useRef<AbortController | null>(null);
  const path = `/api/v1/stocks/${encodeURIComponent(code)}/research-note`;
  const dirty = editing && note !== null && draft !== note.text;
  const length = [...draft].length;

  useEffect(() => {
    onDirtyChange(dirty || saving);
    return () => onDirtyChange(false);
  }, [dirty, onDirtyChange, saving]);

  const load = useCallback(async (afterConflict = false) => {
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    setLoading(true);
    setError('');
    try {
      const result = await request<Note>(path, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setNote(result);
      setConflict(false);
      setReviewingLatest(afterConflict);
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && reason.status === 401) unauthorized();
      setError(messageOf(reason));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, [path, unauthorized]);

  useEffect(() => {
    void load();
    return () => active.current?.abort();
  }, [load]);

  function closeEditor() {
    setEditing(false);
    setConflict(false);
    setReviewingLatest(false);
    setError('');
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!note || !dirty || loading || saving || conflict || length > MAX_NOTE_LENGTH) return;
    const controller = new AbortController();
    active.current = controller;
    setSaving(true);
    setError('');
    try {
      const result = await request<Note>(path, { body: { text: draft, expected_version: note.version }, signal: controller.signal });
      if (controller.signal.aborted) return;
      setNote(result);
      closeEditor();
      setSaved(true);
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && reason.status === 401) unauthorized();
      if (reason instanceof ApiError && reason.status === 409) {
        setConflict(true);
        setError('笔记已在其他页面更新。草稿已保留，请读取最新版本后再决定如何合并。');
      } else {
        setError(messageOf(reason));
      }
    } finally {
      if (!controller.signal.aborted) setSaving(false);
    }
  }

  return <section className="panel research-note" aria-labelledby="research-note-title">
    <div className="section-title">
      <div><h2 id="research-note-title">研究笔记</h2></div>
      {note && !editing && <button className="secondary compact" onClick={() => {
        setDraft(note.text);
        setEditing(true);
        setSaved(false);
      }}>编辑笔记</button>}
    </div>
    <div className="research-note-body">
      {loading && <p className="muted" role="status">正在读取笔记…</p>}
      {saved && <p className="muted" role="status">研究笔记已保存</p>}
      {error && <div className="error-box" role="alert">
        <span>{error}</span>
        {!loading && (conflict || !note) && <button className="text-button" onClick={() => void load(conflict)}>
          {conflict ? '读取最新版本' : '重试'}
        </button>}
      </div>}
      {editing ? <form onSubmit={event => void save(event)}>
        {reviewingLatest && <details className="research-note-latest" open>
          <summary>最新已保存版本</summary>
          <NoteText value={note?.text || '此版本没有正文。'} />
        </details>}
        <label htmlFor="research-note-draft">笔记正文</label>
        <textarea id="research-note-draft" value={draft} disabled={saving} onChange={event => setDraft(event.target.value)} />
        <div className="research-note-actions">
          <span className="muted">{length.toLocaleString('zh-CN')} / 20,000 字符</span>
          <button className="secondary compact" type="button" onClick={closeEditor} disabled={saving || loading}>取消编辑</button>
          <button className="primary compact" disabled={!dirty || saving || loading || conflict || length > MAX_NOTE_LENGTH}>
            {saving ? '保存中…' : '保存笔记'}
          </button>
        </div>
      </form> : note && <>
        {note.text ? <NoteText value={note.text} /> : <p className="muted">可以在这里记录研究结论和来源。</p>}
        {note.updated_at && <p className="research-note-updated muted">更新于 {dateTime(note.updated_at)}</p>}
      </>}
    </div>
  </section>;
}
