import json
import hashlib
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import cut
import record_space


SPACE_ID = "1ZkKzjkVwzLKv"
SPACE_URL = f"https://x.com/i/spaces/{SPACE_ID}"
STREAM_URL = (
    "https://prod-fastly-ap-northeast-1.video.pscp.tv/Transcoding/v1/hls/abc/non_transcode/"
    "ap-northeast-1/periscope-replay-direct-prod-ap-northeast-1-public/audio-space/dynamic_playlist.m3u8?type=live"
)
AUTH = "a" * 40
CT0 = "b" * 160
OWNER = "940763046463291472"


def audio_space_json(space_id=SPACE_ID, state="Running", media_key="28_1234567890", title="저녁 수다 스페이스", started_at=1798000000000):
    return {
        "data": {
            "audioSpace": {
                "metadata": {
                    "rest_id": space_id,
                    "title": title,
                    "state": state,
                    "media_key": media_key,
                    "started_at": started_at,
                    "scheduled_start": 0,
                    "is_space_available_for_replay": False,
                    "creator_results": {
                        "result": {
                            "core": {"name": "아라하시 타비", "screen_name": "ArahashiTabi"},
                            "avatar": {"image_url": "https://pbs.twimg.com/profile_images/1.jpg"},
                        }
                    },
                },
                "participants": {"speakers": [{"display_name": "아라하시 타비"}]},
            }
        }
    }


def env_obj(**extra):
    base = {
        "SPACE_URL": SPACE_URL,
        "MEMBER_NAME": "아라하시 타비",
        "X_AUTH_TOKEN": AUTH,
        "X_CT0": CT0,
        "DISCORD_BOT_TOKEN": "bot-token",
        "DISCORD_USER_ID": OWNER,
        "GOOGLE_CLIENT_ID": "cid",
        "GOOGLE_CLIENT_SECRET": "sec",
        "GOOGLE_DRIVE_REFRESH_TOKEN": "r1",
        "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP": "r2",
    }
    base.update(extra)
    return base


def graphql_url(space_id=SPACE_ID):
    return "/graphql/zm3JmUpYWDXIUsf_33-ZrA/AudioSpaceById"


class ParseTests(unittest.TestCase):
    def test_parse_space_url_accepts_x_twitter_and_raw_id(self):
        cases = [
            SPACE_URL,
            f"https://twitter.com/i/spaces/{SPACE_ID}",
            f"https://mobile.twitter.com/i/spaces/{SPACE_ID}?s=20",
            f"x.com/i/spaces/{SPACE_ID}",
            f"https://x.com/i/spaces/{SPACE_ID}/",
            SPACE_ID,
        ]
        for raw in cases:
            out = record_space.parse_space_url(raw)
            self.assertEqual(out, {"id": SPACE_ID, "url": SPACE_URL}, raw)

    def test_parse_space_url_rejects_non_space_links(self):
        for raw in [
            "",
            "https://x.com/ArahashiTabi/status/1234567890",
            "https://x.com/ArahashiTabi",
            f"https://example.com/i/spaces/{SPACE_ID}",
            "https://x.com/i/spaces/abc",
            "https://x.com/i/spaces/",
            "그냥 텍스트",
        ]:
            self.assertIsNone(record_space.parse_space_url(raw), raw)

    def test_validate_cookies(self):
        self.assertEqual(record_space.validate_cookies(AUTH, CT0), (AUTH, CT0))
        with self.assertRaises(record_space.CookieError) as ctx:
            record_space.validate_cookies("", "")
        self.assertIn("X_AUTH_TOKEN", str(ctx.exception))
        self.assertIn("X_CT0", str(ctx.exception))
        with self.assertRaises(record_space.CookieError) as ctx:
            record_space.validate_cookies("not-hex!", CT0)
        self.assertEqual(str(ctx.exception), record_space.ERR_BAD_COOKIES)

    def test_write_cookie_file_is_0600_netscape_and_never_printed(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cookies.txt")
            out = record_space.write_cookie_file(path, AUTH, CT0)
            self.assertEqual(out, path)
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode, 0o600)
            text = Path(path).read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# Netscape HTTP Cookie File"))
            self.assertIn(f".x.com\tTRUE\t/\tTRUE\t0\tauth_token\t{AUTH}", text)
            self.assertIn(f".x.com\tTRUE\t/\tTRUE\t0\tct0\t{CT0}", text)
            self.assertIn(f".twitter.com\tTRUE\t/\tTRUE\t0\tauth_token\t{AUTH}", text)

    def test_timeout_minutes_clamped(self):
        self.assertEqual(record_space.parse_timeout_minutes(""), 345)
        self.assertEqual(record_space.parse_timeout_minutes("30"), 30)
        self.assertEqual(record_space.parse_timeout_minutes("999"), 345)
        self.assertEqual(record_space.parse_timeout_minutes("0"), 1)
        self.assertEqual(record_space.parse_timeout_minutes("abc"), 345)

    def test_build_filename_and_safe_name(self):
        self.assertEqual(record_space.safe_name('a/b:c*?"<>|'), "a b c")
        name = record_space.build_filename("아라하시 타비", "2026-12-23", "저녁/수다: 스페이스?", SPACE_ID)
        self.assertEqual(name, "아라하시 타비 2026-12-23 저녁 수다 스페이스.m4a")
        self.assertEqual(record_space.build_filename("", "2026-12-23", "", SPACE_ID), f"스페이스_{SPACE_ID} 2026-12-23 스페이스 {SPACE_ID}.m4a")


class XApiTests(unittest.TestCase):
    def test_fetch_space_metadata_and_headers(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append({"url": url, "headers": dict(headers or {})})
            return 200, json.dumps(audio_space_json()).encode(), {}

        meta = record_space.fetch_space_metadata(SPACE_ID, (AUTH, CT0), http=fake_http)
        self.assertEqual(meta["id"], SPACE_ID)
        self.assertEqual(meta["title"], "저녁 수다 스페이스")
        self.assertEqual(meta["state"], "Running")
        self.assertEqual(meta["state_key"], "running")
        self.assertEqual(meta["media_key"], "28_1234567890")
        self.assertEqual(meta["creator_handle"], "ArahashiTabi")
        self.assertEqual(meta["creator_name"], "아라하시 타비")
        self.assertEqual(calls[0]["headers"]["x-csrf-token"], CT0)
        self.assertEqual(calls[0]["headers"]["cookie"], f"auth_token={AUTH}; ct0={CT0}")
        parsed = urllib.parse.urlsplit(calls[0]["url"])
        self.assertTrue(parsed.path.startswith("/i/api/graphql/"))
        self.assertTrue(parsed.path.endswith("/AudioSpaceById"))
        self.assertIn("id", urllib.parse.parse_qs(parsed.query)["variables"][0])
        self.assertIn(SPACE_ID, urllib.parse.parse_qs(parsed.query)["variables"][0])

    def test_fetch_space_metadata_auth_errors(self):
        def unauthorized(url, method="GET", headers=None, data=None, timeout=60):
            return 401, b"{}", {}

        with self.assertRaises(record_space.CookieError) as ctx:
            record_space.fetch_space_metadata(SPACE_ID, (AUTH, CT0), http=unauthorized)
        self.assertEqual(str(ctx.exception), record_space.ERR_AUTH)

        def denied(url, method="GET", headers=None, data=None, timeout=60):
            return 200, json.dumps({"errors": [{"message": "Authorization: Denied by access control"}]}).encode(), {}

        with self.assertRaises(record_space.CookieError):
            record_space.fetch_space_metadata(SPACE_ID, (AUTH, CT0), http=denied)

    def test_fetch_space_metadata_rate_limit(self):
        with self.assertRaises(record_space.SpaceError) as ctx:
            record_space.fetch_space_metadata(
                SPACE_ID, (AUTH, CT0), http=lambda *a, **k: (429, b"{}", {})
            )
        self.assertEqual(str(ctx.exception), record_space.ERR_RATE_LIMIT)

    def test_fetch_space_metadata_tries_second_query_id_on_404(self):
        urls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            urls.append(url)
            if "zm3JmUpYWDXIUsf_33-ZrA" in url:
                return 404, b"{}", {}
            return 200, json.dumps(audio_space_json()).encode(), {}

        meta = record_space.fetch_space_metadata(SPACE_ID, (AUTH, CT0), http=fake_http)
        self.assertEqual(meta["id"], SPACE_ID)
        self.assertEqual(len(urls), 2)
        self.assertIn("pCUWlI5FNL7ROBjmBsH3Zw", urls[1])

    def test_fetch_space_metadata_not_found(self):
        with self.assertRaises(record_space.SpaceError) as ctx:
            record_space.fetch_space_metadata(
                SPACE_ID, (AUTH, CT0), http=lambda *a, **k: (404, b"{}", {})
            )
        self.assertIn("찾지 못했어요", str(ctx.exception))

    def test_resolve_stream_url(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append(url)
            return 200, json.dumps({"source": {"location": STREAM_URL}}).encode(), {}

        out = record_space.resolve_stream_url("28_1234567890", (AUTH, CT0), http=fake_http)
        self.assertEqual(out, STREAM_URL)
        self.assertIn("/i/api/1.1/live_video_stream/status/28_1234567890", calls[0])

    def test_resolve_stream_url_missing_source(self):
        with self.assertRaises(record_space.SpaceError):
            record_space.resolve_stream_url(
                "28_1", (AUTH, CT0), http=lambda *a, **k: (200, json.dumps({"source": {}}).encode(), {})
            )

    def test_validate_space_state(self):
        record_space.validate_space_state({"state": "Running", "state_key": "running"})
        with self.assertRaises(record_space.SpaceEndedError) as ctx:
            record_space.validate_space_state({"state": "Ended", "state_key": "ended"})
        self.assertEqual(str(ctx.exception), record_space.ERR_ENDED)
        with self.assertRaises(record_space.SpaceEndedError):
            record_space.validate_space_state({"state": "TimedOut", "state_key": "timedout"})
        with self.assertRaises(record_space.SpaceNotStartedError) as ctx:
            record_space.validate_space_state(
                {"state": "NotStarted", "state_key": "notstarted", "scheduled_start": 1798000000000}
            )
        self.assertIn("아직 시작 전", str(ctx.exception))
        self.assertIn("KST", str(ctx.exception))
        with self.assertRaises(record_space.SpaceError):
            record_space.validate_space_state({"state": "Paused", "state_key": "paused"})


class RecordAudioTests(unittest.TestCase):
    def test_build_ffmpeg_record_cmd(self):
        cmd = record_space.build_ffmpeg_record_cmd(STREAM_URL, "/tmp/out.m4a", 20700)
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("-vn", cmd)
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-t") + 1], "20700")
        self.assertEqual(cmd[cmd.index("-movflags") + 1], "+faststart")
        self.assertEqual(cmd[-1], "/tmp/out.m4a")
        enc = record_space.build_ffmpeg_record_cmd(STREAM_URL, "/tmp/out.m4a", 60, copy_audio=False)
        self.assertEqual(enc[enc.index("-c:a") + 1], "aac")
        self.assertEqual(enc[enc.index("-b:a") + 1], "128k")

    def test_record_space_audio_success(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout="3600.0\n", stderr="")
            Path(cmd[-1]).write_bytes(b"audio" * 100)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "space.m4a")
            res = record_space.record_space_audio(STREAM_URL, out, 20700, runner=runner)
            self.assertEqual(res["duration"], 3600.0)
            self.assertEqual(len(res["attempts"]), 1)
            ffmpeg_cmd = [c for c in calls if c[0] == "ffmpeg"][0]
            self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index("-t") + 1], "20700")

    def test_record_space_audio_retries_with_aac_encode(self):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                exists = os.path.exists(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0, stdout=("120.0\n" if exists and b"aac" in Path(cmd[-1]).read_bytes() else "0\n"), stderr="")
            if cmd[0] == "ffmpeg":
                if "copy" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Could not find tag for codec aac")
                Path(cmd[-1]).write_bytes(b"aac-encoded-data")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "space.m4a")
            res = record_space.record_space_audio(STREAM_URL, out, 600, runner=runner)
            self.assertEqual(res["duration"], 120.0)
            self.assertEqual(len(res["attempts"]), 2)
            ffmpegs = [c for c in calls if c[0] == "ffmpeg"]
            self.assertEqual(ffmpegs[1][ffmpegs[1].index("-c:a") + 1], "aac")

    def test_record_space_audio_failure_message(self):
        def runner(cmd, capture_output=True, timeout=None):
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout="0\n", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP error 404 Not Found")

        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(record_space.SpaceError) as ctx:
                record_space.record_space_audio(STREAM_URL, os.path.join(d, "x.m4a"), 10, runner=runner)
            self.assertIn("ffmpeg 녹음에 실패했어요", str(ctx.exception))
            self.assertIn("404", str(ctx.exception))

    def test_real_ffmpeg_records_local_hls_to_m4a(self):
        with tempfile.TemporaryDirectory() as d:
            playlist = os.path.join(d, "playlist.m3u8")
            gen = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    "-c:a", "aac", "-b:a", "64k",
                    "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
                    "-hls_segment_filename", os.path.join(d, "seg%d.ts"),
                    playlist,
                ],
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(gen.returncode, 0, gen.stderr.decode("utf-8", "replace")[:400])
            out = os.path.join(d, "recorded.m4a")
            res = record_space.record_space_audio(playlist, out, 30)
            self.assertGreater(res["duration"], 1.0)
            self.assertGreater(os.path.getsize(out), 1000)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", out],
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(probe.returncode, 0)
            self.assertEqual(probe.stdout.decode().strip(), "aac")


class PayloadTests(unittest.TestCase):
    def test_start_done_error_payloads(self):
        meta = {"title": "저녁 수다", "url": SPACE_URL, "creator_handle": "ArahashiTabi"}
        start = record_space.build_start_payload(meta, "아라하시 타비")
        embed = start["embeds"][0]
        self.assertEqual(embed["title"], "🎙️ 스페이스 녹음 시작 · 아라하시 타비")
        self.assertIn("저녁 수다", embed["description"])
        self.assertIn(SPACE_URL, embed["description"])
        self.assertIn("@ArahashiTabi", embed["description"])

        done = record_space.build_done_payload(
            {
                "member": "아라하시 타비",
                "title": "저녁 수다",
                "url": SPACE_URL,
                "drive_email": "tabilove.0907.bboong@gmail.com",
                "folder": "X 스페이스 / 아라하시 타비 / 2026-12-23",
                "folder_link": "https://drive.google.com/drive/folders/folder1",
                "file": "아라하시 타비 2026-12-23 저녁 수다.m4a",
                "file_link": "https://drive.google.com/file/d/file1/view",
                "duration": 3725,
                "size": 12 * 1024 * 1024,
            }
        )["embeds"][0]
        self.assertEqual(done["title"], "🎙️ 스페이스 녹음 완료 · 아라하시 타비")
        self.assertIn("tabilove.0907.bboong@gmail.com", done["description"])
        self.assertNotIn("yongjiarc@gmail.com", done["description"])
        self.assertIn("https://drive.google.com/file/d/file1/view", done["description"])
        self.assertIn("https://drive.google.com/drive/folders/folder1", done["description"])
        self.assertIn("01:02:05", done["description"])
        self.assertIn("12.0MB", done["description"])

        err = record_space.build_error_payload("아라하시 타비", SPACE_URL, record_space.ERR_AUTH)["embeds"][0]
        self.assertEqual(err["title"], "❌ 스페이스 녹음 실패 · 아라하시 타비")
        self.assertIn(record_space.ERR_AUTH, err["description"])


def drive_http(calls, folder_map=None, quota_primary_free=15 * 1024**3, upload_size="9000000"):
    """가짜 Drive/GraphQL/스트림 HTTP — 실제 네트워크를 타지 않는다."""
    folder_map = dict(folder_map or {})
    created = {"n": 0}
    upload_name = {"name": "space.m4a"}

    def fake_http(url, method="GET", headers=None, data=None, timeout=60):
        calls.append({"url": url, "method": method, "headers": dict(headers or {}), "data": data})
        if graphql_url() in url:
            return 200, json.dumps(audio_space_json()).encode(), {}
        if "live_video_stream/status/" in url:
            return 200, json.dumps({"source": {"location": STREAM_URL}}).encode(), {}
        if "oauth2.googleapis.com/token" in url:
            return 500, b"{}", {}
        if "about?" in url:
            return 200, json.dumps(
                {"storageQuota": {"limit": str(15 * 1024**3), "usage": "0"}, "user": {"emailAddress": "yongjiarc@gmail.com"}}
            ).encode(), {}
        if method == "GET" and "/files?q=" in url:
            q = urllib.parse.unquote(url)
            for name, fid in folder_map.items():
                if f"name = '{name}'" in q:
                    return 200, json.dumps({"files": [{"id": fid, "name": name}]}).encode(), {}
            return 200, json.dumps({"files": []}).encode(), {}
        if method == "POST" and "/files?fields=id,name" in url:
            created["n"] += 1
            meta = json.loads((data or b"{}").decode("utf-8"))
            fid = f"newfold{created['n']}"
            folder_map[meta.get("name")] = fid
            return 200, json.dumps({"id": fid, "name": meta.get("name")}).encode(), {}
        if method == "POST" and "uploadType=resumable" in url:
            upload_name["name"] = json.loads((data or b"{}").decode()).get("name") or "space.m4a"
            return 200, b"", {"Location": "https://upload.example/session/1"}
        if method == "PUT" and url == "https://upload.example/session/1":
            return 200, json.dumps(
                {"id": "file1", "name": upload_name["name"], "webViewLink": "https://drive.google.com/file/d/file1/view", "size": upload_size}
            ).encode(), {}
        return 500, b"", {}

    return fake_http


class RunFlowTests(unittest.TestCase):
    def _drive_kwargs(self, calls, quota_primary_free=15 * 1024**3, refreshes=None):
        def token_getter(cid, sec, refresh, http=None):
            if refreshes is not None:
                refreshes.append(refresh)
            return "tok-main" if refresh == "r1" else "tok-backup"

        def quota_getter(token, http=None):
            if token == "tok-main":
                return {"email": "yongjiarc@gmail.com", "limit": 15 * 1024**3, "usage": 15 * 1024**3 - quota_primary_free, "free": quota_primary_free}
            return {"email": "tabilove.0907.bboong@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3}

        return dict(http=drive_http(calls, quota_primary_free=quota_primary_free), token_getter=token_getter, quota_getter=quota_getter)

    def _runner(self, duration="3725.0"):
        calls = []

        def runner(cmd, capture_output=True, timeout=None):
            calls.append(cmd)
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{duration}\n", stderr="")
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"m4a-audio" * 2000)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

        return runner, calls

    def test_run_direct_recording_uploads_to_member_date_folder_and_dms(self):
        http_calls = []
        dms = []
        refreshes = []
        runner, runner_calls = self._runner()
        before = set(os.listdir(tempfile.gettempdir()))
        out = record_space.run(
            env_obj(),
            dm_sender=lambda token, uid, payload: dms.append({"token": token, "uid": uid, "payload": payload}) or True,
            runner=runner,
            **self._drive_kwargs(http_calls, refreshes=refreshes),
        )
        after = set(os.listdir(tempfile.gettempdir()))
        self.assertEqual([n for n in after - before if n.startswith("x-space-")], [])
        self.assertTrue(out["ok"])
        self.assertEqual(out["space_id"], SPACE_ID)
        self.assertEqual(out["member"], "아라하시 타비")
        self.assertEqual(out["title"], "저녁 수다 스페이스")
        self.assertEqual(out["folder"], "X 스페이스 / 아라하시 타비 / 2026-12-23")
        # X 스페이스는 tabilove.0907.bboong@gmail.com 전용 — yongjiarc 토큰(r1)은 아예 쓰지 않는다
        self.assertEqual(out["drive_email"], "tabilove.0907.bboong@gmail.com")
        self.assertEqual(refreshes, ["r2"])
        self.assertEqual(out["file_link"], "https://drive.google.com/file/d/file1/view")
        self.assertEqual(out["duration"], 3725)
        self.assertTrue(out["dm_sent"])
        self.assertEqual(len(dms), 2)
        self.assertEqual(dms[0]["payload"]["embeds"][0]["title"], "🎙️ 스페이스 녹음 시작 · 아라하시 타비")
        self.assertEqual(dms[1]["payload"]["embeds"][0]["title"], "🎙️ 스페이스 녹음 완료 · 아라하시 타비")
        done_desc = dms[1]["payload"]["embeds"][0]["description"]
        self.assertIn("tabilove.0907.bboong@gmail.com", done_desc)
        self.assertNotIn("yongjiarc@gmail.com", done_desc)
        self.assertEqual(dms[1]["uid"], OWNER)
        blob = json.dumps(dms, ensure_ascii=False)
        self.assertNotIn(AUTH, blob)
        self.assertNotIn(CT0, blob)

        folder_queries = [urllib.parse.unquote(c["url"]) for c in http_calls if c["method"] == "GET" and "/files?q=" in c["url"]]
        self.assertTrue(any("name = 'X 스페이스'" in q and "'root' in parents" in q for q in folder_queries))
        self.assertTrue(any("name = '아라하시 타비'" in q for q in folder_queries))
        self.assertTrue(any("name = '2026-12-23'" in q for q in folder_queries))
        upload_post = next(c for c in http_calls if "uploadType=resumable" in c["url"])
        self.assertEqual(upload_post["headers"]["X-Upload-Content-Type"], "audio/mp4")
        upload_meta = json.loads(upload_post["data"].decode())
        self.assertEqual(upload_meta["name"], "아라하시 타비 2026-12-23 저녁 수다 스페이스.m4a")
        ffmpeg_cmd = next(c for c in runner_calls if c[0] == "ffmpeg")
        self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index("-t") + 1], str(345 * 60))
        self.assertIn(STREAM_URL, ffmpeg_cmd)

    def test_run_dry_run_validates_without_upload_or_dm(self):
        http_calls = []
        dms = []
        out = record_space.run(
            env_obj(DRY_RUN="true"),
            dm_sender=lambda *a: dms.append(a) or True,
            runner=self._runner()[0],
            **self._drive_kwargs(http_calls),
        )
        self.assertTrue(out["ok"])
        self.assertTrue(out["dry_run"])
        self.assertTrue(out["stream_found"])
        self.assertEqual(dms, [])
        self.assertFalse(any("googleapis.com" in c["url"] for c in http_calls))

    def test_run_dry_run_skips_dm_on_failure_in_main(self):
        with mock.patch.dict(os.environ, {"SPACE_URL": SPACE_URL, "X_AUTH_TOKEN": "", "X_CT0": "", "DRY_RUN": "true"}, clear=False):
            code = record_space.main(["--dry-run"])
        self.assertEqual(code, 1)

    def test_run_missing_cookies_fails_before_network(self):
        calls = []
        with self.assertRaises(record_space.CookieError) as ctx:
            record_space.run(env_obj(X_AUTH_TOKEN="", X_CT0=""), http=lambda *a, **k: calls.append(a), dm_sender=lambda *a: True)
        self.assertIn("X_AUTH_TOKEN", str(ctx.exception))
        self.assertEqual(calls, [])

    def test_run_ended_space_reports_archive_unsupported(self):
        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            return 200, json.dumps(audio_space_json(state="Ended", media_key="")).encode(), {}

        with self.assertRaises(record_space.SpaceEndedError) as ctx:
            record_space.run(env_obj(), http=fake_http, dm_sender=lambda *a: True, runner=self._runner()[0])
        self.assertEqual(str(ctx.exception), record_space.ERR_ENDED)

    def test_run_uses_space_drive_even_when_primary_is_full_or_empty(self):
        http_calls = []
        dms = []
        refreshes = []
        out = record_space.run(
            env_obj(),
            dm_sender=lambda *a: dms.append(a) or True,
            runner=self._runner()[0],
            **self._drive_kwargs(http_calls, quota_primary_free=0, refreshes=refreshes),
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["drive_email"], "tabilove.0907.bboong@gmail.com")
        self.assertEqual(refreshes, ["r2"])

    def test_run_missing_space_drive_token_fails_clearly_without_upload(self):
        google_calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            if "googleapis.com" in url or "google.com" in url:
                google_calls.append(url)
            if graphql_url() in url:
                return 200, json.dumps(audio_space_json()).encode(), {}
            if "live_video_stream/status/" in url:
                return 200, json.dumps({"source": {"location": STREAM_URL}}).encode(), {}
            return 500, b"", {}

        with self.assertRaises(cut.CutError) as ctx:
            record_space.run(
                env_obj(GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP=""),
                http=fake_http,
                dm_sender=lambda *a: True,
                runner=self._runner()[0],
            )
        self.assertIn("GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP", str(ctx.exception))
        self.assertIn("tabilove.0907.bboong@gmail.com", str(ctx.exception))
        self.assertEqual(google_calls, [], "드라이브에 아무 요청도 하지 않는다")

    def test_run_wrong_space_drive_account_fails_clearly_without_upload(self):
        http_calls = []
        kwargs = self._drive_kwargs(http_calls)
        kwargs["quota_getter"] = lambda token, http=None: {
            "email": "yongjiarc@gmail.com",
            "limit": 15 * 1024**3,
            "usage": 0,
            "free": 15 * 1024**3,
        }
        with self.assertRaises(cut.CutError) as ctx:
            record_space.run(env_obj(), dm_sender=lambda *a: True, runner=self._runner()[0], **kwargs)
        self.assertIn("tabilove.0907.bboong@gmail.com", str(ctx.exception))
        self.assertFalse(any("uploadType=resumable" in c["url"] for c in http_calls), "yongjiarc 로 업로드하지 않는다")
        self.assertFalse(any("/files?q=" in c["url"] for c in http_calls), "yongjiarc 에 폴더도 만들지 않는다")

    def test_pick_space_drive_account_checks_quota(self):
        ok = record_space.pick_space_drive_account(
            env_obj(),
            10 * 1024 * 1024,
            token_getter=lambda cid, sec, refresh, http=None: "tok-backup" if refresh == "r2" else "tok-main",
            quota_getter=lambda token, http=None: {"email": "tabilove.0907.bboong@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3},
        )
        self.assertEqual(ok["email"], "tabilove.0907.bboong@gmail.com")
        self.assertEqual(ok["kind"], "space")
        with self.assertRaises(cut.CutError) as ctx:
            record_space.pick_space_drive_account(
                env_obj(),
                10 * 1024 * 1024,
                token_getter=lambda cid, sec, refresh, http=None: "tok-backup",
                quota_getter=lambda token, http=None: {"email": "tabilove.0907.bboong@gmail.com", "limit": 15 * 1024**3, "usage": 15 * 1024**3 - 1024, "free": 1024},
            )
        self.assertIn("용량이 부족", str(ctx.exception))

    def test_run_falls_back_to_ytdlp_when_graphql_fails(self):
        http_calls = []
        dms = []
        ytdlp_calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            http_calls.append({"url": url, "method": method, "headers": dict(headers or {}), "data": data})
            if "AudioSpaceById" in url:
                return 404, b"{}", {}
            if "about?" in url:
                return 200, json.dumps({"storageQuota": {"limit": str(15 * 1024**3), "usage": "0"}, "user": {"emailAddress": "yongjiarc@gmail.com"}}).encode(), {}
            if method == "GET" and "/files?q=" in url:
                return 200, json.dumps({"files": [{"id": "fold1", "name": "x"}]}).encode(), {}
            if method == "POST" and "uploadType=resumable" in url:
                return 200, b"", {"Location": "https://upload.example/session/1"}
            if method == "PUT" and url == "https://upload.example/session/1":
                return 200, json.dumps({"id": "f2", "name": "space.m4a", "webViewLink": "https://drive.google.com/file/d/f2/view", "size": "9000000"}).encode(), {}
            return 500, b"", {}

        def ytdlp_runner(cmd, capture_output=True, timeout=None):
            ytdlp_calls.append(cmd)
            if "--dump-single-json" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "id": SPACE_ID,
                            "title": "yt-dlp 제목",
                            "uploader": "아라하시 타비",
                            "uploader_id": "ArahashiTabi",
                            "live_status": "is_live",
                            "timestamp": 1798000000,
                            "formats": [{"url": STREAM_URL}],
                        }
                    ),
                    stderr="",
                )
            tmpl = cmd[cmd.index("-o") + 1]
            Path(tmpl.replace("%(ext)s", "m4a")).write_bytes(b"ytdlp-audio" * 500)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        out = record_space.run(
            env_obj(MEMBER_NAME=""),
            http=fake_http,
            dm_sender=lambda *a: dms.append(a) or True,
            runner=self._runner(duration="60.0")[0],
            ytdlp_runner=ytdlp_runner,
            token_getter=lambda cid, sec, refresh, http=None: "tok-backup" if refresh == "r2" else "tok-main",
            quota_getter=lambda token, http=None: {"email": "tabilove.0907.bboong@gmail.com", "limit": 15 * 1024**3, "usage": 0, "free": 15 * 1024**3},
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "ytdlp")
        self.assertEqual(out["drive_email"], "tabilove.0907.bboong@gmail.com")
        self.assertEqual(out["title"], "yt-dlp 제목")
        self.assertEqual(out["member"], "@ArahashiTabi")
        self.assertEqual(len(ytdlp_calls), 2)
        self.assertIn("--cookies", ytdlp_calls[0])
        self.assertNotIn(STREAM_URL, json.dumps(ytdlp_calls, ensure_ascii=False))


class ModalVaultTests(unittest.TestCase):
    VAULT_TOKEN = "vault-test-token-xyz"

    def _parse_multipart(self, content_type, data):
        boundary = content_type.split("boundary=")[1]
        parts = {}
        for part in data.split(("--" + boundary).encode())[1:]:
            if part.startswith(b"--"):
                break
            head, sep, body = part.partition(b"\r\n\r\n")
            if not sep:
                continue
            if body.endswith(b"\r\n"):
                body = body[:-2]
            name = re.search(r'name="([^"]+)"', head.decode("utf-8")).group(1)
            parts[name] = body
        return parts

    def _vault_http(self, calls, fallback=None, status=200, detail=None, bad_sha=False):
        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            if url.endswith("/upload") and "modal.run" in url:
                calls.append({"url": url, "method": method, "headers": dict(headers or {}), "data": data, "timeout": timeout})
                if status != 200:
                    return status, json.dumps({"detail": detail or "unauthorized"}).encode(), {}
                parts = self._parse_multipart(headers["Content-Type"], data)
                sha = hashlib.sha256(parts["file"]).hexdigest()
                if bad_sha:
                    sha = "0" * 64
                payload = {
                    "ok": True,
                    "path": f"{parts['folder'].decode()}/{parts['filename'].decode()}",
                    "folder": parts["folder"].decode().split("/")[0],
                    "subfolder": "/".join(parts["folder"].decode().split("/")[1:]),
                    "name": parts["filename"].decode(),
                    "size": len(parts["file"]),
                    "sha256": sha,
                }
                return 200, json.dumps(payload).encode(), {}
            if fallback is not None:
                return fallback(url, method=method, headers=headers, data=data, timeout=timeout)
            return 500, b"", {}

        return fake_http

    def test_build_vault_folder_and_filename_match_drive_when_short(self):
        self.assertEqual(record_space.build_vault_folder("아라하시 타비", "2026-12-23"), "spaces/아라하시 타비/2026-12-23")
        self.assertEqual(
            record_space.build_vault_filename("아라하시 타비", "2026-12-23", "저녁 수다", SPACE_ID),
            record_space.build_filename("아라하시 타비", "2026-12-23", "저녁 수다", SPACE_ID),
        )

    def test_build_vault_names_strip_forbidden_chars_dots_and_cap_200_bytes(self):
        dirty = "제목..: *?/<>| 입니다\u200d❤️🔥"
        folder = record_space.build_vault_folder("한/글", "2026-12-23")
        self.assertTrue(folder.startswith("spaces/"))
        self.assertEqual(folder.count("/"), 2)
        for seg in folder.split("/"):
            self.assertNotIn("..", seg)
            self.assertFalse(seg.startswith("."))
            self.assertLessEqual(len(seg.encode("utf-8")), 200)
        long_title = "가나다라마바사" * 40
        name = record_space.build_vault_filename("아라하시 타비", "2026-12-23", long_title, SPACE_ID)
        self.assertTrue(name.endswith(".m4a"))
        self.assertLessEqual(len(name.encode("utf-8")), 200)
        self.assertNotIn("..", name)
        name2 = record_space.build_vault_filename("아라하시 타비", "2026-12-23", dirty, SPACE_ID)
        for ch in '/\\<>:"|?*':
            self.assertNotIn(ch, name2)
        self.assertNotIn("\u200d", name2)
        self.assertLessEqual(len(name2.encode("utf-8")), 200)

    def test_upload_to_modal_vault_skips_without_token(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.m4a")
            Path(path).write_bytes(b"audio")
            out = record_space.upload_to_modal_vault(
                env_obj(MEDIA_VAULT_TOKEN=""), path, "아라하시 타비", "2026-12-23", space_id=SPACE_ID, http=lambda *a, **k: calls.append(a)
            )
        self.assertTrue(out["skipped"])
        self.assertEqual(calls, [])

    def test_upload_to_modal_vault_posts_multipart_and_verifies_sha256(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.m4a")
            Path(path).write_bytes(b"m4a-audio" * 100)
            out = record_space.upload_to_modal_vault(
                env_obj(MEDIA_VAULT_TOKEN=self.VAULT_TOKEN), path, "아라하시 타비", "2026-12-23", space_id=SPACE_ID, http=self._vault_http(calls)
            )
        self.assertFalse(out["skipped"])
        self.assertEqual(out["folder"], "spaces/아라하시 타비/2026-12-23")
        self.assertEqual(out["path"], "spaces/아라하시 타비/2026-12-23/아라하시 타비 2026-12-23 스페이스 1ZkKzjkVwzLKv.m4a")
        self.assertTrue(out["verified"])
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["url"], record_space.MODAL_VAULT_URL + "/upload")
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["headers"]["Authorization"], "Bearer " + self.VAULT_TOKEN)
        parts = self._parse_multipart(call["headers"]["Content-Type"], call["data"])
        self.assertEqual(parts["folder"].decode(), "spaces/아라하시 타비/2026-12-23")
        self.assertTrue(parts["filename"].decode().endswith(".m4a"))
        self.assertEqual(parts["file"], b"m4a-audio" * 100)
        self.assertNotIn(self.VAULT_TOKEN, json.dumps(out, ensure_ascii=False))

    def test_upload_to_modal_vault_reports_error_without_leaking_token(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.m4a")
            Path(path).write_bytes(b"audio")
            with self.assertRaises(record_space.SpaceError) as ctx:
                record_space.upload_to_modal_vault(
                    env_obj(MEDIA_VAULT_TOKEN=self.VAULT_TOKEN), path, "아라하시 타비", "2026-12-23", space_id=SPACE_ID,
                    http=self._vault_http(calls, status=500, detail="upload failed: OSError"),
                )
        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertIn("upload failed", str(ctx.exception))
        self.assertNotIn(self.VAULT_TOKEN, str(ctx.exception))

    def test_run_uploads_drive_and_modal_vault_and_dms_both(self):
        drive_calls = []
        dms = []
        runner, _ = RunFlowTests()._runner()
        kwargs = RunFlowTests()._drive_kwargs(drive_calls)
        drive_http_fn = kwargs["http"]
        modal_calls = []
        kwargs["http"] = self._vault_http(modal_calls, fallback=drive_http_fn)
        out = record_space.run(
            env_obj(MEDIA_VAULT_TOKEN=self.VAULT_TOKEN),
            dm_sender=lambda *a: dms.append(a) or True,
            runner=runner,
            **kwargs,
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["drive_email"], "tabilove.0907.bboong@gmail.com")
        self.assertTrue(out["file_link"].startswith("https://drive.google.com/file/d/"))
        self.assertEqual(out["modal_path"], "spaces/아라하시 타비/2026-12-23/아라하시 타비 2026-12-23 저녁 수다 스페이스.m4a")
        self.assertTrue(out["modal_verified"])
        self.assertEqual(out["drive_error"], "")
        self.assertEqual(out["modal_error"], "")
        self.assertEqual(len(modal_calls), 1)
        done_desc = dms[1][2]["embeds"][0]["description"]
        self.assertIn("tabilove.0907.bboong@gmail.com", done_desc)
        self.assertIn("media-vault", done_desc)
        self.assertIn(out["modal_path"], done_desc)
        self.assertNotIn(self.VAULT_TOKEN, json.dumps(dms, ensure_ascii=False))
        self.assertNotIn(self.VAULT_TOKEN, json.dumps(out, ensure_ascii=False))

    def test_run_modal_failure_never_breaks_drive_backup(self):
        drive_calls = []
        dms = []
        runner, _ = RunFlowTests()._runner()
        kwargs = RunFlowTests()._drive_kwargs(drive_calls)
        modal_calls = []
        kwargs["http"] = self._vault_http(modal_calls, fallback=kwargs["http"], status=503, detail="temporarily unavailable")
        out = record_space.run(
            env_obj(MEDIA_VAULT_TOKEN=self.VAULT_TOKEN),
            dm_sender=lambda *a: dms.append(a) or True,
            runner=runner,
            **kwargs,
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["drive_email"], "tabilove.0907.bboong@gmail.com")
        self.assertTrue(out["file_link"].startswith("https://drive.google.com/file/d/"))
        self.assertEqual(out["modal_path"], "")
        self.assertIn("HTTP 503", out["modal_error"])
        self.assertTrue(out["dm_sent"])
        done_desc = dms[1][2]["embeds"][0]["description"]
        self.assertIn("media-vault 업로드 실패", done_desc)
        self.assertIn("drive.google.com", done_desc)

    def test_run_drive_failure_still_uploads_to_modal_vault(self):
        drive_calls = []
        dms = []
        runner, _ = RunFlowTests()._runner()
        kwargs = RunFlowTests()._drive_kwargs(drive_calls)
        drive_http_fn = kwargs["http"]
        # 드라이브 용량 조회 실패 → 드라이브 업로드만 실패
        kwargs["quota_getter"] = lambda token, http=None: None
        modal_calls = []
        kwargs["http"] = self._vault_http(modal_calls, fallback=drive_http_fn)
        out = record_space.run(
            env_obj(MEDIA_VAULT_TOKEN=self.VAULT_TOKEN),
            dm_sender=lambda *a: dms.append(a) or True,
            runner=runner,
            **kwargs,
        )
        self.assertTrue(out["ok"])
        self.assertIn("용량을 확인하지 못했어요", out["drive_error"])
        self.assertEqual(out["drive_email"], "")
        self.assertEqual(out["file_link"], "")
        self.assertEqual(out["modal_path"], "spaces/아라하시 타비/2026-12-23/아라하시 타비 2026-12-23 저녁 수다 스페이스.m4a")
        self.assertTrue(out["modal_verified"])
        self.assertEqual(len(modal_calls), 1)
        done_desc = dms[1][2]["embeds"][0]["description"]
        self.assertIn("드라이브 업로드 실패", done_desc)
        self.assertIn(out["modal_path"], done_desc)

    def test_run_both_uploads_failing_raises_cut_error(self):
        drive_calls = []
        runner, _ = RunFlowTests()._runner()
        kwargs = RunFlowTests()._drive_kwargs(drive_calls)
        kwargs["quota_getter"] = lambda token, http=None: None
        modal_calls = []
        kwargs["http"] = self._vault_http(modal_calls, fallback=kwargs["http"], status=500, detail="upload failed: OSError")
        with self.assertRaises(cut.CutError) as ctx:
            record_space.run(
                env_obj(MEDIA_VAULT_TOKEN=self.VAULT_TOKEN),
                dm_sender=lambda *a: True,
                runner=runner,
                **kwargs,
            )
        self.assertIn("용량을 확인하지 못했어요", str(ctx.exception))
        self.assertEqual(len(modal_calls), 1, "드라이브가 실패해도 media-vault 업로드는 시도한다")


class EnsureYtdlpTests(unittest.TestCase):
    def test_returns_true_when_ytdlp_present(self):
        with mock.patch.object(record_space.shutil, "which", return_value="/usr/bin/yt-dlp"):
            self.assertTrue(record_space.ensure_ytdlp({"YTDLP_AUTO_INSTALL": "1"}))

    def test_skips_install_without_auto_flag(self):
        with mock.patch.object(record_space.shutil, "which", return_value=None):
            with mock.patch.object(record_space.subprocess, "run") as run_mock:
                self.assertFalse(record_space.ensure_ytdlp({}))
        run_mock.assert_not_called()

    def test_installs_only_when_auto_flag_on(self):
        proc = subprocess.CompletedProcess(["pip"], 0, stdout="", stderr="")
        with mock.patch.object(record_space.shutil, "which", side_effect=[None, "/usr/local/bin/yt-dlp", "/usr/local/bin/yt-dlp"]):
            with mock.patch.object(record_space.subprocess, "run", return_value=proc) as run_mock:
                self.assertTrue(record_space.ensure_ytdlp({"YTDLP_AUTO_INSTALL": "1"}))
        cmd = run_mock.call_args[0][0]
        self.assertEqual(cmd[1:4], ["-m", "pip", "install"])
        self.assertIn("yt-dlp", cmd)

    def test_returns_false_when_install_fails(self):
        proc = subprocess.CompletedProcess(["pip"], 1, stdout="", stderr="boom")
        with mock.patch.object(record_space.shutil, "which", return_value=None):
            with mock.patch.object(record_space.subprocess, "run", return_value=proc):
                self.assertFalse(record_space.ensure_ytdlp({"YTDLP_AUTO_INSTALL": "true"}))


if __name__ == "__main__":
    unittest.main()
