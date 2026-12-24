#!/usr/bin/env python3
"""X(트위터) 멤버 클립 해시태그 검색 → 클립 메타데이터(clips.json) 모으기.

GitHub Actions `.github/workflows/collect-x-clips.yml` (매일 07:00 KST + workflow_dispatch) 에서 돈다.
영상 파일은 내려받지 않고 트윗 주소·작성자·썸네일·통계만 저장한다.

입력 (환경변수)
  X_AUTH_TOKEN / X_CT0           X 계정의 인증 쿠키 (GitHub Secrets — 절대 로그·커밋하지 않는다)
  PREV_CLIPS_PATH                지난번 clips.json (있으면 합쳐서 최신 상태 유지)
  OUT_CLIPS_PATH                 결과 clips.json 경로 (기본 data/clips.json)
  RETENTION_DAYS                 보관 일수 (기본 30)
  MAX_PAGES                      멤버당 최대 검색 페이지 (기본 4, 페이지당 20건)
  MEMBERS                        쉼표로 고른 멤버 id 만 수집 (디버그용, 비우면 15명 전부)
  JITTER_MIN / JITTER_MAX        요청 사이 대기(초) 범위 (기본 1.2 ~ 2.4)
  X_SEARCH_QUERY_ID              SearchTimeline 쿼리 id 덮어쓰기 (선택)
  DRY_RUN=1                      파일을 쓰지 않고 요약만 출력
"""

import json
import os
import random
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import cut
import x_txid

X_GRAPHQL_BASE = "https://x.com/i/api/graphql"
# X 웹 클라이언트 공개 OAuth2 Bearer (비밀 아님 — 앱 토큰이 아니라 공개 클라이언트 상수)
TWITTER_AUTHORIZATION = (
    "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
    "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
KST = timezone(timedelta(hours=9))

SEARCH_QUERY_IDS = ["sWZ1gDRWJeyq091NSuyu8A"]
SEARCH_FEATURES = {
    "rweb_video_screen_enabled": False,
    "rweb_cashtags_enabled": True,
    "responsive_web_jetfuel_supplementary_frame_enabled": False,
    "profile_label_improvements_pcf_label_in_post_enabled": True,
    "responsive_web_profile_redirect_enabled": True,
    "rweb_tipjar_consumption_enabled": False,
    "verified_phone_label_enabled": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "premium_content_api_read_enabled": False,
    "communities_web_enable_tweet_community_results_fetch": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "responsive_web_grok_analyze_button_fetch_trends_enabled": False,
    "responsive_web_grok_analyze_post_followups_enabled": True,
    "rweb_cashtags_composer_attachment_enabled": True,
    "responsive_web_jetfuel_frame": True,
    "rweb_sports_post_context_enabled": True,
    "x_elections_post_context_enabled": True,
    "responsive_web_grok_share_attachment_enabled": True,
    "responsive_web_grok_annotations_enabled": True,
    "articles_preview_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "rweb_conversational_replies_downvote_enabled": False,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "content_disclosure_indicator_enabled": True,
    "content_disclosure_ai_generated_indicator_enabled": True,
    "responsive_web_grok_show_grok_translated_post": True,
    "responsive_web_grok_analysis_button_from_backend": True,
    "post_ctas_fetch_enabled": True,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": False,
    "responsive_web_nested_quote_preview_enabled": True,
    "responsive_web_grok_image_annotation_enabled": True,
    "responsive_web_grok_imagine_annotation_enabled": True,
    "responsive_web_grok_community_note_auto_translation_is_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
}

# 클립 해시태그는 2026-12-24 각 멤버 공식 X 프로필 소개글에서 확인했다.
# 유니·강지는 소개글에 클립 태그가 없어 팬들이 쓰는 태그를 사용한다.
MEMBERS = [
    {"id": "yuni", "name": "아야츠노 유니", "handle": "AyatsunoYuni", "tag": "#yuniclip"},
    {"id": "huya", "name": "사키하네 후야", "handle": "SakihaneHuya", "tag": "#huyaya"},
    {"id": "hina", "name": "시라유키 히나", "handle": "Shirayukihina_", "tag": "#hinaclip_"},
    {"id": "mashiro", "name": "네네코 마시로", "handle": "NenekoMashiro", "tag": "#shiroclip"},
    {"id": "lize", "name": "아카네 리제", "handle": "AkaneLize", "tag": "#Lize_live"},
    {"id": "tabi", "name": "아라하시 타비", "handle": "ArahashiTabi", "tag": "#tabiclip"},
    {"id": "shibuki", "name": "텐코 시부키", "handle": "TenkoShibuki", "tag": "#shibuki_clip"},
    {"id": "rin", "name": "아오쿠모 린", "handle": "AokumoRin", "tag": "#kumorin_clip"},
    {"id": "nana", "name": "하나코 나나", "handle": "HanakoNana_", "tag": "#Nanaclip_"},
    {"id": "riko", "name": "유즈하 리코", "handle": "YuzuhaRiko", "tag": "#rikoclip"},
    {"id": "toa", "name": "시즈키 토아", "handle": "ShizukiToa_", "tag": "#toaclip_"},
    {"id": "rang", "name": "코가네 랑", "handle": "CoganeRang", "tag": "#Rangclip_"},
    {"id": "hiyori", "name": "하나요 히요리", "handle": "HanayoHiyori", "tag": "#hiyoriclip_"},
    {"id": "mary", "name": "토키노 메리", "handle": "TokinoMary", "tag": "#maryclip_"},
    {"id": "gangji", "name": "강지", "handle": "GANGZIIII", "tag": "#GzzClip"},
]

HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
ERR_MISSING_COOKIES = "X 쿠키가 설정되지 않았어요 — GitHub Secrets 의 X_AUTH_TOKEN · X_CT0 를 확인해 주세요."
ERR_BAD_COOKIES = "X 쿠키 형식이 올바르지 않아요 — auth_token · ct0 값을 다시 확인해 주세요."
ERR_AUTH = "X 쿠키가 만료됐거나 맞지 않아요 — X_AUTH_TOKEN · X_CT0 를 새 값으로 다시 넣어 주세요."

MAX_TEXT_LEN = 400


class CookieError(Exception):
    pass


class SearchError(Exception):
    def __init__(self, message, status=0, rate_limited=False):
        super().__init__(message)
        self.status = status
        self.rate_limited = rate_limited


def log(msg):
    print("[collect-x-clips] " + str(msg), flush=True)


def env(name, default=""):
    return str(os.environ.get(name) or default).strip()


# ---------------------------------------------------------------- 쿠키·요청


def validate_cookies(auth_token, ct0):
    auth = str(auth_token or "").strip()
    csrf = str(ct0 or "").strip()
    if not auth or not csrf:
        raise CookieError(ERR_MISSING_COOKIES)
    if not HEX_RE.fullmatch(auth) or not HEX_RE.fullmatch(csrf) or len(auth) < 20 or len(csrf) < 32:
        raise CookieError(ERR_BAD_COOKIES)
    return auth, csrf


def x_api_headers(auth_token, ct0):
    return {
        "authorization": TWITTER_AUTHORIZATION,
        "x-csrf-token": ct0,
        "cookie": f"auth_token={auth_token}; ct0={ct0}",
        "user-agent": USER_AGENT,
        "x-twitter-auth-type": "OAuth2Session",
        "x-twitter-active-user": "yes",
        "x-twitter-client-language": "ko",
        "accept": "application/json",
        "referer": "https://x.com/",
    }


def build_search_url(query, cursor=None, query_id=""):
    variables = {
        "rawQuery": query,
        "count": 20,
        "product": "Latest",
        "querySource": "typed_query",
    }
    if cursor:
        variables["cursor"] = cursor
    params = urllib.parse.urlencode(
        {
            "variables": json.dumps(variables, separators=(",", ":"), ensure_ascii=False),
            "features": json.dumps(SEARCH_FEATURES, separators=(",", ":")),
        }
    )
    return f"{X_GRAPHQL_BASE}/{query_id}/SearchTimeline?{params}"


def member_tags(member):
    raw = member.get("tags") if member.get("tags") is not None else member.get("tag")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [str(t) for t in raw if t]


def build_search_query(member):
    tags = member_tags(member)
    tag_expr = " OR ".join(tags)
    if len(tags) > 1:
        tag_expr = f"({tag_expr})"
    return f"{tag_expr} filter:videos -filter:retweets"


def graphql_error(data):
    if not isinstance(data, dict):
        return ""
    errors = data.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            return str(first.get("message") or "")
    return ""


def make_txid_provider(cookies, log_fn=log):
    auth_token, ct0 = cookies
    state = {"gen": None, "broken": False}

    def provider(method, path, fresh=False):
        if state["broken"]:
            return ""
        try:
            if state["gen"] is None or fresh:
                state["gen"] = x_txid.XClientTxId.create(auth_token, ct0)
            return state["gen"].calc(method, path)
        except Exception as exc:  # noqa: BLE001
            log_fn(f"x-client-transaction-id 준비 실패: {type(exc).__name__}: {exc}")
            state["broken"] = True
            return ""

    return provider


def search_page(query, cursor, cookies, http=cut.http_request, query_ids=None, timeout=30, txid_fn=None):
    """SearchTimeline 한 페이지 -> (data, 다음 커서)."""
    auth_token, ct0 = cookies
    ids = list(query_ids or []) or [env("X_SEARCH_QUERY_ID")] + SEARCH_QUERY_IDS
    ids = [q for q in ids if q]
    last_error = ""
    last_status = 0
    for query_id in ids:
        url = build_search_url(query, cursor, query_id=query_id)
        path = urllib.parse.urlsplit(url).path
        data = None
        for attempt in (0, 1):
            headers = x_api_headers(auth_token, ct0)
            if txid_fn is not None:
                txid = txid_fn("GET", path, attempt > 0)
                if txid:
                    headers["x-client-transaction-id"] = txid
            status, body, _headers = http(url, method="GET", headers=headers, timeout=timeout)
            last_status = status
            if status in (401, 403):
                raise CookieError(ERR_AUTH)
            if status == 429:
                raise SearchError("X 요청 한도(429)", status=429, rate_limited=True)
            data = cut.parse_json(body) if body else None
            if status == 200 and isinstance(data, dict):
                message = graphql_error(data)
                low = message.lower()
                if message and ("authorized" in low or "authenticated" in low or "csrf" in low):
                    raise CookieError(ERR_AUTH)
                if "search_by_raw_query" in (data.get("data") or {}) or not message:
                    return data, find_bottom_cursor(data)
                last_error = message
                break
            data_message = graphql_error(data) if isinstance(data, dict) else ""
            snippet = ""
            if not data_message and body:
                snippet = re.sub(r"\s+", " ", body.decode("utf-8", "replace")[:160]).strip()
            last_error = data_message or snippet or f"HTTP {status}"
            if status == 404 and txid_fn is not None and attempt == 0:
                continue
            break
        if status in (400, 404):
            continue
        if status == 200 and isinstance(data, dict):
            continue
        break
    raise SearchError(f"검색 실패 (HTTP {last_status}: {last_error or '빈 응답'})", status=last_status)


def find_bottom_cursor(data):
    """SearchTimeline 응답에서 아래쪽 페이지 커서를 찾는다."""
    timeline = (((data or {}).get("data") or {}).get("search_by_raw_query") or {}).get("search_timeline") or {}
    instructions = (timeline.get("timeline") or {}).get("instructions") or []
    stack = list(instructions)
    while stack:
        node = stack.pop(0)
        if isinstance(node, dict):
            if node.get("cursorType") == "Bottom" and isinstance(node.get("value"), str) and node["value"]:
                return node["value"]
            for value in node.values():
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    return None


# ---------------------------------------------------------------- 트윗 파싱


def iter_tweet_entries(data):
    """SearchTimeline 응답에서 트윗 result 목록을 꺼낸다."""
    timeline = (((data or {}).get("data") or {}).get("search_by_raw_query") or {}).get("search_timeline") or {}
    instructions = (timeline.get("timeline") or {}).get("instructions") or []
    for inst in instructions:
        if not isinstance(inst, dict):
            continue
        entries = inst.get("entries")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("entryId") or "")
            content = entry.get("content") or {}
            candidates = []
            item_content = content.get("itemContent") or {}
            if isinstance(item_content.get("tweet_results"), dict):
                candidates.append(item_content["tweet_results"])
            items = content.get("items")
            if isinstance(items, list):
                for item in items:
                    inner = ((item or {}).get("item") or {}).get("itemContent") or {}
                    if isinstance(inner.get("tweet_results"), dict):
                        candidates.append(inner["tweet_results"])
            if not candidates and isinstance(entry.get("tweet_results"), dict):
                candidates.append(entry["tweet_results"])
            for tr in candidates:
                yield entry_id, tr


def _get(obj, path, default=None):
    cur = obj
    for key in path.split("."):
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
        if cur is None:
            return default
    return cur


def _int(value, default=0):
    try:
        n = int(float(str(value).strip()))
        return n if n >= 0 else default
    except (TypeError, ValueError):
        return default


def unwrap_tweet(result):
    if not isinstance(result, dict):
        return None
    typename = str(result.get("__typename") or "")
    if typename == "TweetWithVisibilityResults":
        result = result.get("tweet") or {}
    if typename in ("TweetTombstone", "TweetUnavailable"):
        return None
    if not isinstance(result.get("legacy"), dict):
        return None
    return result


def tweet_author(result):
    user = (_get(result, "core.user_results.result") or {})
    if isinstance(user, dict) and user.get("__typename") == "UserWithVisibilityResults":
        user = user.get("tweet") or user
    legacy = user.get("legacy") or {}
    core = user.get("core") or {}
    handle = str(legacy.get("screen_name") or core.get("screen_name") or "").strip()
    name = str(legacy.get("name") or core.get("name") or "").strip()
    avatar = str(
        legacy.get("profile_image_url_https")
        or core.get("profile_image_url_https")
        or _get(user, "avatar.image_url")
        or ""
    ).strip()
    return handle, name, avatar


def tweet_text(result, legacy):
    note = _get(result, "note_tweet.note_tweet_results.result.text")
    text = str(note or legacy.get("full_text") or legacy.get("text") or "").strip()
    text = re.sub(r"https://t\.co/\w+", "", text).strip()
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    if len(text) > MAX_TEXT_LEN:
        text = text[: MAX_TEXT_LEN - 1].rstrip() + "…"
    return text


def tweet_media(legacy):
    media_list = None
    for key in ("extended_entities.media", "entities.media"):
        value = _get(legacy, key)
        if isinstance(value, list) and value:
            media_list = value
            break
    if not media_list:
        return None
    for media in media_list:
        if not isinstance(media, dict):
            continue
        kind = str(media.get("type") or "")
        if kind not in ("video", "animated_gif"):
            continue
        thumb = str(media.get("media_url_https") or "").strip()
        sizes = media.get("original_info") or media.get("sizes", {}).get("large") or {}
        width = _int(sizes.get("width")) or _int(_get(media, "sizes.large.w"))
        height = _int(sizes.get("height")) or _int(_get(media, "sizes.large.h"))
        duration_ms = _int(_get(media, "video_info.duration_millis"))
        variants = _get(media, "video_info.variants") or []
        has_video = any(isinstance(v, dict) and v.get("content_type") == "video/mp4" for v in variants)
        if kind == "video" and not has_video and not duration_ms:
            continue
        out = {
            "thumb": thumb,
            "w": width,
            "h": height,
            "dur": int(round(duration_ms / 1000.0)) if duration_ms else 0,
        }
        if kind == "animated_gif":
            out["gif"] = True
        return out
    return None


def tweet_hashtags(legacy):
    out = []
    for tag in (_get(legacy, "entities.hashtags") or []):
        if isinstance(tag, dict) and tag.get("text"):
            out.append(str(tag["text"]).lower())
    return out


def match_member_tag(hashtags, member):
    for tag in member_tags(member):
        if tag.lstrip("#").lower() in hashtags:
            return tag
    return ""


def normalize_created_at(created_at):
    try:
        dt = parsedate_to_datetime(str(created_at))
    except (TypeError, ValueError, IndexError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST)


def parse_tweet(entry_id, tweet_results, member):
    result = unwrap_tweet((tweet_results or {}).get("result"))
    if not result:
        return None
    legacy = result.get("legacy") or {}
    if legacy.get("retweeted_status_result"):
        return None
    tweet_id = str(legacy.get("id_str") or result.get("rest_id") or "").strip()
    if not tweet_id.isdigit():
        return None
    if entry_id and "promoted" in entry_id:
        return None
    hashtags = tweet_hashtags(legacy)
    matched_tag = match_member_tag(hashtags, member)
    if not matched_tag:
        return None
    media = tweet_media(legacy)
    if not media:
        return None
    created = normalize_created_at(legacy.get("created_at"))
    if not created:
        return None
    handle, name, avatar = tweet_author(result)
    if not handle:
        return None
    views = _int(_get(result, "views.count"), -1)
    if views < 0:
        views = _int(_get(legacy, "ext_views.count"), -1)
    clip = {
        "id": tweet_id,
        "member": member["id"],
        "tag": matched_tag,
        "handle": handle,
        "name": name,
        "avatar": avatar,
        "text": tweet_text(result, legacy),
        "t": int(created.timestamp() * 1000),
        "date": created.strftime("%Y-%m-%d"),
        "thumb": media["thumb"],
        "w": media["w"],
        "h": media["h"],
        "dur": media["dur"],
        "likes": _int(legacy.get("favorite_count")),
        "rt": _int(legacy.get("retweet_count")),
        "replies": _int(legacy.get("reply_count")),
    }
    if media.get("gif"):
        clip["gif"] = True
    if views >= 0:
        clip["views"] = views
    return clip


def parse_search_page(data, member):
    clips = []
    for entry_id, tweet_results in iter_tweet_entries(data):
        clip = parse_tweet(entry_id, tweet_results, member)
        if clip:
            clips.append(clip)
    return clips


# ---------------------------------------------------------------- 수집·병합


def load_prev_clips(path):
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return []
    if isinstance(doc, dict):
        clips = doc.get("clips")
        return clips if isinstance(clips, list) else []
    if isinstance(doc, list):
        return doc
    return []


def merge_clips(prev, fresh, now, retention_days):
    by_id = {}
    for clip in list(prev or []) + list(fresh or []):
        if not isinstance(clip, dict):
            continue
        clip_id = str(clip.get("id") or "").strip()
        if not clip_id.isdigit() or not clip.get("date") or not clip.get("member"):
            continue
        by_id[clip_id] = clip
    cutoff = (now - timedelta(days=max(1, int(retention_days)))).strftime("%Y-%m-%d")
    merged = [c for c in by_id.values() if str(c.get("date") or "") >= cutoff]
    merged.sort(key=lambda c: (int(c.get("t") or 0), int(c.get("id") or 0)), reverse=True)
    return merged


def summarize(members, clips, now, retention_days, errors):
    by_member = {}
    by_date = {}
    for clip in clips:
        member = clip.get("member") or ""
        by_member[member] = by_member.get(member, 0) + 1
        date = clip.get("date") or ""
        by_date[date] = by_date.get(date, 0) + 1
    return {
        "version": 1,
        "updatedAt": now.strftime("%Y-%m-%dT%H:%M:%S+09:00"),
        "updatedAtMs": int(now.timestamp() * 1000),
        "retentionDays": max(1, int(retention_days)),
        "members": [
            {"id": m["id"], "name": m["name"], "handle": m["handle"], "tag": m["tag"]}
            for m in members
        ],
        "stats": {
            "total": len(clips),
            "byMember": by_member,
            "byDate": dict(sorted(by_date.items(), reverse=True)),
        },
        "errors": errors,
        "clips": clips,
    }


def collect_member(member, cookies, known_ids, now, max_pages, http=cut.http_request,
                   sleep_fn=time.sleep, jitter=(1.2, 2.4), query_ids=None, txid_fn=None):
    """멤버 한 명의 클립을 검색한다 -> (clips, error_message)."""
    query = build_search_query(member)
    cursor = None
    fresh = []
    pages = 0
    seen_cursors = set()
    while pages < max_pages:
        if pages > 0:
            delay = random.uniform(jitter[0], jitter[1]) if jitter[1] > 0 else 0
            if delay:
                sleep_fn(delay)
        try:
            data, next_cursor = search_page(query, cursor, cookies, http=http, query_ids=query_ids, txid_fn=txid_fn)
        except SearchError as e:
            if e.rate_limited and pages == 0:
                sleep_fn(45)
                try:
                    data, next_cursor = search_page(query, cursor, cookies, http=http, query_ids=query_ids, txid_fn=txid_fn)
                except SearchError as e2:
                    return fresh, str(e2)
            elif pages == 0:
                return fresh, str(e)
            else:
                break
        pages += 1
        page_clips = parse_search_page(data, member)
        if not page_clips:
            # 이 페이지에 트윗이 없으면 더 내려가도 의미 없다
            break
        hit_known = False
        for clip in page_clips:
            if clip["id"] in known_ids:
                hit_known = True
            fresh.append(clip)
        if hit_known:
            break
        if not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return fresh, ""


def probe_x(cookies, http=cut.http_request):
    auth_token, ct0 = cookies
    api = x_api_headers(auth_token, ct0)
    page = x_txid.page_headers(auth_token, ct0)
    api_html = dict(api)
    api_html["accept"] = page["accept"]
    targets = [
        ("tesla-page", "https://x.com/tesla", "GET", page),
        ("tesla-api", "https://x.com/tesla", "GET", api_html),
        ("home-api", "https://x.com/", "GET", api_html),
        ("twitter-com", "https://twitter.com/tesla", "GET", page),
        (
            "v1.1-search",
            "https://x.com/i/api/1.1/search/tweets.json?q=%23tabiclip%20filter%3Avideos%20-filter%3Aretweets&count=20&result_type=recent&tweet_mode=extended",
            "GET",
            api,
        ),
        (
            "v1.1-search-api-host",
            "https://api.x.com/1.1/search/tweets.json?q=%23tabiclip%20filter%3Avideos%20-filter%3Aretweets&count=20&result_type=recent&tweet_mode=extended",
            "GET",
            api,
        ),
    ]
    for name, url, method, headers in targets:
        status, body, resp_headers = http(url, method=method, headers=headers, timeout=25)
        snippet = re.sub(r"\s+", " ", body.decode("utf-8", "replace")[:180]).strip()
        log(f"probe {name}: HTTP {status} · {len(body)}b · {snippet}")
    import subprocess

    ua = x_txid.USER_AGENT
    cp = subprocess.run(
        ["curl", "-sS", "-m", "25", "--http2", "-A", ua, "-H", "accept: text/html,application/xhtml+xml",
         "-H", "accept-language: en-US,en;q=0.9", "-c", "/tmp/probe_cookies.txt",
         "-b", f"auth_token={auth_token}; ct0={ct0}", "-o", "/tmp/probe_x.html", "-w", "%{http_code}",
         "https://x.com/tesla"],
        capture_output=True, text=True, timeout=40,
    )
    try:
        html = open("/tmp/probe_x.html", encoding="utf-8", errors="replace").read(300)
    except OSError:
        html = ""
    log(f"probe curl-cli: HTTP {cp.stdout.strip()} · {cp.stderr.strip()[:120]} · {re.sub(r'\s+', ' ', html)[:160]}")
    pip = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--target", "/tmp/pylib", "curl_cffi"], capture_output=True, text=True, timeout=240)
    log(f"probe pip curl_cffi: rc={pip.returncode} out={pip.stdout.strip()[-160:]} err={pip.stderr.strip()[-200:]}")
    sys.path.insert(0, "/tmp/pylib")
    try:
        import libcurl_cffi_probe_placeholder  # noqa: F401
    except Exception:
        pass
    try:
        from curl_cffi import requests as creq  # type: ignore

        for imp in ("chrome", "chrome124", "safari"):
            try:
                r = creq.get(
                    "https://x.com/tesla",
                    impersonate=imp,
                    timeout=25,
                    headers={"accept": "text/html,application/xhtml+xml", "accept-language": "en-US,en;q=0.9"},
                    cookies={"auth_token": auth_token, "ct0": ct0},
                )
                text = r.text or ""
                has_meta = "twitter-site-verification" in text
                has_anim = "loading-x-anim" in text
                log(f"probe curl_cffi[{imp}]: HTTP {r.status_code} · {len(text)}b · meta={has_meta} anim={has_anim} · {re.sub(r'\s+', ' ', text[:120])}")
            except Exception as exc:  # noqa: BLE001
                log(f"probe curl_cffi[{imp}] err: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        log(f"probe curl_cffi import err: {type(exc).__name__}: {exc}")


def main(env_obj=None, http=cut.http_request, sleep_fn=time.sleep, now=None):
    env_obj = os.environ if env_obj is None else env_obj
    auth_token = str(env_obj.get("X_AUTH_TOKEN") or "").strip()
    ct0 = str(env_obj.get("X_CT0") or "").strip()
    cookies = validate_cookies(auth_token, ct0)

    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    retention_days = max(1, _int(env_obj.get("RETENTION_DAYS"), 30) or 30)
    max_pages = max(1, _int(env_obj.get("MAX_PAGES"), 4) or 4)
    jitter_min = max(0.0, float(env_obj.get("JITTER_MIN") or 1.2))
    jitter_max = max(jitter_min, float(env_obj.get("JITTER_MAX") or 2.4))
    memory_dir = os.path.dirname(os.path.abspath(__file__))
    page_dir = os.path.dirname(memory_dir)
    prev_path = str(env_obj.get("PREV_CLIPS_PATH") or "").strip()
    out_path = str(env_obj.get("OUT_CLIPS_PATH") or "").strip() or os.path.join(page_dir, "data", "clips.json")
    dry_run = str(env_obj.get("DRY_RUN") or "").strip().lower() in ("1", "true", "yes")
    query_ids = [q for q in [str(env_obj.get("X_SEARCH_QUERY_ID") or "").strip()] if q] + SEARCH_QUERY_IDS

    only = [s.strip() for s in str(env_obj.get("MEMBERS") or "").split(",") if s.strip()]
    if only == ["probe"]:
        probe_x(cookies, http=http)
        return None
    members = [m for m in MEMBERS if not only or m["id"] in only]

    txid_fn = None
    txid_off = str(env_obj.get("TXID_DISABLED") or "").strip().lower() in ("1", "true", "yes")
    if not txid_off and http is cut.http_request:
        log("x-client-transaction-id 준비 중")
        txid_fn = make_txid_provider(cookies)
        if txid_fn("GET", "/i/api/graphql", False):
            log("x-client-transaction-id 준비 완료")

    prev_clips = load_prev_clips(prev_path)
    cutoff = (now - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    prev_kept = [c for c in prev_clips if isinstance(c, dict) and str(c.get("date") or "") >= cutoff]
    known_ids = {str(c.get("id")) for c in prev_kept if c.get("id")}

    all_fresh = []
    errors = []
    for index, member in enumerate(members):
        if index > 0:
            sleep_fn(random.uniform(jitter_min, jitter_max))
        log(f"{member['name']} ({member['tag']}) 검색")
        fresh, error = collect_member(
            member, cookies, known_ids, now, max_pages, http=http, sleep_fn=sleep_fn,
            jitter=(jitter_min, jitter_max), query_ids=query_ids, txid_fn=txid_fn,
        )
        new_count = len({c["id"] for c in fresh} - known_ids)
        log(f"  -> {len(fresh)}건 (새 클립 {new_count}건)")
        all_fresh.extend(fresh)
        if error:
            log(f"  ! {error}")
            errors.append({"member": member["id"], "message": error})

    merged = merge_clips(prev_kept, all_fresh, now, retention_days)
    doc = summarize(MEMBERS, merged, now, retention_days, errors)
    log(f"총 {len(merged)}건 · 새로 {len({c['id'] for c in all_fresh} - known_ids)}건 · 보관 {retention_days}일 · 오류 {len(errors)}건")

    if dry_run:
        log("DRY_RUN — 파일을 쓰지 않았습니다")
        return doc
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp_path, out_path)
    log(f"저장 완료 · {out_path} ({os.path.getsize(out_path)} bytes)")
    return doc


if __name__ == "__main__":
    try:
        main()
    except CookieError as exc:
        log(f"실패: {exc}")
        sys.exit(2)
    except Exception as exc:  # noqa: BLE001
        log(f"실패: {type(exc).__name__}: {exc}")
        sys.exit(1)
