import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import record_space
import space_summary

SPACE_ID = "1ZkKzjkVwzLKv"
SPACE_URL = f"https://x.com/i/spaces/{SPACE_ID}"
OWNER = "940763046463291472"
MEMBER = "아라하시 타비"
TITLE = "저녁 수다 스페이스"
MODAL_PATH = f"spaces/{MEMBER}/2026-12-30/{MEMBER} 2026-12-30 {TITLE}.m4a"
FILE_LINK = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUv/view?usp=drivesdk"
FOLDER_LINK = "https://drive.google.com/drive/folders/1jkBDeZyXYQ4aX5pFOIDh_-cK62ljj1i1"
TRANSCRIPT_TOKEN = "transcriber-secret-xyz"
VAULT_TOKEN = "vault-secret-abc"
GROQ_KEY = "gsk-secret-key-123"
BOT_TOKEN = "discord-bot-token-456"


def result_dict(**extra):
    data = {
        "ok": True,
        "dry_run": False,
        "space_id": SPACE_ID,
        "url": SPACE_URL,
        "member": MEMBER,
        "title": TITLE,
        "date": "2026-12-30",
        "file": f"{MEMBER} 2026-12-30 {TITLE}.m4a",
        "size": 12345,
        "duration": 300,
        "hit_limit": False,
        "mode": "direct",
        "drive_email": "tabilove.0907.bboong@gmail.com",
        "file_link": FILE_LINK,
        "folder_link": FOLDER_LINK,
        "folder": f"X 스페이스 / {MEMBER} / 2026-12-30",
        "drive_error": "",
        "modal_path": MODAL_PATH,
        "modal_verified": True,
        "modal_error": "",
        "dm_sent": True,
    }
    data.update(extra)
    return data


def seg(start, end, text, music=False):
    return {"start": start, "end": end, "text": text, "is_music_hint": music, "source": "asr"}


def sample_segments():
    return [
        seg(0.0, 4.5, "안녕하세요 오늘 스페이스 시작할게요"),
        seg(5.0, 12.0, "이번에 합창곡을 준비하고 있어요 파스텔한테 해주고 싶은 노래예요"),
        seg(20.0, 40.0, "어제 녹음을 다 했는데 합창 파트를 하나하나 짰어요"),
        seg(60.0, 62.0, "아"),
        seg(100.0, 115.0, "(음성 인식 없음 · 음악/반주 추정)", True),
        seg(150.0, 175.0, "다음 주 방송에서 합창곡 설명을 꼭 해줄게요 파스텔 기대해 주세요"),
        seg(280.0, 299.0, "오늘 와줘서 고마워요 내일 저녁에 또 만나요"),
    ]


def transcribe_response(segments=None, duration=300.0, model="large-v3-turbo", language="ko"):
    segs = sample_segments() if segments is None else segments
    return {
        "filename": "space.m4a",
        "model": model,
        "duration_sec": duration,
        "language": language,
        "language_probability": 0.99,
        "segment_count": len(segs),
        "music_hint_count": sum(1 for s in segs if s.get("is_music_hint")),
        "segments": segs,
        "formatted_txt": "",
        "plain_text": "",
    }


def llm_content(summary=None, highlights=None, model="llama-3.3-70b-versatile"):
    summary = summary if summary is not None else [
        "1. 첫째 줄: 합창곡 준비 이야기",
        "둘째 줄: 파스텔에게 해주고 싶은 노래",
        "셋째 줄: 다음 주 방송 예고",
    ]
    highlights = highlights if highlights is not None else [
        {"start": "00:05", "note": "합창곡을 준비하고 있다는 말"},
        {"start": "02:30", "note": "다음 주 방송에서 설명을 해준다는 예고"},
    ]
    text = json.dumps({"summary": summary, "highlights": highlights}, ensure_ascii=False)
    return {"choices": [{"message": {"content": f"```json\n{text}\n```"}}]}


def parse_multipart(body, content_type):
    m = re.search(r"boundary=([^\s;]+)", content_type or "")
    boundary = m.group(1).encode()
    fields = {}
    file_bytes = None
    for part in body.split(b"--" + boundary):
        if part.startswith(b"--") or b"\r\n\r\n" not in part:
            continue
        head, rest = part.split(b"\r\n\r\n", 1)
        if rest.endswith(b"\r\n"):
            rest = rest[:-2]
        hm = re.search(rb'name="([^"]+)"(?:; filename="([^"]+)")?', head)
        if not hm:
            continue
        if hm.group(2):
            file_bytes = rest
        else:
            fields[hm.group(1).decode()] = rest.decode("utf-8")
    return fields, file_bytes


class FakeServer:
    def __init__(self, stream_body=b"AUDIO-BYTES-SAMPLE", transcribe=None, groq=None, upload="ok", drive=False):
        self.calls = []
        self.stream_body = stream_body
        self.transcribe = list(transcribe or [(200, transcribe_response())])
        self.groq = list(groq or [(200, llm_content())])
        self.upload = upload
        self.drive = drive
        self.uploads = []

    def __call__(self, url, method="GET", headers=None, data=None, timeout=120):
        headers = headers or {}
        self.calls.append({"url": url, "method": method, "headers": headers, "data": data, "timeout": timeout})
        if "/stream?" in url:
            return 200, self.stream_body, {}
        if "transcribe" in url:
            item = self.transcribe.pop(0) if self.transcribe else (500, {"detail": "boom"})
            status, payload = item
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
            return status, body, {}
        if "api.groq.com" in url:
            item = self.groq.pop(0) if self.groq else (500, {"error": "boom"})
            return item[0], json.dumps(item[1]).encode("utf-8"), {}
        if url.endswith("/upload"):
            fields, file_bytes = parse_multipart(data, headers.get("Content-Type"))
            self.uploads.append((fields, file_bytes))
            if self.upload == "fail":
                return 500, json.dumps({"detail": "disk full"}).encode("utf-8"), {}
            sha = hashlib.sha256(file_bytes).hexdigest()
            if self.upload == "bad_sha":
                sha = "0" * 64
            resp = {
                "ok": True,
                "path": f"{fields['folder']}/{fields['filename']}",
                "name": fields["filename"],
                "size": len(file_bytes),
                "sha256": sha,
            }
            return 200, json.dumps(resp).encode("utf-8"), {}
        if "googleapis.com/drive" in url:
            if self.drive:
                return 200, self.stream_body, {}
            return 404, b"{}", {}
        if "oauth2.googleapis.com" in url:
            return 200, json.dumps({"access_token": "drive-access-token", "expires_in": 3600}).encode("utf-8"), {}
        return 404, b"{}", {}


def base_env(result=None, **extra):
    data = {
        "SPACE_RESULT_JSON": json.dumps(result_dict() if result is None else result, ensure_ascii=False),
        "SPACE_TRANSCRIBER_API_TOKEN": TRANSCRIPT_TOKEN,
        "MEDIA_VAULT_TOKEN": VAULT_TOKEN,
        "GROQ_API_KEY": GROQ_KEY,
        "DISCORD_USER_ID": OWNER,
        "DISCORD_BOT_TOKEN": BOT_TOKEN,
    }
    data.update(extra)
    return data


class FakeDreamSender:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    def __call__(self, token, user_id, payload):
        self.calls.append({"token": token, "user_id": user_id, "payload": payload})
        return self.ok


class TimestampTests(unittest.TestCase):
    def test_parse_timestamp_variants(self):
        self.assertEqual(space_summary.parse_timestamp("00:55"), 55.0)
        self.assertEqual(space_summary.parse_timestamp("[00:55]"), 55.0)
        self.assertEqual(space_summary.parse_timestamp("01:02:03"), 3723.0)
        self.assertEqual(space_summary.parse_timestamp(12.5), 12.5)
        self.assertEqual(space_summary.parse_timestamp("42"), 42.0)
        self.assertIsNone(space_summary.parse_timestamp("abc"))
        self.assertIsNone(space_summary.parse_timestamp(-3))
        self.assertIsNone(space_summary.parse_timestamp(None))

    def test_srt_timestamp_and_fmt(self):
        self.assertEqual(space_summary.srt_timestamp(0), "00:00:00,000")
        self.assertEqual(space_summary.srt_timestamp(1.5), "00:00:01,500")
        self.assertEqual(space_summary.srt_timestamp(3661.25), "01:01:01,250")
        self.assertEqual(space_summary.fmt_ts_short(55), "00:55")
        self.assertEqual(space_summary.fmt_ts_short(3723), "01:02:03")
        self.assertEqual(space_summary.fmt_duration_kr(1440), "24분")
        self.assertEqual(space_summary.fmt_duration_kr(1445), "24분 5초")
        self.assertEqual(space_summary.fmt_duration_kr(3900), "1시간 5분")


class NormalizeTests(unittest.TestCase):
    def test_normalize_segments_sorts_clamps_and_skips_empty(self):
        raw = [
            {"start": "5.2", "end": "4", "text": " 둘째 "},
            {"start": -1, "end": 2, "text": "첫째", "is_music_hint": True},
            {"start": 3, "text": "   "},
            "nope",
            {"start": 7, "end": None, "text": "셋째"},
        ]
        out = space_summary.normalize_segments(raw)
        self.assertEqual([s["text"] for s in out], ["첫째", "둘째", "셋째"])
        self.assertEqual(out[0]["start"], 0.0)
        self.assertTrue(out[0]["is_music_hint"])
        self.assertEqual(out[1]["end"], 5.2)  # end < start → start 로 보정
        self.assertEqual(out[2]["end"], 7.0)

    def test_normalize_segments_handles_non_list(self):
        self.assertEqual(space_summary.normalize_segments(None), [])
        self.assertEqual(space_summary.normalize_segments({"a": 1}), [])


class SrtTests(unittest.TestCase):
    def test_build_srt_numbers_cues_and_skips_empty(self):
        segs = [
            {"start": 0, "end": 1.5, "text": "안녕"},
            {"start": 2, "end": 2, "text": "같은 시각"},
            {"start": 3, "end": 4, "text": "  "},
            {"start": 61.25, "end": 62.5, "text": "둘째 분"},
        ]
        srt = space_summary.build_srt(segs)
        blocks = srt.strip().split("\n\n")
        self.assertEqual(len(blocks), 3)
        self.assertEqual(blocks[0], "1\n00:00:00,000 --> 00:00:01,500\n안녕")
        self.assertEqual(blocks[1], "2\n00:00:02,000 --> 00:00:02,001\n같은 시각")
        self.assertEqual(blocks[2], "3\n00:01:01,250 --> 00:01:02,500\n둘째 분")

    def test_build_transcript_json_structure(self):
        meta = {"space_id": SPACE_ID, "url": SPACE_URL, "member": MEMBER, "title": TITLE, "duration_sec": 300}
        transcription = {"model": "large-v3-turbo", "language": "ko", "segment_count": 2}
        doc = space_summary.build_transcript_json(
            meta, transcription, space_summary.normalize_segments(sample_segments())[:5], "2026-12-30T23:00:00+09:00"
        )
        self.assertEqual(
            set(doc.keys()),
            {"generated_at", "meta", "transcription", "segments", "formatted_txt", "plain_text"},
        )
        self.assertEqual(doc["meta"]["title"], TITLE)
        self.assertIn("[00:00:00] 안녕하세요", doc["formatted_txt"])
        self.assertIn("[00:01:40] 🎵 (음성 인식 없음", doc["formatted_txt"])
        self.assertEqual(len(doc["segments"]), 5)
        self.assertEqual(set(doc["segments"][0].keys()), {"start", "end", "text", "is_music_hint"})
        self.assertNotIn("AUDIO-BYTES", json.dumps(doc))


class SummaryParseTests(unittest.TestCase):
    def test_parse_llm_summary_strips_fences_numbers_and_floors_timestamps(self):
        segs = space_summary.normalize_segments(sample_segments())
        text = "```json\n" + json.dumps({
            "summary": ["1. 첫째 줄", "2) 둘째 줄", "• 셋째 줄", "넷째 줄은 버림"],
            "highlights": [{"start": "00:06", "note": "준비 이야기"}, {"start": "02:30", "note": "예고"}],
        }, ensure_ascii=False) + "\n```"
        parsed = space_summary.parse_llm_summary(text, segs, 300)
        self.assertEqual(parsed["summary"], ["첫째 줄", "둘째 줄", "셋째 줄"])
        self.assertEqual([h["start"] for h in parsed["highlights"]], [5.0, 150.0])
        self.assertIn("합창곡", parsed["highlights"][0]["quote"])
        self.assertEqual(parsed["highlights"][1]["note"], "예고")

    def test_parse_llm_summary_rejects_bad_shapes(self):
        segs = space_summary.normalize_segments(sample_segments())
        self.assertIsNone(space_summary.parse_llm_summary("not json", segs, 300))
        self.assertIsNone(space_summary.parse_llm_summary('{"summary": ["하나", "둘"]}', segs, 300))
        self.assertIsNone(space_summary.parse_llm_summary('{"summary": 3}', segs, 300))

        parsed = space_summary.parse_llm_summary(
            json.dumps({"summary": ["a", "b", "c"], "highlights": [{"start": "99:99:99", "note": "x"}]}),
            segs,
            300,
        )
        self.assertEqual(parsed["summary"], ["a", "b", "c"])
        self.assertEqual(parsed["highlights"], [])


class LlmSummaryTests(unittest.TestCase):
    def test_groq_summarize_uses_first_model_and_sends_prompt(self):
        server = FakeServer()
        meta = {"member": MEMBER, "title": TITLE, "duration_sec": 300, "date": "2026-12-30"}
        out = space_summary.groq_summarize(meta, space_summary.normalize_segments(sample_segments()), 300, GROQ_KEY, http=server)
        self.assertEqual(out["method"], "llm")
        self.assertEqual(out["model"], "llama-3.3-70b-versatile")
        self.assertEqual(len(out["summary"]), 3)
        self.assertEqual(len(out["highlights"]), 2)
        self.assertEqual(len(server.calls), 1)
        req = server.calls[0]
        self.assertEqual(req["headers"]["Authorization"], "Bearer " + GROQ_KEY)
        body = json.loads(req["data"].decode("utf-8"))
        self.assertEqual(body["model"], "llama-3.3-70b-versatile")
        prompt = body["messages"][1]["content"]
        self.assertIn("[00:05] 이번에 합창곡을", prompt)
        self.assertIn(TITLE, prompt)
        self.assertNotIn("음악/반주 추정", prompt.split("[전사]")[1].split("아래 JSON")[0])

    def test_groq_summarize_falls_back_to_second_model_then_none(self):
        server = FakeServer(groq=[(400, {"error": "bad model"}), (200, llm_content(model="openai/gpt-oss-120b"))])
        meta = {"member": MEMBER, "title": TITLE, "duration_sec": 300, "date": "2026-12-30"}
        out = space_summary.groq_summarize(meta, space_summary.normalize_segments(sample_segments()), 300, GROQ_KEY, http=server)
        self.assertEqual(out["model"], "openai/gpt-oss-120b")
        self.assertEqual(len(server.calls), 2)

        server = FakeServer(groq=[(401, {"error": "unauthorized"})])
        out = space_summary.groq_summarize(meta, space_summary.normalize_segments(sample_segments()), 300, GROQ_KEY, http=server)
        self.assertIsNone(out)
        self.assertEqual(len(server.calls), 1)

    def test_groq_summarize_returns_partial_when_one_highlight(self):
        server = FakeServer(groq=[(200, llm_content(highlights=[{"start": "00:05", "note": "하나"}]))])
        meta = {"member": MEMBER, "title": TITLE, "duration_sec": 300, "date": "2026-12-30"}
        out = space_summary.groq_summarize(meta, space_summary.normalize_segments(sample_segments()), 300, GROQ_KEY, http=server)
        self.assertEqual(out["method"], "llm")
        self.assertTrue(out["partial"])
        self.assertEqual(len(out["highlights"]), 1)


class FallbackSummaryTests(unittest.TestCase):
    def test_build_summary_without_key_uses_rule_based_three_lines(self):
        segs = space_summary.normalize_segments(sample_segments())
        meta = {"member": MEMBER, "title": TITLE, "duration_sec": 300, "date": "2026-12-30"}
        out = space_summary.build_summary(meta, segs, 300, {}, http=FakeServer())
        self.assertEqual(out["method"], "fallback")
        self.assertEqual(len(out["summary"]), 3)
        self.assertTrue(all(line.strip() for line in out["summary"]))
        self.assertTrue(2 <= len(out["highlights"]) <= 3)
        self.assertEqual(out["highlights"], sorted(out["highlights"], key=lambda h: h["start"]))
        self.assertTrue(0 <= out["highlights"][0]["start"] <= 20)
        self.assertIn("합창", json.dumps(out["summary"], ensure_ascii=False))
        self.assertIn("키워드", out["summary"][2])

    def test_build_summary_groq_failure_falls_back(self):
        segs = space_summary.normalize_segments(sample_segments())
        meta = {"member": MEMBER, "title": TITLE, "duration_sec": 300, "date": "2026-12-30"}
        server = FakeServer(groq=[(500, {"error": "down"}), (500, {"error": "down"})])
        out = space_summary.build_summary(meta, segs, 300, {"GROQ_API_KEY": GROQ_KEY}, http=server)
        self.assertEqual(out["method"], "fallback")
        self.assertEqual(len(out["summary"]), 3)

    def test_build_summary_pads_partial_llm_highlights(self):
        segs = space_summary.normalize_segments(sample_segments())
        meta = {"member": MEMBER, "title": TITLE, "duration_sec": 300, "date": "2026-12-30"}
        server = FakeServer(groq=[(200, llm_content(highlights=[{"start": "00:05", "note": "하나"}])), (200, llm_content(highlights=[{"start": "00:05", "note": "하나"}]))])
        out = space_summary.build_summary(meta, segs, 300, {"GROQ_API_KEY": GROQ_KEY}, http=server)
        self.assertEqual(out["method"], "llm")
        self.assertGreaterEqual(len(out["highlights"]), 2)
        self.assertEqual(len(out["summary"]), 3)

    def test_fallback_handles_only_music_hints(self):
        segs = space_summary.normalize_segments([
            seg(0, 10, "(음성 인식 없음 · 음악/반주 추정)", True),
            seg(10, 20, "아", True),
        ])
        out = space_summary.fallback_summary(segs, 20)
        self.assertEqual(len(out["summary"]), 3)
        self.assertEqual(out["highlights"], [])

    def test_extract_keywords_ignores_stopwords_and_particles(self):
        segs = space_summary.normalize_segments(sample_segments())
        kws = space_summary.extract_keywords(segs)
        self.assertIn("합창곡", kws)
        self.assertIn("파스텔", kws)
        self.assertNotIn("그리고", kws)
        self.assertNotIn("해주고", kws)

    def test_compact_transcript_trims_long_input_evenly(self):
        segs = [
            {"start": i * 5.0, "end": i * 5.0 + 4.0, "text": f"발화 {i} " + "가" * 30, "is_music_hint": False}
            for i in range(400)
        ]
        compact = space_summary.compact_transcript(segs, max_chars=2000)
        self.assertLessEqual(len(compact), 2000)
        lines = compact.splitlines()
        self.assertGreater(len(lines), 5)
        self.assertTrue(lines[0].startswith("[00:00]"))
        self.assertIn("[33:", lines[-1])


class PayloadTests(unittest.TestCase):
    def info(self, **extra):
        data = {
            "member": MEMBER,
            "title": TITLE,
            "url": SPACE_URL,
            "date": "2026-12-30",
            "duration": 1440,
            "private": False,
            "summary": ["첫 줄", "둘째 줄", "셋째 줄"],
            "highlights": [
                {"start": 55, "note": "오프닝 멘트"},
                {"start": 814, "note": "핵심 구간"},
            ],
            "file_link": FILE_LINK,
            "folder_link": FOLDER_LINK,
            "modal_path": MODAL_PATH,
            "transcript_folder": f"transcripts/Spaces/{MEMBER}/2026-12-30",
            "transcripts_uploaded": True,
            "transcripts_error": "",
            "summary_method": "llm",
        }
        data.update(extra)
        return data

    def test_payload_contains_three_lines_timestamps_and_links(self):
        payload = space_summary.build_summary_payload(self.info())
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        embed = payload["embeds"][0]
        self.assertEqual(embed["title"], f"📝 스페이스 3줄 요약 · {MEMBER}")
        self.assertEqual(embed["url"], SPACE_URL)
        desc = embed["description"]
        self.assertIn(f"[{TITLE}]({SPACE_URL})", desc)
        self.assertIn("**핵심 3줄**\n1. 첫 줄\n2. 둘째 줄\n3. 셋째 줄", desc)
        self.assertIn("• `[00:55]` 오프닝 멘트", desc)
        self.assertIn("• `[13:34]` 핵심 구간", desc)
        self.assertIn(f"[드라이브]({FILE_LINK})", desc)
        self.assertIn(f"[폴더]({FOLDER_LINK})", desc)
        self.assertIn(f"media-vault · `{MODAL_PATH}`", desc)
        self.assertIn("transcripts/Spaces/아라하시 타비/2026-12-30/", desc)
        self.assertNotIn("🔒", desc)
        self.assertEqual(embed["footer"]["text"], "X 스페이스 3줄 요약 · chzzk-vod-worker")
        self.assertLessEqual(len(desc), 4000)

    def test_private_title_adds_one_warning_line(self):
        self.assertTrue(space_summary.is_private_space("참으로 쉽지 않은 해일세 (녹음X)"))
        self.assertTrue(space_summary.is_private_space("비공개 스페이스"))
        self.assertFalse(space_summary.is_private_space(TITLE))
        payload = space_summary.build_summary_payload(self.info(title="참으로 쉽지 않은 해일세 (녹음X)", private=True))
        desc = payload["embeds"][0]["description"]
        self.assertEqual(desc.count("🔒"), 1)
        self.assertIn("외부 공유·클립 금지", desc)

    def test_fallback_footer_and_upload_failure_note(self):
        payload = space_summary.build_summary_payload(self.info(
            summary_method="fallback", transcripts_uploaded=False, transcripts_error="media-vault 업로드 실패",
        ))
        embed = payload["embeds"][0]
        self.assertIn("규칙 기반 자동 추출", embed["footer"]["text"])
        self.assertIn("⚠️ 전사본 업로드 실패", embed["description"])
        self.assertNotIn("• 전사본 ·", embed["description"])

    def test_long_payload_is_truncated(self):
        payload = space_summary.build_summary_payload(self.info(summary=["가" * 500] * 3))
        self.assertLessEqual(len(payload["embeds"][0]["description"]), 4000)


class UploadTests(unittest.TestCase):
    def test_build_transcript_folder(self):
        self.assertEqual(
            space_summary.build_transcript_folder(MEMBER, "2026-12-30"),
            f"transcripts/Spaces/{MEMBER}/2026-12-30",
        )
        self.assertEqual(space_summary.build_transcript_folder("", "2026-12-30"), "transcripts/Spaces/스페이스/2026-12-30")
        self.assertEqual(
            space_summary.build_transcript_folder("a/b:c", "", today="2026-12-31"),
            "transcripts/Spaces/a b c/2026-12-31",
        )
        self.assertEqual(space_summary.build_transcript_folder("..", "2026-12-30"), "transcripts/Spaces/스페이스/2026-12-30")

    def test_upload_transcripts_posts_multipart_and_verifies_sha(self):
        server = FakeServer()
        folder = f"transcripts/Spaces/{MEMBER}/2026-12-30"
        files = {"summary.md": "# 요약", "transcript.json": '{"a": 1}', "transcript.srt": "1\n00:00:00,000 --> 00:00:01,000\n안녕\n"}
        out = space_summary.upload_transcripts(files, folder, VAULT_TOKEN, http=server)
        self.assertEqual([r["name"] for r in out], ["summary.md", "transcript.json", "transcript.srt"])
        self.assertTrue(all(r["verified"] for r in out))
        self.assertEqual(out[0]["path"], f"{folder}/summary.md")
        self.assertEqual(len(server.uploads), 3)
        fields, file_bytes = server.uploads[0]
        self.assertEqual(fields["folder"], folder)
        self.assertEqual(fields["filename"], "summary.md")
        self.assertEqual(file_bytes, "# 요약".encode("utf-8"))
        self.assertEqual(server.calls[0]["headers"]["Authorization"], "Bearer " + VAULT_TOKEN)

    def test_upload_transcripts_raises_on_failure_or_sha_mismatch(self):
        folder = f"transcripts/Spaces/{MEMBER}/2026-12-30"
        with self.assertRaises(space_summary.SpaceSummaryError):
            space_summary.upload_transcripts({"summary.md": "# x"}, folder, VAULT_TOKEN, http=FakeServer(upload="fail"))
        with self.assertRaises(space_summary.SpaceSummaryError):
            space_summary.upload_transcripts({"summary.md": "# x"}, folder, VAULT_TOKEN, http=FakeServer(upload="bad_sha"))
        with self.assertRaises(space_summary.SpaceSummaryError):
            space_summary.upload_transcripts({"summary.md": "# x"}, folder, "", http=FakeServer())

    def test_build_summary_md_contains_essentials(self):
        meta = {"member": MEMBER, "title": TITLE, "url": SPACE_URL, "date": "2026-12-30", "duration_sec": 1440,
                "file": "a.m4a", "size": 12345, "file_link": FILE_LINK, "modal_path": MODAL_PATH}
        transcription = {"model": "large-v3-turbo", "language": "ko", "segment_count": 232}
        summary = {
            "summary": ["첫 줄", "둘째 줄", "셋째 줄"],
            "highlights": [{"start": 55, "note": "오프닝", "quote": "안녕하세요"}],
            "method": "llm", "model": "llama-3.3-70b-versatile", "private": False,
        }
        md = space_summary.build_summary_md(meta, transcription, summary, "2026-12-30 23:00 KST", "transcripts/Spaces/x")
        self.assertIn(f'# 🎙️ {MEMBER} X 스페이스 요약 — "{TITLE}"', md)
        self.assertIn("1. 첫 줄\n2. 둘째 줄\n3. 셋째 줄", md)
        self.assertIn("- `[00:55]` 오프닝", md)
        self.assertIn("`transcripts/Spaces/x/`", md)
        self.assertIn("Groq `llama-3.3-70b-versatile`", md)
        self.assertNotIn("🔒", md)


class ShrinkTests(unittest.TestCase):
    def test_choose_shrink_bitrate_bounds(self):
        self.assertEqual(space_summary.choose_shrink_bitrate(0), 24)
        self.assertEqual(space_summary.choose_shrink_bitrate(60), 64)
        kbps = space_summary.choose_shrink_bitrate(345 * 60)
        self.assertGreaterEqual(kbps, 16)
        self.assertLessEqual(kbps, 64)
        # 150MB 한도의 80% 안에 들어가는지 확인
        self.assertLessEqual(kbps * 1000 / 8 * 345 * 60, space_summary.MAX_AUDIO_BYTES)

    def test_shrink_audio_builds_ffmpeg_command_and_checks_output(self):
        def runner(cmd, capture_output=True, timeout=None):
            out_path = cmd[-1]
            with open(out_path, "wb") as fh:
                fh.write(b"small")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "in.m4a")
            dst = os.path.join(td, "out.m4a")
            with open(src, "wb") as fh:
                fh.write(b"big")
            calls = []

            def rec_runner(cmd, **kw):
                calls.append(cmd)
                return runner(cmd, **kw)

            out = space_summary.shrink_audio(src, dst, 345 * 60, runner=rec_runner)
            self.assertTrue(os.path.isfile(dst))
            self.assertEqual(out["size"], 5)
            self.assertIn("-ac", calls[0])
            self.assertIn("16000", calls[0])
            self.assertIn("aac", calls[0])
            self.assertIn(f"{out['bitrate_kbps']}k", calls[0])

    def test_shrink_audio_raises_on_ffmpeg_failure(self):
        bad = subprocess.CompletedProcess(["ffmpeg"], 1, b"", b"boom")
        with self.assertRaises(space_summary.SpaceSummaryError):
            space_summary.shrink_audio("in.m4a", "out.m4a", 100, runner=lambda *a, **k: bad)


class RunFlowTests(unittest.TestCase):
    def run_summary(self, env_obj, server=None, dm=None, **kwargs):
        server = server or FakeServer()
        dm = dm if dm is not None else FakeDreamSender()
        out = space_summary.run(env_obj=env_obj, http=server, dm_sender=dm, sleep=lambda s: None, **kwargs)
        return out, server, dm

    def test_full_success_flow_transcribes_uploads_and_sends_one_dm(self):
        out, server, dm = self.run_summary(base_env())
        self.assertTrue(out["ok"])
        self.assertFalse(out["skipped"])
        self.assertEqual(out["summary_method"], "llm")
        self.assertEqual(out["summary_model"], "llama-3.3-70b-versatile")
        self.assertEqual(out["segment_count"], 7)
        self.assertTrue(out["dm_sent"])
        self.assertTrue(out["transcripts_error"] == "")
        self.assertEqual(out["transcript_folder"], f"transcripts/Spaces/{MEMBER}/2026-12-30")
        self.assertEqual(out["uploaded"], [
            f"transcripts/Spaces/{MEMBER}/2026-12-30/summary.md",
            f"transcripts/Spaces/{MEMBER}/2026-12-30/transcript.json",
            f"transcripts/Spaces/{MEMBER}/2026-12-30/transcript.srt",
        ])
        # 오디오는 media-vault /stream 에서 받았다
        stream_calls = [c for c in server.calls if "/stream?" in c["url"]]
        self.assertEqual(len(stream_calls), 1)
        self.assertEqual(stream_calls[0]["headers"]["Authorization"], "Bearer " + VAULT_TOKEN)
        # 전사 요청: SPACE_TRANSCRIBER_API_TOKEN 우선, base64 로 원본 바이트
        transcribe_calls = [c for c in server.calls if "transcribe" in c["url"]]
        self.assertEqual(len(transcribe_calls), 1)
        self.assertEqual(transcribe_calls[0]["headers"]["Authorization"], "Bearer " + TRANSCRIPT_TOKEN)
        body = json.loads(transcribe_calls[0]["data"].decode("utf-8"))
        self.assertEqual(base64.b64decode(body["audio_base64"]), b"AUDIO-BYTES-SAMPLE")
        self.assertEqual(body["language"], "ko")
        self.assertEqual(transcribe_calls[0]["timeout"], space_summary.transcribe_timeout(300))
        # 업로드 3종
        self.assertEqual(len(server.uploads), 3)
        self.assertEqual([u[0]["filename"] for u in server.uploads], ["summary.md", "transcript.json", "transcript.srt"])
        # 개인 DM 한 통
        self.assertEqual(len(dm.calls), 1)
        self.assertEqual(dm.calls[0]["user_id"], OWNER)
        payload = dm.calls[0]["payload"]
        desc = payload["embeds"][0]["description"]
        self.assertIn("**핵심 3줄**", desc)
        self.assertIn("`[00:05]`", desc)
        self.assertIn("`[02:30]`", desc)
        self.assertIn("[드라이브]", desc)
        self.assertIn("media-vault", desc)
        self.assertIn("전사본 · `transcripts/Spaces/", desc)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        # 업로드된 transcript.json/srt 내용 확인
        uploaded = dict((f["filename"], data) for f, data in server.uploads)
        doc = json.loads(uploaded["transcript.json"].decode("utf-8"))
        self.assertEqual(doc["meta"]["title"], TITLE)
        self.assertEqual(doc["transcription"]["model"], "large-v3-turbo")
        self.assertEqual(len(doc["segments"]), 7)
        self.assertIn("00:00:00,000 --> 00:00:04,500", uploaded["transcript.srt"].decode("utf-8"))
        self.assertIn("## 📌 핵심 요약 (3줄)", uploaded["summary.md"].decode("utf-8"))
        # 토큰이 결과·로그에 새지 않는다
        for secret in (TRANSCRIPT_TOKEN, VAULT_TOKEN, GROQ_KEY, BOT_TOKEN):
            self.assertNotIn(secret, json.dumps(out, ensure_ascii=False))
            self.assertNotIn(secret, json.dumps(payload, ensure_ascii=False))

    def test_transcriber_token_falls_back_to_media_vault_token(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            out, server, _ = self.run_summary(base_env(SPACE_TRANSCRIBER_API_TOKEN=""))
        self.assertTrue(out["ok"])
        transcribe_calls = [c for c in server.calls if "transcribe" in c["url"]]
        self.assertEqual(transcribe_calls[0]["headers"]["Authorization"], "Bearer " + VAULT_TOKEN)
        for secret in (TRANSCRIPT_TOKEN, VAULT_TOKEN, GROQ_KEY, BOT_TOKEN):
            self.assertNotIn(secret, buf.getvalue())

    def test_skips_silently_without_secrets(self):
        class NoCalls:
            def __call__(self, *a, **kw):
                raise AssertionError("http 가 불리면 안 돼요")

        dm = FakeDreamSender()
        out = space_summary.run(
            env_obj={"SPACE_RESULT_JSON": json.dumps(result_dict(), ensure_ascii=False)},
            http=NoCalls(),
            dm_sender=dm,
            sleep=lambda s: None,
        )
        self.assertTrue(out["ok"])
        self.assertTrue(out["skipped"])
        self.assertEqual(out["reason"], "SPACE_TRANSCRIBER_API_TOKEN · MEDIA_VAULT_TOKEN 없음")
        self.assertEqual(dm.calls, [])

    def test_skips_without_result_file_or_on_dry_run_or_skip_flag(self):
        class NoCalls:
            def __call__(self, *a, **kw):
                raise AssertionError("http 가 불리면 안 돼요")

        dm = FakeDreamSender()
        for env_obj in (
            {"SPACE_TRANSCRIBER_API_TOKEN": TRANSCRIPT_TOKEN, "SPACE_RESULT_FILE": "/nonexistent/space-result.json"},
            base_env(result_dict(dry_run=True)),
            base_env(SPACE_SUMMARY_SKIP="1"),
            base_env(result_dict(ok=False)),
            base_env(result_dict(modal_path="", file_link="")),
        ):
            out = space_summary.run(env_obj=env_obj, http=NoCalls(), dm_sender=dm, sleep=lambda s: None)
            self.assertTrue(out["ok"])
            self.assertTrue(out["skipped"])
        self.assertEqual(dm.calls, [])

    def test_result_file_is_read_from_disk(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "space-result.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(result_dict(), fh, ensure_ascii=False)
            env_obj = base_env()
            env_obj.pop("SPACE_RESULT_JSON")
            env_obj["SPACE_RESULT_FILE"] = path
            out, server, dm = self.run_summary(env_obj)
        self.assertTrue(out["ok"])
        self.assertEqual(len(dm.calls), 1)

    def test_transcribe_failure_retries_three_times_then_returns_error_without_dm(self):
        server = FakeServer(transcribe=[(500, {"detail": "gpu cold"})] * 5)
        sleeps = []
        out = space_summary.run(
            env_obj=base_env(),
            http=server,
            dm_sender=FakeDreamSender(),
            sleep=sleeps.append,
        )
        self.assertFalse(out["ok"])
        self.assertTrue(out["skipped"] is False)
        self.assertEqual(out["stage"], "transcribe")
        self.assertIn("전사 요청 실패", out["error"])
        transcribe_calls = [c for c in server.calls if "transcribe" in c["url"]]
        self.assertEqual(len(transcribe_calls), space_summary.TRANSCRIBE_ATTEMPTS)
        self.assertEqual(sleeps, [5, 10])
        self.assertEqual(server.uploads, [])
        self.assertNotIn("AUDIO-BYTES", json.dumps(out))

    def test_transcribe_retry_then_success(self):
        server = FakeServer(transcribe=[(503, {"detail": "busy"}), (200, transcribe_response())])
        out, server, dm = self.run_summary(base_env(), server=server)
        self.assertTrue(out["ok"])
        self.assertEqual(len([c for c in server.calls if "transcribe" in c["url"]]), 2)
        self.assertEqual(len(dm.calls), 1)

    def test_transcribe_auth_error_does_not_retry(self):
        server = FakeServer(transcribe=[(401, {"detail": "unauthorized"})])
        out, server, dm = self.run_summary(base_env(), server=server)
        self.assertFalse(out["ok"])
        self.assertEqual(out["stage"], "transcribe")
        self.assertIn("인증 실패", out["error"])
        self.assertEqual(len([c for c in server.calls if "transcribe" in c["url"]]), 1)
        self.assertEqual(dm.calls, [])

    def test_transcribe_413_reports_size_limit(self):
        server = FakeServer(transcribe=[(413, {"detail": "audio too large"})])
        out, _, _ = self.run_summary(base_env(), server=server)
        self.assertFalse(out["ok"])
        self.assertIn("150MB", out["error"])

    def test_empty_transcription_segments_fails_gracefully(self):
        server = FakeServer(transcribe=[(200, transcribe_response(segments=[]))])
        out, _, _ = self.run_summary(base_env(), server=server)
        self.assertFalse(out["ok"])
        self.assertEqual(out["stage"], "transcribe")

    def test_main_returns_zero_even_when_transcription_fails(self):
        buf = io.StringIO()
        with mock.patch.object(space_summary, "run", return_value={"ok": False, "stage": "transcribe", "error": "x"}):
            with redirect_stdout(buf):
                code = space_summary.main([])
        self.assertEqual(code, 0)
        with mock.patch.object(space_summary, "run", side_effect=RuntimeError("kaboom")):
            with redirect_stdout(buf):
                code = space_summary.main([])
        self.assertEqual(code, 0)

    def test_upload_failure_still_sends_summary_dm(self):
        out, server, dm = self.run_summary(base_env(), server=FakeServer(upload="fail"))
        self.assertTrue(out["ok"])
        self.assertFalse(out["skipped"])
        self.assertEqual(out["uploaded"], [])
        self.assertIn("media-vault 업로드 실패", out["transcripts_error"])
        self.assertEqual(len(dm.calls), 1)
        desc = dm.calls[0]["payload"]["embeds"][0]["description"]
        self.assertIn("⚠️ 전사본 업로드 실패", desc)
        self.assertIn("**핵심 3줄**", desc)

    def test_audio_downloads_from_drive_when_modal_path_missing(self):
        env_obj = base_env(
            result_dict(modal_path="", modal_verified=False),
            GOOGLE_CLIENT_ID="cid",
            GOOGLE_CLIENT_SECRET="csecret",
            GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP="refresh-token",
        )
        server = FakeServer(drive=True)
        out = space_summary.run(
            env_obj=env_obj,
            http=server,
            dm_sender=FakeDreamSender(),
            sleep=lambda s: None,
            token_getter=lambda *a, **kw: "drive-access-token",
        )
        self.assertTrue(out["ok"])
        drive_calls = [c for c in server.calls if "googleapis.com/drive" in c["url"]]
        self.assertEqual(len(drive_calls), 1)
        self.assertIn("1AbCdEfGhIjKlMnOpQrStUv", drive_calls[0]["url"])
        self.assertIn("alt=media", drive_calls[0]["url"])
        self.assertEqual(drive_calls[0]["headers"]["Authorization"], "Bearer drive-access-token")
        self.assertEqual(len(server.uploads), 3)  # 전사본은 media-vault 토큰으로 올린다

    def test_local_audio_path_used_without_vault_token(self):
        with tempfile.TemporaryDirectory() as td:
            audio_path = os.path.join(td, "local.m4a")
            with open(audio_path, "wb") as fh:
                fh.write(b"LOCAL-AUDIO")
            env_obj = base_env(
                MEDIA_VAULT_TOKEN="",
                SPACE_TRANSCRIBER_API_TOKEN=TRANSCRIPT_TOKEN,
                SPACE_AUDIO_PATH=audio_path,
            )
            out, server, dm = self.run_summary(env_obj)
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], [])
        self.assertEqual(out["transcripts_error"], "MEDIA_VAULT_TOKEN 없음")
        transcribe_calls = [c for c in server.calls if "transcribe" in c["url"]]
        body = json.loads(transcribe_calls[0]["data"].decode("utf-8"))
        self.assertEqual(base64.b64decode(body["audio_base64"]), b"LOCAL-AUDIO")
        self.assertEqual(len(dm.calls), 1)
        self.assertNotIn("• 전사본 ·", dm.calls[0]["payload"]["embeds"][0]["description"])

    def test_oversized_audio_is_shrunk_before_transcribe(self):
        wrote = []

        def runner(cmd, capture_output=True, timeout=None):
            src = cmd[cmd.index("-i") + 1]
            dst = cmd[-1]
            with open(src, "rb") as fh:
                data = fh.read()
            with open(dst, "wb") as fh:
                fh.write(data[:50])
            wrote.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch.object(space_summary, "MAX_AUDIO_BYTES", 100):
            server = FakeServer(stream_body=b"Z" * 150)
            out = space_summary.run(
                env_obj=base_env(),
                http=server,
                dm_sender=FakeDreamSender(),
                sleep=lambda s: None,
                runner=runner,
            )
        self.assertTrue(out["ok"])
        self.assertTrue(out["audio_shrunk"])
        self.assertEqual(out["audio_bytes"], 50)
        self.assertEqual(len(wrote), 1)
        transcribe_calls = [c for c in server.calls if "transcribe" in c["url"]]
        body = json.loads(transcribe_calls[0]["data"].decode("utf-8"))
        self.assertEqual(len(base64.b64decode(body["audio_base64"])), 50)

    def test_dm_failure_does_not_break_result(self):
        out, _, _ = self.run_summary(base_env(), dm=FakeDreamSender(ok=False))
        self.assertTrue(out["ok"])
        self.assertFalse(out["dm_sent"])
        self.assertEqual(len(out["uploaded"]), 3)

    def test_no_groq_key_uses_fallback_end_to_end(self):
        out, server, dm = self.run_summary(base_env(GROQ_API_KEY=""))
        self.assertTrue(out["ok"])
        self.assertEqual(out["summary_method"], "fallback")
        self.assertEqual(len(out["summary"]), 3)
        self.assertFalse([c for c in server.calls if "api.groq.com" in c["url"]])
        self.assertIn("규칙 기반 자동 추출", dm.calls[0]["payload"]["embeds"][0]["footer"]["text"])

    def test_private_title_dm_has_one_warning_line(self):
        out, _, dm = self.run_summary(base_env(result_dict(title="참으로 쉽지 않은 해일세 (녹음X)")))
        self.assertTrue(out["ok"])
        self.assertTrue(out["private"])
        desc = dm.calls[0]["payload"]["embeds"][0]["description"]
        self.assertEqual(desc.count("🔒"), 1)


class RecordSpaceResultFileTests(unittest.TestCase):
    def test_write_result_file_roundtrip_and_empty_path(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "sub", "space-result.json")
            self.assertTrue(record_space.write_result_file(path, result_dict()))
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data["modal_path"], MODAL_PATH)
            self.assertFalse(os.path.exists(path + ".tmp"))
            self.assertFalse(record_space.write_result_file("", result_dict()))

    def test_main_writes_result_file_only_on_success(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "space-result.json")
            env_obj = {
                "SPACE_URL": SPACE_URL,
                "MEMBER_NAME": MEMBER,
                "SPACE_RESULT_FILE": path,
            }
            with mock.patch.dict(os.environ, env_obj, clear=True), \
                    mock.patch.object(record_space, "run", return_value=result_dict()):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = record_space.main([])
            self.assertEqual(code, 0)
            self.assertTrue(os.path.isfile(path))
            os.remove(path)
            with mock.patch.dict(os.environ, env_obj, clear=True), \
                    mock.patch.object(record_space, "run", side_effect=record_space.SpaceError("쿠키 만료")):
                with redirect_stdout(io.StringIO()):
                    code = record_space.main([])
            self.assertEqual(code, 1)
            self.assertFalse(os.path.isfile(path))

    def test_workflow_wires_summary_step_without_touching_record_step(self):
        wf = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "record-space.yml").read_text(encoding="utf-8")
        self.assertIn("id: record", wf)
        self.assertIn("SPACE_RESULT_FILE: ${{ runner.temp }}/space-result.json", wf)
        self.assertIn("python3 scripts/record_space.py", wf)
        self.assertIn("name: Transcribe & 3-line summary DM", wf)
        self.assertIn("continue-on-error: true", wf)
        self.assertIn("python3 scripts/space_summary.py", wf)
        summary_part = wf.split("Transcribe & 3-line summary DM", 1)[1]
        for name in ("SPACE_TRANSCRIBER_API_TOKEN", "MEDIA_VAULT_TOKEN", "GROQ_API_KEY", "PANDA_BOT_TOKEN",
                     "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP"):
            self.assertIn(f"secrets.{name}", summary_part)
        for name in ("X_AUTH_TOKEN", "X_CT0", "GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP", "MEDIA_VAULT_TOKEN"):
            self.assertIn(f"secrets.{name}", wf.split("Transcribe & 3-line summary DM", 1)[0])
        # 요약 단계는 녹음 단계 뒤·같은 작업 안에서 돈다
        self.assertLess(wf.index("python3 scripts/record_space.py"), wf.index("python3 scripts/space_summary.py"))
        self.assertEqual(wf.count("runs-on: ubuntu-latest"), 1)


if __name__ == "__main__":
    unittest.main()
