"""X (Twitter) CDP GraphQL interceptor and strict 2-Hop circuit-breaker orchestrator."""

from __future__ import annotations

import asyncio
import email.utils
import html
import json
import os
import random
import re
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx

from grh.collectors.base import BaseCollector, CollectionResult, RateLimitError
from grh.collectors.media import normalize_x_media_orig_url
from grh.config import AppConfig
from grh.models import EngagementMetrics, EntityProfile, IntelItem, IntelThread, MediaAsset
from grh.scoring.llm_scorer import LLMScorer
from grh.scoring.rule_filter import filter_item, flatten_glossary_terms, load_glossary
from grh.state import StateStore, _pick_newer_item_id, utc_now_iso

# Dynamic GraphQL endpoint matcher (queryId rotates frequently; never hardcode hashes)
GRAPHQL_OP_RE = re.compile(
    r"/(?:i/api/)?graphql/[^/]+/(TweetDetail|ConversationTimeline|UserTweets|UserOriginalsTimeline|UserTweetsAndReplies|UserRepliesTimeline)(?:\?|$)"
)
SSR_VALUE_BLOB_RE = re.compile(r'value:"((?:[^"\\]+|\\.)*)"')
SSR_TSR_BLOB_RE = re.compile(r"""\$R\[['"]tsr['"]\]\("((?:[^"\\]+|\\.)*)"\)""")
JS_ESCAPE_TOKEN_RE = re.compile(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)")
SSR_MARKER_KEYS = (
    "tweet_results",
    "tweet_result_by_rest_id",
    "threaded_conversation",
    "article_results",
)
X_URL_RE = re.compile(
    r"^https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/", re.IGNORECASE
)
STATUS_URL_RE = re.compile(
    r"^https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/(?P<handle>[A-Za-z0-9_]+)/status/(?P<tweet_id>\d+)",
    re.IGNORECASE,
)
PROFILE_URL_RE = re.compile(
    r"^https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/(?P<handle>[A-Za-z0-9_]+)/?(?:\?.*)?$",
    re.IGNORECASE,
)
RESERVED_X_HANDLES = {
    "home",
    "explore",
    "notifications",
    "messages",
    "bookmarks",
    "lists",
    "settings",
    "search",
    "compose",
    "i",
}


def _parse_x_timestamp(raw_ts: str | None) -> str:
    if not raw_ts:
        return ""
    try:
        dt = email.utils.parsedate_to_datetime(raw_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return raw_ts


def _safe_int(val: Any) -> int:
    if val is None or val == "":
        return 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def unwrap_tweet_result(node: Any) -> dict[str, Any] | None:
    """Recursively unwrap X GraphQL tweet_results.result across wrapper types."""
    if not isinstance(node, dict):
        return None
    typename = node.get("__typename", "")
    if typename in {"TweetUnavailable", "TweetTombstone"}:
        return None
    if typename == "TweetWithVisibilityResults" or ("tweet" in node and isinstance(node["tweet"], dict)):
        return unwrap_tweet_result(node.get("tweet"))
    if (
        "result" in node
        and isinstance(node["result"], dict)
        and "legacy" not in node
        and "rest_id" not in node
        and "details" not in node
        and "article" not in node
    ):
        return unwrap_tweet_result(node["result"])
    if (
        "rest_id" in node
        or "legacy" in node
        or "note_tweet" in node
        or "details" in node
        or "article" in node
    ):
        return node
    return None


def _extract_user_info(tweet_obj: dict[str, Any]) -> tuple[str, str, str]:
    """Extract (author_id, screen_name, name) checking both 2025/2026 `core` and `legacy`."""
    user_res = (
        tweet_obj.get("core", {})
        .get("user_results", {})
        .get("result", {})
    )
    if not isinstance(user_res, dict):
        return "", "", ""
    # Unwrap optional nested user wrapper
    if "result" in user_res and isinstance(user_res["result"], dict):
        user_res = user_res["result"]
    user_id = str(user_res.get("rest_id") or "")
    core = user_res.get("core") or {}
    legacy = user_res.get("legacy") or {}
    screen_name = str(core.get("screen_name") or legacy.get("screen_name") or "").strip()
    display_name = str(core.get("name") or legacy.get("name") or "").strip()
    return user_id, screen_name, display_name


def _unwrap_article_result(tweet_obj: dict[str, Any]) -> dict[str, Any] | None:
    art_res = (
        (tweet_obj.get("article") or {}).get("article_results", {}).get("result")
        or (tweet_obj.get("article_results") or {}).get("result")
    )
    if isinstance(art_res, dict) and "result" in art_res and isinstance(art_res["result"], dict):
        art_res = art_res["result"]
    return art_res if isinstance(art_res, dict) else None


def _extract_article_title_and_text(tweet_obj: dict[str, Any]) -> tuple[str, str]:
    art_res = _unwrap_article_result(tweet_obj)
    if not art_res:
        return "", ""
    title = html.unescape(str(art_res.get("title") or "").strip())
    body = ""
    plain = art_res.get("plain_text")
    if isinstance(plain, str) and plain.strip():
        body = html.unescape(plain.strip())
    else:
        content_state = art_res.get("content_state")
        if isinstance(content_state, dict) and isinstance(content_state.get("blocks"), list):
            parts = [
                html.unescape(str(b.get("text") or "").rstrip())
                for b in content_state["blocks"]
                if isinstance(b, dict) and str(b.get("text") or "").strip()
            ]
            if parts:
                body = "\n\n".join(parts)
    if not body:
        return title, ""
    combined = f"# {title}\n\n{body}" if title else body
    return title, combined


def _extract_full_text(tweet_obj: dict[str, Any]) -> str:
    """Prefer full X Article / long-form `note_tweet` text over `details.full_text` and `legacy.full_text`."""
    _art_title, article_text = _extract_article_title_and_text(tweet_obj)

    note_text = (
        tweet_obj.get("note_tweet", {})
        .get("note_tweet_results", {})
        .get("result", {})
        .get("text")
    )
    base_text = ""
    if isinstance(note_text, str) and note_text.strip():
        base_text = html.unescape(note_text)
    else:
        details = tweet_obj.get("details") or {}
        if isinstance(details, dict):
            det_text = details.get("full_text") or details.get("text")
            if isinstance(det_text, str) and det_text.strip():
                base_text = html.unescape(det_text)
        if not base_text:
            legacy = tweet_obj.get("legacy") or {}
            full_text = legacy.get("full_text") or legacy.get("text") or ""
            base_text = html.unescape(str(full_text))

    if article_text and len(article_text) > len(base_text):
        return article_text
    return base_text


def _extract_created_at(tweet_obj: dict[str, Any]) -> str:
    details = tweet_obj.get("details") or {}
    if isinstance(details, dict):
        created_ms = details.get("created_at_ms")
        if isinstance(created_ms, (int, float)) and created_ms > 0:
            return datetime.fromtimestamp(created_ms / 1000.0, tz=timezone.utc).isoformat()
        if isinstance(created_ms, str) and created_ms.isdigit():
            return datetime.fromtimestamp(int(created_ms) / 1000.0, tz=timezone.utc).isoformat()
    legacy = tweet_obj.get("legacy") or {}
    return _parse_x_timestamp(legacy.get("created_at"))


def _merge_media(dst: list[MediaAsset], src: list[MediaAsset]) -> None:
    by_orig = {m.orig_url: m for m in dst if m.orig_url}
    for m in src:
        key = m.orig_url or m.source_url
        if not key:
            continue
        if key in by_orig:
            existing = by_orig[key]
            if not existing.alt_text and m.alt_text:
                existing.alt_text = m.alt_text
            if not existing.media_id and m.media_id:
                existing.media_id = m.media_id
            if not existing.width and m.width:
                existing.width = m.width
            if not existing.height and m.height:
                existing.height = m.height
            continue
        cloned = m.model_copy()
        dst.append(cloned)
        by_orig[key] = cloned


def _extract_media_assets(
    tweet_obj: dict[str, Any], *, from_quoted: bool = False
) -> tuple[list[MediaAsset], list[str]]:
    """Extract deduplicated MediaAssets and video URLs from classic & 2026 x-web payloads."""
    assets: list[MediaAsset] = []
    video_urls: list[str] = []

    def _add_asset(
        source_url: str,
        *,
        kind: str = "photo",
        media_id: str = "",
        alt_text: str = "",
        width: int = 0,
        height: int = 0,
    ) -> None:
        cleaned = (source_url or "").strip()
        if not cleaned:
            return
        orig = normalize_x_media_orig_url(cleaned)
        if kind not in {"photo", "video_thumb", "animated_gif_thumb", "article_image", "card_image"}:
            kind = "photo"
        _merge_media(
            assets,
            [
                MediaAsset(
                    media_id=media_id,
                    kind=kind,  # type: ignore[arg-type]
                    source_url=cleaned,
                    orig_url=orig,
                    alt_text=alt_text,
                    width=width,
                    height=height,
                    from_quoted=from_quoted,
                )
            ],
        )

    def _ingest_media_list(raw_list: Any, default_kind: str | None = None) -> None:
        if not isinstance(raw_list, list):
            return
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            info = entry.get("media_info") if isinstance(entry.get("media_info"), dict) else {}
            src_url = str(
                info.get("original_img_url")
                or entry.get("media_url_https")
                or info.get("media_url_https")
                or entry.get("media_url")
                or entry.get("url")
                or ""
            ).strip()
            raw_type = str(entry.get("type") or "").lower().strip()
            if default_kind:
                kind = default_kind
            elif raw_type == "video":
                kind = "video_thumb"
            elif raw_type == "animated_gif":
                kind = "animated_gif_thumb"
            else:
                kind = "photo"

            v_info = entry.get("video_info") if isinstance(entry.get("video_info"), dict) else {}
            variants = v_info.get("variants") if isinstance(v_info.get("variants"), list) else []
            best_mp4_url = ""
            best_bitrate = -1
            for var in variants:
                if not isinstance(var, dict):
                    continue
                if str(var.get("content_type") or "").lower() == "video/mp4" and var.get("url"):
                    br = _safe_int(var.get("bitrate"))
                    if br >= best_bitrate:
                        best_bitrate = br
                        best_mp4_url = str(var["url"]).strip()
            if best_mp4_url and best_mp4_url not in video_urls:
                video_urls.append(best_mp4_url)

            orig_info = entry.get("original_info") if isinstance(entry.get("original_info"), dict) else {}
            sizes = entry.get("sizes") if isinstance(entry.get("sizes"), dict) else {}
            large_sz = sizes.get("large") if isinstance(sizes.get("large"), dict) else {}
            med_sz = sizes.get("medium") if isinstance(sizes.get("medium"), dict) else {}
            w = _safe_int(
                orig_info.get("width")
                or info.get("original_img_width")
                or info.get("width")
                or large_sz.get("w")
                or med_sz.get("w")
            )
            h = _safe_int(
                orig_info.get("height")
                or info.get("original_img_height")
                or info.get("height")
                or large_sz.get("h")
                or med_sz.get("h")
            )
            media_id = str(
                entry.get("id_str")
                or entry.get("media_key")
                or entry.get("media_id")
                or entry.get("id")
                or ""
            ).strip()
            alt_text = str(
                entry.get("ext_alt_text")
                or entry.get("accessibility_label")
                or info.get("alt_text")
                or info.get("ext_alt_text")
                or ""
            ).strip()
            _add_asset(
                src_url,
                kind=kind,
                media_id=media_id,
                alt_text=alt_text,
                width=w,
                height=h,
            )

    legacy = tweet_obj.get("legacy") or {}
    details = tweet_obj.get("details") or {}
    for container in (legacy, details):
        if not isinstance(container, dict):
            continue
        ext_ent = container.get("extended_entities")
        if isinstance(ext_ent, dict):
            _ingest_media_list(ext_ent.get("media"))
        ent = container.get("entities")
        if isinstance(ent, dict):
            _ingest_media_list(ent.get("media"))

    _ingest_media_list(tweet_obj.get("media_entities2"))
    _ingest_media_list(tweet_obj.get("media_entities"))
    _ingest_media_list(tweet_obj.get("media"))

    note_res = (
        (tweet_obj.get("note_tweet") or {})
        .get("note_tweet_results", {})
        .get("result", {})
    )
    if isinstance(note_res, dict):
        note_media = (
            note_res.get("media", {}).get("inline_media")
            if isinstance(note_res.get("media"), dict)
            else None
        )
        _ingest_media_list(note_media)
        _ingest_media_list(note_res.get("media_entities"))
        _ingest_media_list(note_res.get("media_entities2"))

    art_res = _unwrap_article_result(tweet_obj)
    if art_res:
        cover = art_res.get("cover_media")
        if isinstance(cover, dict):
            _ingest_media_list([cover], default_kind="article_image")
        cover_res = (
            art_res.get("cover_media_results", {}).get("result")
            if isinstance(art_res.get("cover_media_results"), dict)
            else None
        )
        if isinstance(cover_res, dict):
            _ingest_media_list([cover_res], default_kind="article_image")
        _ingest_media_list(art_res.get("media_entities"), default_kind="article_image")
        raw_art_results = art_res.get("media_entities_results")
        if isinstance(raw_art_results, list):
            unwrapped_art_media = [
                entry.get("result") if isinstance(entry.get("result"), dict) else entry
                for entry in raw_art_results
                if isinstance(entry, dict)
            ]
            _ingest_media_list(unwrapped_art_media, default_kind="article_image")

    # Fallback: link card image only if no direct tweet/note/article media exists
    if not assets:
        card_leg = (tweet_obj.get("card") or {}).get("legacy")
        if isinstance(card_leg, dict):
            bv = card_leg.get("binding_values")
            kv_map: dict[str, Any] = {}
            if isinstance(bv, list):
                for entry in bv:
                    if isinstance(entry, dict) and entry.get("key") and isinstance(entry.get("value"), dict):
                        kv_map[str(entry["key"])] = entry["value"]
            elif isinstance(bv, dict):
                kv_map = bv
            for key in (
                "photo_image_full_size_original",
                "summary_photo_image_original",
                "photo_image_full_size_large",
                "summary_photo_image_large",
                "player_image_original",
                "thumbnail_image_original",
            ):
                val = kv_map.get(key)
                if not isinstance(val, dict):
                    continue
                img_val = val.get("image_value") if isinstance(val.get("image_value"), dict) else {}
                c_url = str(img_val.get("url") or val.get("string_value") or "").strip()
                if c_url:
                    _add_asset(
                        c_url,
                        kind="card_image",
                        width=_safe_int(img_val.get("width")),
                        height=_safe_int(img_val.get("height")),
                    )
                    break

    return assets, video_urls


X_INTERNAL_HOSTS = {
    "t.co",
    "x.com",
    "www.x.com",
    "mobile.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
}


def _extract_card_binding_map(tweet_obj: dict[str, Any]) -> dict[str, Any]:
    card = tweet_obj.get("card")
    if not isinstance(card, dict):
        return {}
    card_leg = card.get("legacy")
    if not isinstance(card_leg, dict):
        return {}
    bv = card_leg.get("binding_values")
    if isinstance(bv, dict):
        return bv
    kv_map: dict[str, Any] = {}
    if isinstance(bv, list):
        for entry in bv:
            if isinstance(entry, dict) and entry.get("key") and isinstance(entry.get("value"), dict):
                kv_map[str(entry["key"])] = entry["value"]
    return kv_map


def _is_external_http_url(raw_url: str) -> bool:
    cleaned = (raw_url or "").strip()
    if not cleaned.lower().startswith(("http://", "https://")):
        return False
    try:
        host = (urlparse(cleaned).hostname or "").lower()
    except Exception:
        return False
    return bool(host) and host not in X_INTERNAL_HOSTS


def _extract_expanded_urls(tweet_obj: dict[str, Any]) -> tuple[list[str], str, str]:
    """Extract deduplicated external expanded URLs and link card metadata without altering raw_text."""
    expanded: list[str] = []
    seen: set[str] = set()

    def _add_url(candidate: Any) -> None:
        if not isinstance(candidate, str):
            return
        cleaned = candidate.strip()
        if not cleaned or not _is_external_http_url(cleaned):
            return
        if cleaned not in seen:
            seen.add(cleaned)
            expanded.append(cleaned)

    def _collect_url_entities(entities_obj: Any) -> None:
        if not isinstance(entities_obj, dict):
            return
        raw_urls = entities_obj.get("urls")
        if not isinstance(raw_urls, list):
            return
        for entry in raw_urls:
            if not isinstance(entry, dict):
                continue
            cand = entry.get("expanded_url") or entry.get("url") or ""
            _add_url(cand)

    legacy = tweet_obj.get("legacy") or {}
    details = tweet_obj.get("details") or {}
    if isinstance(legacy, dict):
        _collect_url_entities(legacy.get("entities"))
    if isinstance(details, dict):
        _collect_url_entities(details.get("entities"))

    note_res = (
        (tweet_obj.get("note_tweet") or {})
        .get("note_tweet_results", {})
        .get("result", {})
    )
    if isinstance(note_res, dict):
        _collect_url_entities(note_res.get("entity_set"))

    kv_map = _extract_card_binding_map(tweet_obj)
    card_title = ""
    card_url = ""
    if kv_map:
        title_val = kv_map.get("title")
        if isinstance(title_val, dict):
            card_title = html.unescape(str(title_val.get("string_value") or "").strip())
        for key in ("card_url", "vanity_url"):
            val = kv_map.get(key)
            if isinstance(val, dict):
                s_val = str(val.get("string_value") or "").strip()
                if s_val:
                    if key == "card_url" and not card_url:
                        card_url = s_val
                    _add_url(s_val)
    if not card_url and isinstance(tweet_obj.get("card"), dict):
        raw_c_url = str(tweet_obj["card"].get("url") or "").strip()
        if raw_c_url:
            card_url = raw_c_url
            _add_url(raw_c_url)

    return expanded, card_title, card_url


def _decode_js_string_literal(raw_escaped: str) -> str:
    """Decode a JS double-quoted string literal (converting \\xHH and \\' into JSON escapes)."""
    def _repl(match: re.Match[str]) -> str:
        esc = match.group(1)
        if esc == "\\":
            return "\\\\"
        if esc == "'":
            return "'"
        if esc.startswith("x") and len(esc) == 3:
            return "\\u00" + esc[1:]
        if esc == "v":
            return "\\u000b"
        if esc == "0":
            return "\\u0000"
        return "\\" + esc

    normalized = JS_ESCAPE_TOKEN_RE.sub(_repl, raw_escaped)
    return json.loads('"' + normalized + '"', strict=False)


def extract_ssr_graphql_payloads(html_text: str) -> list[dict[str, Any]]:
    """Extract escaped JSON GraphQL payloads embedded inside 2026 X `x-web` SSR HTML."""
    payloads: list[dict[str, Any]] = []
    seen_spans: set[tuple[int, int]] = set()
    for pattern in (SSR_VALUE_BLOB_RE, SSR_TSR_BLOB_RE):
        for m in pattern.finditer(html_text):
            span = m.span(1)
            if span in seen_spans:
                continue
            seen_spans.add(span)
            raw_escaped = m.group(1)
            if not any(tok in raw_escaped for tok in SSR_MARKER_KEYS):
                continue
            try:
                unescaped = _decode_js_string_literal(raw_escaped)
                obj = json.loads(unescaped)
            except Exception:
                continue
            if isinstance(obj, dict) and (
                "data" in obj
                or "tweet_results" in obj
                or "tweet_result_by_rest_id" in obj
            ):
                payloads.append(obj)
    return payloads


def parse_tweet_node(
    node: Any,
    hop_depth: int = 0,
    thread_root_id: str | None = None,
    parent_override: tuple[str, str, str] | None = None,
    parent_media_override: list[MediaAsset] | None = None,
) -> IntelItem | None:
    """Parse a single GraphQL tweet node into a lossless canonical IntelItem."""
    tweet_obj = unwrap_tweet_result(node)
    if not tweet_obj:
        return None

    legacy = tweet_obj.get("legacy") or {}
    counts = tweet_obj.get("counts") if isinstance(tweet_obj.get("counts"), dict) else {}
    tweet_id = str(tweet_obj.get("rest_id") or legacy.get("id_str") or "").strip()
    if not tweet_id:
        return None

    author_id, handle, display_name = _extract_user_info(tweet_obj)
    art_title, art_text = _extract_article_title_and_text(tweet_obj)
    raw_text = _extract_full_text(tweet_obj)
    is_retweet = bool(
        legacy.get("retweeted_status_result")
        or tweet_obj.get("retweeted_status_result")
        or tweet_obj.get("retweeted_tweet_results")
    ) or raw_text.lstrip().startswith("RT @")

    media_assets, video_urls = _extract_media_assets(tweet_obj, from_quoted=False)
    expanded_urls, card_title, card_url = _extract_expanded_urls(tweet_obj)

    # Quoted tweet extraction (recursive unwrap across classic & 2026 x-web keys)
    quoted_id = None
    quoted_author = None
    quoted_text = None
    q_node = (tweet_obj.get("quoted_tweet_results") or {}).get("result") or (
        tweet_obj.get("quoted_status_result") or {}
    ).get("result")
    q_obj = unwrap_tweet_result(q_node)
    if q_obj:
        q_leg = q_obj.get("legacy") or {}
        quoted_id = str(q_obj.get("rest_id") or q_leg.get("id_str") or "").strip() or None
        _, q_handle, _ = _extract_user_info(q_obj)
        quoted_author = q_handle or None
        quoted_text = _extract_full_text(q_obj) or None
        q_media, q_videos = _extract_media_assets(q_obj, from_quoted=True)
        _merge_media(media_assets, q_media)
        for v_url in q_videos:
            if v_url not in video_urls:
                video_urls.append(v_url)
        q_expanded, q_card_title, q_card_url = _extract_expanded_urls(q_obj)
        for eu in q_expanded:
            if eu not in expanded_urls:
                expanded_urls.append(eu)
        if not card_title and q_card_title:
            card_title = q_card_title
        if not card_url and q_card_url:
            card_url = q_card_url

    reply_to_res = tweet_obj.get("reply_to_results") if isinstance(tweet_obj.get("reply_to_results"), dict) else {}
    reply_to_user_core = (
        (tweet_obj.get("reply_to_user_results") or {}).get("result", {}).get("core", {})
        if isinstance(tweet_obj.get("reply_to_user_results"), dict)
        else {}
    )
    reply_to_user_legacy = (
        (tweet_obj.get("reply_to_user_results") or {}).get("result", {}).get("legacy", {})
        if isinstance(tweet_obj.get("reply_to_user_results"), dict)
        else {}
    )
    parent_id = (
        str(legacy.get("in_reply_to_status_id_str") or reply_to_res.get("rest_id") or "").strip()
        or None
    )
    parent_author = (
        str(
            legacy.get("in_reply_to_screen_name")
            or reply_to_user_core.get("screen_name")
            or reply_to_user_legacy.get("screen_name")
            or ""
        ).strip()
        or None
    )
    parent_text = None
    parent_media: list[MediaAsset] = []

    if parent_override:
        p_id, p_handle, p_text = parent_override
        parent_id = parent_id or p_id
        parent_author = parent_author or p_handle
        parent_text = p_text
    if parent_media_override:
        _merge_media(parent_media, parent_media_override)

    conv_id = str(legacy.get("conversation_id_str") or "").strip() or thread_root_id or tweet_id
    views_count = _safe_int((tweet_obj.get("views") or {}).get("count"))
    metrics = EngagementMetrics(
        likes=_safe_int(counts["favorite_count"] if "favorite_count" in counts else legacy.get("favorite_count")),
        replies=_safe_int(counts["reply_count"] if "reply_count" in counts else legacy.get("reply_count")),
        reposts=_safe_int(counts["retweet_count"] if "retweet_count" in counts else legacy.get("retweet_count")),
        bookmarks=_safe_int(counts["bookmark_count"] if "bookmark_count" in counts else legacy.get("bookmark_count")),
        views=views_count,
    )

    is_reply = bool(parent_id) and (tweet_id != conv_id)
    if is_reply:
        source_type = "x_reply"
    elif art_text:
        source_type = "x_article"
    else:
        source_type = "x_post"
    url_handle = handle or "i"
    url = f"https://x.com/{url_handle}/status/{tweet_id}"

    item_meta: dict[str, Any] = {"raw_tweet_id": tweet_id, "conversation_id": conv_id}
    if video_urls:
        item_meta["video_urls"] = video_urls
    if expanded_urls:
        item_meta["expanded_urls"] = expanded_urls
    if card_title:
        item_meta["card_title"] = card_title
    if card_url:
        item_meta["card_url"] = card_url

    return IntelItem(
        item_id=f"x:{tweet_id}",
        source_type=source_type,  # type: ignore[arg-type]
        platform="x",
        url=url,
        author_handle=handle,
        author_name=display_name,
        author_id=author_id,
        created_at=_extract_created_at(tweet_obj),
        title=art_title if art_text else "",
        raw_text=raw_text,
        parent_id=f"x:{parent_id}" if parent_id and not parent_id.startswith("x:") else parent_id,
        parent_author_handle=parent_author,
        parent_text=parent_text,
        quoted_id=f"x:{quoted_id}" if quoted_id and not quoted_id.startswith("x:") else quoted_id,
        quoted_author_handle=quoted_author,
        quoted_text=quoted_text,
        thread_root_id=f"x:{conv_id}" if conv_id and not conv_id.startswith("x:") else conv_id,
        is_retweet=is_retweet,
        hop_depth=hop_depth,
        metrics=metrics,
        media=media_assets,
        parent_media=parent_media,
        metadata=item_meta,
    )


def _merge_intel_item(existing: IntelItem, incoming: IntelItem) -> None:
    """Merge multi-blob SSR / GraphQL fragments for the same item_id without data loss."""
    if len(incoming.raw_text) > len(existing.raw_text):
        existing.raw_text = incoming.raw_text
    if incoming.source_type == "x_article" and existing.source_type == "x_post":
        existing.source_type = "x_article"
    if not existing.title and incoming.title:
        existing.title = incoming.title
    if not existing.author_handle and incoming.author_handle:
        existing.author_handle = incoming.author_handle
    if "/i/status/" in existing.url and existing.author_handle and "/i/status/" not in incoming.url:
        existing.url = incoming.url
    if not existing.author_name and incoming.author_name:
        existing.author_name = incoming.author_name
    if not existing.author_id and incoming.author_id:
        existing.author_id = incoming.author_id
    if not existing.created_at and incoming.created_at:
        existing.created_at = incoming.created_at
    if not existing.quoted_id and incoming.quoted_id:
        existing.quoted_id = incoming.quoted_id
    if not existing.quoted_author_handle and incoming.quoted_author_handle:
        existing.quoted_author_handle = incoming.quoted_author_handle
    if not existing.quoted_text and incoming.quoted_text:
        existing.quoted_text = incoming.quoted_text
    if not existing.parent_id and incoming.parent_id:
        existing.parent_id = incoming.parent_id
    if not existing.parent_author_handle and incoming.parent_author_handle:
        existing.parent_author_handle = incoming.parent_author_handle
    if not existing.parent_text and incoming.parent_text:
        existing.parent_text = incoming.parent_text
    existing.metrics.likes = max(existing.metrics.likes, incoming.metrics.likes)
    existing.metrics.replies = max(existing.metrics.replies, incoming.metrics.replies)
    existing.metrics.reposts = max(existing.metrics.reposts, incoming.metrics.reposts)
    existing.metrics.bookmarks = max(existing.metrics.bookmarks, incoming.metrics.bookmarks)
    existing.metrics.views = max(existing.metrics.views, incoming.metrics.views)
    _merge_media(existing.media, incoming.media)
    _merge_media(existing.parent_media, incoming.parent_media)
    inc_videos = incoming.metadata.get("video_urls") if isinstance(incoming.metadata, dict) else None
    if isinstance(inc_videos, list) and inc_videos:
        cur_videos = existing.metadata.setdefault("video_urls", [])
        if isinstance(cur_videos, list):
            for v_url in inc_videos:
                if v_url not in cur_videos:
                    cur_videos.append(v_url)
    inc_urls = incoming.metadata.get("expanded_urls") if isinstance(incoming.metadata, dict) else None
    if isinstance(inc_urls, list) and inc_urls:
        cur_urls = existing.metadata.setdefault("expanded_urls", [])
        if isinstance(cur_urls, list):
            for eu in inc_urls:
                if eu not in cur_urls:
                    cur_urls.append(eu)
    if isinstance(incoming.metadata, dict):
        if not existing.metadata.get("card_title") and incoming.metadata.get("card_title"):
            existing.metadata["card_title"] = incoming.metadata["card_title"]
        if not existing.metadata.get("card_url") and incoming.metadata.get("card_url"):
            existing.metadata["card_url"] = incoming.metadata["card_url"]


def _walk_timeline_structures(node: Any, modules_out: list[list[dict[str, Any]]], singles_out: list[dict[str, Any]]) -> None:
    if isinstance(node, list):
        for elem in node:
            _walk_timeline_structures(elem, modules_out, singles_out)
        return
    if not isinstance(node, dict):
        return

    entry_type = node.get("entryType") or node.get("__typename")
    if entry_type == "TimelineTimelineModule" and isinstance(node.get("items"), list):
        module_tweets: list[dict[str, Any]] = []
        for sub in node["items"]:
            item_box = sub.get("item", {}) if isinstance(sub, dict) else {}
            item_content = item_box.get("itemContent") or item_box.get("content") or {}
            t_res = (
                item_content.get("tweet_results", {}).get("result")
                if isinstance(item_content, dict)
                else None
            )
            if isinstance(t_res, dict):
                module_tweets.append(t_res)
        if module_tweets:
            modules_out.append(module_tweets)
        return

    if "tweet_results" in node and isinstance(node["tweet_results"], dict):
        t_res = node["tweet_results"].get("result")
        if isinstance(t_res, dict):
            singles_out.append(t_res)

    if "tweet_result_by_rest_id" in node and isinstance(node["tweet_result_by_rest_id"], dict):
        wrapper = node["tweet_result_by_rest_id"]
        t_res = wrapper.get("result")
        if isinstance(t_res, dict):
            if "rest_id" not in t_res and wrapper.get("rest_id"):
                t_res = {**t_res, "rest_id": wrapper["rest_id"]}
            singles_out.append(t_res)

    for key, val in node.items():
        if key in {
            "quoted_status_result",
            "quoted_tweet_results",
            "retweeted_status_result",
            "retweeted_tweet_results",
            "tweet_result_by_rest_id",
            "note_tweet",
        }:
            continue
        if isinstance(val, (dict, list)):
            _walk_timeline_structures(val, modules_out, singles_out)


def parse_graphql_payload(
    operation: str,
    payload: dict[str, Any],
    hop_depth: int = 0,
    seed_tweet_id: str | None = None,
) -> list[IntelItem]:
    """Extract lossless IntelItems from TweetDetail / UserTweets / UserTweetsAndReplies JSON."""
    modules: list[list[dict[str, Any]]] = []
    singles: list[dict[str, Any]] = []
    _walk_timeline_structures(payload, modules, singles)

    by_id: dict[str, IntelItem] = {}
    order: list[str] = []

    def _register(item: IntelItem | None) -> None:
        if item is None:
            return
        if item.item_id not in by_id:
            by_id[item.item_id] = item
            order.append(item.item_id)
        else:
            _merge_intel_item(by_id[item.item_id], item)

    # Process TimelineTimelineModule chains first so parent tweets bind directly to replies
    for mod in modules:
        prev_item: IntelItem | None = None
        for t_node in mod:
            parent_override = None
            parent_media_override = None
            if prev_item is not None:
                parent_override = (
                    prev_item.item_id,
                    prev_item.author_handle,
                    prev_item.raw_text,
                )
                parent_media_override = prev_item.media
            parsed = parse_tweet_node(
                t_node,
                hop_depth=hop_depth,
                thread_root_id=seed_tweet_id,
                parent_override=parent_override,
                parent_media_override=parent_media_override,
            )
            _register(parsed)
            if parsed is not None:
                prev_item = parsed

    for t_node in singles:
        _register(
            parse_tweet_node(t_node, hop_depth=hop_depth, thread_root_id=seed_tweet_id)
        )

    # Second pass: backfill parent_text & parent_media from any parent present in the same response
    for item_id in order:
        item = by_id[item_id]
        if item.parent_id:
            parent = by_id.get(item.parent_id)
            if parent:
                if not item.parent_text:
                    item.parent_text = parent.raw_text
                    item.parent_author_handle = item.parent_author_handle or parent.author_handle
                _merge_media(item.parent_media, parent.media)

    return [by_id[i] for i in order]


class XDataFetcher(Protocol):
    """Protocol abstracting browser CDP GraphQL fetching for clean testing."""

    async def fetch_tweet_detail(
        self, tweet_url: str, max_replies: int
    ) -> tuple[list[IntelItem], int]: ...

    async def fetch_user_tweets(
        self, handle: str, max_tweets: int, since_id: str | None = None
    ) -> tuple[list[IntelItem], int]: ...

    async def fetch_user_replies(
        self, handle: str, max_replies: int, since_id: str | None = None
    ) -> tuple[list[IntelItem], int]: ...


def _ensure_no_proxy_localhost() -> None:
    """Ensure localhost/127.0.0.1 CDP connections bypass system HTTP/SOCKS proxies."""
    for var in ("NO_PROXY", "no_proxy"):
        existing = [x.strip() for x in os.environ.get(var, "").split(",") if x.strip()]
        for host in ("127.0.0.1", "localhost"):
            if host not in existing:
                existing.append(host)
        os.environ[var] = ",".join(existing)


async def _probe_cdp_version(
    cdp_endpoint: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[str, dict[str, Any]]:
    """Probe `<cdp_endpoint>/json/version`, auto-falling back from :9222 (HTTP 404) to :9223."""
    cleaned = cdp_endpoint.strip().rstrip("/")
    candidates = [cleaned]
    if cleaned in {"http://127.0.0.1:9222", "http://localhost:9222"}:
        candidates.append(cleaned.replace(":9222", ":9223"))

    last_status: int | None = None
    async with httpx.AsyncClient(
        timeout=5.0, trust_env=False, transport=transport
    ) as client:
        for idx, base in enumerate(candidates):
            try:
                resp = await client.get(f"{base}/json/version")
            except Exception:
                if idx == 0 and len(candidates) > 1 and last_status == 404:
                    break
                raise
            if resp.status_code == 200:
                meta = resp.json()
                if isinstance(meta, dict) and meta.get("webSocketDebuggerUrl"):
                    return base, meta
            last_status = resp.status_code
            if idx == 0 and resp.status_code == 404 and len(candidates) > 1:
                continue
            resp.raise_for_status()

    raise RuntimeError(f"CDP endpoint {cleaned} returned HTTP {last_status or 'error'}")


async def _resolve_cdp_ws_url(
    cdp_endpoint: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Resolve `http://127.0.0.1:<port>` to its `webSocketDebuggerUrl` bypassing proxies."""
    cleaned = cdp_endpoint.strip().rstrip("/")
    if cleaned.startswith(("ws://", "wss://")):
        return cleaned
    resolved_ep, meta = await _probe_cdp_version(cleaned, transport=transport)
    ws_url = str(meta.get("webSocketDebuggerUrl") or "").strip()
    return ws_url or resolved_ep


class PlaywrightXFetcher:
    """Deterministic Playwright CDP GraphQL interceptor (serial execution, randomized jitter)."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    async def fetch_tweet_detail(
        self, tweet_url: str, max_replies: int
    ) -> tuple[list[IntelItem], int]:
        m = STATUS_URL_RE.match(tweet_url.strip())
        seed_tid = m.group("tweet_id") if m else None
        return await self._intercept_timeline(
            url=tweet_url,
            allowed_ops={"TweetDetail", "ConversationTimeline"},
            item_limit=max_replies + 1,
            seed_tweet_id=seed_tid,
        )

    async def fetch_user_tweets(
        self, handle: str, max_tweets: int, since_id: str | None = None
    ) -> tuple[list[IntelItem], int]:
        clean = handle.lstrip("@").strip()
        return await self._intercept_timeline(
            url=f"https://x.com/{clean}",
            allowed_ops={"UserTweets", "UserOriginalsTimeline"},
            item_limit=max_tweets,
            since_id=since_id,
        )

    async def fetch_user_replies(
        self, handle: str, max_replies: int, since_id: str | None = None
    ) -> tuple[list[IntelItem], int]:
        clean = handle.lstrip("@").strip()
        return await self._intercept_timeline(
            url=f"https://x.com/{clean}/with_replies",
            allowed_ops={"UserTweetsAndReplies", "UserRepliesTimeline"},
            item_limit=max_replies,
            since_id=since_id,
        )

    async def _intercept_timeline(
        self,
        url: str,
        allowed_ops: set[str],
        item_limit: int,
        since_id: str | None = None,
        seed_tweet_id: str | None = None,
    ) -> tuple[list[IntelItem], int]:
        from playwright.async_api import async_playwright

        collected_by_id: dict[str, IntelItem] = {}
        order: list[str] = []
        rate_limited = False
        requests_captured = 0
        since_num = int(since_id.split(":")[-1]) if since_id and since_id.split(":")[-1].isdigit() else None
        pending_tasks: set[asyncio.Task[None]] = set()

        def _merge_parsed(parsed_list: list[IntelItem]) -> None:
            for item in parsed_list:
                if item.item_id not in collected_by_id:
                    collected_by_id[item.item_id] = item
                    order.append(item.item_id)
                else:
                    _merge_intel_item(collected_by_id[item.item_id], item)

        _ensure_no_proxy_localhost()
        cdp_target = await _resolve_cdp_ws_url(self.cfg.x_cdp.cdp_endpoint)

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(cdp_target)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await context.new_page()

            async def _on_response(response: Any) -> None:
                nonlocal rate_limited, requests_captured
                try:
                    is_doc = (
                        response.request.resource_type == "document"
                        and bool(X_URL_RE.match(response.url))
                    )
                    m = GRAPHQL_OP_RE.search(response.url)
                    if is_doc:
                        if response.status == 429:
                            rate_limited = True
                            return
                        if response.status >= 400:
                            return
                        raw_html = await response.text()
                        ssr_payloads = extract_ssr_graphql_payloads(raw_html)
                        if ssr_payloads:
                            requests_captured += 1
                            for ssr_payload in ssr_payloads:
                                _merge_parsed(
                                    parse_graphql_payload(
                                        "SSR", ssr_payload, hop_depth=0, seed_tweet_id=seed_tweet_id
                                    )
                                )
                        return

                    if not m:
                        return
                    op_name = m.group(1)
                    if op_name not in allowed_ops:
                        return
                    requests_captured += 1
                    if response.status == 429:
                        rate_limited = True
                        return
                    if response.status >= 400:
                        return
                    raw_body = await response.text()
                    payload = json.loads(raw_body)
                    _merge_parsed(
                        parse_graphql_payload(
                            op_name, payload, hop_depth=0, seed_tweet_id=seed_tweet_id
                        )
                    )
                except Exception:
                    return

            def _schedule_response(response: Any) -> None:
                task = asyncio.create_task(_on_response(response))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)

            page.on("response", _schedule_response)

            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=35_000)
                await asyncio.sleep(random.uniform(self.cfg.x_cdp.min_delay_sec, self.cfg.x_cdp.max_delay_sec))
                if pending_tasks:
                    await asyncio.gather(*list(pending_tasks), return_exceptions=True)

                if "/i/flow/login" in page.url or page.url.rstrip("/").endswith("/login"):
                    raise RuntimeError(
                        "X login required: isolated CDP browser redirected to login page. "
                        "Please sign into x.com in the opened CDP browser window."
                    )

                if rate_limited:
                    raise RateLimitError(f"HTTP 429 on {url}", url=url)

                stale_scrolls = 0
                max_scroll_rounds = max(5, min(35, (item_limit // 6) + 4))
                for _ in range(max_scroll_rounds):
                    if rate_limited:
                        raise RateLimitError(f"HTTP 429 during scroll on {url}", url=url)
                    if len(order) >= item_limit:
                        break
                    if since_num is not None and len(order) >= 5:
                        recent_tail = [
                            int(i.split(":")[-1])
                            for i in order[-5:]
                            if i.split(":")[-1].isdigit()
                        ]
                        if recent_tail and all(tid <= since_num for tid in recent_tail):
                            break

                    prev_count = len(order)
                    prev_height = int(await page.evaluate("document.body.scrollHeight") or 0)
                    if stale_scrolls > 0:
                        await page.evaluate("window.scrollBy(0, -300)")
                        await asyncio.sleep(0.3)
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await asyncio.sleep(
                        random.uniform(self.cfg.x_cdp.min_delay_sec, self.cfg.x_cdp.max_delay_sec)
                    )
                    if pending_tasks:
                        await asyncio.gather(*list(pending_tasks), return_exceptions=True)
                    if "/i/flow/login" in page.url or page.url.rstrip("/").endswith("/login"):
                        raise RuntimeError(
                            "X login required: isolated CDP browser redirected to login page."
                        )
                    new_height = int(await page.evaluate("document.body.scrollHeight") or 0)
                    if len(order) == prev_count and new_height <= prev_height + 20:
                        stale_scrolls += 1
                        if stale_scrolls >= 3:
                            break
                    else:
                        stale_scrolls = 0
            finally:
                if pending_tasks:
                    await asyncio.gather(*list(pending_tasks), return_exceptions=True)
                try:
                    await page.close()
                except Exception:
                    pass

        items = [collected_by_id[i] for i in order[:item_limit]]
        return items, max(1, requests_captured)


async def check_cdp_status(cdp_endpoint: str) -> dict[str, Any]:
    """Check whether CDP port is reachable and X auth_token cookie exists (boolean only)."""
    resolved_endpoint = cdp_endpoint.strip().rstrip("/")
    try:
        resolved_endpoint, meta = await _probe_cdp_version(resolved_endpoint)
    except httpx.HTTPStatusError as exc:
        return {
            "endpoint": resolved_endpoint,
            "reachable": False,
            "logged_in": False,
            "detail": f"HTTP {exc.response.status_code}",
        }
    except Exception as exc:
        return {
            "endpoint": resolved_endpoint,
            "reachable": False,
            "logged_in": False,
            "detail": str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
        }

    has_auth_token = False
    try:
        from playwright.async_api import async_playwright

        _ensure_no_proxy_localhost()
        ws_url = str(meta.get("webSocketDebuggerUrl") or "").strip() or resolved_endpoint
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(ws_url)
            for ctx in browser.contexts:
                cookies = await ctx.cookies(["https://x.com", "https://twitter.com"])
                if any(c.get("name") == "auth_token" for c in cookies):
                    has_auth_token = True
                    break
    except Exception as exc:
        return {
            "endpoint": resolved_endpoint,
            "reachable": True,
            "logged_in": False,
            "browser": meta.get("Browser", ""),
            "detail": f"CDP connect error: {type(exc).__name__}",
        }

    return {
        "endpoint": resolved_endpoint,
        "reachable": True,
        "logged_in": has_auth_token,
        "browser": meta.get("Browser", ""),
        "detail": "auth_token present" if has_auth_token else "X auth_token not detected (log into x.com in CDP browser)",
    }


class TwoHopOrchestrator:
    """Strict 2-Hop circuit-breaker pipeline for X intelligence collection."""

    def __init__(
        self,
        cfg: AppConfig,
        state: StateStore,
        scorer: LLMScorer,
        fetcher: XDataFetcher | None = None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.scorer = scorer
        self.fetcher = fetcher or PlaywrightXFetcher(cfg)
        self.glossary_terms = flatten_glossary_terms(load_glossary(cfg.glossary_path))

    async def collect_batch(
        self,
        seeds: list[str],
        slug: str,
        max_hops: int = 2,
        dry_run_hop0: bool = False,
        force: bool = False,
        refresh_entities: bool = False,
        min_keep_score_override: float | None = None,
        max_candidates_override: int | None = None,
        include_replies_by_handle: dict[str, bool] | None = None,
        max_tweets_override: int | None = None,
        max_replies_override: int | None = None,
    ) -> CollectionResult:
        effective_max_hops = min(max(0, max_hops), 2)
        max_reqs = self.cfg.x_cdp.max_requests_per_run
        candidate_batch_cap = (
            max_candidates_override
            if max_candidates_override is not None
            else self.cfg.x_cdp.hop0_max_candidates_per_batch
        )
        effective_hop1_min_keep = (
            min_keep_score_override
            if min_keep_score_override is not None
            else self.cfg.x_cdp.hop1_min_keep_score
        )
        eff_max_tweets = (
            max_tweets_override
            if max_tweets_override is not None
            else self.cfg.x_cdp.hop1_max_tweets
        )
        eff_max_replies = (
            max_replies_override
            if max_replies_override is not None
            else self.cfg.x_cdp.hop1_max_replies
        )
        run_id = f"{slug}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
        self.state.create_run(run_id, slug, max_hops=effective_max_hops)

        requests_used = 0
        rate_limited = False
        warnings: list[str] = []
        threads: list[IntelThread] = []
        kept_items_by_id: dict[str, IntelItem] = {}
        entities_by_id: dict[str, EntityProfile] = {}

        batch_candidates: list[tuple[str, str, str, list[str], float]] = []
        primary_pool: list[tuple[str, str, str, list[str], float]] = []
        commenter_pool: list[tuple[str, str, str, list[str], float]] = []
        seen_candidate_handles: set[str] = set()
        seen_primary_handles: set[str] = set()
        seen_commenter_handles: set[str] = set()
        seen_thread_ids: set[str] = set()
        hop0_recorded_seeds: list[tuple[str, str, str, str, float, list[str]]] = []

        def _has_budget() -> bool:
            return requests_used < max_reqs

        def _enqueue_pool(
            pool: list[tuple[str, str, str, list[str], float]],
            seen_set: set[str],
            handle: str,
            discovered_from: str,
            reason: str,
            domains: list[str],
            score: float,
        ) -> bool:
            norm = handle.lstrip("@").strip().lower()
            if not norm or norm in RESERVED_X_HANDLES or norm in seen_set:
                return False
            seen_set.add(norm)
            pool.append((handle.lstrip("@").strip(), discovered_from, reason, domains, score))
            return True

        def _add_candidate(
            handle: str,
            discovered_from: str,
            reason: str,
            domains: list[str],
            score: float,
        ) -> bool:
            norm = handle.lstrip("@").strip().lower()
            if not norm or norm in RESERVED_X_HANDLES or norm in seen_candidate_handles:
                return False
            if len(batch_candidates) >= candidate_batch_cap:
                return False
            seen_candidate_handles.add(norm)
            batch_candidates.append((handle.lstrip("@").strip(), discovered_from, reason, domains, score))
            return True

        def _checkpoint(status: str = "running") -> None:
            self.state.save_run_checkpoint(
                run_id,
                requests_used,
                {
                    "threads": len(threads),
                    "items": len(kept_items_by_id),
                    "entities": len(entities_by_id),
                    "candidates_queued": [c[0] for c in batch_candidates],
                },
                status=status,
            )

        try:
            # =========================================================
            # HOP 0: Seed Tweets / Profiles + Gate 0 Filter
            # =========================================================
            for seed in seeds:
                clean_seed = seed.strip()
                status_match = STATUS_URL_RE.match(clean_seed)
                profile_match = PROFILE_URL_RE.match(clean_seed) if not status_match else None

                if profile_match:
                    handle = profile_match.group("handle")
                    _enqueue_pool(
                        primary_pool,
                        seen_primary_handles,
                        handle=handle,
                        discovered_from=clean_seed,
                        reason="Direct profile seed",
                        domains=[],
                        score=8.0,
                    )
                    continue

                if not _has_budget():
                    warnings.append(f"Global max_requests_per_run={max_reqs} reached during Hop 0.")
                    break

                seed_tid = status_match.group("tweet_id") if status_match else None
                if seed_tid:
                    seen_thread_ids.add(seed_tid)
                    if not force:
                        thread_key = f"x:{seed_tid}"
                        is_fresh_exact, cached_rec = self.state.is_thread_fresh_for_depth(
                            thread_key,
                            required_depth=effective_max_hops,
                            within_days=self.cfg.x_cdp.thread_skip_days,
                        )
                        if is_fresh_exact and cached_rec is not None:
                            cached_items = self.state.get_items_by_thread(thread_key)
                            for it in cached_items:
                                kept_items_by_id[it.item_id] = it
                            if cached_items:
                                threads.append(
                                    IntelThread(
                                        seed_url=clean_seed,
                                        root_item=cached_items[0],
                                        items=cached_items,
                                        hop_depth=0,
                                        status=cached_rec["status"],  # type: ignore[arg-type]
                                        max_score=cached_rec["max_score"],
                                        candidate_handles=cached_rec["candidate_handles"],
                                    )
                                )
                            warnings.append(
                                f"Skipped Hop 0 for {clean_seed} (already crawled depth={cached_rec['max_depth_crawled']} "
                                f"within {self.cfg.x_cdp.thread_skip_days}d; use --force to re-crawl)."
                            )
                            continue

                        is_fresh_hop0, cached_rec = self.state.is_thread_fresh_for_depth(
                            thread_key,
                            required_depth=0,
                            within_days=self.cfg.x_cdp.thread_skip_days,
                        )
                        if is_fresh_hop0 and cached_rec is not None:
                            cached_items = self.state.get_items_by_thread(thread_key)
                            for it in cached_items:
                                kept_items_by_id[it.item_id] = it
                            if cached_rec["status"] == "skipped_irrelevant":
                                if cached_items:
                                    threads.append(
                                        IntelThread(
                                            seed_url=clean_seed,
                                            root_item=cached_items[0],
                                            items=cached_items,
                                            hop_depth=0,
                                            status="skipped_irrelevant",
                                            max_score=cached_rec["max_score"],
                                            candidate_handles=[],
                                        )
                                    )
                                warnings.append(
                                    f"Skipped Hop 0 for {clean_seed} (previously gated out as irrelevant; use --force to re-crawl)."
                                )
                                continue

                            cached_author = (cached_rec.get("author_handle") or "").lstrip("@").strip()
                            if cached_author:
                                _enqueue_pool(
                                    primary_pool,
                                    seen_primary_handles,
                                    handle=cached_author,
                                    discovered_from=clean_seed,
                                    reason="Reused cached Hop 0 seed author for deeper hop",
                                    domains=[],
                                    score=cached_rec["max_score"],
                                )
                            for cand_h in cached_rec["candidate_handles"]:
                                if cached_author and cand_h.lstrip("@").strip().lower() == cached_author.lower():
                                    _enqueue_pool(
                                        primary_pool,
                                        seen_primary_handles,
                                        handle=cand_h,
                                        discovered_from=clean_seed,
                                        reason="Reused cached Hop 0 seed author for deeper hop",
                                        domains=[],
                                        score=cached_rec["max_score"],
                                    )
                                else:
                                    _enqueue_pool(
                                        commenter_pool,
                                        seen_commenter_handles,
                                        handle=cand_h,
                                        discovered_from=clean_seed,
                                        reason="Reused cached Hop 0 candidate for deeper hop",
                                        domains=[],
                                        score=cached_rec["max_score"],
                                    )
                            if cached_items:
                                threads.append(
                                    IntelThread(
                                        seed_url=clean_seed,
                                        root_item=cached_items[0],
                                        items=cached_items,
                                        hop_depth=0,
                                        status="collected",
                                        max_score=cached_rec["max_score"],
                                        candidate_handles=cached_rec["candidate_handles"],
                                    )
                                )
                            hop0_recorded_seeds.append(
                                (
                                    thread_key,
                                    clean_seed,
                                    cached_rec["author_handle"],
                                    "collected",
                                    cached_rec["max_score"],
                                    cached_rec["candidate_handles"],
                                )
                            )
                            warnings.append(
                                f"Reused cached Hop 0 for {clean_seed} (upgrading depth "
                                f"{cached_rec['max_depth_crawled']} -> {effective_max_hops})."
                            )
                            continue

                raw_items, reqs = await self.fetcher.fetch_tweet_detail(
                    clean_seed, self.cfg.x_cdp.hop0_max_replies
                )
                requests_used += reqs
                if not raw_items:
                    warnings.append(f"No tweets intercepted for seed: {clean_seed}")
                    continue

                for it in raw_items:
                    it.hop_depth = 0

                root_item = next(
                    (it for it in raw_items if seed_tid and it.item_id == f"x:{seed_tid}"),
                    raw_items[0],
                )
                filtered_items: list[IntelItem] = [root_item]
                for it in raw_items:
                    if it.item_id == root_item.item_id:
                        continue
                    if len(filtered_items) >= self.cfg.x_cdp.hop0_max_replies + 1:
                        break
                    if filter_item(it, self.glossary_terms).passed:
                        filtered_items.append(it)

                await self.scorer.score_items(filtered_items)
                max_score = max(
                    (it.score_result.score if it.score_result else 0.0) for it in filtered_items
                )

                # Gate 0: reject off-topic / low-value seeds without expanding
                if max_score < self.cfg.x_cdp.hop0_min_score_gate:
                    if seed_tid:
                        self.state.upsert_crawled_thread(
                            thread_id=f"x:{seed_tid}",
                            seed_url=clean_seed,
                            author_handle=root_item.author_handle,
                            max_depth_crawled=0,
                            status="skipped_irrelevant",
                            max_score=max_score,
                            candidate_handles=[],
                        )
                    threads.append(
                        IntelThread(
                            seed_url=clean_seed,
                            root_item=root_item,
                            items=filtered_items,
                            hop_depth=0,
                            status="skipped_irrelevant",
                            max_score=max_score,
                            candidate_handles=[],
                        )
                    )
                    continue

                kept_thread_items = [
                    it
                    for it in filtered_items
                    if it.item_id == root_item.item_id
                    or (it.score_result and it.score_result.score >= self.cfg.x_cdp.hop0_min_score_gate)
                ]
                for it in kept_thread_items:
                    kept_items_by_id[it.item_id] = it
                    self.state.upsert_item(it)

                # Select up to 5 high-signal commenters per tweet (ignore follower count!)
                commenters = [
                    it
                    for it in filtered_items
                    if it.item_id != root_item.item_id
                    and it.author_handle
                    and it.author_handle.lower() != (root_item.author_handle or "").lower()
                    and it.score_result is not None
                    and (
                        it.score_result.is_high_value_author
                        or it.score_result.score >= self.cfg.x_cdp.hop1_min_keep_score
                    )
                ]
                commenters.sort(
                    key=lambda it: (
                        1 if (it.score_result and it.score_result.is_high_value_author) else 0,
                        it.score_result.score if it.score_result else 0.0,
                    ),
                    reverse=True,
                )

                chosen_handles_for_tweet: list[str] = []
                if root_item.author_handle:
                    root_clean = root_item.author_handle.lstrip("@").strip()
                    root_norm = root_clean.lower()
                    if root_norm and root_norm not in RESERVED_X_HANDLES:
                        chosen_handles_for_tweet.append(root_clean)
                        sr_root = root_item.score_result
                        _enqueue_pool(
                            primary_pool,
                            seen_primary_handles,
                            handle=root_clean,
                            discovered_from=clean_seed,
                            reason="Seed thread author",
                            domains=sr_root.domains if sr_root else [],
                            score=sr_root.score if sr_root else max_score,
                        )

                commenter_count = 0
                seen_tweet_commenters: set[str] = set()
                for cand in commenters:
                    if commenter_count >= self.cfg.x_cdp.hop0_max_candidates_per_tweet:
                        break
                    cand_clean = (cand.author_handle or "").lstrip("@").strip()
                    cand_norm = cand_clean.lower()
                    if not cand_norm or cand_norm in RESERVED_X_HANDLES or cand_norm in seen_tweet_commenters:
                        continue
                    seen_tweet_commenters.add(cand_norm)
                    chosen_handles_for_tweet.append(cand_clean)
                    commenter_count += 1
                    sr = cand.score_result
                    _enqueue_pool(
                        commenter_pool,
                        seen_commenter_handles,
                        handle=cand_clean,
                        discovered_from=clean_seed,
                        reason=(sr.author_signal_reason or sr.reason) if sr else "High-signal comment",
                        domains=sr.domains if sr else [],
                        score=sr.score if sr else 0.0,
                    )

                if seed_tid:
                    self.state.upsert_crawled_thread(
                        thread_id=f"x:{seed_tid}",
                        seed_url=clean_seed,
                        author_handle=root_item.author_handle,
                        max_depth_crawled=0,
                        status="collected",
                        max_score=max_score,
                        candidate_handles=chosen_handles_for_tweet,
                    )
                    hop0_recorded_seeds.append(
                        (
                            f"x:{seed_tid}",
                            clean_seed,
                            root_item.author_handle,
                            "collected",
                            max_score,
                            chosen_handles_for_tweet,
                        )
                    )

                threads.append(
                    IntelThread(
                        seed_url=clean_seed,
                        root_item=root_item,
                        items=kept_thread_items,
                        hop_depth=0,
                        status="collected",
                        max_score=max_score,
                        candidate_handles=chosen_handles_for_tweet,
                    )
                )
                _checkpoint()

            # Assemble Hop-1 candidates: prioritize all seed/profile authors before filling remaining slots with top commenters.
            for handle, discovered_from, reason, domains, score in primary_pool:
                _add_candidate(
                    handle=handle,
                    discovered_from=discovered_from,
                    reason=reason,
                    domains=domains,
                    score=score,
                )
            for handle, discovered_from, reason, domains, score in sorted(
                commenter_pool, key=lambda c: c[4], reverse=True
            ):
                if len(batch_candidates) >= candidate_batch_cap:
                    break
                _add_candidate(
                    handle=handle,
                    discovered_from=discovered_from,
                    reason=reason,
                    domains=domains,
                    score=score,
                )
            _checkpoint()

            if dry_run_hop0 or effective_max_hops == 0:
                self.state.finish_run(run_id, "completed", requests_used)
                return CollectionResult(
                    seed=", ".join(seeds),
                    collector_name="x_cdp",
                    threads=threads,
                    items=list(kept_items_by_id.values()),
                    entities=list(entities_by_id.values()),
                    warnings=warnings,
                    requests_used=requests_used,
                    rate_limited=False,
                )

            # =========================================================
            # HOP 1: Author & Candidate Timelines (Posts + Replies w/ Parent Context)
            # =========================================================
            for handle, discovered_from, hv_reason, base_domains, init_score in batch_candidates:
                entity_id = f"x:{handle.lower()}"
                ent_fresh_h1, existing_ent = self.state.is_entity_fresh_for_depth(
                    entity_id,
                    required_depth=1,
                    within_days=self.cfg.x_cdp.entity_skip_days,
                )
                if not force and not refresh_entities and ent_fresh_h1 and existing_ent is not None:
                    warnings.append(
                        f"Skipped Hop 1 for @{handle} (already processed depth={existing_ent.max_depth_crawled} "
                        f"within {self.cfg.x_cdp.entity_skip_days}d; cached)."
                    )
                    if effective_max_hops >= 2 and existing_ent.max_depth_crawled < 2:
                        cached_high = self.state.get_items_by_author(
                            handle, min_score=self.cfg.x_cdp.hop2_trigger_score
                        )
                        entities_by_id[entity_id] = existing_ent.model_copy(
                            update={"items": cached_high}
                        )
                    continue

                if not _has_budget():
                    warnings.append(f"Global max_requests_per_run={max_reqs} reached during Hop 1.")
                    break

                use_inc, prev_last_id = self.state.should_incremental_crawl(
                    entity_id, within_days=self.cfg.x_cdp.hop1_incremental_days
                )
                since_arg = (
                    None
                    if force
                    else (prev_last_id if (use_inc or (refresh_entities and prev_last_id)) else None)
                )

                tweets, reqs_t = await self.fetcher.fetch_user_tweets(
                    handle, eff_max_tweets, since_id=since_arg
                )
                requests_used += reqs_t

                replies: list[IntelItem] = []
                want_replies = (
                    include_replies_by_handle.get(handle.lower(), True)
                    if include_replies_by_handle is not None
                    else True
                )
                if want_replies:
                    if _has_budget():
                        replies, reqs_r = await self.fetcher.fetch_user_replies(
                            handle, eff_max_replies, since_id=since_arg
                        )
                        requests_used += reqs_r
                    else:
                        warnings.append(f"Request budget reached before replies for @{handle}.")

                merged_by_id: dict[str, IntelItem] = {}
                newest_id: str | None = prev_last_id
                display_name = ""

                for item in tweets + replies:
                    if item.is_retweet:
                        continue
                    if item.author_handle and item.author_handle.lower() != handle.lower():
                        continue
                    newest_id = _pick_newer_item_id(newest_id, item.item_id)
                    if not display_name and item.author_name:
                        display_name = item.author_name
                    if since_arg and _is_older_or_equal_id(item.item_id, since_arg):
                        continue
                    item.hop_depth = 1
                    existing = merged_by_id.get(item.item_id)
                    if existing is None:
                        merged_by_id[item.item_id] = item
                    else:
                        _merge_intel_item(existing, item)

                candidates_to_score = [
                    it
                    for it in merged_by_id.values()
                    if filter_item(it, self.glossary_terms).passed
                ]
                await self.scorer.score_items(candidates_to_score)

                kept_author_items = [
                    it
                    for it in candidates_to_score
                    if it.score_result and it.score_result.score >= effective_hop1_min_keep
                ]
                kept_author_items.sort(
                    key=lambda it: it.score_result.score if it.score_result else 0.0,
                    reverse=True,
                )

                domains_acc = set(base_domains)
                entity_max_score = init_score
                for it in kept_author_items:
                    kept_items_by_id[it.item_id] = it
                    self.state.upsert_item(it)
                    if it.score_result:
                        domains_acc.update(it.score_result.domains)
                        entity_max_score = max(entity_max_score, it.score_result.score)

                prev_depth = existing_ent.max_depth_crawled if existing_ent else 0
                profile = EntityProfile(
                    entity_id=entity_id,
                    platform="x",
                    handle=handle,
                    display_name=display_name,
                    discovered_from=discovered_from,
                    high_value_reason=hv_reason,
                    domains=sorted(domains_acc),
                    max_score=entity_max_score,
                    last_crawled_at=utc_now_iso(),
                    last_item_id=newest_id,
                    max_depth_crawled=max(prev_depth, 1),
                    items=kept_author_items,
                )
                self.state.upsert_entity(profile)
                entities_by_id[entity_id] = profile
                _checkpoint()

            if effective_max_hops < 2:
                for tid_k, s_url, a_h, st, m_sc, c_h in hop0_recorded_seeds:
                    self.state.upsert_crawled_thread(
                        tid_k, s_url, a_h, effective_max_hops, st, m_sc, c_h
                    )
                self.state.finish_run(run_id, "completed", requests_used)
                return CollectionResult(
                    seed=", ".join(seeds),
                    collector_name="x_cdp",
                    threads=threads,
                    items=list(kept_items_by_id.values()),
                    entities=list(entities_by_id.values()),
                    warnings=warnings,
                    requests_used=requests_used,
                    rate_limited=False,
                )

            # =========================================================
            # HOP 2 (ABSOLUTE TERMINAL DEPTH == 2): Full Context on Score >= 8
            # =========================================================
            for entity in entities_by_id.values():
                if not force and entity.max_depth_crawled >= 2:
                    continue

                high_signal = [
                    it
                    for it in entity.items
                    if it.score_result and it.score_result.score >= self.cfg.x_cdp.hop2_trigger_score
                ]
                high_signal.sort(
                    key=lambda it: it.score_result.score if it.score_result else 0.0,
                    reverse=True,
                )

                fetched_for_author = 0
                completed_author_h2 = True
                for trigger_item in high_signal:
                    if fetched_for_author >= self.cfg.x_cdp.hop2_max_threads_per_author:
                        break
                    if not _has_budget():
                        warnings.append(f"Global max_requests_per_run={max_reqs} reached during Hop 2.")
                        completed_author_h2 = False
                        break

                    target_id_full = (
                        trigger_item.parent_id
                        or trigger_item.thread_root_id
                        or trigger_item.item_id
                    )
                    target_raw_id = target_id_full.split(":")[-1]
                    if target_raw_id in seen_thread_ids:
                        continue
                    if not force:
                        h2_fresh, _ = self.state.is_thread_fresh_for_depth(
                            f"x:{target_raw_id}",
                            required_depth=0,
                            within_days=self.cfg.x_cdp.thread_skip_days,
                        )
                        if h2_fresh:
                            warnings.append(
                                f"Skipped Hop 2 thread x:{target_raw_id} (already crawled within {self.cfg.x_cdp.thread_skip_days}d)."
                            )
                            continue
                    seen_thread_ids.add(target_raw_id)

                    target_url = (
                        f"https://x.com/{trigger_item.parent_author_handle}/status/{target_raw_id}"
                        if trigger_item.parent_id and trigger_item.parent_author_handle
                        else f"https://x.com/{entity.handle or 'i'}/status/{target_raw_id}"
                    )
                    if not trigger_item.parent_id:
                        target_url = trigger_item.url

                    hop2_raw, reqs_h2 = await self.fetcher.fetch_tweet_detail(
                        target_url, self.cfg.x_cdp.hop2_max_replies_per_thread
                    )
                    requests_used += reqs_h2
                    fetched_for_author += 1
                    if not hop2_raw:
                        continue

                    for it in hop2_raw:
                        it.hop_depth = 2

                    root_h2 = next(
                        (it for it in hop2_raw if it.item_id == f"x:{target_raw_id}"),
                        hop2_raw[0],
                    )
                    filtered_h2: list[IntelItem] = [root_h2]
                    for it in hop2_raw:
                        if it.item_id == root_h2.item_id:
                            continue
                        if len(filtered_h2) >= self.cfg.x_cdp.hop2_max_replies_per_thread + 1:
                            break
                        if filter_item(it, self.glossary_terms).passed:
                            filtered_h2.append(it)

                    await self.scorer.score_items(filtered_h2)
                    kept_h2 = [
                        it
                        for it in filtered_h2
                        if it.item_id == root_h2.item_id
                        or (it.score_result and it.score_result.score >= self.cfg.x_cdp.hop1_min_keep_score)
                    ]
                    for it in kept_h2:
                        if it.item_id not in kept_items_by_id:
                            kept_items_by_id[it.item_id] = it
                            self.state.upsert_item(it)

                    h2_max = max(
                        (it.score_result.score if it.score_result else 0.0) for it in kept_h2
                    )
                    self.state.upsert_crawled_thread(
                        thread_id=f"x:{target_raw_id}",
                        seed_url=target_url,
                        author_handle=root_h2.author_handle,
                        max_depth_crawled=2,
                        status="collected",
                        max_score=h2_max,
                        candidate_handles=[],
                    )
                    # HARD STOP: Depth == 2 MUST NEVER emit candidate_handles
                    threads.append(
                        IntelThread(
                            seed_url=target_url,
                            root_item=root_h2,
                            items=kept_h2,
                            hop_depth=2,
                            status="collected",
                            max_score=h2_max,
                            candidate_handles=[],
                        )
                    )
                    _checkpoint()

                if completed_author_h2:
                    entity.max_depth_crawled = max(entity.max_depth_crawled, 2)
                    self.state.upsert_entity(entity)

                if not _has_budget():
                    break

            for tid_k, s_url, a_h, st, m_sc, c_h in hop0_recorded_seeds:
                self.state.upsert_crawled_thread(
                    tid_k, s_url, a_h, effective_max_hops, st, m_sc, c_h
                )

        except RateLimitError as exc:
            rate_limited = True
            warnings.append(f"HTTP 429 rate limit triggered ({exc}); checkpoint saved in SQLite.")
            _checkpoint(status="rate_limited")
            self.state.finish_run(run_id, "rate_limited", requests_used)
            return CollectionResult(
                seed=", ".join(seeds),
                collector_name="x_cdp",
                threads=threads,
                items=list(kept_items_by_id.values()),
                entities=list(entities_by_id.values()),
                warnings=warnings,
                requests_used=requests_used,
                rate_limited=True,
            )

        self.state.finish_run(run_id, "completed", requests_used)
        return CollectionResult(
            seed=", ".join(seeds),
            collector_name="x_cdp",
            threads=threads,
            items=list(kept_items_by_id.values()),
            entities=list(entities_by_id.values()),
            warnings=warnings,
            requests_used=requests_used,
            rate_limited=rate_limited,
        )


def _is_older_or_equal_id(item_id: str, cursor_id: str) -> bool:
    a = item_id.split(":")[-1]
    b = cursor_id.split(":")[-1]
    if a.isdigit() and b.isdigit():
        return int(a) <= int(b)
    return False


class XCDPCollector(BaseCollector):
    """BaseCollector adapter around TwoHopOrchestrator."""

    name = "x_cdp"

    def __init__(
        self,
        cfg: AppConfig,
        state: StateStore,
        scorer: LLMScorer,
        fetcher: XDataFetcher | None = None,
    ) -> None:
        self.orchestrator = TwoHopOrchestrator(cfg=cfg, state=state, scorer=scorer, fetcher=fetcher)

    def can_handle(self, target: str) -> bool:
        return bool(X_URL_RE.match(target.strip()))

    async def collect(self, target: str, **kwargs: Any) -> CollectionResult:
        return await self.orchestrator.collect_batch(
            seeds=[target],
            slug=str(kwargs.get("slug", "x_single")),
            max_hops=int(kwargs.get("max_hops", 2)),
            dry_run_hop0=bool(kwargs.get("dry_run_hop0", False)),
            force=bool(kwargs.get("force", False)),
            refresh_entities=bool(kwargs.get("refresh_entities", False)),
        )
