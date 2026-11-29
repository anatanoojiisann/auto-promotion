"""Report stalled work assigned to this machine's Instagram resident executor."""

import json
import re
from pathlib import Path

from .alert_sources import read_database
from .alert_store import AlertStore
from .alert_templates import clean, when
from .models import digest

NOTICE_KIND = "instagram_executor_stalled"
HEARTBEAT_GRACE = 300
TERMINAL = {
    "error": "执行进程报错退出",
    "preflight_failed": "浏览器预检未通过，执行端已停止",
    "blocked": "执行端遇到阻塞并停止",
    "not_submitted": "提交前检查失败，执行端已停止",
    "unknown": "提交结果待核验，执行端已停止",
    "settlement_required": "尝试或回执待核验，执行端已停止",
}
HEALTHY = {"starting", "checking", "waiting", "confirmed"}

ACTIVE_QUEUE = """
SELECT t.id AS task_id, a.id AS account_id, a.label, count(*) AS remaining,
       min(max(j.available_at, i.due_at, a.next_at, a.cooldown_until,
               t.next_at, coalesce(json_extract(j.result, '$.control_wait.retry_at'), 0))) AS eligible_at
FROM execution_jobs j
JOIN tasks t ON t.id=j.task_id
JOIN accounts a ON a.id=j.account_id
JOIN items i ON i.id=j.reference_id AND i.task_id=t.id AND i.account_id=a.id
WHERE j.pool='instagram.desktop' AND j.kind='send' AND j.state='pending' AND j.expires_at>:now
  AND t.mode='live' AND t.state='active' AND t.phase='ready' AND t.manifest_hash IS NOT NULL
  AND json_extract(t.policy, '$.execution_channel')='local'
  AND a.platform='instagram' AND a.mode='live' AND a.disabled=0
  AND i.status='not_attempted' AND i.attempt_id IS NULL
  AND NOT EXISTS (SELECT 1 FROM meta WHERE key='global_stop' AND value='1')
  AND NOT EXISTS (SELECT 1 FROM account_blocks b WHERE b.account_id=a.id AND b.state='active')
GROUP BY t.id, a.id, a.label
"""


class InstagramExecutorAlerts:
    def __init__(self, business_path, state_path, resident_dir, *, clock):
        self.business_path = Path(business_path).resolve()
        if self.business_path == Path(state_path).resolve():
            raise ValueError("AlertDatabaseMustBeSeparate")
        self.clock = clock
        self.resident_dir = Path(resident_dir).resolve()
        self.store = AlertStore(state_path, clock=clock)

    def read_worker(self, row, now):
        task_id, account_id = row["task_id"], row["account_id"]
        if not re.fullmatch(r"AP-[A-Z0-9-]{1,48}", task_id):
            return None
        folder = self.resident_dir / task_id
        if folder.resolve() != folder:
            return None
        path = folder / "status.json"
        if path.is_symlink():
            return None
        if (folder / "stop").exists():
            return {"state": "stopped"}
        try:
            with path.open(encoding="utf-8") as stream:
                data = json.loads(stream.read(4096))
            at = data["heartbeat_at"]
            if (data["task_id"] == task_id and data["account_id"] == account_id
                    and type(at) in (int, float) and 0 < at <= now
                    and isinstance(data["state"], str)):
                return data
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def collect(self):
        now = self.clock()
        with self.store.connect(write=True) as state:
            with read_database(self.business_path) as business:
                rows = business.execute(ACTIVE_QUEUE, {"now": now}).fetchall()
            observed = set()
            for row in rows:
                key = row["task_id"] + ":" + row["account_id"]
                worker = self.read_worker(row, now)
                if worker is None or worker["state"] != "stopped":
                    observed.add(key)
                if worker is None or worker["state"] == "stopped":
                    continue
                at = float(worker["heartbeat_at"])
                status = worker["state"]
                fresh = status in HEALTHY and 0 <= now - at < HEARTBEAT_GRACE
                if fresh:
                    self.close(state, key, recovered_at=at)
                if row["eligible_at"] > now or fresh:
                    continue
                reason = TERMINAL.get(status)
                if status == "error" and worker.get("detail") == "OperationalError":
                    reason = "执行进程遇到数据库错误后退出"
                if not reason and status in HEALTHY and now - max(at, row["eligible_at"]) >= HEARTBEAT_GRACE:
                    reason = "执行端心跳已中断，且有到期条目"
                if reason:
                    self.open(state, key, row, reason, at, now)
            for (key,) in state.execute("SELECT object_id FROM alert_incidents WHERE active=1"):
                if key not in observed:
                    self.close(state, key)
            self.store.set_meta(state, "last_observed_at", now)
            self.store.set_meta(state, "last_collection_error", None)

    def open(self, db, key, row, reason, evidence_at, now):
        previous = db.execute(
            "SELECT active,evidence_at FROM alert_incidents WHERE object_id=?", (key,)
        ).fetchone()
        if previous and (previous["active"] or previous["evidence_at"] >= evidence_at):
            return
        db.execute(
            "INSERT OR REPLACE INTO alert_incidents VALUES(?,?,?,?,?,1)",
            (key, NOTICE_KIND, now, now, evidence_at),
        )
        text = (
            "【Auto Promotion】Instagram 本机任务异常停住\n"
            f"账号 {clean(row['label'])}｜任务 {row['task_id']}｜待处理 {row['remaining']} 条\n"
            f"{reason}｜最后心跳 {when(evidence_at)}\n"
            "请检查本机执行端。若已有提交尝试，先核对原回执。"
        )
        self.store.enqueue(db, self.event_key(key, evidence_at), NOTICE_KIND, text, ttl=3600)

    def close(self, db, key, *, recovered_at=None):
        row = db.execute(
            "SELECT evidence_at FROM alert_incidents WHERE object_id=? AND active=1", (key,)
        ).fetchone()
        if not row or (recovered_at is not None and recovered_at <= row["evidence_at"]):
            return
        db.execute("UPDATE alert_incidents SET active=0 WHERE object_id=?", (key,))
        db.execute(
            "UPDATE alert_outbox SET state='expired',reason='executor_incident_closed' "
            "WHERE event_key=? AND state='pending'",
            (self.event_key(key, row["evidence_at"]),),
        )

    @staticmethod
    def event_key(key, evidence_at):
        return f"{NOTICE_KIND}:{digest([key, evidence_at])}"
