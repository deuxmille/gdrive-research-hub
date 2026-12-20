"""Tests for X GraphQL endpoint regex and defensive recursive JSON parser."""

from __future__ import annotations

import json

import httpx
import pytest

from grh.collectors.media import normalize_x_media_orig_url
from grh.collectors.x_cdp import (
    GRAPHQL_OP_RE,
    _resolve_cdp_ws_url,
    extract_ssr_graphql_payloads,
    parse_graphql_payload,
    parse_tweet_node,
)


def _make_tweet_node(
    tweet_id: str,
    handle: str,
    name: str,
    text: str,
    *,
    use_core_user: bool = True,
    note_text: str | None = None,
    visibility_wrapper: bool = False,
    in_reply_to_id: str | None = None,
    in_reply_to_user: str | None = None,
    conversation_id: str | None = None,
    quoted_node: dict | None = None,
    is_retweet: bool = False,
) -> dict:
    user_inner: dict = {"rest_id": f"uid_{handle}"}
    if use_core_user:
        user_inner["core"] = {"screen_name": handle, "name": name}
        user_inner["legacy"] = {}
    else:
        user_inner["legacy"] = {"screen_name": handle, "name": name}

    legacy: dict = {
        "id_str": tweet_id,
        "full_text": text,
        "created_at": "Wed Oct 10 20:19:24 +0000 2026",
        "favorite_count": 42,
        "reply_count": 7,
        "retweet_count": 5,
        "bookmark_count": 12,
        "conversation_id_str": conversation_id or tweet_id,
    }
    if in_reply_to_id:
        legacy["in_reply_to_status_id_str"] = in_reply_to_id
    if in_reply_to_user:
        legacy["in_reply_to_screen_name"] = in_reply_to_user
    if is_retweet:
        legacy["retweeted_status_result"] = {"result": {"rest_id": "99999"}}

    tweet: dict = {
        "__typename": "Tweet",
        "rest_id": tweet_id,
        "core": {"user_results": {"result": user_inner}},
        "views": {"count": "1234"},
        "legacy": legacy,
    }
    if note_text:
        tweet["note_tweet"] = {
            "note_tweet_results": {"result": {"text": note_text}}
        }
    if quoted_node:
        tweet["quoted_status_result"] = {"result": quoted_node}

    if visibility_wrapper:
        return {"__typename": "TweetWithVisibilityResults", "tweet": tweet}
    return tweet


def test_graphql_operation_regex_ignores_rotating_query_ids() -> None:
    urls = [
        "https://x.com/i/api/graphql/AbC123_XyZ/TweetDetail?variables=%7B%7D",
        "https://x.com/i/api/graphql/999_newHash/UserTweets?variables=%7B%7D",
        "https://x.com/i/api/graphql/rotated_id_77/UserTweetsAndReplies",
        "https://api.x.com/graphql/rotated_api_123/TweetDetail?variables=%7B%7D",
        "https://api.x.com/graphql/qDyHTrbT1dyt8_1IdmoTdA/UserOriginalsTimeline?variables=%7B%7D",
        "https://api.x.com/graphql/7rvZszhN_CthstZssnk_-A/UserRepliesTimeline?variables=%7B%7D",
        "https://api.x.com/graphql/abc123/ConversationTimeline?variables=%7B%7D",
    ]
    ops = [GRAPHQL_OP_RE.search(u).group(1) for u in urls]
    assert ops == [
        "TweetDetail",
        "UserTweets",
        "UserTweetsAndReplies",
        "TweetDetail",
        "UserOriginalsTimeline",
        "UserRepliesTimeline",
        "ConversationTimeline",
    ]
    assert GRAPHQL_OP_RE.search("https://x.com/i/api/graphql/abc/HomeTimeline") is None


def test_defensive_unwrap_visibility_note_tweet_quoted_and_tombstone() -> None:
    quoted = _make_tweet_node(
        "1001",
        "quoted_quant",
        "Quoted Quant",
        "Original orderbook queue position formula.",
        use_core_user=False,
        visibility_wrapper=True,
    )
    main = _make_tweet_node(
        "1002",
        "lead_author",
        "Lead Author",
        "Truncated preview...",
        use_core_user=True,
        note_text="Full long-form note_tweet explaining adverse selection & VPIN decay at 50ms.",
        visibility_wrapper=True,
        quoted_node=quoted,
    )
    tombstone = {"__typename": "TweetTombstone", "tombstone": {"text": {"text": "Unavailable"}}}

    assert parse_tweet_node(tombstone) is None
    item = parse_tweet_node(main)
    assert item is not None
    assert item.item_id == "x:1002"
    assert item.author_handle == "lead_author"
    assert item.author_name == "Lead Author"
    assert "Full long-form note_tweet" in item.raw_text
    assert item.quoted_id == "x:1001"
    assert item.quoted_author_handle == "quoted_quant"
    assert "queue position formula" in (item.quoted_text or "")
    assert item.metrics.likes == 42
    assert item.metrics.views == 1234


def test_user_tweets_and_replies_module_binds_parent_context() -> None:
    parent_node = _make_tweet_node(
        "2001",
        "op_researcher",
        "OP",
        "Does Polymarket 5m maker EV survive 200ms latency?",
        conversation_id="2001",
    )
    reply_node = _make_tweet_node(
        "2002",
        "sharp_commenter",
        "Sharp",
        "Only if you cancel stale quotes on Binance UM OFI spikes before adverse selection hits.",
        in_reply_to_id="2001",
        in_reply_to_user="op_researcher",
        conversation_id="2001",
    )

    payload = {
        "data": {
            "user": {
                "result": {
                    "timeline_v2": {
                        "timeline": {
                            "instructions": [
                                {
                                    "entries": [
                                        {
                                            "content": {
                                                "entryType": "TimelineTimelineModule",
                                                "items": [
                                                    {"item": {"itemContent": {"tweet_results": {"result": parent_node}}}},
                                                    {"item": {"itemContent": {"tweet_results": {"result": reply_node}}}},
                                                ],
                                            }
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                }
            }
        }
    }

    parsed = parse_graphql_payload("UserTweetsAndReplies", payload, hop_depth=1)
    by_id = {it.item_id: it for it in parsed}
    assert "x:2002" in by_id
    rep = by_id["x:2002"]
    assert rep.parent_id == "x:2001"
    assert rep.parent_author_handle == "op_researcher"
    assert "Does Polymarket 5m maker EV survive 200ms latency?" == rep.parent_text


@pytest.mark.asyncio
async def test_resolve_cdp_ws_url_falls_back_from_9222_404_to_9223() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "http://127.0.0.1:9222/json/version":
            return httpx.Response(404, text="Not Found")
        if str(req.url) == "http://127.0.0.1:9223/json/version":
            return httpx.Response(
                200,
                json={"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/abc"},
            )
        return httpx.Response(500)

    ws_url = await _resolve_cdp_ws_url(
        "http://127.0.0.1:9222", transport=httpx.MockTransport(handler)
    )
    assert ws_url == "ws://127.0.0.1:9223/devtools/browser/abc"


def test_2026_x_web_schema_and_ssr_tsr_extraction() -> None:
    x_web_node = {
        "__typename": "Tweet",
        "rest_id": "2132324325596541035",
        "core": {
            "user_results": {
                "result": {
                    "rest_id": "777",
                    "core": {"screen_name": "hirohamadareal", "name": "Hiro Hamada"},
                }
            }
        },
        "counts": {
            "bookmark_count": 3,
            "favorite_count": 15,
            "reply_count": 2,
            "retweet_count": 1,
        },
        "details": {
            "created_at_ms": 1797220710000,
            "full_text": "Account &gt;= 10K on Hyperliquid &amp; slippage tests. 🟢📉",
        },
        "legacy": {"conversation_id_str": "2132075499816136989"},
        "reply_to_results": {"rest_id": "2132075499816136989"},
        "reply_to_user_results": {
            "result": {"core": {"screen_name": "bob_systems"}}
        },
        "quoted_tweet_results": {
            "result": {
                "__typename": "Tweet",
                "rest_id": "2133541018066960664",
                "core": {"user_results": {"result": {"core": {"screen_name": "bob_systems", "name": "Bob"}}}},
                "details": {"full_text": "Quoted original backtest"},
            }
        },
        "views": {"count": "202"},
    }

    item = parse_tweet_node(x_web_node)
    assert item is not None
    assert item.item_id == "x:2132324325596541035"
    assert item.raw_text == "Account >= 10K on Hyperliquid & slippage tests. 🟢📉"
    assert item.created_at.startswith("2026-")
    assert item.metrics.likes == 15
    assert item.metrics.bookmarks == 3
    assert item.parent_id == "x:2132075499816136989"
    assert item.parent_author_handle == "bob_systems"
    assert item.quoted_id == "x:2133541018066960664"
    assert item.quoted_text == "Quoted original backtest"

    ssr_payload = {
        "data": {
            "timeline": {
                "instructions": [
                    {
                        "entries": [
                            {
                                "content": {
                                    "itemContent": {
                                        "tweet_results": {"result": x_web_node}
                                    }
                                }
                            }
                        ]
                    }
                ]
            }
        }
    }
    escaped_blob = json.dumps(json.dumps(ssr_payload))
    fake_html = f"<html><body><script>$R['tsr']({escaped_blob})</script></body></html>"
    extracted = extract_ssr_graphql_payloads(fake_html)
    assert len(extracted) == 1
    parsed = parse_graphql_payload("SSR", extracted[0])
    assert len(parsed) == 1
    assert parsed[0].item_id == "x:2132324325596541035"


def test_normalize_x_media_orig_url_preserves_format() -> None:
    assert (
        normalize_x_media_orig_url("https://pbs.twimg.com/media/Abc123.png")
        == "https://pbs.twimg.com/media/Abc123?format=png&name=orig"
    )
    assert (
        normalize_x_media_orig_url("https://pbs.twimg.com/media/Abc123.jpg:large")
        == "https://pbs.twimg.com/media/Abc123?format=jpg&name=orig"
    )
    assert (
        normalize_x_media_orig_url("https://pbs.twimg.com/media/Abc123?format=webp&name=small")
        == "https://pbs.twimg.com/media/Abc123?format=webp&name=orig"
    )
    assert (
        normalize_x_media_orig_url("https://pbs.twimg.com/ext_tw_video_thumb/99/pu/img/vid.jpg")
        == "https://pbs.twimg.com/ext_tw_video_thumb/99/pu/img/vid.jpg"
    )
    assert (
        normalize_x_media_orig_url("https://pbs.twimg.com/ext_tw_video_thumb/99/pu/img/vid?format=jpg&name=small")
        == "https://pbs.twimg.com/ext_tw_video_thumb/99/pu/img/vid?format=jpg&name=orig"
    )
    assert (
        normalize_x_media_orig_url("https://example.com/chart.png")
        == "https://example.com/chart.png"
    )


def test_parse_media_classic_xweb_note_article_quoted_and_parent() -> None:
    quoted = _make_tweet_node("3001", "q_author", "Q", "Quoted chart")
    quoted["legacy"]["extended_entities"] = {
        "media": [
            {
                "id_str": "qm1",
                "type": "photo",
                "media_url_https": "https://pbs.twimg.com/media/QuotedChart.png",
                "ext_alt_text": "Quoted PnL chart",
                "original_info": {"width": 1600, "height": 900},
            }
        ]
    }

    parent_node = _make_tweet_node("3002", "p_author", "P", "Parent tweet with diagram")
    parent_node["details"] = {
        "created_at_ms": 1797220710000,
        "full_text": "Parent tweet with diagram",
        "entities": {
            "media": [
                {
                    "media_key": "pm1",
                    "type": "photo",
                    "media_url_https": "https://pbs.twimg.com/media/ParentDiag?format=jpg&name=small",
                }
            ]
        },
    }

    reply_node = _make_tweet_node(
        "3003",
        "r_author",
        "R",
        "Short teaser",
        in_reply_to_id="3002",
        in_reply_to_user="p_author",
        conversation_id="3002",
        quoted_node=quoted,
    )
    reply_node["legacy"]["extended_entities"] = {
        "media": [
            {
                "id_str": "m1",
                "type": "photo",
                "media_url_https": "https://pbs.twimg.com/media/DirectImg.jpg:large",
                "original_info": {"width": 1200, "height": 800},
            },
            {
                "id_str": "m2",
                "type": "video",
                "media_url_https": "https://pbs.twimg.com/ext_tw_video_thumb/88/pu/img/thumb.jpg",
                "video_info": {
                    "variants": [
                        {"content_type": "video/mp4", "bitrate": 832000, "url": "https://video.twimg.com/low.mp4"},
                        {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://video.twimg.com/high.mp4"},
                    ]
                },
            },
        ]
    }
    reply_node["note_tweet"] = {
        "note_tweet_results": {
            "result": {
                "text": "Long note tweet body",
                "media": {
                    "inline_media": [
                        {
                            "media_id": "nm1",
                            "media_info": {"original_img_url": "https://pbs.twimg.com/media/NoteInline.png"},
                        }
                    ]
                },
            }
        }
    }

    payload = {
        "data": {
            "user": {
                "result": {
                    "timeline_v2": {
                        "timeline": {
                            "instructions": [
                                {
                                    "entries": [
                                        {
                                            "content": {
                                                "entryType": "TimelineTimelineModule",
                                                "items": [
                                                    {"item": {"itemContent": {"tweet_results": {"result": parent_node}}}},
                                                    {"item": {"itemContent": {"tweet_results": {"result": reply_node}}}},
                                                ],
                                            }
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                }
            }
        }
    }

    parsed = parse_graphql_payload("UserTweetsAndReplies", payload, hop_depth=1)
    by_id = {it.item_id: it for it in parsed}
    rep = by_id["x:3003"]
    orig_urls = [m.orig_url for m in rep.media]
    assert "https://pbs.twimg.com/media/DirectImg?format=jpg&name=orig" in orig_urls
    assert "https://pbs.twimg.com/ext_tw_video_thumb/88/pu/img/thumb.jpg" in orig_urls
    assert "https://pbs.twimg.com/media/NoteInline?format=png&name=orig" in orig_urls
    assert "https://pbs.twimg.com/media/QuotedChart?format=png&name=orig" in orig_urls
    assert any(m.from_quoted and m.alt_text == "Quoted PnL chart" for m in rep.media)
    assert rep.metadata["video_urls"] == ["https://video.twimg.com/high.mp4"]
    assert len(rep.parent_media) == 1
    assert rep.parent_media[0].orig_url == "https://pbs.twimg.com/media/ParentDiag?format=jpg&name=orig"

    # X Article extraction
    art_node = _make_tweet_node("3004", "art_author", "Art", "https://t.co/xyz")
    art_node["article"] = {
        "article_results": {
            "result": {
                "title": "Microstructure Deep Dive",
                "content_state": {
                    "blocks": [
                        {"text": "Paragraph one on adverse selection."},
                        {"text": "Paragraph two on queue decay."},
                    ]
                },
                "cover_media": {
                    "media_info": {
                        "original_img_url": "https://pbs.twimg.com/media/ArticleCover.png",
                        "original_img_width": 1920,
                        "original_img_height": 1080,
                    }
                },
                "media_entities": [
                    {
                        "media_id": "am1",
                        "media_info": {
                            "original_img_url": "https://pbs.twimg.com/media/ArticleFig1.webp"
                        },
                    }
                ],
            }
        }
    }
    art_item = parse_tweet_node(art_node)
    assert art_item is not None
    assert art_item.source_type == "x_article"
    assert art_item.title == "Microstructure Deep Dive"
    assert "Paragraph one on adverse selection." in art_item.raw_text
    assert [m.kind for m in art_item.media] == ["article_image", "article_image"]


def test_2026_xweb_ssr_js_escapes_media_entities2_and_split_article_merge() -> None:
    # 1. Standard 2026 x-web tweet with media_entities2 and JS escapes (\x3C, \') inside value:"..."
    blob_photo = {
        "data": {
            "tweet_result_by_rest_id": {
                "rest_id": "4001",
                "result": {
                    "__typename": "Tweet",
                    "rest_id": "4001",
                    "core": {
                        "user_results": {
                            "result": {
                                "rest_id": "u4001",
                                "core": {"screen_name": "quant_img", "name": "Quant Img"},
                            }
                        }
                    },
                    "counts": {"favorite_count": 25, "reply_count": 3, "retweet_count": 1, "bookmark_count": 5},
                    "details": {
                        "created_at_ms": 1797660611000,
                        "full_text": "Live chart <em>check</em> & O'Brien's rule https://t.co/abc",
                    },
                    "media_entities2": [
                        {
                            "type": "photo",
                            "media_url_https": "https://pbs.twimg.com/media/HZ4XFw3bYAAqbZb.jpg",
                            "original_info": {"width": 2072, "height": 1006},
                        }
                    ],
                },
            }
        }
    }
    js_escaped_photo = (
        json.dumps(json.dumps(blob_photo))[1:-1]
        .replace("<", "\\x3C")
        .replace(">", "\\x3E")
        .replace("'", "\\'")
    )

    # 2. Split X Article across two tweet_result_by_rest_id blobs (Blob A: teaser + cover_media_results; Blob B: plain_text + media_entities without inner rest_id)
    art_blob_a = {
        "data": {
            "tweet_result_by_rest_id": {
                "rest_id": "4002",
                "result": {
                    "__typename": "Tweet",
                    "rest_id": "4002",
                    "core": {
                        "user_results": {
                            "result": {
                                "rest_id": "u4002",
                                "core": {"screen_name": "art_writer", "name": "Art Writer"},
                            }
                        }
                    },
                    "counts": {"favorite_count": 88, "reply_count": 12, "retweet_count": 9, "bookmark_count": 40},
                    "details": {"created_at_ms": 1797660611000, "full_text": "Teaser https://t.co/art"},
                    "views": {"count": "9001"},
                    "article": {
                        "article_results": {
                            "result": {
                                "title": "Aleph-TX Rust Engine",
                                "preview_text": "Short preview",
                                "cover_media_results": {
                                    "result": {
                                        "media_info": {
                                            "original_img_url": "https://pbs.twimg.com/media/CoverImg.jpg",
                                            "original_img_width": 1983,
                                            "original_img_height": 793,
                                        }
                                    }
                                },
                            }
                        }
                    },
                },
            }
        }
    }
    art_blob_b = {
        "data": {
            "tweet_result_by_rest_id": {
                "rest_id": "4002",
                "result": {
                    "__typename": "Tweet",
                    "article": {
                        "article_results": {
                            "result": {
                                "title": "Aleph-TX Rust Engine",
                                "plain_text": "Full 5000-char Rust architecture body <with> details.",
                                "media_entities": [
                                    {
                                        "media_id": "am_inline",
                                        "media_info": {
                                            "original_img_url": "https://pbs.twimg.com/media/InlineImg.jpg",
                                            "original_img_width": 1600,
                                            "original_img_height": 1280,
                                        },
                                    }
                                ],
                            }
                        }
                    },
                },
            }
        }
    }
    js_escaped_art_a = json.dumps(json.dumps(art_blob_a))[1:-1]
    js_escaped_art_b = json.dumps(json.dumps(art_blob_b))[1:-1].replace("<", "\\x3C").replace(">", "\\x3E")

    html_doc = (
        f'<html><script>$R[47]={{kind:0,value:"{js_escaped_photo}"}};'
        f'$R[51]={{kind:0,value:"{js_escaped_art_a}"}};'
        f'$R[54]={{kind:0,value:"{js_escaped_art_b}"}};</script></html>'
    )

    payloads = extract_ssr_graphql_payloads(html_doc)
    assert len(payloads) == 3

    from grh.collectors.x_cdp import _merge_intel_item

    merged: dict[str, object] = {}
    for p in payloads:
        for it in parse_graphql_payload("SSR", p):
            if it.item_id not in merged:
                merged[it.item_id] = it
            else:
                _merge_intel_item(merged[it.item_id], it)  # type: ignore[arg-type]

    p_item = merged["x:4001"]  # type: ignore[assignment]
    assert "<em>check</em> & O'Brien's rule" in p_item.raw_text  # type: ignore[attr-defined]
    assert len(p_item.media) == 1  # type: ignore[attr-defined]
    assert p_item.media[0].orig_url == "https://pbs.twimg.com/media/HZ4XFw3bYAAqbZb?format=jpg&name=orig"  # type: ignore[attr-defined]
    assert (p_item.media[0].width, p_item.media[0].height) == (2072, 1006)  # type: ignore[attr-defined]

    a_item = merged["x:4002"]  # type: ignore[assignment]
    assert a_item.source_type == "x_article"  # type: ignore[attr-defined]
    assert a_item.title == "Aleph-TX Rust Engine"  # type: ignore[attr-defined]
    assert a_item.author_handle == "art_writer"  # type: ignore[attr-defined]
    assert a_item.metrics.likes == 88  # type: ignore[attr-defined]
    assert a_item.metrics.views == 9001  # type: ignore[attr-defined]
    assert "Full 5000-char Rust architecture body <with> details." in a_item.raw_text  # type: ignore[attr-defined]
    assert [m.orig_url for m in a_item.media] == [  # type: ignore[attr-defined]
        "https://pbs.twimg.com/media/CoverImg?format=jpg&name=orig",
        "https://pbs.twimg.com/media/InlineImg?format=jpg&name=orig",
    ]


@pytest.mark.asyncio
async def test_intercept_timeline_scrolls_to_bottom_and_tracks_height_growth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import playwright.async_api as pw_async
    from grh.collectors import x_cdp as x_cdp_mod
    from grh.config import AppConfig

    def _timeline_payload(tweet_ids: list[str]) -> dict:
        entries = [
            {
                "content": {
                    "itemContent": {
                        "tweet_results": {
                            "result": _make_tweet_node(
                                tid, "alice_research", "Alice", f"Post {tid} benchmark note"
                            )
                        }
                    }
                }
            }
            for tid in tweet_ids
        ]
        return {"data": {"user": {"result": {"timeline_v2": {"timeline": {"instructions": [{"entries": entries}]}}}}}}

    class FakeRequest:
        resource_type = "xhr"

    class FakeResponse:
        def __init__(self, op_name: str, tweet_ids: list[str]) -> None:
            self.status = 200
            self.url = f"https://api.x.com/graphql/hash123/{op_name}?variables=%7B%7D"
            self.request = FakeRequest()
            self._body = json.dumps(_timeline_payload(tweet_ids))

        async def text(self) -> str:
            return self._body

    class FakePage:
        def __init__(self) -> None:
            self.url = "https://x.com/alice_research"
            self.handlers: dict[str, object] = {}
            self.eval_calls: list[str] = []
            self.scroll_to_count = 0
            self.scroll_height = 5000
            self.closed = False

        def on(self, event: str, cb: object) -> None:
            self.handlers[event] = cb

        def _emit(self, op_name: str, tweet_ids: list[str]) -> None:
            cb = self.handlers.get("response")
            if callable(cb):
                cb(FakeResponse(op_name, tweet_ids))

        async def goto(self, url: str, **_kwargs: object) -> None:
            self.url = url
            self._emit("UserOriginalsTimeline", ["9001", "9002"])

        async def evaluate(self, script: str) -> object:
            self.eval_calls.append(script)
            if script == "document.body.scrollHeight":
                return self.scroll_height
            if script == "window.scrollTo(0, document.body.scrollHeight)":
                self.scroll_to_count += 1
                if self.scroll_to_count == 1:
                    # Height grows before page 2 GraphQL arrives -> should NOT count as stale
                    self.scroll_height = 8500
                elif self.scroll_to_count == 2:
                    self.scroll_height = 12000
                    self._emit("UserOriginalsTimeline", ["9003", "9004"])
            return None

        async def close(self) -> None:
            self.closed = True

    fake_page = FakePage()

    class FakeContext:
        async def new_page(self) -> FakePage:
            return fake_page

    class FakeBrowser:
        contexts = [FakeContext()]

    class FakeChromium:
        async def connect_over_cdp(self, _ws: str) -> FakeBrowser:
            return FakeBrowser()

    class FakePlaywrightCM:
        async def __aenter__(self) -> object:
            return type("PW", (), {"chromium": FakeChromium()})()

        async def __aexit__(self, *_args: object) -> bool:
            return False

    async def _fake_ws(_endpoint: str) -> str:
        return "ws://127.0.0.1:9223/devtools/browser/mock"

    monkeypatch.setattr(x_cdp_mod, "_resolve_cdp_ws_url", _fake_ws)
    monkeypatch.setattr(pw_async, "async_playwright", lambda: FakePlaywrightCM())

    cfg = AppConfig()
    cfg.x_cdp.min_delay_sec = 0.0
    cfg.x_cdp.max_delay_sec = 0.0
    fetcher = x_cdp_mod.PlaywrightXFetcher(cfg)

    items, reqs = await fetcher.fetch_user_tweets("alice_research", max_tweets=50)
    assert [it.item_id for it in items] == ["x:9001", "x:9002", "x:9003", "x:9004"]
    assert reqs == 2
    assert fake_page.closed is True
    assert "window.scrollTo(0, document.body.scrollHeight)" in fake_page.eval_calls
    assert "window.scrollBy(0, -300)" in fake_page.eval_calls
    # 1 (height grew) + 1 (page 2 arrived) + 3 (plateau) = 5 total scrollTo calls
    assert fake_page.scroll_to_count == 5
