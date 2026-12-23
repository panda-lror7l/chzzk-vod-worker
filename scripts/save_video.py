#!/usr/bin/env python3
"""X(트위터)·치지직 클립·유튜브·인스타그램 영상을 최고 화질로 구글 드라이브 최상위 폴더에 저장하고 디스코드 DM으로 알린다.

GitHub Actions `.github/workflows/save-video.yml` (workflow_dispatch) 에서 돈다.

입력 (환경변수)
  PLATFORM            x | chzzk | youtube | instagram (비우면 URL로 자동 판별, 기본 x)
  URL                 영상 게시물 주소
  FILE_NAME           저장할 파일 이름 (선택, 생략 시 플랫폼별 자동 이름)
  FOLDER              드라이브 최상위 폴더 이름 (비우면 플랫폼별 기본 폴더)
  DISCORD_USER_ID     결과를 DM으로 받을 디스코드 사용자 ID
  DISCORD_BOT_TOKEN   개인 봇(panda) 토큰
  GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
  GOOGLE_DRIVE_REFRESH_TOKEN          기본 드라이브(yongjiarc@gmail.com)
  GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP   예비 드라이브(tabilove.0907.bboong@gmail.com)
  DRY_RUN=1           다운로드·검증만 하고 업로드·DM 은 하지 않음
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import cut

FX_API = "https://api.fxtwitter.com"
CHZZK_CLIP_API = "https://api.chzzk.naver.com/service/v1/play-info/clip/{clip_uid}"
NAVER_PLAYBACK = "https://apis.naver.com/neonplayer/vodplay/v2/playback/{video_id}?key={in_key}"
DRIVE_FOLDER_URL = "https://drive.google.com/drive/folders/{folder_id}"
DEFAULT_PLATFORM = "x"
DEFAULT_FOLDER = "X"
KST = timezone(timedelta(hours=9))
X_HOSTS = {
    "x.com",
    "twitter.com",
    "fxtwitter.com",
    "vxtwitter.com",
    "fixvx.com",
    "fixupx.com",
}
URL_RE = re.compile(r"https?://\S+")
DIM_RE = re.compile(r"/(\d{2,5})x(\d{2,5})/")
MAX_SNIPPET = 40
YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
CHZZK_CLIP_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")
INSTAGRAM_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{5,30}$")
YTDLP_MODULE = "yt_dlp"
# -S 가 1080p 에 가장 가까운 화질·mp4·m4a 를 먼저 고르고, 세로 영상(720x1280 등)도 그대로 잡는다.
YTDLP_FORMAT = "bv*+ba/b"
YTDLP_SORT = "res:1080,ext:mp4:m4a"
# 아이폰 호환 H.264 변환 — h264·yuv420p 가 아니면 이 설정으로 바꾼다.
H264_PRESET = "fast"
H264_CRF = 23
H264_PIX_FMT = "yuv420p"
AAC_BITRATE = "128k"

PLATFORMS = {
    "x": {
        "label": "X (트위터)",
        "folder": "X",
        "hint": "`https://x.com/사용자/status/숫자` 같은 X 게시물 주소를 넣어 주세요.",
    },
    "chzzk": {
        "label": "치지직 클립",
        "folder": "치지직 클립",
        "hint": "`https://chzzk.naver.com/clips/클립ID` 같은 치지직 클립 주소를 넣어 주세요.",
    },
    "youtube": {
        "label": "유튜브",
        "folder": "YouTube",
        "hint": "`youtube.com/watch?v=…` · `youtu.be/…` · `youtube.com/shorts/…` 같은 유튜브 주소를 넣어 주세요.",
    },
    "instagram": {
        "label": "인스타그램",
        "folder": "Instagram",
        "hint": "`instagram.com/reel/…` · `instagram.com/p/…` 같은 인스타그램 주소를 넣어 주세요.",
    },
}


class SaveVideoError(Exception):
    pass


def env(name, default=""):
    return str(os.environ.get(name) or default).strip()


def log(msg):
    print("[save-video] " + str(msg), flush=True)


# ---------------------------------------------------------------- 플랫폼·주소


def normalize_platform_code(value):
    code = str(value or "").strip().lower()
    return code if code in PLATFORMS else ""


def _split_url(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    for prefix in ("www.", "mobile.", "m."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return parts, host


def parse_x_status_url(raw):
    """X/트위터 게시물 주소에서 {username, id, url} 을 꺼낸다. 잘못된 주소면 None."""
    text = str(raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{5,25}", text):
        return {"username": "", "id": text, "url": f"https://x.com/i/status/{text}"}
    split = _split_url(text)
    if not split:
        return None
    parts, host = split
    if host not in X_HOSTS:
        return None
    segs = [s for s in parts.path.split("/") if s]
    lowered = [s.lower() for s in segs]
    if "status" not in lowered:
        return None
    idx = lowered.index("status")
    status_id = segs[idx + 1] if idx + 1 < len(segs) else ""
    if not re.fullmatch(r"\d{5,25}", status_id):
        return None
    username = segs[idx - 1] if idx > 0 else ""
    if username.lower() in ("i", "web", "status"):
        username = ""
    username = username.lstrip("@")
    if username and not re.fullmatch(r"[A-Za-z0-9_]{1,30}", username):
        username = ""
    url = f"https://x.com/{username}/status/{status_id}" if username else f"https://x.com/i/status/{status_id}"
    return {"username": username, "id": status_id, "url": url}


def parse_chzzk_clip_url(raw):
    """치지직 클립 주소 -> {clip_uid, url}. 쿼리·슬래시는 정리한다."""
    split = _split_url(raw)
    if not split:
        return None
    parts, host = split
    if host != "chzzk.naver.com":
        return None
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) < 2 or segs[0].lower() != "clips":
        return None
    uid = segs[1]
    if not CHZZK_CLIP_RE.fullmatch(uid):
        return None
    return {"clip_uid": uid, "url": f"https://chzzk.naver.com/clips/{uid}"}


def parse_youtube_url(raw):
    """유튜브 watch·youtu.be·shorts·m.youtube.com 주소 -> {id, kind, url}."""
    split = _split_url(raw)
    if not split:
        return None
    parts, host = split
    segs = [s for s in parts.path.split("/") if s]
    if host == "youtu.be":
        vid = segs[0] if segs else ""
        if YOUTUBE_ID_RE.fullmatch(vid):
            return {"id": vid, "kind": "watch", "url": f"https://www.youtube.com/watch?v={vid}"}
        return None
    if host == "music.youtube.com":
        host = "youtube.com"
    if host not in ("youtube.com", "youtube-nocookie.com"):
        return None
    head = segs[0].lower() if segs else ""
    if head == "watch":
        query = urllib.parse.parse_qs(parts.query)
        vid = (query.get("v") or [""])[0]
        if YOUTUBE_ID_RE.fullmatch(vid):
            return {"id": vid, "kind": "watch", "url": f"https://www.youtube.com/watch?v={vid}"}
        return None
    if head in ("shorts", "live") and len(segs) >= 2:
        vid = segs[1]
        if YOUTUBE_ID_RE.fullmatch(vid):
            if head == "shorts":
                return {"id": vid, "kind": "shorts", "url": f"https://www.youtube.com/shorts/{vid}"}
            return {"id": vid, "kind": "watch", "url": f"https://www.youtube.com/watch?v={vid}"}
    return None


def parse_instagram_url(raw):
    """인스타그램 reel·reels·p 주소 -> {shortcode, kind, url}."""
    split = _split_url(raw)
    if not split:
        return None
    parts, host = split
    if host != "instagram.com":
        return None
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) < 2:
        return None
    head = segs[0].lower()
    if head not in ("reel", "reels", "p"):
        return None
    code = segs[1]
    if not INSTAGRAM_CODE_RE.fullmatch(code):
        return None
    kind = "p" if head == "p" else "reel"
    return {"shortcode": code, "kind": kind, "url": f"https://www.instagram.com/{kind}/{code}/"}


def detect_platform(raw_url):
    for code, parser in (
        ("chzzk", parse_chzzk_clip_url),
        ("youtube", parse_youtube_url),
        ("instagram", parse_instagram_url),
        ("x", parse_x_status_url),
    ):
        if parser(raw_url):
            return code
    return ""


def resolve_platform(value, raw_url=""):
    code = str(value or "").strip().lower()
    if code:
        if code not in PLATFORMS:
            raise SaveVideoError(f"지원하지 않는 플랫폼이에요: {code}")
        return code
    return detect_platform(raw_url) or DEFAULT_PLATFORM


def parse_platform_url(platform, raw_url):
    if platform == "x":
        return parse_x_status_url(raw_url)
    if platform == "chzzk":
        return parse_chzzk_clip_url(raw_url)
    if platform == "youtube":
        return parse_youtube_url(raw_url)
    if platform == "instagram":
        return parse_instagram_url(raw_url)
    return None


# ---------------------------------------------------------------- X(트위터)


def fetch_tweet(target, http=cut.http_request):
    """fxtwitter API 로 게시물 정보를 읽는다."""
    api = f"{FX_API}/{urllib.parse.quote(target['username'])}/status/{target['id']}" if target.get("username") else f"{FX_API}/status/{target['id']}"
    status, body, _ = http(
        api,
        headers={"User-Agent": cut.USER_AGENT, "Accept": "application/json"},
        timeout=30,
    )
    data = cut.parse_json(body)
    if status == 200 and isinstance(data, dict) and data.get("code") == 200 and isinstance(data.get("tweet"), dict):
        return data["tweet"]
    if status == 404 or (isinstance(data, dict) and data.get("code") == 404):
        raise SaveVideoError("X 게시물을 찾지 못했어요 — 삭제됐거나 비공개 게시물일 수 있어요.")
    raise SaveVideoError(f"X 게시물 정보를 불러오지 못했어요 (http {status}).")


def _url_height(url):
    path = urllib.parse.urlsplit(str(url or "")).path
    m = DIM_RE.search(path)
    if not m:
        return 0
    return int(m.group(2))


def _is_mp4(candidate):
    url = str(candidate.get("url") or "")
    path = urllib.parse.urlsplit(url).path.lower()
    return path.endswith(".mp4") or candidate.get("container") == "mp4" or candidate.get("content_type") == "video/mp4"


def _is_hls(candidate):
    url = str(candidate.get("url") or "")
    path = urllib.parse.urlsplit(url).path.lower()
    container = str(candidate.get("container") or "").lower()
    content_type = str(candidate.get("content_type") or "").lower()
    return path.endswith(".m3u8") or container in ("m3u8", "hls") or "mpegurl" in content_type


def pick_best_mp4(media):
    """미디어 하나에서 가장 높은 화질의 mp4(없으면 m3u8)를 고른다. 사진이면 None."""
    if not isinstance(media, dict):
        return None
    raw = []
    for item in media.get("formats") or []:
        if isinstance(item, dict) and item.get("url"):
            raw.append(
                {
                    "url": str(item["url"]),
                    "bitrate": int(item.get("bitrate") or 0),
                    "container": str(item.get("container") or "").lower(),
                    "content_type": str(item.get("content_type") or "").lower(),
                }
            )
    for item in media.get("variants") or []:
        if isinstance(item, dict) and item.get("url"):
            raw.append(
                {
                    "url": str(item["url"]),
                    "bitrate": int(item.get("bitrate") or 0),
                    "container": "",
                    "content_type": str(item.get("content_type") or "").lower(),
                }
            )
    if media.get("url"):
        raw.append(
            {
                "url": str(media["url"]),
                "bitrate": int(media.get("bitrate") or 0),
                "container": str(media.get("container") or "").lower(),
                "content_type": str(media.get("format") or "").lower(),
            }
        )

    merged = {}
    for item in raw:
        url = item["url"].strip()
        if not url:
            continue
        entry = merged.setdefault(url, {"url": url, "bitrate": 0, "container": "", "content_type": ""})
        entry["bitrate"] = max(entry["bitrate"], item["bitrate"])
        if item["container"]:
            entry["container"] = item["container"]
        if item["content_type"]:
            entry["content_type"] = item["content_type"]

    mp4 = [c for c in merged.values() if _is_mp4(c)]
    hls = [c for c in merged.values() if _is_hls(c)]
    fallback_height = int(media.get("height") or 0)
    top_url = str(media.get("url") or "")
    if mp4:
        best = max(mp4, key=lambda c: (c["bitrate"], _url_height(c["url"]), len(c["url"])))
        height = _url_height(best["url"])
        if not height and best["url"] == top_url:
            height = fallback_height
        if not height:
            height = fallback_height
        return {"kind": "mp4", "url": best["url"], "bitrate": best["bitrate"], "height": height}
    if hls:
        best = max(hls, key=lambda c: (c["bitrate"], len(c["url"])))
        return {"kind": "hls", "url": best["url"], "bitrate": best["bitrate"], "height": fallback_height}
    return None


def collect_videos(tweet):
    """게시물에서 저장할 영상·GIF 목록을 [{media, source}] 로 돌려준다."""
    media = (tweet or {}).get("media") or {}
    if not isinstance(media, dict):
        return []
    all_items = media.get("all")
    if isinstance(all_items, list) and all_items:
        raw = all_items
    else:
        raw = media.get("videos") or []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").lower()
        if kind in ("photo", "image"):
            continue
        if kind and kind not in ("video", "gif", "animated_gif"):
            continue
        source = pick_best_mp4(item)
        if source:
            out.append({"media": item, "source": source})
    return out


# ---------------------------------------------------------------- 치지직 클립


def fetch_chzzk_clip(target, http=cut.http_request):
    """치지직 공개 클립 API 에서 클립 정보를 읽는다."""
    uid = str(target.get("clip_uid") or "").strip()
    status, body, _ = http(
        CHZZK_CLIP_API.format(clip_uid=urllib.parse.quote(uid)),
        headers={
            "User-Agent": cut.USER_AGENT,
            "Referer": f"https://chzzk.naver.com/clips/{uid}",
            "Accept": "application/json",
        },
        timeout=30,
    )
    data = cut.parse_json(body)
    if status == 200 and isinstance(data, dict) and data.get("code") == 200 and isinstance(data.get("content"), dict):
        content = data["content"]
        if content.get("adult") and str(content.get("userAdultStatus") or "") == "NOT_LOGIN_USER":
            raise SaveVideoError("성인 인증이 필요한 치지직 클립이라 로그인 없이 내려받을 수 없어요.")
        if not content.get("videoId") or not content.get("inKey"):
            raise SaveVideoError("치지직 클립 재생 정보가 아직 준비되지 않았어요. 잠시 뒤 다시 시도해 주세요.")
        return content
    if status == 404 or (isinstance(data, dict) and data.get("code") == 404):
        raise SaveVideoError("치지직 클립을 찾지 못했어요 — 삭제됐거나 비공개 클립일 수 있어요.")
    raise SaveVideoError(f"치지직 클립 정보를 불러오지 못했어요 (http {status}).")


def fetch_chzzk_playback(clip, http=cut.http_request):
    video_id = str(clip.get("videoId") or "").strip()
    in_key = str(clip.get("inKey") or "").strip()
    if not video_id or not in_key:
        raise SaveVideoError("치지직 클립 재생 정보가 아직 준비되지 않았어요. 잠시 뒤 다시 시도해 주세요.")
    status, body, _ = http(
        NAVER_PLAYBACK.format(video_id=urllib.parse.quote(video_id), in_key=urllib.parse.quote(in_key)),
        headers={"User-Agent": cut.USER_AGENT, "Referer": "https://chzzk.naver.com/"},
        timeout=30,
    )
    if status != 200:
        raise SaveVideoError(f"치지직 클립 재생 정보를 불러오지 못했어요 (http {status}).")
    data = cut.parse_json(body)
    if not isinstance(data, dict):
        raise SaveVideoError("치지직 클립 재생 정보 형식이 달라요.")
    return data


def _int_or_zero(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def pick_chzzk_source(playback):
    """치지직 재생 정보(period/adaptationSet/representation)에서 최고 화질 mp4, 없으면 HLS."""
    if not isinstance(playback, dict):
        return None
    mp4, hls = [], []
    for period in playback.get("period") or []:
        if not isinstance(period, dict):
            continue
        for adaptation in period.get("adaptationSet") or []:
            if not isinstance(adaptation, dict):
                continue
            adaptation_mime = str(adaptation.get("mimeType") or "").lower()
            for rep in adaptation.get("representation") or []:
                if not isinstance(rep, dict):
                    continue
                mime = str(rep.get("mimeType") or adaptation_mime).lower()
                if mime and "video" not in mime and "mp2t" not in mime:
                    continue
                width = _int_or_zero(rep.get("width"))
                height = _int_or_zero(rep.get("height"))
                quality = min([v for v in (width, height) if v > 0] or [0])
                base_url = ""
                bases = rep.get("baseURL") or []
                if isinstance(bases, list) and bases and isinstance(bases[0], dict):
                    base_url = str(bases[0].get("value") or "")
                attrs = rep.get("otherAttributes") or {}
                m3u = str(attrs.get("m3u") or "") if isinstance(attrs, dict) else ""
                if base_url and ("video/mp4" in mime or urllib.parse.urlsplit(base_url).path.lower().endswith(".mp4")):
                    mp4.append({"kind": "mp4", "url": base_url, "height": quality or height})
                elif m3u:
                    hls.append({"kind": "hls", "url": m3u, "height": quality or height})
    candidates = mp4 + hls
    if not candidates:
        return None
    candidates.sort(key=lambda c: (-c["height"], 0 if c["kind"] == "mp4" else 1))
    return candidates[0]


# ---------------------------------------------------------------- yt-dlp (유튜브·인스타그램)


def _run_process(cmd, runner=subprocess.run, timeout=None):
    try:
        return runner(cmd, capture_output=True, timeout=timeout)
    except TypeError:
        return runner(cmd, capture_output=True)
    except subprocess.TimeoutExpired:
        raise SaveVideoError("영상을 내려받다가 시간이 너무 오래 걸려 멈췄어요.")


def _proc_text(proc):
    stdout = getattr(proc, "stdout", "") or ""
    stderr = getattr(proc, "stderr", "") or ""
    out_text = stdout if isinstance(stdout, str) else stdout.decode("utf-8", "replace")
    err_text = stderr if isinstance(stderr, str) else stderr.decode("utf-8", "replace")
    return out_text, err_text


def _ytdlp_reason(proc):
    out_text, err_text = _proc_text(proc)
    lines = [ln.strip() for ln in (err_text + "\n" + out_text).splitlines() if ln.strip()]
    for line in reversed(lines):
        if line.upper().startswith("ERROR:"):
            return line
    return lines[-1] if lines else ""


def ytdlp_error_message(proc, platform=""):
    """yt-dlp 실패 출력 -> 알아보기 쉬운 한국어 안내."""
    reason = _ytdlp_reason(proc)
    low = reason.lower()
    is_youtube = platform == "youtube" or "youtube" in low
    is_instagram = platform == "instagram" or "instagram" in low
    if is_youtube:
        if "not a bot" in low or "sign in to confirm" in low or "confirm you" in low:
            return "유튜브가 봇 확인(로그인)을 요구해서 서버에서는 내려받지 못했어요. 잠시 뒤 다시 시도하거나 다른 영상으로 시도해 주세요."
        if any(
            key in low
            for key in (
                "video unavailable",
                "private video",
                "has been removed",
                "age-restricted",
                "members-only",
                "this video is not available",
            )
        ):
            return "유튜브 영상을 볼 수 없어요 — 비공개·삭제·연령 제한 영상일 수 있어요."
    if is_instagram:
        if any(
            key in low
            for key in (
                "empty media response",
                "login required",
                "sign in",
                "rate-limit",
                "rate limit",
                "please wait",
                "requested content is not available",
                "not available in your country",
                "checkpoint",
            )
        ):
            return "인스타그램이 로그인 없이는 영상을 내려주지 않았어요 — 비공개 게시물이거나 일시적으로 막혔을 수 있어요."
    short = re.sub(r"\s+", " ", reason)[:220]
    if is_youtube:
        return f"유튜브에서 영상을 내려받지 못했어요: {short}" if short else "유튜브에서 영상을 내려받지 못했어요."
    if is_instagram:
        return f"인스타그램에서 영상을 내려받지 못했어요: {short}" if short else "인스타그램에서 영상을 내려받지 못했어요."
    return f"영상을 내려받지 못했어요: {short}" if short else "영상을 내려받지 못했어요."


def probe_ytdlp(url, platform="", runner=subprocess.run, timeout=300):
    """yt-dlp -J 로 영상 정보를 읽는다."""
    cmd = [sys.executable, "-m", YTDLP_MODULE, "-J", "--no-playlist", "--no-warnings", url]
    proc = _run_process(cmd, runner=runner, timeout=timeout)
    if getattr(proc, "returncode", 1) != 0:
        raise SaveVideoError(ytdlp_error_message(proc, platform))
    out_text, _ = _proc_text(proc)
    text = out_text.strip()
    if not text:
        raise SaveVideoError("영상 정보를 읽지 못했어요.")
    data = None
    try:
        data = json.loads(text)
    except Exception:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    break
                except Exception:
                    continue
    if not isinstance(data, dict):
        raise SaveVideoError("영상 정보를 읽지 못했어요.")
    return data


def ffprobe_video_size(path, runner=subprocess.run):
    """(width, height) 를 돌려준다. 읽지 못하면 (0, 0)."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "json",
        path,
    ]
    try:
        proc = runner(cmd, capture_output=True, timeout=60)
    except Exception:  # noqa: BLE001
        return 0, 0
    if getattr(proc, "returncode", 1) != 0:
        return 0, 0
    raw = getattr(proc, "stdout", b"") or b""
    data = cut.parse_json(raw if isinstance(raw, bytes) else str(raw).encode("utf-8"))
    streams = (data or {}).get("streams") or []
    if not streams or not isinstance(streams[0], dict):
        return 0, 0
    return _int_or_zero(streams[0].get("width")), _int_or_zero(streams[0].get("height"))


def quality_pixels(width, height):
    """화질 라벨에 쓸 짧은 쪽 픽셀(세로 영상 720x1280 -> 720)."""
    w, h = _int_or_zero(width), _int_or_zero(height)
    if w > 0 and h > 0:
        return min(w, h)
    return h or w


# ---------------------------------------------------------------- 아이폰 호환 H.264


def probe_codecs(path, runner=subprocess.run):
    """ffprobe 로 첫 비디오·오디오 스트림의 코덱·픽셀 포맷을 읽는다. 못 읽으면 None."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name,pix_fmt",
        "-of",
        "json",
        path,
    ]
    try:
        proc = runner(cmd, capture_output=True, timeout=60)
    except Exception:  # noqa: BLE001
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    raw = getattr(proc, "stdout", b"") or b""
    data = cut.parse_json(raw if isinstance(raw, bytes) else str(raw).encode("utf-8"))
    streams = (data or {}).get("streams") or []
    if not isinstance(streams, list):
        return None
    video = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), None)
    if not video or not video.get("codec_name"):
        return None
    return {
        "video": str(video.get("codec_name") or "").lower(),
        "pix_fmt": str(video.get("pix_fmt") or "").lower(),
        "audio": str((audio or {}).get("codec_name") or "").lower(),
        "has_audio": bool(audio),
    }


def mp4_has_faststart(path):
    """mp4 최상위 박스에서 moov 가 mdat 보다 앞에 있으면 True (이미 빨리 재생 가능).

    읽지 못하거나 박스를 해석하지 못하면 True — 괜히 다시 쓰지 않는다.
    """
    try:
        total = os.path.getsize(path)
        with open(path, "rb") as f:
            offset = 0
            while offset + 8 <= total:
                f.seek(offset)
                head = f.read(8)
                if len(head) < 8:
                    break
                size = int.from_bytes(head[:4], "big")
                box = head[4:8]
                if box == b"moov":
                    return True
                if box == b"mdat":
                    return False
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    size = int.from_bytes(ext, "big")
                elif size == 0:
                    break
                if size < 8:
                    break
                offset += size
    except OSError:
        return True
    return True


def build_h264_ffmpeg_command(src, dest, info):
    """아이폰에서 바로 재생되도록 h264(yuv420p) + aac(mp4 faststart)로 바꾸는 ffmpeg 명령.

    비디오가 이미 h264·yuv420p 면 재인코딩하지 않고 오디오만 바꿀 수 있게 copy 를 쓴다.
    """
    info = info or {}
    video_ok = info.get("video") == "h264" and info.get("pix_fmt") == "yuv420p"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src]
    if video_ok:
        cmd += ["-c:v", "copy"]
    else:
        cmd += ["-c:v", "libx264", "-preset", H264_PRESET, "-crf", str(H264_CRF), "-pix_fmt", H264_PIX_FMT]
    if info.get("has_audio"):
        if info.get("audio") == "aac":
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", AAC_BITRATE]
    cmd += ["-movflags", "+faststart", dest]
    return cmd


def ensure_iphone_h264(path, runner=subprocess.run):
    """내려받은 영상을 아이폰 재생 호환(h264 + yuv420p + aac)으로 맞춘다.

    · 이미 맞고 faststart 도 되어 있으면 그대로 둔다(action=kept)
    · 코덱은 맞는데 moov 가 뒤에 있으면 재인코딩 없이 faststart 재포장(action=remuxed)
    · 비디오는 맞는데 오디오만 다르면 비디오는 copy, 오디오만 aac 로(action=audio)
    · 비디오가 h264 가 아니거나 pix_fmt 가 yuv420p 가 아니면 libx264 로 변환(action=transcoded)
    · ffprobe 가 파일을 읽지 못하면 건드리지 않는다(action=probe_failed)
    · 변환이 실패하면 원본을 그대로 두고 action=failed
    """
    info = probe_codecs(path, runner=runner)
    if not info:
        return {"action": "probe_failed"}
    video_ok = info["video"] == "h264" and info["pix_fmt"] == "yuv420p"
    audio_ok = (not info["has_audio"]) or info["audio"] == "aac"
    result = {
        "video": info["video"],
        "pix_fmt": info["pix_fmt"],
        "audio": info["audio"],
    }
    if video_ok and audio_ok:
        if mp4_has_faststart(path):
            return {**result, "action": "kept"}
        return _run_h264_ffmpeg(path, {**info, "video": "h264", "pix_fmt": "yuv420p"}, runner=runner, remux_only=True, result=result)
    if video_ok and not audio_ok:
        return _run_h264_ffmpeg(path, info, runner=runner, result=result)
    return _run_h264_ffmpeg(path, info, runner=runner, result=result)


def _run_h264_ffmpeg(path, info, runner=subprocess.run, remux_only=False, result=None):
    result = dict(result or {"video": info.get("video"), "pix_fmt": info.get("pix_fmt"), "audio": info.get("audio")})
    tmp = path + ".h264.tmp.mp4"
    if remux_only:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", path, "-c", "copy", "-movflags", "+faststart", tmp]
    else:
        cmd = build_h264_ffmpeg_command(path, tmp, info)
    try:
        proc = runner(cmd, capture_output=True, timeout=3600)
        code = getattr(proc, "returncode", 1)
    except Exception as e:  # noqa: BLE001
        proc = None
        code = 1
        result["error"] = type(e).__name__
    if code == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
        os.replace(tmp, path)
        if remux_only:
            result["action"] = "remuxed"
        elif info.get("video") == "h264" and info.get("pix_fmt") == "yuv420p":
            result["action"] = "audio"
        else:
            result["action"] = "transcoded"
        return result
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except OSError:
        pass
    if remux_only:
        # faststart 재포장만 실패했으면 원본 그대로 둔다.
        result["action"] = "kept"
        result["faststart_failed"] = True
        return result
    result["action"] = "failed"
    try:
        _, err_text = _proc_text(proc) if proc is not None else ("", "")
        tail = " ".join([ln.strip() for ln in err_text.splitlines() if ln.strip()][-2:])
        if tail:
            result["error"] = tail[:200]
    except Exception:  # noqa: BLE001
        pass
    return result


def download_ytdlp(url, dest_dir, base_name, platform="", runner=subprocess.run, timeout=3600):
    """yt-dlp 로 1080p 이하 최고 화질 mp4 를 받아 (size, path, quality_height) 를 돌려준다."""
    template = os.path.join(dest_dir, base_name + ".%(ext)s")
    cmd = [
        sys.executable,
        "-m",
        YTDLP_MODULE,
        "--no-playlist",
        "--no-warnings",
        "--no-progress",
        "-f",
        YTDLP_FORMAT,
        "-S",
        YTDLP_SORT,
        "--merge-output-format",
        "mp4",
        "--remux-video",
        "mp4",
        "-o",
        template,
        "--print",
        "after_move:filepath",
        url,
    ]
    proc = _run_process(cmd, runner=runner, timeout=timeout)
    out_text, _ = _proc_text(proc)
    file_path = ""
    for line in reversed([ln.strip() for ln in out_text.splitlines() if ln.strip()]):
        if os.path.exists(line):
            file_path = line
            break
    if getattr(proc, "returncode", 1) != 0 or not file_path:
        candidates = []
        if os.path.isdir(dest_dir):
            for entry in sorted(os.listdir(dest_dir)):
                if entry.startswith(base_name + ".") and not entry.endswith((".part", ".ytdl", ".json")):
                    candidates.append(os.path.join(dest_dir, entry))
        if getattr(proc, "returncode", 1) == 0 and candidates:
            file_path = candidates[0]
        else:
            raise SaveVideoError(ytdlp_error_message(proc, platform))
    size = os.path.getsize(file_path)
    if size <= 0:
        raise SaveVideoError("내려받은 영상이 비어 있어요.")
    width, height = ffprobe_video_size(file_path)
    return size, file_path, quality_pixels(width, height)


# ---------------------------------------------------------------- 파일 이름·DM


def kst_date(created_at):
    """'Mon Dec 21 14:54:24 +0000 2026' 같은 시각 문자열 -> KST YYYY-MM-DD."""
    text = str(created_at or "").strip()
    dt = None
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST).strftime("%Y-%m-%d")


def tweet_snippet(text, max_len=MAX_SNIPPET):
    s = URL_RE.sub(" ", str(text or ""))
    s = re.sub(r"[\r\n\t]+", " ", s)
    s = re.sub(r'[\\/:*?"<>|]+', " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    if not s:
        return ""
    return s[:max_len].strip(" .")


def safe_name(value, max_len=140):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(value or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:max_len].strip(" .")


def _strip_mp4(name):
    base = safe_name(name)
    if base.lower().endswith(".mp4"):
        base = base[:-4].strip(" .")
    return base


def build_filenames(tweet, count, custom_name=""):
    """저장할 파일 이름 목록. 여러 개면 끝에 번호를 붙인다."""
    author = (tweet or {}).get("author") or {}
    screen_name = str(author.get("screen_name") or "").strip().lstrip("@")
    base = _strip_mp4(custom_name)
    if not base:
        date = kst_date((tweet or {}).get("created_at"))
        snippet = tweet_snippet((tweet or {}).get("text"))
        handle = f"@{screen_name}" if screen_name else "X"
        if snippet:
            base = f"{handle} {date} {snippet}"
        else:
            base = f"{handle} {date} {str((tweet or {}).get('id') or 'video')}"
    base = safe_name(base) or "video"
    names = []
    for i in range(max(1, int(count))):
        suffix = f" {i + 1}" if count > 1 else ""
        names.append(f"{base}{suffix}.mp4")
    return names


def build_chzzk_filename(clip, custom_name=""):
    base = _strip_mp4(custom_name)
    if not base:
        channel = safe_name((clip.get("ownerChannel") or {}).get("channelName") or "", 40)
        title = tweet_snippet(clip.get("contentTitle") or "", MAX_SNIPPET)
        parts = [p for p in ("치지직", channel, title) if p]
        if len(parts) == 1:
            parts.append(str(clip.get("contentId") or clip.get("clipUID") or "clip"))
        base = " ".join(parts)
    return f"{safe_name(base) or '치지직 클립'}.mp4"


def ytdlp_author_title(meta, platform):
    meta = meta if isinstance(meta, dict) else {}
    if platform == "youtube":
        author = str(meta.get("uploader") or meta.get("channel") or meta.get("uploader_id") or "").strip()
        title = str(meta.get("title") or "").strip()
        return author, title
    author = str(meta.get("uploader") or meta.get("channel") or "").strip()
    caption = str(meta.get("description") or meta.get("title") or "").strip()
    if caption.lower().startswith("video by "):
        caption = caption[9:].strip()
    return author, caption


def build_ytdlp_filename(meta, platform, target, custom_name="", author="", title=""):
    base = _strip_mp4(custom_name)
    if not base:
        clean_author = safe_name(author, 50)
        clean_title = tweet_snippet(title, MAX_SNIPPET)
        if platform == "youtube":
            parts = [clean_author, clean_title]
            fallback = f"YouTube {str((meta or {}).get('id') or target.get('id') or 'video')}"
        else:
            parts = ["인스타그램", clean_author or str(target.get("shortcode") or "reel"), clean_title]
            fallback = f"인스타그램 {str((meta or {}).get('id') or target.get('shortcode') or 'video')}"
        base = " ".join([p for p in parts if p]) or fallback
    return f"{safe_name(base) or platform}.mp4"


def normalize_folder_name(value, default=DEFAULT_FOLDER):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(value or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:60].strip(" .") or default or DEFAULT_FOLDER


def fmt_size(size):
    size = max(0, int(size or 0))
    if size >= 1024 ** 3:
        return f"{size / (1024 ** 3):.2f}GB"
    if size >= 1024 ** 2:
        return f"{size / (1024 ** 2):.1f}MB"
    if size >= 1024:
        return f"{size / 1024:.0f}KB"
    return f"{size}B"


def quality_label(source):
    height = int((source or {}).get("height") or 0)
    return f"{height}p" if height > 0 else ""


# ---------------------------------------------------------------- 다운로드


def download_file(url, dest_path, opener=urllib.request.urlopen, timeout=300, chunk_size=1024 * 1024):
    """mp4 를 조각내 내려받는다."""
    req = urllib.request.Request(url, headers={"User-Agent": cut.USER_AGENT, "Accept": "*/*"})
    try:
        res = opener(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise SaveVideoError(f"영상을 내려받지 못했어요 (http {e.code}).")
    except Exception as e:  # noqa: BLE001
        raise SaveVideoError(f"영상 주소에 연결하지 못했어요: {type(e).__name__}")
    total = 0
    try:
        status = int(getattr(res, "status", 200) or 200)
        if status != 200:
            raise SaveVideoError(f"영상을 내려받지 못했어요 (http {status}).")
        with open(dest_path, "wb") as f:
            while True:
                chunk = res.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                total += len(chunk)
    finally:
        close = getattr(res, "close", None)
        if callable(close):
            close()
    if total <= 0:
        raise SaveVideoError("내려받은 영상이 비어 있어요.")
    return total


def hls_to_mp4(url, dest_path, runner=subprocess.run):
    """m3u8 스트림을 mp4 로 합친다(재인코딩 없이 먼저 시도)."""
    base = ["ffmpeg", "-y", "-loglevel", "error", "-i", url]
    attempts = [
        base + ["-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", dest_path],
        base + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", dest_path],
    ]
    for cmd in attempts:
        try:
            proc = runner(cmd, capture_output=True)
        except Exception:  # noqa: BLE001
            continue
        if getattr(proc, "returncode", 1) == 0 and os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
            return dest_path
        try:
            if os.path.exists(dest_path):
                os.remove(dest_path)
        except OSError:
            pass
    raise SaveVideoError("HLS 영상을 mp4 로 변환하지 못했어요.")


def download_media(source, dest_path, downloader=download_file, runner=subprocess.run):
    if source.get("kind") == "mp4":
        return downloader(source["url"], dest_path)
    if source.get("kind") == "hls":
        hls_to_mp4(source["url"], dest_path, runner=runner)
        return os.path.getsize(dest_path)
    raise SaveVideoError("내려받을 영상 주소를 찾지 못했어요.")


# ---------------------------------------------------------------- 디스코드 DM


def build_dm_payload(info):
    """info: {platform, author, title, source_url, results:[{name, link, size, quality}], drive_email, folder_name, folder_link, failed}"""
    platform = normalize_platform_code(info.get("platform")) or DEFAULT_PLATFORM
    platform_info = PLATFORMS[platform]
    screen_name = str(info.get("screen_name") or "").strip().lstrip("@")
    author = str(info.get("author") or (f"@{screen_name}" if screen_name else "")).strip()
    title = str(info.get("title") or "").strip()
    source_url = str(info.get("source_url") or info.get("tweet_url") or "")
    results = info.get("results") or []
    failed = info.get("failed") or []
    folder_name = str(info.get("folder_name") or platform_info["folder"])
    folder_link = str(info.get("folder_link") or "")
    drive_email = str(info.get("drive_email") or "")

    lines = [f"**플랫폼** · {platform_info['label']}"]
    if source_url:
        if platform == "x":
            who = author or "X 게시물"
            lines.append(f"**게시물** · [{who}]({source_url})")
        else:
            label = " · ".join([p for p in (author, title) if p])
            lines.append(f"**원본** · [{label or '원본 링크'}]({source_url})")
    storage = f"**저장처** · `{drive_email}`" if drive_email else "**저장처**"
    if folder_link:
        lines.append(f"{storage} · [{folder_name} 폴더]({folder_link})")
    else:
        lines.append(f"{storage} · `{folder_name}`")
    lines.append("")
    for item in results:
        lines.append(f"• [{item['name']}]({item['link']})")
        meta = [item.get("quality") or "", fmt_size(item.get("size") or 0)]
        lines.append("  `" + " · ".join([m for m in meta if m]) + "`")
    if failed:
        lines.append("")
        for reason in failed:
            lines.append(f"❌ {reason}")

    if author:
        title_text = f"📥 영상저장 완료 · {author}" if platform == "x" else f"📥 영상저장 완료 · {platform_info['label']} · {author}"
    else:
        title_text = f"📥 영상저장 완료 · {platform_info['label']}"
    embed = {
        "title": title_text[:256],
        "url": results[0]["link"] if results and results[0].get("link") else source_url or None,
        "color": 0x5865F2 if not failed else 0xED4245,
        "description": "\n".join(lines)[:4000],
        "footer": {"text": "영상저장 · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def build_error_payload(source_url, reason, platform=DEFAULT_PLATFORM):
    code = normalize_platform_code(platform) or DEFAULT_PLATFORM
    label = PLATFORMS[code]["label"]
    return {
        "embeds": [
            {
                "title": f"❌ 영상저장 실패 · {label}",
                "url": source_url or None,
                "color": 0xED4245,
                "description": f"• {str(reason)[:1000]}",
                "footer": {"text": "영상저장 · chzzk-vod-worker"},
            }
        ],
        "allowed_mentions": {"parse": []},
    }


# ---------------------------------------------------------------- 실행


def run(
    env_obj=None,
    http=cut.http_request,
    token_getter=None,
    quota_getter=None,
    dm_sender=None,
    downloader=download_file,
    runner=subprocess.run,
):
    env_obj = env_obj if env_obj is not None else os.environ
    token_getter = token_getter or cut.google_access_token
    quota_getter = quota_getter or cut.drive_quota
    dm_sender = dm_sender or cut.send_dm

    raw_url = str(env_obj.get("URL") or "").strip()
    platform = resolve_platform(env_obj.get("PLATFORM"), raw_url)
    platform_info = PLATFORMS[platform]
    target = parse_platform_url(platform, raw_url)
    if not target:
        raise SaveVideoError(f"{platform_info['hint']} (링크를 찾지 못했어요)")
    custom_name = str(env_obj.get("FILE_NAME") or "").strip()
    folder_name = normalize_folder_name(env_obj.get("FOLDER"), default=platform_info["folder"])
    user_id = str(env_obj.get("DISCORD_USER_ID") or "").strip()
    bot_token = str(env_obj.get("DISCORD_BOT_TOKEN") or "").strip()
    dry_run = str(env_obj.get("DRY_RUN") or "").lower() in ("1", "true", "yes", "on")

    source_url = target["url"]
    author = ""
    title = ""
    items = []

    if platform == "x":
        tweet = fetch_tweet(target, http=http)
        videos = collect_videos(tweet)
        if not videos:
            raise SaveVideoError("게시물에 저장할 영상·GIF가 없어요.")
        author_info = tweet.get("author") or {}
        screen_name = str(author_info.get("screen_name") or target.get("username") or "").strip().lstrip("@")
        author = f"@{screen_name}" if screen_name else ""
        source_url = str(tweet.get("url") or target["url"])
        names = build_filenames(tweet, len(videos), custom_name=custom_name)
        items = [{"name": n, "source": v["source"]} for n, v in zip(names, videos)]
        log(f"게시물 {source_url} · 영상 {len(videos)}개 · {', '.join(names)}")
    elif platform == "chzzk":
        clip = fetch_chzzk_clip(target, http=http)
        playback = fetch_chzzk_playback(clip, http=http)
        source = pick_chzzk_source(playback)
        if not source:
            raise SaveVideoError("치지직 클립에서 내려받을 영상 스트림을 찾지 못했어요.")
        author = str((clip.get("ownerChannel") or {}).get("channelName") or "").strip()
        title = str(clip.get("contentTitle") or "").strip()
        name = build_chzzk_filename(clip, custom_name=custom_name)
        items = [{"name": name, "source": source}]
        log(f"클립 {source_url} · {title or name} · {name}")
    elif platform in ("youtube", "instagram"):
        meta = probe_ytdlp(source_url, platform=platform, runner=runner)
        author, title = ytdlp_author_title(meta, platform)
        source_url = str(meta.get("webpage_url") or source_url)
        name = build_ytdlp_filename(meta, platform, target, custom_name=custom_name, author=author, title=title)
        items = [{"name": name, "source": {"kind": "ytdlp", "url": source_url}}]
        log(f"{platform_info['label']} {source_url} · {title or name} · {name}")
    else:
        raise SaveVideoError(f"지원하지 않는 플랫폼이에요: {platform}")

    results = []
    failures = []
    h264_notes = []
    with tempfile.TemporaryDirectory(prefix=f"{platform}-video-") as workdir:
        downloaded = []
        for item in items:
            name = item["name"]
            source = item["source"]
            try:
                if source.get("kind") == "ytdlp":
                    base = name[:-4] if name.lower().endswith(".mp4") else name
                    size, actual_path, height = download_ytdlp(source["url"], workdir, base, platform=platform, runner=runner)
                    source = dict(source)
                    source["height"] = height
                    file_name = os.path.basename(actual_path)
                    file_path = actual_path
                else:
                    file_name = name
                    file_path = os.path.join(workdir, name)
                    size = download_media(source, file_path, downloader=downloader, runner=runner)
                note = {"name": file_name, **ensure_iphone_h264(file_path, runner=runner)}
                h264_notes.append(note)
                action = note.get("action")
                if action == "failed":
                    detail = f" ({note['error']})" if note.get("error") else ""
                    raise SaveVideoError(f"아이폰용 H.264로 변환하지 못했어요{detail}")
                if action in ("transcoded", "remuxed", "audio"):
                    size = os.path.getsize(file_path)
                    log(
                        f"아이폰 H.264 {action} · {file_name} · "
                        f"{note.get('video') or '?'}/{note.get('pix_fmt') or '?'}/{note.get('audio') or '없음'} · {fmt_size(size)}"
                    )
                downloaded.append((file_name, file_path, source, size))
                log(f"내려받음 {name} · {quality_label(source) or '화질 ?'} · {fmt_size(size)} ({source['kind']})")
            except SaveVideoError as e:
                failures.append(f"{name}: {e}")

        if dry_run:
            return {
                "ok": not failures,
                "dry_run": True,
                "platform": platform,
                "folder": folder_name,
                "downloaded": [
                    {"name": name, "size": size, "quality": quality_label(source), "kind": source["kind"]}
                    for name, _, source, size in downloaded
                ],
                "h264": h264_notes,
                "failures": failures,
            }
        if not downloaded:
            raise SaveVideoError("; ".join(failures) or "저장할 영상을 내려받지 못했어요.")

        total_bytes = sum(size for _, _, _, size in downloaded)
        try:
            account = cut.pick_drive_account(
                env_obj, total_bytes, http=http, token_getter=token_getter, quota_getter=quota_getter
            )
            log(f"드라이브 계정 {account['kind']} · {account['email']} · 남은 {account['quota']['free'] / (1024 ** 3):.2f}GB · 올릴 {fmt_size(total_bytes)}")
            folder_id = cut.ensure_folder(account["token"], name=folder_name, parent_id="root", http=http)
        except cut.CutError as e:
            raise SaveVideoError(str(e))
        folder_link = DRIVE_FOLDER_URL.format(folder_id=folder_id)
        log(f"저장 폴더: {folder_name} ({folder_link})")

        for name, path, source, size in downloaded:
            try:
                uploaded = cut.upload_file_resumable(account["token"], path, name, folder_id=folder_id, http=http)
                results.append(
                    {
                        "name": uploaded["name"],
                        "link": uploaded["webViewLink"],
                        "size": uploaded.get("size") or size,
                        "quality": quality_label(source),
                    }
                )
                log(f"업로드 완료 {uploaded['name']} → {uploaded['webViewLink']}")
            except cut.CutError as e:
                failures.append(f"{name}: {e}")

    sent = False
    if results or failures:
        payload = build_dm_payload(
            {
                "platform": platform,
                "author": author,
                "title": title,
                "source_url": source_url,
                "results": results,
                "drive_email": account["email"] if results else "",
                "folder_name": folder_name,
                "folder_link": folder_link if results else "",
                "failed": failures,
            }
        )
        sent = dm_sender(bot_token, user_id, payload)
        log(f"디스코드 DM {'보냄' if sent else '실패'}")
    return {
        "ok": not failures,
        "platform": platform,
        "uploaded": len(results),
        "failures": failures,
        "dm_sent": sent,
        "folder_id": folder_id,
        "folder_link": folder_link,
        "results": results,
        "h264": h264_notes,
    }


def _error_payload_from_env(reason):
    raw_url = env("URL")
    platform = normalize_platform_code(env("PLATFORM")) or detect_platform(raw_url) or DEFAULT_PLATFORM
    target = parse_platform_url(platform, raw_url)
    return build_error_payload(target["url"] if target else raw_url, reason, platform=platform)


def main():
    try:
        out = run()
        log("끝: " + json.dumps({k: v for k, v in out.items() if k != "results"}, ensure_ascii=False))
        return 0 if out.get("ok") else 1
    except (SaveVideoError, cut.CutError) as e:
        log("실패: " + str(e))
        token = env("DISCORD_BOT_TOKEN")
        user_id = env("DISCORD_USER_ID")
        if token and user_id:
            cut.send_dm(token, user_id, _error_payload_from_env(str(e)))
        return 1
    except Exception as e:  # noqa: BLE001
        log(f"예상 밖 오류: {type(e).__name__}: {e}")
        token = env("DISCORD_BOT_TOKEN")
        user_id = env("DISCORD_USER_ID")
        if token and user_id:
            cut.send_dm(token, user_id, _error_payload_from_env(f"예상 밖 오류: {e}"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
