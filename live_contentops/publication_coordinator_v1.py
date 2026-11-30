"""Single durable Final Daily App public-write owner.

The newsroom produces deterministic publication plans.  This coordinator persists exact
pre-write intent, records ``DISPATCH_ATTEMPT_STARTED`` before crossing any API/CDP boundary,
routes through the versioned transport registry, and owns strict readback/reconciliation.
There is deliberately no transport fallback and no automatic retry from UNKNOWN_WRITE.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

from live_contentops.destination_transport_registry_v1 import (
    READY_STATES,
    REGISTRY_VERSION,
    V1_QUALITY_PROBATION_POLICY_ID,
    V1_REQUIRED_DERIVATIVE_DESTINATIONS,
    V1_REQUIRED_PUBLICATION_DESTINATIONS,
    registration_for_destination,
    barred_browser_destinations,
)
from live_contentops.browser_interaction_budget_v1 import browser_activity
from live_contentops.native_neo_executor_v1 import NativeNeoInputRequired, PENDING as NATIVE_NEO_PENDING
from live_contentops.neo_destination_handoff_v1 import LINKEDIN_DESTINATIONS


ATTEMPT_STARTED = "DISPATCH_ATTEMPT_STARTED"
DISPATCH_CONFIRMED = "DISPATCH_CONFIRMED"
UNKNOWN_WRITE = "UNKNOWN_WRITE"
DEFINITE_NO_WRITE = "DEFINITE_NO_WRITE"
RECONCILED_CONFIRMED = "RECONCILED_CONFIRMED"
RECONCILIATION_PENDING = "RECONCILIATION_PENDING"
RECONCILED_ABSENT_SAFE_TO_RETRY = "RECONCILED_ABSENT_SAFE_TO_RETRY"
RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE = (
    "RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE"
)
DERIVATIVE_EXPIRED_STALE_NO_WRITE = "DERIVATIVE_EXPIRED_STALE_NO_WRITE"
PLAN_PAGE_EXPIRED_STALE_NO_WRITE = "PLAN_PAGE_EXPIRED_STALE_NO_WRITE"
# R1 P2-2: an API route held by the routes file; nothing claimed, the copy stays owed.
ROUTE_SUSPENDED_HELD = "ROUTE_SUSPENDED_HELD"
_PLAN_PAGE_TERMINAL_PARENT_STATUSES = frozenset({
    PLAN_PAGE_EXPIRED_STALE_NO_WRITE,
    DERIVATIVE_EXPIRED_STALE_NO_WRITE,
    "SETTLED",
    "PLAN_POST_SETTLED",
    "STALE_NOT_POSTED",
    "SUPERSEDED_NOT_POSTED",
    "EXPIRED",
    "SUPERSEDED_UNSENT_MEDIA_REVISION",
    "UNSENT_MEDIA_SUPERSEDED",
})
_PLAN_PAGE_TERMINAL_SETUP_STATES = frozenset({
    "EXPIRED",
    "CANCELLED",
    "INVALIDATED",
    "VIEW_CHANGED",
    "CLOSED",
    "RESULT",
})
EXTERNAL_REMOVAL_REPORTED_NO_RETRY = "EXTERNAL_REMOVAL_REPORTED_NO_RETRY"
OWNER_RETAINED_DRAFT_NO_PUBLISH = "OWNER_RETAINED_DRAFT_NO_PUBLISH"
CONTROLLED_NO_PUBLIC_WRITE = "CONTROLLED_NO_PUBLIC_WRITE"
RECONCILED_CONTROLLED_NO_WRITE = "RECONCILED_CONTROLLED_NO_WRITE"
OWNER_RETIRED_STATUSES = {EXTERNAL_REMOVAL_REPORTED_NO_RETRY, OWNER_RETAINED_DRAFT_NO_PUBLISH}
DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE = (
    "DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE"
)
RECOVERY_ATTEMPT_BUDGET = 9
HOLD_FULL_V1_DISTRIBUTION_NOT_READY = "HOLD_FULL_V1_DISTRIBUTION_NOT_READY"
CANONICAL_SUBSTACK_READY_DERIVATIVES_DEFERRED = (
    "CANONICAL_SUBSTACK_READY_DERIVATIVES_DEFERRED"
)
PARTIAL_DISTRIBUTION_RECOVERY_REQUIRED = "PARTIAL_DISTRIBUTION_RECOVERY_REQUIRED"
FULL_V1_NINE_SURFACE_PUBLICATION_CONFIRMED = (
    "FULL_V1_NINE_SURFACE_PUBLICATION_CONFIRMED"
)
_PUBLICATION_CONFIRMED_RECONCILIATIONS = {
    RECONCILED_CONFIRMED,
    RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE,
}
_READER_MEDIA_REVISION_POLICIES = frozenset({
    "JIM_DECISION_41_RELEASE_CHART_EDIT",
    "JIM_CC179_REVIEWED_CPI_DERIVATIVE_MEDIA",
    "JIM_CC247_REVIEWED_MEDIA_REPAIR",
    "JIM_DECISION_93_EVENT_MEDIA_ORDER",
})
_SUBSTACK_POST_WRITE_OUTCOME_SCHEMA = "contentops.substack_post_write_outcome.v1"
_SUBSTACK_POST_WRITE_STATUS_CLASSES = frozenset(
    {"2XX", "4XX", "5XX", "NETWORK_ERROR", "TIMEOUT", "ABORTED", "UNKNOWN"}
)
_SUBSTACK_POST_WRITE_REASONS = frozenset(
    {
        "HTTP_RESPONSE_OBSERVED",
        "REQUEST_FAILED_NETWORK",
        "REQUEST_FAILED_TIMEOUT",
        "REQUEST_FAILED_ABORTED",
        "REQUEST_OBSERVED_COMPLETION_NOT_OBSERVED",
        "EXACT_REQUEST_NOT_OBSERVED",
        "OBSERVATION_SURFACE_UNAVAILABLE",
        "MULTIPLE_EXACT_REQUESTS_OBSERVED",
        "HTTP_STATUS_OUTSIDE_BOUNDED_CLASSES",
        "UNKNOWN",
    }
)



# Jim's decision 83 (5 Nov): until Capital Chronicle owns its own domain, no social or Substack
# post links the preview site or any other host. A site-first plan therefore takes its proven
# Substack route (the one it took while the site read back absent): Substack first, social
# copies link the confirmed Substack post. Set True only for the owned domain.
SITE_LINKS_ALLOWED = False


def _site_first_owners():
    """confirmed_site, observed_site_absence and confirm_site, as decision 83 allows them."""
    from live_contentops import site_first_publication_v1 as site_first
    if SITE_LINKS_ALLOWED:
        return site_first.confirmed_site, site_first.observed_site_absence, site_first.confirm_site
    return (lambda *a, **k: None), (lambda *a, **k: True), (lambda *a, **k: None)

def _payload_media_ids(payload: Any) -> list[str]:
    """Media a frozen destination payload selected, root post included."""
    if not isinstance(payload, Mapping):
        return []
    ids = list(payload.get("media_asset_ids") or [])
    for post in payload.get("posts") or []:
        if isinstance(post, Mapping):
            ids.extend(post.get("media_asset_ids") or [])
    return [str(i) for i in dict.fromkeys(ids) if i]


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True, default=str)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _valid_substack_canonical_url(value: Any) -> bool:
    try:
        parsed = urlsplit(str(value or "").strip())
    except ValueError:
        return False
    path = parsed.path.rstrip("/")
    return bool(
        parsed.scheme == "https"
        and (parsed.hostname or "").casefold() == "capitalchronicle.substack.com"
        and path.startswith("/p/")
        and len(path.removeprefix("/p/")) > 0
        and path != "/p/pending-publication"
        and not parsed.username
        and not parsed.password
    )


def _parse_utc(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def substack_plan_page_staleness(
    get_outbox_message: Callable[[str], Optional[Mapping[str, Any]]],
    message: Mapping[str, Any],
    intent: Mapping[str, Any],
    *,
    now: datetime,
) -> tuple[bool, Optional[str]]:
    """Fail-closed staleness/deadline check for un-dispatched Substack plan_analysis_page rows.

    Applies strictly to ``destination == "substack"`` rows carrying ``plan_analysis_page``.
    Non-plan Substack articles (regular pieces, wraps, digests, measured-odds pieces) return
    ``(False, None)``; callers must exclude any row with an existing ``platform_dispatches``
    record so Substack's readback-first and no-auto-retry guarantees stay intact.
    """
    if str(message.get("destination") or "") != "substack":
        return False, None
    plan_page_ref = intent.get("plan_analysis_page")
    if not plan_page_ref:
        return False, None
    now_utc = (
        now.replace(tzinfo=timezone.utc)
        if now.tzinfo is None
        else now.astimezone(timezone.utc)
    )

    publication_window = intent.get("publication_window") or {}
    if isinstance(publication_window, Mapping):
        raw_window_expiry = (
            publication_window.get("expires_at_utc")
            or publication_window.get("fresh_until_utc")
        )
        if raw_window_expiry:
            explicit_expiry = _parse_utc(raw_window_expiry)
            if explicit_expiry is None:
                return True, "SUBSTACK_PLAN_WINDOW_EXPIRY_UNPARSEABLE"
            if now_utc >= explicit_expiry:
                return True, "SUBSTACK_PLAN_WINDOW_EXPIRED"

    raw_intent_deadline = intent.get("entry_deadline_utc")
    if raw_intent_deadline:
        intent_deadline = _parse_utc(raw_intent_deadline)
        if intent_deadline is None:
            return True, "SUBSTACK_PLAN_ENTRY_DEADLINE_UNPARSEABLE"
        if now_utc >= intent_deadline:
            return True, "SUBSTACK_PLAN_ENTRY_DEADLINE_PASSED"

    page_id = (
        str(plan_page_ref)
        if isinstance(plan_page_ref, str)
        else str(intent.get("work_item_id") or "")
    )
    page_row = get_outbox_message(page_id) if page_id else None
    if page_row is None:
        work_item_id = str(intent.get("work_item_id") or "")
        if work_item_id and work_item_id != page_id:
            page_row = get_outbox_message(work_item_id)
    if page_row is None:
        return False, None

    parent_status = str(page_row.get("status") or "")
    if parent_status in _PLAN_PAGE_TERMINAL_PARENT_STATUSES:
        return True, f"SUBSTACK_PLAN_PARENT_TERMINAL:{parent_status}"

    try:
        page = json.loads(str(page_row.get("payload") or "{}"))
    except (TypeError, ValueError):
        return True, "SUBSTACK_PLAN_PARENT_PAYLOAD_INVALID"
    if not isinstance(page, Mapping):
        return True, "SUBSTACK_PLAN_PARENT_PAYLOAD_INVALID"

    page_plan = page.get("plan")
    if isinstance(page_plan, Mapping):
        current_plan_hash = str(page_plan.get("plan_hash") or "")
        intent_plan_hash = str(intent.get("plan_hash") or "")
        if current_plan_hash and intent_plan_hash and current_plan_hash != intent_plan_hash:
            return True, "SUBSTACK_PLAN_SUPERSEDED_REVISION"

    source_plan = page.get("source_plan")
    if not isinstance(source_plan, Mapping):
        return False, None

    final_status = page.get("final_status")
    has_final_status = isinstance(final_status, Mapping) and bool(final_status.get("status"))
    if not has_final_status:
        deadlines: list[datetime] = []
        for key in ("entry_deadline_utc", "expires_at_utc"):
            raw_val = source_plan.get(key)
            if raw_val:
                parsed = _parse_utc(raw_val)
                if parsed is None:
                    return True, f"SUBSTACK_PLAN_DEADLINE_UNPARSEABLE:{key}"
                deadlines.append(parsed)
        if deadlines and now_utc >= min(deadlines):
            return True, "SUBSTACK_PLAN_ENTRY_DEADLINE_PASSED"
        source_state = str(source_plan.get("status") or "").upper()
        if source_state in _PLAN_PAGE_TERMINAL_SETUP_STATES:
            return True, f"SUBSTACK_PLAN_SETUP_TERMINAL:{source_state}"
    return False, None


def _bounded_substack_provider_outcome(
    value: Any,
    *,
    expected_dispatch_id: str | None = None,
    expected_draft_id: str | None = None,
) -> dict[str, Any] | None:
    """Accept only the closed sanitized outcome contract; it is never write certainty."""
    if not isinstance(value, Mapping):
        return None
    if str(value.get("schema") or "") != _SUBSTACK_POST_WRITE_OUTCOME_SCHEMA:
        return None
    draft_id = str(value.get("draft_id") or "").strip()
    dispatch_identity = str(value.get("dispatch_identity") or "").strip()
    if not draft_id.isdigit() or not dispatch_identity.startswith("dispatch_"):
        return None
    if expected_dispatch_id and dispatch_identity != str(expected_dispatch_id):
        return None
    if expected_draft_id and draft_id != str(expected_draft_id):
        return None
    status_class = str(value.get("status_class") or "").upper()
    reason = str(value.get("reason") or "").upper()
    if status_class not in _SUBSTACK_POST_WRITE_STATUS_CLASSES:
        return None
    if reason not in _SUBSTACK_POST_WRITE_REASONS:
        return None
    request_observed = value.get("request_observed") is True
    completion_observed = value.get("completion_observed") is True
    request_started_at = str(value.get("request_started_at") or "") or None
    completion_observed_at = str(value.get("completion_observed_at") or "") or None
    if request_started_at and (
        len(request_started_at) > 40 or _parse_utc(request_started_at) is None
    ):
        return None
    if completion_observed_at and (
        len(completion_observed_at) > 40 or _parse_utc(completion_observed_at) is None
    ):
        return None
    if not request_observed and (request_started_at or completion_observed):
        return None
    if request_observed and not request_started_at:
        return None
    if not completion_observed and completion_observed_at:
        return None
    if completion_observed and not completion_observed_at:
        return None
    if status_class != "UNKNOWN" and not completion_observed:
        return None
    return {
        "schema": _SUBSTACK_POST_WRITE_OUTCOME_SCHEMA,
        "observation_source": "PLAYWRIGHT_EXACT_SUBSTACK_PUBLISH_REQUEST_EVENTS",
        "draft_id": draft_id,
        "dispatch_identity": dispatch_identity,
        "request_observed": request_observed,
        "request_started_at": request_started_at,
        "completion_observed": completion_observed,
        "completion_observed_at": completion_observed_at,
        "status_class": status_class,
        "reason": reason,
        "request_url_persisted": False,
        "request_query_persisted": False,
        "request_body_persisted": False,
        "response_body_persisted": False,
        "headers_persisted": False,
        "cookies_persisted": False,
        "tokens_persisted": False,
        "browser_storage_persisted": False,
        "auth_material_persisted": False,
        "raw_error_persisted": False,
        "arbitrary_network_log_persisted": False,
    }


def _safe_dispatch_error(raw: Mapping[str, Any]) -> Optional[str]:
    """Keep actionable adapter codes, never provider messages or request material."""
    codes = []
    for key in ("error_class", "reason_code"):
        value = str(raw.get(key) or "")
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value):
            codes.append(value)
    for key in ("validation_failures", "missing"):
        values = raw.get(key) or []
        if isinstance(values, list):
            codes.extend(f"{key}:{v}" for v in values[:16]
                         if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", v))
    response = raw.get("error_response")
    error = response.get("error") if isinstance(response, Mapping) else None
    if isinstance(error, Mapping):
        for key in ("code", "error_subcode"):
            value = error.get(key)
            if isinstance(value, int):
                codes.append(f"provider_{key}:{value}")
    if isinstance(raw.get("error_code"), int):
        codes.append(f"http_status:{raw['error_code']}")
    return ";".join(dict.fromkeys(codes)) or None


# CC-237 (red-tape synthesis S38): each adapter's own success words, matched
# exactly. A substring match read NOT_PUBLISHED, NOT_CONFIRMED and DRY_RUN_PASS
# as success. Neo returns (and the handoff's Substack delivery check) use the
# first set; the API, webhook and Edge adapters return SUCCESS or their
# idempotent replay (SUCCESS_STATUSES in the eight-platform pipeline).
_NEO_SUCCESS_STATUSES = frozenset({"SUCCESS", "PUBLISHED", "DISPATCH_CONFIRMED"})
_ADAPTER_SUCCESS_STATUSES = frozenset({"SUCCESS", "ALREADY_SUCCESSFUL_IDEMPOTENT"})
_RESULT_FLAGS = ("ok", "success", "published")


def _adapter_success_statuses(transport_type: str) -> frozenset:
    return _NEO_SUCCESS_STATUSES if transport_type == "BROWSEROS_NEO_MCP" else _ADAPTER_SUCCESS_STATUSES


def normalize_dispatch_result(
    result: Mapping[str, Any], *, destination: str, surface: str, transport_type: str
) -> dict[str, Any]:
    """Normalize current and accepted historical adapter result shapes.

    Stable provider IDs are sufficient identity authority; a URL is intentionally optional.
    HTTP/browser success without a stable object identity remains UNKNOWN_WRITE.
    CC-237: only the adapter's exact success word confirms, an explicit false
    flag always wins, and a draft id confirms only beside a public post URL.
    """
    raw = dict(result or {})
    public_id = next((str(raw.get(k)) for k in (
        "public_object_id", "post_id", "message_id", "media_id", "id", "activity_id",
        "root_post_id",
    ) if raw.get(k) not in (None, "")), None)
    draft_id = str(raw.get("draft_id")) if raw.get("draft_id") not in (None, "") else None
    # A draft id stays the identity an ambiguous write is reconciled by.
    object_id = public_id or draft_id
    object_url = next((str(raw.get(k)) for k in (
        "public_object_url", "public_url", "post_url", "permalink", "url", "root_url",
    ) if raw.get(k) not in (None, "")), None)
    try:
        url_path = urlsplit(object_url).path if object_url else ""
    except ValueError:
        url_path = ""
    # Substack's post id is its draft id; it is public only at a post URL,
    # never at the editor (/publish/...).
    public_identity = bool(public_id) or bool(
        draft_id and object_url and url_path and not url_path.startswith("/publish/"))
    status_text = str(raw.get("status") or raw.get("classification") or "").upper()
    explicit_no_write = bool(raw.get("definite_no_write")) or status_text in {
        "DEFINITE_NO_WRITE", "FAILED_BEFORE_WRITE", "CONTROLLED_NO_PUBLIC_WRITE",
        "DISPATCH_CONFIRMED_NO_WRITE", "VALIDATION_FAILED", "SKIPPED_IMAGE_REQUIRED",
        # CC-306, 5 Nov: the freeze guard refuses before any network call; filing it as
        # UNKNOWN_WRITE cost a 30-minute agent readback for a post that was never sent.
        "PUBLIC_DISPATCH_FROZEN",
    }
    explicit_failure = any(raw.get(flag) is False for flag in _RESULT_FLAGS)
    success_word = status_text in _adapter_success_statuses(transport_type)
    if explicit_no_write:
        status, certainty = DEFINITE_NO_WRITE, "DEFINITE_NO_WRITE"
        object_id = object_url = None
    elif public_identity and not explicit_failure and (success_word or not status_text):
        status, certainty = DISPATCH_CONFIRMED, "PROVIDER_ACCEPTED"
    else:
        status, certainty = UNKNOWN_WRITE, "AMBIGUOUS"
    normalized = {
        "destination": destination,
        "surface": surface,
        "transport_type": transport_type,
        "adapter_version": str(raw.get("adapter_version") or raw.get("schema_version") or "historical_adapter_compatible"),
        "status": status,
        "public_object_id": object_id,
        "public_object_url": object_url,
        "write_outcome_certainty": certainty,
        "safe_error_classification": _safe_dispatch_error(raw),
        "provider_metadata": {
            "source_status": status_text or None,
            "stable_provider_identity_present": bool(object_id),
            "public_url_present": bool(object_url),
        },
    }
    provider_outcome = (
        _bounded_substack_provider_outcome(raw.get("provider_outcome"))
        if destination == "substack"
        else None
    )
    if provider_outcome is not None:
        normalized["provider_outcome"] = provider_outcome
    return normalized


def normalize_readback_result(
    result: Mapping[str, Any], *, public_object_id: Optional[str], destination: Optional[str] = None
) -> dict[str, Any]:
    raw = dict(result or {})
    observed_id = next((str(raw.get(k)) for k in (
        "public_object_id", "post_id", "message_id", "media_id", "id", "activity_id",
        "root_post_id",
    ) if raw.get(k) not in (None, "")), None)
    observed_url = next((str(raw.get(k)) for k in (
        "public_object_url", "public_url", "post_url", "permalink", "url", "root_url",
    ) if raw.get(k) not in (None, "")), None)
    absent = raw.get("write_absent") is True or str(raw.get("status") or "").upper() in {
        "NOT_FOUND", "ABSENT", "ABSENT_SAFE_TO_RETRY", "RECONCILED_ABSENT_SAFE_TO_RETRY",
    }
    verified_flag = any(raw.get(k) is True for k in (
        "verified", "readback_verified", "public_readback_verified", "strict_readback_verified",
        "identity_verified",
    )) or str(raw.get("status") or "").upper() in {"SUCCESS", "PASS", "RECONCILED_CONFIRMED"}
    matching = bool(
        observed_id
        and (
            (public_object_id and observed_id == str(public_object_id))
            or (
                not public_object_id
                and (verified_flag or raw.get("write_exists") is True)
            )
        )
    )
    normalized = {
        "verified": bool(verified_flag and matching),
        "write_absent": bool(absent),
        "write_exists": bool(raw.get("write_exists") is True and matching),
        "observed_public_object_id": observed_id,
        "observed_public_object_url": observed_url,
        "identity_match": matching,
        "source_status": str(raw.get("status") or raw.get("classification") or "") or None,
    }
    reason = raw.get("reason_code")
    if isinstance(reason, str) and reason.startswith("PUBLIC_PLAN_"):
        normalized["reason_code"] = reason
    if absent and raw.get("oldest_feed_post_at_utc") and raw.get("newest_feed_post_at_utc"):
        normalized["public_feed_absence"] = {key: raw.get(key) for key in (
            "observed_profile_url", "observed_feed_post_ids", "oldest_feed_post_at_utc", "newest_feed_post_at_utc")}
    # CC-199: retain the reason an existing object is incomplete. Provider
    # bodies, signed media URLs and authentication material never enter this
    # summary; only the named boolean checks survive.
    checks = raw.get("content_binding_checks") or {}
    normalized_checks = {key: checks[key] for key in (
        "text_match", "media_match", "thread_match", "account_match",
        "canonical_link_match", "public_url_match", "object_id_match",
        "link_reply_gap",
    ) if type(checks.get(key)) is bool}
    if normalized_checks:
        normalized["content_binding_checks"] = normalized_checks
    if type(raw.get("meaningful_media_visible")) is bool:
        normalized["meaningful_media_visible"] = raw["meaningful_media_visible"]
    chart = raw.get("posted_chart_readback")
    if matching and isinstance(chart, dict) and chart.get("public_object_id") == observed_id:
        normalized["posted_chart_readback"] = chart
    observed_at = (raw.get("native_tool_observation") or {}).get("observed_at_utc")
    if observed_at:
        from live_contentops.published_content_v1 import utc
        try:
            normalized["observed_at_utc"] = utc(observed_at).isoformat()
        except (TypeError, ValueError):
            pass
    if (destination == "substack" and matching and raw.get("write_exists") is True
            and raw.get("canonical_publication_verified") is True):
        normalized["strict_content_verified"] = normalized["verified"]
        normalized["verified"] = True
        normalized["canonical_publication_verified"] = True
        if not normalized["strict_content_verified"]:
            normalized["content_readback_limitation"] = "CANONICAL_PRESENT_TITLE_AND_PUBLIC_NOTICE_VERIFIED_COPY_CHANGED"
    if raw.get("published_at_utc"):
        from live_contentops.published_content_v1 import utc
        try:
            normalized["observed_published_at_utc"] = utc(raw["published_at_utc"]).isoformat()
        except ValueError:
            normalized["publication_clock_error"] = "EXPLICIT_UTC_CLOCK_REQUIRED"
    return normalized


# Refusals made locally, before any platform call; they never skip a destination for the ET day (CC-401).
LOCAL_REFUSALS_NOT_PLATFORM_FAILURES = frozenset({
    "DISCORD_CALL_THREAD_BOT_TOKEN_UNAVAILABLE", "LINKEDIN_NON_API_AUTOMATION_PROHIBITED",
    "NEO_PUBLICATION_SURFACE_UNREGISTERED",
    "CC684_LINKEDIN_MEMBER_API_RETIRED", "CC684_LINKEDIN_SUBSTACK_LINK_REQUIRED",
    "CC684_LINKEDIN_TRADINGVIEW_CHART_REQUIRED", "CC684_LINKEDIN_CHART_OUTSIDE_ITEM_MEDIA_FOLDER",
    "LINKEDIN_CHART_PREVIEW_UNAVAILABLE",
})

COMPOSER_REFUSALS_BEFORE_WRITE = frozenset({
    "NEO_COMPOSER_PAYLOAD_MISMATCH", "NEO_COMPOSER_PREPARATION_FAILED", "PLAN_SUBSTACK_EXACT_DRAFT_MISMATCH",
})


def _local_dispatch_refusal(detail):
    cause = detail.get("reason_code") or detail.get("safe_error_classification")
    if cause in COMPOSER_REFUSALS_BEFORE_WRITE:
        return detail.get("status") == DEFINITE_NO_WRITE
    return cause in LOCAL_REFUSALS_NOT_PLATFORM_FAILURES


def _x_platform_day_failure(detail):
    causes = str(detail.get("reason_code") or detail.get("safe_error_classification") or "").split(";")
    return detail.get("status") == DEFINITE_NO_WRITE and any(
        cause in {"X_PLATFORM_RESTRICTION", "X_RATE_LIMITED", "X_SIGNED_OUT"} for cause in causes
    )


def _is_plan_copy(intent):
    # The daily market Note and trend board also use the link transport.
    return bool(intent.get("plan_status_post") or
                str(intent.get("plan_analysis_link") or "").startswith("plan-analysis-"))


def _single_plan_copy_retry(intent, destination):
    return bool(intent.get("plan_status_post") or
                (destination in {"x", "substack_notes"} and _is_plan_copy(intent)))


def _local_missing_threads_text(destination, detail):
    # CC-536: the adapter validates its text before any HTTP request. Retain
    # the failed dispatch, but do not mistake a repaired payload for an outage.
    return (destination == "threads" and detail.get("status") == DEFINITE_NO_WRITE
        and detail.get("safe_error_classification") == "missing:text")


def _local_identity_refusal(destination, detail):
    # A failed dashboard probe never creates a publish claim. Keep the exact
    # authentication check without turning that result into a day-long outage.
    dashboard_probe_failed = (
        destination == "substack" and detail.get("stage") == "READINESS"
        and detail.get("status") == "SESSION_UNAVAILABLE"
        and not detail.get("dispatch_id") and not detail.get("publish_called")
    )
    return dashboard_probe_failed or (
        detail.get("status") == DEFINITE_NO_WRITE
        and detail.get("safe_error_classification") == "NEO_SIGNED_IN_ACCOUNT_MISMATCH"
    )


def _local_instagram_validation_failure(destination, detail):
    # The adapter checks the selected image before calling Meta. Preserve that
    # failed attempt without treating a repairable image as a platform outage.
    # The bounded code also recognizes incidents saved before this field existed.
    codes = str(detail.get("safe_error_classification") or "").split(";")
    return (destination == "instagram_business" and detail.get("status") == DEFINITE_NO_WRITE
        and (detail.get("local_prewrite_validation") is True
             or all(code.startswith("validation_failures:") for code in codes)))


class DurablePublicationCoordinator:
    """Exactly-one write owner for all Final Daily App destinations."""

    def __init__(
        self,
        *,
        store: Any,
        transport_runtime: Any,
        readiness_provider: Optional[Callable[[str], Mapping[str, Any]]] = None,
        readiness_manager: Any = None,
        readiness_refresh_seconds: float = 300.0,
        clock: Optional[Callable[[], datetime]] = None,
        recovery_quarantined_work_item_ids: tuple[str, ...] = (),
        allow_prior_confirmed_distribution: bool = False,
        published_content_path: str | Path | None = None,
    ) -> None:
        self.store = store
        self.transport_runtime = transport_runtime
        self.readiness_provider = readiness_provider
        self.readiness_manager = readiness_manager
        self.allow_prior_confirmed_distribution = allow_prior_confirmed_distribution
        self.recovery_scope = None
        self.readiness_refresh_seconds = max(30.0, float(readiness_refresh_seconds))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        from live_contentops.published_content_v1 import DEFAULT_FEED, PRODUCTION_STORE
        self.published_content_path = (Path(published_content_path) if published_content_path is not None
            else DEFAULT_FEED if Path(store.db_path).resolve() == PRODUCTION_STORE.resolve() else None)
        self._recovery_quarantined_work_item_ids = frozenset(
            str(value).strip()
            for value in recovery_quarantined_work_item_ids
            if str(value).strip()
        )

    def _recovery_is_quarantined(self, work_item_id: Any) -> bool:
        return str(work_item_id or "") in self._recovery_quarantined_work_item_ids

    def _dispatch_quarantine(self, dispatch):
        """Keep an exact unresolved derivative out of automatic sends, not out of history."""
        if not dispatch or dispatch.get("status") != UNKNOWN_WRITE:
            return None
        row = self.store.get_outbox_message("publication-recovery-quarantine-" + dispatch["dispatch_id"])
        if not row:
            return None
        value = json.loads(row["payload"])
        message = self.store.get_outbox_message(dispatch["message_id"])
        if not message:
            return None
        intent = json.loads(message["payload"])
        if (value.get("dispatch_id") != dispatch["dispatch_id"]
                or value.get("intent_sha256") != _hash(_canonical_json(intent))
                or value.get("work_item_id") != message["work_item_id"]
                or value.get("destination") != message["destination"]
                or message["destination"] not in V1_REQUIRED_DERIVATIVE_DESTINATIONS
                or value.get("authority_ref") != "BACKLOG_CC179_JIM_20261103"
                or value.get("readback_owed") is not True
                or not all(value.get(k) for k in ("cause", "next_owner", "next_action", "evidence_ref"))):
            return None
        return value

    def editorial_recovery_dispatch_ids(self):
        """Read-only entry guard; exact quarantines retain their readback obligation."""
        return [dispatch["dispatch_id"] for dispatch in self.store.list_platform_dispatches()
                if any(status in str(dispatch.get("status", "")).upper()
                       for status in ("UNKNOWN", "AMBIGUOUS", "STARTED", "PENDING"))
                and not self._dispatch_quarantine(dispatch)]

    def quarantine_unresolved_dispatch(self, dispatch_id, *, cause, next_owner, next_action, evidence_ref):
        """CC-179: isolate one failed readback under the caller's existing newsroom lease.

        No absence, confirmation, retry authority or publication clock is created.
        Explicit readback remains available and a resolved dispatch leaves quarantine.
        """
        dispatch = self.store.get_platform_dispatch(dispatch_id) or {}
        message = self.store.get_outbox_message(dispatch.get("message_id", ""))
        if (not message or dispatch.get("status") != UNKNOWN_WRITE
                or message["destination"] not in V1_REQUIRED_DERIVATIVE_DESTINATIONS
                or not self.store.list_readbacks_for_dispatch(dispatch_id)
                or not all(isinstance(v, str) and v.strip() for v in (cause, next_owner, next_action, evidence_ref))):
            raise ValueError("EXACT_UNRESOLVED_DERIVATIVE_READBACK_REQUIRED")
        intent = json.loads(message["payload"])
        if (dispatch_id != self._ids(message["work_item_id"], intent["plan_hash"], message["destination"])["dispatch_id"]
                or not self._confirmed_canonical_url_for_work_item(message["work_item_id"], plan_hash=intent["plan_hash"])):
            raise ValueError("QUARANTINE_CONFIRMED_CANONICAL_AND_EXACT_INTENT_REQUIRED")
        value = {"dispatch_id": dispatch_id, "work_item_id": message["work_item_id"],
            "destination": message["destination"], "intent_sha256": _hash(_canonical_json(intent)),
            "authority_ref": "BACKLOG_CC179_JIM_20261103", "cause": cause,
            "next_owner": next_owner, "next_action": next_action, "evidence_ref": evidence_ref,
            "readback_owed": True, "public_write_performed": False}
        self.store.register_outbox_message(message_id="publication-recovery-quarantine-" + dispatch_id,
            work_item_id=message["work_item_id"], destination="internal:publication-recovery-quarantine",
            payload=_canonical_json(value), status="EDITORIAL_INTERNAL")
        return value

    def recovery_blocks_new_publication(self, recovery, work_item_id, *, plan, evidence_messages=None):
        """Decision 39 keeps a known prior article's recovery local.

        Keep every obligation and its recovery state. Exact public identity may
        be known while content still needs repair. Uncertain identity, the same
        article and unbound recovery evidence continue to block publication.
        The default/frozen path keeps its original global backlog rule.
        """
        remaining = int(recovery.get("backlog_remaining") or 0)
        if not self.allow_prior_confirmed_distribution:
            return remaining > 0
        messages = self._recovery_messages() if evidence_messages is None else evidence_messages
        scope = self.recovery_scope or {}
        if (plan.get("plan_status_post") == work_item_id and scope.get("exact_work_item_only")
                and scope.get("work_item_id") == work_item_id):
            # Status posts have no Substack canonical. A LinkedIn day skip or
            # one uncertain destination must not hold their other copies.
            # Each exact dispatch still owns its readback and atomic claim.
            from live_contentops.plan_status_posts_v1 import _row_payload
            try:
                _row_payload(self.store, work_item_id)
            except (ValueError, OSError, KeyError, TypeError):
                pass
            else:
                intents = []
                for message in messages:
                    intent = json.loads(message["payload"])
                    if intent.get("plan_hash"):
                        intents.append(intent)
                if intents and all(intent.get("plan_status_post") == work_item_id
                        and intent.get("work_item_id") == work_item_id for intent in intents
                ) and all(message["destination"] != "substack" for message in messages):
                    return False
        confirmations = {}
        def canonical_resolved(intent):
            if intent.get("repost_of_dispatch_id"):
                # A replacement has its own dispatch plan, but keeps the original
                # article's canonical. Resolve that recorded parent instead of
                # waiting for a second canonical under the replacement plan.
                parent = self.store.get_platform_dispatch(intent["repost_of_dispatch_id"]) or {}
                message = self.store.get_outbox_message(parent.get("message_id", ""))
                record = self.store.get_outbox_message(intent.get("repost_record", ""))
                if not message or not record:
                    return False
                original, replacement = json.loads(message["payload"]), json.loads(record["payload"])
                ids = self._ids(intent["work_item_id"], intent["plan_hash"], message["destination"])
                if (parent.get("status") != EXTERNAL_REMOVAL_REPORTED_NO_RETRY
                        or original.get("work_item_id") != intent["work_item_id"]
                        or original.get("article_identity") != intent.get("article_identity")
                        or original.get("canonical_url") != intent.get("canonical_url")
                        or replacement.get("original_dispatch_id") != parent["dispatch_id"]
                        or replacement.get("original_intent_sha256") != _hash(_canonical_json(original))
                        or replacement.get("repost_dispatch_id") != ids["dispatch_id"]
                        or replacement.get("repost_message_id") != ids["message_id"]):
                    return False
                intent = original
            key = (intent["work_item_id"], intent["plan_hash"])
            if key not in confirmations:
                ids = self._ids(*key, "substack")
                dispatch = self.store.get_platform_dispatch(ids["dispatch_id"]) or {}
                proof = False
                observed = {}
                for row in self.store.list_readbacks_for_dispatch(ids["dispatch_id"]):
                    data = json.loads(row["readback_data"])
                    observed = data.get("readback", data)
                    proof |= isinstance(observed, Mapping) and observed.get("verified") is True
                confirmations[key] = bool(proof and self._confirmed_public_object(
                    {**dispatch, "reconciliation_status": RECONCILED_CONFIRMED}, destination="substack")
                    and self._confirmed_canonical_url_for_work_item(key[0], plan_hash=key[1]))
                if not confirmations[key]:
                    reconciliation = next((row for row in self.store.get_reconciliations_for_work_item(key[0])
                        if row["reconciliation_id"] == ids["reconciliation_id"]), {})
                    confirmations[key] = bool(
                        key[0] != work_item_id
                        and intent.get("article_identity")
                        and plan.get("article_identity")
                        and intent["article_identity"] != plan["article_identity"]
                        and dispatch.get("status") == DISPATCH_CONFIRMED
                        and reconciliation.get("status") == RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE
                        and _valid_substack_canonical_url(dispatch.get("public_object_url"))
                        and dispatch.get("public_object_id")
                        and isinstance(observed, Mapping)
                        and observed.get("write_exists") is True
                        and observed.get("identity_match") is True
                        and observed.get("canonical_url_valid") is True
                        and observed.get("observed_public_object_id") == dispatch["public_object_id"]
                        and observed.get("observed_public_object_url") == dispatch["public_object_url"]
                    )
            return confirmations[key]
        intents = []
        for message in messages:
            if message["destination"] not in {"substack", *V1_REQUIRED_DERIVATIVE_DESTINATIONS}:
                continue
            try:
                intent = json.loads(message["payload"])
            except (ValueError, TypeError):
                continue
            run = str(intent.get("work_item_id") or "")
            if not run or not intent.get("plan_hash") or self._recovery_is_quarantined(run):
                continue
            intents.append((message, intent))
            if message["destination"] == "substack":
                ids = self._ids(run, intent["plan_hash"], "substack")
                dispatch = self.store.get_platform_dispatch(ids["dispatch_id"]) or {}
                if dispatch.get("status") in {UNKNOWN_WRITE, ATTEMPT_STARTED, NATIVE_NEO_PENDING}:
                    return True
                if dispatch.get("status") == DISPATCH_CONFIRMED and not canonical_resolved(intent):
                    return True
        obligations = recovery.get("backlog_remaining_obligations") or []
        if len(obligations) != remaining:
            return True
        for obligation in obligations:
            run, destination = obligation.get("work_item_id"), obligation.get("destination")
            if run == work_item_id and destination in V1_REQUIRED_DERIVATIVE_DESTINATIONS:
                # CC-199 CLD-C1: once this article's canonical is confirmed, one
                # destination's recovery (Threads AUTH_INVALID, a LinkedIn
                # UNKNOWN_WRITE) never holds its other destinations. Existing
                # dispatches are never resent without their own readback.
                canonicals = [intent for message, intent in intents
                              if intent["work_item_id"] == run and message["destination"] == "substack"]
                if canonicals and all(canonical_resolved(intent) for intent in canonicals):
                    continue
                return True
            if run == work_item_id or destination not in V1_REQUIRED_DERIVATIVE_DESTINATIONS:
                return True
            matches = [intent for message, intent in intents
                       if intent["work_item_id"] == run and message["destination"] == destination]
            if not matches or not plan.get("article_identity"):
                return True
            for intent in matches:
                if (intent.get("plan_status_post") == run and run != work_item_id
                        and intent.get("article_identity") == run
                        and intent["article_identity"] != plan["article_identity"]):
                    # CC-107: a source-bound plan-status post has no Substack
                    # canonical by design. Its UNKNOWN_WRITE remains fenced for
                    # readback; it cannot be a duplicate of this distinct article.
                    from live_contentops.plan_status_posts_v1 import _row_payload
                    try:
                        _row_payload(self.store, run)
                    except (ValueError, OSError, KeyError, TypeError):
                        return True
                    continue
                if (not intent.get("article_identity") or intent["article_identity"] == plan["article_identity"]
                        or not canonical_resolved(intent)):
                    return True
        return False

    def reconcile_controlled_no_write_dispatch(self, dispatch_id: str) -> dict[str, Any]:
        """Repair an exact terminal fixture chain without a transport or public identity.

        Historical fixture readbacks sometimes said verified:true; that verified the
        controlled run, not a public object. Keep those original bytes, append the
        explicit no-write interpretation and repair only lifecycle statuses atomically.
        """
        conn = self.store.get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            dispatch = conn.execute("SELECT * FROM platform_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
            if (not dispatch or dispatch["status"] not in {"DISPATCH_CONFIRMED_NO_WRITE", CONTROLLED_NO_PUBLIC_WRITE}
                    or dispatch["public_object_id"] or dispatch["public_object_url"]):
                raise ValueError("EXACT_TERMINAL_CONTROLLED_NO_WRITE_DISPATCH_REQUIRED")
            message = conn.execute("SELECT * FROM outbox_messages WHERE message_id=?", (dispatch["message_id"],)).fetchone()
            if not message or message["status"] not in {"READY", "PENDING", CONTROLLED_NO_PUBLIC_WRITE}:
                raise ValueError("EXACT_CONTROLLED_OUTBOX_REQUIRED")
            basis = json.loads(message["payload"])
            if (set(basis) != {"window_id", "destination", "package_identity"}
                    or basis["window_id"] != message["work_item_id"]
                    or basis["destination"] != dispatch["platform"]
                    or basis["destination"] != message["destination"]):
                raise ValueError("CONTROLLED_NO_WRITE_LIFECYCLE_BINDING_REQUIRED")
            # The established supervisor hashes the JSON-encoded basis string,
            # rather than its literal bytes. Retain that exact durable identity.
            suffix = _hash(_canonical_json(json.dumps(basis, sort_keys=True)))[:32]
            if dispatch_id != "dispatch_" + suffix or message["message_id"] != "outbox_" + suffix:
                raise ValueError("CONTROLLED_NO_WRITE_LIFECYCLE_BINDING_REQUIRED")
            reconciliation_id = "reconciliation_" + suffix
            reconciliation = conn.execute("SELECT * FROM reconciliations WHERE reconciliation_id=?", (reconciliation_id,)).fetchone()
            if (not reconciliation or reconciliation["work_item_id"] != message["work_item_id"]
                    or reconciliation["status"] not in {RECONCILED_CONFIRMED, RECONCILED_CONTROLLED_NO_WRITE}):
                raise ValueError("EXISTING_TERMINAL_NO_WRITE_RECONCILIATION_REQUIRED")
            readbacks = conn.execute("SELECT * FROM readbacks WHERE dispatch_id=? ORDER BY read_at,readback_id", (dispatch_id,)).fetchall()
            matched, originals = False, []
            controlled_actor = conn.execute("SELECT 1 FROM transition_events WHERE work_item_id=? AND actor_ref LIKE 'controlled-%' LIMIT 1",
                (message["work_item_id"],)).fetchone()
            for row in readbacks:
                value = json.loads(row["readback_data"])
                if value.get("schema_version") == "contentops.controlled_no_write_reconciliation.v1":
                    continue
                if (value.get("public_write_performed") is True or value.get("public_object_id")
                        or value.get("public_object_url") or (value.get("observed") or {}).get("public_object_id")):
                    raise ValueError("CONTROLLED_NO_WRITE_CONTRADICTORY_PUBLIC_EVIDENCE")
                if value.get("dispatch_id") != dispatch_id or value.get("destination") != dispatch["platform"]:
                    raise ValueError("CONTROLLED_NO_WRITE_READBACK_BINDING_REQUIRED")
                typed = (value.get("readback_status") == CONTROLLED_NO_PUBLIC_WRITE
                    and value.get("verified") is False and value.get("public_write_performed") is False)
                historical_fixture = (dispatch["status"] == "DISPATCH_CONFIRMED_NO_WRITE"
                    and str(basis["package_identity"]).startswith("controlled-")
                    and controlled_actor and value.get("verified") is True)
                matched = matched or typed or bool(historical_fixture)
                originals.append({"readback_id": row["readback_id"], "sha256": _hash(row["readback_data"])})
            if not matched:
                raise ValueError("CONTROLLED_NO_WRITE_ORIGINAL_EVIDENCE_REQUIRED")
            evidence = {"schema_version": "contentops.controlled_no_write_reconciliation.v1",
                "dispatch_id": dispatch_id, "destination": dispatch["platform"],
                "outbox_message_id": message["message_id"], "original_payload_sha256": _hash(message["payload"]),
                "original_dispatch_status": dispatch["status"], "original_readbacks": originals,
                "verified": False, "public_write_performed": False, "real_publication": False,
                "reason": "Terminal controlled no-write dispatch has no public object; retain fixture evidence and close its stale outbox status."}
            payload = _canonical_json(evidence)
            readback_id = "readback_controlled_no_write_" + _hash(payload)[:32]
            conn.execute("INSERT OR IGNORE INTO readbacks(readback_id,dispatch_id,readback_data,read_at) VALUES(?,?,?,?)",
                (readback_id, dispatch_id, payload, self._clock().isoformat()))
            conn.execute("UPDATE outbox_messages SET status=? WHERE message_id=?", (CONTROLLED_NO_PUBLIC_WRITE, message["message_id"]))
            conn.execute("UPDATE reconciliations SET status=? WHERE reconciliation_id=?", (RECONCILED_CONTROLLED_NO_WRITE, reconciliation_id))
            conn.commit()
            return {"dispatch_id": dispatch_id, "message_id": message["message_id"],
                "status": CONTROLLED_NO_PUBLIC_WRITE, "reconciliation_status": RECONCILED_CONTROLLED_NO_WRITE,
                "readback_id": readback_id, "publish_called": False, "provider_calls": 0,
                "public_write_performed": False, "real_publication": False}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def reconcile_owner_removed_object(self, dispatch_id: str, *, disposition: str,
                                       observation: Mapping[str, Any]) -> dict[str, Any]:
        """Append the owner's cleanup observation and retire its exact historical send.

        A posting-list observation is recorded as reported removal, not invented exact
        object readback. IDs, prior success/ambiguity and original readbacks survive.
        Neither removal nor a deliberately retained draft grants retry permission.
        """
        dispatch = self.store.get_platform_dispatch(dispatch_id)
        if disposition not in OWNER_RETIRED_STATUSES or not dispatch:
            raise ValueError("EXACT_OWNER_REMOVAL_DISPOSITION_REQUIRED")
        message = self.store.get_outbox_message(dispatch["message_id"])
        observed = dict(observation)
        if (dispatch["status"] in {UNKNOWN_WRITE, ATTEMPT_STARTED, NATIVE_NEO_PENDING}
                and observed.get("exact_object_absence_verified") is not True):
            raise ValueError("AMBIGUOUS_OBJECT_REQUIRES_EXACT_READBACK")
        if (disposition == OWNER_RETAINED_DRAFT_NO_PUBLISH
                and dispatch["status"] not in {RECONCILED_ABSENT_SAFE_TO_RETRY, OWNER_RETAINED_DRAFT_NO_PUBLISH}):
            raise ValueError("EXACT_RECONCILED_DRAFT_REQUIRED")
        if (not message or observed.get("destination") != message["destination"]
                or observed.get("public_object_id") != dispatch.get("public_object_id")
                or not dispatch.get("public_object_id")
                or not all(observed.get(k) for k in ("authority_ref", "observation_ref", "observed_at_utc", "observation_basis"))):
            raise ValueError("OWNER_REMOVAL_EXACT_OBJECT_AND_PROVENANCE_REQUIRED")
        stamp = datetime.fromisoformat(observed["observed_at_utc"].replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp > self._clock() + timedelta(seconds=30):
            raise ValueError("OWNER_REMOVAL_OBSERVATION_CLOCK_INVALID")
        readback_id = "owner-removal-" + _hash(_canonical_json([dispatch_id, disposition, observed]))
        existing = next((r for r in self.store.list_readbacks_for_dispatch(dispatch_id)
                         if r["readback_id"] == readback_id), None)
        reconciliation_id = "reconciliation_" + dispatch_id.removeprefix("dispatch_")
        prior = next((r for r in self.store.get_reconciliations_for_work_item(message["work_item_id"])
                      if r["reconciliation_id"] == reconciliation_id), None)
        if not existing:
            if dispatch["status"] in OWNER_RETIRED_STATUSES:
                raise ValueError("OWNER_REMOVAL_ALREADY_RECORDED_USE_ORIGINAL_OBSERVATION")
            self.store.register_readback(readback_id=readback_id, dispatch_id=dispatch_id,
                readback_data=_canonical_json({"schema_version": "contentops.owner_removal_observation.v1",
                    "disposition": disposition, "observation": observed,
                    "previous_dispatch": dispatch, "previous_reconciliation": prior,
                    "exact_object_absence_independently_verified": observed.get("exact_object_absence_verified") is True,
                    "retry_permitted": False}))
        elif json.loads(existing["readback_data"])["disposition"] != disposition:
            raise ValueError("OWNER_REMOVAL_OBSERVATION_CHANGED")
        if prior is None:
            self.store.register_reconciliation(reconciliation_id=reconciliation_id,
                work_item_id=message["work_item_id"], status=disposition)
        else:
            self.store.set_reconciliation_status(reconciliation_id, disposition)
        self.store.set_dispatch_status(dispatch_id, disposition)
        self.store.set_outbox_status(message["message_id"], disposition)
        return {"dispatch_id": dispatch_id, "public_object_id": dispatch["public_object_id"],
                "public_object_url": dispatch.get("public_object_url"), "status": disposition,
                "readback_id": readback_id, "retry_permitted": False, "provider_calls": 0}

    @staticmethod
    def _survivor_dispatch_id(original_id, object_id):
        return original_id + "_observed_" + _hash(str(object_id))[:16]

    @classmethod
    def effective_dispatch(cls, original, dispatches):
        """Resolve an observed survivor without changing the removed original identity."""
        if original.get("platform") != "telegram" or original.get("status") not in OWNER_RETIRED_STATUSES:
            return original
        candidates = [d for d in dispatches if d.get("message_id") == original.get("message_id")
            and d.get("platform") == "telegram" and d.get("status") == DISPATCH_CONFIRMED
            and d.get("public_object_id") and d.get("dispatch_id") == cls._survivor_dispatch_id(
                original["dispatch_id"], d["public_object_id"])]
        if len(candidates) != 1:
            return original
        return {**candidates[0], "original_dispatch_id": original["dispatch_id"],
                "original_public_object_id": original.get("public_object_id")}

    def reconcile_existing_duplicate_survivor(self, dispatch_id, *, observation):
        """Admit one actually observed Telegram duplicate; never send or replace IDs."""
        original = self.store.get_platform_dispatch(dispatch_id) or {}
        message = self.store.get_outbox_message(original.get("message_id", ""))
        if not message or original.get("platform") != "telegram" or not original.get("public_object_id"):
            raise ValueError("EXACT_ORIGINAL_TELEGRAM_DISPATCH_REQUIRED")
        intent = json.loads(message["payload"])
        proof = dict(observation)
        object_id = str(proof.get("public_object_id") or "")
        from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import _durable_intent_inputs
        data = _durable_intent_inputs(intent)
        expected = str((intent.get("native_payload") or {}).get("text") or intent.get("payload") or "")
        observed_at = _parse_utc(proof.get("observed_at_utc"))
        if (not object_id.isdigit() or object_id == original["public_object_id"]
                or proof.get("public_object_url") != "https://t.me/CapitalChronicle/" + object_id
                or proof.get("observed_identity") != "@CapitalChronicle"
                or proof.get("observed_text") not in {expected, data["payloads"]["telegram"]["text"]}
                or not expected or proof.get("photo_pixels_inspected") is not True
                or proof.get("media_sha256") not in {a["sha256"] for a in data["media_assets"]}
                or proof.get("canonical_url") != intent.get("canonical_url")
                or str(intent.get("canonical_url") or "") not in str(proof.get("observed_text") or "")
                or proof.get("removed_object_id") != original["public_object_id"]
                or proof.get("removed_object_absence_verified") is not True
                or proof.get("tool_name") != "mcp__browseros_neo__run"
                or not all(proof.get(k) for k in ("owner_authority_ref", "observation_ref", "observation_source"))
                or observed_at is None or not timedelta(0) <= self._clock() - observed_at <= timedelta(minutes=5)):
            raise ValueError("EXACT_CURRENT_DUPLICATE_SURVIVOR_PROOF_REQUIRED")
        if self._confirmed_canonical_url_for_work_item(intent["work_item_id"], plan_hash=intent["plan_hash"]) != intent["canonical_url"]:
            raise ValueError("SURVIVOR_CANONICAL_IDENTITY_REQUIRED")
        survivor_id = self._survivor_dispatch_id(dispatch_id, object_id)
        existing = self.store.get_platform_dispatch(survivor_id)
        if existing:
            return {"dispatch_id": survivor_id, "public_object_id": object_id,
                    "public_object_url": existing["public_object_url"], "new_posts": 0, "reused": True}
        self.reconcile_owner_removed_object(dispatch_id, disposition=EXTERNAL_REMOVAL_REPORTED_NO_RETRY,
            observation={"destination": "telegram", "public_object_id": original["public_object_id"],
                "authority_ref": proof["owner_authority_ref"], "observation_ref": proof["observation_ref"],
                "observed_at_utc": proof["observed_at_utc"], "observation_basis": proof["observation_source"],
                "exact_object_absence_verified": True})
        self.store.register_platform_dispatch(dispatch_id=survivor_id, message_id=message["message_id"],
            platform="telegram", status=DISPATCH_CONFIRMED, public_object_id=object_id,
            public_object_url=proof["public_object_url"])
        self.store.register_readback(readback_id="observed-survivor-" + _hash(_canonical_json(proof)),
            dispatch_id=survivor_id, readback_data=_canonical_json({"original_dispatch_id": dispatch_id,
                "observation": proof, "readback": {"verified": True, "identity_match": True,
                    "observed_public_object_id": object_id, "observed_public_object_url": proof["public_object_url"]}}))
        self.store.register_reconciliation(reconciliation_id="reconciliation_" + survivor_id.removeprefix("dispatch_"),
            work_item_id=intent["work_item_id"], status=RECONCILED_CONFIRMED)
        return {"dispatch_id": survivor_id, "original_dispatch_id": dispatch_id, "public_object_id": object_id,
                "public_object_url": proof["public_object_url"], "new_posts": 0, "reused": False}

    def _dated_distribution_message(self, message):
        """Resolve an accepted append-only amendment while retaining original intent bytes."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        row = self.store.get_outbox_message("native-dated-distribution-" + sha256_of(message["message_id"]))
        if not row:
            return message
        amendment = json.loads(row["payload"])
        original = self.store.get_outbox_message(message["message_id"])
        if not original or amendment["original_intent_sha256"] != sha256_of(json.loads(original["payload"])):
            raise ValueError("DATED_DISTRIBUTION_ORIGINAL_INTENT_CHANGED")
        from live_contentops.native_desktop_editorial_v1 import dated_distribution_recovery_acceptance
        recovery, _ = dated_distribution_recovery_acceptance(self.store,
            run_id=message["work_item_id"], reference=amendment["review_reference"])
        intent = json.loads(original["payload"])
        destination = message["destination"]
        if destination not in recovery["payloads"] or intent["plan_hash"] != recovery["plan_hash"]:
            raise ValueError("DATED_DISTRIBUTION_EXACT_DESTINATION_REQUIRED")
        payload = recovery["payloads"][destination]
        intent.update(native_payload=payload, payload=payload["text"],
            dated_distribution_recovery=amendment["review_reference"])
        intent["destination_plan"] = {**intent["destination_plan"], "payload_hash": sha256_of(payload),
            "payload_hash_kind": "OWNER_APPROVED_DATED_DISTRIBUTION"}
        if destination == "linkedin" and recovery.get("transport_override") == "BROWSEROS_NEO_MCP":
            intent["destination_plan"]["transport_type"] = "BROWSEROS_NEO_MCP"
        return {**original, "payload": _canonical_json(intent)}

    def _reader_presentation_intent(self, message, reference):
        from live_contentops.event_pack_v1 import require_mutable
        require_mutable(json.loads(message["payload"]))
        from live_contentops.native_desktop_editorial_v1 import reader_presentation_acceptance
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        revision, view, acceptance = reader_presentation_acceptance(self.store,
            run_id=message["work_item_id"], reference=reference)
        destination = message["destination"]
        company_repair = destination == "linkedin_company" and revision.get("policy") == "JIM_CC247_REVIEWED_MEDIA_REPAIR"
        identity = revision["objects"]["linkedin" if company_repair else destination]
        source_intent = json.loads(message["payload"])
        if (identity["message_id"] != message["message_id"] and not (company_repair
                and source_intent.get("company_copy_of_message_id") == identity["message_id"])):
            raise ValueError("READER_REVISION_EXACT_MESSAGE_REQUIRED")
        intent = json.loads(self._dated_distribution_message(message)["payload"])
        from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import _durable_intent_inputs
        retained_media = _durable_intent_inputs(intent).get("media_assets", [])
        if revision.get("policy") in _READER_MEDIA_REVISION_POLICIES:
            retained_media = view.get("media_assets", [])
        if destination == "substack":
            from live_contentops.v1_simple_gemini_newsroom_v1 import _reader_safe_native_article
            article = _reader_safe_native_article(view["article"], article_mode=view["article"].get("resolved_article_mode", ""))
            payload = {"title": article["title"], "subtitle": article["subtitle"], "body_markdown": article["substack_body_markdown"]}
        else:
            payload = revision["payloads"]["linkedin" if company_repair else destination]
        intent.update(native_payload=payload, payload=payload.get("text") or payload["body_markdown"],
            media_assets=retained_media,
            reader_presentation_article=view["article"],
            reader_presentation_review=reference, removed_reader_text=[
                m[0] for m in re.finditer(r"Reporting as of [^\n]+?\d{4}\.", revision["body_before"])])
        intent["destination_plan"] = {**intent["destination_plan"], "payload_hash": sha256_of(payload),
            "payload_hash_kind": "SAME_MAX_REVIEWED_PRESENTATION"}
        if company_repair:
            intent["owner_authority_ref"] = "human:BACKLOG_CC247"
        if destination == "linkedin" and revision.get("policy") == "JIM_CC247_REVIEWED_MEDIA_REPAIR":
            intent["destination_plan"]["transport_type"] = "BROWSEROS_NEO_MCP"
        return intent, revision, view, acceptance

    def _effective_message(self, message):
        return self._resolve_reader_presentation(message)[0]

    def _resolve_reader_presentation(self, message):
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        key = "native-reader-presentation-" + sha256_of(message["message_id"])
        row = self.store.get_outbox_message(key)
        reference = self.store.get_outbox_message(key + "-cc425-reference")
        if reference and reference["status"] == "PRESENTATION_EDIT_CONFIRMED":
            row = reference
        if not row or row["status"] not in {"PRESENTATION_EDIT_CONFIRMED", "PRESENTATION_MEDIA_BOUND"}:
            return self._dated_distribution_message(message), False
        edit = json.loads(row["payload"])
        intent, _, _, _ = self._reader_presentation_intent(message, edit["review_reference"])
        return {**message, "payload": _canonical_json(intent)}, row["status"] == "PRESENTATION_EDIT_CONFIRMED"

    def continue_reader_derivative(self, *, work_item_id, destination, review_reference):
        """Continue one exact amended social obligation through this coordinator.

        Confirmed objects are edited, uncertain attempts are read back against their
        original bytes, and only a never-attempted message can make a first send.
        Caller retains the existing newsroom lease and native executor binding.
        """
        from live_contentops.native_desktop_editorial_v1 import reader_presentation_acceptance
        from live_contentops.release_chart_revision_v1 import DERIVATIVE_POLICY, MEDIA_REPAIR_POLICY, SOCIAL_DESTINATIONS
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        if destination not in SOCIAL_DESTINATIONS or self._mode() != "AUTONOMOUS_DEFAULT":
            raise ValueError("DERIVATIVE_REVISION_LIVE_SOCIAL_SCOPE_REQUIRED")
        revision, _, acceptance = reader_presentation_acceptance(self.store,
            run_id=work_item_id, reference=review_reference)
        if revision.get("policy") not in {DERIVATIVE_POLICY, MEDIA_REPAIR_POLICY}:
            raise ValueError("DERIVATIVE_REVISION_EXACT_MEDIA_REVIEW_REQUIRED")
        canonical_id = revision["objects"]["substack"]["message_id"]
        canonical_note = self.store.get_outbox_message("native-reader-presentation-" + sha256_of(canonical_id)) or {}
        parent_note = json.loads(canonical_note.get("payload") or "{}")
        required_canonical_review = (review_reference if revision.get("policy") == MEDIA_REPAIR_POLICY
            else revision["canonical_review_reference"])
        if (revision.get("policy") != MEDIA_REPAIR_POLICY and (canonical_note.get("status") != "PRESENTATION_EDIT_CONFIRMED"
                or parent_note.get("review_reference") != required_canonical_review)):
            raise ValueError("DERIVATIVE_REVISION_CANONICAL_EDIT_READBACK_REQUIRED")
        ids = self._ids(work_item_id, revision["plan_hash"], destination)
        dispatch = self.store.get_platform_dispatch(ids["dispatch_id"])
        if revision.get("policy") == MEDIA_REPAIR_POLICY and dispatch and dispatch.get("status") in {
                EXTERNAL_REMOVAL_REPORTED_NO_RETRY, DERIVATIVE_EXPIRED_STALE_NO_WRITE, RECONCILED_ABSENT_SAFE_TO_RETRY,
                DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE}:
            if destination in {"facebook_page", "instagram_business", "youtube", "linkedin"}:
                return self.complete_dated_distribution_recovery(ids["message_id"], review_reference=review_reference)
            if dispatch["status"] == EXTERNAL_REMOVAL_REPORTED_NO_RETRY:
                return self.repost_after_owner_removal(ids["message_id"], review_reference=review_reference)
        superseded = []
        native_pending_resume = False
        if dispatch and dispatch.get("status") == NATIVE_NEO_PENDING:
            executor = getattr(getattr(self.transport_runtime, "_neo_transport", None), "native_executor", None)
            pending = [p for p in executor.pending() if p["request"].get("action") == "PUBLISH"
                and p["request"].get("dispatch_attempt_identity") == ids["dispatch_id"]] if executor else []
            if (not pending or any(p["action_claimed"] for p in pending)):
                return {**self.readback_existing_dispatch(ids["dispatch_id"]), "amendment_bound": False}
            from live_contentops.neo_destination_handoff_v1 import _payload_binding
            message = self.store.get_outbox_message(ids["message_id"])
            current_intent, _, _, _ = self._reader_presentation_intent(message, review_reference)
            current_payload, current_content = _payload_binding(current_intent, destination)
            native_pending_resume = True
            superseded = [executor._key(p["request"]["request_sha256"], "request") for p in pending
                if p["request"].get("native_payload") != current_payload
                or p["request"].get("content_binding") != current_content]
        if dispatch and dispatch.get("status") in {UNKNOWN_WRITE, ATTEMPT_STARTED}:
            # Do not overlay amended content onto an unresolved original attempt.
            return {**self.readback_existing_dispatch(ids["dispatch_id"]), "amendment_bound": False}
        key = "native-reader-presentation-" + sha256_of(ids["message_id"])
        bound = self.store.get_outbox_message(key)
        if dispatch and dispatch.get("status") == DISPATCH_CONFIRMED:
            if bound and bound.get("status") == "PRESENTATION_MEDIA_BOUND":
                # It was first-sent with this amendment, so never send/edit twice.
                if json.loads(bound["payload"]).get("review_reference") != review_reference:
                    raise ValueError("DERIVATIVE_REVISION_EXISTING_BINDING_CHANGED")
                return {"status": DISPATCH_CONFIRMED, "publish_called": False,
                    "edit_called": False, "new_post_calls": 0, "dispatch_id": ids["dispatch_id"]}
            original = self.store.get_outbox_message(ids["message_id"])
            from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import _durable_intent_inputs
            original_payload = _durable_intent_inputs(json.loads(self._dated_distribution_message(original)["payload"]))["payloads"][destination]
            if revision["payloads"][destination] == original_payload:
                return {**self.readback_existing_dispatch(ids["dispatch_id"]),
                    "edit_called": False, "new_post_calls": 0, "unchanged_reviewed_copy_retained": True}
            return self.amend_reader_presentation(ids["dispatch_id"], review_reference=review_reference)
        if dispatch and not native_pending_resume:
            return {"status": "DERIVATIVE_REVISION_PRIOR_ATTEMPT_REQUIRES_EXPLICIT_RECOVERY",
                "prior_status": dispatch["status"], "publish_called": False,
                "dispatch_id": ids["dispatch_id"]}
        message = self.store.get_outbox_message(ids["message_id"])
        if not message:
            intent = revision.get("missing_intents", {}).get(destination)
            if not intent:
                raise ValueError("DERIVATIVE_REVISION_ORIGINAL_INTENT_REQUIRED")
            self.store.register_outbox_message(message_id=ids["message_id"], work_item_id=work_item_id,
                destination=destination, payload=_canonical_json(intent), status="READY")
            message = self.store.get_outbox_message(ids["message_id"])
        note = {"run_id": work_item_id, "destination": destination, "public_message_id": ids["message_id"],
            "original_intent_sha256": sha256_of(json.loads(message["payload"])),
            "review_reference": review_reference, "acceptance": acceptance}
        if bound and json.loads(bound["payload"]) != note:
            # A newly accepted review can replace the internal selection before
            # its first send. Claimed/uncertain and confirmed sends returned above;
            # original intents and both immutable review returns remain retained.
            self.store.finalize_outbox_payload_before_dispatch(message_id=key,
                payload=_canonical_json(note), status="PRESENTATION_MEDIA_BOUND")
        if not bound:
            self.store.register_outbox_message(message_id=key, work_item_id=work_item_id,
                destination="internal:native-reader-presentation", payload=_canonical_json(note),
                status="PRESENTATION_MEDIA_BOUND")
        for request_key in superseded:
            # Same newsroom lease: cancel only unclaimed old-revision requests.
            # Retain their bytes; begin() rejects them even if an old tool id leaks.
            self.store.set_outbox_status(request_key, "NATIVE_NEO_SUPERSEDED")
        canonical_url = revision["objects"]["substack"]["public_object_url"]
        return self._dispatch_message(message, canonical_url=canonical_url)

    def restore_approved_presentation(self, dispatch_id):
        """Repair browser assembly to the unchanged approved copy/media on the same post."""
        from live_contentops.approved_presentation_restore_v1 import restore_intent
        if self._mode() != "AUTONOMOUS_DEFAULT":
            raise ValueError("APPROVED_PRESENTATION_LIVE_MODE_REQUIRED")
        intent = restore_intent(self.store, dispatch_id)
        from live_contentops.event_pack_v1 import require_mutable
        require_mutable(intent)
        dispatch = self.store.get_platform_dispatch(dispatch_id)
        destination = dispatch['platform']
        authorization = {"schema_version": "contentops.canonical_machine_authorization.v1",
            "operating_mode": self._mode(), "work_item_id": intent["work_item_id"],
            "destination": destination, "payload_hash": intent["destination_plan"]["payload_hash"],
            "dispatch_attempt_identity": dispatch_id, "action": "EDIT_EXISTING"}
        raw = self.transport_runtime._neo_transport.amend_existing(destination=destination, intent=intent,
            public_object_id=dispatch["public_object_id"], public_object_url=dispatch["public_object_url"],
            authorization_context=authorization)
        observed = self.transport_runtime._neo_transport.readback(destination=destination, intent=intent,
            public_object_id=dispatch["public_object_id"], public_object_url=dispatch["public_object_url"])
        return {"edit": raw, "readback": observed, "new_post_calls": 0}

    def update_pinned_result_scorecard(self, export, *, now=None, api=None):
        """CC-394: maintain the one Telegram record through this public-write owner."""
        from live_contentops.pinned_result_scorecard_v1 import update_scorecard
        return update_scorecard(self, export, now=now, api=api)

    def amend_reader_presentation(self, dispatch_id, *, review_reference):
        """Edit the reviewed existing object once; all uncertain outcomes are readback-only."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        dispatch = self.store.get_platform_dispatch(dispatch_id) or {}
        message = self.store.get_outbox_message(str(dispatch.get("message_id") or ""))
        if not message or dispatch.get("status") != DISPATCH_CONFIRMED or self._mode() != "AUTONOMOUS_DEFAULT":
            raise ValueError("READER_REVISION_CURRENT_LIVE_CONFIRMED_OBJECT_REQUIRED")
        intent, revision, view, acceptance = self._reader_presentation_intent(message, review_reference)
        destination = message["destination"]
        key = "native-reader-presentation-" + sha256_of(message["message_id"])
        from live_contentops.cpi_reaction_page_v1 import LINK_POLICY
        if revision.get("policy") == LINK_POLICY:
            previous = self.store.get_outbox_message(key)
            if previous:
                previous_note = json.loads(previous["payload"])
                if (previous["status"] != "PRESENTATION_EDIT_CONFIRMED"
                        or previous_note.get("article", {}).get("substack_body_markdown") != revision["body_before"]
                        or previous_note.get("public_object_id") != dispatch["public_object_id"]
                        or previous_note.get("public_object_url") != dispatch["public_object_url"]):
                    raise ValueError("CPI_REFERENCE_PRIOR_EDIT_MUST_BE_CONFIRMED_AND_UNCHANGED")
            # Preserve the completed earlier edit and its recovery bytes.
            # This exact append is selected only after its own strict readback.
            key += "-cc425-reference"
        canonical_id = revision["objects"]["substack"]["message_id"]
        if destination != "substack":
            canonical_edit = self.store.get_outbox_message("native-reader-presentation-" + sha256_of(canonical_id)) or {}
            if (revision.get("policy") != "JIM_CC247_REVIEWED_MEDIA_REPAIR"
                    and canonical_edit.get("status") != "PRESENTATION_EDIT_CONFIRMED"):
                return {"status": "READER_REVISION_CANONICAL_EDIT_READBACK_REQUIRED", "edit_called": False}
        note = {"run_id": intent["work_item_id"], "article_identity": revision["article_identity"],
            "destination": destination, "public_message_id": message["message_id"],
            "original_intent_sha256": sha256_of(json.loads(message["payload"])),
            "review_reference": review_reference, "acceptance": acceptance,
            "public_object_id": dispatch["public_object_id"], "public_object_url": dispatch["public_object_url"],
            "article": view["article"] if destination == "substack" else None,
            "payload": intent["native_payload"], "prior_revision": revision["prior_revision"]}
        prior = self.store.get_outbox_message(key)
        if prior and json.loads(prior["payload"]) != note:
            raise ValueError("READER_REVISION_EXISTING_EDIT_IDENTITY_CHANGED")
        if prior and prior["status"] == "PRESENTATION_EDIT_CONFIRMED":
            return {"status": "PRESENTATION_EDIT_CONFIRMED", "edit_called": False, "new_post_calls": 0}
        changes_media = revision.get("policy") in _READER_MEDIA_REVISION_POLICIES
        if not prior:
            if changes_media:
                from .publication_image_contract_v1 import validate_write, write_refusal
                try:
                    validate_write(self, intent, destination)
                except Exception as error:
                    refusal = write_refusal(error)
                    result = {"action": "EDIT_EXISTING", "status": DEFINITE_NO_WRITE,
                        "reason_code": str(refusal), "image_contract_details": refusal.details,
                        "edit_called": False, "new_post_calls": 0}
                    self.store.register_readback(readback_id=key + "-refused-" + sha256_of([review_reference, result]),
                        dispatch_id=dispatch_id, readback_data=_canonical_json(result))
                    return result
            # Previously bound edits retain their exact requests and readback path.
            self.store.register_outbox_message(message_id=key, work_item_id=intent["work_item_id"],
                destination="internal:native-reader-presentation", payload=_canonical_json(note), status="PRESENTATION_EDIT_PENDING")
        if self.readiness_manager is not None:
            ready = self.readiness_manager.verify_destination_jit(destination, reason="PUBLICATION", persist=True)
            if ready.get("readiness_state") not in READY_STATES or (ready.get("identity_match") is False
                    # CC-283: the composed run checks the account at the action; none was observed yet.
                    and ready.get("readiness_state") != "READY_IDENTITY_AT_ACTION"):
                return {"status": "READER_REVISION_IDENTITY_NOT_READY", "edit_called": False}
        authorization = {"schema_version": "contentops.canonical_machine_authorization.v1",
            "operating_mode": self._mode(), "work_item_id": intent["work_item_id"], "destination": destination,
            "payload_hash": intent["destination_plan"]["payload_hash"], "dispatch_attempt_identity": dispatch_id,
            "action": "EDIT_EXISTING"}
        attempted = any(r["readback_id"] == key + "-api-started" for r in self.store.list_readbacks_for_dispatch(dispatch_id))
        raw = {"status": "READBACK_ONLY_AFTER_EDIT_ATTEMPT"}
        if not attempted:
            if destination in {"facebook_page", "discord"}:
                self.store.register_readback(readback_id=key + "-api-started", dispatch_id=dispatch_id,
                    readback_data=_canonical_json({"action": "EDIT_EXISTING", "public_object_id": dispatch["public_object_id"]}))
            raw = self.transport_runtime.amend_reader_presentation(destination=destination, intent=intent,
                public_object_id=dispatch["public_object_id"], public_object_url=dispatch["public_object_url"],
                authorization_context=authorization)
        # Native executor claims fence browser edits, including restart after a lost return.
        observed = self.transport_runtime.readback(destination=destination, intent=intent,
            public_object_id=dispatch["public_object_id"], public_object_url=dispatch["public_object_url"])
        verified = observed.get("verified") is True
        self.store.register_readback(readback_id=key + "-observed-" + sha256_of(observed), dispatch_id=dispatch_id,
            readback_data=_canonical_json({"action": "EDIT_EXISTING", "result": raw, "readback": observed}))
        if verified and changes_media:
            from live_contentops.article_publication_quality_v1 import observe_published_images
            try:
                observe_published_images(self, intent, dispatch, observed_url=dispatch["public_object_url"],
                    published_at_utc=observed.get("observed_at_utc") or self._clock().isoformat(),
                    presentation_edit=True)
            except (ValueError, OSError, KeyError, TypeError) as error:
                self.store.register_incident(incident_id="image-register-edit-" + sha256_of([key, review_reference]),
                    work_item_id=intent["work_item_id"], severity="IMAGE_REGISTER_SYNC",
                    description=_canonical_json({"policy": "JIM_DECISION_93", "cause": type(error).__name__}))
        if verified:
            self.store.set_outbox_status(key, "PRESENTATION_EDIT_CONFIRMED")
        return {"status": "PRESENTATION_EDIT_CONFIRMED" if verified else "UNKNOWN_EDIT_READBACK_REQUIRED",
            "edit_called": not attempted, "verified": verified, "new_post_calls": 0, "readback": observed}

    def _intent_registration(self, destination, intent):
        registration = registration_for_destination(destination)
        if destination == "x" and intent.get("x_api_mention"):
            from live_contentops.sourced_replies_v1 import validate_intent
            from live_contentops.x_mention_responder_v1 import api_registration
            row = validate_intent(self.store, intent)
            if (row.get("x_api_mention") != intent["x_api_mention"] or
                    intent.get("destination_plan", {}).get("transport_type") != "X_OFFICIAL_API"):
                raise ValueError("X_API_EXACT_MENTION_BINDING_REQUIRED")
            return api_registration()
        if (destination == "linkedin_company" and intent.get("routine_company_copy") is True
                and not intent.get("dated_distribution_recovery")
                and not intent.get("reader_presentation_review")
                and intent.get("company_copy_of_message_id") == self._ids(
                    intent.get("work_item_id"), intent.get("plan_hash"), "linkedin")["message_id"]):
            return registration  # Same plan's reviewed LinkedIn copy (routine company page).
        if destination == "linkedin_company" and intent.get("cc684_linkedin") and intent.get("plan_status_post"):
            return registration  # The plan-state owner validates this exact destination copy.
        if destination == "linkedin_company":
            if intent.get("reader_presentation_review") and intent.get("owner_authority_ref") == "human:BACKLOG_CC247":
                from live_contentops.native_desktop_editorial_v1 import reader_presentation_acceptance
                from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
                revision, _, _ = reader_presentation_acceptance(self.store, run_id=intent["work_item_id"],
                    reference=intent["reader_presentation_review"])
                source_id = self._ids(intent["work_item_id"], revision["plan_hash"], "linkedin")["message_id"]
                if (revision.get("policy") != "JIM_CC247_REVIEWED_MEDIA_REPAIR"
                        or intent.get("company_copy_of_message_id") != source_id
                        or intent.get("native_payload") != revision["payloads"]["linkedin"]
                        or intent.get("canonical_url") != revision["objects"]["substack"]["public_object_url"]
                        or intent.get("destination_plan", {}).get("payload_hash") != sha256_of(intent["native_payload"])):
                    raise ValueError("LINKEDIN_COMPANY_EXACT_REVIEWED_COPY_REQUIRED")
                return registration
            from live_contentops.native_desktop_editorial_v1 import dated_distribution_recovery_acceptance
            reference = intent.get("dated_distribution_recovery")
            if not reference:
                raise ValueError("LINKEDIN_COMPANY_EXPLICIT_SAME_REVIEW_REQUIRED")
            recovery, _ = dated_distribution_recovery_acceptance(self.store,
                run_id=intent["work_item_id"], reference=reference)
            source_id = self._ids(intent["work_item_id"], recovery["plan_hash"], "linkedin")["message_id"]
            source = self.store.get_outbox_message(source_id)
            original = json.loads(source["payload"]) if source else {}
            from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
            reviewed_payload = recovery["payloads"]["linkedin"]
            if intent.get("reader_presentation_review"):
                from live_contentops.native_desktop_editorial_v1 import reader_presentation_acceptance
                revision, _, _ = reader_presentation_acceptance(self.store, run_id=intent["work_item_id"],
                    reference=intent["reader_presentation_review"])
                reviewed_payload = revision["payloads"]["linkedin_company"]
            if (recovery.get("recipients", {}).get(destination) != registration.expected_identity
                    or recovery.get("original_intent_sha256", {}).get("linkedin") != sha256_of(original)
                    or intent.get("company_copy_of_message_id") != source_id
                    or intent.get("native_payload") != reviewed_payload
                    or intent.get("payload") != reviewed_payload["text"]
                    or intent.get("canonical_url") != recovery["canonical_url"]
                    or intent.get("plan_hash") != recovery["plan_hash"]
                    or intent.get("owner_authority_ref") != recovery["owner_authority_ref"]
                    or intent.get("destination_plan", {}).get("payload_hash") != sha256_of(intent.get("native_payload"))):
                raise ValueError("LINKEDIN_COMPANY_EXACT_REVIEWED_COPY_REQUIRED")
        if (destination == "linkedin" and
                (intent.get("reader_presentation_review") or intent.get("dated_distribution_recovery"))
                and intent.get("destination_plan", {}).get("transport_type") == "BROWSEROS_NEO_MCP"):
            from dataclasses import replace
            if intent.get("reader_presentation_review"):
                from live_contentops.native_desktop_editorial_v1 import reader_presentation_acceptance
                revision, _, _ = reader_presentation_acceptance(self.store, run_id=intent["work_item_id"],
                    reference=intent["reader_presentation_review"])
                if revision.get("policy") == "JIM_CC247_REVIEWED_MEDIA_REPAIR":
                    return replace(registration, transport_type="BROWSEROS_NEO_MCP",
                        adapter="neo_destination_handoff_v1.NeoDestinationHandoff")
            from live_contentops.native_desktop_editorial_v1 import dated_distribution_recovery_acceptance
            reference = intent.get("dated_distribution_recovery")
            if not reference:
                raise ValueError("LINKEDIN_NEO_EXPLICIT_REVIEWED_RECOVERY_REQUIRED")
            recovery, _ = dated_distribution_recovery_acceptance(self.store,
                run_id=intent["work_item_id"], reference=reference)
            if recovery.get("transport_override") != "BROWSEROS_NEO_MCP" or recovery.get("recipients", {}).get("linkedin") != "linkedin:jimcc":
                raise ValueError("LINKEDIN_NEO_EXACT_RECIPIENT_REQUIRED")
            registration = replace(registration, transport_type="BROWSEROS_NEO_MCP",
                adapter="neo_destination_handoff_v1.NeoDestinationHandoff")
        if destination == "linkedin" and intent.get("destination_plan", {}).get("transport_type") == "OFFICIAL_MEMBER_API":
            from dataclasses import replace
            legacy_neo = getattr(self.transport_runtime, "retained_linkedin_neo_request", None)
            if not callable(legacy_neo) or not legacy_neo(intent):
                registration = replace(registration, transport_type="OFFICIAL_MEMBER_API",
                    adapter="linkedin_official_member_api_v1.LinkedInOfficialMemberApiTransportV1")
        return registration

    def reconcile_owner_confirmed_linkedin_absence(self, dispatch_id, *, owner_authority_ref, request_hash=None):
        """Combine Jim's absence report with a fresh, loaded own-profile Neo readback."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        from live_contentops.neo_destination_handoff_v1 import ROOTS
        dispatch = self.store.get_platform_dispatch(dispatch_id) or {}
        message = self.store.get_outbox_message(dispatch.get("message_id", ""))
        if (not message or message["destination"] != "linkedin" or dispatch.get("public_object_id")
                or dispatch.get("public_object_url") or dispatch.get("status") != UNKNOWN_WRITE
                or not str(owner_authority_ref).startswith("human:")):
            raise ValueError("LINKEDIN_EXACT_UNIDENTIFIED_UNKNOWN_AND_OWNER_REPORT_REQUIRED")
        if self._retry_already_attempted(dispatch_id):
            return {"status": "LINKEDIN_OWNER_REPORT_PREDATES_RETRY_READBACK_REQUIRED", "publish_called": False}
        original = json.loads(message["payload"])
        context = {"dispatch_id": dispatch_id, "original_intent_sha256": sha256_of(original),
            "owner_authority_ref": owner_authority_ref, "owner_reported_absent": True,
            "profile_url": ROOTS["linkedin"], "observation_epoch": int(self._clock().timestamp()) // 300}
        transport = getattr(self.transport_runtime, "_neo_transport", None)
        executor = getattr(transport, "native_executor", None)
        if not getattr(executor, "native_neo_protocol", False) or executor.operation_id != message["work_item_id"]:
            raise ValueError("LINKEDIN_EXACT_NATIVE_READBACK_EXECUTOR_REQUIRED")
        if request_hash:
            packet = executor._get(request_hash, "request") or {}
            previous_context = packet.get("request", {}).get("owner_absence_context") or {}
            if (packet.get("operation_id") != message["work_item_id"]
                    or {k: v for k, v in previous_context.items() if k != "observation_epoch"}
                    != {k: v for k, v in context.items() if k != "observation_epoch"}):
                raise ValueError("LINKEDIN_EXACT_PRIOR_ABSENCE_REQUEST_REQUIRED")
            context = previous_context
        request = transport.request(destination="linkedin", action="READBACK",
            intent={**original, "owner_absence_context": context})
        if request_hash:
            prior_request = packet["request"]
            # Consume the exact saved read-only return across a clock bucket.
            # Actual observation age below still decides whether absence is fresh.
            ignored = {"request_sha256", "observation_epoch", "native_invocation_id"}
            if ({k: v for k, v in request.items() if k not in ignored}
                    != {k: v for k, v in prior_request.items() if k not in ignored}):
                raise ValueError("LINKEDIN_EXACT_PRIOR_ABSENCE_REQUEST_REQUIRED")
            request = prior_request
        result = executor(request)
        observation = result.get("native_tool_observation") or {}
        observed = _parse_utc(observation.get("observed_at_utc"))
        age = (self._clock() - observed).total_seconds() if observed else -1
        text = str(result.get("observed_text") or "")
        empty_feed = (result.get("activity_feed_empty") is True and "Nothing to see for now" in text)
        # Jim's exact-object absence report does not require his entire profile
        # to be empty. Preserve the fresh own-profile check and reject a return
        # that actually contains this post's canonical URL or full headline.
        from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import _durable_intent_inputs
        payload = original.get("native_payload") or _durable_intent_inputs(original)["payloads"].get("linkedin", {})
        title = payload.get("text", "").split("\n", 1)[0]
        target_absent = (result.get("target_post_absent") is True and bool(text.strip())
            and bool(original.get("canonical_url")) and original["canonical_url"] not in text
            and bool(title.strip()) and title not in text)
        if (result.get("request_sha256") != request["request_sha256"]
                or result.get("observed_identity") != "linkedin:jimcc"
                or result.get("observed_profile_url") != ROOTS["linkedin"]
                or result.get("authenticated") is not True or result.get("activity_feed_loaded") is not True
                or not (empty_feed or target_absent)
                or observation.get("tool_name") != "mcp__browseros_neo__run"
                or observation.get("native_invocation_id") != executor.native_invocation_id
                or not result.get("native_tool_return_sha256") or not 0 <= age <= 300):
            return {"status": "LINKEDIN_ABSENCE_NOT_ESTABLISHED_READBACK_ONLY", "publish_called": False}
        self.store.register_readback(readback_id="owner-absent-" + sha256_of([context, result]),
            dispatch_id=dispatch_id, readback_data=_canonical_json({"dispatch_id": dispatch_id,
                "absence_basis": "OWNER_REPORT_AND_FRESH_LOADED_OWN_ACTIVITY", "owner_context": context,
                "native_observation": result, "readback": {"verified": False, "write_absent": True}}))
        ids = self._ids(message["work_item_id"], original["plan_hash"], "linkedin")
        self.store.register_reconciliation(reconciliation_id=ids["reconciliation_id"],
            work_item_id=message["work_item_id"], status=RECONCILED_ABSENT_SAFE_TO_RETRY)
        self.store.set_reconciliation_status(ids["reconciliation_id"], RECONCILED_ABSENT_SAFE_TO_RETRY)
        self.store.set_dispatch_status(dispatch_id, RECONCILED_ABSENT_SAFE_TO_RETRY)
        self.store.set_outbox_status(message["message_id"], RECONCILED_ABSENT_SAFE_TO_RETRY)
        return {"status": RECONCILED_ABSENT_SAFE_TO_RETRY, "publish_called": False,
            "dispatch_id": dispatch_id, "absence_basis": "OWNER_REPORT_AND_FRESH_LOADED_OWN_ACTIVITY"}

    def retry_owner_confirmed_linkedin_absence(self, dispatch_id, *, owner_authority_ref):
        """CC-179: one explicit retry of unchanged copy after Jim and Neo prove absence."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        dispatch = self.store.get_platform_dispatch(dispatch_id) or {}
        message = self.store.get_outbox_message(dispatch.get("message_id", ""))
        if (not message or message["destination"] != "linkedin" or dispatch.get("public_object_id")
                or dispatch.get("public_object_url") or dispatch.get("status") not in {
                    RECONCILED_ABSENT_SAFE_TO_RETRY, DERIVATIVE_EXPIRED_STALE_NO_WRITE}):
            return {"status": "LINKEDIN_OWNER_RETRY_EXISTING_OR_UNKNOWN_READBACK_ONLY", "publish_called": False}
        intent = json.loads(message["payload"])
        proof = False
        for row in self.store.list_readbacks_for_dispatch(dispatch_id):
            value = json.loads(row["readback_data"])
            context = value.get("owner_context", {})
            if (value.get("absence_basis") == "OWNER_REPORT_AND_FRESH_LOADED_OWN_ACTIVITY"
                    and context.get("owner_authority_ref") == owner_authority_ref
                    and context.get("owner_reported_absent") is True
                    and context.get("original_intent_sha256") == sha256_of(intent)
                    and value.get("readback", {}).get("write_absent") is True):
                proof = True
        canonical = self._confirmed_canonical_url_for_work_item(message["work_item_id"], plan_hash=intent["plan_hash"])
        if not proof or canonical != intent.get("canonical_url"):
            raise ValueError("LINKEDIN_EXACT_OWNER_ABSENCE_AND_CANONICAL_REQUIRED")
        if self._retry_already_attempted(dispatch_id):
            return {"status": "LINKEDIN_OWNER_RETRY_ALREADY_ATTEMPTED_READBACK_ONLY", "publish_called": False}
        # A generic recovery may have expired this dated retrospective. Jim's
        # explicit retry resumes its proven-absent status; it changes no copy,
        # account, transport, frozen cutoff or original approval clock.
        self.store.set_dispatch_status(dispatch_id, RECONCILED_ABSENT_SAFE_TO_RETRY)
        outcome = self._dispatch_message(message, canonical_url=canonical, explicit_reconciled_absent_retry=True)
        if outcome.get("publish_called") is True:
            self._record_retry_attempt(dispatch_id, message["work_item_id"])
        return outcome

    def publish_reviewed_linkedin_company_copy(self, *, run_id, review_reference):
        """One explicitly selected company copy of the same reviewed LinkedIn payload."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        from live_contentops.native_desktop_editorial_v1 import dated_distribution_recovery_acceptance
        from live_contentops.native_desktop_editorial_v1 import reader_presentation_acceptance
        try:
            repair, _view, accepted = reader_presentation_acceptance(self.store, run_id=run_id, reference=review_reference)
        except ValueError as exc:
            if str(exc) != "READER_REVISION_EXACT_NATIVE_REVIEW_REQUIRED":
                raise
        else:
            if repair.get("policy") != "JIM_CC247_REVIEWED_MEDIA_REPAIR":
                raise ValueError("LINKEDIN_COMPANY_EXPLICIT_SAME_REVIEW_REQUIRED")
            ids = self._ids(run_id, repair["plan_hash"], "linkedin_company")
            prior = self.store.get_outbox_message(ids["message_id"])
            dispatch = self.store.get_platform_dispatch(ids["dispatch_id"])
            if dispatch and dispatch["status"] != NATIVE_NEO_PENDING:
                return self.readback_existing_dispatch(ids["dispatch_id"])
            source = self.store.get_outbox_message(repair["objects"]["linkedin"]["message_id"])
            reviewed, _, _, _ = self._reader_presentation_intent(source, review_reference)
            registration = registration_for_destination("linkedin_company")
            payload = reviewed["native_payload"]
            intent = {**reviewed, "company_copy_of_message_id": source["message_id"],
                "owner_authority_ref": "human:BACKLOG_CC247",
                "destination_plan": {**reviewed["destination_plan"], "destination": "linkedin_company",
                    "surface": registration.surface, "transport_type": registration.transport_type,
                    "expected_identity": registration.expected_identity}}
            if not prior:
                prior = self.store.register_outbox_message(message_id=ids["message_id"], work_item_id=run_id,
                    destination="linkedin_company", payload=_canonical_json(intent), status="READY")
            executor = getattr(getattr(self.transport_runtime, "_neo_transport", None), "native_executor", None)
            pending = [p for p in executor.pending() if p["request"].get("dispatch_attempt_identity") == ids["dispatch_id"]
                and p["request"].get("action") == "PUBLISH"] if executor else []
            if dispatch and dispatch["status"] == NATIVE_NEO_PENDING and executor and not pending:
                # A prior routine company request was bound to another operation.
                # Resolve only this exact dispatch; a claimed action stays readback-only.
                from live_contentops.native_neo_executor_v1 import NativeNeoExecutor, DESTINATION
                for row in self.store.list_outbox_messages(destination=DESTINATION):
                    if row["status"] == "NATIVE_NEO_SUPERSEDED":
                        continue
                    packet = json.loads(row["payload"])
                    request = packet.get("request", {})
                    if (request.get("action") != "PUBLISH"
                            or request.get("dispatch_attempt_identity") != ids["dispatch_id"]):
                        continue
                    prior_executor = NativeNeoExecutor(self.store, operation_id=packet["operation_id"],
                        output_dir=executor.root, native_invocation_id=executor.native_invocation_id, allow_publish=False)
                    if prior_executor._get(request["request_sha256"], "response") is None:
                        pending.append({**packet, "request_key": row["message_id"],
                            "action_claimed": prior_executor._get(request["request_sha256"], "started") is not None})
            if dispatch and (not pending or any(p["action_claimed"] for p in pending)):
                return self.readback_existing_dispatch(ids["dispatch_id"])
            key = "native-reader-presentation-" + sha256_of(ids["message_id"])
            original = json.loads(prior["payload"])
            if original.get("company_copy_of_message_id") != source["message_id"]:
                raise ValueError("LINKEDIN_COMPANY_EXACT_REVIEWED_COPY_REQUIRED")
            note = {"run_id": run_id, "destination": "linkedin_company", "public_message_id": ids["message_id"],
                "original_intent_sha256": sha256_of(original), "review_reference": review_reference, "acceptance": accepted}
            bound = self.store.get_outbox_message(key)
            if bound and json.loads(bound["payload"]) != note:
                raise ValueError("LINKEDIN_COMPANY_IMMUTABLE_COPY_CONFLICT")
            self.store.register_outbox_message(message_id=key, work_item_id=run_id,
                destination="internal:native-reader-presentation", payload=_canonical_json(note), status="PRESENTATION_MEDIA_BOUND")
            for p in pending:
                if p["request"].get("native_payload") != payload:
                    self.store.set_outbox_status(p.get("request_key") or executor._key(p["request"]["request_sha256"], "request"), "NATIVE_NEO_SUPERSEDED")
            return self._dispatch_message(prior, canonical_url=reviewed["canonical_url"])
        recovery, _ = dated_distribution_recovery_acceptance(self.store, run_id=run_id, reference=review_reference)
        if recovery.get("recipients", {}).get("linkedin_company") != "linkedin:company:143198922":
            raise ValueError("LINKEDIN_COMPANY_EXPLICIT_SAME_REVIEW_REQUIRED")
        if self._confirmed_canonical_url_for_work_item(run_id, plan_hash=recovery["plan_hash"]) != recovery["canonical_url"]:
            raise ValueError("DATED_DISTRIBUTION_CANONICAL_IDENTITY_CHANGED")
        source_ids = self._ids(run_id, recovery["plan_hash"], "linkedin")
        source = self.store.get_outbox_message(source_ids["message_id"])
        original = json.loads(source["payload"])
        if sha256_of(original) != recovery["original_intent_sha256"]["linkedin"]:
            raise ValueError("DATED_DISTRIBUTION_ORIGINAL_INTENT_CHANGED")
        payload = recovery["payloads"]["linkedin"]
        registration = registration_for_destination("linkedin_company")
        intent = {**original, "native_payload": payload, "payload": payload["text"],
            "dated_distribution_recovery": review_reference, "company_copy_of_message_id": source["message_id"],
            "owner_authority_ref": recovery["owner_authority_ref"],
            "destination_plan": {**original["destination_plan"], "destination": "linkedin_company",
                "surface": registration.surface, "transport_type": registration.transport_type,
                "expected_identity": registration.expected_identity, "payload_hash": sha256_of(payload),
                "payload_hash_kind": "OWNER_SELECTED_REVIEWED_LINKEDIN_COMPANY_COPY"}}
        ids = self._ids(run_id, recovery["plan_hash"], "linkedin_company")
        prior = self.store.get_outbox_message(ids["message_id"])
        if prior and json.loads(prior["payload"]) != intent:
            # Earlier generic finalization looked for a ninth compiled package
            # and replaced this reviewed, still-unclaimed copy with an empty one.
            empty = {**intent, "native_payload": {}, "payload": "",
                "destination_plan": {**intent["destination_plan"], "payload_hash": sha256_of({}),
                    "payload_hash_kind": "FINAL_CANONICAL_URL_BOUND_BYTES"}}
            # An unsent routine company copy (4 Nov) gives way to this reviewed copy,
            # e.g. SEC's repost with the CC-245 card instead of the old one.
            routine_unsent = json.loads(prior["payload"]).get("routine_company_copy") is True
            if ((json.loads(prior["payload"]) != empty and not routine_unsent)
                    or self.store.get_platform_dispatch(ids["dispatch_id"])):
                raise ValueError("LINKEDIN_COMPANY_IMMUTABLE_COPY_CONFLICT")
            self.store.finalize_outbox_payload_before_dispatch(message_id=ids["message_id"],
                payload=_canonical_json(intent), status="READY")
        message = self.store.register_outbox_message(message_id=ids["message_id"], work_item_id=run_id,
            destination="linkedin_company", payload=_canonical_json(intent), status="READY")
        return self._dispatch_message(message, canonical_url=recovery["canonical_url"],
            explicit_transport_correction_retry=True)

    def complete_dated_distribution_recovery(self, message_id, *, review_reference):
        """One owner-approved dated send on an absent/never-attempted existing destination."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        from live_contentops.native_desktop_editorial_v1 import dated_distribution_recovery_acceptance
        message = self.store.get_outbox_message(message_id)
        if not message or message["destination"] not in {"facebook_page", "instagram_business", "youtube", "linkedin"}:
            raise ValueError("DATED_DISTRIBUTION_EXACT_ORIGINAL_DESTINATION_REQUIRED")
        intent = json.loads(message["payload"])
        ids = self._ids(message["work_item_id"], intent["plan_hash"], message["destination"])
        dispatch = self.store.get_platform_dispatch(ids["dispatch_id"])
        if dispatch and dispatch["status"] == EXTERNAL_REMOVAL_REPORTED_NO_RETRY:
            return self._repost_after_verified_removal(message, review_reference=review_reference)
        # CC-247 reuses the accepted media amendment for a missing first copy.
        # A dated-copy review remains supported by the original path below.
        from live_contentops.native_desktop_editorial_v1 import reader_presentation_acceptance
        try:
            revision, _view, acceptance = reader_presentation_acceptance(self.store,
                run_id=message["work_item_id"], reference=review_reference)
        except ValueError as exc:
            if str(exc) != "READER_REVISION_EXACT_NATIVE_REVIEW_REQUIRED":
                raise
        else:
            if dispatch and dispatch["status"] not in {DERIVATIVE_EXPIRED_STALE_NO_WRITE,
                    RECONCILED_ABSENT_SAFE_TO_RETRY, DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE, NATIVE_NEO_PENDING}:
                return {"status": "DATED_DISTRIBUTION_EXISTING_OR_AMBIGUOUS_OBJECT_READBACK_ONLY", "publish_called": False}
            if dispatch and dispatch.get("public_object_id"):
                return {"status": "DATED_DISTRIBUTION_EXISTING_OR_AMBIGUOUS_OBJECT_READBACK_ONLY", "publish_called": False}
            if dispatch and dispatch["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY and not any(
                    r["reconciliation_id"] == ids["reconciliation_id"] and r["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY
                    for r in self.store.get_reconciliations_for_work_item(message["work_item_id"])):
                raise ValueError("DATED_DISTRIBUTION_EXACT_ABSENCE_REQUIRED")
            reviewed, _, _, _ = self._reader_presentation_intent(message, review_reference)
            canonical = self._confirmed_canonical_url_for_work_item(message["work_item_id"], plan_hash=intent["plan_hash"])
            if not canonical or canonical != reviewed.get("canonical_url"):
                raise ValueError("DATED_DISTRIBUTION_CANONICAL_IDENTITY_CHANGED")
            key = "native-reader-presentation-" + sha256_of(message_id)
            note = {"run_id": message["work_item_id"], "destination": message["destination"],
                "public_message_id": message_id, "original_intent_sha256": sha256_of(intent),
                "review_reference": review_reference, "acceptance": acceptance}
            prior = self.store.get_outbox_message(key)
            if prior and json.loads(prior["payload"]) != note:
                if dispatch and dispatch["status"] == NATIVE_NEO_PENDING:
                    raise ValueError("DATED_DISTRIBUTION_IMMUTABLE_REVIEW_CONFLICT")
                self.store.finalize_outbox_payload_before_dispatch(message_id=key,
                    payload=_canonical_json(note), status="PRESENTATION_MEDIA_BOUND")
            self.store.register_outbox_message(message_id=key, work_item_id=message["work_item_id"],
                destination="internal:native-reader-presentation", payload=_canonical_json(note), status="PRESENTATION_MEDIA_BOUND")
            return self._dispatch_message(message, canonical_url=canonical,
                explicit_transport_correction_retry=True,
                explicit_reconciled_absent_retry=bool(dispatch and dispatch["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY))
        recovery, _ = dated_distribution_recovery_acceptance(self.store,
            run_id=message["work_item_id"], reference=review_reference)
        if message["destination"] not in recovery["payloads"]:
            raise ValueError("DATED_DISTRIBUTION_EXACT_ORIGINAL_DESTINATION_REQUIRED")
        intent = json.loads(message["payload"])
        ids = self._ids(message["work_item_id"], intent["plan_hash"], message["destination"])
        dispatch = self.store.get_platform_dispatch(ids["dispatch_id"])
        if dispatch and dispatch["status"] != NATIVE_NEO_PENDING:
            reconciled = any(r["reconciliation_id"] == ids["reconciliation_id"]
                and r["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY
                for r in self.store.get_reconciliations_for_work_item(message["work_item_id"]))
            if (dispatch.get("public_object_id") or not reconciled or dispatch["status"] not in {
                    RECONCILED_ABSENT_SAFE_TO_RETRY, DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE,
                    DERIVATIVE_EXPIRED_STALE_NO_WRITE}):
                return {"status": "DATED_DISTRIBUTION_EXISTING_OR_AMBIGUOUS_OBJECT_READBACK_ONLY", "publish_called": False}
        elif not dispatch and message["status"] != DERIVATIVE_EXPIRED_STALE_NO_WRITE:
            return {"status": "DATED_DISTRIBUTION_NEVER_ATTEMPTED_EXPIRED_INTENT_REQUIRED", "publish_called": False}
        if self._confirmed_canonical_url_for_work_item(message["work_item_id"], plan_hash=intent["plan_hash"]) != recovery["canonical_url"]:
            raise ValueError("DATED_DISTRIBUTION_CANONICAL_IDENTITY_CHANGED")
        correction_id = "dated-distribution-" + review_reference["request_sha256"]
        if self._transport_correction_already_attempted(ids["dispatch_id"], correction_id):
            return {"status": "DATED_DISTRIBUTION_ALREADY_ATTEMPTED_READBACK_ONLY", "publish_called": False}
        amendment = {"original_intent_sha256": sha256_of(intent), "review_reference": review_reference}
        key = "native-dated-distribution-" + sha256_of(message_id)
        prior = self.store.get_outbox_message(key)
        if prior and json.loads(prior["payload"]) != amendment:
            raise ValueError("DATED_DISTRIBUTION_IMMUTABLE_REVIEW_CONFLICT")
        self.store.register_outbox_message(message_id=key, work_item_id=message["work_item_id"],
            destination="internal:native-desktop-editorial", payload=_canonical_json(amendment), status="EDITORIAL_INTERNAL")
        outcome = self._dispatch_message(message, canonical_url=recovery["canonical_url"],
            explicit_transport_correction_retry=True, explicit_reconciled_absent_retry=message["destination"] == "linkedin")
        if outcome.get("publish_called") is True:
            self._record_transport_correction_attempt(ids["dispatch_id"], correction_id, message["work_item_id"])
        return outcome

    REPOST_AFTER_REMOVAL_DESTINATIONS = frozenset({"x", "telegram", "discord"})

    def repost_after_owner_removal(self, message_id, *, review_reference):
        """CC-247: one owner-approved repost of a derivative Jim deleted, under its own dispatch.

        Evidence as for complete_dated_distribution_recovery: an accepted, owner-approved
        reviewed revision that carries this destination's exact copy and media, an
        unchanged canonical, and one attempt only. In place of an absent object it needs
        the original object recorded as owner-removed (reconcile_owner_removed_object)
        with its exact absence verified. The original dispatch, object id and history
        stay as they are; the repost carries its own dispatch identity and readback.
        """
        message = self.store.get_outbox_message(message_id)
        if not message or message["destination"] not in self.REPOST_AFTER_REMOVAL_DESTINATIONS:
            raise ValueError("REPOST_EXACT_ORIGINAL_DESTINATION_REQUIRED")
        return self._repost_after_verified_removal(message, review_reference=review_reference)

    def _repost_after_verified_removal(self, message, *, review_reference):
        """Shared exactly-once mechanics for the existing dated and repost routes."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        destination = message["destination"]
        original_intent = json.loads(message["payload"])
        original_ids = self._ids(message["work_item_id"], original_intent["plan_hash"], destination)
        original = self.store.get_platform_dispatch(original_ids["dispatch_id"]) or {}
        removals = [(row["readback_id"], json.loads(row["readback_data"]))
                    for row in self.store.list_readbacks_for_dispatch(original_ids["dispatch_id"])
                    if row["readback_id"].startswith("owner-removal-")]
        verified = [rid for rid, data in removals
                    if data.get("exact_object_absence_independently_verified") is True]
        if original.get("status") != EXTERNAL_REMOVAL_REPORTED_NO_RETRY or not verified:
            raise ValueError("REPOST_VERIFIED_OWNER_REMOVAL_REQUIRED")
        intent, _revision, _view, _acceptance = self._reader_presentation_intent(message, review_reference)
        canonical = self._confirmed_canonical_url_for_work_item(
            message["work_item_id"], plan_hash=original_intent["plan_hash"])
        if not canonical or str(intent.get("canonical_url") or "") != canonical:
            raise ValueError("DATED_DISTRIBUTION_CANONICAL_IDENTITY_CHANGED")
        # One repost per removed object, whatever review is presented later.
        repost_plan_hash = (original_intent["plan_hash"] + ":repost-after-removal:"
                            + original_ids["dispatch_id"].removeprefix("dispatch_"))
        ids = self._ids(message["work_item_id"], repost_plan_hash, destination)
        record = {"schema_version": "contentops.repost_after_owner_removal.v1",
            "original_dispatch_id": original_ids["dispatch_id"],
            "original_public_object_id": original.get("public_object_id"),
            "original_intent_sha256": sha256_of(original_intent),
            "owner_removal_readback_ids": sorted(verified), "review_reference": review_reference,
            "repost_dispatch_id": ids["dispatch_id"], "repost_message_id": ids["message_id"]}
        key = "native-repost-after-removal-" + sha256_of(original_ids["dispatch_id"])
        prior = self.store.get_outbox_message(key)
        if prior and json.loads(prior["payload"]) != record:
            raise ValueError("REPOST_IMMUTABLE_REVIEW_CONFLICT")
        self.store.register_outbox_message(message_id=key, work_item_id=message["work_item_id"],
            destination="internal:native-desktop-editorial", payload=_canonical_json(record),
            status="EDITORIAL_INTERNAL")
        repost = {**intent, "plan_hash": repost_plan_hash, "attempt_identity": ids["dispatch_id"],
                  "repost_of_dispatch_id": original_ids["dispatch_id"], "repost_record": key}
        if not self.store.get_outbox_message(ids["message_id"]):
            self.store.register_outbox_message(message_id=ids["message_id"], work_item_id=message["work_item_id"],
                destination=destination, payload=_canonical_json(repost), status="READY")
        repost_message = self.store.get_outbox_message(ids["message_id"])
        existing = self.store.get_platform_dispatch(ids["dispatch_id"])
        absent = any(r["reconciliation_id"] == ids["reconciliation_id"] and r["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY
                     for r in self.store.get_reconciliations_for_work_item(message["work_item_id"]))
        if existing and existing["status"] != NATIVE_NEO_PENDING and not absent:
            return {"destination": destination, "status": "REPOST_ALREADY_ATTEMPTED_READBACK_ONLY",
                    "dispatch_id": ids["dispatch_id"], "publish_called": False,
                    "public_object_url": existing.get("public_object_url")}
        outcome = self._dispatch_message(repost_message, canonical_url=canonical,
            explicit_reconciled_absent_retry=bool(existing and absent))
        return {**outcome, "repost_of_dispatch_id": original_ids["dispatch_id"],
                "repost_dispatch_id": ids["dispatch_id"]}

    def reconcile_completed_native_publish(self, dispatch_id, *, request_hash):
        """Read back an exact native publish return or its retained Substack code tab."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        from live_contentops.neo_destination_handoff_v1 import _public_url, IDENTITIES
        from live_contentops.native_neo_executor_v1 import SURFACE_TOOLS
        dispatch = self.store.get_platform_dispatch(dispatch_id) or {}
        message = self.store.get_outbox_message(dispatch.get("message_id", ""))
        executor = getattr(getattr(self.transport_runtime, "_neo_transport", None), "native_executor", None)
        if (not message or not getattr(executor, "native_neo_protocol", False)
                or executor.operation_id != message["work_item_id"]):
            raise ValueError("EXACT_COMPLETED_NATIVE_PUBLISH_BINDING_REQUIRED")
        packet, response = executor._get(request_hash, "request"), executor._get(request_hash, "response")
        request, result = (packet or {}).get("request", {}), (response or {}).get("result", {})
        observed = result.get("native_tool_observation") or {}
        intent = json.loads(self._effective_message(message)["payload"])
        if message["destination"] == "x" and request.get("intent_sha256") != sha256_of(intent):
            root = dispatch.get("public_object_url")
            recovery = {**intent, "recovery_public_object_url": root}
            if (_public_url("x", root, dispatch.get("public_object_id"))
                    and result.get("public_object_url") == root
                    and request.get("intent_sha256") == sha256_of(recovery)):
                # The correction uses the unchanged approved envelope plus its
                # exact existing root. That transient control is not a new post.
                intent = recovery
        # A first send finalizes the canonical-bound envelope before Neo receives
        # it. Reviewed amendments retain the original outbox row, so reproduce
        # that same deterministic finalization when reconciling its exact return.
        if request.get("intent_sha256") != sha256_of(intent):
            finalizer = getattr(self.transport_runtime, "finalize_intent", None)
            if callable(finalizer):
                finalized = dict(finalizer(destination=message["destination"], intent=intent,
                    canonical_url=intent.get("canonical_url")))
                if request.get("intent_sha256") == sha256_of(finalized):
                    intent = finalized
        ids = self._ids(message["work_item_id"], intent["plan_hash"], message["destination"])
        if (dispatch_id != ids["dispatch_id"] or request.get("action") != "PUBLISH"
                or request.get("destination") != message["destination"]
                or request.get("expected_identity") != IDENTITIES.get(message["destination"])
                or request.get("dispatch_attempt_identity") != dispatch_id
                or request.get("work_item_id") != message["work_item_id"]
                or request.get("intent_sha256") != sha256_of(intent)
                or request.get("request_sha256") != request_hash or result.get("request_sha256") != request_hash
                or observed.get("surface") not in SURFACE_TOOLS
                or observed.get("tool_name") != SURFACE_TOOLS.get(observed.get("surface"))
                or not executor._claim(request_hash, observed.get("native_invocation_id"))
                or not result.get("native_tool_return_sha256")):
            raise ValueError("EXACT_COMPLETED_NATIVE_PUBLISH_RETURN_REQUIRED")
        if message["destination"] == "substack" and result.get("status") == "PENDING_JIM_EMAIL_CODE":
            if (dispatch["status"] not in {UNKNOWN_WRITE, "SUBSTACK_DRAFT_AWAITING_OWNER"}
                    or dispatch.get("public_object_url")
                    or result.get("observed_identity") not in {None, request["expected_identity"]}
                    or result.get("public_write_performed") is not False
                    or not observed.get("dispatched_at_utc")
                    or (request.get("substack_delivery_policy") or {}).get("email_send_enabled") is not False):
                raise ValueError("EXACT_SUBSTACK_DRAFT_CODE_SCREEN_REQUIRED")
            screen = self._substack_owner_screen(result)
            if dispatch.get("public_object_id") not in {None, screen["draft_id"]}:
                raise ValueError("EXACT_SUBSTACK_DRAFT_CODE_SCREEN_REQUIRED")
            if dispatch["status"] == UNKNOWN_WRITE and result.get("observed_identity") is None:
                # The old transport could navigate away during automatic
                # readback after losing the code-screen return's identity.
                screen["legacy_published_dashboard_readback"] = True
            status = self._reconcile(dispatch, intent, pending_owner_screen=screen)
            current = self.store.get_platform_dispatch(dispatch_id)
            return {"dispatch_id": dispatch_id, "destination": "substack",
                "public_object_id": current["public_object_id"], "public_object_url": current["public_object_url"],
                "reconciliation_status": status, "publish_called": False, "public_write_performed": False}
        if (result.get("observed_identity") != request.get("expected_identity")
                or not result.get("public_object_id")
                or not _public_url(message["destination"], result.get("public_object_url"), result.get("public_object_id"))):
            raise ValueError("EXACT_COMPLETED_NATIVE_PUBLISH_RETURN_REQUIRED")
        registration = self._intent_registration(message["destination"], intent)
        normalized = normalize_dispatch_result(result, destination=message["destination"],
            surface=registration.surface, transport_type=registration.transport_type)
        if normalized["status"] != DISPATCH_CONFIRMED:
            raise ValueError("COMPLETED_NATIVE_PUBLISH_STABLE_IDENTITY_REQUIRED")
        self.store.register_platform_dispatch(dispatch_id=dispatch_id, message_id=message["message_id"],
            platform=message["destination"], status=dispatch["status"],
            public_object_id=normalized["public_object_id"], public_object_url=normalized["public_object_url"])
        self.store.set_dispatch_status(dispatch_id, DISPATCH_CONFIRMED)
        self.store.set_outbox_status(message["message_id"], DISPATCH_CONFIRMED)
        # A newly observed public object supersedes the old attempt's absence.
        # While native readback waits, recovery must not expire or retry it.
        if any(row["reconciliation_id"] == ids["reconciliation_id"]
                and row["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY
                for row in self.store.get_reconciliations_for_work_item(message["work_item_id"])):
            self.store.set_reconciliation_status(ids["reconciliation_id"], RECONCILIATION_PENDING)
        current = self.store.get_platform_dispatch(dispatch_id)
        if message["destination"] == "x" and "recovery_public_object_url" in intent:
            # Composed readback is bound to the unchanged original content;
            # the recovery-root control applies only to the write action.
            intent = {k: v for k, v in intent.items() if k != "recovery_public_object_url"}
        status = self._reconcile(current, intent)
        return {"dispatch_id": dispatch_id, "destination": message["destination"],
            "public_object_id": current["public_object_id"], "public_object_url": current["public_object_url"],
            "reconciliation_status": status, "publish_called": False, "public_write_performed": False}

    def _active_unknown_write_count(self, *, work_item_id=None, destinations=None) -> int:
        """Count UNKNOWN writes that are allowed to participate in current recovery.

        An explicitly quarantined historical lifecycle remains byte-for-byte durable evidence,
        but it cannot poison delivery-media preconditions for a distinct fresh work item. Missing
        message ownership remains fail-closed and is counted as active UNKNOWN.
        Media preparation can scope this count to its exact article/destination;
        other posts retain their own readback obligations and cannot block it.
        """
        count = 0
        for dispatch in self.store.list_platform_dispatches():
            if str(dispatch.get("status") or "") != UNKNOWN_WRITE:
                continue
            if self._dispatch_quarantine(dispatch):
                continue
            if dispatch.get("platform") in barred_browser_destinations():
                continue  # Decision 109: no X writes can participate in a new transaction.
            message = self.store.get_outbox_message(str(dispatch.get("message_id") or ""))
            if message is not None:
                if work_item_id is not None and message.get("work_item_id") != work_item_id:
                    continue
                if destinations is not None and message.get("destination") not in destinations:
                    continue
            if message is not None and self._recovery_is_quarantined(
                message.get("work_item_id")
            ):
                continue
            count += 1
        return count

    @staticmethod
    def _freshness_horizon(intent: Mapping[str, Any]) -> timedelta:
        mode = str(intent.get("resolved_article_mode") or "").upper()
        if "BREAKING" in mode:
            return timedelta(hours=6)
        if "FOLLOW_UP" in mode or "UPDATE" in mode:
            return timedelta(hours=24)
        if any(kind in mode for kind in ("EVERGREEN", "ANALYSIS", "DATA_OR_DOCUMENT_LENS",
                                        "RETROSPECTIVE", "DEEP_DIVE", "EXPLAINER")):
            return timedelta(days=7)
        return timedelta(hours=24)

    def _canonical_publication_clock(self, intent: Mapping[str, Any]) -> Optional[datetime]:
        """Original public clock, or the first exact verified canonical observation.

        Read append-only observations, never the mutable dispatch time or the
        latest readback; editing/rechecking a post cannot refresh its age.
        """
        ids = self._ids(str(intent.get("work_item_id") or ""), str(intent.get("plan_hash") or ""), "substack")
        dispatch = self.store.get_platform_dispatch(ids["dispatch_id"]) or {}
        if dispatch.get("status") != DISPATCH_CONFIRMED or not _valid_substack_canonical_url(dispatch.get("public_object_url")):
            return None
        for row in self.store.list_readbacks_for_dispatch(ids["dispatch_id"]):
            proof = json.loads(row["readback_data"]).get("readback", {})
            if proof.get("verified") is not True:
                continue
            if proof.get("observed_public_object_id", dispatch.get("public_object_id")) != dispatch.get("public_object_id"):
                continue
            if proof.get("observed_public_object_url", dispatch.get("public_object_url")) != dispatch.get("public_object_url"):
                continue
            observed = _parse_utc(row.get("read_at"))
            published = _parse_utc(proof.get("observed_published_at_utc"))
            return published if published and observed and published <= observed else observed
        return None

    def _message_is_stale(
        self, message: Mapping[str, Any], intent: Mapping[str, Any]
    ) -> bool:
        publication_window = intent.get("publication_window") or {}
        if isinstance(publication_window, Mapping):
            explicit_expiry = _parse_utc(
                publication_window.get("expires_at_utc")
                or publication_window.get("fresh_until_utc")
            )
            if explicit_expiry is not None:
                return self._clock().astimezone(timezone.utc) >= explicit_expiry
        canonical = self._ids(str(intent.get("work_item_id") or ""), str(intent.get("plan_hash") or ""), "substack")
        has_canonical = self.store.get_outbox_message(canonical["message_id"]) is not None
        created = self._canonical_publication_clock(intent) if has_canonical else _parse_utc(message.get("created_at"))
        if intent.get("distribution_policy") == "SITE_FIRST_V1":
            # Site-first uses its exact confirmed canonical, even while Substack
            # remains a draft. Its outbox observation already binds the plan.
            from live_contentops.site_first_publication_v1 import request_for_site
            confirmed_site, observed_site_absence, _ = _site_first_owners()
            if confirmed_site(self.store, intent["work_item_id"], intent):
                request = request_for_site(intent["work_item_id"], intent)
                row = self.store.get_outbox_message("site-readback-" + request["request_sha256"])
                created = _parse_utc(row["created_at"])
            elif not observed_site_absence(self.store, intent["work_item_id"], intent):
                created = None
        return bool(
            created is not None
            and self._clock().astimezone(timezone.utc)
            >= created + self._freshness_horizon(intent)
        )

    @staticmethod
    def _retry_incident_id(dispatch_id: str) -> str:
        return "incident_derivative_recovery_retry_" + _hash(dispatch_id)[:24]

    def _retry_already_attempted(self, dispatch_id: str, *, strict=False) -> bool:
        try:
            with self.store.get_read_only_connection() as conn:
                attempted = conn.execute(
                    "SELECT 1 FROM incidents WHERE incident_id=?",
                    (self._retry_incident_id(dispatch_id),),
                ).fetchone() is not None
                if strict or not attempted:
                    return attempted
                last = conn.execute(
                    "SELECT description FROM incidents WHERE incident_id LIKE ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    ("incident_dispatch_outcome_" + _hash(dispatch_id)[:24] + "_%",),
                ).fetchone()
                # Validation/container/connection failures cannot consume the
                # one retry reserved for an actually ambiguous public write.
                return attempted and not (last and json.loads(last[0]).get("status") == DEFINITE_NO_WRITE)
        except Exception:
            return True

    def _record_retry_attempt(self, dispatch_id: str, work_item_id: str) -> None:
        self.store.register_incident(
            incident_id=self._retry_incident_id(dispatch_id),
            work_item_id=work_item_id,
            severity="RECOVERY_AUDIT",
            description="One bounded absence-safe derivative retry was started.",
        )

    def _transport_correction_incident_id(
        self, dispatch_id: str, correction_id: str
    ) -> str:
        return "incident_transport_correction_" + _hash(
            f"{dispatch_id}:{correction_id}"
        )[:24]

    def _transport_correction_already_attempted(
        self, dispatch_id: str, correction_id: str
    ) -> bool:
        try:
            with self.store.get_read_only_connection() as conn:
                return conn.execute(
                    "SELECT 1 FROM incidents WHERE incident_id=?",
                    (self._transport_correction_incident_id(dispatch_id, correction_id),),
                ).fetchone() is not None
        except Exception:
            return True

    def _record_transport_correction_attempt(
        self, dispatch_id: str, correction_id: str, work_item_id: str
    ) -> None:
        self.store.register_incident(
            incident_id=self._transport_correction_incident_id(
                dispatch_id, correction_id
            ),
            work_item_id=work_item_id,
            severity="RECOVERY_AUDIT",
            description=(
                "One explicit transport-correction derivative completion crossed "
                "the write boundary under the preserved dispatch identity."
            ),
        )

    def _expire_stale_derivative(
        self, message: Mapping[str, Any], dispatch: Mapping[str, Any] | None
    ) -> None:
        message_id = str(message["message_id"])
        self.store.set_outbox_status(message_id, DERIVATIVE_EXPIRED_STALE_NO_WRITE)
        if dispatch is not None:
            self.store.set_dispatch_status(
                str(dispatch["dispatch_id"]), DERIVATIVE_EXPIRED_STALE_NO_WRITE
            )
        self.store.register_incident(
            incident_id="incident_derivative_stale_" + _hash(message_id)[:24],
            work_item_id=str(message.get("work_item_id") or "") or None,
            severity="RECOVERY_AUDIT",
            description="Stale derivative expired with zero public write; prior readback history retained.",
        )

    def _substack_plan_page_is_stale(
        self, message: Mapping[str, Any], intent: Mapping[str, Any]
    ) -> tuple[bool, Optional[str]]:
        return substack_plan_page_staleness(
            self.store.get_outbox_message,
            message,
            intent,
            now=self._clock(),
        )

    def _expire_stale_plan_page(
        self, message: Mapping[str, Any], *, reason: str
    ) -> None:
        message_id = str(message["message_id"])
        self.store.set_outbox_status(message_id, PLAN_PAGE_EXPIRED_STALE_NO_WRITE)
        self.store.register_incident(
            incident_id="incident_plan_page_stale_" + _hash(message_id)[:24],
            work_item_id=str(message.get("work_item_id") or "") or None,
            severity="RECOVERY_AUDIT",
            description=_canonical_json(
                {
                    "cause": str(reason or "SUBSTACK_PLAN_EXPIRED"),
                    "message_id": message_id,
                    "destination": "substack",
                    "status": PLAN_PAGE_EXPIRED_STALE_NO_WRITE,
                    "public_write_performed": False,
                }
            ),
        )

    def _refresh_readiness_if_due(self) -> bool:
        """Compatibility seam: periodic active/global readiness refresh is disabled."""
        return False

    @staticmethod
    def _ids(work_item_id: str, plan_hash: str, destination: str) -> dict[str, str]:
        stem = _hash(_canonical_json({
            "work_item_id": work_item_id, "plan_hash": plan_hash, "destination": destination,
        }))[:32]
        return {
            "message_id": f"outbox_{stem}",
            "dispatch_id": f"dispatch_{stem}",
            "reconciliation_id": f"reconciliation_{stem}",
        }

    def _mode(self) -> str:
        try:
            return str(self.store.get_operating_control()["operating_mode"])
        except Exception:
            return "KILL_SWITCH"

    def _readiness(self, destination: str, planned: Mapping[str, Any]) -> str:
        if callable(self.readiness_provider):
            row = dict(self.readiness_provider(destination) or {})
            return str(row.get("readiness_state") or row.get("status") or "")
        surface = registration_for_destination(destination).surface
        rows = {str(row["surface"]): row for row in self.store.list_destination_readiness()}
        if surface in rows:
            return str(rows[surface].get("readiness_state") or "")
        # A plan may carry a freshly probed readiness decision.  Unknown is never READY.
        return str(planned.get("readiness_state") or "")

    @staticmethod
    def _full_v1_distribution_required(plan_or_intent: Mapping[str, Any]) -> bool:
        return bool(
            plan_or_intent.get("full_v1_distribution_required") is True
            and str(plan_or_intent.get("quality_probation_policy_id") or "")
            == V1_QUALITY_PROBATION_POLICY_ID
        )

    @staticmethod
    def _confirmed_public_object(
        outcome: Mapping[str, Any], *, destination: str
    ) -> bool:
        if (
            outcome.get("status") != DISPATCH_CONFIRMED
            or not str(outcome.get("public_object_id") or "")
            or outcome.get("reconciliation_status")
            not in _PUBLICATION_CONFIRMED_RECONCILIATIONS
        ):
            return False
        object_id = str(outcome.get("public_object_id") or "")
        if object_id.lower().startswith(("tweet_", "local_", "synthetic_", "dispatch_")):
            return False
        if outcome.get("publication_confirmed") is False or outcome.get("readback_verified") is False:
            return False
        if destination == "substack":
            return bool(
                outcome.get("reconciliation_status") == RECONCILED_CONFIRMED
                and _valid_substack_canonical_url(outcome.get("public_object_url"))
            )
        return True

    @classmethod
    def publication_totals(cls, outcomes: Mapping[str, Any], *, full_v1: bool = True) -> dict[str, Any]:
        """Summarize exact durable destination records, independently of the latest callback."""
        canonical = dict(outcomes.get("substack") or {})
        canonical_real = cls._confirmed_public_object(canonical, destination="substack")
        # Decision 121 reopens these article routes for the next work item.
        # An exact policy no-write stays closed; a public identity or an
        # uncertain attempt still requires its original readback/reconciliation.
        closed = {d for d, o in outcomes.items()
            if d in {"youtube", "linkedin_company"} and o.get("status") == DEFINITE_NO_WRITE
            and o.get("reconciliation_status") == {
                "youtube": "YOUTUBE_NON_API_AUTOMATION_PROHIBITED",
                "linkedin_company": "LINKEDIN_NON_API_AUTOMATION_PROHIBITED"}[d]
            and not o.get("public_object_id") and not o.get("public_object_url")}
        derivatives = {d: dict(o) for d, o in outcomes.items() if d != "substack" and d not in barred_browser_destinations()
            and d not in closed
            and (not full_v1 or d in V1_REQUIRED_DERIVATIVE_DESTINATIONS)}
        additional = {d: dict(o) for d, o in outcomes.items() if d != "substack" and d not in derivatives}
        confirmed = {d for d, o in derivatives.items() if cls._confirmed_public_object(o, destination=d)}
        required = set(V1_REQUIRED_DERIVATIVE_DESTINATIONS) - closed if full_v1 else set(derivatives)
        missing = sorted(required - confirmed)
        distribution = (
            FULL_V1_NINE_SURFACE_PUBLICATION_CONFIRMED if full_v1 and not missing
            else PARTIAL_DISTRIBUTION_RECOVERY_REQUIRED if full_v1
            else "CANONICAL_PUBLISHED_DISTRIBUTION_COMPLETE" if not missing
            else "CANONICAL_PUBLISHED_READY_FANOUT_ATTEMPTED"
        ) if canonical_real else "CANONICAL_NOT_CONFIRMED"
        return {
            "canonical_article_status": "REAL_PUBLISHED" if canonical_real else "NOT_CONFIRMED",
            "canonical_article_real_published": canonical_real,
            "canonical_url": canonical.get("public_object_url") if canonical_real else None,
            "canonical_publication_status": distribution,
            "distribution_status": distribution,
            "transaction_classification": distribution,
            "derivative_confirmed_count": len(confirmed),
            "derivative_attempted_count": sum(bool(o.get("dispatch_recorded")) for o in derivatives.values()),
            "derivative_unknown_count": sum(o.get("status") == UNKNOWN_WRITE for o in derivatives.values()),
            "derivative_absent_safe_to_retry_count": sum(
                o.get("reconciliation_status") == RECONCILED_ABSENT_SAFE_TO_RETRY for o in derivatives.values()),
            "derivative_failed_count": sum(o.get("status") in {
                DEFINITE_NO_WRITE, DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE,
                DERIVATIVE_EXPIRED_STALE_NO_WRITE} for o in derivatives.values()),
            "derivative_never_attempted_count": sum(not o.get("dispatch_recorded") for o in derivatives.values()),
            "recovery_required_destinations": missing if canonical_real else [],
            "readback_limitation_destinations": sorted(d for d, o in derivatives.items()
                if o.get("reconciliation_status") == RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE),
            "retired_browser_unknown_count": sum(o.get("status") == UNKNOWN_WRITE for d,o in outcomes.items() if d in barred_browser_destinations()),
            "retired_x_unknown_count": int("x" in barred_browser_destinations()
                and (outcomes.get("x") or {}).get("status") == UNKNOWN_WRITE),
            "unknown_write_detected": any(o.get("status") == UNKNOWN_WRITE for d, o in outcomes.items() if d not in barred_browser_destinations()),
            "unknown_write_count": sum(o.get("status") == UNKNOWN_WRITE for d, o in outcomes.items() if d not in barred_browser_destinations()),
            "closed_no_write_destinations": sorted(closed),
            **({"additional_destinations": additional,
                "additional_confirmed_count": sum(cls._confirmed_public_object(o, destination=d) for d, o in additional.items()),
                "additional_recovery_required_destinations": sorted(d for d, o in additional.items()
                    if d not in closed and d not in barred_browser_destinations()
                    and not cls._confirmed_public_object(o, destination=d))} if additional else {}),
        }

    def publication_state(self, work_item_id: str, plan: Mapping[str, Any]) -> dict[str, Any]:
        """Read this exact operation/plan from the existing store; never probe or dispatch."""
        plan_hash = str(plan.get("plan_hash") or _hash(_canonical_json(plan)))
        reconciliations = {str(r["reconciliation_id"]): r
            for r in self.store.get_reconciliations_for_work_item(work_item_id)}
        outcomes = {}
        destinations = list(plan.get("destinations") or [])
        company = self._ids(work_item_id, plan_hash, "linkedin_company")
        if self.store.get_outbox_message(company["message_id"]):
            destinations.append({"destination": "linkedin_company"})
        for destination in barred_browser_destinations():
            ids = self._ids(work_item_id, plan_hash, destination)
            if self.store.get_outbox_message(ids["message_id"]) and not any(r.get("destination") == destination for r in destinations):
                destinations.append({"destination": destination})
        for item in destinations:
            destination = str(item.get("destination") or "")
            if (destination not in {*V1_REQUIRED_PUBLICATION_DESTINATIONS, "linkedin_company", *barred_browser_destinations()}
                    and not (destination == "substack_notes" and plan.get("market_wrap") == work_item_id)):
                continue
            ids = self._ids(work_item_id, plan_hash, destination)
            message = self.store.get_outbox_message(ids["message_id"])
            intent = json.loads(str(message["payload"])) if message else {}
            admitted = (str(intent.get("work_item_id") or "") == work_item_id
                and str(intent.get("plan_hash") or "") == plan_hash)
            dispatch = (self.store.get_platform_dispatch(ids["dispatch_id"]) or {}) if admitted else {}
            dispatch = self.effective_dispatch(dispatch, self.store.list_platform_dispatches()) if dispatch.get("status") in OWNER_RETIRED_STATUSES else dispatch
            reconciliation = reconciliations.get("reconciliation_" + dispatch["dispatch_id"].removeprefix("dispatch_"), {}) if dispatch else {}
            outcomes[destination] = {
                "destination": destination, "dispatch_id": dispatch.get("dispatch_id", ids["dispatch_id"]),
                "dispatch_recorded": bool(dispatch),
                "status": dispatch.get("status", "NOT_DISPATCHED"),
                "reconciliation_status": reconciliation.get("status"),
                "public_object_id": dispatch.get("public_object_id"),
                "public_object_url": dispatch.get("public_object_url"),
                "publish_called": False,
                **({"reason_code": barred_browser_destinations()[destination]} if destination in barred_browser_destinations() and dispatch.get("status") == DEFINITE_NO_WRITE else {}),
            }
        result = {"per_destination": outcomes, **self.publication_totals(
            outcomes, full_v1=self._full_v1_distribution_required(plan))}
        if plan.get("distribution_policy") == "SITE_FIRST_V1":
            return self._site_publication_state(work_item_id, plan, result)
        return result

    def _full_v1_distribution_preflight(
        self, work_item_id: str, plan: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Validate the required packages and Substack's canonical readiness."""

        destinations = [
            str(row.get("destination") or "")
            for row in (plan.get("destinations") or [])
            if isinstance(row, Mapping)
        ]
        item_by_destination = {
            str(row.get("destination") or ""): dict(row)
            for row in (plan.get("destinations") or [])
            if isinstance(row, Mapping) and str(row.get("destination") or "")
        }
        required = set(V1_REQUIRED_PUBLICATION_DESTINATIONS)
        wrap = plan.get("market_wrap") == work_item_id
        if wrap:
            required.add("substack_notes")
        observed = set(destinations)
        duplicate_destinations = sorted(
            destination
            for destination in observed
            if destinations.count(destination) > 1
        )
        skipped = sorted(
            str(row.get("destination") or "")
            for row in (plan.get("skipped_derivative_destinations") or [])
            if isinstance(row, Mapping) and str(row.get("destination") or "")
        )
        from live_contentops.native_newsroom_volume_v1 import permitted_derivative_skips
        permitted_skips = permitted_derivative_skips(plan)
        structural_blockers = {
            "missing_destinations": sorted(required - observed),
            "unexpected_destinations": sorted(observed - required - set(barred_browser_destinations())),
            "duplicate_destinations": duplicate_destinations,
            "skipped_derivative_destinations": [d for d in skipped if d not in permitted_skips and d not in barred_browser_destinations()],
            "pre_substack_blockers": sorted(
                str(value) for value in (plan.get("pre_substack_blockers") or [])
                if str(value)
            ),
        }
        plan_hash = str(plan.get("plan_hash") or _hash(_canonical_json(plan)))
        readiness_rows: dict[str, Any] = {}
        readiness_blockers: list[str] = []
        confirmed_canonical = self._confirmed_canonical_url_for_work_item(work_item_id, plan_hash=plan_hash)
        for destination in V1_REQUIRED_PUBLICATION_DESTINATIONS:
            item = item_by_destination.get(destination, {})
            if destination != "substack" or plan.get("distribution_policy") == "SITE_FIRST_V1":
                readiness_rows[destination] = {
                    "readiness_state": "JIT_DEFERRED_UNTIL_CANONICAL_CONFIRMED",
                    "identity_match": None,
                    "write_eligible": False,
                    "jit_deferred_until_after_canonical": True,
                    "planned_readiness_state": str(item.get("readiness_state") or ""),
                    "safe_error_classification": None,
                    "sanitized_detail": {},
                }
                continue
            if confirmed_canonical and destination == "substack":
                readiness_rows[destination] = {
                    "readiness_state": RECONCILED_CONFIRMED, "identity_match": True,
                    "write_eligible": False, "canonical_write_already_confirmed": True,
                    "public_object_url": confirmed_canonical,
                }
                continue
            try:
                if self.readiness_manager is not None:
                    row = dict(
                        self.readiness_manager.verify_destination_jit(
                            destination,
                            reason="PUBLICATION",
                            persist=True,
                            attempt_identity=self._ids(
                                work_item_id, plan_hash, destination
                            )["dispatch_id"],
                        )
                        or {}
                    )
                elif callable(self.readiness_provider):
                    row = dict(self.readiness_provider(destination) or {})
                else:
                    row = {"readiness_state": self._readiness(destination, item)}
            except NativeNeoInputRequired:
                raise
            except Exception as exc:
                row = {
                    "readiness_state": "READINESS_CHECK_FAILED",
                    "identity_match": False,
                    "safe_error_classification": type(exc).__name__,
                }
            state = str(row.get("readiness_state") or row.get("status") or "")
            identity_match = row.get("identity_match")
            write_eligible = row.get("write_eligible")
            ready = bool(
                state in READY_STATES
                and identity_match not in (False, 0, "false", "False")
                and write_eligible not in (False, 0, "false", "False")
            )
            readiness_rows[destination] = {
                "readiness_state": state or "READINESS_UNKNOWN",
                "identity_match": identity_match,
                "write_eligible": ready,
                "safe_error_classification": row.get("safe_error_classification"),
                "sanitized_detail": dict(row.get("sanitized_detail") or {})
                if isinstance(row.get("sanitized_detail"), Mapping)
                else {},
            }
            if not ready:
                readiness_blockers.append(destination)
        structural_ready = not any(structural_blockers.values())
        return {
            "status": (
                CANONICAL_SUBSTACK_READY_DERIVATIVES_DEFERRED
                if structural_ready and not readiness_blockers
                else HOLD_FULL_V1_DISTRIBUTION_NOT_READY
            ),
            "required_destinations": list(V1_REQUIRED_PUBLICATION_DESTINATIONS),
            "required_derivative_destinations": list(
                V1_REQUIRED_DERIVATIVE_DESTINATIONS
            ),
            "structural_blockers": structural_blockers,
            "readiness_blockers": readiness_blockers,
            "derivative_readiness_deferred": list(V1_REQUIRED_DERIVATIVE_DESTINATIONS),
            "per_destination": readiness_rows,
            "public_write_performed": False,
        }

    @staticmethod
    def _record_runtime_activity(
        intent: Mapping[str, Any], stage: str, *, destination: str | None = None
    ) -> None:
        """Best-effort presentation telemetry; durable publication truth stays authoritative."""
        output_dir = str(intent.get("output_dir") or "").strip()
        work_item_id = str(intent.get("work_item_id") or "").strip()
        if not output_dir or not work_item_id:
            return
        try:
            from live_contentops.runtime_activity_projection_v1 import RuntimeActivityRecorderV1

            RuntimeActivityRecorderV1(
                output_dir=Path(output_dir), work_item_id=work_item_id
            ).record(stage, destination=destination)
        except (OSError, TypeError, ValueError):
            # Cockpit telemetry can never interrupt a canonical publication or recovery path.
            return

    def _bind_ready_reply_parent(self, previous, intent, ids):
        """Complete the parent fields of a registered API reply before its first attempt."""
        from live_contentops.durable_operational_store_v1 import DispatchIdentityConflictError

        old = json.loads(previous["payload"])
        held_copy = old.get("native_payload") or {}
        current_copy = intent["native_payload"]
        if "reply_to_id" in held_copy or not current_copy.get("reply_to_id"):
            return
        fields = ("reply_to_id", "reply_to_url", "discord_thread_parent_id", "discord_thread_name",
                  "own_call_comment", "comment_card_image")
        additions = {field: current_copy[field] for field in fields if field in current_copy and field not in held_copy}
        if {**old, "native_payload": {**held_copy, **additions}} != intent:
            return
        if self.store.get_platform_dispatch(ids["dispatch_id"]):
            return
        try:
            self.store.finalize_outbox_payload_before_dispatch(message_id=ids["message_id"],
                payload=_canonical_json(intent), expected_payload=previous["payload"])
        except DispatchIdentityConflictError:
            # A concurrent attempt now owns the original bytes and recovery.
            return

    def register_plan(self, work_item_id: str, plan: Mapping[str, Any]) -> dict[str, Any]:
        if plan.get("fixture_source_context"):
            raise ValueError("DESK_FIXTURE_PRIVATE_PREVIEW_ONLY")
        if plan.get("market_wrap"):
            from .market_wrap_job_v1 import validated_plan
            packet = validated_plan(self.store, work_item_id, plan["plan_hash"])
            if packet["plan"] != plan:
                raise ValueError("WRAP_FROZEN_PLAN_CHANGED")
        if plan.get("measured_odds_piece"):
            from .measured_odds_series_v1 import validate_plan
            validate_plan(self.store, work_item_id, plan)
        if plan.get("daily_digest"):
            from live_contentops.substack_daily_digest_v1 import validate_digest_plan
            validate_digest_plan(self.store, work_item_id, plan)
        if plan.get("plan_analysis_page"):
            from live_contentops.plan_analysis_pages_v1 import validate_plan
            validate_plan(self.store, work_item_id, plan)
        if plan.get("plan_analysis_link"):
            from live_contentops.plan_analysis_pages_v1 import validate_link_plan
            validate_link_plan(self.store, work_item_id, plan)
        if plan.get("event_pack"):
            from live_contentops.event_pack_v1 import validate_plan
            validate_plan(self.store, work_item_id, plan)
        if self.published_content_path is not None and not plan.get("daily_digest") and not plan.get("plan_analysis_page") and not plan.get("plan_analysis_link") and not plan.get("plan_status_post") and not plan.get("sourced_reply"):
            from live_contentops.published_content_v1 import article_metadata, read_records
            article_metadata(plan, require_notice=False)
            if self.published_content_path.exists():
                read_records(self.published_content_path)
        if str(plan.get("transport_registry_version") or "") != REGISTRY_VERSION:
            raise ValueError("publication_plan_transport_registry_version_mismatch")
        plan_hash = str(plan.get("plan_hash") or _hash(_canonical_json(plan)))
        registered = []
        from live_contentops.native_newsroom_volume_v1 import registration_skips
        permitted_skips = registration_skips(plan)
        items = list(plan.get("destinations") or [])
        if self._full_v1_distribution_required(plan):
            for destination, cause in barred_browser_destinations().items():
                if destination == "linkedin_company" or any(row.get("destination") == destination for row in items):
                    continue
                registration = registration_for_destination(destination)
                items.append({"destination": destination, "surface": registration.surface,
                    "transport_type": registration.transport_type, "not_posted_reason": cause})
        for item in sorted(items, key=lambda row: (
            0 if str(row.get("destination")) == "substack" else 1,
            str(row.get("destination")),
        )):
            destination = str(item.get("destination") or "")
            if destination in permitted_skips:
                continue
            registration = registration_for_destination(destination)
            if destination == "x" and plan.get("x_api_mention"):
                from live_contentops.x_mention_responder_v1 import api_registration
                registration = api_registration()
            if str(item.get("surface") or "") != registration.surface:
                raise ValueError(f"publication_plan_surface_mismatch:{destination}")
            legacy_linkedin = destination == "linkedin" and item.get("transport_type") == "OFFICIAL_MEMBER_API"
            if str(item.get("transport_type") or "") != registration.transport_type and not legacy_linkedin:
                raise ValueError(f"publication_plan_transport_mismatch:{destination}")
            ids = self._ids(work_item_id, plan_hash, destination)
            previous = self.store.get_outbox_message(ids["message_id"])
            company_copy = (destination == "linkedin" and not plan.get("plan_status_post")
                and not plan.get("plan_analysis_link"))
            if destination in LINKEDIN_DESTINATIONS and previous:
                # Preserve the actual route and exact payload of every issued copy.
                # A run resumed after a partial registration can finish the new pair.
                registered.append({"destination": destination, **ids})
                prior = json.loads(str(previous["payload"]))
                if company_copy and prior.get("cc684_linkedin"):
                    registered.append(self._register_routine_company_copy(work_item_id, plan_hash, prior, ids))
                continue
            item = dict(item)
            if destination == "substack":
                if previous:
                    # Issued intents/requests, including started writes, are immutable.
                    prior = json.loads(previous["payload"])["destination_plan"]
                    if prior.get("substack_delivery_mode"):
                        item["substack_delivery_mode"] = prior["substack_delivery_mode"]
                else:
                    from live_contentops.substack_daily_digest_v1 import delivery_mode_for_plan
                    item["substack_delivery_mode"] = delivery_mode_for_plan(self.store, work_item_id, plan)
            intent = {
                "schema_version": "contentops.prewrite_intent.v1",
                "work_item_id": work_item_id,
                "story_identity": plan.get("story_identity"),
                "update_chain_identity": plan.get("update_chain_identity"),
                "resolved_article_mode": plan.get("resolved_article_mode"),
                "editorial_classification": plan.get("editorial_classification"),
                "article_identity": plan.get("article_identity"),
                "distribution_policy": plan.get("distribution_policy"),
                "article_content_sha256": plan.get("article_content_sha256"),
                "compiler_input_sha256": plan.get("compiler_input_sha256"),
                "accepted_evidence_ids": list(
                    plan.get("accepted_evidence_ids") or []
                ),
                "accepted_evidence_sha256": plan.get("accepted_evidence_sha256"),
                "source_provenance_binding_preserved": (
                    plan.get("source_provenance_binding_preserved") is True
                ),
                "epistemic_state": dict(plan.get("epistemic_state") or {}),
                "bridge_schema_version": plan.get("bridge_schema_version"),
                "bridge_model_call_count": int(
                    plan.get("bridge_model_call_count") or 0
                ),
                "bridge_source_get_count": int(
                    plan.get("bridge_source_get_count") or 0
                ),
                "publication_window": plan.get("publication_window"),
                **({"market_wrap": plan["market_wrap"]} if plan.get("market_wrap") else {}),
                "package_identity": plan.get("package_identity"),
                "plan_hash": plan_hash,
                "output_dir": plan.get("output_dir"),
                "artifact_refs": plan.get("artifact_refs") or {},
                **({"post_image_policy": plan["post_image_policy"]} if plan.get("post_image_policy") else {}),
                "editorial_features": plan.get("editorial_features") or {},
                "learning_policy_version": plan.get("learning_policy_version"),
                "quality_probation_policy_id": plan.get("quality_probation_policy_id"),
                "full_v1_distribution_required": plan.get(
                    "full_v1_distribution_required"
                ) is True,
                "required_publication_destinations": list(
                    plan.get("required_publication_destinations") or []
                ),
                "required_derivative_destinations": list(
                    plan.get("required_derivative_destinations") or []
                ),
                "destination_plan": dict(item),
                "payload": item.get("payload"),
                "canonical_url": item.get("canonical_url"),
                "transport_registry_version": REGISTRY_VERSION,
                "policy_mode_version": plan.get("policy_mode_version"),
                "attempt_identity": ids["dispatch_id"],
                "callables_persisted": False,
                "secrets_persisted": False,
            }
            if destination in LINKEDIN_DESTINATIONS and not legacy_linkedin:
                intent["cc684_linkedin"] = True
            if self.published_content_path is not None:
                # Issued historical intents and native request hashes stay immutable.
                previous = self.store.get_outbox_message(ids["message_id"])
                if not previous or json.loads(previous["payload"]).get("published_content_export"):
                    intent["published_content_export"] = "contentops.published_content.v1"
            if plan.get("measured_odds_piece"):
                intent["measured_odds_piece"] = plan["measured_odds_piece"]
            if plan.get("daily_digest"):
                from live_contentops.substack_daily_digest_v1 import validate_digest_plan
                packet = validate_digest_plan(self.store, work_item_id, plan)
                intent["daily_digest"] = packet["digest_id"]
                intent["native_payload"] = packet["native_payload"]
                intent["media_assets"] = packet.get("media_assets", [])
                # A digest is a link index, not a new analytical article in the feed.
                intent.pop("published_content_export", None)
            if plan.get("plan_analysis_page"):
                from live_contentops.plan_analysis_pages_v1 import validate_plan
                packet = validate_plan(self.store, work_item_id, plan)
                intent["plan_analysis_page"] = packet["page_id"]
                intent["native_payload"] = packet["native_payload"]
                intent["media_assets"] = packet.get("media_assets", [])
                # Decision 113: these plan records are web-only pages, outside
                # the ordinary newsletter's article quota and email digest.
                intent.pop("published_content_export", None)
            if plan.get("plan_analysis_link"):
                from live_contentops.plan_analysis_pages_v1 import validate_link_plan
                packet = validate_link_plan(self.store, work_item_id, plan)
                intent["plan_analysis_link"] = packet["link_id"]
                intent["native_payload"] = packet["native_payload"]
                if packet.get("kind") in {"daily_note", "daily_trend_board"}:
                    intent["media_assets"] = packet["media_assets"]
                if packet.get("kind") == "daily_trend_board":
                    intent["daily_trend_board"] = packet["board_id"]
                if packet.get("original_analysis_root"):
                    page = json.loads(self.store.get_outbox_message(packet["page_id"])["payload"])
                    intent["media_assets"] = page["media_assets"]
                intent.pop("published_content_export", None)
            if plan.get("plan_status_post"):
                # CC-306: a plan-state post freezes its validated copy per destination, as the
                # digest does; it is not an article, so it never enters the published feed.
                from live_contentops.plan_status_posts_v1 import validate_status_post_plan
                packet = validate_status_post_plan(self.store, work_item_id, plan)
                intent["plan_status_post"] = packet["key"]
                if packet.get("part"):
                    intent["plan_status_part"] = packet["part"]
                intent["native_payload"] = packet["payloads"][destination]
                intent.pop("published_content_export", None)
            if plan.get("event_pack"):
                from live_contentops.event_pack_v1 import validate_plan
                packet = validate_plan(self.store, work_item_id, plan)
                intent["event_pack"] = packet["identity"]
                intent["native_payload"] = (packet["payloads"][destination] if packet.get("payloads") else packet["native_payload"])
                intent["media_assets"] = packet["media_assets"]
                if packet.get("canonical_parent"):
                    intent.pop("published_content_export", None)
            if plan.get("sourced_reply"):
                from live_contentops.sourced_replies_v1 import validate_plan, payload as reply_payload
                row = validate_plan(self.store, work_item_id, plan)
                intent["sourced_reply"] = row["key"]
                if row.get("heavy_news_quote"):
                    from .heavy_news_quotes_v1 import quote_parent
                    intent["heavy_news_quote"] = row["key"]
                    intent["quote_parent"] = quote_parent(row)
                    intent["market_asset"] = row["market"]
                    intent["media_assets"] = [row["image"]]
                if row.get("x_api_mention"):
                    intent["x_api_mention"] = row["x_api_mention"]
                intent["native_payload"] = reply_payload(row)
                intent.pop("published_content_export", None)
            payload = _canonical_json(intent)
            expected_hash = str(item.get("payload_hash") or "")
            if item.get("payload") is not None and expected_hash:
                actual_hash = _hash(str(item.get("payload")))
                if actual_hash != expected_hash:
                    raise ValueError(f"publication_plan_payload_hash_mismatch:{destination}")
            if (plan.get("plan_status_post") and previous and previous["status"] == "READY"
                    and destination in {"telegram", "discord", "threads", "facebook_page", "instagram_business"}):
                self._bind_ready_reply_parent(previous, intent, ids)
            self.store.register_outbox_message(
                message_id=ids["message_id"], work_item_id=work_item_id,
                destination=destination, payload=payload, status="READY",
            )
            registered.append({"destination": destination, **ids})
            if destination in barred_browser_destinations():
                self._settle_barred_browser_no_write(self.store.get_outbox_message(ids["message_id"]))
            if company_copy and (not legacy_linkedin or plan.get("full_v1_distribution_required") is True):
                registered.append(self._register_routine_company_copy(work_item_id, plan_hash, intent, ids))
        return {"plan_hash": plan_hash, "registered": registered, "outbox_count": len(registered)}

    def _settle_barred_browser_no_write(self, message, *, cause=None):
        """Decision 109: one local barred-route no-write; preserve possibly sent posts."""
        intent = json.loads(str(message["payload"]))
        destination = str(message["destination"])
        from .neo_destination_handoff_v1 import suspended_routes
        cause = cause or {**suspended_routes(), **barred_browser_destinations()}[destination]
        ids = self._ids(str(intent["work_item_id"]), str(intent["plan_hash"]), destination)
        existing = self.store.get_platform_dispatch(ids["dispatch_id"])
        if existing and (existing.get("public_object_id") or existing.get("status") in {
                DISPATCH_CONFIRMED, UNKNOWN_WRITE, ATTEMPT_STARTED, NATIVE_NEO_PENDING, *OWNER_RETIRED_STATUSES}):
            return {"destination": destination, "status": existing["status"], "publish_called": False,
                "reason_code": "BARRED_BROWSER_EXISTING_WRITE_PRESERVED_API_OR_PERSON_READBACK_REQUIRED"}
        if not existing:
            self.store.register_platform_dispatch(dispatch_id=ids["dispatch_id"],
                message_id=ids["message_id"], platform=destination, status=DEFINITE_NO_WRITE)
        elif existing.get("status") != DEFINITE_NO_WRITE:
            self.store.set_dispatch_status(ids["dispatch_id"], DEFINITE_NO_WRITE)
        if message.get("status") != DEFINITE_NO_WRITE:
            self.store.set_outbox_status(ids["message_id"], DEFINITE_NO_WRITE)
        prior = next((r for r in self.store.get_reconciliations_for_work_item(intent["work_item_id"])
            if r["reconciliation_id"] == ids["reconciliation_id"]), None)
        if not prior:
            self.store.register_reconciliation(reconciliation_id=ids["reconciliation_id"],
                work_item_id=intent["work_item_id"], status=cause)
        elif prior["status"] != cause:
            self.store.set_reconciliation_status(ids["reconciliation_id"], cause)
        return {"destination": destination, "status": DEFINITE_NO_WRITE, "reason_code": cause,
            "dispatch_id": ids["dispatch_id"], "publish_called": False, "public_write_performed": False}

    def retire_barred_browser_distribution(self, *, destinations=None):
        """Settle held barred intents locally without dispatching another destination."""
        selected = set(destinations or barred_browser_destinations())
        outcomes = []
        for destination in sorted(selected & set(barred_browser_destinations())):
            for message in self.store.list_outbox_messages(destination=destination):
                intent = json.loads(str(message["payload"]))
                if intent.get("work_item_id") and intent.get("plan_hash"):
                    outcomes.append(self._settle_barred_browser_no_write(message))
        return {"status": "BARRED_BROWSER_DISTRIBUTION_RETIRED", "public_write_performed": False,
            "not_posted_count": sum(row["status"] == DEFINITE_NO_WRITE for row in outcomes),
            "preserved_count": sum(row["status"] != DEFINITE_NO_WRITE for row in outcomes),
            "outcomes": outcomes}

    def retire_x_browser_distribution(self):
        """Compatibility for the first CC-395 application."""
        return self.retire_barred_browser_distribution(destinations={"x"})

    def _register_routine_company_copy(self, work_item_id, plan_hash, member_intent, member_ids):
        """The Capital Chronicle company page gets the same reviewed LinkedIn copy.

        4 Nov: routine LinkedIn posts went only to Jim's member profile, so the
        company page showed nothing after 27 Oct. Same copy, same image, via Neo.
        """
        registration = registration_for_destination("linkedin_company")
        ids = self._ids(work_item_id, plan_hash, "linkedin_company")
        intent = {**member_intent, "routine_company_copy": True,
                  "company_copy_of_message_id": member_ids["message_id"],
                  "attempt_identity": ids["dispatch_id"],
                  "destination_plan": {**member_intent["destination_plan"], "destination": "linkedin_company",
                      "surface": registration.surface, "transport_type": registration.transport_type,
                      "adapter": registration.adapter, "expected_destination_identity": registration.expected_identity}}
        if not self.store.get_outbox_message(ids["message_id"]):
            self.store.register_outbox_message(message_id=ids["message_id"], work_item_id=work_item_id,
                destination="linkedin_company", payload=_canonical_json(intent), status="READY")
        return {"destination": "linkedin_company", **ids}

    @staticmethod
    def _substack_owner_screen(result):
        draft_id = str(result.get("draft_id") or "")
        page_id = str(result.get("page_id") or "")
        page_url = str(result.get("page_url") or "")
        if (not draft_id.isascii() or not draft_id.isdigit() or not page_id
                or page_url != "https://capitalchronicle.substack.com/publish/post/" + draft_id):
            raise ValueError("EXACT_SUBSTACK_DRAFT_CODE_SCREEN_REQUIRED")
        return {"status": "PENDING_JIM_EMAIL_CODE", "draft_id": draft_id, "page_id": page_id, "page_url": page_url}

    def _reconcile(
        self,
        dispatch: Mapping[str, Any],
        intent: Mapping[str, Any],
        *,
        provider_outcome: Mapping[str, Any] | None = None,
        pending_owner_screen: Mapping[str, Any] | None = None,
        observed_threads_root: tuple[str, str] | None = None,
        observed_wrap_root: tuple[str, str] | None = None,
    ) -> str:
        dispatch_id = str(dispatch["dispatch_id"])
        original_message = self.store.get_outbox_message(str(dispatch.get("message_id") or ""))
        confirmed_presentation_edit = False
        if original_message:
            resolved, confirmed_presentation_edit = self._resolve_reader_presentation(original_message)
            if resolved["payload"] != original_message["payload"]:
                intent = json.loads(resolved["payload"])
        destination = str(dispatch["platform"])
        if destination in barred_browser_destinations() and not intent.get("x_api_mention"):
            # Keep prior proof/ambiguity intact; Neo X readbacks are retired.
            rows = self.store.get_reconciliations_for_work_item(str(intent["work_item_id"]))
            key = "reconciliation_" + dispatch_id.removeprefix("dispatch_")
            return next((r["status"] for r in rows if r["reconciliation_id"] == key), RECONCILIATION_PENDING)
        object_id = str(dispatch.get("public_object_id") or "") or None
        object_url = str(dispatch.get("public_object_url") or "") or None
        if observed_threads_root:
            object_id, object_url = observed_threads_root
        if observed_wrap_root:
            object_id, object_url = observed_wrap_root
        awaiting_owner = destination == "substack" and (
            dispatch.get("status") == "SUBSTACK_DRAFT_AWAITING_OWNER" or pending_owner_screen is not None
        )
        if awaiting_owner:
            if pending_owner_screen is None:
                screen = self.store.get_outbox_message("substack-owner-screen-" + dispatch_id)
                pending_owner_screen = json.loads(screen["payload"]) if screen else None
            if pending_owner_screen is not None:
                object_id = pending_owner_screen["draft_id"]
                if intent.get("plan_analysis_page") == intent["work_item_id"] and not dispatch.get("public_object_url"):
                    from .plan_analysis_pages_v1 import open_page_deadline
                    from .plan_status_posts_v1 import _utc
                    row = self.store.get_outbox_message(intent["work_item_id"])
                    page = json.loads(row["payload"]) if row else {}
                    if page.get("plan", {}).get("plan_hash") == intent["plan_hash"]:
                        deadline = open_page_deadline(page)
                        if deadline and self._clock() >= _utc(deadline):
                            pending_owner_screen = {**pending_owner_screen, "cancel_on_or_after_utc": deadline}
                intent = {**intent, "pending_owner_screen": pending_owner_screen}
                executor = getattr(getattr(self.transport_runtime, "_neo_transport", None), "native_executor", None)
                if executor:
                    intent["owner_readback_invocation"] = executor.native_invocation_id
        ids = self._ids(str(intent["work_item_id"]), str(intent["plan_hash"]), destination)
        ids["reconciliation_id"] = "reconciliation_" + dispatch_id.removeprefix("dispatch_")
        registration = self._intent_registration(destination, intent)
        self._record_runtime_activity(
            intent,
            "CANONICAL_READBACK" if destination == "substack" else "RECONCILIATION",
            destination=destination,
        )
        try:
            if registration.transport_type in {"EDGE_CDP", "BROWSEROS_NEO_MCP"} and self.readiness_manager is not None:
                self.readiness_manager.ensure_destination_runtime_for_readback(destination)
            activity = (
                browser_activity(
                    "RECONCILIATION_ACTIVE",
                    reason="EXACT_DESTINATION_READBACK",
                    destination=destination,
                )
                if registration.transport_type == "EDGE_CDP" else nullcontext()
            )
            with activity:
                raw = self.transport_runtime.readback(
                    destination=destination,
                    public_object_id=object_id,
                    public_object_url=object_url,
                    intent=intent,
                )
            normalized = normalize_readback_result(raw or {}, public_object_id=object_id, destination=destination)
            if observed_wrap_root:
                normalized["write_absent"] = False
                if normalized["observed_public_object_url"] != object_url:
                    normalized.update(verified=False, write_exists=False, identity_match=False,
                                      error_class="OBSERVED_WRAP_ROOT_MISMATCH")
            if observed_threads_root:
                expected = (intent.get("native_payload") or {}).get("root_text") or ""
                checks = normalized.get("content_binding_checks", {})
                exact_root = (normalized["identity_match"]
                    and normalized["observed_public_object_url"] == object_url
                    and expected.split() == str(raw.get("visible_body_text") or "").split()
                    and all(checks.get(key) is True for key in ("account_match", "text_match", "media_match")))
                normalized["write_absent"] = False
                if not exact_root:
                    normalized.update(verified=False, write_exists=False, identity_match=False,
                                      error_class="OBSERVED_THREADS_ROOT_MISMATCH")
        except NativeNeoInputRequired:
            # Waiting for the active Desktop tool is not an observed readback failure.
            # Keep all existing public identity and reconciliation evidence intact.
            return RECONCILIATION_PENDING
        except Exception as exc:
            normalized = {
                "verified": False, "write_absent": False, "identity_match": False,
                "observed_public_object_id": None, "observed_public_object_url": None,
                "error_class": type(exc).__name__,
            }
        self._record_runtime_activity(intent, "RECONCILIATION", destination=destination)
        observed_url = str(
            normalized.get("observed_public_object_url")
            or dispatch.get("public_object_url")
            or ""
        ) or None
        if destination == "substack":
            normalized["canonical_url_valid"] = _valid_substack_canonical_url(observed_url)
            if normalized.get("verified") is True and not normalized["canonical_url_valid"]:
                normalized["verified"] = False
                normalized["identity_match"] = False
                normalized["error_class"] = "substack_canonical_url_missing_or_invalid"
        readback_packet = {
            "dispatch_id": dispatch_id,
            "destination": destination,
            "readback": normalized,
        }
        cancelled_code = False
        if awaiting_owner and (pending_owner_screen or {}).get("cancel_on_or_after_utc"):
            from .plan_substack_neo_v1 import EXPIRED_CODE_DRAFT_CLOSED
            cancelled_code = (normalized.get("source_status") == EXPIRED_CODE_DRAFT_CLOSED
                and normalized.get("write_absent") is True and not normalized.get("write_exists")
                and raw.get("cancelled_owner_screen") == pending_owner_screen)
        if cancelled_code:
            readback_packet["cancelled_owner_screen"] = pending_owner_screen
        bounded_provider_outcome = (
            _bounded_substack_provider_outcome(
                provider_outcome,
                expected_dispatch_id=dispatch_id,
                expected_draft_id=object_id,
            )
            if destination == "substack"
            else None
        )
        if bounded_provider_outcome is not None:
            # Evidence about request completion is retained beside strict readback. It does not
            # alter the reconciliation branch or supply public object/URL authority.
            readback_packet["provider_outcome"] = bounded_provider_outcome
        readback_data = _canonical_json(readback_packet)
        self.store.register_readback(
            readback_id="readback_" + _hash(readback_data)[:32],
            dispatch_id=dispatch_id,
            readback_data=readback_data,
        )
        if normalized.get("verified") is True:
            status = RECONCILED_CONFIRMED
            recovered_id = str(normalized.get("observed_public_object_id") or "") or object_id
            if recovered_id:
                self.store.register_platform_dispatch(
                    dispatch_id=dispatch_id,
                    message_id=str(dispatch["message_id"]),
                    platform=destination,
                    status=DISPATCH_CONFIRMED,
                    public_object_id=recovered_id,
                    public_object_url=observed_url,
                )
            self.store.set_dispatch_status(dispatch_id, DISPATCH_CONFIRMED)
            self.store.set_outbox_status(str(dispatch["message_id"]), DISPATCH_CONFIRMED)
        elif cancelled_code:
            status = EXPIRED_CODE_DRAFT_CLOSED
            self.store.set_dispatch_status(dispatch_id, DEFINITE_NO_WRITE)
            self.store.set_outbox_status(str(dispatch["message_id"]), DEFINITE_NO_WRITE)
        elif awaiting_owner:
            # A still-open draft/code screen never proves absence safe for another click.
            status = RECONCILIATION_PENDING
        elif normalized.get("write_absent") is True:
            status = RECONCILED_ABSENT_SAFE_TO_RETRY
            # The exact readback proved that the intended public write did not occur.  Clear
            # UNKNOWN_WRITE durably while preserving the stable draft/object id for audit. A
            # later bounded recovery pass may make one explicit retry under this same identity.
            self.store.set_dispatch_status(dispatch_id, RECONCILED_ABSENT_SAFE_TO_RETRY)
            self.store.set_outbox_status(
                str(dispatch["message_id"]), RECONCILED_ABSENT_SAFE_TO_RETRY
            )
        elif normalized.get("write_exists") is True:
            # Exact object identity proves the write occurred even when a stricter content/media
            # gate failed. Clear UNKNOWN_WRITE and end retry recovery without overstating strict
            # content/metrics readback. Stable provider identity still confirms publication.
            status = RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE
            recovered_id = str(normalized.get("observed_public_object_id") or "") or object_id
            if recovered_id:
                self.store.register_platform_dispatch(
                    dispatch_id=dispatch_id,
                    message_id=str(dispatch["message_id"]),
                    platform=destination,
                    status=DISPATCH_CONFIRMED,
                    public_object_id=recovered_id,
                    public_object_url=observed_url,
                )
            self.store.set_dispatch_status(dispatch_id, DISPATCH_CONFIRMED)
            self.store.set_outbox_status(str(dispatch["message_id"]), DISPATCH_CONFIRMED)
        else:
            status = RECONCILIATION_PENDING
        self.store.register_reconciliation(
            reconciliation_id=ids["reconciliation_id"],
            work_item_id=str(intent["work_item_id"]), status=status,
        )
        self.store.set_reconciliation_status(ids["reconciliation_id"], status)
        from live_contentops.article_publication_quality_v1 import settle_article_images
        try:
            settle_article_images(self, intent, destination=destination,
                                  status=DEFINITE_NO_WRITE if cancelled_code else status, canonical_url=observed_url,
                                  published_at_utc=normalized.get("observed_published_at_utc"))
            # Edit confirmation owns its image event and its clock. A later
            # readback of the same object is not another image publication.
            if status in _PUBLICATION_CONFIRMED_RECONCILIATIONS and not confirmed_presentation_edit:
                from live_contentops.article_publication_quality_v1 import observe_published_images
                observe_published_images(self, intent, dispatch, observed_url=observed_url,
                                         published_at_utc=normalized.get("observed_published_at_utc"))
        except (ValueError, OSError, KeyError, TypeError) as image_error:
            # An auxiliary fingerprint failure never changes exact public-object
            # truth or disables readback. Fresh writes still consult the register.
            self.store.register_incident(incident_id="image-register-sync-" + _hash(dispatch_id + status)[:24],
                work_item_id=intent["work_item_id"], severity="IMAGE_REGISTER_SYNC",
                description=_canonical_json({"policy": "JIM_DECISION_93", "dispatch_id": dispatch_id,
                                             "cause": type(image_error).__name__}))
        return status

    def cancel_unclaimed_status_post(self, message_id, *, reason):
        """Cancel an untouched status dispatch atomically; a claimed write needs readback."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        conn = self.store.get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM outbox_messages WHERE message_id=?", (message_id,)).fetchone()
            if not row or row["destination"].startswith("internal:"):
                raise ValueError("EXACT_STATUS_POST_DISPATCH_REQUIRED")
            intent = json.loads(row["payload"])
            if not intent.get("plan_status_post") or intent["plan_status_post"] != row["work_item_id"]:
                raise ValueError("EXACT_STATUS_POST_DISPATCH_REQUIRED")
            ids = self._ids(row["work_item_id"], intent["plan_hash"], row["destination"])
            if ids["message_id"] != message_id:
                raise ValueError("EXACT_STATUS_POST_INTENT_REQUIRED")
            readback_id = "cancel_unclaimed_" + ids["dispatch_id"]
            prior = conn.execute("SELECT readback_data FROM readbacks WHERE readback_id=?", (readback_id,)).fetchone()
            if prior and row["status"] in {DEFINITE_NO_WRITE, "PLAN_POST_SETTLED"}:
                result = json.loads(prior["readback_data"])
                if result.get("reason_code") != reason:
                    raise ValueError("STATUS_POST_CANCELLATION_REASON_CHANGED")
                conn.commit()
                return result
            dispatch = conn.execute("SELECT * FROM platform_dispatches WHERE dispatch_id=?", (ids["dispatch_id"],)).fetchone()
            if row["status"] != "READY" or dispatch is not None:
                raise ValueError("STATUS_POST_ALREADY_CLAIMED_READBACK_REQUIRED")
            requests = []
            for native in conn.execute("SELECT * FROM outbox_messages WHERE destination='internal:native-neo-tool' AND work_item_id=?", (row["work_item_id"],)):
                request = (json.loads(native["payload"]).get("request") or {})
                if request.get("destination") != row["destination"] or request.get("action") != "PUBLISH":
                    continue
                if request.get("intent_sha256") != sha256_of(intent):
                    raise ValueError("EXACT_STATUS_POST_INTENT_REQUIRED")
                for kind in ("started", "response"):
                    key = "native-neo-" + sha256_of([row["work_item_id"], request["request_sha256"], kind])
                    if conn.execute("SELECT 1 FROM outbox_messages WHERE message_id=?", (key,)).fetchone():
                        raise ValueError("STATUS_POST_ALREADY_CLAIMED_READBACK_REQUIRED")
                requests.append(native["message_id"])
            now = datetime.now(timezone.utc).isoformat()
            for key in requests:
                conn.execute("UPDATE outbox_messages SET status='NATIVE_NEO_SUPERSEDED' WHERE message_id=?", (key,))
            conn.execute("UPDATE outbox_messages SET status=? WHERE message_id=?", (DEFINITE_NO_WRITE, message_id))
            conn.execute("INSERT INTO platform_dispatches (dispatch_id,message_id,platform,status,dispatched_at) VALUES (?,?,?,?,?)",
                         (ids["dispatch_id"], message_id, row["destination"], DEFINITE_NO_WRITE, now))
            conn.execute("INSERT INTO reconciliations (reconciliation_id,work_item_id,status,reconciled_at) VALUES (?,?,?,?) "
                         "ON CONFLICT(reconciliation_id) DO UPDATE SET status=excluded.status,reconciled_at=excluded.reconciled_at",
                         (ids["reconciliation_id"], row["work_item_id"], reason, now))
            result = {"message_id": message_id, "dispatch_id": ids["dispatch_id"], "destination": row["destination"],
                      "status": DEFINITE_NO_WRITE, "reason_code": reason, "public_write_performed": False,
                      "intent_sha256": sha256_of(intent)}
            conn.execute("INSERT INTO readbacks (readback_id,dispatch_id,readback_data,read_at) VALUES (?,?,?,?)",
                         (readback_id, ids["dispatch_id"], _canonical_json(result), now))
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def cancel_unclaimed_note(self, message_id, *, reason):
        """End an exact queued Note with zero write, preserving all request bytes."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        conn = self.store.get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM outbox_messages WHERE message_id=?", (message_id,)).fetchone()
            if not row or row["destination"] != "substack_notes":
                raise ValueError("EXACT_SUBSTACK_NOTE_REQUIRED")
            intent = json.loads(row["payload"])
            ids = self._ids(row["work_item_id"], intent["plan_hash"], "substack_notes")
            if ids["message_id"] != message_id or not intent.get("plan_status_post"):
                raise ValueError("EXACT_STATUS_NOTE_REQUIRED")
            dispatch = conn.execute("SELECT * FROM platform_dispatches WHERE dispatch_id=?", (ids["dispatch_id"],)).fetchone()
            if (not dispatch or dispatch["status"] != NATIVE_NEO_PENDING
                    or dispatch["public_object_id"] or dispatch["public_object_url"]):
                raise ValueError("UNCLAIMED_PENDING_NOTE_REQUIRED")
            requests = []
            for native in conn.execute("SELECT * FROM outbox_messages WHERE destination='internal:native-neo-tool' AND work_item_id=?", (row["work_item_id"],)):
                packet = json.loads(native["payload"])
                request = packet.get("request") or {}
                if request.get("destination") != "substack_notes" or request.get("action") != "PUBLISH":
                    continue
                if request.get("intent_sha256") != sha256_of(intent):
                    raise ValueError("EXACT_NOTE_INTENT_REQUIRED")
                for kind in ("started", "response"):
                    key = "native-neo-" + sha256_of([row["work_item_id"], request["request_sha256"], kind])
                    if conn.execute("SELECT 1 FROM outbox_messages WHERE message_id=?", (key,)).fetchone():
                        raise ValueError("NOTE_ALREADY_CLAIMED_READBACK_REQUIRED")
                requests.append(native["message_id"])
            if not requests:
                raise ValueError("PENDING_NOTE_REQUEST_REQUIRED")
            for key in requests:
                conn.execute("UPDATE outbox_messages SET status='NATIVE_NEO_SUPERSEDED' WHERE message_id=?", (key,))
            conn.execute("UPDATE outbox_messages SET status=? WHERE message_id=?", (DEFINITE_NO_WRITE, message_id))
            conn.execute("UPDATE platform_dispatches SET status=? WHERE dispatch_id=?", (DEFINITE_NO_WRITE, ids["dispatch_id"]))
            conn.execute("INSERT INTO reconciliations (reconciliation_id,work_item_id,status,reconciled_at) VALUES (?,?,?,?) "
                "ON CONFLICT(reconciliation_id) DO UPDATE SET status=excluded.status,reconciled_at=excluded.reconciled_at",
                (ids["reconciliation_id"], row["work_item_id"], "RECONCILED_CANCELLED_NO_WRITE", datetime.now(timezone.utc).isoformat()))
            result = {"message_id": message_id, "dispatch_id": ids["dispatch_id"], "destination": "substack_notes",
                      "status": DEFINITE_NO_WRITE, "reason_code": reason, "public_write_performed": False}
            conn.execute("INSERT OR IGNORE INTO readbacks (readback_id,dispatch_id,readback_data,read_at) VALUES (?,?,?,?)",
                ("cancel_unclaimed_" + ids["dispatch_id"], ids["dispatch_id"], _canonical_json(result), datetime.now(timezone.utc).isoformat()))
            conn.execute("COMMIT")
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _destination_failure_key(destination, instant=None):
        from zoneinfo import ZoneInfo
        day = (instant or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York")).date().isoformat()
        return "incident_destination_day_" + _hash(destination + ":" + day)[:32], day

    @staticmethod
    def _transient_readiness_failure(detail):
        return (detail.get("stage") == "READINESS" and detail.get("status") == "TRANSIENT_DEGRADED"
                and not detail.get("dispatch_id"))

    def _destination_failure_cursor(self, destination, instant=None):
        incident_id, day = self._destination_failure_key(destination, instant)
        with self.store.get_read_only_connection() as conn:
            while True:
                resolved = conn.execute("SELECT 1 FROM incidents WHERE incident_id=?",
                    (incident_id + "_local_prewrite_resolved",)).fetchone()
                row = conn.execute("SELECT description FROM incidents WHERE incident_id=?", (incident_id,)).fetchone()
                failure = json.loads(row["description"]) if row else None
                if destination in LINKEDIN_DESTINATIONS and failure and conn.execute("""
                        SELECT 1 FROM platform_dispatches d JOIN outbox_messages o ON o.message_id=d.message_id
                        WHERE d.dispatch_id=? AND json_extract(o.payload,'$.destination_plan.transport_type')='OFFICIAL_MEMBER_API'
                        """, (failure.get("dispatch_id"),)).fetchone():
                    # A failure on the retired API says nothing about the browser route.
                    incident_id += "_after_local_prewrite_repair"
                    continue
                if destination == "x" and failure and not _x_platform_day_failure(failure):
                    # Retain old incidents as per-post evidence without holding unrelated X copies.
                    incident_id += "_after_local_prewrite_repair"
                    continue
                if (destination == "substack_notes" and failure and failure.get("status") == UNKNOWN_WRITE
                        and conn.execute("""SELECT 1 FROM platform_dispatches d
                            JOIN outbox_messages o ON o.message_id=d.message_id
                            WHERE d.dispatch_id=? AND d.platform='substack_notes'
                            AND json_extract(o.payload,'$.plan_status_post')=o.work_item_id""",
                            (failure.get("dispatch_id"),)).fetchone()):
                    # A plan Note's uncertain send remains on that exact dispatch.
                    incident_id += "_after_local_prewrite_repair"
                    continue
                local = failure and (_local_dispatch_refusal(failure)
                    or self._transient_readiness_failure(failure)
                    or failure.get("plan_preclick_retry") is True
                    or _local_missing_threads_text(destination, failure) or _local_identity_refusal(destination, failure)
                    or _local_instagram_validation_failure(destination, failure))
                confirmed = False
                if failure and failure.get("dispatch_id"):
                    dispatch_id = failure["dispatch_id"]
                    dispatch = conn.execute("SELECT status,public_object_id,public_object_url FROM platform_dispatches WHERE dispatch_id=? AND platform=?",
                        (dispatch_id, destination)).fetchone()
                    reconciliation = conn.execute("SELECT status FROM reconciliations WHERE reconciliation_id=?",
                        ("reconciliation_" + dispatch_id.removeprefix("dispatch_"),)).fetchone()
                    if ((failure.get("reason_code") or failure.get("safe_error_classification")) == "EVERY_POST_IMAGE_REQUIRED:" + destination
                            and failure.get("status") == DEFINITE_NO_WRITE and dispatch
                            and dispatch["status"] == DEFINITE_NO_WRITE
                            and not dispatch["public_object_id"] and not dispatch["public_object_url"]):
                        # The per-post image check refused before HTTP. It still
                        # checks every new intent, but cannot bar a later valid
                        # card as if the platform itself had failed.
                        local = True
                    confirmed = bool(dispatch and dispatch["status"] == DISPATCH_CONFIRMED
                        and dispatch["public_object_id"] and dispatch["public_object_url"]
                        and reconciliation and reconciliation["status"] == RECONCILED_CONFIRMED)
                    if (dispatch and dispatch["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY
                            and reconciliation and reconciliation["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY
                            and failure.get("safe_error_classification") in {
                                "ValueError", "NEO_RETURN_BINDING_OR_IDENTITY_MISMATCH", "NATIVE_NEO_CLAIMED_ACTION_WITHOUT_RETURN",
                                 "NEO_EXACT_PUBLIC_OBJECT_NOT_FOUND", "CC467_QUOTE_CLICK_RETURN_INCOMPLETE"}):
                        # CC-453: fresh authenticated absence resolves the old
                        # local validation/return exception; keep its exact retry
                        # budget. A still-unknown dispatch remains fenced above.
                        local = True
                if not resolved and not local and not confirmed:
                    return incident_id, day, failure
                # Preserve the original incident. A policy refusal before HTTP
                # or an exact subsequently confirmed write cannot consume the
                # destination's current failure circuit.
                incident_id += "_after_local_prewrite_repair"

    def _destination_day_failure(self, destination):
        return self._destination_failure_cursor(destination)[2]

    def resolve_local_neo_prewrite_failure(self, destination):
        """Keep a repaired local builder error from posing as a failed platform.

        No browser PUBLISH request means the native adapter never reached its
        executor. The exact dispatch still needs normal absence reconciliation;
        this only resolves the unrelated destination-wide daily circuit.
        """
        incident_id, _ = self._destination_failure_key(destination)
        with self.store.get_read_only_connection() as conn:
            while conn.execute("SELECT 1 FROM incidents WHERE incident_id=?", (incident_id + "_local_prewrite_resolved",)).fetchone():
                incident_id += "_after_local_prewrite_repair"
        failure = self._destination_day_failure(destination)
        if not failure or failure.get("safe_error_classification") not in {"KeyError", "ValueError"}:
            raise ValueError("LOCAL_NEO_PREWRITE_KEY_ERROR_REQUIRED")
        dispatch = self.store.get_platform_dispatch(failure["dispatch_id"]) or {}
        message = self.store.get_outbox_message(str(dispatch.get("message_id") or ""))
        intent = json.loads(message["payload"]) if message else {}
        if not intent.get("work_item_id") or destination != "substack":
            raise ValueError("EXACT_PLAN_PAGE_PREWRITE_FAILURE_REQUIRED")
        for row in self.store.list_outbox_messages(destination="internal:native-neo-tool", work_item_id=intent["work_item_id"]):
            request = json.loads(row["payload"]).get("request", {})
            if request.get("action") in {"PUBLISH", "EDIT_EXISTING"}:
                raise ValueError("NATIVE_WRITE_REQUEST_EXISTS_READBACK_REQUIRED")
        from .plan_analysis_pages_v1 import validate_intent
        from .neo_destination_handoff_v1 import NeoDestinationHandoff
        if intent.get("plan_analysis_page"):
            validate_intent(self.store, intent)
        # Exercise the repaired builder without a native executor or a write.
        NeoDestinationHandoff().request(destination=destination, action="READBACK", intent=intent)
        return self.store.register_incident(incident_id=incident_id + "_local_prewrite_resolved",
            work_item_id=intent["work_item_id"], severity="RESOLVED_LOCAL_PREWRITE",
            description=_canonical_json({"cause":"LOCAL_PAYLOAD_COMPILATION_BEFORE_NATIVE_EXECUTOR",
                "dispatch_id":dispatch["dispatch_id"], "browser_write_request_issued":False,
                "exact_dispatch_still_requires_readback":True}))

    def resolve_reconciled_native_preclick_failure(self, destination, *, native_executor, request_hash):
        """A bound pre-click refusal plus proven absence resolves its daily circuit.

        Retain both original observations. This performs no retry and cannot
        release a possibly sent object, missing return or platform restriction.
        """
        incident_id, _, failure = self._destination_failure_cursor(destination)
        if not failure or failure.get("safe_error_classification") != "NEO_RETURN_BINDING_OR_IDENTITY_MISMATCH":
            raise ValueError("NATIVE_PRECLICK_BINDING_FAILURE_REQUIRED")
        dispatch = self.store.get_platform_dispatch(failure["dispatch_id"]) or {}
        request = (native_executor._get(request_hash,"request") or {}).get("request",{})
        response = native_executor._get(request_hash,"response") or {}
        result = response.get("result") or {}
        if (request.get("action") != "PUBLISH" or request.get("destination") != destination
                or request.get("dispatch_attempt_identity") != dispatch.get("dispatch_id")
                or result.get("request_sha256") != request_hash
                or not result.get("native_tool_return_sha256")
                or result.get("status") != "FAILED_BEFORE_WRITE"
                or result.get("stage") != "BEFORE_PUBLISH_CLICK"
                or result.get("definite_no_write") is not True or result.get("public_write_performed") is not False
                or (result.get("native_tool_observation") or {}).get("dispatched_at_utc")
                or dispatch.get("public_object_id") or dispatch.get("public_object_url")
                or dispatch.get("status") != RECONCILED_ABSENT_SAFE_TO_RETRY):
            raise ValueError("EXACT_NATIVE_PRECLICK_AND_ABSENCE_REQUIRED")
        return self.store.register_incident(incident_id=incident_id+"_local_prewrite_resolved",
            work_item_id=request["work_item_id"],severity="RESOLVED_LOCAL_PREWRITE",
            description=_canonical_json({"cause":"OBSERVED_NATIVE_PRECLICK_REFUSAL_AND_RECONCILED_ABSENCE",
                "dispatch_id":dispatch["dispatch_id"],"request_hash":request_hash,
                "public_write_performed":False,"retry_performed":False}))

    def _record_destination_day_failure(self, intent, destination, detail, instant=None):
        # CC-401: reuse the incident table as the daily circuit, with first cause
        # retained by its idempotent insert. No new queue, ledger or scheduler.
        # A refusal made here before any platform call is not the platform failing (Ops Product, 10 Nov 2026).
        local_cause = detail.get("reason_code") or detail.get("safe_error_classification")
        plan_discord = destination == "discord" and intent.get("plan_status_post")
        discord_codes = str(local_cause or "").split(";") if plan_discord else []
        if ((destination == "x" and not _x_platform_day_failure(detail))
                or (destination == "substack_notes" and intent.get("plan_status_post")
                    and detail.get("status") == UNKNOWN_WRITE)
                # A single plan copy's ambiguous send or rejected reply has
                # its own receipt. A Discord rate limit affects future sends.
                or (plan_discord and detail.get("status") == UNKNOWN_WRITE
                    and not {"http_status:401", "http_status:429"}.intersection(discord_codes))
                or "DISCORD_ANNOUNCEMENT_REPLY_REJECTED" in discord_codes
                or self._transient_readiness_failure(detail)
                or detail.get("plan_preclick_retry") is True
                or _local_missing_threads_text(destination, detail) or _local_identity_refusal(destination, detail)
                or _local_instagram_validation_failure(destination, detail)
                or _local_dispatch_refusal(detail)):
            return
        incident_id, day, _ = self._destination_failure_cursor(destination, instant)
        self.store.register_incident(incident_id=incident_id,
            work_item_id=intent["work_item_id"], severity="DISPATCH_FAILURE",
            description=_canonical_json({**detail, "destination": destination, "et_day": day}))

    def _article_x_readiness(self, registration, item, dispatch_id):
        # Decision 112 still requires the exact read-only identity proof before
        # an X article send. CC-124 puts that check at the X dispatch itself.
        executor = getattr(getattr(self.transport_runtime, "_neo_transport", None), "native_executor", None)
        if getattr(executor, "native_neo_protocol", False):
            proof = executor.readiness(registration.surface)
            if not (
                proof.get("authenticated") is True
                and proof.get("native_executor_bound") is True
                and proof.get("proof_fresh") is True
                and proof.get("public_handle") == registration.expected_public_handle
            ):
                return "SESSION_UNAVAILABLE"
        if self.readiness_manager is not None:
            row = self.readiness_manager.verify_destination_jit(
                "x", reason="PUBLICATION", persist=True, attempt_identity=dispatch_id
            ) or {}
        elif callable(self.readiness_provider):
            row = self.readiness_provider("x") or {}
        else:
            return self._readiness("x", item)

        state = str(row.get("readiness_state") or row.get("status") or "")
        if state in READY_STATES and (
            row.get("identity_match") in (False, 0, "false", "False")
            or row.get("write_eligible") in (False, 0, "false", "False")
        ):
            return "SESSION_UNAVAILABLE"
        return state

    def _dispatch_message(self, message, *, canonical_url, explicit_reconciled_absent_retry=False,
                          explicit_transport_correction_retry=False, recovery_public_object_url=None):
        outcome = self._dispatch_message_once(message, canonical_url=canonical_url,
            explicit_reconciled_absent_retry=explicit_reconciled_absent_retry,
            explicit_transport_correction_retry=explicit_transport_correction_retry,
            recovery_public_object_url=recovery_public_object_url)
        if outcome.get("status") == DEFINITE_NO_WRITE:
            # CC-515: a per-day first failure lost later attempts' causes. Keep
            # each fixed cause in the existing exact-dispatch readback audit.
            cause = outcome.get("reason_code") or outcome.get("safe_error_classification")
            if cause:
                dispatch_id = outcome.get("dispatch_id") or "dispatch_" + str(
                    message["message_id"]).removeprefix("outbox_")
                if self.store.get_platform_dispatch(dispatch_id):
                    record = {"dispatch_id": dispatch_id, "destination": message["destination"],
                        "status": DEFINITE_NO_WRITE, "reason_code": str(cause)[:200],
                        "publish_called": bool(outcome.get("publish_called")), "public_write_performed": False}
                    payload = _canonical_json(record)
                    self.store.register_readback(readback_id="no-write-cause-" + _hash(payload)[:32],
                        dispatch_id=dispatch_id, readback_data=payload)
        return outcome

    def _dispatch_message_once(
        self,
        message: Mapping[str, Any],
        *,
        canonical_url: Optional[str],
        explicit_reconciled_absent_retry: bool = False,
        explicit_transport_correction_retry: bool = False,
        recovery_public_object_url: Optional[str] = None,
    ) -> dict[str, Any]:
        message = self._effective_message(message)
        intent = json.loads(str(message["payload"]))
        destination = str(message["destination"])
        if destination in barred_browser_destinations():
            return self._settle_barred_browser_no_write(message)
        item = dict(intent["destination_plan"])
        registration = self._intent_registration(destination, intent)
        ids = self._ids(str(intent["work_item_id"]), str(intent["plan_hash"]), destination)
        existing = self.store.get_platform_dispatch(ids["dispatch_id"])
        if destination == "linkedin" and registration.transport_type == "OFFICIAL_MEMBER_API" and not existing:
            return self._settle_barred_browser_no_write(message, cause="CC684_LINKEDIN_MEMBER_API_RETIRED")
        if existing is None:
            if str(message.get("status") or "") == PLAN_PAGE_EXPIRED_STALE_NO_WRITE:
                return {
                    "destination": destination,
                    "status": PLAN_PAGE_EXPIRED_STALE_NO_WRITE,
                    "publish_called": False,
                    "public_write_performed": False,
                }
            if destination == "substack" and intent.get("plan_analysis_page"):
                stale_plan, stale_reason = self._substack_plan_page_is_stale(message, intent)
                if stale_plan:
                    self._expire_stale_plan_page(
                        message,
                        reason=stale_reason or "SUBSTACK_PLAN_EXPIRED",
                    )
                    return {
                        "destination": destination,
                        "status": PLAN_PAGE_EXPIRED_STALE_NO_WRITE,
                        "reason_code": stale_reason,
                        "publish_called": False,
                        "public_write_performed": False,
                    }
            from .audience_feedback_v1 import stopped_type_for_new_message
            stopped = stopped_type_for_new_message(self.store, message, intent)
            if stopped:
                claimed = self.store.claim_platform_dispatch_attempt(dispatch_id=ids["dispatch_id"],
                    message_id=ids["message_id"], platform=destination, expected_status=None)
                if not claimed:
                    actual = self.store.get_platform_dispatch(ids["dispatch_id"]) or {}
                    return {"destination": destination, "status": actual.get("status", UNKNOWN_WRITE),
                            "publish_called": False, "reason_code": "EXACT_DISPATCH_ALREADY_CLAIMED"}
                self.store.set_dispatch_status(ids["dispatch_id"], DEFINITE_NO_WRITE)
                self.store.set_outbox_status(ids["message_id"], DEFINITE_NO_WRITE)
                self.store.register_reconciliation(reconciliation_id=ids["reconciliation_id"],
                    work_item_id=intent["work_item_id"], status=stopped["reason_code"])
                return {**stopped, "destination": destination, "dispatch_id": ids["dispatch_id"],
                        "status": DEFINITE_NO_WRITE, "publish_called": False}
        restored_x_no_write = False
        restored_substack_no_write = False
        repaired_composer_no_write = False
        # CC-393: a forbidden fresh Neo route is settled before readiness can
        # request a browser identity probe. Existing attempts keep recovery.
        if existing is None and registration.transport_type == "BROWSEROS_NEO_MCP":
            from live_contentops.neo_destination_handoff_v1 import _prohibited_write
            refused = _prohibited_write(destination)
            if refused is not None:
                claimed = self.store.claim_platform_dispatch_attempt(dispatch_id=ids["dispatch_id"],
                    message_id=ids["message_id"], platform=destination, expected_status=None)
                if not claimed:
                    actual = self.store.get_platform_dispatch(ids["dispatch_id"]) or {}
                    return {"destination": destination, "status": actual.get("status", UNKNOWN_WRITE),
                            "publish_called": False, "reason_code": "EXACT_DISPATCH_ALREADY_CLAIMED"}
                self.store.set_dispatch_status(ids["dispatch_id"], DEFINITE_NO_WRITE)
                self.store.set_outbox_status(ids["message_id"], DEFINITE_NO_WRITE)
                self.store.register_reconciliation(reconciliation_id=ids["reconciliation_id"],
                    work_item_id=intent["work_item_id"], status=refused["reason_code"])
                return {**refused, "status": DEFINITE_NO_WRITE, "destination": destination,
                        "dispatch_id": ids["dispatch_id"], "publish_called": False}
        if intent.get("distribution_policy") == "SITE_FIRST_V1":
            confirmed_site, observed_site_absence, _ = _site_first_owners()
            site = confirmed_site(self.store, intent["work_item_id"], intent)
            absent = not site and observed_site_absence(self.store, intent["work_item_id"], intent)
            if not site and not absent:
                return {"destination": destination, "status": "WAITING_SITE_READBACK", "publish_called": False}
            if destination != "substack" and site:
                canonical_url = site
            elif destination == "substack" and site and not getattr(self, "_site_social_pass_complete", False):
                return {"destination": destination, "status": "SUBSTACK_AFTER_SOCIAL_PASS", "publish_called": False}
        if self._dispatch_quarantine(existing):
            return {"destination": destination, "status": "QUARANTINED_UNKNOWN_WRITE_READBACK_OWED",
                    "dispatch_id": ids["dispatch_id"], "publish_called": False}
        native_pending_resume = bool(existing and existing.get("status") == NATIVE_NEO_PENDING
            and registration.transport_type == "BROWSEROS_NEO_MCP")
        if native_pending_resume:
            # A background/default recovery owner cannot consume another Desktop's
            # claimed action through an unbound/read-only transport. Such a transport's
            # FAILED_BEFORE_WRITE result says nothing about the in-flight native action.
            executor = getattr(getattr(self.transport_runtime, "_neo_transport", None), "native_executor", None)
            if (not getattr(executor, "native_neo_protocol", False)
                    or not getattr(executor, "allow_publish", False)
                    or getattr(executor, "operation_id", None) != intent["work_item_id"]
                    or getattr(getattr(executor, "store", None), "db_path", None) != self.store.db_path):
                return {"destination": destination, "status": NATIVE_NEO_PENDING,
                    "reason_code": "EXACT_NATIVE_OPERATION_EXECUTOR_REQUIRED", "publish_called": False}
        if existing:
            reconciliation_status = None
            getter = getattr(self.store, "get_reconciliations_for_work_item", None)
            if callable(getter):
                reconciliation_status = next(
                    (
                        str(row.get("status") or "")
                        for row in getter(str(intent["work_item_id"]))
                        if str(row.get("reconciliation_id") or "")
                        == ids["reconciliation_id"]
                    ),
                    None,
                )
            recovery_object_id = str(existing.get("public_object_id") or "") or None
            restored_x_no_write = bool(destination == "x" and intent.get("plan_status_post")
                and existing.get("status") == DEFINITE_NO_WRITE
                and not existing.get("public_object_id") and not existing.get("public_object_url")
                and reconciliation_status == "X_NON_API_AUTOMATION_PROHIBITED")
            if restored_x_no_write:
                from live_contentops.plan_status_posts_v1 import require_active_x_restoration
                try:
                    require_active_x_restoration(self.store, intent)
                except (ValueError, OSError, KeyError, TypeError) as exc:
                    return {"destination": destination, "status": DEFINITE_NO_WRITE,
                        "reason_code": str(exc), "publish_called": False}
            retry_eligible = bool(
                explicit_reconciled_absent_retry
                and str(existing.get("status") or "") == RECONCILED_ABSENT_SAFE_TO_RETRY
                and reconciliation_status == RECONCILED_ABSENT_SAFE_TO_RETRY
                and (destination != "substack" or recovery_object_id)
                and (not _single_plan_copy_retry(intent, destination)
                     or not (recovery_object_id or existing.get("public_object_url")))
            )
            if retry_eligible and destination == "substack_notes" and _single_plan_copy_retry(intent, destination):
                from .neo_destination_handoff_v1 import IDENTITIES, NeoDestinationHandoff
                original = NeoDestinationHandoff(store=self.store)._readback_identity(destination, intent, None)
                if original != IDENTITIES[destination]:
                    return {"destination": destination, "status": RECONCILED_ABSENT_SAFE_TO_RETRY,
                            "reason_code": "PLAN_NOTE_ORIGINAL_AUTHOR_CHANGED", "publish_called": False}
            retry_eligible = retry_eligible or restored_x_no_write
            # CC-453 / decision 119: an owner reopening the account's route
            # releases only its definite pre-send suspension refusal. A prior
            # ambiguous attempt or known public object still follows readback.
            from .neo_destination_handoff_v1 import _prohibited_write
            restored_substack_no_write = bool(
                destination in {"substack", "substack_notes"}
                and existing.get("status") == DEFINITE_NO_WRITE
                and not existing.get("public_object_id") and not existing.get("public_object_url")
                and reconciliation_status in {"SUBSTACK_ACCOUNT_SUSPENDED", "SUBSTACK_ACCOUNT_SUSPENDED_IMPERSONATION"}
                and _prohibited_write(destination) is None)
            retry_eligible = retry_eligible or restored_substack_no_write
            executor = getattr(getattr(self.transport_runtime, "_neo_transport", None), "native_executor", None)
            repaired_request = getattr(executor, "repaired_prewrite_request", None)
            repair_proof = (repaired_request(existing) if callable(repaired_request)
                and not self._message_is_stale(message, intent) else None)
            repaired_composer_no_write = bool(repair_proof
                and reconciliation_status in {None, "NEO_COMPOSER_PREPARATION_FAILED",
                    "NEO_COMPOSER_PAYLOAD_MISMATCH", "NEO_REGISTERED_PROFILE_UNAVAILABLE", "NEO_CONTROL_COVERED_ACT",
                    "PLAN_SUBSTACK_EXACT_DRAFT_MISMATCH"})
            if repaired_composer_no_write and reconciliation_status is None:
                # Older definite no-writes omitted a reconciliation row. Retain
                # their immutable native return and record its actual pre-click
                # cause before the existing atomic dispatch claim can resume it.
                reconciliation_status = repair_proof["reason_code"]
                self.store.register_reconciliation(reconciliation_id=ids["reconciliation_id"],
                    work_item_id=intent["work_item_id"],status=reconciliation_status)
            retry_eligible = retry_eligible or repaired_composer_no_write
            correction_retry_eligible = bool(
                explicit_transport_correction_retry
                and (
                    (
                        (
                            destination in {"facebook_page", "instagram_business", "linkedin"}
                            or (
                                destination == "linkedin"
                                and intent.get("dated_distribution_recovery")
                                and registration.transport_type == "BROWSEROS_NEO_MCP"
                            )
                        )
                        and str(existing.get("status") or "") in {
                            DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE,
                            RECONCILED_ABSENT_SAFE_TO_RETRY,
                            *({DERIVATIVE_EXPIRED_STALE_NO_WRITE} if intent.get("dated_distribution_recovery") else set()),
                        }
                        and reconciliation_status == RECONCILED_ABSENT_SAFE_TO_RETRY
                    )
                    or (
                        destination == "x"
                        and str(existing.get("status") or "") == DISPATCH_CONFIRMED
                        and reconciliation_status
                        == RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE
                        and str(
                            recovery_public_object_url
                            or existing.get("public_object_url")
                            or ""
                        ).startswith("https://x.com/")
                    )
                )
            )
            correction_retry_eligible = correction_retry_eligible or bool(
                explicit_transport_correction_retry and intent.get("reader_presentation_review")
                and existing.get("status") == DERIVATIVE_EXPIRED_STALE_NO_WRITE
                and not existing.get("public_object_id"))
            threads_reply_recovery = bool(
                explicit_transport_correction_retry and destination == "threads"
                and intent.get("measured_odds_piece") == intent["work_item_id"]
                and existing["status"] == DISPATCH_CONFIRMED
                and reconciliation_status == RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE
                and existing.get("public_object_id") and existing.get("public_object_url"))
            correction_retry_eligible = correction_retry_eligible or threads_reply_recovery
            if not (retry_eligible or correction_retry_eligible or native_pending_resume):
                return {
                    "destination": destination,
                    "status": str(existing["status"]),
                    "publish_called": False,
                    "public_object_id": existing.get("public_object_id"),
                    "public_object_url": existing.get("public_object_url"),
                    "reconciliation_status": reconciliation_status,
                }
            # R1 P3-2 / R3 #8 (30 Nov 2026): the plan-page staleness rule also runs before
            # any retry of a Substack plan page (explicit RECONCILED_ABSENT retry, reopened
            # route or repaired composer), so a proven-absent old page never goes out late.
            # It writes nothing; an in-flight native return is still consumed.
            if (not native_pending_resume and destination == "substack"
                    and intent.get("plan_analysis_page")):
                stale_plan, stale_reason = self._substack_plan_page_is_stale(message, intent)
                if stale_plan:
                    return {
                        "destination": destination,
                        "status": "RETRY_BLOCKED_PLAN_PAGE_STALE",
                        "reason_code": stale_reason or "SUBSTACK_PLAN_EXPIRED",
                        "dispatch_status": str(existing["status"]),
                        "publish_called": False,
                        "public_write_performed": False,
                    }
            if destination == "substack" and not native_pending_resume:
                intent = {**intent, "recovery_public_object_id": recovery_object_id}
            elif threads_reply_recovery:
                intent = {**intent, "recovery_public_object_id": recovery_object_id,
                          "recovery_public_object_url": existing["public_object_url"]}
            elif correction_retry_eligible and destination == "x":
                intent = {
                    **intent,
                    "recovery_public_object_url": str(
                        recovery_public_object_url
                        or existing.get("public_object_url")
                        or ""
                    ),
                }
        # Existing ambiguous writes and native claims are consumed/read back by
        # their original recovery path. Only fresh/definitely absent writes skip.
        if not (native_pending_resume or _is_plan_copy(intent)):
            failure = self._destination_day_failure(destination)
            if failure and not (repaired_composer_no_write and failure.get("dispatch_id") == ids["dispatch_id"]):
                return {"destination": destination, "status": "DESTINATION_FAILED_ET_DAY_SKIP",
                        "publish_called": False, "reason_code": "DESTINATION_FAILED_ET_DAY_SKIP",
                        "first_failure": failure}
        dependency = item.get("canonical_url_dependency")
        if dependency and not (canonical_url or intent.get("canonical_url")):
            return {"destination": destination, "status": "WAITING_CANONICAL_URL", "publish_called": False}
        if dependency and canonical_url:
            if (explicit_reconciled_absent_retry or explicit_transport_correction_retry or native_pending_resume
                    or restored_substack_no_write):
                # The original attempt already froze exact canonical-bound bytes before its
                # dispatch marker. Recovery must reuse them byte-for-byte, never mutate them.
                if str(intent.get("canonical_url") or "") != canonical_url:
                    return {
                        "destination": destination,
                        "status": "RETRY_BLOCKED_CANONICAL_PAYLOAD_IDENTITY_MISMATCH",
                        "publish_called": False,
                    }
            else:
                finalizer = getattr(self.transport_runtime, "finalize_intent", None)
                if callable(finalizer):
                    intent = dict(finalizer(destination=destination, intent=intent, canonical_url=canonical_url))
                else:
                    intent["canonical_url"] = canonical_url
                finalized_payload = _canonical_json(intent)
                if not intent.get("reader_presentation_review"):
                    self.store.finalize_outbox_payload_before_dispatch(
                        message_id=ids["message_id"], payload=finalized_payload, status="READY",
                    )
            item = dict(intent["destination_plan"])
        # Re-read durable mode immediately before every new adapter write.
        mode = "AUTONOMOUS_DEFAULT" if native_pending_resume else self._mode()
        if mode != "AUTONOMOUS_DEFAULT":
            return {"destination": destination, "status": f"WRITE_BLOCKED_{mode}", "publish_called": False}
        # R1 P2-2 (Ops Product, 30 Nov 2026): the routes file holds every transport, not only
        # Neo. An API route (Telegram, Discord, Facebook, Instagram, Threads) that the routes
        # file names makes no adapter call and changes no row, fresh copy or retry alike, so
        # an owed result stays owed (decision 106) until the route reopens. Neo routes keep
        # their own barrier above and in the handoff.
        if registration.transport_type != "BROWSEROS_NEO_MCP":
            from live_contentops.neo_destination_handoff_v1 import suspended_routes
            route_cause = suspended_routes().get(destination)
            if route_cause:
                return {"destination": destination, "status": ROUTE_SUSPENDED_HELD,
                        "reason_code": route_cause, "publish_called": False,
                        "public_write_performed": False}
        # Jim's decision 83: no copy or link to the preview or any other host, on any destination.
        from live_contentops.preview_link_guard_v1 import find_forbidden_link, posted_values, refusal
        forbidden = find_forbidden_link(*posted_values(intent, canonical_url))
        if forbidden:
            return refusal(destination, forbidden)
        from live_contentops.public_time_v1 import REASON as TIME_REASON, find_forbidden_public_time, public_media_text
        wrong_time = find_forbidden_public_time(*posted_values(intent, canonical_url), public_media_text(intent.get("media_assets")))
        if wrong_time:
            return {**refusal(destination, wrong_time), "status": TIME_REASON, "reason_code": TIME_REASON}
        # Decision 124: one image contract for every fresh post, before any
        # destination probe or adapter call. Existing in-flight returns and
        # ambiguous writes still follow their original readback path.
        if not native_pending_resume:
            from .publication_image_contract_v1 import validate_write, write_refusal
            try:
                validate_write(self, intent, destination)
            except Exception as error:
                image_error = write_refusal(error)
                reconciliation_reason = str(image_error)
                if image_error is not error:
                    # Persist the first error and path for the next run.
                    reconciliation_reason += ": " + _canonical_json(image_error.details)
                claimed = self.store.claim_platform_dispatch_attempt(
                    dispatch_id=ids["dispatch_id"], message_id=ids["message_id"], platform=destination,
                    expected_status=existing.get("status") if existing else None)
                if not claimed:
                    actual = self.store.get_platform_dispatch(ids["dispatch_id"]) or {}
                    return {"destination": destination, "status": actual.get("status", UNKNOWN_WRITE),
                            "publish_called": False, "reason_code": "EXACT_DISPATCH_ALREADY_CLAIMED"}
                self.store.set_dispatch_status(ids["dispatch_id"], DEFINITE_NO_WRITE)
                self.store.set_outbox_status(ids["message_id"], DEFINITE_NO_WRITE)
                self.store.register_reconciliation(reconciliation_id=ids["reconciliation_id"],
                    work_item_id=intent["work_item_id"], status=reconciliation_reason)
                return {"destination": destination, "status": DEFINITE_NO_WRITE, "publish_called": False,
                        "reason_code": str(image_error), "image_contract_details": image_error.details,
                        "dispatch_id": ids["dispatch_id"]}
        if intent.get("sourced_reply"):
            from live_contentops.sourced_replies_v1 import validate_intent, reserve, read_target
            row = validate_intent(self.store, intent)
            if row.get("x_api_mention"):
                read_target(row, store=self.store)
            else:
                read_target(row)
            reserve(self.store, row, datetime.now(timezone.utc))
        if intent.get("event_pack"):
            from live_contentops.event_pack_v1 import validate_intent
            validate_intent(self.store, intent)
        if intent.get("plan_status_post"):
            from live_contentops.plan_status_posts_v1 import validate_status_post_intent
            validate_status_post_intent(self.store, intent)
        elif intent.get("plan_analysis_page"):
            from live_contentops.plan_analysis_pages_v1 import validate_intent
            validate_intent(self.store, intent)
        elif intent.get("plan_analysis_link"):
            from live_contentops.plan_analysis_pages_v1 import validate_link_intent
            validate_link_intent(self.store, intent)
        elif self.published_content_path is not None and not intent.get("daily_digest") and not intent.get("sourced_reply"):
            from live_contentops.published_content_v1 import article_metadata, read_records
            from live_contentops.event_article_guard_v1 import check_publication_copy
            metadata = article_metadata(intent)
            public_copy = {"payload": intent.get("payload") or item.get("payload")}
            if intent.get("measured_odds_piece"):
                from .measured_odds_series_v1 import publication_check_copy
                public_copy = publication_check_copy(public_copy, intent)
            check_publication_copy(public_copy,
                conditional_calls=metadata["conditional_calls"], require_notice=False, require_call_text=False)
            if self.published_content_path.exists():
                read_records(self.published_content_path)
        if intent.get("daily_digest"):
            from live_contentops.substack_daily_digest_v1 import validate_digest_intent
            validate_digest_intent(self.store, intent)
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        native = self.store.get_outbox_message("native-operation-binding-" + sha256_of(intent["work_item_id"]))
        if native:
            from live_contentops.native_desktop_editorial_v1 import require_current_final_visual_review
            try:
                require_current_final_visual_review(self.store, run_id=intent["work_item_id"])
            except (ValueError, OSError, KeyError, TypeError) as visual_error:
                return {"destination": destination, "status": "FINAL_VISUAL_REPAIR_OR_REVIEW_REQUIRED",
                        "blocker": str(visual_error), "publish_called": False}
        self._record_runtime_activity(intent, "PUBLICATION_JIT", destination=destination)
        if native_pending_resume:
            # Only consume the same durable request/return. Its Desktop action claim checks
            # current mode itself; a lost claimed return becomes UNKNOWN, never another click.
            readiness = "READY_AUTHENTICATED"
        elif destination == "x" and self._full_v1_distribution_required(intent):
            try:
                readiness = self._article_x_readiness(registration, item, ids["dispatch_id"])
            except NativeNeoInputRequired as pending:
                return {"destination": destination, "status": NATIVE_NEO_PENDING,
                        "native_tool_request": pending.request, "publish_called": False}
            except Exception as exc:
                return {"destination": destination, "status": "READINESS_CHECK_FAILED",
                        "safe_error_classification": type(exc).__name__, "publish_called": False}
        elif (destination == "linkedin" and registration.transport_type == "BROWSEROS_NEO_MCP"
                and not intent.get("cc684_linkedin")):
            executor = getattr(getattr(self.transport_runtime, "_neo_transport", None), "native_executor", None)
            if not getattr(executor, "native_neo_protocol", False):
                return {"destination": destination, "status": "EXACT_NATIVE_OPERATION_EXECUTOR_REQUIRED", "publish_called": False}
            proof = executor.readiness(registration.surface)
            readiness = "READY_AUTHENTICATED" if (proof.get("authenticated") and proof.get("native_executor_bound")
                and proof.get("proof_fresh") and proof.get("public_handle") == registration.expected_public_handle) else "SESSION_UNAVAILABLE"
        elif self.readiness_manager is not None:
            cached_failure = None
            cached_failure_fn = getattr(self.readiness_manager, "cached_failed_jit_attempt", None)
            if callable(cached_failure_fn):
                cached_failure = cached_failure_fn(
                    destination, attempt_identity=ids["dispatch_id"]
                )
            readiness_row = cached_failure or self.readiness_manager.verify_destination_jit(
                destination,
                reason="PUBLICATION",
                persist=True,
                attempt_identity=ids["dispatch_id"],
            )
            readiness = str(readiness_row.get("readiness_state") or "")
        else:
            readiness = self._readiness(destination, item)
        if readiness not in READY_STATES:
            self._record_destination_day_failure(intent, destination,
                {"status": readiness or "READINESS_UNKNOWN", "stage": "READINESS"})
            return {"destination": destination, "status": readiness or "READINESS_UNKNOWN", "publish_called": False}
        from live_contentops.article_publication_quality_v1 import before_article_write
        try:
            if not native_pending_resume:
                # A resume consumes the frozen native request/return and can
                # reveal an already-completed write. begin() checks any actual
                # unclaimed browser write; never block consuming its result.
                before_article_write(self, intent, destination)
        except (ValueError, OSError, KeyError, TypeError) as quality_error:
            cause = str(quality_error) if isinstance(quality_error, ValueError) else type(quality_error).__name__
            return {"destination": destination, "status": cause, "reason_code": cause, "publish_called": False}
        single_plan_retry = bool(_single_plan_copy_retry(intent, destination)
                                 and (explicit_reconciled_absent_retry or repaired_composer_no_write))
        claimed = self.store.claim_platform_dispatch_attempt(dispatch_id=ids["dispatch_id"],
            message_id=ids["message_id"], platform=destination,
            expected_status=existing.get("status") if existing else None,
            **({"retry_incident_id": self._retry_incident_id(ids["dispatch_id"])} if single_plan_retry else {}),
            **({"policy_no_write_cause": "X_NON_API_AUTOMATION_PROHIBITED"} if restored_x_no_write else
               {"policy_no_write_cause": reconciliation_status} if restored_substack_no_write or repaired_composer_no_write else {}))
        if not claimed:
            actual = self.store.get_platform_dispatch(ids["dispatch_id"]) or {}
            return {"destination": destination, "status": actual.get("status", UNKNOWN_WRITE),
                    "publish_called": False, "reason_code": "EXACT_DISPATCH_ALREADY_CLAIMED"}
        authorization = {
            "schema_version": "contentops.canonical_machine_authorization.v1",
            "operating_mode": mode,
            "work_item_id": intent["work_item_id"],
            "package_identity": intent.get("package_identity"),
            "payload_hash": item.get("payload_hash"),
            "destination": destination,
            "policy_version": intent.get("policy_mode_version"),
            "dispatch_attempt_identity": ids["dispatch_id"],
        }
        registration = self._intent_registration(destination, intent)
        self._record_runtime_activity(
            intent,
            "CANONICAL_DISPATCH" if destination == "substack" else "DERIVATIVE_DISPATCH",
            destination=destination,
        )
        dispatch_call_started_at = datetime.now(timezone.utc).isoformat()
        plan_preclick_retry = False
        try:
            activity = (
                browser_activity(
                    "PUBLICATION_ACTIVE",
                    reason="EXACT_DESTINATION_PUBLICATION",
                    destination=destination,
                )
                if registration.transport_type == "EDGE_CDP" else nullcontext()
            )
            with activity:
                raw = self.transport_runtime.publish(
                    destination=destination,
                    intent={**intent, "canonical_url": canonical_url or intent.get("canonical_url")},
                    authorization_context=authorization,
                )
            if destination == "substack" and raw.get("status") in {
                    "PENDING_JIM_EMAIL_CODE", "SUBSTACK_DRAFT_AWAITING_OWNER"}:
                # A completed draft/code screen is neither publication nor an absent write.
                # Keep its identity for readback; never allocate an automatic retry/wait.
                screen = self._substack_owner_screen(raw)
                self.store.register_outbox_message(message_id="substack-owner-screen-" + ids["dispatch_id"],
                    work_item_id=intent["work_item_id"], destination="internal:substack-owner-screen",
                    payload=_canonical_json(screen), status="SUBSTACK_DRAFT_AWAITING_OWNER")
                result = {"status": "SUBSTACK_DRAFT_AWAITING_OWNER",
                    "public_object_id": screen["draft_id"], "public_object_url": None,
                    "reason_code": "PENDING_JIM_EMAIL_CODE"}
            else:
                result = normalize_dispatch_result(
                    raw or {}, destination=destination, surface=registration.surface,
                    transport_type=registration.transport_type,
                )
                if (result["status"] == DEFINITE_NO_WRITE and intent.get("plan_status_post")
                        and registration.transport_type == "BROWSEROS_NEO_MCP"):
                    from .neo_endpoint_executor_v1 import retryable_unsent_plan_copy

                    plan_preclick_retry = retryable_unsent_plan_copy(raw or {})
        except NativeNeoInputRequired as pending:
            self.store.set_dispatch_status(ids["dispatch_id"], NATIVE_NEO_PENDING)
            self.store.set_outbox_status(ids["message_id"], NATIVE_NEO_PENDING)
            return {"destination": destination, "status": NATIVE_NEO_PENDING, "publish_called": False,
                    "native_tool_request": pending.request, "reconciliation_status": None,
                    "public_write_performed": False}
        except Exception as exc:
            from live_contentops.linkedin_official_member_api_v1 import LinkedInOfficialApiError
            safe_error = type(exc).__name__
            if isinstance(exc, LinkedInOfficialApiError):
                safe_error = _safe_dispatch_error({"reason_code": exc.classification,
                    "error_code": exc.http_status}) or safe_error
            result = {
                "status": UNKNOWN_WRITE, "public_object_id": None,
                "public_object_url": None, "safe_error_classification": safe_error,
            }
        if registration.transport_type not in {"EDGE_CDP", "BROWSEROS_NEO_MCP"}:
            from live_contentops.native_publication_latency_v1 import record_api_dispatch
            record_api_dispatch(self.store, intent=intent, destination=destination, dispatch_id=ids["dispatch_id"],
                started_at=dispatch_call_started_at, status=result["status"])
        self.store.register_platform_dispatch(
            dispatch_id=ids["dispatch_id"], message_id=ids["message_id"],
            platform=destination, status=ATTEMPT_STARTED,
            public_object_id=result.get("public_object_id"),
            public_object_url=result.get("public_object_url"),
        )
        self.store.set_dispatch_status(ids["dispatch_id"], str(result["status"]))
        self.store.set_outbox_status(ids["message_id"], str(result["status"]))
        if result["status"] == DEFINITE_NO_WRITE:
            from live_contentops.article_publication_quality_v1 import settle_article_images
            settle_article_images(self, intent, destination=destination, status=DEFINITE_NO_WRITE)
        dispatch = self.store.get_platform_dispatch(ids["dispatch_id"])
        if result["status"] in {DISPATCH_CONFIRMED, UNKNOWN_WRITE}:
            reconciliation = self._reconcile(
                dispatch,
                intent,
                provider_outcome=result.get("provider_outcome"),
            )
        elif (
            result["status"] == DEFINITE_NO_WRITE
            and destination != "substack"
            and (self._full_v1_distribution_required(intent) or plan_preclick_retry)
        ):
            # An authorized definite prewrite failure keeps the exact copy eligible for recovery.
            reconciliation = RECONCILED_ABSENT_SAFE_TO_RETRY
            self.store.set_dispatch_status(
                ids["dispatch_id"], RECONCILED_ABSENT_SAFE_TO_RETRY
            )
            self.store.set_outbox_status(
                ids["message_id"], RECONCILED_ABSENT_SAFE_TO_RETRY
            )
            self.store.register_reconciliation(
                reconciliation_id=ids["reconciliation_id"],
                work_item_id=str(intent["work_item_id"]),
                status=reconciliation,
            )
            self.store.set_reconciliation_status(
                ids["reconciliation_id"], reconciliation
            )
        else:
            reconciliation = RECONCILED_ABSENT_SAFE_TO_RETRY
        persisted = self.store.get_platform_dispatch(ids["dispatch_id"]) or dispatch
        if result["status"] in {DEFINITE_NO_WRITE, UNKNOWN_WRITE} and persisted.get("status") != DISPATCH_CONFIRMED:
            detail = {"dispatch_id": ids["dispatch_id"], "destination": destination,
                      "status": result["status"], "attempt_started_at_utc": dispatch_call_started_at,
                      "safe_error_classification": result.get("safe_error_classification"),
                      "local_prewrite_validation": destination == "instagram_business"
                          and result.get("provider_metadata", {}).get("source_status") == "VALIDATION_FAILED",
                      "write_outcome_certainty": result.get("write_outcome_certainty")}
            if plan_preclick_retry:
                detail["plan_preclick_retry"] = True
            # Recovery and Neo freshness already read this per-attempt outcome.
            # A destination-day incident alone loses later validation results and
            # incorrectly spends the single retry reserved for a possible write.
            self.store.register_incident(
                incident_id="incident_dispatch_outcome_" + _hash(ids["dispatch_id"])[:24]
                    + "_" + _hash(dispatch_call_started_at)[:24],
                work_item_id=intent["work_item_id"], severity="DISPATCH_OUTCOME",
                description=_canonical_json(detail))
            self._record_destination_day_failure(intent, destination, detail)
        return {
            "destination": destination, "status": str(persisted.get("status") or result["status"]),
            "publish_called": True,
            "public_object_id": persisted.get("public_object_id") or result.get("public_object_id"),
            "public_object_url": persisted.get("public_object_url") or result.get("public_object_url"),
            "reconciliation_status": reconciliation,
            "safe_error_classification": result.get("safe_error_classification"),
        }

    def _finalize_derivative_intent(
        self, message: Mapping[str, Any], *, canonical_url: str
    ) -> str:
        """Persist final canonical-URL-bound derivative bytes without dispatching them."""
        if str(message.get("destination") or "") == "substack":
            return "NOT_DERIVATIVE"
        reply_intent = json.loads(str(message["payload"]))
        if reply_intent.get("sourced_reply"):
            from live_contentops.sourced_replies_v1 import validate_intent
            validate_intent(self.store, reply_intent)
            return "READY"
        if reply_intent.get("plan_analysis_link"):
            from live_contentops.plan_analysis_pages_v1 import validate_link_intent
            validate_link_intent(self.store, reply_intent)
            if reply_intent.get("canonical_url") != canonical_url:
                raise ValueError("PLAN_ANALYSIS_LINK_CANONICAL_CHANGED")
            # Its confirmed canonical and complete reply were bound before the
            # first attempt. Recovery validates those bytes without rewriting.
            return "READY"
        intent = json.loads(str(message["payload"]))
        if (intent.get("canonical_url") or "") == (canonical_url or "") and (
                intent.get("post_image_policy") or not intent.get("native_payload")
                or _payload_media_ids(intent.get("native_payload"))):
            return "READY"
        destination = str(message["destination"])
        try:
            finalizer = getattr(self.transport_runtime, "finalize_intent", None)
            if callable(finalizer):
                intent = dict(
                    finalizer(
                        destination=destination,
                        intent=intent,
                        canonical_url=canonical_url,
                    )
                )
            else:
                intent["canonical_url"] = canonical_url
            self.store.finalize_outbox_payload_before_dispatch(
                message_id=str(message["message_id"]),
                payload=_canonical_json(intent),
                status="READY",
            )
            return "READY"
        except Exception:
            self.store.set_outbox_status(
                str(message["message_id"]), "ASYNC_DERIVATIVE_FINALIZATION_FAILED"
            )
            return "ASYNC_DERIVATIVE_FINALIZATION_FAILED"

    def retry_reconciled_absent_substack(self, dispatch_id: str) -> dict[str, Any]:
        """Explicitly resume one exact Substack draft only after absent reconciliation.

        The existing exact dispatch, outbox payload, reconciliation state, and draft identity must
        all agree before the coordinator can cross the adapter boundary once.
        """
        dispatch = self.store.get_platform_dispatch(str(dispatch_id))
        if not dispatch:
            return {"status": "RETRY_BLOCKED_DISPATCH_NOT_FOUND", "publish_called": False}
        message = self.store.get_outbox_message(str(dispatch.get("message_id") or ""))
        if not message or str(message.get("destination") or "") != "substack":
            return {"status": "RETRY_BLOCKED_NOT_EXACT_SUBSTACK_OUTBOX", "publish_called": False}
        intent = json.loads(str(message["payload"]))
        work_item_id = str(intent.get("work_item_id") or "")
        if not self._full_v1_distribution_required(intent):
            return self._dispatch_message(
                message,
                canonical_url=None,
                explicit_reconciled_absent_retry=True,
            )
        intents = [
            json.loads(str(row["payload"]))
            for row in self.store.list_outbox_messages()
            if str(row.get("work_item_id") or "") == work_item_id
            and str(row.get("destination") or "") in V1_REQUIRED_PUBLICATION_DESTINATIONS
        ]
        intents = [row for row in intents if row.get("plan_hash") == intent.get("plan_hash")]
        retry_plan = {
            "plan_hash": intent.get("plan_hash"),
            "output_dir": intent.get("output_dir"),
            "quality_probation_policy_id": intent.get("quality_probation_policy_id"),
            "full_v1_distribution_required": intent.get("full_v1_distribution_required") is True,
            "destinations": [
                dict(row.get("destination_plan") or {}) for row in intents
            ],
            "skipped_derivative_destinations": [],
            "pre_substack_blockers": [],
        }
        quality_preflight = self._full_v1_distribution_preflight(
            work_item_id, retry_plan
        )
        if quality_preflight["status"] != CANONICAL_SUBSTACK_READY_DERIVATIVES_DEFERRED:
            return {
                "status": HOLD_FULL_V1_DISTRIBUTION_NOT_READY,
                "publish_called": False,
                "quality_preflight": quality_preflight,
            }
        unknown_write_count = sum(
            str(row.get("status") or "") == UNKNOWN_WRITE
            for row in self.store.list_platform_dispatches()
        )
        if unknown_write_count:
            return {
                "status": "RETRY_BLOCKED_UNKNOWN_WRITE_PRESENT",
                "publish_called": False,
                "unknown_write_count": unknown_write_count,
            }
        return self._dispatch_message(
            message,
            canonical_url=None,
            explicit_reconciled_absent_retry=True,
        )

    def complete_derivative_after_transport_correction(
        self, dispatch_id: str, *, correction_id: str
    ) -> dict[str, Any]:
        """Spend one explicit, durable correction budget for an exact incomplete derivative."""
        dispatch = self.store.get_platform_dispatch(str(dispatch_id))
        if not dispatch:
            return {
                "status": "CORRECTION_BLOCKED_DISPATCH_NOT_FOUND",
                "publish_called": False,
            }
        message = self.store.get_outbox_message(str(dispatch.get("message_id") or ""))
        destination = str((message or {}).get("destination") or "")
        if not message or destination not in {"x", "facebook_page", "instagram_business", "linkedin", "threads"}:
            return {
                "status": "CORRECTION_BLOCKED_DESTINATION_NOT_AUTHORIZED",
                "publish_called": False,
            }
        if destination == "linkedin" and (dispatch.get("public_object_id") or dispatch.get("public_object_url")):
            return {"status": "CORRECTION_EXISTING_LINKEDIN_OBJECT_READBACK_ONLY", "publish_called": False}
        normalized_correction_id = str(correction_id or "").strip()
        if not normalized_correction_id:
            return {
                "status": "CORRECTION_BLOCKED_ID_REQUIRED",
                "publish_called": False,
            }
        if self._transport_correction_already_attempted(
            str(dispatch_id), normalized_correction_id
        ):
            return {
                "status": "CORRECTION_ALREADY_ATTEMPTED_NO_WRITE",
                "publish_called": False,
            }
        intent = json.loads(str(message["payload"]))
        work_item_id = str(intent.get("work_item_id") or "")
        if destination == "threads" and intent.get("measured_odds_piece") != work_item_id:
            return {"status": "CORRECTION_BLOCKED_DESTINATION_NOT_AUTHORIZED", "publish_called": False}
        if not self._full_v1_distribution_required(intent):
            return {
                "status": "CORRECTION_BLOCKED_NOT_FULL_V1_OBLIGATION",
                "publish_called": False,
            }
        if self._message_is_stale(message, intent):
            return {
                "status": "CORRECTION_BLOCKED_DERIVATIVE_STALE",
                "publish_called": False,
            }
        canonical_url = self._confirmed_canonical_url_for_work_item(
            work_item_id, plan_hash=str(intent.get("plan_hash") or "")) or ""
        if not canonical_url or str(intent.get("canonical_url") or "") != canonical_url:
            return {
                "status": "CORRECTION_BLOCKED_CANONICAL_IDENTITY_MISMATCH",
                "publish_called": False,
            }
        # An ambiguity is local to its existing dispatch after canonical confirmation.
        # Never retry that action; an independent, proven-absent destination can repair.
        unknown_write_count = int(dispatch.get("status") in {UNKNOWN_WRITE, ATTEMPT_STARTED, NATIVE_NEO_PENDING})
        if unknown_write_count:
            return {
                "status": "CORRECTION_BLOCKED_UNKNOWN_WRITE_PRESENT",
                "publish_called": False,
                "unknown_write_count": unknown_write_count,
            }
        intents = [
            json.loads(str(row["payload"]))
            for row in self.store.list_outbox_messages(work_item_id=work_item_id)
            if str(row.get("destination") or "") in V1_REQUIRED_PUBLICATION_DESTINATIONS
        ]
        intents = [row for row in intents if row.get("plan_hash") == intent.get("plan_hash")]
        correction_plan = {
            "plan_hash": intent.get("plan_hash"),
            "output_dir": intent.get("output_dir"),
            "quality_probation_policy_id": intent.get(
                "quality_probation_policy_id"
            ),
            "full_v1_distribution_required": True,
            "destinations": [
                dict(row.get("destination_plan") or {}) for row in intents
            ],
            "skipped_derivative_destinations": [],
            "pre_substack_blockers": [],
        }
        quality_preflight = self._full_v1_distribution_preflight(
            work_item_id, correction_plan
        )
        if quality_preflight["status"] != CANONICAL_SUBSTACK_READY_DERIVATIVES_DEFERRED:
            return {
                "status": HOLD_FULL_V1_DISTRIBUTION_NOT_READY,
                "publish_called": False,
                "quality_preflight": quality_preflight,
            }
        delivery_preparer = getattr(self.transport_runtime, "prepare_delivery_media", None)
        # A Threads correction only adds text replies to the already verified
        # root. Its adapter still checks that root against the bound local chart.
        if destination != "threads" and callable(delivery_preparer):
            delivery = dict(
                delivery_preparer(
                    work_item_id=work_item_id,
                    plan=correction_plan,
                    preconditions={
                        "canonical_publication_status": RECONCILED_CONFIRMED,
                        "unknown_write_count": 0,
                    },
                )
                or {}
            )
            if str(delivery.get("status") or "") not in {
                "CLOUDINARY_DELIVERY_MEDIA_READY",
                "CLOUDINARY_DELIVERY_MEDIA_NOT_REQUIRED",
            }:
                return {
                    "status": str(
                        delivery.get("status")
                        or "CORRECTION_BLOCKED_DELIVERY_MEDIA_PREPARATION"
                    ),
                    "publish_called": False,
                    "delivery_media_preparation": delivery,
                }
        outcome = self._dispatch_message(
            message,
            canonical_url=canonical_url,
            explicit_transport_correction_retry=True,
            recovery_public_object_url=str(dispatch.get("public_object_url") or "")
            or None,
        )
        if outcome.get("publish_called") is True:
            self._record_transport_correction_attempt(
                str(dispatch_id), normalized_correction_id, work_item_id
            )
        return {**outcome, "correction_id": normalized_correction_id}

    def replay_persisted_verified_readback(self, dispatch_id: str) -> dict[str, Any]:
        """Restore monotonic confirmed state from an earlier durable verified readback."""
        dispatch = self.store.get_platform_dispatch(str(dispatch_id))
        if not dispatch:
            return {"status": "REPLAY_BLOCKED_DISPATCH_NOT_FOUND", "provider_calls": 0}
        object_id = str(dispatch.get("public_object_id") or "")
        message = self.store.get_outbox_message(str(dispatch.get("message_id") or ""))
        if not object_id or not message:
            return {"status": "REPLAY_BLOCKED_EXACT_IDENTITY_UNAVAILABLE", "provider_calls": 0}
        intent = json.loads(str(message["payload"]))
        ids = self._ids(
            str(intent["work_item_id"]),
            str(intent["plan_hash"]),
            str(dispatch["platform"]),
        )
        for row in reversed(self.store.list_readbacks_for_dispatch(str(dispatch_id))):
            try:
                payload = json.loads(str(row["readback_data"]))
                readback = dict(payload.get("readback") or {})
            except (TypeError, ValueError, KeyError):
                continue
            if not (
                readback.get("verified") is True
                and readback.get("identity_match") is True
                and str(readback.get("observed_public_object_id") or "") == object_id
            ):
                continue
            observed_url = str(readback.get("observed_public_object_url") or "") or None
            if str(dispatch["platform"]) == "substack" and not _valid_substack_canonical_url(
                observed_url
            ):
                continue
            self.store.register_platform_dispatch(
                dispatch_id=str(dispatch_id),
                message_id=str(dispatch["message_id"]),
                platform=str(dispatch["platform"]),
                status=DISPATCH_CONFIRMED,
                public_object_id=object_id,
                public_object_url=observed_url,
            )
            self.store.set_dispatch_status(str(dispatch_id), DISPATCH_CONFIRMED)
            self.store.set_outbox_status(str(dispatch["message_id"]), DISPATCH_CONFIRMED)
            self.store.register_reconciliation(
                reconciliation_id=ids["reconciliation_id"],
                work_item_id=str(intent["work_item_id"]),
                status=RECONCILED_CONFIRMED,
            )
            self.store.set_reconciliation_status(
                ids["reconciliation_id"], RECONCILED_CONFIRMED
            )
            return {"status": RECONCILED_CONFIRMED, "provider_calls": 0}
        return {"status": "REPLAY_VERIFIED_READBACK_NOT_FOUND", "provider_calls": 0}

    def refresh_confirmed_photo_attribution(self, dispatch_id: str, *, repair_missing_media: bool = False) -> dict[str, Any]:
        """Apply the owner-directed credit presentation once to an exact existing object."""
        dispatch = self.store.get_platform_dispatch(dispatch_id) or {}
        destination = str(dispatch.get("platform") or "")
        message = self.store.get_outbox_message(str(dispatch.get("message_id") or ""))
        if not message or destination not in {"telegram", "discord"} or dispatch.get("status") != DISPATCH_CONFIRMED:
            return {"status": "PHOTO_ATTRIBUTION_EXACT_CONFIRMED_OBJECT_REQUIRED", "edit_called": False}
        if repair_missing_media and destination != "discord":
            return {"status": "PHOTO_MEDIA_REPAIR_DESTINATION_NOT_SUPPORTED", "edit_called": False}
        intent = json.loads(str(message["payload"]))
        state = self.publication_state(str(intent["work_item_id"]), {
            "plan_hash": intent["plan_hash"], "destinations": [intent["destination_plan"]]})
        if not self._confirmed_public_object(state["per_destination"].get(destination) or {}, destination=destination):
            return {"status": "PHOTO_ATTRIBUTION_CURRENT_READBACK_REQUIRED", "edit_called": False}
        from live_contentops.event_pack_v1 import require_mutable
        require_mutable(intent)
        canonical = self._confirmed_canonical_url_for_work_item(str(intent["work_item_id"]), plan_hash=str(intent["plan_hash"]))
        if not canonical or intent.get("canonical_url") != canonical or self._mode() != "AUTONOMOUS_DEFAULT":
            return {"status": "PHOTO_ATTRIBUTION_CURRENT_LIVE_CANONICAL_REQUIRED", "edit_called": False}
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        native = self.store.get_outbox_message("native-operation-binding-" + sha256_of(intent["work_item_id"]))
        if native:
            from live_contentops.native_desktop_editorial_v1 import require_current_final_visual_review
            require_current_final_visual_review(self.store, run_id=intent["work_item_id"])
        from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import _durable_intent_inputs
        rendered = _durable_intent_inputs(intent)["payloads"][destination]
        text = str(rendered.get("text") or "")
        original = str((intent.get("native_payload") or {}).get("text") or intent.get("payload") or "")
        if not text or (text == original and not repair_missing_media):
            return {"status": "PHOTO_ATTRIBUTION_NO_CHANGE", "edit_called": False}
        edit_key = "photo-attribution-" + _hash(_canonical_json([dispatch_id, text]))
        if repair_missing_media:
            # Read the exact existing object first. A failed/unknown edit, missing
            # message or changed text never authorizes another write.
            observed = self.transport_runtime.readback(destination=destination,
                public_object_id=str(dispatch["public_object_id"]),
                public_object_url=dispatch.get("public_object_url"), intent=intent)
            if not (observed.get("write_exists") is True
                    and str(observed.get("message_id")) == str(dispatch["public_object_id"])
                    and observed.get("body_text_visible") is True
                    and observed.get("substack_url_visible") is True
                    and observed.get("meaningful_media_visible") is False):
                return {"status": "PHOTO_MEDIA_REPAIR_EXACT_READBACK_REQUIRED", "edit_called": False}
            edit_key += "-missing-media-" + _hash(_canonical_json(intent.get("artifact_manifest") or []))
        prior = self.store.list_readbacks_for_dispatch(dispatch_id)
        if any(r["readback_id"] == edit_key for r in prior):
            return {"status": "PHOTO_ATTRIBUTION_ALREADY_ATTEMPTED_READBACK_ONLY", "edit_called": False}
        if self.readiness_manager is not None:
            ready = self.readiness_manager.verify_destination_jit(destination, reason="PUBLICATION", persist=True)
            if ready.get("readiness_state") not in READY_STATES or (ready.get("identity_match") is False
                    # CC-283: the composed run checks the account at the action; none was observed yet.
                    and ready.get("readiness_state") != "READY_IDENTITY_AT_ACTION"):
                return {"status": "PHOTO_ATTRIBUTION_IDENTITY_NOT_READY", "edit_called": False}
        self.store.register_readback(readback_id=edit_key, dispatch_id=dispatch_id,
            readback_data=_canonical_json({"action": "EDIT_EXISTING_PHOTO_ATTRIBUTION", "status": "STARTED",
                "public_object_id": dispatch["public_object_id"], "rendered_payload_sha256": _hash(text)}))
        try:
            kwargs = {"repair_missing_media": True} if repair_missing_media else {}
            result = dict(self.transport_runtime.amend_photo_attribution(destination=destination,
                intent=intent, public_object_id=str(dispatch["public_object_id"]), text=text, **kwargs))
        except Exception as exc:
            result = {"status": "UNKNOWN_EDIT", "safe_error_classification": type(exc).__name__}
        self.store.register_readback(readback_id=edit_key + "-return", dispatch_id=dispatch_id,
            readback_data=_canonical_json({"action": "EDIT_EXISTING_PHOTO_ATTRIBUTION", "result": result}))
        if result.get("verified") is True:
            self._reconcile(dispatch, intent)
        return {**result, "edit_called": True, "new_post_calls": 0}

    def execute_plan(self, work_item_id: str, plan: Mapping[str, Any], *, alert_worker_for=None) -> dict[str, Any]:
        if plan.get("distribution_policy") == "SITE_FIRST_V1":
            return self._execute_site_first_plan(work_item_id, plan)
        if alert_worker_for is None:
            result = self._execute_plan(work_item_id, plan)
        else:
            result = self._execute_plan(work_item_id, plan, alert_worker_for=alert_worker_for)
        current = self.publication_state(work_item_id, plan)
        if any(o["dispatch_recorded"] for o in current["per_destination"].values()):
            callbacks = result.get("per_destination") or {}
            merged = {d: dict(o) for d, o in callbacks.items()}
            for destination, durable in current["per_destination"].items():
                callback = dict(callbacks.get(destination) or {})
                merged[destination] = ({**callback, **durable} if durable["dispatch_recorded"]
                    else {**durable, **callback})
                merged[destination]["publish_called"] = callback.get("publish_called") is True
            current = {"per_destination": merged, **self.publication_totals(
                merged, full_v1=self._full_v1_distribution_required(plan))}
            if (not current["canonical_article_real_published"] and
                    str(result.get("distribution_status") or "").startswith(("BLOCKED_", "HOLD_"))):
                current.update({k: result[k] for k in ("distribution_status", "canonical_publication_status",
                    "transaction_classification") if k in result})
            result = {**result, **current}
        if self.published_content_path is not None and result.get("canonical_article_real_published") and not plan.get("daily_digest") and not plan.get("plan_analysis_page"):
            result["published_content_record"] = self.sync_published_content(work_item_id)
        return result

    def sync_published_content(self, work_item_id):
        """Feed the existing reader after confirmation, including interrupted resumes."""
        if self.published_content_path is None:
            return {"status": "PUBLICATION_RECORD_EXPORT_NOT_CONFIGURED"}
        from live_contentops.published_content_v1 import sync_confirmed_piece
        try:
            record = sync_confirmed_piece(self.store, self.published_content_path, work_item_id,
                                          recorded_at_utc=self._clock().isoformat())
        except (ValueError, OSError, KeyError, TypeError) as exc:
            # A post-write export failure must never cause another public send.
            return {"status": "PUBLICATION_RECORD_PENDING",
                    "cause": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}
        if record.get("published_at_utc"):
            from sqlite3 import Error as SQLiteError
            from live_contentops.native_newsroom_volume_v1 import persist_publication_day_measurement
            try:
                record["production_day_record"] = persist_publication_day_measurement(
                    self.store, self.published_content_path, published_at_utc=record["published_at_utc"])
            except (ValueError, OSError, KeyError, TypeError, SQLiteError) as exc:
                record["production_day_record_error"] = type(exc).__name__
        return record

    def _execute_site_first_plan(self, work_item_id, plan):
        from live_contentops.site_first_publication_v1 import candidate
        confirmed_site, observed_site_absence, confirm_site = _site_first_owners()
        exported = candidate(work_item_id, plan)
        path = Path(plan["output_dir"]) / "site_publication_candidate_v1.json"
        payload = json.dumps(exported, sort_keys=True, indent=2) + "\n"
        if path.exists() and path.read_text(encoding="utf-8") != payload:
            raise ValueError("SITE_CANDIDATE_IDENTITY_CONFLICT")
        if not path.exists():
            path.write_text(payload, encoding="utf-8", newline="\n")
        site = confirmed_site(self.store, work_item_id, plan)
        if not site and SITE_LINKS_ALLOWED:  # decision 83: no site readback is owed
            executor = getattr(getattr(self.transport_runtime, "_neo_transport", None), "native_executor", None)
            if executor is None:
                return {"distribution_status": "WAITING_SITE_READBACK", "site_candidate_path": str(path),
                    "canonical_article_real_published": False, "public_write_performed": False}
            site = confirm_site(self.store, work_item_id, plan, executor)
        if not site and observed_site_absence(self.store, work_item_id, plan):
            # Same plan, outbox and dispatch ids. The existing canonical-first
            # path keeps wrong-account, rights and unknown-write checks intact.
            result = self._execute_plan(work_item_id, plan)
            if self.published_content_path is not None and result.get("canonical_article_real_published"):
                result["published_content_record"] = self.sync_published_content(work_item_id)
            return {**result, "site_publication_confirmed": False,
                "site_url": None, "site_readback_status": ("NOT_FOUND_404" if SITE_LINKS_ALLOWED
                                                           else "SITE_LINKS_FORBIDDEN_DECISION_83"),
                "distribution_route": "CONFIRMED_SUBSTACK_WHILE_SITE_ABSENT"}
        if self._recovery_is_quarantined(work_item_id):
            return {"distribution_status": "BLOCKED_RECOVERY_QUARANTINED_WORK_ITEM", "public_write_performed": False}
        recovery = self.recover_pending()
        if self.recovery_blocks_new_publication(recovery, work_item_id, plan=plan):
            return {"distribution_status": "BLOCKED_SAFE_RECOVERY_BACKLOG_REMAINS",
                "recovery_preflight": recovery, "public_write_performed": False}
        # Keep structural checks; Substack's JIT readiness is destination-local.
        if self._full_v1_distribution_required(plan):
            preflight = self._full_v1_distribution_preflight(work_item_id, plan)
            if preflight["status"] != CANONICAL_SUBSTACK_READY_DERIVATIVES_DEFERRED:
                return {"distribution_status": HOLD_FULL_V1_DISTRIBUTION_NOT_READY,
                    "quality_preflight": preflight, "public_write_performed": False}
        registration = self.register_plan(work_item_id, plan)
        messages = [self.store.get_outbox_message(r["message_id"]) for r in registration["registered"]]
        delivery = {"status": "DELIVERY_MEDIA_PREPARATION_NOT_REQUIRED_BY_TRANSPORT"}
        prepare = getattr(self.transport_runtime, "prepare_delivery_media", None)
        if callable(prepare) and self._full_v1_distribution_required(plan) and plan.get("media_asset_count") != 0:
            delivery = dict(prepare(work_item_id=work_item_id, plan=plan,
                preconditions={"canonical_publication_status": RECONCILED_CONFIRMED,
                    "unknown_write_count": self._active_unknown_write_count()}) or {})
        media_ready = delivery.get("status") in {"DELIVERY_MEDIA_PREPARATION_NOT_REQUIRED_BY_TRANSPORT",
            "CLOUDINARY_DELIVERY_MEDIA_READY", "CLOUDINARY_DELIVERY_MEDIA_NOT_REQUIRED"}
        outcomes = {}
        for message in messages:
            if message["destination"] != "substack":
                item = json.loads(message["payload"])["destination_plan"]
                if not media_ready and item.get("delivery_media_required"):
                    outcomes[message["destination"]] = {"status": delivery.get("status"),
                        "publish_called": False, "destination_local_hold": True}
                    continue
                outcomes[message["destination"]] = self._dispatch_message(message, canonical_url=site)
        # Decision 54 parks the code tab. Social is attempted before opening it.
        self._site_social_pass_complete = True
        try:
            message = next((m for m in messages if m["destination"] == "substack"), None)
            if message:
                pending_social = any(destination != "x"
                    and o.get("status") in {NATIVE_NEO_PENDING, UNKNOWN_WRITE, ATTEMPT_STARTED}
                    and o.get("reconciliation_status") != RECONCILED_CONFIRMED
                    for destination, o in outcomes.items())
                if pending_social:
                    outcomes["substack"] = {"status": "SUBSTACK_AFTER_SOCIAL_PASS", "publish_called": False}
                else:
                    dispatch = self.store.get_platform_dispatch(self._ids(work_item_id, plan["plan_hash"], "substack")["dispatch_id"])
                    if dispatch and dispatch["status"] == "SUBSTACK_DRAFT_AWAITING_OWNER":
                        self.readback_existing_dispatch(dispatch["dispatch_id"])
                    outcomes["substack"] = self._dispatch_message(message, canonical_url=None)
        finally:
            self._site_social_pass_complete = False
        result = {**registration, "delivery_media_preparation": delivery, "per_destination": outcomes, **self.publication_totals(
            outcomes, full_v1=self._full_v1_distribution_required(plan))}
        result = self._site_publication_state(work_item_id, plan, result)
        if self.published_content_path is not None and result["substack_publication_confirmed"] and not plan.get("daily_digest") and not plan.get("plan_analysis_page"):
            result["published_content_record"] = self.sync_published_content(work_item_id)
        return result

    def _site_publication_state(self, work_item_id, plan, result):
        confirmed_site, observed_site_absence, _ = _site_first_owners()
        site = confirmed_site(self.store, work_item_id, plan)
        if not site and observed_site_absence(self.store, work_item_id, plan):
            return {**result, "site_url": None, "site_publication_confirmed": False,
                "substack_publication_confirmed": result.get("canonical_article_real_published") is True,
                "site_readback_status": "NOT_FOUND_404"}
        skipped = {r["destination"] for r in plan.get("skipped_derivative_destinations", [])}
        social = {d: o for d, o in result.get("per_destination", {}).items() if d != "substack" and d not in skipped}
        substack = result.get("per_destination", {}).get("substack", {})
        complete = bool(social) and all(self._confirmed_public_object(o, destination=d) for d, o in social.items())
        status = "SITE_PUBLISHED_SOCIAL_COMPLETE" if site and complete else "SITE_PUBLISHED_SOCIAL_PENDING" if site else "WAITING_SITE_READBACK"
        return {**result, "site_url": site, "site_publication_confirmed": bool(site),
            "substack_publication_confirmed": self._confirmed_public_object(substack, destination="substack"),
            "canonical_article_status": "REAL_PUBLISHED" if site else "NOT_CONFIRMED",
            "canonical_article_real_published": bool(site), "canonical_url": site,
            "distribution_status": status, "canonical_publication_status": status,
            "public_write_performed": any(o.get("publish_called") is True and o.get("status") == DISPATCH_CONFIRMED
                for o in result.get("per_destination", {}).values())}

    def _execute_plan(self, work_item_id: str, plan: Mapping[str, Any], *, alert_worker_for=None) -> dict[str, Any]:
        if plan.get("fixture_source_context"):
            raise ValueError("DESK_FIXTURE_PRIVATE_PREVIEW_ONLY")
        if self._recovery_is_quarantined(work_item_id):
            return {
                "plan_hash": str(plan.get("plan_hash") or _hash(_canonical_json(plan))),
                "registered": [],
                "outbox_count": 0,
                "per_destination": {},
                "canonical_article_status": "NOT_STARTED",
                "canonical_article_real_published": False,
                "canonical_url": None,
                "canonical_publication_status": "BLOCKED_RECOVERY_QUARANTINED_WORK_ITEM",
                "distribution_status": "BLOCKED_RECOVERY_QUARANTINED_WORK_ITEM",
                "public_write_performed": False,
                "unknown_write_detected": True,
            }
        alert_key = plan.get("plan_status_post")
        if part := plan.get("plan_status_part"):
            alert_key = f"{alert_key}-part-{part}"
        state_alert = plan.get("state_alert_contract") == "CC543_V1" and alert_key == work_item_id
        if state_alert:
            # The minute consumer chooses independent routes. An older copy's
            # network readback belongs after the new writes, even on this post.
            recovery_preflight = {"per_destination": {}, "backlog_remaining": 0}
        elif alert_worker_for is None:
            recovery_preflight = self.recover_pending()
        else:
            fresh_alert_messages = {self._ids(work_item_id, plan["plan_hash"], row["destination"])["message_id"]
                                    for row in plan["destinations"]}
            recovery_preflight = self.recover_pending(defer_unstarted=fresh_alert_messages)
        blocks = self.recovery_blocks_new_publication(recovery_preflight, work_item_id, plan=plan)
        recovery_preflight["backlog_blocking_current_article"] = blocks
        if blocks:
            return {
                "plan_hash": str(plan.get("plan_hash") or _hash(_canonical_json(plan))),
                "registered": [],
                "outbox_count": 0,
                "per_destination": {},
                "canonical_article_status": "NOT_STARTED",
                "canonical_article_real_published": False,
                "canonical_url": None,
                "canonical_publication_status": "BLOCKED_SAFE_RECOVERY_BACKLOG_REMAINS",
                "distribution_status": "BLOCKED_SAFE_RECOVERY_BACKLOG_REMAINS",
                "recovery_preflight": recovery_preflight,
                "public_write_performed": bool(
                    recovery_preflight.get("publish_calls")
                ),
                "unknown_write_detected": False,
            }
        quality_preflight = None
        if self._full_v1_distribution_required(plan):
            quality_preflight = self._full_v1_distribution_preflight(work_item_id, plan)
            if quality_preflight["status"] != CANONICAL_SUBSTACK_READY_DERIVATIVES_DEFERRED:
                return {
                    "plan_hash": str(
                        plan.get("plan_hash") or _hash(_canonical_json(plan))
                    ),
                    "registered": [],
                    "outbox_count": 0,
                    "per_destination": quality_preflight["per_destination"],
                    "canonical_article_status": "NOT_STARTED",
                    "canonical_article_real_published": False,
                    "canonical_url": None,
                    "canonical_publication_status": HOLD_FULL_V1_DISTRIBUTION_NOT_READY,
                    "distribution_status": HOLD_FULL_V1_DISTRIBUTION_NOT_READY,
                    "transaction_classification": HOLD_FULL_V1_DISTRIBUTION_NOT_READY,
                    "quality_preflight": quality_preflight,
                    "recovery_preflight": recovery_preflight,
                    "current_transaction_public_write_performed": False,
                    "public_write_performed": bool(
                        recovery_preflight.get("publish_calls")
                    ),
                    "unknown_write_detected": False,
                }
        delivery_media_preparation: dict[str, Any] = {
            "status": "DELIVERY_MEDIA_PREPARATION_NOT_REQUIRED_BY_TRANSPORT",
            "provider_calls": 0,
            "public_write_performed": False,
        }
        registration = self.register_plan(work_item_id, plan)
        outcomes: dict[str, Any] = {
            str(row.get("destination") or ""): {
                **dict(row),
                "status": str(row.get("disposition") or "SKIPPED_NOT_READY"),
                "publish_called": False,
                "reconciliation_status": None,
            }
            for row in (plan.get("skipped_derivative_destinations") or [])
            if isinstance(row, Mapping) and str(row.get("destination") or "")
        }
        canonical_url: Optional[str] = None
        messages = [m for m in self.store.list_outbox_messages(work_item_id=work_item_id)
            if (m["destination"] in V1_REQUIRED_PUBLICATION_DESTINATIONS
                 or (m["destination"] == "substack_notes"
                     and (plan.get("plan_status_post") or plan.get("plan_analysis_link")
                          or plan.get("market_wrap") == work_item_id))
                 or (m["destination"] == "linkedin_company"
                     and (plan.get("plan_status_post")
                         or json.loads(str(m["payload"])).get("routine_company_copy") is True)))
            and json.loads(str(m["payload"])).get("plan_hash") == plan.get("plan_hash")]
        messages.sort(key=lambda m: (m["destination"] != "substack",
            quality_preflight is not None and m["destination"] == "x", m["destination"]))
        alert_recovery = set()
        if state_alert:
            selected = {row["destination"] for row in plan["destinations"]}
            messages = [message for message in messages if message["destination"] in selected]
            alert_recovery = {d["message_id"] for d in self.store.get_dispatches_for_work_item(work_item_id)
                if d["status"] in {UNKNOWN_WRITE, ATTEMPT_STARTED, NATIVE_NEO_PENDING, RECONCILED_ABSENT_SAFE_TO_RETRY}}
        for destination in barred_browser_destinations():
            ids = self._ids(work_item_id, str(registration["plan_hash"]), destination)
            message = self.store.get_outbox_message(ids["message_id"])
            if message:
                outcomes[destination] = self._settle_barred_browser_no_write(message)
        canonical_message = next(
            (message for message in messages if message["destination"] == "substack"),
            None,
        )
        if canonical_message is not None:
            outcome = self._dispatch_message(canonical_message, canonical_url=None)
            outcomes["substack"] = outcome
            if (
                outcome.get("status") == DISPATCH_CONFIRMED
                and outcome.get("reconciliation_status") == RECONCILED_CONFIRMED
                and _valid_substack_canonical_url(outcome.get("public_object_url"))
            ):
                canonical_url = str(outcome["public_object_url"])
        delivery_preparer = getattr(self.transport_runtime, "prepare_delivery_media", None)
        from live_contentops.native_newsroom_volume_v1 import registration_skips
        no_media_needed = bool(registration_skips(plan)) and plan.get("media_asset_count") == 0
        if canonical_url and callable(delivery_preparer) and quality_preflight is not None and not no_media_needed:
            unknown_write_count = self._active_unknown_write_count(
                work_item_id=work_item_id,
                destinations={row["destination"] for row in plan["destinations"]
                              if row.get("delivery_media_required") is True},
            )
            delivery_media_preparation = dict(
                delivery_preparer(
                    work_item_id=work_item_id,
                    plan=plan,
                    preconditions={
                        "canonical_publication_status": RECONCILED_CONFIRMED,
                        "unknown_write_count": unknown_write_count,
                    },
                )
                or {}
            )
        delivery_media_blocked = str(
            delivery_media_preparation.get("status") or ""
        ) not in {
            "DELIVERY_MEDIA_PREPARATION_NOT_REQUIRED_BY_TRANSPORT",
            "CLOUDINARY_DELIVERY_MEDIA_READY",
            "CLOUDINARY_DELIVERY_MEDIA_NOT_REQUIRED",
        }
        parallel_destinations = set()
        if alert_worker_for is not None and plan.get("plan_status_post") and canonical_message is None:
            from concurrent.futures import ThreadPoolExecutor

            selected = {row["destination"] for row in plan["destinations"]}
            fresh = [m for m in messages if m["destination"] in selected
                     and m["destination"] not in outcomes and m["status"] == "READY"
                     and not self.store.get_platform_dispatch(
                         self._ids(work_item_id, registration["plan_hash"], m["destination"])["dispatch_id"])]
            if len(fresh) > 1:
                def dispatch_alert(message):
                    # Separate transport clients keep the X and Notes actions
                    # bound to their own task tabs. The existing per-destination
                    # claims and last-moment write checks still own each send.
                    intent = json.loads(str(message["payload"]))
                    worker = alert_worker_for()
                    return worker._dispatch_message(message, canonical_url=intent.get("canonical_url"))

                with ThreadPoolExecutor(max_workers=min(6, len(fresh))) as pool:
                    for message, outcome in zip(fresh, pool.map(dispatch_alert, fresh), strict=True):
                        destination = message["destination"]
                        outcomes[destination] = outcome
                        parallel_destinations.add(destination)
        for message in messages:
            if message["destination"] == "substack":
                continue
            if message["destination"] in parallel_destinations:
                continue
            if message["message_id"] in alert_recovery:
                continue
            intent = json.loads(str(message["payload"]))
            destination_plan = dict(intent.get("destination_plan") or {})
            if delivery_media_blocked and destination_plan.get(
                "delivery_media_required"
            ) is True:
                outcomes[str(message["destination"])] = {
                    "destination": str(message["destination"]),
                    "status": str(
                        delivery_media_preparation.get("status")
                        or "DESTINATION_LOCAL_DELIVERY_MEDIA_HOLD"
                    ),
                    "publish_called": False,
                    "reconciliation_status": None,
                    "destination_local_hold": True,
                }
                continue
            if canonical_message is None:
                outcomes[str(message["destination"])] = self._dispatch_message(
                    message, canonical_url=intent.get("canonical_url")
                )
                continue
            existing = self.store.get_platform_dispatch(
                self._ids(work_item_id, registration["plan_hash"], str(message["destination"]))[
                    "dispatch_id"
                ]
            )
            if existing is not None:
                outcomes[str(message["destination"])] = self._dispatch_message(
                    message, canonical_url=canonical_url
                )
                continue
            if canonical_url:
                queued_status = self._finalize_derivative_intent(
                    message, canonical_url=canonical_url
                )
                if queued_status == "READY":
                    # The same scheduled opportunity must drive one bounded attempt for every
                    # currently READY destination. Destination-local failure never blocks the
                    # remaining fanout and never revokes confirmed canonical truth.
                    refreshed = self.store.get_outbox_message(str(message["message_id"])) or message
                    outcomes[str(message["destination"])] = self._dispatch_message(
                        refreshed, canonical_url=canonical_url
                    )
                else:
                    outcomes[str(message["destination"])] = {
                        "destination": str(message["destination"]),
                        "status": queued_status,
                        "publish_called": False,
                        "reconciliation_status": None,
                    }
            else:
                outcomes[str(message["destination"])] = {
                    "destination": str(message["destination"]),
                    "status": "WAITING_CANONICAL_URL",
                    "publish_called": False,
                    "reconciliation_status": None,
                }
        if state_alert and alert_recovery and not plan.get("defer_alert_recovery"):
            deferred = alert_recovery.intersection(message["message_id"] for message in messages)
            if deferred:
                recovery_preflight = self.recover_pending(only_messages=deferred)
                recovery_preflight["backlog_blocking_current_article"] = False
                outcomes.update(recovery_preflight["per_destination"])
        canonical = dict(outcomes.get("substack") or {})
        canonical_real = bool(
            canonical.get("status") == DISPATCH_CONFIRMED
            and canonical.get("reconciliation_status") == RECONCILED_CONFIRMED
            and _valid_substack_canonical_url(canonical.get("public_object_url"))
        )
        derivatives = {
            destination: outcome
            for destination, outcome in outcomes.items()
            if destination != "substack" and destination not in barred_browser_destinations()
            and (not self._full_v1_distribution_required(plan) or destination in V1_REQUIRED_DERIVATIVE_DESTINATIONS)
        }
        full_distribution_required = self._full_v1_distribution_required(plan)
        derivative_confirmed = sum(
            self._confirmed_public_object(outcome, destination=destination)
            if full_distribution_required
            else (
                outcome.get("status") == DISPATCH_CONFIRMED
                and outcome.get("reconciliation_status") == RECONCILED_CONFIRMED
            )
            for destination, outcome in derivatives.items()
        )
        derivative_attempted = sum(
            outcome.get("publish_called") is True for outcome in derivatives.values()
        )
        derivative_unknown = sum(
            outcome.get("status") == UNKNOWN_WRITE for outcome in derivatives.values()
        )
        derivative_skipped = sum(
            outcome.get("publish_called") is not True
            and not (
                self._confirmed_public_object(outcome, destination=destination)
                if full_distribution_required
                else (
                    outcome.get("status") == DISPATCH_CONFIRMED
                    and outcome.get("reconciliation_status") == RECONCILED_CONFIRMED
                )
            )
            for destination, outcome in derivatives.items()
        )
        derivative_failed = sum(
            outcome.get("publish_called") is True
            and outcome.get("status") not in {DISPATCH_CONFIRMED, UNKNOWN_WRITE}
            for outcome in derivatives.values()
        )
        recovery_destinations = sorted(
            destination
            for destination in V1_REQUIRED_DERIVATIVE_DESTINATIONS
            if full_distribution_required
            and not self._confirmed_public_object(
                derivatives.get(destination) or {}, destination=destination
            )
        )
        readback_limitation_destinations = sorted(
            destination
            for destination, outcome in derivatives.items()
            if outcome.get("reconciliation_status")
            == RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE
        )
        if canonical_real and full_distribution_required:
            distribution_status = (
                FULL_V1_NINE_SURFACE_PUBLICATION_CONFIRMED
                if not recovery_destinations and len(derivatives) == len(V1_REQUIRED_DERIVATIVE_DESTINATIONS)
                else PARTIAL_DISTRIBUTION_RECOVERY_REQUIRED
            )
        elif canonical_real:
            distribution_status = (
                "CANONICAL_PUBLISHED_DISTRIBUTION_COMPLETE"
                if derivatives
                and derivative_confirmed == len(derivatives)
                else "CANONICAL_PUBLISHED_READY_FANOUT_ATTEMPTED"
            )
        else:
            distribution_status = "CANONICAL_NOT_CONFIRMED"
        return {
            **registration,
            "per_destination": outcomes,
            "canonical_article_status": "REAL_PUBLISHED" if canonical_real else "NOT_CONFIRMED",
            "canonical_article_real_published": canonical_real,
            "canonical_url": canonical_url if canonical_real else None,
            "canonical_publication_status": distribution_status,
            "distribution_status": distribution_status,
            "transaction_classification": distribution_status,
            "quality_preflight": quality_preflight,
            "delivery_media_preparation": delivery_media_preparation,
            "recovery_required_destinations": recovery_destinations,
            "readback_limitation_destinations": readback_limitation_destinations,
            "metrics_availability_independent_from_publication_confirmation": True,
            "derivative_attempted_count": derivative_attempted,
            "derivative_confirmed_count": derivative_confirmed,
            "derivative_skipped_count": derivative_skipped,
            "derivative_failed_count": derivative_failed,
            "derivative_unknown_count": derivative_unknown,
            "public_write_performed": any(
                o.get("status") == DISPATCH_CONFIRMED and o.get("publish_called") is True
                for o in outcomes.values()
            ),
            "retired_browser_unknown_count": sum(o.get("status") == UNKNOWN_WRITE for d,o in outcomes.items() if d in barred_browser_destinations()),
            "retired_x_unknown_count": int("x" in barred_browser_destinations()
                and (outcomes.get("x") or {}).get("status") == UNKNOWN_WRITE),
            "unknown_write_detected": any(o.get("status") == UNKNOWN_WRITE for d, o in outcomes.items() if d not in barred_browser_destinations()),
        }

    def _confirmed_canonical_url_for_work_item(
        self, work_item_id: str, *, plan_hash: str | None = None
    ) -> Optional[str]:
        # Recovery asks this for many intents. Read only this article's canonical
        # rows; repeatedly loading all retained editorial/media history is unrelated.
        with self.store.get_read_only_connection() as conn:
            messages = [dict(row) for row in conn.execute(
                "SELECT * FROM outbox_messages WHERE work_item_id=? AND destination=? "
                "ORDER BY created_at,message_id", (work_item_id, "substack"))]
        for message in messages:
            if str(message.get("work_item_id") or "") != work_item_id or str(
                message.get("destination") or ""
            ) != "substack":
                continue
            if plan_hash is not None and json.loads(str(message["payload"])).get("plan_hash") != plan_hash:
                continue
            intent = json.loads(message["payload"])
            if intent.get("distribution_policy") == "SITE_FIRST_V1":
                confirmed_site, observed_site_absence, _ = _site_first_owners()
                site = confirmed_site(self.store, work_item_id, intent)
                if site or not observed_site_absence(self.store, work_item_id, intent):
                    return site
            dispatch = self.store.get_platform_dispatch(
                "dispatch_" + str(message["message_id"]).removeprefix("outbox_")
            )
            if not dispatch or str(dispatch.get("status") or "") != DISPATCH_CONFIRMED:
                continue
            url = str(dispatch.get("public_object_url") or "")
            if not _valid_substack_canonical_url(url):
                continue
            expected = "reconciliation_" + str(dispatch["dispatch_id"]).removeprefix("dispatch_")
            reconciliation = next((
                row for row in self.store.get_reconciliations_for_work_item(work_item_id)
                if str(row.get("reconciliation_id") or "") == expected
            ), None)
            if reconciliation and str(reconciliation.get("status") or "") == RECONCILED_CONFIRMED:
                return url
        return None

    def _defer_prior_distribution_recovery(self, intent, destination, *, evidence_messages=None):
        scope = self.recovery_scope
        if (not self.allow_prior_confirmed_distribution or not scope
                or destination not in V1_REQUIRED_DERIVATIVE_DESTINATIONS
                or intent.get("work_item_id") == scope["work_item_id"]):
            return False
        recovery = {"backlog_remaining": 1, "backlog_remaining_obligations": [
            {"work_item_id": intent.get("work_item_id"), "destination": destination}]}
        return not self.recovery_blocks_new_publication(
            recovery, scope["work_item_id"], plan=scope["plan"], evidence_messages=evidence_messages)

    def _recovery_messages(self):
        """Use the same eligible rows for recovery and its publication guard."""
        scope = self.recovery_scope or {}
        if scope.get("exact_work_item_only"):
            # Digest recovery must neither send nor be held by another article's
            # lifecycle. Exact dispatch/readback checks still protect this digest.
            # Query before loading payloads: retained history can be very large.
            messages = self.store.list_outbox_messages(work_item_id=scope["work_item_id"])
        else:
            # Native tool transcripts and editorial packets are not dispatch
            # obligations. Filter through the existing destination index before
            # loading payloads; CC-425 measured a gigabyte history scan here.
            from live_contentops.destination_transport_registry_v1 import canonical_transport_registry
            destinations = {"site", *(r["destination_key"] for r in canonical_transport_registry()["surfaces"])}
            messages = [row for destination in sorted(destinations)
                        for row in self.store.list_outbox_messages(destination=destination)]
            messages.sort(key=lambda row: (row["created_at"], row["message_id"]))
        result = []
        for message in messages:
            if (message["status"] == "PLAN_POST_SETTLED"
                    and any(json.loads(message["payload"]).get(key)
                            for key in ("plan_status_post", "plan_analysis_link"))):
                # CC-515 closed this minute-work obligation. Original uncertain
                # dispatches remain available to explicit exact-object readback.
                continue
            if message["status"] == "UNSENT_MEDIA_SUPERSEDED":
                dispatch = self.store.get_platform_dispatch("dispatch_" + str(message["message_id"]).removeprefix("outbox_"))
                if not dispatch or (dispatch["status"] in {DEFINITE_NO_WRITE, RECONCILED_ABSENT_SAFE_TO_RETRY}
                        and not dispatch.get("public_object_id") and not dispatch.get("public_object_url")):
                    continue
            result.append(message)
        return result

    def recover_pending(self, *, defer_unstarted=frozenset(), only_messages=None) -> dict[str, Any]:
        """Reconcile every ambiguity, then spend one bounded freshness-safe recovery budget."""
        summary = {
            "safe_resumes": 0, "safely_attempted": 0, "stale_expired": 0,
            "marked_unknown": 0, "readbacks": 0, "publish_calls": 0,
            "readiness_probe_performed": False, "per_destination": {},
            "recovery_attempt_budget": RECOVERY_ATTEMPT_BUDGET,
            "backlog_remaining": 0,
        }
        def recovery_messages():
            messages = self._recovery_messages()
            return messages if only_messages is None else [m for m in messages if m["message_id"] in only_messages]

        def dispatches():
            scope = self.recovery_scope or {}
            if scope.get("exact_work_item_only"):
                return self.store.get_dispatches_for_work_item(scope["work_item_id"])
            return self.store.list_platform_dispatches()

        messages = recovery_messages()
        dispatch_by_message = {str(d["message_id"]): d for d in dispatches()}
        ready_messages: list[tuple[Mapping[str, Any], bool]] = []
        quarantined_obligations: set[tuple[str, str, str]] = set()
        for message in messages:
            if (message["message_id"] in defer_unstarted and message["status"] == "READY"
                    and message["message_id"] not in dispatch_by_message):
                continue
            intent = json.loads(str(message["payload"]))
            if not intent.get("work_item_id") or not intent.get("plan_hash"):
                summary["legacy_noncanonical_rows_skipped"] = int(
                    summary.get("legacy_noncanonical_rows_skipped") or 0
                ) + 1
                continue
            if self._recovery_is_quarantined(intent.get("work_item_id")):
                dispatch = dispatch_by_message.get(str(message["message_id"]))
                quarantined_obligations.add(
                    (
                        str(intent["work_item_id"]),
                        str(message["destination"]),
                        str((dispatch or {}).get("status") or message.get("status") or ""),
                    )
                )
                continue
            dispatch = dispatch_by_message.get(str(message["message_id"]))
            if message["destination"] in barred_browser_destinations():
                summary["per_destination"][message["destination"]] = self._settle_barred_browser_no_write(message)
                continue
            quarantine = self._dispatch_quarantine(dispatch)
            if quarantine:
                summary.setdefault("quarantined_dispatches", []).append(quarantine)
                continue
            if dispatch and dispatch.get("status") in OWNER_RETIRED_STATUSES:
                continue
            if self._defer_prior_distribution_recovery(
                    intent, str(message["destination"]), evidence_messages=messages):
                summary.setdefault("deferred_prior_distribution", []).append(
                    {"work_item_id": intent["work_item_id"], "destination": message["destination"]})
                continue
            if dispatch is None and str(message["status"]) == "READY":
                if str(message["destination"]) != "substack":
                    if self._message_is_stale(message, intent):
                        self._expire_stale_derivative(message, None)
                        summary["stale_expired"] += 1
                        continue
                else:
                    stale_plan, stale_reason = self._substack_plan_page_is_stale(message, intent)
                    if stale_plan:
                        self._expire_stale_plan_page(
                            message,
                            reason=stale_reason or "SUBSTACK_PLAN_EXPIRED",
                        )
                        summary["stale_expired"] += 1
                        summary.setdefault("stale_plan_pages_expired", []).append(
                            {
                                "message_id": str(message["message_id"]),
                                "work_item_id": str(intent.get("work_item_id") or ""),
                                "reason": stale_reason,
                            }
                        )
                        continue
                ready_messages.append((message, False))
                continue
            if dispatch is None:
                continue
            status = str(dispatch["status"])
            if status == NATIVE_NEO_PENDING:
                # Resume only the exact native tool request. No adapter retry is allocated.
                outcome = self._dispatch_message(message, canonical_url=intent.get("canonical_url"))
                summary["per_destination"][str(message["destination"])] = outcome
                continue
            ids = self._ids(
                str(intent["work_item_id"]),
                str(intent["plan_hash"]),
                str(message["destination"]),
            )
            reconciliations = self.store.get_reconciliations_for_work_item(
                str(intent["work_item_id"])
            )
            current_reconciliation = next(
                (
                    str(row.get("status") or "")
                    for row in reconciliations
                    if str(row.get("reconciliation_id") or "")
                    == ids["reconciliation_id"]
                ),
                None,
            )
            if current_reconciliation == RECONCILED_ABSENT_SAFE_TO_RETRY:
                # A strict readback proved absence. Preserve the same logical dispatch identity
                # and allow one explicit bounded retry for a destination-local derivative in
                # this recovery pass. Substack requires its narrower operator-authorized
                # ``retry_reconciled_absent_substack`` route because a preserved draft ID may
                # be deliberately non-public.
                if str(message["destination"]) != "substack":
                    if self._retry_already_attempted(str(dispatch["dispatch_id"]),
                            strict=_single_plan_copy_retry(intent, message["destination"])):
                        self.store.set_dispatch_status(
                            str(dispatch["dispatch_id"]),
                            DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE,
                        )
                        self.store.set_outbox_status(
                            str(message["message_id"]),
                            DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE,
                        )
                    elif self._message_is_stale(message, intent):
                        self._expire_stale_derivative(message, dispatch)
                        summary["stale_expired"] += 1
                    else:
                        ready_messages.append((message, True))
                continue
            if current_reconciliation in {
                RECONCILED_CONFIRMED,
                RECONCILED_PUBLIC_OBJECT_CONTENT_INCOMPLETE,
            }:
                continue
            if status == ATTEMPT_STARTED:
                self.store.set_dispatch_status(str(dispatch["dispatch_id"]), UNKNOWN_WRITE)
                self.store.set_outbox_status(str(message["message_id"]), UNKNOWN_WRITE)
                dispatch = self.store.get_platform_dispatch(str(dispatch["dispatch_id"]))
                summary["marked_unknown"] += 1
                status = UNKNOWN_WRITE
            if status in {UNKNOWN_WRITE, DISPATCH_CONFIRMED}:
                self._reconcile(dispatch, intent)
                summary["readbacks"] += 1
        if ready_messages:
            ready_messages.sort(
                key=lambda entry: (
                    str(entry[0].get("work_item_id") or ""),
                    0 if str(entry[0]["destination"]) == "substack" else 1,
                    entry[0]["destination"] == "x",
                    str(entry[0]["destination"]),
                )
            )
            canonical_urls: dict[tuple[str, str], str] = {}
            delivery_media_by_work_item: dict[str, dict[str, Any]] = {}
            for message, explicit_retry in ready_messages[:RECOVERY_ATTEMPT_BUDGET]:
                work_item_id = str(message.get("work_item_id") or "")
                intent = json.loads(str(message["payload"]))
                destination = str(message["destination"])
                canonical_key = (work_item_id, str(intent["plan_hash"]))
                canonical_ids = self._ids(*canonical_key, "substack")
                if self.store.get_outbox_message(canonical_ids["message_id"]):
                    # An intent's old URL cannot substitute for this plan's
                    # unresolved canonical readback, even during recovery.
                    canonical_url = canonical_urls.get(canonical_key) or self._confirmed_canonical_url_for_work_item(
                        work_item_id, plan_hash=canonical_key[1]) or ""
                else:
                    canonical_url = str(intent.get("canonical_url") or "") or self._confirmed_canonical_url_for_work_item(
                        work_item_id) or ""
                # A status post carries no link at all (decision 83); it never waits for one.
                if destination != "substack" and not canonical_url and not intent.get("plan_status_post") and not intent.get("sourced_reply"):
                    summary["per_destination"][destination] = {
                        "status": "WAITING_CANONICAL_URL",
                        "publish_called": False,
                    }
                    continue
                if destination != "substack":
                    finalized = self._finalize_derivative_intent(
                        message, canonical_url=canonical_url
                    )
                    if finalized != "READY":
                        summary["per_destination"][destination] = {
                            "status": finalized,
                            "publish_called": False,
                        }
                        continue
                    message = self.store.get_outbox_message(str(message["message_id"])) or message
                    intent = json.loads(str(message["payload"]))
                    destination_plan = dict(intent.get("destination_plan") or {})
                    if destination_plan.get("delivery_media_required") is True:
                        delivery = delivery_media_by_work_item.get(work_item_id)
                        if delivery is None:
                            preparer = getattr(
                                self.transport_runtime, "prepare_delivery_media", None
                            )
                            if callable(preparer):
                                work_item_intents = [
                                    json.loads(str(row["payload"]))
                                    for row in self.store.list_outbox_messages(work_item_id=work_item_id)
                                    if str(row.get("work_item_id") or "") == work_item_id
                                ]
                                recovery_plan = {
                                    "plan_hash": intent.get("plan_hash"),
                                    "output_dir": intent.get("output_dir"),
                                    "artifact_refs": intent.get("artifact_refs") or {},
                                    "quality_probation_policy_id": intent.get(
                                        "quality_probation_policy_id"
                                    ),
                                    "full_v1_distribution_required": (
                                        intent.get("full_v1_distribution_required") is True
                                    ),
                                    "destinations": [
                                        dict(row.get("destination_plan") or {})
                                        for row in work_item_intents
                                    ],
                                    "skipped_derivative_destinations": [],
                                    "pre_substack_blockers": [],
                                }
                                unknown_count = self._active_unknown_write_count(
                                    work_item_id=work_item_id, destinations={destination},
                                )
                                if unknown_count:
                                    delivery = {
                                        "status": "DELIVERY_MEDIA_RECOVERY_BLOCKED_UNKNOWN_WRITE",
                                        "unknown_write_count": unknown_count,
                                        "public_write_performed": False,
                                    }
                                else:
                                    delivery = dict(
                                        preparer(
                                            work_item_id=work_item_id,
                                            plan=recovery_plan,
                                            preconditions={
                                                "canonical_publication_status": (
                                                    RECONCILED_CONFIRMED
                                                ),
                                                "unknown_write_count": 0,
                                            },
                                        )
                                        or {}
                                    )
                            else:
                                delivery = {
                                    "status": (
                                        "DELIVERY_MEDIA_PREPARATION_NOT_REQUIRED_BY_TRANSPORT"
                                    ),
                                    "public_write_performed": False,
                                }
                            delivery_media_by_work_item[work_item_id] = delivery
                        if str(delivery.get("status") or "") not in {
                            "DELIVERY_MEDIA_PREPARATION_NOT_REQUIRED_BY_TRANSPORT",
                            "CLOUDINARY_DELIVERY_MEDIA_READY",
                            "CLOUDINARY_DELIVERY_MEDIA_NOT_REQUIRED",
                        }:
                            summary["per_destination"][destination] = {
                                "destination": destination,
                                "status": str(
                                    delivery.get("status")
                                    or "DESTINATION_LOCAL_DELIVERY_MEDIA_HOLD"
                                ),
                                "publish_called": False,
                                "destination_local_hold": True,
                                "delivery_media_preparation": delivery,
                            }
                            continue
                outcome = self._dispatch_message(
                    message,
                    canonical_url=canonical_url or None,
                    explicit_reconciled_absent_retry=explicit_retry,
                )
                summary["per_destination"][destination] = outcome
                summary["safe_resumes"] += 1
                summary["safely_attempted"] += 1
                summary["publish_calls"] += int(bool(outcome.get("publish_called")))
                if (explicit_retry and outcome.get("publish_called") is True
                        and not _single_plan_copy_retry(intent, destination)):
                    dispatch = self.store.get_platform_dispatch(
                        self._ids(
                            str(intent["work_item_id"]),
                            str(intent["plan_hash"]), destination,
                        )["dispatch_id"]
                    )
                    if dispatch is not None:
                        self._record_retry_attempt(
                            str(dispatch["dispatch_id"]), work_item_id
                        )
                if (
                    destination == "substack"
                    and outcome.get("status") == DISPATCH_CONFIRMED
                    and outcome.get("reconciliation_status") == RECONCILED_CONFIRMED
                    and _valid_substack_canonical_url(outcome.get("public_object_url"))
                ):
                    canonical_urls[canonical_key] = str(outcome["public_object_url"])
        remaining_destinations: list[str] = []
        remaining_obligations: list[dict[str, str]] = []
        refreshed_dispatches = {
            str(row["message_id"]): row for row in dispatches()
        }
        for message in recovery_messages():
            if (message["message_id"] in defer_unstarted and message["status"] == "READY"
                    and message["message_id"] not in refreshed_dispatches):
                continue
            try:
                intent = json.loads(str(message["payload"]))
            except (TypeError, ValueError, KeyError):
                continue
            if not intent.get("work_item_id") or not intent.get("plan_hash"):
                # The recovery pass above deliberately excludes pre-coordinator legacy rows.
                # Do not reintroduce those same noncanonical rows as fresh-publication blockers
                # while computing the terminal backlog summary.
                continue
            if self._recovery_is_quarantined(intent.get("work_item_id")):
                continue
            dispatch = refreshed_dispatches.get(str(message["message_id"]))
            if self._dispatch_quarantine(dispatch):
                continue
            if dispatch and dispatch.get("status") in OWNER_RETIRED_STATUSES:
                continue
            destination = str(message["destination"])
            if destination in barred_browser_destinations():
                if dispatch and dispatch.get("status") in {UNKNOWN_WRITE, ATTEMPT_STARTED, NATIVE_NEO_PENDING}:
                    summary.setdefault("retired_browser_unresolved", []).append({
                        "dispatch_id": dispatch["dispatch_id"], "destination": destination, "status": dispatch["status"],
                        "next_action": "Official API or person readback; no Neo readback or retry."})
                continue
            if dispatch and dispatch.get("status") == NATIVE_NEO_PENDING:
                remaining_destinations.append(destination)
                remaining_obligations.append({"work_item_id": str(intent["work_item_id"]),
                    "destination": destination, "durable_status": NATIVE_NEO_PENDING,
                    "blocking_status": NATIVE_NEO_PENDING, "reconciliation_status": ""})
                continue
            if (
                self._full_v1_distribution_required(intent)
                and destination in V1_REQUIRED_DERIVATIVE_DESTINATIONS
            ):
                terminal_statuses = {
                    DERIVATIVE_EXPIRED_STALE_NO_WRITE,
                    DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE,
                }
                durable_status = str(
                    (dispatch or {}).get("status") or message.get("status") or ""
                )
                if durable_status in terminal_statuses:
                    continue
                reconciliation = None
                if dispatch is not None:
                    ids = self._ids(
                        str(intent["work_item_id"]),
                        str(intent["plan_hash"]),
                        destination,
                    )
                    reconciliation = next((
                        str(row.get("status") or "")
                        for row in self.store.get_reconciliations_for_work_item(
                            str(intent["work_item_id"])
                        )
                        if str(row.get("reconciliation_id") or "")
                        == ids["reconciliation_id"]
                    ), None)
                confirmed = bool(
                    dispatch is not None
                    and str(dispatch.get("status") or "") == DISPATCH_CONFIRMED
                    and str(dispatch.get("public_object_id") or "")
                    and reconciliation in _PUBLICATION_CONFIRMED_RECONCILIATIONS
                )
                if not confirmed:
                    latest_outcome = dict(
                        summary["per_destination"].get(destination) or {}
                    )
                    remaining_destinations.append(destination)
                    remaining_obligations.append({
                        "work_item_id": str(intent.get("work_item_id") or ""),
                        "destination": destination,
                        "durable_status": durable_status or "MISSING_DISPATCH",
                        "blocking_status": str(
                            latest_outcome.get("status")
                            or durable_status
                            or "MISSING_DISPATCH"
                        ),
                        "reconciliation_status": str(reconciliation or ""),
                    })
                continue
            if dispatch is None:
                if str(message.get("status") or "") == "READY":
                    remaining_destinations.append(destination)
                continue
            if destination == "substack":
                continue
            if str(dispatch.get("status") or "") in {
                DERIVATIVE_EXPIRED_STALE_NO_WRITE,
                DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE,
            }:
                continue
            if not intent.get("work_item_id") or not intent.get("plan_hash"):
                continue
            ids = self._ids(
                str(intent["work_item_id"]), str(intent["plan_hash"]),
                str(message["destination"]),
            )
            reconciliation = next((
                str(row.get("status") or "")
                for row in self.store.get_reconciliations_for_work_item(
                    str(intent["work_item_id"])
                )
                if str(row.get("reconciliation_id") or "") == ids["reconciliation_id"]
            ), None)
            if (
                reconciliation == RECONCILED_ABSENT_SAFE_TO_RETRY
                and not self._retry_already_attempted(str(dispatch["dispatch_id"]), strict=bool(intent.get("plan_status_post")))
            ):
                remaining_destinations.append(str(message["destination"]))
        summary["backlog_remaining"] = len(remaining_destinations)
        summary["backlog_remaining_by_destination"] = sorted(remaining_destinations)
        summary["backlog_remaining_obligations"] = sorted(
            remaining_obligations,
            key=lambda row: (row["work_item_id"], row["destination"]),
        )
        summary["recovery_quarantined_obligations"] = [
            {
                "work_item_id": work_item_id,
                "destination": destination,
                "durable_status": durable_status,
            }
            for work_item_id, destination, durable_status in sorted(
                quarantined_obligations
            )
        ]
        summary["recovery_quarantined_obligation_count"] = len(
            quarantined_obligations
        )
        summary["backlog_blocking_new_publication"] = bool(remaining_destinations)
        return summary

    def publish_plan(self, work_item_id: str, plan: Mapping[str, Any]) -> dict[str, Any]:
        return self.execute_plan(work_item_id, plan)

    def readback_existing_dispatch(
        self, dispatch_id: str, *, observed_threads_root: tuple[str, str] | None = None,
        observed_wrap_root: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """Refresh one already persisted object through the existing strict reconciliation.

        This operation never calls publish, saves a draft or allocates a new dispatch. It
        works under the paused/KILL_SWITCH mode and retains prior proof while the native
        tool request is pending. An expired plan's bound code dialog can be dismissed here.
        """
        dispatch = self.store.get_platform_dispatch(dispatch_id)
        if not dispatch or dispatch.get("status") not in {DISPATCH_CONFIRMED, UNKNOWN_WRITE, ATTEMPT_STARTED, NATIVE_NEO_PENDING, RECONCILED_ABSENT_SAFE_TO_RETRY, DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE, DERIVATIVE_EXPIRED_STALE_NO_WRITE, "SUBSTACK_DRAFT_AWAITING_OWNER"}:
            raise ValueError("EXISTING_PUBLIC_OR_AMBIGUOUS_DISPATCH_REQUIRED")
        message = self.store.get_outbox_message(dispatch["message_id"])
        message = self._effective_message(message) if message else None
        intent = json.loads(message["payload"]) if message else {}
        expected = self._ids(str(intent.get("work_item_id")), str(intent.get("plan_hash")), str(dispatch["platform"]))
        survivor_id = self._survivor_dispatch_id(expected["dispatch_id"], dispatch.get("public_object_id"))
        if dispatch_id not in {expected["dispatch_id"], survivor_id} or expected["message_id"] != dispatch["message_id"]:
            raise ValueError("EXISTING_DISPATCH_INTENT_BINDING_MISMATCH")
        if observed_wrap_root:
            from .market_wrap_job_v1 import validated_plan
            from .neo_destination_handoff_v1 import _public_url

            object_id, object_url = observed_wrap_root
            if (observed_threads_root or dispatch["platform"] != "substack"
                    or intent.get("market_wrap") != intent.get("work_item_id")
                    or not re.fullmatch(r"[0-9]+", object_id)
                    or not _public_url("substack", object_url, object_id)
                    or dispatch.get("public_object_id") not in {None, object_id}
                    or dispatch.get("public_object_url") not in {None, object_url}):
                raise ValueError("EXACT_WRAP_PUBLIC_OBJECT_REQUIRED")
            validated_plan(self.store, intent["work_item_id"], intent["plan_hash"])
            status = self._reconcile(dispatch, intent, observed_wrap_root=observed_wrap_root)
        elif observed_threads_root:
            from .neo_destination_handoff_v1 import _public_url
            object_id, object_url = observed_threads_root
            if (dispatch["platform"] != "threads" or dispatch["status"] not in {ATTEMPT_STARTED, UNKNOWN_WRITE}
                    or dispatch.get("public_object_id") or dispatch.get("public_object_url")
                    or not (intent.get("native_payload") or {}).get("root_text")
                    or not re.fullmatch(r"[0-9]+", object_id) or not _public_url("threads", object_url)):
                raise ValueError("EXACT_UNBOUND_THREADS_DISPATCH_REQUIRED")
            status = self._reconcile(dispatch, intent, observed_threads_root=observed_threads_root)
        else:
            status = self._reconcile(dispatch, intent)
        return {"dispatch_id": dispatch_id, "destination": dispatch["platform"],
                "reconciliation_status": status, "public_write_performed": False,
                "publish_called": False}

    def recover_plan_copy(self, dispatch_id: str) -> dict[str, Any]:
        """Read an already attempted X/Notes plan copy and resume its exact retry."""
        from .plan_status_posts_v1 import STALE, SUPERSEDED, _age_minutes, _x_freshness_limit

        dispatch = self.store.get_platform_dispatch(dispatch_id)
        if not dispatch:
            raise ValueError("EXACT_PLAN_COPY_REQUIRED")
        message = self.store.get_outbox_message(dispatch["message_id"])
        intent = json.loads(self._effective_message(message)["payload"])
        destination = dispatch["platform"]
        if destination not in {"x", "substack_notes"} or not _single_plan_copy_retry(intent, destination):
            raise ValueError("EXACT_PLAN_COPY_REQUIRED")
        if self._dispatch_quarantine(dispatch) or self._recovery_is_quarantined(intent["work_item_id"]):
            return {"status": "QUARANTINED_UNKNOWN_WRITE_READBACK_OWED", "publish_called": False}
        if dispatch["status"] in {UNKNOWN_WRITE, ATTEMPT_STARTED}:
            readback = self.readback_existing_dispatch(dispatch_id)
            if readback["reconciliation_status"] != RECONCILED_ABSENT_SAFE_TO_RETRY:
                return readback
        elif dispatch["status"] != RECONCILED_ABSENT_SAFE_TO_RETRY:
            return {"status": dispatch["status"], "publish_called": False}

        # A closed copy still gets a public readback, but its prior closure
        # cannot be erased by learning it was absent.
        source = self.store.get_outbox_message(intent.get("plan_status_post") or intent["work_item_id"])
        source_payload = json.loads(source["payload"]) if source else {}
        now = self._clock()
        expired_status_post = (intent.get("plan_status_post") and source_payload.get("at_utc")
            and _age_minutes(source_payload, now) > _x_freshness_limit(source_payload, now))
        expired_link = False
        if intent.get("plan_analysis_link") and source_payload.get("link_id") == intent["work_item_id"]:
            from .plan_analysis_pages_v1 import settle_late_link
            expired_link = bool(settle_late_link(self.store, source_payload, now=now))
        if (message["status"] == "PLAN_POST_SETTLED" or expired_status_post or expired_link
                or (source and source["status"] in {"SETTLED", STALE, SUPERSEDED})):
            self._expire_stale_derivative(message, dispatch)
            return {"status": DERIVATIVE_EXPIRED_STALE_NO_WRITE, "publish_called": False}
        self.recovery_scope = {"work_item_id": intent["work_item_id"], "exact_work_item_only": True}
        result = self.recover_pending(only_messages={message["message_id"]})["per_destination"].get(destination)
        refreshed = self.store.get_platform_dispatch(dispatch_id)
        return result or {"status": refreshed["status"], "publish_called": False}

    def readback(self, *args: Any, **kwargs: Any) -> Mapping[str, Any]:
        """Production wiring seam: readback is owned by this coordinator/router."""
        return self.transport_runtime.readback(*args, **kwargs)

    def collect_metrics(self, *args: Any, **kwargs: Any) -> Mapping[str, Any]:
        """Resolve one exact durable public object before destination-local read-only collection."""
        dispatch_id = str(args[0] if len(args) > 0 else kwargs.get("dispatch_id") or "")
        public_object_id = str(args[1] if len(args) > 1 else kwargs.get("public_object_id") or "")
        observation_window = str(
            args[2] if len(args) > 2 else kwargs.get("observation_window") or ""
        )
        unavailable = {
            "status": "UNAVAILABLE",
            "metrics": {},
            "availability": {name: "UNAVAILABLE" for name in (
                "total_views", "free_subscriptions", "paid_subscriptions", "recipients",
                "open_rate", "delivery_rate", "likes", "comments", "shares", "restacks",
                "reposts", "subscriber_conversions", "meaningful_reads", "completion_rate",
            )},
            "source_identity": "contentops.destination_metrics_router.v1",
            "limitations": ["exact_confirmed_reconciled_public_object_required"],
        }
        dispatch = self.store.get_platform_dispatch(dispatch_id)
        if not dispatch:
            return unavailable
        if (
            str(dispatch.get("status") or "") != DISPATCH_CONFIRMED
            or str(dispatch.get("public_object_id") or "") != public_object_id
        ):
            return unavailable
        message = self.store.get_outbox_message(str(dispatch["message_id"]))
        if not message:
            return unavailable
        expected_reconciliation_id = "reconciliation_" + dispatch_id.removeprefix("dispatch_")
        reconciliation = next((
            row for row in self.store.get_reconciliations_for_work_item(str(message["work_item_id"]))
            if str(row.get("reconciliation_id") or "") == expected_reconciliation_id
        ), None)
        if not reconciliation or str(reconciliation.get("status") or "") != RECONCILED_CONFIRMED:
            return unavailable
        public_object_url = str(dispatch.get("public_object_url") or "")
        if str(dispatch.get("platform") or "") == "substack":
            if (
                not _valid_substack_canonical_url(public_object_url)
                or str(dispatch.get("public_object_url_hash") or "") != _hash(public_object_url)
            ):
                return unavailable
        collector = getattr(self.transport_runtime, "collect_metrics", None)
        if not callable(collector):
            return unavailable
        destination = str(dispatch["platform"])
        if destination == "substack" and self.readiness_manager is not None:
            try:
                self.readiness_manager.ensure_destination_runtime_for_readback(destination)
            except Exception as exc:
                return {
                    **unavailable,
                    "status": "AUTH_REQUIRED",
                    "availability": {name: "AUTH_REQUIRED" for name in (
                        "total_views", "free_subscriptions", "paid_subscriptions", "recipients",
                        "open_rate", "delivery_rate", "likes", "comments", "shares", "restacks",
                        "reposts", "subscriber_conversions", "meaningful_reads", "completion_rate",
                    )},
                    "limitations": [f"canonical_edge_readiness:{type(exc).__name__}"],
                }
        with browser_activity(
            "PERFORMANCE_OBSERVATION_ACTIVE",
            reason="DUE_DESTINATION_LOCAL_PERFORMANCE_OBSERVATION",
            destination=destination,
        ):
            return collector(
                destination=destination,
                dispatch_id=dispatch_id,
                public_object_id=public_object_id,
                public_object_url=public_object_url,
                public_object_url_hash=str(dispatch.get("public_object_url_hash") or "") or None,
                observation_window=observation_window,
            )


class CanonicalDestinationTransportRuntimeV1:
    """Single transport router; explicit reviewed LinkedIn recovery may use native Neo."""

    def __init__(self, *, linkedin_transport: Any = None, neo_transport: Any = None) -> None:
        self._strict_publish_readbacks: dict[tuple[str, str], Mapping[str, Any]] = {}
        if linkedin_transport is None:
            from live_contentops.linkedin_official_member_api_v1 import (
                LinkedInOfficialMemberApiTransportV1,
            )
            linkedin_transport = LinkedInOfficialMemberApiTransportV1()
        self._linkedin_transport = linkedin_transport
        if neo_transport is None:
            from live_contentops.neo_destination_handoff_v1 import NeoDestinationHandoff
            neo_transport = NeoDestinationHandoff()
        self._neo_transport = neo_transport

    def amend_reader_presentation(self, *, destination, intent, public_object_id, public_object_url,
                                  authorization_context):
        from live_contentops.event_pack_v1 import require_mutable
        require_mutable(intent)
        if (authorization_context.get("action") != "EDIT_EXISTING" or not intent.get("reader_presentation_review")
                or authorization_context.get("destination") != destination
                or authorization_context.get("payload_hash") != intent.get("destination_plan", {}).get("payload_hash")):
            raise ValueError("SOLE_COORDINATOR_REVIEWED_EDIT_AUTHORIZATION_REQUIRED")
        if destination == "facebook_page":
            from live_contentops.facebook_page_adapter_v6 import execute_facebook_edit
            return execute_facebook_edit(post_id=public_object_id, message=intent["native_payload"]["text"], dry_run=False)
        if destination == "discord":
            from live_contentops.discord_live_adapter_v6 import execute_discord_edit
            chosen = intent["native_payload"].get("media_asset_ids", [])
            asset = next((a for a in intent.get("media_assets", []) if a["asset_id"] in chosen), None)
            if not asset:
                raise ValueError("REVIEWED_DISCORD_IMAGE_REQUIRED")
            return execute_discord_edit(public_object_id, intent["native_payload"]["text"],
                image_path=asset["path"], embeds=[], dry_run=False)
        return self._neo_transport.amend_existing(destination=destination, intent=intent,
            public_object_id=public_object_id, public_object_url=public_object_url,
            authorization_context=authorization_context)

    def prepare_delivery_media(
        self,
        *,
        work_item_id: str,
        plan: Mapping[str, Any],
        preconditions: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import (
            _prepare_cloudinary_delivery_media_for_plan,
        )

        return _prepare_cloudinary_delivery_media_for_plan(
            work_item_id=work_item_id,
            plan=plan,
            preconditions=preconditions,
        )

    def amend_photo_attribution(self, *, destination, intent, public_object_id, text, repair_missing_media=False):
        """Use existing exact-message edit adapters; never create or replace a public post."""
        from live_contentops.event_pack_v1 import require_mutable
        require_mutable(intent)
        canonical = str(intent["canonical_url"])
        if destination == "telegram":
            from live_contentops.telegram_live_adapter_v6 import execute_telegram_caption_edit
            from live_contentops.public_dispatch_freeze_guard_v6 import (
                build_public_dispatch_payload_hash, make_public_dispatch_approval_marker)
            topic = _hash(str(intent.get("package_identity") or ""))
            digest = build_public_dispatch_payload_hash(platform="telegram", action="edit_caption",
                body_text=text, canonical_url=canonical, topic_hash=topic)
            raw = execute_telegram_caption_edit(public_object_id, text, dry_run=False, approval_context={
                "operator_approval_marker": make_public_dispatch_approval_marker(run_id=intent["work_item_id"],
                    topic_hash=topic, payload_hash=digest, platform="telegram"),
                "run_id": intent["work_item_id"], "topic_hash": topic, "payload_hash": digest,
                "canonical_url": canonical, "canonical_packet_status": "PASS",
                "canonicalization_repair": True, "canonicalization_repair_message_id": public_object_id})
            observed = (raw.get("response") or {}).get("result") or {}
            verified = (raw.get("status") == "SUCCESS" and str(observed.get("message_id")) == public_object_id
                and (observed.get("chat") or {}).get("username", "").casefold() == "capitalchronicle"
                and observed.get("caption") == text and bool(observed.get("photo")))
        elif destination == "discord":
            from live_contentops.discord_live_adapter_v6 import execute_discord_edit, readback_discord_post
            kwargs = {}
            if repair_missing_media:
                from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import _durable_intent_inputs
                data = _durable_intent_inputs(intent)
                primary = data["primary_media"]
                if (not data["public_image_url"] or not data["media_assets"]
                        or primary.get("local_public_hash_continuity") is not True
                        or primary.get("sha256") != primary.get("public_delivery_sha256")
                        or primary.get("sha256") not in {a["sha256"] for a in data["media_assets"]}):
                    return {"status": "PHOTO_MEDIA_BOUND_DELIVERY_REQUIRED", "verified": False}
                kwargs["embeds"] = [{"title": data["article"].get("title"), "url": canonical,
                    "image": {"url": data["public_image_url"]}}]
            raw = execute_discord_edit(public_object_id, text, dry_run=False, **kwargs)
            observed = readback_discord_post(message_id=public_object_id, expected_text=text,
                canonical_url=canonical) if raw.get("status") == "SUCCESS" else {}
            verified = observed.get("status") == "SUCCESS"
        else:
            return {"status": "PHOTO_ATTRIBUTION_DESTINATION_NOT_SUPPORTED", "verified": False}
        if verified:
            self._strict_publish_readbacks[(destination, public_object_id)] = {"presentation_edit": True}
        return {"status": "SUCCESS" if verified else "PHOTO_ATTRIBUTION_EDIT_NOT_VERIFIED",
            "verified": bool(verified), "public_object_id": public_object_id,
            "canonical_url": canonical, "safe_error_classification": raw.get("error_code")}

    def retained_linkedin_neo_request(self, intent):
        """Recognize an already claimed Neo action from before the API retired."""
        from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
        executor = getattr(self._neo_transport, "native_executor", None)
        if not getattr(executor, "native_neo_protocol", False):
            return None
        for row in executor.store.list_outbox_messages(destination="internal:native-neo-tool",
                work_item_id=intent.get("work_item_id")):
            packet = json.loads(row["payload"])
            request = packet.get("request") or {}
            if (packet.get("operation_id") == intent.get("work_item_id")
                    and request.get("destination") == "linkedin" and request.get("action") == "PUBLISH"
                    and request.get("intent_sha256") == sha256_of(intent)
                    and request.get("linkedin_api_prewrite_failure") == "TRANSPORT_TLS_HANDSHAKE_UNAVAILABLE"
                    and executor._get(request["request_sha256"], "started")):
                return request
        return None

    def publish(self, *, destination: str, intent: Mapping[str, Any],
                authorization_context: Mapping[str, Any]) -> Mapping[str, Any]:
        if destination == "linkedin":
            if intent.get("destination_plan", {}).get("transport_type") != "BROWSEROS_NEO_MCP":
                request = self.retained_linkedin_neo_request(intent)
                if not request:
                    return {"status": "FAILED_BEFORE_WRITE", "definite_no_write": True, "public_write_performed": False,
                            "reason_code": "CC684_LINKEDIN_MEMBER_API_RETIRED"}
                # Read the original return without regenerating a PUBLISH
                # request or allowing the executor to refresh its claim.
                saved = self._neo_transport.native_executor._get(request["request_sha256"], "response")
                return saved["result"] if saved else {
                    "status": UNKNOWN_WRITE, "retry_permitted": False,
                    "reason_code": "NATIVE_NEO_CLAIMED_ACTION_WITHOUT_RETURN"}
        if destination in {"substack", "substack_notes", "x", "youtube", *LINKEDIN_DESTINATIONS}:
            return self._neo_transport.publish(destination=destination, intent=intent,
                                                authorization_context=authorization_context)
        from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import (
            _publish_one_destination_from_durable_intent,
        )
        result = _publish_one_destination_from_durable_intent(
            destination=destination, intent=intent,
            authorization_context=authorization_context,
        )
        object_id = next((str(result.get(key)) for key in (
            "public_object_id", "post_id", "message_id", "media_id", "id", "activity_id", "draft_id",
        ) if result.get(key) not in (None, "")), None)
        if object_id and (
            result.get("provider_readback_verified") is True
            or result.get("strict_readback_verified") is True
            or str((result.get("readback") or {}).get("status") if isinstance(result.get("readback"), Mapping) else "").upper() == "SUCCESS"
        ):
            self._strict_publish_readbacks[(destination, object_id)] = dict(result)
        return result

    def finalize_intent(self, *, destination: str, intent: Mapping[str, Any],
                        canonical_url: str) -> Mapping[str, Any]:
        from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import (
            _durable_intent_inputs,
        )
        finalized = dict(intent)
        finalized["canonical_url"] = canonical_url
        if intent.get("market_wrap"):
            from .market_wrap_editorial_v1 import derivative_payload
            from .market_wrap_job_v1 import select_media
            root = Path(intent["output_dir"])
            context = json.loads((root / "run_context_v1.json").read_bytes())
            article = context["article"]
            assets = select_media(context["media"]["assets"], destination, article=article)
            native_payload = derivative_payload(article, assets, canonical_url, destination)
            destination_plan = {**intent["destination_plan"], "payload_hash": _hash(_canonical_json(native_payload)),
                "payload_hash_kind": "FINAL_CANONICAL_URL_BOUND_BYTES",
                "canonical_url_state": "RECONCILED_CANONICAL_URL_BOUND"}
            return {**finalized, "destination_plan": destination_plan, "native_payload": native_payload,
                    "payload": native_payload["text"], "rematerialization_model_call_count": 0,
                    "rematerialization_source_get_count": 0}
        if intent.get("plan_analysis_link"):
            # The confirmed plan-page reply already binds its complete copy,
            # canonical URL and exact original parent. No article recompilation.
            if canonical_url != intent.get("canonical_url"):
                raise ValueError("PLAN_ANALYSIS_LINK_CANONICAL_CHANGED")
            return finalized
        if destination == "linkedin_company" and intent.get("dated_distribution_recovery"):
            if (canonical_url != intent.get("canonical_url")
                    or intent.get("destination_plan", {}).get("payload_hash_kind")
                    != "OWNER_SELECTED_REVIEWED_LINKEDIN_COMPANY_COPY"
                    or not intent.get("native_payload")):
                raise ValueError("LINKEDIN_COMPANY_EXACT_REVIEWED_COPY_REQUIRED")
            return finalized
        floor_added = False
        if not finalized.get("native_payload") or not _payload_media_ids(finalized.get("native_payload")):
            # Jim's decision 61: a derivative frozen with no image (CPI's seven
            # copies, 3 Nov) gets the reviewed visual or the owned card here,
            # before its final bytes are hashed, so readback binds that image.
            from live_contentops.rolling_x_grounded_article_media_builder_v1 import POST_IMAGE_POLICY
            floor_added = not finalized.get("post_image_policy")
            finalized["post_image_policy"] = ({"policy": POST_IMAGE_POLICY, "floor": "REVIEWED_RENDER_FIRST"}
                if floor_added else finalized["post_image_policy"])
        try:
            data = _durable_intent_inputs(finalized)
        except (ValueError, KeyError, OSError) as exc:
            if not floor_added:
                raise
            # CC-186 point 3: the image never decides whether the post goes. The
            # exact cause is kept on the intent and the copy goes with its link.
            finalized.pop("post_image_policy", None)
            finalized["post_image_floor_failure"] = (type(exc).__name__ + ":" + str(exc))[:300]
            data = _durable_intent_inputs(finalized)
        native_payload = dict(data["payloads"].get(destination) or {})
        payload = str(native_payload.get("text") or "")
        destination_plan = dict(finalized["destination_plan"])
        destination_plan["payload_hash"] = _hash(_canonical_json(native_payload))
        destination_plan["payload_hash_kind"] = "FINAL_CANONICAL_URL_BOUND_BYTES"
        destination_plan["canonical_url_state"] = "RECONCILED_CANONICAL_URL_BOUND"
        finalized["destination_plan"] = destination_plan
        finalized["payload"] = payload
        finalized["native_payload"] = native_payload
        finalized["rematerialization_model_call_count"] = 0
        finalized["rematerialization_source_get_count"] = 0
        return finalized

    def readback(self, *, destination: str, public_object_id: Optional[str],
                 public_object_url: Optional[str], intent: Mapping[str, Any]) -> Mapping[str, Any]:
        result = self._readback_destination(destination=destination, public_object_id=public_object_id,
                                            public_object_url=public_object_url, intent=intent)
        from live_contentops.posted_chart_readback_v1 import observe

        try:
            chart = observe(destination, intent, result, object_id=public_object_id, public_url=public_object_url)
        except (OSError, KeyError, TypeError, ValueError):
            chart = None  # The evening check records unavailable pixels. Publication identity still stands.
        # API adapters supply ephemeral CDN URLs for the comparison only.
        public = {key: value for key, value in result.items() if key not in {
            "observed_image_urls", "observed_image_sha256", "observed_image_slots", "posted_chart_readback"}}
        if chart is not None:
            public["posted_chart_readback"] = chart
            if "observed_image_urls" in result:
                public["write_exists"] = True
        return public

    def _readback_destination(self, *, destination: str, public_object_id: Optional[str],
                              public_object_url: Optional[str], intent: Mapping[str, Any]) -> Mapping[str, Any]:
        if intent.get("reader_presentation_review") and destination == "discord":
            from live_contentops.discord_live_adapter_v6 import readback_discord_post
            chosen = intent["native_payload"].get("media_asset_ids", [])
            asset = next((a for a in intent.get("media_assets", []) if a["asset_id"] in chosen), {})
            return readback_discord_post(message_id=public_object_id, expected_text=intent["native_payload"]["text"],
                canonical_url=intent["canonical_url"], expected_image_sha256=asset.get("sha256"), observe_images=True)
        if intent.get("reader_presentation_review") and destination not in {"facebook_page", "telegram"}:
            return self._neo_transport.readback(destination=destination, intent=intent,
                public_object_id=public_object_id, public_object_url=public_object_url)
        if destination in {"substack", "substack_notes", "x", "youtube", "linkedin_company"} or (destination == "linkedin"
                and intent.get("destination_plan", {}).get("transport_type") == "BROWSEROS_NEO_MCP"):
            result = self._neo_transport.readback(destination=destination, intent=intent,
                public_object_id=public_object_id, public_object_url=public_object_url)
            if (destination == "substack" and result.get("verified") is True
                    and result.get("public_image_urls") and not intent.get("daily_digest") and not intent.get("plan_analysis_page")):
                # Ordinary articles prepare downstream derivative media here.
                # The frozen digest has no derivative plan or article workspace;
                # Neo has already checked its bound original card hash.
                from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import _durable_intent_inputs
                from live_contentops.media_manifest_authority_v1 import build_delivery_media_manifest
                data = _durable_intent_inputs(intent)
                delivery = build_delivery_media_manifest(media_packet={"assets": data["media_assets"]},
                    public_image_urls=result["public_image_urls"], run_id=str(intent["work_item_id"]))
                path = data["output_dir"] / "delivery_media_manifest_v1.json"
                previous = json.loads(path.read_bytes()) if path.is_file() else {}
                delivery_only = [a for a in previous.get("assets", []) if a.get("media_role") == "delivery_only"]
                delivery["assets"].extend(delivery_only)
                if any(a.get("local_public_hash_continuity") is not True for a in delivery_only):
                    delivery["status"] = "BLOCKED"
                path.write_text(_canonical_json(delivery), encoding="utf-8")
            return result
        if destination == "linkedin":
            if not public_object_id:
                # The API cannot read an unidentified attempt. Use its existing
                # own-profile Neo readback without an unrelated token refresh.
                return self._neo_transport.readback(destination=destination, intent=intent,
                    public_object_id=None, public_object_url=public_object_url)
            observed = self._linkedin_transport.readback(
                public_object_id=public_object_id,
                public_object_url=public_object_url,
                intent=intent,
            )
            if not observed.get("verified") and not observed.get("write_absent"):
                return self._neo_transport.readback(destination=destination, intent=intent,
                    public_object_id=public_object_id, public_object_url=public_object_url)
            return observed
        cached = self._strict_publish_readbacks.get((destination, str(public_object_id or "")))
        if cached is not None:
            proof = cached.get("readback") or {}
            # Threads' strict result has a root plus its ordered reply chain.
            if destination == "threads" and (proof.get("chain") or {}).get("status") == "SUCCESS":
                root = proof.get("root") or {}
                proof = {**root, "content_binding_checks": {**(root.get("content_binding_checks") or {}),
                                                            "thread_match": True}}
            else:
                proof = proof.get("root", proof)
            return {
                "status": "SUCCESS", "verified": True,
                "public_object_id": public_object_id,
                "public_object_url": public_object_url,
                "readback_source": "STRICT_PROVIDER_OR_BROWSER_RESULT_FROM_CURRENT_ATTEMPT",
                **{key: proof[key] for key in ("meaningful_media_visible", "content_binding_checks",
                                               "observed_image_urls", "observed_image_sha256", "observed_image_slots")
                   if key in proof},
            }
        from live_contentops._eight_platform_substack_first_pipeline_impl_v1 import (
            _readback_one_destination_from_durable_intent,
        )
        observed = _readback_one_destination_from_durable_intent(
            destination=destination, public_object_id=public_object_id,
            public_object_url=public_object_url, intent=intent,
        )
        if (destination == "telegram" and not observed.get("verified")
                and not observed.get("write_absent")):
            # Telegram's Bot API cannot fetch an old message. Observe that exact
            # public object through the existing native return protocol instead.
            return self._neo_transport.readback(destination=destination, intent=intent,
                public_object_id=public_object_id, public_object_url=public_object_url)
        return observed

    def collect_metrics(
        self,
        *,
        destination: str,
        dispatch_id: str,
        public_object_id: str,
        public_object_url: str,
        public_object_url_hash: Optional[str],
        observation_window: str,
    ) -> Mapping[str, Any]:
        if destination in {"substack", "x", "youtube", "linkedin_company"}:
            return {"status": "NOT_EXPOSED", "reason": "NATIVE_AUDIENCE_OBSERVE_EXACT_OBJECT_REQUIRED",
                    "metrics": {}, "availability": {name: "NOT_EXPOSED" for name in ("views", "likes", "comments", "shares")},
                    "public_write_performed": False}
        if destination == "linkedin":
            return self._linkedin_transport.collect_metrics(
                public_object_id=public_object_id
            )
        if destination != "substack":
            from live_contentops.destination_performance_observer_v1 import (
                collect_current_authorized_destination_metrics,
            )

            return collect_current_authorized_destination_metrics(
                destination=destination, public_object_id=public_object_id
            )
        from live_contentops.substack_performance_observer_v1 import (
            collect_substack_post_metrics_via_edge,
        )

        return collect_substack_post_metrics_via_edge(
            cdp_port=9223,
            public_object_id=public_object_id,
            canonical_public_url=public_object_url,
        )


# Compatibility import only. Runtime composition uses the canonical name above; the alias does
# not restore or route LinkedIn to the historical CDP implementation.
HistoricalAdapterTransportRuntime = CanonicalDestinationTransportRuntimeV1
