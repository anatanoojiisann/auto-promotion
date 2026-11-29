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

SCHEMA += """
CREATE TABLE IF NOT EXISTS aurax_rounds(
 id TEXT PRIMARY KEY, day TEXT NOT NULL UNIQUE, account_ids TEXT NOT NULL,
 initialized_at REAL, closed_at REAL
);
CREATE TABLE IF NOT EXISTS aurax_round_events(
 round_id TEXT NOT NULL REFERENCES aurax_rounds(id), kind TEXT NOT NULL,
 at REAL NOT NULL, details TEXT NOT NULL, notice_id TEXT,
 PRIMARY KEY(round_id,kind)
);
CREATE TABLE IF NOT EXISTS aurax_round_candidates(
 round_id TEXT NOT NULL REFERENCES aurax_rounds(id),
 platform TEXT NOT NULL, discussion_id TEXT NOT NULL, account_id TEXT NOT NULL REFERENCES accounts(id),
 target TEXT NOT NULL, reply TEXT NOT NULL, priority TEXT NOT NULL,
 region TEXT NOT NULL, region_evidence TEXT NOT NULL, available_at REAL NOT NULL,
 readable_at REAL NOT NULL, expires_at REAL NOT NULL, resolved_at REAL,
 state TEXT NOT NULL DEFAULT 'waiting', scheduled_at REAL, task_id TEXT REFERENCES tasks(id),
 PRIMARY KEY(round_id,platform,discussion_id), UNIQUE(round_id,platform,target)
);
CREATE INDEX IF NOT EXISTS aurax_round_candidates_account
 ON aurax_round_candidates(round_id,account_id,available_at);
"""
