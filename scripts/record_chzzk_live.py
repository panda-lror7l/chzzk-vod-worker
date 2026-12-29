#!/usr/bin/env python3
"""치지직 라이브 방송을 실시간 녹화해 media-vault 와 구글 드라이브에 part 별로 올린다.

`.github/workflows/record-chzzk-live.yml` 에서 돈다.

  · `live-detail` 의 `livePlaybackJson`(HLS) 에서 가장 높은 화질(1080p60) 변형을 골라
    ffmpeg `-c copy` 로 10분(기본)짜리 MPEG-TS 조각(`rec/part_00000.ts` …)으로 나눠 받는다.
  · 다 끝난 조각은 곧바로 mp4 로 리먹스해서
      - Modal media-vault: `clips/Chzzk/<멤버>/<YYYY-MM-DD>/<파일명>_partNN.mp4`
      - 구글 드라이브: `치지직 방종녹화 / <멤버> / <YYYY-MM-DD>`
    에 올리고 로컬 파일은 지운다(러너 디스크·2GiB 업로드 한도 보호).
  · 방송이 끝나거나(`status != OPEN`), 최대 시간(기본 330분)에 닿거나, 워크플로가 취소되면 멈춘다.
    워크플로 취소 때는 레코드 단계가 SIGINT 를 받아 ffmpeg 를 정리하고 바로 빠지며,
    바로 뒤 `if: always()` 단계가 `FINALIZE_ONLY=1` 로 같은 스크립트를 다시 불러
    아직 안 올라간 조각(진행 중이던 마지막 TS 포함)을 마저 올리고 완료 DM 을 보낸다.
  · 시작·완료 결과는 지용님 디스코드 DM 으로도 알린다.

입력 (환경변수)
  CHANNEL_ID          치지직 채널 ID (아라하시 타비 a6c4ddb09cdb160478996007bff35296)
  MEMBER_NAME         멤버 이름 (기본 아라하시 타비)
  BROADCAST_DATE      KST 날짜 YYYY-MM-DD (비우면 방송 openDate 의 날짜)
  MAX_MINUTES         최대 녹화 시간(분, 기본 330 — 작업 6시간 한도보다 짧게)
  SEGMENT_SECONDS     조각 길이(초, 기본 600 = 10분)
  RECORD_DIR          작업 폴더 (기본 rec)
  FINALIZE_ONLY=1     녹화 없이 남은 조각 업로드·완료 DM 만 (always() 정리 단계)
  DRY_RUN=1           업로드·DM 없이 녹화·리먹스만 (검증용)
  MEDIA_VAULT_TOKEN / MEDIA_VAULT_URL   Modal media-vault Bearer 토큰 (URL 기본값 내장)
  GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
  GOOGLE_DRIVE_REFRESH_TOKEN            기본 드라이브(yongjiarc@gmail.com)
  GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP     예비 드라이브(tabilove.0907.bboong@gmail.com)
  DISCORD_BOT_TOKEN / DISCORD_USER_ID   완료·실패 DM (기본 940763046463291472)
"""

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cut  # noqa: E402  (같은 scripts/ 의 공용 도우미)

CHZZK_API = "https://api.chzzk.naver.com"
LIVE_URL = "https://chzzk.naver.com/live/{channel_id}"
CHZZK_HEADERS = {
    "User-Agent": cut.USER_AGENT,
    "Referer": "https://chzzk.naver.com/",
    "Accept": "application/json",
}
KST = timezone(timedelta(hours=9))
MODAL_VAULT_URL = "https://tabilove-0907-bboong--media-vault-api.us-east.modal.run"
MODAL_VAULT_ROOT = "clips/Chzzk"
MODAL_VAULT_MAX_SEGMENT_BYTES = 200
VAULT_MIN_TIMEOUT = 120
VAULT_MAX_TIMEOUT = 1800
DEFAULT_MEMBER = "아라하시 타비"
DEFAULT_USER_ID = "940763046463291472"
DEFAULT_MAX_MINUTES = 330
MAX_MAX_MINUTES = 350
MIN_MAX_MINUTES = 1
DEFAULT_SEGMENT_SECONDS = 600
MIN_SEGMENT_SECONDS = 30
MAX_SEGMENT_SECONDS = 1800
MIN_PART_BYTES = 32 * 1024
MAX_PART_ATTEMPTS = 3
LIVE_POLL_SECONDS = 30
LOOP_SLEEP_SECONDS = 3
LIVE_DM_COLOR = 0xED4245
DONE_DM_COLOR = 0x57F287
FAIL_DM_COLOR = 0xED4245

_CURRENT_PROC = None


class RecordingError(Exception):
    pass


def env(name, default=""):
    return str(os.environ.get(name) or default).strip()


def env_bool(name):
    return env(name).lower() in ("1", "true", "yes", "on")


def log(msg):
    print("[live-rec] " + str(msg), flush=True)


def now_kst():
    return datetime.now(KST)


def iso_kst(dt=None):
    return (dt or now_kst()).strftime("%Y-%m-%d %H:%M:%S KST")


def parse_int(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def run_url():
    server = env("GITHUB_SERVER_URL")
    repo = env("GITHUB_REPOSITORY")
    run_id = env("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


# ---------------------------------------------------------------- 치지직 라이브


def fetch_live_detail(channel_id, http=cut.http_request):
    status, body, _ = http(
        f"{CHZZK_API}/service/v3/channels/{channel_id}/live-detail",
        headers=CHZZK_HEADERS,
        timeout=30,
    )
    data = cut.parse_json(body)
    if status != 200 or not isinstance(data, dict):
        raise RecordingError(f"치지직 라이브 정보를 불러오지 못했어요 (http {status}).")
    content = data.get("content")
    if not isinstance(content, dict):
        return {"status": "CLOSE"}
    return content


def live_status(detail):
    return str((detail or {}).get("status") or "CLOSE").upper()


def pick_variant(text, url):
    """마스터 m3u8 에서 가장 높은 화질(RESOLUTION·BANDWIDTH) 변형을 고른다. 미디어 목록이면 None."""
    lines = [line.strip() for line in str(text or "").splitlines()]
    base = url.split("?", 1)[0]
    best = None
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
        fps = re.search(r"FRAME-RATE=([\d.]+)", line)
        width = int(res.group(1)) if res else 0
        height = int(res.group(2)) if res else 0
        key = (height, width, int(band.group(1)) if band else 0)
        if best is None or key > best["key"]:
            best = {
                "key": key,
                "url": _urljoin(base, uri),
                "width": width,
                "height": height,
                "bandwidth": int(band.group(1)) if band else 0,
                "fps": float(fps.group(1)) if fps else 0.0,
            }
    return best


def _urljoin(base, uri):
    import urllib.parse

    return urllib.parse.urljoin(base, uri)


def variant_label(source):
    height = int(source.get("height") or 0)
    fps = source.get("fps") or 0
    if not height:
        return "라이브"
    fps_txt = f"{fps:g}" if fps else ""
    return f"{height}p{fps_txt}" if fps_txt else f"{height}p"


def resolve_source(detail, http=cut.http_request):
    """livePlaybackJson → 가장 높은 화질의 HLS 변형 주소."""
    raw = detail.get("livePlaybackJson")
    if not raw:
        raise RecordingError("라이브 재생 정보(livePlaybackJson)가 없어요.")
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as exc:  # noqa: BLE001
        raise RecordingError("라이브 재생 정보를 읽지 못했어요.") from exc
    medias = []
    for media in (data or {}).get("media") or []:
        if not isinstance(media, dict):
            continue
        if str(media.get("protocol") or "").upper() != "HLS":
            continue
        path = str(media.get("path") or "").strip()
        if not path:
            continue
        medias.append((str(media.get("mediaId") or ""), path))
    # 일반 HLS 를 LLHLS 보다 먼저 본다.
    medias.sort(key=lambda item: 0 if item[0].upper() == "HLS" else 1)
    for media_id, url in medias:
        status, body, _ = http(url, headers=CHZZK_HEADERS, timeout=30)
        if status != 200:
            continue
        text = body.decode("utf-8", "replace")
        if "#EXTM3U" not in text:
            continue
        variant = pick_variant(text, url)
        if variant:
            vstatus, vbody, _ = http(variant["url"], headers=CHZZK_HEADERS, timeout=30)
            vtext = vbody.decode("utf-8", "replace")
            if vstatus == 200 and "#EXTM3U" in vtext and cut.playlist_has_media(vtext):
                variant["media_id"] = media_id
                variant["label"] = variant_label(variant)
                return variant
            continue
        if cut.playlist_has_media(text):
            return {"url": url, "width": 0, "height": 0, "fps": 0, "bandwidth": 0, "media_id": media_id, "label": "라이브"}
    raise RecordingError("치지직 라이브 HLS 재생 목록을 열지 못했어요.")


def ffmpeg_record_cmd(variant_url, out_pattern, segment_seconds, start_number=0):
    headers = "Referer: https://chzzk.naver.com/\r\nUser-Agent: " + cut.USER_AGENT + "\r\n"
    return (
        ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-y"]
        + cut.hls_extension_picky_option()
        + [
            "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
            "-headers", headers,
            "-i", variant_url,
            "-map", "0:v:0", "-map", "0:a:0?",
            "-c", "copy",
            "-f", "segment",
            "-segment_time", str(int(segment_seconds)),
            "-reset_timestamps", "1",
            "-segment_format", "mpegts",
            "-segment_start_number", str(int(start_number)),
            out_pattern,
        ]
    )


def interrupt_process(proc, wait_seconds=15):
    """ffmpeg 를 SIGINT 로 멈춰 쓰고 있던 TS 조각을 정리하게 한다."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGINT)
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=wait_seconds)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 조각·리먹스


def list_parts(rec_dir):
    """`part_00000.ts` 조각을 번호 순으로. (index, path, size)"""
    parts = []
    try:
        names = os.listdir(rec_dir)
    except OSError:
        return parts
    for name in names:
        m = re.match(r"^part_(\d{5})\.ts$", name)
        if not m:
            continue
        path = os.path.join(rec_dir, name)
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        parts.append((int(m.group(1)), path, size))
    parts.sort(key=lambda item: item[0])
    return parts


def remux_to_mp4(ts_path, mp4_path, runner=subprocess.run):
    """TS → mp4(-c copy, faststart). AAC ADTS 헤더는 aac_adtstoasc 로 고친다."""
    base = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", ts_path,
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"]
    tail = ["-movflags", "+faststart", "-f", "mp4", mp4_path]
    attempts = [
        base + ["-bsf:a", "aac_adtstoasc"] + tail,
        base + tail,
    ]
    for cmd in attempts:
        try:
            proc = runner(cmd, capture_output=True, timeout=900)
        except Exception as exc:  # noqa: BLE001
            log(f"리먹스 오류: {type(exc).__name__}")
            continue
        if proc.returncode == 0 and os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 0:
            return True
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        log(f"리먹스 실패(rc {proc.returncode}): {err[-200:]}")
    return False


def probe_duration(path, runner=subprocess.run):
    try:
        proc = runner(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
            capture_output=True, timeout=120,
        )
        return float((proc.stdout or b"").decode("utf-8", "replace").strip().splitlines()[0])
    except Exception:  # noqa: BLE001
        return 0.0


def sanitize_part(value, max_len=80):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(value or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:max_len].strip(" .")


def fit_utf8(text, budget):
    raw = text.encode("utf-8")
    if len(raw) <= budget:
        return text
    return raw[:max(0, budget)].decode("utf-8", "ignore").strip(" .")


def vault_segment(value, max_bytes=MODAL_VAULT_MAX_SEGMENT_BYTES):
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


def build_vault_folder(member, date_str):
    member_seg = vault_segment(cut.member_folder_name(member) or "방송") or "방송"
    date_seg = vault_segment(date_str) or now_kst().strftime("%Y-%m-%d")
    return f"{MODAL_VAULT_ROOT}/{member_seg}/{date_seg}"


def build_part_filename(member, date_str, title, index, ext=".mp4"):
    """드라이브·media-vault 공통 파일명 — `<멤버> <날짜> <제목> 라이브 partNN.mp4` (200바이트 이내)."""
    head = sanitize_part(f"{member or '방송'} {date_str}", 80)
    suffix = f" 라이브 part{int(index) + 1:02d}{ext}"
    title_part = fit_utf8(sanitize_part(title or "", 30), 60)
    budget = 190 - len((head + suffix).encode("utf-8")) - 1
    if title_part and budget >= 9:
        name = f"{head} {fit_utf8(title_part, budget)}{suffix}"
    else:
        name = f"{head}{suffix}"
    return name


# ---------------------------------------------------------------- 업로드


def _multipart_body(boundary, fields, file_field, file_name, file_bytes, content_type="video/mp4"):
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


def upload_to_vault(env_obj, file_path, folder, filename, http=cut.http_request):
    token = str(env_obj.get("MEDIA_VAULT_TOKEN") or "").strip()
    if not token:
        return {"skipped": True, "reason": "MEDIA_VAULT_TOKEN 없음"}
    base = str(env_obj.get("MEDIA_VAULT_URL") or "").strip().rstrip("/") or MODAL_VAULT_URL
    try:
        with open(file_path, "rb") as fh:
            payload = fh.read()
    except OSError as exc:
        raise RecordingError(f"업로드할 파일을 읽지 못했어요: {type(exc).__name__}") from exc
    size = len(payload)
    local_sha = hashlib.sha256(payload).hexdigest()
    boundary = "----chzzklive" + uuid.uuid4().hex
    body = _multipart_body(boundary, {"folder": folder, "filename": filename}, "file", "video.mp4", payload)
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Accept": "application/json",
    }
    timeout = max(VAULT_MIN_TIMEOUT, min(VAULT_MAX_TIMEOUT, 120 + size // (512 * 1024)))
    status, resp_body, _ = http(f"{base}/upload", method="POST", headers=headers, data=body, timeout=timeout)
    parsed = cut.parse_json(resp_body)
    if status != 200 or not isinstance(parsed, dict) or parsed.get("ok") is not True:
        detail = ""
        if isinstance(parsed, dict):
            detail = str(parsed.get("detail") or parsed.get("message") or "")
        raise RecordingError(f"media-vault 업로드 실패 (HTTP {status})" + (f" — {detail[:200]}" if detail else ""))
    remote_sha = str(parsed.get("sha256") or "")
    remote_size = parse_int(parsed.get("size"), -1)
    return {
        "skipped": False,
        "path": str(parsed.get("path") or f"{folder}/{filename}"),
        "name": str(parsed.get("name") or filename),
        "folder": folder,
        "size": size,
        "sha256": remote_sha or local_sha,
        "verified": (remote_sha == local_sha and remote_size == size),
    }


def upload_to_drive(env_obj, file_path, filename, member, date_str, http=cut.http_request):
    """치지직 방종녹화 / 멤버 / YYYY-MM-DD 폴더에 mp4 를 올린다(드라이브 계정 자동 선택)."""
    size = os.path.getsize(file_path)
    account = cut.pick_drive_account(env_obj, size, http=http)
    root_id = cut.ensure_folder(account["token"], name=cut.DRIVE_FOLDER_NAME, parent_id="root", http=http)
    member_name = cut.member_folder_name(member) or "방송"
    member_id = cut.ensure_folder(account["token"], name=member_name, parent_id=root_id, http=http)
    date_id = cut.ensure_folder(account["token"], name=date_str, parent_id=member_id, http=http)
    uploaded = cut.upload_file_resumable(
        account["token"], file_path, filename, folder_id=date_id, http=http, mime_type="video/mp4"
    )
    return {
        "email": account["email"],
        "folder": f"{cut.DRIVE_FOLDER_NAME} / {member_name} / {date_str}",
        "folder_id": date_id,
        "folder_link": f"https://drive.google.com/drive/folders/{date_id}",
        "file_id": uploaded.get("id", ""),
        "link": uploaded.get("webViewLink", ""),
        "size": size,
    }


def retry_call(fn, tries=2, delay=5):
    last = None
    for attempt in range(1, max(1, tries) + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            last = exc
            log(f"시도 {attempt}/{tries} 실패: {type(exc).__name__}: {str(exc)[:200]}")
            if attempt < tries:
                time.sleep(delay * attempt)
    raise last


# ---------------------------------------------------------------- 상태


def state_path(rec_dir):
    return os.path.join(rec_dir, "state.json")


def load_state(rec_dir):
    try:
        with open(state_path(rec_dir), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(rec_dir, state):
    os.makedirs(rec_dir, exist_ok=True)
    tmp = state_path(rec_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, state_path(rec_dir))


def new_state():
    return {
        "channel_id": "",
        "member": "",
        "date": "",
        "title": "",
        "live_id": "",
        "open_date": "",
        "quality": "",
        "started_at": iso_kst(),
        "finished_at": "",
        "stop_reason": "",
        "vault_folder": "",
        "drive_folder": "",
        "drive_folder_link": "",
        "parts": {},
        "attempts": {},
        "final_dm_sent": False,
    }


# ---------------------------------------------------------------- 정리·업로드 단계


def process_part(ctx, index, ts_path, http=cut.http_request):
    st = ctx["state"]
    key = f"{index:05d}"
    if key in st["parts"]:
        return True
    size = os.path.getsize(ts_path) if os.path.exists(ts_path) else 0
    if size < MIN_PART_BYTES:
        log(f"part {index}: 너무 작아 건너뜀 ({size}B) — 삭제")
        try:
            os.remove(ts_path)
        except OSError:
            pass
        return True
    name = build_part_filename(ctx["member"], ctx["date"], ctx["title"], index)
    out_dir = os.path.join(ctx["rec_dir"], "out")
    os.makedirs(out_dir, exist_ok=True)
    mp4_path = os.path.join(out_dir, f"part_{key}.mp4")
    log(f"part {index}: 리먹스 ({size / (1024 * 1024):.1f}MB) → {name}")
    if not remux_to_mp4(ts_path, mp4_path):
        st["attempts"][key] = st["attempts"].get(key, 0) + 1
        save_state(ctx["rec_dir"], st)
        try:
            os.remove(mp4_path)
        except OSError:
            pass
        return False
    duration = probe_duration(mp4_path)
    mp4_size = os.path.getsize(mp4_path)
    log(f"part {index}: 리먹스 완료 {duration:.1f}초 · {mp4_size / (1024 * 1024):.1f}MB")

    entry = {"index": index + 1, "name": name, "duration": round(duration, 2), "size": mp4_size}
    if ctx["dry_run"]:
        log(f"[DRY_RUN] vault {ctx['vault_folder']}/{name} · drive {ctx['drive_dest']}/{name} 로 올릴 예정")
        entry["vault"] = {"path": f"{ctx['vault_folder']}/{name}", "size": mp4_size, "verified": True, "dry_run": True}
        st["parts"][key] = entry
        save_state(ctx["rec_dir"], st)
        _cleanup_part(ts_path, mp4_path)
        return True

    vault_ok = False
    try:
        vault = retry_call(lambda: upload_to_vault(ctx["env"], mp4_path, ctx["vault_folder"], name, http=http), tries=2, delay=5)
        entry["vault"] = vault
        vault_ok = bool(vault.get("skipped") or vault.get("verified"))
        if vault.get("skipped"):
            log(f"part {index}: media-vault 건너뜀 ({vault.get('reason')})")
        elif vault.get("verified"):
            log(f"part {index}: media-vault 업로드 완료 {vault.get('path')} (SHA-256 일치)")
        else:
            entry["vault_error"] = "media-vault SHA-256·크기 검증 불일치"
            log(f"part {index}: ⚠️ media-vault 검증 불일치")
    except Exception as exc:  # noqa: BLE001
        entry["vault_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        log(f"part {index}: ⚠️ media-vault 업로드 실패 — {entry['vault_error']}")

    drive_ok = False
    try:
        drive = retry_call(
            lambda: upload_to_drive(ctx["env"], mp4_path, name, ctx["member"], ctx["date"], http=http), tries=2, delay=5
        )
        entry["drive"] = drive
        drive_ok = True
        st["drive_folder"] = drive.get("folder", st.get("drive_folder", ""))
        st["drive_folder_link"] = drive.get("folder_link", st.get("drive_folder_link", ""))
        log(f"part {index}: 드라이브 업로드 완료 {drive.get('email')} · {drive.get('link')}")
    except Exception as exc:  # noqa: BLE001
        entry["drive_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        log(f"part {index}: ⚠️ 드라이브 업로드 실패 — {entry['drive_error']}")

    if vault_ok or drive_ok:
        st["parts"][key] = entry
        st["attempts"].pop(key, None)
        save_state(ctx["rec_dir"], st)
        _cleanup_part(ts_path, mp4_path)
        return True

    st["attempts"][key] = st["attempts"].get(key, 0) + 1
    save_state(ctx["rec_dir"], st)
    try:
        os.remove(mp4_path)
    except OSError:
        pass
    return False


def _cleanup_part(ts_path, mp4_path):
    for path in (ts_path, mp4_path):
        try:
            os.remove(path)
        except OSError:
            pass


def upload_ready_parts(ctx, include_highest=False, force=False, http=cut.http_request):
    """다 끝난 조각을 올린다. 진행 중(가장 번호가 큰) 조각은 include_highest 일 때만."""
    parts = list_parts(ctx["rec_dir"])
    if not parts:
        return 0
    highest = parts[-1][0]
    done = 0
    for index, path, _size in parts:
        if index == highest and not include_highest:
            continue
        key = f"{index:05d}"
        if key in ctx["state"]["parts"]:
            continue
        if not force and ctx["state"]["attempts"].get(key, 0) >= MAX_PART_ATTEMPTS:
            continue
        try:
            if process_part(ctx, index, path, http=http):
                done += 1
        except Exception as exc:  # noqa: BLE001
            log(f"part {index} 처리 오류: {type(exc).__name__}: {str(exc)[:200]}")
    return done


def build_summary(ctx):
    st = ctx["state"]
    parts = [st["parts"][k] for k in sorted(st["parts"])]
    total_size = sum(int(p.get("size") or 0) for p in parts)
    total_duration = sum(float(p.get("duration") or 0) for p in parts)
    pending = [f"{i:05d}" for i, _p, _s in list_parts(ctx["rec_dir"]) if f"{i:05d}" not in st["parts"]]
    return {
        "channel_id": st.get("channel_id", ""),
        "member": st.get("member", ""),
        "date": st.get("date", ""),
        "title": st.get("title", ""),
        "live_id": st.get("live_id", ""),
        "quality": st.get("quality", ""),
        "started_at": st.get("started_at", ""),
        "finished_at": st.get("finished_at", ""),
        "stop_reason": st.get("stop_reason", ""),
        "vault_folder": st.get("vault_folder", ""),
        "drive_folder": st.get("drive_folder", ""),
        "drive_folder_link": st.get("drive_folder_link", ""),
        "part_count": len(parts),
        "pending_parts": pending,
        "total_duration": round(total_duration, 1),
        "total_duration_text": cut.fmt_ts(total_duration),
        "total_size": total_size,
        "total_size_text": fmt_size(total_size),
        "parts": parts,
    }


def fmt_size(size):
    n = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(n)}B"
            return f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}GB"


def send_dm(env_obj, payload):
    if env_bool("DRY_RUN"):
        log("[DRY_RUN] DM 전송 생략")
        return True
    token = str(env_obj.get("DISCORD_BOT_TOKEN") or "").strip()
    user_id = str(env_obj.get("DISCORD_USER_ID") or "").strip() or DEFAULT_USER_ID
    try:
        ok = cut.send_dm(token, user_id, payload)
    except Exception as exc:  # noqa: BLE001
        log(f"DM 전송 오류: {type(exc).__name__}")
        return False
    if not ok:
        log("DM 전송 실패")
    return ok


def build_start_payload(st):
    lines = []
    live = LIVE_URL.format(channel_id=st.get("channel_id", ""))
    if st.get("title"):
        lines.append(f"**제목** · [{st['title']}]({live})")
    lines.append(f"**시작** · {st.get('started_at', '')}")
    if st.get("quality"):
        lines.append(f"**화질** · {st['quality']} · H.264/AAC 원본 그대로(`-c copy`)")
    lines.append(f"**저장처** · media-vault `{st.get('vault_folder', '')}` · 드라이브 `{st.get('drive_dest', '')}`")
    lines.append("10분 단위 part 로 나눠 바로 올릴게요. 방송이 끝나거나 그만하라고 하면 멈춰요.")
    url = run_url()
    if url:
        lines.append(f"**실행** · [GitHub Actions]({url})")
    embed = {
        "title": f"🔴 치지직 라이브 녹화 시작 · {st.get('member') or DEFAULT_MEMBER}"[:256],
        "url": live,
        "color": LIVE_DM_COLOR,
        "description": "\n".join(lines)[:4000],
        "footer": {"text": "치지직 라이브 녹화 · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def build_final_payload(summary):
    st = summary
    lines = []
    live = LIVE_URL.format(channel_id=st.get("channel_id", ""))
    if st.get("title"):
        lines.append(f"**제목** · [{st['title']}]({live})")
    if st.get("stop_reason"):
        lines.append(f"**멈춘 이유** · {st['stop_reason']}")
    lines.append(
        f"**녹화** · {st['total_duration_text']} · {st['total_size_text']} · part {st['part_count']}개"
        + (f" · 화질 {st['quality']}" if st.get("quality") else "")
    )
    if st.get("vault_folder"):
        lines.append(f"**media-vault** · `{st['vault_folder']}`")
    if st.get("drive_folder"):
        folder = st["drive_folder"]
        if st.get("drive_folder_link"):
            lines.append(f"**드라이브** · [{folder}]({st['drive_folder_link']})")
        else:
            lines.append(f"**드라이브** · `{folder}`")
    if st.get("pending_parts"):
        lines.append(f"⚠️ 아직 못 올린 part: {', '.join(st['pending_parts'][:12])}")
    lines.append("")
    parts = st.get("parts") or []
    for part in parts[:12]:
        label = part.get("name", "part")
        drive = part.get("drive") or {}
        vault = part.get("vault") or {}
        link = drive.get("link") or ""
        lines.append(f"• [{label}]({link})" if link else f"• {label}")
        meta = []
        if part.get("duration"):
            meta.append(cut.fmt_ts(float(part["duration"])))
        if part.get("size"):
            meta.append(fmt_size(part["size"]))
        if vault.get("path"):
            meta.append(f"`{vault['path']}`")
        if meta:
            lines.append("  " + " · ".join(meta))
        errs = [e for e in (part.get("vault_error"), part.get("drive_error")) if e]
        if errs:
            lines.append("  ⚠️ " + " / ".join(errs)[:200])
    if len(parts) > 12:
        lines.append(f"… 나머지 part {len(parts) - 12}개도 같은 폴더에 있어요.")
    url = run_url()
    if url:
        lines.append("")
        lines.append(f"**실행** · [GitHub Actions]({url})")
    embed = {
        "title": f"⏹️ 치지직 라이브 녹화 완료 · {st.get('member') or DEFAULT_MEMBER}"[:256],
        "url": live,
        "color": DONE_DM_COLOR if parts else FAIL_DM_COLOR,
        "description": "\n".join(lines)[:4000],
        "footer": {"text": "치지직 라이브 녹화 · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def build_error_payload(member, reason, channel_id=""):
    embed = {
        "title": f"❌ 치지직 라이브 녹화 실패 · {member or DEFAULT_MEMBER}"[:256],
        "url": LIVE_URL.format(channel_id=channel_id) if channel_id else None,
        "color": FAIL_DM_COLOR,
        "description": f"• {str(reason)[:1000]}",
        "footer": {"text": "치지직 라이브 녹화 · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def finalize(ctx, stop_reason, http=cut.http_request):
    """남은 조각(진행 중이던 마지막 TS 포함)을 마저 올리고 요약·완료 DM."""
    st = ctx["state"]
    rec_dir = ctx["rec_dir"]
    if stop_reason:
        st["stop_reason"] = stop_reason
    log("정리 단계: 남은 조각 업로드 시작")
    try:
        upload_ready_parts(ctx, include_highest=True, force=True, http=http)
    except Exception as exc:  # noqa: BLE001
        log(f"정리 단계 업로드 오류: {type(exc).__name__}: {str(exc)[:200]}")
    st["finished_at"] = iso_kst()
    summary = build_summary(ctx)
    try:
        os.makedirs(rec_dir, exist_ok=True)
        with open(os.path.join(rec_dir, "summary.json"), "w", encoding="utf-8") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=2)
    except Exception as exc:  # noqa: BLE001
        log(f"요약 저장 실패: {type(exc).__name__}")
    log(
        f"녹화 요약: part {summary['part_count']}개 · {summary['total_duration_text']} · "
        f"{summary['total_size_text']} · 이유: {st.get('stop_reason', '')} · 남은 part {len(summary['pending_parts'])}개"
    )
    if not st.get("final_dm_sent") and (summary["part_count"] or summary["pending_parts"]):
        if send_dm(ctx["env"], build_final_payload(summary)):
            st["final_dm_sent"] = True
    save_state(rec_dir, st)
    return summary


def make_ctx(env_obj, rec_dir, state, dry_run):
    return {
        "env": env_obj,
        "rec_dir": rec_dir,
        "state": state,
        "member": state.get("member") or DEFAULT_MEMBER,
        "date": state.get("date") or now_kst().strftime("%Y-%m-%d"),
        "title": state.get("title") or "",
        "vault_folder": state.get("vault_folder") or "",
        "drive_dest": state.get("drive_dest") or "",
        "dry_run": dry_run,
    }


# ---------------------------------------------------------------- 녹화


def _prepare_state(env_obj, rec_dir, detail):
    state = load_state(rec_dir) or new_state()
    channel_id = env("CHANNEL_ID")
    state["channel_id"] = channel_id
    state["member"] = env("MEMBER_NAME", DEFAULT_MEMBER) or DEFAULT_MEMBER
    state["live_id"] = str(detail.get("liveId") or "")
    state["title"] = str(detail.get("liveTitle") or "").strip()
    state["open_date"] = str(detail.get("openDate") or "")
    date_str = env("BROADCAST_DATE")
    if not date_str:
        m = re.match(r"(\d{4}-\d{2}-\d{2})", state["open_date"])
        date_str = m.group(1) if m else now_kst().strftime("%Y-%m-%d")
    state["date"] = date_str
    state["vault_folder"] = build_vault_folder(state["member"], date_str)
    state["drive_dest"] = f"{cut.DRIVE_FOLDER_NAME} / {cut.member_folder_name(state['member']) or '방송'} / {date_str}"
    if not state.get("started_at"):
        state["started_at"] = iso_kst()
    return state


def record(env_obj):
    global _CURRENT_PROC
    channel_id = str(env_obj.get("CHANNEL_ID") or "").strip()
    if not channel_id:
        raise RecordingError("CHANNEL_ID 가 비어 있어요.")
    rec_dir = env("RECORD_DIR", "rec")
    os.makedirs(rec_dir, exist_ok=True)
    dry_run = env_bool("DRY_RUN")
    max_minutes = parse_int(env("MAX_MINUTES", str(DEFAULT_MAX_MINUTES)), DEFAULT_MAX_MINUTES)
    max_minutes = max(MIN_MAX_MINUTES, min(MAX_MAX_MINUTES, max_minutes))
    segment_seconds = parse_int(env("SEGMENT_SECONDS", str(DEFAULT_SEGMENT_SECONDS)), DEFAULT_SEGMENT_SECONDS)
    segment_seconds = max(MIN_SEGMENT_SECONDS, min(MAX_SEGMENT_SECONDS, segment_seconds))

    detail = fetch_live_detail(channel_id)
    if live_status(detail) != "OPEN":
        raise RecordingError(f"지금 치지직 방송이 켜져 있지 않아요 (status={live_status(detail)}).")

    state = _prepare_state(env_obj, rec_dir, detail)
    ctx = make_ctx(env_obj, rec_dir, state, dry_run)
    ctx["vault_folder"] = state["vault_folder"]

    source = resolve_source(detail)
    state["quality"] = source.get("label") or ""
    existing = list_parts(rec_dir)
    part_start = (existing[-1][0] + 1) if existing else 0
    save_state(rec_dir, state)
    log(
        f"녹화 시작: {state['member']} · {state['date']} · liveId {state['live_id']} · "
        f"화질 {state['quality']} · 조각 {segment_seconds}초 · 최대 {max_minutes}분 · part 시작번호 {part_start}"
    )
    log(f"제목: {state['title'][:120]}")
    log(f"저장: media-vault {state['vault_folder']}/ · 드라이브 {state['drive_dest']}/")
    send_dm(env_obj, build_start_payload(state))

    started = time.monotonic()
    deadline = started + max_minutes * 60
    stop_reason = ""
    restarts = 0
    fast_fails = 0
    out_pattern = os.path.join(rec_dir, "part_%05d.ts")

    while True:
        if time.monotonic() >= deadline:
            stop_reason = f"최대 시간 도달 ({max_minutes}분)"
            break
        if restarts:
            try:
                detail = fetch_live_detail(channel_id)
            except RecordingError as exc:
                log(f"라이브 상태 재확인 실패 — 잠시 뒤 다시: {exc}")
                time.sleep(10)
                continue
            if live_status(detail) != "OPEN":
                stop_reason = "방송 종료"
                break
            source = resolve_source(detail)
        cmd = ffmpeg_record_cmd(source["url"], out_pattern, segment_seconds, start_number=part_start)
        log(f"ffmpeg 시작 (part {part_start}부터, {source.get('label')})")
        parts_before = len(list_parts(rec_dir))
        ffmpeg_started = time.monotonic()
        ffmpeg_log = os.path.join(rec_dir, "ffmpeg.log")
        _ffmpeg_fh = open(ffmpeg_log, "ab")
        # stderr 파이프는 읽지 않으면 64KB 에서 ffmpeg 가 막히므로 파일로 흘려보낸다.
        _CURRENT_PROC = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=_ffmpeg_fh)
        proc = _CURRENT_PROC
        next_live_check = time.monotonic() + LIVE_POLL_SECONDS
        live_ended = False
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                stop_reason = f"최대 시간 도달 ({max_minutes}분)"
                interrupt_process(proc)
                break
            if time.monotonic() >= next_live_check:
                next_live_check = time.monotonic() + LIVE_POLL_SECONDS
                try:
                    polled = fetch_live_detail(channel_id)
                    if live_status(polled) != "OPEN":
                        stop_reason = "방송 종료"
                        live_ended = True
                        log("방송이 끝난 것으로 확인 — ffmpeg 정리")
                        interrupt_process(proc)
                        break
                except RecordingError:
                    pass
            try:
                upload_ready_parts(ctx, include_highest=False)
            except Exception as exc:  # noqa: BLE001
                log(f"조각 업로드 루프 오류: {type(exc).__name__}: {str(exc)[:200]}")
            time.sleep(LOOP_SLEEP_SECONDS)
        rc = proc.wait()
        _CURRENT_PROC = None
        try:
            _ffmpeg_fh.close()
            with open(ffmpeg_log, "rb") as fh:
                fh.seek(max(0, os.path.getsize(ffmpeg_log) - 400))
                err_tail = fh.read()
        except Exception:  # noqa: BLE001
            err_tail = b""
        if err_tail.strip():
            log("ffmpeg 끝: " + err_tail.decode("utf-8", "replace").replace("\n", " | ")[-300:])
        log(f"ffmpeg 종료 (rc {rc})")
        # ffmpeg 가 끝났으니 가장 마지막 조각도 완결된 것으로 보고 올린다.
        try:
            upload_ready_parts(ctx, include_highest=True)
        except Exception as exc:  # noqa: BLE001
            log(f"조각 업로드 오류: {type(exc).__name__}: {str(exc)[:200]}")
        if stop_reason:
            break
        if live_ended:
            stop_reason = "방송 종료"
            break
        # 방송은 켜져 있는데 ffmpeg 가 혼자 끝났다(네트워크·CDN 끊김) → 새 주소로 다시 붙는다.
        parts = list_parts(rec_dir)
        part_start = (parts[-1][0] + 1) if parts else part_start
        if len(parts) <= parts_before and time.monotonic() - ffmpeg_started < 20:
            fast_fails += 1
        else:
            fast_fails = 0
        restarts += 1
        if fast_fails >= 15:
            stop_reason = f"ffmpeg 연결 반복 실패 ({fast_fails}회)"
            break
        wait = min(30, 2 * restarts)
        log(f"ffmpeg 가 방송 중에 끝나 다시 연결합니다 (재시도 {restarts}, {wait}초 뒤, part {part_start}부터)")
        time.sleep(wait)

    if not stop_reason:
        stop_reason = "녹화 종료"
    return finalize(ctx, stop_reason)


def finalize_only(env_obj):
    """always() 정리 단계 — 남은 조각 업로드와 완료 DM 만 한다(멱등)."""
    rec_dir = env("RECORD_DIR", "rec")
    state = load_state(rec_dir)
    if not state:
        log("상태 파일이 없어 정리할 것이 없어요.")
        return 0
    dry_run = env_bool("DRY_RUN")
    ctx = make_ctx(env_obj, rec_dir, state, dry_run)
    stop_reason = state.get("stop_reason") or ""
    parts = list_parts(rec_dir)
    if not stop_reason:
        if parts:
            # 워크플로 취소·타임아웃으로 레코드 단계가 멈춘 경우 — 지금 방송 상태로 이유를 적는다.
            try:
                detail = fetch_live_detail(state.get("channel_id", ""))
                stop_reason = "방송 종료" if live_status(detail) != "OPEN" else "녹화 중지 (수동 취소·중단)"
            except Exception:  # noqa: BLE001
                stop_reason = "녹화 중지 (수동 취소·중단)"
        else:
            stop_reason = state.get("stop_reason") or "녹화된 조각 없음"
    log(f"정리 단계 시작: part {len(parts)}개 남음 · 이유: {stop_reason}")
    finalize(ctx, stop_reason)
    return 0


def main():
    finalize_mode = env_bool("FINALIZE_ONLY")
    try:
        if finalize_mode:
            return finalize_only(os.environ)
        record(os.environ)
        return 0
    except KeyboardInterrupt:
        log("중단 신호 수신 — ffmpeg 정리 후 바로 종료(남은 업로드는 always() 정리 단계가 이어서 해요)")
        interrupt_process(_CURRENT_PROC, wait_seconds=8)
        return 130
    except RecordingError as exc:
        log("실패: " + str(exc))
        if not finalize_mode:
            send_dm(os.environ, build_error_payload(env("MEMBER_NAME", DEFAULT_MEMBER), str(exc), env("CHANNEL_ID")))
        return 1
    except Exception as exc:  # noqa: BLE001
        log(f"예기치 못한 오류: {type(exc).__name__}: {exc}")
        if not finalize_mode:
            send_dm(
                os.environ,
                build_error_payload(env("MEMBER_NAME", DEFAULT_MEMBER), f"{type(exc).__name__}: {exc}", env("CHANNEL_ID")),
            )
        return 1


if __name__ == "__main__":
    sys.exit(main())
