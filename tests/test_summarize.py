import json
import os
import sys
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


if __name__ == "__main__":
    unittest.main()
