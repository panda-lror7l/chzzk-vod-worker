#!/usr/bin/env python3
"""치지직 다시보기에서 구간(마지막 10분 · 120초 클립)을 잘라 구글 드라이브에 올리고 디스코드 DM으로 알린다.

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
  PLAYBACK_WAIT_SECONDS  재생 정보가 아직 없을 때 기다리며 다시 확인할 최대 시간(초, 기본 600)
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

CHZZK_API = "https://api.chzzk.naver.com"
NAVER_PLAYBACK = "https://apis.naver.com/neonplayer/vodplay/v2/playback/{video_id}?key={in_key}"
DISCORD_API = "https://discord.com/api/v10"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_FOLDER_NAME = "치지직 방종녹화"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
UPLOAD_CHUNK = 8 * 1024 * 1024
QUOTA_MARGIN = 200 * 1024 * 1024
MAX_JOBS = 12
PLAYBACK_POLL_SECONDS = 15
DEFAULT_PLAYBACK_WAIT = 600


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


def rewrite_playlist(url, dest_path, http=http_request, _depth=0):
    """HLS m3u8 의 상대 경로를 절대 주소로 바꿔 로컬 파일로 저장한다(서명 query 유지).
    마스터 목록이면 가장 높은 화질의 변형 목록을 골라 다시 쓴다."""
    status, body, _ = http(
        url, headers={"User-Agent": USER_AGENT, "Referer": "https://chzzk.naver.com/"}, timeout=30
    )
    if status != 200:
        raise CutError("HLS 재생 목록을 불러오지 못했어요.")
    text = body.decode("utf-8", "replace")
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
    with open(dest_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def ffmpeg_command(source, start, duration, out_path, playlist_path=None):
    common = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if source["kind"] == "mp4":
        headers = "Referer: https://chzzk.naver.com/\r\nUser-Agent: " + USER_AGENT + "\r\n"
        inp = ["-headers", headers, "-ss", str(int(start)), "-t", str(int(duration)), "-i", source["url"]]
    else:
        inp = ["-protocol_whitelist", "file,http,https,tcp,tls,crypto", "-ss", str(int(start)), "-t", str(int(duration)), "-i", playlist_path]
    return common + inp + ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", "-y", out_path]


def extract_job(meta, job, workdir, sources=None, playback=None, runner=subprocess.run):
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
                rewrite_playlist(source["url"], playlist_path)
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
        last_error = CutError(f"ffmpeg 실패 (code {getattr(proc, 'returncode', '?')})")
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


def upload_file_resumable(access_token, file_path, name, folder_id=None, http=http_request, chunk_size=UPLOAD_CHUNK, app_properties=None):
    """Drive resumable upload. 파일을 조각내 올리고 {id,name,webViewLink,size,md5Checksum} 를 돌려준다."""
    size = os.path.getsize(file_path)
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
            "X-Upload-Content-Type": "video/mp4",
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
                    "Content-Type": "video/mp4",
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
    log(f"최고 화질 소스 {sources[0]['height']}p ({sources[0]['kind']})")

    results = []
    failures = []
    with tempfile.TemporaryDirectory(prefix="chzzk-cut-") as workdir:
        extracted = []
        for job in job_list:
            try:
                path, source = extract_job(meta, job, workdir, sources=sources, runner=runner)
                extracted.append((job, path, source))
            except CutError as e:
                failures.append(f"{job['filename']}: {e}")
        if dry_run or not extracted:
            return {"ok": not failures, "dry_run": dry_run, "extracted": len(extracted), "failures": failures}

        total_bytes = sum(os.path.getsize(path) for _, path, _ in extracted)
        account = pick_drive_account(env_obj, total_bytes, http=http, token_getter=token_getter, quota_getter=quota_getter)
        log(f"드라이브 계정 {account['kind']} · {account['email']} · 남은 {account['quota']['free'] / (1024 ** 3):.2f}GB · 올릴 {total_bytes / (1024 ** 2):.1f}MB")
        root_folder_id = ensure_folder(account["token"], http=http)
        folder_id = ensure_member_folder(account["token"], root_folder_id, member_name, http=http)
        folder_label = member_folder_name(member_name)
        log(f"저장 폴더: {DRIVE_FOLDER_NAME} / {folder_label}" if folder_label else f"저장 폴더: {DRIVE_FOLDER_NAME}")

        for job, path, source in extracted:
            try:
                uploaded = upload_file_resumable(account["token"], path, job["filename"], folder_id=folder_id, http=http)
                results.append(
                    {
                        "name": uploaded["name"],
                        "link": uploaded["webViewLink"],
                        "range": job_range_text(job),
                        "size": uploaded["size"],
                        "quality": f"{source['height']}p",
                    }
                )
                log(f"업로드 완료 {uploaded['name']} → {uploaded['webViewLink']}")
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
    return {"ok": not failures, "uploaded": len(results), "failures": failures, "dm_sent": sent, "results": results}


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
