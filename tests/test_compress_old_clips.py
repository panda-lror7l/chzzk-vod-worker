import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import compress_old_clips as comp  # noqa: E402
import cut  # noqa: E402

NOW = datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc)


def iso_days_ago(days, now=NOW):
    return (now - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def clip_info(file_id, name, *, days_ago=5, size=10000, app_props=None, mime="video/mp4"):
    return {
        "id": file_id,
        "name": name,
        "mimeType": mime,
        "size": str(size),
        "createdTime": iso_days_ago(days_ago),
        "parents": ["folderTabi"],
        "appProperties": app_props or {},
    }


class HelperTests(unittest.TestCase):
    def test_is_compressed_file_by_prop_or_name(self):
        self.assertTrue(comp.is_compressed_file({"name": "a.mp4", "appProperties": {"compressed": "true"}}))
        self.assertTrue(comp.is_compressed_file({"name": "a.mp4", "appProperties": {"compressed": "TRUE"}}))
        self.assertTrue(comp.is_compressed_file({"name": "아라하시 타비 2026-12-21 클립 00-00-30~00-02-30 [압축].mp4"}))
        self.assertTrue(comp.is_compressed_file({"name": "a 클립 [압축] .mp4"}))
        self.assertFalse(comp.is_compressed_file({"name": "a 클립.mp4"}))
        self.assertFalse(comp.is_compressed_file({"name": "a 클립.mp4", "appProperties": {"compressed": "false"}}))
        self.assertFalse(comp.is_compressed_file({"name": "a 클립.mp4", "appProperties": {}}))

    def test_full_recording_names_are_not_clips(self):
        self.assertTrue(comp.is_full_recording_name("아라하시 타비 2026-12-22 마지막10분 07-15-43~07-25-41.mp4"))
        self.assertTrue(comp.is_full_recording_name("아라하시 타비 2026-12-21 마지막 10분 00-01-23~00-11-23.mp4"))
        self.assertTrue(comp.is_full_recording_name("아라하시 타비 2026-12-21 방종녹화.mp4"))
        self.assertFalse(comp.is_full_recording_name("아라하시 타비 2026-12-22 클립 05-57-43~05-59-43.mp4"))
        self.assertFalse(comp.is_full_recording_name("아라하시 타비 2026-12-22 쁘띠아로나 06-37-40~06-39-10.mp4"))
        self.assertFalse(comp.is_full_recording_name("아라하시 타비 2026-12-22 뽑기 06-44-30~06-52-50.mp4"))

    def test_is_target_clip_filters(self):
        clip = clip_info("f1", "아라하시 타비 2026-12-22 클립 05-57-43~05-59-43.mp4")
        self.assertTrue(comp.is_target_clip(clip))
        self.assertFalse(comp.is_target_clip({**clip, "name": "아라하시 타비 2026-12-22 마지막10분 07-15-43~07-25-41.mp4"}))
        self.assertFalse(comp.is_target_clip({**clip, "appProperties": {"compressed": "true"}}))
        self.assertFalse(comp.is_target_clip({**clip, "name": "아라하시 타비 2026-12-22 클립 [압축].mp4"}))
        self.assertFalse(comp.is_target_clip({**clip, "name": "메모.txt", "mimeType": "text/plain"}))
        self.assertFalse(comp.is_target_clip({**clip, "mimeType": "application/vnd.google-apps.folder"}))
        self.assertFalse(comp.is_target_clip({**clip, "trashed": True}))

    def test_compressed_filename_adds_tag_once(self):
        self.assertEqual(comp.compressed_filename("아라하시 타비 2026-12-22 클립 05-57-43~05-59-43.mp4"), "아라하시 타비 2026-12-22 클립 05-57-43~05-59-43 [압축].mp4")
        self.assertEqual(comp.compressed_filename("a 클립 [압축].mp4"), "a 클립 [압축].mp4")
        self.assertEqual(comp.compressed_filename("a.MP4"), "a [압축].mp4")

    def test_age_threshold(self):
        now_s = NOW.timestamp()
        clip = clip_info("f1", "a 클립.mp4", days_ago=3.01)
        self.assertTrue(comp.is_old_enough(clip, 3, now_s))
        young = clip_info("f2", "a 클립.mp4", days_ago=2.9)
        self.assertFalse(comp.is_old_enough(young, 3, now_s))
        self.assertFalse(comp.is_old_enough({"name": "x.mp4"}, 3, now_s))
        self.assertAlmostEqual(comp.age_days(clip, now_s), 3.01, places=2)

    def test_compress_command_audio_modes(self):
        high = comp.compress_command("in.mp4", "out.mp4", {"audio": 1, "audio_bitrate": 192000})
        self.assertEqual(high[0], "ffmpeg")
        self.assertIn("libx264", high)
        self.assertEqual(high[high.index("-crf") + 1], "28")
        self.assertEqual(high[high.index("-preset") + 1], "medium")
        self.assertEqual(high[high.index("-pix_fmt") + 1], "yuv420p")
        self.assertIn("+faststart", high)
        self.assertEqual(high[high.index("-c:a") + 1], "aac")
        self.assertEqual(high[high.index("-b:a") + 1], "128k")
        self.assertEqual(high[-1], "out.mp4")

        low = comp.compress_command("in.mp4", "out.mp4", {"audio": 1, "audio_bitrate": 96000})
        self.assertEqual(low[low.index("-c:a") + 1], "copy")

        silent = comp.compress_command("in.mp4", "out.mp4", {"audio": 0, "audio_bitrate": 0})
        self.assertIn("-an", silent)
        self.assertNotIn("-c:a", silent)

    def test_validate_reencode(self):
        orig = {"duration": 120.0, "video": 1, "audio": 1}
        ok, reason = comp.validate_reencode(orig, {"duration": 120.8, "video": 1, "audio": 1})
        self.assertTrue(ok, reason)
        ok, reason = comp.validate_reencode(orig, {"duration": 123.0, "video": 1, "audio": 1})
        self.assertFalse(ok)
        self.assertIn("길이", reason)
        ok, reason = comp.validate_reencode(orig, {"duration": 120.0, "video": 1, "audio": 0})
        self.assertFalse(ok)
        self.assertIn("오디오", reason)
        ok, reason = comp.validate_reencode(orig, {"duration": 120.0, "video": 0, "audio": 1})
        self.assertFalse(ok)
        ok, reason = comp.validate_reencode({"duration": 120.0, "video": 1, "audio": 0}, {"duration": 120.0, "video": 1, "audio": 0})
        self.assertTrue(ok)


class FakeDrive:
    """프라이머리/백업 드라이브 두 계정의 `치지직 방종녹화` 트리를 흉내 낸다."""

    def __init__(self, trees):
        # trees: {token: {folder_id: [children]}} / root_folder name lookup
        self.trees = trees
        self.upload_sessions = {}
        self.uploaded = {}
        self.trashed = []
        self.patches = []
        self.list_queries = []
        self._seq = 0

    def token_of(self, headers):
        auth = (headers or {}).get("Authorization", "")
        return auth.replace("Bearer ", "").strip()

    def http(self, url, method="GET", headers=None, data=None, timeout=60):
        dec = urllib.parse.unquote(str(url))
        token = self.token_of(headers)
        tree = self.trees.get(token)

        if "uploadType=resumable" in url:
            self._seq += 1
            sid = f"s{self._seq}"
            meta = json.loads((data or b"{}").decode())
            self.upload_sessions[sid] = {"meta": meta, "token": token}
            return 200, b"", {"Location": f"https://upload.example/{sid}"}

        if url.startswith("https://upload.example/"):
            sid = url.rsplit("/", 1)[1]
            session = self.upload_sessions[sid]
            meta = session["meta"]
            content = data or b""
            fid = f"new-{sid}"
            md5 = hashlib.md5(content).hexdigest()
            self.uploaded[fid] = {
                "id": fid,
                "name": meta.get("name"),
                "size": str(len(content)),
                "md5Checksum": md5,
                "parents": meta.get("parents") or [],
                "appProperties": meta.get("appProperties") or {},
                "trashed": False,
            }
            return 200, json.dumps({"id": fid, "name": meta.get("name"), "size": str(len(content)), "md5Checksum": md5}).encode(), {}

        if method == "PATCH" and "/files/" in url:
            fid = url.split("/files/", 1)[1].split("?", 1)[0]
            body = json.loads((data or b"{}").decode())
            self.patches.append((fid, body))
            if body.get("trashed") is True:
                self.trashed.append(fid)
                if fid in self.uploaded:
                    self.uploaded[fid]["trashed"] = True
                if tree:
                    for folder_files in tree.values():
                        for f in folder_files:
                            if f.get("id") == fid:
                                f["trashed"] = True
            return 200, json.dumps({"id": fid, **body}).encode(), {}

        if method == "GET" and "/files/new-" in url:
            fid = url.split("/files/", 1)[1].split("?", 1)[0]
            rec = self.uploaded.get(fid) or {}
            return 200, json.dumps(rec).encode(), {}

        if method == "GET" and "/files?q=" in url:
            self.list_queries.append((token, dec))
            if not tree:
                return 200, json.dumps({"files": []}).encode(), {}
            if "mimeType = 'application/vnd.google-apps.folder'" in dec:
                if f"name = '{comp.DRIVE_FOLDER_NAME}'" in dec and "'root' in parents" in dec:
                    return 200, json.dumps({"files": [{"id": "rootF", "name": comp.DRIVE_FOLDER_NAME}]}).encode(), {}
                return 200, json.dumps({"files": []}).encode(), {}
            # "'<folderId>' in parents and trashed = false"
            for folder_id, children in tree.items():
                if f"'{folder_id}' in parents" in dec:
                    return 200, json.dumps({"files": children}).encode(), {}
            return 200, json.dumps({"files": []}).encode(), {}

        return 500, b"", {}

    def add_clip(self, token, folder_id, info):
        self.trees[token].setdefault(folder_id, []).append(info)


class RunFlowTests(unittest.TestCase):
    def _env(self, **extra):
        base = {
            "GOOGLE_CLIENT_ID": "cid",
            "GOOGLE_CLIENT_SECRET": "sec",
            "GOOGLE_DRIVE_REFRESH_TOKEN": "r-primary",
            "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP": "r-backup",
            "DISCORD_BOT_TOKEN": "bot-token",
            "DISCORD_USER_ID": "940763046463291472",
            "DAYS": "3",
        }
        base.update(extra)
        return base

    def _drive(self):
        drive = FakeDrive({"tok-primary": {"rootF": [], "folderTabi": []}, "tok-backup": {"rootF": [], "folderTabi": []}})
        drive.add_clip("tok-primary", "rootF", {
            "id": "folderTabi",
            "name": "아라하시 타비",
            "mimeType": "application/vnd.google-apps.folder",
        })
        drive.add_clip("tok-primary", "rootF", {
            "id": "folderX",
            "name": "X",
            "mimeType": "application/vnd.google-apps.folder",
        })
        drive.add_clip("tok-primary", "folderTabi", clip_info("old1", "아라하시 타비 2026-12-22 클립 05-57-43~05-59-43.mp4", days_ago=5, size=10000))
        drive.add_clip("tok-primary", "folderTabi", clip_info("old2", "아라하시 타비 2026-12-22 쁘띠아로나 06-37-40~06-39-10.mp4", days_ago=4, size=8000))
        drive.add_clip("tok-primary", "folderTabi", clip_info("young1", "아라하시 타비 2026-12-22 클립 01-00-00~01-02-00.mp4", days_ago=1, size=10000))
        drive.add_clip("tok-primary", "folderTabi", clip_info("full1", "아라하시 타비 2026-12-22 마지막10분 07-15-43~07-25-41.mp4", days_ago=6, size=50000))
        drive.add_clip("tok-primary", "folderTabi", clip_info("comp1", "아라하시 타비 2026-12-20 클립 00-00-00~00-02-00.mp4", days_ago=5, size=10000, app_props={"compressed": "true"}))
        drive.add_clip("tok-primary", "folderTabi", clip_info("comp2", "아라하시 타비 2026-12-20 클립 00-02-00~00-04-00 [압축].mp4", days_ago=5, size=9000))
        drive.add_clip("tok-primary", "folderTabi", clip_info("txt1", "메모.txt", days_ago=5, mime="text/plain"))

        drive.add_clip("tok-backup", "rootF", {
            "id": "folderTabi",
            "name": "아라하시 타비",
            "mimeType": "application/vnd.google-apps.folder",
        })
        drive.add_clip("tok-backup", "folderTabi", clip_info("oldB1", "아라하시 타비 2026-12-21 클립 00-00-30~00-02-30.mp4", days_ago=4, size=6000))
        return drive

    def _token_getter(self, cid, sec, refresh, http=None):
        return "tok-primary" if refresh == "r-primary" else "tok-backup"

    def _run(self, drive, env_extra=None, *, runner=None, prober=None, downloader=None, uploader=None, dm_sender=None, now=NOW.timestamp()):
        downloads = []
        dm_calls = []

        def fake_downloader(token, file_id, dest_path, http=None):
            downloads.append((token, file_id))
            with open(dest_path, "wb") as f:
                f.write(b"o" * 10000)
            return os.path.getsize(dest_path)

        def fake_prober(path, runner=None):
            if str(path).endswith("original.mp4"):
                return {"duration": 120.0, "video": 1, "audio": 1, "audio_bitrate": 192000}
            return {"duration": 120.5, "video": 1, "audio": 1, "audio_bitrate": 128000}

        def default_runner(cmd, **kwargs):
            out = cmd[-1]
            Path(out).write_bytes(b"c" * 4000)
            return subprocess.CompletedProcess(cmd, 0)

        def fake_dm(token, user_id, payload):
            dm_calls.append((token, user_id, payload))
            return True

        out = comp.run(
            self._env(**(env_extra or {})),
            runner=runner or default_runner,
            http=drive.http,
            token_getter=self._token_getter,
            dm_sender=dm_sender or fake_dm,
            now=now,
            downloader=downloader or fake_downloader,
            uploader=uploader or cut.upload_file_resumable,
            prober=prober or fake_prober,
        )
        return out, downloads, dm_calls

    def test_run_compresses_old_clips_in_both_accounts_and_trashes_originals(self):
        drive = self._drive()
        out, downloads, dm_calls = self._run(drive)

        self.assertTrue(out["ok"])
        self.assertEqual(out["scanned"], 8, "primary 7개 + backup 1개")
        self.assertEqual(out["targets"], 3, "old1 · old2 · oldB1")
        self.assertEqual(len(out["compressed"]), 3)
        self.assertEqual(out["failed"], [])
        self.assertEqual(out["saved_bytes"], (10000 - 4000) * 3)
        self.assertEqual(
            sorted(f for _, f in downloads),
            ["old1", "old2", "oldB1"],
            "아직 어린 클립·전체녹화·이미 압축된 파일·txt 는 내려받지 않는다",
        )

        # X 폴더·최상단 밖은 절대 열지 않는다
        queried = " ".join(q for _, q in drive.list_queries)
        self.assertNotIn("folderX", queried)

        # 업로드 메타: 같은 폴더, [압축] 파일명, appProperties
        uploaded = list(drive.uploaded.values())
        self.assertEqual(len(uploaded), 3)
        names = sorted(u["name"] for u in uploaded)
        self.assertIn("아라하시 타비 2026-12-22 클립 05-57-43~05-59-43 [압축].mp4", names)
        for rec in uploaded:
            self.assertEqual(rec["parents"], ["folderTabi"])
            self.assertEqual(rec["appProperties"]["compressed"], "true")
            self.assertEqual(rec["appProperties"]["original_bytes"], "10000")
            self.assertFalse(rec["trashed"])

        # 원본은 휴지통(trashed:true)으로, 새 파일은 그대로
        self.assertEqual(sorted(drive.trashed), ["old1", "old2", "oldB1"])

        # 디스코드 요약 DM 한 번
        self.assertEqual(len(dm_calls), 1)
        token, user_id, payload = dm_calls[0]
        self.assertEqual(token, "bot-token")
        self.assertEqual(user_id, "940763046463291472")
        desc = payload["embeds"][0]["description"]
        self.assertIn("압축 3건", desc)
        self.assertIn("실패 0건", desc)
        self.assertIn("절감", desc)
        self.assertIn("yongjiarc@gmail.com", desc)
        self.assertIn("tabilove.0907.bboong@gmail.com", desc)

    def test_run_scans_member_date_subfolders_recursively(self):
        drive = FakeDrive({
            "tok-primary": {"rootF": [], "folderTabi": [], "dateOld": [], "dateYoung": []},
            "tok-backup": {"rootF": []},
        })
        drive.add_clip("tok-primary", "rootF", {"id": "folderTabi", "name": "아라하시 타비", "mimeType": "application/vnd.google-apps.folder"})
        drive.add_clip("tok-primary", "folderTabi", {"id": "dateOld", "name": "2026-12-21", "mimeType": "application/vnd.google-apps.folder"})
        drive.add_clip("tok-primary", "folderTabi", {"id": "dateYoung", "name": "2026-12-24", "mimeType": "application/vnd.google-apps.folder"})
        drive.add_clip("tok-primary", "dateOld", clip_info("nestedOld", "아라하시 타비 2026-12-21 클립 00-00-30~00-02-30.mp4", days_ago=5, size=10000))
        drive.add_clip("tok-primary", "dateOld", clip_info("nestedTxt", "아라하시 타비 2026-12-21 클립 00-00-30~00-02-30_채팅.txt", days_ago=5, mime="text/plain"))
        drive.add_clip("tok-primary", "dateOld", clip_info("nestedFull", "아라하시 타비 2026-12-21 마지막10분 00-00-30~00-10-30.mp4", days_ago=5, size=50000))
        drive.add_clip("tok-primary", "dateYoung", clip_info("nestedYoung", "아라하시 타비 2026-12-24 클립 00-00-30~00-02-30.mp4", days_ago=1, size=10000))

        out, downloads, _ = self._run(drive)

        self.assertTrue(out["ok"])
        self.assertEqual(out["scanned"], 4, "멤버 폴더 안 날짜 폴더(2026-12-21 · 2026-12-24)까지 재귀 스캔")
        self.assertEqual(out["targets"], 1, "3일 지난 클립만 — 전체녹화·txt·아직 어린 클립은 제외")
        self.assertEqual([f for _, f in downloads], ["nestedOld"])
        uploaded = list(drive.uploaded.values())
        self.assertEqual(len(uploaded), 1)
        self.assertEqual(uploaded[0]["parents"], ["dateOld"], "압축본은 원본이 있던 날짜 폴더에 올린다")
        self.assertEqual(uploaded[0]["name"], "아라하시 타비 2026-12-21 클립 00-00-30~00-02-30 [압축].mp4")
        self.assertEqual(drive.trashed, ["nestedOld"])
        queried = " ".join(q for _, q in drive.list_queries)
        self.assertIn("'dateOld' in parents", queried)
        self.assertIn("'dateYoung' in parents", queried)

    def test_run_skips_when_saving_is_under_15_percent(self):
        drive = self._drive()

        def weak_runner(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"c" * 9000)  # 10% 절감 — 기준 미달
            return subprocess.CompletedProcess(cmd, 0)

        out, _, dm_calls = self._run(drive, runner=weak_runner)
        self.assertTrue(out["ok"])
        self.assertEqual(out["compressed"], [])
        self.assertEqual(len(out["skipped"]), 3)
        self.assertEqual(drive.uploaded, {})
        self.assertEqual(drive.trashed, [])
        self.assertEqual(dm_calls, [], "바뀐 게 없으면 DM 안 보냄")

    def test_run_fails_when_duration_differs(self):
        drive = self._drive()

        def bad_prober(path, runner=None):
            if str(path).endswith("original.mp4"):
                return {"duration": 120.0, "video": 1, "audio": 1, "audio_bitrate": 192000}
            return {"duration": 125.0, "video": 1, "audio": 1, "audio_bitrate": 128000}

        out, _, dm_calls = self._run(drive, prober=bad_prober)
        self.assertFalse(out["ok"])
        self.assertEqual(out["compressed"], [])
        self.assertEqual(len(out["failed"]), 3)
        self.assertIn("길이", out["failed"][0]["reason"])
        self.assertEqual(drive.uploaded, {})
        self.assertEqual(drive.trashed, [])
        self.assertEqual(len(dm_calls), 1, "실패도 DM 으로 알림")
        self.assertIn("실패 3건", dm_calls[0][2]["embeds"][0]["description"])

    def test_run_rolls_back_new_file_when_md5_verification_fails(self):
        drive = self._drive()

        def lying_uploader(access_token, file_path, name, folder_id=None, http=None, app_properties=None):
            # 드라이브에 올라간 것처럼 보이지만 md5 가 다른 파일을 돌려준다
            rec = {
                "id": "new-bad",
                "name": name,
                "size": str(os.path.getsize(file_path)),
                "md5Checksum": "0" * 32,
                "parents": [folder_id],
                "appProperties": app_properties or {},
                "trashed": False,
            }
            drive.uploaded["new-bad"] = rec
            return {"id": "new-bad", "name": name, "size": rec["size"], "md5Checksum": rec["md5Checksum"], "webViewLink": ""}

        out, _, dm_calls = self._run(drive, uploader=lying_uploader)
        self.assertFalse(out["ok"])
        self.assertEqual(out["compressed"], [])
        self.assertEqual(len(out["failed"]), 3)
        self.assertIn("검증 실패", out["failed"][0]["reason"])
        self.assertIn("new-bad", drive.trashed, "검증 실패한 새 파일은 휴지통으로 정리")
        self.assertEqual([f for f in drive.trashed if f.startswith("old")], [], "원본은 건드리지 않는다")
        self.assertEqual(len(dm_calls), 1)

    def test_dry_run_lists_targets_without_changing_anything(self):
        drive = self._drive()
        downloads = []
        dm_calls = []

        out = comp.run(
            self._env(DRY_RUN="true"),
            runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError("ffmpeg 를 부르면 안 된다")),
            http=drive.http,
            token_getter=self._token_getter,
            dm_sender=lambda *a: dm_calls.append(a) or True,
            now=NOW.timestamp(),
            downloader=lambda *a, **k: downloads.append(a),
            prober=lambda *a, **k: (_ for _ in ()).throw(AssertionError("ffprobe 를 부르면 안 된다")),
        )
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["targets"], 3)
        self.assertEqual(out["compressed"], [])
        self.assertEqual(out["failed"], [])
        self.assertEqual(out["dm_sent"], False)
        self.assertEqual(downloads, [])
        self.assertEqual(dm_calls, [])
        self.assertEqual(drive.uploaded, {})
        self.assertEqual(drive.trashed, [])
        self.assertEqual(drive.patches, [])

    def test_no_targets_is_silent(self):
        drive = FakeDrive({"tok-primary": {"rootF": [], "folderTabi": []}, "tok-backup": {"rootF": [], "folderTabi": []}})
        drive.add_clip("tok-primary", "rootF", {"id": "folderTabi", "name": "아라하시 타비", "mimeType": "application/vnd.google-apps.folder"})
        drive.add_clip("tok-primary", "folderTabi", clip_info("young1", "아라하시 타비 2026-12-22 클립 01-00-00~01-02-00.mp4", days_ago=1, size=10000))
        out, downloads, dm_calls = self._run(drive)
        self.assertTrue(out["ok"])
        self.assertEqual(out["targets"], 0)
        self.assertEqual(downloads, [])
        self.assertEqual(dm_calls, [])
        self.assertEqual(drive.patches, [])

    def test_missing_root_folder_is_skipped(self):
        drive = FakeDrive({"tok-primary": {}, "tok-backup": {}})
        out, downloads, dm_calls = self._run(drive)
        self.assertTrue(out["ok"])
        self.assertEqual(out["targets"], 0)
        self.assertEqual(downloads, [])
        self.assertEqual(dm_calls, [])

    def test_build_summary_payload(self):
        payload = comp.build_summary_payload(
            {
                "compressed": [{"saved": 150, "origSize": 1000, "newSize": 850}],
                "failed": [{"name": "b.mp4", "reason": "업로드 실패"}],
                "accounts": [{"email": "yongjiarc@gmail.com", "compressed": 1, "saved": 150, "failed": 1}],
            },
            3,
        )
        embed = payload["embeds"][0]
        self.assertEqual(embed["color"], 0xED4245)
        self.assertIn("압축 1건", embed["description"])
        self.assertIn("실패 1건", embed["description"])
        self.assertIn("b.mp4", embed["description"])
        self.assertEqual(payload["allowed_mentions"], {"parse": []})


if __name__ == "__main__":
    unittest.main()
