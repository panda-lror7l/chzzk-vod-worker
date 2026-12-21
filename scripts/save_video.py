#!/usr/bin/env python3
"""X(트위터) 게시물 영상을 최고 화질로 구글 드라이브 최상단 X 폴더에 저장하고 디스코드 DM으로 알린다.

GitHub Actions `.github/workflows/save-video.yml` (workflow_dispatch) 에서 돈다.

입력 (환경변수)
  URL                 X/트위터 게시물 주소 (x.com/.../status/..., twitter.com, fxtwitter 등)
  FILE_NAME           저장할 파일 이름 (선택, 생략 시 @작성자 날짜 요약.mp4)
  FOLDER              드라이브 최상단 폴더 이름 (기본 X)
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
DRIVE_FOLDER_URL = "https://drive.google.com/drive/folders/{folder_id}"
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


class SaveVideoError(Exception):
    pass


def env(name, default=""):
    return str(os.environ.get(name) or default).strip()


def log(msg):
    print("[save-video] " + str(msg), flush=True)


def parse_x_status_url(raw):
    """X/트위터 게시물 주소에서 {username, id, url} 을 꺼낸다. 잘못된 주소면 None."""
    text = str(raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{5,25}", text):
        return {"username": "", "id": text, "url": f"https://x.com/i/status/{text}"}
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


def build_filenames(tweet, count, custom_name=""):
    """저장할 파일 이름 목록. 여러 개면 끝에 번호를 붙인다."""
    author = (tweet or {}).get("author") or {}
    screen_name = str(author.get("screen_name") or "").strip().lstrip("@")
    base = safe_name(custom_name)
    if base.lower().endswith(".mp4"):
        base = base[:-4].strip(" .")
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


def normalize_folder_name(value):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(value or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:60].strip(" .") or DEFAULT_FOLDER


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


def build_dm_payload(info):
    """info: {screen_name, author_name, tweet_url, tweet_text, results:[{name, link, size, quality}], drive_email, folder_name, folder_link, failed}"""
    screen_name = str(info.get("screen_name") or "").strip()
    tweet_url = str(info.get("tweet_url") or "")
    results = info.get("results") or []
    failed = info.get("failed") or []
    folder_name = str(info.get("folder_name") or DEFAULT_FOLDER)
    folder_link = str(info.get("folder_link") or "")
    drive_email = str(info.get("drive_email") or "")

    lines = []
    if tweet_url:
        who = f"@{screen_name}" if screen_name else "X 게시물"
        lines.append(f"**게시물** · [{who}]({tweet_url})")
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
    embed = {
        "title": f"📥 영상저장 완료 · @{screen_name}" if screen_name else "📥 영상저장 완료",
        "url": results[0]["link"] if results and results[0].get("link") else tweet_url or None,
        "color": 0x5865F2 if not failed else 0xED4245,
        "description": "\n".join(lines)[:4000],
        "footer": {"text": "영상저장 · chzzk-vod-worker"},
    }
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def build_error_payload(tweet_url, reason):
    return {
        "embeds": [
            {
                "title": "❌ 영상저장 실패",
                "url": tweet_url or None,
                "color": 0xED4245,
                "description": f"• {str(reason)[:1000]}",
                "footer": {"text": "영상저장 · chzzk-vod-worker"},
            }
        ],
        "allowed_mentions": {"parse": []},
    }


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
    target = parse_x_status_url(raw_url)
    if not target:
        raise SaveVideoError("X 게시물 주소를 찾지 못했어요.")
    custom_name = str(env_obj.get("FILE_NAME") or "").strip()
    folder_name = normalize_folder_name(env_obj.get("FOLDER"))
    user_id = str(env_obj.get("DISCORD_USER_ID") or "").strip()
    bot_token = str(env_obj.get("DISCORD_BOT_TOKEN") or "").strip()
    dry_run = str(env_obj.get("DRY_RUN") or "").lower() in ("1", "true", "yes", "on")

    tweet = fetch_tweet(target, http=http)
    videos = collect_videos(tweet)
    if not videos:
        raise SaveVideoError("게시물에 저장할 영상·GIF가 없어요.")

    author = tweet.get("author") or {}
    screen_name = str(author.get("screen_name") or target.get("username") or "").strip().lstrip("@")
    tweet_url = str(tweet.get("url") or target["url"])
    names = build_filenames(tweet, len(videos), custom_name=custom_name)
    log(f"게시물 {tweet_url} · 영상 {len(videos)}개 · {', '.join(names)}")

    results = []
    failures = []
    with tempfile.TemporaryDirectory(prefix="x-video-") as workdir:
        downloaded = []
        for name, item in zip(names, videos):
            source = item["source"]
            dest = os.path.join(workdir, name)
            try:
                size = download_media(source, dest, downloader=downloader, runner=runner)
                downloaded.append((name, dest, source, size))
                log(f"내려받음 {name} · {quality_label(source) or '화질 ?'} · {fmt_size(size)} ({source['kind']})")
            except SaveVideoError as e:
                failures.append(f"{name}: {e}")

        if dry_run:
            return {
                "ok": not failures,
                "dry_run": True,
                "folder": folder_name,
                "downloaded": [
                    {"name": name, "size": size, "quality": quality_label(source), "kind": source["kind"]}
                    for name, _, source, size in downloaded
                ],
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
                "screen_name": screen_name,
                "tweet_url": tweet_url,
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
        "uploaded": len(results),
        "failures": failures,
        "dm_sent": sent,
        "folder_id": folder_id,
        "folder_link": folder_link,
        "results": results,
    }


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
            target = parse_x_status_url(env("URL"))
            cut.send_dm(token, user_id, build_error_payload(target["url"] if target else "", str(e)))
        return 1
    except Exception as e:  # noqa: BLE001
        log(f"예상 밖 오류: {type(e).__name__}: {e}")
        token = env("DISCORD_BOT_TOKEN")
        user_id = env("DISCORD_USER_ID")
        if token and user_id:
            target = parse_x_status_url(env("URL"))
            cut.send_dm(token, user_id, build_error_payload(target["url"] if target else "", f"예상 밖 오류: {e}"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
