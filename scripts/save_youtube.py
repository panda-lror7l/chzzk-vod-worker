#!/usr/bin/env python3
"""유튜브 영상·쇼츠를 yt-dlp 로 내려받아 구글 드라이브에 저장한다.

GitHub Actions `.github/workflows/save-youtube.yml` (workflow_dispatch) 에서 돈다.

입력 (환경변수)
  YOUTUBE_URL                          유튜브 영상·쇼츠 주소
  FOLDER                               드라이브 최상단 폴더 이름 (기본 YouTube)
  MAX_HEIGHT                           최대 화질 높이 (기본 1080)
  GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
  GOOGLE_DRIVE_REFRESH_TOKEN           기본 드라이브(yongjiarc@gmail.com)
  GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP    예비 드라이브(tabilove.0907.bboong@gmail.com)
"""

import json
import os
import subprocess
import sys
import tempfile

import cut
import save_video

DEFAULT_FOLDER = "YouTube"
DEFAULT_MAX_HEIGHT = 1080
DRIVE_FOLDER_URL = "https://drive.google.com/drive/folders/{folder_id}"
DRIVE_FILE_URL = "https://drive.google.com/file/d/{file_id}/view"
PROBE_TIMEOUT = 180
DOWNLOAD_TIMEOUT = 3600


class SaveYoutubeError(Exception):
    pass


def log(msg):
    print("[save-youtube] " + str(msg), flush=True)


def parse_max_height(value):
    try:
        height = int(str(value or "").strip())
    except ValueError:
        height = 0
    if height <= 0:
        return DEFAULT_MAX_HEIGHT
    return max(144, min(height, 4320))


def run_ytdlp(cmd, timeout):
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SaveYoutubeError("yt-dlp 가 시간 안에 끝나지 않았어요.")
    for line in (proc.stderr or "").splitlines():
        line = line.strip()
        if line:
            log("yt-dlp: " + line)
    return proc


def probe(url):
    proc = run_ytdlp(
        [sys.executable, "-m", "yt_dlp", "-J", "--no-playlist", "--no-warnings", url],
        timeout=PROBE_TIMEOUT,
    )
    if proc.returncode != 0:
        raise SaveYoutubeError(save_video.ytdlp_error_message(proc, "youtube"))
    text = (proc.stdout or "").strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    break
                except ValueError:
                    continue
    if not isinstance(data, dict):
        raise SaveYoutubeError("영상 정보를 읽지 못했어요.")
    return data


def download(url, dest_dir, base_name, max_height):
    template = os.path.join(dest_dir, base_name + ".%(ext)s")
    fmt = f"bv*[height<={max_height}][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b"
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--no-warnings",
        "--no-progress",
        "-f",
        fmt,
        "-S",
        f"res:{max_height},ext:mp4:m4a",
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
    proc = run_ytdlp(cmd, timeout=DOWNLOAD_TIMEOUT)
    out_text = proc.stdout or ""
    file_path = ""
    for line in reversed([ln.strip() for ln in out_text.splitlines() if ln.strip()]):
        if os.path.exists(line):
            file_path = line
            break
    if proc.returncode != 0 or not file_path:
        raise SaveYoutubeError(save_video.ytdlp_error_message(proc, "youtube"))
    size = os.path.getsize(file_path)
    if size <= 0:
        raise SaveYoutubeError("내려받은 영상이 비어 있어요.")
    return size, file_path


def write_summary(summary):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        "### YouTube → Google Drive",
        "",
        "| 항목 | 값 |",
        "| --- | --- |",
        f"| 제목 | {summary['title']} |",
        f"| 채널 | {summary['author']} |",
        f"| 파일명 | {summary['name']} |",
        f"| 용량 | {save_video.fmt_size(summary['size'])} ({summary['size']} bytes) |",
        f"| 화질 | {summary['quality']} |",
        f"| 폴더 | {summary['folder']} |",
        f"| 드라이브 계정 | {summary['drive_email']} |",
        f"| 파일 ID | {summary['file_id']} |",
        f"| 링크 | {summary['link']} |",
    ]
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError as e:
        log(f"요약 작성 실패: {e}")


def run():
    raw_url = str(os.environ.get("YOUTUBE_URL") or "").strip()
    target = save_video.parse_youtube_url(raw_url)
    if not target:
        raise SaveYoutubeError(
            "`youtube.com/watch?v=…` · `youtu.be/…` · `youtube.com/shorts/…` 같은 유튜브 주소를 넣어 주세요."
        )
    max_height = parse_max_height(os.environ.get("MAX_HEIGHT"))
    folder_name = save_video.normalize_folder_name(os.environ.get("FOLDER"), default=DEFAULT_FOLDER)

    meta = probe(target["url"])
    author, title = save_video.ytdlp_author_title(meta, "youtube")
    name = save_video.build_ytdlp_filename(meta, "youtube", target, author=author, title=title)
    source_url = str(meta.get("webpage_url") or target["url"])
    log(f"유튜브 {source_url} · {title or name} · {name} · 최대 {max_height}p")

    with tempfile.TemporaryDirectory(prefix="youtube-save-") as workdir:
        base = name[:-4] if name.lower().endswith(".mp4") else name
        size, file_path = download(target["url"], workdir, base, max_height)
        width, height = save_video.ffprobe_video_size(file_path)
        quality = f"{save_video.quality_pixels(width, height)}p" if width and height else ""
        note = save_video.ensure_iphone_h264(file_path)
        action = note.get("action")
        if action == "failed":
            raise SaveYoutubeError("아이폰용 H.264로 변환하지 못했어요.")
        if action in ("transcoded", "remuxed", "audio"):
            size = os.path.getsize(file_path)
            log(
                f"아이폰 H.264 {action} · {note.get('video') or '?'}/{note.get('pix_fmt') or '?'}/"
                f"{note.get('audio') or '없음'} · {save_video.fmt_size(size)}"
            )
        log(f"내려받음 {name} · {quality or '화질 ?'} · {save_video.fmt_size(size)}")

        account = cut.pick_drive_account(os.environ, size)
        log(f"드라이브 계정 {account['kind']} · {account['email']} · 남은 {account['quota']['free'] / (1024 ** 3):.2f}GB")
        folder_id = cut.ensure_folder(account["token"], name=folder_name, parent_id="root")
        uploaded = cut.upload_file_resumable(account["token"], file_path, name, folder_id=folder_id)
        link = uploaded.get("webViewLink") or (
            DRIVE_FILE_URL.format(file_id=uploaded["id"]) if uploaded.get("id") else ""
        )
        log(f"업로드 완료 {uploaded['name']} → {link}")

    summary = {
        "title": title,
        "author": author,
        "name": uploaded["name"],
        "size": uploaded.get("size") or size,
        "quality": quality,
        "folder": folder_name,
        "folder_id": folder_id,
        "folder_link": DRIVE_FOLDER_URL.format(folder_id=folder_id),
        "drive_email": account["email"],
        "file_id": uploaded["id"],
        "link": link,
        "source_url": source_url,
        "h264": action,
    }
    write_summary(summary)
    log("끝: " + json.dumps(summary, ensure_ascii=False))
    return summary


def main():
    try:
        run()
        return 0
    except (SaveYoutubeError, save_video.SaveVideoError, cut.CutError) as e:
        log("실패: " + str(e))
        return 1
    except Exception as e:  # noqa: BLE001
        log(f"예상 밖 오류: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
