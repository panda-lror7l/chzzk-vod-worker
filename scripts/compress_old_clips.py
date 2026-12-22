#!/usr/bin/env python3
"""3일(days) 이상 지난 치지직 클립을 찾아 재인코딩(libx264)해 용량을 줄이고 원본을 휴지통으로 보낸다.

GitHub Actions `.github/workflows/compress-old-clips.yml` 에서 매일 04:00 KST(cron '0 19 * * *')에 돈다.

규칙
  · 기본 드라이브(yongjiarc@gmail.com)와 설정돼 있으면 예비 드라이브(tabilove.0907.bboong@gmail.com)의
    최상단 `치지직 방종녹화` 폴더 및 그 하위 멤버 폴더·멤버별 날짜 폴더(YYYY-MM-DD)를 재귀적으로 훑어
    안의 `.mp4` 만 스캔한다.
    `X` · `YouTube` · `Instagram` 등 다른 최상단 폴더는 절대 건드리지 않는다.
  · 전체녹화(파일명에 `마지막10분` · `방종녹화` · `전체녹화` 포함)는 건너뛰고 클립만 압축한다.
  · `createdTime` 기준 `days`(기본 3일 = 72시간) 이상 지난 파일만 대상으로 한다.
  · appProperties.compressed == "true" 이거나 파일명이 `[압축]` 으로 끝나면 이미 압축된 파일로 보고 건너뛴다.
  · ffmpeg 로 다시 인코딩: libx264 -preset medium -crf 28 -pix_fmt yuv420p -movflags +faststart,
    오디오는 원본 비트레이트가 128k 이하면 copy, 아니면 AAC 128k.
  · ffprobe 로 영상·오디오 스트림과 길이(±2초)를 확인하고, 원본보다 15% 이상 작을 때만 교체한다.
  · 새 파일을 같은 폴더에 업로드(appProperties: compressed=true, original_bytes=원본 바이트)하고
    드라이브가 알려 주는 크기·MD5 가 로컬과 같을 때만 원본을 휴지통(trashed: true)으로 옮긴다.
    원본을 영구 삭제하지 않는다.
  · DRY_RUN=true 이면 대상 목록과 예상 절감량만 출력하고 아무것도 바꾸지 않는다(디스코드 DM 도 안 보냄).
  · 실제 압축 결과(압축 건수 · 절감 MB · 실패 건수)는 디스코드 주인 DM 으로 요약한다.
    대상이 0건이면 조용히 끝낸다.

입력 (환경변수)
  DAYS                 며칠 이상 지난 클립을 압축할지 (기본 3)
  DRY_RUN=true         대상 목록·예상 절감량만 출력
  DISCORD_BOT_TOKEN    개인 봇(panda) 토큰
  DISCORD_USER_ID      결과 DM 을 받을 디스코드 사용자 ID (기본 940763046463291472)
  GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
  GOOGLE_DRIVE_REFRESH_TOKEN          기본 드라이브(yongjiarc@gmail.com)
  GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP   예비 드라이브(tabilove.0907.bboong@gmail.com)
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cut  # noqa: E402

DRIVE_API = cut.DRIVE_API
DRIVE_FOLDER_NAME = cut.DRIVE_FOLDER_NAME
DEFAULT_DAYS = 3
DEFAULT_DISCORD_USER_ID = "940763046463291472"
COMPRESS_SUFFIX = " [압축]"
MIN_SAVING_RATIO = 0.15
DURATION_TOLERANCE = 2.0
EST_SAVING_LOW = 0.40
EST_SAVING_HIGH = 0.65
SKIP_FOLDER_NAMES = {"x", "youtube", "instagram"}
FULL_RECORDING_MARKERS = ("마지막10분", "방종녹화", "전체녹화")
# 멤버 폴더 아래 날짜 폴더(YYYY-MM-DD)가 매일 생겨 폴더 수가 꾸준히 늘어나므로 넉넉히 둔다.
MAX_FOLDERS = 3000
MAX_FILES = 5000


def log(msg):
    print("[compress] " + str(msg), flush=True)


def mb(n):
    return f"{int(n or 0) / (1024 * 1024):.1f}MB"


# ---------------------------------------------------------------- 파일 판정


def is_mp4(info):
    name = str((info or {}).get("name") or "")
    mime = str((info or {}).get("mimeType") or "")
    return name.lower().endswith(".mp4") or mime == "video/mp4"


def name_stem(name):
    base = str(name or "")
    if base.lower().endswith(".mp4"):
        return base[:-4]
    return os.path.splitext(base)[0]


def is_compressed_file(info):
    """이미 압축한 파일인지 — appProperties.compressed=true 또는 파일명 끝 [압축]."""
    props = (info or {}).get("appProperties") or {}
    if str(props.get("compressed") or "").strip().lower() == "true":
        return True
    return bool(re.search(r"\[압축\]\s*$", name_stem((info or {}).get("name"))))


def is_full_recording_name(name):
    compact = str(name or "").replace(" ", "")
    return any(marker in compact for marker in FULL_RECORDING_MARKERS)


def is_target_clip(info):
    """압축 후보인지(나이 조건은 따로 본다) — 치지직 방종녹화 안의 mp4 클립만."""
    if not isinstance(info, dict):
        return False
    if info.get("trashed"):
        return False
    if str(info.get("mimeType") or "") == "application/vnd.google-apps.folder":
        return False
    if not is_mp4(info):
        return False
    if is_compressed_file(info):
        return False
    if is_full_recording_name(info.get("name")):
        return False
    return True


def compressed_filename(name):
    stem = name_stem(name)
    stem = re.sub(r"\s*\[압축\]\s*$", "", stem).strip()
    return f"{stem}{COMPRESS_SUFFIX}.mp4"


def parse_rfc3339_epoch(text):
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def age_days(info, now_s):
    created = parse_rfc3339_epoch((info or {}).get("createdTime"))
    if created is None:
        return None
    return max(0.0, (float(now_s) - created) / 86400.0)


def is_old_enough(info, days, now_s):
    age = age_days(info, now_s)
    if age is None:
        return False
    return age >= float(days)


# ---------------------------------------------------------------- ffprobe · ffmpeg


def parse_probe(data):
    if not isinstance(data, dict):
        return None
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    videos = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"]
    audios = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        for s in streams:
            try:
                duration = max(duration, float((s or {}).get("duration") or 0))
            except (TypeError, ValueError):
                pass
    audio_bitrate = 0
    for s in audios:
        try:
            audio_bitrate = max(audio_bitrate, int(s.get("bit_rate") or 0))
        except (TypeError, ValueError):
            pass
    return {
        "duration": duration,
        "video": len(videos),
        "audio": len(audios),
        "audio_bitrate": audio_bitrate,
    }


def probe_media(path, runner=subprocess.run):
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]
    try:
        proc = runner(cmd, capture_output=True, timeout=120)
    except FileNotFoundError:
        raise cut.CutError("ffprobe 가 없어요.")
    except subprocess.TimeoutExpired:
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    out = getattr(proc, "stdout", b"") or b""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    try:
        return parse_probe(json.loads(out))
    except Exception:
        return None


def compress_command(src_path, dst_path, probe):
    """드라이브 웹·iOS 어디서나 바로 재생되는 표준 H.264/AAC mp4 로 다시 인코딩."""
    probe = probe or {}
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        src_path,
        "-map",
        "0:v:0",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
    ]
    if int(probe.get("audio") or 0) > 0:
        if 0 < int(probe.get("audio_bitrate") or 0) <= 128000:
            cmd += ["-map", "0:a:0?", "-c:a", "copy"]
        else:
            cmd += ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    cmd += [dst_path]
    return cmd


def validate_reencode(orig_probe, new_probe, tolerance=DURATION_TOLERANCE):
    if not orig_probe or not new_probe:
        return False, "ffprobe 정보를 읽지 못했어요."
    if int(new_probe.get("video") or 0) < 1:
        return False, "압축 결과에 영상 스트림이 없어요."
    if int(orig_probe.get("audio") or 0) > 0 and int(new_probe.get("audio") or 0) < 1:
        return False, "압축 결과에 오디오 스트림이 없어요."
    d0 = float(orig_probe.get("duration") or 0)
    d1 = float(new_probe.get("duration") or 0)
    if d0 > 0 and abs(d1 - d0) > float(tolerance):
        return False, f"길이가 달라요 (원본 {d0:.1f}초 → 압축 {d1:.1f}초)."
    return True, ""


def file_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- 구글 드라이브


def list_folder_children(access_token, folder_id, http=cut.http_request):
    files, token, error = [], "", ""
    while True:
        query = urllib.parse.quote(f"'{cut._drive_query_escape(folder_id)}' in parents and trashed = false")
        fields = "nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime,parents,appProperties,md5Checksum)"
        url = (
            f"{DRIVE_API}/files?q={query}&fields={fields}&pageSize=1000"
            f"&supportsAllDrives=true&includeItemsFromAllDrives=false"
        )
        if token:
            url += "&pageToken=" + urllib.parse.quote(token)
        status, body, _ = http(
            url,
            headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
            timeout=60,
        )
        data = cut.parse_json(body)
        if status != 200 or not isinstance(data, dict):
            error = f"드라이브 목록 실패 (http {status})"
            break
        for item in data.get("files") or []:
            if isinstance(item, dict):
                files.append(item)
        token = str(data.get("nextPageToken") or "")
        if not token or len(files) >= MAX_FILES:
            break
    return files[:MAX_FILES], error


def scan_account_tree(access_token, http=cut.http_request):
    """`치지직 방종녹화` 최상단 폴더와 그 하위 폴더들(멤버 → YYYY-MM-DD 날짜 폴더까지)을 재귀적으로 훑는다.
    다른 최상단 폴더(X · YouTube · Instagram 등)는 아예 열지 않는다."""
    root_id = cut.find_folder(access_token, DRIVE_FOLDER_NAME, parent_id="root", http=http)
    if not root_id:
        return {"root_id": "", "files": [], "errors": [], "folders": 0}
    queue = [root_id]
    seen = set()
    files = []
    errors = []
    folder_count = 0
    while queue and folder_count < MAX_FOLDERS and len(files) < MAX_FILES:
        folder_id = queue.pop(0)
        if not folder_id or folder_id in seen:
            continue
        seen.add(folder_id)
        folder_count += 1
        children, err = list_folder_children(access_token, folder_id, http=http)
        if err:
            errors.append(err)
        for info in children:
            mime = str(info.get("mimeType") or "")
            name = str(info.get("name") or "")
            if mime == "application/vnd.google-apps.folder":
                if name.strip().lower() in SKIP_FOLDER_NAMES:
                    continue
                queue.append(str(info.get("id") or ""))
            else:
                item = dict(info)
                item["_folderId"] = folder_id
                files.append(item)
    return {"root_id": root_id, "files": files, "errors": errors, "folders": folder_count}


def download_file(access_token, file_id, dest_path, http=None):
    """드라이브 원본을 조각내 로컬 파일로 내려받는다(큰 영상도 메모리에 다 올리지 않음)."""
    url = f"{DRIVE_API}/files/{urllib.parse.quote(str(file_id))}?alt=media&supportsAllDrives=true"
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + str(access_token)})
    with urllib.request.urlopen(req, timeout=600) as res, open(dest_path, "wb") as out:
        shutil.copyfileobj(res, out, length=1024 * 1024)
    return os.path.getsize(dest_path)


def get_file_meta(access_token, file_id, http=cut.http_request):
    fields = "id,name,size,md5Checksum,parents,appProperties,trashed"
    url = (
        f"{DRIVE_API}/files/{urllib.parse.quote(str(file_id))}?fields={urllib.parse.quote(fields)}"
        f"&supportsAllDrives=true"
    )
    status, body, _ = http(
        url,
        headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
        timeout=30,
    )
    data = cut.parse_json(body)
    if status == 200 and isinstance(data, dict):
        return data
    return None


def patch_file(access_token, file_id, payload, http=cut.http_request):
    url = f"{DRIVE_API}/files/{urllib.parse.quote(str(file_id))}?fields=id,name,trashed,appProperties&supportsAllDrives=true"
    status, body, _ = http(
        url,
        method="PATCH",
        headers={
            "Authorization": "Bearer " + access_token,
            "Content-Type": "application/json; charset=UTF-8",
            "Accept": "application/json",
        },
        data=json.dumps(payload).encode("utf-8"),
        timeout=60,
    )
    data = cut.parse_json(body)
    return status in (200, 201) and isinstance(data, dict), status, data


def trash_file(access_token, file_id, http=cut.http_request):
    """영구 삭제가 아니라 휴지통으로 옮긴다(30일 안에 복구 가능)."""
    ok, _, _ = patch_file(access_token, file_id, {"trashed": True}, http=http)
    return ok


def drive_accounts(env_obj, token_getter=cut.google_access_token, http=cut.http_request):
    client_id = str(env_obj.get("GOOGLE_CLIENT_ID") or "").strip()
    client_secret = str(env_obj.get("GOOGLE_CLIENT_SECRET") or "").strip()
    defs = [
        ("primary", "yongjiarc@gmail.com", str(env_obj.get("GOOGLE_DRIVE_REFRESH_TOKEN") or "").strip()),
        ("backup", "tabilove.0907.bboong@gmail.com", str(env_obj.get("GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP") or "").strip()),
    ]
    accounts = []
    for kind, email, refresh in defs:
        if not refresh:
            continue
        token = token_getter(client_id, client_secret, refresh, http=http)
        if token:
            accounts.append({"kind": kind, "email": email, "token": token})
        else:
            log(f"{kind}({email}) 토큰 발급 실패 — 건너뜀")
    return accounts


# ---------------------------------------------------------------- 한 파일 압축·교체


def compress_one(
    account,
    info,
    workdir,
    *,
    runner=subprocess.run,
    http=cut.http_request,
    downloader=download_file,
    uploader=cut.upload_file_resumable,
    prober=probe_media,
):
    """파일 하나를 내려받아 → 재인코딩 → 검증 → 업로드 → MD5/크기 확인 → 원본 휴지통."""
    token = account["token"]
    file_id = str(info.get("id") or "")
    name = str(info.get("name") or "")
    orig_size_hint = int(info.get("size") or 0)
    local_orig = os.path.join(workdir, "original.mp4")
    local_new = os.path.join(workdir, "compressed.mp4")
    for path in (local_orig, local_new):
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    try:
        downloader(token, file_id, local_orig, http=http)
    except Exception as e:  # noqa: BLE001
        return {"status": "failed", "name": name, "reason": f"다운로드 실패: {type(e).__name__}: {e}"}
    if not os.path.exists(local_orig) or os.path.getsize(local_orig) <= 0:
        return {"status": "failed", "name": name, "reason": "다운로드한 파일이 비어 있어요."}
    orig_size = os.path.getsize(local_orig) or orig_size_hint

    orig_probe = prober(local_orig, runner=runner)
    if not orig_probe or int(orig_probe.get("video") or 0) < 1:
        return {"status": "failed", "name": name, "reason": "원본 영상 정보를 읽지 못했어요."}

    cmd = compress_command(local_orig, local_new, orig_probe)
    try:
        proc = runner(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=max(600, int(orig_probe.get("duration") or 0) * 6),
        )
    except subprocess.TimeoutExpired:
        return {"status": "failed", "name": name, "reason": "ffmpeg 재인코딩 시간이 너무 오래 걸려요."}
    except FileNotFoundError:
        return {"status": "failed", "name": name, "reason": "ffmpeg 이 없어요."}
    if getattr(proc, "returncode", 1) != 0 or not os.path.exists(local_new) or os.path.getsize(local_new) <= 1000:
        tail = (getattr(proc, "stderr", b"") or b"")[-240:]
        if isinstance(tail, bytes):
            tail = tail.decode("utf-8", "replace")
        return {"status": "failed", "name": name, "reason": f"ffmpeg 실패 (code {getattr(proc, 'returncode', '?')}) {tail}".strip()}

    new_size = os.path.getsize(local_new)
    if new_size >= orig_size * (1 - MIN_SAVING_RATIO):
        return {
            "status": "skipped",
            "name": name,
            "reason": f"절감 부족 ({mb(orig_size)} → {mb(new_size)})",
            "origSize": orig_size,
            "newSize": new_size,
        }

    new_probe = prober(local_new, runner=runner)
    valid, reason = validate_reencode(orig_probe, new_probe)
    if not valid:
        return {"status": "failed", "name": name, "reason": reason}

    local_md5 = file_md5(local_new)
    folder_id = str(info.get("_folderId") or ((info.get("parents") or [""])[0]) or "")
    props = {"compressed": "true", "original_bytes": str(orig_size)}
    new_name = compressed_filename(name)
    try:
        uploaded = uploader(token, local_new, new_name, folder_id=folder_id, http=http, app_properties=props)
    except Exception as e:  # noqa: BLE001
        return {"status": "failed", "name": name, "reason": f"업로드 실패: {type(e).__name__}: {e}"}
    new_id = str((uploaded or {}).get("id") or "")
    if not new_id:
        return {"status": "failed", "name": name, "reason": "업로드한 파일 id 가 없어요."}

    # 새 파일 검증 — 드라이브 메타의 크기·MD5 가 로컬과 같아야만 원본을 옮긴다.
    meta = get_file_meta(token, new_id, http=http)
    remote_size = int((meta or {}).get("size") or (uploaded or {}).get("size") or 0)
    remote_md5 = str((meta or {}).get("md5Checksum") or (uploaded or {}).get("md5Checksum") or "")
    verified = bool(meta) and remote_size == new_size and bool(remote_md5) and remote_md5.lower() == local_md5.lower()
    if not verified:
        trash_file(token, new_id, http=http)
        return {
            "status": "failed",
            "name": name,
            "reason": f"업로드 검증 실패 (크기 {remote_size}/{new_size} · MD5 {'일치' if remote_md5.lower() == local_md5.lower() else '불일치'})",
        }

    if not trash_file(token, file_id, http=http):
        # 원본을 못 옮겼으면 새 파일을 되돌린다(복구 가능한 휴지통).
        trash_file(token, new_id, http=http)
        return {"status": "failed", "name": name, "reason": "원본을 휴지통으로 옮기지 못해 새 파일을 되돌렸어요."}

    return {
        "status": "compressed",
        "name": name,
        "newName": new_name,
        "origId": file_id,
        "newId": new_id,
        "origSize": orig_size,
        "newSize": new_size,
        "saved": orig_size - new_size,
        "link": str((uploaded or {}).get("webViewLink") or ""),
    }


# ---------------------------------------------------------------- 요약 DM


def build_summary_payload(summary, days):
    compressed = summary.get("compressed") or []
    failed = summary.get("failed") or []
    saved = sum(int(i.get("saved") or 0) for i in compressed)
    before = sum(int(i.get("origSize") or 0) for i in compressed)
    after = sum(int(i.get("newSize") or 0) for i in compressed)
    lines = [f"**기준** · {days}일 지난 치지직 클립 · 압축 {len(compressed)}건 · 실패 {len(failed)}건"]
    if compressed:
        pct = round(saved / before * 100, 1) if before else 0
        lines.append(f"**용량** · {mb(before)} → {mb(after)} · **{mb(saved)} 절감 ({pct}%)**")
    for acc in summary.get("accounts") or []:
        if int(acc.get("compressed") or 0) or int(acc.get("failed") or 0):
            lines.append(
                f"• `{acc.get('email','')}` — 압축 {acc.get('compressed', 0)}건 · {mb(acc.get('saved', 0))} 절감 · 실패 {acc.get('failed', 0)}건"
            )
    if failed:
        lines.append("")
        for item in failed[:10]:
            lines.append(f"❌ {item.get('name', '')} — {str(item.get('reason', ''))[:200]}")
        if len(failed) > 10:
            lines.append(f"… 외 {len(failed) - 10}건")
    embed = {
        "title": "🗜️ 오래된 치지직 클립 자동 압축",
        "color": 0x57F287 if not failed else 0xED4245,
        "description": "\n".join(lines)[:4000],
        "footer": {"text": "compress-old-clips · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def build_error_payload(reason):
    return {
        "embeds": [
            {
                "title": "❌ 오래된 치지직 클립 압축 실패",
                "color": 0xED4245,
                "description": f"• {str(reason)[:1000]}",
                "footer": {"text": "compress-old-clips · chzzk-vod-worker"},
            }
        ],
        "allowed_mentions": {"parse": []},
    }


# ---------------------------------------------------------------- main


def run(
    env_obj=None,
    runner=subprocess.run,
    http=cut.http_request,
    token_getter=cut.google_access_token,
    dm_sender=cut.send_dm,
    now=None,
    downloader=download_file,
    uploader=cut.upload_file_resumable,
    prober=probe_media,
):
    env_obj = env_obj if env_obj is not None else os.environ
    days = max(0, cut.parse_int(env_obj.get("DAYS"), DEFAULT_DAYS))
    dry_run = str(env_obj.get("DRY_RUN") or "").lower() in ("1", "true", "yes", "on")
    user_id = str(env_obj.get("DISCORD_USER_ID") or "").strip() or DEFAULT_DISCORD_USER_ID
    bot_token = str(env_obj.get("DISCORD_BOT_TOKEN") or "").strip()
    now_s = float(now) if now is not None else time.time()

    accounts = drive_accounts(env_obj, token_getter=token_getter, http=http)
    if not accounts:
        raise cut.CutError("구글 드라이브 계정 토큰을 만들지 못했어요.")

    result = {
        "ok": True,
        "dry_run": dry_run,
        "days": days,
        "scanned": 0,
        "targets": 0,
        "compressed": [],
        "skipped": [],
        "failed": [],
        "errors": [],
        "accounts": [],
    }

    for account in accounts:
        email = account["email"]
        acc = {
            "kind": account["kind"],
            "email": email,
            "scanned": 0,
            "clips": 0,
            "old": 0,
            "compressed": 0,
            "saved": 0,
            "failed": 0,
            "skipped": 0,
        }
        result["accounts"].append(acc)
        tree = scan_account_tree(account["token"], http=http)
        if tree["errors"]:
            result["errors"].extend(tree["errors"])
            result["ok"] = False
        if not tree["root_id"]:
            log(f"{email}: '{DRIVE_FOLDER_NAME}' 폴더가 없어요 — 건너뜀")
            continue

        files = tree["files"]
        acc["scanned"] = len(files)
        result["scanned"] += len(files)
        clips = [f for f in files if is_target_clip(f)]
        acc["clips"] = len(clips)
        targets = [f for f in clips if is_old_enough(f, days, now_s)]
        acc["old"] = len(targets)
        result["targets"] += len(targets)
        already = sum(1 for f in files if is_mp4(f) and is_compressed_file(f))
        full = sum(1 for f in files if is_mp4(f) and is_full_recording_name(f.get("name")))
        log(
            f"{email}: 스캔 {len(files)}개 · 클립 후보 {len(clips)}개 · {days}일 지난 대상 {len(targets)}개 · "
            f"아직 어린 클립 {len(clips) - len(targets)}개 · 전체녹화 제외 {full}개 · 이미 압축 {already}개"
        )

        if dry_run:
            total = 0
            for info in targets:
                size = int(info.get("size") or 0)
                total += size
                age = age_days(info, now_s)
                age_text = f"{age:.1f}일 전 생성" if age is not None else "생성시각 모름"
                log(f"[dry-run] {email} · {info.get('name')} · {mb(size)} · {age_text}")
            if targets:
                low, high = int(total * EST_SAVING_LOW), int(total * EST_SAVING_HIGH)
                log(
                    f"[dry-run] {email}: 대상 {len(targets)}개 · 원본 {mb(total)} · "
                    f"예상 절감 {mb(low)}~{mb(high)} ({int(EST_SAVING_LOW * 100)}~{int(EST_SAVING_HIGH * 100)}% 가정)"
                )
            continue

        if not targets:
            continue

        with tempfile.TemporaryDirectory(prefix="chzzk-compress-") as workdir:
            for info in targets:
                name = str(info.get("name") or "")
                log(f"압축 시작: {email} · {name} ({mb(int(info.get('size') or 0))})")
                try:
                    out = compress_one(
                        account,
                        info,
                        workdir,
                        runner=runner,
                        http=http,
                        downloader=downloader,
                        uploader=uploader,
                        prober=prober,
                    )
                except cut.CutError as e:
                    out = {"status": "failed", "name": name, "reason": str(e)}
                except Exception as e:  # noqa: BLE001
                    out = {"status": "failed", "name": name, "reason": f"{type(e).__name__}: {e}"}

                if out.get("status") == "compressed":
                    result["compressed"].append({**out, "email": email})
                    acc["compressed"] += 1
                    acc["saved"] += int(out.get("saved") or 0)
                    log(
                        f"압축 완료: {name} → {out.get('newName')} · "
                        f"{mb(out.get('origSize'))} → {mb(out.get('newSize'))} ({mb(out.get('saved'))} 절감)"
                    )
                elif out.get("status") == "skipped":
                    result["skipped"].append({**out, "email": email})
                    acc["skipped"] += 1
                    log(f"건너뜀: {name} — {out.get('reason', '')}")
                else:
                    result["failed"].append({**out, "email": email})
                    acc["failed"] += 1
                    result["ok"] = False
                    log(f"실패: {name} — {out.get('reason', '')}")

    result["saved_bytes"] = sum(int(i.get("saved") or 0) for i in result["compressed"])
    result["dm_sent"] = False
    if not dry_run and (result["compressed"] or result["failed"]):
        payload = build_summary_payload(result, days)
        result["dm_sent"] = bool(dm_sender(bot_token, user_id, payload))
        log(f"디스코드 DM {'보냄' if result['dm_sent'] else '실패'}")
    elif not dry_run:
        log("압축할 대상이 없어요 — 조용히 끝냅니다.")
    return result


def main():
    dry_run = str(os.environ.get("DRY_RUN") or "").lower() in ("1", "true", "yes", "on")
    try:
        out = run()
        brief = {k: v for k, v in out.items() if k not in ("compressed", "skipped", "failed")}
        log("끝: " + json.dumps(brief, ensure_ascii=False))
        return 0 if out.get("ok") else 1
    except cut.CutError as e:
        log("실패: " + str(e))
        if not dry_run:
            token = cut.env("DISCORD_BOT_TOKEN")
            user_id = cut.env("DISCORD_USER_ID") or DEFAULT_DISCORD_USER_ID
            if token:
                cut.send_dm(token, user_id, build_error_payload(str(e)))
        return 1
    except Exception as e:  # noqa: BLE001
        log(f"예상 밖 오류: {type(e).__name__}: {e}")
        if not dry_run:
            token = cut.env("DISCORD_BOT_TOKEN")
            user_id = cut.env("DISCORD_USER_ID") or DEFAULT_DISCORD_USER_ID
            if token:
                cut.send_dm(token, user_id, build_error_payload(f"예상 밖 오류: {e}"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
