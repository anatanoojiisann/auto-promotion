"""Query families and reviewed shortlists for AuraX's local X reader."""

from collections import Counter

from .aurax_hours import RULES


VIDEO_TOPICS = [
    "image to video", "image-to-video", "photo to video", "photo animation", "animate",
    "animation", "AI video", "video model", "Kling", "Runway", "Seedance", "Higgsfield",
    "Google Flow", "Veo", "MAGI", "ComfyUI", "character", "lip sync", "lip-sync",
    "reference frame", "camera motion", "usable clip", "vidéo", "animer", "personnage",
    "画像から動画", "写真を動かす", "オリキャラ", "사진 움직이기", "자캐",
]
VIDEO_SIGNALS = [
    "?", "help", "need", "trying", "keeps", "struggling", "how", "recommend",
    "looking for", "worth", "credits", "cost", "retry", "retries", "consistency",
    "timing", "drift", "compare", "vs", "workflow", "iPhone", "for a client",
    "my character", "conseil", "失敗", "おすすめ", "動かしたい", "앱 추천", "무슨 앱", "실패",
]
CHAT_TOPICS = [
    "character ai", "character.ai", "character chat", "ai companion", "ai roleplay",
    "ai girlfriend", "ai boyfriend", "AIチャット", "キャラチャット", "キャラクター",
    "캐릭터 채팅", "AI 채팅", "캐릭터 AI",
]
CHAT_SIGNALS = [
    "?", "memory", "remember", "forget", "personality", "repetitive", "out of character",
    "stays in character", "subscription", "alternative", "using", "I've tried", "scenario",
    "help", "how do I", "記憶", "性格", "忘れ", "課金", "캐붕", "성격", "기억", "구독",
]


def query_plan(track, official, personal):
    """Rotate query families so a partial pass reaches both roles and several topics."""
    if track == "high_relevance":
        tool_queries = [
            '(Kling OR Runway OR Seedance) ("which model" OR "any tips" OR "how do")',
            '("lip sync" OR "lip-sync") (drift OR timing OR audio)',
            '("Google Flow" OR Higgsfield OR Veo) (credits OR retries OR cost)',
            '("AI video" OR ComfyUI) (VRAM OR laptop OR iPhone)',
            '("image to video" OR Kling) ("reference frame" OR "camera motion")',
            '(Kling OR Runway OR Seedance) ("tried both" OR workflow OR comparison)',
        ]
        chat_queries = ['"character ai" subscription', '"character chat" alternative', '"AI roleplay" memory']
    else:
        tool_queries = [
            '(Kling OR Runway OR Seedance) ("anyone know" OR "any tips" OR stuck)',
            '("AI video" OR "photo animation") ("how did you" OR "which app") filter:replies',
            '("lip sync" OR "camera motion") (help OR struggling OR keeps)',
            '(Veo OR Higgsfield) (credits OR "worth it") filter:replies',
            '(Seedance OR Kling) (conseil OR comment) lang:fr',
            '("image to video" OR "AI video") ("feedback" OR "what would you")',
        ]
        chat_queries = ['"character chat" help', '"character ai" "how do I"']
    if track == "high_relevance":
        seeds = ['"AI video" "recommend"', '"image to video" "client"', *RULES["tracks"][track]["queries"]]
        tool_queries = ['"Kling" "how do"', '"lip sync" "drift"', *tool_queries]
    else:
        seeds = ['"AI video" "how did you" filter:replies', *RULES["tracks"][track]["queries"]]
        tool_queries = ['"Kling" "any tips"', *tool_queries]
    jobs = []
    personal_index = 0

    def add(role, query, topics, signals):
        nonlocal personal_index
        reader = official
        if role == "personal":
            reader = personal[personal_index % len(personal)]
            personal_index += 1
        jobs.append(dict(role=role, account_id=reader, query=query, topic_terms=topics, signal_terms=signals))

    for index, query in enumerate(seeds):
        add("official", query, VIDEO_TOPICS, VIDEO_SIGNALS)
        if index < len(tool_queries):
            add("personal", tool_queries[index], VIDEO_TOPICS, VIDEO_SIGNALS)
        if index < len(chat_queries):
            add("personal", chat_queries[index], CHAT_TOPICS, CHAT_SIGNALS)
    return jobs


def refill_query(batch, queries, candidates):
    """Try unused intent/topic combinations, prioritising topics seen in actual discussions."""
    topics = [
        ("Kling", "personal"), ("image to video", "official"), ("Runway", "personal"),
        ("lip sync", "official"), ("Seedance", "personal"), ("ComfyUI", "personal"),
        ("photo animation", "official"), ("Veo", "personal"), ("character chat", "personal"),
    ]
    votes = Counter()
    for candidate in candidates:
        if candidate["review_state"] == "rejected" or any(h["blocks_new_interaction"] for h in candidate["history"]):
            continue
        for term in candidate["topic_hits"]:
            votes[term.casefold()] += 1
    topics.sort(key=lambda t: -votes[t[0].casefold()])
    realtime = batch["promotion_track"] == "realtime"
    intents = ("any tips", "how did you", "anyone know") if realtime else ("help", "how can I", "worth it", "alternative")
    known = {" ".join(q["query"].casefold().split()) for q in queries}
    for intent in intents:
        for topic, role in topics:
            phrase = f'"{topic}" "{intent}"'
            if realtime and intent == "how did you":
                phrase += " filter:replies"
            if phrase.casefold() in known:
                continue
            readers = batch["roles"][role]
            # Keep the role and use a reader that observed a page for that role.
            reader = next((q["account_id"] for q in queries if q["role"] == role
                           and q["account_id"] in readers and q["observed_count"] > 0
                           and q["state"] == "finished"), readers[0])
            chat = topic == "character chat"
            return dict(role=role, account_id=reader, query=phrase, topic_terms=CHAT_TOPICS if chat else VIDEO_TOPICS,
                        signal_terms=[intent, *(s for s in (CHAT_SIGNALS if chat else VIDEO_SIGNALS) if s != intent)][:30])
    return None


def selection(candidates, queries, target_count, now, lookback_hours):
    """Rank only currently usable, individually reviewed posts. Never reserve a post."""
    available = []
    pending = []
    exclusions = Counter()
    cutoff = now - lookback_hours * 3600
    reserved_discussions = set()
    for candidate in candidates:
        history = candidate["history"]
        when = candidate["source"].get("source_event_at")
        discussion = str(candidate["source"].get("conversation_id") or candidate["post_id"])
        if any(h["blocks_new_interaction"] for h in history):
            exclusions["prior_interaction"] += 1
            reserved_discussions.add(discussion)
        elif any(h["status"] == "not_attempted" and h["task_state"] not in {"completed", "cancelled"} for h in history):
            exclusions["existing_task"] += 1
            reserved_discussions.add(discussion)
        elif not isinstance(when, (int, float)) or not cutoff <= when <= now:
            exclusions["outside_lookback_or_undated"] += 1
        elif not candidate["assignment_ready"]:
            exclusions[candidate["review_state"]] += 1
            if candidate["review_state"] == "pending" and candidate["topic_hits"]:
                text = candidate["source"]["text"].casefold()
                asks = ("?", "which app", "looking for", "any tips", "anyone know", "おすすめ", "추천")
                if candidate["matching_roles"] and any(term in text for term in asks):
                    hint = "P0"
                elif candidate["matching_roles"]:
                    hint = "P1"
                else:
                    hint = "P2"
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
    pending = [p for p in pending if p[3] not in discussions]
    counts = Counter(c["priority"] for c in selected)
    states = Counter(q["state"] for q in queries)
    next_retry = min((q["retry_at"] for q in queries if q["state"] == "retry"), default=None)
    high_needed = target_count - counts["P0"] - counts["P1"]
    if not high_needed:
        next_step = "shortlist_ready"
    elif pending:
        next_step = "review_candidates"
    elif states["queued"] or (next_retry is not None and next_retry <= now):
        next_step = "step_due_query"
    elif states["retry"] or states["running"]:
        next_step = "resume_due_reads"
    else:
        next_step = "expand_queries"
    return {
        "target_count": target_count,
        "selected": [{"post_id": c["post_id"], "priority": c["priority"], "account_id": c["assigned_account_id"]} for c in selected],
        "selected_by_priority": {p: counts[p] for p in RULES["discovery"]["priorities"]},
        "remaining": target_count - len(selected),
        "high_priority_shortfall": high_needed,
        "next_step": next_step,
        "review_next": [{"post_id": post_id, "priority_hint": hint} for hint, _, post_id, _ in sorted(pending)[:target_count]],
        "unique_observed": len(candidates),
        "excluded": dict(exclusions),
        "queries_by_state": dict(states),
        "next_retry_at": next_retry,
    }
