#!/usr/bin/env python3
"""치지직 다시보기에서 구간(마지막 10분 · 클립)을 잘라 구글 드라이브에 올리고 디스코드 DM으로 알린다.

같은 구간의 리플레이 채팅도 내려받아 같은 멤버·날짜 폴더(치지직 방종녹화 / 멤버 / YYYY-MM-DD)에
`<영상 파일명>_채팅.txt` 로 함께 저장한다.
(채팅 API 실패·0건·업로드 실패는 경고 로그만 남기고 영상 mp4 저장을 막지 않는다.)

GitHub Actions `.github/workflows/cut.yml` (workflow_dispatch) 에서 돈다.

입력 (환경변수)
  VIDEO_NO            치지직 영상 번호 (숫자)
  VIDEO_TITLE         다시보기 제목 (알림 표시용)
  MEMBER_ID/NAME      멤버 id·이름
  BROADCAST_DATE      KST 날짜 YYYY-MM-DD
  JOBS_JSON           [{"kind":"last10"|"clip","start":초,"duration":초,"pointTime"?:"HH:MM:SS","label"?:"..."}]
                      center 클립은 {"kind":"clip","mode":"center","pointTime":"HH:MM:SS"|"pointSec":초,
                      "beforeSec":초,"afterSec":초,"durationSec":초} — 시점 앞뒤 반반으로 자른다.
  DISCORD_USER_ID     결과를 DM으로 받을 디스코드 사용자 ID
  DISCORD_BOT_TOKEN   개인 봇(panda) 토큰
  GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
  GOOGLE_DRIVE_REFRESH_TOKEN          기본 드라이브(yongjiarc@gmail.com)
  GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP   예비 드라이브(tabilove.0907.bboong@gmail.com)
  DRY_RUN=1           추출만 하고 업로드·DM 은 하지 않음
  PLAYBACK_WAIT_SECONDS       재생 정보가 아직 없을 때 기다리며 다시 확인할 최대 시간(초, 기본 600)
  LIVE_REWIND_WAIT_SECONDS    라이브 되감기 HLS 가 아직 안 열릴 때 다시보기 인코딩(inKey) 전환을 기다리는 최대 시간(초, 기본 1200)
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

CHZZK_API = "https://api.chzzk.naver.com"
NAVER_PLAYBACK = "https://apis.naver.com/neonplayer/vodplay/v2/playback/{video_id}?key={in_key}"
DISCORD_API = "https://discord.com/api/v10"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_FOLDER_NAME = "치지직 방종녹화"
KST = timezone(timedelta(hours=9))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
UPLOAD_CHUNK = 8 * 1024 * 1024
QUOTA_MARGIN = 200 * 1024 * 1024
MAX_JOBS = 12
PLAYBACK_POLL_SECONDS = 15
DEFAULT_PLAYBACK_WAIT = 600
DEFAULT_LIVE_REWIND_WAIT = 1200
LIVE_REWIND_RETRY_ROUNDS = 2
LIVE_REWIND_RETRY_WAIT = 300
CHAT_PAGE_LIMIT = 200
CHAT_TIME_BUDGET = 40.0
CHAT_PAGE_TIMEOUT = 15
CHAT_SYSTEM_TYPE = 30


class CutError(Exception):
    pass


class PlaybackNotReady(CutError):
    """방종 직후 인코딩이 끝나지 않아 재생 정보가 아직 없을 때."""


def env(name, default=""):
    return str(os.environ.get(name) or default).strip()


def parse_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def log(msg):
    print("[cut] " + str(msg), flush=True)


def mask(value):
    if value:
        print("::add-mask::" + str(value), flush=True)


def http_request(url, method="GET", headers=None, data=None, timeout=120):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, res.read(), dict(res.headers or {})
    except urllib.error.HTTPError as e:
        try:
            body = e.read() or b""
        except Exception:
            body = b""
        return e.code, body, dict(e.headers or {})
    except Exception as e:  # noqa: BLE001
        log(f"http error: {type(e).__name__}: {e}")
        return 0, b"", {}


def parse_json(body):
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return None


def fmt_ts(seconds):
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def fmt_duration(seconds):
    seconds = max(0, int(seconds or 0))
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


def vod_url(video_no):
    return f"https://chzzk.naver.com/video/{video_no}"


# ---------------------------------------------------------------- 치지직


def fetch_video_meta(video_no):
    for version in ("v3", "v2", "v1"):
        status, body, _ = http_request(
            f"{CHZZK_API}/service/{version}/videos/{video_no}",
            headers={"User-Agent": USER_AGENT, "Referer": "https://chzzk.naver.com/", "Accept": "application/json"},
            timeout=30,
        )
        data = parse_json(body)
        if status == 200 and isinstance(data, dict) and isinstance(data.get("content"), dict):
            return data["content"]
        if status == 404:
            break
    raise CutError(f"치지직에서 다시보기 {video_no} 정보를 불러오지 못했어요.")


def live_rewind_playback(meta):
    """방종 직후(vodStatus UPLOAD · playbackType LIVE_REWIND)에는 inKey 대신
    liveRewindPlaybackJson 의 HLS(라이브 되감기)로 바로 재생할 수 있다.
    neonplayer playback 과 같은 모양(period/adaptationSet/representation)으로 바꿔 돌려준다."""
    raw = meta.get("liveRewindPlaybackJson")
    if not raw:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    reps = []
    for media in data.get("media") or []:
        if not isinstance(media, dict):
            continue
        if str(media.get("protocol") or "").upper() != "HLS":
            continue
        path = str(media.get("path") or "").strip()
        if not path:
            continue
        height = 0
        for track in media.get("encodingTrack") or []:
            if not isinstance(track, dict):
                continue
            height = max(height, parse_int(track.get("videoHeight"), 0))
        reps.append(
            {
                "height": height,
                "otherAttributes": {"m3u": path},
                "any": [{"kind": "qualityId", "value": f"{height}P" if height else ""}],
            }
        )
    if not reps:
        return None
    reps.sort(key=lambda r: -parse_int(r.get("height"), 0))
    return {"period": [{"adaptationSet": [{"mimeType": "video/mp2t", "representation": reps}]}], "liveRewind": True}


def fetch_playback(meta):
    video_id = str(meta.get("videoId") or "").strip()
    in_key = str(meta.get("inKey") or "").strip()
    if video_id and in_key:
        status, body, _ = http_request(
            NAVER_PLAYBACK.format(video_id=video_id, in_key=in_key),
            headers={"User-Agent": USER_AGENT, "Referer": "https://chzzk.naver.com/"},
            timeout=30,
        )
        if status != 200:
            raise CutError("다시보기 재생 정보를 불러오지 못했어요.")
        data = parse_json(body)
        if not isinstance(data, dict):
            raise CutError("다시보기 재생 정보 형식이 달라요.")
        return data
    fallback = live_rewind_playback(meta)
    if fallback:
        return fallback
    raise PlaybackNotReady("다시보기 재생 정보가 없어요.")


def _quality_height(rep, quality=""):
    m = re.match(r"(\d+)P", quality or "")
    if m:
        return int(m.group(1))
    for key in ("height", "width"):
        try:
            n = int(rep.get(key) or 0)
            if n:
                return n
        except (TypeError, ValueError):
            pass
    return 0


def pick_video_sources(playback):
    """화질 높은 순으로 영상 소스 후보. 같은 화질이면 오디오도 들어 있는 progressive mp4 를 먼저."""
    mp4, hls = [], []
    for period in playback.get("period") or []:
        for adaptation in period.get("adaptationSet") or []:
            mime = str(adaptation.get("mimeType") or "")
            if not mime.startswith("video/"):
                continue
            for rep in adaptation.get("representation") or []:
                attrs = rep.get("otherAttributes") or {}
                quality = ""
                for item in rep.get("any") or []:
                    if isinstance(item, dict) and item.get("kind") == "qualityId":
                        quality = str(item.get("value") or "")
                height = _quality_height(rep, quality)
                base = (rep.get("baseURL") or [{}])[0].get("value") or ""
                m3u = attrs.get("m3u") or ""
                if mime == "video/mp4" and base:
                    mp4.append({"kind": "mp4", "url": base, "height": height, "quality": quality})
                elif m3u:
                    hls.append({"kind": "hls", "url": m3u, "height": height, "quality": quality})
    seen, out = set(), []
    for item in mp4 + hls:
        if not item["url"] or item["url"] in seen:
            continue
        seen.add(item["url"])
        out.append(item)
    # 높은 화질 먼저, 같은 화질이면 mp4 먼저
    out.sort(key=lambda x: (-x["height"], 0 if x["kind"] == "mp4" else 1))
    return out


def pick_master_variant(text, url):
    """마스터 m3u8 이면 가장 높은 화질(RESOLUTION·BANDWIDTH) 변형의 주소를 돌려준다. 미디어 목록이면 None."""
    lines = [line.strip() for line in text.splitlines()]
    base = url.split("?", 1)[0]
    best_key, best_url = None, None
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        uri = ""
        for nxt in lines[i + 1:]:
            if not nxt:
                continue
            if nxt.startswith("#"):
                break
            uri = nxt
            break
        if not uri:
            continue
        res = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        band = re.search(r"BANDWIDTH=(\d+)", line)
        key = (
            int(res.group(2)) if res else 0,
            int(res.group(1)) if res else 0,
            int(band.group(1)) if band else 0,
        )
        if best_key is None or key > best_key:
            best_key, best_url = key, urllib.parse.urljoin(base, uri)
    return best_url


def _hls_headers():
    return {"User-Agent": USER_AGENT, "Referer": "https://chzzk.naver.com/"}


def playlist_has_media(text):
    """재생 목록에 실제로 읽을 줄(세그먼트 또는 변형 목록 주소)이 하나 이상 있는지."""
    return any(line.strip() and not line.strip().startswith("#") for line in str(text or "").splitlines())


def check_hls_playlist(url, http=http_request):
    """라이브 되감기 HLS 주소가 지금 실제로 내려오는지 미리 확인한다.

    마스터 목록 200 → 가장 높은 화질의 변형 목록 200 → 세그먼트 줄 1개 이상.
    라이브가 막 끝난 직후 CDN 이 403·빈 목록을 돌려주는 동안에는 (False, 이유) 를 돌려준다.
    """
    status, body, _ = http(url, headers=_hls_headers(), timeout=30)
    if status != 200:
        return False, f"재생 목록 http {status}"
    text = body.decode("utf-8", "replace")
    if "#EXTM3U" not in text:
        return False, "재생 목록 형식이 아니에요"
    variant = pick_master_variant(text, url)
    if variant:
        status, body, _ = http(variant, headers=_hls_headers(), timeout=30)
        if status != 200:
            return False, f"화질 목록 http {status}"
        text = body.decode("utf-8", "replace")
        if "#EXTM3U" not in text:
            return False, "화질 목록 형식이 아니에요"
    if not playlist_has_media(text):
        return False, "재생 목록이 비어 있어요"
    return True, ""


def rewrite_playlist(url, dest_path, http=http_request, _depth=0):
    """HLS m3u8 의 상대 경로를 절대 주소로 바꿔 로컬 파일로 저장한다(서명 query 유지).
    마스터 목록이면 가장 높은 화질의 변형 목록을 골라 다시 쓴다."""
    status, body, _ = http(url, headers=_hls_headers(), timeout=30)
    if status != 200:
        raise CutError(f"HLS 재생 목록을 불러오지 못했어요 (http {status}).")
    text = body.decode("utf-8", "replace")
    if "#EXTM3U" not in text:
        raise CutError("HLS 재생 목록 형식이 아니에요.")
    if _depth < 2:
        variant = pick_master_variant(text, url)
        if variant:
            rewrite_playlist(variant, dest_path, http=http, _depth=_depth + 1)
            return
    base = url.split("?", 1)[0]
    query = url.split("?", 1)[1] if "?" in url else ""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            if 'URI="' in s:
                def repl(match):
                    full = urllib.parse.urljoin(base, match.group(1))
                    if query and "?" not in full:
                        full += "?" + query
                    return 'URI="' + full + '"'

                s = re.sub(r'URI="([^"]+)"', repl, s)
            out.append(s)
        else:
            full = urllib.parse.urljoin(base, s)
            if query and "?" not in full:
                full += "?" + query
            out.append(full)
    if not playlist_has_media("\n".join(out)):
        raise CutError("HLS 재생 목록이 비어 있어요.")
    if any(line.startswith("#EXT-X-STREAM-INF") for line in out):
        raise CutError("HLS 재생 목록에서 화질 목록을 찾지 못했어요.")
    with open(dest_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


_HLS_EXTENSION_PICKY_OPT = None


def hls_extension_picky_option():
    """ffmpeg 8+ 의 hls demuxer 는 extension_picky(기본 켜짐)로 세그먼트 확장자를 까다롭게 본다.

    라이브 되감기 세그먼트는 `.m4v`(fMP4)인데 ffmpeg 8.0.1 의 mov 확장자 목록에는 m4v 가 없어
    `Extension ... mismatches allowed extensions` → Invalid data found(code 183) 로 거절됐다
    (9.x 에서 mov 목록에 m4v 가 추가돼 고침). 이 옵션이 있는 ffmpeg 일 때만 입력 옵션으로 끈다.
    """
    global _HLS_EXTENSION_PICKY_OPT
    if _HLS_EXTENSION_PICKY_OPT is None:
        try:
            proc = subprocess.run(
                ["ffmpeg", "-hide_banner", "-h", "demuxer=hls"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
            )
            _HLS_EXTENSION_PICKY_OPT = b"extension_picky" in (proc.stdout or b"")
        except Exception:  # noqa: BLE001
            _HLS_EXTENSION_PICKY_OPT = False
    return ["-extension_picky", "0"] if _HLS_EXTENSION_PICKY_OPT else []


def ffmpeg_command(source, start, duration, out_path, playlist_path=None):
    common = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if source["kind"] == "mp4":
        headers = "Referer: https://chzzk.naver.com/\r\nUser-Agent: " + USER_AGENT + "\r\n"
        inp = ["-headers", headers, "-ss", str(int(start)), "-t", str(int(duration)), "-i", source["url"]]
    else:
        inp = (
            hls_extension_picky_option()
            + ["-protocol_whitelist", "file,http,https,tcp,tls,crypto", "-ss", str(int(start)), "-t", str(int(duration)), "-i", playlist_path]
        )
    return common + inp + ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", "-y", out_path]


def extract_job(meta, job, workdir, sources=None, playback=None, runner=subprocess.run, http=http_request):
    """한 작업(구간)을 mp4 로 추출해 파일 경로를 돌려준다. 높은 화질 소스부터 시도."""
    if sources is None:
        if playback is None:
            playback = fetch_playback(meta)
        sources = pick_video_sources(playback)
    if not sources:
        raise CutError("다시보기 영상 스트림을 찾지 못했어요.")
    start = int(job.get("start") or 0)
    duration = int(job.get("duration") or 0)
    out_path = os.path.join(workdir, job["filename"])
    last_error = CutError("영상을 추출하지 못했어요.")
    for idx, source in enumerate(sources[:4]):
        playlist_path = None
        if source["kind"] == "hls":
            playlist_path = os.path.join(workdir, f"source_{idx}.m3u8")
            try:
                rewrite_playlist(source["url"], playlist_path, http=http)
            except CutError as e:
                last_error = e
                continue
        cmd = ffmpeg_command(source, start, duration, out_path, playlist_path)
        try:
            proc = runner(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=max(600, int(duration * 3)))
        except subprocess.TimeoutExpired:
            last_error = CutError("영상 추출 시간이 너무 오래 걸려요.")
            continue
        except FileNotFoundError as e:
            raise CutError("ffmpeg 이 없어요.") from e
        if os.path.exists(out_path) and os.path.getsize(out_path) > 1000 and (proc.returncode == 0 or proc.returncode is None):
            log(f"추출 완료 {job['filename']} · {source['height']}p {source['kind']} · {os.path.getsize(out_path)}바이트")
            return out_path, source
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        stderr_tail = ""
        try:
            err_lines = [
                line.strip()
                for line in (proc.stderr or b"").decode("utf-8", "replace").splitlines()
                if line.strip()
            ]
            important = [
                line
                for line in err_lines
                if any(word in line for word in ("Error when loading", "mismatch", "allowed", "Unable", "Invalid", "Protocol"))
            ]
            stderr_tail = " / ".join((important or err_lines)[:4])[:400]
        except Exception:  # noqa: BLE001
            stderr_tail = ""
        if stderr_tail:
            log(f"ffmpeg 오류 · {job['filename']} · {source['kind']} {source['height']}p — {stderr_tail}")
        last_error = CutError(f"ffmpeg 실패 (code {getattr(proc, 'returncode', '?')})" + (f": {stderr_tail[:200]}" if stderr_tail else ""))
    raise last_error


# ---------------------------------------------------------------- 작업·파일 이름


def _job_int(item, *names):
    for name in names:
        value = item.get(name)
        if value is None or value == "":
            continue
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None
    return None


def parse_timestamp(text):
    """"HH:MM:SS" / "MM:SS" / 초 숫자 -> 초. 못 읽으면 None."""
    s = str(text or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d+", s):
        return int(s)
    parts = s.split(":")
    if not (1 <= len(parts) <= 3) or not all(re.fullmatch(r"\d+", part or "") for part in parts):
        return None
    sec = 0
    for part in parts:
        sec = sec * 60 + int(part)
    return sec


def parse_jobs(raw, video_duration=0):
    """JOBS_JSON 을 검사·보정해 [{kind,start,duration,pointTime?,label?}] 로 돌려준다.

    mode 가 center 거나 beforeSec/afterSec(스네이크 포함) 이 있으면
    point(시점) 기준 앞뒤 반반 구간으로 계산해 start/duration 을 채운다.
    영상 끝을 넘겨도 [0, video_duration] 안으로 잘라 정상 구간만 추출한다.
    """
    try:
        jobs = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as e:
        raise CutError("JOBS_JSON 형식이 잘못됐어요.") from e
    if not isinstance(jobs, list) or not jobs:
        raise CutError("추출할 구간이 비어 있어요.")
    out = []
    for item in jobs[:MAX_JOBS]:
        if not isinstance(item, dict):
            continue
        kind = "clip" if str(item.get("kind") or "").lower() == "clip" else "last10"
        try:
            start = max(0, int(item.get("start") or 0))
            duration = int(item.get("duration") or 0)
        except (TypeError, ValueError):
            continue
        point = str(item.get("pointTime") or "").strip()
        label = str(item.get("label") or "").strip()

        mode_raw = str(item.get("mode") or "").strip().lower()
        before_sec = _job_int(item, "beforeSec", "before_sec")
        after_sec = _job_int(item, "afterSec", "after_sec")
        dur_sec = _job_int(item, "durationSec", "duration_sec")
        point_sec = _job_int(item, "pointSec", "point_sec")
        if point_sec is None:
            point_sec = parse_timestamp(point)
        is_center = kind == "clip" and (
            mode_raw == "center"
            or item.get("beforeSec") is not None
            or item.get("before_sec") is not None
            or item.get("afterSec") is not None
            or item.get("after_sec") is not None
        )

        if is_center and point_sec is not None and point_sec >= 0:
            total = dur_sec if dur_sec and dur_sec > 0 else (max(0, before_sec or 0) + max(0, after_sec or 0))
            if total <= 0:
                total = 120
            if before_sec is None or before_sec < 0:
                before_sec = total // 2
            if after_sec is None or after_sec < 0:
                after_sec = total - before_sec
            start = max(0, point_sec - before_sec)
            end = point_sec + after_sec
            if video_duration and video_duration > 0:
                if start >= video_duration:
                    continue
                end = min(int(video_duration), end)
            duration = end - start
            if duration < 1:
                continue
            job = {
                "kind": "clip",
                "start": start,
                "duration": duration,
                "mode": "center",
                "pointSec": point_sec,
                "pointTime": point[:32] or fmt_ts(point_sec),
                "beforeSec": before_sec,
                "afterSec": after_sec,
                "durationSec": before_sec + after_sec,
            }
            if label:
                job["label"] = label[:120]
            out.append(job)
            continue

        if video_duration and video_duration > 0:
            if start >= video_duration:
                continue
            duration = min(duration, int(video_duration) - start)
        if duration < 1:
            continue
        job = {"kind": kind, "start": start, "duration": duration}
        if point:
            job["pointTime"] = point
        if label:
            job["label"] = label[:120]
        out.append(job)
    if not out:
        raise CutError("유효한 추출 구간이 없어요.")
    return out


def safe_filename_part(value, max_len=80):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(value or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:max_len].strip() or "clip"


def job_filename(member_name, broadcast_date, job):
    start = int(job["start"])
    end = start + int(job["duration"])
    range_text = f"{fmt_ts(start).replace(':', '-')}~{fmt_ts(end).replace(':', '-')}"
    if job.get("kind") == "last10":
        tag = f"마지막10분 {range_text}"
    elif job.get("mode") == "center":
        tag = f"클립 {fmt_duration(job['duration'])} {range_text}"
    else:
        tag = f"클립 {range_text}"
    base = safe_filename_part(f"{member_name or '방송'} {broadcast_date or ''} {tag}")
    return base + ".mp4"


def job_range_text(job):
    start = int(job["start"])
    end = start + int(job["duration"])
    if job.get("kind") == "last10":
        return f"{fmt_ts(start)} ~ {fmt_ts(end)} (마지막 {fmt_duration(job['duration'])})"
    if job.get("mode") == "center":
        point_sec = job.get("pointSec")
        point = int(point_sec) if point_sec is not None else (parse_timestamp(job.get("pointTime")) or end)
        before = max(0, point - start)
        after = max(0, end - point)
        return (
            f"{fmt_ts(start)} ~ {fmt_ts(end)} ({fmt_ts(point)} 기준 앞 {fmt_duration(before)} + 뒤 {fmt_duration(after)} · 총 {fmt_duration(job['duration'])})"
        )
    point = job.get("pointTime") or fmt_ts(end)
    return f"{fmt_ts(start)} ~ {fmt_ts(end)} ({point} 기준 직전 {job['duration']}초)"


# ---------------------------------------------------------------- 다시보기 채팅


def _chat_json_object(raw):
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(str(raw or ""))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def parse_replay_chat(raw):
    """다시보기 채팅 한 항목 -> {sec, nick, text, pay, kind} 또는 None.

    messageTypeCode 1 = 일반 채팅, 10 = 치즈 후원(payAmount > 0).
    구독 알림(11·12), 시스템 메시지(30), 빈 내용·비공개 상태는 건너린다.
    """
    if not isinstance(raw, dict):
        return None
    t_ms = raw.get("playerMessageTime")
    if not isinstance(t_ms, (int, float)) or t_ms < 0:
        return None
    status = str(raw.get("messageStatusType") or "").upper()
    if status and status != "NORMAL":
        return None
    code = parse_int(raw.get("messageTypeCode"), 1)
    extras = _chat_json_object(raw.get("extras"))
    profile = _chat_json_object(raw.get("profile"))
    content = " ".join(str(raw.get("content") or "").split())
    if code == 10:
        pay = parse_int(extras.get("payAmount"), 0)
        if pay <= 0:
            return None
        if str(extras.get("donationType") or "").upper() == "MISSION" and extras.get("success") is False:
            return None
        nick = " ".join(str(profile.get("nickname") or extras.get("nickname") or "").split()) or "익명"
        return {"sec": float(t_ms) / 1000.0, "nick": nick, "text": content or "후원", "pay": pay, "kind": "donation"}
    if code != 1:
        return None
    if not content:
        return None
    nick = " ".join(str(profile.get("nickname") or "").split())
    if not nick:
        return None
    return {"sec": float(t_ms) / 1000.0, "nick": nick, "text": content, "pay": 0, "kind": "chat"}


def fetch_replay_chats(
    video_no,
    start_sec,
    end_sec,
    *,
    http=http_request,
    deadline_seconds=CHAT_TIME_BUDGET,
    max_pages=CHAT_PAGE_LIMIT,
    sleep=time.sleep,
):
    """[start_sec, end_sec) 구간의 치지직 다시보기 리플레이 채팅을 모은다.

    GET /service/v1/videos/{video_no}/chats?playerMessageTime={ms} 를
    nextPlayerMessageTime 으로 페이징하며, 시간 예산(기본 40초)과 페이지 상한을 넘기면 멈춘다.
    실패해도 예외를 던지지 않고 지금까지 모은 메시지와 error 를 돌려준다.
    """
    start_ms = max(0, int(round(float(start_sec) * 1000)))
    end_ms = max(start_ms + 1000, int(round(float(end_sec) * 1000)))
    cursor = start_ms
    deadline = time.monotonic() + max(1.0, float(deadline_seconds))
    seen = set()
    messages = []
    pages = 0
    error = ""
    headers = {"User-Agent": USER_AGENT, "Referer": "https://chzzk.naver.com/", "Accept": "application/json"}
    while pages < max_pages:
        if time.monotonic() >= deadline:
            error = "채팅 조회 시간 초과"
            break
        url = f"{CHZZK_API}/service/v1/videos/{video_no}/chats?playerMessageTime={cursor}"
        try:
            status, body, _ = http(url, headers=headers, timeout=CHAT_PAGE_TIMEOUT)
        except Exception as e:  # noqa: BLE001
            status, body = 0, b""
            error = f"채팅 요청 오류: {type(e).__name__}"
        if status != 200:
            if not error:
                error = f"채팅 API 오류 (http {status})"
            break
        data = parse_json(body)
        content = data.get("content") if isinstance(data, dict) else None
        if not isinstance(content, dict):
            error = "채팅 응답 형식이 달라요."
            break
        pages += 1
        batch = (content.get("previousVideoChats") or []) + (content.get("videoChats") or [])
        if not batch:
            break
        for raw in batch:
            if not isinstance(raw, dict):
                continue
            t_ms = raw.get("playerMessageTime")
            if isinstance(t_ms, (int, float)) and (t_ms < start_ms or t_ms >= end_ms):
                continue
            msg = parse_replay_chat(raw)
            if not msg:
                continue
            key = (
                raw.get("userIdHash"),
                raw.get("messageTime"),
                raw.get("playerMessageTime"),
                raw.get("messageTypeCode"),
                raw.get("content"),
            )
            if key in seen:
                continue
            seen.add(key)
            messages.append(msg)
        nxt = content.get("nextPlayerMessageTime")
        if not isinstance(nxt, (int, float)) or nxt <= cursor:
            break
        if nxt >= end_ms:
            break
        cursor = int(nxt)
        try:
            sleep(0.02)
        except Exception:  # noqa: BLE001
            pass
    else:
        error = error or "채팅 페이지 상한 초과"
    messages.sort(key=lambda m: (m["sec"], m["text"]))
    return {"messages": messages, "pages": pages, "error": error}


def chat_text_filename(video_filename):
    stem, _ = os.path.splitext(str(video_filename or "clip.mp4"))
    return f"{stem or 'clip'}_채팅.txt"


def build_chat_text(video_no, video_title, job, chat):
    messages = (chat or {}).get("messages") or []
    chats = sum(1 for m in messages if m.get("kind") != "donation")
    donations = sum(1 for m in messages if m.get("kind") == "donation")
    lines = [
        "치지직 다시보기 채팅 기록",
        f"방송: {video_title or '제목 없음'}",
        f"영상: {vod_url(video_no)}",
        f"구간: {job_range_text(job)}",
        f"메시지: {len(messages)}개" + (f" (일반 {chats} · 후원 {donations})" if donations else ""),
    ]
    error = str((chat or {}).get("error") or "")
    if error:
        lines.append(f"참고: {error} — 여기까지 모은 채팅만 저장했어요.")
    lines.append("-" * 40)
    for msg in messages:
        text = " ".join(str(msg.get("text") or "").split())
        nick = " ".join(str(msg.get("nick") or "").split()) or "익명"
        line = f"[{fmt_ts(int(msg.get('sec') or 0))}] {nick}: {text}"
        pay = parse_int(msg.get("pay"), 0)
        if pay > 0:
            line += f" [후원 {pay:,}원]"
        lines.append(line)
    return "\n".join(lines) + "\n"


def upload_text_file(access_token, name, content, folder_id=None, http=http_request):
    """작은 텍스트 파일을 Drive multipart 업로드로 올린다. {id,name,webViewLink,size} 반환."""
    boundary = "chzzkchatboundary7e3a"
    data = str(content or "").encode("utf-8")
    metadata = {"name": name}
    if folder_id:
        metadata["parents"] = [folder_id]
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8")
        + json.dumps(metadata, ensure_ascii=False).encode("utf-8")
        + f"\r\n--{boundary}\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n".encode("utf-8")
        + data
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    status, resp_body, _ = http(
        f"{DRIVE_UPLOAD_API}?uploadType=multipart&fields=id,name,webViewLink,size",
        method="POST",
        headers={
            "Authorization": "Bearer " + access_token,
            "Content-Type": f"multipart/related; boundary={boundary}",
            "Accept": "application/json",
        },
        data=body,
        timeout=60,
    )
    parsed = parse_json(resp_body) or {}
    if status in (200, 201) and isinstance(parsed, dict) and parsed.get("id"):
        fid = str(parsed["id"])
        return {
            "id": fid,
            "name": str(parsed.get("name") or name),
            "webViewLink": str(parsed.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view"),
            "size": len(data),
        }
    raise CutError(f"채팅 파일 업로드 실패 (http {status}).")


def save_job_chat(video_no, video_title, job, access_token, folder_id, workdir, *, http=http_request, chat_fetcher=fetch_replay_chats, uploader=upload_text_file):
    """한 구간의 리플레이 채팅을 txt 로 만들어 같은 폴더에 올린다. 실패해도 예외를 던지지 않는다."""
    start = int(job.get("start") or 0)
    end = start + int(job.get("duration") or 0)
    try:
        chat = chat_fetcher(str(video_no), start, end, http=http)
    except Exception as e:  # noqa: BLE001
        log(f"경고: 채팅을 불러오지 못했어요 ({job.get('filename', '')}) — {type(e).__name__}: {e} (영상 저장은 계속)")
        return {"saved": False, "count": 0, "error": f"{type(e).__name__}: {e}"}
    messages = (chat or {}).get("messages") or []
    error = str((chat or {}).get("error") or "")
    if not messages:
        if error:
            log(f"경고: 채팅을 불러오지 못했어요 ({job.get('filename', '')}) — {error} (영상 저장은 계속)")
        else:
            log(f"채팅 0건 — {job.get('filename', '')} (txt 생략)")
        return {"saved": False, "count": 0, "error": error}
    text = build_chat_text(str(video_no), video_title, job, chat)
    name = chat_text_filename(job.get("filename"))
    try:
        with open(os.path.join(workdir, name), "w", encoding="utf-8") as f:
            f.write(text)
        uploaded = uploader(access_token, name, text, folder_id=folder_id, http=http)
    except Exception as e:  # noqa: BLE001
        log(f"경고: 채팅 txt 업로드 실패 ({name}) — {type(e).__name__}: {e} (영상 저장은 계속)")
        return {"saved": False, "count": len(messages), "error": f"{type(e).__name__}: {e}"}
    log(f"채팅 저장 완료 {name} → {uploaded['webViewLink']} ({len(messages)}개)")
    if error:
        log(f"참고: 채팅이 일부만 모였을 수 있어요 ({name}) — {error}")
    return {"saved": True, "count": len(messages), "name": name, "link": uploaded["webViewLink"]}


# ---------------------------------------------------------------- 구글 드라이브


def google_access_token(client_id, client_secret, refresh_token, http=http_request):
    if not client_id or not client_secret or not refresh_token:
        return None
    data = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    status, body, _ = http(
        OAUTH_TOKEN_URL,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=data,
        timeout=30,
    )
    parsed = parse_json(body)
    if status == 200 and isinstance(parsed, dict) and parsed.get("access_token"):
        token = str(parsed["access_token"])
        mask(token)
        return token
    log(f"구글 토큰 발급 실패 (http {status})")
    return None


def drive_quota(access_token, http=http_request):
    status, body, _ = http(
        f"{DRIVE_API}/about?fields=storageQuota,user(emailAddress)",
        headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
        timeout=30,
    )
    parsed = parse_json(body)
    if status != 200 or not isinstance(parsed, dict):
        return None
    quota = parsed.get("storageQuota") or {}
    try:
        limit = int(quota.get("limit") or 0)
        usage = int(quota.get("usage") or 0)
    except (TypeError, ValueError):
        return None
    return {
        "email": str(((parsed.get("user") or {}).get("emailAddress")) or ""),
        "limit": limit,
        "usage": usage,
        "free": max(0, limit - usage) if limit else 0,
    }


def pick_drive_account(env_obj, needed_bytes, http=http_request, token_getter=google_access_token, quota_getter=drive_quota):
    """기본 드라이브 → 예비 드라이브 순으로 남은 용량이 충분한 계정을 고른다."""
    client_id = str(env_obj.get("GOOGLE_CLIENT_ID") or "").strip()
    client_secret = str(env_obj.get("GOOGLE_CLIENT_SECRET") or "").strip()
    candidates = [
        ("primary", "yongjiarc@gmail.com", str(env_obj.get("GOOGLE_DRIVE_REFRESH_TOKEN") or "").strip()),
        ("backup", "tabilove.0907.bboong@gmail.com", str(env_obj.get("GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP") or "").strip()),
    ]
    errors = []
    for kind, fallback_email, refresh in candidates:
        if not refresh:
            errors.append(f"{kind}: 토큰 없음")
            continue
        token = token_getter(client_id, client_secret, refresh, http=http)
        if not token:
            errors.append(f"{kind}: 토큰 발급 실패")
            continue
        quota = quota_getter(token, http=http)
        if not quota:
            errors.append(f"{kind}: 용량 확인 실패")
            continue
        email = quota.get("email") or fallback_email
        if quota["free"] >= needed_bytes + QUOTA_MARGIN:
            return {"kind": kind, "email": email, "token": token, "quota": quota, "errors": errors}
        errors.append(f"{kind}({email}): 남은 용량 {quota['free'] // (1024 * 1024)}MB 부족")
        log(f"{kind} 드라이브 용량 부족 — 남은 {quota['free'] / (1024 ** 3):.2f}GB / 필요 {needed_bytes / (1024 ** 3):.2f}GB")
    raise CutError("드라이브에 올릴 공간이 없어요 — " + "; ".join(errors))


def _drive_query_escape(value):
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def member_folder_name(value, max_len=80):
    """멤버 이름을 드라이브 하위 폴더 이름으로 안전하게 정리한다. 비면 "" (상위 폴더에 저장)."""
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(value or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:max_len].strip(" .")


def find_folder(access_token, name, parent_id="root", http=http_request):
    query = urllib.parse.quote(
        f"name = '{_drive_query_escape(name)}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false and '{_drive_query_escape(parent_id)}' in parents"
    )
    status, body, _ = http(
        f"{DRIVE_API}/files?q={query}&fields=files(id,name)&pageSize=5",
        headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
        timeout=30,
    )
    parsed = parse_json(body)
    if status == 200 and isinstance(parsed, dict):
        files = parsed.get("files") or []
        if files and files[0].get("id"):
            return str(files[0]["id"])
    return ""


def create_folder(access_token, name, parent_id="root", http=http_request):
    metadata = json.dumps({"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]}).encode("utf-8")
    status, body, _ = http(
        f"{DRIVE_API}/files?fields=id,name",
        method="POST",
        headers={"Authorization": "Bearer " + access_token, "Content-Type": "application/json", "Accept": "application/json"},
        data=metadata,
        timeout=30,
    )
    parsed = parse_json(body)
    if status in (200, 201) and isinstance(parsed, dict) and parsed.get("id"):
        return str(parsed["id"])
    raise CutError("드라이브에 저장 폴더를 만들지 못했어요.")


def ensure_folder(access_token, name=DRIVE_FOLDER_NAME, parent_id="root", http=http_request):
    existing = find_folder(access_token, name, parent_id=parent_id, http=http)
    if existing:
        return existing
    return create_folder(access_token, name, parent_id=parent_id, http=http)


def ensure_member_folder(access_token, root_folder_id, member_name, http=http_request):
    """멤버 이름이 있으면 상위 폴더 아래에 멤버별 하위 폴더를 찾거나 만들어 그 id 를 돌려준다.
    멤버 이름이 없으면 상위 폴더 id 를 그대로 돌려준다."""
    name = member_folder_name(member_name)
    if not name:
        return root_folder_id
    return ensure_folder(access_token, name=name, parent_id=root_folder_id, http=http)


def valid_date_folder(value):
    """YYYY-MM-DD 형식의 실제 날짜면 그대로, 아니면 ""."""
    s = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return ""
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return ""
    return s


def date_folder_name(broadcast_date="", meta=None):
    """멤버 폴더 아래에 만들 날짜 폴더 이름 (YYYY-MM-DD, KST 기준).
    방송 날짜(BROADCAST_DATE) → 영상 게시일(publishDate) → KST 오늘 날짜 순으로 고른다."""
    date = valid_date_folder(broadcast_date)
    if date:
        return date
    if isinstance(meta, dict):
        publish = str(meta.get("publishDate") or meta.get("openDate") or "").strip()
        date = valid_date_folder(publish[:10])
        if date:
            return date
    return datetime.now(KST).strftime("%Y-%m-%d")


def ensure_date_folder(access_token, member_folder_id, broadcast_date="", meta=None, http=http_request):
    """멤버 폴더 아래에 날짜 폴더(YYYY-MM-DD)를 찾거나 만들어 그 id 를 돌려준다."""
    name = date_folder_name(broadcast_date, meta)
    return ensure_folder(access_token, name=name, parent_id=member_folder_id, http=http)


def upload_file_resumable(access_token, file_path, name, folder_id=None, http=http_request, chunk_size=UPLOAD_CHUNK, app_properties=None, mime_type="video/mp4"):
    """Drive resumable upload. 파일을 조각내 올리고 {id,name,webViewLink,size,md5Checksum} 를 돌려준다."""
    size = os.path.getsize(file_path)
    mime_type = str(mime_type or "video/mp4")
    metadata = {"name": name}
    if folder_id:
        metadata["parents"] = [folder_id]
    if app_properties:
        metadata["appProperties"] = {str(k): str(v) for k, v in app_properties.items()}
    status, body, headers = http(
        f"{DRIVE_UPLOAD_API}?uploadType=resumable&fields=id,name,webViewLink,size,md5Checksum",
        method="POST",
        headers={
            "Authorization": "Bearer " + access_token,
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(size),
            "Accept": "application/json",
        },
        data=json.dumps(metadata).encode("utf-8"),
        timeout=60,
    )
    location = ""
    for key, value in (headers or {}).items():
        if key.lower() == "location":
            location = value
    if status not in (200, 201) or not location:
        raise CutError(f"드라이브 업로드를 시작하지 못했어요 (http {status}).")

    offset = 0
    with open(file_path, "rb") as f:
        while offset < size:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            end = offset + len(chunk) - 1
            status, body, _ = http(
                location,
                method="PUT",
                headers={
                    "Content-Range": f"bytes {offset}-{end}/{size}",
                    "Content-Length": str(len(chunk)),
                    "Content-Type": mime_type,
                },
                data=chunk,
                timeout=600,
            )
            if status in (200, 201):
                parsed = parse_json(body) or {}
                return {
                    "id": str(parsed.get("id") or ""),
                    "name": str(parsed.get("name") or name),
                    "webViewLink": str(parsed.get("webViewLink") or (f"https://drive.google.com/file/d/{parsed.get('id')}/view" if parsed.get("id") else "")),
                    "size": size,
                    "md5Checksum": str(parsed.get("md5Checksum") or ""),
                }
            if status == 308:
                offset = end + 1
                continue
            raise CutError(f"드라이브 업로드 실패 (http {status}).")
    raise CutError("드라이브 업로드가 끝나지 않았어요.")


# ---------------------------------------------------------------- 디스코드 DM


def parse_curl_response(raw):
    text = (raw or b"").decode("utf-8", "replace").strip()
    if not text:
        return 0, {}
    if "\n" in text:
        body_text, _, status_text = text.rpartition("\n")
        try:
            status = int(status_text.strip())
        except ValueError:
            status = 0
        data = parse_json(body_text.encode("utf-8")) or {}
    else:
        try:
            status = int(text)
        except ValueError:
            status = 0
        data = {}
    return status, data if isinstance(data, dict) else {}


def discord_request(token, method, path, payload, runner=subprocess.run):
    if not token:
        return 0, {}
    body = json.dumps(payload).encode("utf-8")
    cmd = [
        "curl", "-sS", "-m", "30", "-X", method, "-w", "\n%{http_code}",
        "-H", "Authorization: Bot " + token,
        "-H", "Content-Type: application/json",
        "--data-binary", "@-",
        f"{DISCORD_API}{path}",
    ]
    try:
        proc = runner(cmd, input=body, capture_output=True, timeout=45)
    except Exception:  # noqa: BLE001
        return 0, {}
    return parse_curl_response(proc.stdout)


def send_dm(token, user_id, payload, request=discord_request):
    if not token or not user_id:
        return False
    status, data = request(token, "POST", "/users/@me/channels", {"recipient_id": str(user_id)})
    channel_id = str((data or {}).get("id") or "")
    if status not in (200, 201) or not channel_id:
        log(f"DM 채널 열기 실패 (http {status})")
        return False
    status, _ = request(token, "POST", f"/channels/{channel_id}/messages", payload)
    return status in (200, 201)


def build_dm_payload(info):
    """info: {member_name, video_no, video_title, results:[{name, link, range, size}], drive_email, failed}"""
    member_name = info.get("member_name") or ""
    video_no = str(info.get("video_no") or "")
    video_title = info.get("video_title") or ""
    results = info.get("results") or []
    drive_email = info.get("drive_email") or ""
    failed = info.get("failed") or []
    lines = []
    if video_title:
        lines.append(f"**다시보기** · [{video_title}]({vod_url(video_no)})")
    lines.append(f"**저장처** · `{drive_email}`")
    lines.append("")
    for item in results:
        lines.append(f"• [{item['name']}]({item['link']})")
        lines.append(f"  `{item['range']}`")
        chat = item.get("chat") or {}
        if chat.get("saved") and chat.get("link"):
            lines.append(f"  💬 채팅 {chat.get('count', 0)}개 · [기록]({chat['link']})")
    if failed:
        lines.append("")
        for reason in failed:
            lines.append(f"❌ {reason}")
    embed = {
        "title": f"🎬 방종녹화 완료 · {member_name or '방송'}",
        "url": results[0]["link"] if results and results[0].get("link") else vod_url(video_no),
        "color": 0x5865F2 if not failed else 0xED4245,
        "description": "\n".join(lines)[:4000],
        "footer": {"text": "방종녹화 · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def build_error_payload(member_name, video_no, reason):
    return {
        "embeds": [
            {
                "title": f"❌ 방종녹화 실패 · {member_name or '방송'}",
                "url": vod_url(video_no) if video_no else None,
                "color": 0xED4245,
                "description": f"• {str(reason)[:1000]}",
                "footer": {"text": "방종녹화 · chzzk-vod-worker"},
            }
        ],
        "allowed_mentions": {"parse": []},
    }


# ---------------------------------------------------------------- 라이브 되감기 준비 대기


def ensure_live_rewind_ready(video_no, meta, playback, sources, env_obj, http=http_request, sleep=None, max_wait=None):
    """라이브 되감기 HLS 소스를 쓰기 전에 실제로 열리는지 확인하고, 안 열리면 기다렸다 다시 확인한다.

    방종 직후 CDN 이 잠깐 403·빈 목록을 돌려주거나 ffmpeg 가 빈 재생 목록을 받으면(code 183)
    작업 전부가 순식간에 실패한다. 그동안 15초 간격으로:
      · 메타를 다시 받아 라이브 되감기 토큰이 새로 붙은 HLS 주소를 다시 확인하고,
      · 그 사이 다시보기 인코딩이 끝나 inKey 가 생기면 mp4 소스로 갈아탄다.

    돌려주는 값: (meta, playback, sources, error). error 가 "" 이 아니면 끝까지 준비되지 않은 것.
    """
    if not isinstance(playback, dict) or not playback.get("liveRewind"):
        return meta, playback, sources, ""
    if not sources:
        return meta, playback, sources, "다시보기 영상 스트림을 찾지 못했어요."
    if sources[0].get("kind") != "hls":
        return meta, playback, sources, ""
    ok, detail = check_hls_playlist(sources[0]["url"], http=http)
    if ok:
        log(f"라이브 되감기 HLS 확인 OK · {sources[0]['height']}p")
        return meta, playback, sources, ""
    if max_wait is None:
        max_wait = parse_int(env_obj.get("LIVE_REWIND_WAIT_SECONDS"), DEFAULT_LIVE_REWIND_WAIT)
    sleep = sleep or time.sleep
    wait_seconds = max(0, parse_int(max_wait, 0))
    max_waits = wait_seconds // PLAYBACK_POLL_SECONDS
    for attempt in range(max_waits):
        log(
            f"라이브 되감기 HLS 가 아직 열리지 않아요 ({detail}) — 다시보기 인코딩을 기다리며 "
            f"{PLAYBACK_POLL_SECONDS}초 뒤에 다시 확인할게요. ({attempt + 1}/{max_waits}, 최대 {wait_seconds}초)"
        )
        sleep(PLAYBACK_POLL_SECONDS)
        try:
            meta = fetch_video_meta(video_no)
            playback = fetch_playback(meta)
        except CutError as e:
            detail = str(e)
            continue
        sources = pick_video_sources(playback)
        if not sources:
            detail = "다시보기 영상 스트림을 찾지 못했어요."
            continue
        if not playback.get("liveRewind"):
            log(f"다시보기 인코딩이 끝났어요 — {sources[0]['height']}p {sources[0]['kind']} 소스로 전환할게요.")
            return meta, playback, sources, ""
        ok, detail = check_hls_playlist(sources[0]["url"], http=http)
        if ok:
            log(f"라이브 되감기 HLS 가 다시 열렸어요 — {sources[0]['height']}p 소스로 추출할게요.")
            return meta, playback, sources, ""
    return meta, playback, sources, detail or "HLS 재생 목록 오류"


# ---------------------------------------------------------------- main


def run(env_obj=None, runner=subprocess.run, http=http_request, token_getter=google_access_token, quota_getter=drive_quota, dm_sender=send_dm):
    env_obj = env_obj if env_obj is not None else os.environ
    video_no = str(env_obj.get("VIDEO_NO") or "").strip()
    member_name = str(env_obj.get("MEMBER_NAME") or "").strip()
    video_title = str(env_obj.get("VIDEO_TITLE") or "").strip()
    broadcast_date = str(env_obj.get("BROADCAST_DATE") or "").strip()
    user_id = str(env_obj.get("DISCORD_USER_ID") or "").strip()
    bot_token = str(env_obj.get("DISCORD_BOT_TOKEN") or "").strip()
    dry_run = str(env_obj.get("DRY_RUN") or "").lower() in ("1", "true", "yes", "on")

    if not re.fullmatch(r"\d{1,12}", video_no):
        raise CutError("영상 번호가 올바르지 않아요.")

    meta = fetch_video_meta(video_no)
    wait_seconds = max(0, parse_int(env_obj.get("PLAYBACK_WAIT_SECONDS"), DEFAULT_PLAYBACK_WAIT))
    max_waits = wait_seconds // PLAYBACK_POLL_SECONDS
    playback = None
    for attempt in range(max_waits + 1):
        try:
            playback = fetch_playback(meta)
            break
        except PlaybackNotReady:
            if attempt >= max_waits:
                raise
            log(f"다시보기 재생 정보가 아직 없어요 — {PLAYBACK_POLL_SECONDS}초 뒤에 다시 확인할게요.")
            time.sleep(PLAYBACK_POLL_SECONDS)
            meta = fetch_video_meta(video_no)
    if isinstance(playback, dict) and playback.get("liveRewind"):
        log("라이브 되감기(LIVE_REWIND) 목록으로 추출해요 — 다시보기 인코딩 전이에요.")

    duration = int(meta.get("duration") or 0)
    video_title = video_title or str(meta.get("videoTitle") or "").strip()
    job_list = parse_jobs(env_obj.get("JOBS_JSON") or "", duration)
    for job in job_list:
        job["filename"] = job_filename(member_name, broadcast_date, job)
    log(f"영상 {video_no} ({fmt_duration(duration)}) · 작업 {len(job_list)}개 · {', '.join(j['filename'] for j in job_list)}")

    sources = pick_video_sources(playback)
    if not sources:
        raise CutError("다시보기 영상 스트림을 찾지 못했어요.")
    meta, playback, sources, live_rewind_error = ensure_live_rewind_ready(
        video_no, meta, playback, sources, env_obj, http=http
    )
    if live_rewind_error:
        raise CutError(
            f"라이브 되감기 HLS 와 다시보기 인코딩이 아직 준비되지 않았어요 ({live_rewind_error}) — "
            "조금 뒤에 다시 실행해 주세요."
        )
    log(f"최고 화질 소스 {sources[0]['height']}p ({sources[0]['kind']})")

    results = []
    failures = []
    chats_saved = 0
    chats_messages = 0
    live_rewind_retries = LIVE_REWIND_RETRY_ROUNDS if playback.get("liveRewind") else 0
    with tempfile.TemporaryDirectory(prefix="chzzk-cut-") as workdir:
        extracted = []
        pending = list(job_list)
        while True:
            failed = []
            for job in pending:
                try:
                    path, source = extract_job(meta, job, workdir, sources=sources, runner=runner, http=http)
                    extracted.append((job, path, source))
                except CutError as e:
                    failed.append((job, str(e)))
            if not failed:
                break
            if live_rewind_retries <= 0:
                failures.extend(f"{job['filename']}: {reason}" for job, reason in failed)
                break
            live_rewind_retries -= 1
            log(f"추출 실패 {len(failed)}개 — 라이브 되감기 HLS 상태를 다시 확인하고 남은 구간을 다시 시도할게요.")
            meta, playback, sources, retry_error = ensure_live_rewind_ready(
                video_no, meta, playback, sources, env_obj, http=http, max_wait=LIVE_REWIND_RETRY_WAIT
            )
            if retry_error:
                failures.extend(f"{job['filename']}: {reason}" for job, reason in failed)
                break
            pending = [job for job, _ in failed]
            if not pending:
                break
        if dry_run or not extracted:
            return {"ok": not failures, "dry_run": dry_run, "extracted": len(extracted), "failures": failures}

        total_bytes = sum(os.path.getsize(path) for _, path, _ in extracted)
        account = pick_drive_account(env_obj, total_bytes, http=http, token_getter=token_getter, quota_getter=quota_getter)
        log(f"드라이브 계정 {account['kind']} · {account['email']} · 남은 {account['quota']['free'] / (1024 ** 3):.2f}GB · 올릴 {total_bytes / (1024 ** 2):.1f}MB")
        root_folder_id = ensure_folder(account["token"], http=http)
        folder_id = ensure_member_folder(account["token"], root_folder_id, member_name, http=http)
        folder_label = member_folder_name(member_name)
        if folder_label:
            date_label = date_folder_name(broadcast_date, meta)
            folder_id = ensure_date_folder(account["token"], folder_id, broadcast_date, meta=meta, http=http)
            folder_label = f"{folder_label} / {date_label}"
        log(f"저장 폴더: {DRIVE_FOLDER_NAME} / {folder_label}" if folder_label else f"저장 폴더: {DRIVE_FOLDER_NAME}")

        for job, path, source in extracted:
            try:
                uploaded = upload_file_resumable(account["token"], path, job["filename"], folder_id=folder_id, http=http)
                item = {
                    "name": uploaded["name"],
                    "link": uploaded["webViewLink"],
                    "range": job_range_text(job),
                    "size": uploaded["size"],
                    "quality": f"{source['height']}p",
                }
                log(f"업로드 완료 {uploaded['name']} → {uploaded['webViewLink']}")
                try:
                    chat = save_job_chat(
                        video_no,
                        video_title,
                        job,
                        account["token"],
                        folder_id,
                        workdir,
                        http=http,
                    )
                except Exception as e:  # noqa: BLE001
                    log(f"경고: 채팅 저장 중 예상 밖 오류 — {type(e).__name__}: {e} (영상 저장은 계속)")
                    chat = {"saved": False, "count": 0, "error": str(e)}
                if chat and chat.get("saved"):
                    item["chat"] = chat
                    chats_saved += 1
                    chats_messages += int(chat.get("count") or 0)
                results.append(item)
            except CutError as e:
                failures.append(f"{job['filename']}: {e}")

    sent = False
    if results or failures:
        payload = build_dm_payload(
            {
                "member_name": member_name,
                "video_no": video_no,
                "video_title": video_title,
                "results": results,
                "drive_email": account["email"] if results else "",
                "failed": failures,
            }
        )
        sent = dm_sender(bot_token, user_id, payload)
        log(f"디스코드 DM {'보냄' if sent else '실패'}")
    return {"ok": not failures, "uploaded": len(results), "failures": failures, "dm_sent": sent, "results": results, "chats_saved": chats_saved, "chat_messages": chats_messages}


def main():
    try:
        out = run()
        log("끝: " + json.dumps({k: v for k, v in out.items() if k != "results"}, ensure_ascii=False))
        return 0 if out.get("ok") else 1
    except CutError as e:
        log("실패: " + str(e))
        token = env("DISCORD_BOT_TOKEN")
        user_id = env("DISCORD_USER_ID")
        if token and user_id:
            send_dm(token, user_id, build_error_payload(env("MEMBER_NAME"), env("VIDEO_NO"), str(e)))
        return 1
    except Exception as e:  # noqa: BLE001
        log(f"예상 밖 오류: {type(e).__name__}: {e}")
        token = env("DISCORD_BOT_TOKEN")
        user_id = env("DISCORD_USER_ID")
        if token and user_id:
            send_dm(token, user_id, build_error_payload(env("MEMBER_NAME"), env("VIDEO_NO"), f"예상 밖 오류: {e}"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
