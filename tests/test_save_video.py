import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cut  # noqa: E402
import save_video  # noqa: E402


def video_media(video_id="2135025517397147648", heights=(270, 360, 720, 1080), with_mp4=True, with_hls=True):
    formats = []
    if with_hls:
        formats.append({"url": f"https://video.twimg.com/amplify_video/{video_id}/pl/list.m3u8?tag=29", "container": "m3u8"})
    bitrates = {270: 256000, 360: 832000, 720: 2176000, 1080: 10368000}
    for h in heights:
        w = int(h * 16 / 9)
        formats.append(
            {
                "url": f"https://video.twimg.com/amplify_video/{video_id}/vid/avc1/{w}x{h}/v{h}.mp4?tag=29",
                "bitrate": bitrates.get(h, h * 1000),
                "container": "mp4",
                "codec": "h264",
            }
        )
    top = f"https://video.twimg.com/amplify_video/{video_id}/vid/avc1/1920x1080/v1080.mp4?tag=29"
    return {
        "id": video_id,
        "url": top if with_mp4 else f"https://video.twimg.com/amplify_video/{video_id}/pl/list.m3u8?tag=29",
        "duration": 7.946,
        "width": 1920,
        "height": 1080,
        "format": "video/mp4" if with_mp4 else "application/x-mpegURL",
        "type": "video",
        "formats": formats,
    }


def sample_tweet(**extra):
    tweet = {
        "id": "2135026104419401751",
        "url": "https://x.com/B_seolgi_Daze/status/2135026104419401751",
        "text": "#Lize_live  (롤체 증강: 절정)\n🩸: 절정! 아앙!~💕  https://t.co/abc",
        "created_at": "Mon Dec 21 14:54:24 +0000 2026",
        "author": {"screen_name": "B_seolgi_Daze", "name": "백설기이잉"},
        "media": {"all": [video_media()], "videos": [video_media()]},
    }
    tweet.update(extra)
    return tweet


class UrlTests(unittest.TestCase):
    def test_parse_x_status_url_accepts_x_twitter_and_fx_hosts(self):
        cases = [
            "https://x.com/b_seolgi_daze/status/2135026104419401751/video/1?a=NSeceESaIcKa6jYTu7o&s=46",
            "https://twitter.com/b_seolgi_daze/status/2135026104419401751",
            "https://mobile.x.com/b_seolgi_daze/status/2135026104419401751?s=20",
            "https://www.fxtwitter.com/b_seolgi_daze/status/2135026104419401751",
            "https://vxtwitter.com/b_seolgi_daze/status/2135026104419401751",
            "x.com/b_seolgi_daze/status/2135026104419401751",
        ]
        for raw in cases:
            parsed = save_video.parse_x_status_url(raw)
            self.assertIsNotNone(parsed, raw)
            self.assertEqual(parsed["id"], "2135026104419401751", raw)
            self.assertEqual(parsed["url"], "https://x.com/b_seolgi_daze/status/2135026104419401751", raw)
        pure = save_video.parse_x_status_url("2135026104419401751")
        self.assertEqual(pure, {"username": "", "id": "2135026104419401751", "url": "https://x.com/i/status/2135026104419401751"})

    def test_parse_x_status_url_handles_i_web_status(self):
        parsed = save_video.parse_x_status_url("https://x.com/i/web/status/1234567890")
        self.assertEqual(parsed, {"username": "", "id": "1234567890", "url": "https://x.com/i/status/1234567890"})

    def test_parse_x_status_url_rejects_everything_else(self):
        for raw in [
            "",
            "https://example.com/user/status/1234567890",
            "https://x.com/user",
            "https://x.com/user/status/abc",
            "https://x.com/user/status/",
            "not a url",
        ]:
            self.assertIsNone(save_video.parse_x_status_url(raw), raw)


class MediaTests(unittest.TestCase):
    def test_pick_best_mp4_chooses_highest_bitrate(self):
        source = save_video.pick_best_mp4(video_media())
        self.assertEqual(source["kind"], "mp4")
        self.assertEqual(source["height"], 1080)
        self.assertTrue(source["url"].endswith("/1920x1080/v1080.mp4?tag=29"))

    def test_pick_best_mp4_falls_back_to_hls(self):
        media = video_media(with_mp4=False)
        media["formats"] = [f for f in media["formats"] if f["container"] == "m3u8"]
        source = save_video.pick_best_mp4(media)
        self.assertEqual(source["kind"], "hls")
        self.assertIn(".m3u8", source["url"])
        self.assertEqual(source["height"], 1080)

    def test_pick_best_mp4_none_for_photo(self):
        photo = {"id": "1", "url": "https://pbs.twimg.com/media/x.jpg", "type": "photo", "format": "image/jpeg"}
        self.assertIsNone(save_video.pick_best_mp4(photo))

    def test_collect_videos_filters_photos_and_keeps_multiple_videos_and_gifs(self):
        gif = video_media("111")
        gif["type"] = "gif"
        photo = {"id": "9", "url": "https://pbs.twimg.com/media/x.jpg", "type": "photo"}
        second = video_media("222")
        tweet = {"media": {"all": [photo, video_media("333"), gif, second]}}
        found = save_video.collect_videos(tweet)
        self.assertEqual(len(found), 3)
        self.assertTrue(all(item["source"]["kind"] == "mp4" for item in found))

    def test_collect_videos_returns_empty_without_media(self):
        self.assertEqual(save_video.collect_videos({"media": {"all": []}}), [])
        self.assertEqual(save_video.collect_videos({}), [])


class FilenameTests(unittest.TestCase):
    def test_kst_date_converts_utc_to_kst(self):
        self.assertEqual(save_video.kst_date("Mon Dec 21 14:54:24 +0000 2026"), "2026-12-21")
        self.assertEqual(save_video.kst_date("Mon Dec 21 15:30:00 +0000 2026"), "2026-12-22")

    def test_tweet_snippet_cleans_urls_and_whitespace(self):
        snippet = save_video.tweet_snippet("  #Lize_live\n(롤체 증강: 절정)  https://t.co/abc  ")
        self.assertEqual(snippet, "#Lize_live (롤체 증강 절정)")
        self.assertEqual(len(save_video.tweet_snippet("가" * 200)), save_video.MAX_SNIPPET)

    def test_build_filenames_auto_and_custom(self):
        tweet = sample_tweet()
        auto = save_video.build_filenames(tweet, 1)
        self.assertEqual(len(auto), 1)
        self.assertTrue(auto[0].startswith("@B_seolgi_Daze 2026-12-21 "))
        self.assertTrue(auto[0].endswith(".mp4"))
        self.assertNotIn("https://", auto[0])

        self.assertEqual(save_video.build_filenames(tweet, 1, custom_name="리제 클립"), ["리제 클립.mp4"])
        self.assertEqual(save_video.build_filenames(tweet, 1, custom_name="리제 클립.mp4"), ["리제 클립.mp4"])
        self.assertEqual(
            save_video.build_filenames(tweet, 2, custom_name="리제 클립"),
            ["리제 클립 1.mp4", "리제 클립 2.mp4"],
        )
        self.assertEqual(save_video.build_filenames(tweet, 1, custom_name='a/b:c*?"<>|d'), ["a b c d.mp4"])

        empty_text = sample_tweet(text="", media={"all": [video_media(), video_media("2")]})
        names = save_video.build_filenames(empty_text, 2)
        self.assertEqual(len(names), 2)
        self.assertTrue(names[0].startswith("@B_seolgi_Daze 2026-12-21 2135026104419401751 1"))
        self.assertTrue(names[1].endswith(" 2.mp4"))

    def test_normalize_folder_name(self):
        self.assertEqual(save_video.normalize_folder_name(""), "X")
        self.assertEqual(save_video.normalize_folder_name("   "), "X")
        self.assertEqual(save_video.normalize_folder_name("  X  "), "X")
        self.assertEqual(save_video.normalize_folder_name("리제/영상"), "리제 영상")


class DmTests(unittest.TestCase):
    def test_build_dm_payload_has_links_quality_size_and_folder(self):
        payload = save_video.build_dm_payload(
            {
                "screen_name": "B_seolgi_Daze",
                "tweet_url": "https://x.com/B_seolgi_Daze/status/2135026104419401751",
                "results": [
                    {
                        "name": "아카네 리제 X B_seolgi_Daze 2026-12-21.mp4",
                        "link": "https://drive.google.com/file/d/f1/view",
                        "size": 4837536,
                        "quality": "1080p",
                    }
                ],
                "drive_email": "yongjiarc@gmail.com",
                "folder_name": "X",
                "folder_link": "https://drive.google.com/drive/folders/foldX",
                "failed": [],
            }
        )
        embed = payload["embeds"][0]
        self.assertIn("@B_seolgi_Daze", embed["title"])
        self.assertIn("https://x.com/B_seolgi_Daze/status/2135026104419401751", embed["description"])
        self.assertIn("yongjiarc@gmail.com", embed["description"])
        self.assertIn("[X 폴더](https://drive.google.com/drive/folders/foldX)", embed["description"])
        self.assertIn("[아카네 리제 X B_seolgi_Daze 2026-12-21.mp4](https://drive.google.com/file/d/f1/view)", embed["description"])
        self.assertIn("1080p · 4.6MB", embed["description"])
        self.assertEqual(embed["url"], "https://drive.google.com/file/d/f1/view")
        self.assertEqual(payload["allowed_mentions"], {"parse": []})

    def test_build_error_payload(self):
        payload = save_video.build_error_payload("https://x.com/a/status/123456", "게시물에 영상이 없어요")
        embed = payload["embeds"][0]
        self.assertIn("실패", embed["title"])
        self.assertIn("영상이 없어요", embed["description"])
        self.assertEqual(embed["url"], "https://x.com/a/status/123456")


class DownloadTests(unittest.TestCase):
    def test_download_file_streams_chunks(self):
        class Resp:
            status = 200

            def __init__(self):
                self.chunks = [b"abc", b"def", b""]

            def read(self, n):
                return self.chunks.pop(0)

            def close(self):
                pass

        seen = []
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "a.mp4")

            def opener(req, timeout=0):
                seen.append((req.full_url, timeout))
                return Resp()

            size = save_video.download_file("https://video.twimg.com/a.mp4", dest, opener=opener)
            self.assertEqual(size, 6)
            self.assertEqual(Path(dest).read_bytes(), b"abcdef")
            self.assertEqual(seen[0][0], "https://video.twimg.com/a.mp4")

    def test_hls_to_mp4_falls_back_to_reencode(self):
        calls = []

        def runner(cmd, capture_output=True):
            calls.append(cmd)
            dest = cmd[-1]
            if len(calls) == 1:
                return subprocess.CompletedProcess(cmd, 1)
            Path(dest).write_bytes(b"x" * 100)
            return subprocess.CompletedProcess(cmd, 0)

        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "o.mp4")
            save_video.hls_to_mp4("https://video.twimg.com/a.m3u8", dest, runner=runner)
            self.assertEqual(len(calls), 2)
            self.assertIn("copy", calls[0])
            self.assertIn("libx264", calls[1])

    def test_download_media_dispatches_by_kind(self):
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "o.mp4")
            got = []
            save_video.download_media(
                {"kind": "mp4", "url": "https://x/a.mp4"},
                dest,
                downloader=lambda url, path: got.append(url) or (Path(path).write_bytes(b"1") or 1),
            )
            self.assertEqual(got, ["https://x/a.mp4"])

            def runner(cmd, capture_output=True):
                Path(cmd[-1]).write_bytes(b"22")
                return subprocess.CompletedProcess(cmd, 0)

            size = save_video.download_media(
                {"kind": "hls", "url": "https://x/a.m3u8"},
                dest,
                runner=runner,
            )
            self.assertEqual(size, 2)


class RunFlowTests(unittest.TestCase):
    def _env(self, **extra):
        base = {
            "URL": "https://x.com/b_seolgi_daze/status/2135026104419401751/video/1?s=46",
            "FILE_NAME": "",
            "FOLDER": "",
            "DISCORD_USER_ID": "940763046463291472",
            "DISCORD_BOT_TOKEN": "bot-token",
            "GOOGLE_CLIENT_ID": "cid",
            "GOOGLE_CLIENT_SECRET": "sec",
            "GOOGLE_DRIVE_REFRESH_TOKEN": "r1",
            "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP": "r2",
        }
        base.update(extra)
        return base

    def _drive_http(self, calls, quota_free=15 * 1024**3, folder_id="foldX"):
        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append({"url": url, "method": method, "headers": dict(headers or {}), "data": data})
            if "about?" in url:
                return 200, json.dumps(
                    {
                        "storageQuota": {"limit": str(15 * 1024**3), "usage": "0"},
                        "user": {"emailAddress": "yongjiarc@gmail.com"},
                    }
                ).encode(), {}
            if method == "GET" and "/files?q=" in url:
                return 200, json.dumps({"files": [{"id": folder_id, "name": "X"}]}).encode(), {}
            if "uploadType=resumable" in url:
                return 200, b"", {"Location": "https://upload.example/s1"}
            if url == "https://upload.example/s1":
                name = json.loads(calls[-2]["data"].decode())["name"] if calls and calls[-2].get("data") else "x.mp4"
                body = json.dumps(
                    {
                        "id": "f1",
                        "name": name,
                        "webViewLink": "https://drive.google.com/file/d/f1/view",
                        "size": "4096",
                    }
                ).encode()
                return 200, body, {}
            return 500, b"", {}

        return fake_http

    def test_run_end_to_end_uploads_to_root_x_folder_and_sends_dm(self):
        calls = []
        dm_calls = []

        def downloader(url, dest):
            self.assertIn("1920x1080", url)
            Path(dest).write_bytes(b"v" * 4096)
            return 4096

        def dm_sender(token, user_id, payload):
            dm_calls.append((token, user_id, payload))
            return True

        env_obj = self._env()
        with mock.patch.object(save_video, "fetch_tweet", return_value=sample_tweet()):
            out = save_video.run(
                env_obj,
                http=self._drive_http(calls),
                token_getter=lambda cid, sec, refresh, http=None: "tok-primary",
                quota_getter=lambda token, http=None: {
                    "email": "yongjiarc@gmail.com",
                    "limit": 15 * 1024**3,
                    "usage": 0,
                    "free": 15 * 1024**3,
                },
                dm_sender=dm_sender,
                downloader=downloader,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 1)
        self.assertEqual(out["folder_link"], "https://drive.google.com/drive/folders/foldX")
        self.assertEqual(len(dm_calls), 1)
        payload = dm_calls[0][2]
        desc = payload["embeds"][0]["description"]
        self.assertIn("yongjiarc@gmail.com", desc)
        self.assertIn("https://drive.google.com/drive/folders/foldX", desc)
        self.assertIn("drive.google.com/file/d/f1/view", desc)
        self.assertIn("1080p", desc)
        self.assertIn("4KB", desc)

        folder_queries = [urllib.parse.unquote(c["url"]) for c in calls if c["method"] == "GET" and "/files?q=" in c["url"]]
        self.assertEqual(len(folder_queries), 1)
        self.assertIn("name = 'X'", folder_queries[0])
        self.assertIn("'root' in parents", folder_queries[0])
        upload_meta = [json.loads(c["data"].decode()) for c in calls if "uploadType=resumable" in c["url"]]
        self.assertEqual(upload_meta[0]["parents"], ["foldX"])
        self.assertTrue(upload_meta[0]["name"].startswith("@B_seolgi_Daze 2026-12-21 "))
        self.assertTrue(upload_meta[0]["name"].endswith(".mp4"))

    def test_run_uses_custom_name_and_folder_and_backup_drive(self):
        calls = []
        dm_calls = []
        tokens = []

        def token_getter(cid, sec, refresh, http=None):
            tokens.append(refresh)
            return {"r1": "tok-primary", "r2": "tok-backup"}.get(refresh)

        def quota_getter(token, http=None):
            if token == "tok-primary":
                return {"email": "yongjiarc@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 0}
            return {"email": "tabilove.0907.bboong@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3}

        env_obj = self._env(FILE_NAME="리제 클립", FOLDER="리제")
        with mock.patch.object(save_video, "fetch_tweet", return_value=sample_tweet()):
            out = save_video.run(
                env_obj,
                http=self._drive_http(calls, folder_id="foldR"),
                token_getter=token_getter,
                quota_getter=quota_getter,
                dm_sender=lambda token, uid, payload: dm_calls.append(payload) or True,
                downloader=lambda url, dest: Path(dest).write_bytes(b"v" * 4096) or 4096,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(tokens, ["r1", "r2"])
        desc = dm_calls[0]["embeds"][0]["description"]
        self.assertIn("tabilove.0907.bboong@gmail.com", desc)
        self.assertIn("[리제 폴더](https://drive.google.com/drive/folders/foldR)", desc)
        self.assertIn("[리제 클립.mp4]", desc)
        folder_queries = [urllib.parse.unquote(c["url"]) for c in calls if c["method"] == "GET" and "/files?q=" in c["url"]]
        self.assertIn("name = '리제'", folder_queries[0])
        self.assertIn("'root' in parents", folder_queries[0])

    def test_run_multiple_videos_numbered(self):
        calls = []
        tweet = sample_tweet(media={"all": [video_media("111"), video_media("222")]})
        uploads = []
        with mock.patch.object(save_video, "fetch_tweet", return_value=tweet):
            out = save_video.run(
                self._env(FILE_NAME="",
                          ),
                http=self._drive_http(calls),
                token_getter=lambda cid, sec, refresh, http=None: "tok-primary",
                quota_getter=lambda token, http=None: {
                    "email": "yongjiarc@gmail.com",
                    "limit": 15 * 1024**3,
                    "usage": 0,
                    "free": 15 * 1024**3,
                },
                dm_sender=lambda token, uid, payload: True,
                downloader=lambda url, dest: Path(dest).write_bytes(b"v" * 1024) or 1024,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 2)
        for c in calls:
            if "uploadType=resumable" in c["url"]:
                uploads.append(json.loads(c["data"].decode())["name"])
        self.assertEqual(len(uploads), 2)
        self.assertTrue(uploads[0].endswith(" 1.mp4"))
        self.assertTrue(uploads[1].endswith(" 2.mp4"))

    def test_run_dry_run_downloads_only(self):
        calls = []
        dm_calls = []
        with mock.patch.object(save_video, "fetch_tweet", return_value=sample_tweet()):
            out = save_video.run(
                self._env(DRY_RUN="1"),
                http=lambda *a, **k: calls.append(a) or (500, b"", {}),
                token_getter=lambda *a, **k: self.fail("토큰을 부르면 안 돼요"),
                quota_getter=lambda *a, **k: self.fail("용량을 부르면 안 돼요"),
                dm_sender=lambda *a, **k: dm_calls.append(a) or True,
                downloader=lambda url, dest: Path(dest).write_bytes(b"v" * 2048) or 2048,
            )
        self.assertTrue(out["ok"])
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["folder"], "X")
        self.assertEqual(out["downloaded"][0]["quality"], "1080p")
        self.assertEqual(calls, [])
        self.assertEqual(dm_calls, [])

    def test_run_rejects_photo_only_post_and_bad_url(self):
        photo_tweet = sample_tweet(media={"all": [{"type": "photo", "url": "https://pbs.twimg.com/a.jpg"}]})
        with mock.patch.object(save_video, "fetch_tweet", return_value=photo_tweet):
            with self.assertRaises(save_video.SaveVideoError) as ctx:
                save_video.run(self._env(), http=lambda *a, **k: (500, b"", {}))
        self.assertIn("영상", str(ctx.exception))

        with self.assertRaises(save_video.SaveVideoError):
            save_video.run(self._env(URL="https://example.com/a"), http=lambda *a, **k: (500, b"", {}))

    def test_fetch_tweet_reads_fxtwitter_and_errors(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append(url)
            return 200, json.dumps({"code": 200, "tweet": sample_tweet()}).encode(), {}

        target = {"username": "b_seolgi_daze", "id": "2135026104419401751"}
        tweet = save_video.fetch_tweet(target, http=fake_http)
        self.assertEqual(tweet["id"], "2135026104419401751")
        self.assertEqual(calls[0], "https://api.fxtwitter.com/b_seolgi_daze/status/2135026104419401751")

        with self.assertRaises(save_video.SaveVideoError) as ctx:
            save_video.fetch_tweet(target, http=lambda *a, **k: (404, b"{}", {}))
        self.assertIn("찾지 못했어요", str(ctx.exception))

        save_video.fetch_tweet({"username": "", "id": "1234567890"}, http=fake_http)
        self.assertEqual(calls[-1], "https://api.fxtwitter.com/status/1234567890")
