#!/usr/bin/env python3
"""X(트위터) 스페이스 실시간 녹음 → 구글 드라이브 `X 스페이스 / 멤버 / YYYY-MM-DD` → 디스코드 DM.

GitHub Actions `.github/workflows/record-space.yml` (workflow_dispatch) 에서 돈다.
개인 봇의 `/스페이스감시` 와 Bot-Hosting(tabi-presence) 실시간 감시기, 그리고
영상저장 채널에 올린 `x.com/i/spaces/...` 링크가 이 워크플로를 부른다.

입력 (환경변수 또는 명령줄 인자)
  SPACE_URL / --space-url        X 스페이스 주소 또는 ID (https://x.com/i/spaces/<id>)
  MEMBER_NAME / --member         멤버 이름 또는 @핸들 (드라이브 폴더·DM 표시용, 선택)
  TIMEOUT_MINUTES / --timeout-minutes  최대 녹음 시간(분, 최대 345 = 5시간 45분)
  DRY_RUN / --dry-run            쿠키·메타·스트림 확인만 하고 녹음·업로드·DM 은 건너뜀
  YTDLP_AUTO_INSTALL=1           yt-dlp 폴백이 필요할 때만 없으면 pip 로 설치(정상 경로는 설치 안 함)
  X_AUTH_TOKEN / X_CT0           X 계정의 인증 쿠키 (GitHub Secrets — 절대 로그·커밋하지 않는다)
  DISCORD_BOT_TOKEN / DISCORD_USER_ID  시작·완료·실패 DM
  GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP
  (X 스페이스 녹음은 tabilove.0907.bboong@gmail.com 드라이브에만 올린다 — 예비 토큰이 없으면 명확한 오류로 멈춘다)
  MEDIA_VAULT_TOKEN              Modal media-vault Bearer 토큰 (GitHub Secret — 없으면 Modal 업로드만 건너뛴다)
  MEDIA_VAULT_URL                Modal media-vault 주소 덮어쓰기 (선택, 기본값은 아래 MODAL_VAULT_URL)
  SPACE_RESULT_FILE / --result-file  성공 결과를 JSON 파일로 남길 경로 (요약 단계 space_summary.py 가 읽는다)

동작
  1. X 내부 GraphQL `AudioSpaceById` 로 메타(제목·상태·media_key)를 읽는다.
     (cjmaxik/twspace-dl 과 같은 흐름 — 실패하면 yt-dlp 폴백)
  2. `live_video_stream/status/<media_key>` 로 라이브 HLS 스트림 주소를 찾는다.
  3. ffmpeg 로 스페이스가 끝날 때까지(또는 안전 상한까지) 오디오를 `.m4a` 로 녹음한다.
  4. 구글 드라이브(`X 스페이스 / 멤버 / YYYY-MM-DD`)에 올리고, 이어서 Modal media-vault
     (`spaces/{멤버}/{YYYY-MM-DD}/{파일명}`)에도 올린다. 둘은 서로 독립이라 한쪽이 실패해도
     다른 쪽 저장은 그대로 마친다(둘 다 실패해야 실패로 처리).
  5. 디스코드로 시작·완료·실패를 알린다.

쿠키는 0600 권한의 임시 Netscape cookies.txt 로만 쓰고 finally 에서 바로 지운다.
"""

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

import cut

X_API_BASE = "https://x.com/i/api"
X_GRAPHQL_BASE = "https://x.com/i/api/graphql"
# X 웹 클라이언트 공개 OAuth2 Bearer (비밀 아님 — 앱 토큰이 아니라 공개 클라이언트 상수)
TWITTER_AUTHORIZATION = (
    "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
    "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
DRIVE_ROOT_FOLDER = "X 스페이스"
DRIVE_FOLDER_URL = "https://drive.google.com/drive/folders/{folder_id}"
# X 스페이스 녹음 전용 드라이브 — GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP 이 이 계정이어야 한다.
SPACE_DRIVE_EMAIL = "tabilove.0907.bboong@gmail.com"
# Modal media-vault (비공개 보관함) — MEDIA_VAULT_TOKEN 이 있을 때만 업로드한다.
MODAL_VAULT_URL = "https://tabilove-0907-bboong--media-vault-api.us-east.modal.run"
MODAL_VAULT_ROOT = "spaces"
MODAL_VAULT_MAX_SEGMENT_BYTES = 200  # media-vault 의 경로 조각(파일명·폴더명) 한도
MODAL_VAULT_MIN_TIMEOUT = 120
MODAL_VAULT_MAX_TIMEOUT = 1800
DEFAULT_TIMEOUT_MINUTES = 345
MAX_TIMEOUT_MINUTES = 345
MIN_TIMEOUT_MINUTES = 1
MAX_TITLE_LEN = 80
KST = timezone(timedelta(hours=9))
SPACE_ID_RE = re.compile(r"^[A-Za-z0-9]{8,40}$")
HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
X_HOSTS = {"x.com", "twitter.com"}

# GraphQL AudioSpaceById 쿼리 후보 — X 가 query id 를 바꾸면 다음 후보를 시도한다.
# 1) yt-dlp 2026.12.12 의 twitter:spaces (2026-11 라이브 스페이스 테스트 포함)
YTDLP_AUDIO_SPACE_FEATURES = (
    '{"dont_mention_me_view_api_enabled":true,"interactive_text_enabled":true,'
    '"responsive_web_edit_tweet_api_enabled":true,"responsive_web_enhance_cards_enabled":true,'
    '"responsive_web_uc_gql_enabled":true,"spaces_2022_h2_clipping":true,'
    '"spaces_2022_h2_spaces_communities":false,"standardized_nudges_misinfo":true,'
    '"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":false,"vibe_api_enabled":true}'
)
# 2) cjmaxik/twspace-dl (2025-11 X API 변경 반영 포크)
TWSPACE_AUDIO_SPACE_FEATURES = (
    '{"spaces_2022_h2_spaces_communities":true,"spaces_2022_h2_clipping":true,'
    '"creator_subscriptions_tweet_preview_api_enabled":true,"payments_enabled":false,'
    '"profile_label_improvements_pcf_label_in_post_enabled":true,'
    '"responsive_web_profile_redirect_enabled":false,"rweb_tipjar_consumption_enabled":true,'
    '"verified_phone_label_enabled":false,"premium_content_api_read_enabled":false,'
    '"communities_web_enable_tweet_community_results_fetch":true,'
    '"c9s_tweet_anatomy_moderator_badge_enabled":true,'
    '"responsive_web_grok_analyze_button_fetch_trends_enabled":false,'
    '"responsive_web_grok_analyze_post_followups_enabled":true,"responsive_web_jetfuel_frame":true,'
    '"responsive_web_grok_share_attachment_enabled":true,"articles_preview_enabled":true,'
    '"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,'
    '"responsive_web_edit_tweet_api_enabled":true,'
    '"graphql_is_translatable_rweb_tweet_is_translatable_enabled":true,'
    '"view_counts_everywhere_api_enabled":true,"longform_notetweets_consumption_enabled":true,'
    '"responsive_web_twitter_article_tweet_consumption_enabled":true,'
    '"tweet_awards_web_tipping_enabled":false,'
    '"responsive_web_grok_show_grok_translated_post":false,'
    '"responsive_web_grok_analysis_button_from_backend":true,'
    '"creator_subscriptions_quote_tweet_preview_enabled":false,'
    '"freedom_of_speech_not_reach_fetch_enabled":true,"standardized_nudges_misinfo":true,'
    '"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":true,'
    '"longform_notetweets_rich_text_read_enabled":true,'
    '"longform_notetweets_inline_media_enabled":true,'
    '"responsive_web_grok_image_annotation_enabled":true,'
    '"responsive_web_grok_imagine_annotation_enabled":true,'
    '"responsive_web_graphql_timeline_navigation_enabled":true,'
    '"responsive_web_grok_community_note_auto_translation_is_enabled":false,'
    '"responsive_web_enhance_cards_enabled":false}'
)

ERR_MISSING_COOKIES = (
    "X 쿠키가 설정되지 않았어요 — GitHub Secrets 의 X_AUTH_TOKEN · X_CT0 에 "
    "X 계정의 auth_token · ct0 쿠키를 넣어 주세요."
)
ERR_BAD_COOKIES = (
    "X 쿠키 형식이 올바르지 않아요 — auth_token(40자리 hex) · ct0(160자리 hex) 값을 다시 확인해 주세요."
)
ERR_AUTH = "X 쿠키가 만료됐거나 맞지 않아요 — X_AUTH_TOKEN · X_CT0 를 새 값으로 다시 넣어 주세요."
ERR_RATE_LIMIT = "X 요청 한도(429)에 걸렸어요 — 잠시 뒤 다시 시도해 주세요."
ERR_ENDED = "이미 끝난 스페이스예요 — 아직 지난 스페이스 다시듣기(아카이브)는 지원하지 않아요."


class SpaceError(Exception):
    pass


class CookieError(SpaceError):
    pass


class SpaceEndedError(SpaceError):
    pass


class SpaceNotStartedError(SpaceError):
    pass


def env(name, default=""):
    return str(os.environ.get(name) or default).strip()


def log(msg):
    print("[record-space] " + str(msg), flush=True)


# ---------------------------------------------------------------- 주소·쿠키


def parse_space_url(raw):
    """X 스페이스 주소(또는 ID) -> {id, url}. 못 읽으면 None."""
    text = str(raw or "").strip()
    if not text:
        return None
    if SPACE_ID_RE.fullmatch(text):
        return {"id": text, "url": f"https://x.com/i/spaces/{text}"}
    candidate = text if re.match(r"^https?://", text, re.I) else "https://" + text
    try:
        parts = urllib.parse.urlsplit(candidate)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    for prefix in ("www.", "mobile.", "m."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    if host not in X_HOSTS:
        return None
    segs = [s for s in parts.path.split("/") if s]
    idx = next((i for i, s in enumerate(segs) if s.lower() == "spaces"), -1)
    if idx == -1 or idx + 1 >= len(segs):
        return None
    space_id = segs[idx + 1]
    if not SPACE_ID_RE.fullmatch(space_id):
        return None
    return {"id": space_id, "url": f"https://x.com/i/spaces/{space_id}"}


def validate_cookies(auth_token, ct0):
    """쿠키 두 값이 있는지·형식이 맞는지 확인한다. 값은 절대 로그에 남기지 않는다."""
    auth = str(auth_token or "").strip()
    csrf = str(ct0 or "").strip()
    if not auth or not csrf:
        raise CookieError(ERR_MISSING_COOKIES)
    if not HEX_RE.fullmatch(auth) or not HEX_RE.fullmatch(csrf) or len(auth) < 20 or len(csrf) < 32:
        raise CookieError(ERR_BAD_COOKIES)
    return auth, csrf


def write_cookie_file(path, auth_token, ct0):
    """Netscape cookies.txt 를 0600 권한으로 만든다(yt-dlp·curl·twspace-dl 호환)."""
    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated for X Spaces recording. Do not share.",
    ]
    for domain in (".x.com", ".twitter.com"):
        for name, value in (("auth_token", auth_token), ("ct0", ct0)):
            lines.append(f"{domain}\tTRUE\t/\tTRUE\t0\t{name}\t{value}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


# ---------------------------------------------------------------- X 내부 API (twspace-dl 흐름)


def x_api_headers(auth_token, ct0):
    return {
        "authorization": TWITTER_AUTHORIZATION,
        "x-csrf-token": ct0,
        "cookie": f"auth_token={auth_token}; ct0={ct0}",
        "user-agent": USER_AGENT,
        "x-twitter-auth-type": "OAuth2Session",
        "x-twitter-active-user": "yes",
        "x-twitter-client-language": "en",
        "accept": "application/json",
    }


def _x_api_get(url, cookies, http=cut.http_request, timeout=30):
    auth_token, ct0 = cookies
    status, body, _headers = http(url, method="GET", headers=x_api_headers(auth_token, ct0), timeout=timeout)
    if status in (401, 403):
        raise CookieError(ERR_AUTH)
    if status == 429:
        raise SpaceError(ERR_RATE_LIMIT)
    data = cut.parse_json(body) if body else None
    return status, data


def audio_space_queries():
    """시도할 AudioSpaceById 쿼리 목록. 환경변수 X_AUDIO_SPACE_QUERY_ID 로 맨 앞 후보를 바꿀 수 있다."""
    ytdlp_vars = {
        "id": "",
        "isMetatagsQuery": True,
        "withDownvotePerspective": False,
        "withReactionsMetadata": False,
        "withReactionsPerspective": False,
        "withReplays": True,
        "withSuperFollowsUserFields": True,
        "withSuperFollowsTweetFields": True,
    }
    twspace_vars = {"id": "", "isMetatagsQuery": True, "withReplays": True, "withListeners": True}
    out = []
    override = env("X_AUDIO_SPACE_QUERY_ID")
    if override:
        out.append({"id": override, "variables": dict(ytdlp_vars), "features": YTDLP_AUDIO_SPACE_FEATURES})
    out.append({"id": "zm3JmUpYWDXIUsf_33-ZrA", "variables": ytdlp_vars, "features": YTDLP_AUDIO_SPACE_FEATURES})
    out.append({"id": "pCUWlI5FNL7ROBjmBsH3Zw", "variables": twspace_vars, "features": TWSPACE_AUDIO_SPACE_FEATURES})
    return out


def _int_or_zero(value):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _graphql_error(data):
    if not isinstance(data, dict):
        return ""
    errors = data.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            return str(first.get("message") or "")
    return ""


def parse_audio_space(data, space_id=""):
    """AudioSpaceById 응답 JSON -> 메타 dict. 비었으면 None."""
    audio = ((data or {}).get("data") or {}).get("audioSpace") if isinstance(data, dict) else None
    if not isinstance(audio, dict):
        return None
    meta = audio.get("metadata")
    if not isinstance(meta, dict) or not meta:
        return None
    creator = (((meta.get("creator_results") or {}).get("result") or {}).get("core") or {})
    if not isinstance(creator, dict):
        creator = {}
    state = str(meta.get("state") or "").strip()
    participants = []
    try:
        for row in ((audio.get("participants") or {}).get("speakers") or []):
            name = str((row or {}).get("display_name") or "").strip()
            if name:
                participants.append(name)
    except Exception:  # noqa: BLE001
        participants = []
    return {
        "id": str(meta.get("rest_id") or space_id or "").strip(),
        "title": str(meta.get("title") or "").strip(),
        "state": state,
        "state_key": state.lower(),
        "media_key": str(meta.get("media_key") or "").strip(),
        "started_at": _int_or_zero(meta.get("started_at")),
        "scheduled_start": _int_or_zero(meta.get("scheduled_start")),
        "replay": bool(meta.get("is_space_available_for_replay")),
        "creator_name": str(creator.get("name") or "").strip(),
        "creator_handle": str(creator.get("screen_name") or "").strip().lstrip("@"),
        "participants": participants,
    }


def fetch_space_metadata(space_id, cookies, http=cut.http_request, queries=None):
    """AudioSpaceById 로 스페이스 메타를 읽는다. 쿠키가 틀리면 CookieError."""
    queries = queries or audio_space_queries()
    last_status = 0
    last_error = ""
    for query in queries:
        variables = dict(query["variables"])
        variables["id"] = space_id
        params = urllib.parse.urlencode(
            {
                "variables": json.dumps(variables, separators=(",", ":")),
                "features": query["features"],
            }
        )
        url = f"{X_GRAPHQL_BASE}/{query['id']}/AudioSpaceById?{params}"
        status, data = _x_api_get(url, cookies, http=http)
        last_status = status
        if status == 200 and isinstance(data, dict):
            meta = parse_audio_space(data, space_id)
            if meta:
                return meta
            message = _graphql_error(data)
            last_error = message
            low = message.lower()
            if "authorized" in low or "authenticated" in low or "denied" in low:
                raise CookieError(ERR_AUTH)
            continue
        if status in (400, 404):
            continue
        if status == 200:
            continue
        raise SpaceError(f"스페이스 정보를 불러오지 못했어요 (HTTP {status}).")
    if last_status in (400, 404) or last_error:
        raise SpaceError("스페이스를 찾지 못했어요 — 주소와 ID 를 확인해 주세요.")
    raise SpaceError("스페이스 정보를 불러오지 못했어요 — 잠시 뒤 다시 시도해 주세요.")


def resolve_stream_url(media_key, cookies, http=cut.http_request):
    """media_key -> 라이브 HLS 동적 재생 목록 주소."""
    key = str(media_key or "").strip()
    if not key:
        raise SpaceError("스페이스가 아직 라이브가 아니거나 미디어 키가 없어요.")
    url = f"{X_API_BASE}/1.1/live_video_stream/status/{urllib.parse.quote(key, safe='')}"
    status, data = _x_api_get(url, cookies, http=http)
    if status != 200 or not isinstance(data, dict):
        raise SpaceError(f"스페이스 스트림 정보를 불러오지 못했어요 (HTTP {status}).")
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    stream = str(source.get("location") or source.get("noRedirectPlaybackUrl") or data.get("location") or "").strip()
    if not stream or not re.match(r"^https?://", stream, re.I):
        raise SpaceError("스페이스 오디오 스트림 주소를 찾지 못했어요.")
    return stream


def format_kst(ms):
    stamp = _int_or_zero(ms)
    if stamp <= 0:
        return ""
    if stamp > 10**12:  # 밀리초
        seconds = stamp / 1000.0
    else:
        seconds = float(stamp)
    try:
        dt = datetime.fromtimestamp(seconds, KST)
    except (ValueError, OSError, OverflowError):
        return ""
    return dt.strftime("%Y-%m-%d %H:%M")


def space_date(started_at_ms):
    """스페이스 시작 시각(ms)을 KST YYYY-MM-DD 로. 없으면 오늘."""
    stamp = _int_or_zero(started_at_ms)
    if stamp > 0:
        if stamp > 10**12:
            seconds = stamp / 1000.0
        else:
            seconds = float(stamp)
        try:
            return datetime.fromtimestamp(seconds, KST).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            pass
    return datetime.now(KST).strftime("%Y-%m-%d")


def validate_space_state(meta):
    """녹음 가능한 상태인지 확인한다. 끝났거나 시작 전이면 한국어 이유로 던진다."""
    key = str(meta.get("state_key") or meta.get("state") or "").strip().lower()
    if key in ("ended", "timedout", "timed_out", "canceled", "cancelled"):
        raise SpaceEndedError(ERR_ENDED)
    if key in ("notstarted", "not_started", "scheduled", "upcoming"):
        when = format_kst(meta.get("scheduled_start") or meta.get("started_at"))
        suffix = f" (예정 {when} KST)" if when else ""
        raise SpaceNotStartedError("아직 시작 전인 스페이스예요" + suffix + " — 시작된 뒤에 다시 시도해 주세요.")
    if key and key != "running":
        raise SpaceError(f"스페이스가 지금 라이브 중이 아니에요 (상태: {meta.get('state') or key}).")


def parse_timeout_minutes(value, default=DEFAULT_TIMEOUT_MINUTES):
    try:
        minutes = int(float(str(value).strip()))
    except (TypeError, ValueError):
        minutes = default
    return max(MIN_TIMEOUT_MINUTES, min(MAX_TIMEOUT_MINUTES, minutes))


# ---------------------------------------------------------------- yt-dlp 폴백


def ensure_ytdlp(env_obj=None, log_fn=None):
    """yt-dlp 바이너리가 없을 때만 설치한다(폴백 경로 전용 — 정상 시작에는 부르지 않는다).

    YTDLP_AUTO_INSTALL=1 일 때만 pip 설치를 시도한다(워크플로 record-space.yml 이 설정).
    이미 설치돼 있으면 설치 없이 True.
    """
    if shutil.which("yt-dlp"):
        return True
    env_obj = env_obj if env_obj is not None else os.environ
    if str(env_obj.get("YTDLP_AUTO_INSTALL") or "").strip().lower() not in ("1", "true", "yes", "on"):
        return False
    (log_fn or log)("yt-dlp 가 없어 폴백용으로 설치해요")
    try:
        proc = subprocess.run(
            [
                sys.executable, "-m", "pip", "install",
                "--quiet", "--disable-pip-version-check", "--no-input", "yt-dlp",
            ],
            capture_output=True,
            timeout=300,
        )
    except Exception:  # noqa: BLE001
        return False
    if getattr(proc, "returncode", 1) != 0:
        return False
    if not shutil.which("yt-dlp"):
        user_bin = os.path.join(os.path.expanduser("~"), ".local", "bin")
        if os.path.isfile(os.path.join(user_bin, "yt-dlp")):
            os.environ["PATH"] = user_bin + os.pathsep + os.environ.get("PATH", "")
    return bool(shutil.which("yt-dlp"))


def _proc_text(proc, stream="stderr"):
    value = getattr(proc, stream, "") or ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return str(value)


def _tail(proc, max_len=300):
    text = _proc_text(proc, "stderr").strip() or _proc_text(proc, "stdout").strip()
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    tail = " / ".join(lines[-3:])
    return tail[-max_len:]


def _run_ytdlp(cmd, timeout_seconds, runner=None):
    if runner is not None:
        return runner(cmd, capture_output=True, timeout=timeout_seconds)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout_seconds)
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        # Ctrl+C(SIGINT) 로 yt-dlp/ffmpeg 가 녹음 파일을 마무리하게 한다.
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGINT)
        except Exception:  # noqa: BLE001
            pass
        try:
            out, err = proc.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:  # noqa: BLE001
                pass
            out, err = proc.communicate()
        code = proc.returncode if proc.returncode is not None else -9
        return subprocess.CompletedProcess(cmd, code, out, err)


def _ytdlp_error_message(proc):
    text = (_proc_text(proc, "stderr") + "\n" + _proc_text(proc, "stdout")).lower()
    if "login" in text or "not authorized" in text or "authorization" in text or "cookies" in text and "auth" in text:
        return ERR_AUTH
    if "not started yet" in text or "is_upcoming" in text or "premieres in" in text:
        return "아직 시작 전인 스페이스예요 — 시작된 뒤에 다시 시도해 주세요."
    if "replay is disabled" in text or "space ended" in text or "ended and replay" in text:
        return ERR_ENDED
    tail = _tail(proc, 200)
    return "yt-dlp 오류" + (f": {tail}" if tail else "")


def probe_ytdlp_space(space_url, cookie_path, runner=None, timeout=180):
    """yt-dlp 로 스페이스 메타를 읽는다(직접 API 가 막혔을 때의 폴백)."""
    cmd = [
        "yt-dlp",
        "--cookies", cookie_path,
        "--no-warnings",
        "--skip-download",
        "--dump-single-json",
        space_url,
    ]
    try:
        proc = _run_ytdlp(cmd, timeout, runner=runner)
    except FileNotFoundError as e:
        raise SpaceError("yt-dlp 가 설치되어 있지 않아요.") from e
    if getattr(proc, "returncode", 1) != 0:
        message = _ytdlp_error_message(proc)
        if message == ERR_AUTH:
            raise CookieError(message)
        if message == ERR_ENDED:
            raise SpaceEndedError(message)
        raise SpaceError(message)
    data = cut.parse_json(_proc_text(proc, "stdout").encode("utf-8"))
    if not isinstance(data, dict):
        raise SpaceError("yt-dlp 응답을 읽지 못했어요.")
    return data


def meta_from_ytdlp(info, target):
    live_status = str(info.get("live_status") or "").strip().lower()
    if live_status == "is_upcoming":
        raise SpaceNotStartedError("아직 시작 전인 스페이스예요 — 시작된 뒤에 다시 시도해 주세요.")
    if live_status in ("was_live", "post_live"):
        raise SpaceEndedError(ERR_ENDED)
    timestamp = _int_or_zero(info.get("timestamp"))
    return {
        "id": str(info.get("id") or target["id"]),
        "url": target["url"],
        "title": str(info.get("title") or "").strip(),
        "state": "Running",
        "state_key": "running",
        "media_key": "",
        "started_at": timestamp * 1000 if timestamp and timestamp < 10**12 else timestamp,
        "scheduled_start": 0,
        "replay": False,
        "creator_name": str(info.get("uploader") or "").strip(),
        "creator_handle": str(info.get("uploader_id") or "").strip().lstrip("@"),
        "participants": [],
        "ytdlp_formats": info.get("formats") or [],
    }


# ---------------------------------------------------------------- 녹음 (ffmpeg)


def build_ffmpeg_record_cmd(stream_url, out_path, timeout_seconds, copy_audio=True):
    """라이브 HLS 스트림을 상한 시간까지 녹음해 m4a 로 마무리하는 ffmpeg 명령."""
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning", "-nostdin",
        "-i", stream_url,
        "-vn",
    ]
    if copy_audio:
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    cmd += ["-t", str(max(1, int(timeout_seconds))), "-movflags", "+faststart", out_path]
    return cmd


def probe_duration(path, runner=subprocess.run):
    if not os.path.isfile(path):
        return 0.0
    try:
        proc = runner(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=nw=1:nk=1",
                path,
            ],
            capture_output=True,
            timeout=60,
        )
    except Exception:  # noqa: BLE001
        return 0.0
    if getattr(proc, "returncode", 1) != 0:
        return 0.0
    for line in _proc_text(proc, "stdout").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            return max(0.0, float(line))
        except ValueError:
            continue
    return 0.0


def record_space_audio(stream_url, out_path, timeout_seconds, runner=subprocess.run):
    """ffmpeg 로 라이브 스페이스 오디오를 녹음한다.

    스트림이 끝나면 스스로 끝나고, 상한(`-t`)에 닿으면 ffmpeg 가 파일을 정상 마무리하고 끝난다.
    AAC 복사가 실패하면 AAC 인코딩으로 한 번 더 시도한다.
    """
    attempts = []
    for copy_audio in (True, False):
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        cmd = build_ffmpeg_record_cmd(stream_url, out_path, timeout_seconds, copy_audio=copy_audio)
        try:
            proc = runner(cmd, capture_output=True, timeout=timeout_seconds + 180)
        except subprocess.TimeoutExpired as e:
            proc = subprocess.CompletedProcess(cmd, -9, getattr(e, "stdout", b"") or b"", getattr(e, "stderr", b"") or b"")
        duration = probe_duration(out_path, runner=runner)
        attempts.append({"mode": "copy" if copy_audio else "aac", "rc": getattr(proc, "returncode", 1), "duration": duration})
        if duration > 0:
            return {"rc": getattr(proc, "returncode", 0), "duration": duration, "attempts": attempts}
        last_tail = _tail(proc, 240)
        if not last_tail:
            last_tail = f"exit {getattr(proc, 'returncode', '?')}"
    raise SpaceError(f"ffmpeg 녹음에 실패했어요 ({last_tail}).")


def record_with_ytdlp(space_url, cookie_path, workdir, out_path, timeout_seconds, runner=None):
    """yt-dlp 로 스페이스 오디오를 받아 m4a 로 마무리한다."""
    template = os.path.join(workdir, "space-ytdlp.%(ext)s")
    cmd = [
        "yt-dlp",
        "--cookies", cookie_path,
        "--no-warnings",
        "--newline",
        "--no-part",
        "-f", "bestaudio/best",
        "-o", template,
        space_url,
    ]
    try:
        proc = _run_ytdlp(cmd, timeout_seconds + 120, runner=runner)
    except FileNotFoundError as e:
        raise SpaceError("yt-dlp 가 설치되어 있지 않아요.") from e
    candidates = [p for p in glob.glob(os.path.join(workdir, "space-ytdlp.*")) if os.path.isfile(p) and os.path.getsize(p) > 0]
    if not candidates:
        tail = _tail(proc, 200) or f"exit {getattr(proc, 'returncode', '?')}"
        raise SpaceError(f"yt-dlp 로 스페이스 오디오를 받지 못했어요: {tail}")
    src = max(candidates, key=os.path.getsize)
    if src.lower().endswith(".m4a"):
        os.replace(src, out_path)
    else:
        remux_cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-i", src, "-vn", "-c:a", "copy", "-movflags", "+faststart", out_path,
        ]
        if runner is not None:
            remux = runner(remux_cmd, capture_output=True, timeout=600)
        else:
            remux = subprocess.run(remux_cmd, capture_output=True, timeout=600)
        if not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
            raise SpaceError(f"yt-dlp 결과를 m4a 로 바꾸지 못했어요 ({_tail(remux, 160) or 'ffmpeg 오류'}).")
    return {"src": os.path.basename(src)}


# ---------------------------------------------------------------- 파일 이름·드라이브·DM


def safe_name(value, max_len=80):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(value or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:max_len].strip(" .")


def fmt_size(size):
    n = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(n)}B"
            return f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}GB"


def build_filename(member_label, date_str, title, space_id):
    member_part = safe_name(member_label, 60) or f"스페이스_{space_id}"
    title_part = safe_name(title, MAX_TITLE_LEN)
    parts = [member_part, date_str]
    parts.append(title_part if title_part else f"스페이스 {space_id}")
    base = " ".join(p for p in parts if p)
    return base[:160].strip(" .") + ".m4a"


def pick_space_drive_account(
    env_obj,
    needed_bytes,
    http=cut.http_request,
    token_getter=None,
    quota_getter=None,
):
    """X 스페이스 녹음 전용 드라이브(tabilove.0907.bboong@gmail.com)를 고른다.

    yongjiarc 계정으로는 절대 넘기지 않는다 — 백업 토큰이 없거나, 다른 계정이거나,
    남은 용량이 부족하면 CutError 로 멈춰 원인을 DM 으로 알린다.
    """
    token_getter = token_getter or cut.google_access_token
    quota_getter = quota_getter or cut.drive_quota
    refresh = str(env_obj.get("GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP") or "").strip()
    if not refresh:
        raise cut.CutError(
            f"X 스페이스 전용 드라이브({SPACE_DRIVE_EMAIL}) 토큰이 없어요 — "
            "GitHub Secrets 의 GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP 을 넣어 주세요."
        )
    client_id = str(env_obj.get("GOOGLE_CLIENT_ID") or "").strip()
    client_secret = str(env_obj.get("GOOGLE_CLIENT_SECRET") or "").strip()
    token = token_getter(client_id, client_secret, refresh, http=http)
    if not token:
        raise cut.CutError(f"X 스페이스 전용 드라이브({SPACE_DRIVE_EMAIL}) 토큰 발급에 실패했어요.")
    quota = quota_getter(token, http=http)
    if not quota:
        raise cut.CutError(f"X 스페이스 전용 드라이브({SPACE_DRIVE_EMAIL}) 용량을 확인하지 못했어요.")
    email = str(quota.get("email") or SPACE_DRIVE_EMAIL).strip()
    if email.lower() != SPACE_DRIVE_EMAIL:
        raise cut.CutError(
            f"GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP 이 {SPACE_DRIVE_EMAIL} 계정이 아니에요 (지금 `{email}`) — "
            "X 스페이스 전용 계정의 리프레시 토큰으로 바꿔 주세요."
        )
    if quota["free"] < needed_bytes + cut.QUOTA_MARGIN:
        raise cut.CutError(
            f"X 스페이스 전용 드라이브({email}) 남은 용량이 부족해요 — "
            f"{quota['free'] // (1024 * 1024)}MB 남음 / 필요 {needed_bytes // (1024 * 1024)}MB"
        )
    return {"kind": "space", "email": email, "token": token, "quota": quota, "errors": []}


def upload_to_drive(
    env_obj,
    file_path,
    file_name,
    member_label,
    date_str,
    size_bytes,
    http=cut.http_request,
    token_getter=None,
    quota_getter=None,
):
    """X 스페이스 / <멤버명 or handle> / YYYY-MM-DD 폴더에 m4a 를 올린다(tabilove.0907.bboong@gmail.com 전용)."""
    token_getter = token_getter or cut.google_access_token
    quota_getter = quota_getter or cut.drive_quota
    account = pick_space_drive_account(
        env_obj, size_bytes, http=http, token_getter=token_getter, quota_getter=quota_getter
    )
    root_id = cut.ensure_folder(account["token"], name=DRIVE_ROOT_FOLDER, parent_id="root", http=http)
    member_folder = cut.member_folder_name(member_label) or "스페이스"
    member_id = cut.ensure_folder(account["token"], name=member_folder, parent_id=root_id, http=http)
    date_id = cut.ensure_folder(account["token"], name=date_str, parent_id=member_id, http=http)
    uploaded = cut.upload_file_resumable(
        account["token"],
        file_path,
        file_name,
        folder_id=date_id,
        http=http,
        mime_type="audio/mp4",
    )
    return {
        "account": account,
        "root_id": root_id,
        "member_folder": member_folder,
        "member_id": member_id,
        "date_id": date_id,
        "folder_link": DRIVE_FOLDER_URL.format(folder_id=date_id),
        "uploaded": uploaded,
    }


def _vault_segment(value, max_bytes=MODAL_VAULT_MAX_SEGMENT_BYTES):
    """media-vault 가 받아 주는 경로 조각(파일명·폴더명)으로 다듬는다.

    media-vault 는 `/ \\ < > : " | ? *`, 제어·포맷 문자(Cc·Cf·Cs·Zl·Zp), `.`/`..` 조각,
    앞이 `.` 인 이름, 200바이트 넘는 조각을 400 으로 거부한다.
    """
    text = str(value or "")
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp"))
    text = re.sub(r'[/\\<>:"|?*]+', " ", text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\.{2,}", ".", text)
    text = text.strip(" .")
    raw = text.encode("utf-8")
    if len(raw) > max_bytes:
        text = raw[:max_bytes].decode("utf-8", "ignore").strip(" .")
    return text


def build_vault_folder(member_label, date_str):
    """media-vault 업로드 폴더 — `spaces/{멤버}/{YYYY-MM-DD}` (드라이브와 같은 멤버·날짜)."""
    member = _vault_segment(cut.member_folder_name(member_label) or "스페이스") or "스페이스"
    date_part = _vault_segment(date_str) or datetime.now(KST).strftime("%Y-%m-%d")
    return f"{MODAL_VAULT_ROOT}/{member}/{date_part}"


def build_vault_filename(member_label, date_str, title, space_id):
    """media-vault 파일명 — 드라이브 파일명과 같게 만들되 200바이트 한도에 맞춰 줄인다."""
    member_part = _vault_segment(safe_name(member_label, 60)) or f"스페이스_{space_id}"
    title_part = _vault_segment(safe_name(title, MAX_TITLE_LEN))
    parts = [member_part, _vault_segment(date_str)]
    parts.append(title_part or f"스페이스 {space_id}")
    base = " ".join(p for p in parts if p)
    suffix = ".m4a"
    budget = MODAL_VAULT_MAX_SEGMENT_BYTES - len(suffix.encode("utf-8"))
    raw = base.encode("utf-8")
    if len(raw) > budget:
        base = raw[:budget].decode("utf-8", "ignore").strip(" .")
    if not base:
        base = f"스페이스_{space_id}"
    return base + suffix


def _multipart_body(boundary, fields, file_field, file_name, file_bytes, content_type="audio/mp4"):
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
    return b"".join(chunks)


def upload_to_modal_vault(
    env_obj,
    file_path,
    member_label,
    date_str,
    space_id="",
    http=cut.http_request,
    filename=None,
    title="",
    timeout=None,
):
    """녹음한 m4a 를 Modal media-vault 의 `spaces/{멤버}/{YYYY-MM-DD}/{파일명}` 에 올린다.

    MEDIA_VAULT_TOKEN 이 없으면 아무 요청도 하지 않고 skipped 로 돌려준다(드라이브만 저장).
    실패하면 SpaceError 를 던지고, 부르는 쪽(run)이 잡아서 드라이브 저장을 막지 않는다.
    """
    token = str(env_obj.get("MEDIA_VAULT_TOKEN") or "").strip()
    if not token:
        return {"skipped": True, "reason": "MEDIA_VAULT_TOKEN 없음"}
    base = str(env_obj.get("MEDIA_VAULT_URL") or "").strip().rstrip("/") or MODAL_VAULT_URL
    folder = build_vault_folder(member_label, date_str)
    vault_name = _vault_segment(filename) if filename else ""
    if not vault_name or not vault_name.lower().endswith(".m4a"):
        vault_name = build_vault_filename(member_label, date_str, title, space_id)
    try:
        with open(file_path, "rb") as fh:
            payload = fh.read()
    except OSError as exc:
        raise SpaceError(f"media-vault 업로드할 파일을 읽지 못했어요: {type(exc).__name__}") from exc
    size = len(payload)
    local_sha = hashlib.sha256(payload).hexdigest()
    boundary = "----xspace" + uuid.uuid4().hex
    # 업로드 파일 파트의 filename 은 ASCII 로 고정한다(진짜 이름은 filename 필드로 전달).
    body = _multipart_body(boundary, {"folder": folder, "filename": vault_name}, "file", "audio.m4a", payload)
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Accept": "application/json",
    }
    if timeout is None:
        timeout = max(MODAL_VAULT_MIN_TIMEOUT, min(MODAL_VAULT_MAX_TIMEOUT, 60 + size // (512 * 1024)))
    status, resp_body, _ = http(f"{base}/upload", method="POST", headers=headers, data=body, timeout=timeout)
    parsed = cut.parse_json(resp_body)
    if status != 200 or not isinstance(parsed, dict) or parsed.get("ok") is not True:
        detail = ""
        if isinstance(parsed, dict):
            detail = str(parsed.get("detail") or parsed.get("message") or "")
        raise SpaceError(f"media-vault 업로드 실패 (HTTP {status})" + (f" — {detail[:200]}" if detail else ""))
    remote_path = str(parsed.get("path") or f"{folder}/{vault_name}")
    remote_sha = str(parsed.get("sha256") or "")
    remote_size = parsed.get("size")
    try:
        remote_size_int = int(remote_size)
    except (TypeError, ValueError):
        remote_size_int = -1
    return {
        "skipped": False,
        "path": remote_path,
        "name": str(parsed.get("name") or vault_name),
        "folder": folder,
        "size": size,
        "sha256": remote_sha,
        "verified": (remote_sha == local_sha and remote_size_int == size),
    }


def build_start_payload(meta, member_label):
    title = str(meta.get("title") or "").strip()
    url = str(meta.get("url") or "")
    handle = str(meta.get("creator_handle") or "").strip()
    lines = [f"**제목** · [{title or '제목 없음'}]({url})" if url else f"**제목** · {title or '제목 없음'}"]
    if handle:
        lines.append(f"**호스트** · [@{handle}](https://x.com/{handle})")
    if url:
        lines.append(f"**스페이스** · {url}")
    lines.append("녹음을 시작할게요 — 끝나면 드라이브 링크로 알려줄게요.")
    embed = {
        "title": f"🎙️ 스페이스 녹음 시작 · {member_label}"[:256],
        "url": url or None,
        "color": 0x1D9BF0,
        "description": "\n".join(lines)[:4000],
        "footer": {"text": "X 스페이스 · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def build_done_payload(info):
    member_label = str(info.get("member") or "").strip() or "스페이스"
    lines = []
    if info.get("title"):
        lines.append(f"**제목** · [{info['title']}]({info['url']})" if info.get("url") else f"**제목** · {info['title']}")
    elif info.get("url"):
        lines.append(f"**스페이스** · {info['url']}")
    if info.get("drive_email"):
        folder_text = info.get("folder") or DRIVE_ROOT_FOLDER
        if info.get("folder_link"):
            lines.append(f"**저장처** · `{info['drive_email']}` · [{folder_text}]({info['folder_link']})")
        else:
            lines.append(f"**저장처** · `{info['drive_email']}` · {folder_text}")
    lines.append("")
    if info.get("file_link"):
        lines.append(f"• [{info['file']}]({info['file_link']})")
    elif not info.get("drive_error"):
        lines.append(f"• {info['file']}")
    if info.get("drive_error"):
        lines.append(f"⚠️ 드라이브 업로드 실패 · {str(info['drive_error'])[:200]}")
    if info.get("modal_path"):
        lines.append(f"• media-vault · `{info['modal_path']}`")
    elif info.get("modal_error"):
        lines.append(f"⚠️ media-vault 업로드 실패 · {str(info['modal_error'])[:200]}")
    meta_line = []
    if info.get("duration"):
        meta_line.append(cut.fmt_ts(int(info["duration"])))
    if info.get("size"):
        meta_line.append(fmt_size(info["size"]))
    if info.get("hit_limit"):
        meta_line.append("최대 시간 도달")
    if meta_line:
        lines.append("  `" + " · ".join(meta_line) + "`")
    embed = {
        "title": f"🎙️ 스페이스 녹음 완료 · {member_label}"[:256],
        "url": info.get("file_link") or info.get("url") or None,
        "color": 0x57F287,
        "description": "\n".join(lines)[:4000],
        "footer": {"text": "X 스페이스 · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def build_error_payload(member_label, space_url, reason):
    embed = {
        "title": f"❌ 스페이스 녹음 실패 · {member_label or '스페이스'}"[:256],
        "url": space_url or None,
        "color": 0xED4245,
        "description": f"• {str(reason)[:1000]}",
        "footer": {"text": "X 스페이스 · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


# ---------------------------------------------------------------- 실행


def run(
    env_obj=None,
    http=cut.http_request,
    token_getter=None,
    quota_getter=None,
    dm_sender=None,
    runner=subprocess.run,
    ytdlp_runner=None,
):
    env_obj = env_obj if env_obj is not None else os.environ
    dm_sender = dm_sender or cut.send_dm

    raw_url = str(env_obj.get("SPACE_URL") or "").strip()
    target = parse_space_url(raw_url)
    if not target:
        raise SpaceError("X 스페이스 주소를 찾지 못했어요 — `https://x.com/i/spaces/<ID>` 형식으로 넣어 주세요.")
    member_arg = str(env_obj.get("MEMBER_NAME") or "").strip()
    dry_run = str(env_obj.get("DRY_RUN") or "").strip().lower() in ("1", "true", "yes", "on")
    timeout_minutes = parse_timeout_minutes(env_obj.get("TIMEOUT_MINUTES"))
    timeout_seconds = timeout_minutes * 60
    user_id = str(env_obj.get("DISCORD_USER_ID") or "").strip()
    bot_token = str(env_obj.get("DISCORD_BOT_TOKEN") or "").strip()

    auth_token = str(env_obj.get("X_AUTH_TOKEN") or "").strip()
    ct0 = str(env_obj.get("X_CT0") or "").strip()
    cookies = validate_cookies(auth_token, ct0)

    workdir = tempfile.mkdtemp(prefix="x-space-")
    try:
        cookie_path = write_cookie_file(os.path.join(workdir, "cookies.txt"), auth_token, ct0)
        log(f"스페이스 {target['url']} · 최대 {timeout_minutes}분" + (" · dry-run" if dry_run else ""))

        meta = None
        mode = "direct"
        direct_error = None
        try:
            meta = fetch_space_metadata(target["id"], cookies, http=http)
        except (CookieError, SpaceEndedError, SpaceNotStartedError):
            raise
        except SpaceError as e:
            direct_error = e
        if meta is None:
            ensure_ytdlp(env_obj)
            try:
                info = probe_ytdlp_space(target["url"], cookie_path, runner=ytdlp_runner)
            except SpaceError:
                raise direct_error or SpaceError("스페이스 정보를 불러오지 못했어요.")
            meta = meta_from_ytdlp(info, target)
            mode = "ytdlp"
        meta["url"] = target["url"]
        if not meta.get("id"):
            meta["id"] = target["id"]
        validate_space_state(meta)

        creator_handle = str(meta.get("creator_handle") or "").strip()
        member_label = (
            member_arg
            or (f"@{creator_handle}" if creator_handle else "")
            or str(meta.get("creator_name") or "").strip()
            or target["id"]
        )
        date_str = space_date(meta.get("started_at"))
        title = str(meta.get("title") or "").strip()
        space_id = str(meta.get("id") or target["id"])
        log(f"메타 확인 · {member_label} · {title or '(제목 없음)'} · 상태 {meta.get('state') or 'Running'} · {date_str}")

        if dry_run:
            stream_found = False
            if mode == "direct":
                if not meta.get("media_key"):
                    raise SpaceError("스페이스가 아직 라이브가 아니거나 미디어 키가 없어요.")
                resolve_stream_url(meta["media_key"], cookies, http=http)
                stream_found = True
            else:
                stream_found = bool(meta.get("ytdlp_formats")) or str(meta.get("state_key") or "") == "running"
            log(f"dry-run 통과 · 스트림 {'확인' if stream_found else '없음'} · 업로드·DM 생략")
            return {
                "ok": True,
                "dry_run": True,
                "space_id": space_id,
                "url": target["url"],
                "member": member_label,
                "title": title,
                "state": meta.get("state") or "Running",
                "date": date_str,
                "stream_found": stream_found,
                "mode": mode,
            }

        started = False
        if bot_token and user_id:
            try:
                started = bool(dm_sender(bot_token, user_id, build_start_payload(meta, member_label)))
            except Exception:  # noqa: BLE001
                started = False
            log(f"디스코드 시작 알림 {'보냄' if started else '실패'}")

        filename = build_filename(member_label, date_str, title, space_id)
        out_path = os.path.join(workdir, filename)

        duration = 0.0
        if mode == "direct":
            stream_url = resolve_stream_url(meta["media_key"], cookies, http=http)
            log("오디오 스트림 확인 — 녹음을 시작해요")
            try:
                rec = record_space_audio(stream_url, out_path, timeout_seconds, runner=runner)
                duration = float(rec.get("duration") or 0)
            except SpaceError as direct_rec_error:
                log("ffmpeg 직접 녹음 실패 — yt-dlp 폴백을 시도해요")
                ensure_ytdlp(env_obj)
                try:
                    record_with_ytdlp(target["url"], cookie_path, workdir, out_path, timeout_seconds, runner=ytdlp_runner)
                    duration = probe_duration(out_path, runner=runner)
                    mode = "ytdlp"
                except SpaceError:
                    raise direct_rec_error
        else:
            record_with_ytdlp(target["url"], cookie_path, workdir, out_path, timeout_seconds, runner=ytdlp_runner)
            duration = probe_duration(out_path, runner=runner)

        if duration <= 0:
            duration = probe_duration(out_path, runner=runner)
        if duration <= 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) <= 0:
            raise SpaceError("녹음된 오디오가 비어 있어요 — 스페이스가 끝났거나 스트림에 연결하지 못했어요.")
        size = os.path.getsize(out_path)
        hit_limit = duration >= max(1, timeout_seconds - 5)
        log(f"녹음 완료 · {filename} · {cut.fmt_ts(int(round(duration)))} · {fmt_size(size)}" + (" (최대 시간 도달)" if hit_limit else ""))

        drive_up = None
        drive_error = ""
        try:
            drive_up = upload_to_drive(
                env_obj,
                out_path,
                filename,
                member_label,
                date_str,
                size,
                http=http,
                token_getter=token_getter,
                quota_getter=quota_getter,
            )
            log(f"드라이브 업로드 완료 · {drive_up['account']['email']} · {drive_up['uploaded']['webViewLink']}")
        except (cut.CutError, SpaceError) as e:
            # 드라이브가 실패해도 아래 media-vault 업로드는 그대로 시도한다.
            drive_error = str(e)
            log(f"드라이브 업로드 실패 — {drive_error}")

        modal_up = None
        modal_error = ""
        try:
            modal_out = upload_to_modal_vault(env_obj, out_path, member_label, date_str, space_id=space_id, title=title, http=http)
            if modal_out.get("skipped"):
                log(f"media-vault 업로드 건너뜀 — {modal_out.get('reason') or '토큰 없음'}")
            else:
                modal_up = modal_out
                log(
                    f"media-vault 업로드 완료 · {modal_up['path']} · {fmt_size(modal_up['size'])}"
                    + (" · 바이트 확인" if modal_up.get("verified") else " · 바이트 불일치")
                )
        except Exception as e:  # noqa: BLE001 — media-vault 실패가 드라이브 저장·DM 을 막지 않는다
            modal_error = str(e) or type(e).__name__
            log(f"media-vault 업로드 실패 — {modal_error}")

        if drive_up is None and modal_up is None:
            if drive_error:
                raise cut.CutError(drive_error)
            raise SpaceError(f"저장소 업로드 실패 — {modal_error or '이유 없음'}")

        uploaded = drive_up["uploaded"] if drive_up else {}
        result = {
            "ok": True,
            "dry_run": False,
            "space_id": space_id,
            "url": target["url"],
            "member": member_label,
            "title": title,
            "date": date_str,
            "file": filename,
            "size": size,
            "duration": int(round(duration)),
            "hit_limit": hit_limit,
            "mode": mode,
            "drive_email": drive_up["account"]["email"] if drive_up else "",
            "file_link": uploaded.get("webViewLink", ""),
            "folder_link": drive_up["folder_link"] if drive_up else "",
            "folder": f"{DRIVE_ROOT_FOLDER} / {drive_up['member_folder']} / {date_str}" if drive_up else "",
            "drive_error": drive_error,
            "modal_path": modal_up["path"] if modal_up else "",
            "modal_verified": bool(modal_up and modal_up.get("verified")),
            "modal_error": modal_error,
            "dm_sent": False,
        }
        if bot_token and user_id:
            try:
                result["dm_sent"] = bool(dm_sender(bot_token, user_id, build_done_payload(result)))
            except Exception:  # noqa: BLE001
                result["dm_sent"] = False
            log(f"디스코드 완료 알림 {'보냄' if result['dm_sent'] else '실패'}")
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def write_result_file(path, result):
    """성공 결과를 JSON 파일로 남긴다 — 다음 단계(space_summary.py)가 읽는다."""
    target = str(path or "").strip()
    if not target:
        return False
    try:
        parent = os.path.dirname(os.path.abspath(target))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False)
        os.replace(tmp, target)
        return True
    except OSError as e:
        log(f"결과 파일 저장 실패 — {type(e).__name__}")
        return False


def _failure_label(env_obj):
    member = str(env_obj.get("MEMBER_NAME") or "").strip()
    if member:
        return member
    target = parse_space_url(env_obj.get("SPACE_URL"))
    return target["id"] if target else "스페이스"


def _send_failure_dm(env_obj, reason, dry_run=False):
    if dry_run:
        return
    token = str(env_obj.get("DISCORD_BOT_TOKEN") or "").strip()
    user_id = str(env_obj.get("DISCORD_USER_ID") or "").strip()
    if not token or not user_id:
        return
    target = parse_space_url(env_obj.get("SPACE_URL"))
    try:
        cut.send_dm(
            token,
            user_id,
            build_error_payload(_failure_label(env_obj), target["url"] if target else "", reason),
        )
    except Exception:  # noqa: BLE001
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="X 스페이스 실시간 녹음 → 구글 드라이브 · 디스코드 DM")
    parser.add_argument("--space-url", default="", help="X 스페이스 주소 또는 ID")
    parser.add_argument("--member", default="", help="멤버 이름 또는 @핸들")
    parser.add_argument("--dry-run", action="store_true", help="메타·쿠키·스트림 확인만")
    parser.add_argument("--timeout-minutes", default="", help="최대 녹음 시간(분, 최대 345)")
    parser.add_argument("--result-file", default="", help="성공 결과 JSON 저장 경로")
    args = parser.parse_args(argv)

    env_obj = dict(os.environ)
    if args.space_url:
        env_obj["SPACE_URL"] = args.space_url
    if args.member:
        env_obj["MEMBER_NAME"] = args.member
    if args.dry_run:
        env_obj["DRY_RUN"] = "true"
    if args.timeout_minutes:
        env_obj["TIMEOUT_MINUTES"] = str(args.timeout_minutes)
    result_file = args.result_file or str(env_obj.get("SPACE_RESULT_FILE") or "").strip()

    dry_run = str(env_obj.get("DRY_RUN") or "").strip().lower() in ("1", "true", "yes", "on")
    try:
        out = run(env_obj=env_obj)
        log("끝: " + json.dumps(out, ensure_ascii=False))
        if out.get("ok") and result_file:
            write_result_file(result_file, out)
        return 0 if out.get("ok") else 1
    except (SpaceError, cut.CutError) as e:
        log("실패: " + str(e))
        _send_failure_dm(env_obj, str(e), dry_run=dry_run)
        return 1
    except Exception as e:  # noqa: BLE001
        log(f"예상 밖 오류: {type(e).__name__}: {e}")
        _send_failure_dm(env_obj, f"예상 밖 오류: {type(e).__name__}", dry_run=dry_run)
        return 1


if __name__ == "__main__":
    sys.exit(main())
