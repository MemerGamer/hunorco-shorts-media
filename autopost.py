#!/usr/bin/env python3
"""Keep Buffer's queues filled from schedule.json (run daily by GitHub Actions).

For every channel it creates the next scheduled posts until the channel holds
MAX_QUEUED scheduled posts (Buffer free plan: 10). A post is never created twice:
an entry is skipped when the channel already has a post at that exact time.
Failed posts are retried in the next free slot (and deleted once rescheduled)
so they do not keep failing subsequent runs, while still exiting non-zero on
the run that detected the failure so GitHub sends a notification.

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
        edges { node { id status dueAt channelId text error { message } } }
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


CREATE = """mutation($input: CreatePostInput!) {
  createPost(input: $input) {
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
        print(f"FAILED post {p['id']} on {p['channelId']} at {p['dueAt']}: {(p.get('error') or {}).get('message')}")
    rc = 1 if failed else 0
    planned = {iso(due(e))[:16] for e in sched}
    sched_days = Counter(dt.date.fromisoformat(e["date"]) for e in sched)
    for platform, cid in CHANNELS.items():
        mine = [p for p in posts if p["channelId"] == cid]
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
