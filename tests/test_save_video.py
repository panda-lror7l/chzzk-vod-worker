import json
import os
import shutil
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


# ---------------------------------------------------------------- 플랫폼 확장 (치지직·유튜브·인스타그램)

SAMPLE_CLIP_UID = "LeqAmSuEQy"
SAMPLE_VIDEO_ID = "9EED5EEEFE2C8C7DC9E1F48A7A9A5CCDE677"
SAMPLE_IN_KEY = "V124ace12b60b2aa91aba68dbdc86cd6d123938577f555662b807e8000895b5f0a92e68dbdc86cd6d1239"


def sample_clip_content(**extra):
    content = {
        "contentType": "CLIP",
        "contentId": SAMPLE_CLIP_UID,
        "videoId": SAMPLE_VIDEO_ID,
        "vodStatus": "ABR_HLS",
        "contentTitle": "독카이저 만세!",
        "adult": False,
        "inKey": SAMPLE_IN_KEY,
        "userAdultStatus": "NOT_LOGIN_USER",
        "ownerChannel": {"channelId": "b68af124ae2f1743a1dcbf5e2ab41e0b", "channelName": "독케익"},
    }
    content.update(extra)
    return content


def sample_playback(heights=(720,), with_mp4=True, with_hls=True):
    reps_mp4 = []
    reps_hls = []
    for h in heights:
        w = int(h * 16 / 9)
        if with_mp4:
            reps_mp4.append(
                {
                    "id": f"PD_{h}P",
                    "width": w,
                    "height": h,
                    "mimeType": "video/mp4",
                    "codecs": "avc1.4d401f,mp4a.40.2",
                    "baseURL": [{"value": f"https://a02-g-smp-vod.akamaized.net/glive-clip/c/read/v2/VOD_ALPHA/glive-clip/{SAMPLE_VIDEO_ID}/pd/{h}p.mp4"}],
                    "otherAttributes": {},
                }
            )
        if with_hls:
            reps_hls.append(
                {
                    "id": f"hls-{h}",
                    "width": w,
                    "height": h,
                    "mimeType": None,
                    "codecs": "avc1.4d401f,mp4a.40.2",
                    "baseURL": [{"value": "https://a02-g-smp-vod.akamaized.net/glive-clip/ignored"}],
                    "otherAttributes": {"m3u": f"https://a02-g-smp-vod.akamaized.net/glive-clip/{h}p.m3u8?hdnts=abc"},
                }
            )
    sets = []
    if reps_mp4:
        sets.append({"mimeType": "video/mp4", "representation": reps_mp4})
    if reps_hls:
        sets.append({"mimeType": "video/mp2t", "representation": reps_hls})
    return {"period": [{"adaptationSet": sets}], "mediaPresentationDuration": "PT28.010S"}


class PlatformUrlTests(unittest.TestCase):
    def test_parse_chzzk_clip_url(self):
        cases = [
            ("https://chzzk.naver.com/clips/LeqAmSuEQy", "LeqAmSuEQy"),
            ("https://chzzk.naver.com/clips/vDHdB5Jfl1?foo=1&bar=2", "vDHdB5Jfl1"),
            ("https://www.chzzk.naver.com/clips/1niF8oNcXt/", "1niF8oNcXt"),
            ("chzzk.naver.com/clips/AbCd_1234-xyz", "AbCd_1234-xyz"),
        ]
        for raw, uid in cases:
            self.assertEqual(
                save_video.parse_chzzk_clip_url(raw),
                {"clip_uid": uid, "url": f"https://chzzk.naver.com/clips/{uid}"},
                raw,
            )
        for raw in ["", "https://chzzk.naver.com/video/16614495", "https://chzzk.naver.com/clips/", "https://chzzk.naver.com/clips/ab", "https://example.com/clips/LeqAmSuEQy"]:
            self.assertIsNone(save_video.parse_chzzk_clip_url(raw), raw)

    def test_parse_youtube_url(self):
        vid = "dQw4w9WgXcQ"
        cases = [
            (f"https://www.youtube.com/watch?v={vid}", "watch", f"https://www.youtube.com/watch?v={vid}"),
            (f"https://youtube.com/watch?v={vid}&t=10s&list=PL123", "watch", f"https://www.youtube.com/watch?v={vid}"),
            (f"https://m.youtube.com/watch?v={vid}&feature=share", "watch", f"https://www.youtube.com/watch?v={vid}"),
            (f"https://youtu.be/{vid}?si=abcd", "watch", f"https://www.youtube.com/watch?v={vid}"),
            (f"https://www.youtube.com/shorts/{vid}?feature=share", "shorts", f"https://www.youtube.com/shorts/{vid}"),
            (f"https://m.youtube.com/shorts/{vid}", "shorts", f"https://www.youtube.com/shorts/{vid}"),
            (f"youtube.com/watch?v={vid}", "watch", f"https://www.youtube.com/watch?v={vid}"),
        ]
        for raw, kind, url in cases:
            self.assertEqual(save_video.parse_youtube_url(raw), {"id": vid, "kind": kind, "url": url}, raw)
        for raw in ["", "https://www.youtube.com/", "https://www.youtube.com/@channel", "https://www.youtube.com/watch?v=short", "https://youtu.be/", "https://example.com/watch?v=dQw4w9WgXcQ"]:
            self.assertIsNone(save_video.parse_youtube_url(raw), raw)

    def test_parse_instagram_url(self):
        code = "DUa5b_BDmmD"
        for raw in [
            f"https://www.instagram.com/reel/{code}/",
            f"https://www.instagram.com/reel/{code}?igsh=abc",
            f"https://instagram.com/reels/{code}/",
            f"https://m.instagram.com/reel/{code}/",
        ]:
            self.assertEqual(
                save_video.parse_instagram_url(raw),
                {"shortcode": code, "kind": "reel", "url": f"https://www.instagram.com/reel/{code}/"},
                raw,
            )
        self.assertEqual(
            save_video.parse_instagram_url("https://www.instagram.com/p/DaI91choaNb/?img_index=1"),
            {"shortcode": "DaI91choaNb", "kind": "p", "url": "https://www.instagram.com/p/DaI91choaNb/"},
        )
        for raw in ["", "https://www.instagram.com/", "https://www.instagram.com/nasa/", "https://www.instagram.com/stories/nasa/123/", "https://www.instagram.com/reel/abc/", "https://example.com/reel/DUa5b_BDmmD/"]:
            self.assertIsNone(save_video.parse_instagram_url(raw), raw)

    def test_detect_and_resolve_platform(self):
        self.assertEqual(save_video.detect_platform("https://chzzk.naver.com/clips/LeqAmSuEQy"), "chzzk")
        self.assertEqual(save_video.detect_platform("https://youtu.be/dQw4w9WgXcQ"), "youtube")
        self.assertEqual(save_video.detect_platform("https://www.instagram.com/reel/DUa5b_BDmmD/"), "instagram")
        self.assertEqual(save_video.detect_platform("https://x.com/a/status/1234567890"), "x")
        self.assertEqual(save_video.detect_platform("https://example.com/a"), "")
        self.assertEqual(save_video.resolve_platform("", "https://chzzk.naver.com/clips/LeqAmSuEQy"), "chzzk")
        self.assertEqual(save_video.resolve_platform("", "unknown"), "x")
        self.assertEqual(save_video.resolve_platform(" YouTube ", "https://youtu.be/dQw4w9WgXcQ"), "youtube")
        with self.assertRaises(save_video.SaveVideoError):
            save_video.resolve_platform("tiktok", "https://example.com/a")

    def test_platform_folder_defaults(self):
        self.assertEqual(save_video.normalize_folder_name(""), "X")
        self.assertEqual(save_video.normalize_folder_name("", default=save_video.PLATFORMS["chzzk"]["folder"]), "치지직 클립")
        self.assertEqual(save_video.normalize_folder_name("", default=save_video.PLATFORMS["youtube"]["folder"]), "YouTube")
        self.assertEqual(save_video.normalize_folder_name("", default=save_video.PLATFORMS["instagram"]["folder"]), "Instagram")
        self.assertEqual(save_video.normalize_folder_name("  리제  "), "리제")


class ChzzkTests(unittest.TestCase):
    def test_pick_chzzk_source_prefers_highest_mp4_then_hls(self):
        source = save_video.pick_chzzk_source(sample_playback(heights=(720, 1080)))
        self.assertEqual(source["kind"], "mp4")
        self.assertEqual(source["height"], 1080)
        self.assertIn("1080p.mp4", source["url"])

        hls_only = save_video.pick_chzzk_source(sample_playback(heights=(720,), with_mp4=False))
        self.assertEqual(hls_only["kind"], "hls")
        self.assertEqual(hls_only["height"], 720)
        self.assertIn(".m3u8", hls_only["url"])

        self.assertIsNone(save_video.pick_chzzk_source({"period": []}))

    def test_fetch_chzzk_clip_reads_public_api_and_errors(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append((url, dict(headers or {})))
            return 200, json.dumps({"code": 200, "message": None, "content": sample_clip_content()}).encode(), {}

        clip = save_video.fetch_chzzk_clip({"clip_uid": SAMPLE_CLIP_UID}, http=fake_http)
        self.assertEqual(clip["contentTitle"], "독카이저 만세!")
        self.assertEqual(calls[0][0], f"https://api.chzzk.naver.com/service/v1/play-info/clip/{SAMPLE_CLIP_UID}")
        self.assertIn("chzzk.naver.com/clips/", calls[0][1]["Referer"])

        with self.assertRaises(save_video.SaveVideoError) as ctx:
            save_video.fetch_chzzk_clip({"clip_uid": SAMPLE_CLIP_UID}, http=lambda *a, **k: (404, b"{}", {}))
        self.assertIn("찾지 못했어요", str(ctx.exception))

        adult = sample_clip_content(adult=True, userAdultStatus="NOT_LOGIN_USER")
        with self.assertRaises(save_video.SaveVideoError) as ctx:
            save_video.fetch_chzzk_clip(
                {"clip_uid": SAMPLE_CLIP_UID},
                http=lambda *a, **k: (200, json.dumps({"code": 200, "content": adult}).encode(), {}),
            )
        self.assertIn("성인", str(ctx.exception))

    def test_fetch_chzzk_playback_builds_naver_url(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append(url)
            return 200, json.dumps(sample_playback()).encode(), {}

        playback = save_video.fetch_chzzk_playback(sample_clip_content(), http=fake_http)
        self.assertEqual(calls[0], f"https://apis.naver.com/neonplayer/vodplay/v2/playback/{SAMPLE_VIDEO_ID}?key={SAMPLE_IN_KEY}")
        self.assertTrue(playback["period"])
        with self.assertRaises(save_video.SaveVideoError):
            save_video.fetch_chzzk_playback({"videoId": "", "inKey": ""}, http=fake_http)

    def test_build_chzzk_filename(self):
        self.assertEqual(save_video.build_chzzk_filename(sample_clip_content()), "치지직 독케익 독카이저 만세!.mp4")
        self.assertEqual(save_video.build_chzzk_filename(sample_clip_content(), custom_name="내 클립"), "내 클립.mp4")
        self.assertEqual(save_video.build_chzzk_filename(sample_clip_content(), custom_name="내 클립.mp4"), "내 클립.mp4")
        no_channel = sample_clip_content(ownerChannel={}, contentTitle="")
        self.assertEqual(save_video.build_chzzk_filename(no_channel), f"치지직 {SAMPLE_CLIP_UID}.mp4")


class YtdlpTests(unittest.TestCase):
    def _proc(self, code=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(["yt-dlp"], code, stdout.encode() if isinstance(stdout, str) else stdout, stderr.encode() if isinstance(stderr, str) else stderr)

    def test_ytdlp_error_message_classifies_youtube_bot_check_and_instagram(self):
        bot = self._proc(1, stderr="ERROR: [youtube] jNQXAC9IVRw: Sign in to confirm you’re not a bot. This helps protect our community.")
        msg = save_video.ytdlp_error_message(bot, "youtube")
        self.assertIn("봇 확인", msg)
        self.assertIn("유튜브", msg)

        gone = self._proc(1, stderr="ERROR: [youtube] abc: Video unavailable")
        self.assertIn("비공개·삭제·연령 제한", save_video.ytdlp_error_message(gone, "youtube"))

        ig = self._proc(1, stderr="ERROR: [Instagram] C1a2b3c4d5e: Instagram sent an empty media response. Check if this post is accessible in your browser without being logged-in.")
        msg = save_video.ytdlp_error_message(ig, "instagram")
        self.assertIn("인스타그램", msg)
        self.assertIn("로그인", msg)

    def test_probe_ytdlp_parses_json_and_raises_friendly_error(self):
        meta = {"id": "DUa5b_BDmmD", "title": "Video by nasaearth", "description": "See that ice?", "uploader": "NASA Earth", "webpage_url": "https://www.instagram.com/reel/DUa5b_BDmmD/"}
        calls = []

        def runner(cmd, capture_output=False, timeout=None):
            calls.append(cmd)
            return self._proc(0, stdout=json.dumps(meta))

        got = save_video.probe_ytdlp("https://www.instagram.com/reel/DUa5b_BDmmD/", platform="instagram", runner=runner)
        self.assertEqual(got["uploader"], "NASA Earth")
        self.assertEqual(calls[0][1:5], ["-m", "yt_dlp", "-J", "--no-playlist"])

        with self.assertRaises(save_video.SaveVideoError) as ctx:
            save_video.probe_ytdlp(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                platform="youtube",
                runner=lambda cmd, capture_output=False, timeout=None: self._proc(1, stderr="ERROR: [youtube] x: Sign in to confirm you’re not a bot."),
            )
        self.assertIn("봇 확인", str(ctx.exception))

    def test_download_ytdlp_command_and_result(self):
        calls = []

        def runner(cmd, capture_output=False, timeout=None):
            calls.append(cmd)
            template = cmd[cmd.index("-o") + 1]
            path = template.replace("%(ext)s", "mp4")
            Path(path).write_bytes(b"x" * 2048)
            return self._proc(0, stdout=path + "\n")

        with tempfile.TemporaryDirectory() as d, mock.patch.object(save_video, "ffprobe_video_size", return_value=(720, 1280)):
            size, path, height = save_video.download_ytdlp("https://www.instagram.com/reel/DUa5b_BDmmD/", d, "인스타그램 NASA Earth See that ice", platform="instagram", runner=runner)
            self.assertEqual(size, 2048)
            self.assertTrue(path.endswith(".mp4"))
            self.assertEqual(height, 720)
        cmd = calls[0]
        self.assertEqual(cmd[1:3], ["-m", "yt_dlp"])
        self.assertIn("--merge-output-format", cmd)
        self.assertIn("mp4", cmd)
        self.assertEqual(cmd[cmd.index("-S") + 1], "res:1080,ext:mp4:m4a")
        self.assertIn("after_move:filepath", cmd)
        self.assertIn("--remux-video", cmd)

    def test_download_ytdlp_failure_uses_friendly_message(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(save_video.SaveVideoError) as ctx:
                save_video.download_ytdlp(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    d,
                    "x",
                    platform="youtube",
                    runner=lambda cmd, capture_output=False, timeout=None: self._proc(1, stderr="ERROR: [youtube] x: Sign in to confirm you’re not a bot."),
                )
            self.assertIn("봇 확인", str(ctx.exception))

    def test_ytdlp_author_title_and_filename(self):
        yt_meta = {"id": "dQw4w9WgXcQ", "title": "타이틀 예시", "uploader": "채널 이름"}
        author, title = save_video.ytdlp_author_title(yt_meta, "youtube")
        self.assertEqual((author, title), ("채널 이름", "타이틀 예시"))
        self.assertEqual(
            save_video.build_ytdlp_filename(yt_meta, "youtube", {"id": "dQw4w9WgXcQ"}, author=author, title=title),
            "채널 이름 타이틀 예시.mp4",
        )
        ig_meta = {"id": "DUa5b_BDmmD", "title": "Video by nasaearth", "description": "See that ice? That’s sea ice. 🌊", "uploader": "NASA Earth"}
        author, title = save_video.ytdlp_author_title(ig_meta, "instagram")
        self.assertEqual(author, "NASA Earth")
        self.assertTrue(title.startswith("See that ice?"))
        name = save_video.build_ytdlp_filename(ig_meta, "instagram", {"shortcode": "DUa5b_BDmmD"}, author=author, title=title)
        self.assertTrue(name.startswith("인스타그램 NASA Earth See that ice That’s sea ice"))
        self.assertTrue(name.endswith(".mp4"))
        self.assertEqual(
            save_video.build_ytdlp_filename(ig_meta, "instagram", {"shortcode": "DUa5b_BDmmD"}, custom_name="내 릴스", author=author, title=title),
            "내 릴스.mp4",
        )


class PlatformRunFlowTests(unittest.TestCase):
    def _env(self, **extra):
        base = {
            "URL": "",
            "PLATFORM": "",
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

    def _http(self, calls, folder_id="fold1"):
        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append({"url": url, "method": method, "headers": dict(headers or {}), "data": data})
            if "play-info/clip/" in url:
                return 200, json.dumps({"code": 200, "content": sample_clip_content()}).encode(), {}
            if "neonplayer/vodplay" in url:
                return 200, json.dumps(sample_playback()).encode(), {}
            if "about?" in url:
                return 200, json.dumps({"storageQuota": {"limit": str(15 * 1024**3), "usage": "0"}, "user": {"emailAddress": "yongjiarc@gmail.com"}}).encode(), {}
            if method == "GET" and "/files?q=" in url:
                return 200, json.dumps({"files": [{"id": folder_id, "name": "folder"}]}).encode(), {}
            if "uploadType=resumable" in url:
                return 200, b"", {"Location": "https://upload.example/s1"}
            if url == "https://upload.example/s1":
                name = json.loads(calls[-2]["data"].decode())["name"] if calls and calls[-2].get("data") else "x.mp4"
                return 200, json.dumps({"id": "f1", "name": name, "webViewLink": "https://drive.google.com/file/d/f1/view", "size": "4096"}).encode(), {}
            return 500, b"", {}

        return fake_http

    def _drive_kwargs(self, calls, folder_id="fold1"):
        return dict(
            http=self._http(calls, folder_id=folder_id),
            token_getter=lambda cid, sec, refresh, http=None: "tok-primary",
            quota_getter=lambda token, http=None: {"email": "yongjiarc@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3},
        )

    def test_run_chzzk_uploads_to_default_clip_folder_and_dm_has_platform(self):
        calls, dm_calls = [], []
        env_obj = self._env(PLATFORM="chzzk", URL="https://chzzk.naver.com/clips/LeqAmSuEQy?foo=1")
        out = save_video.run(
            env_obj,
            downloader=lambda url, dest: Path(dest).write_bytes(b"v" * 4096) or 4096,
            dm_sender=lambda token, uid, payload: dm_calls.append(payload) or True,
            **self._drive_kwargs(calls, "foldZ"),
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["platform"], "chzzk")
        self.assertEqual(out["uploaded"], 1)
        self.assertEqual(out["folder_link"], "https://drive.google.com/drive/folders/foldZ")
        self.assertEqual(len(dm_calls), 1)
        embed = dm_calls[0]["embeds"][0]
        desc = embed["description"]
        self.assertIn("치지직 클립", embed["title"])
        self.assertIn("**플랫폼** · 치지직 클립", desc)
        self.assertIn("https://chzzk.naver.com/clips/LeqAmSuEQy", desc)
        self.assertIn("[독케익 · 독카이저 만세!](https://chzzk.naver.com/clips/LeqAmSuEQy)", desc)
        self.assertIn("[치지직 클립 폴더](https://drive.google.com/drive/folders/foldZ)", desc)
        self.assertIn("720p · 4KB", desc)
        folder_queries = [urllib.parse.unquote(c["url"]) for c in calls if c["method"] == "GET" and "/files?q=" in c["url"]]
        self.assertIn("name = '치지직 클립'", folder_queries[0])
        self.assertIn("'root' in parents", folder_queries[0])
        upload_meta = [json.loads(c["data"].decode()) for c in calls if "uploadType=resumable" in c["url"]]
        self.assertEqual(upload_meta[0]["parents"], ["foldZ"])
        self.assertEqual(upload_meta[0]["name"], "치지직 독케익 독카이저 만세!.mp4")

    def test_run_chzzk_dry_run_and_custom_folder(self):
        calls = []
        env_obj = self._env(PLATFORM="chzzk", URL="https://chzzk.naver.com/clips/LeqAmSuEQy", DRY_RUN="1", FOLDER="스텔 클립")
        out = save_video.run(
            env_obj,
            downloader=lambda url, dest: Path(dest).write_bytes(b"v" * 2048) or 2048,
            dm_sender=lambda *a, **k: self.fail("DM 을 부르면 안 돼요"),
            **self._drive_kwargs(calls),
        )
        self.assertTrue(out["ok"])
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["platform"], "chzzk")
        self.assertEqual(out["folder"], "스텔 클립")
        self.assertEqual(out["downloaded"][0]["quality"], "720p")
        self.assertEqual(out["downloaded"][0]["kind"], "mp4")
        self.assertEqual([c for c in calls if "about?" in c["url"]], [])

    def test_run_chzzk_rejects_x_url_with_platform_hint(self):
        with self.assertRaises(save_video.SaveVideoError) as ctx:
            save_video.run(self._env(PLATFORM="chzzk", URL="https://x.com/a/status/1234567890"), http=lambda *a, **k: (500, b"", {}))
        self.assertIn("chzzk.naver.com/clips", str(ctx.exception))

    def test_run_legacy_no_platform_auto_detects_x(self):
        calls = []
        with mock.patch.object(save_video, "fetch_tweet", return_value=sample_tweet()):
            out = save_video.run(
                self._env(URL="https://x.com/b_seolgi_daze/status/2135026104419401751", DRY_RUN="1"),
                http=lambda *a, **k: (500, b"", {}),
                downloader=lambda url, dest: Path(dest).write_bytes(b"v" * 1024) or 1024,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["platform"], "x")
        self.assertEqual(out["folder"], "X")

    def test_run_youtube_uses_ytdlp_and_youtube_folder(self):
        calls, dm_calls = [], []
        meta = {"id": "dQw4w9WgXcQ", "title": "타이틀 예시", "uploader": "채널 이름", "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}
        seen = {}

        def fake_probe(url, platform="", runner=None, timeout=300):
            seen["probe"] = (url, platform)
            return meta

        def fake_download(url, dest_dir, base_name, platform="", runner=None, timeout=3600):
            seen["download"] = (url, base_name, platform)
            path = os.path.join(dest_dir, base_name + ".mp4")
            Path(path).write_bytes(b"v" * 4096)
            return 4096, path, 1080

        env_obj = self._env(PLATFORM="youtube", URL="https://youtu.be/dQw4w9WgXcQ?si=abc")
        with mock.patch.object(save_video, "probe_ytdlp", side_effect=fake_probe), mock.patch.object(save_video, "download_ytdlp", side_effect=fake_download):
            out = save_video.run(
                env_obj,
                dm_sender=lambda token, uid, payload: dm_calls.append(payload) or True,
                **self._drive_kwargs(calls, "foldYT"),
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["platform"], "youtube")
        self.assertEqual(seen["probe"], ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube"))
        self.assertEqual(seen["download"], ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "채널 이름 타이틀 예시", "youtube"))
        desc = dm_calls[0]["embeds"][0]["description"]
        self.assertIn("**플랫폼** · 유튜브", desc)
        self.assertIn("**원본** · [채널 이름 · 타이틀 예시](https://www.youtube.com/watch?v=dQw4w9WgXcQ)", desc)
        self.assertIn("[채널 이름 타이틀 예시.mp4]", desc)
        self.assertIn("1080p · 4KB", desc)
        folder_queries = [urllib.parse.unquote(c["url"]) for c in calls if c["method"] == "GET" and "/files?q=" in c["url"]]
        self.assertIn("name = 'YouTube'", folder_queries[0])

    def test_run_instagram_uses_ytdlp_and_instagram_folder(self):
        calls, dm_calls = [], []
        meta = {
            "id": "DUa5b_BDmmD",
            "title": "Video by nasaearth",
            "description": "See that ice? That’s sea ice.",
            "uploader": "NASA Earth",
            "webpage_url": "https://www.instagram.com/reel/DUa5b_BDmmD/",
        }
        seen = {}

        def fake_download(url, dest_dir, base_name, platform="", runner=None, timeout=3600):
            seen["download"] = (url, base_name, platform)
            path = os.path.join(dest_dir, base_name + ".mp4")
            Path(path).write_bytes(b"v" * 2048)
            return 2048, path, 720

        env_obj = self._env(PLATFORM="instagram", URL="https://www.instagram.com/reels/DUa5b_BDmmD?igsh=abc")
        with mock.patch.object(save_video, "probe_ytdlp", return_value=meta), mock.patch.object(save_video, "download_ytdlp", side_effect=fake_download):
            out = save_video.run(
                env_obj,
                dm_sender=lambda token, uid, payload: dm_calls.append(payload) or True,
                **self._drive_kwargs(calls, "foldIG"),
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["platform"], "instagram")
        self.assertEqual(seen["download"][0], "https://www.instagram.com/reel/DUa5b_BDmmD/")
        self.assertEqual(seen["download"][2], "instagram")
        self.assertTrue(seen["download"][1].startswith("인스타그램 NASA Earth See that ice That’s sea ice"))
        desc = dm_calls[0]["embeds"][0]["description"]
        self.assertIn("**플랫폼** · 인스타그램", desc)
        self.assertIn("720p · 2KB", desc)
        folder_queries = [urllib.parse.unquote(c["url"]) for c in calls if c["method"] == "GET" and "/files?q=" in c["url"]]
        self.assertIn("name = 'Instagram'", folder_queries[0])

    def test_dm_and_error_payload_include_platform_name(self):
        payload = save_video.build_dm_payload(
            {
                "platform": "chzzk",
                "author": "독케익",
                "title": "독카이저 만세!",
                "source_url": "https://chzzk.naver.com/clips/LeqAmSuEQy",
                "results": [{"name": "a.mp4", "link": "https://drive.google.com/file/d/1/view", "size": 4096, "quality": "720p"}],
                "drive_email": "yongjiarc@gmail.com",
                "folder_name": "치지직 클립",
                "folder_link": "https://drive.google.com/drive/folders/foldZ",
                "failed": [],
            }
        )
        embed = payload["embeds"][0]
        self.assertIn("치지직 클립", embed["title"])
        self.assertIn("**플랫폼** · 치지직 클립", embed["description"])
        err = save_video.build_error_payload("https://www.youtube.com/shorts/dQw4w9WgXcQ", "유튜브가 봇 확인을 요구해요", platform="youtube")
        self.assertIn("실패", err["embeds"][0]["title"])
        self.assertIn("유튜브", err["embeds"][0]["title"])
        self.assertIn("봇 확인", err["embeds"][0]["description"])


# ---------------------------------------------------------------- 아이폰 호환 H.264


def _mp4_box(name, payload=b""):
    return (8 + len(payload)).to_bytes(4, "big") + name + payload


def _faststart_mp4(non_faststart=False):
    ftyp = _mp4_box(b"ftyp", b"isom\x00\x00\x02\x00")
    moov = _mp4_box(b"moov", b"m" * 16)
    mdat = _mp4_box(b"mdat", b"d" * 64)
    return ftyp + (mdat + moov if non_faststart else moov + mdat)


def _ffprobe_json(codec="h264", pix_fmt="yuv420p", audio="aac", has_audio=True):
    streams = [{"codec_type": "video", "codec_name": codec, "pix_fmt": pix_fmt}]
    if has_audio:
        streams.append({"codec_type": "audio", "codec_name": audio})
    return json.dumps({"streams": streams}).encode()


class IphoneH264Tests(unittest.TestCase):
    def test_probe_codecs_reads_video_audio_and_pix_fmt(self):
        seen = []

        def runner(cmd, capture_output=True, timeout=None):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json("vp9", "yuv420p10le", "opus"), stderr=b"")

        info = save_video.probe_codecs("a.mp4", runner=runner)
        self.assertEqual(info, {"video": "vp9", "pix_fmt": "yuv420p10le", "audio": "opus", "has_audio": True})
        self.assertEqual(seen[0][0], "ffprobe")
        self.assertIn("-show_entries", seen[0])
        self.assertIn("stream=codec_type,codec_name,pix_fmt", seen[0])

        fail = lambda cmd, capture_output=True, timeout=None: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"bad")
        self.assertIsNone(save_video.probe_codecs("a.mp4", runner=fail))
        self.assertIsNone(save_video.probe_codecs("a.mp4", runner=lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("ffprobe"))))

    def test_keeps_h264_yuv420p_aac_with_faststart_without_reencoding(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            self.assertEqual(cmd[0], "ffprobe")
            return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json(), stderr=b"")

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "v.mp4")
            Path(path).write_bytes(_faststart_mp4())
            out = save_video.ensure_iphone_h264(path, runner=runner)
        self.assertEqual(out["action"], "kept")
        self.assertEqual(len(calls), 1)  # ffprobe 한 번뿐 — ffmpeg 안 부름

    def test_transcodes_vp9_opus_to_h264_aac(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json("vp9", "yuv420p", "opus"), stderr=b"")
            Path(cmd[-1]).write_bytes(b"converted")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "v.mp4")
            Path(path).write_bytes(b"original-vp9")
            out = save_video.ensure_iphone_h264(path, runner=runner)
            self.assertEqual(Path(path).read_bytes(), b"converted")
            self.assertFalse(os.path.exists(path + ".h264.tmp.mp4"))
        self.assertEqual(out["action"], "transcoded")
        self.assertEqual(out["video"], "vp9")
        ff = calls[1]
        self.assertEqual(ff[0], "ffmpeg")
        for flag, value in (("-c:v", "libx264"), ("-preset", "fast"), ("-crf", "23"), ("-pix_fmt", "yuv420p"), ("-c:a", "aac"), ("-b:a", "128k"), ("-movflags", "+faststart")):
            self.assertIn(flag, ff)
            self.assertEqual(ff[ff.index(flag) + 1], value)
        self.assertIn("-y", ff)
        self.assertIn("-i", ff)

    def test_copies_aac_audio_when_video_needs_transcode(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json("av1", "yuv420p", "aac"), stderr=b"")
            Path(cmd[-1]).write_bytes(b"converted")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "v.mp4")
            Path(path).write_bytes(b"original-av1")
            out = save_video.ensure_iphone_h264(path, runner=runner)
        self.assertEqual(out["action"], "transcoded")
        ff = calls[1]
        self.assertEqual(ff[ff.index("-c:a") + 1], "copy")
        self.assertNotIn("-b:a", ff)

    def test_transcodes_when_pix_fmt_is_not_yuv420p(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json("h264", "yuv444p", "aac"), stderr=b"")
            Path(cmd[-1]).write_bytes(b"converted")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "v.mp4")
            Path(path).write_bytes(b"original")
            out = save_video.ensure_iphone_h264(path, runner=runner)
        self.assertEqual(out["action"], "transcoded")
        ff = calls[1]
        self.assertEqual(ff[ff.index("-c:v") + 1], "libx264")
        self.assertEqual(ff[ff.index("-pix_fmt") + 1], "yuv420p")

    def test_h264_yuv420p_with_non_aac_audio_copies_video_and_converts_audio(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json("h264", "yuv420p", "opus"), stderr=b"")
            Path(cmd[-1]).write_bytes(b"converted")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "v.mp4")
            Path(path).write_bytes(b"original")
            out = save_video.ensure_iphone_h264(path, runner=runner)
        self.assertEqual(out["action"], "audio")
        ff = calls[1]
        self.assertEqual(ff[ff.index("-c:v") + 1], "copy")
        self.assertEqual(ff[ff.index("-c:a") + 1], "aac")
        self.assertEqual(ff[ff.index("-b:a") + 1], "128k")
        self.assertIn("+faststart", ff)

    def test_remuxes_faststart_when_moov_is_after_mdat(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json(), stderr=b"")
            Path(cmd[-1]).write_bytes(_faststart_mp4())
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "v.mp4")
            Path(path).write_bytes(_faststart_mp4(non_faststart=True))
            out = save_video.ensure_iphone_h264(path, runner=runner)
            self.assertEqual(Path(path).read_bytes(), _faststart_mp4())
        self.assertEqual(out["action"], "remuxed")
        ff = calls[1]
        self.assertEqual(ff[0], "ffmpeg")
        self.assertEqual(ff[ff.index("-c") + 1], "copy")
        self.assertNotIn("libx264", ff)
        self.assertIn("+faststart", ff)

    def test_failed_transcode_keeps_original_and_reports_failed(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json("vp9", "yuv420p", "opus"), stderr=b"")
            Path(cmd[-1]).write_bytes(b"")
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"Error: boom")

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "v.mp4")
            Path(path).write_bytes(b"original-vp9")
            out = save_video.ensure_iphone_h264(path, runner=runner)
            self.assertEqual(Path(path).read_bytes(), b"original-vp9")
            self.assertFalse(os.path.exists(path + ".h264.tmp.mp4"))
        self.assertEqual(out["action"], "failed")
        self.assertEqual(out["error"], "Error: boom")

    def test_unknown_bytes_are_left_alone(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "v.mp4")
            Path(path).write_bytes(b"not-a-video")
            out = save_video.ensure_iphone_h264(path)
            self.assertEqual(Path(path).read_bytes(), b"not-a-video")
        self.assertEqual(out["action"], "probe_failed")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg 없음")
    def test_real_ffmpeg_converts_vp9_opus_mp4_to_iphone_h264(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "in.mp4")
            gen = subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=blue:s=64x64:d=1:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-c:v", "libvpx-vp9", "-b:v", "50k", "-c:a", "libopus", "-shortest", src,
                ],
                capture_output=True,
            )
            if gen.returncode != 0:
                self.skipTest("이 환경 ffmpeg 에 vp9/opus 인코더가 없음")
            before = save_video.probe_codecs(src)
            self.assertEqual(before["video"], "vp9")
            out = save_video.ensure_iphone_h264(src)
            self.assertEqual(out["action"], "transcoded")
            after = save_video.probe_codecs(src)
            self.assertEqual(after["video"], "h264")
            self.assertEqual(after["pix_fmt"], "yuv420p")
            self.assertEqual(after["audio"], "aac")
            self.assertTrue(save_video.mp4_has_faststart(src))

    def test_run_dry_run_runs_h264_conversion_and_reports_it(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json("vp9", "yuv420p", "opus"), stderr=b"")
            Path(cmd[-1]).write_bytes(b"x" * 2048)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with mock.patch.object(save_video, "fetch_tweet", return_value=sample_tweet()):
            out = save_video.run(
                {
                    "URL": "https://x.com/b_seolgi_daze/status/2135026104419401751",
                    "DRY_RUN": "1",
                    "DISCORD_USER_ID": "940763046463291472",
                    "DISCORD_BOT_TOKEN": "bot-token",
                },
                http=lambda *a, **k: (500, b"", {}),
                downloader=lambda url, dest: Path(dest).write_bytes(b"v" * 1024) or 1024,
                runner=runner,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["h264"][0]["action"], "transcoded")
        self.assertEqual(out["downloaded"][0]["size"], 2048)
        self.assertEqual([c[0] for c in calls], ["ffprobe", "ffmpeg"])

    def test_run_reports_h264_failure_per_video(self):
        def runner(cmd, capture_output=True, timeout=None):
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=_ffprobe_json("vp9", "yuv420p", "opus"), stderr=b"")
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"encode error")

        with mock.patch.object(save_video, "fetch_tweet", return_value=sample_tweet()):
            out = save_video.run(
                {
                    "URL": "https://x.com/b_seolgi_daze/status/2135026104419401751",
                    "DRY_RUN": "1",
                    "DISCORD_USER_ID": "940763046463291472",
                    "DISCORD_BOT_TOKEN": "bot-token",
                },
                http=lambda *a, **k: (500, b"", {}),
                downloader=lambda url, dest: Path(dest).write_bytes(b"v" * 1024) or 1024,
                runner=runner,
            )
        self.assertFalse(out["ok"])
        self.assertEqual(out["failures"][0].count("아이폰용 H.264"), 1)
