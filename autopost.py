#!/usr/bin/env python3
"""Keep Buffer's queues filled from schedule.json (run daily by GitHub Actions).

For every channel it creates the next scheduled posts until the channel holds
MAX_QUEUED scheduled posts (Buffer free plan: 10). A post is never created twice:
an entry is skipped when the channel already has a post at that exact time.

TikTok and Instagram post at the fixed times in schedule.json; a failed post is
retried in the next free slot.

YouTube is different: Buffer caps posts per YouTube channel in a rolling 24 h window
(a "temporary fair use" limit on the free plan: 2, then 1 since mid-December 2026).
So YouTube takes the shorts in schedule.json order, failed ones first, and spaces them
by the limit Buffer reports. See plan_youtube().

A failed post that was rescheduled is only a warning. The run exits non-zero (GitHub
sends a notification) when something needs a person: an API error, a failed post that
matches no short, or a channel with no successful post for STALLED_AFTER.

Env: BUFFER_API_KEY (required), DRY_RUN=1 to only print what would happen.
"""
from collections import Counter
import datetime as dt
import json
import os
import sys
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://api.buffer.com"
ORG = "6b06ccf81b717aa2e40a05e9"
CHANNELS = {
    "youtube": "6b06cee58541f09ecb9c0b29",
    "tiktok": "6b06e8af8541f09ecb9d3d7a",
    "instagram": "6b06e7c78541f09ecb9d3647",
}
MEDIA_BASE = "https://memergamer.github.io/hunorco-shorts-media/"
TZ = ZoneInfo("Europe/Bucharest")
SLOTS = ("10:00", "18:00")
MAX_PER_DAY = 2
MAX_QUEUED = 10
MIN_LEAD = dt.timedelta(minutes=30)
STALLED_AFTER = dt.timedelta(days=3)
# YouTube: a post goes out up to 8 minutes after its due time, and the 24 h window counts
# from then, so the same time every day would still hit the limit. Hence 24 h 15 min.
YT_WINDOW = dt.timedelta(hours=24, minutes=15)
YT_MIN_GAP = dt.timedelta(hours=8)  # at most two a day, however high the limit is
YT_STEP = dt.timedelta(minutes=15)
YT_DAY = (dt.time(10, 0), dt.time(20, 0))  # local posting hours
# Buffer stopped publishing Shorts on the free plan (limit 0 since 2026-12-29), so Hunor schedules them
# in YouTube Studio himself. While this is True the job leaves the YouTube channel alone. Before turning it
# back on, put the shorts already scheduled in Studio into Buffer as sent, or the job posts them again.
YOUTUBE_BY_HAND = True
THUMB_MS = 1500  # a frame from the title card
DRY = os.environ.get("DRY_RUN") == "1"


def gql(query: str, variables: dict | None = None) -> dict:
    req = urllib.request.Request(
        API,
        data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['BUFFER_API_KEY']}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.load(r)
    if body.get("errors"):
        raise RuntimeError(json.dumps(body["errors"]))
    return body["data"]


def all_posts() -> list[dict]:
    q = """query($after: String, $input: PostsInput!) {
      posts(first: 100, after: $after, input: $input) {
        edges { node { id status via dueAt channelId text error { message }
                       assets { source } } }
        pageInfo { hasNextPage endCursor }
      } }"""
    out, after = [], None
    while True:
        d = gql(q, {"after": after, "input": {"organizationId": ORG,
                    "filter": {"channelIds": list(CHANNELS.values())}}})["posts"]
        out += [e["node"] for e in d["edges"]]
        if not d["pageInfo"]["hasNextPage"]:
            return out
        after = d["pageInfo"]["endCursor"]


def due(e: dict) -> dt.datetime:
    h, m = map(int, e["time"].split(":"))
    d = dt.date.fromisoformat(e["date"])
    return dt.datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def entry_text(platform: str, e: dict) -> str:
    return e["youtube"]["description"] if platform == "youtube" else e[platform]


def post_input(platform: str, e: dict, at: dt.datetime | None = None) -> dict:
    video = {"url": MEDIA_BASE + e["video"], "metadata": {"thumbnailOffset": THUMB_MS}}
    base = {
        "channelId": CHANNELS[platform],
        "schedulingType": "automatic",
        "mode": "customScheduled",
        "dueAt": iso(at or due(e)),
        "needsApproval": False,
        "source": "hunorco-shorts-media",
        "assets": [{"video": video}],
        "text": entry_text(platform, e),
    }
    if platform == "youtube":
        base["metadata"] = {"youtube": {
            "title": e["youtube"]["title"], "type": "short", "privacy": "public",
            "categoryId": "27", "madeForKids": False, "notifySubscribers": True,
            "license": "youtube", "embeddable": True, "isAiGenerated": False}}
    elif platform == "tiktok":
        base["metadata"] = {"tiktok": {"isAiGenerated": False}}
    else:
        base["metadata"] = {"instagram": {"type": "reel", "shouldShareToFeed": True,
                                          "isAiGenerated": False}}
    return base


def match_entry(platform: str, p: dict, sched: list[dict]) -> dict | None:
    text = (p.get("text") or "").strip()
    for e in sched:
        if entry_text(platform, e).strip() == text:
            return e
    due_key = (p.get("dueAt") or "")[:16]
    for e in sched:
        if iso(due(e))[:16] == due_key:
            return e
    return None


def next_free_slot(now: dt.datetime, busy: set[str], day_counts: Counter[dt.date]) -> dt.datetime:
    d = now.astimezone(TZ).date()
    while True:
        if day_counts[d] < MAX_PER_DAY:
            for hhmm in SLOTS:
                h, m = map(int, hhmm.split(":"))
                t = dt.datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)
                if t - now >= MIN_LEAD and iso(t)[:16] not in busy:
                    return t
        d += dt.timedelta(days=1)


def parse(t: str) -> dt.datetime:
    return dt.datetime.fromisoformat(t.replace("Z", "+00:00"))


def youtube_entry(p: dict, sched: list[dict]) -> dict | None:
    """The short a YouTube post belongs to. Not by due time: YouTube posts get moved."""
    text = " ".join((p.get("text") or "").split())
    sources = [a.get("source") or "" for a in p.get("assets") or []]
    for e in sched:
        if text == " ".join(e["youtube"]["description"].split()) or any(s.endswith("/" + e["video"]) for s in sources):
            return e
    return None


def youtube_limit() -> int | None:
    """Posts Buffer allows on the channel per 24 h; None means unlimited."""
    q = "query($i: DailyPostingLimitsInput!) { dailyPostingLimits(input: $i) { limit } }"
    return gql(q, {"i": {"channelIds": [CHANNELS["youtube"]]}})["dailyPostingLimits"][0]["limit"]


def youtube_times(n: int, now: dt.datetime, others: list[dt.datetime], limit: int | None) -> list[dt.datetime]:
    """The n earliest posting times that keep the rolling limit, given the other posts' due times."""
    busy, out = list(others), []
    t = (now + MIN_LEAD).astimezone(TZ)
    t = t.replace(minute=t.minute // 15 * 15, second=0, microsecond=0)
    if t < now + MIN_LEAD:
        t += YT_STEP
    while len(out) < n:
        if t.time() < YT_DAY[0]:
            t = dt.datetime.combine(t.date(), YT_DAY[0], TZ)
        elif t.time() > YT_DAY[1]:
            t = dt.datetime.combine(t.date() + dt.timedelta(days=1), YT_DAY[0], TZ)
        # Compare in UTC: local arithmetic is an hour off across a clock change.
        gaps = [abs(t.astimezone(dt.timezone.utc) - b) for b in busy]
        if (limit is None or sum(g < YT_WINDOW for g in gaps) < limit) and all(g >= YT_MIN_GAP for g in gaps):
            out.append(t)
            busy.append(t.astimezone(dt.timezone.utc))
        else:
            t += YT_STEP
    return out


def plan_youtube(sched: list[dict], posts: list[dict], now: dt.datetime, limit: int | None) -> list[tuple]:
    """What the YouTube queue should hold: [(short, its queued post or None, time)], in schedule order.

    Candidates are the queued shorts, the failed ones, and everything after the last short that was
    sent or queued. A short that is merely missing from Buffer's list is never re-posted, because
    the list may be incomplete and a duplicate upload is worse than a gap.
    """
    order = sorted(sched, key=due)
    rank = {e["slug"]: i for i, e in enumerate(order)}
    fixed, queued, failed, reached = [], {}, set(), -1
    live = 0
    for p in posts:
        e = youtube_entry(p, sched)
        if p["status"] == "error":
            if e:
                failed.add(e["slug"])
            continue
        if p.get("via") == "network" or p["status"] not in ("sent", "sending", "scheduled"):
            continue  # uploaded in YouTube Studio (not counted by Buffer), or a draft
        if e:
            reached = max(reached, rank[e["slug"]])
        live += p["status"] != "sent"
        if e and p["status"] == "scheduled" and parse(p["dueAt"]) - now >= MIN_LEAD:
            queued[e["slug"]] = p
        else:
            fixed.append((parse(p["dueAt"]), e and e["slug"]))
    if reached < 0:  # no history to continue from: start at the next planned short
        reached = sum(due(e) - now < MIN_LEAD for e in order) - 1
    placed = {slug for _, slug in fixed}
    waiting = [e for e in order if e["slug"] not in queued and e["slug"] not in placed
               and (e["slug"] in failed or rank[e["slug"]] > reached)]
    chosen = [e for e in order if e["slug"] in queued] + waiting[:max(0, MAX_QUEUED - live)]
    chosen.sort(key=due)
    times = youtube_times(len(chosen), now, [t for t, _ in fixed], limit)
    return [(e, queued.get(e["slug"]), t) for e, t in zip(chosen, times)]


def fill_youtube(sched: list[dict], posts: list[dict], now: dt.datetime) -> int:
    limit = youtube_limit()
    print(f"youtube: Buffer allows {'unlimited' if limit is None else limit} posts per 24 h")
    if limit is not None and limit < 1:
        print("ERROR youtube: Buffer allows no posts at all; queue left as it is")
        return 1
    rc = 0
    plan = plan_youtube(sched, posts, now, limit)
    moves = [(e, p, t) for e, p, t in plan if p and parse(p["dueAt"]) != t]
    # Order the moves so that two posts never share a day on the way: later ones first, from the end.
    later = sorted((m for m in moves if m[2] > parse(m[1]["dueAt"])), key=lambda m: m[2], reverse=True)
    earlier = sorted((m for m in moves if m[2] < parse(m[1]["dueAt"])), key=lambda m: m[2])
    for e, p, t in later + earlier:
        if DRY:
            print(f"[dry] youtube: move {e['slug']} from {p['dueAt']} to {iso(t)}")
            continue
        fields = {k: v for k, v in post_input("youtube", e, t).items() if k not in ("channelId", "needsApproval")}
        r = gql(EDIT, {"input": {"id": p["id"], **fields}})["editPost"]
        if "post" not in r:
            print(f"ERROR youtube move {e['slug']}: {r.get('message')}")
            rc = 1
            continue
        print(f"youtube: moved {e['slug']} from {p['dueAt']} to {r['post']['dueAt']}")
    done = {e["slug"] for p in posts if p["status"] in ("sent", "sending", "scheduled") and (e := youtube_entry(p, sched))}
    added = 0
    for e, p, t in plan:
        if p:
            continue
        if DRY:
            print(f"[dry] youtube: {e['slug']} for {iso(t)}")
        else:
            r = gql(CREATE, {"input": post_input("youtube", e, t)})["createPost"]
            if "post" not in r:
                print(f"ERROR youtube {e['slug']}: {r.get('message')}")
                rc = 1
                break
            print(f"youtube: queued {e['slug']} for {r['post']['dueAt']}")
        done.add(e["slug"])
        added += 1
    for p in posts:
        if p["status"] != "error":
            continue
        e = youtube_entry(p, sched)
        if e is None:
            print(f"ERROR youtube: unmatched failed post {p['id']}")
            rc = 1
        elif e["slug"] not in done:
            print(f"DEFER retry youtube {e['slug']}: queue full")
        elif DRY:
            print(f"[dry] youtube: delete error post {p['id']} ({e['slug']})")
        else:
            d = gql(DELETE, {"input": {"id": p["id"]}})["deletePost"]
            if "id" not in d:
                print(f"ERROR youtube delete {p['id']}: {d.get('message')}")
                rc = 1
    print(f"youtube: {sum(p['status'] in ('scheduled', 'sending') for p in posts) + added} queued ({added} added)")
    return rc


def stalled(posts: list[dict], now: dt.datetime) -> bool:
    """True when a channel that has posted before has sent nothing through Buffer for STALLED_AFTER."""
    sent = [parse(p["dueAt"]) for p in posts
            if p["status"] == "sent" and p.get("via") != "network" and p.get("dueAt")]
    return bool(sent) and now - max(sent) > STALLED_AFTER


CREATE = """mutation($input: CreatePostInput!) {
  createPost(input: $input) {
    ... on PostActionSuccess { post { id dueAt status } }
    ... on MutationError { message }
  } }"""

EDIT = """mutation($input: EditPostInput!) {
  editPost(input: $input) {
    ... on PostActionSuccess { post { id dueAt status } }
    ... on MutationError { message }
  } }"""

DELETE = """mutation($input: DeletePostInput!) {
  deletePost(input: $input) {
    ... on DeletePostSuccess { id }
    ... on MutationError { message }
  } }"""


def main() -> int:
    sched = json.loads(Path(__file__).with_name("schedule.json").read_text())
    posts = all_posts()
    now = dt.datetime.now(dt.timezone.utc)
    failed = [p for p in posts if p["status"] == "error"]
    for p in failed:
        print(f"::warning::FAILED post {p['id']} on {p['channelId']} at {p['dueAt']}: {(p.get('error') or {}).get('message')}")
    rc = 0
    planned = {iso(due(e))[:16] for e in sched}
    sched_days = Counter(dt.date.fromisoformat(e["date"]) for e in sched)
    for platform, cid in CHANNELS.items():
        mine = [p for p in posts if p["channelId"] == cid]
        if platform == "youtube" and YOUTUBE_BY_HAND:
            print("youtube: scheduled by hand in YouTube Studio (YOUTUBE_BY_HAND); skipped")
            continue
        if stalled(mine, now):
            print(f"ERROR {platform}: nothing was published for {STALLED_AFTER.days} days")
            rc = 1
        if platform == "youtube":
            rc = fill_youtube(sched, mine, now) or rc
            continue
        taken = {p["dueAt"][:16] for p in mine if p.get("dueAt")}
        non_error = [p for p in mine if p["status"] != "error"]
        active_texts = {(p.get("text") or "").strip() for p in non_error}
        day_counts = Counter(sched_days)
        for p in non_error:
            if p.get("dueAt") and p["dueAt"][:16] not in planned:
                day_counts[dt.datetime.fromisoformat(p["dueAt"].replace("Z", "+00:00")).astimezone(TZ).date()] += 1
        busy = taken | planned
        queued = sum(p["status"] in ("scheduled", "sending") for p in mine)
        added = 0
        for p in [p for p in mine if p["status"] == "error"]:
            e = match_entry(platform, p, sched)
            if e is None:
                print(f"ERROR {platform}: unmatched failed post {p['id']}")
                rc = 1
                continue
            text = entry_text(platform, e).strip()
            if text in active_texts:
                if DRY:
                    print(f"[dry] {platform}: delete duplicate error post {p['id']} ({e['slug']})")
                else:
                    d = gql(DELETE, {"input": {"id": p["id"]}})["deletePost"]
                    if "id" not in d:
                        print(f"ERROR {platform} delete {p['id']}: {d.get('message')}")
                        rc = 1
                continue
            if queued >= MAX_QUEUED:
                print(f"DEFER retry {platform} {e['slug']}: queue full ({queued}/{MAX_QUEUED})")
                continue
            slot = next_free_slot(now, busy, day_counts)
            if DRY:
                print(f"[dry] {platform}: retry {e['slug']} for {iso(slot)} (replacing {p['id']})")
            else:
                r = gql(CREATE, {"input": post_input(platform, e, slot)})["createPost"]
                if "post" not in r:
                    print(f"ERROR {platform} retry {e['slug']}: {r.get('message')}")
                    rc = 1
                    break
                print(f"{platform}: retried {e['slug']} for {r['post']['dueAt']} (replacing {p['id']})")
                d = gql(DELETE, {"input": {"id": p["id"]}})["deletePost"]
                if "id" not in d:
                    print(f"ERROR {platform} delete {p['id']}: {d.get('message')}")
                    rc = 1
            queued += 1
            added += 1
            busy.add(iso(slot)[:16])
            day_counts[slot.date()] += 1
            active_texts.add(text)
        # Sorted by due time so that a second daily slot (e.g. 18:00) interleaves with the 10:00 posts.
        for e in sorted(sched, key=due):
            if queued >= MAX_QUEUED:
                break
            t = due(e)
            if t - now < MIN_LEAD or iso(t)[:16] in taken or entry_text(platform, e).strip() in active_texts:
                continue
            if DRY:
                print(f"[dry] {platform}: {e['date']} {e['slug']}")
            else:
                r = gql(CREATE, {"input": post_input(platform, e)})["createPost"]
                if "post" not in r:
                    print(f"ERROR {platform} {e['slug']}: {r.get('message')}")
                    rc = 1
                    break
                print(f"{platform}: queued {e['slug']} for {r['post']['dueAt']}")
            queued += 1
            added += 1
            active_texts.add(entry_text(platform, e).strip())
        print(f"{platform}: {queued} queued ({added} added)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
