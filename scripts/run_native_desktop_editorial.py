"""Native editorial and reviewed-publication continuation; no timer or model API.

In a Desktop chat: advance -> read pending request -> reason -> submit -> advance.
All phases may run in the SAME turn. Binding is explicit and immutable per opportunity.
Publication preparation/status are separate from authority-checked dispatch continuation.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import sqlite3
import stat
import sys
import subprocess
import tempfile
import time
import warnings
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from live_contentops.tool_output_v1 import safe_print as print

from live_contentops.capital_chronicle_latest_report_consumer_v1 import LatestReportDeliveryTracker, canonical_bytes, sha256_of
from live_contentops.capital_chronicle_report_feed_v1 import MainReportFeed
from live_contentops.durable_operational_store_v1 import ContentOpsDurableStore, WorkItemNotFoundError, LeaseConflictError
from live_contentops.llm_operator_control_v1 import llm_operator_pause_active
from live_contentops.native_desktop_editorial_v1 import DesktopInputRequired, NativeDesktopTurn, DESTINATION
from live_contentops.published_corpus_read_model_v1 import load_canonical_published_memory_read_only
from live_contentops.native_desktop_workspace_v1 import resolve_workspace_path
from live_contentops.native_manual_candidate_v1 import native_artifact_key

BINDING_SCHEMA = "contentops.native_desktop_operation_binding.v1"
PRODUCTION_ROOT = Path(r"A:\Capital Chronicle\Runtime\ContentOps")
DEFAULT_PROFILE = Path(__file__).resolve().parents[1] / "config/native_desktop_operator_profile_v1.json"


def resolve_owner_operation(profile, *, operation_id, request=None, now=None, report_only=False, source_review_ids=(), live_rollout=None, standing=False, preview_event_id=None, editorial_agent=None, wall_now=None):
    """Resolve one explicit owner operation; frozen binding survives quota/restarts.

    This is an entry to the existing outbox/opportunity, not a queue or scheduler.
    The Desktop agent handles native roles and returns, never the human operator.
    """
    if profile.get("schema_version") != "contentops.native_desktop_operator_profile.v1":
        raise ValueError("NATIVE_OPERATOR_PROFILE_INVALID")
    if not operation_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for c in operation_id):
        raise ValueError("EXPLICIT_OPERATION_ID_REQUIRED")
    if live_rollout is not None:
        from live_contentops.native_desktop_publication_v1 import live_publication_policy
        live_publication_policy(live_rollout)
        assert_store = ContentOpsDurableStore(live_rollout["store_path"], auto_migrate=False)
        if assert_store.get_operating_control()["operating_mode"] != "AUTONOMOUS_DEFAULT":
            raise ValueError("PUBLICATION_OPERATING_MODE_BLOCKED")
        profile = {**profile, "store_path": live_rollout["store_path"],
            "editorial_output_root": str(Path(live_rollout["editorial_output_root"]) / "owner-manual"),
            "feed_pointer_path": live_rollout["feed_pointer_path"],
            "published_memory_store": live_rollout["store_path"],
            "published_memory_output_root": live_rollout["published_output_root"]}
    root = Path(profile["editorial_output_root"]).resolve() / operation_id
    path = root / "binding.json"
    if path.is_file():
        binding = validate_binding(json.loads(path.read_bytes()))
        if request is not None and request != binding.get("editorial_request"):
            raise ValueError("OWNER_REQUEST_CHANGED_USE_NEW_OPERATION")
        if preview_event_id is not None and preview_event_id != binding.get("preview_event_id"):
            raise ValueError("OWNER_PREVIEW_EVENT_CHANGED_USE_NEW_OPERATION")
        if editorial_agent is not None and editorial_agent != binding.get("editorial_agent", "codex"):
            raise ValueError("OWNER_EDITORIAL_AGENT_CHANGED_USE_NEW_OPERATION")
        # A newer feed applies only to new opportunities. Resumes retain their
        # original feed and frozen packets; the profile cannot redirect storage.
        for key in ("store_path", "published_memory_store", "published_memory_output_root"):
            if resolve_workspace_path(profile[key], manifest_path=profile.get("workspace_relocation_manifest")) != resolve_workspace_path(binding[key], manifest_path=profile.get("workspace_relocation_manifest")):
                raise ValueError("OWNER_PROFILE_BINDING_CHANGED:" + key)
        if live_rollout is not None:
            if (binding.get("owner_manual_live") is not True
                    or binding.get("live_authority_sha256") != sha256_of(live_rollout["live_authority"])):
                raise ValueError("OWNER_LIVE_AUTHORITY_BINDING_CHANGED")
        if standing and not binding.get("standing_operation"):
            raise ValueError("EXACT_STANDING_OPERATION_BINDING_REQUIRED")
    else:
        if not isinstance(request, str) or not 20 <= len(request.strip()) <= 6000:
            raise ValueError("NORMAL_LANGUAGE_EDITORIAL_REQUEST_REQUIRED")
        binding = {k: profile[k] for k in ("store_path", "feed_pointer_path", "published_memory_store", "published_memory_output_root")}
        binding.update(schema_version=BINDING_SCHEMA, run_id=operation_id, output_dir=str(root),
            owner_manual_validation=True, editorial_request=request,
            cutoff_utc=(now or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z"))
        if live_rollout is not None:
            live_publication_policy(live_rollout, cutoff_utc=binding["cutoff_utc"])
            binding.update(owner_manual_validation=False, owner_manual_live=True,
                live_authority_sha256=sha256_of(live_rollout["live_authority"]))
        if standing:
            if live_rollout is None:
                raise ValueError("STANDING_OPERATION_REQUIRES_LIVE_ROLLOUT")
            binding.update(standing_operation=True,
                standing_authority_ref="JIM_DECISIONS_20261030_DECISION_39")
        for key in ("research_editions_root", "source_review_ids"):
            if profile.get(key):
                binding[key] = profile[key]
        if report_only:
            binding["rolling_input_path"] = str(DEFAULT_PROFILE.with_name("native_desktop_report_only_input_v1.json"))
        elif profile.get("rolling_input_path"):
            binding["rolling_input_path"] = profile["rolling_input_path"]
        if source_review_ids:
            binding["source_review_ids"] = list(source_review_ids)
        if preview_event_id:
            binding["preview_event_id"] = preview_event_id
        if editorial_agent not in (None, "codex"):
            # CC-300 / CC-855: new Claude bindings are refused once the 2026-12-03T17:00:00Z sunset is active.
            from live_contentops.native_desktop_editorial_v1 import assert_new_editorial_agent_allowed
            assert_new_editorial_agent_allowed(
                editorial_agent,
                now=binding["cutoff_utc"],
                wall_now=wall_now,
                env=os.environ,
            )
            binding["editorial_agent"] = editorial_agent
        from live_contentops.native_newsroom_volume_v1 import volume_policy
        if policy := volume_policy(binding["cutoff_utc"]):
            binding["volume_policy"] = policy
        validate_binding(binding, new_binding=True, wall_now=wall_now)
        root.mkdir(parents=True, exist_ok=True)
        path.write_bytes(canonical_bytes(binding))
    return path, binding


def validate_binding(binding, *, read_or_prepare=False, new_binding=False, wall_now=None):
    if binding.get("schema_version") != BINDING_SCHEMA or not binding.get("run_id"):
        raise ValueError("NATIVE_OPERATION_BINDING_INVALID")
    from live_contentops.native_desktop_editorial_v1 import (
        assert_new_editorial_agent_allowed,
        editorial_agent_of,
    )
    agent = editorial_agent_of(binding)  # EDITORIAL_AGENT_INVALID for anything but codex or claude
    if new_binding and agent == "claude":
        assert_new_editorial_agent_allowed(
            agent,
            now=binding.get("cutoff_utc"),
            wall_now=wall_now,
            env=os.environ,
        )
    for key in ("store_path", "output_dir", "feed_pointer_path", "published_memory_store", "published_memory_output_root"):
        if not Path(binding[key]).is_absolute():
            raise ValueError("ABSOLUTE_OPERATION_PATH_REQUIRED:" + key)
    if binding.get("input_known_at_cutoff_utc"):
        try:
            cutoff_raw = binding.get("cutoff_utc")
            observed_raw = binding["input_known_at_cutoff_utc"]
            if not isinstance(cutoff_raw, str) or not isinstance(observed_raw, str):
                raise ValueError("NATIVE_INPUT_KNOWN_AT_CUTOFF_INVALID")
            cutoff_text = cutoff_raw.strip()
            observed_text = observed_raw.strip()
            if cutoff_text.endswith(("Z", "z")):
                cutoff_text = cutoff_text[:-1] + "+00:00"
            if observed_text.endswith(("Z", "z")):
                observed_text = observed_text[:-1] + "+00:00"
            nominal = datetime.fromisoformat(cutoff_text)
            observed = datetime.fromisoformat(observed_text)
            if (
                nominal.tzinfo is None
                or observed.tzinfo is None
                or nominal.utcoffset() is None
                or observed.utcoffset() is None
            ):
                raise ValueError("NATIVE_INPUT_KNOWN_AT_CUTOFF_INVALID")
            delta_seconds = (nominal.astimezone(timezone.utc) - observed.astimezone(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("NATIVE_INPUT_KNOWN_AT_CUTOFF_INVALID") from exc
        if not 0 <= delta_seconds <= 300:
            raise ValueError("NATIVE_INPUT_KNOWN_AT_CUTOFF_INVALID")
    isolated = bool(binding.get("owner_manual_validation"))
    if isolated:
        for key in ("store_path", "output_dir"):
            path = Path(binding[key]).resolve()
            if path == PRODUCTION_ROOT.resolve() or PRODUCTION_ROOT.resolve() in path.parents:
                raise ValueError("MANUAL_VALIDATION_MUST_USE_ISOLATED_TASK_STATE")
    elif not read_or_prepare and llm_operator_pause_active():
        raise ValueError("LLM_OPERATOR_PAUSED")
    return binding


def continue_owner_story(profile, *, source_review_id, operation_id=None, request=None):
    """Route an exact source review through the existing owner, without repeat roles."""
    from live_contentops.contentops_editorial_desk_v1 import source_review_projection
    store = ContentOpsDurableStore(profile["store_path"], auto_migrate=False)
    rows = store.list_outbox_messages()
    reviews = source_review_projection(rows)
    review = next((r for r in reviews if r["review_id"] == source_review_id), None)
    if not review:
        raise ValueError("EXACT_STORY_SOURCE_REVIEW_REQUIRED")
    latest = [r for r in reviews if r["article_identity"] == review["article_identity"]][-1]
    if latest["review_id"] != source_review_id:
        raise ValueError("SOURCE_REVIEW_SUPERSEDED_REFRESH_STORY")
    if not review["writer_required"]:
        return {"classification": "NATIVE_STORY_REUSED_NO_MODEL" if review["decision"] == "USE_UNCHANGED"
                else "NATIVE_STORY_SOURCE_GAP_NO_MODEL", "decision": review["decision"],
            "article_identity": review["article_identity"], "source_review_id": source_review_id,
            "reader_change_summary": review["reader_change_summary"], "model_invocations": 0,
            "source_requests": 0, "public_write_performed": False,
            "next_operation": "Retain the dated article; resolve only the named next source observation."}
    # Reuse an already accepted child before allocating any operation. A second
    # label cannot duplicate a source-bound completed follow-up.
    for row in rows:
        if row["destination"] != "internal:cc-report-simple-result":
            continue
        value = json.loads(row["payload"])
        if (value.get("qualified_article_count") and (value.get("article") or {}).get("source_review_id") == source_review_id):
            child = value["simple_result"]["run_id"]
            if operation_id and operation_id != child:
                raise ValueError("FOLLOWUP_ALREADY_ACCEPTED_USE_EXISTING_OPERATION:" + child)
            _, binding = resolve_owner_operation(profile, operation_id=child)
            return operation(binding)
    operation_id = operation_id or "followup-" + sha256_of(source_review_id)[:24]
    text = request or ("Continue this exact maintained story from its source-bound review. "
        "Select only the bound prior story and admitted changed evidence, or abstain. "
        "Preserve the prior article's update chain, source clocks, public-only authority and history. "
        "Explain new facts separately from changed interpretation, uncertainty and the next observation. "
        "Canonical article, SEO and all eight packages retain the existing house voice. " + review["reader_change_summary"])
    # Omitted request on resume keeps the original owner wording, including a
    # custom request. A pending binding is the authority for its frozen input.
    existing = Path(profile["editorial_output_root"]) / operation_id / "binding.json"
    revision = review["decision"] == "EDITORIAL_REVISION"
    _, binding = resolve_owner_operation(profile, operation_id=operation_id, request=request if existing.is_file() else text,
        source_review_ids=[source_review_id],
        now=datetime.fromisoformat(review["cutoff_utc"].replace("Z", "+00:00")) if revision else None)
    if binding.get("source_review_ids") != [source_review_id]:
        raise ValueError("EXACT_FOLLOWUP_OPERATION_SOURCE_BINDING_REQUIRED")
    if revision:
        original = store.get_outbox_message("native-current-input-" + sha256_of(review["run_id"]))
        if not original:
            raise ValueError("EDITORIAL_REVISION_REQUIRES_ORIGINAL_FROZEN_INPUT")
        frozen = {**json.loads(original["payload"]), "run_id": operation_id,
                  "source_review_ids": [source_review_id], "source_requests_before_writer_freeze": 0,
                  "editorial_revision_of": review["article_identity"], "new_factual_evidence": False}
        work = "cc-opportunity-" + sha256_of(operation_id)
        try:
            work_title = store.get_work_item(work)["title"]
        except WorkItemNotFoundError:
            work_title = "Main-enriched newsroom opportunity"
        store.create_work_item(story_id=work, work_item_id=work, title=work_title,
                               target_surface="CONTENTOPS_EDITORIAL_ONLY")
        store.register_outbox_message(message_id="native-current-input-" + sha256_of(operation_id), work_item_id=work,
            destination="internal:native-current-input", payload=canonical_bytes(frozen).decode(), status="EDITORIAL_INTERNAL")
    return operation(binding)


def _bound_store(binding, command):
    """Resume the existing schema without rescanning the whole production store."""
    store = ContentOpsDurableStore(resolve_workspace_path(binding["store_path"]), auto_migrate=False)
    from live_contentops.durable_operational_store_v1 import SCHEMA_VERSION
    if store.get_current_schema_version() != SCHEMA_VERSION:
        store.run_migrations()
    else:
        store.verify_applied_migrations()
    if command not in {"status", "publication-status"}:
        store.ensure_outbox_read_indexes()
    return store


def _operation(binding, *, command="advance", response=None, stage=None, rollout=None,
              native_invocation_id=None, request_hash=None, candidate_id=None, operation_lease=None,
              report_only=False):
    validate_binding(binding, read_or_prepare=command in {"publication-prepare", "publication-status"})
    store = (_bound_store(binding, command) if command != "publication-status" else
        ContentOpsDurableStore(resolve_workspace_path(binding["store_path"]), auto_migrate=False))
    work = "cc-opportunity-" + sha256_of(binding["run_id"])
    key = "native-operation-binding-" + sha256_of(binding["run_id"])
    previous = store.get_outbox_message(key)
    if previous and json.loads(previous["payload"]) != binding:
        raise ValueError("NATIVE_OPERATION_BINDING_CHANGED")
    disposition = store.get_outbox_message("native-window-disposition-" + sha256_of(binding["run_id"]))
    if disposition and command not in {"status", "publication-status"}:
        return {"classification":"NATIVE_WINDOW_OPERATION_COMPLETE","process_disposition":json.loads(disposition["payload"]),
            "new_model_invocations":0,"new_source_requests":0,"public_write_performed":False}
    if command == "publication-status":
        from live_contentops.native_desktop_publication_v1 import NativeReviewedPublication
        if not previous:
            raise ValueError("EXACT_REGISTERED_OPERATION_BINDING_REQUIRED")
        return NativeReviewedPublication(store, binding, native_invocation_id=None).projection()
    try:
        previous_work = store.get_work_item(work)
    except WorkItemNotFoundError:
        previous_work = None
    store.create_work_item(story_id=work, title=previous_work["title"] if previous_work else "Main-enriched newsroom opportunity",
                           target_surface="CONTENTOPS_EDITORIAL_ONLY", work_item_id=work)
    if not previous:
        store.register_outbox_message(message_id=key, work_item_id=work, destination=DESTINATION,
            payload=canonical_bytes(binding).decode(), status="EDITORIAL_INTERNAL")
    if command == "quota-stop":
        from live_contentops.native_brief_windows_v1 import record_quota_stop
        record_quota_stop(store, binding, response)
        return {"classification": "OBSERVED_QUOTA_STOP_RECORDED_CUT_ADDED_BRIEFS_FIRST", "public_write_performed": False}
    if command.startswith("publication-"):
        from live_contentops.native_desktop_publication_v1 import prepare_native_publication, NativeReviewedPublication
        if command == "publication-prepare":
            return prepare_native_publication(store, binding)
        continuation = NativeReviewedPublication(store, binding, native_invocation_id=native_invocation_id, rollout=rollout)
        if command == "publication-status":
            return continuation.projection()
        if not native_invocation_id:
            raise ValueError("NATIVE_NEO_ACTIVE_INVOCATION_REQUIRED")
        if command == "publication-resume":
            return continuation.resume()
        if command == "publication-reader-derivative":
            return continuation.reader_derivative(response=response)
        if command in {"publication-linkedin-absence", "publication-linkedin-personal", "publication-linkedin-company"}:
            return continuation.linkedin_recovery(command.rsplit("-", 1)[-1], response=response)
        if command == "publication-repost-after-removal":
            return continuation.repost_after_removal(response=response)
        if not request_hash:
            raise ValueError("EXACT_NATIVE_NEO_REQUEST_REQUIRED")
        return continuation.tool("begin" if command == "publication-tool-begin" else "submit",
                                 request_hash=request_hash, response=response)
    turn = NativeDesktopTurn(store, run_id=binding["run_id"], output_dir=binding["output_dir"],
                             owner_manual_validation=binding.get("owner_manual_validation", False))
    from live_contentops.native_newsroom_volume_v1 import configure_volume_turn
    configure_volume_turn(turn, binding)
    if command == "next-candidate":
        from live_contentops.native_manual_candidate_v1 import continue_manual_candidate
        return continue_manual_candidate(turn, binding, candidate_id=candidate_id, response=response, lease=operation_lease)
    if command == "submit":
        result = turn.submit(stage, response)
        if stage in {"write", "revise"} and response.get("output", {}).get("article"):
            from live_contentops.agy_editorial_assist_v1 import prepare_assist
            request = turn.frozen_request(stage)
            governed = request["governed_input"]
            assets = turn.admitted_editorial_media()
            draft = response["output"]["article"]
            # Include the deterministic article card as well as planned photos/charts.
            if draft.get("reader_first_version") == "DATA_JOURNALISM_V1":
                from live_contentops.post_visuals_v1 import complete_post_visuals
                try:
                    _, assets = complete_post_visuals(draft, response["output"].get("material_claim_bindings", []),
                        governed.get("source_pack", []), assets, output_dir=turn.root)
                except (ValueError, KeyError, TypeError):
                    pass  # Ordinary article validation remains with the existing owner.
            # The same owner will reuse this capture during advance. Its spec and
            # caption must enter the light pass alongside the article's other media.
            from live_contentops.tradingview_snapshot_v1 import prepare_article_snapshot
            draft, assets = prepare_article_snapshot(draft, assets, output_dir=turn.root,
                selected_candidate=governed.get("selected_candidate"))
            assist = prepare_assist(draft, governed.get("source_pack", []), assets, output_dir=turn.root)
            result["agy_light_assist"] = {k: assist.get(k) for k in
                ("status", "artifact_path", "prompt_sha256", "flags", "cause")}
            result["agy_next_action"] = "Read the saved suggestions; agy-review records each flag decision and chosen outputs before advance. A failure never holds the article."
        return result
    if command == "agy-review":
        from live_contentops.agy_editorial_assist_v1 import review_assist
        assist = review_assist(turn.root, response)
        return {"classification": "AGY_PUBLISHER_REVIEW_RECORDED", "artifact_path": assist["artifact_path"],
                "publisher_decisions": assist["publisher_decisions"], "public_write_performed": False}
    if command == "status":
        return turn.telemetry()
    if command in {"advance", "media-plan"} and turn.story_outcomes():
        outcome = turn.advance_story_outcomes()
        if outcome is not None:
            return outcome
    if command == "final-visual-review":
        from live_contentops.native_desktop_editorial_v1 import request_final_visual_review, final_visual_binding
        from live_contentops.native_publication_latency_v1 import uses_short_path
        row = store.get_outbox_message(native_artifact_key(store, binding["run_id"], "cc-editorial-final-"))
        result = json.loads(row["payload"]) if row else {}
        if uses_short_path(store, run_id=binding["run_id"], result=result):
            from live_contentops.native_desktop_editorial_v1 import require_current_final_visual_review
            return {"classification": "TIME_SENSITIVE_NO_SCREENSHOT_STAGE",
                "editor_check": require_current_final_visual_review(store, run_id=binding["run_id"]),
                "next_operation": "publication-prepare", "public_write_performed": False}
        try:
            if response is None:
                row = store.get_outbox_message(native_artifact_key(store, binding["run_id"], "cc-editorial-final-"))
                return {"classification": "FINAL_VISUAL_RENDER_TARGETS", **final_visual_binding(json.loads(row["payload"]), renders=None)}
            output, receipt = request_final_visual_review(turn, renders=response["renders"])
            return {"classification": "FINAL_VISUAL_RETURNED", "output": output,
                    "request_sha256": receipt["request_sha256"], "public_write_performed": False}
        except DesktopInputRequired as pending:
            return {"classification": "NATIVE_DESKTOP_INPUT_REQUIRED", "stage": pending.request["stage"],
                    "request_path": pending.request["request_path"], "request_sha256": pending.request["request_sha256"],
                    "public_write_performed": False}
    if command == "review":
        from live_contentops.contentops_editorial_desk_v1 import record_native_article_review
        return record_native_article_review(store, run_id=binding["run_id"], **response)
    if command == "handoff":
        from live_contentops.native_desktop_editorial_v1 import prepare_reviewed_handoff
        return prepare_reviewed_handoff(store, run_id=binding["run_id"], output_dir=turn.root)
    if command == "media":
        from live_contentops.native_desktop_editorial_v1 import bind_editorial_media
        return bind_editorial_media(store, run_id=binding["run_id"], **response)
    if command == "media-plan":
        from live_contentops.native_desktop_editorial_v1 import bind_editorial_media_plan
        if response and response.get("visual_amendment"):
            try:
                output, receipt = turn.request_visual_amendment(reason=response["reason"],
                    contextual_assets=response["contextual_assets"])
                return {"classification": "NATIVE_VISUAL_AMENDMENT_RETURNED", "output": output,
                    "request_sha256": receipt["request_sha256"], "public_write_performed": False}
            except DesktopInputRequired as pending:
                return {"classification": "NATIVE_DESKTOP_INPUT_REQUIRED", "stage": pending.request["stage"],
                    "request_path": pending.request["request_path"], "request_sha256": pending.request["request_sha256"],
                    "public_write_performed": False}
        if response is None:
            frozen_plan = turn.frozen_request("media-plan")
            governed = (frozen_plan["governed_input"] if frozen_plan else
                json.loads((turn.root / "editorial_media_plan_required.json").read_bytes()))
            try:
                output, receipt = turn(logical_invocation_id=binding["run_id"] + ":media-plan",
                    prompt=(frozen_plan["prompt"] if frozen_plan else
                            "Return JSON {story_plan: {thesis, photo_plan, chart_plan}}. Prepare exact comparable "
                            "primary-data series and useful visual proposals; MAX decides the count, chart forms "
                            "and placement. Decision 41 requires charts on data-release and policy-decision analysis: "
                            "at least 24 months of headline/core history, latest changes and the available component breakdown. "
                            "Read the admitted CC-010 first-print history; if missing, request exact official BLS public data, "
                            "BEA, Fed or Treasury history. Only short news briefs may use zero charts. Plan relevant authentic "
                            "photo discovery with subject/archive caption and lawful exact license/source evidence, "
                            "using the exact source_pack. Preserve metric/unit/currency/period, "
                            "actual/estimate/forecast and missingness. No prose, new numbers, forecasts, copied charts or public action. "
                            "Code/tools retrieve exact originals and compute/validate/render admitted values. "
                            "This Light proposal is followed by actual same-context MAX visual editing and writing. "
                            "Include story_plan.source_requests: [] when the facts and planned data are adequate, "
                            "otherwise 1-3 {url, reason} entries for exact https primary/source pages needed for "
                            "missing facts or comparable data. The existing source owner acquires these within "
                            "the shared budget before MAX. A missing optional chart never holds a complete short item."),
                    governed_input=governed, validator=lambda raw: (True, None, json.loads(raw), None))
                if not turn.visual_response() and not governed.get("publication_speed_policy"):
                    if turn.volume_policy:
                        from live_contentops.native_desktop_editorial_v1 import request_source_preparation
                        request_source_preparation(turn, output["story_plan"].get("source_requests", []))
                    recovery = turn.source_recovery()
                    source_packet = (json.loads((turn.root /
                        "editorial_media_plan_required.json").read_bytes())
                        if (recovery and recovery.get("within_bound_live_budget")) or binding.get("preview_event_id") else governed)
                    frozen_visual = turn.frozen_request("visual-edit")
                    if (binding.get("editorial_request") and (not frozen_visual
                            or "owner_editorial_request" in frozen_visual["governed_input"]["source_packet"])):
                        source_packet = {**source_packet, "owner_editorial_request": binding["editorial_request"]}
                    turn.request_visual_decision(source_packet=source_packet, preparation={
                        "native_plan_run_id": binding["run_id"], "native_plan_stage": "media-plan",
                        "native_plan_request_sha256": turn.frozen_request("media-plan")["request_sha256"],
                        "story_plan": output["story_plan"]})
            except DesktopInputRequired as pending:
                return {"classification": "NATIVE_DESKTOP_INPUT_REQUIRED", "stage": pending.request["stage"],
                        "request_path": pending.request["request_path"], "request_sha256": pending.request["request_sha256"],
                        "public_write_performed": False}
            return {"classification": "NATIVE_VISUAL_PLAN_RETURNED_ASSETS_REQUIRED", "output": output,
                    "request_sha256": receipt["request_sha256"], "public_write_performed": False}
        return bind_editorial_media_plan(store, run_id=binding["run_id"], output_dir=binding["output_dir"], **response)
    if command == "recover-sources":
        if response.get("source_context_projection") is True:
            from live_contentops.native_desktop_editorial_v1 import repair_recovered_writer_context
            return repair_recovered_writer_context(turn, response)
        if response.get("selected_story_context") is True:
            from live_contentops.native_desktop_editorial_v1 import admit_selected_story_context
            return admit_selected_story_context(turn, binding, response)
        if response.get("expected_selection_request_sha256"):
            # A one-shot manual recovery appends verified captures; it never rewrites
            # selection, the frozen input, a started writer, or the production budget.
            from live_contentops.native_desktop_editorial_v1 import admit_pre_writer_source_recovery
            return admit_pre_writer_source_recovery(turn, binding, response)
        pending = turn.frozen_request("write")
        if (not pending or pending["request_sha256"] != response.get("expected_request_sha256")
                or turn._get("write", "response") or (turn.root / "qualified_article_record_v1.json").exists()):
            raise ValueError("EXACT_UNANSWERED_WRITER_REQUEST_REQUIRED")
        from live_contentops.contentops_source_research_v1 import RetainedSourceResearch
        pointer = json.loads(Path(binding["feed_pointer_path"]).read_bytes())
        if binding.get("research_editions_root"):
            pointer["research_editions_root"] = binding["research_editions_root"]
        pointer["source_review_ids"] = binding.get("source_review_ids", [])
        research = RetainedSourceResearch(pointer["research_root"], editions_root=pointer.get("research_editions_root"))
        ids = response.get("supporting_headline_ids", [])
        if not 1 <= len(ids) <= 3 or any(h not in research.records for h in ids):
            raise ValueError("EXACT_ADMITTED_RETAINED_SOURCE_IDS_REQUIRED")
        recovery = {"request_sha256": pending["request_sha256"], "supporting_headline_ids": ids,
            "research_revision": research.revision, "public_write_performed": False}
        archive = turn.root / "source-recovery-history" / pending["request_sha256"]
        archive.mkdir(parents=True, exist_ok=True)
        for name in ("desktop_request_write.json", "simple_gemini_evidence_v1.json", "simple_gemini_editorial_edge_v1.json", "simple_epistemic_state_v1.json"):
            path = turn.root / name
            if path.exists():
                path.replace(archive / name)
        store.register_outbox_message(message_id="native-source-recovery-" + sha256_of(recovery),
            work_item_id=work, destination="internal:native-desktop-source-recovery",
            payload=canonical_bytes(recovery).decode(), status="EDITORIAL_INTERNAL")
        return {"classification": "RETAINED_SOURCE_RECOVERY_PREPARED", "retained_selection": True,
            "next_operation": "advance same binding", "public_write_performed": False}
    completed = store.get_outbox_message(native_artifact_key(store, binding["run_id"], "cc-editorial-final-"))
    final = json.loads(completed["payload"]) if completed else {}
    if final.get("qualified_article_count") and final.get("model_execution_state") == "NATIVE_DESKTOP_REQUEST_RETURN":
        from live_contentops.native_desktop_editorial_v1 import resume_completed_native_revision
        final = resume_completed_native_revision(store, turn, final, run_id=binding["run_id"])
        return {"classification": "COMPLETED_NATIVE_ARTICLE_REOPENED", "article_identity": final["article_identity"],
                "qualified_article_count": 1, "new_model_invocations": 0, "new_source_requests": 0,
                "editorial_execution": turn.telemetry(), "publication_handoff_state": "EXISTING_REVIEW_NO_DISPATCH",
                "public_write_performed": False}
    # Retain failed deterministic attempts while resuming the same frozen selection.
    # Source/model outputs are never replaced. A failed compiler receipt can be
    # archived even if compilation reached the qualified file before its final receipt.
    root = turn.root
    receipt_path = root / "simple_gemini_newsroom_receipt_v1.json"
    if receipt_path.is_file():
        failed = json.loads(receipt_path.read_bytes())
        source_blocked = (not (root / "qualified_article_record_v1.json").exists()
            and failed.get("exact_next_blocker") == "ALL_ADMITTED_CANDIDATES_SOURCE_RETRIEVAL_BLOCKED"
            and turn._get("write", "response") is None)
        compiler_blocked = (failed.get("exact_next_blocker") == "NATIVE_DERIVATIVE_COMPILATION_BLOCKED"
            and turn._get("write", "response") is not None)
        if (failed.get("qualified_article_count") == 0
                and (source_blocked or compiler_blocked)):
            history = root / "blocked-attempts" / sha256_of(failed)
            history.mkdir(parents=True, exist_ok=True)
            if (history / "simple_gemini_newsroom_receipt_v1.json").exists():
                history = history / ("resume-" + uuid4().hex)
                history.mkdir()
            for name in (("simple_gemini_newsroom_receipt_v1.json",) if compiler_blocked else
                    ("simple_gemini_evidence_v1.json", "simple_gemini_newsroom_receipt_v1.json")):
                source = root / name
                if source.is_file():
                    target = history / name
                    if target.exists() and target.read_bytes() != source.read_bytes():
                        raise ValueError("BLOCKED_ATTEMPT_HISTORY_CONFLICT")
                    if not target.exists():
                        source.replace(target)
    # Editorial preparation cannot send a post. Keep older recovery visible while
    # the sole publisher enforces exact-object recovery and duplicate prevention
    # at dispatch; an unrelated social readback must not stop the newsroom.
    from live_contentops.publication_coordinator_v1 import DurablePublicationCoordinator
    ambiguous = DurablePublicationCoordinator(
        store=store, transport_runtime=None).editorial_recovery_dispatch_ids()
    memory, memory_proof = load_canonical_published_memory_read_only(
        store_path=binding["published_memory_store"], output_root=binding["published_memory_output_root"])
    from live_contentops.native_newsroom_learning_v1 import freeze_learning, compact_briefing
    snapshot = freeze_learning(store, source_store=(ContentOpsDurableStore(binding["published_memory_store"], auto_migrate=False)
        if resolve_workspace_path(binding["published_memory_store"]).is_file() else None),
        run_id=binding["run_id"], published_memory=memory)
    if snapshot:
        memory = snapshot["published_memory"]
        turn.audience_learning = compact_briefing(snapshot)
        memory_proof = {**memory_proof, "used_memory_sha256":snapshot["published_memory_sha256"],
            "used_memory_scope":"FROZEN_OPPORTUNITY", "live_read_is_used_memory":False}
    pointer = json.loads(Path(binding["feed_pointer_path"]).read_bytes())
    if binding.get("research_editions_root"):
        pointer["research_editions_root"] = binding["research_editions_root"]
    pointer["source_review_ids"] = binding.get("source_review_ids", [])
    if binding.get("preview_event_id"):
        pointer["preview_event_id"] = binding["preview_event_id"]
    admitted_research = None
    frozen_input = None
    if binding.get("owner_manual_validation") or binding.get("owner_manual_live"):
        frozen = store.get_outbox_message("native-current-input-" + sha256_of(binding["run_id"]))
        frozen_input = json.loads(frozen["payload"]) if frozen else None
        if frozen_input and (research := frozen_input.get("research")):
            from live_contentops.contentops_source_research_v1 import RetainedSourceResearch
            admitted_research = RetainedSourceResearch.from_frozen_snapshot(research)
    rolling_input = (json.loads(Path(binding["rolling_input_path"]).read_bytes())
                     if binding.get("rolling_input_path") else None)
    if frozen_input:
        rolling_input = frozen_input["rolling_input"]
    elif report_only and rolling_input is None:
        # Recover the old standing entry's dropped flag BEFORE its first input
        # freeze, preserving the original binding, request and cutoff bytes.
        rolling_input = json.loads(DEFAULT_PROFILE.with_name(
            "native_desktop_report_only_input_v1.json").read_bytes())
    if report_only and not (rolling_input is not None and rolling_input.get("headlines") == []
            and rolling_input.get("scope") == "REPORT_AND_RETAINED_RESEARCH_ONLY_NO_NEW_X_INTAKE"):
        raise ValueError("REPORT_ONLY_FROZEN_OR_BOUND_INPUT_CONFLICT")
    # An explicitly report-only operation does not need to scan live X sidecars
    # merely to build an unused headline projection. Ordinary intake is unchanged.
    report_only = (rolling_input is not None and rolling_input.get("headlines") == []
        and rolling_input.get("scope") == "REPORT_AND_RETAINED_RESEARCH_ONLY_NO_NEW_X_INTAKE")
    feed = MainReportFeed(LatestReportDeliveryTracker(store), pointer, retained_research=admitted_research,
                         **({"headline_paths": []} if report_only else {}))
    kwargs = {"output_dir": str(root),
              "cutoff_utc": binding.get("input_known_at_cutoff_utc", binding["cutoff_utc"]),
              "run_id": binding["run_id"], "published_memory": memory, "llm_invoke": turn,
              "attempted_candidate_ids": binding.get("attempted_candidate_ids", [])}
    if binding.get("editorial_request"):
        kwargs["editorial_request"] = binding["editorial_request"]
    if rolling_input is not None:
        kwargs["rolling_input"] = rolling_input
    if binding.get("input_known_at_cutoff_utc"):
        kwargs["known_at_cutoff_utc"] = binding["input_known_at_cutoff_utc"]
    try:
        result = feed.opportunity(**kwargs)
    except DesktopInputRequired as pending:
        return {"classification": "NATIVE_DESKTOP_INPUT_REQUIRED", "stage": pending.request["stage"],
                "request_path": pending.request["request_path"],
                "request_sha256": pending.request["request_sha256"],
                "pending_publication_recovery_dispatch_ids": ambiguous,
                "editorial_execution": turn.telemetry(), "public_write_performed": False,
                **{k:pending.request[k] for k in ("parallel_requests","filter_progress") if k in pending.request}}
    if turn.manual_candidate and turn.story_outcomes():
        outcome = turn.advance_story_outcomes()
        if outcome is not None:
            return outcome
    result["native_published_memory_proof"] = memory_proof
    result["pending_publication_recovery_dispatch_ids"] = ambiguous
    result["publication_handoff_state"] = "REVIEW_REQUIRED_NO_DISPATCH" if result.get("qualified_article_count") else "NO_QUALIFIED_HANDOFF"
    root = turn.root
    root.mkdir(parents=True, exist_ok=True)
    (root / "native_desktop_result.json").write_bytes(canonical_bytes(result))
    return {k: result.get(k) for k in ("classification", "qualified_article_count", "derivative_intent_count",
        "exact_next_blocker", "article_path", "native_derivative_preview_path", "publication_handoff_state", "editorial_execution",
        "pending_publication_recovery_dispatch_ids")}


def operation(binding, **kwargs):
    command = kwargs.get("command", "advance")
    if command in {"status", "publication-status"}:
        result = _operation(binding, **kwargs)
    else:
        validate_binding(binding, read_or_prepare=command == "publication-prepare")
        store = _bound_store(binding, command)
        owner = "native-desktop-" + uuid4().hex
        from contextlib import nullcontext
        from live_contentops.native_finished_publication_v1 import newsroom_lease
        # Recording a completed Neo return cannot start editorial work or send a
        # public write. Do not strand a known public object behind another
        # window's lease. Keep this operation's lease and all native claim,
        # identity and content checks; begin/resume still take the newsroom lock.
        records_tool_return = command == "publication-tool-submit"
        prepares_editorial = command in {"advance", "newsroom", "standing", "scheduled", "next-candidate", "agy-review",
            "submit", "recover-sources", "media", "media-plan", "final-visual-review", "review", "handoff"}
        # Editorial work has its own operation lease and sends nothing publicly.
        # An unrelated scorecard/publication must not hold a timely article's preparation.
        with (newsroom_lease(store) if not (binding.get("owner_manual_validation") or records_tool_return
                                          or prepares_editorial)
              else nullcontext()):
            lease = store.acquire_lease("internal:native-editorial:" + binding["run_id"], owner, ttl_seconds=900)
            try:
                result = _operation(binding, operation_lease=lease, **kwargs)
            finally:
                store.release_lease(lease["lease_id"], owner, lease["fencing_token"])
    if (result.get("classification") == "NATIVE_NEXT_CANDIDATE_REQUIRED" and binding.get("volume_policy")
            and not binding.get("window_id") and not binding.get("automation_id")):
        from live_contentops.native_manual_candidate_v1 import manual_continuation_request
        turn = NativeDesktopTurn(ContentOpsDurableStore(binding["store_path"], auto_migrate=False),
            run_id=binding["run_id"], output_dir=binding["output_dir"],
            owner_manual_validation=binding.get("owner_manual_validation", False))
        from live_contentops.native_newsroom_volume_v1 import configure_volume_turn
        configure_volume_turn(turn, binding)
        result["next_command"] = {"command": "next-candidate", "candidate_id": result["candidate_id"],
            "binding_path": str(resolve_workspace_path(binding["output_dir"]) / "binding.json"),
            "response": manual_continuation_request(turn, binding)}
    if result.get("classification") == "NATIVE_DESKTOP_INPUT_REQUIRED":
        request = json.loads(resolve_workspace_path(result["request_path"]).read_bytes())
        if request["stage"] != result["stage"] or request["request_sha256"] != result["request_sha256"]:
            raise ValueError("EXACT_PENDING_NATIVE_REQUEST_REQUIRED")
        root = resolve_workspace_path(binding["output_dir"])
        binding_path = root / ("native_operation_binding.json" if binding.get("automation_id") else "binding.json")
        if request["stage"] == "sources":
            result["next_source_action"] = {"request_path": result["request_path"],
                "request_sha256": request["request_sha256"], "binding_path": str(binding_path),
                "source_requests": request["source_requests"], "instruction": request["instruction"],
                "after_admission": "recover-sources then advance same binding"}
        elif not request.get("requested_model"):
            result["next_command"] = {"command": "media-plan", "binding_path": str(binding_path)}
        else:
            from live_contentops.codex_desktop_newsroom_operator_v1 import native_role_call
            from live_contentops.native_desktop_editorial_v1 import native_role
            turn = NativeDesktopTurn(ContentOpsDurableStore(binding["store_path"], auto_migrate=False),
                run_id=binding["run_id"], output_dir=binding["output_dir"],
                owner_manual_validation=binding.get("owner_manual_validation", False))
            same_writer = None
            same_writer_configuration = None
            dated_social_review = (native_role(request["stage"]) == "final-visual"
                and request.get("governed_input", {}).get("distribution_recovery") is not None)
            if (native_role(request["stage"]) in {"write", "revise", "final-visual", "visual-edit"}
                    and not dated_social_review):
                prior = (turn._get("visual-edit", "response") if request["stage"] == "visual-edit-amend"
                    else turn._get("write", "response") or turn.visual_response())
                if prior:
                    same_writer_configuration = prior["invocation_observation"]
                    same_writer = same_writer_configuration["invocation_id"]
            result["next_native_call"] = native_role_call({**request, "request_path": result["request_path"]},
                binding, binding_path=binding_path, same_writer_invocation=same_writer,
                same_writer_configuration=same_writer_configuration)
            if result.get("parallel_requests"):
                result["next_native_calls"] = [native_role_call(r,binding,binding_path=binding_path)
                    for r in result.pop("parallel_requests")]
                result.pop("next_native_call",None)  # One dispatch list, no duplicate first-child intent.
                result["continuation_required"] = "Dispatch the bounded independent native filter batches, collect every actual return, submit each once, then advance this SAME binding. No partial final while remaining_unprocessed is nonzero and work is executable."
        from live_contentops.native_editorial_continuation_v1 import next_editorial_action
        result["coordinator_action"] = next_editorial_action(result)
    from live_contentops.native_newsroom_volume_v1 import bound_volume_policy, persist_native_day_measurement
    if ((bound_volume_policy(binding) or binding.get("owner_manual_live"))
            and kwargs.get("command", "advance") in {"advance", "newsroom", "standing", "scheduled"}
            and result.get("classification") != "NATIVE_DESKTOP_INPUT_REQUIRED"):
        # Exact role/source/media results are already durable. Rebuilding the
        # whole day's historical publication projection at every pending role
        # delayed the actual writer. Refresh it when this opportunity yields an
        # outcome; this does not change any approval or publication clock.
        persist_native_day_measurement(ContentOpsDurableStore(binding["store_path"], auto_migrate=False), binding)
    return result


def with_due_digest(result, rollout_path):
    """Expose due native work to the existing Publisher entry, without a timer."""
    from live_contentops.substack_daily_digest_v1 import production_digest_housekeeping
    rollout = json.loads(rollout_path.read_bytes())
    try:
        store = ContentOpsDurableStore(rollout["store_path"], auto_migrate=False)
        digest = production_digest_housekeeping(store)
    except (ValueError, OSError, KeyError, TypeError, LeaseConflictError) as exc:
        digest = {"state": "DIGEST_PREPARATION_FAILED", "cause": str(exc),
                  "public_write_performed": False}
    from live_contentops.vietnamese_gold_note_v1 import command as gold_note
    try:
        gold = gold_note(rollout, "gold-note")
    except (ValueError, OSError, KeyError, TypeError, LeaseConflictError) as exc:
        gold = {"state": "GOLD_NOTE_PREPARATION_FAILED", "cause": str(exc), "public_write_performed": False}
    return {**result, "daily_email_digest": digest, "vietnamese_gold_note": gold}


_DESK_SQLITE_MAGIC = b"SQLite format 3\x00"
_DESK_SQLITE_MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024  # 256 MiB
_DESK_SQLITE_SNAPSHOT_MARGIN_BYTES = 64 * 1024 * 1024  # 64 MiB headroom above observed db + -wal
_DESK_SQLITE_SNAPSHOT_RETRIES = 3
_DESK_SQLITE_RETRY_SLEEP_SECONDS = 0.05
_DESK_SQLITE_HASH_CHUNK_BYTES = 1024 * 1024


def _desk_sidecar_path(db_path: Path, suffix: str) -> Path:
    return db_path.with_name(db_path.name + suffix)


def _desk_snapshot_cap(
    store_path: str | Path,
    *,
    base_max_snapshot_bytes: int | None = None,
) -> int:
    """Size the private scratch snapshot cap for the observed source store + active -wal."""
    base_cap = (
        _DESK_SQLITE_MAX_SNAPSHOT_BYTES
        if base_max_snapshot_bytes is None
        else max(0, int(base_max_snapshot_bytes))
    )
    resolved = Path(store_path).resolve(strict=False)
    db_bytes = 0
    wal_bytes = 0
    try:
        db_st = resolved.stat()
        if stat.S_ISREG(db_st.st_mode) and db_st.st_size > 0:
            db_bytes = db_st.st_size
    except OSError:
        pass
    wal_path = _desk_sidecar_path(resolved, "-wal")
    try:
        wal_st = wal_path.stat()
        if stat.S_ISREG(wal_st.st_mode) and wal_st.st_size > 0:
            wal_bytes = wal_st.st_size
    except OSError:
        pass
    return max(base_cap, db_bytes + wal_bytes + _DESK_SQLITE_SNAPSHOT_MARGIN_BYTES)


@contextmanager
def _desk_read_transaction(conn: sqlite3.Connection):
    """Pin multi-table reads to one SQLite snapshot even on autocommit connections."""
    started = False
    if isinstance(conn, sqlite3.Connection) and not conn.in_transaction:
        conn.execute("BEGIN DEFERRED")
        started = True
    try:
        if started:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        yield conn
    finally:
        if started and conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass


def _read_desk_projection_tables(
    conn: sqlite3.Connection,
) -> tuple[
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
]:
    """Read all five desk projection tables inside one consistent read transaction."""
    with _desk_read_transaction(conn):
        rows = [dict(r) for r in conn.execute("SELECT * FROM outbox_messages ORDER BY rowid")]
        reviews = [dict(r) for r in conn.execute("SELECT * FROM review_records ORDER BY rowid")]
        dispatches = [dict(r) for r in conn.execute("SELECT * FROM platform_dispatches ORDER BY rowid")]
        reconciliations = [dict(r) for r in conn.execute("SELECT * FROM reconciliations ORDER BY rowid")]
        readiness = [dict(r) for r in conn.execute("SELECT * FROM destination_readiness ORDER BY rowid")]
    return rows, reviews, dispatches, reconciliations, readiness


def _desk_is_non_regular_or_reparse(entry: os.stat_result) -> bool:
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return (not stat.S_ISREG(entry.st_mode)) or bool(
        getattr(entry, "st_file_attributes", 0) & reparse_attr
    )


def _desk_validate_store_entry(store_path: str | Path, *, label: str = "database") -> None:
    raw_path = Path(store_path)
    try:
        entry = raw_path.lstat()
    except (FileNotFoundError, OSError, ValueError):
        return
    if _desk_is_non_regular_or_reparse(entry):
        raise sqlite3.OperationalError(
            f"SQLITE_HEADER_INVALID: non-regular {label} entry: {raw_path}"
        )


def _desk_is_hot_rollback_journal(journal_path: Path) -> tuple[bool, int, bool]:
    try:
        entry = journal_path.lstat()
    except (OSError, ValueError):
        return False, 0, False
    if _desk_is_non_regular_or_reparse(entry):
        return True, 0, True
    size = entry.st_size
    if size <= 0:
        return True, 0, False
    with journal_path.open("rb") as fh:
        head = fh.read(min(28, size))
    # SQLite PERSIST mode zeroes the first 28 bytes after clean commit; any non-zero
    # byte (or truncated <28 B non-empty journal) indicates an active hot rollback journal.
    is_zeroed_persist = size >= 28 and len(head) == 28 and head == (b"\x00" * 28)
    return True, size, not is_zeroed_persist


def _desk_inspect_sidecar_file(sidecar_path: Path) -> tuple[bool, int]:
    try:
        entry = sidecar_path.lstat()
    except (OSError, ValueError):
        return False, 0
    if _desk_is_non_regular_or_reparse(entry):
        raise sqlite3.OperationalError(
            f"SQLITE_HEADER_INVALID: non-regular sidecar entry: {sidecar_path}"
        )
    return True, entry.st_size


def _desk_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_DESK_SQLITE_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _desk_optional_wal_sha256(wal_path: Path) -> str | None:
    wal_exists, wal_bytes = _desk_inspect_sidecar_file(wal_path)
    if not wal_exists or wal_bytes <= 0:
        return None
    return _desk_file_sha256(wal_path)


def _desk_copy_file_with_sha256(src: Path, dst: Path) -> str:
    digest = hashlib.sha256()
    with src.open("rb") as rfh, dst.open("wb") as wfh:
        while chunk := rfh.read(_DESK_SQLITE_HASH_CHUNK_BYTES):
            digest.update(chunk)
            wfh.write(chunk)
    return digest.hexdigest()


def _desk_stat_sig(db_path: Path, wal_path: Path) -> tuple[int, int, tuple[int, int] | None]:
    db_st = db_path.stat()
    wal_exists, _ = _desk_inspect_sidecar_file(wal_path)
    if wal_exists:
        wal_st = wal_path.stat()
        wal_sig: tuple[int, int] | None = (wal_st.st_size, wal_st.st_mtime_ns)
    else:
        wal_sig = None
    return (db_st.st_size, db_st.st_mtime_ns, wal_sig)


def _desk_configure_readonly_connection(
    conn: sqlite3.Connection,
    *,
    busy_timeout_ms: int | None = None,
) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    if busy_timeout_ms is not None:
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")


def _open_desk_oversized_live_wal_ro(
    resolved: Path,
    *,
    db_bytes: int,
    wal_bytes: int,
    zero_write: bool = False,
) -> sqlite3.Connection:
    """Explicit opt-in non-zero-write live WAL reader for oversized active WAL stores."""
    if zero_write:
        raise sqlite3.OperationalError(
            f"SQLITE_ACTIVE_WAL_SNAPSHOT_LIMIT_EXCEEDED: {resolved} "
            f"(zero_write=True forbids live shared-memory WAL open)"
        )
    warnings.warn(
        f"LIVE_ACTIVE_WAL_SHARED_MEMORY_READ: opening oversized active WAL read-only "
        f"({resolved}, db={db_bytes} B, wal={wal_bytes} B)",
        RuntimeWarning,
        stacklevel=3,
    )
    uri = resolved.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None, cached_statements=0)
    try:
        _desk_configure_readonly_connection(conn, busy_timeout_ms=5000)
    except Exception:
        conn.close()
        raise
    return conn


def _acquire_desk_readonly_sqlite_fallback(
    store_path: str | Path,
    *,
    max_snapshot_bytes: int = _DESK_SQLITE_MAX_SNAPSHOT_BYTES,
    allow_oversized_live_wal: bool = False,
    snapshot_retries: int = _DESK_SQLITE_SNAPSHOT_RETRIES,
) -> tuple[sqlite3.Connection, tempfile.TemporaryDirectory[str] | None]:
    _desk_validate_store_entry(store_path)
    resolved = Path(store_path).resolve(strict=False)
    if not resolved.is_file():
        raise sqlite3.OperationalError(f"SQLITE_DATABASE_MISSING: {resolved}")

    db_bytes = resolved.stat().st_size
    if db_bytes == 0:
        is_wal = False
    else:
        with resolved.open("rb") as fh:
            hdr = fh.read(100)
        if len(hdr) < 100 or hdr[:16] != _DESK_SQLITE_MAGIC or hdr[18:20] not in (b"\x01\x01", b"\x02\x02"):
            raise sqlite3.OperationalError(f"SQLITE_HEADER_INVALID: {resolved}")
        is_wal = hdr[18:20] == b"\x02\x02"

    journal_path = _desk_sidecar_path(resolved, "-journal")
    _, journal_bytes, journal_is_hot = _desk_is_hot_rollback_journal(journal_path)
    if journal_is_hot:
        raise sqlite3.OperationalError(
            f"SQLITE_HOT_JOURNAL_ACTIVE (SQLITE_HOT_ROLLBACK_JOURNAL_PRESENT): "
            f"{journal_path} ({journal_bytes} bytes)"
        )

    wal_path = _desk_sidecar_path(resolved, "-wal")
    shm_path = _desk_sidecar_path(resolved, "-shm")
    _, wal_bytes = _desk_inspect_sidecar_file(wal_path)
    _desk_inspect_sidecar_file(shm_path)

    # Rollback (0101 / empty) or Clean WAL (0202 with wal_bytes == 0): open via
    # RFC-3986 URI ?mode=ro&immutable=1 for zero disk copy and zero sidecar creation.
    if (not is_wal) or wal_bytes == 0:
        pre_sig = _desk_stat_sig(resolved, wal_path)
        uri = resolved.as_uri() + "?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None, cached_statements=0)
        try:
            _desk_configure_readonly_connection(conn)
            post_sig = _desk_stat_sig(resolved, wal_path)
            _desk_inspect_sidecar_file(shm_path)
            _, post_journal_bytes, hot_after = _desk_is_hot_rollback_journal(journal_path)
        except Exception:
            conn.close()
            raise
        if not hot_after and post_sig == pre_sig:
            return conn, None
        conn.close()
        if hot_after:
            raise sqlite3.OperationalError(
                f"SQLITE_HOT_JOURNAL_ACTIVE (SQLITE_HOT_ROLLBACK_JOURNAL_PRESENT): "
                f"{journal_path} ({post_journal_bytes} bytes)"
            )
        db_bytes = resolved.stat().st_size
        _, wal_bytes = _desk_inspect_sidecar_file(wal_path)

    # Active WAL (or concurrent write race): snapshot (db, -wal) ONLY (never -shm)
    # into a private TemporaryDirectory with double-SHA-256 verification.
    attempts = max(1, int(snapshot_retries))
    if db_bytes + wal_bytes <= max(0, int(max_snapshot_bytes)):
        for attempt in range(attempts):
            _, j_bytes, hot_before = _desk_is_hot_rollback_journal(journal_path)
            if hot_before:
                raise sqlite3.OperationalError(
                    f"SQLITE_HOT_JOURNAL_ACTIVE (SQLITE_HOT_ROLLBACK_JOURNAL_PRESENT): "
                    f"{journal_path} ({j_bytes} bytes)"
                )
            _desk_inspect_sidecar_file(shm_path)
            td = tempfile.TemporaryDirectory(prefix="cc_desk_sqlite_ro_")
            try:
                pre_db_sha = _desk_file_sha256(resolved)
                pre_wal_sha = _desk_optional_wal_sha256(wal_path)
                snap_db = Path(td.name) / resolved.name
                copied_db_sha = _desk_copy_file_with_sha256(resolved, snap_db)
                wal_exists_now, wal_bytes_now = _desk_inspect_sidecar_file(wal_path)
                if wal_exists_now and wal_bytes_now > 0:
                    copied_wal_sha: str | None = _desk_copy_file_with_sha256(
                        wal_path, _desk_sidecar_path(snap_db, "-wal")
                    )
                else:
                    copied_wal_sha = None
                _, j_after_bytes, hot_after = _desk_is_hot_rollback_journal(journal_path)
                if hot_after:
                    td.cleanup()
                    raise sqlite3.OperationalError(
                        f"SQLITE_HOT_JOURNAL_ACTIVE (SQLITE_HOT_ROLLBACK_JOURNAL_PRESENT): "
                        f"{journal_path} ({j_after_bytes} bytes)"
                    )
                _desk_inspect_sidecar_file(shm_path)
                post_db_sha = _desk_file_sha256(resolved)
                post_wal_sha = _desk_optional_wal_sha256(wal_path)
            except sqlite3.OperationalError:
                td.cleanup()
                raise
            except FileNotFoundError:
                td.cleanup()
                if attempt + 1 < attempts:
                    time.sleep(_DESK_SQLITE_RETRY_SLEEP_SECONDS)
                    continue
                raise sqlite3.OperationalError(f"SQLITE_SNAPSHOT_CONCURRENT_MUTATION: {resolved}")
            except Exception:
                td.cleanup()
                raise

            if pre_db_sha == copied_db_sha == post_db_sha and pre_wal_sha == copied_wal_sha == post_wal_sha:
                conn = sqlite3.connect(str(snap_db), timeout=5.0, isolation_level=None, cached_statements=0)
                try:
                    _desk_configure_readonly_connection(conn)
                except Exception:
                    try:
                        conn.close()
                    finally:
                        td.cleanup()
                    raise
                return conn, td

            td.cleanup()
            if attempt + 1 < attempts:
                time.sleep(_DESK_SQLITE_RETRY_SLEEP_SECONDS)
        raise sqlite3.OperationalError(f"SQLITE_SNAPSHOT_CONCURRENT_MUTATION: {resolved}")

    if not allow_oversized_live_wal:
        raise sqlite3.OperationalError(
            f"SQLITE_ACTIVE_WAL_SNAPSHOT_LIMIT_EXCEEDED: {resolved} "
            f"({db_bytes + wal_bytes} B > max_snapshot_bytes={max_snapshot_bytes})"
        )

    return _open_desk_oversized_live_wal_ro(
        resolved,
        db_bytes=db_bytes,
        wal_bytes=wal_bytes,
        zero_write=False,
    ), None


@contextmanager
def _open_desk_readonly_sqlite_fallback(
    store_path: str | Path,
    *,
    max_snapshot_bytes: int = _DESK_SQLITE_MAX_SNAPSHOT_BYTES,
    allow_oversized_live_wal: bool = False,
    snapshot_retries: int = _DESK_SQLITE_SNAPSHOT_RETRIES,
):
    conn, td = _acquire_desk_readonly_sqlite_fallback(
        store_path,
        max_snapshot_bytes=max_snapshot_bytes,
        allow_oversized_live_wal=allow_oversized_live_wal,
        snapshot_retries=snapshot_retries,
    )
    try:
        with _desk_read_transaction(conn):
            yield conn
    finally:
        try:
            conn.close()
        finally:
            if td is not None:
                td.cleanup()


@contextmanager
def _open_desk_readonly_sqlite(
    store_path: str | Path,
    *,
    max_snapshot_bytes: int = _DESK_SQLITE_MAX_SNAPSHOT_BYTES,
    allow_oversized_live_wal: bool = False,
    snapshot_retries: int = _DESK_SQLITE_SNAPSHOT_RETRIES,
    use_shared_helper: bool = True,
):
    """Zero-write WAL/hot-journal-safe read-only SQLite opener for ``desk``.

    Delegates to ``live_contentops.sqlite_readonly_v1.open_readonly_sqlite`` when
    available (``B11 C39``) and otherwise runs the identical built-in stdlib fallback.
    Every yielded connection runs inside an explicit ``BEGIN DEFERRED`` read
    transaction so multi-table reads observe one consistent snapshot.
    """
    _desk_validate_store_entry(store_path)
    if use_shared_helper:
        try:
            from live_contentops.sqlite_readonly_v1 import open_readonly_sqlite as _shared_open
        except ImportError:
            _shared_open = None
        if _shared_open is not None:
            with _shared_open(
                store_path,
                row_factory=sqlite3.Row,
                max_snapshot_bytes=max_snapshot_bytes,
                allow_oversized_live_wal=allow_oversized_live_wal,
                snapshot_retries=snapshot_retries,
            ) as conn:
                with _desk_read_transaction(conn):
                    yield conn
            return
    with _open_desk_readonly_sqlite_fallback(
        store_path,
        max_snapshot_bytes=max_snapshot_bytes,
        allow_oversized_live_wal=allow_oversized_live_wal,
        snapshot_retries=snapshot_retries,
    ) as conn:
        yield conn


def _desk_canonical_store_key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(Path(path).resolve(strict=False))))


def _desk_same_sqlite_store(primary: str | Path, secondary: str | Path) -> bool:
    p1 = Path(primary)
    p2 = Path(secondary)
    try:
        if os.path.samefile(p1, p2):
            return True
    except OSError:
        pass
    return _desk_canonical_store_key(p1) == _desk_canonical_store_key(p2)


class _ReadOnlyDeskLearningStore:
    """Read-only learning store adapter backed by an already-open read-only SQLite snapshot."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @contextmanager
    def get_read_only_connection(self):
        # Keep the outer read-only snapshot connection and read transaction open across calls.
        yield self._conn

    def get_active_learning_policy(self) -> dict[str, object] | None:
        row = self._conn.execute(
            "SELECT * FROM learning_policy_versions WHERE status='ACTIVE'"
            " ORDER BY created_at_utc DESC, policy_version DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def list_performance_observations(
        self,
        *,
        dispatch_id: str | None = None,
        collection_status: str | None = None,
    ) -> list[dict[str, object]]:
        query = "SELECT * FROM performance_observations"
        clauses: list[str] = []
        params: list[object] = []
        if dispatch_id is not None:
            clauses.append("dispatch_id=?")
            params.append(dispatch_id)
        if collection_status is not None:
            clauses.append("collection_status=?")
            params.append(collection_status)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY scheduled_for_utc, observation_id"
        return [dict(r) for r in self._conn.execute(query, params).fetchall()]


def _desk_sqlite_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _desk_invoke_learning_context(conn: sqlite3.Connection, learning_context_fn):
    tables = _desk_sqlite_tables(conn)
    required = {"learning_policy_versions", "performance_observations", "outbox_messages"}
    if not required.issubset(tables):
        return learning_context_fn(None)
    return learning_context_fn(_ReadOnlyDeskLearningStore(conn))


def _desk_read_separate_learning_context(
    published_store_path: str | Path | None,
    learning_context_fn,
):
    if not published_store_path:
        return learning_context_fn(None)
    raw_path = Path(published_store_path)
    try:
        entry = raw_path.lstat()
    except FileNotFoundError:
        return learning_context_fn(None)
    if _desk_is_non_regular_or_reparse(entry):
        raise sqlite3.OperationalError(
            f"SQLITE_HEADER_INVALID: non-regular published memory store: {raw_path}"
        )
    sec_cap = _desk_snapshot_cap(raw_path)
    with _open_desk_readonly_sqlite(
        raw_path,
        max_snapshot_bytes=sec_cap,
        allow_oversized_live_wal=False,
    ) as sec_conn:
        return _desk_invoke_learning_context(sec_conn, learning_context_fn)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("newsroom", "standing", "release-finished", "follow-up", "editorial-revision", "refresh", "desk", "news-export", "news-read", "advance", "next-candidate", "submit", "agy-review", "status", "scheduled", "review", "handoff", "media", "media-plan", "final-visual-review", "recover-sources", "relocate-workspace", "edition",
        "digest", "digest-resume", "digest-tool-begin", "digest-tool-submit",
        "gold-note", "gold-note-refresh", "gold-note-submit", "gold-note-accept", "gold-note-status",
        "publication-prepare", "publication-status", "publication-resume", "publication-reader-derivative", "publication-tool-begin", "publication-tool-submit",
        "publication-linkedin-absence", "publication-linkedin-personal", "publication-linkedin-company",
        "publication-repost-after-removal", "quota-stop",
        "window-result", "window-notice-begin", "window-notice-record", "window-close", "window-blocked", "window-blocked-begin", "window-blocked-record",
        "task-result", "task-notice-begin", "task-notice-record", "task-blocked", "task-blocked-begin", "task-blocked-record",
        "audience-status", "audience-observe", "audience-tool-begin", "audience-tool-submit", "audience-evaluate", "audience-feedback", "audience-follow-up"))
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--operation-id")
    parser.add_argument("--article-id", help="Exact retained News article identity; never a path")
    parser.add_argument("--asset-id", help="Exact asset belonging to that retained News article")
    parser.add_argument("--request", help="Owner's ordinary-language editorial question; metadata only")
    parser.add_argument("--request-file", type=Path, help="UTF-8 ordinary-language request")
    parser.add_argument("--report-only", action="store_true", help="Explicit Main/research trigger: no new X intake or fabricated filter work")
    parser.add_argument("--preview-event-id", help="Exact retained preparation event; EVENT_PREVIEW background sources only")
    parser.add_argument("--live", action="store_true", help="Explicit authorized owner-manual run in the existing production store; requires --rollout")
    parser.add_argument("--binding", type=Path)
    parser.add_argument("--rollout", type=Path)
    parser.add_argument("--automation-id")
    parser.add_argument("--continue-after", help="Exact completed scheduled run before deliberately requesting its next bounded slot")
    parser.add_argument("--candidate-id", help="Exact next untouched admission in the SAME manual operation")
    parser.add_argument("--native-invocation-id", help="Actual active Desktop conversation/turn identity")
    parser.add_argument("--request-sha256", help="Exact persisted native Neo request")
    parser.add_argument("--observation-id", help="Existing due canonical performance observation identity")
    parser.add_argument("--evaluation-id", help="Stable bounded learning evaluation identity")
    parser.add_argument("--response", type=Path)
    parser.add_argument("--stage", help="select/write/revise or exact pending filter-<batch sha256>")
    parser.add_argument("--note-date", type=date.fromisoformat, help="Exact gold-note date from its request (GMT+7)")
    parser.add_argument("--source-review-id", action="append", default=[])
    parser.add_argument("--workspace-root", type=Path, help="Explicit stable destination for authorized manual-workspace relocation")
    parser.add_argument("--editorial-agent", choices=("codex", "claude"),
                        help="CC-300: who runs a NEW operation's editorial stages (default codex); fixed for its life")
    args = parser.parse_args(argv)
    if args.command.startswith("gold-note"):
        if not args.rollout:
            parser.error("gold-note requires the applied --rollout")
        if args.command in {"gold-note-submit", "gold-note-accept"} and not args.response:
            parser.error(args.command + " requires --response")
        from live_contentops.vietnamese_gold_note_v1 import command as gold_note
        try:
            result = gold_note(json.loads(args.rollout.read_bytes()), args.command, day=args.note_date,
                response=json.loads(args.response.read_bytes()) if args.response else None)
        except (ValueError, OSError, KeyError, TypeError, LeaseConflictError) as exc:
            print(json.dumps({"state": "GOLD_NOTE_ACTION_FAILED", "cause": str(exc), "public_write_performed": False}))
            return 2
        print(json.dumps(result, ensure_ascii=True))
        return 0
    if args.command.startswith("digest"):
        if not args.rollout:
            parser.error("digest requires the applied --rollout")
        from live_contentops.substack_daily_digest_v1 import prepare_daily_digest, continue_daily_digest
        from live_contentops.native_desktop_publication_v1 import live_publication_policy
        from live_contentops.published_content_v1 import DEFAULT_FEED, PRODUCTION_STORE
        try:
            rollout = json.loads(args.rollout.read_bytes())
            live_publication_policy(rollout)
            if Path(rollout["store_path"]).resolve() != PRODUCTION_STORE.resolve():
                raise ValueError("EXACT_PRODUCTION_DIGEST_STORE_REQUIRED")
            store = ContentOpsDurableStore(rollout["store_path"], auto_migrate=False)
            result = prepare_daily_digest(store, DEFAULT_FEED)
            if args.command != "digest" and result.get("packet"):
                if not args.native_invocation_id:
                    raise ValueError("ACTIVE_NATIVE_INVOCATION_REQUIRED")
                packet = result["packet"]
                result = continue_daily_digest(store, packet,
                    output_dir=Path(rollout["editorial_output_root"]) / "owner-manual" / packet["digest_id"] / "native-tools",
                    invocation_id=args.native_invocation_id, rollout=rollout,
                    command={"digest-resume": "resume", "digest-tool-begin": "begin", "digest-tool-submit": "submit"}[args.command],
                    request_hash=args.request_sha256,
                    response=json.loads(args.response.read_bytes()) if args.response else None)
        except (ValueError, OSError, KeyError, TypeError, LeaseConflictError) as exc:
            print(json.dumps({"classification": "DAILY_DIGEST_FAILED", "cause": str(exc)}))
            return 2
        print(json.dumps(result, ensure_ascii=True))
        return 0
    if args.command == "next-candidate" and (not args.binding or not args.candidate_id or not args.response):
        parser.error("next-candidate requires --binding, --candidate-id and exact --response preconditions")
    if args.command == "next-candidate" and args.continue_after:
        parser.error("next-candidate uses the same manual binding; --continue-after is scheduled-only")
    if args.candidate_id and args.command != "next-candidate":
        parser.error("--candidate-id is only valid for next-candidate")
    if args.live and (args.command != "newsroom" or not args.rollout):
        parser.error("--live requires newsroom and the applied --rollout")
    if args.command in {"window-result", "window-notice-begin", "window-notice-record", "window-close", "window-blocked", "window-blocked-begin", "window-blocked-record",
            "task-result", "task-notice-begin", "task-notice-record", "task-blocked", "task-blocked-begin", "task-blocked-record"}:
        standalone = args.command.startswith("task-")
        if not args.binding or (not standalone and not args.rollout) or (args.command not in {"window-notice-begin","task-notice-begin"} and not args.response):
            parser.error("window reporting requires --binding, --rollout and --response except for notice-begin")
        from live_contentops.native_desktop_schedule_binding_v1 import prepare_window_result, window_notice_delivery, close_expired_window, window_blocked_notice, prepare_standalone_result
        try:
            binding = json.loads(args.binding.read_bytes())
            rollout = json.loads(args.rollout.read_bytes()) if args.rollout else None
            if not standalone and (binding["store_path"] != rollout["store_path"] or binding.get("owner_manual_validation")):
                raise ValueError("EXACT_SCHEDULED_REPORTING_STORE_REQUIRED")
            store = ContentOpsDurableStore(binding["store_path"], auto_migrate=False)
            response = json.loads(args.response.read_bytes()) if args.response else None
            if args.command == "task-result":
                result = prepare_standalone_result(store,binding,response)
            elif args.command.startswith(("window-blocked","task-blocked")):
                result = window_blocked_notice(store,binding,response,begin=args.command.endswith("-begin"),record=args.command.endswith("-record"))
            elif args.command == "window-close":
                result = close_expired_window(store,rollout,binding,response)
            else:
                result = (prepare_window_result(store, rollout, binding, response) if args.command == "window-result"
                    else window_notice_delivery(store, binding, response=response, begin=args.command.endswith("-begin")))
        except (ValueError, OSError, KeyError, TypeError, LeaseConflictError) as exc:
            print(json.dumps({"classification":"WINDOW_REPORTING_FAILED", "error":str(exc)}))
            return 2
        print(json.dumps(result))
        return 0
    if args.command in {"news-export", "news-read"}:
        # The shared operator CLI exposes many paths for other owner operations.
        # None is accepted by this read seam, including its trusted profile override.
        allowed = {"command", "article_id", "asset_id"}
        defaults = parser.parse_args([args.command])
        if any(getattr(args, key) != getattr(defaults, key) for key in vars(args) if key not in allowed):
            parser.error("News uses its fixed configured edition; path/profile/operation overrides are unsupported")
        from live_contentops.retained_news_read_v1 import export_selected_news, local_owner_read, ARTIFACT_PATH
        if args.command == "news-export":
            if args.article_id or args.asset_id:
                parser.error("news-export uses the configured selected edition")
            result = export_selected_news()
            renderer = Path(__file__).resolve().parents[1] / "ui/contentops_v5/scripts/render-report-workspace.mjs"
            subprocess.run(["node", str(renderer), str(ARTIFACT_PATH), str(ARTIFACT_PATH.parent / "reader.html"),
                            "--retained-news"], check=True)
        else:
            if not args.article_id:
                parser.error("news-read requires --article-id")
            result = local_owner_read(args.article_id, asset_id=args.asset_id)
            if isinstance(result.get("body"), bytes):
                import base64
                result["body"] = {"content_base64": base64.b64encode(result["body"]).decode("ascii")}
        print(json.dumps(result, ensure_ascii=True))
        return 0 if result.get("status", 200) == 200 else 2
    if args.command == "editorial-revision":
        if not args.response or not args.operation_id:
            parser.error("editorial-revision requires exact prior article/reason in --response and stable --operation-id")
        from live_contentops.contentops_editorial_desk_v1 import record_story_editorial_revision
        profile = json.loads(args.profile.read_bytes())
        prior = json.loads(args.response.read_bytes())
        review = record_story_editorial_revision(ContentOpsDurableStore(profile["store_path"], auto_migrate=False),
            **prior, review_operation_id=args.operation_id)
        result = continue_owner_story(profile, source_review_id=review["review_id"], operation_id=args.operation_id,
            request=("Revise this exact retained article under CONTENTOPS_V1_EDITORIAL_MEDIA_AND_DATA_RELEASE_STANDARD_V1. "
                     "The financial facts and source dates are unchanged; this is an editorial/media revision, not fresh news. "
                     "Preserve prior identity/history, attribution, report-only uncertainty and the existing update chain. " + prior["reason"]))
        print(json.dumps(result, ensure_ascii=True))
        return 0
    if args.command == "follow-up":
        if len(args.source_review_id) != 1:
            parser.error("follow-up requires one exact --source-review-id")
        profile = json.loads(args.profile.read_bytes())
        result = continue_owner_story(profile, source_review_id=args.source_review_id[0],
            operation_id=args.operation_id, request=args.request_file.read_text(encoding="utf-8") if args.request_file else args.request)
        print(json.dumps(result, ensure_ascii=True))
        return 0
    if args.command.startswith("audience-"):
        from live_contentops.native_newsroom_learning_v1 import learning_context, NativeAudienceObservation, evaluate_native_learning, feedback_judgment
        profile = json.loads(args.profile.read_bytes())
        store = ContentOpsDurableStore(profile["published_memory_store"], auto_migrate=False)
        try:
            if args.command == "audience-follow-up":
                from live_contentops.native_newsroom_learning_v1 import retain_selection_follow_up
                if not args.operation_id or not args.response:
                    raise ValueError("EXACT_OPERATION_AND_NATIVE_FOLLOW_UP_RETURN_REQUIRED")
                result = retain_selection_follow_up(ContentOpsDurableStore(profile["store_path"], auto_migrate=False),
                    run_id=args.operation_id, response=json.loads(args.response.read_bytes()))
            elif args.command == "audience-status":
                result = {**learning_context(store), "due_observations": [o for o in store.list_performance_observations()
                    if o["collection_status"] == "SCHEDULED" and o["scheduled_for_utc"] <= datetime.now(timezone.utc).isoformat()],
                    "next_operation":"audience-observe --observation-id <one-exact-due-id> --native-invocation-id <actual-turn-id>"}
            elif args.command == "audience-feedback":
                result=feedback_judgment(store,observation_id=args.observation_id,
                    output_dir=Path(profile["editorial_output_root"])/"audience-feedback"/str(args.observation_id),
                    response=json.loads(args.response.read_bytes()) if args.response else None)
            elif args.command == "audience-evaluate":
                if not args.evaluation_id:
                    raise ValueError("STABLE_NATIVE_EVALUATION_ID_REQUIRED")
                result = evaluate_native_learning(store, evaluation_id=args.evaluation_id)
            else:
                if not args.observation_id or not args.native_invocation_id:
                    raise ValueError("EXACT_OBSERVATION_AND_NATIVE_INVOCATION_REQUIRED")
                observer = NativeAudienceObservation(store, output_dir=Path(profile["editorial_output_root"])/"audience-observations",
                    invocation_id=args.native_invocation_id)
                result = observer.advance(args.observation_id) if args.command == "audience-observe" else observer.tool(
                    "begin" if args.command == "audience-tool-begin" else "submit", observation_id=args.observation_id,
                    request_hash=args.request_sha256, response=json.loads(args.response.read_bytes()) if args.response else None)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            print(json.dumps({"classification":"NATIVE_AUDIENCE_BLOCKED","blocker":str(exc)}))
            return 2
        print(json.dumps(result, ensure_ascii=True))
        return 0
    if args.command == "edition":
        from live_contentops.contentops_editorial_desk_v1 import record_owner_edition
        if not args.response:
            parser.error("edition requires the owner's bounded edition grouping")
        profile = json.loads(args.profile.read_bytes())
        print(json.dumps(record_owner_edition(ContentOpsDurableStore(profile["store_path"]), **json.loads(args.response.read_bytes()))))
        return 0
    if args.command == "relocate-workspace":
        from live_contentops.native_desktop_workspace_v1 import relocate_owner_workspace
        if not args.workspace_root:
            parser.error("relocate-workspace requires --workspace-root")
        value = relocate_owner_workspace(args.profile, args.workspace_root)
        print(json.dumps({"classification": "MANUAL_WORKSPACE_RELOCATED", "operating_store": value["one_operating_store"],
            "manifest_sha256": value["manifest_sha256"], "historical_artifact_count": len(value["artifact_bytes"]), "production_migration": False}))
        return 0
    if args.command == "refresh":
        from live_contentops.contentops_source_research_v1 import RetainedSourceResearch
        from live_contentops.contentops_editorial_desk_v1 import record_story_source_review
        if not args.response:
            parser.error("refresh requires exact public source comparison inputs")
        profile = json.loads(args.profile.read_bytes())
        pointer = json.loads(Path(profile["feed_pointer_path"]).read_bytes())
        research = RetainedSourceResearch(pointer["research_root"], editions_root=profile.get("research_editions_root"))
        store = ContentOpsDurableStore(profile["store_path"])
        result = record_story_source_review(store, research=research, **json.loads(args.response.read_bytes()))
        print(json.dumps(result, ensure_ascii=True))
        return 0
    if args.command == "desk":
        from live_contentops.capital_chronicle_report_editorial_workspace_v1 import report_workspace_projection
        from live_contentops.native_newsroom_learning_v1 import learning_context
        profile = json.loads(args.profile.read_bytes())
        # Read-only projection; no migrations, background owner or production binding.
        primary_store_path = profile["store_path"]
        published_store_path = profile.get("published_memory_store")
        if published_store_path:
            _desk_validate_store_entry(published_store_path, label="published memory store")
        snapshot_cap = _desk_snapshot_cap(primary_store_path)
        same_store = bool(published_store_path) and _desk_same_sqlite_store(
            primary_store_path, published_store_path
        )
        with _open_desk_readonly_sqlite(
            primary_store_path,
            max_snapshot_bytes=snapshot_cap,
            allow_oversized_live_wal=False,
        ) as conn:
            rows, reviews, dispatches, reconciliations, readiness = _read_desk_projection_tables(conn)
            current_learning = (
                _desk_invoke_learning_context(conn, learning_context)
                if same_store
                else None
            )
        if not same_store:
            current_learning = _desk_read_separate_learning_context(
                published_store_path, learning_context
            )
        projection = report_workspace_projection(rows, review_records=reviews, dispatches=dispatches,
            reconciliations=reconciliations, readiness=readiness)
        projection["audience_learning"]["current"] = current_learning
        root = Path(profile["editorial_output_root"]) / "desk"
        root.mkdir(parents=True, exist_ok=True)
        (root / "workspace.json").write_bytes(canonical_bytes(projection))
        renderer = Path(__file__).resolve().parents[1] / "ui/contentops_v5/scripts/render-report-workspace.mjs"
        subprocess.run(["node", str(renderer), str(root / "workspace.json"), str(root / "index.html"), "--owner-review"], check=True)
        print(json.dumps({"review_entry": str(root / "index.html"), "mode": "OFFLINE_READ_ONLY_OWNER_REVIEW",
                          "reopen": "Open the same HTML file in a browser; no preview server is required.",
                          "publication_authority": False}, ensure_ascii=True))
        return 0
    if args.command == "release-finished":
        if not args.binding or not args.rollout:
            parser.error("release-finished requires --binding and --rollout")
        from live_contentops.native_finished_publication_v1 import release_finished_piece
        try:
            result = release_finished_piece(args.binding, json.loads(args.rollout.read_bytes()))
        except (ValueError, OSError, KeyError, TypeError, LeaseConflictError) as exc:
            print(json.dumps({"classification": "FINISHED_PIECE_BLOCKED", "blocker": str(exc)}))
            return 2
        print(json.dumps(result, ensure_ascii=True))
        return 0
    if args.command in {"newsroom", "standing"}:
        try:
            request = args.request_file.read_text(encoding="utf-8") if args.request_file else args.request
            if args.command == "standing":
                if not args.rollout:
                    parser.error("standing requires --rollout")
                from functools import partial
                from live_contentops.native_finished_publication_v1 import standing_binding
                path, binding = standing_binding(json.loads(args.profile.read_bytes()),
                    json.loads(args.rollout.read_bytes()), operation_id=args.operation_id,
                    request=request, resolver=partial(resolve_owner_operation, editorial_agent=args.editorial_agent),
                    report_only=args.report_only)
            else:
                path, binding = resolve_owner_operation(json.loads(args.profile.read_bytes()),
                    operation_id=args.operation_id, request=request, report_only=args.report_only, source_review_ids=args.source_review_id,
                    live_rollout=json.loads(args.rollout.read_bytes()) if args.live else None,
                    preview_event_id=args.preview_event_id, editorial_agent=args.editorial_agent)
            result = operation(binding, report_only=args.report_only)
            if args.live or args.command == "standing":
                result = with_due_digest(result, args.rollout)
            print(json.dumps({**result, "binding_path": str(path),
                "agent_instruction": "Continue assigned native roles, existing source tools, review and previews in this same opportunity. "
                    + ("Use the sole reviewed publication coordinator under the applied live rollout; verify exact objects and never retry UNKNOWN_WRITE."
                       if args.live or args.command == "standing" else "Prepare only; no dispatch.")}, ensure_ascii=True))
            return 0
        except (ValueError, OSError, KeyError, TypeError, LeaseConflictError) as exc:
            print(json.dumps({"classification": "NATIVE_DESKTOP_BLOCKED", "blocker": str(exc)}))
            return 2
    if args.command == "submit" and (not args.response or not args.stage):
        parser.error("submit requires --response and --stage")
    if args.command == "review" and not args.response:
        parser.error("review requires --response with article_identity/decision/rationale/expected_review_id")
    if args.command == "quota-stop" and not args.response:
        parser.error("quota-stop requires the actual scoped observation --response")
    if args.command == "scheduled":
        if not args.rollout or not args.automation_id:
            parser.error("scheduled requires --rollout and --automation-id")
        from live_contentops.native_desktop_schedule_binding_v1 import scheduled_binding
        try:
            result = scheduled_binding(json.loads(args.rollout.read_bytes()), args.automation_id,
                                       continue_after=args.continue_after)
            result = with_due_digest(result, args.rollout)
        except (ValueError, OSError, KeyError, TypeError, LeaseConflictError) as exc:
            print(json.dumps({"classification": "NATIVE_DESKTOP_BLOCKED", "blocker": str(exc)}))
            return 2
        print(json.dumps(result))
        return 0
    if not args.binding:
        parser.error("--binding is required")
    try:
        binding = json.loads(args.binding.read_bytes())
        result = operation(binding, command=args.command, stage=args.stage,
                           response=json.loads(args.response.read_bytes()) if args.response else None,
                           rollout=json.loads(args.rollout.read_bytes()) if args.rollout else None,
                           native_invocation_id=args.native_invocation_id, request_hash=args.request_sha256,
                           candidate_id=args.candidate_id, report_only=args.report_only)
        if args.command == "publication-resume" and args.rollout:
            result = with_due_digest(result, args.rollout)
    except (ValueError, OSError, KeyError, TypeError, LeaseConflictError) as exc:
        print(json.dumps({"classification": "NATIVE_DESKTOP_BLOCKED", "blocker": str(exc),
            "run_id":locals().get("binding", {}).get("run_id"), "binding_path":str(args.binding),
            "command":args.command}, ensure_ascii=True))
        return 2
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
