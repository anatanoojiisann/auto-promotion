"""Query families and reviewed shortlists for AuraX's local X reader."""

import re
import unicodedata
from collections import Counter

from .aurax_hours import RULES

VIDEO_TOPICS = [
    "image to video",
    "photo to video",
    "animate a photo",
    "photo animation",
    "animate",
    "animation",
    "AI video",
    "video model",
    "Kling",
    "Runway",
    "Seedance",
    "Higgsfield",
    "Google Flow",
    "Veo",
    "MAGI",
    "ComfyUI",
    "character",
    "lip sync",
    "lip-sync",
    "reference frame",
    "camera motion",
    "usable clip",
    "vidéo",
    "animer",
    "personnage",
    "画像から動画",
    "写真を動かす",
    "オリキャラ",
    "사진 움직이기",
    "자캐",
]
VIDEO_SIGNALS = [
    "?",
    "help",
    "need",
    "trying",
    "keeps",
    "struggling",
    "how",
    "recommend",
    "looking for",
    "worth",
    "credits",
    "cost",
    "retry",
    "retries",
    "consistency",
    "timing",
    "drift",
    "compare",
    "vs",
    "workflow",
    "iPhone",
    "for a client",
    "my character",
    "conseil",
    "失敗",
    "おすすめ",
    "動かしたい",
    "앱 추천",
    "무슨 앱",
    "실패",
]
CHAT_TOPICS = [
    "character ai",
    "character.ai",
    "character chat",
    "ai companion",
    "ai roleplay",
    "ai girlfriend",
    "ai boyfriend",
    "AIチャット",
    "キャラチャット",
    "キャラクター",
    "캐릭터 채팅",
    "AI 채팅",
    "캐릭터 AI",
]
CHAT_SIGNALS = [
    "?",
    "memory",
    "remember",
    "forget",
    "personality",
    "repetitive",
    "out of character",
    "stays in character",
    "subscription",
    "alternative",
    "using",
    "I've tried",
    "scenario",
    "help",
    "how do I",
    "記憶",
    "性格",
    "忘れ",
    "課金",
    "캐붕",
    "성격",
    "기억",
    "구독",
]

# These phrases describe an observable production problem or a concrete question.
# Generic punctuation and isolated words such as "help" only provide weak evidence.
PRODUCTION = re.compile(
    r"\b(?:ai video|(?:image|photo)[ -]to[ -]video|video model|short film|ai animation|"
    r"animate (?:a|my|this) (?:photo|picture)|make (?:a|my|this) (?:photo|picture) move|"
    r"seedance|kling|runway|veo|higgsfield|comfyui|magi-2|google flow|"
    r"lip[ -]sync|mouth movement|reference (?:frame|sheet|image)|storyboard|"
    r"camera (?:motion|move|angle)|character consistency|between shots|"
    r"rerender|re-render|vram|vidéo ia|cohérence du personnage)\b"
)
BLOCKER = re.compile(
    r"\b(?:stay on model|out of sync|drifts?|desyncs?|keeps? (?:changing|morphing|failing)|"
    r"(?:face|character|outfit|camera|voice) .{0,24}(?:changed|changes|morphs|jumps|drifts)|"
    r"(?:burned|spent|wasted) .{0,24}credits|credits .{0,16}(?:burned|wasted)|"
    r"changes? .{0,36}carried over|most usable clips|cost per usable clip|"
    r"(?:stuck|struggling) (?:with|to|on)|help (?:with|on)|(?:can't|cannot) (?:get|keep|export|match)|"
    r"décalage|désynchronis\w*|je n'arrive pas)\b"
)
REQUEST = re.compile(
    r"\b(?:how (?:can|do|did|could|would|should) (?:i|we|you) "
    r"(?:animate|make|create|produce|build|edit|(?:re-?)?render|keep|fix|stop|"
    r"match|reduce|export|avoid|sync|choose|set up|use|handle|get(?! one of those))\b|"
    r"(?:does|can|could) anyone (?:know|help|recommend)|any (?:tips|recommendations|good apps?)|"
    r"which (?:app|tool|model|workflow|settings|(?:kling|veo|seedance) model)|"
    r"what (?:app|tool|model|settings)|"
    r"where (?:can|should|do) i start|recommend a good place to start|"
    r"help me|quel (?:outil|modèle)|comment (?:faire|garder|animer)|"
    r"des (?:conseils|recommandations))\b|おすすめ|추천"
)
COMPARISON = re.compile(
    r"\b(?:side.by.side|tried both|compared|comparison|vs\.?|"
    r"better (?:at|with|than)|on the first try|retries|rendered .{0,18}times|"
    r"credits per|per usable clip|fps|reference frames)\b"
)
PROMOTION = re.compile(
    r"\b(?:apply now|details\s*&\s*apply|now hiring|hiring:|link in bio|use (?:my|our) code|"
    r"limited.time offer|biggest sale|save \d{1,2}%|all book links|"
    r"grab (?:your|a) copy|sign up (?:today|now)|download (?:today|now)|"
    r"what if ai could turn creative ideas into)\b"
)


def relevance_text(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().replace("’", "'").split())


def review_hint(text, *, topic_observed=False, thread_context=""):
    """Prioritize original-post reads. The result never qualifies a post."""
    target = relevance_text(text)
    if PROMOTION.search(target):
        return None
    production = (
        topic_observed
        or PRODUCTION.search(target)
        or PRODUCTION.search(relevance_text(thread_context))
    )
    problem = BLOCKER.search(target)
    request = REQUEST.search(target)
    if production and request:
        return "P0"
    if problem:
        return "P1" if production else "P2"
    if request or (production and COMPARISON.search(target)):
        return "P2"
    return None


def pending_hint(candidate):
    evidence = candidate.get("context_evidence") or {}
    thread_text = (
        " ".join(
            post.get("text", "")
            for post in evidence.get("posts", ())
            if post.get("id") != candidate["post_id"]
        )
        if evidence.get("target_visible")
        else ""
    )
    specific_topics = {term.casefold() for term in candidate.get("topic_hits", ())} - {
        "video",
        "animation",
        "animate",
        "character",
        "changes",
    }
    return review_hint(
        candidate["source"]["text"],
        topic_observed=bool(specific_topics),
        thread_context=thread_text,
    )


def query_plan(track, official, personal):
    """Rotate query families so a partial pass reaches both roles and several topics."""
    if track == "high_relevance":
        seeds = [
            "animate a photo",
            "photo to video on Android",
            "AI video credits per clip",
            "AI video app for iPhone",
            "same character in every shot",
            "lip sync looks off",
            "make a photo move",
            "AI video keeps changing my face",
            "photo to video for a client",
            "camera moves too much",
            "video render keeps failing",
            "comment animer une photo",
        ]
        tool_queries = [
            "any good AI video apps",
            "Kling credits worth it",
            "Runway image to video",
            "Seedance face keeps changing",
            "Veo lip sync off",
            "ComfyUI video on a laptop",
            "Google Flow retries",
            "Higgsfield camera motion",
        ]
        chat_queries = [
            "character ai alternative",
            "ai roleplay keeps forgetting",
            "character ai worth paying for",
        ]
    else:
        seeds = [
            "trying to animate a photo",
            "image to video help",
            "AI video app for Android",
            "how do I keep the same character",
            "any tips for lip sync",
            "my character keeps changing",
            "photo to video on iPhone",
            "how did you animate that",
            "video credits ran out",
            "comment animer une photo",
            "AI video feedback",
        ]
        tool_queries = [
            "any tips for Kling",
            "how did you make that move",
            "Veo lip sync help",
            "Higgsfield worth it",
            "Kling vidéo conseils",
            "Seedance reference image help",
            "Runway keeps failing",
        ]
        chat_queries = ["character chat help", "ai roleplay forgot everything"]
    jobs = []
    personal_index = 0

    def add(role, query, topics, signals):
        nonlocal personal_index
        reader = official
        if role == "personal":
            reader = personal[personal_index % len(personal)]
            personal_index += 1
        jobs.append(
            dict(
                role=role, account_id=reader, query=query, topic_terms=topics, signal_terms=signals
            )
        )

    for index, query in enumerate(seeds):
        add("official", query, VIDEO_TOPICS, VIDEO_SIGNALS)
        if index < len(tool_queries):
            add("personal", tool_queries[index], VIDEO_TOPICS, VIDEO_SIGNALS)
        if index < len(chat_queries):
            add("personal", chat_queries[index], CHAT_TOPICS, CHAT_SIGNALS)
    return jobs


def refill_query(batch, queries, candidates):
    """Try unused wording for the topics seen in actual discussions."""
    topics = [
        (
            "image to video",
            "official",
            (
                "turn a picture into a video",
                "image to video on my phone",
                "best app to make photos move",
                "photo to video app for iPhone",
            ),
        ),
        (
            "Kling",
            "personal",
            ("Kling keeps changing faces", "Kling takes too many tries", "what model in Kling"),
        ),
        (
            "Runway",
            "personal",
            ("Runway is too expensive", "Runway camera won't stay still", "better than Runway"),
        ),
        (
            "lip sync",
            "official",
            ("mouth doesn't match the audio", "lip sync feels delayed", "how to fix bad lip sync"),
        ),
        (
            "Seedance",
            "personal",
            ("Seedance ignores my reference", "Seedance motion looks weird", "Seedance vs Kling"),
        ),
        (
            "ComfyUI",
            "personal",
            (
                "ComfyUI video out of memory",
                "ComfyUI video workflow help",
                "ComfyUI render too slow",
            ),
        ),
        (
            "photo animation",
            "official",
            ("animate a picture", "photo animation for Android", "app to animate old photos"),
        ),
        (
            "Veo",
            "personal",
            ("Veo burned my credits", "Veo keeps failing", "Veo character looks different"),
        ),
        (
            "AI video",
            "official",
            (
                "AI video on my Android",
                "AI video cost per clip",
                "AI video app without a subscription",
            ),
        ),
        (
            "character chat",
            "personal",
            (
                "character chat that remembers",
                "ai roleplay keeps repeating",
                "character ai pricing",
            ),
        ),
    ]
    votes = Counter()
    for candidate in candidates:
        if candidate["review_state"] == "rejected" or any(
            h["blocks_new_interaction"] for h in candidate["history"]
        ):
            continue
        if candidate["review_state"] != "qualified" and pending_hint(candidate) not in {"P0", "P1"}:
            continue
        for term in candidate["topic_hits"]:
            votes[term.casefold()] += 1
    topics.sort(key=lambda t: -votes[t[0].casefold()])
    known = {" ".join(q["query"].casefold().split()) for q in queries}
    for index in range(max(len(phrases) for _, _, phrases in topics)):
        for topic, role, phrases in topics:
            if index >= len(phrases) or phrases[index].casefold() in known:
                continue
            readers = batch["roles"][role]
            # Keep the role and use a reader that observed a page for that role.
            reader = next(
                (
                    q["account_id"]
                    for q in queries
                    if q["role"] == role
                    and q["account_id"] in readers
                    and q["observed_count"] > 0
                    and q["state"] == "finished"
                ),
                readers[0],
            )
            chat = topic == "character chat"
            return dict(
                role=role,
                account_id=reader,
                query=phrases[index],
                topic_terms=CHAT_TOPICS if chat else VIDEO_TOPICS,
                signal_terms=CHAT_SIGNALS if chat else VIDEO_SIGNALS,
            )
    return None


def selection(
    candidates,
    queries,
    target_count,
    now,
    lookback_hours,
    *,
    discovery_lookback_hours=None,
    grok=False,
):
    """Rank only currently usable, individually reviewed posts. Never reserve a post."""
    available = []
    pending = []
    followups = []
    exclusions = Counter()
    cutoff = now - lookback_hours * 3600
    recent_cutoff = now - RULES["discovery"]["recent_high_relevance_hours"] * 3600
    discovery_cutoff = now - (discovery_lookback_hours or lookback_hours) * 3600
    reserved_discussions = set()
    priorities = dict(RULES["discovery"]["priorities"])
    if grok:
        priorities.update(RULES["discovery"]["grok"]["additional_priorities"])

    def review_priority(candidate):
        if grok:
            return candidate["source"].get("priority_hint") or pending_hint(candidate) or "P3"
        return pending_hint(candidate)

    for candidate in candidates:
        history = candidate["history"]
        when = candidate["source"].get("source_event_at")
        discussion = str(candidate["source"].get("conversation_id") or candidate["post_id"])
        if any(h["blocks_new_interaction"] for h in history):
            exclusions["prior_interaction"] += 1
            reserved_discussions.add(discussion)
        elif any(
            h["status"] == "not_attempted" and h["task_state"] not in {"completed", "cancelled"}
            for h in history
        ):
            exclusions["existing_task"] += 1
            reserved_discussions.add(discussion)
        elif not isinstance(when, (int, float)) or not discovery_cutoff <= when <= now:
            exclusions["outside_lookback_or_undated"] += 1
        elif when < cutoff:
            exclusions["high_relevance_review_window"] += 1
            if candidate["review_state"] in ("pending", "qualified", "needs_context"):
                hint = review_priority(candidate)
                if hint:
                    followups.append((hint, -when, candidate["post_id"], discussion))
        elif candidate.get("quality_status") == "account_unavailable":
            exclusions["account_unavailable"] += 1
        elif not candidate["assignment_ready"]:
            exclusions[candidate["review_state"]] += 1
            if candidate["review_state"] == "pending" and (hint := review_priority(candidate)):
                if grok or when >= recent_cutoff or hint != "P2":
                    pending.append((hint, -when, candidate["post_id"], discussion))
        else:
            available.append(candidate)

    available.sort(key=lambda c: (c["priority"], -c["source"]["source_event_at"], c["post_id"]))
    selected = []
    discussions = set(reserved_discussions)
    for candidate in available:
        source = candidate["source"]
        discussion = str(source.get("conversation_id") or candidate["post_id"])
        if discussion in discussions:
            exclusions["same_discussion"] += 1
            continue
        discussions.add(discussion)
        if len(selected) < target_count:
            selected.append(candidate)

    def review_targets(items, seen):
        result = []
        for hint, _, post_id, discussion in sorted(items):
            if discussion in seen:
                continue
            seen.add(discussion)
            result.append({"post_id": post_id, "priority_hint": hint})
            if len(result) == target_count:
                break
        return result

    review_discussions = set(discussions)
    review_next = review_targets(pending, review_discussions)
    counts = Counter(c["priority"] for c in selected)
    states = Counter(q["state"] for q in queries)
    next_retry = min((q["retry_at"] for q in queries if q["state"] == "retry"), default=None)
    high_needed = target_count - counts["P0"] - counts["P1"]
    if (grok and len(selected) == target_count) or not high_needed:
        next_step = "shortlist_ready"
    elif review_next:
        next_step = "review_candidates"
    elif states["queued"] or (next_retry is not None and next_retry <= now):
        next_step = "step_due_query"
    elif states["retry"] or states["running"]:
        next_step = "resume_due_reads"
    elif grok:
        next_step = "needs_context" if exclusions["needs_context"] else "review_complete"
    else:
        next_step = "expand_queries"
    return {
        "target_count": target_count,
        "selected": [
            {
                "post_id": c["post_id"],
                "priority": c["priority"],
                "account_id": c["assigned_account_id"],
                **({"reply_kind": c["reply_review"]["kind"]} if c.get("reply_review") else {}),
            }
            for c in selected
        ],
        "selected_by_priority": {p: counts[p] for p in priorities},
        "remaining": target_count - len(selected),
        "high_priority_shortfall": high_needed,
        "next_step": next_step,
        "review_next": review_next,
        "high_relevance_review_next": review_targets(followups, review_discussions),
        "unique_observed": len(candidates),
        "excluded": dict(exclusions),
        "queries_by_state": dict(states),
        "next_retry_at": next_retry,
    }
