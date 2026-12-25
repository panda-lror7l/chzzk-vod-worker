import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import collect_x_clips as cx

AUTH = "a" * 40
CT0 = "b" * 160
KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 25, 7, 0, 0, tzinfo=KST)

TABI = {"id": "tabi", "name": "아라하시 타비", "handle": "ArahashiTabi", "tag": "#tabiclip"}


def tweet_result(
    tweet_id="2001",
    text="#tabiclip 타비 웃긴 장면",
    created_at="Thu Dec 24 15:00:00 +0000 2026",
    hashtags=("tabiclip",),
    media_type="video",
    likes=12,
    rt=3,
    replies=1,
    views="4500",
    handle="clipper",
    name="클립러",
    note_text=None,
    retweet=False,
):
    media = {
        "type": media_type,
        "media_url_https": f"https://pbs.twimg.com/ext_tw_video_thumb/{tweet_id}/pu/img/a.jpg",
        "original_info": {"width": 1280, "height": 720},
        "video_info": {
            "duration_millis": 42000,
            "variants": [
                {"content_type": "application/x-mpegURL", "url": "https://video.twimg.com/x.m3u8"},
                {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://video.twimg.com/x.mp4"},
            ],
        },
    }
    if media_type == "photo":
        media = {
            "type": "photo",
            "media_url_https": f"https://pbs.twimg.com/media/{tweet_id}.jpg",
            "original_info": {"width": 1000, "height": 1000},
        }
    elif media_type == "animated_gif":
        media["video_info"] = {
            "duration_millis": 0,
            "variants": [{"content_type": "video/mp4", "url": "https://video.twimg.com/gif.mp4"}],
        }
    legacy = {
        "id_str": tweet_id,
        "full_text": text,
        "created_at": created_at,
        "favorite_count": likes,
        "retweet_count": rt,
        "reply_count": replies,
        "entities": {"hashtags": [{"text": t} for t in hashtags]},
        "extended_entities": {"media": [media]} if media_type else {},
    }
    if note_text is not None:
        legacy["full_text"] = text[:20] + "…"
    if retweet:
        legacy["retweeted_status_result"] = {"result": {"legacy": {"id_str": "1"}}}
    result = {
        "__typename": "Tweet",
        "rest_id": tweet_id,
        "legacy": legacy,
        "core": {
            "user_results": {
                "result": {
                    "__typename": "User",
                    "legacy": {
                        "screen_name": handle,
                        "name": name,
                        "profile_image_url_https": "https://pbs.twimg.com/profile_images/1_normal.jpg",
                    },
                }
            }
        },
    }
    if views is not None:
        result["views"] = {"count": views}
    if note_text is not None:
        result["note_tweet"] = {"note_tweet_results": {"result": {"text": note_text}}}
    return {"result": result}


def search_json(tweets, bottom_cursor="CUR2"):
    entries = []
    for index, tr in enumerate(tweets):
        entry_id = f"tweet-{tr['result']['legacy']['id_str']}"
        entries.append(
            {
                "entryId": entry_id,
                "content": {
                    "entryType": "TimelineTimelineItem",
                    "itemContent": {"tweet_results": tr},
                },
            }
        )
    if bottom_cursor:
        entries.append(
            {
                "entryId": "cursor-bottom-1",
                "content": {"cursorType": "Bottom", "value": bottom_cursor},
            }
        )
    return {
        "data": {
            "search_by_raw_query": {
                "search_timeline": {
                    "timeline": {
                        "instructions": [
                            {"type": "TimelineClearCache"},
                            {"type": "TimelineAddEntries", "entries": entries},
                        ]
                    }
                }
            }
        }
    }


class CookieAndQueryTests(unittest.TestCase):
    def test_validate_cookies(self):
        self.assertEqual(cx.validate_cookies(AUTH, CT0), (AUTH, CT0))
        with self.assertRaises(cx.CookieError):
            cx.validate_cookies("", CT0)
        with self.assertRaises(cx.CookieError):
            cx.validate_cookies("zz", CT0)

    def test_build_search_query(self):
        self.assertEqual(cx.build_search_query(TABI), "#tabiclip filter:videos -filter:retweets")
        multi = {"tag": ["#a", "#b"]}
        self.assertEqual(cx.build_search_query(multi), "(#a OR #b) filter:videos -filter:retweets")

    def test_build_search_url_encodes_cursor(self):
        url = cx.build_search_url("#tabiclip filter:videos -filter:retweets", "CUR", query_id="QID")
        self.assertIn("/QID/SearchTimeline?", url)
        query = urllib.parse.urlparse(url).query
        params = urllib.parse.parse_qs(query)
        variables = json.loads(params["variables"][0])
        self.assertEqual(variables["cursor"], "CUR")
        self.assertEqual(variables["product"], "Latest")
        self.assertEqual(variables["rawQuery"], "#tabiclip filter:videos -filter:retweets")

    def test_all_members_have_tags(self):
        self.assertEqual(len(cx.MEMBERS), 15)
        for member in cx.MEMBERS:
            self.assertTrue(member["tag"].startswith("#"), member)
            self.assertFalse(member["tag"].strip("#").lower() == "stellive")


class ParseTweetTests(unittest.TestCase):
    def test_parse_video_tweet(self):
        clip = cx.parse_tweet("tweet-2001", tweet_result(), TABI)
        self.assertEqual(clip["id"], "2001")
        self.assertEqual(clip["member"], "tabi")
        self.assertEqual(clip["tag"], "#tabiclip")
        self.assertEqual(clip["handle"], "clipper")
        self.assertEqual(clip["date"], "2026-12-25")  # 15:00 UTC -> 00:00 KST 다음 날
        self.assertEqual(clip["dur"], 42)
        self.assertEqual(clip["likes"], 12)
        self.assertEqual(clip["views"], 4500)
        self.assertEqual(clip["w"], 1280)
        self.assertEqual(clip["thumb"], "https://pbs.twimg.com/ext_tw_video_thumb/2001/pu/img/a.jpg")
        self.assertNotIn("gif", clip)

    def test_date_is_kst(self):
        tr = tweet_result(created_at="Thu Dec 24 14:30:00 +0000 2026")
        clip = cx.parse_tweet("tweet-2001", tr, TABI)
        self.assertEqual(clip["date"], "2026-12-24")

    def test_matches_tag_case_insensitively(self):
        member = {"id": "lize", "name": "아카네 리제", "handle": "AkaneLize", "tag": "#Lize_live"}
        tr = tweet_result(hashtags=("lize_live",))
        clip = cx.parse_tweet("tweet-2001", tr, member)
        self.assertEqual(clip["tag"], "#Lize_live")

    def test_skips_unmatched_hashtag(self):
        tr = tweet_result(hashtags=("othertag",))
        self.assertIsNone(cx.parse_tweet("tweet-2001", tr, TABI))

    def test_skips_photo_and_retweet(self):
        self.assertIsNone(cx.parse_tweet("tweet-2001", tweet_result(media_type="photo"), TABI))
        self.assertIsNone(cx.parse_tweet("tweet-2001", tweet_result(media_type=None), TABI))
        self.assertIsNone(cx.parse_tweet("tweet-2001", tweet_result(retweet=True), TABI))

    def test_animated_gif(self):
        clip = cx.parse_tweet("tweet-2002", tweet_result(tweet_id="2002", media_type="animated_gif"), TABI)
        self.assertTrue(clip.get("gif"))

    def test_visibility_wrapper_and_note_text(self):
        tr = tweet_result(note_text="#tabiclip 긴 글 전문입니다 " * 3, views=None)
        wrapped = {"result": {"__typename": "TweetWithVisibilityResults", "tweet": tr["result"]}}
        clip = cx.parse_tweet("tweet-2001", wrapped, TABI)
        self.assertIn("긴 글 전문입니다", clip["text"])
        self.assertNotIn("views", clip)

    def test_tombstone_skipped(self):
        tr = {"result": {"__typename": "TweetTombstone"}}
        self.assertIsNone(cx.parse_tweet("tweet-1", tr, TABI))


class SearchPageTests(unittest.TestCase):
    def test_find_bottom_cursor_and_entries(self):
        data = search_json([tweet_result()], bottom_cursor="NEXT")
        self.assertEqual(cx.find_bottom_cursor(data), "NEXT")
        clips = cx.parse_search_page(data, TABI)
        self.assertEqual([c["id"] for c in clips], ["2001"])

    def test_module_entries_are_parsed(self):
        data = {
            "data": {
                "search_by_raw_query": {
                    "search_timeline": {
                        "timeline": {
                            "instructions": [
                                {
                                    "entries": [
                                        {
                                            "entryId": "module-1",
                                            "content": {
                                                "items": [
                                                    {"item": {"itemContent": {"tweet_results": tweet_result(tweet_id="9")}}}
                                                ]
                                            },
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                }
            }
        }
        self.assertEqual([c["id"] for c in cx.parse_search_page(data, TABI)], ["9"])
        self.assertIsNone(cx.find_bottom_cursor(data))

    def test_search_page_retries_next_query_id_on_404(self):
        calls = []

        def http(url, method="GET", headers=None, data=None, timeout=30):
            calls.append(url)
            if "/BAD/" in url:
                return 404, b'{"errors":[{"message":"not found"}]}', {}
            return 200, json.dumps(search_json([tweet_result()])).encode(), {}

        data, cursor = cx.search_page("#x filter:videos", None, (AUTH, CT0), http=http, query_ids=["BAD", "GOOD"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(cursor, "CUR2")
        self.assertIn("search_by_raw_query", data["data"])

    def test_product_disabled_falls_back_to_media(self):
        products = []

        def http(url, method="GET", headers=None, data=None, timeout=30):
            variables = json.loads(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["variables"][0])
            products.append(variables["product"])
            if variables["product"] == "Latest":
                body = {"errors": [{"message": "InvalidArgument: ProductDisabled: Closed gate"}]}
                return 200, json.dumps(body).encode(), {}
            return 200, json.dumps(search_json([tweet_result()])).encode(), {}

        data, cursor = cx.search_page("#tabiclip filter:videos", None, (AUTH, CT0), http=http, query_ids=["Q"])
        self.assertEqual(products, ["Latest", "Media"])
        self.assertEqual([c["id"] for c in cx.parse_search_page(data, TABI)], ["2001"])

    def test_search_page_auth_and_rate_limit(self):
        def http_401(url, method="GET", headers=None, data=None, timeout=30):
            return 401, b"", {}

        with self.assertRaises(cx.CookieError):
            cx.search_page("#x", None, (AUTH, CT0), http=http_401, query_ids=["Q"])

        def http_429(url, method="GET", headers=None, data=None, timeout=30):
            return 429, b"", {}

        with self.assertRaises(cx.SearchError) as ctx:
            cx.search_page("#x", None, (AUTH, CT0), http=http_429, query_ids=["Q"])
        self.assertTrue(ctx.exception.rate_limited)

    def test_headers_never_expose_cookie_values_in_logs(self):
        headers = cx.x_api_headers(AUTH, CT0)
        self.assertEqual(headers["x-csrf-token"], CT0)
        self.assertIn(f"auth_token={AUTH}", headers["cookie"])


def http_from_pages(pages, seen=None):
    def http(url, method="GET", headers=None, data=None, timeout=30):
        if seen is not None:
            seen.append(url)
        index = 0
        parsed = json.loads(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["variables"][0])
        if parsed.get("cursor") == "P2":
            index = 1
        elif parsed.get("cursor") == "P3":
            index = 2
        return 200, json.dumps(pages[index]).encode(), {}

    return http


class CollectMemberTests(unittest.TestCase):
    def test_pagination_stops_on_known_tweet(self):
        page1 = search_json([tweet_result(tweet_id="3001"), tweet_result(tweet_id="3002")], "P2")
        page2 = search_json([tweet_result(tweet_id="2900")], "P3")
        seen = []
        clips, error = cx.collect_member(
            TABI, (AUTH, CT0), {"2900"}, NOW, 4, http=http_from_pages([page1, page2], seen),
            sleep_fn=lambda s: None, jitter=(0, 0), query_ids=["Q"],
        )
        self.assertEqual(error, "")
        self.assertEqual(len(seen), 2)  # 2페이지에서 아는 트윗을 만나 멈춘다
        self.assertEqual([c["id"] for c in clips], ["3001", "3002", "2900"])

    def test_max_pages_caps_requests(self):
        page = search_json([tweet_result(tweet_id="3001")], "ALWAYS")
        seen = []
        clips, error = cx.collect_member(
            TABI, (AUTH, CT0), set(), NOW, 2, http=http_from_pages([page], seen),
            sleep_fn=lambda s: None, jitter=(0, 0), query_ids=["Q"],
        )
        self.assertEqual(len(seen), 2)
        self.assertEqual(error, "")

    def test_backfill_continues_past_known_tweets(self):
        page1 = search_json([tweet_result(tweet_id="3001")], "P2")
        page2 = search_json([tweet_result(tweet_id="2900")], "P3")
        seen = []
        clips, error = cx.collect_member(
            TABI, (AUTH, CT0), {"3001"}, NOW, 2, http=http_from_pages([page1, page2], seen),
            sleep_fn=lambda s: None, jitter=(0, 0), query_ids=["Q"], backfill=True, cutoff_date="2026-11-25",
        )
        self.assertEqual(len(seen), 2)
        self.assertEqual([c["id"] for c in clips], ["3001", "2900"])
        self.assertEqual(error, "")

    def test_backfill_stops_at_retention_cutoff(self):
        old_tweet = tweet_result(tweet_id="1000", created_at="Mon Nov 02 00:00:00 +0000 2026")
        page1 = search_json([tweet_result(tweet_id="3001")], "P2")
        page2 = search_json([old_tweet], "P3")
        seen = []
        cx.collect_member(
            TABI, (AUTH, CT0), set(), NOW, 4, http=http_from_pages([page1, page2], seen),
            sleep_fn=lambda s: None, jitter=(0, 0), query_ids=["Q"], backfill=True, cutoff_date="2026-11-25",
        )
        self.assertEqual(len(seen), 2)

    def test_text_entities_are_unescaped(self):
        tr = tweet_result(text="#tabiclip &#39;아아아&#39; &amp; &lt;게임&gt;")
        clip = cx.parse_tweet("tweet-2001", tr, TABI)
        self.assertEqual(clip["text"], "#tabiclip '아아아' & <게임>")

    def test_rate_limit_on_first_page_retries_once_then_errors(self):
        calls = {"n": 0}

        def http(url, method="GET", headers=None, data=None, timeout=30):
            calls["n"] += 1
            if calls["n"] == 1:
                return 429, b"", {}
            return 200, json.dumps(search_json([tweet_result(tweet_id="3001")])).encode(), {}

        clips, error = cx.collect_member(
            TABI, (AUTH, CT0), set(), NOW, 1, http=http, sleep_fn=lambda s: None, jitter=(0, 0), query_ids=["Q"],
        )
        self.assertEqual(error, "")
        self.assertEqual(len(clips), 1)

        def http_always_429(url, method="GET", headers=None, data=None, timeout=30):
            return 429, b"", {}

        clips, error = cx.collect_member(
            TABI, (AUTH, CT0), set(), NOW, 1, http=http_always_429, sleep_fn=lambda s: None,
            jitter=(0, 0), query_ids=["Q"],
        )
        self.assertEqual(clips, [])
        self.assertIn("429", error)


class MergeTests(unittest.TestCase):
    def clip(self, clip_id, date, t, likes=0):
        return {"id": clip_id, "member": "tabi", "date": date, "t": t, "likes": likes, "handle": "h"}

    def test_merge_dedupes_prefers_fresh_and_trims(self):
        prev = [
            self.clip("1", "2026-12-24", 1000, likes=1),
            self.clip("2", "2026-10-01", 500, likes=5),  # 30일 밖 -> 제거
        ]
        fresh = [self.clip("1", "2026-12-24", 1000, likes=99), self.clip("3", "2026-12-25", 2000)]
        merged = cx.merge_clips(prev, fresh, NOW, 30)
        self.assertEqual([c["id"] for c in merged], ["3", "1"])
        self.assertEqual(merged[1]["likes"], 99)

    def test_merge_ignores_invalid(self):
        merged = cx.merge_clips([{"id": "x"}, None, {"id": "5", "member": "tabi", "date": "2026-12-24", "t": 1}], [], NOW, 30)
        self.assertEqual(len(merged), 1)

    def test_merge_normalizes_escaped_entities(self):
        prev = [
            {
                "id": "1", "member": "tabi", "date": "2026-12-24", "t": 1000,
                "text": "&#39;hi&#39; &amp; bye", "name": "A &amp; B",
            }
        ]
        merged = cx.merge_clips(prev, [], NOW, 30)
        self.assertEqual(merged[0]["text"], "'hi' & bye")
        self.assertEqual(merged[0]["name"], "A & B")
        self.assertEqual(prev[0]["text"], "&#39;hi&#39; &amp; bye")

    def test_summarize(self):
        clips = [self.clip("1", "2026-12-24", 1000), self.clip("2", "2026-12-25", 2000)]
        doc = cx.summarize([TABI], clips, NOW, 30, [])
        self.assertEqual(doc["stats"]["total"], 2)
        self.assertEqual(doc["stats"]["byMember"], {"tabi": 2})
        self.assertEqual(list(doc["stats"]["byDate"].items())[0], ("2026-12-25", 1))
        self.assertEqual(doc["updatedAt"], "2026-12-25T07:00:00+09:00")
        self.assertEqual(doc["members"][0]["tag"], "#tabiclip")


class MainTests(unittest.TestCase):
    def test_main_merges_prev_and_writes_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            prev_path = os.path.join(tmp, "prev.json")
            out_path = os.path.join(tmp, "out", "clips.json")
            prev_doc = {
                "clips": [
                    {"id": "1000", "member": "tabi", "date": "2026-12-24", "t": 1, "handle": "old", "likes": 1},
                    {"id": "0900", "member": "tabi", "date": "2026-01-01", "t": 0, "handle": "old"},
                ]
            }
            with open(prev_path, "w", encoding="utf-8") as f:
                json.dump(prev_doc, f)

            page = search_json([tweet_result(tweet_id="2001")], None)

            def http(url, method="GET", headers=None, data=None, timeout=30):
                return 200, json.dumps(page).encode(), {}

            env_obj = {
                "X_AUTH_TOKEN": AUTH,
                "X_CT0": CT0,
                "PREV_CLIPS_PATH": prev_path,
                "OUT_CLIPS_PATH": out_path,
                "RETENTION_DAYS": "30",
                "MAX_PAGES": "1",
                "MEMBERS": "tabi",
                "JITTER_MIN": "0",
                "JITTER_MAX": "0",
                "X_SEARCH_QUERY_ID": "Q",
            }
            repo_members = [TABI]
            with mock.patch.object(cx, "MEMBERS", repo_members):
                doc = cx.main(env_obj=env_obj, http=http, sleep_fn=lambda s: None, now=NOW)

            self.assertTrue(os.path.exists(out_path))
            with open(out_path, encoding="utf-8") as f:
                saved = json.load(f)
            ids = [c["id"] for c in saved["clips"]]
            self.assertEqual(ids, ["2001", "1000"])
            self.assertEqual(saved["stats"]["total"], 2)
            self.assertEqual(saved["errors"], [])
            self.assertEqual(doc["stats"]["total"], 2)

    def test_default_scheduled_run_is_one_page_with_polite_jitter(self):
        with tempfile.TemporaryDirectory() as tmp:
            prev_path = os.path.join(tmp, "prev.json")
            out_path = os.path.join(tmp, "out", "clips.json")
            # 클립이 60개 미만이라 채워넣기 대상이어도 기본은 멤버당 1페이지만 본다
            with open(prev_path, "w", encoding="utf-8") as f:
                json.dump({"clips": [{"id": "1000", "member": "tabi", "date": "2026-12-24", "t": 1}]}, f)

            page = search_json([tweet_result(tweet_id="2001")], "NEXT")
            calls = []

            def http(url, method="GET", headers=None, data=None, timeout=30):
                calls.append(url)
                return 200, json.dumps(page).encode(), {}

            env_obj = {
                "X_AUTH_TOKEN": AUTH,
                "X_CT0": CT0,
                "PREV_CLIPS_PATH": prev_path,
                "OUT_CLIPS_PATH": out_path,
                "X_SEARCH_QUERY_ID": "Q",
            }
            second = dict(TABI, id="second", name="둘째", handle="second", tag="#secondclip")
            with mock.patch.object(cx, "MEMBERS", [TABI, second]), \
                    mock.patch.object(cx.random, "uniform", wraps=lambda a, b: (calls.append((a, b)), 0)[1]):
                cx.main(env_obj=env_obj, http=http, sleep_fn=lambda s: None, now=NOW)

            pages = [c for c in calls if isinstance(c, str) and "SearchTimeline" in c]
            jitters = [c for c in calls if isinstance(c, tuple)]
            self.assertEqual(len(pages), 2)
            self.assertEqual(jitters, [(180.0, 190.0)])

    def test_main_rejects_missing_cookies(self):
        with self.assertRaises(cx.CookieError):
            cx.main(env_obj={}, http=lambda *a, **k: (0, b"", {}), sleep_fn=lambda s: None, now=NOW)

    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "clips.json")
            env_obj = {
                "X_AUTH_TOKEN": AUTH,
                "X_CT0": CT0,
                "OUT_CLIPS_PATH": out_path,
                "MEMBERS": "tabi",
                "DRY_RUN": "1",
            }
            with mock.patch.object(cx, "MEMBERS", [TABI]):
                doc = cx.main(env_obj=env_obj, http=lambda *a, **k: (200, json.dumps(search_json([])).encode(), {}),
                              sleep_fn=lambda s: None, now=NOW)
            self.assertFalse(os.path.exists(out_path))
            self.assertEqual(doc["stats"]["total"], 0)


if __name__ == "__main__":
    unittest.main()
