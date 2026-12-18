"""监控后端和 Agent worker 共享的 SQLite 事件库。"""

import json
import base64
import math
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
try:
    from .evidence import DEFAULT_EVIDENCE_DIR, media_presence
except ImportError:  # backend/app.py is also started as a script.
    from evidence import DEFAULT_EVIDENCE_DIR, media_presence

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "monitor-events.sqlite3"


def event_db_path() -> Path:
    return Path(os.environ.get("MONITOR_EVENT_DB", DEFAULT_DB)).expanduser().resolve()


class EventStore:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Both services may open a new database at the same time. SQLite can
        # reject the initial journal mode change before its busy timeout runs.
        for attempt in range(6):
            try:
                self.create_schema()
                return
            except sqlite3.OperationalError as exc:
                if attempt == 5 or "locked" not in str(exc).lower():
                    raise
                time.sleep(0.1 * (attempt + 1))

    def create_schema(self):
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY, ts REAL NOT NULL, camera_id TEXT NOT NULL,
                    kind TEXT NOT NULL, payload TEXT NOT NULL, snapshot TEXT NOT NULL,
                    video TEXT NOT NULL, video_status TEXT NOT NULL, workflow TEXT NOT NULL,
                    analysis TEXT, review TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS events_timestamp ON events(ts DESC);
                CREATE INDEX IF NOT EXISTS events_queue ON events(workflow, retry_at, ts);
                CREATE TABLE IF NOT EXISTS agent_flow (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL,
                    ts REAL NOT NULL, camera_id TEXT NOT NULL, stage TEXT NOT NULL,
                    status TEXT NOT NULL, message TEXT NOT NULL, dedupe_key TEXT UNIQUE
                );
                CREATE TABLE IF NOT EXISTS agent_feedback (
                    event_id TEXT PRIMARY KEY, updated_at REAL NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sample_annotations (
                    request_id TEXT PRIMARY KEY, event_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, status TEXT NOT NULL, document TEXT NOT NULL,
                    updated_at REAL NOT NULL, operator TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sample_annotation_history (
                    request_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    status TEXT NOT NULL, document TEXT NOT NULL,
                    updated_at REAL NOT NULL, operator TEXT NOT NULL,
                    PRIMARY KEY(request_id, revision)
                );
                CREATE TABLE IF NOT EXISTS retraining_requests (
                    id TEXT PRIMARY KEY, event_id TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL
                );
            """)

    @staticmethod
    def decode(row):
        if row is None:
            return None
        return {
            **json.loads(row["payload"]),
            **{key: row[key] for key in ("id", "ts", "camera_id", "kind", "snapshot",
                                        "video", "video_status", "workflow")},
            "analysis": json.loads(row["analysis"]) if row["analysis"] else None,
            "review": json.loads(row["review"]) if row["review"] else None,
        }

    def add(self, event):
        with self.connection() as db:
            changed = db.execute("""
                INSERT OR IGNORE INTO events
                    (id, ts, camera_id, kind, payload, snapshot, video, video_status, workflow)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued')
            """, (event["id"], event["ts"], event["camera_id"], event["kind"],
                  json.dumps(event, ensure_ascii=False), event["snapshot"], event["video"],
                  event["video_status"]))
            if changed.rowcount:
                self._append_flow(db, event["id"], "perception", "completed",
                                  f"感知接入：收到{'离岗' if event['kind'] == 'leave' else '睡岗'}候选，等待证据就绪", "ingest")

    @staticmethod
    def _append_flow(db, event_id, stage, status, message, key=None):
        db.execute("""
            INSERT OR IGNORE INTO agent_flow
                (event_id, ts, camera_id, stage, status, message, dedupe_key)
            SELECT id, ?, camera_id, ?, ?, ?, ? FROM events WHERE id=?
        """, (time.time(), stage, status, message,
              f"{event_id}:{key}" if key else None, event_id))

    def append_flow(self, event_id, stage, status, message, key=None):
        with self.connection() as db:
            self._append_flow(db, event_id, stage, status, message, key)

    def flow(self, after=None, limit=100, event_id=None):
        with self.connection() as db:
            if after is None:
                rows = db.execute("""
                    SELECT * FROM agent_flow WHERE (? IS NULL OR event_id=?)
                    ORDER BY seq DESC LIMIT ?
                """, (event_id, event_id, limit)).fetchall()[::-1]
            else:
                rows = db.execute("""
                    SELECT * FROM agent_flow WHERE seq>? AND (? IS NULL OR event_id=?)
                    ORDER BY seq LIMIT ?
                """, (after, event_id, event_id, limit)).fetchall()
            return [dict(row) for row in rows]

    def save_feedback(self, event_id):
        with self.connection() as db:
            event = self.decode(db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone())
            if not event:
                raise ValueError("告警不存在")
            payload = {key: event.get(key) for key in
                       ("id", "camera_id", "kind", "snapshot", "video", "video_status")}
            payload["review"] = ({"decision": event["review"]["decision"]} if event["review"] else None)
            payload["evidence_available"] = bool(event["snapshot"] or event["video"])
            db.execute("""
                INSERT INTO agent_feedback VALUES (?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET updated_at=excluded.updated_at, payload=excluded.payload
            """, (event_id, time.time(), json.dumps(payload, ensure_ascii=False)))
            return {"feedback_id": event_id, "stored": True, **payload}

    def create_retraining_request(self, event_id):
        with self.connection() as db:
            event = self.decode(db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone())
            if not event:
                raise ValueError("告警不存在")
            decision = (event.get("review") or {}).get("decision")
            if (event["workflow"] not in ("review_queued", "reviewed")
                    or decision not in ("confirmed", "dismissed")
                    or not (event["snapshot"] or event["video"])):
                return {"eligible": False, "reason": "需要已确认或驳回的人工复核及可用证据"}
            feedback = db.execute("SELECT payload FROM agent_feedback WHERE event_id=?", (event_id,)).fetchone()
            if not feedback or (json.loads(feedback["payload"]).get("review") or {}).get("decision") != decision:
                raise ValueError("请先回流人工复核结果")
            request_id = f"train-{event_id}"
            payload = {"camera_id": event["camera_id"], "candidate_type": event["kind"],
                       "review_decision": decision, "snapshot": event["snapshot"], "video": event["video"],
                       "needs_annotation": True}
            db.execute("INSERT OR IGNORE INTO retraining_requests VALUES (?, ?, ?, ?, ?)",
                       (request_id, event_id, time.time(), "pending_annotation", json.dumps(payload, ensure_ascii=False)))
            return {"eligible": True, "request_id": request_id, "status": "pending_annotation"}

    def list_retraining_requests(self, limit=50, evidence_dir=None):
        with self.connection() as db:
            rows = db.execute("""
                SELECT r.*, a.revision AS annotation_revision, a.status AS annotation_status,
                    e.snapshot AS event_snapshot, e.video AS event_video, e.video_status AS event_video_status
                FROM retraining_requests r LEFT JOIN sample_annotations a ON a.request_id=r.id
                LEFT JOIN events e ON e.id=r.event_id ORDER BY r.created_at DESC LIMIT ?
            """, (limit,)).fetchall()
        records = []
        for row in rows:
            record = dict(row)
            record['payload'] = json.loads(record['payload'])
            media = {'id': record['event_id'], 'snapshot': record.pop('event_snapshot'),
                     'video': record.pop('event_video'), 'video_status': record.pop('event_video_status')}
            record['media_availability'] = media_presence(media, evidence_dir or DEFAULT_EVIDENCE_DIR)
            records.append(record)
        return records

    def update_video(self, event_id, status, url=""):
        with self.connection() as db:
            db.execute("""
                UPDATE events SET video=?, video_status=?
                WHERE id=? AND video_status='pending'
            """, (url, status, event_id))

    def recover_recordings(self, directory: Path):
        # The monitor owns the recorder. Its restart ends any in-flight clip.
        with self.connection() as db:
            for row in db.execute("SELECT id FROM events WHERE video_status='pending'").fetchall():
                (directory / f"{row['id']}.h264").unlink(missing_ok=True)
                (directory / f"{row['id']}.mjpeg").unlink(missing_ok=True)
                (directory / f"{row['id']}.mp4.part").unlink(missing_ok=True)
                if (directory / f"{row['id']}.mp4").is_file():
                    db.execute("UPDATE events SET video_status='ready', video=? WHERE id=?",
                               (f"/api/alerts/{row['id']}/video", row["id"]))
                else:
                    db.execute("UPDATE events SET video_status='interrupted' WHERE id=?", (row["id"],))

    def expire_evidence(self, event_id):
        with self.connection() as db:
            db.execute("""
                UPDATE events SET snapshot='', video='', video_status='expired' WHERE id=?
            """, (event_id,))
            db.execute("""
                UPDATE agent_feedback SET payload=json_set(payload,
                    '$.snapshot', '', '$.video', '', '$.video_status', 'expired',
                    '$.evidence_available', json('false')) WHERE event_id=?
            """, (event_id,))
            db.execute("""
                UPDATE retraining_requests SET status='evidence_expired',
                    payload=json_set(payload, '$.snapshot', '', '$.video', '') WHERE event_id=?
            """, (event_id,))

    def get(self, event_id):
        with self.connection() as db:
            return self.decode(db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone())

    def patch_incident(self, event_id, incident):
        with self.connection() as db:
            db.execute("UPDATE events SET payload=json_set(payload, '$.incident', json(?)) WHERE id=?",
                       (json.dumps(incident, ensure_ascii=False), event_id))

    def recover_incidents(self):
        # No claim of continuous monitoring across a process restart.
        with self.connection() as db:
            rows = db.execute("SELECT id,payload FROM events WHERE json_extract(payload,'$.incident.state') IN ('active','recovering')").fetchall()
            for row in rows:
                payload = json.loads(row['payload'])
                incident = payload['incident']
                incident.update(state='interrupted', ended_at=incident['last_observed_at'], end_reason='monitor_restarted')
                incident.pop('recovery_since', None)
                db.execute("UPDATE events SET payload=? WHERE id=?", (json.dumps(payload, ensure_ascii=False), row['id']))

    def evaluation_events(self, since, until):
        with self.connection() as db:
            return [self.decode(row) for row in db.execute(
                'SELECT * FROM events WHERE ts>=? AND ts<? ORDER BY ts,id', (since, until))]

    def list(self, limit=50, camera_id=None, kind=None, since=None, until=None, *, media_only=False):
        with self.connection() as db:
            rows = db.execute("""
                SELECT * FROM events
                WHERE (? IS NULL OR camera_id=?) AND (? IS NULL OR kind=?)
                  AND (? IS NULL OR ts>=?) AND (? IS NULL OR ts<?)
                  AND (NOT ? OR video_status!='expired')
                ORDER BY ts DESC, id DESC LIMIT ?
            """, (camera_id, camera_id, kind, kind, since, since, until, until, media_only, limit))
            return [self.decode(row) for row in rows]

    def counts(self, since, until, camera_id):
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT camera_id, kind, workflow,
                       json_extract(review, '$.decision') AS decision, count(*) AS count
                FROM events WHERE ts>=? AND ts<? AND (? IS NULL OR camera_id=?)
                GROUP BY camera_id, kind, workflow, decision ORDER BY camera_id, kind, workflow, decision
            """, (since, until, camera_id, camera_id))]

    def review_page(self, limit=30, cursor=None, kind=None, search='', media='all', evidence_dir=None):
        clauses=["workflow='waiting_review'"];args=[]
        if kind:
            clauses.append('kind=?');args.append(kind)
        if search:
            clauses.append("(instr(lower(id),?)>0 OR instr(lower(camera_id),?)>0 OR instr(lower(coalesce(json_extract(payload,'$.camera_name'),'')),?)>0)")
            args.extend([search.lower()]*3)
        where=' AND '.join(clauses)
        after=None
        if cursor:
            try:
                if len(cursor)>256:raise ValueError()
                ts,eid=json.loads(base64.b64decode(cursor,altchars=b'-_',validate=True))
                if type(ts) not in (int,float) or not math.isfinite(ts) or ts<0 or not isinstance(eid,str) or not re.fullmatch(r'[0-9a-f]{12}',eid):raise ValueError()
            except (ValueError,TypeError):raise ValueError('无效的分页游标') from None
            after=(ts,eid)
        with self.connection() as db:
            candidates=db.execute('SELECT id,ts,snapshot,video,video_status FROM events WHERE '+where+' ORDER BY ts,id',args).fetchall()
            root=Path(evidence_dir) if evidence_dir is not None else DEFAULT_EVIDENCE_DIR
            counts={'all':len(candidates),'available':0,'missing':0,'snapshot':0,'video':0}
            availability={};matching=[]
            for row in candidates:
                present=media_presence(dict(row),root);availability[row['id']]=present
                counts['available' if present['available'] else 'missing']+=1
                counts['snapshot']+=int(present['snapshot']);counts['video']+=int(present['video'])
                if media=='all' or media=='available' and present['available'] or media=='missing' and not present['available']:
                    if after is None or (row['ts'],row['id'])>after:matching.append(row['id'])
            total=counts[media]
            page_ids=matching[:limit+1]
            rows=db.execute('SELECT * FROM events WHERE id IN ('+','.join('?' for _ in page_ids)+') ORDER BY ts,id',page_ids).fetchall() if page_ids else []
        more=len(rows)>limit;events=[self.decode(row) for row in rows[:limit]]
        for event in events:
            event['media_availability']=availability[event['id']]
            # Returned URLs describe usable files, not dangling database references.
            # Stored history remains unchanged.
            if not event['media_availability']['snapshot']:event['snapshot']=''
            if not event['media_availability']['video']:event['video']=''
        next_cursor=None
        if more and events:
            last=events[-1]
            next_cursor=base64.urlsafe_b64encode(json.dumps([last['ts'],last['id']]).encode()).decode()
        return {'alerts':events,'total':total,'media_counts':counts,'media_filter':media,
                'next_cursor':next_cursor,'has_more':more,'limit':limit,'order':'oldest_first'}

    def training_candidates(self, limit, camera_id=None):
        with self.connection() as db:
            rows = db.execute("""
                SELECT * FROM events
                WHERE workflow='reviewed' AND json_extract(review, '$.decision')
                    IN ('confirmed', 'dismissed')
                  AND (snapshot!='' OR video!='')
                  AND (? IS NULL OR camera_id=?)
                ORDER BY ts DESC, id DESC LIMIT ?
            """, (camera_id, camera_id, limit))
            records = [self.decode(row) for row in rows]
        return [
            {"event_id": ev["id"], "camera_id": ev["camera_id"], "ts": ev["ts"],
             "workstation_id": ev.get("workstation_id"), "candidate_type": ev["kind"],
             "review_decision": ev["review"]["decision"], "snapshot": ev["snapshot"],
             "video": ev["video"], "needs_annotation": True}
            for ev in records
        ]

    def operating_summary(self, now, review_sla_seconds):
        """Whole-database backlog; never inferred from the UI's last 200 rows."""
        with self.connection() as db:
            row=db.execute("""
                SELECT COUNT(*) AS total_events,
                    SUM(workflow='queued') AS analysis_queued,
                    SUM(workflow='failed') AS analysis_failed,
                    SUM(workflow='waiting_review') AS waiting_review,
                    SUM(workflow='review_queued') AS review_queued,
                    SUM(workflow='reviewed') AS reviewed,
                    SUM(workflow='waiting_review' AND ts<=?) AS review_overdue,
                    MIN(CASE WHEN workflow='waiting_review' THEN ts END) AS oldest_review_ts,
                    SUM(video_status='pending' AND ts<=?) AS recording_stale,
                    SUM(video_status IN ('failed','interrupted','storage_blocked')) AS recording_unavailable,
                    SUM(snapshot!='' OR video!='') AS evidence_references
                FROM events
            """,(now-review_sla_seconds,now-90)).fetchone()
            result={key:int(row[key] or 0) for key in row.keys() if key!='oldest_review_ts'}
            result['oldest_review_age_seconds']=max(0,now-row['oldest_review_ts']) if row['oldest_review_ts'] is not None else None
            return result

    def next_job(self, evidence_dir=None):
        now = time.time()
        with self.connection() as db:
            rows = db.execute("""
                SELECT id, workflow, snapshot, video, video_status FROM events WHERE retry_at<=? AND (
                  workflow='review_queued' OR
                  (workflow='queued' AND (video_status!='pending' OR ts<=?))
                ) ORDER BY (workflow='review_queued') DESC,
                    (snapshot!='' OR video!='') DESC, ts, id
            """, (now, now - 50))
            first = None
            root = Path(evidence_dir) if evidence_dir is not None else None
            for row in rows:
                if first is None:
                    first = row
                if row['workflow']=='review_queued' or root is None:
                    return row
                # A URL in an old record does not establish that media survived
                # retention. Keep missing-media history queued, behind real
                # evidence, without deleting records or changing review state.
                if not re.fullmatch(r'[0-9a-f]{12}',row['id']):
                    continue
                for suffix, referenced in (('.jpg',row['snapshot']),
                                           ('.mp4',row['video'] if row['video_status']=='ready' else '')):
                    path=root/f"{row['id']}{suffix}"
                    try:
                        available=referenced and path.is_file() and not path.is_symlink() and path.stat().st_size>0
                    except OSError:
                        available=False
                    if available:
                        return row
            return first

    def publish_analysis(self, event_id, analysis):
        with self.connection() as db:
            db.execute("""
                UPDATE events SET analysis=?, workflow='waiting_review', attempts=0, retry_at=0
                WHERE id=? AND workflow='queued'
            """, (json.dumps(analysis, ensure_ascii=False), event_id))

    def queue_review(self, event_id, review):
        with self.connection() as db:
            changed = db.execute("""
                UPDATE events SET review=?, workflow='review_queued', attempts=0, retry_at=0
                WHERE id=? AND workflow='waiting_review'
            """, (json.dumps(review, ensure_ascii=False), event_id))
            if changed.rowcount:
                self._append_flow(db, event_id, "analysis", "completed",
                                  "人工复核已提交，继续执行数据回流和重训筛选", "review-submitted")
            return changed.rowcount == 1

    def publish_review(self, event_id, handoffs=None):
        with self.connection() as db:
            db.execute("""
                UPDATE events SET workflow='reviewed', attempts=0, retry_at=0,
                    payload=json_set(payload, '$.handoffs', json(?))
                WHERE id=? AND workflow='review_queued'
            """, (json.dumps(handoffs or {}, ensure_ascii=False), event_id))

    def retry(self, event_id, workflow):
        with self.connection() as db:
            db.execute("""
                UPDATE events SET retry_at=? + min(300, 5 * (1 << min(attempts, 6))),
                    attempts=attempts+1,
                    workflow=CASE
                        WHEN attempts>=5 AND workflow='queued' THEN 'failed'
                        ELSE workflow
                    END
                WHERE id=? AND workflow=?
            """, (time.time(), event_id, workflow))
