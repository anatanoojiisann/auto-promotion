"""Additive metadata for local execution, discovery and experiment measurement."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS local_notices(
 object_id TEXT NOT NULL,reason TEXT NOT NULL,details TEXT NOT NULL,
 first_seen REAL NOT NULL,last_seen REAL NOT NULL,resolved_at REAL,
 PRIMARY KEY(object_id,reason)
);
CREATE TABLE IF NOT EXISTS discovery_settings(
 batch_id TEXT PRIMARY KEY,target_count INTEGER NOT NULL,enabled INTEGER NOT NULL DEFAULT 0,
 updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS promotion_item_links(
 item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,project_id TEXT NOT NULL,platform TEXT NOT NULL,
 event_id TEXT NOT NULL,parent_id TEXT NOT NULL DEFAULT '',evidence TEXT NOT NULL DEFAULT '{}',
 updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS promotion_links_event ON promotion_item_links(project_id,platform,event_id);
CREATE TABLE IF NOT EXISTS promotion_experiments(
 id TEXT PRIMARY KEY,name TEXT NOT NULL,project_id TEXT NOT NULL,campaign_id TEXT,
 product_kind TEXT NOT NULL,created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS promotion_evidence(
 item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,experiment_id TEXT NOT NULL REFERENCES promotion_experiments(id),
 variant TEXT NOT NULL,source_quote TEXT NOT NULL,need TEXT NOT NULL,product_value TEXT NOT NULL,
 language TEXT NOT NULL,source_url TEXT NOT NULL,revision INTEGER NOT NULL,updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS promotion_evidence_versions(
 item_id TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,created_at REAL NOT NULL,
 PRIMARY KEY(item_id,revision)
);
CREATE TABLE IF NOT EXISTS desktop_executors(
 id TEXT PRIMARY KEY,account_id TEXT NOT NULL REFERENCES accounts(id),browser TEXT NOT NULL,
 protocol INTEGER NOT NULL,heartbeat_at REAL NOT NULL,state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desktop_reservations(
 item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,executor_id TEXT NOT NULL REFERENCES desktop_executors(id),
 reserved_at REAL NOT NULL,expires_at REAL NOT NULL
);
"""

DESKTOP_DELIVERY_SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_executor_versions(
 executor_id TEXT PRIMARY KEY REFERENCES desktop_executors(id), version TEXT
);
CREATE TABLE IF NOT EXISTS desktop_executor_preflight_errors(
 item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE, executor_id TEXT NOT NULL,
 stage TEXT NOT NULL, reason TEXT NOT NULL, observed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS desktop_preflight_backoff(
 item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE, failures INTEGER NOT NULL,
 retry_at REAL NOT NULL, reservation_at REAL NOT NULL
);
"""

SCHEMA += DESKTOP_DELIVERY_SCHEMA

SCHEMA += """
CREATE TABLE IF NOT EXISTS promotion_reply_reviews(
 item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,event_id TEXT NOT NULL,
 useful_question INTEGER NOT NULL,evidence TEXT NOT NULL,updated_at REAL NOT NULL,
 PRIMARY KEY(item_id,event_id)
);
"""

SCHEMA += """
CREATE TABLE IF NOT EXISTS promotion_experiment_goals(
 experiment_id TEXT PRIMARY KEY REFERENCES promotion_experiments(id),
 goal_id TEXT NOT NULL REFERENCES growth_goals(id)
);
"""
