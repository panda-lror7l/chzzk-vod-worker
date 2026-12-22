import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cut  # noqa: E402


def playback_json(mp4_heights=(1080, 720, 144), hls_heights=(1080, 720)):
    def rep(height, base="", m3u=""):
        return {
            "width": int(height * 16 / 9),
            "height": height,
            "baseURL": [{"value": base}] if base else [],
            "otherAttributes": {"m3u": m3u} if m3u else {},
            "any": [{"kind": "qualityId", "value": f"{height}P_1920_8000_192"}],
        }

    return {
        "period": [
            {
                "adaptationSet": [
                    {
                        "mimeType": "video/mp4",
                        "representation": [rep(h, base=f"https://cdn.example/{h}.mp4?sig=1") for h in mp4_heights],
                    },
                    {
                        "mimeType": "video/mp2t",
                        "representation": [rep(h, m3u=f"https://cdn.example/{h}.m3u8?sig=2") for h in hls_heights],
                    },
                    {
                        "mimeType": "audio/mp4",
                        "representation": [{"otherAttributes": {"m3u": "https://cdn.example/audio.m3u8"}, "baseURL": [{"value": "https://cdn.example/audio.m4a"}]}],
                    },
                ]
            }
        ]
    }


class UrlAndFilenameTests(unittest.TestCase):
    def test_fmt_ts_and_duration(self):
        self.assertEqual(cut.fmt_ts(0), "00:00:00")
        self.assertEqual(cut.fmt_ts(3725), "01:02:05")
        self.assertEqual(cut.fmt_duration(600), "10분")
        self.assertEqual(cut.fmt_duration(3720), "1시간 2분")
        self.assertEqual(cut.fmt_duration(0), "0초")

    def test_job_filename_and_range(self):
        last = {"kind": "last10", "start": 3120, "duration": 600}
        self.assertEqual(cut.job_filename("아라하시 타비", "2026-12-21", last), "아라하시 타비 2026-12-21 마지막10분 00-52-00~01-02-00.mp4")
        self.assertEqual(cut.job_range_text(last), "00:52:00 ~ 01:02:00 (마지막 10분)")
        clip = {"kind": "clip", "start": 30, "duration": 120, "pointTime": "00:02:30"}
        self.assertEqual(cut.job_filename("아라하시 타비", "2026-12-21", clip), "아라하시 타비 2026-12-21 클립 00-00-30~00-02-30.mp4")
        self.assertIn("00:02:30 기준 직전 120초", cut.job_range_text(clip))
        self.assertEqual(cut.job_filename('a/b:c*?"<>|', "2026-12-21", clip).count("/"), 0)

    def test_parse_jobs_validates_and_clamps(self):
        jobs = cut.parse_jobs(
            json.dumps(
                [
                    {"kind": "last10", "start": 3120, "duration": 600},
                    {"kind": "clip", "start": 30, "duration": 120, "pointTime": "00:02:30", "label": "장면"},
                    {"kind": "weird", "start": 0, "duration": 0},
                    "bad",
                ]
            ),
            3720,
        )
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[1]["pointTime"], "00:02:30")
        self.assertEqual(jobs[1]["label"], "장면")

        clamped = cut.parse_jobs(json.dumps([{"kind": "clip", "start": 500, "duration": 120}]), 550)
        self.assertEqual(clamped, [{"kind": "clip", "start": 500, "duration": 50}])
        with self.assertRaises(cut.CutError):
            cut.parse_jobs(json.dumps([{"start": 999, "duration": 60}]), 500)

        with self.assertRaises(cut.CutError):
            cut.parse_jobs("not json", 100)
        with self.assertRaises(cut.CutError):
            cut.parse_jobs("[]", 100)
        with self.assertRaises(cut.CutError):
            cut.parse_jobs(json.dumps([{"start": 500, "duration": 60}]), 500)

    def test_parse_jobs_center_split_and_clamp(self):
        jobs = cut.parse_jobs(
            json.dumps(
                [
                    {
                        "kind": "clip",
                        "mode": "center",
                        "pointTime": "00:10:00",
                        "beforeSec": 180,
                        "afterSec": 180,
                        "durationSec": 360,
                        "label": "이름+6분",
                    }
                ]
            ),
            3720,
        )
        self.assertEqual(
            jobs,
            [
                {
                    "kind": "clip",
                    "start": 420,
                    "duration": 360,
                    "mode": "center",
                    "pointSec": 600,
                    "pointTime": "00:10:00",
                    "beforeSec": 180,
                    "afterSec": 180,
                    "durationSec": 360,
                    "label": "이름+6분",
                }
            ],
        )
        # 시점이 영상 앞이라 start 가 0 으로 잘림
        near_start = cut.parse_jobs(
            json.dumps([{"kind": "clip", "mode": "center", "pointSec": 60, "beforeSec": 180, "afterSec": 180, "durationSec": 360}]),
            3720,
        )[0]
        self.assertEqual((near_start["start"], near_start["duration"], near_start["pointTime"]), (0, 240, "00:01:00"))
        # 영상 끝을 넘기면 end = video_duration 으로 잘림
        near_end = cut.parse_jobs(
            json.dumps([{"kind": "clip", "mode": "center", "pointTime": "01:01:40", "beforeSec": 180, "afterSec": 180, "durationSec": 360}]),
            3720,
        )[0]
        self.assertEqual((near_end["start"], near_end["duration"]), (3520, 200))
        # 영상 길이를 모르면 끝을 자르지 않는다
        unknown = cut.parse_jobs(json.dumps([{"kind": "clip", "before_sec": 60, "after_sec": 60, "pointTime": "00:00:30"}]), 0)[0]
        self.assertEqual((unknown["start"], unknown["duration"]), (0, 90))
        # beforeSec/afterSec 없이 mode=center + durationSec 만 있으면 반반
        half = cut.parse_jobs(json.dumps([{"kind": "clip", "mode": "center", "pointSec": 600, "durationSec": 360}]), 3720)[0]
        self.assertEqual((half["beforeSec"], half["afterSec"], half["start"], half["duration"]), (180, 180, 420, 360))
        # 시점이 영상 밖이면 버림
        with self.assertRaises(cut.CutError):
            cut.parse_jobs(json.dumps([{"kind": "clip", "mode": "center", "pointSec": 5000, "beforeSec": 60, "afterSec": 60}]), 1000)

    def test_job_filename_and_range_center(self):
        job = {
            "kind": "clip",
            "start": 420,
            "duration": 360,
            "mode": "center",
            "pointSec": 600,
            "pointTime": "00:10:00",
            "beforeSec": 180,
            "afterSec": 180,
            "durationSec": 360,
        }
        self.assertEqual(cut.job_filename("아라하시 타비", "2026-12-21", job), "아라하시 타비 2026-12-21 클립 6분 00-07-00~00-13-00.mp4")
        self.assertEqual(cut.job_range_text(job), "00:07:00 ~ 00:13:00 (00:10:00 기준 앞 3분 + 뒤 3분 · 총 6분)")
        clipped = {"kind": "clip", "start": 0, "duration": 90, "mode": "center", "pointSec": 30, "pointTime": "00:00:30"}
        self.assertEqual(cut.job_range_text(clipped), "00:00:00 ~ 00:01:30 (00:00:30 기준 앞 30초 + 뒤 1분 · 총 1분 30초)")
        self.assertEqual(cut.parse_timestamp("01:02:03"), 3723)
        self.assertEqual(cut.parse_timestamp("02:03"), 123)
        self.assertEqual(cut.parse_timestamp("45"), 45)
        self.assertIsNone(cut.parse_timestamp("이상함"))


class SourceTests(unittest.TestCase):
    def test_pick_video_sources_picks_highest_mp4_first(self):
        sources = cut.pick_video_sources(playback_json())
        self.assertEqual(sources[0]["kind"], "mp4")
        self.assertEqual(sources[0]["height"], 1080)
        self.assertTrue(sources[0]["url"].startswith("https://cdn.example/1080.mp4"))
        heights = [s["height"] for s in sources]
        self.assertEqual(heights, sorted(heights, reverse=True))
        self.assertEqual([(s["kind"], s["height"]) for s in sources], [("mp4", 1080), ("hls", 1080), ("mp4", 720), ("hls", 720), ("mp4", 144)])

    def test_pick_video_sources_falls_back_to_hls_and_ignores_audio(self):
        sources = cut.pick_video_sources(playback_json(mp4_heights=(), hls_heights=(720, 1080)))
        self.assertEqual([(s["kind"], s["height"]) for s in sources], [("hls", 1080), ("hls", 720)])
        self.assertTrue(all("audio" not in s["url"] for s in sources))

    def test_rewrite_playlist_keeps_query(self):
        m3u = b"#EXTM3U\n#EXTINF:4,\nseg1.ts\n#EXT-X-KEY:METHOD=AES-128,URI=\"key.bin\"\nseg2.ts\n"

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            return 200, m3u, {}

        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "p.m3u8")
            cut.rewrite_playlist("https://cdn.example/hls/vid.m3u8?sig=abc", dest, http=fake_http)
            text = Path(dest).read_text(encoding="utf-8")
        self.assertIn("https://cdn.example/hls/seg1.ts?sig=abc", text)
        self.assertIn('URI="https://cdn.example/hls/key.bin?sig=abc"', text)
        self.assertIn("https://cdn.example/hls/seg2.ts?sig=abc", text)

    def test_ffmpeg_command_mp4_and_hls(self):
        mp4 = cut.ffmpeg_command({"kind": "mp4", "url": "https://cdn.example/v.mp4"}, 30, 120, "/tmp/out.mp4")
        self.assertIn("-ss", mp4)
        self.assertEqual(mp4[mp4.index("-ss") + 1], "30")
        self.assertEqual(mp4[mp4.index("-t") + 1], "120")
        self.assertIn("copy", mp4)
        self.assertIn("-movflags", mp4)
        self.assertEqual(mp4[mp4.index("-map") + 1], "0:v:0")
        hls = cut.ffmpeg_command({"kind": "hls", "url": "https://cdn.example/v.m3u8"}, 0, 60, "/tmp/out.mp4", "/tmp/p.m3u8")
        self.assertIn("file,http,https,tcp,tls,crypto", hls)
        self.assertEqual(hls[hls.index("-i") + 1], "/tmp/p.m3u8")

    def test_ffmpeg_command_disables_hls_extension_picky_only_when_supported(self):
        hls_source = {"kind": "hls", "url": "https://cdn.example/v.m3u8"}
        with mock.patch.object(cut, "_HLS_EXTENSION_PICKY_OPT", True):
            hls = cut.ffmpeg_command(hls_source, 0, 60, "/tmp/out.mp4", "/tmp/p.m3u8")
            self.assertIn("-extension_picky", hls)
            self.assertEqual(hls[hls.index("-extension_picky") + 1], "0")
            self.assertLess(hls.index("-extension_picky"), hls.index("-i"))
            mp4 = cut.ffmpeg_command({"kind": "mp4", "url": "https://cdn.example/v.mp4"}, 0, 60, "/tmp/out.mp4")
            self.assertNotIn("-extension_picky", mp4)
        with mock.patch.object(cut, "_HLS_EXTENSION_PICKY_OPT", False):
            hls = cut.ffmpeg_command(hls_source, 0, 60, "/tmp/out.mp4", "/tmp/p.m3u8")
            self.assertNotIn("-extension_picky", hls)

    def test_live_rewind_playback_becomes_hls_source(self):
        meta = {
            "videoId": "vid",
            "inKey": None,
            "liveRewindPlaybackJson": json.dumps(
                {
                    "media": [
                        {
                            "protocol": "HLS",
                            "path": "https://cdn.example/live_rewind/vod_playlist.m3u8?hdnts=x",
                            "encodingTrack": [
                                {"encodingTrackId": "720p", "videoHeight": 720},
                                {"encodingTrackId": "1080p", "videoHeight": 1080},
                            ],
                        }
                    ]
                }
            ),
        }
        playback = cut.fetch_playback(meta)
        self.assertTrue(playback.get("liveRewind"))
        sources = cut.pick_video_sources(playback)
        self.assertEqual([(s["kind"], s["height"]) for s in sources], [("hls", 1080)])
        self.assertTrue(sources[0]["url"].startswith("https://cdn.example/live_rewind/vod_playlist.m3u8"))

    def test_fetch_playback_raises_not_ready_without_any_playback_info(self):
        with self.assertRaises(cut.PlaybackNotReady):
            cut.fetch_playback({"videoId": "vid", "inKey": None})
        with self.assertRaises(cut.PlaybackNotReady):
            cut.fetch_playback({"videoId": "vid", "liveRewindPlaybackJson": "not json"})

    def test_rewrite_playlist_picks_highest_master_variant(self):
        master = (
            b"#EXTM3U\n"
            b"#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720\nlow/master.m3u8\n"
            b"#EXT-X-STREAM-INF:BANDWIDTH=8000000,RESOLUTION=1920x1080\nhigh/master.m3u8?tok=1\n"
            b"#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360\nmid/master.m3u8\n"
        )
        media = b"#EXTM3U\n#EXTINF:4,\nseg1.m4v\n#EXTINF:4,\nseg2.m4v\n"
        seen = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            seen.append(url)
            if url.startswith("https://cdn.example/master.m3u8"):
                return 200, master, {}
            if url.startswith("https://cdn.example/high/master.m3u8"):
                return 200, media, {}
            return 404, b"", {}

        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "p.m3u8")
            cut.rewrite_playlist("https://cdn.example/master.m3u8?hdnts=abc", dest, http=fake_http)
            text = Path(dest).read_text(encoding="utf-8")
        self.assertIn("https://cdn.example/high/master.m3u8?tok=1", seen)
        self.assertIn("https://cdn.example/high/seg1.m4v?tok=1", text)

    def test_extract_job_falls_back_to_next_source(self):
        with tempfile.TemporaryDirectory() as d:
            attempts = []

            def runner(cmd, **kwargs):
                attempts.append(cmd)
                out = cmd[-1]
                if len(attempts) == 1:
                    return subprocess.CompletedProcess(cmd, 1)
                Path(out).write_bytes(b"x" * 5000)
                return subprocess.CompletedProcess(cmd, 0)

            sources = [
                {"kind": "mp4", "url": "https://cdn.example/1080.mp4", "height": 1080, "quality": "1080P"},
                {"kind": "mp4", "url": "https://cdn.example/720.mp4", "height": 720, "quality": "720P"},
            ]
            job = {"kind": "clip", "start": 10, "duration": 30, "filename": "out.mp4"}
            path, used = cut.extract_job({}, job, d, sources=sources, runner=runner)
            self.assertEqual(used["height"], 720)
            self.assertTrue(path.endswith("out.mp4"))
            self.assertEqual(len(attempts), 2)

            def always_fail(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 1)

            with self.assertRaises(cut.CutError):
                cut.extract_job({}, job, d, sources=sources, runner=always_fail)


class DriveTests(unittest.TestCase):
    def test_pick_drive_account_prefers_primary_then_backup(self):
        env_obj = {
            "GOOGLE_CLIENT_ID": "cid",
            "GOOGLE_CLIENT_SECRET": "sec",
            "GOOGLE_DRIVE_REFRESH_TOKEN": "r1",
            "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP": "r2",
        }
        quotas = {
            "tok-primary": {"email": "yongjiarc@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3},
            "tok-backup": {"email": "tabilove.0907.bboong@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3},
        }

        def token_getter(cid, sec, refresh, http=cut.http_request):
            self.assertEqual((cid, sec), ("cid", "sec"))
            return {"r1": "tok-primary", "r2": "tok-backup"}.get(refresh)

        def quota_getter(token, http=cut.http_request):
            return quotas[token]

        picked = cut.pick_drive_account(env_obj, 500 * 1024**2, token_getter=token_getter, quota_getter=quota_getter)
        self.assertEqual(picked["kind"], "primary")
        self.assertEqual(picked["email"], "yongjiarc@gmail.com")

        quotas["tok-primary"]["free"] = 100 * 1024**2
        picked = cut.pick_drive_account(env_obj, 500 * 1024**2, token_getter=token_getter, quota_getter=quota_getter)
        self.assertEqual(picked["kind"], "backup")
        self.assertEqual(picked["email"], "tabilove.0907.bboong@gmail.com")

        quotas["tok-backup"]["free"] = 0
        with self.assertRaises(cut.CutError) as ctx:
            cut.pick_drive_account(env_obj, 500 * 1024**2, token_getter=token_getter, quota_getter=quota_getter)
        self.assertIn("공간", str(ctx.exception))

    def test_pick_drive_account_uses_backup_when_primary_token_fails(self):
        env_obj = {
            "GOOGLE_CLIENT_ID": "cid",
            "GOOGLE_CLIENT_SECRET": "sec",
            "GOOGLE_DRIVE_REFRESH_TOKEN": "r1",
            "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP": "r2",
        }
        picked = cut.pick_drive_account(
            env_obj,
            10 * 1024**2,
            token_getter=lambda cid, sec, refresh, http=None: "tok-backup" if refresh == "r2" else None,
            quota_getter=lambda token, http=None: {"email": "tabilove.0907.bboong@gmail.com", "limit": 1, "usage": 0, "free": 10 * 1024**3},
        )
        self.assertEqual(picked["kind"], "backup")

    def test_google_access_token_posts_refresh_and_masks(self):
        captured = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            captured.append((url, method, headers, data))
            return 200, json.dumps({"access_token": "ya29.secret-token", "expires_in": 3600}).encode(), {}

        token = cut.google_access_token("cid", "sec", "refresh-1", http=fake_http)
        self.assertEqual(token, "ya29.secret-token")
        url, method, headers, data = captured[0]
        self.assertEqual(url, cut.OAUTH_TOKEN_URL)
        self.assertEqual(method, "POST")
        self.assertIn(b"grant_type=refresh_token", data)
        self.assertIn(b"refresh_token=refresh-1", data)
        self.assertEqual(cut.google_access_token("", "sec", "r", http=fake_http), None)

    def test_drive_quota(self):
        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            self.assertIn("about?", url)
            return 200, json.dumps({"storageQuota": {"limit": "16106127360", "usage": "1073741824"}, "user": {"emailAddress": "yongjiarc@gmail.com"}}).encode(), {}

        q = cut.drive_quota("tok", http=fake_http)
        self.assertEqual(q["email"], "yongjiarc@gmail.com")
        self.assertEqual(q["free"], 16106127360 - 1073741824)

    def test_resumable_upload_chunks(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.mp4"
            f.write_bytes(b"a" * (cut.UPLOAD_CHUNK + 1000))
            calls = []

            def fake_http(url, method="GET", headers=None, data=None, timeout=60):
                calls.append({"url": url, "method": method, "headers": dict(headers or {}), "len": len(data or b"")})
                if method == "POST" and "uploadType=resumable" in url:
                    return 200, b"", {"Location": "https://upload.example/session/1"}
                if method == "PUT":
                    rng = headers.get("Content-Range", "")
                    if rng.startswith("bytes ") and rng.endswith(f"/{f.stat().st_size}") and not rng.endswith(f"-{f.stat().st_size - 1}/{f.stat().st_size}"):
                        return 308, b"", {}
                    return 200, json.dumps({"id": "file123", "name": "a.mp4", "webViewLink": "https://drive.google.com/file/d/file123/view", "size": str(f.stat().st_size)}).encode(), {}
                return 500, b"", {}

            out = cut.upload_file_resumable("tok", str(f), "a.mp4", folder_id="folder9", http=fake_http)
            self.assertEqual(out["id"], "file123")
            self.assertEqual(out["webViewLink"], "https://drive.google.com/file/d/file123/view")
            self.assertEqual(calls[0]["method"], "POST")
            self.assertEqual(calls[0]["headers"]["X-Upload-Content-Length"], str(f.stat().st_size))
            puts = [c for c in calls if c["method"] == "PUT"]
            self.assertEqual(len(puts), 2)
            self.assertTrue(puts[0]["headers"]["Content-Range"].startswith(f"bytes 0-{cut.UPLOAD_CHUNK - 1}/"))
            self.assertTrue(puts[1]["headers"]["Content-Range"].startswith(f"bytes {cut.UPLOAD_CHUNK}-"))

    def test_upload_includes_app_properties(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append((url, method, data))
            if method == "POST" and "uploadType=resumable" in url:
                return 200, b"", {"Location": "https://upload.example/s1"}
            return 200, json.dumps({"id": "f9", "name": "a.mp4", "size": "5", "md5Checksum": "abc"}).encode(), {}

        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.mp4"
            f.write_bytes(b"hello")
            out = cut.upload_file_resumable(
                "tok",
                str(f),
                "a.mp4",
                folder_id="fold1",
                http=fake_http,
                app_properties={"compressed": "true", "original_bytes": "100"},
            )
        meta = json.loads(calls[0][2].decode())
        self.assertEqual(meta["appProperties"], {"compressed": "true", "original_bytes": "100"})
        self.assertEqual(out["md5Checksum"], "abc")
        self.assertEqual(out["id"], "f9")

    def test_ensure_folder_reuses_existing_or_creates(self):
        def existing(url, method="GET", headers=None, data=None, timeout=60):
            if method == "GET":
                self.assertIn("folder", url)
                return 200, json.dumps({"files": [{"id": "fold1", "name": cut.DRIVE_FOLDER_NAME}]}).encode(), {}
            return 500, b"", {}

        self.assertEqual(cut.ensure_folder("tok", http=existing), "fold1")

        def created(url, method="GET", headers=None, data=None, timeout=60):
            if method == "GET":
                return 200, json.dumps({"files": []}).encode(), {}
            body = json.loads(data.decode())
            self.assertEqual(body["mimeType"], "application/vnd.google-apps.folder")
            return 200, json.dumps({"id": "fold2"}).encode(), {}

        self.assertEqual(cut.ensure_folder("tok", http=created), "fold2")

    def test_member_folder_name_normalizes_and_handles_blank(self):
        self.assertEqual(cut.member_folder_name("아라하시 타비"), "아라하시 타비")
        self.assertEqual(cut.member_folder_name("  아오쿠모 린  "), "아오쿠모 린")
        self.assertEqual(cut.member_folder_name('a/b:c*?"<>|\\d'), "a b c d")
        self.assertEqual(cut.member_folder_name("아카네\n리제"), "아카네 리제")
        self.assertEqual(cut.member_folder_name(""), "")
        self.assertEqual(cut.member_folder_name("   "), "")
        self.assertEqual(cut.member_folder_name(" .. "), "")
        self.assertEqual(cut.member_folder_name(None), "")
        self.assertEqual(cut.member_folder_name(" / "), "")
        self.assertLessEqual(len(cut.member_folder_name("가" * 200)), 80)

    def test_ensure_member_folder_reuses_or_creates_under_root(self):
        calls = []

        def existing(url, method="GET", headers=None, data=None, timeout=60):
            calls.append((method, url, data))
            return 200, json.dumps({"files": [{"id": "mem1", "name": "아라하시 타비"}]}).encode(), {}

        self.assertEqual(cut.ensure_member_folder("tok", "root1", "아라하시 타비", http=existing), "mem1")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "GET")
        decoded = urllib.parse.unquote(calls[0][1])
        self.assertIn("name = '아라하시 타비'", decoded)
        self.assertIn("'root1' in parents", decoded)

        created_calls = []

        def created(url, method="GET", headers=None, data=None, timeout=60):
            created_calls.append((method, url, data))
            if method == "GET":
                self.assertIn("'root1' in parents", urllib.parse.unquote(url))
                return 200, json.dumps({"files": []}).encode(), {}
            body = json.loads(data.decode())
            self.assertEqual(body["name"], "아라하시 타비")
            self.assertEqual(body["parents"], ["root1"])
            self.assertEqual(body["mimeType"], "application/vnd.google-apps.folder")
            return 200, json.dumps({"id": "mem2"}).encode(), {}

        self.assertEqual(cut.ensure_member_folder("tok", "root1", "아라하시 타비", http=created), "mem2")
        self.assertEqual([c[0] for c in created_calls], ["GET", "POST"])

    def test_ensure_member_folder_falls_back_to_root_without_name(self):
        calls = []

        def boom(*args, **kwargs):
            calls.append(args)
            return 500, b"", {}

        self.assertEqual(cut.ensure_member_folder("tok", "root1", "", http=boom), "root1")
        self.assertEqual(cut.ensure_member_folder("tok", "root1", "  /  ", http=boom), "root1")
        self.assertEqual(calls, [])

    def test_date_folder_name_prefers_broadcast_then_publish_then_kst_today(self):
        today = datetime.now(cut.KST).strftime("%Y-%m-%d")
        self.assertEqual(cut.date_folder_name("2026-12-21", {"publishDate": "2026-12-20 21:00:00"}), "2026-12-21")
        self.assertEqual(cut.date_folder_name("", {"publishDate": "2026-12-20 21:00:00"}), "2026-12-20")
        self.assertEqual(cut.date_folder_name("  ", {"openDate": "2026-12-19T10:00:00"}), "2026-12-19")
        self.assertEqual(cut.date_folder_name("2026-02-31", {}), today)
        self.assertEqual(cut.date_folder_name("", None), today)
        self.assertEqual(cut.date_folder_name("2026/12/21", {"publishDate": "bad"}), today)
        self.assertEqual(cut.valid_date_folder("2026-12-23"), "2026-12-23")
        self.assertEqual(cut.valid_date_folder("2026-13-01"), "")
        self.assertEqual(cut.valid_date_folder("20261223"), "")
        self.assertEqual(cut.valid_date_folder(None), "")

    def test_ensure_date_folder_reuses_or_creates_under_member(self):
        calls = []

        def existing(url, method="GET", headers=None, data=None, timeout=60):
            calls.append((method, urllib.parse.unquote(url), data))
            return 200, json.dumps({"files": [{"id": "date1", "name": "2026-12-21"}]}).encode(), {}

        self.assertEqual(cut.ensure_date_folder("tok", "mem1", "2026-12-21", http=existing), "date1")
        self.assertEqual(len(calls), 1)
        self.assertIn("name = '2026-12-21'", calls[0][1])
        self.assertIn("'mem1' in parents", calls[0][1])
        self.assertIn("mimeType = 'application/vnd.google-apps.folder'", calls[0][1])

        created = []

        def create(url, method="GET", headers=None, data=None, timeout=60):
            created.append((method, urllib.parse.unquote(url), data))
            if method == "GET":
                return 200, json.dumps({"files": []}).encode(), {}
            body = json.loads(data.decode())
            self.assertEqual(body["name"], "2026-12-22")
            self.assertEqual(body["parents"], ["mem1"])
            self.assertEqual(body["mimeType"], "application/vnd.google-apps.folder")
            return 200, json.dumps({"id": "date2"}).encode(), {}

        self.assertEqual(
            cut.ensure_date_folder("tok", "mem1", "", {"publishDate": "2026-12-22 20:00:00"}, http=create),
            "date2",
        )
        self.assertEqual([c[0] for c in created], ["GET", "POST"])


class DmTests(unittest.TestCase):
    def test_build_dm_payload_links_and_ranges(self):
        payload = cut.build_dm_payload(
            {
                "member_name": "아라하시 타비",
                "video_no": "16778353",
                "video_title": "✨FANFARE✨",
                "results": [
                    {"name": "a.mp4", "link": "https://drive.google.com/file/d/1/view", "range": "00:52:00 ~ 01:02:00 (마지막 10분)", "size": 1},
                    {"name": "b.mp4", "link": "https://drive.google.com/file/d/2/view", "range": "00:00:30 ~ 00:02:30 (00:02:30 기준 직전 120초)", "size": 1},
                ],
                "drive_email": "yongjiarc@gmail.com",
                "failed": [],
            }
        )
        embed = payload["embeds"][0]
        self.assertIn("아라하시 타비", embed["title"])
        self.assertIn("https://chzzk.naver.com/video/16778353", embed["description"])
        self.assertIn("yongjiarc@gmail.com", embed["description"])
        self.assertIn("[a.mp4](https://drive.google.com/file/d/1/view)", embed["description"])
        self.assertIn("마지막 10분", embed["description"])
        self.assertIn("[b.mp4](https://drive.google.com/file/d/2/view)", embed["description"])
        self.assertEqual(embed["url"], "https://drive.google.com/file/d/1/view")
        self.assertEqual(payload["allowed_mentions"], {"parse": []})

    def test_send_dm_opens_channel_then_posts(self):
        calls = []

        def fake_request(token, method, path, payload):
            calls.append((token, method, path, payload))
            if path == "/users/@me/channels":
                return 200, {"id": "dm-1"}
            return 200, {"id": "msg-1"}

        ok = cut.send_dm("bot-token", "940763046463291472", {"content": "hi"}, request=fake_request)
        self.assertTrue(ok)
        self.assertEqual(calls[0][2], "/users/@me/channels")
        self.assertEqual(calls[0][3], {"recipient_id": "940763046463291472"})
        self.assertEqual(calls[1][2], "/channels/dm-1/messages")
        self.assertFalse(cut.send_dm("", "1", {}, request=fake_request))

    def test_parse_curl_response(self):
        self.assertEqual(cut.parse_curl_response(b'{"id":"1"}\n200'), (200, {"id": "1"}))
        self.assertEqual(cut.parse_curl_response(b"Not Found\n404"), (404, {}))
        self.assertEqual(cut.parse_curl_response(b""), (0, {}))


class RunFlowTests(unittest.TestCase):
    def _env(self, **extra):
        base = {
            "VIDEO_NO": "16778353",
            "MEMBER_ID": "tabi",
            "MEMBER_NAME": "아라하시 타비",
            "VIDEO_TITLE": "FANFARE",
            "BROADCAST_DATE": "2026-12-21",
            "JOBS_JSON": json.dumps([{"kind": "last10", "start": 83, "duration": 600}, {"kind": "clip", "start": 30, "duration": 120, "pointTime": "00:02:30"}]),
            "DISCORD_USER_ID": "940763046463291472",
            "DISCORD_BOT_TOKEN": "bot-token",
            "GOOGLE_CLIENT_ID": "cid",
            "GOOGLE_CLIENT_SECRET": "sec",
            "GOOGLE_DRIVE_REFRESH_TOKEN": "r1",
            "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP": "r2",
        }
        base.update(extra)
        return base

    def _fake_runner(self, cmd, **kwargs):
        out = cmd[-1]
        Path(out).write_bytes(b"v" * 4096)
        return subprocess.CompletedProcess(cmd, 0)

    def test_run_end_to_end_uploads_and_sends_dm(self):
        dm_calls = []
        http_calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            http_calls.append((method, url))
            if "about?" in url:
                return 200, json.dumps({"storageQuota": {"limit": str(15 * 1024**3), "usage": "0"}, "user": {"emailAddress": "yongjiarc@gmail.com"}}).encode(), {}
            if "uploadType=resumable" in url:
                return 200, b"", {"Location": "https://upload.example/s1"}
            if url == "https://upload.example/s1":
                body = json.dumps({"id": "f1", "name": "x.mp4", "webViewLink": "https://drive.google.com/file/d/f1/view"}).encode()
                return 200, body, {}
            if method == "GET" and "/files?q=" in url:
                return 200, json.dumps({"files": [{"id": "foldA", "name": cut.DRIVE_FOLDER_NAME}]}).encode(), {}
            return 500, b"", {}

        def token_getter(cid, sec, refresh, http=cut.http_request):
            return "tok-primary"

        def quota_getter(token, http=cut.http_request):
            return {"email": "yongjiarc@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3}

        def dm_sender(token, user_id, payload):
            dm_calls.append((token, user_id, payload))
            return True

        meta = {"videoNo": 16778353, "videoTitle": "FANFARE", "duration": 683, "videoId": "vid", "inKey": "key"}
        with mock.patch.object(cut, "fetch_video_meta", return_value=meta), \
             mock.patch.object(cut, "fetch_playback", return_value=playback_json()), \
             mock.patch.object(cut, "ensure_folder", return_value="foldA"):
            out = cut.run(self._env(), runner=self._fake_runner, http=fake_http, token_getter=token_getter, quota_getter=quota_getter, dm_sender=dm_sender)
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 2)
        self.assertEqual(len(dm_calls), 1)
        payload = dm_calls[0][2]
        text = payload["embeds"][0]["description"]
        self.assertIn("yongjiarc@gmail.com", text)
        self.assertIn("마지막 10분", text)
        self.assertIn("00:02:30 기준 직전 120초", text)
        self.assertIn("drive.google.com/file/d/f1/view", text)

    def test_run_uploads_into_member_date_subfolder(self):
        upload_meta = []
        dm_calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            if "about?" in url:
                return 200, json.dumps({"storageQuota": {"limit": str(15 * 1024**3), "usage": "0"}, "user": {"emailAddress": "yongjiarc@gmail.com"}}).encode(), {}
            if "uploadType=resumable" in url:
                upload_meta.append(((headers or {}).get("Authorization", ""), json.loads(data.decode())))
                return 200, b"", {"Location": "https://upload.example/s1"}
            if url == "https://upload.example/s1":
                body = json.dumps({"id": "f1", "name": "x.mp4", "webViewLink": "https://drive.google.com/file/d/f1/view"}).encode()
                return 200, body, {}
            if method == "GET" and "/files?q=" in url:
                q = urllib.parse.unquote(url)
                if cut.DRIVE_FOLDER_NAME in q and "'root' in parents" in q:
                    return 200, json.dumps({"files": [{"id": "rootFolder", "name": cut.DRIVE_FOLDER_NAME}]}).encode(), {}
                if "name = '아라하시 타비'" in q and "'rootFolder' in parents" in q:
                    return 200, json.dumps({"files": [{"id": "memberFolder", "name": "아라하시 타비"}]}).encode(), {}
                if "name = '2026-12-21'" in q and "'memberFolder' in parents" in q:
                    return 200, json.dumps({"files": [{"id": "dateFolder", "name": "2026-12-21"}]}).encode(), {}
            return 500, b"", {}

        meta = {"videoNo": 16778353, "videoTitle": "FANFARE", "duration": 683, "videoId": "vid", "inKey": "key"}
        with mock.patch.object(cut, "fetch_video_meta", return_value=meta), \
             mock.patch.object(cut, "fetch_playback", return_value=playback_json()):
            out = cut.run(
                self._env(),
                runner=self._fake_runner,
                http=fake_http,
                token_getter=lambda *a, **k: "tok-primary",
                quota_getter=lambda *a, **k: {"email": "yongjiarc@gmail.com", "limit": 1, "usage": 0, "free": 15 * 1024**3},
                dm_sender=lambda t, u, p: dm_calls.append(p) or True,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 2)
        self.assertEqual(len(upload_meta), 2)
        for auth, metadata in upload_meta:
            self.assertEqual(auth, "Bearer tok-primary")
            self.assertEqual(metadata["parents"], ["dateFolder"], "멤버 폴더 아래 YYYY-MM-DD 날짜 폴더에 올린다")
        self.assertIn("yongjiarc@gmail.com", dm_calls[0]["embeds"][0]["description"])

    def test_run_uses_publish_date_folder_when_broadcast_date_missing(self):
        folder_queries = []
        upload_meta = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            if "uploadType=resumable" in url:
                upload_meta.append(json.loads(data.decode()))
                return 200, b"", {"Location": "https://upload.example/s1"}
            if url == "https://upload.example/s1":
                return 200, json.dumps({"id": "f1", "name": "x.mp4", "webViewLink": "https://drive.google.com/file/d/f1/view"}).encode(), {}
            if method == "GET" and "/files?q=" in url:
                q = urllib.parse.unquote(url)
                folder_queries.append(q)
                if "'root' in parents" in q:
                    return 200, json.dumps({"files": [{"id": "rootFolder"}]}).encode(), {}
                if "name = '아라하시 타비'" in q:
                    return 200, json.dumps({"files": [{"id": "memberFolder"}]}).encode(), {}
                if "name = '2026-12-20'" in q and "'memberFolder' in parents" in q:
                    return 200, json.dumps({"files": [{"id": "dateFolder"}]}).encode(), {}
            return 500, b"", {}

        meta = {
            "videoNo": 16778353,
            "videoTitle": "FANFARE",
            "duration": 683,
            "videoId": "vid",
            "inKey": "key",
            "publishDate": "2026-12-20 21:00:00",
        }
        with mock.patch.object(cut, "fetch_video_meta", return_value=meta), \
             mock.patch.object(cut, "fetch_playback", return_value=playback_json()):
            out = cut.run(
                self._env(BROADCAST_DATE=""),
                runner=self._fake_runner,
                http=fake_http,
                token_getter=lambda *a, **k: "tok-primary",
                quota_getter=lambda *a, **k: {"email": "yongjiarc@gmail.com", "limit": 1, "usage": 0, "free": 15 * 1024**3},
                dm_sender=lambda *a, **k: True,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(len(upload_meta), 2)
        for metadata in upload_meta:
            self.assertEqual(metadata["parents"], ["dateFolder"])
        self.assertTrue(any("name = '2026-12-20'" in q for q in folder_queries))

    def test_run_without_member_name_uploads_to_root_folder(self):
        upload_meta = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            if "uploadType=resumable" in url:
                upload_meta.append(json.loads(data.decode()))
                return 200, b"", {"Location": "https://upload.example/s1"}
            if url == "https://upload.example/s1":
                return 200, json.dumps({"id": "f1", "name": "x.mp4", "webViewLink": "https://drive.google.com/file/d/f1/view"}).encode(), {}
            if method == "GET" and "/files?q=" in url:
                q = urllib.parse.unquote(url)
                self.assertIn("'root' in parents", q)
                return 200, json.dumps({"files": [{"id": "rootFolder"}]}).encode(), {}
            return 500, b"", {}

        meta = {"videoNo": 16778353, "videoTitle": "FANFARE", "duration": 683, "videoId": "vid", "inKey": "key"}
        with mock.patch.object(cut, "fetch_video_meta", return_value=meta), \
             mock.patch.object(cut, "fetch_playback", return_value=playback_json()):
            out = cut.run(
                self._env(MEMBER_NAME=""),
                runner=self._fake_runner,
                http=fake_http,
                token_getter=lambda *a, **k: "tok-primary",
                quota_getter=lambda *a, **k: {"email": "yongjiarc@gmail.com", "limit": 1, "usage": 0, "free": 15 * 1024**3},
                dm_sender=lambda *a, **k: True,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(len(upload_meta), 2)
        for metadata in upload_meta:
            self.assertEqual(metadata["parents"], ["rootFolder"])

    def test_run_backup_drive_also_uses_member_date_subfolder(self):
        upload_meta = []
        folder_auths = []
        folder_queries = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            auth = (headers or {}).get("Authorization", "")
            if "uploadType=resumable" in url:
                upload_meta.append((auth, json.loads(data.decode())))
                return 200, b"", {"Location": "https://upload.example/s1"}
            if url == "https://upload.example/s1":
                return 200, json.dumps({"id": "f1", "name": "x.mp4", "webViewLink": "https://drive.google.com/file/d/f1/view"}).encode(), {}
            if method == "GET" and "/files?q=" in url:
                folder_auths.append(auth)
                q = urllib.parse.unquote(url)
                folder_queries.append(q)
                if "mimeType = 'application/vnd.google-apps.folder'" in q:
                    if "'root' in parents" in q:
                        return 200, json.dumps({"files": [{"id": "rootFolder"}]}).encode(), {}
                    if "name = '2026-12-21'" in q and "'memberFolder' in parents" in q:
                        return 200, json.dumps({"files": [{"id": "dateFolder"}]}).encode(), {}
                    return 200, json.dumps({"files": [{"id": "memberFolder"}]}).encode(), {}
            return 500, b"", {}

        def quota_getter(token, http=None):
            if token == "tok-primary":
                return {"email": "yongjiarc@gmail.com", "limit": 15 * 1024**3, "usage": 15 * 1024**3 - 10 * 1024**2, "free": 10 * 1024**2}
            return {"email": "tabilove.0907.bboong@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3}

        meta = {"videoNo": 16778353, "videoTitle": "FANFARE", "duration": 683, "videoId": "vid", "inKey": "key"}
        with mock.patch.object(cut, "fetch_video_meta", return_value=meta), \
             mock.patch.object(cut, "fetch_playback", return_value=playback_json()):
            out = cut.run(
                self._env(),
                runner=self._fake_runner,
                http=fake_http,
                token_getter=lambda cid, sec, refresh, http=None: "tok-primary" if refresh == "r1" else "tok-backup",
                quota_getter=quota_getter,
                dm_sender=lambda *a, **k: True,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 2)
        self.assertEqual([c[0] for c in upload_meta], ["Bearer tok-backup", "Bearer tok-backup"])
        self.assertEqual([m["parents"] for _, m in upload_meta], [["dateFolder"], ["dateFolder"]])
        self.assertTrue(folder_auths)
        self.assertTrue(all(a == "Bearer tok-backup" for a in folder_auths))
        self.assertTrue(any("name = '아라하시 타비'" in q and "'rootFolder' in parents" in q for q in folder_queries))
        self.assertTrue(any("name = '2026-12-21'" in q and "'memberFolder' in parents" in q for q in folder_queries))

    def test_run_dry_run_skips_upload(self):
        meta = {"duration": 683}
        with mock.patch.object(cut, "fetch_video_meta", return_value=meta), \
             mock.patch.object(cut, "fetch_playback", return_value=playback_json()):
            out = cut.run(self._env(DRY_RUN="true"), runner=self._fake_runner, http=lambda *a, **k: (500, b"", {}), dm_sender=lambda *a: False)
        self.assertEqual(out["dry_run"], True)
        self.assertEqual(out["extracted"], 2)

    def test_run_waits_for_playback_info_then_continues(self):
        meta = {"videoNo": 16786431, "duration": 683, "videoTitle": "FANFARE"}
        calls = {"playback": 0, "meta": 0}

        def fake_meta(video_no):
            calls["meta"] += 1
            return dict(meta)

        def fake_playback(m):
            calls["playback"] += 1
            if calls["playback"] == 1:
                raise cut.PlaybackNotReady("다시보기 재생 정보가 없어요.")
            return playback_json()

        with mock.patch.object(cut, "fetch_video_meta", side_effect=fake_meta), \
             mock.patch.object(cut, "fetch_playback", side_effect=fake_playback), \
             mock.patch.object(cut.time, "sleep") as sleep_mock:
            out = cut.run(
                self._env(DRY_RUN="true", PLAYBACK_WAIT_SECONDS="60"),
                runner=self._fake_runner,
                http=lambda *a, **k: (500, b"", {}),
                dm_sender=lambda *a: False,
            )
        self.assertEqual(out["extracted"], 2)
        sleep_mock.assert_called_once_with(cut.PLAYBACK_POLL_SECONDS)
        self.assertEqual(calls["meta"], 2)

    def test_run_gives_up_when_playback_wait_is_zero(self):
        meta = {"videoNo": 16786431, "duration": 683}
        with mock.patch.object(cut, "fetch_video_meta", return_value=meta), \
             mock.patch.object(cut, "fetch_playback", side_effect=cut.PlaybackNotReady("다시보기 재생 정보가 없어요.")):
            with self.assertRaises(cut.PlaybackNotReady):
                cut.run(self._env(DRY_RUN="true", PLAYBACK_WAIT_SECONDS="0"), runner=self._fake_runner, http=lambda *a, **k: (500, b"", {}), dm_sender=lambda *a: False)

    def test_run_reports_failure_in_dm(self):
        dm_calls = []
        meta = {"duration": 683}
        with mock.patch.object(cut, "fetch_video_meta", return_value=meta), \
             mock.patch.object(cut, "fetch_playback", return_value={"period": []}):
            with self.assertRaises(cut.CutError):
                cut.run(self._env(), runner=self._fake_runner, http=lambda *a, **k: (500, b"", {}), dm_sender=lambda t, u, p: dm_calls.append(p) or True)
        # 스트림이 없으면 run 바깥 main() 이 오류 DM 을 보낸다 — 여기서는 예외가 CutError 인지만 확인.


class ChatReplayTests(unittest.TestCase):
    def _raw(self, ms, nick, content, *, code=1, status="NORMAL", extras=None, profile=None, uid="u1", mtime=1):
        return {
            "chatChannelId": "c1",
            "messageTime": mtime,
            "userIdHash": uid,
            "content": content,
            "extras": json.dumps(extras or {"chatType": "STREAMING"}),
            "messageTypeCode": code,
            "messageStatusType": status,
            "profile": json.dumps(profile if profile is not None else {"nickname": nick}),
            "playerMessageTime": ms,
        }

    def test_parse_replay_chat_filters_and_fields(self):
        ok = cut.parse_replay_chat(self._raw(30500, "보관중", "캬", uid="u1"))
        self.assertEqual(ok, {"sec": 30.5, "nick": "보관중", "text": "캬", "pay": 0, "kind": "chat"})
        don = cut.parse_replay_chat(
            self._raw(31000, "후원자", "잘 보고 있어요!", code=10, extras={"payAmount": 5000, "donationType": "CHAT"})
        )
        self.assertEqual((don["pay"], don["kind"], don["nick"], don["text"]), (5000, "donation", "후원자", "잘 보고 있어요!"))
        # 실패한 미션 후원·금액 없는 후원은 제외
        self.assertIsNone(cut.parse_replay_chat(self._raw(31100, "닉", "미션", code=10, extras={"payAmount": 1000, "donationType": "MISSION", "success": False})))
        self.assertIsNone(cut.parse_replay_chat(self._raw(31150, "닉", "후원", code=10, extras={"donationType": "CHAT"})))
        # 시스템(30)·구독(11)·빈 내용·비공개 상태·음수 시각은 제외
        self.assertIsNone(cut.parse_replay_chat(self._raw(31200, "", "이모티콘 모드 OFF", code=30)))
        self.assertIsNone(cut.parse_replay_chat(self._raw(31300, "닉", "구독!", code=11)))
        self.assertIsNone(cut.parse_replay_chat(self._raw(31400, "닉", "   ")))
        self.assertIsNone(cut.parse_replay_chat(self._raw(31500, "닉", "비공개", status="HIDDEN")))
        self.assertIsNone(cut.parse_replay_chat(self._raw(-100, "닉", "대기실")))
        anon = cut.parse_replay_chat(
            self._raw(32000, "", "익명 후원", code=10, extras={"payAmount": 1000, "donationType": "CHAT", "nickname": ""})
        )
        self.assertEqual(anon["nick"], "익명")

    def test_fetch_replay_chats_paging_range_and_dedupe(self):
        p1 = [
            self._raw(29000, "이전", "구간 전", uid="u0", mtime=1),
            self._raw(30100, "가", "첫 메시지", uid="u1", mtime=2),
            self._raw(30500, "나", "둘째", uid="u2", mtime=3),
            self._raw(30100, "가", "첫 메시지", uid="u1", mtime=2),
            self._raw(40000, "", "이모티콘 모드 OFF", code=30, uid="", mtime=4),
        ]
        p2 = [
            self._raw(90050, "다", "셋째", uid="u3", mtime=5),
            self._raw(120000, "라", "후원!", code=10, extras={"payAmount": 10000, "donationType": "CHAT"}, uid="u4", mtime=6),
            self._raw(150000, "밖", "구간 끝과 같으면 제외", uid="u5", mtime=7),
        ]
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append((method, url, timeout))
            self.assertEqual(method, "GET")
            self.assertIn("/videos/16778353/chats?playerMessageTime=", url)
            cursor = int(url.split("playerMessageTime=")[1].split("&")[0])
            if cursor == 30000:
                return 200, json.dumps({"code": 200, "content": {"videoChats": p1, "previousVideoChats": [], "nextPlayerMessageTime": 90000}}).encode(), {}
            if cursor == 90000:
                return 200, json.dumps({"code": 200, "content": {"videoChats": p2, "previousVideoChats": [], "nextPlayerMessageTime": 150000}}).encode(), {}
            return 404, b"", {}

        out = cut.fetch_replay_chats("16778353", 30, 150, http=fake_http, sleep=lambda s: None)
        self.assertEqual(out["pages"], 2)
        self.assertEqual(out["error"], "")
        self.assertEqual([(int(m["sec"]), m["nick"]) for m in out["messages"]], [(30, "가"), (30, "나"), (90, "다"), (120, "라")])
        self.assertEqual(len(calls), 2)

    def test_fetch_replay_chats_failure_and_empty_do_not_raise(self):
        calls = {"n": 0}

        def flaky_http(url, method="GET", headers=None, data=None, timeout=60):
            calls["n"] += 1
            if calls["n"] == 1:
                return 200, json.dumps({"code": 200, "content": {"videoChats": [self._raw(30100, "가", "첫")], "nextPlayerMessageTime": 60000}}).encode(), {}
            return 500, b"", {}

        out = cut.fetch_replay_chats("1", 30, 120, http=flaky_http, sleep=lambda s: None)
        self.assertEqual(len(out["messages"]), 1)
        self.assertIn("http 500", out["error"])
        self.assertEqual(out["pages"], 1)

        out2 = cut.fetch_replay_chats("1", 30, 120, http=lambda *a, **k: (500, b"", {}))
        self.assertEqual(out2["messages"], [])
        self.assertIn("http 500", out2["error"])

        empty = cut.fetch_replay_chats(
            "1", 30, 120, http=lambda *a, **k: (200, json.dumps({"code": 200, "content": {"videoChats": []}}).encode(), {})
        )
        self.assertEqual((empty["messages"], empty["error"]), ([], ""))

    def test_build_chat_text_header_lines_and_donation(self):
        job = {"kind": "clip", "start": 30, "duration": 120, "pointTime": "00:02:30"}
        chat = {
            "messages": [
                {"sec": 31.2, "nick": "보관중", "text": "캬\n두줄", "pay": 0, "kind": "chat"},
                {"sec": 45.0, "nick": "후원자", "text": "잘 보고 있어요!", "pay": 10000, "kind": "donation"},
            ],
            "error": "",
        }
        text = cut.build_chat_text("16778353", "✨FANFARE✨", job, chat)
        self.assertIn("치지직 다시보기 채팅 기록", text)
        self.assertIn("방송: ✨FANFARE✨", text)
        self.assertIn("영상: https://chzzk.naver.com/video/16778353", text)
        self.assertIn("구간: 00:00:30 ~ 00:02:30 (00:02:30 기준 직전 120초)", text)
        self.assertIn("메시지: 2개 (일반 1 · 후원 1)", text)
        self.assertIn("[00:00:31] 보관중: 캬 두줄", text)
        self.assertIn("[00:00:45] 후원자: 잘 보고 있어요! [후원 10,000원]", text)
        self.assertNotIn("참고:", text)

        partial = cut.build_chat_text("1", "방송", job, {**chat, "error": "채팅 API 오류 (http 500)"})
        self.assertIn("참고: 채팅 API 오류 (http 500)", partial)

    def test_chat_text_filename(self):
        self.assertEqual(
            cut.chat_text_filename("아라하시 타비 2026-12-21 클립 00-00-30~00-02-30.mp4"),
            "아라하시 타비 2026-12-21 클립 00-00-30~00-02-30_채팅.txt",
        )


class ChatRunFlowTests(unittest.TestCase):
    def _env(self):
        return {
            "VIDEO_NO": "16778353",
            "MEMBER_ID": "tabi",
            "MEMBER_NAME": "아라하시 타비",
            "VIDEO_TITLE": "FANFARE",
            "BROADCAST_DATE": "2026-12-21",
            "JOBS_JSON": json.dumps([{"kind": "clip", "start": 83, "duration": 600}]),
            "DISCORD_USER_ID": "940763046463291472",
            "DISCORD_BOT_TOKEN": "bot-token",
            "GOOGLE_CLIENT_ID": "cid",
            "GOOGLE_CLIENT_SECRET": "sec",
            "GOOGLE_DRIVE_REFRESH_TOKEN": "r1",
            "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP": "r2",
        }

    def _runner(self, cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"v" * 4096)
        return subprocess.CompletedProcess(cmd, 0)

    def _run(self, *, chat_status=200, text_upload_status=200, chat_msgs=None):
        dm_calls = []
        multipart_bodies = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            if "about?" in url:
                return 200, json.dumps({"storageQuota": {"limit": str(15 * 1024**3), "usage": "0"}, "user": {"emailAddress": "yongjiarc@gmail.com"}}).encode(), {}
            if "/videos/16778353/chats?playerMessageTime=" in url:
                if chat_status != 200:
                    return chat_status, b"", {}
                cursor = int(url.split("playerMessageTime=")[1].split("&")[0])
                msgs = chat_msgs if chat_msgs is not None else [
                    {
                        "messageTime": 1,
                        "userIdHash": "u1",
                        "content": f"채팅 {cursor}",
                        "extras": json.dumps({"chatType": "STREAMING"}),
                        "messageTypeCode": 1,
                        "messageStatusType": "NORMAL",
                        "profile": json.dumps({"nickname": "시청자"}),
                        "playerMessageTime": cursor + 500,
                    }
                ]
                return 200, json.dumps({"code": 200, "content": {"videoChats": msgs, "nextPlayerMessageTime": 999000}}).encode(), {}
            if "uploadType=resumable" in url:
                return 200, b"", {"Location": "https://upload.example/v1"}
            if url == "https://upload.example/v1":
                return 200, json.dumps({"id": "f1", "name": "x.mp4", "webViewLink": "https://drive.google.com/file/d/f1/view"}).encode(), {}
            if "uploadType=multipart" in url:
                multipart_bodies.append(data or b"")
                if text_upload_status != 200:
                    return text_upload_status, b"", {}
                return 200, json.dumps({"id": "t1", "name": "chat.txt", "webViewLink": "https://drive.google.com/file/d/t1/view", "size": "10"}).encode(), {}
            if method == "GET" and "/files?q=" in url:
                return 200, json.dumps({"files": [{"id": "foldA", "name": cut.DRIVE_FOLDER_NAME}]}).encode(), {}
            return 500, b"", {}

        meta = {"videoNo": 16778353, "videoTitle": "FANFARE", "duration": 683, "videoId": "vid", "inKey": "key"}
        with mock.patch.object(cut, "fetch_video_meta", return_value=meta), \
                mock.patch.object(cut, "fetch_playback", return_value=playback_json()), \
                mock.patch.object(cut, "ensure_folder", return_value="foldA"):
            out = cut.run(
                self._env(),
                runner=self._runner,
                http=fake_http,
                token_getter=lambda *a, **k: "tok-primary",
                quota_getter=lambda *a, **k: {"email": "yongjiarc@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3},
                dm_sender=lambda t, u, p: dm_calls.append(p) or True,
            )
        return out, dm_calls, multipart_bodies

    def test_run_uploads_chat_txt_and_mentions_in_dm(self):
        out, dm_calls, bodies = self._run()
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 1)
        self.assertEqual(out["chats_saved"], 1)
        self.assertEqual(out["chat_messages"], 1)
        self.assertEqual(len(bodies), 1)
        self.assertIn("아라하시 타비 2026-12-21 클립 00-01-23~00-11-23_채팅.txt", bodies[0].decode("utf-8"))
        self.assertIn("[00:01:23] 시청자: 채팅 83000", bodies[0].decode("utf-8"))
        self.assertIn('"parents": ["foldA"]', bodies[0].decode("utf-8"))
        desc = dm_calls[0]["embeds"][0]["description"]
        self.assertIn("💬 채팅 1개", desc)
        self.assertIn("https://drive.google.com/file/d/t1/view", desc)

    def test_run_keeps_video_when_chat_api_fails(self):
        out, dm_calls, bodies = self._run(chat_status=500)
        self.assertTrue(out["ok"], "채팅 실패가 영상 저장을 막으면 안 된다")
        self.assertEqual(out["uploaded"], 1)
        self.assertEqual(out["failures"], [])
        self.assertEqual(out["chats_saved"], 0)
        self.assertEqual(bodies, [])
        self.assertIn("drive.google.com/file/d/f1/view", dm_calls[0]["embeds"][0]["description"])

    def test_run_keeps_video_when_chat_txt_upload_fails(self):
        out, dm_calls, bodies = self._run(text_upload_status=500)
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 1)
        self.assertEqual(out["failures"], [])
        self.assertEqual(out["chats_saved"], 0)
        self.assertEqual(len(bodies), 1, "txt 업로드를 시도했지만 실패해도 영상은 저장")
        desc = dm_calls[0]["embeds"][0]["description"]
        self.assertIn("drive.google.com/file/d/f1/view", desc)
        self.assertNotIn("💬 채팅", desc)

    def test_run_with_zero_chats_skips_txt_but_saves_video(self):
        out, dm_calls, bodies = self._run(chat_msgs=[])
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 1)
        self.assertEqual(out["chats_saved"], 0)
        self.assertEqual(bodies, [])
        self.assertIn("drive.google.com/file/d/f1/view", dm_calls[0]["embeds"][0]["description"])


class LiveRewindHealthTests(unittest.TestCase):
    MASTER = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=8000000,RESOLUTION=1920x1080\n1080p/vod_chunklist.m3u8\n"
    MEDIA = b"#EXTM3U\n#EXTINF:2.0,\nseg0.m4v\n#EXTINF:2.0,\nseg1.m4v\n"

    def test_check_hls_playlist_detects_ready_and_broken(self):
        def ready(url, **kwargs):
            if url.endswith("vod_playlist.m3u8"):
                return 200, self.MASTER, {}
            return 200, self.MEDIA, {}

        self.assertEqual(cut.check_hls_playlist("https://cdn.example/vod_playlist.m3u8", http=ready), (True, ""))
        self.assertEqual(
            cut.check_hls_playlist("https://cdn.example/vod_playlist.m3u8", http=lambda *a, **k: (403, b"", {})),
            (False, "재생 목록 http 403"),
        )

        def variant_forbidden(url, **kwargs):
            if url.endswith("vod_playlist.m3u8"):
                return 200, self.MASTER, {}
            return 403, b"", {}

        self.assertEqual(
            cut.check_hls_playlist("https://cdn.example/vod_playlist.m3u8", http=variant_forbidden),
            (False, "화질 목록 http 403"),
        )
        # 200 이지만 #EXTM3U 만 있는 빈 목록 — ffmpeg code 183(Invalid data)의 원인
        self.assertEqual(
            cut.check_hls_playlist("https://cdn.example/vod_playlist.m3u8", http=lambda *a, **k: (200, b"#EXTM3U\n", {})),
            (False, "재생 목록이 비어 있어요"),
        )
        self.assertEqual(
            cut.check_hls_playlist("https://cdn.example/vod_playlist.m3u8", http=lambda *a, **k: (200, b"<html>error</html>", {})),
            (False, "재생 목록 형식이 아니에요"),
        )

    def test_rewrite_playlist_rejects_empty_playlist(self):
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "p.m3u8")
            with self.assertRaises(cut.CutError):
                cut.rewrite_playlist("https://cdn.example/v.m3u8", dest, http=lambda *a, **k: (200, b"#EXTM3U\n", {}))
            with self.assertRaisesRegex(cut.CutError, "http 403"):
                cut.rewrite_playlist("https://cdn.example/v.m3u8", dest, http=lambda *a, **k: (403, b"", {}))
            self.assertFalse(os.path.exists(dest))


class LiveRewindWaitTests(unittest.TestCase):
    MASTER = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=8000000,RESOLUTION=1920x1080\n1080p/vod_chunklist.m3u8\n"
    MEDIA = b"#EXTM3U\n#EXTINF:2.0,\nseg0.m4v\n#EXTINF:2.0,\nseg1.m4v\n"

    def _meta(self, in_key=None):
        return {
            "videoNo": 16793021,
            "videoTitle": "뱀서 스텔라이브 버전 팬게임",
            "duration": 15008,
            "videoId": "vid",
            "inKey": in_key,
            "liveRewindPlaybackJson": json.dumps(
                {
                    "media": [
                        {
                            "protocol": "HLS",
                            "path": "https://cdn.example/live_rewind/vod_playlist.m3u8?hdnts=tok",
                            "encodingTrack": [
                                {"encodingTrackId": "720p", "videoHeight": 720},
                                {"encodingTrackId": "1080p", "videoHeight": 1080},
                            ],
                        }
                    ]
                }
            ),
        }

    def _env(self, **extra):
        env = {
            "VIDEO_NO": "16793021",
            "MEMBER_ID": "mashiro",
            "MEMBER_NAME": "네네코 마시로",
            "VIDEO_TITLE": "뱀서 스텔라이브 버전 팬게임",
            "BROADCAST_DATE": "2026-12-22",
            "JOBS_JSON": json.dumps(
                [
                    {"kind": "clip", "start": 58, "duration": 120, "pointTime": "00:02:58"},
                    {"kind": "clip", "start": 102, "duration": 120, "pointTime": "00:03:42"},
                ]
            ),
            "DISCORD_USER_ID": "940763046463291472",
            "DISCORD_BOT_TOKEN": "bot-token",
            "GOOGLE_CLIENT_ID": "cid",
            "GOOGLE_CLIENT_SECRET": "sec",
            "GOOGLE_DRIVE_REFRESH_TOKEN": "r1",
            "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP": "r2",
        }
        env.update(extra)
        return env

    def _runner(self, cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"v" * 4096)
        return subprocess.CompletedProcess(cmd, 0)

    def _http(self, hls):
        """hls(호출 횟수) -> True 면 라이브 되감기 HLS 200, False 면 403."""
        calls = {"hls": 0}

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            if "live_rewind" in url:
                calls["hls"] += 1
                if not hls(calls["hls"]):
                    return 403, b"", {}
                if url.endswith("vod_playlist.m3u8?hdnts=tok"):
                    return 200, self.MASTER, {}
                return 200, self.MEDIA, {}
            if "/neonplayer/vodplay/v2/playback/" in url:
                return 200, json.dumps(playback_json()).encode(), {}
            if "/chats?playerMessageTime=" in url:
                return 200, json.dumps({"code": 200, "content": {"videoChats": []}}).encode(), {}
            if "about?" in url:
                return 200, json.dumps({"storageQuota": {"limit": str(15 * 1024**3), "usage": "0"}, "user": {"emailAddress": "yongjiarc@gmail.com"}}).encode(), {}
            if "uploadType=resumable" in url:
                return 200, b"", {"Location": "https://upload.example/l1"}
            if url == "https://upload.example/l1":
                return 200, json.dumps({"id": "f1", "name": "x.mp4", "webViewLink": "https://drive.google.com/file/d/f1/view"}).encode(), {}
            if method == "GET" and "/files?q=" in url:
                return 200, json.dumps({"files": [{"id": "foldA"}]}).encode(), {}
            return 500, b"", {}

        return fake_http

    def _run(self, env, meta_side_effect, hls, runner=None):
        dm_calls = []

        def fake_playback(m):
            if m.get("inKey"):
                return playback_json()
            return cut.live_rewind_playback(m)

        with mock.patch.object(cut, "fetch_video_meta", side_effect=meta_side_effect), \
                mock.patch.object(cut, "fetch_playback", side_effect=fake_playback), \
                mock.patch.object(cut.time, "sleep") as sleep_mock:
            out = cut.run(
                env,
                runner=runner or self._runner,
                http=self._http(hls),
                token_getter=lambda *a, **k: "tok-primary",
                quota_getter=lambda *a, **k: {"email": "yongjiarc@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3},
                dm_sender=lambda t, u, p: dm_calls.append(p) or True,
            )
        return out, dm_calls, sleep_mock

    def test_live_rewind_recovers_after_wait(self):
        # 첫 확인은 403, 15초 기다린 뒤 다시 확인하니 200 → 추출 진행
        out, dm_calls, sleep_mock = self._run(self._env(), lambda no: self._meta(), lambda n: n > 1)
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 2)
        sleep_mock.assert_called_once_with(cut.PLAYBACK_POLL_SECONDS)
        self.assertEqual(dm_calls[0]["embeds"][0]["color"], 0x5865F2)

    def test_live_rewind_waits_for_encoded_vod_when_in_key_appears(self):
        # HLS 가 계속 403 이고, 기다리던 중 인코딩이 끝나 inKey 가 생기면 mp4 소스로 전환
        metas = [self._meta(), self._meta()]
        seen = {"meta": 0}

        def meta(no):
            seen["meta"] += 1
            return metas[-1] if seen["meta"] == 1 else self._meta(in_key="key")

        out, dm_calls, sleep_mock = self._run(self._env(), meta, lambda n: False)
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 2)
        self.assertEqual(seen["meta"], 2)
        sleep_mock.assert_called_once_with(cut.PLAYBACK_POLL_SECONDS)

    def test_live_rewind_gives_up_honestly_when_still_broken(self):
        with self.assertRaisesRegex(cut.CutError, "라이브 되감기 HLS.*http 403"):
            self._run(self._env(LIVE_REWIND_WAIT_SECONDS="0"), lambda no: self._meta(), lambda n: False)

    def test_live_rewind_retries_failed_jobs_after_transient_ffmpeg_failure(self):
        # 1라운드에서 ffmpeg 가 code 183(빈 재생 목록)으로 실패 → HLS 재확인 후 남은 구간 재시도
        attempts = {"n": 0}

        def runner(cmd, **kwargs):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                return subprocess.CompletedProcess(cmd, 183)
            Path(cmd[-1]).write_bytes(b"v" * 4096)
            return subprocess.CompletedProcess(cmd, 0)

        out, dm_calls, _ = self._run(self._env(), lambda no: self._meta(), lambda n: True, runner=runner)
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 2)
        self.assertEqual(attempts["n"], 4)


if __name__ == "__main__":
    unittest.main()
