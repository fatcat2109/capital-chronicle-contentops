"""Scoped Neo native request/readback adapter used only by the durable coordinator.

No login, browser storage access, selector guessing or publication is performed by preparing
requests. A supported native MCP executor can be supplied by the active Desktop operation;
absence is a definite pre-write block. This is not an alternate publication coordinator.
"""
from __future__ import annotations

import json
import re
from threading import Lock
from hashlib import sha256
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit, unquote


SCHEMA = "contentops.neo_destination_handoff.v1"
LINKEDIN_DESTINATIONS = ("linkedin", "linkedin_company")
LINKEDIN_MEMBER_COMPOSER = "https://www.linkedin.com/feed/"
IDENTITIES = {"substack": "capitalchronicle.substack.com", "substack_notes": "@capitalchronicle", "x": "@Capitalnicle",
              "youtube": "@CapitalChronicleYouTube", "linkedin": "linkedin:jimcc",
              "linkedin_company": "linkedin:company:143198922", "instagram_business": "official.capitalchronicle",
              "telegram": "@CapitalChronicle", "threads": "official.capitalchronicle"}
ROOTS = {"substack": "https://capitalchronicle.substack.com/", "substack_notes": "https://substack.com/@capitalchronicle", "x": "https://x.com/Capitalnicle",
         "youtube": "https://www.youtube.com/@CapitalChronicleYouTube/posts",
         "linkedin": "https://www.linkedin.com/in/jimcc/recent-activity/all/",
          "linkedin_company": "https://www.linkedin.com/company/143198922/admin/page-posts/published/",
          "instagram_business": "https://www.instagram.com/official.capitalchronicle/",
          "telegram": "https://t.me/CapitalChronicle",
          "threads": "https://www.threads.com/@official.capitalchronicle"}
# Ops Product, 5 Nov (privacy): Telegram is read only on the public channel page, never in
# Telegram Web, which is signed in to Jim's personal account (same reasoning as the Gmail rule).
TELEGRAM_PUBLIC_FEED = "https://t.me/s/CapitalChronicle"
TELEGRAM_READ_RULE = ("Read only https://t.me/s/CapitalChronicle, with no sign-in. Never open, snapshot, read "
                      "or screenshot web.telegram.org or any signed-in Telegram view; it is Jim's personal account.")
# Jim's decisions 112/121 and CC-684 reopen X, YouTube Community and both
# LinkedIn accounts. Instagram's browser prohibition remains in force.
# CC-393, Jim decision 109 item 3, read 10 Nov 2026: LinkedIn User Agreement 8.2 prohibits unauthorized
# automated posting; YouTube Terms, Permissions and Restrictions 2, require prior
# written permission for automated access. No such platform permission is held.
# Official API transports remain separate; this map applies to the Neo path only.
# Sources and the remaining routes: docs/publisher/CC-393/platform-rules.json.
NON_API_AUTOMATION_PROHIBITED = {
    "instagram_business": "INSTAGRAM_NON_API_AUTOMATION_PROHIBITED",
}
# R1 P2-3 (Ops Product, 30 Nov 2026): X's rules ban automating actions on its website, and
# Jim posts X by hand. The routes-file entry alone was one hand edit or mis-merged restore
# away from Neo posting on X again, so a Neo post or edit on X is refused here, in code,
# whatever the routes file says, with the routes file's own cause (the daily decision checks
# read that cause as "handed to Jim"). Unlike NON_API_AUTOMATION_PROHIBITED, this does not
# make X a barred browser destination: X stays in the required set, X's official API
# (mention replies) is untouched, and a possibly-sent X copy keeps its readback.
# tests/conftest.py lifts it for the suite (tests never read the live routes file either);
# the bar's own tests set it back from NEO_WRITE_PROHIBITED_DEFAULT.
HAND_POSTED_CAUSE = "JIM_POSTS_BY_HAND_20261123"
NEO_WRITE_PROHIBITED_DEFAULT = MappingProxyType({"x": HAND_POSTED_CAUSE})
NEO_WRITE_PROHIBITED = dict(NEO_WRITE_PROHIBITED_DEFAULT)


# A platform that suspends our account stops that account's routes only (Ops Product, 11 Nov 2026: Substack's
# suspension had halted every platform through KILL_SWITCH). The runtime file maps a destination to its cause,
# for example {"substack": "SUBSTACK_ACCOUNT_SUSPENDED"}; Ops Product removes the entry when the account is back.
SUSPENDED_ROUTES_FILE = Path(r"A:\Capital Chronicle\Runtime\ContentOps\control\suspended_routes.json")
_LIVE_SUSPENDED_ROUTES_FILE = SUSPENDED_ROUTES_FILE
_SUSPENSION_LOCK = Lock()


def suspended_routes():
    import sys
    if SUSPENDED_ROUTES_FILE == _LIVE_SUSPENDED_ROUTES_FILE and "_pytest" in sys.modules:
        return {}  # a test never reads the live control file
    try:
        value = json.loads(SUSPENDED_ROUTES_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise ValueError("SUSPENDED_ROUTES_FILE_INVALID")
    return value


def suspend_route(destination, cause):
    """Decisions 121 and CC-684: persist a platform objection on this destination only."""
    if destination not in {*LINKEDIN_DESTINATIONS, "youtube", "x"}:
        raise ValueError("ARTICLE_ROUTE_REQUIRED")
    from uuid import uuid4
    with _SUSPENSION_LOCK:
        routes = suspended_routes()
        routes[destination] = str(cause)
        SUSPENDED_ROUTES_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = SUSPENDED_ROUTES_FILE.with_name(SUSPENDED_ROUTES_FILE.name + "." + uuid4().hex + ".tmp")
        try:
            temporary.write_text(json.dumps(routes, indent=2) + "\n", encoding="utf-8")
            temporary.replace(SUSPENDED_ROUTES_FILE)
        finally:
            temporary.unlink(missing_ok=True)


def _prohibited_write(destination):
    cause = (NON_API_AUTOMATION_PROHIBITED.get(destination) or NEO_WRITE_PROHIBITED.get(destination)
             or suspended_routes().get(destination))
    if cause is None:
        return None
    return {"status": "FAILED_BEFORE_WRITE", "definite_no_write": True, "reason_code": cause,
            "public_write_performed": False}


from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of, _private

def _canonical(url):
    p = urlsplit(str(url or ""))
    return p.scheme == "https" and p.hostname == IDENTITIES["substack"] and p.path.startswith("/p/") and not p.query and not p.fragment


def _social_canonical(url):
    """Jim's decision 83 (5 Nov): a social copy links only the confirmed Substack post. The
    preview site (fatcat2109.github.io/capital-chronicle-preview) is never a social target until
    Capital Chronicle owns its own domain."""
    return _canonical(url)


def _public_url(destination, url, object_id=None, *, expected_identity=None):
    p = urlsplit(str(url or ""))
    # LinkedIn's company publish receipt includes its exact acting company.
    # Keep that durable receipt URL; no other query or account is admitted.
    company_receipt_query = (destination == "linkedin_company"
        and p.query == "actorCompanyId=143198922")
    if p.scheme != "https" or (p.query and not company_receipt_query) or p.fragment:
        return False
    if destination == "substack":
        return _canonical(url)
    if destination == "substack_notes":
        identity = expected_identity or IDENTITIES[destination]
        match = re.fullmatch(r"/" + re.escape(identity) + r"/note/(c-\d+)/?", p.path, re.I)
        return bool(p.hostname == "substack.com" and match
                    and (not object_id or match[1] == str(object_id)))
    if destination == "x":
        return (p.hostname in {"x.com", "www.x.com"} and re.fullmatch(r"/Capitalnicle/status/\d+", p.path, re.I)
                and (not object_id or p.path.rsplit("/", 1)[-1] == str(object_id)))
    if destination in {"linkedin", "linkedin_company"}:
        match = re.fullmatch(r"/feed/update/(urn:li:(?:activity|share|ugcPost):\d+)/?", unquote(p.path))
        return bool(p.hostname == "www.linkedin.com" and match
            and (not object_id or str(object_id) in {match[1], match[1].rsplit(":", 1)[-1]}))
    if destination == "instagram_business":
        return p.hostname == "www.instagram.com" and bool(re.fullmatch(r"/p/[A-Za-z0-9_-]+/", p.path))
    if destination == "telegram":
        return (p.hostname == "t.me" and bool(re.fullmatch(r"/CapitalChronicle/\d+", p.path))
                and (not object_id or p.path.rsplit("/", 1)[-1] == str(object_id)))
    if destination == "threads":
        return (p.hostname in {"www.threads.com", "www.threads.net"}
                and bool(re.fullmatch(r"/@official\.capitalchronicle/post/[A-Za-z0-9_-]+/?", p.path)))
    return (p.hostname == "www.youtube.com" and p.path.startswith("/post/")
            and (not object_id or p.path.rsplit("/", 1)[-1] == str(object_id)))


def _text(value):
    # Browser rendering removes common Markdown syntax; it does not change the proposition.
    value = re.sub(r"\[([^\]]+)\]\((?:[^()\s]|\([^()]*\))*\)", r"\1", str(value or ""))
    # Substack's smart punctuation changes apostrophe/quote glyphs on the same
    # published copy. Keep numbers, minus signs, words and order exact.
    value = value.translate(str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'}))
    return " ".join(re.sub(r"[#*_`]", "", value).split())


def _substack_rendered_text(value):
    """Compare rendered list/table words while retaining every cell and minus sign."""
    lines = []
    for line in str(value or "").splitlines():
        line = re.sub(r"^[ \t]*[-+][ \t]+", "", line)
        if re.fullmatch(r"[ \t]*\|(?:[ \t]*:?-+:?[ \t]*\|)+[ \t]*", line):
            continue
        if line.strip().startswith("|") and line.strip().endswith("|"):
            line = " ".join(cell.strip() for cell in line.strip()[1:-1].split("|"))
        lines.append(line)
    return _text("\n".join(lines))


def _note_rendered_text(value, canonical, links, public_url):
    """Notes renders the pasted URL as its card and bare host names as links."""
    value = str(value).replace(canonical, "")
    for link in links:
        host = urlsplit(str(link.get("url") or "")).hostname
        label = str(link.get("text") or "").strip()
        if (host and label.casefold() == host.casefold()
                and link.get("public_object_url") == public_url):
            value = re.sub(re.escape(label), host.casefold(), value, flags=re.I)
    return _text(value)


def _bound_link_targets(binding):
    """Exact public record/original links already present in the frozen copy."""
    urls = re.findall(r'https://[^\s<>"\u201c\u201d]+', '\n'.join(binding.get('expected_text_segments') or []))
    return {url for url in urls if _canonical(url) or _public_url('telegram', url)
            or _public_url('substack_notes', url)}


def _note_bound_text(value, binding, links, public_url):
    value = str(value)
    labels = {}
    for text in binding.get('expected_text_segments') or []:
        for prefix, label in (('Original', 'Open original call'), ('Record', 'Open pinned scorecard')):
            for url in re.findall(r'^' + prefix + r': (https://\S+)\s*$', text, re.M):
                if url in _bound_link_targets(binding):
                    labels[url] = label
    for link in links:
        if (link.get('url') in labels and link.get('text') == labels[link['url']]
                and link.get('inline_visible') is True and link.get('public_object_url') == public_url):
            value = value.replace(labels[link['url']], link['url'])
        if (link.get('url') in _bound_link_targets(binding) and link.get('card_visible') is True
                and link.get('public_object_url') == public_url):
            value = value.replace(link['url'], '')
    return _text(value)


def _note_missing_link_reply_text(request, observed):
    """Recognize only CC-603's two-link reply with every other word retained."""
    binding = request.get("content_binding") or {}
    segments = binding.get("expected_text_segments") or []
    if (request.get("destination") != "substack_notes"
            or not re.fullmatch(r"cc603-followup-[a-f0-9]{32}-missing-links", str(request.get("work_item_id") or ""))
            or len(segments) != 1 or binding.get("media_manifest") or not request.get("reply_parent")):
        return False
    expected = segments[0]
    urls = re.findall(r"^(?:Original|Record): (https://\S+)\s*$", expected, re.M)
    if len(urls) != 2 or len(set(urls)) != 2 or set(urls) != _bound_link_targets(binding):
        return False
    actual = str(observed or "")
    for url in urls:
        expected = expected.replace(url, "")
        actual = actual.replace(url, "")
    return _text(actual) == _text(expected)


def _note_incomplete_link_reply(request, result):
    """Exact author, parent and remaining copy establish existence, never success."""
    parent = request.get("reply_parent") or {}
    return bool(request.get("action") == "READBACK"
        and result.get("request_sha256") == request.get("request_sha256")
        and result.get("observed_identity") == request.get("expected_identity")
        and result.get("public_object_id")
        and result.get("public_object_id") != parent.get("public_object_id")
        and (not request.get("public_object_id") or result.get("public_object_id") == request["public_object_id"])
        and (not request.get("public_object_url") or result.get("public_object_url") == request["public_object_url"])
        and _public_url("substack_notes", result.get("public_object_url"), result.get("public_object_id"),
                        expected_identity=request.get("expected_identity"))
        and result.get("observed_reply_parent_id") == parent.get("public_object_id")
        and result.get("observed_reply_parent_url") == parent.get("public_object_url")
        and _note_missing_link_reply_text(request, result.get("observed_text")))


def _x_reader_text(value, links, public_object_url, canonical, *, bound_urls=()):
    text = _text(value)
    substitutions = []
    for link in links:
        displayed = _text(link.get("displayed_text"))
        if (displayed and displayed in text
                and re.fullmatch(r"https://t\.co/[A-Za-z0-9]+", str(link.get("short_url") or ""))
                and link.get("target_verified") is True
                and link.get("public_object_url") == public_object_url
                and ((link.get("target_url") == canonical and _social_canonical(canonical))
                     or link.get("target_url") in bound_urls)):
            marker = '\x00cc-link-'+str(len(substitutions))+'\x00'
            text = text.replace(displayed, marker, 1)
            substitutions.append((marker,_text(link['target_url'])))
    for marker,target in substitutions:
        text = text.replace(marker,target)
    return text


def _x_thread_matches(binding, thread, links, canonical):
    expected = binding["expected_thread_texts"]
    if not thread or len({p.get("public_object_id") for p in thread}) != len(thread):
        return False
    if not all(_public_url("x", p.get("public_object_url"), p.get("public_object_id")) for p in thread):
        return False
    # CC-431: an older frozen request can undercount Unicode characters. A
    # word-boundary reflow retains the entire exact copy; no claim, number or
    # paragraph may disappear or change. Reader metadata around the unchanged
    # root is handled as in the existing post-by-post comparison below.
    observed = [_x_reader_text(p.get("observed_text"), links, p.get("public_object_url"), canonical,
                              bound_urls=_bound_link_targets(binding)) for p in thread]
    if expected and _text(expected[0]) in observed[0]:
        observed[0] = _text(expected[0])
        if _text(" ".join(expected)) == _text(" ".join(observed)):
            return True
    if len(thread) < len(expected):
        return False
    # A partial reply can be completed in the same thread when the platform has
    # no edit control. Extra text must be a complete fragment of approved copy;
    # all full approved posts must still be present in their original order.
    fragments = {_text(part) for text in expected
        for part in re.split(r"\n+|(?<=[.!?])\s+", text)
        if _text(part) and _text(part) != _text(text)}
    index = 0
    for post in thread:
        url, object_id = post.get("public_object_url"), post.get("public_object_id")
        if not _public_url("x", url, object_id):
            return False
        text = _x_reader_text(post.get("observed_text"), links, url, canonical)
        if index < len(expected) and _text(expected[index]) in text:
            index += 1
        elif text not in fragments:
            return False
    return index == len(expected)


def _payload_binding(intent, destination):
    payload = intent.get("native_payload") or intent.get("payload")
    assets = list(intent.get("media_assets") or [])
    artifacts = []
    article = {}
    root = Path(str(intent.get("output_dir") or ""))
    if intent.get("output_dir") and not intent.get("reader_presentation_review"):
        from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import _durable_intent_inputs
        resolved = _durable_intent_inputs(intent)
        article = dict(resolved.get("article") or {})
        if destination == "substack":
            payload = (intent["native_payload"] if intent.get("plan_analysis_page") or intent.get("event_pack") else
                       {"title": article.get("title"), "subtitle": article.get("subtitle"),
                        "body_markdown": article.get("substack_body_markdown")})
        else:
            payload = resolved["payloads"][destination]
        assets = resolved["media_assets"]
        for name in ("run_context_v1.json", "delivery_media_manifest_v1.json"):
            path = root / name
            if path.is_file():
                artifacts.append({"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest()})
    texts = []
    thread_texts = []
    posts = []
    if isinstance(payload, str):
        texts = [payload] if payload else []
    elif isinstance(payload, dict):
        posts = list(payload.get("posts") or [])
        texts = [str(payload[k]) for k in ("title", "subtitle", "body_markdown", "text") if payload.get(k)]
        for post in posts:
            text = post.get("text") if isinstance(post, dict) else post
            if text:
                texts.append(str(text))
                thread_texts.append(str(text))
    if destination != "substack" and isinstance(payload, dict) and (
            "media_asset_ids" in payload or any(isinstance(p, dict) and "media_asset_ids" in p for p in posts)):
        media_ids = set(payload.get("media_asset_ids") or [])
        media_ids.update(a for post in posts if isinstance(post, dict) for a in post.get("media_asset_ids") or [])
        assets = [a for a in assets if a.get("asset_id") in media_ids]
        if destination == "x" and intent.get("plan_status_post") and payload.get("alt_text"):
            assets = [{**asset, "alt_text": payload["alt_text"]} for asset in assets]
    if destination == "substack":
        # Retained delivery assets are not all canonical article images. Honour
        # the editor's existing exclusions before freezing the browser binding.
        assets = [a for a in assets if a.get("article_inclusion") is not False
                  and a.get("canonical_article_media") is not False]
    media = [{k: a[k] for k in ("asset_id", "path", "sha256", "rights", "rights_status", "caption", "alt_text",
              "attribution", "license_url", "source_page_url", "changes_description", "article_section",
              "canonical_article_section_association", "placement_after", "modality", "public_delivery_sha256",
              "verified_public_delivery_url", "plan_chart_fallback") if k in a}
             for a in assets if isinstance(a, dict)]
    if destination == "substack":
        # 4 Nov SEC post: the image went above the first paragraph with no caption
        # or alt text, because the request carried neither the reviewed section
        # nor the caption. The editorial decision's placement is bound here.
        placements = {str(c.get("asset_id")): c.get("placement_after")
                      for c in ((article.get("visual_editorial_decision") or {}).get("charts") or [])
                      if isinstance(c, dict) and c.get("placement_after")}
        for row in media:
            if not row.get("placement_after") and placements.get(str(row.get("asset_id"))):
                row["placement_after"] = placements[str(row["asset_id"])]
    binding = {"expected_text_segments": texts, "expected_thread_texts": thread_texts, "thread_post_count": len(posts),
               "media_manifest": media, "artifact_manifest": artifacts}
    if destination == "substack_notes" and isinstance(payload, dict) and payload.get("link_card_url"):
        binding["expected_link_card_url"] = payload["link_card_url"]
    if destination == "substack" and article.get("frozen_public_record"):
        from live_contentops.event_public_record_v1 import attachments_for_article
        binding["event_public_record"] = {"article_type": article.get("article_type"),
                                         **({"event_pack_stage": article["event_pack_stage"]} if article.get("event_pack_stage") else {}),
                                         "frozen_public_record": article["frozen_public_record"]}
        attachments = attachments_for_article(article, media_dir=root / "media" / "public-record")
        if attachments:
            binding["attachment_manifest"] = attachments
    if intent.get("reader_presentation_review"):
        binding["excluded_text_segments"] = intent["removed_reader_text"]
    return payload, binding


class NeoDestinationHandoff:
    """Coordinator-injected adapter. Every actual write requires exact authorization."""

    def __init__(self, *, native_executor=None, store=None):
        self.native_executor = native_executor
        self.store = store

    def _linkedin_media_roots(self, intent):
        root = Path(intent["output_dir"]).resolve()
        roots = [root]
        # Native handoff plans point to a sealed revision directory. The same
        # article's reviewed chart stays under the registered editorial root.
        store = self.store or getattr(self.native_executor, "store", None)
        if store is not None and (root.name == "reviewed-handoff" or root.parent.name == "reviewed-handoff"):
            from .capital_chronicle_latest_report_consumer_v1 import sha256_of
            from .native_manual_candidate_v1 import manual_output_root
            run_id = intent["work_item_id"]
            row = store.get_outbox_message("native-operation-binding-" + sha256_of(run_id))
            binding = json.loads(row["payload"]) if row else {}
            if binding.get("run_id") == run_id and binding.get("output_dir"):
                item = manual_output_root(store, binding).resolve()
                if item / "reviewed-handoff" in (root, root.parent):
                    roots.append(item)
        return tuple(base / folder for base in roots for folder in ("media", "media_assets"))

    def _readback_identity(self, destination, intent, public_object_url):
        """Keep an issued Note's author; a new account's empty feed proves no absence."""
        if destination != "substack_notes":
            return IDENTITIES[destination]
        allowed = {IDENTITIES[destination], "@deancapitalchronicle"}
        for identity in allowed:
            if public_object_url and _public_url(destination, public_object_url, expected_identity=identity):
                return identity
        store = self.store or getattr(self.native_executor, "store", None)
        identities = set()
        if store is not None:
            with store.get_read_only_connection() as conn:
                rows = conn.execute("SELECT payload FROM outbox_messages WHERE work_item_id=? AND destination=?",
                    (intent["work_item_id"], "internal:native-neo-tool")).fetchall()
            for row in rows:
                packet = json.loads(row[0])
                request = packet.get("request", {})
                if (request.get("action") == "PUBLISH" and request.get("destination") == destination
                        and request.get("intent_sha256") == sha256_of(intent)):
                    def saved(kind):
                        key = "native-neo-" + sha256_of([packet.get("operation_id"), request.get("request_sha256"), kind])
                        return store.get_outbox_message(key)
                    if not saved("started"):
                        continue  # An issued request is not an attempted write.
                    response = saved("response")
                    result = (json.loads(response["payload"]).get("result") or {}) if response else {}
                    if (result.get("status") == "FAILED_BEFORE_WRITE" and result.get("definite_no_write") is True
                            and result.get("public_write_performed") is False
                            and not (result.get("native_tool_observation") or {}).get("dispatched_at_utc")):
                        continue
                    identities.add(request["expected_identity"])
        if len(identities) > 1 or identities - allowed:
            raise ValueError("SUBSTACK_NOTE_ORIGINAL_AUTHOR_AMBIGUOUS")
        return next(iter(identities), IDENTITIES[destination])

    def _absence_dispatch_clock(self, intent, destination):
        """Absence must follow the latest write attempt, including a bounded API retry."""
        from live_contentops.publication_coordinator_v1 import DurablePublicationCoordinator
        store = self.store or getattr(self.native_executor, "store", None)
        if store is None:
            return {}, None
        ids = DurablePublicationCoordinator._ids(intent["work_item_id"], intent["plan_hash"], destination)
        dispatch = store.get_platform_dispatch(ids["dispatch_id"]) or {}
        try:
            latest = datetime.fromisoformat(dispatch["dispatched_at"].replace("Z", "+00:00"))
            prefix = "incident_dispatch_outcome_" + sha256(ids["dispatch_id"].encode()).hexdigest()[:24] + "_%"
            with store.get_read_only_connection() as conn:
                rows = conn.execute("SELECT description FROM incidents WHERE incident_id LIKE ?", (prefix,)).fetchall()
                retry = conn.execute("SELECT created_at FROM incidents WHERE incident_id=?",
                    (DurablePublicationCoordinator._retry_incident_id(ids["dispatch_id"]),)).fetchone()
            if retry:
                latest = max(latest, datetime.fromisoformat(retry["created_at"].replace("Z", "+00:00")))
            for row in rows:
                outcome = json.loads(row[0])
                if outcome.get("dispatch_id") == ids["dispatch_id"]:
                    attempted = datetime.fromisoformat(outcome["attempt_started_at_utc"].replace("Z", "+00:00"))
                    latest = max(latest, attempted)
            with store.get_read_only_connection() as conn:
                packets = conn.execute("SELECT payload FROM outbox_messages WHERE work_item_id=? AND destination=?",
                    (intent["work_item_id"], "internal:native-neo-tool")).fetchall()
            for row in packets:
                packet = json.loads(row[0])
                request = packet.get("request", {})
                if (request.get("action") != "PUBLISH" or request.get("destination") != destination
                        or request.get("dispatch_attempt_identity") != ids["dispatch_id"]):
                    continue
                key = "native-neo-" + sha256_of([packet.get("operation_id"), request.get("request_sha256"), "started"])
                claim = store.get_outbox_message(key)
                if claim:
                    begun = json.loads(claim["payload"])["begun_at_utc"]
                    latest = max(latest, datetime.fromisoformat(begun.replace("Z", "+00:00")))
            return dispatch, latest.isoformat()
        except (KeyError, ValueError, TypeError):
            return dispatch, None

    def request(self, *, destination, action, intent, authorization_context=None,
                public_object_id=None, public_object_url=None):
        from live_contentops.destination_transport_registry_v1 import barred_browser_destinations
        if destination in barred_browser_destinations() and action == "READBACK":
            raise ValueError(barred_browser_destinations()[destination])
        if action in {"PUBLISH", "EDIT_EXISTING"}:
            refused = _prohibited_write(destination)
            if refused is not None:
                raise ValueError(refused["reason_code"])
        if destination not in IDENTITIES or action not in {"PUBLISH", "READBACK", "EDIT_EXISTING"}:
            raise ValueError("NEO_DESTINATION_ACTION_UNSUPPORTED")
        if destination in {"telegram", "threads"} and action != "READBACK":
            raise ValueError("SOCIAL_NEO_READBACK_ONLY_API_WRITES_UNCHANGED")
        if destination == "instagram_business" and action == "PUBLISH":
            raise ValueError("INSTAGRAM_ROUTINE_API_TRANSPORT_UNCHANGED")
        if _private(intent):
            raise ValueError("PRIVATE_NEO_INTENT_EXCLUDED")
        auth = dict(authorization_context or {})
        if action in {"PUBLISH", "EDIT_EXISTING"}:
            if (auth.get("schema_version") != "contentops.canonical_machine_authorization.v1"
                    or auth.get("operating_mode") != "AUTONOMOUS_DEFAULT"
                    or auth.get("destination") != destination or not auth.get("dispatch_attempt_identity")
                    or auth.get("work_item_id") != intent.get("work_item_id")
                    or auth.get("payload_hash") != intent.get("destination_plan", {}).get("payload_hash")):
                raise ValueError("SOLE_COORDINATOR_AUTHORIZATION_REQUIRED")
            valid_canonical = (_social_canonical(intent.get("canonical_url"))
                if intent.get("distribution_policy") == "SITE_FIRST_V1" else _canonical(intent.get("canonical_url")))
            if destination != "substack" and not valid_canonical and not (
                    (intent.get("plan_status_post") or intent.get("heavy_news_quote")) and not intent.get("canonical_url")):
                raise ValueError("RECONCILED_CANONICAL_URL_REQUIRED")
            if intent.get("heavy_news_quote"):
                from .sourced_replies_v1 import validate_intent
                if destination != "x" or self.store is None:
                    raise ValueError("CC467_X_QUOTE_STORE_REQUIRED")
                validate_intent(self.store, intent)
            from live_contentops.preview_link_guard_v1 import REASON, find_forbidden_link, posted_values
            if find_forbidden_link(*posted_values(intent)):
                raise ValueError(REASON)
        if action == "EDIT_EXISTING" and (not (intent.get("reader_presentation_review")
                or (destination in {"substack", "substack_notes"} and intent.get("approved_presentation_restore")))
                or not public_object_id or not _public_url(destination, public_object_url, public_object_id)
                or auth.get("action") != "EDIT_EXISTING"):
            raise ValueError("NEO_EXACT_REVIEWED_EXISTING_OBJECT_REQUIRED")
        native_payload, content_binding = _payload_binding(intent, destination)
        if action == "PUBLISH" and destination in LINKEDIN_DESTINATIONS and intent.get("cc684_linkedin"):
            url = intent.get("canonical_url")
            if not _canonical(url) or not any(url in segment for segment in content_binding["expected_text_segments"]):
                raise ValueError("CC684_LINKEDIN_SUBSTACK_LINK_REQUIRED")
            media = content_binding["media_manifest"]
            if not media or not all(a.get("modality") == "tradingview_chart_snapshot"
                    or (intent.get("plan_status_post") and a.get("modality") == "plan_fact_card"
                        and a.get("plan_chart_fallback")) for a in media):
                raise ValueError("CC684_LINKEDIN_TRADINGVIEW_CHART_REQUIRED")
            media_dirs = self._linkedin_media_roots(intent)
            if not all(a.get("path") and any(Path(a["path"]).resolve().is_relative_to(folder)
                       for folder in media_dirs) for a in media):
                raise ValueError("CC684_LINKEDIN_CHART_OUTSIDE_ITEM_MEDIA_FOLDER")
        if action in {"PUBLISH", "EDIT_EXISTING"}:
            # Decision 83: the bound copy itself (Substack's body included) names no preview host.
            from live_contentops.preview_link_guard_v1 import REASON, find_forbidden_link
            if find_forbidden_link(native_payload):
                raise ValueError(REASON)
            from live_contentops.public_time_v1 import require_public_time, public_media_text
            require_public_time(*posted_values(intent), native_payload, public_media_text(intent.get("media_assets")),
                                public_media_text(content_binding.get("media_manifest")))
        telegram_rule = ({"telegram_read_rule": TELEGRAM_READ_RULE} if destination == "telegram" else {})
        identity = (self._readback_identity(destination, intent, public_object_url)
                    if action == "READBACK" else IDENTITIES[destination])
        entry_url = ROOTS[destination]
        if destination == "substack_notes":
            entry_url = "https://substack.com/" + identity
        elif destination == "linkedin" and action == "PUBLISH" and intent.get("cc684_linkedin"):
            entry_url = LINKEDIN_MEMBER_COMPOSER
        value = {"schema_version": SCHEMA, "destination": destination, "action": action,
            "expected_identity": identity,
            "entry_url": TELEGRAM_PUBLIC_FEED if destination == "telegram" else entry_url,
            "intent_sha256": sha256_of(intent), "work_item_id": intent.get("work_item_id"),
            "package_identity": intent.get("package_identity"),
            "payload_hash": intent.get("destination_plan", {}).get("payload_hash"),
            "dispatch_attempt_identity": auth.get("dispatch_attempt_identity"),
            "canonical_url": intent.get("canonical_url"),
            "public_object_id": public_object_id, "public_object_url": public_object_url,
            **telegram_rule,
            "native_payload": native_payload, "payload": intent.get("payload"),
            "content_binding": content_binding,
            "surface": intent.get("destination_plan", {}).get("surface") or {
                "substack": "SUBSTACK_ARTICLE", "x": "X_THREAD" if content_binding["thread_post_count"] > 1 else "X_POST",
                "substack_notes": "SUBSTACK_NOTE",
                "linkedin": "LINKEDIN_POST", "linkedin_company": "LINKEDIN_COMPANY_POST",
                 "instagram_business": "INSTAGRAM_BUSINESS_POST",
                "telegram": "TELEGRAM_CHANNEL_POST", "threads": "THREADS_POST",
                "youtube": "YOUTUBE_COMMUNITY_POST"}[destination],
            "steps": ["name_session; list tabs, open a task-owned tab",
                "snapshot; verify current signed-in publishing identity exactly; login is an owner action",
                "bind exact approved payload/media and reconciled canonical URL; use snapshot refs only",
                 "PUBLISH or EDIT_EXISTING only under this sole-coordinator authorization; READBACK never submits or retries",
                "read back stable public object ID, exact public URL, identity and content; preserve ambiguity"],
            "substack_media_readback": "Return public_image_urls observed on the exact canonical page; the existing media owner verifies original bytes before derivative delivery.",
            "forbidden": ["login", "reauthorize", "account_switch", "cookies", "storage", "blind_retry", "bulk_x_ingestion"]}
        if destination == "telegram":
            # No signed-in view at all: the public channel page is the only Telegram surface.
            value["steps"][1] = "read " + TELEGRAM_PUBLIC_FEED + " with no sign-in; match the channel name @CapitalChronicle"
            value["forbidden"] = value["forbidden"] + ["web.telegram.org", "signed_in_telegram_view"]
        if intent.get("heavy_news_quote"):
            from .sourced_replies_v1 import validate_intent
            validate_intent(self.store, intent)
            value["quote_parent"] = intent["quote_parent"]
            value["surface"] = "X_POST"
            value["steps"].insert(3, "Quote the exact visible quote_parent source through its Quote composer; "
                "attach the bound chart. Recheck its deadline before the single Post click. Read back the "
                "quoted source id and URL inside our exact own-account post, never infer a quote from a text link.")
        from .plan_call_cards_v1 import LATE_CHART_PART
        chart_reply = bool(intent.get("plan_status_post") and intent.get("plan_status_part") == LATE_CHART_PART)
        if (destination == "substack_notes" or destination == "x" and (intent.get("plan_analysis_link") or chart_reply)) \
                and isinstance(native_payload, Mapping) and native_payload.get("reply_to_id"):
            parent_id, parent_url = native_payload["reply_to_id"], native_payload.get("reply_to_url")
            if not _public_url(destination, parent_url, parent_id,
                    expected_identity=identity if action == "READBACK" else None):
                raise ValueError("X_REPLY_PARENT_URL_INVALID" if destination == "x" else "SUBSTACK_NOTE_REPLY_PARENT_URL_INVALID")
            value["entry_url"] = parent_url
            value["reply_parent"] = {"public_object_id": parent_id, "public_object_url": parent_url}
            value["steps"].insert(3, (
                "Open the exact reply_parent call card and use its reply composer. The first post replies to that "
                "card, and later posts continue that reply thread. Return observed_reply_parent_id and "
                "observed_reply_parent_url from the first reply's visible parent; READBACK verifies both."
                if destination == "x" else
                "Open the exact reply_parent note and use its reply composer. Never create a top-level note for "
                "this request. If the reply composer cannot attach the bound card image, return a definite "
                "no-write with SUBSTACK_NOTE_REPLY_IMAGE_UNSUPPORTED. Return observed_reply_parent_id and "
                "observed_reply_parent_url from the published reply's visible parent; READBACK verifies both."))
        if destination == "linkedin" and auth.get("linkedin_api_prewrite_failure"):
            value["linkedin_api_prewrite_failure"] = auth["linkedin_api_prewrite_failure"]
        if content_binding.get("expected_link_card_url"):
            value["steps"].append(
                "Keep the canonical URL as a visible link card on this exact Note. Return observed_link_cards "
                "with url, card_visible=true and this Note's public_object_url from actual readback. "
                "Plain text containing the URL does not prove the card is present.")
        if destination == "substack" and action in {"PUBLISH", "EDIT_EXISTING"} and content_binding["media_manifest"]:
            value["substack_media_placement"] = (
                "Place each media_manifest image in the body where its placement_after names: after the "
                "paragraphs under the heading with that text ('introduction' or 'lead' means after the first "
                "paragraph). Never put an image above the first paragraph unless placement_after says so. Set "
                "its alt text to alt_text and its caption to caption (with the credit when attribution is "
                "present). Return public_alt_text_present and public_caption_present for each image.")
            value["steps"].insert(3, value["substack_media_placement"])
        if content_binding.get("attachment_manifest"):
            value["steps"].append(
                "Upload attachment_manifest files as downloadable files through BrowserOS Neo's upload tool or "
                "file-chooser interception, from this article's media folder. Never open a native file dialog. "
                "Preserve exact bytes. If unsupported, report ATTACHMENT_UPLOAD_UNSUPPORTED without publishing. "
                "Read back each public download, recording observed_attachments with sha256, bytes, url, "
                "download_verified=true and the exact parent public_object_url. A filename alone proves nothing.")
        if action == "READBACK":
            # An earlier failed observation stays immutable. A corrected readback
            # contract receives a new read-only identity, never a new write.
            value["reader_text_normalization"] = ("DIGEST_EDITOR_SUBTITLE_CAPTION_V2" if intent.get("daily_digest")
                                                   else "MARKDOWN_WHITESPACE_SMART_QUOTES_V1")
            if destination in LINKEDIN_DESTINATIONS and content_binding.get("media_manifest"):
                value["reader_media_normalization"] = "LINKEDIN_DECLARED_SRCSET_FULL_RES_V1"
            # A failed observation is immutable, but the same native turn may
            # obtain the later readback required after the ten-minute interval.
            clock = getattr(self.native_executor, "clock", None)
            now = clock() if callable(clock) else datetime.now(timezone.utc)
            value["observation_epoch"] = int(now.timestamp()) // 600
            if not public_object_id and not public_object_url:
                _, latest_attempt = self._absence_dispatch_clock(intent, destination)
                if latest_attempt:
                    # A retry in the same epoch needs a fresh observation; the old
                    # immutable return cannot establish absence after that retry.
                    value["latest_dispatch_attempt_at_utc"] = latest_attempt
                    if (destination == "x" and intent.get("plan_status_post") == intent.get("work_item_id")
                            and intent.get("plan_status_post") and not value.get("reply_parent")
                            and value.get("entry_url") == ROOTS["x"]):
                        value["plan_status_root_readback"] = True
                    from .publication_coordinator_v1 import _is_plan_copy
                    if _is_plan_copy(intent):
                        if destination in {"x", "substack_notes"} and value.get("reply_parent"):
                            value["public_plan_feed_url"] = value["reply_parent"]["public_object_url"]
                        elif destination == "x":
                            value["public_plan_feed_url"] = (
                                "https://syndication.twitter.com/srv/timeline-profile/screen-name/" + identity.lstrip("@"))
                        elif destination == "substack_notes":
                            value["public_plan_feed_url"] = entry_url + "/notes"
                        if value.get("public_plan_feed_url"):
                            value["steps"][1] = (
                                "Read the bound public_plan_feed_url and the exact permalink of a match. "
                                "Only a complete, dated feed spanning the attempt can prove absence.")
            invocation = getattr(self.native_executor, "native_invocation_id", None)
            if invocation:
                value["native_invocation_id"] = invocation
        mode = intent.get("destination_plan", {}).get("substack_delivery_mode")
        if destination == "substack" and mode and action == "PUBLISH":
            from live_contentops.substack_daily_digest_v1 import delivery_policy
            value["substack_delivery_policy"] = delivery_policy(mode)
        if destination == "substack" and intent.get("daily_digest") and action == "READBACK":
            value["digest_email_readback"] = {
                "instruction": "Read this exact post's publisher dashboard delivery status; return email_delivery_confirmed=true only for an observed sent email, with email_delivery_evidence_ref. Never read a mailbox. A public page alone does not prove email delivery.",
                "observation_hour": int(datetime.now(timezone.utc).timestamp()) // 3600,
            }
        if destination == "substack" and action == "READBACK" and intent.get("published_content_export"):
            value["publication_clock_readback"] = (
                "Return published_at_utc from the exact post's time datetime or post_date; "
                "preserve the original timestamp with a UTC offset. Never substitute a dispatch, "
                "event, retrieval, scheduled or current clock."
            )
        if destination == "substack" and action == "READBACK" and intent.get("pending_owner_screen"):
            value["pending_owner_screen"] = intent["pending_owner_screen"]
            value["owner_readback_invocation"] = intent.get("owner_readback_invocation")
            value["steps"] = ["Inspect only the same retained code tab. Never reload, navigate, type, read a mailbox or enter a code. If still on the code screen, report unverified and continue other destinations in other task tabs without waiting. Continue exact Substack readback only after this tab reaches /publish/posts/detail/.../share-center."]
            if value["pending_owner_screen"].get("cancel_on_or_after_utc"):
                value["steps"] = ["Inspect only the bound tab for the exact share-center or Check your email dialog. "
                    "Continue exact readback if the share-center is already present. At or after cancel_on_or_after_utc, "
                    "dismiss the matching code dialog using its own Cancel control on the exact draft. "
                    "Return PLAN_ANALYSIS_EXPIRED_CODE_DRAFT_CLOSED and cancelled_owner_screen equal to "
                    "pending_owner_screen only if the same exact draft editor remains and the dialog is gone. "
                    "Leave the tab open and never navigate it, enter a code or open a mailbox."]
        if destination == "substack" and action == "READBACK":
            from live_contentops.substack_draft_inventory_v1 import readback_scope, store_draft_ids
            exact_ids = ({str(public_object_id)} if str(public_object_id or "").isdigit()
                         and _public_url(destination, public_object_url, public_object_id) else None)
            if value.get("pending_owner_screen"):
                exact_ids = {value["pending_owner_screen"]["draft_id"]}
            # An exact confirmed object needs only its own fallback identity.
            # Scanning every retained native request held CC-536's readback for
            # minutes before a browser request could be issued.
            value["draft_readback_scope"] = readback_scope(exact_ids if exact_ids is not None
                else store_draft_ids(self.store) if self.store else set())
            value["steps"].append(value["draft_readback_scope"]["instructions"])
        if destination == "linkedin" and action == "READBACK" and not public_object_id:
            value["owner_absence_context"] = intent.get("owner_absence_context")
        if intent.get("reader_presentation_review"):
            value["reader_presentation_review"] = intent["reader_presentation_review"]
        if intent.get("approved_presentation_restore"):
            value["approved_presentation_restore"] = intent["approved_presentation_restore"]
        if action == "READBACK":
            resumed = getattr(self.native_executor, "readback_request_invocations", {})
            identity = sha256_of({k: v for k, v in value.items() if k != "native_invocation_id"})
            if identity in resumed:
                if resumed[identity] is None:
                    value.pop("native_invocation_id", None)
                else:
                    value["native_invocation_id"] = resumed[identity]
            fresh_readback = getattr(self.native_executor, "fresh_readback_request", None)
            if callable(fresh_readback):
                previous = fresh_readback(value)
                if previous:
                    return previous
        if action in {"PUBLISH", "EDIT_EXISTING"}:
            fresh_publish = getattr(self.native_executor, "fresh_publish_request", None)
            if callable(fresh_publish):
                value = fresh_publish(value) or value
        value["request_sha256"] = sha256_of(value)
        return value

    def _prohibited_or_prior(self, destination, action, intent, authorization_context):
        refused = _prohibited_write(destination)
        executor = self.native_executor
        if refused is None or not getattr(executor, "native_neo_protocol", False):
            return refused
        # A platform policy change cannot turn an already-attempted action into
        # proof that nothing was written. Consume its saved return or recover.
        attempt = (authorization_context or {}).get("dispatch_attempt_identity")
        if attempt:
            for row in executor.store.list_outbox_messages(destination="internal:native-neo-tool",
                    work_item_id=intent.get("work_item_id")):
                packet = json.loads(row["payload"])
                request = packet.get("request") or {}
                if (request.get("destination") == destination and request.get("action") == action
                        and request.get("dispatch_attempt_identity") == attempt):
                    key = request["request_sha256"]
                    response = executor._get(key, "response")
                    if response:
                        return dict(response["result"])
                    if executor._get(key, "started"):
                        return {"status": "UNKNOWN_WRITE", "reason_code": "NATIVE_NEO_CLAIMED_ACTION_WITHOUT_RETURN",
                                "retry_permitted": False}
        return refused

    def publish(self, *, destination, intent, authorization_context):
        refused = self._prohibited_or_prior(destination, "PUBLISH", intent, authorization_context)
        if refused is not None:
            return refused
        try:
            request = self.request(destination=destination, action="PUBLISH", intent=intent,
                                    authorization_context=authorization_context)
        except ValueError as exc:
            # Local payload compilation precedes the native executor. It cannot
            # have clicked a public write; record its real pre-write failure.
            return {"status": "FAILED_BEFORE_WRITE", "definite_no_write": True,
                "public_write_performed": False, "reason_code": str(exc),
                "observed_identity": IDENTITIES[destination]}
        if self.native_executor is None:
            return {"status": "FAILED_BEFORE_WRITE", "definite_no_write": True,
                    "reason_code": "NEO_NATIVE_EXECUTOR_NOT_BOUND", "request": request,
                    "public_write_performed": False}
        result = dict(self.native_executor(request))
        if (result.get("request_sha256") == request["request_sha256"]
                and result.get("native_tool_return_sha256")
                and result.get("status") == "FAILED_BEFORE_WRITE"
                and result.get("stage") == "BEFORE_PUBLISH_CLICK"
                and result.get("definite_no_write") is True and result.get("public_write_performed") is False
                and not result.get("public_object_id") and not result.get("public_object_url")
                and not (result.get("native_tool_observation") or {}).get("dispatched_at_utc")):
            # No click needs no signed-in identity. Preserve the observed local
            # refusal instead of turning a missing identity into UNKNOWN_WRITE.
            return result
        if (result.get("request_sha256") == request["request_sha256"] and result.get("composed_identity") is not None
                and result.get("definite_no_write") is True and str(result.get("status")) == "FAILED_BEFORE_WRITE"
                and result.get("public_write_performed") is False
                and not (result.get("native_tool_observation") or {}).get("dispatched_at_utc")):
            # CC-283: the composed run stopped before the publish click (for example an account
            # mismatch); a definite no-write that releases the claim for a retry.
            return result
        quote = request.get("quote_parent")
        if ((quote or intent.get("plan_status_post")) and result.get("request_sha256") == request["request_sha256"]
                and result.get("status") == "UNKNOWN_WRITE" and result.get("reason_code")
                and not result.get("public_object_id") and not result.get("public_object_url")):
            # The exact action remains readback-only. Keep the endpoint's first
            # cause even if the interrupted return cannot prove account identity.
            return {**result, "retry_permitted": False}
        if (result.get("request_sha256") != request["request_sha256"]
                or result.get("observed_identity") != IDENTITIES[destination]):
            return {"status": "UNKNOWN_WRITE", "reason_code": "NEO_RETURN_BINDING_OR_IDENTITY_MISMATCH"}
        parent = request.get("reply_parent")
        if quote and (result.get("observed_quote_parent_id") != quote["public_object_id"]
                      or result.get("observed_quote_parent_url") != quote["public_object_url"]):
            return {**result, "status": "UNKNOWN_WRITE", "reason_code": "X_QUOTE_PARENT_UNVERIFIED",
                    "retry_permitted": False}
        if parent and (result.get("observed_reply_parent_id") != parent["public_object_id"]
                       or result.get("observed_reply_parent_url") != parent["public_object_url"]):
            return {**result, "status": "UNKNOWN_WRITE", "reason_code": (
                    "X_REPLY_PARENT_UNVERIFIED" if destination == "x" else "SUBSTACK_NOTE_REPLY_PARENT_UNVERIFIED"),
                    "retry_permitted": False}
        policy = request.get("substack_delivery_policy")
        if policy and str(result.get("status", "")).upper() in {"SUCCESS", "PUBLISHED", "DISPATCH_CONFIRMED"}:
            observed = result.get("delivery_observation") or {}
            if (observed.get("email_send_enabled") is not policy["email_send_enabled"]
                    or observed.get("web_publish_enabled") is not True
                    or not observed.get("evidence_ref")):
                return {**result, "status": "UNKNOWN_WRITE",
                        "reason_code": "SUBSTACK_DELIVERY_MODE_NOT_VERIFIED", "retry_permitted": False}
        # Identity/readback ambiguity is left to the sole coordinator. Never retry here.
        return result

    def amend_existing(self, *, destination, intent, public_object_id, public_object_url, authorization_context):
        refused = self._prohibited_or_prior(destination, "EDIT_EXISTING", intent, authorization_context)
        if refused is not None:
            return refused
        request = self.request(destination=destination, action="EDIT_EXISTING", intent=intent,
            public_object_id=public_object_id, public_object_url=public_object_url,
            authorization_context=authorization_context)
        if self.native_executor is None:
            return {"status": "FAILED_BEFORE_WRITE", "definite_no_write": True, "request": request}
        result = dict(self.native_executor(request))
        if (result.get("request_sha256") != request["request_sha256"]
                or result.get("observed_identity") != IDENTITIES[destination]
                or result.get("public_object_id") != public_object_id
                or result.get("public_object_url") != public_object_url):
            return {"status": "UNKNOWN_EDIT", "retry_permitted": False}
        return result

    def readback(self, *, destination, intent, public_object_id, public_object_url):
        from live_contentops.destination_transport_registry_v1 import barred_browser_destinations
        if destination in barred_browser_destinations():
            return {"status": "SKIPPED", "verified": False, "write_absent": False,
                "reason_code": barred_browser_destinations()[destination]}
        request = self.request(destination=destination, action="READBACK", intent=intent,
            public_object_id=public_object_id, public_object_url=public_object_url)
        if destination == "substack":
            from live_contentops.substack_draft_inventory_v1 import draft_id_from_url
            draft_id = draft_id_from_url(public_object_url)
            if draft_id and draft_id not in request["draft_readback_scope"]["referenced_draft_ids"]:
                return {"status": "SKIPPED", "verified": False, "write_absent": False,
                        "reason_code": "UNREFERENCED_SUBSTACK_DRAFT_IGNORED", "request": request}
        if self.native_executor is None:
            return {"status": "BLOCKED", "verified": False, "request": request,
                    "reason_code": "NEO_NATIVE_READBACK_EXECUTOR_NOT_BOUND"}
        result = dict(self.native_executor(request))
        screen = request.get("pending_owner_screen") or {}
        if screen.get("cancel_on_or_after_utc"):
            from .plan_substack_neo_v1 import EXPIRED_CODE_DRAFT_CLOSED
            if (result.get("status") == EXPIRED_CODE_DRAFT_CLOSED
                    and result.get("request_sha256") == request["request_sha256"]
                    and result.get("observed_identity") == request["expected_identity"]
                    and result.get("cancelled_owner_screen") == screen
                    and not result.get("public_object_id") and not result.get("public_object_url")):
                return {**result, "verified": False, "write_absent": True, "write_exists": False}
        # A reboot can lose the publish return before the coordinator knows the
        # object's ID. Bind a discovered, account-valid object before comparing
        # its shortened links and transcoded media to that exact public URL.
        # A known object never changes identity during recovery.
        owner_draft_id = (request.get("pending_owner_screen") or {}).get("draft_id")
        if (not public_object_url
                and (not public_object_id or (destination == "substack"
                     and owner_draft_id == public_object_id == result.get("public_object_id")))
                and result.get("observed_identity") == request["expected_identity"]
                and result.get("public_object_id")
                and (not re.fullmatch(r"cc603-followup-[a-f0-9]{32}-missing-links", str(request.get("work_item_id") or ""))
                     or _note_incomplete_link_reply(request, result))
                and _public_url(destination, result.get("public_object_url"), result["public_object_id"], expected_identity=request["expected_identity"])):
            public_object_id = result["public_object_id"]
            public_object_url = result["public_object_url"]
        binding = request["content_binding"]
        segments = binding["expected_text_segments"]
        observed_text = _text(result.get("observed_text"))
        comparison_text = observed_text
        if destination == "substack":
            comparison_text = _substack_rendered_text(result.get("observed_text"))
            # The accepted body remains contiguous after removing only its exact
            # reviewed figure captions, which every native article inserts between
            # blocks. Fresh articles need the same comparison as reviewed edits.
            for asset in binding["media_manifest"]:
                caption = _text(asset.get("caption"))
                if caption:
                    comparison_text = _text(comparison_text.replace(caption, " "))
        if destination in {"linkedin", "linkedin_company"}:
            # LinkedIn rewrites displayed links. Keep raw observed copy and only
            # expand an actually verified target on this exact public object.
            canonical = str(intent.get("canonical_url") or "")
            for link in result.get("observed_link_resolutions") or []:
                short = str(link.get("displayed_url") or "")
                if (re.fullmatch(r"https://lnkd\.in/[A-Za-z0-9_-]+", short)
                        and short in str(result.get("observed_text") or "")
                        and link.get("target_verified") is True
                        and link.get("public_object_url") == public_object_url
                        and link.get("target_url") == canonical and _social_canonical(canonical)):
                    comparison_text = comparison_text.replace(_text(short), _text(canonical))
        if destination == "x":
            comparison_text = _x_reader_text(observed_text, result.get("observed_link_resolutions") or [],
                public_object_url, str(intent.get("canonical_url") or ""), bound_urls=_bound_link_targets(binding))
            thread = result.get("observed_thread") or result.get("thread_posts") or []
            if binding["thread_post_count"] > 1 and _x_thread_matches(binding, thread,
                    result.get("observed_link_resolutions") or [], str(intent.get("canonical_url") or "")):
                # The canonical link lives in our own reply. Its verified redirect
                # belongs to that reply's exact URL, not to the root's URL.
                comparison_text = _text(" ".join(_x_reader_text(post.get("observed_text"),
                    result.get("observed_link_resolutions") or [], post.get("public_object_url"),
                    str(intent.get("canonical_url") or ""), bound_urls=_bound_link_targets(binding)) for post in thread))
        text_match = (bool(segments) and all(_text(s) in comparison_text for s in segments)
            and all(_text(s) not in comparison_text for s in binding.get("excluded_text_segments", [])))
        if destination in LINKEDIN_DESTINATIONS and intent.get("cc684_linkedin"):
            canonical = request["canonical_url"]
            text_match = text_match and (
                any(link.get("url") == canonical for link in result.get("links") or [])
                or any(link.get("target_verified") is True and link.get("target_url") == canonical
                       and link.get("public_object_url") == public_object_url
                       for link in result.get("observed_link_resolutions") or []))
        if destination == "substack":
            # The editor can render the same item as a list node or a paragraph
            # with a literal bullet. Keep each signed value and the row order.
            text_match = (bool(segments) and all(
                _substack_rendered_text(s) in comparison_text
                for s in segments)
                and all(_text(s) not in comparison_text for s in binding.get("excluded_text_segments", [])))
        if destination == "substack" and intent.get("daily_digest"):
            # A native editor may render this structured link index as paragraphs
            # or a list. Markdown list punctuation adds no reader-facing fact.
            from live_contentops.substack_daily_digest_v1 import substack_subtitle
            # Already-issued digests can carry a subtitle longer than the native
            # editor's 200-character field. Render its bounded presentation while
            # preserving the frozen packet and every full body title/summary/link.
            subtitle = (intent.get("native_payload") or {}).get("subtitle")
            digest_segments = [re.sub(r"(?m)^-\s+(?=\[)", "",
                substack_subtitle(s) if s == subtitle else s) for s in segments]
            text_match = bool(segments) and all(_text(s) in comparison_text for s in digest_segments)
            from live_contentops.substack_daily_digest_v1 import validate_digest_intent
            packet = validate_digest_intent(self.native_executor.store, intent)
            expected_links = [(_text(a["title"]), a["url"]) for a in packet["articles"]]
            observed_links = [(_text(a.get("text")), a.get("url"))
                              for a in result.get("observed_links", [])]
            text_match = text_match and observed_links == expected_links
        expected_media = {a.get("public_delivery_sha256") or a.get("sha256") for a in binding["media_manifest"]}
        expected_media.discard(None)
        media_match = expected_media <= set(result.get("observed_media_sha256") or [])
        reviewed_photo_edit = bool(intent.get("reader_presentation_review")) and destination in {"instagram_business", "youtube"}
        if (destination in {"linkedin", "linkedin_company", "x", "youtube", "threads", "telegram", "substack_notes"} or reviewed_photo_edit) and not media_match:
            comparisons = result.get("media_comparisons") or []
            def platform_image(url):
                host = urlsplit(str(url or "")).hostname or ""
                return ((destination in {"linkedin", "linkedin_company"} and host == "media.licdn.com")
                    or (destination == "x" and host == "pbs.twimg.com"
                        and urlsplit(str(url or "")).path.startswith("/media/"))
                    or (destination == "youtube" and host == "yt3.ggpht.com")
                    or (destination == "threads" and (host.endswith(".cdninstagram.com") or host.endswith(".fbcdn.net")))
                    or (destination == "telegram" and host.endswith(".telegram-cdn.org"))
                    or (destination == "substack_notes" and (host == "substack-post-media.s3.amazonaws.com"
                        or host == "substackcdn.com" or host.endswith(".substackcdn.com")))
                    or (destination == "instagram_business" and (host.endswith(".cdninstagram.com") or host.endswith(".fbcdn.net"))))
            source_matches = {m.get("source_asset_sha256") for m in comparisons
                if m.get("pixels_inspected") is True and m.get("source_pixels_match") is True
                and re.fullmatch(r"[0-9a-f]{64}", str(m.get("platform_sha256") or ""))
                and m.get("public_object_url") == public_object_url
                and urlsplit(str(m.get("public_image_url") or "")).scheme == "https"
                and platform_image(m.get("public_image_url"))}
            media_match = expected_media <= source_matches
        thread = result.get("observed_thread") or result.get("thread_posts") or []
        from live_contentops.event_public_record_v1 import attachment_readback_matches
        attachments_match = attachment_readback_matches(binding.get("attachment_manifest", []),
            result.get("observed_attachments") or [], result.get("public_object_url"))
        thread_match = (binding["thread_post_count"] <= 1 or (
            len(thread) == binding["thread_post_count"]
            and all(_text(text) in _text(post.get("observed_text"))
                    and _public_url(destination, post.get("public_object_url"), post.get("public_object_id"), expected_identity=request["expected_identity"])
                    for text, post in zip(binding["expected_thread_texts"], thread))
            and len({p.get("public_object_id") for p in thread}) == len(thread)))
        if destination == "x" and binding["thread_post_count"] > 1:
            thread_match = _x_thread_matches(binding, thread, result.get("observed_link_resolutions") or [],
                str(intent.get("canonical_url") or ""))
        link_card_match = not binding.get("expected_link_card_url") or any(
            card.get("url") == binding["expected_link_card_url"] and card.get("card_visible") is True
            and card.get("public_object_url") == result.get("public_object_url")
            for card in result.get("observed_link_cards", []))
        if destination == "substack_notes" and binding.get("expected_link_card_url") and link_card_match:
            canonical = binding["expected_link_card_url"]
            links = result.get("observed_links") or []
            comparison = _note_rendered_text(observed_text, canonical, links, result.get("public_object_url"))
            text_match = bool(segments) and all(
                _note_rendered_text(s, canonical, links, result.get("public_object_url")) in comparison for s in segments) \
                and all(_note_rendered_text(s, canonical, links, result.get("public_object_url")) not in comparison
                        for s in binding.get("excluded_text_segments", []))
        elif destination == 'substack_notes':
            links = result.get('observed_links') or []
            comparison = _note_bound_text(observed_text, binding, links, public_object_url)
            text_match = bool(segments) and all(
                _note_bound_text(s, binding, links, public_object_url) in comparison for s in segments) and all(
                _note_bound_text(s, binding, links, public_object_url) not in comparison
                for s in binding.get('excluded_text_segments', []))
        verified = (result.get("request_sha256") == request["request_sha256"]
            and result.get("observed_identity") == request["expected_identity"]
            and (not public_object_id or result.get("public_object_id") == public_object_id)
            and (not public_object_url or result.get("public_object_url") == public_object_url)
            and _public_url(destination, result.get("public_object_url"), result.get("public_object_id"), expected_identity=request["expected_identity"])
            and result.get("content_verified") is True and text_match and media_match and thread_match and attachments_match and link_card_match)
        parent = request.get("reply_parent")
        if parent:
            verified = verified and result.get("observed_reply_parent_id") == parent["public_object_id"] \
                and result.get("observed_reply_parent_url") == parent["public_object_url"]
        quote = request.get("quote_parent")
        if quote:
            verified = verified and result.get("observed_quote_parent_id") == quote["public_object_id"] \
                and result.get("observed_quote_parent_url") == quote["public_object_url"]
        identity_exists = (result.get("request_sha256") == request["request_sha256"]
            and result.get("observed_identity") == request["expected_identity"]
            and bool(public_object_id) and result.get("public_object_id") == public_object_id
            and result.get("public_object_url") == public_object_url
            and _public_url(destination, public_object_url, public_object_id, expected_identity=request["expected_identity"])
            and bool(observed_text))
        link_reply_gap = not verified and _note_incomplete_link_reply(request, result)
        identity_exists = identity_exists or link_reply_gap
        # Publication and exact copy equality are separate observations. A
        # later credit/caption edit cannot unpublish an otherwise identified
        # canonical or invalidate unchanged derivative copies (CC-199 CLD-C7).
        from live_contentops.event_article_guard_v1 import PUBLIC_NOTICE
        payload = request.get("native_payload") or {}
        title = _text(payload.get("title")) if isinstance(payload, dict) else ""
        notices = (PUBLIC_NOTICE, "Analysis, not financial advice.")
        canonical_present = bool(destination == "substack" and not intent.get("daily_digest")
            and identity_exists and title and title in observed_text
            and any(_text(notice) in observed_text and any(_text(notice) in _text(s) for s in segments)
                for notice in notices))
        absent = False
        if not public_object_id and not public_object_url and result.get("target_post_absent") is True:
            dispatch, latest_attempt = self._absence_dispatch_clock(intent, destination)
            observation = result.get("native_tool_observation") or {}
            try:
                observed_at = datetime.fromisoformat(observation["observed_at_utc"].replace("Z", "+00:00"))
                attempted_at = datetime.fromisoformat(latest_attempt)
                elapsed = (observed_at - attempted_at).total_seconds()
            except (KeyError, ValueError, TypeError):
                elapsed = -1
            # Telegram: the public channel page lists every post of a public channel, so it is
            # read with no sign-in (Ops Product, 5 Nov: no agent opens Jim's Telegram Web).
            feed_read = (result.get("observed_profile_url") == TELEGRAM_PUBLIC_FEED
                         if destination == "telegram" else
                         result.get("authenticated") is True
                         and result.get("observed_profile_url") == request["entry_url"])
            if request.get("public_plan_feed_url"):
                from .native_neo_executor_v1 import _readback_absence_evidence
                feed_read = (latest_attempt == request.get("latest_dispatch_attempt_at_utc")
                             and _readback_absence_evidence(request, result))
            absent = (elapsed >= 600 and feed_read
                and result.get("activity_feed_loaded") is True and bool(observed_text)
                and result.get("observed_identity") == request["expected_identity"]
                and result.get("request_sha256") == request["request_sha256"]
                and dispatch.get("status") in {"UNKNOWN_WRITE", "DISPATCH_ATTEMPT_STARTED", "NATIVE_NEO_TOOL_PENDING",
                    "RECONCILED_ABSENT_SAFE_TO_RETRY", "DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE",
                    "DERIVATIVE_EXPIRED_STALE_NO_WRITE"}
                and not any(_text(s) in comparison_text for s in segments if len(_text(s)) >= 30))
        complete_readback = getattr(self.native_executor, "complete_readback_request", None)
        if callable(complete_readback):
            if absent:
                complete_readback(request, write_absent=True)
            elif verified or canonical_present or link_reply_gap:
                complete_readback({**request, "public_object_id": result.get("public_object_id"),
                                   "public_object_url": result.get("public_object_url")})
            elif (identity_exists and text_match and not media_match
                    and result.get("media_check_state") == "MISSING_REQUIRED_MEDIA"
                    and result.get("missing_required_media_observed") is True
                    and not result.get("public_image_urls")):
                complete_readback(request)  # Retain CONTENT_INCOMPLETE; never turn it into a resend.
        return {**result, "verified": bool(verified), "status": "SUCCESS" if verified else "BLOCKED",
                "write_exists": bool(identity_exists), "write_absent": bool(absent),
                "meaningful_media_visible": bool(expected_media and media_match),
                "canonical_publication_verified": canonical_present,
                "content_binding_checks": {"text_match": text_match, "media_match": media_match, "thread_match": thread_match,
                    **({"link_reply_gap": True} if link_reply_gap else {}),
                    **({"link_card_match": bool(link_card_match)} if binding.get("expected_link_card_url") else {})}}


def destination_setup_projection(*, env=None, now=None, linkedin_root=None):
    """Presence only. Browser identities are verified at the action."""
    if env is None:  # CC-297: Credential Manager, then the live user env, then the process env
        from live_contentops.secret_store_v1 import secret_environment
        env = secret_environment()
    keys = {
        "telegram": (("TELEGRAM_BOT_TOKEN",), ("TELEGRAM_TARGET_CHAT_ID", "TELEGRAM_CHANNEL_ID", "TELEGRAM_CHAT_ID")),
        "discord": (("DISCORD_ANNOUNCEMENTS_WEBHOOK_URL", "DISCORD_LIVE_ANNOUNCEMENTS_WEBHOOK"),),
        "facebook_page": (("FACEBOOK_PAGE_ACCESS_TOKEN", "META_ACCESS_TOKEN"), ("FACEBOOK_PAGE_ID",)),
        "instagram_business": (("INSTAGRAM_ACCESS_TOKEN", "META_ACCESS_TOKEN"), ("INSTAGRAM_BUSINESS_ACCOUNT_ID",)),
        "threads": (("THREADS_USER_ACCESS_TOKEN",), ("THREADS_USER_ID",)),
    }
    transports = {"telegram": "BOT_API", "discord": "WEBHOOK_API", "facebook_page": "META_GRAPH_API",
                  "instagram_business": "META_GRAPH_API", "threads": "THREADS_API"}
    result = {}
    for destination, groups in keys.items():
        present = all(any(bool(env.get(k)) for k in group) for group in groups)
        result[destination] = {"chosen_transport": transports[destination], "configuration_present": present,
            "validity": "NOT_VERIFIED", "identity_state": "NOT_VERIFIED",
            "browser_login_needed": False,
            "owner_action": "Xác minh token và quyền bằng kiểm tra chỉ đọc khi cần dùng." if present else "Bổ sung cấu hình API cho đích này."}
    for destination in IDENTITIES:
        result[destination] = {"chosen_transport": "BROWSEROS_NEO_MCP", "configuration_present": True,
            "validity": "NOT_VERIFIED", "identity_state": "NOT_VERIFIED", "browser_login_needed": True,
            "expected_identity": IDENTITIES[destination],
            "owner_action": "Xác minh phiên Neo đúng tài khoản; nếu thiếu, chủ tài khoản đăng nhập.",
            "integration_state": "PREPARED_NATIVE_REQUEST_READBACK_EXECUTOR_NOT_BOUND"}
    result["youtube"]["api_oauth_does_not_authorize_community"] = True
    return result
