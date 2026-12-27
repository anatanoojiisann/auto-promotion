"""Historical phone rows are readable, but phone promotion is owned by phone-agent-platform."""

import json

REASON = "PhonePromotionMigrated"


def submission_blocker(db, task_id, now):
    row = db.execute("SELECT policy FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row:
        policy = json.loads(row[0])
        if (
            policy.get("execution_method") == "phone"
            or policy.get("dispatch_policy") == "phone_queue_v1"
        ):
            return REASON
    for table in ("phone_round_members", "temporal_task_links", "phone_visual_preparations"):
        if (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            and db.execute("SELECT 1 FROM " + table + " WHERE task_id=?", (task_id,)).fetchone()
        ):
            return REASON
    return None


def reject(*args, **kwargs):
    from .backends.common import BackendError

    raise BackendError(REASON)


def validate_item(*args, **kwargs):
    return reject()


def resume(*args, **kwargs):
    return reject()


def prepare_task(*args, **kwargs):
    return reject()


def register(*args, **kwargs):
    return reject()


def authorized(*args, **kwargs):
    return False


def allowed(*args, **kwargs):
    return False


def trusted_ready(*args, **kwargs):
    return None


def auto_register_new_phone_task(*args, **kwargs):
    return None


def blocker(db, job):
    return REASON if job.get("pool", "").endswith(".phone") else None


def refresh_waits(*args, **kwargs):
    return None


def chain(*args, **kwargs):
    return {"state": "migrated", "reason": REASON, "owner": "phone-agent-platform"}


QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS phone_dynamic_bindings(
 account_id TEXT PRIMARY KEY,platform TEXT NOT NULL,device_id TEXT NOT NULL,
 async_visual_review INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS phone_visual_preparations(
 item_id TEXT PRIMARY KEY,task_id TEXT NOT NULL,manifest_hash TEXT NOT NULL,operation_id TEXT NOT NULL UNIQUE,
 phase TEXT NOT NULL,request TEXT,native_execution_id TEXT,review_id TEXT,source_snapshot TEXT,
 review_decision_sha256 TEXT,created_at REAL NOT NULL,updated_at REAL NOT NULL,prepared_at REAL,
 review_synced_at REAL,expires_at REAL,reason TEXT
);
CREATE INDEX IF NOT EXISTS phone_visual_preparation_task ON phone_visual_preparations(task_id,phase);
CREATE TABLE IF NOT EXISTS temporal_task_links(
 task_id TEXT PRIMARY KEY, manifest_hash TEXT NOT NULL, workflow_id TEXT NOT NULL UNIQUE,
 state TEXT NOT NULL, registered_at REAL NOT NULL, requested_at REAL, admitted_at REAL,
 instruction TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS temporal_task_admission ON temporal_task_links(state,requested_at);
CREATE TRIGGER IF NOT EXISTS temporal_task_claim_gate BEFORE UPDATE OF state ON execution_jobs
 WHEN NEW.state='leased' AND OLD.state<>'leased' AND NEW.kind IN ('send','join')
 AND EXISTS(SELECT 1 FROM temporal_task_links t WHERE t.task_id=NEW.task_id AND t.state<>'enabled')
 BEGIN SELECT RAISE(ABORT,'TemporalTaskAdmissionRequired'); END;
CREATE TRIGGER IF NOT EXISTS phone_dynamic_task_start AFTER UPDATE OF state,phase ON tasks
 WHEN NEW.state='active' AND NEW.phase='ready' AND NEW.manifest_hash IS NOT NULL
 AND EXISTS(SELECT 1 FROM items WHERE task_id=NEW.id)
 AND NOT EXISTS(SELECT 1 FROM attempts WHERE task_id=NEW.id)
 AND NOT EXISTS(SELECT 1 FROM items WHERE task_id=NEW.id AND
   (status<>'not_attempted' OR attempt_id IS NOT NULL OR external_reference IS NOT NULL))
 BEGIN
 INSERT OR IGNORE INTO temporal_task_links
 SELECT NEW.id,NEW.manifest_hash,
   'promotion-'||COALESCE((SELECT value FROM meta WHERE key='execution_store_id'),'local')||'-'||NEW.id||'-'||substr(NEW.manifest_hash,1,32),
   'registered',NEW.updated_at,NULL,NULL,
   'Automatic enrollment of a frozen local phone draft; execution requires its original explicit start'
 WHERE (SELECT value FROM meta WHERE key='phone_dynamic_admission_enabled')='1'
   AND NEW.created_at>=CAST((SELECT value FROM meta WHERE key='phone_dynamic_admission_cutover') AS REAL)
   AND json_extract(NEW.policy,'$.execution_method')='phone'
   AND json_extract(NEW.policy,'$.execution_channel')='local'
   AND NOT EXISTS(SELECT 1 FROM json_each(NEW.account_ids) j WHERE NOT EXISTS(
     SELECT 1 FROM phone_dynamic_bindings b JOIN accounts a ON a.id=b.account_id
     WHERE b.account_id=j.value AND a.platform=b.platform AND a.mode='live'));
 UPDATE temporal_task_links SET state='requested',requested_at=NEW.updated_at
 WHERE task_id=NEW.id AND state='registered' AND manifest_hash=NEW.manifest_hash;
 INSERT OR IGNORE INTO phone_visual_preparations(item_id,task_id,manifest_hash,operation_id,phase,created_at,updated_at)
 SELECT i.id,NEW.id,NEW.manifest_hash,'phone-visual:'||NEW.id||':'||i.id,'required',NEW.updated_at,NEW.updated_at
 FROM items i JOIN phone_dynamic_bindings b ON b.account_id=i.account_id
 JOIN temporal_task_links l ON l.task_id=NEW.id
 WHERE i.task_id=NEW.id AND b.async_visual_review=1
 AND l.instruction='Automatic enrollment of a frozen local phone draft; execution requires its original explicit start';
 END;
CREATE TRIGGER IF NOT EXISTS phone_visual_item_claim_gate BEFORE UPDATE OF state ON execution_jobs
 WHEN NEW.state='leased' AND OLD.state<>'leased' AND NEW.kind='send'
 AND EXISTS(SELECT 1 FROM phone_visual_preparations p WHERE p.item_id=NEW.reference_id AND
   (p.phase<>'ready' OR p.expires_at IS NULL OR p.expires_at<=NEW.updated_at))
 BEGIN SELECT RAISE(ABORT,'PhoneVisualPreparationRequired'); END;
"""


def request_registered(*args, **kwargs):
    return None


def allowed_unknown_ids(*args, **kwargs):
    return set()


def account_retired(account):
    from .backends.common import BackendError, read_profile

    try:
        return (
            read_profile(account["platform"], account["backend_label"]).get("connection_type")
            == "phone_fleet"
        )
    except BackendError:
        return False


def task_retired(engine, task):
    policy = task["policy"]
    if isinstance(policy, str):
        policy = json.loads(policy)
    if (
        policy.get("execution_method") == "phone"
        or policy.get("dispatch_policy") == "phone_queue_v1"
    ):
        return True
    ids = task["account_ids"]
    if isinstance(ids, str):
        ids = json.loads(ids)
    return any(
        account_retired(dict(row))
        for aid in ids
        if (row := engine.store.one("SELECT * FROM accounts WHERE id=?", (aid,)))
    )
