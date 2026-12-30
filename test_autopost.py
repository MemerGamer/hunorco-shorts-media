import contextlib
import datetime as dt
import io
import unittest
from unittest import mock

import autopost as a

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 16, 22, 0, tzinfo=UTC)  # 17 Dec 00:00 in Bucharest


def entry(i: int) -> dict:
    """Two shorts a day from 10 Dec: s0 10 Dec 10:00, s1 10 Dec 18:00, s2 11 Dec 10:00, ..."""
    day = dt.date(2026, 12, 10) + dt.timedelta(days=i // 2)
    return {"date": day.isoformat(), "time": a.SLOTS[i % 2], "slug": f"s{i}", "video": f"videos/s{i}.mp4",
            "youtube": {"title": f"T{i}", "description": f"yt {i}"}, "tiktok": f"tt {i}", "instagram": f"ig {i}"}


SCHED = [entry(i) for i in range(60)]


def post(i: int, status: str, at: str | None = None, **kw) -> dict:
    return {"id": f"p{i}-{status}", "status": status, "via": "buffer", "dueAt": at or a.iso(a.due(SCHED[i])),
            "channelId": a.CHANNELS["youtube"], "text": f"yt {i}", "error": None, "assets": [], **kw}


class FakeBuffer:
    def __init__(self, posts, limit=1):
        self.posts, self.limit, self.n, self.log = posts, limit, 0, []

    def gql(self, query, variables=None):
        v = (variables or {}).get("input", {})
        if "dailyPostingLimits" in query:
            return {"dailyPostingLimits": [{"limit": self.limit}]}
        if "createPost" in query:
            self.n += 1
            p = {"id": f"new{self.n}", "status": "scheduled", "via": "api", "error": None, "assets": [],
                 **{k: v[k] for k in ("dueAt", "channelId", "text")}}
            self.posts.append(p)
            self.log.append("create")
            return {"createPost": {"post": p}}
        if "editPost" in query:
            p = next(p for p in self.posts if p["id"] == v["id"])
            assert v["metadata"]["youtube"]["title"] and v["assets"] and v["text"] == p["text"]
            p["dueAt"] = v["dueAt"]
            self.log.append("edit")
            return {"editPost": {"post": p}}
        if "deletePost" in query:
            self.posts[:] = [p for p in self.posts if p["id"] != v["id"]]
            self.log.append("delete")
            return {"deletePost": {"id": v["id"]}}
        return {"posts": {"edges": [{"node": dict(p)} for p in self.posts], "pageInfo": {"hasNextPage": False}}}

    def queue(self):
        return sorted((p["dueAt"], p["text"]) for p in self.posts if p["status"] == "scheduled")


def run(buf, now=NOW, dry=False):
    with mock.patch.object(a, "gql", buf.gql), mock.patch.object(a, "DRY", dry), \
            contextlib.redirect_stdout(io.StringIO()):
        return a.fill_youtube(SCHED, [dict(p) for p in buf.posts], now)


def local(p):
    return a.parse(p[0]).astimezone(a.TZ).strftime("%d %H:%M")


class Times(unittest.TestCase):
    def ok(self, times, limit):
        for i, t in enumerate(times):
            near = [u for u in times[:i] if t.astimezone(UTC) - u.astimezone(UTC) < a.YT_WINDOW]
            self.assertLess(len(near), limit)
            self.assertTrue(a.YT_DAY[0] <= t.time() <= a.YT_DAY[1])

    def test_limit_one_never_puts_two_posts_in_24_hours(self):
        times = a.youtube_times(130, NOW, [dt.datetime(2026, 12, 15, 16, 0, tzinfo=UTC)], 1)
        self.ok(times, 1)
        self.assertEqual([t.strftime("%d %H:%M") for t in times[:3]], ["17 10:00", "18 10:15", "19 10:30"])
        self.assertLess(times[120].date(), dt.date(2027, 4, 25))  # also crosses the March clock change

    def test_limit_two_keeps_two_a_day_inside_the_window(self):
        times = a.youtube_times(60, NOW, [], 2)
        self.ok(times, 2)
        self.assertLessEqual((times[-1] - times[0]).days, 32)

    def test_unlimited_is_still_at_most_two_a_day(self):
        times = a.youtube_times(10, NOW, [], None)
        self.assertEqual([t.strftime("%H:%M") for t in times[:4]], ["10:00", "18:00"] * 2)

    def test_waits_for_a_recent_post(self):
        t = a.youtube_times(1, NOW, [dt.datetime(2026, 12, 16, 16, 0, tzinfo=UTC)], 1)[0]
        self.assertEqual(t.strftime("%d %H:%M"), "17 18:15")


class Fill(unittest.TestCase):
    def state(self):
        """Like 16 Dec 2026: sent up to s10, two retries parked in February, s12 and s13 failed, s14-s18 queued."""
        sent = [post(i, "sent") for i in range(11) if i not in (3, 6)]
        parked = [post(3, "scheduled", "2027-02-11T08:00:00.000Z"), post(6, "scheduled", "2027-02-12T08:00:00.000Z")]
        errors = [post(12, "error"), post(13, "error")]
        return sent + parked + errors + [post(11, "sent")] + [post(i, "scheduled") for i in range(14, 19)]

    def test_failed_shorts_go_first_once_and_the_queue_is_full(self):
        buf = FakeBuffer(self.state())
        self.assertEqual(run(buf), 0)
        self.assertEqual([t for _, t in buf.queue()], [f"yt {i}" for i in (3, 6, 12, 13, 14, 15, 16, 17, 18, 19)])
        self.assertEqual([local(p) for p in buf.queue()][:3], ["17 10:00", "18 10:15", "19 10:30"])
        self.assertFalse([p for p in buf.posts if p["status"] == "error"])
        texts = [p["text"] for p in buf.posts]
        self.assertEqual(len(texts), len(set(texts)))

    def test_second_run_changes_nothing(self):
        buf = FakeBuffer(self.state())
        run(buf)
        buf.log.clear()
        self.assertEqual(run(buf, NOW + dt.timedelta(hours=2)), 0)
        self.assertEqual(buf.log, [])

    def test_day_after_day_posts_everything_once_in_order(self):
        buf, now, sent = FakeBuffer(self.state()), NOW, []
        for _ in range(60):
            run(buf, now)
            now += dt.timedelta(hours=23, minutes=37)  # GitHub starts the job at varying times
            for p in sorted(buf.posts, key=lambda p: p["dueAt"]):
                if p["status"] == "scheduled" and a.parse(p["dueAt"]) <= now:
                    p["status"] = "sent"
                    sent.append(p["text"])
        self.assertEqual(sent, [f"yt {i}" for i in [3, 6, *range(12, 60)]])

    def test_dry_run_writes_nothing(self):
        buf = FakeBuffer(self.state())
        self.assertEqual(run(buf, dry=True), 0)
        self.assertEqual(buf.log, [])

    def test_short_missing_from_the_list_is_not_posted_again(self):
        buf = FakeBuffer([post(10, "sent")])  # older posts dropped out of Buffer's list
        run(buf)
        self.assertEqual(buf.queue()[0][1], "yt 11")

    def test_error_post_of_a_queued_short_is_only_deleted(self):
        buf = FakeBuffer([post(i, "scheduled") for i in range(14, 24)] + [post(14, "error")])
        run(buf)
        self.assertEqual([t for _, t in buf.queue()], [f"yt {i}" for i in range(14, 24)])
        self.assertFalse([p for p in buf.posts if p["status"] == "error"])

    def test_full_queue_keeps_the_error_post_for_later(self):
        buf = FakeBuffer([post(i, "scheduled") for i in range(14, 24)] + [post(13, "error")])
        self.assertEqual(run(buf), 0)
        self.assertEqual(sum(p["status"] == "error" for p in buf.posts), 1)

    def test_studio_uploads_do_not_count(self):
        studio = {**post(0, "sent", "2026-12-16T16:00:00.000Z", via="network"), "text": "long video"}
        buf = FakeBuffer([post(11, "sent", "2026-12-15T16:00:00.000Z"), studio])
        run(buf)
        self.assertEqual(local(buf.queue()[0]), "17 10:00")

    def test_post_about_to_go_out_is_left_alone(self):
        soon = "2026-12-16T22:10:00.000Z"
        buf = FakeBuffer([post(11, "sent"), post(12, "scheduled", soon)])
        run(buf)
        self.assertEqual(buf.queue()[0], (soon, "yt 12"))
        self.assertEqual(buf.queue()[1][1], "yt 13")

    def test_needs_a_person(self):
        self.assertEqual(run(FakeBuffer([{**post(1, "error"), "text": "unknown"}])), 1)
        self.assertEqual(run(FakeBuffer([post(1, "sent")], limit=0)), 1)
        self.assertTrue(a.stalled([post(1, "sent")], NOW))
        self.assertFalse(a.stalled([post(11, "sent")], NOW))


class ByHand(unittest.TestCase):
    def test_youtube_by_hand_leaves_the_channel_alone(self):
        buf = FakeBuffer([post(1, "sent"), post(2, "error"), post(3, "scheduled")], limit=0)
        before = [dict(p) for p in buf.posts]
        with mock.patch.object(a, "gql", buf.gql), mock.patch.object(a, "YOUTUBE_BY_HAND", True), \
                mock.patch.dict(a.CHANNELS, {"youtube": a.CHANNELS["youtube"]}, clear=True), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(a.main(), 0)
        self.assertEqual(buf.posts, before)
        self.assertEqual(buf.log, [])


if __name__ == "__main__":
    unittest.main()
