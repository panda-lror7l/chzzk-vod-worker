#!/usr/bin/env python3
"""X 스페이스 녹음이 끝난 직후 전사 → 3줄 요약 → 타임스탬프 DM.

GitHub Actions `.github/workflows/record-space.yml` 의 녹음 단계 다음에 돈다.
녹음·드라이브 업로드·media-vault 업로드가 끝나면 `record_space.py` 가 남긴 결과 JSON
(`SPACE_RESULT_FILE`)을 읽어서:

  1. Modal `space-transcriber`(faster-whisper large-v3-turbo)로 `.m4a` 를 전사한다.
     — 오디오는 media-vault `/stream` 에서 받고(없으면 드라이브 파일에서 받는다),
       150MB 를 넘으면 ffmpeg 로 낮은 비트레이트 모노로 줄여 다시 보낸다.
  2. `transcript.json` · `transcript.srt` · `summary.md` 를 만들어 Modal media-vault
     `transcripts/Spaces/<멤버>/<YYYY-MM-DD>/` 에 올린다.
  3. 핵심 3줄 + 바로 듣기 좋은 구간 2~3개(타임스탬프)를 만든다.
     — `GROQ_API_KEY` 가 있으면 Groq LLM 요약, 없거나 실패하면 규칙 기반 추출 요약.
  4. 지용님 개인 디스코드 DM 하나로만 보낸다(외부 공유 없음).

환경변수
  SPACE_RESULT_FILE            record_space.py 가 남긴 결과 JSON 경로(필수는 아님)
  MEDIA_VAULT_TOKEN            media-vault Bearer 토큰 (오디오 받기·전사본 업로드)
  SPACE_TRANSCRIBER_API_TOKEN  Modal space-transcriber Bearer 토큰(없으면 MEDIA_VAULT_TOKEN)
  SPACE_TRANSCRIBER_URL        space-transcriber 주소 덮어쓰기 (선택)
  MEDIA_VAULT_URL              media-vault 주소 덮어쓰기 (선택)
  GROQ_API_KEY                 약용 LLM 키 (없으면 규칙 기반 요약)
  DISCORD_BOT_TOKEN / DISCORD_USER_ID  개인 DM 전송
  SPACE_SUMMARY_SKIP=1         요약 단계 전체를 건너뛴다
  SPACE_LANGUAGE               전사 언어 (기본 ko)

어떤 실패가 나도 녹음·업로드 성공에는 영향을 주지 않는다. 이 스크립트는 조용히 건너뛰거나
0 으로 끝난다.
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
from datetime import datetime, timedelta, timezone

import cut

SPACE_TRANSCRIBER_URL = "https://tabilove-0907-bboong--transcribe.us-east.modal.run"
MODAL_VAULT_URL = "https://tabilove-0907-bboong--media-vault-api.us-east.modal.run"
TRANSCRIPTS_ROOT = "transcripts/Spaces"
GROQ_API = "https://api.groq.com/openai/v1"
GROQ_MODELS = ("llama-3.3-70b-versatile", "openai/gpt-oss-120b")
DRIVE_API = "https://www.googleapis.com/drive/v3/files"
KST = timezone(timedelta(hours=9))

MAX_AUDIO_BYTES = 150 * 1024 * 1024
TRANSCRIBE_MIN_TIMEOUT = 300
TRANSCRIBE_MAX_TIMEOUT = 1800
TRANSCRIBE_ATTEMPTS = 3
TRANSCRIBE_RETRY_STATUSES = (0, 429, 500, 502, 503, 504)
VAULT_SEGMENT_MAX_BYTES = 200
SRT_MIN_CUE_MS = 1
DISCORD_DESC_LIMIT = 4000
PROMPT_TRANSCRIPT_MAX_CHARS = 24000
HIGHLIGHT_MIN = 2
HIGHLIGHT_MAX = 3
NO_TEXT_MARKER = "(음성 인식 없음 · 음악/반주 추정)"

PRIVATE_TITLE_RE = re.compile(r"녹음\s*[xX×✕]|비공개|공유\s*금지|클립\s*금지|전재\s*금지")

KOREAN_STOPWORDS = frozenset({
    "그리고", "그래서", "근데", "진짜", "이거", "그거", "저거", "있어요", "없어요", "해서",
    "하는", "하고", "우리", "나는", "내가", "너무", "그러니까", "약간", "정말", "이런", "그런",
    "저런", "같아요", "같아", "하면", "해요", "했어", "했어요", "하는데", "있잖아", "있잖아요",
    "뭐지", "뭐야", "그니까", "아니", "맞아", "맞아요", "그냥", "조금", "많이", "다시", "지금",
    "오늘", "내일", "어제", "여기", "거기", "저기", "이제", "아직", "벌써", "진짜로", "완전",
    "계속", "다들", "여러분", "그런데", "하지만", "그래가지고", "그러면", "이렇게", "그렇게",
    "저렇게", "어떻게", "왜냐하면", "때문에", "위해서", "대해서", "통해서", "부터", "까지",
    "에서", "으로", "하고는", "있습니다", "합니다", "입니다", "거예요", "거야", "건데", "하면은",
    "그렇다면", "이번에", "요즘", "밖에", "처럼", "같은", "다른", "모든", "어떤", "무슨",
})
KOREAN_PARTICLES = (
    "에서는", "으로는", "까지는", "부터는", "이라고", "한테서", "한테", "에게서", "에게",
    "에서", "으로", "하고", "이랑", "라고", "께서", "부터", "까지", "처럼", "보다", "만큼",
    "이란", "라는", "이나", "든지", "은", "는", "이", "가", "을", "를", "의", "에", "도",
    "로", "만", "야", "아", "와", "과", "랑",
)


class SpaceSummaryError(Exception):
    pass


def env(name, default=""):
    return str(os.environ.get(name) or default).strip()


def log(msg):
    print("[space-summary] " + str(msg), flush=True)


# ---------------------------------------------------------------- 공통 정리


def vault_segment(value, max_bytes=VAULT_SEGMENT_MAX_BYTES, fallback=""):
    """media-vault 가 받아 주는 경로 조각으로 다듬는다."""
    text = str(value or "")
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp"))
    text = re.sub(r'[/\\<>:"|?*]+', " ", text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\.{2,}", ".", text)
    text = text.strip(" .")
    raw = text.encode("utf-8")
    if len(raw) > max_bytes:
        text = raw[:max_bytes].decode("utf-8", "ignore").strip(" .")
    return text or fallback


def build_transcript_folder(member_label, date_str, today=""):
    """media-vault 전사본 폴더 — `transcripts/Spaces/<멤버>/<YYYY-MM-DD>`."""
    member = vault_segment(cut.member_folder_name(member_label) or "", fallback="스페이스")
    date_part = vault_segment(date_str, fallback="") or vault_segment(
        today or datetime.now(KST).strftime("%Y-%m-%d"), fallback="unknown"
    )
    return f"{TRANSCRIPTS_ROOT}/{member}/{date_part}"


def is_private_space(title):
    """제목에 `(녹음X)` 같은 비공개 표시가 있으면 True."""
    return bool(PRIVATE_TITLE_RE.search(str(title or "")))


def fmt_duration_kr(seconds):
    seconds = max(0, int(round(float(seconds or 0))))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}시간")
    if m or h:
        parts.append(f"{m}분")
    if s or not parts:
        parts.append(f"{s}초")
    return " ".join(parts)


def fmt_ts_short(seconds):
    seconds = max(0, int(round(float(seconds or 0))))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def srt_timestamp(seconds):
    ms_total = max(0, int(round(float(seconds or 0) * 1000.0)))
    h, rem = divmod(ms_total, 3600 * 1000)
    m, rem = divmod(rem, 60 * 1000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_timestamp(value):
    """초(float) · `MM:SS` · `HH:MM:SS` · `[MM:SS]` → 초(float). 못 읽으면 None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        sec = float(value)
        return sec if sec >= 0 else None
    text = str(value or "").strip().strip("[]()")
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    parts = text.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if any(n < 0 for n in nums):
        return None
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def now_kst(now=None):
    if now is None:
        return datetime.now(KST)
    if callable(now):
        value = now()
    else:
        value = now
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=KST)
    return datetime.now(KST)


# ---------------------------------------------------------------- 결과 JSON 읽기


def _truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def load_result(env_obj):
    """record_space.py 결과를 env/파일에서 읽는다. 없으면 None."""
    path = str(env_obj.get("SPACE_RESULT_FILE") or "").strip()
    if path:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None
    inline = str(env_obj.get("SPACE_RESULT_JSON") or "").strip()
    if inline:
        try:
            data = json.loads(inline)
            return data if isinstance(data, dict) else None
        except ValueError:
            return None
    url = str(env_obj.get("SPACE_URL") or "").strip()
    file_name = str(env_obj.get("SPACE_FILE") or "").strip()
    modal_path = str(env_obj.get("SPACE_MODAL_PATH") or "").strip()
    file_link = str(env_obj.get("SPACE_FILE_LINK") or "").strip()
    if not (url or file_name or modal_path or file_link):
        return None
    if _truthy(env_obj.get("DRY_RUN")):
        return {"ok": True, "dry_run": True}
    try:
        duration = int(float(str(env_obj.get("SPACE_DURATION") or "0").strip() or 0))
    except ValueError:
        duration = 0
    try:
        size = int(float(str(env_obj.get("SPACE_SIZE") or "0").strip() or 0))
    except ValueError:
        size = 0
    return {
        "ok": True,
        "dry_run": False,
        "space_id": str(env_obj.get("SPACE_ID") or "").strip(),
        "url": url,
        "member": str(env_obj.get("SPACE_MEMBER") or "").strip(),
        "title": str(env_obj.get("SPACE_TITLE") or "").strip(),
        "date": str(env_obj.get("SPACE_DATE") or "").strip(),
        "file": file_name,
        "size": size,
        "duration": duration,
        "hit_limit": _truthy(env_obj.get("SPACE_HIT_LIMIT")),
        "drive_email": str(env_obj.get("SPACE_DRIVE_EMAIL") or "").strip(),
        "file_link": file_link,
        "folder_link": str(env_obj.get("SPACE_FOLDER_LINK") or "").strip(),
        "folder": str(env_obj.get("SPACE_FOLDER") or "").strip(),
        "modal_path": modal_path,
        "modal_verified": _truthy(env_obj.get("SPACE_MODAL_VERIFIED")),
    }


# ---------------------------------------------------------------- 오디오 가져오기


def extract_drive_file_id(file_link):
    m = re.search(r"/d/([A-Za-z0-9_-]{10,})", str(file_link or ""))
    if m:
        return m.group(1)
    m = re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", str(file_link or ""))
    return m.group(1) if m else ""


def _download_timeout(size_hint):
    try:
        size = int(size_hint or 0)
    except (TypeError, ValueError):
        size = 0
    return max(120, min(900, 60 + size // (256 * 1024)))


def download_from_vault(modal_path, vault_token, base_url=MODAL_VAULT_URL, http=cut.http_request, size_hint=0):
    """media-vault `/stream` 에서 녹음 원본을 받는다."""
    if not modal_path:
        raise SpaceSummaryError("media-vault 경로가 없어요")
    url = (
        f"{str(base_url or MODAL_VAULT_URL).rstrip('/')}/stream?path="
        + urllib.parse.quote(str(modal_path), safe="")
    )
    headers = {"Authorization": "Bearer " + vault_token, "Accept": "*/*"}
    status, body, _ = http(url, method="GET", headers=headers, timeout=_download_timeout(size_hint))
    if status != 200 or not body:
        raise SpaceSummaryError(f"media-vault 원본 내려받기 실패 (HTTP {status})")
    return bytes(body)


def download_from_drive(file_link, env_obj, http=cut.http_request, token_getter=None):
    """media-vault 에 없을 때 드라이브 파일에서 원본을 받는다."""
    file_id = extract_drive_file_id(file_link)
    if not file_id:
        raise SpaceSummaryError("드라이브 파일 ID 를 찾지 못했어요")
    token_getter = token_getter or cut.google_access_token
    client_id = str(env_obj.get("GOOGLE_CLIENT_ID") or "").strip()
    client_secret = str(env_obj.get("GOOGLE_CLIENT_SECRET") or "").strip()
    refresh = str(env_obj.get("GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP") or "").strip()
    if not refresh:
        raise SpaceSummaryError("드라이브 예비 토큰이 없어요")
    token = token_getter(client_id, client_secret, refresh, http=http)
    if not token:
        raise SpaceSummaryError("드라이브 토큰 발급에 실패했어요")
    url = f"{DRIVE_API}/{urllib.parse.quote(file_id, safe='')}?alt=media"
    status, body, _ = http(url, method="GET", headers={"Authorization": "Bearer " + token}, timeout=600)
    if status != 200 or not body:
        raise SpaceSummaryError(f"드라이브 원본 내려받기 실패 (HTTP {status})")
    return bytes(body)


def choose_shrink_bitrate(duration_sec, limit_bytes=MAX_AUDIO_BYTES):
    """150MB 안에 들어가도록 모노 AAC 비트레이트(kbps)를 고른다."""
    try:
        duration = float(duration_sec or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        return 24
    # 목표 용량은 한도의 80% — 컨테이너 오버헤드를 조금 남긴다.
    target_bps = int(limit_bytes * 0.8 * 8 / duration)
    kbps = target_bps // 1000
    return max(16, min(64, kbps))


def shrink_audio(audio_path, out_path, duration_sec, limit_bytes=MAX_AUDIO_BYTES, runner=subprocess.run):
    """전사 요청 한도(150MB)를 넘는 오디오를 ffmpeg 로 모노 저비트레이트 m4a 로 줄인다."""
    kbps = choose_shrink_bitrate(duration_sec, limit_bytes)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", audio_path,
        "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "aac", "-b:a", f"{kbps}k", "-movflags", "+faststart",
        out_path,
    ]
    try:
        proc = runner(cmd, capture_output=True, timeout=1800)
    except Exception as exc:  # noqa: BLE001
        raise SpaceSummaryError(f"오디오 축소 실패 — {type(exc).__name__}") from exc
    if getattr(proc, "returncode", 1) != 0 or not os.path.isfile(out_path):
        tail = ""
        err = getattr(proc, "stderr", b"") or b""
        if isinstance(err, (bytes, bytearray)):
            err = err.decode("utf-8", "replace")
        lines = [ln.strip() for ln in str(err).splitlines() if ln.strip()]
        if lines:
            tail = lines[-1][-160:]
        raise SpaceSummaryError("오디오 축소 실패" + (f" — {tail}" if tail else ""))
    return {"path": out_path, "bitrate_kbps": kbps, "size": os.path.getsize(out_path)}


def fetch_audio(result, env_obj, workdir, http=cut.http_request, runner=subprocess.run, token_getter=None):
    """녹음 원본 바이트를 준비한다(로컬 경로 → media-vault → 드라이브 순)."""
    vault_token = str(env_obj.get("MEDIA_VAULT_TOKEN") or "").strip()
    vault_url = str(env_obj.get("MEDIA_VAULT_URL") or "").strip() or MODAL_VAULT_URL
    local_path = str(env_obj.get("SPACE_AUDIO_PATH") or "").strip()
    data = None
    if local_path and os.path.isfile(local_path):
        with open(local_path, "rb") as fh:
            data = fh.read()
    if data is None and result.get("modal_path") and vault_token:
        data = download_from_vault(
            result.get("modal_path"), vault_token, base_url=vault_url, http=http, size_hint=result.get("size")
        )
    if data is None and result.get("file_link"):
        try:
            data = download_from_drive(result["file_link"], env_obj, http=http, token_getter=token_getter)
        except SpaceSummaryError:
            if not result.get("modal_path"):
                raise
    if not data:
        raise SpaceSummaryError("전사할 녹음 원본을 찾지 못했어요")
    if len(data) <= MAX_AUDIO_BYTES:
        return {"bytes": data, "shrunk": False, "bitrate_kbps": 0, "size": len(data)}
    src_path = os.path.join(workdir, "source-audio.bin")
    out_path = os.path.join(workdir, "shrink-audio.m4a")
    with open(src_path, "wb") as fh:
        fh.write(data)
    duration = result.get("duration") or 0
    shrunk = shrink_audio(src_path, out_path, duration, runner=runner)
    with open(shrunk["path"], "rb") as fh:
        small = fh.read()
    if len(small) <= MAX_AUDIO_BYTES:
        return {"bytes": small, "shrunk": True, "bitrate_kbps": shrunk["bitrate_kbps"], "size": len(small)}
    return {"bytes": small, "shrunk": True, "bitrate_kbps": shrunk["bitrate_kbps"], "size": len(small)}


# ---------------------------------------------------------------- 전사


def transcribe_timeout(duration_sec):
    try:
        duration = float(duration_sec or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return max(TRANSCRIBE_MIN_TIMEOUT, min(TRANSCRIBE_MAX_TIMEOUT, int(duration * 0.25) + 180))


def transcribe_audio(
    audio_bytes,
    filename,
    token,
    url=SPACE_TRANSCRIBER_URL,
    duration_sec=0,
    language="ko",
    http=cut.http_request,
    sleep=time.sleep,
    attempts=TRANSCRIBE_ATTEMPTS,
):
    """Modal space-transcriber 에 전사를 요청한다. 일시 오류는 재시도한다."""
    endpoint = str(url or SPACE_TRANSCRIBER_URL).strip() or SPACE_TRANSCRIBER_URL
    timeout = transcribe_timeout(duration_sec)
    payload = {
        "audio_base64": base64.b64encode(audio_bytes).decode("ascii"),
        "filename": filename or "space.m4a",
        "language": (language or "ko").strip() or "ko",
    }
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    last_error = ""
    last_status = 0
    for attempt in range(1, max(1, int(attempts)) + 1):
        try:
            status, resp, _ = http(endpoint, method="POST", headers=headers, data=body, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            status, resp = 0, b""
            last_error = f"{type(exc).__name__}: {exc}"
        last_status = status
        if status == 200:
            parsed = cut.parse_json(resp)
            if not isinstance(parsed, dict):
                raise SpaceSummaryError("전사 응답을 읽지 못했어요")
            segments = parsed.get("segments")
            if not isinstance(segments, list) or not segments:
                raise SpaceSummaryError("전사 결과가 비어 있어요")
            return parsed
        detail = ""
        parsed_err = cut.parse_json(resp) if resp else None
        if isinstance(parsed_err, dict):
            detail = str(parsed_err.get("detail") or parsed_err.get("message") or "")
        if status == 401 or status == 403:
            raise SpaceSummaryError("전사 인증 실패 — SPACE_TRANSCRIBER_API_TOKEN / MEDIA_VAULT_TOKEN 값을 확인해 주세요")
        if status == 413:
            raise SpaceSummaryError("전사 요청 오디오가 너무 커요 (150MB 한도)")
        if status not in TRANSCRIBE_RETRY_STATUSES:
            raise SpaceSummaryError(
                f"전사 요청 실패 (HTTP {status})" + (f" — {detail[:160]}" if detail else "")
            )
        last_error = f"HTTP {status}" + (f" — {detail[:160]}" if detail else "")
        if attempt < attempts:
            log(f"전사 재시도 {attempt + 1}/{attempts} — {last_error}")
            sleep(min(20, 5 * attempt))
    raise SpaceSummaryError(f"전사 요청 실패 ({last_error or f'HTTP {last_status}'})")


def normalize_segments(raw_segments):
    """전사 응답 segments → 정리된 목록(start·end·text·is_music_hint)."""
    out = []
    if not isinstance(raw_segments, list):
        return out
    for row in raw_segments:
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        try:
            start = max(0.0, float(row.get("start") or 0))
        except (TypeError, ValueError):
            start = 0.0
        try:
            end = float(row.get("end") or start)
        except (TypeError, ValueError):
            end = start
        if end < start:
            end = start
        out.append({
            "start": round(start, 2),
            "end": round(end, 2),
            "text": text,
            "is_music_hint": bool(row.get("is_music_hint")),
        })
    out.sort(key=lambda s: (s["start"], s["end"]))
    return out


# ---------------------------------------------------------------- 결과물 만들기


def build_srt(segments):
    """정리된 segments → SubRip(.srt) 문자열."""
    cues = []
    index = 0
    for seg in segments or []:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        start_ms = max(0, int(round(float(seg.get("start") or 0) * 1000.0)))
        end_ms = int(round(float(seg.get("end") or seg.get("start") or 0) * 1000.0))
        if end_ms < start_ms + SRT_MIN_CUE_MS:
            end_ms = start_ms + SRT_MIN_CUE_MS
        index += 1
        cues.append(f"{index}\n{srt_timestamp(start_ms / 1000.0)} --> {srt_timestamp(end_ms / 1000.0)}\n{text}\n")
    return "\n".join(cues)


def build_transcript_json(meta, transcription, segments, generated_at):
    """전사본 JSON — 이전 스페이스 전사본과 같은 최상위 키 구조."""
    formatted = "\n".join(f"[{cut.fmt_ts(s['start'])}] {'🎵 ' if s.get('is_music_hint') else ''}{s['text']}" for s in segments)
    plain = "\n".join(("🎵 " if s.get("is_music_hint") else "") + s["text"] for s in segments)
    return {
        "generated_at": generated_at,
        "meta": meta,
        "transcription": transcription,
        "segments": segments,
        "formatted_txt": formatted,
        "plain_text": plain,
    }


# ---------------------------------------------------------------- 요약 (LLM)


def _spoken_segments(segments):
    out = []
    for seg in segments or []:
        text = str(seg.get("text") or "").strip()
        if not text or seg.get("is_music_hint") or text == NO_TEXT_MARKER:
            continue
        out.append(seg)
    return out


def compact_transcript(segments, max_chars=PROMPT_TRANSCRIPT_MAX_CHARS):
    """프롬프트에 넣을 타임스탬프 전사 — 길면 시간 순서를 유지하며 고르게 솎아낸다."""
    rows = _spoken_segments(segments)
    if not rows:
        return ""
    lines = [f"[{fmt_ts_short(s['start'])}] {s['text']}" for s in rows]
    total = sum(len(ln) + 1 for ln in lines)
    if total <= max_chars:
        return "\n".join(lines)
    # 고르게 솎아내기: 남는 줄 수 예산 안에서 앞·뒤·가운데를 같은 간격으로 집는다.
    avg = max(1.0, total / len(lines))
    keep = max(10, int(max_chars / avg))
    if keep >= len(lines):
        picked = lines
    else:
        step = (len(lines) - 1) / max(1, keep - 1)
        idx = sorted({int(round(i * step)) for i in range(keep)})
        picked = [lines[i] for i in idx]
    return "\n".join(picked)[:max_chars]


LLM_SYSTEM = (
    "너는 X(트위터) 스페이스 음성 전사본을 정리해 주는 편집자야. "
    "전사에 실제로 나온 말만 근거로 쓰고, 없는 내용은 지어내지 마. 한국어로 답해."
)


def build_llm_prompt(meta, transcript_text):
    lines = [
        "아래는 X 스페이스 한 편의 음성 전사야. 이 전사에 있는 말만 근거로 요약해 줘.",
        "",
        "[스페이스 정보]",
        f"- 멤버: {meta.get('member') or ''}",
        f"- 제목: {meta.get('title') or ''}",
        f"- 길이: {fmt_duration_kr(meta.get('duration_sec') or 0)}",
        f"- 날짜: {meta.get('date') or ''}",
        "",
        "[전사]",
        transcript_text,
        "",
        "아래 JSON 형식으로만 답해(코드블록·설명 없이):",
        '{"summary": ["핵심 1줄", "핵심 2줄", "핵심 3줄"], "highlights": [{"start": "MM:SS", "note": "이 구간 설명"}]}',
        "- summary: 정확히 3줄. 각 줄은 40~120자, 번호나 불릿 없이 문장만.",
        "- highlights: 바로 듣기 좋은 구간 2~3개. start 는 전사에 나온 타임스탬프 중 하나.",
        "- note 는 그 구간에서 오간 말을 1~2문장으로. 따옴표 인용은 전사에 있는 말만 그대로.",
    ]
    return "\n".join(lines)


def _parse_json_object(text):
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    start = raw.find("{")
    if start == -1:
        return None
    decoder = json.JSONDecoder()
    try:
        parsed, _ = decoder.raw_decode(raw[start:])
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _clean_summary_line(line, max_len=220):
    text = str(line or "").strip()
    text = re.sub(r"^\s*(?:[-•*]|\d+[.)])\s*", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _floor_segment(seconds, segments):
    """타임스탬프를 실제 전사 구간 시작점에 맞춘다(조금 앞이면 그 구간 시작으로)."""
    if not segments:
        return max(0.0, float(seconds or 0))
    sec = max(0.0, float(seconds or 0))
    starts = [float(s.get("start") or 0) for s in segments]
    best = min(range(len(starts)), key=lambda i: abs(starts[i] - sec))
    if abs(starts[best] - sec) <= 8.0:
        return starts[best]
    prior = [st for st in starts if st <= sec]
    return prior[-1] if prior else sec


def attach_highlight_quotes(highlights, segments):
    """하이라이트 타임스탬프에 전사 원문 인용을 붙인다."""
    out = []
    for item in highlights:
        start = float(item.get("start") or 0)
        note = str(item.get("note") or "").strip()
        quote_parts = []
        for seg in segments or []:
            if seg["start"] < start - 2:
                continue
            if seg["start"] > start + 25:
                break
            if seg.get("is_music_hint") or seg.get("text") == NO_TEXT_MARKER:
                continue
            quote_parts.append(seg["text"])
            if sum(len(p) for p in quote_parts) >= 70 or len(quote_parts) >= 2:
                break
        quote = " ".join(quote_parts).strip()
        if len(quote) > 110:
            quote = quote[:109].rstrip() + "…"
        out.append({"start": round(start, 2), "note": note, "quote": quote})
    out.sort(key=lambda h: h["start"])
    return out


def normalize_highlights(raw_highlights, segments, duration_sec):
    """LLM/규칙 하이라이트를 검증·정리한다(최대 3개)."""
    out = []
    seen = set()
    items = raw_highlights if isinstance(raw_highlights, list) else []
    for row in items:
        if not isinstance(row, dict):
            continue
        start = parse_timestamp(row.get("start"))
        note = str(row.get("note") or row.get("text") or "").strip()
        if start is None or not note:
            continue
        if duration_sec and start > float(duration_sec) + 5:
            continue
        start = _floor_segment(start, segments)
        key = int(round(start // 5))
        if key in seen:
            continue
        seen.add(key)
        if len(note) > 160:
            note = note[:159].rstrip() + "…"
        out.append({"start": round(start, 2), "note": note})
        if len(out) >= HIGHLIGHT_MAX:
            break
    out.sort(key=lambda h: h["start"])
    return attach_highlight_quotes(out, segments)


def parse_llm_summary(text, segments, duration_sec):
    """Groq 응답 → {summary: [3줄], highlights: [...]}. 형식이 어긋나면 None."""
    data = _parse_json_object(text)
    if not isinstance(data, dict):
        return None
    raw_lines = data.get("summary")
    if isinstance(raw_lines, str):
        raw_lines = [ln for ln in raw_lines.splitlines() if ln.strip()]
    if not isinstance(raw_lines, list):
        return None
    lines = [ln for ln in (_clean_summary_line(v) for v in raw_lines) if ln]
    if len(lines) < 3:
        return None
    lines = lines[:3]
    highlights = normalize_highlights(data.get("highlights"), segments, duration_sec)
    return {"summary": lines, "highlights": highlights}


def groq_summarize(meta, segments, duration_sec, api_key, http=cut.http_request):
    """Groq chat completions 로 3줄 요약·하이라이트를 만든다. 실패하면 None."""
    transcript_text = compact_transcript(segments)
    if not transcript_text:
        return None
    prompt = build_llm_prompt(meta, transcript_text)
    for model in GROQ_MODELS:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": LLM_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.3,
            "max_tokens": 1024,
        }
        headers = {
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            status, resp, _ = http(
                f"{GROQ_API}/chat/completions",
                method="POST",
                headers=headers,
                data=json.dumps(payload).encode("utf-8"),
                timeout=120,
            )
        except Exception:  # noqa: BLE001
            continue
        if status in (401, 403):
            log("Groq 인증 실패 — 규칙 기반 요약으로 넘어가요")
            return None
        if status != 200:
            log(f"Groq 요약 실패 (HTTP {status}) · {model}")
            continue
        data = cut.parse_json(resp) or {}
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            continue
        parsed = parse_llm_summary(text, segments, duration_sec)
        if parsed and len(parsed["highlights"]) >= HIGHLIGHT_MIN:
            parsed["model"] = model
            parsed["method"] = "llm"
            return parsed
        if parsed:
            parsed["model"] = model
            parsed["method"] = "llm"
            parsed["partial"] = True
            return parsed
    return None


# ---------------------------------------------------------------- 요약 (규칙 기반)


def normalize_keyword(token):
    word = str(token or "").strip().lower()
    for suffix in KOREAN_PARTICLES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 2:
            word = word[: -len(suffix)]
            break
    return word


def extract_keywords(segments, limit=5):
    counts = {}
    for seg in _spoken_segments(segments):
        for token in re.findall(r"[가-힣]{2,}|[A-Za-z]{3,}", seg["text"]):
            word = normalize_keyword(token)
            if len(word) < 2 or word in KOREAN_STOPWORDS:
                continue
            counts[word] = counts.get(word, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0]))
    return [word for word, count in ranked if count >= 2][:limit] or [word for word, _ in ranked[:limit]]


def _candidate_segments(segments):
    out = []
    for seg in _spoken_segments(segments):
        text = seg["text"]
        if len(text) < 8:
            continue
        if not re.search(r"[가-힣A-Za-z]", text):
            continue
        out.append(seg)
    return out


def _quote_text(text, max_len=90):
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(t) > max_len:
        t = t[: max_len - 1].rstrip() + "…"
    return t


def _keyword_score(seg, keywords):
    lowered = seg["text"]
    return sum(1 for kw in keywords if kw and kw in lowered)


def fallback_summary(segments, duration_sec):
    """LLM 없이 시작·중반·후반 대표 구간 + 키워드로 3줄 요약을 만든다."""
    keywords = extract_keywords(segments)
    candidates = _candidate_segments(segments)
    if not candidates:
        candidates = _spoken_segments(segments)
    duration = float(duration_sec or 0)
    if duration <= 0 and candidates:
        duration = max(float(s.get("end") or 0) for s in candidates)

    def pick_opening():
        if not candidates:
            return None
        cutoff = duration * 0.25 if duration else 0
        for seg in candidates:
            if seg["start"] <= cutoff:
                return seg
        return candidates[0]

    def pick_middle(used):
        if not candidates:
            return None
        lo, hi = duration * 0.25, duration * 0.8
        pool = [s for s in candidates if s not in used and (lo <= s["start"] <= hi)]
        if not pool:
            pool = [s for s in candidates if s not in used] or candidates
        return max(pool, key=lambda s: (_keyword_score(s, keywords), len(s["text"]), -s["start"]))

    def pick_ending(used):
        if not candidates:
            return None
        lo = duration * 0.7
        pool = [s for s in candidates if s not in used and s["start"] >= lo]
        if pool:
            return pool[-1]
        rest = [s for s in candidates if s not in used]
        return rest[-1] if rest else None

    opening = pick_opening()
    used = [opening] if opening else []
    middle = pick_middle(used)
    if middle:
        used.append(middle)
    ending = pick_ending(used)

    if not opening and not middle and not ending:
        lines = [
            "**시작** — 전사에서 알아들을 수 있는 말이 거의 없었어요.",
            "**중반** — 음악·무음 구간 위주로 이어졌어요.",
            "**마무리** — 뚜렷한 발화가 없어 키워드를 뽑지 못했어요.",
        ]
        return {"summary": lines, "highlights": [], "method": "fallback", "model": "", "keywords": []}

    q_open = _quote_text(opening["text"]) if opening else "(앞부분 발화 없음)"
    q_mid = _quote_text(middle["text"]) if middle else "(중반 발화 없음)"
    if ending:
        q_end = _quote_text(ending["text"])
    elif middle and middle is not opening:
        q_end = _quote_text(middle["text"])
    else:
        q_end = "(뒷부분 발화 없음)"
    kw_text = ""
    if keywords:
        kw_text = " · 키워드: " + ", ".join(keywords[:3])
    lines = [
        f'**시작** — "{q_open}"',
        f'**중반** — "{q_mid}"',
        f'**마무리** — "{q_end}"{kw_text}',
    ]
    highlights = []
    for seg in (opening, middle, ending):
        if not seg:
            continue
        if any(abs(h["start"] - seg["start"]) < 5 for h in highlights):
            continue
        highlights.append({"start": seg["start"], "note": _quote_text(seg["text"], 100)})
        if len(highlights) >= HIGHLIGHT_MAX:
            break
    highlights = attach_highlight_quotes(
        normalize_highlights(highlights, segments, duration), segments
    )
    return {"summary": lines, "highlights": highlights, "method": "fallback", "model": "", "keywords": keywords}


def build_summary(meta, segments, duration_sec, env_obj, http=cut.http_request):
    """LLM 요약 시도 → 실패/키 없음이면 규칙 기반. 항상 3줄 + 하이라이트(최소 2개 목표)."""
    groq_key = str(env_obj.get("GROQ_API_KEY") or "").strip()
    result = None
    if groq_key:
        try:
            result = groq_summarize(meta, segments, duration_sec, groq_key, http=http)
        except Exception as exc:  # noqa: BLE001
            log(f"Groq 요약 오류 — {type(exc).__name__}")
            result = None
    fallback = fallback_summary(segments, duration_sec)
    if result:
        if len(result["highlights"]) < HIGHLIGHT_MIN:
            have = [h["start"] for h in result["highlights"]]
            merged = list(result["highlights"])
            for item in fallback["highlights"]:
                if all(abs(item["start"] - t) >= 5 for t in have):
                    merged.append(item)
                    have.append(item["start"])
                if len(merged) >= HIGHLIGHT_MIN:
                    break
            merged.sort(key=lambda h: h["start"])
            result["highlights"] = merged[:HIGHLIGHT_MAX]
        return result
    return fallback


def build_summary_md(meta, transcription, summary, generated_at, transcript_folder):
    """summary.md 본문."""
    member = meta.get("member") or "스페이스"
    title = meta.get("title") or "제목 없음"
    lines = [f'# 🎙️ {member} X 스페이스 요약 — "{title}"', ""]
    lines.append(f"- **멤버**: {member}")
    if meta.get("url"):
        lines.append(f"- **스페이스**: {meta['url']}")
    lines.append(f"- **녹음일**: {meta.get('date') or '-'} · 길이 **{fmt_duration_kr(meta.get('duration_sec') or 0)}**")
    source_bits = []
    if meta.get("file"):
        source_bits.append(f"`{meta['file']}`")
    if meta.get("size"):
        source_bits.append(f"{int(meta['size']):,} B")
    if meta.get("file_link"):
        source_bits.append(f"[드라이브]({meta['file_link']})")
    if meta.get("modal_path"):
        source_bits.append(f"media-vault `{meta['modal_path']}`")
    if source_bits:
        lines.append("- **원본**: " + " · ".join(source_bits))
    trans_bits = [
        "Modal `space-transcriber`",
        f"faster-whisper `{transcription.get('model') or 'large-v3-turbo'}`",
        f"{transcription.get('language') or 'ko'}",
        f"{transcription.get('segment_count', 0)}구간",
    ]
    lines.append("- **전사**: " + " · ".join(trans_bits))
    if summary.get("method") == "llm":
        lines.append(f"- **요약**: Groq `{summary.get('model') or ''}`")
    else:
        lines.append("- **요약**: 규칙 기반 자동 추출 (LLM 키 없음 또는 실패)")
    lines.append(f"- **생성**: {generated_at}")
    if summary.get("private"):
        lines.append("")
        lines.append("> 🔒 개인 보관용 스페이스예요 — 외부 공유·클립 금지.")
    lines.append("")
    lines.append("## 📌 핵심 요약 (3줄)")
    lines.append("")
    for i, line in enumerate(summary.get("summary") or [], 1):
        lines.append(f"{i}. {line}")
    lines.append("")
    lines.append("## ⏱️ 바로 듣기 좋은 구간")
    lines.append("")
    highlights = summary.get("highlights") or []
    if highlights:
        for item in highlights:
            ts = fmt_ts_short(item.get("start") or 0)
            row = f"- `[{ts}]` {item.get('note') or ''}".rstrip()
            quote = str(item.get("quote") or "").strip()
            if quote:
                row += f' — "{quote}"'
            lines.append(row)
    else:
        lines.append("- 표시할 구간이 없어요.")
    lines.append("")
    lines.append("## 📄 전사본")
    lines.append("")
    if transcript_folder:
        lines.append(f"- `{transcript_folder}/` — `summary.md` · `transcript.srt` · `transcript.json`")
    else:
        lines.append("- 전사본은 media-vault 에 올라가지 않았어요.")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- media-vault 업로드


def encode_multipart(fields, file_field, file_name, file_bytes, content_type):
    import uuid

    boundary = "----spacesummary" + uuid.uuid4().hex
    chunks = []
    marker = f"--{boundary}\r\n".encode("utf-8")
    for name, value in fields.items():
        chunks.append(marker)
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    chunks.append(marker)
    chunks.append(
        (
            f'Content-Disposition: form-data; name="{file_field}"; filename="{file_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def content_type_for(name):
    if name.endswith(".json"):
        return "application/json"
    if name.endswith(".md"):
        return "text/markdown; charset=utf-8"
    if name.endswith(".srt"):
        return "application/x-subrip; charset=utf-8"
    return "text/plain; charset=utf-8"


def upload_transcripts(files, folder, token, base_url=MODAL_VAULT_URL, http=cut.http_request):
    """전사본 파일들을 media-vault `<folder>/<이름>` 에 올리고 sha256·size 를 확인한다."""
    import hashlib

    token = str(token or "").strip()
    if not token:
        raise SpaceSummaryError("MEDIA_VAULT_TOKEN 이 없어요")
    url = str(base_url or MODAL_VAULT_URL).rstrip("/") + "/upload"
    results = []
    for name, data in files.items():
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        local_sha = hashlib.sha256(payload).hexdigest()
        body, ctype = encode_multipart(
            {"folder": folder, "filename": name}, "file", "upload.bin", payload, content_type_for(name)
        )
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": ctype,
            "Accept": "application/json",
        }
        status, resp, _ = http(url, method="POST", headers=headers, data=body, timeout=120)
        parsed = cut.parse_json(resp) if resp else None
        if not isinstance(parsed, dict):
            parsed = {}
        remote_sha = str(parsed.get("sha256") or "")
        try:
            remote_size = int(parsed.get("size"))
        except (TypeError, ValueError):
            remote_size = -1
        ok = status == 200 and parsed.get("ok") is True and remote_sha == local_sha and remote_size == len(payload)
        detail = str(parsed.get("detail") or parsed.get("message") or "")
        if not ok:
            raise SpaceSummaryError(
                f"media-vault 업로드 실패 · {name} (HTTP {status})" + (f" — {detail[:160]}" if detail else "")
            )
        results.append({
            "name": name,
            "path": str(parsed.get("path") or f"{folder}/{name}"),
            "size": len(payload),
            "sha256": local_sha,
            "verified": True,
        })
        log(f"media-vault 업로드 완료 · {results[-1]['path']} ({len(payload):,}B · sha256 확인)")
    return results


# ---------------------------------------------------------------- DM


def build_summary_payload(info):
    """개인 DM 용 embed — 핵심 3줄 + 타임스탬프 하이라이트 + 원본 링크."""
    member = str(info.get("member") or "").strip() or "스페이스"
    title = str(info.get("title") or "").strip()
    url = str(info.get("url") or "").strip()
    lines = []
    if title:
        lines.append(f"**제목** · [{title}]({url})" if url else f"**제목** · {title}")
    elif url:
        lines.append(f"**스페이스** · {url}")
    meta_bits = []
    if info.get("date"):
        meta_bits.append(str(info["date"]))
    if info.get("duration"):
        meta_bits.append(fmt_duration_kr(info["duration"]))
    if meta_bits:
        lines.append("**녹음** · " + " · ".join(meta_bits))
    if info.get("private"):
        lines.append("🔒 `(녹음X)` 표시 스페이스예요 — 개인 보관용, 외부 공유·클립 금지.")
    lines.append("")
    lines.append("**핵심 3줄**")
    for i, line in enumerate(info.get("summary") or [], 1):
        lines.append(f"{i}. {line}")
    highlights = info.get("highlights") or []
    if highlights:
        lines.append("")
        lines.append("**바로 듣기**")
        for item in highlights:
            ts = fmt_ts_short(item.get("start") or 0)
            lines.append(f"• `[{ts}]` {item.get('note') or ''}".rstrip())
    lines.append("")
    lines.append("**원본·전사본**")
    origin_bits = []
    if info.get("file_link"):
        origin_bits.append(f"[드라이브]({info['file_link']})")
    if info.get("folder_link"):
        origin_bits.append(f"[폴더]({info['folder_link']})")
    if origin_bits:
        lines.append("• " + " · ".join(origin_bits))
    if info.get("modal_path"):
        lines.append(f"• media-vault · `{info['modal_path']}`")
    folder = str(info.get("transcript_folder") or "").strip()
    if info.get("transcripts_uploaded"):
        lines.append(f"• 전사본 · `{folder}/` (`summary.md` · `transcript.srt` · `transcript.json`)")
    elif info.get("transcripts_error"):
        lines.append(f"⚠️ 전사본 업로드 실패 · {str(info['transcripts_error'])[:160]}")
    footer = "X 스페이스 3줄 요약 · chzzk-vod-worker"
    if info.get("summary_method") == "fallback":
        footer += " · 규칙 기반 자동 추출"
    embed = {
        "title": f"📝 스페이스 3줄 요약 · {member}"[:256],
        "url": url or info.get("file_link") or None,
        "color": 0x8B5CF6,
        "description": "\n".join(lines)[:DISCORD_DESC_LIMIT],
        "footer": {"text": footer},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


# ---------------------------------------------------------------- 실행


def _skip(reason):
    return {"ok": True, "skipped": True, "reason": reason}


def run(
    env_obj=None,
    http=cut.http_request,
    dm_sender=None,
    runner=subprocess.run,
    sleep=time.sleep,
    token_getter=None,
    now=None,
):
    """전사 → 요약 → 업로드 → DM. 실패해도 예외를 던지지 않고 결과 dict 로 돌려준다."""
    env_obj = env_obj if env_obj is not None else os.environ
    dm_sender = dm_sender or cut.send_dm
    stage = "load"
    generated_dt = now_kst(now)
    generated_at = generated_dt.strftime("%Y-%m-%d %H:%M KST")
    workdir = None
    try:
        if _truthy(env_obj.get("SPACE_SUMMARY_SKIP")):
            return _skip("SPACE_SUMMARY_SKIP")
        result = load_result(env_obj)
        if not result:
            return _skip("녹음 결과 파일 없음")
        if not result.get("ok"):
            return _skip("녹음 실패 결과")
        if result.get("dry_run"):
            return _skip("dry-run")
        if not (result.get("modal_path") or result.get("file_link")):
            return _skip("저장 경로 없음")

        vault_token = str(env_obj.get("MEDIA_VAULT_TOKEN") or "").strip()
        transcribe_token = str(env_obj.get("SPACE_TRANSCRIBER_API_TOKEN") or "").strip() or vault_token
        if not transcribe_token:
            return _skip("SPACE_TRANSCRIBER_API_TOKEN · MEDIA_VAULT_TOKEN 없음")

        member = str(result.get("member") or "").strip() or "스페이스"
        title = str(result.get("title") or "").strip()
        date_str = str(result.get("date") or "").strip() or generated_dt.strftime("%Y-%m-%d")
        filename = str(result.get("file") or "").strip() or f"space-{result.get('space_id') or 'audio'}.m4a"
        log(f"요약 시작 · {member} · {title or '(제목 없음)'} · {date_str}")

        workdir = tempfile.mkdtemp(prefix="space-summary-")
        stage = "audio"
        audio = fetch_audio(result, env_obj, workdir, http=http, runner=runner, token_getter=token_getter)
        log(
            f"녹음 원본 준비 · {audio['size']:,}B"
            + (f" (ffmpeg 축소 {audio['bitrate_kbps']}kbps)" if audio.get("shrunk") else "")
        )

        stage = "transcribe"
        transcribe_url = str(env_obj.get("SPACE_TRANSCRIBER_URL") or "").strip() or SPACE_TRANSCRIBER_URL
        language = str(env_obj.get("SPACE_LANGUAGE") or "ko").strip() or "ko"
        started = time.time()
        raw = transcribe_audio(
            audio["bytes"],
            filename if filename.lower().endswith(".m4a") else filename + ".m4a",
            transcribe_token,
            url=transcribe_url,
            duration_sec=result.get("duration") or 0,
            language=language,
            http=http,
            sleep=sleep,
        )
        transcribe_sec = round(time.time() - started, 1)
        segments = normalize_segments(raw.get("segments"))
        if not segments:
            raise SpaceSummaryError("전사 결과에 쓸 수 있는 구간이 없어요")
        try:
            duration_sec = float(result.get("duration") or raw.get("duration_sec") or 0)
        except (TypeError, ValueError):
            duration_sec = 0.0
        if duration_sec <= 0:
            duration_sec = max(float(s["end"] or 0) for s in segments)
        log(f"전사 완료 · {len(segments)}구간 · {transcribe_sec}초 · {fmt_duration_kr(duration_sec)}")

        stage = "artifacts"
        transcription = {
            "engine": "modal space-transcriber",
            "model": str(raw.get("model") or "large-v3-turbo"),
            "language": str(raw.get("language") or language),
            "language_probability": raw.get("language_probability"),
            "duration_sec": duration_sec,
            "segment_count": len(segments),
            "music_hint_count": sum(1 for s in segments if s.get("is_music_hint")),
        }
        meta = {
            "space_id": str(result.get("space_id") or ""),
            "url": str(result.get("url") or ""),
            "member": member,
            "title": title,
            "date": date_str,
            "duration_sec": duration_sec,
            "file": str(result.get("file") or ""),
            "size": result.get("size") or 0,
            "file_link": str(result.get("file_link") or ""),
            "folder_link": str(result.get("folder_link") or ""),
            "modal_path": str(result.get("modal_path") or ""),
            "drive_email": str(result.get("drive_email") or ""),
            "hit_limit": bool(result.get("hit_limit")),
        }
        transcript_folder = build_transcript_folder(member, date_str, today=generated_dt.strftime("%Y-%m-%d"))
        summary = build_summary(meta, segments, duration_sec, env_obj, http=http)
        summary["private"] = is_private_space(title)
        log(f"요약 완료 · {'LLM ' + summary.get('model', '') if summary.get('method') == 'llm' else '규칙 기반'} · 하이라이트 {len(summary.get('highlights') or [])}개")

        transcript_json = build_transcript_json(meta, transcription, segments, generated_dt.isoformat(timespec="seconds"))
        files = {
            "summary.md": build_summary_md(meta, transcription, summary, generated_at, transcript_folder),
            "transcript.json": json.dumps(transcript_json, ensure_ascii=False, indent=1),
            "transcript.srt": build_srt(segments),
        }

        stage = "upload"
        vault_url = str(env_obj.get("MEDIA_VAULT_URL") or "").strip() or MODAL_VAULT_URL
        uploaded = []
        upload_error = ""
        if vault_token:
            try:
                uploaded = upload_transcripts(files, transcript_folder, vault_token, base_url=vault_url, http=http)
            except Exception as exc:  # noqa: BLE001
                upload_error = str(exc) or type(exc).__name__
                log(f"전사본 업로드 실패 — {upload_error}")
        else:
            upload_error = "MEDIA_VAULT_TOKEN 없음"
            log("media-vault 토큰이 없어 전사본 업로드만 건너뜁니다")

        stage = "dm"
        user_id = str(env_obj.get("DISCORD_USER_ID") or "").strip()
        bot_token = str(env_obj.get("DISCORD_BOT_TOKEN") or "").strip()
        dm_sent = False
        if bot_token and user_id:
            payload = build_summary_payload({
                "member": member,
                "title": title,
                "url": str(result.get("url") or ""),
                "date": date_str,
                "duration": duration_sec,
                "private": summary.get("private"),
                "summary": summary.get("summary") or [],
                "highlights": summary.get("highlights") or [],
                "file_link": str(result.get("file_link") or ""),
                "folder_link": str(result.get("folder_link") or ""),
                "modal_path": str(result.get("modal_path") or ""),
                "transcript_folder": transcript_folder,
                "transcripts_uploaded": bool(uploaded),
                "transcripts_error": upload_error,
                "summary_method": summary.get("method") or "fallback",
            })
            try:
                dm_sent = bool(dm_sender(bot_token, user_id, payload))
            except Exception:  # noqa: BLE001
                dm_sent = False
            log(f"디스코드 요약 DM {'보냄' if dm_sent else '실패'}")
        else:
            log("디스코드 토큰·사용자 ID 가 없어 요약 DM 은 건너뜁니다")

        return {
            "ok": True,
            "skipped": False,
            "member": member,
            "title": title,
            "date": date_str,
            "duration": int(round(duration_sec)),
            "segment_count": len(segments),
            "transcribe_sec": transcribe_sec,
            "audio_bytes": audio["size"],
            "audio_shrunk": bool(audio.get("shrunk")),
            "summary_method": summary.get("method") or "fallback",
            "summary_model": summary.get("model") or "",
            "summary": summary.get("summary") or [],
            "highlights": summary.get("highlights") or [],
            "private": bool(summary.get("private")),
            "transcript_folder": transcript_folder,
            "uploaded": [u["path"] for u in uploaded],
            "transcripts_error": upload_error,
            "dm_sent": dm_sent,
        }
    except Exception as exc:  # noqa: BLE001 — 요약 실패가 녹음 성공을 깨지 않는다
        message = str(exc) or type(exc).__name__
        log(f"실패({stage}) — {message}")
        return {"ok": False, "skipped": False, "stage": stage, "error": message}
    finally:
        if workdir:
            try:
                import shutil

                shutil.rmtree(workdir, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="X 스페이스 전사 → 3줄 요약 → 개인 DM")
    parser.add_argument("--result-file", default="", help="record_space.py 결과 JSON 경로")
    parser.add_argument("--skip", action="store_true", help="요약 단계 전체를 건너뛴다")
    args = parser.parse_args(argv)

    env_obj = dict(os.environ)
    if args.result_file:
        env_obj["SPACE_RESULT_FILE"] = args.result_file
    if args.skip:
        env_obj["SPACE_SUMMARY_SKIP"] = "1"
    try:
        out = run(env_obj=env_obj)
        log("끝: " + json.dumps(out, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        log(f"예상 밖 오류: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
