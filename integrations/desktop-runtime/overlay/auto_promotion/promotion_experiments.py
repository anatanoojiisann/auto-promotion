"""Versioned demand evidence and local experiment feedback."""

import json
import uuid
from collections import Counter
from typing import Literal

from pydantic import Field

from .core import Conflict, NotFound
from .models import Model, canonical
from .store import Store


class ExperimentInput(Model):
    name: str = Field(min_length=1, max_length=160)
    project_id: str = Field(pattern=r"^[\w-]{1,80}$")
    campaign_id: str = ""
    growth_goal_id: str = ""
    product_kind: Literal["app", "website"] = "app"


class DemandEvidence(Model):
    item_id: str
    experiment_id: str
    variant: str = Field(min_length=1, max_length=80)
    source_quote: str = Field(min_length=1, max_length=4000)
    need: str = Field(min_length=1, max_length=2000)
    product_value: str = Field(min_length=1, max_length=2000)
    language: str = Field(min_length=1, max_length=40)
    source_url: str = Field(min_length=1, max_length=1000)
    expected_revision: int = Field(default=0, ge=0)


class ReplyReview(Model):
    item_id: str
    event_id: str
    useful_question: bool
    evidence: str = Field(min_length=1, max_length=2000)


class Experiments:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store

    def create(self, value):
        if value.campaign_id:
            row = self.store.one("SELECT id FROM campaigns WHERE id=?", (value.campaign_id,))
            if not row:
                raise NotFound("CampaignNotFound")
        if value.growth_goal_id:
            from .growth import Growth

            goal = Growth(self.engine).goal(value.growth_goal_id)["payload"]
            if goal.get("product_kind", "app") != value.product_kind:
                raise Conflict("ExperimentGoalProductMismatch")
        identifier = "EX-" + uuid.uuid4().hex[:16]
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO promotion_experiments VALUES(?,?,?,?,?,?)",
                (
                    identifier,
                    value.name,
                    value.project_id,
                    value.campaign_id or None,
                    value.product_kind,
                    self.engine.clock(),
                ),
            )
            if value.growth_goal_id:
                db.execute(
                    "INSERT INTO promotion_experiment_goals VALUES(?,?)",
                    (identifier, value.growth_goal_id),
                )
        return self.get(identifier)

    def get(self, identifier):
        row = self.store.one("SELECT * FROM promotion_experiments WHERE id=?", (identifier,))
        if not row:
            raise NotFound("ExperimentNotFound")
        return row

    def evidence(self, value):
        experiment = self.get(value.experiment_id)
        with self.store.connect(write=True) as db:
            row = db.execute(
                "SELECT i.*,t.policy,t.campaign_id FROM items i JOIN tasks t ON t.id=i.task_id WHERE i.id=?",
                (value.item_id,),
            ).fetchone()
            if not row:
                raise NotFound("ItemNotFound")
            policy = json.loads(row["policy"])
            if policy.get("project_id", "default") not in {"default", experiment["project_id"]}:
                raise Conflict("ExperimentProductMismatch")
            if row["campaign_id"] and row["campaign_id"] != experiment["campaign_id"]:
                raise Conflict("ExperimentCampaignMismatch")
            from .promotion_links import link_items

            link_items(db, row["task_id"], self.engine.clock())
            event = db.execute(
                "SELECT platform,event_id FROM promotion_item_links WHERE item_id=?",
                (value.item_id,),
            ).fetchone()
            if (
                event
                and db.execute(
                    "SELECT 1 FROM promotion_evidence e JOIN promotion_item_links l ON l.item_id=e.item_id "
                    "WHERE e.experiment_id=? AND l.platform=? AND l.event_id=? AND e.variant<>? LIMIT 1",
                    (value.experiment_id, event["platform"], event["event_id"], value.variant),
                ).fetchone()
            ):
                raise Conflict("SameTargetVariantMismatch")
            payload = json.loads(row["payload"])
            from .promotion_links import x_post_id

            target_id = x_post_id(payload["target"])
            if target_id:
                if target_id != x_post_id(value.source_url):
                    raise Conflict("EvidenceTargetMismatch")
            elif value.source_url != payload["target"]:
                raise Conflict("EvidenceTargetMismatch")
            previous = db.execute(
                "SELECT * FROM promotion_evidence WHERE item_id=?", (value.item_id,)
            ).fetchone()
            if previous and previous["experiment_id"] != value.experiment_id:
                raise Conflict("ItemAlreadyAssignedToExperiment")
            revision = previous["revision"] if previous else 0
            if revision != value.expected_revision:
                raise Conflict("EvidenceRevisionChanged")
            revision += 1
            now = self.engine.clock()
            data = value.model_dump(exclude={"expected_revision"})
            data["payload_hash"] = row["payload_hash"]
            db.execute(
                "INSERT INTO promotion_evidence VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(item_id) DO UPDATE SET variant=excluded.variant,source_quote=excluded.source_quote,"
                "need=excluded.need,product_value=excluded.product_value,language=excluded.language,"
                "source_url=excluded.source_url,revision=excluded.revision,updated_at=excluded.updated_at",
                (
                    value.item_id,
                    value.experiment_id,
                    value.variant,
                    value.source_quote,
                    value.need,
                    value.product_value,
                    value.language,
                    value.source_url,
                    revision,
                    now,
                ),
            )
            db.execute(
                "INSERT INTO promotion_evidence_versions VALUES(?,?,?,?)",
                (value.item_id, revision, canonical(data), now),
            )
            Store.audit(
                db,
                "promotion.evidence_saved",
                {
                    "item_id": value.item_id,
                    "revision": revision,
                    "experiment_id": value.experiment_id,
                },
                row["task_id"],
                now,
            )
        return {"item_id": value.item_id, "revision": revision}

    def review_reply(self, value):
        with self.store.connect(write=True) as db:
            if not db.execute(
                "SELECT 1 FROM feedback_events WHERE item_id=? AND event_id=?",
                (value.item_id, value.event_id),
            ).fetchone():
                raise Conflict("ObservedReplyRequired")
            db.execute(
                "INSERT INTO promotion_reply_reviews VALUES(?,?,?,?,?) "
                "ON CONFLICT(item_id,event_id) DO UPDATE SET useful_question=excluded.useful_question,"
                "evidence=excluded.evidence,updated_at=excluded.updated_at",
                (
                    value.item_id,
                    value.event_id,
                    int(value.useful_question),
                    value.evidence,
                    self.engine.clock(),
                ),
            )
        return {"recorded": True}

    def report(self, identifier):
        experiment = self.get(identifier)
        rows = self.store.rows(
            "SELECT e.*,i.status,i.payload,i.payload_hash,i.claimed_at,a.platform,t.policy,p.event_id "
            "FROM promotion_evidence e JOIN items i ON i.id=e.item_id JOIN tasks t ON t.id=i.task_id "
            "JOIN accounts a ON a.id=i.account_id LEFT JOIN promotion_item_links p ON p.item_id=i.id "
            "WHERE e.experiment_id=?",
            (identifier,),
        )
        variants = {}
        for variant in sorted({r["variant"] for r in rows}):
            cohort = [r for r in rows if r["variant"] == variant]
            confirmed = [r for r in cohort if r["status"] == "confirmed"]
            checks = [
                self.store.one("SELECT * FROM feedback_checks WHERE item_id=?", (r["item_id"],))
                for r in confirmed
            ]
            complete = sum(
                bool(
                    c
                    and c["status"] == "complete"
                    and c["checked_through"]
                    >= min(self.engine.clock(), (item["claimed_at"] or self.engine.clock()) + 86400)
                )
                for c, item in zip(checks, confirmed)
            )
            replies = useful = responded = 0
            for item in confirmed:
                observed = self.store.one(
                    "SELECT count(*) n FROM feedback_events WHERE item_id=?", (item["item_id"],)
                )["n"]
                replies += observed
                responded += int(observed > 0)
                useful += self.store.one(
                    "SELECT count(*) n FROM promotion_reply_reviews WHERE item_id=? AND useful_question=1",
                    (item["item_id"],),
                )["n"]
            variants[variant] = {
                "items": len(cohort),
                "unique_targets": len(
                    {r["event_id"] or json.loads(r["payload"])["target"] for r in cohort}
                ),
                "statuses": dict(Counter(r["status"] for r in cohort)),
                "confirmed": len(confirmed),
                "feedback_complete": complete,
                "feedback_coverage": complete / len(confirmed) if confirmed else None,
                "observed_replies": replies,
                "responded_interactions": responded,
                "useful_questions": useful,
                "reply_rate": responded / len(confirmed)
                if complete == len(confirmed) and confirmed
                else None,
                "data_status": "complete"
                if complete == len(confirmed) and confirmed
                else "partial",
            }
        association = self.store.one(
            "SELECT goal_id FROM promotion_experiment_goals WHERE experiment_id=?", (identifier,)
        )
        from .growth import Growth

        return {
            "experiment": experiment,
            "variants": variants,
            "observed_at": self.engine.clock(),
            "growth": Growth(self.engine).report(association["goal_id"]) if association else None,
        }

    def list(self):
        return self.store.rows("SELECT * FROM promotion_experiments ORDER BY created_at DESC")
