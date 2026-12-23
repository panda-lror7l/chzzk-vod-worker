import bisect
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

CHZZK_API = "https://api.chzzk.naver.com"
NAVER_PLAYBACK = "https://apis.naver.com/neonplayer/vodplay/v2/playback/{video_id}?key={in_key}"
DISCORD_API = "https://discord.com/api/v10"
GROQ_API = "https://api.groq.com/openai/v1"
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
KST = timezone(timedelta(hours=9))
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

CHUNK_SECONDS = 1200
MAX_CHAT_PAGES = 1500
CHAT_TIME_BUDGET = 900
TRANSCRIBE_TIME_BUDGET = 16200  # 4시간 30분 — GitHub Actions 6시간 제한 전에 요약·전송을 마치기 위한 상한
LOCAL_WHISPER_MODEL = "small"
LOCAL_WHISPER_COMPUTE_TYPE = "int8"
WHISPER_MODELS = ("whisper-large-v3", "whisper-large-v3-turbo")
WHISPER_PROMPT_MAX_CHARS = 300
WHISPER_HALLUCINATION_SHORT_LEN = 24
WHISPER_NO_SPEECH_THRESHOLD = 0.6
WHISPER_LOGPROB_THRESHOLD = -1.0
WHISPER_COMPRESSION_THRESHOLD = 2.4

# 정확 모드(auto_digest) — 방송 전체를 무작정 전사하지 않고 오프닝 토크 + 채팅 화력 피크만 집중 전사한다.
AUTO_DIGEST_OPENING_SECONDS = 1200  # 오프닝 토크 20분
AUTO_DIGEST_MAX_SECONDS = 1800  # 정확 모드 전사 상한 (오프닝 + 채팅 피크 합계 30분)
AUTO_DIGEST_TOP_PEAKS = 6
AUTO_DIGEST_PEAK_PAD_SECONDS = 30
AUTO_DIGEST_MERGE_GAP_SECONDS = 45
WHISPER_MAIN_MODEL = "whisper-large-v3"

# 스텔라이브 멤버 (full name, short name, fandom) — Whisper 발음 힌트용
STELLIVE_MEMBERS = (
    ("아야츠노 유니", "유니", "아르냥"),
    ("사키하네 후야", "후야", "바쿠"),
    ("시라유키 히나", "히나", "해둥이"),
    ("네네코 마시로", "마시로", "마로"),
    ("아카네 리제", "리제", "피엔나"),
    ("아라하시 타비", "타비", "뿡댕이"),
    ("텐코 시부키", "시부키", "이나리"),
    ("아오쿠모 린", "린", "쿠리미"),
    ("하나코 나나", "나나", "페토"),
    ("유즈하 리코", "리코", "치코"),
    ("시즈키 토아", "토아", "부마"),
    ("코가네 랑", "랑", "호치"),
    ("하나요 히요리", "히요리", "도리"),
    ("토키노 메리", "메리", "단추"),
)
STELLIVE_FOUNDER = "강지"
STELLIVE_TERMS = ("스텔라이브", "치지직", "버튜버", "합방", "오리곡", "후원", "클립")

# Whisper 무음 구간에서 흔히 지어내는 문구 (단독/짧은 줄일 때만 제거)
WHISPER_HALLUCINATION_PATTERNS = (
    re.compile(r"다음\s*영상에서\s*(?:만나요|만납시다|뵙겠습니다|봐요|세계였습니다)"),
    re.compile(r"이\s*시각\s*(?:세계였습니다|뉴스였습니다)"),
    re.compile(r"시청해\s*주셔서\s*감사합니다"),
    re.compile(r"구독(?:과|와|,)?\s*좋아요"),
    re.compile(r"좋아요(?:와|과|,)?\s*구독"),
    re.compile(r"(?:MBC|KBS|SBS|JTBC|YTN|EBS|MBN|TVN|OCN)\s*뉴스"),
    re.compile(r"자막\s*(?:제공|번역|편집)"),
    re.compile(r"영상\s*편집"),
    re.compile(r"(?:구독|좋아요)\s*부탁드립니다"),
    re.compile(r"thanks\s*for\s*watching", re.I),
    re.compile(r"subtitles?\s*(?:by|provided)", re.I),
)
# 짧은 감탄사가 연달아 도배될 때 첫 줄만 남긴다
FILLER_INTERJECTIONS = frozenset(
    "아 아아 어 어어 으 으으 음 음음 응 응응 네 네네 예 오 우 와 헉 하 흐 흐흐 후 자 저 그 앗 에 엥 야 호 잉 뭐 막 이렇게".split()
)

STOPWORDS = set(
    "그리고 그래서 하지만 근데 진짜 너무 엄청 완전 이거 저거 그거 여기 거기 우리 저희 아니다 맞다 한다 했다 있음 없음 하는 하고 해서 됩니다 입니다 사람 그냥 좀 더 안 못 잘 왜 뭐 뭔 누구 어디 언제 어떻게 이제 다시 아직 벌써 이미 막 딱 걍 그럼 그러면 아니야 아니지 그때 이번 저번 같아 같아요 같은 거의 정도 때문 부분 느낌 생각 때리는 듯 해요 합니다 이요 예요 이다 이에요 네요 군요 잖아 잖아요 그러니까 그러다 근데요 엥 와 헐 앗 아 오 어 음 흠 하하 하하하 ㅋㅋㅋ ㅋㅋㅋㅋ ㅎㅎㅎ".split()
)
EMOTE_ONLY = re.compile(r"^(?:[\{\}\:\w\s!\?\.\~\,]+|[\u3131-\u318eㅋㅎㅠㅜㅇㄷㅁㅅㅂ!\?\.\s]+)$")
TOKEN_RE = re.compile(r"[가-힣]{2,}|[A-Za-z]{2,}")
PARTICLES = ("에서는", "으로는", "하고", "이랑", "에서", "에게", "까지", "부터", "처럼", "보다", "은", "는", "이", "가", "을", "를", "의", "에", "도", "만", "와", "과", "로", "야", "아", "요", "님", "들의")


class UserError(Exception):
    pass


class AudioError(Exception):
    pass


def env(name, default=""):
    return str(os.environ.get(name) or default).strip()


def log(msg):
    print(msg, flush=True)


def mask(value):
    if value:
        print("::add-mask::" + value, flush=True)


def http_request(url, method="GET", headers=None, data=None, timeout=60):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, res.read(), dict(res.headers)
    except urllib.error.HTTPError as e:
        try:
            body = e.read() or b""
        except Exception:
            body = b""
        return e.code, body, dict(e.headers or {})
    except Exception:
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
    parts.append(f"{s}초")
    return " ".join(parts)


def fetch_video_meta(video_no):
    status = 0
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
    if status == 404:
        raise UserError("치지직에서 이 다시보기를 찾지 못했어요. 주소의 영상 번호를 확인해 주세요.")
    raise UserError("치지직 영상 정보를 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요.")


def _fetch_chat_range(video_no, start_ms, end_ms, deadline, duration_sec, on_batch=None):
    cursor = int(start_ms)
    pages = 0
    out = []
    seen = set()
    done = False
    headers = {"User-Agent": USER_AGENT, "Referer": "https://chzzk.naver.com/", "Accept": "application/json"}
    while pages < MAX_CHAT_PAGES and time.monotonic() < deadline:
        url = f"{CHZZK_API}/service/v1/videos/{video_no}/chats?playerMessageTime={cursor}&previousVideoChatSize=50"
        status, body, _ = http_request(url, headers=headers, timeout=30)
        if status != 200:
            break
        data = parse_json(body) or {}
        content = data.get("content") or {}
        batch = (content.get("previousVideoChats") or []) + (content.get("videoChats") or [])
        if not batch:
            done = True
            break
        added = 0
        for raw in batch:
            key = (raw.get("userIdHash"), raw.get("messageTime"), raw.get("playerMessageTime"), raw.get("content"))
            if key in seen:
                continue
            seen.add(key)
            msg = parse_chat(raw)
            if not msg:
                continue
            t_ms = msg[0] * 1000.0
            if t_ms < start_ms:
                continue
            if end_ms is not None and t_ms >= end_ms:
                continue
            out.append(msg)
            added += 1
        if on_batch and added:
            try:
                on_batch(added)
            except Exception:
                pass
        nxt = content.get("nextPlayerMessageTime")
        pages += 1
        if not isinstance(nxt, (int, float)) or nxt <= cursor:
            done = True
            break
        if duration_sec and nxt >= duration_sec * 1000 + 60000:
            done = True
            break
        if end_ms is not None and nxt >= end_ms:
            done = True
            break
        cursor = int(nxt)
        time.sleep(0.02)
    return out, done


def fetch_chats(video_no, duration_sec, on_progress=None):
    deadline = time.monotonic() + CHAT_TIME_BUDGET
    total_ms = int(duration_sec * 1000) if duration_sec else 0
    if total_ms >= 3600 * 1000:
        workers = 6
    elif total_ms >= 600 * 1000:
        workers = 4
    else:
        workers = 1
    collected = [0]
    progress_lock = threading.Lock()

    def report(count):
        if not on_progress:
            return
        with progress_lock:
            collected[0] += count
            total = collected[0]
        try:
            on_progress(total)
        except Exception:
            pass

    if workers == 1 or total_ms <= 0:
        results = [_fetch_chat_range(video_no, 0, None, deadline, duration_sec, on_batch=report)]
    else:
        bounds = [int(total_ms * i / workers) for i in range(workers)]
        bounds.append(total_ms + 120000)
        ranges = [(bounds[i], bounds[i + 1]) for i in range(workers)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(
                pool.map(
                    lambda rg: _fetch_chat_range(
                        video_no, rg[0], rg[1], deadline, duration_sec, on_batch=report
                    ),
                    ranges,
                )
            )
    messages = []
    seen = set()
    complete = True
    for out, done in results:
        if not done:
            complete = False
        for msg in out:
            key = (round(msg[0], 3), msg[1], msg[3])
            if key in seen:
                continue
            seen.add(key)
            messages.append(msg)
    messages.sort(key=lambda m: m[0])
    return messages, complete


def parse_chat(raw):
    t_ms = raw.get("playerMessageTime")
    if not isinstance(t_ms, (int, float)) or t_ms < 0:
        return None
    text = str(raw.get("content") or "").strip()
    if not text:
        return None
    profile = parse_json(str(raw.get("profile") or "").encode("utf-8")) or {}
    extras = parse_json(str(raw.get("extras") or "").encode("utf-8")) or {}
    role = str(profile.get("userRoleCode") or "")
    nick = str(profile.get("nickname") or "")
    pay = extras.get("payAmount")
    if not isinstance(pay, (int, float)) or pay <= 0:
        pay = 0
    return (t_ms / 1000.0, text, role, nick, int(pay))


def stem_word(w):
    w = w.lower()
    if len(w) >= 4:
        for p in PARTICLES:
            if w.endswith(p) and len(w) - len(p) >= 2:
                return w[: -len(p)]
    return w


def top_words(texts, limit=30, min_count=2):
    counts = Counter()
    for text in texts:
        for tok in TOKEN_RE.findall(text):
            w = stem_word(tok)
            if len(w) < 2 or w in STOPWORDS:
                continue
            counts[w] += 1
    return [(w, c) for w, c in counts.most_common(limit) if c >= min_count]


def nice_sample(text):
    t = " ".join(str(text).split())
    if len(t) < 2 or len(t) > 90:
        return ""
    if t.startswith("{:") and t.endswith("}"):
        return ""
    if EMOTE_ONLY.match(t) and len(t) < 14:
        return ""
    return t


def analyze_chats(messages, duration_sec):
    total = len(messages)
    info = {
        "total": total,
        "unique": len({m[3] for m in messages if m[3]}),
        "laugh": sum(1 for m in messages if re.search(r"ㅋ{2,}", m[1])),
        "haha": sum(1 for m in messages if re.search(r"ㅎ{2,}", m[1])),
        "cry": sum(1 for m in messages if re.search(r"[ㅠㅜ]{2,}", m[1])),
        "top_words": top_words([m[1] for m in messages], 30, 2),
        "peaks": [],
        "donations": [],
        "owner_chats": [],
    }
    if not messages:
        return info

    times = [m[0] for m in messages]
    dur = duration_sec or (max(times) + 120)
    step = 10
    nb = int(dur // step) + 3
    buckets = [0] * nb
    for t in times:
        i = int(t // step)
        if 0 <= i < nb:
            buckets[i] += 1
    w = 12  # 2 minutes
    window_sums = []
    cur = sum(buckets[:w])
    for i in range(0, max(1, nb - w)):
        if i > 0:
            cur += buckets[i + w - 1] - buckets[i - 1]
        window_sums.append((cur, i * step))
    window_sums.sort(key=lambda x: (-x[0], x[1]))
    chosen = []
    for count, start in window_sums:
        if count < 3 and chosen:
            break
        if any(abs(start - c[1]) < 300 for c in chosen):
            continue
        chosen.append((count, start))
        if len(chosen) >= 8:
            break
    chosen.sort(key=lambda x: x[1])

    for count, start in chosen:
        end = min(start + 120, dur)
        lo = bisect.bisect_left(times, start)
        hi = bisect.bisect_right(times, end)
        window_msgs = messages[lo:hi]
        samples = []
        seen_samples = set()
        for m in window_msgs:
            s = nice_sample(m[1])
            if not s or s.lower() in seen_samples:
                continue
            seen_samples.add(s.lower())
            samples.append(s)
            if len(samples) >= 10:
                break
        words = top_words([m[1] for m in window_msgs], 8, 2)
        info["peaks"].append(
            {"start": start, "end": end, "count": count, "samples": samples, "words": words}
        )

    donations = [(m[4], m[0], m[3], m[1]) for m in messages if m[4] > 0]
    donations.sort(key=lambda d: (-d[0], d[1]))
    info["donation_total"] = sum(d[0] for d in donations)
    info["donation_count"] = len(donations)
    info["donations"] = [
        {"amount": d[0], "t": d[1], "nick": d[2], "text": " ".join(d[3].split())[:80]} for d in donations[:8]
    ]

    owner = [m for m in messages if ("owner" in m[2].lower() or "manager" in m[2].lower() or "streamer" in m[2].lower())]
    info["owner_count"] = len(owner)
    info["owner_chats"] = [{"t": m[0], "text": " ".join(m[1].split())[:200]} for m in owner[:60]]
    return info


def chat_digest(chat, duration_sec):
    lines = []
    if not chat["total"]:
        return "채팅 기록을 불러오지 못했어요. 채팅 데이터 없음."
    lines.append(f"- 전체 채팅: {chat['total']:,}개 · 참여 시청자(닉네임 기준): 약 {chat['unique']:,}명")
    lines.append(f"- 웃음/울음 반응: ㅋㅋ {chat['laugh']:,}건 · ㅎㅎ {chat['haha']:,}건 · ㅠㅠ {chat['cry']:,}건")
    if chat["top_words"]:
        lines.append("- 자주 나온 단어: " + ", ".join(f"{w}({c})" for w, c in chat["top_words"]))
    if chat["donations"]:
        lines.append(f"- 후원: {chat['donation_count']}건 · 합계 {chat['donation_total']:,}")
        for d in chat["donations"]:
            lines.append(f"  · [{fmt_ts(d['t'])}] {d['amount']:,} — {d['nick']}: {d['text']}")
    if chat["owner_chats"]:
        lines.append(f"- 스트리머/매니저 채팅 ({chat['owner_count']}건 중 {len(chat['owner_chats'])}건):")
        for c in chat["owner_chats"]:
            lines.append(f"  [{fmt_ts(c['t'])}] {c['text']}")
    if chat["peaks"]:
        lines.append("- 채팅 화력 피크 (2분 구간, 많은 순):")
        ordered = sorted(chat["peaks"], key=lambda p: -p["count"])
        for p in ordered:
            words = ", ".join(f"{w}({c})" for w, c in p["words"][:5])
            sample = " / ".join(f"\"{s}\"" for s in p["samples"][:6])
            lines.append(
                f"  · {fmt_ts(p['start'])}~{fmt_ts(p['end'])} — {p['count']}개"
                + (f" | 키워드: {words}" if words else "")
                + (f" | 채팅: {sample}" if sample else "")
            )
    lines.append(f"- 영상 길이: {fmt_duration(duration_sec)}")
    return "\n".join(lines)


def fetch_playback(meta):
    video_id = meta.get("videoId")
    in_key = meta.get("inKey")
    if not video_id or not in_key:
        raise AudioError("재생 정보가 없어요")
    url = NAVER_PLAYBACK.format(video_id=video_id, in_key=in_key)
    status, body, _ = http_request(
        url, headers={"User-Agent": USER_AGENT, "Referer": "https://chzzk.naver.com/"}, timeout=30
    )
    if status != 200:
        raise AudioError("재생 정보를 불러오지 못했어요")
    data = parse_json(body)
    if not isinstance(data, dict):
        raise AudioError("재생 정보 형식이 달라요")
    return data


def pick_sources(playback):
    candidates = []
    periods = playback.get("period") or []
    for period in periods:
        for adaptation in period.get("adaptationSet") or []:
            mime = str(adaptation.get("mimeType") or "")
            for rep in adaptation.get("representation") or []:
                attrs = rep.get("otherAttributes") or {}
                m3u = attrs.get("m3u")
                base = (rep.get("baseURL") or [{}])[0].get("value")
                quality = ""
                for item in rep.get("any") or []:
                    if isinstance(item, dict) and item.get("kind") == "qualityId":
                        quality = str(item.get("value") or "")
                m = re.match(r"(\d+)P", quality)
                height = int(m.group(1)) if m else int(rep.get("width") or 9999)
                if mime == "video/mp4" and base:
                    candidates.append((0, height, "mp4", base))
                elif mime == "video/mp2t" and m3u:
                    candidates.append((1, height, "hls", m3u))
                elif m3u:
                    candidates.append((2, height, "hls", m3u))
    candidates.sort(key=lambda c: (c[0], c[1]))
    seen = set()
    out = []
    for priority, height, kind, url in candidates:
        key = (kind, url)
        if key in seen:
            continue
        seen.add(key)
        out.append((kind, url))
    return out


def rewrite_playlist(url, dest_path):
    status, body, _ = http_request(
        url, headers={"User-Agent": USER_AGENT, "Referer": "https://chzzk.naver.com/"}, timeout=30
    )
    if status != 200:
        raise AudioError("재생 목록을 불러오지 못했어요")
    text = body.decode("utf-8", "replace")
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


def extract_audio(meta, workdir, max_seconds):
    playback = fetch_playback(meta)
    sources = pick_sources(playback)
    if not sources:
        raise AudioError("재생 스트림을 찾지 못했어요")
    pattern = os.path.join(workdir, "chunk_%03d.mp3")
    last_error = AudioError("음성 스트림을 내려받지 못했어요")
    for kind, source_url in sources[:4]:
        for name in os.listdir(workdir):
            if name.startswith("chunk_") and name.endswith(".mp3"):
                os.remove(os.path.join(workdir, name))
        common = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        tail = [
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "32k",
            "-f",
            "segment",
            "-segment_time",
            str(CHUNK_SECONDS),
            "-reset_timestamps",
            "1",
            "-y",
            pattern,
        ]
        if max_seconds and max_seconds > 0:
            tail = ["-t", str(int(max_seconds))] + tail
        try:
            if kind == "mp4":
                headers = "Referer: https://chzzk.naver.com/\r\nUser-Agent: " + USER_AGENT + "\r\n"
                cmd = common + ["-headers", headers, "-i", source_url] + tail
            else:
                playlist_path = os.path.join(workdir, "audio.m3u8")
                rewrite_playlist(source_url, playlist_path)
                cmd = common + ["-protocol_whitelist", "file,http,https,tcp,tls,crypto", "-i", playlist_path] + tail
            try:
                proc = subprocess.run(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=max(600, int(max_seconds * 1.5))
                )
            except subprocess.TimeoutExpired:
                last_error = AudioError("음성 추출 시간이 너무 오래 걸려요")
                continue
            except FileNotFoundError:
                raise AudioError("ffmpeg 이 없어요")
            chunks = sorted(
                os.path.join(workdir, name)
                for name in os.listdir(workdir)
                if name.startswith("chunk_") and name.endswith(".mp3")
            )
            chunks = [c for c in chunks if os.path.getsize(c) > 1000]
            if chunks and (proc.returncode == 0 or len(chunks) >= 1):
                return chunks
            if proc.returncode != 0:
                last_error = AudioError("음성 스트림을 내려받지 못했어요")
        except AudioError as e:
            last_error = e
        except Exception:
            last_error = AudioError("음성 스트림을 내려받지 못했어요")
    raise last_error


def auto_digest_max_seconds():
    raw = env("AUTO_DIGEST_MAX_SECONDS", str(AUTO_DIGEST_MAX_SECONDS))
    try:
        value = int(float(raw))
    except ValueError:
        value = AUTO_DIGEST_MAX_SECONDS
    if value <= 0:
        value = AUTO_DIGEST_MAX_SECONDS
    return max(300, min(7200, value))


def select_digest_windows(
    duration_sec,
    chat=None,
    opening_seconds=AUTO_DIGEST_OPENING_SECONDS,
    max_seconds=None,
    top_peaks=AUTO_DIGEST_TOP_PEAKS,
    pad_seconds=AUTO_DIGEST_PEAK_PAD_SECONDS,
):
    """정확 모드 전사 구간 — 오프닝 토크 + 채팅 화력 피크만 골라 시간순으로 돌려준다.

    각 항목: {"start": 초, "duration": 초, "kind": "opening"|"peak", "count"?: 피크 채팅 수}
    합계 길이는 max_seconds 를 넘지 않는다.
    """
    if max_seconds is None:
        max_seconds = AUTO_DIGEST_MAX_SECONDS
    try:
        cap = max(60, int(max_seconds))
        dur = max(0, int(duration_sec or 0))
        opening_limit = max(1, int(opening_seconds))
    except (TypeError, ValueError):
        cap, dur, opening_limit = AUTO_DIGEST_MAX_SECONDS, 0, AUTO_DIGEST_OPENING_SECONDS
    if dur <= 0:
        return [{"start": 0, "duration": min(opening_limit, cap), "kind": "opening"}]

    opening = max(1, min(opening_limit, dur, cap))
    intervals = [{"start": 0, "duration": opening, "kind": "opening"}]

    peaks = []
    if isinstance(chat, dict):
        for peak in chat.get("peaks") or []:
            if not isinstance(peak, dict):
                continue
            try:
                start = max(0, int(float(peak.get("start") or 0)))
                end = int(float(peak.get("end") or (start + 120)))
                count = int(peak.get("count") or 0)
            except (TypeError, ValueError):
                continue
            if end <= start:
                end = start + 120
            if count <= 0:
                continue
            peaks.append((count, start, end))
    peaks.sort(key=lambda p: (-p[0], p[1]))

    used_peaks = 0
    for count, pstart, pend in peaks:
        if used_peaks >= max(0, int(top_peaks)):
            break
        if pstart < opening:
            continue
        start = max(opening, pstart - pad_seconds)
        end = min(dur, pend + pad_seconds)
        if end <= start:
            continue
        intervals.append({"start": start, "duration": end - start, "kind": "peak", "count": count})
        used_peaks += 1

    intervals.sort(key=lambda w: (w["start"], w["duration"]))
    merged = []
    for w in intervals:
        w_end = w["start"] + w["duration"]
        if merged and w["start"] <= merged[-1]["start"] + merged[-1]["duration"] + AUTO_DIGEST_MERGE_GAP_SECONDS:
            last = merged[-1]
            last_end = max(last["start"] + last["duration"], w_end)
            last["duration"] = last_end - last["start"]
            last["count"] = max(int(last.get("count") or 0), int(w.get("count") or 0))
        else:
            merged.append(dict(w))

    while sum(w["duration"] for w in merged) > cap:
        excess = sum(w["duration"] for w in merged) - cap
        peaks_left = [w for w in merged if w["kind"] == "peak"]
        if not peaks_left:
            merged[0]["duration"] = max(1, merged[0]["duration"] - excess)
            break
        victim = min(peaks_left, key=lambda w: (int(w.get("count") or 0), w["start"]))
        if victim["duration"] <= excess:
            merged.remove(victim)
        else:
            victim["duration"] -= excess
            break

    return [
        {
            "start": max(0, int(w["start"])),
            "duration": max(1, int(w["duration"])),
            "kind": w.get("kind") or "peak",
            **(
                {"count": int(w["count"])}
                if w.get("kind") == "peak" and w.get("count")
                else {}
            ),
        }
        for w in sorted(merged, key=lambda x: x["start"])
        if w["duration"] >= 1
    ]


def extract_window_audio(meta, workdir, windows):
    """정확 모드 — 고른 구간만 ffmpeg 로 잘라 mp3 청크 목록으로 만든다.

    반환: [{"path", "offset", "duration", "window", "index"}] (offset 은 영상 기준 초)
    """
    if not windows:
        raise AudioError("전사할 구간이 없어요")
    playback = fetch_playback(meta)
    sources = pick_sources(playback)
    if not sources:
        raise AudioError("재생 스트림을 찾지 못했어요")
    out = []
    last_error = AudioError("음성 스트림을 내려받지 못했어요")
    for wi, win in enumerate(windows):
        start = max(0, int(win.get("start") or 0))
        duration = max(1, int(win.get("duration") or 0))
        prefix = f"chunk_{wi:02d}_"
        pattern = os.path.join(workdir, prefix + "%03d.mp3")
        got = None
        for kind, source_url in sources[:4]:
            for name in os.listdir(workdir):
                if name.startswith(prefix) and name.endswith(".mp3"):
                    os.remove(os.path.join(workdir, name))
            common = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
            tail = [
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "32k",
                "-f",
                "segment",
                "-segment_time",
                str(CHUNK_SECONDS),
                "-reset_timestamps",
                "1",
                "-y",
                pattern,
            ]
            try:
                if kind == "mp4":
                    headers = "Referer: https://chzzk.naver.com/\r\nUser-Agent: " + USER_AGENT + "\r\n"
                    cmd = common + ["-ss", str(start), "-t", str(duration), "-headers", headers, "-i", source_url] + tail
                else:
                    playlist_path = os.path.join(workdir, f"audio_{wi:02d}.m3u8")
                    rewrite_playlist(source_url, playlist_path)
                    cmd = (
                        common
                        + ["-ss", str(start), "-t", str(duration), "-protocol_whitelist", "file,http,https,tcp,tls,crypto", "-i", playlist_path]
                        + tail
                    )
                try:
                    proc = subprocess.run(
                        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=max(300, int(duration * 2))
                    )
                except subprocess.TimeoutExpired:
                    last_error = AudioError("음성 추출 시간이 너무 오래 걸려요")
                    continue
                except FileNotFoundError:
                    raise AudioError("ffmpeg 이 없어요")
                chunks = sorted(
                    os.path.join(workdir, name)
                    for name in os.listdir(workdir)
                    if name.startswith(prefix) and name.endswith(".mp3")
                )
                chunks = [c for c in chunks if os.path.getsize(c) > 1000]
                if chunks and (proc.returncode == 0 or len(chunks) >= 1):
                    got = chunks
                    break
                if proc.returncode != 0:
                    last_error = AudioError("음성 스트림을 내려받지 못했어요")
            except AudioError as e:
                last_error = e
            except Exception:
                last_error = AudioError("음성 스트림을 내려받지 못했어요")
        if not got:
            raise last_error
        for ci, path in enumerate(got):
            out.append(
                {
                    "path": path,
                    "offset": start + ci * CHUNK_SECONDS,
                    "duration": duration,
                    "window": dict(win),
                    "index": len(out),
                }
            )
    return out


def encode_multipart(fields, files):
    boundary = "----" + uuid.uuid4().hex
    parts = []
    for name, value in fields:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )
    for name, filename, content_type, data in files:
        header = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
        parts.append(header + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def whisper_chunk(path, model, api_key, prompt=""):
    with open(path, "rb") as f:
        data = f.read()
    fields = [
        ("model", model),
        ("language", "ko"),
        ("response_format", "verbose_json"),
        ("temperature", "0"),
        ("timestamp_granularities[]", "segment"),
    ]
    if prompt:
        fields.append(("prompt", prompt))
    body, ctype = encode_multipart(fields, [("file", "audio.mp3", "audio/mpeg", data)])
    status, resp, _ = http_request(
        f"{GROQ_API}/audio/transcriptions",
        method="POST",
        headers={"Authorization": "Bearer " + api_key, "Content-Type": ctype, "User-Agent": USER_AGENT, "Accept": "application/json"},
        data=body,
        timeout=600,
    )
    if status != 200:
        return status, None
    return status, parse_json(resp)


_local_whisper_model = None
_local_whisper_lock = threading.Lock()


def local_whisper_model_name():
    return env("LOCAL_WHISPER_MODEL", LOCAL_WHISPER_MODEL) or LOCAL_WHISPER_MODEL


def local_whisper_compute_type():
    return env("LOCAL_WHISPER_COMPUTE_TYPE", LOCAL_WHISPER_COMPUTE_TYPE) or LOCAL_WHISPER_COMPUTE_TYPE


def load_local_whisper_model():
    global _local_whisper_model
    with _local_whisper_lock:
        if _local_whisper_model is not None:
            return _local_whisper_model
        from faster_whisper import WhisperModel

        name = local_whisper_model_name()
        compute_type = local_whisper_compute_type()
        log(f"local whisper: loading model={name} device=cpu compute_type={compute_type}")
        model = WhisperModel(name, device="cpu", compute_type=compute_type)
        _local_whisper_model = model
        return model


def reset_local_whisper_model():
    global _local_whisper_model
    with _local_whisper_lock:
        _local_whisper_model = None


def clean_prompt_text(value, limit=60):
    text = str(value or "")
    text = re.sub(r"[^\w\s!?.,~+&'\"()\-:/]", " ", text)
    text = re.sub(r"\(\s*\)", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -_/.")
    return text[:limit].strip()


def build_whisper_prompt(meta):
    """방송 정보로 Whisper prompt(initial_prompt)를 만든다 — 고유명사 발음 힌트."""
    meta = meta if isinstance(meta, dict) else {}
    channel = clean_prompt_text((meta.get("channel") or {}).get("channelName") or "", 30)
    title = clean_prompt_text(meta.get("videoTitle") or "", 60)
    names = ", ".join(full for full, _short, _fan in STELLIVE_MEMBERS) + ", " + STELLIVE_FOUNDER
    fans = ", ".join(fan for _full, _short, fan in STELLIVE_MEMBERS if fan)
    head = ["스텔라이브 버튜버 방송 대본입니다."]
    if channel:
        head.append(f"채널: {channel}.")
    tail = []
    if names:
        tail.append(f"멤버: {names}.")
    if fans:
        tail.append(f"팬덤: {fans}.")
    if STELLIVE_TERMS:
        tail.append("용어: " + ", ".join(STELLIVE_TERMS) + ".")
    title_part = f"제목: '{title}'." if title else ""
    room = WHISPER_PROMPT_MAX_CHARS - len(" ".join(head + (["x"] if title_part else []) + tail))
    if title_part and len(title_part) - 1 > room:
        if room >= 8:
            title = title[: room - len("제목: ''.")].strip()
            title_part = f"제목: '{title}'." if title else ""
        else:
            title_part = ""
    parts = head + ([title_part] if title_part else []) + tail
    prompt = " ".join(parts)
    if len(prompt) > WHISPER_PROMPT_MAX_CHARS:
        prompt = prompt[:WHISPER_PROMPT_MAX_CHARS].rsplit(" ", 1)[0].rstrip()
    return prompt


def _transcript_key(text):
    return re.sub(r"[\W_]+", "", str(text or "").lower())


def is_hallucination_line(text):
    """Whisper 가 무음 구간에서 지어내는 대표 문구를 단독·짧은 줄일 때만 걸러 낸다."""
    s = " ".join(str(text or "").split()).strip()
    if not s:
        return True
    for pattern in WHISPER_HALLUCINATION_PATTERNS:
        for match in pattern.finditer(s):
            rest = _transcript_key(s[: match.start()] + s[match.end():])
            if len(rest) <= 2:
                return True
    if len(_transcript_key(s)) <= WHISPER_HALLUCINATION_SHORT_LEN:
        for pattern in WHISPER_HALLUCINATION_PATTERNS:
            if pattern.search(s):
                return True
    return False


def is_hallucination_segment(segment):
    """Whisper 세그먼트를 신뢰도 지표(no_speech_prob·avg_logprob·compression_ratio)와 문구로 판정한다."""
    if not isinstance(segment, dict):
        return True
    if is_hallucination_line(segment.get("text")):
        return True
    no_speech = segment.get("no_speech_prob")
    avg_logprob = segment.get("avg_logprob")
    compression = segment.get("compression_ratio")
    if (
        isinstance(no_speech, (int, float))
        and isinstance(avg_logprob, (int, float))
        and no_speech > WHISPER_NO_SPEECH_THRESHOLD
        and avg_logprob < WHISPER_LOGPROB_THRESHOLD
    ):
        return True
    if isinstance(compression, (int, float)) and compression > WHISPER_COMPRESSION_THRESHOLD:
        return True
    return False


def _collapse_transcript_items(items, max_loop_period=4):
    out = []
    prev_filler = False
    active_cycle = None
    for item in items:
        key = item["key"]
        is_filler = key in FILLER_INTERJECTIONS
        if is_filler and prev_filler:
            continue
        if active_cycle:
            expected = active_cycle[len(out) % len(active_cycle)]
            if key == expected:
                continue
            active_cycle = None
        out.append(item)
        prev_filler = is_filler
        changed = True
        while changed:
            changed = False
            for period in range(1, max_loop_period + 1):
                if len(out) >= period * 2:
                    tail = [x["key"] for x in out[-period * 2:]]
                    if tail[:period] == tail[period:]:
                        active_cycle = tail[:period]
                        del out[-period:]
                        prev_filler = bool(out) and out[-1]["key"] in FILLER_INTERJECTIONS
                        changed = True
                        break
    return out


def clean_transcript_segments(segments):
    """Whisper 세그먼트에서 무음 환각·저신뢰·연속 반복 루프를 걸러 낸다.

    start/end/text 와 선택 필드(no_speech_prob·avg_logprob·compression_ratio)를 가진
    dict 목록이면 된다. 필드가 없는 단순 dict도 안전하며 원본은 바꾸지 않는다.
    """
    items = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        text = " ".join(str(seg.get("text") or "").split()).strip()
        if not text or is_hallucination_segment(seg):
            continue
        key = _transcript_key(text)
        if not key:
            continue
        items.append({"key": key, "text": text, "seg": seg})
    result = []
    for item in _collapse_transcript_items(items):
        seg = dict(item["seg"])
        seg["text"] = item["text"]
        result.append(seg)
    return result


def transcribe_local_chunk(model, path, initial_prompt=""):
    kwargs = {
        "language": "ko",
        "vad_filter": True,
        "vad_parameters": {"min_silence_duration_ms": 500},
        "condition_on_previous_text": False,
        "repetition_penalty": 1.1,
        "no_speech_threshold": WHISPER_NO_SPEECH_THRESHOLD,
        "log_prob_threshold": WHISPER_LOGPROB_THRESHOLD,
        "compression_ratio_threshold": WHISPER_COMPRESSION_THRESHOLD,
    }
    if initial_prompt:
        kwargs["initial_prompt"] = initial_prompt
    try:
        segments_iter, _info = model.transcribe(path, **kwargs)
    except TypeError as e:
        # 예전 faster-whisper 는 repetition_penalty 를 모른다 — 그때만 빼고 다시 호출
        if "repetition_penalty" in str(e):
            kwargs.pop("repetition_penalty", None)
            segments_iter, _info = model.transcribe(path, **kwargs)
        else:
            raise
    segments = []
    texts = []
    for seg in segments_iter:
        text = str(getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        texts.append(text)
        item = {
            "start": float(getattr(seg, "start", 0) or 0),
            "end": float(getattr(seg, "end", 0) or 0),
            "text": text,
        }
        for name in ("no_speech_prob", "avg_logprob", "compression_ratio"):
            value = getattr(seg, name, None)
            if isinstance(value, (int, float)):
                item[name] = float(value)
        segments.append(item)
    return {"text": " ".join(texts), "segments": segments}


def _emit_transcribe_status(on_status, done, current, total, local, fallback, *, switched=False, message=""):
    if not on_status:
        return
    try:
        on_status(
            {
                "done": done,
                "current": current,
                "total": total,
                "local": bool(local),
                "fallback": bool(fallback),
                "switched": bool(switched),
                "message": message,
            }
        )
    except Exception:
        pass


def transcribe_chunks(
    chunks,
    api_key,
    chunk_seconds,
    on_chunk=None,
    on_status=None,
    time_budget=None,
    started_at=None,
    clock=None,
    prompt="",
    tag_models=False,
):
    collected_segments = []
    covered = 0
    reason = ""
    now = clock or time.monotonic
    budget = TRANSCRIBE_TIME_BUDGET if time_budget is None else time_budget
    started = now() if started_at is None else started_at
    total = len(chunks)
    models = list(WHISPER_MODELS)
    whisper_prompt = str(prompt or "").strip()
    local_mode = not str(api_key or "").strip()
    fallback = False
    local_model = None

    for index, chunk in enumerate(chunks):
        if now() - started >= budget:
            reason = "time_budget"
            _emit_transcribe_status(
                on_status,
                index,
                min(index + 1, total) if total else 0,
                total,
                local_mode,
                fallback,
                message="실행 시간 한도에 도달해 전사를 마무리했어요",
            )
            break
        if isinstance(chunk, dict):
            path = str(chunk.get("path") or chunk.get("file") or "")
            offset = float(chunk.get("offset") if chunk.get("offset") is not None else index * chunk_seconds)
            window_duration = float(chunk.get("duration") or 0)
        else:
            path = chunk
            offset = index * chunk_seconds
            window_duration = 0
        current = index + 1
        result = None
        engine_local = local_mode
        model_used = ""
        groq_status = 0
        groq_auth_failed = False

        if not local_mode:
            for model in models:
                for attempt in range(2):
                    status, data = whisper_chunk(path, model, api_key, prompt=whisper_prompt)
                    if status == 200 and isinstance(data, dict):
                        result = data
                        model_used = model
                        break
                    groq_status = status
                    if status == 429:
                        break
                    if status in (500, 502, 503):
                        time.sleep(3)
                        continue
                    if status in (401, 403):
                        groq_auth_failed = True
                    break
                if result is not None:
                    break
                if groq_auth_failed:
                    break
                if groq_status == 429:
                    continue
                if groq_status not in (500, 502, 503):
                    break
            if result is None:
                local_mode = True
                fallback = True
                engine_local = True
                if groq_status == 429:
                    switch_note = "Groq 한도에 걸려 로컬 AI로 전환했어요"
                elif groq_auth_failed:
                    switch_note = "Groq 인증에 실패해 로컬 AI로 전환했어요"
                else:
                    switch_note = "Groq 호출에 실패해 로컬 AI로 전환했어요"
                log(f"groq transcribe failed (http {groq_status}) → local faster-whisper fallback")
                _emit_transcribe_status(
                    on_status,
                    index,
                    current,
                    total,
                    local=True,
                    fallback=True,
                    switched=True,
                    message=switch_note,
                )

        if result is None and local_mode:
            if now() - started >= budget:
                reason = "time_budget"
                _emit_transcribe_status(
                    on_status,
                    index,
                    current,
                    total,
                    local=True,
                    fallback=fallback,
                    message="실행 시간 한도에 도달해 전사를 마무리했어요",
                )
                break
            try:
                if local_model is None:
                    _emit_transcribe_status(
                        on_status,
                        index,
                        current,
                        total,
                        local=True,
                        fallback=fallback,
                        message="로컬 AI 모델을 준비하고 있어요…",
                    )
                    local_model = load_local_whisper_model()
                if now() - started >= budget:
                    reason = "time_budget"
                    _emit_transcribe_status(
                        on_status,
                        index,
                        current,
                        total,
                        local=True,
                        fallback=fallback,
                        message="실행 시간 한도에 도달해 전사를 마무리했어요",
                    )
                    break
                _emit_transcribe_status(
                    on_status,
                    index,
                    current,
                    total,
                    local=True,
                    fallback=fallback,
                    message="로컬 AI로 이어서 전사 중…" if fallback else "로컬 AI로 전사 중…",
                )
                result = transcribe_local_chunk(local_model, path, initial_prompt=whisper_prompt)
                engine_local = True
                model_used = "local"
            except ImportError:
                reason = "local_unavailable"
                log("faster-whisper is not installed")
                break
            except Exception as e:
                reason = "local_error"
                log("local transcribe failed: " + type(e).__name__ + ": " + str(e)[:200])
                break

        if not isinstance(result, dict):
            if not reason:
                if groq_status == 429:
                    reason = "rate_limit"
                elif groq_auth_failed:
                    reason = "auth"
                elif groq_status:
                    reason = f"http_{groq_status}"
                else:
                    reason = "empty"
            break

        text = str(result.get("text") or "").strip()
        segments = result.get("segments")
        if isinstance(segments, list) and segments:
            for seg in segments:
                if not isinstance(seg, dict):
                    continue
                seg_text = " ".join(str(seg.get("text") or "").split()).strip()
                if not seg_text:
                    continue
                start = offset + float(seg.get("start") or 0)
                end = offset + float(seg.get("end") or seg.get("start") or 0)
                item = {"start": start, "end": end, "text": seg_text}
                if model_used:
                    item["model"] = model_used
                for metric in ("no_speech_prob", "avg_logprob", "compression_ratio"):
                    value = seg.get(metric)
                    if isinstance(value, (int, float)):
                        item[metric] = float(value)
                collected_segments.append(item)
        elif text:
            fallback_end = float(offset + (window_duration or chunk_seconds))
            item = {"start": float(offset), "end": fallback_end, "text": text}
            if model_used:
                item["model"] = model_used
            collected_segments.append(item)
        chunk_len = None
        if isinstance(segments, list) and segments:
            try:
                chunk_len = float(segments[-1].get("end") or 0)
            except Exception:
                chunk_len = None
        if window_duration > 0:
            covered += int(min(chunk_len, window_duration)) if chunk_len else int(window_duration)
        else:
            covered += int(chunk_len) if chunk_len else chunk_seconds
        log(f"transcribe chunk {index + 1}/{total} ok ({'local' if engine_local else 'groq'})")
        if on_chunk:
            try:
                on_chunk(index + 1, total)
            except Exception:
                pass
        _emit_transcribe_status(
            on_status,
            index + 1,
            current,
            total,
            local=engine_local,
            fallback=fallback,
            message="로컬 AI 전사 완료" if engine_local else "Groq Whisper 전사 완료",
        )
    cleaned_segments = clean_transcript_segments(collected_segments)
    if len(cleaned_segments) != len(collected_segments):
        log(f"transcript filter: {len(collected_segments)} → {len(cleaned_segments)} segments")
    def model_tag(seg):
        if not tag_models:
            return ""
        model = str(seg.get("model") or "")
        if not model or model == WHISPER_MAIN_MODEL:
            return ""
        if model == "local":
            return "(로컬 AI) "
        if "turbo" in model:
            return "(turbo) "
        return ""

    transcript_lines = [
        f"[{fmt_ts(seg.get('start') or 0)}] {model_tag(seg)}{seg['text']}" for seg in cleaned_segments
    ]
    return "\n".join(transcript_lines), covered, reason


def extract_gemini_text(data):
    try:
        candidates = data.get("candidates") or []
        for cand in candidates:
            content = cand.get("content") or {}
            for part in content.get("parts") or []:
                if part.get("thought"):
                    continue
                text = part.get("text")
                if text:
                    return str(text).strip()
    except Exception:
        return ""
    return ""


def gemini_generate(prompt, api_key):
    models = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.35, "maxOutputTokens": 8192},
    }
    body = json.dumps(payload).encode("utf-8")
    for model in models:
        url = GEMINI_API.format(model=model, key=urllib.parse.quote(api_key))
        for attempt in range(2):
            status, resp, _ = http_request(
                url, method="POST", headers={"Content-Type": "application/json", "User-Agent": USER_AGENT}, data=body, timeout=300
            )
            if status == 200:
                data = parse_json(resp) or {}
                text = extract_gemini_text(data)
                cand = (data.get("candidates") or [{}])[0]
                usage = data.get("usageMetadata") or {}
                log(f"gemini {model}: finish={cand.get('finishReason')} len={len(text)} out_tokens={usage.get('candidatesTokenCount')} thoughts={usage.get('thoughtsTokenCount')}")
                if len(text) >= 120:
                    return text, model
                break
            log(f"gemini {model} http {status}")
            if status in (429, 500, 502, 503):
                time.sleep(5)
                continue
            break
    return "", ""


GROQ_SYSTEM_DEFAULT = "너는 치지직 다시보기 방송을 정리해 주는 편집자야. 한국어로 답해."
GROQ_SYSTEM_CAFE_REVIEW = (
    "너는 치지직 다시보기를 본 팬이야. 네이버 카페에 올릴 팬 후기를 마크다운 없이 순수 텍스트로 "
    "자연스럽고 담백하게 써. 딱딱한 AI 말투와 상투적인 문장은 쓰지 마. 한국어로 답해."
)
GROQ_SYSTEM_ACCURATE = (
    "너는 치지직 다시보기 전사 대본을 검증하며 요약하는 편집자야. 자료에 실제로 나온 말만 쓰고, "
    "불확실한 부분은 지어내지 말고 [불분명]으로 표시해. 모든 불릿에는 [시점]과 원문 짧은 인용을 달아. 한국어로 답해."
)


def groq_generate(prompt, api_key, system=None):
    models = ["llama-3.3-70b-versatile", "openai/gpt-oss-120b"]
    for model in models:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system or GROQ_SYSTEM_DEFAULT},
                {"role": "user", "content": prompt[:60000]},
            ],
            "temperature": 0.35,
            "max_tokens": 4096,
        }
        status, resp, _ = http_request(
            f"{GROQ_API}/chat/completions",
            method="POST",
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json", "User-Agent": USER_AGENT},
            data=json.dumps(payload).encode("utf-8"),
            timeout=180,
        )
        if status == 200:
            data = parse_json(resp) or {}
            try:
                text = data["choices"][0]["message"]["content"].strip()
            except Exception:
                text = ""
            if text:
                return text, model
        if status in (401, 403):
            break
    return "", ""


def build_prompt(meta, chat_text, transcript, mode, transcript_note):
    title = meta.get("videoTitle") or ""
    channel = (meta.get("channel") or {}).get("channelName") or ""
    duration = int(meta.get("duration") or 0)
    tags = ", ".join(meta.get("tags") or [])
    category = meta.get("videoCategoryValue") or meta.get("videoCategory") or ""
    lines = [
        "아래 자료는 치지직 다시보기 한 편의 정보, 채팅 기록 분석, 음성 전사 대본이야.",
        "이 자료만 근거로 방송을 자세히 정리해 줘.",
        "",
        "[영상 정보]",
        f"- 제목: {title}",
        f"- 채널: {channel}",
        f"- 길이: {fmt_duration(duration)}",
        f"- 방송일: {meta.get('publishDate') or ''}",
        f"- 조회수: {meta.get('readCount') or 0}",
        f"- 카테고리: {category}",
        f"- 태그: {tags}",
        f"- 정리 모드: {mode}",
        "",
        "[채팅 분석 내용]",
        chat_text,
        "",
        "[음성 전사 대본]",
    ]
    if transcript:
        lines.append(transcript_note)
        lines.append(transcript[:800000])
    else:
        lines.append("음성 전사 없음 (채팅만으로 정리)")
    lines += [
        "",
        "[작성 규칙]",
        "- 반드시 위 자료에 나온 내용만 써. 확인할 수 없는 내용은 추측하지 말고 '확인되지 않음'이라고 적어.",
        "- 한국어로, 너무 딱딱하지 않게 빠르게 읽히도록 써.",
        "- 표는 쓰지 말고 불릿과 번호 목록만 써. 코드블록(```)은 쓰지 마.",
        "- 시간은 영상 기준 `HH:MM:SS` 형식으로 적어.",
        "- 등장인물 이름, 게임 이름, 노래 제목, 에피소드, 웃긴 장면을 최대한 구체적으로 담아.",
        "- 노래나 게임 제목은 확실하지 않으면 '제목 불명'이라고 적어.",
        "- 분량은 영상 길이에 맞게: 짧은 영상은 1,200자 이상, 긴 영상은 3,000~5,000자.",
        "- 아래 제목과 순서를 그대로 지켜.",
        "",
        "## 📌 한 줄 요약",
        "...",
        "",
        "## 🎬 방송 전체 흐름",
        "...",
        "",
        "## ⏱️ 시간대별 타임라인",
        "- `00:00:00` ...",
        "",
        "## 🔥 하이라이트 · 웃음 포인트",
        "- `00:00:00` ...",
        "",
        "## 🎤 부른 노래 · 게임 · 콘텐츠",
        "- ...",
        "",
        "## 💬 채팅 분위기 · 후원",
        "- ...",
    ]
    return "\n".join(lines)


ACCURATE_BULLET_TS_RE = re.compile(r"^\s*[-•]\s*\[(?:\d{1,2}:)?\d{2}:\d{2}\]")
ACCURATE_QUOTE_RE = re.compile(r"[\"“”'‘’「」]")


def build_accurate_digest_prompt(meta, chat_text, transcript, transcript_note, windows=None):
    """정확 모드 요약 프롬프트 — 시점·원문 인용 근거와 환각 금지를 강제한다."""
    meta = meta if isinstance(meta, dict) else {}
    title = meta.get("videoTitle") or ""
    channel = (meta.get("channel") or {}).get("channelName") or ""
    duration = int(meta.get("duration") or 0)
    tags = ", ".join(meta.get("tags") or [])
    category = meta.get("videoCategoryValue") or meta.get("videoCategory") or ""
    window_text = ""
    if isinstance(windows, list) and windows:
        parts = []
        for w in windows:
            try:
                start = int(w.get("start") or 0)
                end = start + int(w.get("duration") or 0)
            except (TypeError, ValueError):
                continue
            label = "오프닝" if w.get("kind") == "opening" else "채팅 피크"
            parts.append(f"{fmt_ts(start)}~{fmt_ts(end)}({label})")
        if parts:
            window_text = " · 전사 구간: " + ", ".join(parts)
    lines = [
        "너는 치지직 다시보기 방송을 ‘확인 가능한 사실만’ 정리하는 검증 담당 편집자야.",
        "아래 자료(채팅 분석 + 음성 전사 대본)에 실제로 적힌 내용만 근거로 요약해 줘.",
        "",
        "[영상 정보]",
        f"- 제목: {title}",
        f"- 채널: {channel}",
        f"- 길이: {fmt_duration(duration)}",
        f"- 방송일: {meta.get('publishDate') or ''}",
        f"- 카테고리: {category}",
        f"- 태그: {tags}",
        "- 정리 모드: 정확 모드 (오프닝 토크 + 채팅 화력 피크 집중 전사)",
        "",
        "[채팅 분석 내용]",
        chat_text,
        "",
        "[음성 전사 대본]",
    ]
    if transcript:
        if transcript_note:
            lines.append(transcript_note)
        if window_text:
            lines.append(window_text.strip())
        lines.append(transcript[:800000])
    else:
        lines.append("음성 전사 없음 — 채팅 분석만으로는 스트리머 발언을 확인할 수 없어.")
    lines += [
        "",
        "[절대 지킬 규칙]",
        "- 자료에 실제로 나온 말과 일치하는 내용만 써. 자료에 없는 사실·추측·확대 해석은 절대 지어내지 마.",
        "- 확인할 수 없거나 전사가 깨진 부분은 억지로 메우지 말고 `[불분명]`이라고 표시하거나 생략해.",
        "- 전사 대본은 `[시점]` 뒤에 스트리머가 한 말, 채팅 분석은 시청자 반응이야. 이 둘을 섞지 마.",
        "  · 스트리머 발언은 반드시 음성 전사 대본에서 인용하고, 채팅은 ‘채팅 반응:’이라고 붙여.",
        "  · 채팅에 난 단어·농담을 스트리머가 말한 것처럼 쓰지 마.",
        "- 모든 요약 불릿은 반드시 맨 앞에 영상 기준 `[HH:MM:SS]` 시점(1시간 미만 구간은 `[MM:SS]`도 가능)을 적고,",
        "  전사 대본에서 확인되는 짧은 원문 인용을 큰따옴표로 이어서 적어: `- [00:12:34] \"원문 짧은 인용\" — 설명`.",
        "  인용은 25자 안팎으로 짧게, 대본과 표현을 바꾸지 말고 그대로 옮겨.",
        "- `(turbo)` 또는 `(로컬 AI)` 표시가 붙은 줄은 폴백 전사라 정확도가 낮아.",
        "  가능하면 표시 없는 whisper-large-v3 줄을 우선하고, 폴백 줄을 인용할 때는 설명에 `(turbo 폴백)`처럼 밝혀.",
        "- 받아쓰기가 어색한 문장·오타·알아볼 수 없는 자동 자막 조각은 그대로 인용하지 말고 [불분명]으로 처리해.",
        "- 자료에 없는 고유명사(노래·게임·인물·에피소드·프로그램 이름)는 지어내지 말고 `[불분명]`이라고 적어.",
        "- 한국어로, 표·코드블록 없이 불릿만 써. 부가 설명은 간결하게.",
        "- 아래 제목과 순서를 그대로 지켜. 한 줄 요약은 불릿이 아니라 한두 문장으로 써.",
        "",
        "## 🎯 한 줄 요약",
        "(어떤 방송이었는지 확인된 내용만 한두 문장으로)",
        "",
        "## 🎙️ 오프닝 토크",
        "- [00:00:00] \"전사 원문 인용\" — 무슨 이야기였는지",
        "",
        "## 🔥 채팅 반응이 몰린 구간",
        "- [00:00:00] \"전사 원문 인용\" — 설명 (채팅 반응: ...)",
        "",
        "## 📝 그 밖에 확인된 내용",
        "- [00:00:00] \"전사 원문 인용\" — 설명",
        "",
        "## ❓ 불분명한 부분",
        "- [00:00:00] [불분명] 왜 불분명한지 짧게 (없으면 ‘없음’)",
    ]
    return "\n".join(lines)


def audit_accurate_summary(text):
    """정확 모드 요약의 불릿이 시점과 인용을 갖췄는지 세어 본다(로그·검증용)."""
    bullets = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or not (line.startswith("- ") or line.startswith("• ")):
            continue
        bullets.append(line)
    grounded = [b for b in bullets if ACCURATE_BULLET_TS_RE.match(b) and ACCURATE_QUOTE_RE.search(b)]
    return {"bullets": len(bullets), "grounded": len(grounded)}


def fallback_summary(meta, chat):
    channel = (meta.get("channel") or {}).get("channelName") or ""
    lines = [
        "## 📌 한 줄 요약",
        f"{meta.get('videoTitle') or '치지직 다시보기'} — {channel}",
        "",
        "## 🎬 방송 정보",
        f"- 채널: {channel}",
        f"- 길이: {fmt_duration(int(meta.get('duration') or 0))}",
        f"- 방송일: {meta.get('publishDate') or ''}",
        "",
        "## 💬 채팅 분석",
        f"- 전체 채팅: {chat['total']:,}개 · 참여 시청자 약 {chat['unique']:,}명",
    ]
    if chat["top_words"]:
        lines.append("- 자주 나온 단어: " + ", ".join(f"{w}({c})" for w, c in chat["top_words"][:20]))
    if chat["peaks"]:
        lines.append("- 채팅 화력 피크:")
        for p in sorted(chat["peaks"], key=lambda x: -x["count"])[:6]:
            lines.append(f"  · `{fmt_ts(p['start'])}`~`{fmt_ts(p['end'])}` — {p['count']}개")
    for line in lines:
        pass
    return "\n".join(lines) + "\n\n> AI 요약 호출이 실패해서 채팅 통계만으로 정리했어요."


CAFE_REVIEW_TAGS = ("[제목 추천]", "[본문]", "[참고 타임스탬프]")
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
CAFE_REVIEW_DEFAULT_TONE = "담백한 팬 후기"
CAFE_REVIEW_TONES = {
    "담백한 팬 후기": {
        "guide": "과장 없이 차분하게, 방송을 본 팬이 카페에 일기를 남기듯 담백하게 써. 좋았던 장면은 구체적으로 짚어.",
        "length": "1,200~2,400자",
    },
    "감동/응원 느낌": {
        "guide": "방송에서 느낀 감동과 응원의 마음을 조금 따뜻하게 담아. 다만 과장된 감탄이나 상투적인 문장은 쓰지 마.",
        "length": "1,200~2,400자",
    },
    "짧고 굵은 핵심": {
        "guide": "짧고 간결하게. 꼭 기억할 장면과 멘트, 타임스탬프만 골라 핵심만 써.",
        "length": "500~1,000자",
    },
}
CAFE_REVIEW_TONE_ALIASES = {
    "plain": "담백한 팬 후기",
    "담백": "담백한 팬 후기",
    "담백한팬후기": "담백한 팬 후기",
    "warm": "감동/응원 느낌",
    "감동": "감동/응원 느낌",
    "응원": "감동/응원 느낌",
    "감동응원": "감동/응원 느낌",
    "감동응원느낌": "감동/응원 느낌",
    "short": "짧고 굵은 핵심",
    "짧고": "짧고 굵은 핵심",
    "짧게": "짧고 굵은 핵심",
    "짧고굵은핵심": "짧고 굵은 핵심",
}


def normalize_cafe_tone(value):
    raw = " ".join(str(value or "").split()).strip()
    if not raw:
        return CAFE_REVIEW_DEFAULT_TONE
    if raw in CAFE_REVIEW_TONES:
        return raw
    key = raw.lower().replace(" ", "")
    if key in CAFE_REVIEW_TONE_ALIASES:
        return CAFE_REVIEW_TONE_ALIASES[key]
    for label in CAFE_REVIEW_TONES:
        if key == label.lower().replace(" ", ""):
            return label
    return CAFE_REVIEW_DEFAULT_TONE


def cafe_review_filename(video_no):
    return f"cafe_review_{video_no}.txt"


def build_cafe_review_prompt(meta, chat_text, transcript, tone, transcript_note):
    tone_label = normalize_cafe_tone(tone)
    tone_info = CAFE_REVIEW_TONES[tone_label]
    title = meta.get("videoTitle") or ""
    channel = (meta.get("channel") or {}).get("channelName") or ""
    duration = int(meta.get("duration") or 0)
    tags = ", ".join(meta.get("tags") or [])
    category = meta.get("videoCategoryValue") or meta.get("videoCategory") or ""
    lines = [
        "너는 치지직 다시보기를 본 팬이야. 아래 자료만 보고 네이버 카페 게시판에 바로 붙여넣을 수 있는 팬 후기 초안을 써 줘.",
        "",
        "[말투]",
        f"- {tone_label}: {tone_info['guide']}",
        f"- 분량: {tone_info['length']} 정도",
        "",
        "[절대 지킬 규칙]",
        "- 아래 자료에 실제로 나온 내용만 근거로 써. 자료에 없는 장면, 멘트, 게임·노래 제목, 에피소드, 감정은 절대 지어내지 마.",
        "- 자료에 직접 나오지 않은 사실(누가 만들었다, 제작 비하인드, 이유·사연 등)은 추측해서 쓰지 마.",
        "- 확실하지 않은 고유명사(게임·노래·인물)는 억지로 적지 말고 자연스럽게 넘어가.",
        "- 전사 대본에 잘못 받아쓴 듯한 어색한 문장·단어(오타, 깨진 문장)는 그대로 인용하지 말고 상황만 자연스럽게 요약해. 인용은 자료에서 또렷하게 확인되는 멘트·채팅만 하고, 알아볼 수 없는 자동 자막 조각은 절대 옮기지 마.",
        "- 감상에서도 직접 하지 않은 행동·감각(예: '눈을 감았다', '박수를 쳤다')을 지어내지 말고, 일반적인 느낌만 한두 줄로 써.",
        "- '채팅 화력 피크', '채팅 N개', '시청자 N명' 같은 분석 용어·통계 숫자는 후기 본문에 쓰지 마.",
        "- 마크다운 기호 금지: **굵게**, __밑줄__, ## 제목, ###, ---, ===, > 인용, `백틱`, *, - 같은 목록 기호를 본문에 쓰지 마. 제목도 그냥 한 줄 글자로 써.",
        "- 이모지는 정말 필요할 때만 0~2개. 이모티콘·특수문자로 꾸미지 마.",
        "- '오늘도 정말 뜻깊고 행복한 시간이었습니다', '함께해 주셔서 감사합니다', '다음에도 많은 사랑 부탁드립니다' 같은 딱딱한 AI 말투와 상투적인 문장을 쓰지 마.",
        "- 사람이 카페에 후기를 쓰듯 자연스럽고 담백하게 써. 과장된 칭찬, 번역체, 보고서 말투 금지.",
        "- 제목은 카페 게시판에 사람이 직접 쓴 듯한 말투로. '방송 정리', '~ 감상' 같은 리포트식 제목이나 너무 시적인 제목은 피해.",
        "- 타임스탬프는 (01:23:45) 형식으로 적고, 실제 자료에서 확인한 시각만 써. 본문 전체에서 3~6개만 골라 꼭 필요한 곳에 자연스럽게 넣고, 모든 문장 앞에 붙이지는 마.",
        "- 아래 세 덩어리의 제목과 순서를 그대로 지켜. 앞뒤에 다른 설명이나 인사말을 덧붙이지 마.",
        "",
        "[출력 형식]",
        "[제목 추천]",
        "1. ...",
        "2. ...",
        "3. ...",
        "",
        "[본문]",
        "(도입 1~2줄: 이 방송을 본 소감이나 가벼운 인사)",
        "(방송 주요 흐름·재밌었던 장면·코너 이야기를 시간 순으로 풀어 쓰면서 (00:00:00) 형식의 타임스탬프를 문장 안에 자연스럽게 녹이기)",
        "(기억에 남은 멘트나 채팅 반응을 실제 자료에 있는 그대로 한두 줄 인용)",
        "(마무리 1~2줄: 짧은 소감. 상투적인 마무리 금지)",
        "",
        "[참고 타임스탬프]",
        "(00:00:00) 본문에서 다루지 않았거나 다시 보면 좋은 구간을 어떤 장면인지 짧은 설명으로 한 줄에 하나씩 몇 개 (따옴표로 대사·가사를 인용하지 마)",
        "",
        "[영상 정보]",
        f"- 제목: {title}",
        f"- 채널: {channel}",
        f"- 길이: {fmt_duration(duration)}",
        f"- 방송일: {meta.get('publishDate') or ''}",
        f"- 카테고리: {category}",
        f"- 태그: {tags}",
        f"- 말투: {tone_label}",
        "",
        "[채팅 분석 내용]",
        chat_text,
        "",
        "[음성 전사 대본]",
    ]
    if transcript:
        if transcript_note:
            lines.append(transcript_note)
        lines.append(transcript[:800000])
    else:
        lines.append("음성 전사 없음 (채팅만으로 작성)")
    return "\n".join(lines)


def sanitize_cafe_review(text):
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    raw = re.sub(r"^\s*```[a-zA-Z0-9_-]*\s*$", "", raw, flags=re.M)
    raw = raw.replace("```", "")
    raw = raw.replace("**", "").replace("__", "").replace("`", "")
    raw = re.sub(r"^\s{0,3}#{1,6}\s*", "", raw, flags=re.M)
    raw = re.sub(r"^\s*(?:-{3,}|\*{3,}|_{3,}|={3,})\s*$", "", raw, flags=re.M)
    raw = re.sub(r"^\s*>\s?", "", raw, flags=re.M)
    raw = re.sub(r"^\s*[-*•]\s+", "", raw, flags=re.M)
    start = raw.find("[제목 추천]")
    if start > 0:
        raw = raw[start:]
    raw = "\n".join(line.rstrip() for line in raw.split("\n"))
    raw = re.sub(r"\n{3,}", "\n\n", raw).strip()
    if len(EMOJI_RE.findall(raw)) > 2:
        raw = EMOJI_RE.sub("", raw)
        raw = re.sub(r"[ \t]{2,}", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw).strip()
    return raw


def has_cafe_review_sections(text):
    body = str(text or "")
    positions = [body.find(tag) for tag in CAFE_REVIEW_TAGS]
    return all(p >= 0 for p in positions) and positions == sorted(positions)


def fallback_cafe_review(meta, chat, tone=CAFE_REVIEW_DEFAULT_TONE):
    tone_label = normalize_cafe_tone(tone)
    title = str(meta.get("videoTitle") or "치지직 다시보기").strip()
    channel = str((meta.get("channel") or {}).get("channelName") or "").strip()
    duration_sec = int(meta.get("duration") or 0)
    publish = str(meta.get("publishDate") or "").strip()
    date_part = publish[:10] if re.match(r"\d{4}-\d{2}-\d{2}", publish) else ""
    titles = []
    if channel and date_part:
        titles.append(f"{date_part} {channel} 다시보기 후기")
    elif channel:
        titles.append(f"{channel} 다시보기 후기")
    else:
        titles.append(f"{title} 다시보기 후기")
    titles.append(f"'{title}' 보고 왔어요")
    if chat.get("total"):
        titles.append(f"{title} 짧은 감상 ({chat['total']:,}개 채팅과 함께)")
    else:
        titles.append(f"{title} 기억에 남는 장면")
    while len(titles) < 3:
        titles.append(f"{title} 후기 {len(titles) + 1}")

    body = []
    intro = (channel + "의 " if channel else "") + f"'{title}' 다시보기를 보고 적어 봅니다."
    body.append(intro)
    body.append("AI 후기 생성이 안 돼서 채팅 기록에서 확인한 내용만 담았어요.")
    if duration_sec:
        body.append(f"방송 길이는 {fmt_duration(duration_sec)}였어요.")
    if chat.get("total"):
        words = ", ".join(f"'{w}'" for w, _ in chat.get("top_words", [])[:5])
        line = f"채팅은 모두 {chat['total']:,}개가 올라왔고, 참여한 시청자는 약 {chat.get('unique', 0):,}명이었어요."
        if words:
            line += f" 채팅에서 자주 보인 말은 {words} 쪽이었어요."
        body.append(line)
        peaks = sorted(chat.get("peaks", []), key=lambda p: -p["count"])[:3]
        for p in peaks:
            sample = ""
            if p.get("samples"):
                first = " ".join(str(p["samples"][0]).split())
                if 2 <= len(first) <= 30 and not re.fullmatch(r"[ㅋㅎㅠㅜ캬ㅑㅏㅓㅗㅜㅣ!?\s]+", first):
                    sample = f" '{first}' 같은 채팅이 오가던 구간이에요."
            body.append(f"({fmt_ts(p['start'])}) 무렵에는 채팅 {p['count']}개가 몰렸어요.{sample}")
    else:
        body.append("채팅 기록과 음성 전사가 충분하지 않아 구체적인 장면은 담지 못했어요.")
    body.append("전체 방송 내용은 다시보기에서 직접 확인해 주세요.")

    stamps = []
    for p in sorted(chat.get("peaks", []), key=lambda x: x["start"])[:5]:
        words = ", ".join(w for w, _ in p.get("words", [])[:3])
        note = f"채팅 {p['count']}개가 몰린 구간" + (f" ({words})" if words else "")
        stamps.append(f"({fmt_ts(p['start'])}) {note}")
    if not stamps:
        stamps.append("(00:00:00) 다시보기 시작 지점")

    lines = ["[제목 추천]"]
    for i, opt in enumerate(titles[:3], 1):
        lines.append(f"{i}. {opt}")
    lines += ["", "[본문]", "\n".join(body), "", "[참고 타임스탬프]", "\n".join(stamps)]
    return "\n".join(lines)


def finalize_cafe_review(raw_text, meta, chat, tone=CAFE_REVIEW_DEFAULT_TONE):
    cleaned = sanitize_cafe_review(raw_text)
    if len(cleaned) < 150 or not has_cafe_review_sections(cleaned):
        return fallback_cafe_review(meta, chat, tone)
    return cleaned


def send_cafe_review(token, channel_id, meta, content, requester="", transcript_label="", tone_label="", notice=""):
    video_no = str(meta.get("videoNo") or "")
    filename = cafe_review_filename(video_no)
    header_lines = []
    if notice:
        header_lines.append(f"⚠️ {notice}")
    header_lines.append(f"`{filename}` 파일을 첨부했어요. 파일을 열어 그대로 복사해 카페에 붙여넣으면 돼요.")
    header = "\n".join(header_lines) + "\n\n"
    footer_parts = [CAFE_STATUS_FOOTER]
    channel_name = str((meta.get("channel") or {}).get("channelName") or "")[:200]
    if channel_name:
        footer_parts.append(channel_name)
    if tone_label:
        footer_parts.append(tone_label)
    if transcript_label:
        footer_parts.append(transcript_label)
    if requester:
        footer_parts.append("요청 " + requester)
    footer_text = " · ".join(footer_parts)[:2000]

    preview_budget = max(200, 3900 - len(header))
    description = header + content[:preview_budget]
    if len(content) > preview_budget:
        description += "\n\n… 전체 내용은 첨부한 파일에서 확인해 주세요."
    embed = {
        "title": ("📝 카페 후기 초안" + (f" · {tone_label}" if tone_label else ""))[:250],
        "url": vod_url(video_no),
        "color": STATUS_DONE_COLOR,
        "description": description[:4096],
        "footer": {"text": footer_text},
    }
    payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    status, _ = discord_upload_file(token, channel_id, payload, filename, content)
    if status not in (200, 201):
        log(f"cafe review upload failed: http {status}")
        return False
    rest = content[preview_budget:]
    if rest:
        for i, chunk in enumerate(split_chunks(rest, 3900)[:8]):
            page_embed = {
                "title": f"📝 카페 후기 초안 ({i + 2})",
                "url": vod_url(video_no),
                "color": STATUS_DONE_COLOR,
                "description": chunk[:4096],
                "footer": {"text": footer_text},
            }
            post_status, _ = discord_post(
                token, channel_id, {"embeds": [page_embed], "allowed_mentions": {"parse": []}}
            )
            if post_status not in (200, 201):
                break
            time.sleep(0.3)
    return True


def split_chunks(text, limit=3900):
    chunks = []
    cur = []
    for raw_line in text.replace("\r\n", "\n").split("\n"):
        line = raw_line.rstrip()
        while len(line) > limit:
            if cur:
                chunks.append("\n".join(cur).strip())
                cur = []
            chunks.append(line[:limit].strip())
            line = line[limit:]
        candidate = "\n".join(cur + [line])
        if len(candidate) > limit and cur:
            chunks.append("\n".join(cur).strip())
            cur = [line]
        else:
            cur.append(line)
    if cur:
        chunks.append("\n".join(cur).strip())
    return [c for c in chunks if c]


STATUS_ACTIVE_COLOR = 0x5865F2
STATUS_DONE_COLOR = 0x00C73C
STATUS_FAILED_COLOR = 0xD9534F
STATUS_FOOTER = "치지직 다시보기 정리"
STATUS_TITLES = {
    "collect": "1/4 🔍 영상 정보 · 채팅 수집 중",
    "audio": "2/4 🎧 오디오 추출 · 음성 인식 중",
    "chat_only": "2/4 💬 채팅 하이라이트 분석 중",
    "summary": "3/4 🤖 AI 요약 생성 중",
    "done": "4/4 ✅ 정리 완료!",
    "failed": "❌ 정리 실패",
}

CAFE_STATUS_FOOTER = "치지직 다시보기 카페 후기"
CAFE_STATUS_TITLES = {
    "collect": "1/4 🔍 영상 정보 · 채팅 수집 중",
    "audio": "2/4 🎧 오디오 추출 · 음성 인식 중",
    "chat_only": "2/4 💬 채팅 하이라이트 분석 중",
    "summary": "3/4 ✍️ 카페 후기 초안 작성 중",
    "done": "4/4 ✅ 카페 후기 초안 완성!",
    "failed": "❌ 후기 초안 실패",
}

def audio_status_title(*, done=None, current=None, total=None, local=False, fallback=False):
    if not total:
        return STATUS_TITLES["audio"]
    step = current if current else (done if done else 1)
    step = max(1, min(int(total), int(step)))
    if fallback:
        engine = "로컬 AI 전환"
    elif local:
        engine = "로컬 AI"
    else:
        engine = "Groq Whisper"
    return f"2/4 🎧 음성 인식 중 ({engine} · {step}/{int(total)} 구간)"


def status_payload(title, lines, color=STATUS_ACTIVE_COLOR, url=None, timestamp=None, footer=STATUS_FOOTER):
    embed = {
        "title": str(title)[:250],
        "color": color,
        "description": "\n".join(str(line) for line in lines if line)[:4000],
        "footer": {"text": footer or STATUS_FOOTER},
    }
    if url:
        embed["url"] = url
    if timestamp:
        embed["timestamp"] = timestamp
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def vod_url(video_no):
    return f"https://chzzk.naver.com/video/{video_no}"


def actions_run_url():
    server = env("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    repo = env("GITHUB_REPOSITORY")
    run_id = env("GITHUB_RUN_ID")
    if repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def parse_curl_response(raw):
    out = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    parts = out.rsplit("\n", 1)
    status = 0
    if len(parts) == 2:
        try:
            status = int(parts[1].strip())
        except Exception:
            status = 0
        data = parse_json(parts[0].encode("utf-8")) or {}
    else:
        data = parse_json(out.encode("utf-8")) or {}
    if not isinstance(data, dict):
        data = {}
    return status, data


def discord_request(token, method, path, payload):
    body = json.dumps(payload).encode("utf-8")
    cmd = [
        "curl",
        "-sS",
        "-m",
        "30",
        "-X",
        method,
        "-w",
        "\n%{http_code}",
        "-H",
        "Authorization: Bot " + token,
        "-H",
        "Content-Type: application/json",
        "--data-binary",
        "@-",
        f"{DISCORD_API}{path}",
    ]
    try:
        proc = subprocess.run(cmd, input=body, capture_output=True, timeout=45)
    except Exception:
        return 0, {}
    return parse_curl_response(proc.stdout)


def discord_post(token, channel_id, payload):
    return discord_request(token, "POST", f"/channels/{channel_id}/messages", payload)


def transcript_filename(video_no):
    return f"transcript_{video_no}.txt"


def build_transcript_text(meta, video_no, transcript, chat, chat_text):
    title = str((meta or {}).get("videoTitle") or "").strip()
    channel = str(((meta or {}).get("channel") or {}).get("channelName") or "").strip()
    lines = [f"치지직 다시보기 정리 — {title or video_no}"]
    if channel:
        lines.append(f"채널: {channel}")
    lines.append(f"다시보기: {vod_url(video_no)}")
    lines.append("")
    if transcript and transcript.strip():
        lines.append("[음성 인식 전체 대본]")
        lines.append(transcript.strip())
    elif chat and chat.get("total") and chat_text and chat_text.strip():
        lines.append("[채팅 분석 · 흐름 로그]")
        lines.append(chat_text.strip())
    else:
        return ""
    return "\n".join(lines).rstrip() + "\n"


def build_transcript_message_payload(video_no, title, filename, has_button=True):
    heading = "📄 전체 대본"
    if title:
        heading += f" · {title}"
    embed = {
        "title": heading[:250],
        "url": vod_url(video_no),
        "color": STATUS_DONE_COLOR,
        "description": f"`{filename}` 파일로 전체 대본을 첨부했어요.\n아래 버튼을 누르면 앱 안에서 페이지로 넘겨 볼 수 있어요.",
        "footer": {"text": STATUS_FOOTER},
    }
    payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    if has_button:
        payload["components"] = [
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 1,
                        "label": "📖 전체 대본 보기",
                        "custom_id": f"vod_transcript:{video_no}:0",
                    }
                ],
            }
        ]
    return payload


def save_transcript_to_bot(video_no, title, content):
    url = env("VOD_TRANSCRIPT_URL")
    secret = env("VOD_TRANSCRIPT_SECRET") or env("DISCORD_BOT_TOKEN")
    if not url or not secret or not content or not content.strip():
        return False
    payload = {"videoNo": str(video_no), "title": str(title or "")[:200], "transcript": content}
    status, _, _ = http_request(
        url,
        method="POST",
        headers={
            "Authorization": "Bearer " + secret,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
        data=json.dumps(payload).encode("utf-8"),
        timeout=30,
    )
    return 200 <= status < 300


def build_transcript_upload_body(payload, filename, content):
    return encode_multipart(
        [("payload_json", json.dumps(payload))],
        [("files[0]", filename, "text/plain; charset=utf-8", content.encode("utf-8"))],
    )


def discord_upload_file(token, channel_id, payload, filename, content):
    body, ctype = build_transcript_upload_body(payload, filename, content)
    cmd = [
        "curl",
        "-sS",
        "-m",
        "60",
        "-X",
        "POST",
        "-w",
        "\n%{http_code}",
        "-H",
        "Authorization: Bot " + token,
        "-H",
        "Content-Type: " + ctype,
        "--data-binary",
        "@-",
        f"{DISCORD_API}/channels/{channel_id}/messages",
    ]
    try:
        proc = subprocess.run(cmd, input=body, capture_output=True, timeout=75)
    except Exception:
        return 0, {}
    return parse_curl_response(proc.stdout)


def patch_discord_message(token, channel_id, message_id, payload, request=discord_request, sleeper=time.sleep):
    path = f"/channels/{channel_id}/messages/{message_id}"
    try:
        status, data = request(token, "PATCH", path, payload)
        if status == 429:
            try:
                wait = float(data.get("retry_after") or 0)
            except Exception:
                wait = 0
            sleeper(min(max(wait, 0.5), 5.0))
            status, data = request(token, "PATCH", path, payload)
        return 200 <= status < 300
    except Exception:
        return False


class StatusReporter:
    """디스코드 진행 상황 메시지를 PATCH 로 고친다 — 무슨 일이 있어도 본 작업을 막지 않는다."""

    def __init__(
        self,
        token,
        channel_id,
        message_id,
        *,
        enabled=True,
        patcher=None,
        clock=time.monotonic,
        min_interval=3.0,
        footer=STATUS_FOOTER,
    ):
        self.token = token
        self.channel_id = channel_id
        self.message_id = message_id
        self.enabled = bool(enabled and token and channel_id and message_id)
        self.patcher = patcher or patch_discord_message
        self.clock = clock
        self.min_interval = min_interval
        self.footer = footer or STATUS_FOOTER
        self.last_at = -10**9
        self.lock = threading.Lock()

    def update(self, title, lines, *, force=False, color=STATUS_ACTIVE_COLOR, url=None, timestamp=None):
        if not self.enabled:
            return False
        if not force and self.clock() - self.last_at < self.min_interval:
            return False
        with self.lock:
            now = self.clock()
            if not force and now - self.last_at < self.min_interval:
                return False
            self.last_at = now
            payload = status_payload(
                title, lines, color=color, url=url, timestamp=timestamp, footer=self.footer
            )
            try:
                ok = bool(self.patcher(self.token, self.channel_id, self.message_id, payload))
            except Exception:
                ok = False
            log(f"status: {'ok' if ok else 'failed'} — {str(title)[:60]}")
            return ok


def send_summary(token, channel_id, meta, summary, requester, transcript_label, notice):
    chunks = split_chunks(summary, 3900)
    if notice:
        chunks[0] = f"> ⚠️ {notice}\n\n{chunks[0]}"
    title = ("🎬 " + str(meta.get("videoTitle") or "치지직 다시보기")).strip()[:250]
    url = f"https://chzzk.naver.com/video/{meta.get('videoNo')}"
    channel = meta.get("channel") or {}
    channel_name = str(channel.get("channelName") or "")[:200]
    footer_parts = ["치지직 다시보기 정리"]
    if channel_name:
        footer_parts.append(channel_name)
    footer_parts.append(transcript_label)
    if requester:
        footer_parts.append("요청 " + requester)
    footer_text = " · ".join(footer_parts)[:2000]
    sent = 0
    for i, chunk in enumerate(chunks[:10]):
        embed = {"description": chunk, "color": 0x00C73C, "footer": {"text": footer_text}}
        if i == 0:
            embed["title"] = title
            embed["url"] = url
            thumb = meta.get("thumbnailImageUrl")
            if thumb:
                embed["thumbnail"] = {"url": thumb}
            if channel_name:
                author = {"name": channel_name}
                icon = channel.get("channelImageUrl")
                if icon:
                    author["icon_url"] = icon
                embed["author"] = author
            embed["timestamp"] = datetime.now(timezone.utc).isoformat()
        else:
            embed["title"] = (title + f" ({i + 1}/{min(len(chunks), 10)})")[:250]
            embed["url"] = url
        payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
        status, _ = discord_post(token, channel_id, payload)
        if status not in (200, 201):
            log(f"discord post failed: http {status}")
            return False
        sent += 1
        time.sleep(0.3)
    return sent > 0


def send_error(token, channel_id, text, video_no=None):
    embed = {"title": "❌ 다시보기 정리 실패", "description": str(text)[:4000], "color": 0xD9534F}
    if video_no:
        embed["url"] = f"https://chzzk.naver.com/video/{video_no}"
    status, _ = discord_post(token, channel_id, {"embeds": [embed], "allowed_mentions": {"parse": []}})
    return status in (200, 201)


def main():
    run_started = time.monotonic()
    video_no = env("VIDEO_NO")
    channel_id = env("DISCORD_CHANNEL_ID")
    requester = env("REQUESTER_TAG")[:60]
    mode = env("MODE", "auto")
    if mode not in ("auto", "chat_only", "cafe_review", "auto_digest"):
        mode = "auto"
    cafe_mode = mode == "cafe_review"
    accurate_flag = env("ACCURATE_HIGHLIGHT").lower() in ("1", "true", "yes", "on")
    accurate_mode = (not cafe_mode) and (mode == "auto_digest" or accurate_flag)
    tone_label = normalize_cafe_tone(env("TONE"))
    titles = CAFE_STATUS_TITLES if cafe_mode else STATUS_TITLES
    footer = CAFE_STATUS_FOOTER if cafe_mode else STATUS_FOOTER
    discord_token = env("DISCORD_BOT_TOKEN")
    groq_key = env("GROQ_API_KEY")
    gemini_key = env("GEMINI_API_KEY")
    force_local = env("FORCE_LOCAL").lower() in ("1", "true", "yes", "on")
    transcribe_key = "" if force_local else groq_key
    try:
        transcribe_budget = int(
            env("TRANSCRIBE_TIME_BUDGET", str(TRANSCRIBE_TIME_BUDGET)) or str(TRANSCRIBE_TIME_BUDGET)
        )
    except ValueError:
        transcribe_budget = TRANSCRIBE_TIME_BUDGET
    if transcribe_budget <= 0:
        transcribe_budget = TRANSCRIBE_TIME_BUDGET
    max_audio_seconds = int(env("MAX_AUDIO_SECONDS", "28800") or "28800")
    dry_run = env("DRY_RUN") == "1"
    status_message_id = env("STATUS_MESSAGE_ID")
    if not re.fullmatch(r"\d{1,25}", status_message_id):
        status_message_id = ""
    mask(channel_id)
    mask(requester)
    mask(status_message_id)
    status = StatusReporter(
        discord_token, channel_id, status_message_id, enabled=not dry_run, footer=footer
    )

    if not re.fullmatch(r"\d{1,12}", video_no):
        status.update(
            titles["failed"],
            ["• 원인: 영상 번호를 확인해 주세요."],
            force=True,
            color=STATUS_FAILED_COLOR,
        )
        log("invalid video_no")
        return 2
    if not channel_id or not re.fullmatch(r"\d{1,25}", channel_id):
        log("invalid discord channel id")
        return 2
    if not discord_token and not dry_run:
        log("missing discord token")
        return 2
    video_url = vod_url(video_no)

    meta = None
    try:
        meta = fetch_video_meta(video_no)
        duration_sec = int(meta.get("duration") or 0)
        title = str(meta.get("videoTitle") or "")[:80]
        log(f"meta ok: duration={duration_sec}s")
        base_lines = [f"• 다시보기: {video_url}"]
        if title:
            base_lines.append(f"• 제목: {title}")
        if duration_sec:
            base_lines.append(f"• 길이: {fmt_duration(duration_sec)}")
        status.update(titles["collect"], base_lines + ["• 채팅: 불러오는 중…"], force=True, url=video_url)

        def on_chat_progress(count):
            status.update(titles["collect"], base_lines + [f"• 채팅: {count:,}개 수집 중…"], url=video_url)

        messages, chats_complete = [], False
        try:
            messages, chats_complete = fetch_chats(video_no, duration_sec, on_progress=on_chat_progress)
        except Exception:
            messages, chats_complete = [], False
        chat = analyze_chats(messages, duration_sec)
        log(f"chats: {chat['total']} messages, complete={chats_complete}")
        status.update(
            titles["collect"],
            base_lines + [f"• 채팅: {chat['total']:,}개 수집" + (" 완료" if chats_complete else " (일부만)")],
            force=True,
            url=video_url,
        )
        chat_text = chat_digest(chat, duration_sec)
        if not chats_complete:
            chat_text += "\n(채팅 수집이 일부만 됐거나 끝까지 못 읽었어요.)"

        transcript = ""
        transcript_label = "채팅만"
        notice = ""
        covered = 0
        reason = ""
        digest_windows = []
        if mode in ("auto", "cafe_review", "auto_digest"):
            try:
                status.update(
                    titles["audio"], base_lines + ["• 오디오 추출 중…"], force=True, url=video_url
                )
                with tempfile.TemporaryDirectory(prefix="vod_") as workdir:
                    log("audio: extracting")
                    if accurate_mode:
                        digest_windows = select_digest_windows(
                            duration_sec, chat, max_seconds=auto_digest_max_seconds()
                        )
                        total_window = sum(int(w["duration"]) for w in digest_windows)
                        log(
                            f"accurate: {len(digest_windows)} window(s) total={total_window}s "
                            + ", ".join(
                                f"{w['kind']}:{fmt_ts(w['start'])}~{fmt_ts(w['start'] + w['duration'])}"
                                for w in digest_windows
                            )
                        )
                        chunks = extract_window_audio(meta, workdir, digest_windows)
                    else:
                        chunks = extract_audio(meta, workdir, max_audio_seconds)
                    log(f"audio: {len(chunks)} chunk(s)")
                    engine_label = "Groq Whisper" if transcribe_key else "로컬 AI"
                    status.update(
                        titles["audio"],
                        base_lines
                        + [
                            f"• 오디오 추출 완료 ({len(chunks)}개 구간)",
                            f"• 음성 인식 시작… ({engine_label})",
                        ],
                        force=True,
                        url=video_url,
                    )

                    def on_transcribe_status(state, total_chunks=len(chunks)):
                        total = int(state.get("total") or total_chunks)
                        done = int(state.get("done") or 0)
                        current = int(
                            state.get("current") or (done + 1 if done < total else total) or 1
                        )
                        local = bool(state.get("local"))
                        fallback = bool(state.get("fallback"))
                        title = audio_status_title(
                            done=done, current=current, total=total, local=local, fallback=fallback
                        )
                        lines = base_lines + [
                            f"• 오디오 추출 완료 ({total}개 구간)",
                            f"• 음성 인식 {done}/{total} 구간 완료",
                        ]
                        if state.get("message"):
                            lines.append(f"• {state['message']}")
                        status.update(title, lines, force=bool(state.get("switched")), url=video_url)

                    whisper_prompt = build_whisper_prompt(meta)
                    log(f"transcribe: prompt chars={len(whisper_prompt)}")
                    transcript, covered, reason = transcribe_chunks(
                        chunks,
                        transcribe_key,
                        CHUNK_SECONDS,
                        on_status=on_transcribe_status,
                        time_budget=transcribe_budget,
                        started_at=run_started,
                        prompt=whisper_prompt,
                        **({"tag_models": True} if accurate_mode else {}),
                    )
            except AudioError:
                transcript = ""
                reason = "audio"
            except Exception:
                transcript = ""
                reason = "audio"
            log(f"transcribe: lines={len(transcript.splitlines())} covered={covered}s reason={reason or 'ok'}")

        if mode == "chat_only" or not transcript:
            status.update(
                titles["chat_only"],
                base_lines + [f"• 채팅 {chat['total']:,}개 하이라이트·키워드 정리 완료"],
                force=True,
                url=video_url,
            )

        done_phrase = "후기 초안에 담았어요" if cafe_mode else "정리했어요"
        if mode == "chat_only":
            transcript_label = "채팅만 (빠른 정리)"
        elif transcript:
            total_for_label = duration_sec or covered
            if accurate_mode:
                peak_count = sum(1 for w in digest_windows if w.get("kind") == "peak")
                transcript_label = f"정확 모드 · 오프닝 + 채팅 피크 {peak_count}곳 · {fmt_duration(covered)} 전사"
                if reason == "time_budget":
                    notice = f"실행 시간 한도에 가까워져, 여기까지 전사한 대본과 채팅 기록으로 {done_phrase}."
                elif covered and total_for_label and covered < total_for_label * 0.9:
                    notice = f"방송 전체 중 오프닝 토크와 채팅이 몰린 구간만 골라 전사한 정확 모드예요."
                if "(turbo)" in transcript:
                    turbo_note = "일부 구간은 whisper-large-v3-turbo 폴백 전사라 대본에 (turbo) 표시가 붙어 있어요."
                    notice = f"{notice} {turbo_note}".strip()
            elif covered and total_for_label and covered < total_for_label * 0.9:
                transcript_label = f"음성 전사 {fmt_ts(covered)}분량 + 채팅"
                if reason == "time_budget":
                    notice = f"실행 시간 한도에 가까워져, 여기까지 전사한 앞부분 대본과 채팅 기록으로 {done_phrase}."
                else:
                    notice = f"음성 전사가 방송 앞부분 일부만 되어 있어요. 나머지는 채팅 기록으로 {done_phrase}."
            else:
                transcript_label = "음성 전사 + 채팅"
                if reason == "time_budget":
                    notice = f"실행 시간 한도에 가까워져, 여기까지 모은 대본과 채팅 기록으로 {done_phrase}."
        else:
            transcript_label = "채팅만"
            if mode in ("auto", "cafe_review", "auto_digest"):
                if reason == "rate_limit":
                    notice = f"음성 전사 한도에 걸려서 채팅 기록만으로 {done_phrase}."
                elif reason == "time_budget":
                    notice = f"실행 시간 한도에 가까워져 채팅 기록만으로 {done_phrase}."
                elif reason == "local_unavailable":
                    notice = f"로컬 음성 인식(faster-whisper)을 불러오지 못해서 채팅 기록만으로 {done_phrase}."
                elif reason == "no_key":
                    pass
                else:
                    notice = f"음성 전사를 불러오지 못해서 채팅 기록만으로 {done_phrase}."

        transcript_note = (
            f"전사 범위: 약 {fmt_ts(covered)}까지" if transcript and covered else ""
        )
        if accurate_mode and transcript:
            model_bits = ["whisper-large-v3"]
            if "(turbo)" in transcript:
                model_bits.append("일부 (turbo) 폴백 포함")
            if "(로컬 AI)" in transcript:
                model_bits.append("일부 (로컬 AI) 폴백 포함")
            transcript_note = (
                f"전사 모델: {' · '.join(model_bits)} · 전사 범위 합계: 약 {fmt_ts(covered)} "
                f"· 정확 모드(오프닝 + 채팅 피크)"
            )
        if cafe_mode:
            status.update(
                titles["summary"],
                base_lines
                + [
                    f"• 채팅 {chat['total']:,}개 · {transcript_label}",
                    f"• 말투: {tone_label}",
                    "• AI가 카페 후기 초안을 쓰고 있어요…",
                ],
                force=True,
                url=video_url,
            )
            prompt = build_cafe_review_prompt(meta, chat_text, transcript, tone_label, transcript_note)
        elif accurate_mode:
            status.update(
                titles["summary"],
                base_lines
                + [
                    f"• 채팅 {chat['total']:,}개",
                    f"• {transcript_label}",
                    "• AI가 정확 모드로 요약하고 있어요…",
                ],
                force=True,
                url=video_url,
            )
            prompt = build_accurate_digest_prompt(meta, chat_text, transcript, transcript_note, digest_windows)
        else:
            status.update(
                titles["summary"],
                base_lines
                + [
                    f"• 채팅 {chat['total']:,}개",
                    f"• {transcript_label}",
                    "• AI가 방송 내용을 정리하고 있어요…",
                ],
                force=True,
                url=video_url,
            )
            prompt = build_prompt(meta, chat_text, transcript, mode, transcript_note)
        summary = ""
        model_used = ""
        if cafe_mode:
            raw_review = ""
            if gemini_key:
                raw_review, model_used = gemini_generate(prompt, gemini_key)
            if not raw_review and groq_key:
                raw_review, model_used = groq_generate(prompt, groq_key, system=GROQ_SYSTEM_CAFE_REVIEW)
            if not raw_review:
                model_used = "fallback"
            summary = finalize_cafe_review(raw_review, meta, chat, tone_label)
            log(f"cafe_review: model={model_used or 'none'} length={len(summary)}")
        else:
            if gemini_key:
                summary, model_used = gemini_generate(prompt, gemini_key)
            if not summary and groq_key:
                summary, model_used = groq_generate(
                    prompt, groq_key, system=GROQ_SYSTEM_ACCURATE if accurate_mode else None
                )
            if not summary:
                summary = fallback_summary(meta, chat)
                model_used = "fallback"
            log(f"summary: model={model_used or 'none'} length={len(summary)}")
            if accurate_mode:
                audit = audit_accurate_summary(summary)
                log(f"accurate audit: grounded={audit['grounded']}/{audit['bullets']}")
            summary = re.sub(r"^```[a-zA-Z]*\n", "", summary).rstrip()
            if summary.endswith("```"):
                summary = summary[:-3].rstrip()

        if dry_run:
            out_path = (env("CAFE_REVIEW_FILE") if cafe_mode else "") or env("SUMMARY_FILE")
            if out_path:
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(summary)
                log("dry run: cafe review written" if cafe_mode else "dry run: summary written")
            return 0

        if cafe_mode:
            ok = send_cafe_review(
                discord_token, channel_id, meta, summary, requester, transcript_label, tone_label, notice
            )
        else:
            ok = send_summary(discord_token, channel_id, meta, summary, requester, transcript_label, notice)
        if not ok:
            log("discord send failed")
            status.update(
                titles["failed"],
                [
                    f"• 다시보기: {video_url}",
                    "• 원인: "
                    + (
                        "후기 초안을 디스코드로 보내지 못했어요."
                        if cafe_mode
                        else "요약을 디스코드로 보내지 못했어요."
                    ),
                ],
                force=True,
                color=STATUS_FAILED_COLOR,
                url=video_url,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
            return 1

        if cafe_mode:
            done_lines = base_lines + [
                f"• 채팅 {chat['total']:,}개 · {transcript_label}",
                f"• 말투: {tone_label}",
                f"• 카페 후기 초안: {cafe_review_filename(video_no)}",
                f"• 완료: {datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S')} KST",
            ]
            run_url = actions_run_url()
            if run_url:
                done_lines.append(f"• 실행 기록: {run_url}")
            status.update(
                titles["done"],
                done_lines,
                force=True,
                color=STATUS_DONE_COLOR,
                url=video_url,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
            log("done")
            return 0

        transcript_text = build_transcript_text(meta, video_no, transcript, chat, chat_text)
        transcript_name = transcript_filename(video_no)
        if transcript_text:
            saved = save_transcript_to_bot(video_no, title, transcript_text)
            log(f"transcript: chars={len(transcript_text)} bot_save={'ok' if saved else 'failed'}")
            upload_payload = build_transcript_message_payload(
                video_no, title, transcript_name, has_button=saved
            )
            file_status, _ = discord_upload_file(
                discord_token, channel_id, upload_payload, transcript_name, transcript_text
            )
            log(f"transcript upload: http {file_status}")
        else:
            log("transcript: none")

        done_lines = base_lines + [
            f"• 채팅 {chat['total']:,}개 · {transcript_label}",
            "• 요약을 이 채널로 보냈어요.",
        ]
        if transcript_text:
            done_lines.append(f"• 전체 대본: {transcript_name}")
        done_lines.append(f"• 완료: {datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S')} KST")
        run_url = actions_run_url()
        if run_url:
            done_lines.append(f"• 실행 기록: {run_url}")
        status.update(
            titles["done"],
            done_lines,
            force=True,
            color=STATUS_DONE_COLOR,
            url=video_url,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        log("done")
        return 0
    except UserError as e:
        if not dry_run:
            message = str(e)
            patched = status.update(
                titles["failed"],
                [f"• 다시보기: {video_url}", f"• 원인: {message}"],
                force=True,
                color=STATUS_FAILED_COLOR,
                url=video_url,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
            if not patched:
                send_error(discord_token, channel_id, message, video_no)
        log("failed: user error")
        return 1
    except Exception as e:
        if not dry_run:
            message = "정리 중 예상치 못한 문제가 생겼어요. 잠시 뒤 다시 시도해 주세요."
            patched = status.update(
                titles["failed"],
                [f"• 다시보기: {video_url}", f"• 원인: {message}"],
                force=True,
                color=STATUS_FAILED_COLOR,
                url=video_url,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
            if not patched:
                send_error(discord_token, channel_id, message, video_no)
        log("failed: " + type(e).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
