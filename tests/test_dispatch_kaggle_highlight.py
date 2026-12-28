import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import dispatch_kaggle_highlight as dkh  # noqa: E402


NOTEBOOK_DIR = REPO_ROOT / "kaggle" / "chzzk-highlight-transcriber"
SAMPLE_FILES = ("summary.md", "highlights.json", "transcript.srt", "transcript.json", "chapters.json")


def write_vod_dir(base: Path, vod: str, text: str = "x") -> Path:
    d = base / "chzzk-highlight-transcriber" / vod
    d.mkdir(parents=True, exist_ok=True)
    for i, name in enumerate(SAMPLE_FILES):
        (d / name).write_text(f"{name}-{vod}-{text}-{i}", encoding="utf-8")
    return d


class ConfigPatchTests(unittest.TestCase):
    def test_parse_vod_ids_accepts_numbers_urls_and_dupes(self):
        raw = "16897093, https://chzzk.naver.com/video/16897094?x=1 16897093 videoNo=16897095"
        self.assertEqual(dkh.parse_vod_ids(raw), ["16897093", "16897094", "16897095"])
        self.assertEqual(dkh.parse_vod_ids(["16897093", "16897093"]), ["16897093"])
        with self.assertRaises(ValueError):
            dkh.parse_vod_ids("abc")
        with self.assertRaises(ValueError):
            dkh.parse_vod_ids("   ")

    def test_parse_time_to_sec(self):
        self.assertIsNone(dkh.parse_time_to_sec(""))
        self.assertIsNone(dkh.parse_time_to_sec(None))
        self.assertEqual(dkh.parse_time_to_sec("2:26:44"), 2 * 3600 + 26 * 60 + 44)
        self.assertEqual(dkh.parse_time_to_sec("02:26:44"), 8804)
        self.assertEqual(dkh.parse_time_to_sec("1:30"), 90)
        self.assertEqual(dkh.parse_time_to_sec("600"), 600)
        self.assertEqual(dkh.parse_time_to_sec(120), 120)
        with self.assertRaises(ValueError):
            dkh.parse_time_to_sec("2:aa:44")

    def test_parse_top_k(self):
        self.assertIsNone(dkh.parse_top_k(""))
        self.assertEqual(dkh.parse_top_k("5"), 5)
        self.assertEqual(dkh.parse_top_k(15), 15)
        for bad in ("0", "31", "-1", "abc"):
            with self.assertRaises(ValueError):
                dkh.parse_top_k(bad)

    def test_parse_resume_version(self):
        self.assertIsNone(dkh.parse_resume_version(""))
        self.assertIsNone(dkh.parse_resume_version(None))
        self.assertEqual(dkh.parse_resume_version("1"), 1)
        self.assertEqual(dkh.parse_resume_version("v2"), 2)
        for bad in ("0", "-1", "abc", "v"):
            with self.assertRaises(ValueError):
                dkh.parse_resume_version(bad)

    def test_build_override_only_includes_given_values(self):
        ov = dkh.build_override(["16897093"])
        self.assertEqual(ov, {"VOD_IDS": ["16897093"], "UPLOAD_TO_MEDIA_VAULT": False})
        ov = dkh.build_override(["16897093"], "2:26:44", "2:34:42", 5)
        self.assertEqual(
            ov,
            {
                "VOD_IDS": ["16897093"],
                "UPLOAD_TO_MEDIA_VAULT": False,
                "TIME_START": 8804,
                "TIME_END": 9282,
                "TOP_K_HIGHLIGHTS": 5,
            },
        )
        with self.assertRaises(ValueError):
            dkh.build_override(["16897093"], "2:34:42", "2:26:44")

    def test_patch_notebook_repo_copy(self):
        nb_path = NOTEBOOK_DIR / "chzzk_highlight_transcriber.ipynb"
        original_bytes = nb_path.read_bytes()
        nb = json.loads(original_bytes.decode("utf-8"))
        override = dkh.build_override(["16897093"], "2:26:44", "2:34:42", 5)
        patched = dkh.patch_notebook(nb, override)

        # 원본 노트북 객체·파일은 그대로 (훅 줄은 빈 딕셔너리)
        original_cfg = "".join(nb["cells"][2]["source"])
        self.assertIn("\nCHZZK_OVERRIDE = {}\n", original_cfg)
        self.assertNotIn('\nCHZZK_OVERRIDE = {"VOD_IDS"', original_cfg)
        self.assertEqual(nb_path.read_bytes(), original_bytes)
        self.assertEqual(len(patched["cells"]), len(nb["cells"]))

        # 설정 셀에만 덮어쓰기 한 줄이 들어가고, 나머지 셀 내용은 동일
        changed = [i for i, (a, b) in enumerate(zip(nb["cells"], patched["cells"])) if a["source"] != b["source"]]
        self.assertEqual(changed, [2])
        cfg = "".join(patched["cells"][2]["source"])
        m = dkh.OVERRIDE_RE.search(cfg)
        self.assertIsNotNone(m)
        # 실제로 파이썬이 그대로 실행할 수 있는 리터럴이어야 한다 (json의 false → NameError 방지)
        ns = {}
        exec(compile(m.group(0), "<config>", "exec"), ns)
        self.assertEqual(ns["CHZZK_OVERRIDE"], override)
        self.assertIn("False", m.group(0))
        self.assertNotIn("false", m.group(0))
        self.assertIn("globals().update(CHZZK_OVERRIDE)", cfg)
        # 셀 소스는 줄 목록으로 유지 (nbformat 형식)
        self.assertIsInstance(patched["cells"][2]["source"], list)
        self.assertTrue(all(line.endswith("\n") for line in patched["cells"][2]["source"][:-1]))

    def test_patch_notebook_requires_exactly_one_hook(self):
        nb = {"cells": [{"cell_type": "code", "source": ["VOD_IDS = ['1']\n"]}]}
        with self.assertRaises(dkh.DispatchError):
            dkh.patch_notebook(nb, {"VOD_IDS": ["1"]})
        two = {"cells": [
            {"cell_type": "code", "source": ["CHZZK_OVERRIDE = {}\n"]},
            {"cell_type": "code", "source": ["CHZZK_OVERRIDE = {}\n"]},
        ]}
        with self.assertRaises(dkh.DispatchError):
            dkh.patch_notebook(two, {"VOD_IDS": ["1"]})

    def test_validate_metadata_repo_file_is_private_t4x2(self):
        meta = json.loads((NOTEBOOK_DIR / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["id"], "tabilove0907/chzzk-highlight-transcriber-t4x2")
        dkh.validate_metadata(meta, expected_kernel="tabilove0907/chzzk-highlight-transcriber-t4x2")
        self.assertTrue(meta["is_private"])
        self.assertTrue(meta["enable_gpu"])
        self.assertTrue(meta["enable_internet"])
        self.assertEqual(meta["machine_shape"], "NvidiaTeslaT4")
        self.assertEqual(meta["code_file"], "chzzk_highlight_transcriber.ipynb")
        self.assertTrue((NOTEBOOK_DIR / meta["code_file"]).is_file())

    def test_validate_metadata_rejects_public_or_wrong_settings(self):
        good = json.loads((NOTEBOOK_DIR / "kernel-metadata.json").read_text(encoding="utf-8"))
        for field, bad in (
            ("is_private", False),
            ("is_private", "true"),
            ("enable_gpu", False),
            ("enable_internet", False),
            ("machine_shape", "Cpu"),
            ("language", "r"),
            ("kernel_type", "script"),
            ("code_file", ""),
        ):
            meta = dict(good)
            meta[field] = bad
            with self.assertRaises(dkh.DispatchError, msg=f"{field}={bad!r}"):
                dkh.validate_metadata(meta)

    def test_prepare_push_dir_writes_patched_notebook_and_metadata(self):
        nb = json.loads((NOTEBOOK_DIR / "chzzk_highlight_transcriber.ipynb").read_text(encoding="utf-8"))
        meta = json.loads((NOTEBOOK_DIR / "kernel-metadata.json").read_text(encoding="utf-8"))
        patched = dkh.patch_notebook(nb, dkh.build_override(["16897093"], top_k=3))
        with tempfile.TemporaryDirectory() as tmp:
            dest = dkh.prepare_push_dir(NOTEBOOK_DIR, patched, meta, Path(tmp) / "push")
            written = json.loads((dest / meta["code_file"]).read_text(encoding="utf-8"))
            cfg = "".join(written["cells"][2]["source"])
            ns = {}
            exec(compile(dkh.OVERRIDE_RE.search(cfg).group(0), "<config>", "exec"), ns)
            self.assertEqual(ns["CHZZK_OVERRIDE"], dkh.build_override(["16897093"], top_k=3))
            self.assertEqual(json.loads((dest / "kernel-metadata.json").read_text(encoding="utf-8")), meta)


class StatusPollingTests(unittest.TestCase):
    def test_parse_push_output(self):
        out = (
            "Warning: Your kernel title does not resolve to the specified id.\n"
            "Kernel version 7 successfully pushed.  Please check progress at "
            "https://www.kaggle.com/code/tabilove0907/chzzk-highlight-transcriber-t4x2\n"
        )
        version, url = dkh.parse_push_output(out)
        self.assertEqual(version, 7)
        self.assertEqual(url, "https://www.kaggle.com/code/tabilove0907/chzzk-highlight-transcriber-t4x2")

    def test_parse_push_output_error_raises(self):
        with self.assertRaises(dkh.KernelRunError):
            dkh.parse_push_output("Kernel push error: Something went wrong")
        with self.assertRaises(dkh.KernelRunError):
            dkh.parse_push_output("no version line here")

    def test_parse_status_text_variants(self):
        self.assertEqual(
            dkh.parse_status_text('tabilove0907/chzzk-highlight-transcriber-t4x2 has status "running"'),
            "running",
        )
        self.assertEqual(
            dkh.parse_status_text('tabilove0907/x/1 has status "complete"'), "complete"
        )
        self.assertEqual(
            dkh.parse_status_text('has status "KernelWorkerStatus.COMPLETE"'), "complete"
        )
        self.assertEqual(
            dkh.parse_status_text("... KernelWorkerStatus.ERROR ..."), "error"
        )
        self.assertEqual(
            dkh.parse_status_text('x has status "error"\nFailure message: "OOM"'),
            "error",
        )
        self.assertEqual(dkh.parse_status_text("garbage"), "")

    def test_classify_status(self):
        self.assertEqual(dkh.classify_status("complete"), "complete")
        for s in ("queued", "pending", "running", "new_script"):
            self.assertEqual(dkh.classify_status(s), "running")
        for s in ("error", "cancel_acknowledged", "cancel_requested", "canceled"):
            self.assertEqual(dkh.classify_status(s), "error")
        self.assertEqual(dkh.classify_status("weird"), "unknown")

    def test_poll_waits_until_complete(self):
        responses = ['has status "queued"', 'has status "running"', 'has status "running"', 'has status "complete"']
        sleeps = []
        clock = {"t": 0.0}

        def fake_sleep(sec):
            sleeps.append(sec)
            clock["t"] += sec

        def fake_mono():
            return clock["t"]

        result = dkh.poll_kernel_status(
            "kernel/1", lambda ref: responses.pop(0), timeout_sec=600, poll_interval=25,
            sleep=fake_sleep, monotonic=fake_mono, log_fn=lambda *_: None,
        )
        self.assertEqual(result["status"], "complete")
        self.assertEqual(sleeps, [25, 25, 25])
        self.assertEqual(result["elapsed_sec"], 75.0)

    def test_poll_error_raises_with_failure_message(self):
        log_fn = mock.Mock()
        with self.assertRaises(dkh.KernelRunError) as ctx:
            dkh.poll_kernel_status(
                "kernel/1",
                lambda ref: 'x has status "error"\nFailure message: "Cell 5 failed"',
                timeout_sec=600, poll_interval=25,
                sleep=lambda s: None, monotonic=lambda: 0.0, log_fn=log_fn,
            )
        self.assertEqual(ctx.exception.status, "error")
        self.assertIn("Cell 5 failed", str(ctx.exception))

    def test_poll_timeout_raises(self):
        clock = {"t": 0.0}

        def fake_sleep(sec):
            clock["t"] += sec

        with self.assertRaises(dkh.KernelTimeoutError) as ctx:
            dkh.poll_kernel_status(
                "kernel/1", lambda ref: 'has status "running"', timeout_sec=60, poll_interval=25,
                sleep=fake_sleep, monotonic=lambda: clock["t"], log_fn=lambda *_: None,
            )
        self.assertIn("초과", str(ctx.exception))

    def test_poll_tolerates_transient_errors(self):
        calls = {"n": 0}

        def flaky(ref):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise RuntimeError("temporary 500")
            return 'has status "complete"'

        result = dkh.poll_kernel_status(
            "kernel/1", flaky, timeout_sec=600, poll_interval=25,
            sleep=lambda s: None, monotonic=lambda: 0.0, log_fn=lambda *_: None,
        )
        self.assertEqual(result["status"], "complete")
        self.assertEqual(calls["n"], 4)

    def test_poll_gives_up_after_too_many_transient_errors(self):
        def broken(ref):
            raise RuntimeError("404")

        with self.assertRaises(dkh.KernelRunError):
            dkh.poll_kernel_status(
                "kernel/1", broken, timeout_sec=600, poll_interval=25,
                sleep=lambda s: None, monotonic=lambda: 0.0, log_fn=lambda *_: None,
                max_transient_errors=3,
            )

    def test_extract_gpu_lines_and_quota(self):
        log_text = "=== nvidia-smi ===\n0, Tesla T4, 15360 MiB, 0 MiB\n1, Tesla T4, 15360 MiB, 0 MiB\n감지된 GPU: 2장 → [...]\n✅ T4 × 2 감지\nother line\n"
        lines = dkh.extract_gpu_lines(log_text)
        self.assertEqual(len(lines), 4)
        self.assertTrue(any("Tesla T4" in ln for ln in lines))
        self.assertTrue(any("T4 × 2" in ln for ln in lines))

        quota = "resource used remaining total\nGPU 0.00h 30.00h 30.00h\n"
        self.assertIn("GPU 0.00h 30.00h 30.00h", dkh.extract_quota_text(quota))

    def test_extract_gpu_lines_from_json_stream_logs(self):
        # kaggle kernels logs 2.x 출력 (JSON 스트림) 에서도 GPU 줄을 추려야 한다
        stream = json.dumps([
            {"stream_name": "stderr", "time": 1.0, "data": "debugger\n"},
            {"stream_name": "stdout", "time": 2.0, "data": "0, Tesla T4, 15360 MiB, 0 MiB\n"},
            {"stream_name": "stdout", "time": 3.0, "data": "1, Tesla T4, 15360 MiB, 0 MiB\n"},
            {"stream_name": "stdout", "time": 4.0, "data": "감지된 GPU: 2장 → [...]\n✅ T4 × 2 감지 — 전사 청크를 두 GPU에 나눠 병렬 처리합니다.\n"},
        ], ensure_ascii=False)
        lines = dkh.extract_gpu_lines(stream)
        self.assertTrue(any("0, Tesla T4" in ln for ln in lines))
        self.assertTrue(any("T4 × 2" in ln for ln in lines))
        self.assertFalse(any("stream_name" in ln for ln in lines))


class OutputMappingTests(unittest.TestCase):
    def test_locate_direct_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_vod_dir(root, "16897093")
            write_vod_dir(root, "16897094")
            (root / "chzzk-highlight-transcriber-output.zip").write_bytes(b"PK")
            found = dkh.locate_outputs(root, ["16897093", "16897094"])
            self.assertEqual(set(found), {"16897093", "16897094"})
            self.assertEqual(found["16897093"]["summary.md"].name, "summary.md")
            self.assertTrue(found["16897094"]["chapters.json"].is_file())

    def test_locate_via_zip_when_not_extracted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = write_vod_dir(Path(tmp) / "src", "16897093")
            z = root / "chzzk-highlight-transcriber-output.zip"
            with zipfile.ZipFile(z, "w") as zf:
                for name in SAMPLE_FILES:
                    zf.write(src / name, f"chzzk-highlight-transcriber/16897093/{name}")
                zf.writestr("../evil.txt", "nope")
            found = dkh.locate_outputs(root, ["16897093"])
            self.assertEqual(set(found["16897093"]), set(SAMPLE_FILES))
            self.assertTrue(found["16897093"]["transcript.json"].is_file())
            self.assertFalse((Path(tmp) / "evil.txt").exists())

    def test_locate_missing_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_vod_dir(root, "16897093")
            with self.assertRaises(dkh.OutputValidationError):
                dkh.locate_outputs(root, ["16897099"])

    def test_locate_rejects_empty_required_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = write_vod_dir(root, "16897093")
            (d / "transcript.srt").write_text("", encoding="utf-8")
            with self.assertRaises(dkh.OutputValidationError):
                dkh.locate_outputs(root, ["16897093"])

    def test_build_media_vault_folder(self):
        folder = dkh.build_media_vault_folder(
            {"meta": {"channelName": "아카네 리제", "publishDate": "2026-12-28 22:11:42"}}
        )
        self.assertEqual(folder, "transcripts/Chzzk/아카네 리제/2026-12-28")
        # 채널명에 금지 문자가 있으면 정리하고, 날짜가 없으면 today 사용
        folder = dkh.build_media_vault_folder(
            {"meta": {"channelName": 'a/b:c?d* "e"', "publishDate": ""}}, today="2026-12-29"
        )
        self.assertEqual(folder, "transcripts/Chzzk/a b c d e/2026-12-29")
        self.assertEqual(
            dkh.build_media_vault_folder({}, today="2026-12-29"),
            "transcripts/Chzzk/unknown/2026-12-29",
        )

    def test_vault_segment_limits_bytes(self):
        seg = dkh._vault_segment("가" * 200)
        self.assertLessEqual(len(seg.encode("utf-8")), dkh.VAULT_MAX_SEGMENT_BYTES)
        self.assertTrue(seg)
        self.assertEqual(dkh._vault_segment(".."), "")

    def _sample_file_map(self, tmp: Path) -> dict:
        vod_dir = write_vod_dir(tmp / "out", "16897093")
        return {name: vod_dir / name for name in SAMPLE_FILES}

    def test_upload_to_media_vault_mocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            file_map = self._sample_file_map(Path(tmp))
            calls = []

            def fake_post(url, headers, data, timeout=120.0):
                calls.append({"url": url, "headers": headers, "data": data})
                # multipart 안에서 filename 필드를 읽어 응답의 sha256·size를 실제 파일과 맞춘다
                body = data.decode("utf-8", "replace")
                name = next(n for n in SAMPLE_FILES if f'name="filename"\r\n\r\n{n}\r\n' in body)
                content = file_map[name].read_bytes()
                resp = {
                    "ok": True,
                    "path": f"transcripts/Chzzk/아카네 리제/2026-12-28/{name}",
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
                return 200, json.dumps(resp).encode("utf-8")

            results = dkh.upload_to_media_vault(
                file_map, "transcripts/Chzzk/아카네 리제/2026-12-28", "dummy-token", "https://vault.example/", fake_post
            )
            self.assertEqual(len(results), 5)
            self.assertEqual(len(calls), 5)
            self.assertTrue(all(r["verified"] and r["ok"] for r in results))
            self.assertEqual(calls[0]["url"], "https://vault.example/upload")
            self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer dummy-token")
            self.assertIn(b'name="folder"', calls[0]["data"])
            self.assertIn("transcripts/Chzzk/아카네 리제/2026-12-28".encode("utf-8"), calls[0]["data"])
            self.assertNotIn("dummy-token", json.dumps(results))
            self.assertEqual(results[0]["sha256"], hashlib.sha256(file_map["summary.md"].read_bytes()).hexdigest())

    def test_upload_to_media_vault_fails_on_sha_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            file_map = self._sample_file_map(Path(tmp))

            def fake_post(url, headers, data, timeout=120.0):
                return 200, json.dumps({"ok": True, "size": 1, "sha256": "0" * 64}).encode("utf-8")

            with self.assertRaises(dkh.MediaVaultError):
                dkh.upload_to_media_vault(file_map, "transcripts/Chzzk/x/2026-12-28", "t", "https://vault.example", fake_post)

    def test_upload_requires_token_and_transcripts_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            file_map = self._sample_file_map(Path(tmp))
            with self.assertRaises(dkh.MediaVaultError):
                dkh.upload_to_media_vault(file_map, "transcripts/Chzzk/x/2026-12-28", "", "https://vault.example", mock.Mock())
            with self.assertRaises(dkh.MediaVaultError):
                dkh.upload_to_media_vault(file_map, "clips/Chzzk/x/2026-12-28", "tok", "https://vault.example", mock.Mock())

    def test_format_step_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_vod_dir(root, "16897093")
            outputs = dkh.locate_outputs(root, ["16897093"])
            md = dkh.format_step_summary(
                ok=True,
                kernel="tabilove0907/chzzk-highlight-transcriber-t4x2",
                version=3,
                kernel_url="https://www.kaggle.com/code/tabilove0907/chzzk-highlight-transcriber-t4x2",
                vod_ids=["16897093"],
                override={"VOD_IDS": ["16897093"], "TIME_START": 8804, "TIME_END": 9282, "TOP_K_HIGHLIGHTS": 5},
                wait_sec=243.0,
                gpu_lines=["0, Tesla T4, 15360 MiB, 0 MiB"],
                outputs=outputs,
                vault_folder="transcripts/Chzzk/아카네 리제/2026-12-28",
                vault_results=[{"name": "summary.md", "size": 10, "sha256": "a" * 64, "verified": True}],
                quota_text="GPU 0.10h 29.90h 30.00h",
            )
            self.assertIn("✅ 완료", md)
            self.assertIn("`16897093`", md)
            self.assertIn("2시간 26분 44초", md)
            self.assertIn("버전 `v3`", md)
            self.assertIn("Private", md)
            self.assertIn("transcripts/Chzzk/아카네 리제/2026-12-28", md)
            self.assertIn("✅ 일치", md)
            self.assertIn("GPU 0.10h 29.90h 30.00h", md)

            summary_file = root / "summary.md"
            dkh.append_step_summary(md, str(summary_file))
            dkh.append_step_summary(md, str(summary_file))
            self.assertEqual(summary_file.read_text(encoding="utf-8").count("✅ 완료"), 2)


if __name__ == "__main__":
    unittest.main()
