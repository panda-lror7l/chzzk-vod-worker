#!/usr/bin/env python3
"""Kaggle 비공개 노트북(chzzk-highlight-transcriber-t4x2) 자동 실행 파이프라인.

흐름
  1. `kaggle/chzzk-highlight-transcriber/chzzk_highlight_transcriber.ipynb` 사본의 설정 셀
     (`CHZZK_OVERRIDE = {...}`)에 이번 실행 값을 넣는다. 저장소의 원본 파일은 바꾸지 않는다.
  2. `kernel-metadata.json` 이 Private(`is_private: true`) · GPU T4 x2 · Internet ON 인지
     확인한다. 하나라도 어긋나면 push 하지 않고 멈춘다.
  3. `kaggle kernels push -p <tmp>` → 버전 번호 확인.
  4. 20~30초 간격으로 `kaggle kernels status` 를 확인하며 완료까지 기다린다
     (기본 25분, 최대 90분).
  5. `kaggle kernels output` 으로 결과를 내려받아 필수 파일 5종을 확인한다.
  6. `--upload-media-vault` 면 Modal media-vault `transcripts/Chzzk/<채널>/<날짜>/` 에
     `MEDIA_VAULT_TOKEN`(Bearer)으로 올리고 sha256·size 를 확인한다.
  7. `GITHUB_STEP_SUMMARY` 에 한국어 요약을 적는다.

환경변수
  KAGGLE_API_TOKEN    Kaggle API 토큰 (GitHub Secret)
  MEDIA_VAULT_TOKEN   Modal media-vault Bearer 토큰 (GitHub Secret — 없으면 업로드만 건너뜀)
  MEDIA_VAULT_URL     media-vault 주소 덮어쓰기 (선택)
  GITHUB_STEP_SUMMARY Actions 스텝 요약 파일 경로 (선택)

비밀값은 출력·로그·요약에 적지 않는다.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REQUIRED_FILES = ("summary.md", "highlights.json", "transcript.srt", "transcript.json", "chapters.json")
MODAL_VAULT_URL = "https://tabilove-0907-bboong--media-vault-api.us-east.modal.run"
MEDIA_VAULT_ROOT = "transcripts/Chzzk"
VAULT_MAX_SEGMENT_BYTES = 180
DEFAULT_TIMEOUT_MINUTES = 25.0
MAX_TIMEOUT_MINUTES = 90.0
DEFAULT_POLL_INTERVAL = 25.0
KST = timezone(timedelta(hours=9))

OVERRIDE_RE = re.compile(r"^CHZZK_OVERRIDE\s*=\s*\{.*\}\s*$", re.MULTILINE)
PUSH_VERSION_RE = re.compile(r"Kernel version\s+(\d+)\s+successfully\s+(?:pushed|saved)")
STATUS_RE = re.compile(r'has status\s+"?([A-Za-z_.]+)"?')
STATUS_ENUM_RE = re.compile(r"KernelWorkerStatus\.([A-Z_]+)")
FAILURE_RE = re.compile(r'Failure message:\s*"([^"]*)"')

RUNNING_STATUSES = {"queued", "pending", "running", "new_script", "starting", "creating"}
COMPLETE_STATUSES = {"complete"}
FAILED_STATUSES = {"error", "cancel_requested", "cancel_acknowledged", "canceled", "cancelled"}


class DispatchError(RuntimeError):
    """파이프라인 실패의 공통 부모."""


class KernelRunError(DispatchError):
    """Kaggle push/실행 실패."""

    def __init__(self, message: str, status: str = ""):
        super().__init__(message)
        self.status = status


class KernelTimeoutError(KernelRunError):
    """Kaggle 실행 대기 시간 초과."""


class OutputValidationError(DispatchError):
    """내려받은 결과 파일이 기대와 다름."""


class MediaVaultError(DispatchError):
    """media-vault 업로드 실패."""


def log(msg: str) -> None:
    print(str(msg), flush=True)


def fmt_duration(seconds: float) -> str:
    s = max(0, int(round(float(seconds or 0))))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}시간 {m}분 {sec}초"
    if m:
        return f"{m}분 {sec}초"
    return f"{sec}초"


# ---------------------------------------------------------------------------
# 입력값 · 설정 셀 패치
# ---------------------------------------------------------------------------
def parse_vod_ids(raw) -> list[str]:
    """'16897093, 16897094' 또는 URL 목록 → 다시보기 번호 목록(중복 제거)."""
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = re.split(r"[,\s]+", str(raw or "").strip())
    ids: list[str] = []
    for part in parts:
        part = str(part or "").strip()
        if not part:
            continue
        m = re.search(r"/videos?/(\d+)", part) or re.search(r"videoNo=(\d+)", part)
        if m:
            vid = m.group(1)
        elif re.fullmatch(r"\d{1,12}", part):
            vid = part
        else:
            raise ValueError(f"치지직 다시보기 번호를 찾지 못했어요: {part!r}")
        if vid not in ids:
            ids.append(vid)
    if not ids:
        raise ValueError("다시보기 번호가 비어 있어요")
    return ids


def parse_time_to_sec(value):
    """None / '' / 초(숫자) / 'MM:SS' / 'HH:MM:SS' → 초(int) 또는 None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    s = str(value).strip()
    if not s or s.lower() in ("none", "null"):
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return max(0, int(float(s)))
    parts = s.split(":")
    if len(parts) in (2, 3) and all(re.fullmatch(r"\d+(?:\.\d+)?", p) for p in parts):
        nums = [float(p) for p in parts]
        if len(nums) == 2:
            return max(0, int(nums[0] * 60 + nums[1]))
        return max(0, int(nums[0] * 3600 + nums[1] * 60 + nums[2]))
    raise ValueError(f"시간 형식이 올바르지 않아요: {value!r} (예: '2:26:44' 또는 '02:26:44' 또는 8844)")


def parse_top_k(value):
    """빈 값이면 None(노트북 기본값), 아니면 1~30 정수."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if not re.fullmatch(r"\d+", s):
        raise ValueError(f"top_k 는 1~30 사이 정수여야 해요: {value!r}")
    k = int(s)
    if not 1 <= k <= 30:
        raise ValueError(f"top_k 는 1~30 사이여야 해요: {value!r}")
    return k


def parse_resume_version(value):
    """빈 값이면 None, 아니면 1 이상 정수 (이미 push 된 Kaggle 버전 이어받기)."""
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    if s.startswith("v"):
        s = s[1:]
    if not re.fullmatch(r"\d+", s):
        raise ValueError(f"resume_version 은 1 이상의 정수여야 해요: {value!r}")
    v = int(s)
    if v < 1:
        raise ValueError(f"resume_version 은 1 이상이어야 해요: {value!r}")
    return v


def build_override(vod_ids, time_start=None, time_end=None, top_k=None) -> dict:
    """노트북 설정 셀의 CHZZK_OVERRIDE 에 넣을 값.

    업로드는 GitHub Actions 쪽에서 하므로 노트북 자체의 media-vault 업로드는 항상 끈다.
    """
    ids = [str(v) for v in vod_ids]
    if not ids:
        raise ValueError("다시보기 번호가 비어 있어요")
    override: dict = {"VOD_IDS": ids, "UPLOAD_TO_MEDIA_VAULT": False}
    t0 = parse_time_to_sec(time_start)
    t1 = parse_time_to_sec(time_end)
    if t0 is not None:
        override["TIME_START"] = t0
    if t1 is not None:
        override["TIME_END"] = t1
    if t0 is not None and t1 is not None and t1 <= t0:
        raise ValueError(f"time_end({t1}초)는 time_start({t0}초)보다 커야 해요")
    if top_k is not None:
        override["TOP_K_HIGHLIGHTS"] = int(top_k)
    return override


def _py_literal(value) -> str:
    """노트북 코드에 그대로 넣을 파이썬 리터럴.

    json.dumps 를 쓰면 불리언이 ``false`` 로 나와 파이썬에서 NameError 가 나므로
    repr 기반으로 직렬화한다(문자열·리스트·정수·불리언·None 모두 그대로 유효한 파이썬).
    """
    return repr(value)


def patch_notebook(nb: dict, override: dict) -> dict:
    """노트북 사본의 설정 셀에서 CHZZK_OVERRIDE 한 줄만 바꿔 끼운다."""
    patched = copy.deepcopy(nb)
    payload = "CHZZK_OVERRIDE = " + _py_literal(override)
    hits = []
    for idx, cell in enumerate(patched.get("cells") or []):
        if cell.get("cell_type") != "code":
            continue
        src = "".join(cell.get("source") or [])
        if OVERRIDE_RE.search(src):
            new_src = OVERRIDE_RE.sub(lambda _m: payload, src, count=1)
            cell["source"] = new_src.splitlines(keepends=True)
            hits.append(idx)
    if len(hits) != 1:
        raise DispatchError(
            f"노트북 설정 셀에서 CHZZK_OVERRIDE 훅을 정확히 1개 찾지 못했어요 (찾음: {len(hits)})"
        )
    return patched


def validate_metadata(meta: dict, expected_kernel: str | None = None) -> dict:
    """kernel-metadata.json 이 '비공개 · GPU T4 x2 · Internet ON' 인지 확인한다."""
    if not isinstance(meta, dict):
        raise DispatchError("kernel-metadata.json 형식이 올바르지 않아요")
    problems = []
    if meta.get("is_private") is not True:
        problems.append("is_private 가 true 가 아님 — 비공개 노트북만 push 합니다")
    if meta.get("enable_gpu") is not True:
        problems.append("enable_gpu 가 true 가 아님")
    if meta.get("enable_internet") is not True:
        problems.append("enable_internet 이 true 가 아님")
    if str(meta.get("machine_shape") or "") != "NvidiaTeslaT4":
        problems.append(f"machine_shape 이 NvidiaTeslaT4(GPU T4 x2)가 아님: {meta.get('machine_shape')!r}")
    if str(meta.get("language") or "") != "python":
        problems.append(f"language 가 python 이 아님: {meta.get('language')!r}")
    if str(meta.get("kernel_type") or "") != "notebook":
        problems.append(f"kernel_type 이 notebook 이 아님: {meta.get('kernel_type')!r}")
    if not str(meta.get("code_file") or "").strip():
        problems.append("code_file 이 비어 있음")
    if expected_kernel and meta.get("id") != expected_kernel:
        problems.append(f"id({meta.get('id')!r})가 기대한 커널({expected_kernel!r})과 다름")
    if problems:
        raise DispatchError("kernel-metadata.json 검증 실패: " + " / ".join(problems))
    return meta


def prepare_push_dir(notebook_dir: Path, patched_nb: dict, meta: dict, dest: Path) -> Path:
    """push 할 임시 폴더에 패치한 노트북과 메타데이터를 쓴다."""
    dest.mkdir(parents=True, exist_ok=True)
    code_file = meta["code_file"]
    (dest / code_file).write_text(
        json.dumps(patched_nb, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    (dest / "kernel-metadata.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return dest


# ---------------------------------------------------------------------------
# Kaggle CLI 래퍼
# ---------------------------------------------------------------------------
def parse_push_output(text: str):
    """kaggle kernels push 출력 → (버전 번호, URL). 실패면 KernelRunError."""
    t = str(text or "")
    if "Kernel push error" in t:
        raise KernelRunError("Kaggle push 오류: " + t.strip()[-500:])
    m = PUSH_VERSION_RE.search(t)
    if not m:
        raise KernelRunError("kaggle kernels push 출력에서 버전 번호를 찾지 못했어요: " + t.strip()[-500:])
    u = re.search(r"https?://\S+", t)
    return int(m.group(1)), (u.group(0) if u else "")


def parse_status_text(text: str) -> str:
    """kaggle kernels status 출력 → 소문자 상태 문자열 (못 읽으면 '')."""
    t = str(text or "")
    m = STATUS_RE.search(t)
    raw = m.group(1) if m else ""
    if not raw:
        m2 = STATUS_ENUM_RE.search(t)
        raw = m2.group(1) if m2 else ""
    raw = raw.strip().strip('"').strip("'")
    if "." in raw:
        raw = raw.split(".")[-1]
    return raw.lower()


def extract_failure_message(text: str) -> str:
    m = FAILURE_RE.search(str(text or ""))
    return m.group(1).strip() if m else ""


def classify_status(status: str) -> str:
    s = str(status or "").strip().lower()
    if s in COMPLETE_STATUSES:
        return "complete"
    if s in FAILED_STATUSES:
        return "error"
    if s in RUNNING_STATUSES:
        return "running"
    return "unknown"


def poll_kernel_status(
    kernel_ref: str,
    get_status_text,
    timeout_sec: float,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    sleep=time.sleep,
    monotonic=time.monotonic,
    log_fn=log,
    max_transient_errors: int = 12,
) -> dict:
    """완료될 때까지 상태를 확인한다.

    get_status_text(kernel_ref) 는 CLI 출력 문자열을 돌려주고, CLI 실패는 예외로 던진다.
    """
    started = monotonic()
    last_status = ""
    transient_errors = 0
    while True:
        text = ""
        try:
            text = get_status_text(kernel_ref)
            status = parse_status_text(text)
            kind = classify_status(status)
            if not status:
                raise RuntimeError("상태 문자열을 읽지 못했어요: " + str(text).strip()[:200])
            transient_errors = 0
        except Exception as exc:  # noqa: BLE001 — 네트워크·CLI 일시 오류는 몇 번까지 참음
            transient_errors += 1
            status = last_status
            kind = "unknown"
            log_fn(f"⚠️ Kaggle 상태 확인 실패({transient_errors}/{max_transient_errors}): {type(exc).__name__}: {str(exc)[:200]}")
            if transient_errors >= max_transient_errors:
                raise KernelRunError(
                    f"Kaggle 상태 확인이 {transient_errors}번 연속 실패했어요: {str(exc)[:300]}"
                ) from exc
        if status and status != last_status:
            log_fn(f"🔄 Kaggle 상태: {status}")
            last_status = status
        if kind == "complete":
            return {"status": status, "elapsed_sec": round(monotonic() - started, 1)}
        if kind == "error":
            failure = extract_failure_message(text)
            raise KernelRunError(
                f"Kaggle 실행 실패 — status={status}" + (f" · {failure}" if failure else ""),
                status=status,
            )
        elapsed = monotonic() - started
        if elapsed >= timeout_sec:
            raise KernelTimeoutError(
                f"Kaggle 실행 대기 시간 초과({fmt_duration(timeout_sec)}, 마지막 상태={last_status or '알 수 없음'})",
                status=last_status,
            )
        sleep(min(poll_interval, max(0.0, timeout_sec - elapsed)))


def flatten_kernel_log_text(text: str) -> str:
    """`kaggle kernels logs` 가 돌려주는 JSON 스트림([{stream_name,time,data}, ...])을 평문으로 편다."""
    t = str(text or "")
    stripped = t.strip()
    if stripped.startswith("["):
        try:
            items = json.loads(stripped)
            if isinstance(items, list) and items and isinstance(items[0], dict) and "data" in items[0]:
                return "".join(str(it.get("data") or "") for it in items if isinstance(it, dict))
        except Exception:  # noqa: BLE001
            pass
    return t


def extract_gpu_lines(log_text: str, limit: int = 4) -> list[str]:
    """노트북 로그에서 GPU 관련 줄만 추린다."""
    out: list[str] = []
    for line in flatten_kernel_log_text(log_text).splitlines():
        s = line.strip()
        if not s:
            continue
        if any(key in s for key in ("Tesla T4", "감지된 GPU", "T4 × 2", "GPU T4")):
            out.append(s[:200])
            if len(out) >= limit:
                break
    return out


def extract_quota_text(quota_output: str) -> str:
    """kaggle quota 출력을 요약용 표 블록으로."""
    lines = [ln.rstrip() for ln in str(quota_output or "").strip().splitlines() if ln.strip()]
    return "\n".join(lines[:8])


# ---------------------------------------------------------------------------
# 결과 파일 찾기 · 검증
# ---------------------------------------------------------------------------
def _zip_member_is_safe(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name:
        return False
    return ".." not in Path(name).parts


def extract_zip_safely(zip_path: Path, dest: Path) -> list[Path]:
    """zip 안의 파일을 dest 로 푼다 (경로 순회 차단)."""
    extracted: list[Path] = []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if not _zip_member_is_safe(info.filename):
                continue
            target = dest / info.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            extracted.append(target)
    return extracted


def _vod_files_in_dir(root: Path, vod_id: str) -> dict[str, Path] | None:
    candidates: list[Path] = []
    direct = root / "chzzk-highlight-transcriber" / vod_id
    if direct.is_dir():
        candidates.append(direct)
    try:
        for p in sorted(root.rglob("summary.md")):
            if p.parent.name == vod_id and p.parent.is_dir() and p.parent not in candidates:
                candidates.append(p.parent)
    except OSError:
        pass
    for cand in candidates:
        files = {name: cand / name for name in REQUIRED_FILES}
        if all(p.is_file() and p.stat().st_size > 0 for p in files.values()):
            return files
    return None


def locate_outputs(output_dir: Path, vod_ids) -> dict[str, dict[str, Path]]:
    """output_dir 안에서 영상별 필수 파일 5종을 찾는다. 없으면 zip을 풀어서 한 번 더 찾는다."""
    root = Path(output_dir)
    found: dict[str, dict[str, Path]] = {}
    for vod in vod_ids:
        files = _vod_files_in_dir(root, vod)
        if files:
            found[vod] = files
    missing = [v for v in vod_ids if v not in found]
    if missing:
        unzipped = root / "_unzipped"
        for z in sorted(root.rglob("*.zip")):
            if unzipped in z.parents:
                continue
            try:
                extract_zip_safely(z, unzipped)
            except zipfile.BadZipFile:
                continue
        for vod in list(missing):
            files = _vod_files_in_dir(unzipped, vod)
            if files:
                found[vod] = files
                missing.remove(vod)
    if missing:
        listing = []
        for p in sorted(root.rglob("*")):
            if p.is_file():
                listing.append(str(p.relative_to(root)))
            if len(listing) >= 40:
                break
        raise OutputValidationError(
            "내려받은 Kaggle 결과에서 필수 파일을 찾지 못했어요: "
            + ", ".join(missing)
            + " · 받은 파일: "
            + (", ".join(listing) if listing else "(없음)")
        )
    return found


# ---------------------------------------------------------------------------
# media-vault 업로드
# ---------------------------------------------------------------------------
def _vault_segment(value, max_bytes: int = VAULT_MAX_SEGMENT_BYTES, fallback: str = "") -> str:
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


def build_media_vault_folder(transcript_json, today: str | None = None) -> str:
    """transcript.json 의 채널·방송일 → `transcripts/Chzzk/<채널>/<YYYY-MM-DD>`."""
    meta = (transcript_json or {}).get("meta") or {}
    channel = _vault_segment(meta.get("channelName") or "", fallback="unknown")
    publish = str(meta.get("publishDate") or "")
    m = re.match(r"(\d{4}-\d{2}-\d{2})", publish)
    date = m.group(1) if m else (today or datetime.now(KST).strftime("%Y-%m-%d"))
    date = _vault_segment(date, fallback=datetime.now(KST).strftime("%Y-%m-%d"))
    return f"{MEDIA_VAULT_ROOT}/{channel}/{date}"


def encode_multipart(fields: dict, file_field: str, file_name: str, file_bytes: bytes, content_type: str):
    boundary = "----kagglehighlight" + uuid.uuid4().hex
    chunks: list[bytes] = []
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


def content_type_for(name: str) -> str:
    if name.endswith(".json"):
        return "application/json"
    if name.endswith(".md"):
        return "text/markdown; charset=utf-8"
    if name.endswith(".srt"):
        return "application/x-subrip; charset=utf-8"
    return "text/plain; charset=utf-8"


def _default_http_post(url: str, headers: dict, data: bytes, timeout: float = 120.0):
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read() or b""
        except Exception:  # noqa: BLE001
            body = b""
        return exc.code, body
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc).encode("utf-8", "replace")


def upload_to_media_vault(
    file_map: dict[str, Path],
    folder: str,
    token: str,
    base_url: str = MODAL_VAULT_URL,
    http_post=_default_http_post,
) -> list[dict]:
    """필수 파일 5종을 media-vault `<folder>/<파일명>` 에 올리고 sha256·size 를 확인한다."""
    token = str(token or "").strip()
    if not token:
        raise MediaVaultError("MEDIA_VAULT_TOKEN 이 없어 media-vault 에 올릴 수 없어요")
    folder = str(folder or "").strip().strip("/")
    if not folder.startswith(MEDIA_VAULT_ROOT):
        raise MediaVaultError(f"media-vault 폴더는 {MEDIA_VAULT_ROOT}/... 여야 해요: {folder!r}")
    url = str(base_url or MODAL_VAULT_URL).rstrip("/") + "/upload"
    results: list[dict] = []
    failed: list[str] = []
    for name in REQUIRED_FILES:
        path = Path(file_map[name])
        data = path.read_bytes()
        local_sha = hashlib.sha256(data).hexdigest()
        body, ctype = encode_multipart({"folder": folder, "filename": name}, "file", "upload.bin", data, content_type_for(name))
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": ctype,
            "Accept": "application/json",
        }
        status, resp = http_post(url, headers, body)
        try:
            parsed = json.loads((resp or b"").decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        remote_sha = str(parsed.get("sha256") or "")
        try:
            remote_size = int(parsed.get("size"))
        except (TypeError, ValueError):
            remote_size = -1
        ok = status == 200 and parsed.get("ok") is True and remote_sha == local_sha and remote_size == len(data)
        detail = str(parsed.get("detail") or parsed.get("message") or "")
        entry = {
            "name": name,
            "ok": ok,
            "http_status": status,
            "path": str(parsed.get("path") or f"{folder}/{name}"),
            "size": len(data),
            "sha256": local_sha,
            "verified": ok,
            "error": "" if ok else (detail[:200] or f"HTTP {status}"),
        }
        results.append(entry)
        if ok:
            log(f"☁️ media-vault 업로드 완료 · {entry['path']} ({len(data):,}B · sha256 확인)")
        else:
            log(f"⚠️ media-vault 업로드 실패 · {name} (HTTP {status}) {entry['error']}")
            failed.append(name)
    if failed:
        raise MediaVaultError("media-vault 업로드 실패: " + ", ".join(failed))
    return results


# ---------------------------------------------------------------------------
# 요약
# ---------------------------------------------------------------------------
def append_step_summary(md: str, path: str | None = None) -> None:
    """GITHUB_STEP_SUMMARY(또는 지정 파일)에 덧붙인다. 경로가 없으면 출력만 한다."""
    target = path or os.environ.get("GITHUB_STEP_SUMMARY") or ""
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(md.rstrip() + "\n\n")
    except OSError as exc:
        log(f"⚠️ 스텝 요약을 쓰지 못했어요: {exc}")


def format_step_summary(
    *,
    ok: bool,
    kernel: str,
    version,
    kernel_url: str,
    vod_ids,
    override: dict,
    wait_sec: float,
    gpu_lines,
    outputs: dict | None,
    vault_folder: str,
    vault_results: list | None,
    quota_text: str,
    error: str = "",
    is_private: bool = True,
) -> str:
    status_mark = "✅ 완료" if ok else "❌ 실패"
    lines = [f"## 🎬 Kaggle 하이라이트 파이프라인 — {status_mark}", ""]
    lines.append(f"- **VOD**: {', '.join(f'`{v}`' for v in vod_ids)}")
    t0 = override.get("TIME_START")
    t1 = override.get("TIME_END")
    lines.append(
        f"- **정리 구간**: {fmt_duration(t0) if t0 is not None else '처음'} ~ {fmt_duration(t1) if t1 is not None else '끝'}"
        f" · **TOP_K**: {override.get('TOP_K_HIGHLIGHTS', '노트북 기본값(15)')}"
    )
    lines.append(f"- **Kaggle 노트북**: `{kernel}` · 버전 `{('v' + str(version)) if version else '알 수 없음'}` · "
                 f"공개 범위 {'🔒 Private' if is_private else '⚠️ 확인 필요'}")
    if kernel_url:
        lines.append(f"- **Kaggle 실행 URL**: {kernel_url}")
    lines.append(f"- **실행 대기 시간**: {fmt_duration(wait_sec)}")
    if gpu_lines:
        lines.append("- **GPU**: " + " / ".join(f"`{ln}`" for ln in gpu_lines[:2]))
    if error:
        lines.append(f"- **오류**: {error}")
    if outputs:
        lines.append("")
        lines.append("### 📄 내려받은 결과 파일")
        lines.append("| VOD | 파일 | 크기 |")
        lines.append("| --- | --- | --- |")
        for vod, files in outputs.items():
            for name in REQUIRED_FILES:
                p = files[name]
                lines.append(f"| `{vod}` | `{name}` | {p.stat().st_size:,} B |")
    if vault_results:
        lines.append("")
        lines.append(f"### ☁️ media-vault 업로드 — `{vault_folder}/`")
        lines.append("| 파일 | 크기 | sha256 | 확인 |")
        lines.append("| --- | --- | --- | --- |")
        for r in vault_results:
            lines.append(
                f"| `{r['name']}` | {r['size']:,} B | `{str(r['sha256'])[:12]}…` | {'✅ 일치' if r['verified'] else '❌ 불일치'} |"
            )
    if quota_text:
        lines.append("")
        lines.append("### ⏳ Kaggle 남은 GPU 쿼터")
        lines.append("```")
        lines.append(quota_text)
        lines.append("```")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Kaggle 비공개 노트북으로 치지직 하이라이트·전사·요약 파이프라인 실행")
    p.add_argument("--vod-ids", required=True, help="치지직 다시보기 번호 (쉼표 구분)")
    p.add_argument("--time-start", default="", help="정리 시작 (HH:MM:SS 또는 초, 비우면 처음)")
    p.add_argument("--time-end", default="", help="정리 끝 (HH:MM:SS 또는 초, 비우면 끝)")
    p.add_argument("--top-k", default="", help="하이라이트 개수 1~30 (비우면 노트북 기본값)")
    p.add_argument("--upload-media-vault", action="store_true", help="결과를 Modal media-vault transcripts/Chzzk/... 에 업로드")
    p.add_argument("--timeout-minutes", type=float, default=DEFAULT_TIMEOUT_MINUTES,
                   help=f"Kaggle 완료 대기 최대 시간(분, 최대 {MAX_TIMEOUT_MINUTES:.0f} — 기본 {DEFAULT_TIMEOUT_MINUTES:.0f})")
    p.add_argument("--resume-version", default="",
                   help="이미 push 된 Kaggle 버전 번호를 이어서 기다린다 (새로 push 하지 않음, 예: 1)")
    p.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL, help="상태 확인 간격(초, 기본 25)")
    p.add_argument("--output-dir", default="kaggle-output", help="Kaggle 결과를 내려받을 폴더")
    p.add_argument("--notebook-dir", default="", help="노트북·kernel-metadata.json 폴더 (기본 kaggle/chzzk-highlight-transcriber)")
    p.add_argument("--kernel", default="", help="Kaggle 커널 id (기본 kernel-metadata.json 의 id)")
    p.add_argument("--kaggle-bin", default=os.environ.get("KAGGLE_BIN") or "kaggle", help="kaggle CLI 실행 파일")
    p.add_argument("--media-vault-url", default="", help="media-vault 주소 덮어쓰기")
    p.add_argument("--summary-file", default="", help="스텝 요약 파일 (기본 GITHUB_STEP_SUMMARY)")
    p.add_argument("--dry-run", action="store_true", help="패치한 노트북만 만들고 push 하지 않음")
    return p.parse_args(argv)


def _run_cmd(cmd, timeout=180, cwd=None):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)


def _get_quota_text(kaggle_bin: str) -> str:
    try:
        proc = _run_cmd([kaggle_bin, "quota"], timeout=60)
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0:
            return extract_quota_text(out)
    except Exception:  # noqa: BLE001
        pass
    return ""


def main(argv=None) -> int:
    args = parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    notebook_dir = Path(args.notebook_dir) if args.notebook_dir else repo_root / "kaggle" / "chzzk-highlight-transcriber"
    summary_file = args.summary_file or os.environ.get("GITHUB_STEP_SUMMARY") or ""

    vod_ids: list[str] = []
    override: dict = {}
    kernel = args.kernel
    version = None
    kernel_url = ""
    wait_sec = 0.0
    gpu_lines: list[str] = []
    outputs = None
    vault_folder = ""
    vault_results = None
    quota_text = ""
    started_at = time.monotonic()

    try:
        meta_path = notebook_dir / "kernel-metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        validate_metadata(meta, expected_kernel=args.kernel or None)
        kernel = args.kernel or str(meta["id"])
        vod_ids = parse_vod_ids(args.vod_ids)
        top_k = parse_top_k(args.top_k)
        override = build_override(vod_ids, args.time_start, args.time_end, top_k)
        resume_version = parse_resume_version(args.resume_version)
        timeout_sec = float(args.timeout_minutes) * 60.0
        if not 60.0 <= timeout_sec <= MAX_TIMEOUT_MINUTES * 60.0:
            raise DispatchError(f"timeout_minutes 는 1~{MAX_TIMEOUT_MINUTES:.0f} 분 사이여야 해요: {args.timeout_minutes}")
        poll_interval = float(args.poll_interval)
        if poll_interval < 5.0:
            raise DispatchError("poll_interval 은 5초 이상이어야 해요")

        nb_path = notebook_dir / meta["code_file"]
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        patched_nb = patch_notebook(nb, override)

        log(f"📦 VOD {vod_ids} · 기간 {override.get('TIME_START', '처음')}~{override.get('TIME_END', '끝')} · "
            f"TOP_K {override.get('TOP_K_HIGHLIGHTS', '기본값(15)')} · media-vault 업로드 {'ON' if args.upload_media_vault else 'OFF'}")
        log(f"🔒 노트북 {kernel} · is_private={meta.get('is_private')} · machine_shape={meta.get('machine_shape')} · "
            f"internet={meta.get('enable_internet')}")

        if resume_version is not None:
            version = int(resume_version)
            kernel_url = f"https://www.kaggle.com/code/{kernel}"
            ref = f"{kernel}/{version}"
            log(f"⏭️ 이미 push 된 Kaggle 버전 v{version} 를 이어서 기다려요 (새 push 없음) — {ref}")
        else:
            push_dir = Path(tempfile.mkdtemp(prefix="kaggle-highlight-push-"))
            try:
                prepare_push_dir(notebook_dir, patched_nb, meta, push_dir)
                if args.dry_run:
                    log("🧪 dry-run: push 하지 않고 종료해요")
                    log("CHZZK_OVERRIDE = " + _py_literal(override))
                    return 0

                session_timeout = int(min(5400, max(600, round(timeout_sec))))
                log(f"🚀 kaggle kernels push -p <tmp> -t {session_timeout}")
                push = _run_cmd([args.kaggle_bin, "kernels", "push", "-p", str(push_dir), "-t", str(session_timeout)], timeout=240)
                push_out = ((push.stdout or "") + "\n" + (push.stderr or "")).strip()
                if push_out:
                    log(push_out)
                if push.returncode != 0:
                    raise KernelRunError(f"kaggle kernels push 실패 (exit {push.returncode})")
                version, kernel_url = parse_push_output(push_out)
                ref = f"{kernel}/{version}"
                log(f"✅ Kaggle 버전 v{version} push 완료 — {kernel_url}")
            finally:
                shutil.rmtree(push_dir, ignore_errors=True)

        def get_status_text(kref: str) -> str:
            proc = _run_cmd([args.kaggle_bin, "kernels", "status", kref], timeout=120)
            out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            if proc.returncode != 0:
                raise RuntimeError(out or f"kaggle kernels status exit {proc.returncode}")
            return out

        log(f"⏳ 완료까지 상태 확인 (간격 {poll_interval:.0f}초 · 최대 {fmt_duration(timeout_sec)})")
        poll_result = poll_kernel_status(ref, get_status_text, timeout_sec, poll_interval)
        wait_sec = poll_result["elapsed_sec"]
        log(f"🎉 Kaggle 실행 완료 — status={poll_result['status']} · 대기 {fmt_duration(wait_sec)}")

        out_dir = Path(args.output_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        # 커널 로그(진단·GPU 확인용)
        kernel_log = ""
        try:
            logs_proc = _run_cmd([args.kaggle_bin, "kernels", "logs", ref], timeout=120)
            kernel_log = (logs_proc.stdout or "") + (logs_proc.stderr or "")
            (out_dir / f"kaggle-kernel-{version}.log").write_text(kernel_log, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            log(f"⚠️ 커널 로그를 받지 못했어요: {type(exc).__name__}: {str(exc)[:200]}")
        gpu_lines = extract_gpu_lines(kernel_log)
        if gpu_lines:
            log("🖥️ GPU: " + " | ".join(gpu_lines[:2]))

        # 결과 다운로드
        dl = _run_cmd([args.kaggle_bin, "kernels", "output", ref, "-p", str(out_dir), "-o", "-q"], timeout=600)
        if dl.returncode != 0:
            dl_out = ((dl.stdout or "") + "\n" + (dl.stderr or "")).strip()
            log("⚠️ kernels output 전체 다운로드 실패 — zip 패턴으로 재시도: " + dl_out[-300:])
            dl = _run_cmd([args.kaggle_bin, "kernels", "output", ref, "-p", str(out_dir), "-o", "-q",
                           "--file-pattern", r"\.zip$"], timeout=600)
            if dl.returncode != 0:
                dl_out = ((dl.stdout or "") + "\n" + (dl.stderr or "")).strip()
                raise KernelRunError(f"kaggle kernels output 실패 (exit {dl.returncode}): {dl_out[-500:]}")

        outputs = locate_outputs(out_dir, vod_ids)
        for vod, files in outputs.items():
            for name in REQUIRED_FILES:
                log(f"💾 {vod}/{name} ({files[name].stat().st_size:,}B)")

        if args.upload_media_vault:
            token = os.environ.get("MEDIA_VAULT_TOKEN", "").strip()
            if not token:
                raise MediaVaultError("MEDIA_VAULT_TOKEN Secret 이 비어 있어 media-vault 에 올릴 수 없어요")
            base_url = args.media_vault_url or os.environ.get("MEDIA_VAULT_URL", "").strip() or MODAL_VAULT_URL
            vault_results = []
            for vod, files in outputs.items():
                transcript_json = json.loads(files["transcript.json"].read_text(encoding="utf-8"))
                folder = build_media_vault_folder(transcript_json)
                vault_folder = folder
                log(f"☁️ media-vault 업로드 시작 · {folder}/")
                vault_results.extend(upload_to_media_vault(files, folder, token, base_url))
        else:
            log("ℹ️ --upload-media-vault 가 없어 media-vault 업로드는 건너뜀")

        quota_text = _get_quota_text(args.kaggle_bin)

        summary = format_step_summary(
            ok=True, kernel=kernel, version=version, kernel_url=kernel_url, vod_ids=vod_ids,
            override=override, wait_sec=wait_sec, gpu_lines=gpu_lines, outputs=outputs,
            vault_folder=vault_folder, vault_results=vault_results, quota_text=quota_text,
            is_private=bool(meta.get("is_private")),
        )
        append_step_summary(summary, summary_file or None)
        log("✅ 파이프라인 완료")
        return 0
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {exc}"
        log(f"❌ {message}")
        elapsed = round(time.monotonic() - started_at, 1)
        summary = format_step_summary(
            ok=False, kernel=kernel, version=version, kernel_url=kernel_url, vod_ids=vod_ids,
            override=override, wait_sec=wait_sec or elapsed, gpu_lines=gpu_lines, outputs=outputs,
            vault_folder=vault_folder, vault_results=vault_results, quota_text="",
            error=message,
        )
        append_step_summary(summary, summary_file or None)
        return 1


if __name__ == "__main__":
    sys.exit(main())
