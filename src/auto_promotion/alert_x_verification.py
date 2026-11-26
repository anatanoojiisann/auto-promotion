"""Read X publishing blocks and enqueue one notice per verification episode."""

from pathlib import Path

from .alert_sources import read_database
from .alert_store import AlertStore
from .alert_templates import clean, when
from .models import digest

NOTICE_KIND = "x_publish_verification"

# A block's since value survives fresh evidence and recovery fencing updates.
# A current due job or an actual attempt ties the block to automatic publishing.
PUBLISHING_BLOCKS = """
SELECT b.account_id, b.since, a.label, min(t.id) AS task_id, count(*) AS items
FROM account_blocks b
JOIN accounts a ON a.id=b.account_id
JOIN items i ON i.account_id=a.id
JOIN tasks t ON t.id=i.task_id
WHERE b.state='active' AND b.reason='x_challenge' AND b.since>=:enabled_at
  AND a.platform='x' AND a.mode='live' AND t.mode='live'
  AND coalesce(json_extract(t.policy, '$.execution_method'), '') <> 'phone'
  AND json_extract(i.payload, '$.action')='post'
  AND (
    (a.disabled=0 AND t.state='active' AND t.phase='ready'
      AND i.status IN ('not_attempted','executing') AND i.due_at<=:now
      AND EXISTS (
        SELECT 1 FROM execution_jobs j
        WHERE j.kind='send' AND j.reference_id=i.id AND j.account_id=a.id AND j.task_id=t.id
          AND j.state IN ('pending','leased') AND j.expires_at>:now
      ))
    OR
    (i.status IN ('executing','unknown','failed_known')
      AND EXISTS (
        SELECT 1 FROM attempts p WHERE p.item_id=i.id AND p.mode='live'
          AND p.started_at<=b.since AND (p.finished_at IS NULL OR p.finished_at>=b.since)
      ))
  )
GROUP BY b.account_id, b.since, a.label
ORDER BY b.since, b.account_id
"""


class XVerificationAlerts:
    def __init__(self, business_path, state_path, *, clock, simulated=False):
        self.business_path = Path(business_path).resolve()
        if self.business_path == Path(state_path).resolve():
            raise ValueError("AlertDatabaseMustBeSeparate")
        self.clock = clock
        self.simulated = simulated
        self.store = AlertStore(state_path, clock=clock)

    def collect(self):
        now = self.clock()
        with self.store.connect(write=True) as state:
            enabled_at = self.store.meta(state, "x_verification_enabled_at")
            if enabled_at is None:
                enabled_at = now
                self.store.set_meta(state, "x_verification_enabled_at", enabled_at)
            with read_database(self.business_path) as business:
                blocks = business.execute(
                    PUBLISHING_BLOCKS, {"enabled_at": enabled_at, "now": now}
                ).fetchall()
            for block in blocks:
                key = digest([block["account_id"], block["since"]])
                self.store.enqueue(
                    state,
                    f"{NOTICE_KIND}:{key}",
                    NOTICE_KIND,
                    self.message(block),
                    ttl=3600,
                )
            self.store.set_meta(state, "last_observed_at", now)
            self.store.set_meta(state, "last_collection_error", None)

    def message(self, block):
        prefix = "【测试 · 模拟事件】" if self.simulated else ""
        action = (
            "这是一条去重测试消息，无需处理账号。"
            if self.simulated
            else "请在原浏览器完成人机验证，再回工作台复检账号。"
        )
        label = clean(block["label"]) or "X 账号"
        task = clean(block["task_id"])
        return (
            f"{prefix}【Auto Promotion】X 自动发布需要人机验证\n"
            f"账号 {label}｜任务 {task}｜受影响条目 {block['items']}\n"
            f"发现时间 {when(block['since'])}\n"
            f"{action}"
        )
