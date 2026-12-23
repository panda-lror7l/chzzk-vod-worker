import json
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import summarize  # noqa: E402


class StatusPayloadTests(unittest.TestCase):
    def test_stage_titles(self):
        self.assertEqual(summarize.STATUS_TITLES["collect"], "1/4 🔍 영상 정보 · 채팅 수집 중")
        self.assertEqual(summarize.STATUS_TITLES["audio"], "2/4 🎧 오디오 추출 · 음성 인식 중")
        self.assertEqual(summarize.STATUS_TITLES["chat_only"], "2/4 💬 채팅 하이라이트 분석 중")
        self.assertEqual(summarize.STATUS_TITLES["summary"], "3/4 🤖 AI 요약 생성 중")
        self.assertEqual(summarize.STATUS_TITLES["done"], "4/4 ✅ 정리 완료!")
        self.assertEqual(summarize.STATUS_TITLES["failed"], "❌ 정리 실패")

    def test_status_payload_shape(self):
        payload = summarize.status_payload(
            "3/4 🤖 AI 요약 생성 중",
            ["• 채팅 10개", "", None],
            color=0x123456,
            url="https://chzzk.naver.com/video/1",
            timestamp="2026-01-01T00:00:00+00:00",
        )
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        embed = payload["embeds"][0]
        self.assertEqual(embed["title"], "3/4 🤖 AI 요약 생성 중")
        self.assertEqual(embed["description"], "• 채팅 10개")
        self.assertEqual(embed["color"], 0x123456)
        self.assertEqual(embed["url"], "https://chzzk.naver.com/video/1")
        self.assertEqual(embed["timestamp"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(embed["footer"], {"text": "치지직 다시보기 정리"})

    def test_actions_run_url(self):
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_REPOSITORY": "owner/repo",
                "GITHUB_RUN_ID": "42",
            },
            clear=False,
        ):
            self.assertEqual(summarize.actions_run_url(), "https://github.com/owner/repo/actions/runs/42")
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "", "GITHUB_RUN_ID": ""}, clear=False):
            self.assertEqual(summarize.actions_run_url(), "")

    def test_parse_curl_response(self):
        self.assertEqual(summarize.parse_curl_response(b'{"id": "1"}\n200'), (200, {"id": "1"}))
        self.assertEqual(summarize.parse_curl_response(b"Not Found\n404"), (404, {}))
        self.assertEqual(summarize.parse_curl_response(b""), (0, {}))


class StatusReporterTests(unittest.TestCase):
    def test_disabled_without_message_id(self):
        calls = []
        reporter = summarize.StatusReporter(
            "tok", "chan", "", patcher=lambda *args: calls.append(args) or True
        )
        self.assertFalse(reporter.update("t", ["x"], force=True))
        self.assertEqual(calls, [])

    def test_throttle_and_force(self):
        calls = []
        now = [100.0]
        reporter = summarize.StatusReporter(
            "tok",
            "chan",
            "msg",
            patcher=lambda *args: calls.append(args) or True,
            clock=lambda: now[0],
            min_interval=2.5,
        )
        self.assertTrue(reporter.update("1", ["a"], force=True))
        now[0] = 101.0
        self.assertFalse(reporter.update("2", ["b"]))
        now[0] = 103.0
        self.assertTrue(reporter.update("3", ["c"]))
        now[0] = 103.5
        self.assertTrue(reporter.update("4", ["d"], force=True))
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][:3], ("tok", "chan", "msg"))

    def test_patcher_error_never_raises(self):
        def boom(*args):
            raise RuntimeError("boom")

        reporter = summarize.StatusReporter("tok", "chan", "msg", patcher=boom)
        self.assertFalse(reporter.update("t", ["x"], force=True))

    def test_patcher_false_returns_false(self):
        reporter = summarize.StatusReporter("tok", "chan", "msg", patcher=lambda *args: False)
        self.assertFalse(reporter.update("t", ["x"], force=True))

    def test_patch_discord_message_retries_on_429(self):
        seen = []

        def request(token, method, path, payload):
            seen.append((token, method, path, payload))
            if len(seen) == 1:
                return 429, {"retry_after": 0.1}
            return 200, {}

        sleeps = []
        ok = summarize.patch_discord_message(
            "tok", "111", "222", {"x": 1}, request=request, sleeper=sleeps.append
        )
        self.assertTrue(ok)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][1:3], ("PATCH", "/channels/111/messages/222"))
        self.assertEqual(sleeps, [0.5])

    def test_patch_discord_message_swallows_request_error(self):
        def fail(*args):
            raise RuntimeError("nope")

        self.assertFalse(summarize.patch_discord_message("tok", "111", "222", {"x": 1}, request=fail))

    def test_patch_discord_message_false_on_error_status(self):
        self.assertFalse(
            summarize.patch_discord_message(
                "tok", "111", "222", {"x": 1}, request=lambda *args: (500, {})
            )
        )


class ProgressCallbackTests(unittest.TestCase):
    def test_transcribe_chunks_reports_progress(self):
        calls = []
        fake = {"text": "hello", "segments": [{"start": 0, "end": 1.5, "text": "hello"}]}
        with mock.patch.object(summarize, "whisper_chunk", return_value=(200, fake)):
            text, covered, reason = summarize.transcribe_chunks(
                ["a", "b"], "key", 1200, on_chunk=lambda done, total: calls.append((done, total))
            )
        self.assertEqual(calls, [(1, 2), (2, 2)])
        self.assertEqual(covered, 2)
        self.assertEqual(reason, "")
        self.assertIn("hello", text)

    def test_fetch_chats_reports_progress(self):
        page1 = {
            "content": {
                "videoChats": [
                    {
                        "playerMessageTime": 1000,
                        "content": "hi",
                        "profile": json.dumps({"nickname": "a", "userRoleCode": "common"}),
                    },
                    {
                        "playerMessageTime": 2000,
                        "content": "yo",
                        "profile": json.dumps({"nickname": "b", "userRoleCode": "common"}),
                    },
                ],
                "nextPlayerMessageTime": 2000,
            }
        }
        page2 = {"content": {"videoChats": [], "previousVideoChats": [], "nextPlayerMessageTime": 0}}
        responses = [
            (200, json.dumps(page1).encode(), {}),
            (200, json.dumps(page2).encode(), {}),
        ]
        calls = []
        with mock.patch.object(summarize, "http_request", side_effect=responses), mock.patch.object(
            summarize.time, "sleep", lambda *_: None
        ):
            messages, complete = summarize.fetch_chats(
                "1", 60, on_progress=lambda count: calls.append(count)
            )
        self.assertEqual(len(messages), 2)
        self.assertTrue(complete)
        self.assertEqual(calls, [2])


class WorkflowTests(unittest.TestCase):
    def test_workflow_passes_status_message_id(self):
        text = (ROOT / ".github" / "workflows" / "summarize.yml").read_text(encoding="utf-8")
        self.assertIn("status_message_id:", text)
        self.assertIn("STATUS_MESSAGE_ID: ${{ inputs.status_message_id }}", text)
        self.assertIn("VOD_TRANSCRIPT_URL: ${{ secrets.VOD_TRANSCRIPT_URL }}", text)
        self.assertIn("VOD_TRANSCRIPT_SECRET: ${{ secrets.VOD_TRANSCRIPT_SECRET }}", text)

    def test_workflow_installs_faster_whisper_and_has_timeout_guard(self):
        text = (ROOT / ".github" / "workflows" / "summarize.yml").read_text(encoding="utf-8")
        self.assertIn("faster-whisper", text)
        self.assertIn("requirements.txt", text)
        self.assertIn("cache: pip", text)
        self.assertIn("FORCE_LOCAL: ${{ inputs.force_local }}", text)
        self.assertIn("LOCAL_WHISPER_MODEL", text)
        match = re.search(r"timeout-minutes:\s*(\d+)", text)
        self.assertIsNotNone(match)
        timeout = int(match.group(1))
        self.assertGreaterEqual(timeout, 350)
        self.assertLessEqual(timeout, 360)
        requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("faster-whisper", requirements)
        self.assertIn("av==18.1.1", requirements)


class TranscriptTests(unittest.TestCase):
    META = {
        "videoNo": "16614495",
        "videoTitle": "테스트 방송",
        "channel": {"channelName": "테스트"},
    }

    def test_filename(self):
        self.assertEqual(summarize.transcript_filename("16614495"), "transcript_16614495.txt")

    def test_transcript_text_uses_full_transcript(self):
        text = summarize.build_transcript_text(
            self.META, "16614495", "[00:00:01] 안녕\n[00:00:05] 반가워", {"total": 2}, "- 전체 채팅: 2개"
        )
        self.assertIn("치지직 다시보기 정리 — 테스트 방송", text)
        self.assertIn("채널: 테스트", text)
        self.assertIn("https://chzzk.naver.com/video/16614495", text)
        self.assertIn("[음성 인식 전체 대본]", text)
        self.assertIn("[00:00:05] 반가워", text)
        self.assertTrue(text.endswith("\n"))

    def test_transcript_text_uses_chat_log_when_no_transcript(self):
        text = summarize.build_transcript_text(
            self.META, "16614495", "", {"total": 3}, "- 전체 채팅: 3개\n- 자주 나온 단어: 노래(2)"
        )
        self.assertIn("[채팅 분석 · 흐름 로그]", text)
        self.assertIn("자주 나온 단어", text)

    def test_transcript_text_empty_when_nothing_to_attach(self):
        self.assertEqual(summarize.build_transcript_text(self.META, "16614495", "", {"total": 0}, "x"), "")
        self.assertEqual(summarize.build_transcript_text(self.META, "16614495", "   ", {}, ""), "")

    def test_transcript_message_payload_button(self):
        payload = summarize.build_transcript_message_payload("16614495", "테스트 방송", "transcript_16614495.txt")
        embed = payload["embeds"][0]
        self.assertIn("테스트 방송", embed["title"])
        self.assertIn("transcript_16614495.txt", embed["description"])
        button = payload["components"][0]["components"][0]
        self.assertEqual(button["label"], "📖 전체 대본 보기")
        self.assertEqual(button["custom_id"], "vod_transcript:16614495:0")
        self.assertEqual(payload["components"][0]["type"], 1)
        without = summarize.build_transcript_message_payload(
            "16614495", "테스트 방송", "transcript_16614495.txt", has_button=False
        )
        self.assertNotIn("components", without)

    def test_save_transcript_to_bot_posts_json_with_bearer(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append({"url": url, "method": method, "headers": headers, "data": data, "timeout": timeout})
            return 200, b'{"ok":true}', {}

        env = {
            "VOD_TRANSCRIPT_URL": "https://bot.example.workers.dev/vod-transcript",
            "VOD_TRANSCRIPT_SECRET": "shared-secret",
        }
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
            summarize, "http_request", side_effect=fake_http
        ):
            ok = summarize.save_transcript_to_bot("16614495", "테스트 방송", "[음성 인식 전체 대본]\n...")
        self.assertTrue(ok)
        self.assertEqual(calls[0]["url"], env["VOD_TRANSCRIPT_URL"])
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer shared-secret")
        body = json.loads(calls[0]["data"].decode("utf-8"))
        self.assertEqual(body["videoNo"], "16614495")
        self.assertEqual(body["title"], "테스트 방송")
        self.assertIn("전체 대본", body["transcript"])

    def test_save_transcript_to_bot_fails_without_env(self):
        with mock.patch.dict(
            os.environ,
            {"VOD_TRANSCRIPT_URL": "", "VOD_TRANSCRIPT_SECRET": "", "DISCORD_BOT_TOKEN": ""},
            clear=False,
        ), mock.patch.object(summarize, "http_request") as http:
            self.assertFalse(summarize.save_transcript_to_bot("1", "t", "x"))
        http.assert_not_called()
        with mock.patch.dict(
            os.environ, {"VOD_TRANSCRIPT_URL": "https://bot/vod-transcript", "VOD_TRANSCRIPT_SECRET": "s"}, clear=False
        ), mock.patch.object(summarize, "http_request", return_value=(401, b"", {})):
            self.assertFalse(summarize.save_transcript_to_bot("1", "t", "x"))

    def test_save_transcript_to_bot_falls_back_to_bot_token(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append(headers)
            return 200, b"{}", {}

        env = {
            "VOD_TRANSCRIPT_URL": "https://bot/vod-transcript",
            "VOD_TRANSCRIPT_SECRET": "",
            "DISCORD_BOT_TOKEN": "bot-token-fallback",
        }
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
            summarize, "http_request", side_effect=fake_http
        ):
            ok = summarize.save_transcript_to_bot("1", "t", "대본")
        self.assertTrue(ok)
        self.assertEqual(calls[0]["Authorization"], "Bearer bot-token-fallback")

    def test_upload_body_is_multipart_with_file_and_button(self):
        payload = summarize.build_transcript_message_payload("16614495", "방송", "transcript_16614495.txt")
        body, ctype = summarize.build_transcript_upload_body(
            payload, "transcript_16614495.txt", "[00:00:01] 안녕"
        )
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        text = body.decode("utf-8")
        self.assertIn('name="payload_json"', text)
        self.assertIn('name="files[0]"; filename="transcript_16614495.txt"', text)
        self.assertIn("vod_transcript:16614495:0", text)
        self.assertIn("[00:00:01] 안녕", text)

    def test_discord_upload_file_calls_curl(self):
        seen = {}

        class Proc:
            stdout = b'{"id":"123"}\n200'

        def fake_run(cmd, input=None, capture_output=None, timeout=None):
            seen["cmd"] = cmd
            seen["input"] = input
            return Proc()

        payload = summarize.build_transcript_message_payload("16614495", "방송", "transcript_16614495.txt")
        with mock.patch.object(summarize.subprocess, "run", side_effect=fake_run):
            status, data = summarize.discord_upload_file("tok", "111", payload, "transcript_16614495.txt", "안녕")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"id": "123"})
        self.assertIn("/channels/111/messages", seen["cmd"][-1])
        self.assertTrue(any(str(arg).startswith("Content-Type: multipart/form-data") for arg in seen["cmd"]))
        self.assertIn(b'filename="transcript_16614495.txt"', seen["input"])


class MainFlowTests(unittest.TestCase):
    META = {
        "videoNo": "16614495",
        "videoTitle": "테스트 방송",
        "duration": 600,
        "channel": {"channelName": "테스트"},
        "publishDate": "2026-01-01 00:00:00",
        "readCount": 1,
        "thumbnailImageUrl": "",
    }
    ENV = {
        "VIDEO_NO": "16614495",
        "DISCORD_CHANNEL_ID": "123456789",
        "DISCORD_BOT_TOKEN": "tok",
        "STATUS_MESSAGE_ID": "987654321",
        "REQUESTER_TAG": "tester",
    }

    class FastReporter(summarize.StatusReporter):
        def __init__(self, *args, **kwargs):
            kwargs["min_interval"] = 0
            super().__init__(*args, **kwargs)

    def test_chat_only_updates_progress_stages(self):
        titles = []

        def fake_patch(token, channel_id, message_id, payload):
            self.assertEqual((token, channel_id, message_id), ("tok", "123456789", "987654321"))
            titles.append(payload["embeds"][0]["title"])
            return True

        env = dict(self.ENV, MODE="chat_only", GEMINI_API_KEY="gem")
        summary = "## 📌 한 줄 요약\n" + "가" * 200
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=([], False)), mock.patch.object(
            summarize, "gemini_generate", return_value=(summary, "gemini")
        ), mock.patch.object(summarize, "send_summary", return_value=True), mock.patch.object(
            summarize, "patch_discord_message", side_effect=fake_patch
        ):
            code = summarize.main()
        self.assertEqual(code, 0)
        self.assertEqual(titles[0], summarize.STATUS_TITLES["collect"])
        self.assertIn(summarize.STATUS_TITLES["chat_only"], titles)
        self.assertIn(summarize.STATUS_TITLES["summary"], titles)
        self.assertEqual(titles[-1], summarize.STATUS_TITLES["done"])

    def test_failure_updates_status_message_instead_of_extra_error(self):
        payloads = []

        def fake_patch(token, channel_id, message_id, payload):
            payloads.append(payload)
            return True

        with mock.patch.dict(os.environ, dict(self.ENV, MODE="chat_only"), clear=True), mock.patch.object(
            summarize, "fetch_video_meta", side_effect=summarize.UserError("찾지 못했어요")
        ), mock.patch.object(summarize, "patch_discord_message", side_effect=fake_patch), mock.patch.object(
            summarize, "send_error"
        ) as send_error:
            code = summarize.main()
        self.assertEqual(code, 1)
        self.assertEqual(len(payloads), 1)
        embed = payloads[0]["embeds"][0]
        self.assertEqual(embed["title"], "❌ 정리 실패")
        self.assertIn("찾지 못했어요", embed["description"])
        send_error.assert_not_called()

    def test_failure_falls_back_to_new_error_message_when_patch_fails(self):
        with mock.patch.dict(os.environ, dict(self.ENV, MODE="chat_only"), clear=True), mock.patch.object(
            summarize, "fetch_video_meta", side_effect=summarize.UserError("찾지 못했어요")
        ), mock.patch.object(summarize, "patch_discord_message", return_value=False), mock.patch.object(
            summarize, "send_error", return_value=True
        ) as send_error:
            code = summarize.main()
        self.assertEqual(code, 1)
        send_error.assert_called_once()

    def test_without_status_message_id_does_not_patch(self):
        env = dict(self.ENV, MODE="chat_only", GEMINI_API_KEY="gem")
        env.pop("STATUS_MESSAGE_ID")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=([], False)), mock.patch.object(
            summarize, "gemini_generate", return_value=("요약 " * 80, "gemini")
        ), mock.patch.object(summarize, "send_summary", return_value=True), mock.patch.object(
            summarize, "patch_discord_message"
        ) as patcher:
            code = summarize.main()
        self.assertEqual(code, 0)
        patcher.assert_not_called()

    def test_chat_only_saves_and_uploads_transcript_with_button(self):
        messages = [
            (1.0, "노래 틀어줘", "common", "시청자1", 0),
            (5.0, "ㅋㅋㅋㅋ", "common", "시청자2", 0),
        ]
        uploads = []
        saved = []

        def fake_save(video_no, title, content):
            saved.append({"video_no": video_no, "title": title, "content": content})
            return True

        def fake_upload(token, channel_id, payload, filename, content):
            uploads.append({"payload": payload, "filename": filename, "content": content})
            return 200, {}

        env = dict(self.ENV, MODE="chat_only", GEMINI_API_KEY="gem")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=(messages, True)), mock.patch.object(
            summarize, "gemini_generate", return_value=("요약 " * 80, "gemini")
        ), mock.patch.object(summarize, "send_summary", return_value=True), mock.patch.object(
            summarize, "patch_discord_message", return_value=True
        ), mock.patch.object(summarize, "save_transcript_to_bot", side_effect=fake_save), mock.patch.object(
            summarize, "discord_upload_file", side_effect=fake_upload
        ):
            code = summarize.main()
        self.assertEqual(code, 0)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["video_no"], "16614495")
        self.assertIn("[채팅 분석 · 흐름 로그]", saved[0]["content"])
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0]["filename"], "transcript_16614495.txt")
        self.assertEqual(uploads[0]["content"], saved[0]["content"])
        button = uploads[0]["payload"]["components"][0]["components"][0]
        self.assertEqual(button["custom_id"], "vod_transcript:16614495:0")

    def test_transcript_upload_without_button_when_save_fails(self):
        messages = [(1.0, "안녕", "common", "시청자1", 0)]
        uploads = []

        def fake_upload(token, channel_id, payload, filename, content):
            uploads.append({"payload": payload, "filename": filename})
            return 200, {}

        env = dict(self.ENV, MODE="chat_only", GEMINI_API_KEY="gem")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=(messages, True)), mock.patch.object(
            summarize, "gemini_generate", return_value=("요약 " * 80, "gemini")
        ), mock.patch.object(summarize, "send_summary", return_value=True), mock.patch.object(
            summarize, "patch_discord_message", return_value=True
        ), mock.patch.object(summarize, "save_transcript_to_bot", return_value=False), mock.patch.object(
            summarize, "discord_upload_file", side_effect=fake_upload
        ):
            code = summarize.main()
        self.assertEqual(code, 0)
        self.assertEqual(len(uploads), 1)
        self.assertNotIn("components", uploads[0]["payload"])
        self.assertEqual(uploads[0]["filename"], "transcript_16614495.txt")


    def test_auto_without_groq_key_uses_local_and_updates_status(self):
        titles = []

        def fake_patch(token, channel_id, message_id, payload):
            titles.append(payload["embeds"][0]["title"])
            return True

        env = dict(self.ENV, MODE="auto", GEMINI_API_KEY="gem")
        summary = "## 📌 한 줄 요약\n" + "가" * 200
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "StatusReporter", self.FastReporter
        ), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=([], False)), mock.patch.object(
            summarize, "extract_audio", return_value=["/tmp/a.mp3"]
        ), mock.patch.object(summarize, "load_local_whisper_model", return_value=object()), mock.patch.object(
            summarize,
            "transcribe_local_chunk",
            return_value={
                "text": "안녕",
                "segments": [{"start": 0.0, "end": 2.0, "text": "안녕"}],
            },
        ), mock.patch.object(summarize, "whisper_chunk") as groq, mock.patch.object(
            summarize, "gemini_generate", return_value=(summary, "gemini")
        ) as gemini, mock.patch.object(summarize, "send_summary", return_value=True) as send, mock.patch.object(
            summarize, "save_transcript_to_bot", return_value=False
        ), mock.patch.object(summarize, "discord_upload_file", return_value=(200, {})), mock.patch.object(
            summarize, "patch_discord_message", side_effect=fake_patch
        ):
            code = summarize.main()
        self.assertEqual(code, 0)
        groq.assert_not_called()
        self.assertIn("2/4 🎧 음성 인식 중 (로컬 AI · 1/1 구간)", titles)
        self.assertIn("안녕", gemini.call_args[0][0])
        send.assert_called_once()

    def test_auto_force_local_skips_groq_even_with_key(self):
        env = dict(self.ENV, MODE="auto", GROQ_API_KEY="groq", FORCE_LOCAL="true", GEMINI_API_KEY="gem")
        summary = "## 📌 한 줄 요약\n" + "가" * 200
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=([], False)), mock.patch.object(
            summarize, "extract_audio", return_value=["/tmp/a.mp3"]
        ), mock.patch.object(summarize, "load_local_whisper_model", return_value=object()), mock.patch.object(
            summarize,
            "transcribe_local_chunk",
            return_value={"text": "로컬", "segments": [{"start": 0.0, "end": 2.0, "text": "로컬"}]},
        ) as local, mock.patch.object(summarize, "whisper_chunk") as groq, mock.patch.object(
            summarize, "gemini_generate", return_value=(summary, "gemini")
        ), mock.patch.object(summarize, "send_summary", return_value=True), mock.patch.object(
            summarize, "save_transcript_to_bot", return_value=False
        ), mock.patch.object(summarize, "discord_upload_file", return_value=(200, {})), mock.patch.object(
            summarize, "patch_discord_message", return_value=True
        ):
            code = summarize.main()
        self.assertEqual(code, 0)
        groq.assert_not_called()
        local.assert_called_once()

    def test_auto_429_falls_back_to_local_and_updates_status(self):
        titles = []

        def fake_patch(token, channel_id, message_id, payload):
            titles.append(payload["embeds"][0]["title"])
            return True

        env = dict(self.ENV, MODE="auto", GROQ_API_KEY="groq", GEMINI_API_KEY="gem")
        summary = "## 📌 한 줄 요약\n" + "가" * 200
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "StatusReporter", self.FastReporter
        ), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=([], False)), mock.patch.object(
            summarize, "extract_audio", return_value=["/tmp/a.mp3", "/tmp/b.mp3"]
        ), mock.patch.object(summarize, "whisper_chunk", return_value=(429, None)) as groq, mock.patch.object(
            summarize, "load_local_whisper_model", return_value=object()
        ), mock.patch.object(
            summarize,
            "transcribe_local_chunk",
            return_value={"text": "로컬 대본", "segments": [{"start": 0.0, "end": 2.0, "text": "로컬 대본"}]},
        ), mock.patch.object(summarize, "gemini_generate", return_value=(summary, "gemini")), mock.patch.object(
            summarize, "send_summary", return_value=True
        ), mock.patch.object(summarize, "save_transcript_to_bot", return_value=False), mock.patch.object(
            summarize, "discord_upload_file", return_value=(200, {})
        ), mock.patch.object(summarize, "patch_discord_message", side_effect=fake_patch):
            code = summarize.main()
        self.assertEqual(code, 0)
        self.assertGreaterEqual(groq.call_count, 2)
        self.assertTrue(any("로컬 AI 전환 · 1/2 구간" in title for title in titles), titles)
        self.assertTrue(any("로컬 AI 전환 · 2/2 구간" in title for title in titles), titles)

    def test_auto_time_budget_partial_transcript_still_summarizes_and_sends(self):
        env = dict(self.ENV, MODE="auto", GROQ_API_KEY="groq", GEMINI_API_KEY="gem")
        summary = "## 📌 한 줄 요약\n" + "가" * 200
        captured = {}

        def fake_gemini(prompt, key):
            captured["prompt"] = prompt
            return summary, "gemini"

        def fake_send(token, channel_id, meta, summ, requester, label, notice):
            captured["label"] = label
            captured["notice"] = notice
            return True

        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=([], False)), mock.patch.object(
            summarize, "extract_audio", return_value=["/tmp/a.mp3", "/tmp/b.mp3"]
        ), mock.patch.object(
            summarize, "transcribe_chunks", return_value=("[00:00:00] 앞부분 대본", 1200, "time_budget")
        ) as transcribe, mock.patch.object(summarize, "gemini_generate", side_effect=fake_gemini), mock.patch.object(
            summarize, "send_summary", side_effect=fake_send
        ), mock.patch.object(summarize, "save_transcript_to_bot", return_value=False), mock.patch.object(
            summarize, "discord_upload_file", return_value=(200, {})
        ), mock.patch.object(summarize, "patch_discord_message", return_value=True):
            code = summarize.main()
        self.assertEqual(code, 0)
        self.assertEqual(transcribe.call_args.kwargs["time_budget"], summarize.TRANSCRIBE_TIME_BUDGET)
        self.assertIn("앞부분 대본", captured["prompt"])
        self.assertIn("실행 시간 한도", captured["notice"])
        self.assertIn("음성 전사", captured["label"])


class LocalWhisperTests(unittest.TestCase):
    def tearDown(self):
        summarize.reset_local_whisper_model()

    def test_local_model_defaults_and_env_override(self):
        created = []

        class FakeModel:
            def __init__(self, name, device, compute_type):
                created.append((name, device, compute_type))

        fake_module = types.ModuleType("faster_whisper")
        fake_module.WhisperModel = FakeModel
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_module}), mock.patch.dict(
            os.environ, {"LOCAL_WHISPER_MODEL": "", "LOCAL_WHISPER_COMPUTE_TYPE": ""}, clear=False
        ):
            summarize.reset_local_whisper_model()
            model = summarize.load_local_whisper_model()
            self.assertIs(model, summarize.load_local_whisper_model())
        self.assertEqual(created, [("small", "cpu", "int8")])

        with mock.patch.dict(sys.modules, {"faster_whisper": fake_module}), mock.patch.dict(
            os.environ, {"LOCAL_WHISPER_MODEL": "medium", "LOCAL_WHISPER_COMPUTE_TYPE": "int8"}, clear=False
        ):
            summarize.reset_local_whisper_model()
            summarize.load_local_whisper_model()
        self.assertEqual(created[-1], ("medium", "cpu", "int8"))

    def test_transcribe_local_chunk_passes_korean_vad_and_returns_segments(self):
        class Seg:
            def __init__(self, start, end, text):
                self.start, self.end, self.text = start, end, text

        class FakeModel:
            def transcribe(self, path, **kwargs):
                self.captured = (path, kwargs)
                return iter([Seg(0.0, 1.2, " 안녕 "), Seg(2.0, 3.5, "반가워")]), object()

        model = FakeModel()
        data = summarize.transcribe_local_chunk(model, "/tmp/chunk_000.mp3")
        self.assertEqual(model.captured[0], "/tmp/chunk_000.mp3")
        self.assertEqual(model.captured[1]["language"], "ko")
        self.assertTrue(model.captured[1]["vad_filter"])
        self.assertFalse(model.captured[1]["condition_on_previous_text"])
        self.assertEqual(model.captured[1]["repetition_penalty"], 1.1)
        self.assertEqual(model.captured[1]["vad_parameters"], {"min_silence_duration_ms": 500})
        self.assertEqual(model.captured[1]["no_speech_threshold"], 0.6)
        self.assertEqual(model.captured[1]["log_prob_threshold"], -1.0)
        self.assertEqual(model.captured[1]["compression_ratio_threshold"], 2.4)
        self.assertNotIn("initial_prompt", model.captured[1])
        self.assertEqual(data["text"], "안녕 반가워")
        self.assertEqual(data["segments"][1], {"start": 2.0, "end": 3.5, "text": "반가워"})

    def test_transcribe_local_chunk_passes_initial_prompt_and_keeps_confidence_metrics(self):
        class Seg:
            def __init__(self, start, end, text, **kw):
                self.start, self.end, self.text = start, end, text
                for key, value in kw.items():
                    setattr(self, key, value)

        class FakeModel:
            def transcribe(self, path, **kwargs):
                self.captured = kwargs
                return iter(
                    [Seg(0.0, 1.0, " 안녕", no_speech_prob=0.1, avg_logprob=-0.2, compression_ratio=1.0)]
                ), object()

        model = FakeModel()
        data = summarize.transcribe_local_chunk(model, "/tmp/a.mp3", initial_prompt="멤버: 아라하시 타비")
        self.assertEqual(model.captured["initial_prompt"], "멤버: 아라하시 타비")
        self.assertEqual(data["segments"][0]["no_speech_prob"], 0.1)
        self.assertEqual(data["segments"][0]["avg_logprob"], -0.2)
        self.assertEqual(data["segments"][0]["compression_ratio"], 1.0)

    def test_transcribe_local_chunk_retries_without_repetition_penalty_on_old_version(self):
        class Seg:
            start, end, text = 0.0, 1.0, "안녕"

        class FakeModel:
            def __init__(self):
                self.kwargs_seen = []

            def transcribe(self, path, **kwargs):
                self.kwargs_seen.append(kwargs)
                if "repetition_penalty" in kwargs:
                    raise TypeError("transcribe() got an unexpected keyword argument 'repetition_penalty'")
                return iter([Seg()]), object()

        model = FakeModel()
        data = summarize.transcribe_local_chunk(model, "/tmp/a.mp3")
        self.assertEqual(len(model.kwargs_seen), 2)
        self.assertNotIn("repetition_penalty", model.kwargs_seen[1])
        self.assertEqual(data["text"], "안녕")


class TranscribeFallbackTests(unittest.TestCase):
    SEG = {"text": "안녕하세요", "segments": [{"start": 0.0, "end": 2.0, "text": "안녕하세요"}]}

    def test_groq_429_switches_to_local_for_current_and_remaining_chunks(self):
        groq_calls = []

        def fake_whisper(path, model, key, prompt=""):
            groq_calls.append((path, model))
            return 429, None

        local_calls = []

        def fake_local(model, path, initial_prompt=""):
            local_calls.append(path)
            return {"text": f"로컬 {path}", "segments": [{"start": 0.0, "end": 3.0, "text": f"로컬 {path}"}]}

        states = []
        with mock.patch.object(summarize, "whisper_chunk", side_effect=fake_whisper), mock.patch.object(
            summarize, "load_local_whisper_model", return_value=object()
        ), mock.patch.object(summarize, "transcribe_local_chunk", side_effect=fake_local):
            text, covered, reason = summarize.transcribe_chunks(
                ["a.mp3", "b.mp3"], "groq-key", 1200, on_status=states.append
            )
        self.assertEqual(
            groq_calls,
            [("a.mp3", "whisper-large-v3"), ("a.mp3", "whisper-large-v3-turbo")],
        )
        self.assertEqual(local_calls, ["a.mp3", "b.mp3"])
        self.assertEqual(covered, 6)
        self.assertEqual(reason, "")
        self.assertIn("[00:00:00] 로컬 a.mp3", text)
        self.assertIn("[00:20:00] 로컬 b.mp3", text)
        switched = [s for s in states if s["switched"]]
        self.assertEqual(len(switched), 1)
        self.assertTrue(switched[0]["local"])
        self.assertTrue(switched[0]["fallback"])
        self.assertEqual((switched[0]["current"], switched[0]["total"]), (1, 2))
        self.assertIn("로컬 AI로 전환", switched[0]["message"])
        self.assertTrue(all(s["fallback"] for s in states if s["done"] >= 1))

    def test_empty_groq_key_uses_local_without_calling_groq(self):
        with mock.patch.object(summarize, "whisper_chunk") as groq, mock.patch.object(
            summarize, "load_local_whisper_model", return_value=object()
        ), mock.patch.object(summarize, "transcribe_local_chunk", return_value=self.SEG) as local:
            text, covered, reason = summarize.transcribe_chunks(["a.mp3"], "", 1200)
        groq.assert_not_called()
        local.assert_called_once()
        self.assertIn("안녕하세요", text)
        self.assertEqual(covered, 2)
        self.assertEqual(reason, "")

    def test_first_chunk_groq_ok_then_429_falls_back_from_second_chunk(self):
        calls = []

        def fake_whisper(path, model, key, prompt=""):
            calls.append((path, model))
            if path == "a.mp3":
                return 200, {"text": "groq", "segments": [{"start": 0.0, "end": 1.0, "text": "groq"}]}
            return 429, None

        states = []
        with mock.patch.object(summarize, "whisper_chunk", side_effect=fake_whisper), mock.patch.object(
            summarize, "load_local_whisper_model", return_value=object()
        ), mock.patch.object(
            summarize,
            "transcribe_local_chunk",
            return_value={"text": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "local"}]},
        ):
            text, covered, reason = summarize.transcribe_chunks(
                ["a.mp3", "b.mp3"], "k", 1200, on_status=states.append
            )
        self.assertIn("[00:00:00] groq", text)
        self.assertIn("[00:20:00] local", text)
        self.assertEqual(covered, 2)
        self.assertEqual(reason, "")
        switched = [s for s in states if s["switched"]][0]
        self.assertEqual((switched["done"], switched["current"], switched["total"]), (1, 2, 2))
        self.assertFalse(states[0]["fallback"])
        self.assertTrue(switched["fallback"])
        self.assertEqual(
            calls,
            [
                ("a.mp3", "whisper-large-v3"),
                ("b.mp3", "whisper-large-v3"),
                ("b.mp3", "whisper-large-v3-turbo"),
            ],
        )

    def test_time_budget_stops_early_and_keeps_collected_transcript(self):
        now = [0.0]
        processed = []

        def fake_local(model, path, initial_prompt=""):
            processed.append(path)
            now[0] += 60
            return {"text": path, "segments": [{"start": 0.0, "end": 10.0, "text": path}]}

        with mock.patch.object(summarize, "load_local_whisper_model", return_value=object()), mock.patch.object(
            summarize, "transcribe_local_chunk", side_effect=fake_local
        ):
            text, covered, reason = summarize.transcribe_chunks(
                ["a.mp3", "b.mp3", "c.mp3"], "", 1200, time_budget=100, started_at=0.0, clock=lambda: now[0]
            )
        self.assertEqual(processed, ["a.mp3", "b.mp3"])
        self.assertEqual(reason, "time_budget")
        self.assertIn("a.mp3", text)
        self.assertIn("b.mp3", text)
        self.assertNotIn("c.mp3", text)
        self.assertEqual(covered, 20)

    def test_time_budget_before_start_skips_model_load(self):
        with mock.patch.object(summarize, "load_local_whisper_model") as loader, mock.patch.object(
            summarize, "transcribe_local_chunk"
        ) as local:
            text, covered, reason = summarize.transcribe_chunks(
                ["a.mp3"], "", 1200, time_budget=100, started_at=0.0, clock=lambda: 250.0
            )
        self.assertEqual(reason, "time_budget")
        self.assertEqual((text, covered), ("", 0))
        loader.assert_not_called()
        local.assert_not_called()

    def test_local_import_error_returns_reason_and_no_raise(self):
        with mock.patch.object(summarize, "load_local_whisper_model", side_effect=ImportError("no module")):
            text, covered, reason = summarize.transcribe_chunks(["a.mp3"], "", 1200)
        self.assertEqual(reason, "local_unavailable")
        self.assertEqual((text, covered), ("", 0))


class WhisperPromptTests(unittest.TestCase):
    def test_prompt_includes_channel_title_members_fandom_and_terms(self):
        prompt = summarize.build_whisper_prompt(
            {
                "videoTitle": "피크! feat.에일리 쩡혁 ( ܸ ⩌⩩⩌ ܸ )",
                "channel": {"channelName": "강지"},
            }
        )
        for needle in [
            "강지",
            "피크! feat.에일리 쩡혁",
            "아야츠노 유니",
            "아라하시 타비",
            "텐코 시부키",
            "토키노 메리",
            "뿡댕이",
            "스텔라이브",
        ]:
            self.assertIn(needle, prompt)
        self.assertNotIn("ܸ", prompt)
        self.assertNotIn("⩌", prompt)
        self.assertLessEqual(len(prompt), summarize.WHISPER_PROMPT_MAX_CHARS)

    def test_prompt_handles_empty_meta_and_caps_long_title(self):
        prompt = summarize.build_whisper_prompt({})
        self.assertIn("아라하시 타비", prompt)
        self.assertLessEqual(len(prompt), summarize.WHISPER_PROMPT_MAX_CHARS)
        self.assertEqual(summarize.build_whisper_prompt(None), prompt)
        long_prompt = summarize.build_whisper_prompt(
            {"videoTitle": "아주 긴 제목 " * 40, "channel": {"channelName": "아라하시 타비"}}
        )
        self.assertIn("아라하시 타비", long_prompt)
        self.assertIn("멤버: 아야츠노 유니", long_prompt)
        self.assertLessEqual(len(long_prompt), summarize.WHISPER_PROMPT_MAX_CHARS)
        self.assertTrue(long_prompt.endswith("."))


class HallucinationFilterTests(unittest.TestCase):
    def test_detects_common_korean_whisper_hallucinations(self):
        for line in [
            "다음 영상에서 만나요.",
            "다음 영상에서 만나요. 아 왈",
            "다음 영상에서 세계였습니다.",
            "이 시각 세계였습니다.",
            "시청해 주셔서 감사합니다",
            "구독과 좋아요",
            "구독, 좋아요",
            "MBC 뉴스",
            "KBS 뉴스입니다",
            "SBS 뉴스",
            "자막 제공",
            "영상 편집",
            "   ",
            "",
        ]:
            self.assertTrue(summarize.is_hallucination_line(line), line)

    def test_keeps_real_speech_that_mentions_similar_words(self):
        for line in [
            "여러분 하기 전에 구독, 좋아요, 알림, 초대해주셔서 감사드리고요.",
            "구독",
            "그걸 처먹어. 이 부분은 이 부분을영상에서 만나요.",
            "다음 영상에서 보여줄게",
            "아 푸지니님 신문지주 감사합니다",
        ]:
            self.assertFalse(summarize.is_hallucination_line(line), line)


class TranscriptCleaningTests(unittest.TestCase):
    def test_drops_low_confidence_and_repetitive_segments(self):
        segments = [
            {"start": 0, "text": "안녕하세요", "no_speech_prob": 0.1, "avg_logprob": -0.2, "compression_ratio": 1.1},
            {"start": 1, "text": "무음 환각", "no_speech_prob": 0.9, "avg_logprob": -1.4, "compression_ratio": 1.2},
            {"start": 2, "text": "반복 루프", "no_speech_prob": 0.1, "avg_logprob": -0.3, "compression_ratio": 3.0},
            {"start": 3, "text": "다음 영상에서 만나요."},
            {"start": 4, "text": "자신 있는 발화", "no_speech_prob": 0.7, "avg_logprob": -0.2, "compression_ratio": 1.0},
        ]
        cleaned = summarize.clean_transcript_segments(segments)
        self.assertEqual([s["text"] for s in cleaned], ["안녕하세요", "자신 있는 발화"])
        self.assertEqual([s["start"] for s in cleaned], [0, 4])
        self.assertEqual(len(segments), 5)  # 원본 유지

    def test_handles_simple_dicts_and_skips_empty(self):
        cleaned = summarize.clean_transcript_segments(
            [
                {"start": 0, "text": "안녕"},
                {"start": 1, "text": ""},
                {"start": 2, "text": "   "},
                None,
                {"start": 3, "text": "반가워"},
            ]
        )
        self.assertEqual([s["text"] for s in cleaned], ["안녕", "반가워"])

    def test_collapses_consecutive_duplicates_and_filler_runs(self):
        segments = [
            {"start": 0, "text": "아"},
            {"start": 1, "text": "아.."},
            {"start": 2, "text": "어"},
            {"start": 3, "text": "음."},
            {"start": 4, "text": "살다살다 별일이 다 있네"},
            {"start": 5, "text": "이렇게"},
            {"start": 6, "text": "이렇게"},
        ]
        cleaned = summarize.clean_transcript_segments(segments)
        self.assertEqual([s["text"] for s in cleaned], ["아", "살다살다 별일이 다 있네", "이렇게"])

    def test_collapses_alternating_repeat_loop(self):
        segments = [
            {"start": 0, "text": "내가 빠질 곳이 없는 거야"},
            {"start": 2, "text": "이 순간적인 이 판단에서"},
            {"start": 4, "text": "내가 빠질 곳이 없는 거야"},
            {"start": 6, "text": "이 순간적인 이 판단에서"},
            {"start": 8, "text": "내가 빠질 곳이 없는 거야"},
            {"start": 10, "text": "그래서 난 속도를 줄였지"},
        ]
        cleaned = summarize.clean_transcript_segments(segments)
        self.assertEqual(
            [s["text"] for s in cleaned],
            ["내가 빠질 곳이 없는 거야", "이 순간적인 이 판단에서", "그래서 난 속도를 줄였지"],
        )
        self.assertEqual([s["start"] for s in cleaned], [0, 2, 10])

    def test_transcribe_chunks_passes_prompt_and_filters_hallucinations(self):
        calls = []

        def fake_whisper(path, model, key, prompt=""):
            calls.append((path, model, prompt))
            return 200, {
                "text": "안녕",
                "segments": [
                    {
                        "start": 0.0,
                        "end": 1.0,
                        "text": "안녕하세요",
                        "no_speech_prob": 0.1,
                        "avg_logprob": -0.2,
                        "compression_ratio": 1.1,
                    },
                    {
                        "start": 1.0,
                        "end": 2.0,
                        "text": "다음 영상에서 만나요.",
                        "no_speech_prob": 0.9,
                        "avg_logprob": -1.5,
                        "compression_ratio": 1.0,
                    },
                    {"start": 2.0, "end": 3.0, "text": "안녕하세요"},
                ],
            }

        prompt = "스텔라이브 버튜버 방송 대본입니다. 멤버: 아라하시 타비."
        with mock.patch.object(summarize, "whisper_chunk", side_effect=fake_whisper):
            text, covered, reason = summarize.transcribe_chunks(
                ["a.mp3"], "groq-key", 1200, prompt=prompt
            )
        self.assertEqual(calls, [("a.mp3", "whisper-large-v3", prompt)])
        self.assertIn("[00:00:00] 안녕하세요", text)
        self.assertNotIn("다음 영상에서 만나요", text)
        self.assertEqual(text.count("안녕하세요"), 1)
        self.assertEqual(reason, "")

    def test_transcribe_chunks_passes_initial_prompt_to_local(self):
        captured = {}

        def fake_local(model, path, initial_prompt=""):
            captured["prompt"] = initial_prompt
            return {"text": "안녕", "segments": [{"start": 0.0, "end": 1.0, "text": "안녕"}]}

        with mock.patch.object(summarize, "load_local_whisper_model", return_value=object()), mock.patch.object(
            summarize, "transcribe_local_chunk", side_effect=fake_local
        ):
            text, covered, reason = summarize.transcribe_chunks(["a.mp3"], "", 1200, prompt="힌트")
        self.assertEqual(captured["prompt"], "힌트")
        self.assertIn("[00:00:00] 안녕", text)


class WhisperChunkPromptTests(unittest.TestCase):
    def test_whisper_chunk_sends_prompt_field(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append(data)
            return 200, b'{"text":"ok","segments":[]}', {}

        with tempfile.NamedTemporaryFile(suffix=".mp3") as f:
            f.write(b"ID3fake")
            f.flush()
            with mock.patch.object(summarize, "http_request", side_effect=fake_http):
                status, data = summarize.whisper_chunk(
                    f.name, "whisper-large-v3", "key", prompt="멤버: 아라하시 타비"
                )
        self.assertEqual(status, 200)
        body = calls[0].decode("utf-8")
        self.assertIn('name="prompt"', body)
        self.assertIn("아라하시 타비", body)

    def test_whisper_chunk_omits_prompt_when_empty(self):
        calls = []

        def fake_http(url, method="GET", headers=None, data=None, timeout=60):
            calls.append(data)
            return 200, b"{}", {}

        with tempfile.NamedTemporaryFile(suffix=".mp3") as f:
            f.write(b"ID3fake")
            f.flush()
            with mock.patch.object(summarize, "http_request", side_effect=fake_http):
                summarize.whisper_chunk(f.name, "whisper-large-v3", "key")
        self.assertNotIn('name="prompt"', calls[0].decode("utf-8"))


class AudioStatusTitleTests(unittest.TestCase):
    def test_titles(self):
        self.assertEqual(
            summarize.audio_status_title(done=0, current=1, total=4, local=True, fallback=True),
            "2/4 🎧 음성 인식 중 (로컬 AI 전환 · 1/4 구간)",
        )
        self.assertEqual(
            summarize.audio_status_title(done=1, current=2, total=4, local=True, fallback=False),
            "2/4 🎧 음성 인식 중 (로컬 AI · 2/4 구간)",
        )
        self.assertEqual(
            summarize.audio_status_title(done=1, current=1, total=2, local=False, fallback=False),
            "2/4 🎧 음성 인식 중 (Groq Whisper · 1/2 구간)",
        )
        self.assertEqual(summarize.audio_status_title(), summarize.STATUS_TITLES["audio"])


class CafeReviewTests(unittest.TestCase):
    META = {
        "videoNo": "16614495",
        "videoTitle": "테스트 방송",
        "duration": 600,
        "channel": {"channelName": "테스트"},
        "publishDate": "2026-01-01 00:00:00",
        "readCount": 1,
        "thumbnailImageUrl": "",
    }
    REVIEW = (
        "[제목 추천]\n"
        "1. 추운 날 듣기 좋았던 방송\n"
        "2. 테스트 방송 짧은 후기\n"
        "3. 노래가 좋았던 날\n"
        "\n"
        "[본문]\n"
        "한동안 바빠서 못 보다가 오랜만에 다시보기로 봤어요. (00:01:00) 무렵부터 분위기가 풀리기 시작했는데, "
        "채팅에 '노래'라는 말이 계속 올라왔어요. (00:05:10) 구간에서는 반응이 특히 뜨거웠어요. "
        "마무리 멘트도 담백해서 좋았어요.\n"
        "\n"
        "[참고 타임스탬프]\n"
        "(00:02:30) 채팅이 몰렸던 구간\n"
        "(00:08:00) 다시 보면 좋은 구간"
    )

    def test_workflow_has_cafe_review_mode_and_tone(self):
        text = (ROOT / ".github" / "workflows" / "summarize.yml").read_text(encoding="utf-8")
        self.assertIn("- cafe_review", text)
        self.assertIn("tone:", text)
        self.assertIn("담백한 팬 후기", text)
        self.assertIn("TONE: ${{ inputs.tone }}", text)
        self.assertIn("DRY_RUN: ${{ inputs.dry_run && '1' || '0' }}", text)
        self.assertIn("upload-artifact", text)

    def test_tone_normalization(self):
        self.assertEqual(summarize.normalize_cafe_tone(""), "담백한 팬 후기")
        self.assertEqual(summarize.normalize_cafe_tone("아무거나"), "담백한 팬 후기")
        self.assertEqual(summarize.normalize_cafe_tone("담백한 팬 후기"), "담백한 팬 후기")
        self.assertEqual(summarize.normalize_cafe_tone("감동/응원 느낌"), "감동/응원 느낌")
        self.assertEqual(summarize.normalize_cafe_tone("warm"), "감동/응원 느낌")
        self.assertEqual(summarize.normalize_cafe_tone("짧고 굵은 핵심"), "짧고 굵은 핵심")
        self.assertEqual(summarize.normalize_cafe_tone("짧고"), "짧고 굵은 핵심")
        self.assertEqual(summarize.normalize_cafe_tone("short"), "짧고 굵은 핵심")

    def test_filename(self):
        self.assertEqual(summarize.cafe_review_filename("16614495"), "cafe_review_16614495.txt")

    def test_prompt_has_rules_tone_and_material(self):
        prompt = summarize.build_cafe_review_prompt(
            self.META,
            "- 전체 채팅: 10개",
            "[00:01:00] 안녕하세요",
            "감동/응원 느낌",
            "전사 범위: 약 00:10:00까지",
        )
        for needle in [
            "감동/응원 느낌",
            "[제목 추천]",
            "[본문]",
            "[참고 타임스탬프]",
            "마크다운 기호 금지",
            "지어내지 마",
            "잘못 받아쓴 듯한",
            "채팅 화력 피크",
            "(01:23:45)",
            "뜻깊고 행복한 시간",
            "- 전체 채팅: 10개",
            "[00:01:00] 안녕하세요",
            "전사 범위: 약 00:10:00까지",
        ]:
            self.assertIn(needle, prompt)
        # 규칙이 대본보다 앞에 있어야 긴 대본에서도 잘리지 않는다
        self.assertLess(prompt.find("마크다운 기호 금지"), prompt.find("[00:01:00] 안녕하세요"))

    def test_sanitize_strips_markdown_and_leading_chatter(self):
        raw = (
            "네, 아래에 후기를 씁니다.\n\n"
            "## [제목 추천]\n"
            "1. **진짜** 재밌었던 방송 😀😀😀😀\n"
            "2. 테스트 방송\n"
            "3. `코드` 제목\n"
            "---\n"
            "> 인용\n"
            "[본문]\n"
            "- __굵은__ 내용\n"
            "\n\n\n"
            "[참고 타임스탬프]\n"
            "(00:02:30) 구간\n"
        )
        cleaned = summarize.sanitize_cafe_review(raw)
        self.assertTrue(cleaned.startswith("[제목 추천]"))
        self.assertNotIn("**", cleaned)
        self.assertNotIn("__", cleaned)
        self.assertNotIn("##", cleaned)
        self.assertNotIn("---", cleaned)
        self.assertNotIn("`", cleaned)
        self.assertNotIn("\n\n\n", cleaned)
        self.assertIn("1. 진짜 재밌었던 방송", cleaned)
        self.assertNotIn("😀", cleaned)
        self.assertIn("(00:02:30) 구간", cleaned)

    def test_sanitize_keeps_one_or_two_emojis(self):
        raw = "[제목 추천]\n1. 제목 🎵\n[본문]\n좋았어요\n[참고 타임스탬프]\n(00:00:01) 시작"
        self.assertIn("🎵", summarize.sanitize_cafe_review(raw))

    def test_finalize_keeps_valid_and_falls_back_otherwise(self):
        self.assertTrue(summarize.has_cafe_review_sections(self.REVIEW))
        chat = {
            "total": 2,
            "unique": 2,
            "top_words": [("노래", 2)],
            "peaks": [
                {"start": 60, "end": 120, "count": 5, "samples": ["노래 틀어줘"], "words": [("노래", 2)]}
            ],
        }
        kept = summarize.finalize_cafe_review(self.REVIEW, self.META, chat)
        self.assertEqual(kept, self.REVIEW)
        fallback = summarize.finalize_cafe_review("**짧음**", self.META, chat, "짧고 굵은 핵심")
        self.assertTrue(summarize.has_cafe_review_sections(fallback))
        self.assertIn("[제목 추천]", fallback)
        self.assertIn("(00:01:00)", fallback)
        self.assertIn("노래", fallback)
        self.assertFalse(summarize.has_cafe_review_sections("본문만 있음"))

    def test_send_cafe_review_attaches_utf8_txt(self):
        uploads = []
        posts = []

        def fake_upload(token, channel_id, payload, filename, content):
            uploads.append({"token": token, "channel_id": channel_id, "payload": payload, "filename": filename, "content": content})
            return 200, {}

        def fake_post(token, channel_id, payload):
            posts.append(payload)
            return 200, {}

        with mock.patch.object(summarize, "discord_upload_file", side_effect=fake_upload), mock.patch.object(
            summarize, "discord_post", side_effect=fake_post
        ):
            ok = summarize.send_cafe_review(
                "tok", "123", self.META, self.REVIEW, "판다", "음성 전사 + 채팅", "감동/응원 느낌", notice=""
            )
        self.assertTrue(ok)
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0]["filename"], "cafe_review_16614495.txt")
        self.assertEqual(uploads[0]["content"], self.REVIEW)
        embed = uploads[0]["payload"]["embeds"][0]
        self.assertIn("카페 후기 초안", embed["title"])
        self.assertIn("감동/응원 느낌", embed["title"])
        self.assertIn("cafe_review_16614495.txt", embed["description"])
        self.assertIn("[제목 추천]", embed["description"])
        self.assertIn("치지직 다시보기 카페 후기", embed["footer"]["text"])
        self.assertEqual(posts, [])

    def test_main_cafe_review_dry_run_writes_file_without_discord(self):
        messages = [(1.0, "노래 틀어줘", "common", "시청자1", 0)]
        captured = {}

        def fake_gemini(prompt, key):
            captured["prompt"] = prompt
            return self.REVIEW, "gemini"

        env = {
            "VIDEO_NO": "16614495",
            "DISCORD_CHANNEL_ID": "0",
            "MODE": "cafe_review",
            "TONE": "짧고 굵은 핵심",
            "DRY_RUN": "1",
            "SUMMARY_FILE": "/tmp/cafe_review_test_out.txt",
            "GEMINI_API_KEY": "gem",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=(messages, True)), mock.patch.object(
            summarize, "extract_audio", return_value=["/tmp/a.mp3"]
        ), mock.patch.object(
            summarize, "transcribe_chunks", return_value=("[00:01:00] 안녕하세요", 600, "ok")
        ), mock.patch.object(summarize, "gemini_generate", side_effect=fake_gemini), mock.patch.object(
            summarize, "discord_post", side_effect=AssertionError("dry run 에서는 보내지 않는다")
        ), mock.patch.object(
            summarize, "discord_upload_file", side_effect=AssertionError("dry run 에서는 보내지 않는다")
        ):
            code = summarize.main()
            written = Path("/tmp/cafe_review_test_out.txt").read_text(encoding="utf-8")
            Path("/tmp/cafe_review_test_out.txt").unlink(missing_ok=True)
        self.assertEqual(code, 0)
        self.assertEqual(written, self.REVIEW)
        self.assertIn("짧고 굵은 핵심", captured["prompt"])
        self.assertIn("[00:01:00] 안녕하세요", captured["prompt"])

    def test_main_cafe_review_uploads_txt_and_skips_transcript_kv(self):
        titles = []
        footers = []

        def fake_patch(token, channel_id, message_id, payload):
            titles.append(payload["embeds"][0]["title"])
            footers.append(payload["embeds"][0]["footer"]["text"])
            return True

        uploads = []

        def fake_upload(token, channel_id, payload, filename, content):
            uploads.append({"filename": filename, "content": content, "payload": payload})
            return 200, {}

        class FastReporter(summarize.StatusReporter):
            def __init__(self, *args, **kwargs):
                kwargs["min_interval"] = 0
                super().__init__(*args, **kwargs)

        messages = [(1.0, "노래 틀어줘", "common", "시청자1", 0)]
        env = {
            "VIDEO_NO": "16614495",
            "DISCORD_CHANNEL_ID": "123456789",
            "DISCORD_BOT_TOKEN": "tok",
            "STATUS_MESSAGE_ID": "987654321",
            "MODE": "cafe_review",
            "GEMINI_API_KEY": "gem",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "StatusReporter", FastReporter
        ), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=(messages, True)), mock.patch.object(
            summarize, "extract_audio", return_value=["/tmp/a.mp3"]
        ), mock.patch.object(
            summarize, "transcribe_chunks", return_value=("[00:01:00] 안녕하세요", 600, "ok")
        ), mock.patch.object(
            summarize, "gemini_generate", return_value=(self.REVIEW, "gemini")
        ), mock.patch.object(summarize, "discord_upload_file", side_effect=fake_upload), mock.patch.object(
            summarize, "discord_post", return_value=(200, {})
        ) as post, mock.patch.object(summarize, "patch_discord_message", side_effect=fake_patch), mock.patch.object(
            summarize, "save_transcript_to_bot"
        ) as save_transcript, mock.patch.object(summarize, "send_summary") as send_summary:
            code = summarize.main()
        self.assertEqual(code, 0)
        save_transcript.assert_not_called()
        send_summary.assert_not_called()
        post.assert_not_called()
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0]["filename"], "cafe_review_16614495.txt")
        self.assertEqual(uploads[0]["content"], self.REVIEW)
        self.assertEqual(titles[0], summarize.CAFE_STATUS_TITLES["collect"])
        self.assertIn(summarize.CAFE_STATUS_TITLES["summary"], titles)
        self.assertEqual(titles[-1], summarize.CAFE_STATUS_TITLES["done"])
        self.assertTrue(all(f == summarize.CAFE_STATUS_FOOTER for f in footers))


class AccurateDigestTests(unittest.TestCase):
    META = {
        "videoNo": "16614495",
        "videoTitle": "송년회 잡담",
        "duration": 14400,
        "channel": {"channelName": "아라하시 타비"},
        "publishDate": "2026-12-24 23:00:00",
        "readCount": 10,
        "thumbnailImageUrl": "",
    }

    def test_select_digest_windows_opens_with_opening_and_adds_top_peaks(self):
        chat = {
            "peaks": [
                {"start": 4000, "end": 4120, "count": 80},
                {"start": 8000, "end": 8120, "count": 120},
                {"start": 300, "end": 420, "count": 999},
                {"start": 11000, "end": 11120, "count": 20},
            ]
        }
        windows = summarize.select_digest_windows(14400, chat, max_seconds=1800)
        self.assertEqual(windows[0]["start"], 0)
        self.assertEqual(windows[0]["kind"], "opening")
        self.assertEqual(windows[0]["duration"], 1200)
        # 오프닝 안의 피크(300초)는 중복으로 잡지 않는다.
        self.assertTrue(all(w["start"] >= 1200 for w in windows[1:]))
        # 화력이 센 피크부터 채워진다(120 -> 80).
        starts = [w["start"] for w in windows if w["kind"] == "peak"]
        self.assertIn(7970, starts)
        self.assertIn(3970, starts)
        self.assertLessEqual(sum(w["duration"] for w in windows), 1800)
        self.assertEqual(windows, sorted(windows, key=lambda w: w["start"]))

    def test_select_digest_windows_short_or_unknown_duration(self):
        self.assertEqual(
            summarize.select_digest_windows(600, None, max_seconds=1800),
            [{"start": 0, "duration": 600, "kind": "opening"}],
        )
        self.assertEqual(
            summarize.select_digest_windows(0, None),
            [{"start": 0, "duration": summarize.AUTO_DIGEST_OPENING_SECONDS, "kind": "opening"}],
        )
        capped = summarize.select_digest_windows(14400, {"peaks": [{"start": 5000, "end": 5120, "count": 50}]}, max_seconds=900)
        self.assertLessEqual(sum(w["duration"] for w in capped), 900)
        self.assertEqual(capped[0]["duration"], 900)

    def test_accurate_prompt_requires_timestamps_quotes_and_forbids_guessing(self):
        prompt = summarize.build_accurate_digest_prompt(
            self.META,
            "- 채팅 100개",
            '[00:05:10] (turbo) 안녕하세요\n[00:21:00] 오늘은 송년회예요',
            "전사 모델: whisper-large-v3 · 일부 (turbo) 폴백 포함",
            [{"start": 0, "duration": 1200, "kind": "opening"}, {"start": 3600, "duration": 120, "kind": "peak"}],
        )
        for needle in [
            "[불분명]",
            "[HH:MM:SS]",
            "원문 인용",
            "지어내지 마",
            "채팅 반응",
            "(turbo)",
            "whisper-large-v3",
            "## 🎙️ 오프닝 토크",
            "## 🔥 채팅 반응이 몰린 구간",
            "## ❓ 불분명한 부분",
            "00:00:00~00:20:00(오프닝)",
        ]:
            self.assertIn(needle, prompt)
        self.assertNotIn("표는 쓰지 말고 불릿과 번호 목록만 써", prompt)

    def test_audit_accurate_summary_counts_grounded_bullets(self):
        text = (
            "## 🎙️ 오프닝 토크\n"
            "- [00:05:10] \"오늘은 송년회예요\" — 송년회 얘기\n"
            "- [01:00:00] (turbo 폴백) \"추측 문장\" — 설명\n"
            "- 그냥 불릿\n"
            "## ❓ 불분명한 부분\n"
            "- [00:10:00] [불분명] 잘 안 들림\n"
        )
        report = summarize.audit_accurate_summary(text)
        self.assertEqual(report["bullets"], 4)
        self.assertEqual(report["grounded"], 2)

    def test_transcribe_chunks_supports_window_offsets_and_model_tags(self):
        chunks = [
            {"path": "w0.mp3", "offset": 1200, "duration": 600},
            {"path": "w1.mp3", "offset": 3600, "duration": 600},
        ]
        seen_models = []

        def fake_whisper(path, model, api_key, prompt=""):
            seen_models.append((path, model))
            if path == "w1.mp3" and model == "whisper-large-v3":
                return 429, None
            return 200, {
                "text": path,
                "segments": [{"start": 0, "end": 2, "text": path, "avg_logprob": -0.1}],
            }

        with mock.patch.object(summarize, "whisper_chunk", side_effect=fake_whisper):
            text, covered, reason = summarize.transcribe_chunks(
                chunks, "key", 1200, tag_models=True
            )
        self.assertEqual(reason, "")
        self.assertEqual(covered, 4)
        lines = text.splitlines()
        self.assertEqual(lines[0], "[00:20:00] w0.mp3")
        self.assertEqual(lines[1], "[01:00:00] (turbo) w1.mp3")
        self.assertIn(("w1.mp3", "whisper-large-v3-turbo"), seen_models)

    def test_main_auto_digest_uses_focused_windows_and_accurate_prompt(self):
        captured = {}
        titles = []
        messages = [
            (1.0, "ㅋㅋㅋㅋ", "common", "a", 0),
            (4000.0, "대박", "common", "b", 0),
            (4010.0, "ㅋㅋ", "common", "c", 0),
            (4020.0, "와", "common", "d", 0),
        ]

        def fake_gemini(prompt, key):
            captured["prompt"] = prompt
            return "## 🎯 한 줄 요약\n송년회 방송\n\n## 🎙️ 오프닝 토크\n- [00:05:00] \"인사\" — 인사", "gemini"

        def fake_send(token, channel_id, meta, summ, requester, label, notice):
            captured["label"] = label
            captured["notice"] = notice
            return True

        def fake_patch(token, channel_id, message_id, payload):
            titles.append(payload["embeds"][0]["title"])
            captured.setdefault("lines", []).append(payload["embeds"][0].get("description") or "")
            return True

        env = {
            "VIDEO_NO": "16614495",
            "DISCORD_CHANNEL_ID": "123456789",
            "DISCORD_BOT_TOKEN": "tok",
            "STATUS_MESSAGE_ID": "987654321",
            "REQUESTER_TAG": "auto",
            "MODE": "auto_digest",
            "GEMINI_API_KEY": "gem",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            summarize, "StatusReporter", MainFlowTests.FastReporter
        ), mock.patch.object(
            summarize, "fetch_video_meta", return_value=dict(self.META)
        ), mock.patch.object(summarize, "fetch_chats", return_value=(messages, True)), mock.patch.object(
            summarize, "extract_window_audio", return_value=[{"path": "/tmp/w0.mp3", "offset": 0, "duration": 1200}]
        ) as extract, mock.patch.object(
            summarize, "extract_audio"
        ) as plain_extract, mock.patch.object(
            summarize,
            "transcribe_chunks",
            return_value=("[00:05:00] (turbo) 인사", 400, ""),
        ) as transcribe, mock.patch.object(
            summarize, "gemini_generate", side_effect=fake_gemini
        ), mock.patch.object(summarize, "send_summary", side_effect=fake_send), mock.patch.object(
            summarize, "save_transcript_to_bot", return_value=False
        ), mock.patch.object(summarize, "discord_upload_file", return_value=(200, {})), mock.patch.object(
            summarize, "patch_discord_message", side_effect=fake_patch
        ):
            code = summarize.main()
        self.assertEqual(code, 0)
        plain_extract.assert_not_called()
        extract.assert_called_once()
        windows = extract.call_args[0][2]
        self.assertEqual(windows[0]["kind"], "opening")
        self.assertTrue(transcribe.call_args.kwargs.get("tag_models"))
        self.assertIn("원문 인용", captured["prompt"])
        self.assertIn("[불분명]", captured["prompt"])
        self.assertIn("전사 모델: whisper-large-v3 · 일부 (turbo) 폴백 포함", captured["prompt"])
        self.assertIn("정확 모드", captured["label"])
        self.assertIn("turbo", captured["notice"])
        self.assertIn("AI가 정확 모드로 요약하고 있어요…", "\n".join(captured.get("lines") or []))

    def test_workflow_has_auto_digest_mode_and_accurate_env(self):
        text = (ROOT / ".github" / "workflows" / "summarize.yml").read_text(encoding="utf-8")
        self.assertIn("- auto_digest", text)
        self.assertIn("ACCURATE_HIGHLIGHT: ${{ inputs.mode == 'auto_digest' && '1' || '0' }}", text)
        self.assertIn("AUTO_DIGEST_MAX_SECONDS", text)


if __name__ == "__main__":
    unittest.main()
