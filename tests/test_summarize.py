import json
import os
import re
import sys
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
        self.assertEqual(data["text"], "안녕 반가워")
        self.assertEqual(data["segments"][1], {"start": 2.0, "end": 3.5, "text": "반가워"})


class TranscribeFallbackTests(unittest.TestCase):
    SEG = {"text": "안녕하세요", "segments": [{"start": 0.0, "end": 2.0, "text": "안녕하세요"}]}

    def test_groq_429_switches_to_local_for_current_and_remaining_chunks(self):
        groq_calls = []

        def fake_whisper(path, model, key):
            groq_calls.append((path, model))
            return 429, None

        local_calls = []

        def fake_local(model, path):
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
            [("a.mp3", "whisper-large-v3-turbo"), ("a.mp3", "whisper-large-v3")],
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

        def fake_whisper(path, model, key):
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
                ("a.mp3", "whisper-large-v3-turbo"),
                ("b.mp3", "whisper-large-v3-turbo"),
                ("b.mp3", "whisper-large-v3"),
            ],
        )

    def test_time_budget_stops_early_and_keeps_collected_transcript(self):
        now = [0.0]
        processed = []

        def fake_local(model, path):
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


if __name__ == "__main__":
    unittest.main()
