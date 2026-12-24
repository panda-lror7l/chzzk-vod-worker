#!/usr/bin/env python3
"""X(트위터) 내부 API 용 `x-client-transaction-id` 생성기.

X 웹 클라이언트가 GraphQL 을 부를 때 붙이는 서명 헤더다. 이 헤더가 없거나 틀리면
X 가 404 로 답한다. x.com 첫 페이지의 `twitter-site-verification` 키와
`loading-x-anim` SVG, 서명 스크립트의 인덱스 표에서 키를 계산한다.
(XClientTransaction 구현 참고 — 외부 패키지 없이 표준 라이브러리만 쓴다.)
"""

import base64
import hashlib
import math
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_FLOOR

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
HOME_URL = "https://x.com/tesla"

ASSET_URL_RE = re.compile(r"https://[\w.-]+/x-web/[\w./-]+\.js")
RESPONSIVE_WEB_URL_RE = re.compile(r"https://[\w.-]+/responsive-web/client-web/[\w./~-]+\.js")
LEGACY_MAIN_RE = re.compile(r"/client-web/main\.([^.\"']+)\.js")
LOGGED_OUT_ENTRY_RE = re.compile(r"(?:^|/)entry-client-logged-out(?:[-.][^/?#]+)?\.js(?:[?#].*)?$")
CHALLENGE_SCRIPT_RE = re.compile(r"/cdn-cgi/challenge-platform/(?:scripts|h)/")
INDICES_REGEX = re.compile(r"(\(\w{1}\[(\d{1,2})\],\s*16\))+", flags=(re.VERBOSE | re.MULTILINE))
INDICES_FILE_RE = re.compile(r"(?:\.{0,2}/)?[\w./-]*?\b(?:ondemand\.s|sign\.o)[\w.-]*\.js")
STATIC_IMPORT_RE = re.compile(r"""\b(?:from|import)\s*(["'`])([\w./-]+\.js)\1""")
DEFAULT_IMPORT_RE = re.compile(
    r"""\bimport\(\s*(["'`])([\w./-]+\.js)\1\s*\)\.then\(\s*\(?(\w+)\)?\s*=>\s*\3\.default\(\)"""
)
MAX_IMPORT_DEPTH = 2
MAX_IMPORTED_ASSETS = 32
MAX_TEXT_BYTES = 6_000_000

DEFAULT_KEYWORD = "obfiowerehiring"
EPOCH_OFFSET_MS = 1682924400 * 1000


class XClIdError(Exception):
    pass


# ---------------------------------------------------------------- HTTP


def _fetch(url, headers, timeout=25):
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = res.read(MAX_TEXT_BYTES)
            return res.status, body.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(MAX_TEXT_BYTES) or b""
        except Exception:  # noqa: BLE001
            body = b""
        return exc.code, body.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return 0, ""


def page_headers(auth_token, ct0):
    return {
        "user-agent": USER_AGENT,
        "cookie": f"auth_token={auth_token}; ct0={ct0}",
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "accept-language": "en-US,en;q=0.9,ko;q=0.8",
        "referer": "https://x.com/",
    }


def asset_headers(auth_token, ct0):
    return {
        "user-agent": USER_AGENT,
        "accept": "*/*",
        "referer": "https://x.com/",
    }


def get_page_text(url, headers, timeout=25):
    status, text = _fetch(url, headers, timeout=timeout)
    if status != 200:
        raise XClIdError(f"페이지를 불러오지 못했어요 (HTTP {status})")
    if ">document.location =" in text:
        target = text.split('document.location = "')[1].split('"')[0]
        status, text = _fetch(target, headers, timeout=timeout)
        if status != 200:
            raise XClIdError(f"리디렉션 페이지를 불러오지 못했어요 (HTTP {status})")
        if 'action="https://x.com/x/migrate"' in text:
            raise XClIdError("X 세션 확인이 필요해요 (migrate)")
    return text


# ---------------------------------------------------------------- 웹 빌드 스크립트 찾기


def get_scripts_list(text):
    urls = ASSET_URL_RE.findall(text) + RESPONSIVE_WEB_URL_RE.findall(text)
    main_match = LEGACY_MAIN_RE.search(text)
    if main_match:
        urls.append(f"https://abs.twimg.com/responsive-web/client-web/main.{main_match.group(1)}.js")
    if not urls and CHALLENGE_SCRIPT_RE.search(text):
        raise XClIdError("X 가 Cloudflare 확인 페이지를 보냈어요")

    hash_map = {m.group(1): m.group(2) for m in re.finditer(r'(\d+):"([0-9a-f]{7}|[0-9a-f]{16})"', text)}
    name_map = {}
    for m in re.finditer(r'(\d+):"([^"]+)"', text):
        value = m.group(2)
        if not re.fullmatch(r"[0-9a-f]{7}|[0-9a-f]{16}", value):
            name_map[m.group(1)] = value
    for chunk_id, hash_value in hash_map.items():
        name = name_map.get(chunk_id, chunk_id)
        urls.append(f"https://abs.twimg.com/responsive-web/client-web/{name}.{hash_value}a.js")
    if not urls:
        raise XClIdError("X 웹 스크립트를 찾지 못했어요")
    return list(dict.fromkeys(urls))


def _find_indices_url(scripts, headers):
    seen = set(scripts)
    limit = len(seen) + MAX_IMPORTED_ASSETS
    read_failed = {"count": 0}

    def fetch(url):
        status, text = _fetch(url, headers)
        if status != 200 or not text:
            read_failed["count"] += 1
            return url, None
        return url, text

    def scan(urls):
        if not urls:
            return None, {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(fetch, urls))
        texts = {}
        for url, text in results:
            if text is None:
                continue
            m = INDICES_FILE_RE.search(text)
            if m:
                return urllib.parse.urljoin(url, m.group(0)), texts
            texts[url] = text
        return None, texts

    def links(texts, pattern):
        urls = [urllib.parse.urljoin(url, m.group(2)) for url, text in texts.items() for m in pattern.finditer(text)]
        return list(dict.fromkeys(urls))

    level = list(dict.fromkeys(scripts))
    for _ in range(MAX_IMPORT_DEPTH + 1):
        found, texts = scan(level)
        if found:
            return found
        found, candidates = scan(links(texts, DEFAULT_IMPORT_RE)[:MAX_IMPORTED_ASSETS])
        if found:
            return found
        for url, text in candidates.items():
            if len(INDICES_REGEX.findall(text)) >= 2:
                return url
        level = [x for x in links(texts, STATIC_IMPORT_RE) if x not in seen][: max(0, limit - len(seen))]
        seen.update(level)
    raise XClIdError("서명 스크립트를 찾지 못했어요")


def parse_anim_idx(text, headers):
    scripts = get_scripts_list(text)
    x_web_scripts = [url for url in scripts if "/x-web/" in url]
    if x_web_scripts:
        scripts = x_web_scripts
    direct = [x for x in scripts if INDICES_FILE_RE.search(x)]
    url = direct[0] if direct else _find_indices_url(scripts, headers)
    text = get_page_text(url, headers)
    items = [int(m.group(2)) for m in INDICES_REGEX.finditer(text)]
    if not items:
        raise XClIdError("서명 인덱스를 찾지 못했어요")
    return items


# ---------------------------------------------------------------- 페이지 키


def parse_vk_bytes(html):
    for tag in re.findall(r"<meta\b[^>]*>", html):
        if "twitter-site-verification" not in tag:
            continue
        m = re.search(r'\bcontent="([^"]*)"', tag)
        if not m or not m.group(1):
            break
        try:
            return list(base64.b64decode(m.group(1), validate=True))
        except ValueError as exc:
            raise XClIdError("X verification 키가 올바르지 않아요") from exc
    raise XClIdError("X verification 키를 찾지 못했어요")


def parse_anim_arr(html, vk_bytes):
    svgs = re.findall(r'<svg\b[^>]*\bid="loading-x-anim[^"]*"[^>]*>.*?</svg>', html, re.S)
    els = []
    for svg in svgs:
        group = re.search(r"<g\b[^>]*>(.*?)</g>", svg, re.S)
        if not group:
            continue
        paths = re.findall(r'<path\b[^>]*\bd="([^"]*)"', group.group(1))
        if len(paths) >= 2:
            els.append(paths[1].strip())
    if not els:
        raise XClIdError("애니메이션 데이터를 찾지 못했어요")
    idx = vk_bytes[5] % len(els)
    dat = els[idx][9:].split("C")
    try:
        return [list(map(float, re.sub(r"[^\d]+", " ", x).split())) for x in dat]
    except (IndexError, ValueError) as exc:
        raise XClIdError("애니메이션 데이터가 올바르지 않아요") from exc


# ---------------------------------------------------------------- 키 계산


class Cubic:
    EPSILON = 1e-7
    NEWTON_ITERATIONS = 4
    SPLINE_SAMPLES = 11
    SPLINE_STEP = 1.0 / (SPLINE_SAMPLES - 1)

    def __init__(self, curves):
        x1, y1, x2, y2 = curves
        self.cx = 3.0 * x1
        self.bx = 3.0 * (x2 - x1) - self.cx
        self.ax = 1.0 - self.cx - self.bx
        self.cy = 3.0 * y1
        self.by = 3.0 * (y2 - y1) - self.cy
        self.ay = 1.0 - self.cy - self.by

        if x1 > 0:
            self.start_gradient = y1 / x1
        elif y1 == 0 and x2 > 0:
            self.start_gradient = y2 / x2
        elif y1 == 0 and y2 == 0:
            self.start_gradient = 1.0
        else:
            self.start_gradient = 0.0

        if x2 < 1:
            self.end_gradient = (y2 - 1) / (x2 - 1)
        elif y2 == 1 and x1 < 1:
            self.end_gradient = (y1 - 1) / (x1 - 1)
        elif y2 == 1 and y1 == 1:
            self.end_gradient = 1.0
        else:
            self.end_gradient = 0.0

        self.spline_samples = [self._x(i * self.SPLINE_STEP) for i in range(self.SPLINE_SAMPLES)]

    def get_value(self, time):
        if time < 0:
            return self.start_gradient * time
        if time > 1:
            return 1.0 + self.end_gradient * (time - 1.0)
        return self._y(self._solve_x(time))

    def _x(self, t):
        return ((self.ax * t + self.bx) * t + self.cx) * t

    def _y(self, t):
        return ((self.ay * t + self.by) * t + self.cy) * t

    def _dx(self, t):
        return (3.0 * self.ax * t + 2.0 * self.bx) * t + self.cx

    def _solve_x(self, x):
        t0, t1, t2 = 0.0, 1.0, x
        for i in range(1, self.SPLINE_SAMPLES):
            if x <= self.spline_samples[i]:
                t1 = self.SPLINE_STEP * i
                t0 = t1 - self.SPLINE_STEP
                t2 = t0 + (t1 - t0) * (x - self.spline_samples[i - 1]) / (
                    self.spline_samples[i] - self.spline_samples[i - 1]
                )
                break
        x2 = 0.0
        for _ in range(self.NEWTON_ITERATIONS):
            x2 = self._x(t2) - x
            if abs(x2) < self.EPSILON:
                return t2
            d2 = self._dx(t2)
            if abs(d2) < self.EPSILON:
                break
            t2 -= x2 / d2
        if abs(x2) < self.EPSILON:
            return t2
        while t0 < t1:
            x2 = self._x(t2)
            if abs(x2 - x) < self.EPSILON:
                return t2
            if x > x2:
                t0 = t2
            else:
                t1 = t2
            t2 = (t1 + t0) * 0.5
        return t2


def js_round(value):
    return math.floor(value + 0.5)


def js_to_fixed(value, digits):
    scale = Decimal(10) ** digits
    scaled = Decimal(abs(value)) * scale
    lower = scaled.to_integral_value(rounding=ROUND_FLOOR)
    n = lower + 1 if scaled - lower >= Decimal("0.5") else lower
    return math.copysign(float(n / scale), value)


def matrix_numbers(value):
    text = "0" if value == 0 else format(value, ".6g")
    return [float(x) for x in re.findall(r"[\d.-]+", text)]


def interpolate(from_list, to_list, f):
    return [a * (1 - f) + b * f for a, b in zip(from_list, to_list)]


def get_rotation_matrix(rotation):
    rad = math.radians(rotation)
    return [math.cos(rad), -math.sin(rad), math.sin(rad), math.cos(rad)]


def solve(value, min_val, max_val, rounding):
    result = value * (max_val - min_val) / 255 + min_val
    return math.floor(result) if rounding else js_round(result * 100) / 100


def float_to_hex(x):
    result = []
    quotient = int(x)
    fraction = x - quotient
    while quotient > 0:
        quotient = int(x / 16)
        remainder = int(x - (float(quotient) * 16))
        result.insert(0, chr(remainder + 55) if remainder > 9 else str(remainder))
        x = float(quotient)
    if fraction == 0:
        return "".join(result)
    result.append(".")
    while fraction > 0:
        fraction *= 16
        integer = int(fraction)
        fraction -= float(integer)
        result.append(chr(integer + 55) if integer > 9 else str(integer))
    return "".join(result)


def calc_anim_key(frames, target_time):
    from_color, to_color = frames[:3], frames[3:6]
    to_rotation = solve(frames[6], 60.0, 360.0, True)
    curves = [solve(x, -1.0 if i % 2 else 0.0, 1.0, False) for i, x in enumerate(frames[7:])]
    val = Cubic(curves).get_value(target_time)
    color = [format(js_round(max(0.0, min(255.0, channel))), "x") for channel in interpolate(from_color, to_color, val)]
    rotation = interpolate([0.0], [to_rotation], val)[0]
    matrix = []
    for value in get_rotation_matrix(rotation):
        for number in matrix_numbers(value):
            hex_value = float_to_hex(abs(js_to_fixed(number, 2))).lower()
            matrix.append(f"0{hex_value}" if hex_value.startswith(".") else hex_value or "0")
    return re.sub(r"[.-]", "", "".join([*color, *matrix, "0", "0"]))


def animation_key(vk_bytes, anim_idx, frame_rows):
    frame_time = 1
    for x in anim_idx[1:]:
        frame_time *= vk_bytes[x] % 16
    frame_row = frame_rows[vk_bytes[anim_idx[0]] % 16]
    return calc_anim_key(frame_row, js_round(frame_time / 10) * 10 / 4096)


def fetch_home_html(auth_token="", ct0="", timeout=25):
    """X 첫 페이지 HTML. 로그인 세션으로 직접이 안 되면 공개 프록시로 받는다."""
    problems = []
    if auth_token and ct0:
        try:
            text = get_page_text(HOME_URL, page_headers(auth_token, ct0), timeout=timeout)
            if "twitter-site-verification" in text:
                return text
            problems.append("direct: 키 없음")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"direct: {exc}")
    encoded = urllib.parse.quote(HOME_URL, safe="")
    proxies = [
        f"https://api.allorigins.win/raw?url={encoded}",
        f"https://api.codetabs.com/v1/proxy/?quest={encoded}",
        f"https://cors.eu.org/{HOME_URL}",
        f"https://test.cors.workers.dev/?{HOME_URL}",
    ]
    for url in proxies:
        for attempt in (0, 1):
            status, text = _fetch(url, {"user-agent": USER_AGENT, "accept": "*/*"}, timeout=timeout)
            if status == 200 and "twitter-site-verification" in text:
                return text
            problems.append(f"proxy HTTP {status}")
            if status == 200:
                break
    raise XClIdError("X 페이지를 불러오지 못했어요 (" + ", ".join(problems) + ")")


class XClientTxId:
    def __init__(self, vk_bytes, anim_key):
        self.vk_bytes = vk_bytes
        self.anim_key = anim_key

    @classmethod
    def create(cls, auth_token, ct0, home_url=HOME_URL):
        text = fetch_home_html(auth_token, ct0)
        return cls.from_html(text, auth_token, ct0)

    @classmethod
    def from_html(cls, text, auth_token="", ct0=""):
        vk_bytes = parse_vk_bytes(text)
        anim_idx = parse_anim_idx(text, asset_headers(auth_token, ct0))
        anim_key = animation_key(vk_bytes, anim_idx, parse_anim_arr(text, vk_bytes))
        return cls(vk_bytes, anim_key)

    def calc(self, method, path):
        ts = math.floor((time.time() * 1000 - EPOCH_OFFSET_MS) / 1000)
        ts_bytes = [(ts >> (i * 8)) & 0xFF for i in range(4)]
        payload = f"{method.upper()}!{path}!{ts}{DEFAULT_KEYWORD}{self.anim_key}"
        digest = list(hashlib.sha256(payload.encode()).digest())
        payload_bytes = [*self.vk_bytes, *ts_bytes, *digest[:16], 3]
        num = random.randint(0, 255)
        out = bytearray([num, *[x ^ num for x in payload_bytes]])
        return base64.b64encode(out).decode("utf-8").strip("=")

    def to_state(self):
        return {
            "vk": list(self.vk_bytes),
            "animKey": self.anim_key,
            "savedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    @classmethod
    def from_state(cls, state):
        if not isinstance(state, dict):
            return None
        vk = state.get("vk")
        anim_key = state.get("animKey")
        if not isinstance(vk, list) or len(vk) < 8 or not all(isinstance(x, int) and 0 <= x <= 255 for x in vk):
            return None
        if not isinstance(anim_key, str) or not anim_key:
            return None
        return cls(list(vk), anim_key)
