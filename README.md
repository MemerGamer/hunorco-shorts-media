# hunorco-shorts-media

Videos for the daily "IT in 45 seconds" shorts by Kovács Bálint-Hunor ([hunorco.de](https://hunorco.de)),
served through GitHub Pages so the scheduler can fetch them.

- `schedule.json` — the shorts in order, at 10:00 and 18:00 Europe/Bucharest, with the YouTube, TikTok and Instagram captions.
- `videos/` — the MP4s.
- `autopost.py` — run daily by `.github/workflows/autopost.yml`; keeps each Buffer channel's queue filled
  (10 scheduled posts on the free plan), reschedules failed posts, and fails the run when something needs a person.
  TikTok and Instagram use the times in `schedule.json`. YouTube follows the same order but at its own pace, because
  Buffer limits posts per YouTube channel in a rolling 24 hours (1 on the free plan since mid-December 2026).
  Since 29 Dec 2026 the free plan allows 0, so `YOUTUBE_BY_HAND` is on: the job skips YouTube and the shorts are
  scheduled in YouTube Studio by hand, in the same order.
- `test_autopost.py` — `python -m unittest`, no network needed.

Music in each video is CC0 or public domain; the credit is in every caption.
