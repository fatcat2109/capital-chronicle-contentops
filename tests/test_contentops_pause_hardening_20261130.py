"""Ops Product, 30 Nov 2026: the posting pause hardened before the 14 Dec 17:00Z resume.

One test (or more) per fix from the three T3 reviews (R1, R3, R4B). Hermetic: tmp_path stores,
fake transports and fake CDP only; no live control file, store, task, browser or network.
"""
from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from live_contentops import cc711_xfeed_neo_keepalive_v1 as keepalive
from live_contentops import llm_operator_control_v1 as llm_control
from live_contentops import neo_destination_handoff_v1 as handoff
from live_contentops import substack_daily_digest_v1 as digest
from live_contentops.daily_digest_neo_v1 import (
    DEFAULT_EMAIL_STATS_POLL_TIMEOUT_SECONDS,
    render_digest_task_xml,
)
from live_contentops.destination_transport_registry_v1 import (
    REGISTRY_VERSION,
    barred_browser_destinations,
    registration_for_destination,
)
from live_contentops.durable_operational_store_v1 import ContentOpsDurableStore
from live_contentops.publication_coordinator_v1 import (
    DEFINITE_NO_WRITE,
    DISPATCH_CONFIRMED,
    NATIVE_NEO_PENDING,
    RECONCILED_ABSENT_SAFE_TO_RETRY,
    ROUTE_SUSPENDED_HELD,
    UNKNOWN_WRITE,
    DurablePublicationCoordinator,
)
from scripts import reconcile_preunpause_outbox_v1 as reconciler
from scripts import run_cc711_keepalive as keepalive_cli
from scripts import run_daily_digest_1900 as route
from test_contentops_p5_digest_cutoff_v1 import _register_definite_no_write, _sealed_row, _write_feed
from test_cc785_cdp_9222_starved_probe_fix_v1 import StarvedDiscoveryCDP
from test_cc855_daily_digest_1900_claude_sunset_v1 import _FakeDigestNeoClient, _setup_isolated_env
from test_preunpause_substack_backlog_guard_v1 import (
    _RecordingTransport,
    _seed_plan_analysis_page,
    _set_autonomous_mode,
)
from test_substack_daily_digest_v1 import confirm
from test_x_list_feed_cc785 import LOGIN_URL, Harness


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


@pytest.fixture(autouse=True)
def _no_media_contract_for_synthetic_rows(monkeypatch):
    from live_contentops import publication_image_contract_v1

    monkeypatch.setattr(publication_image_contract_v1, "validate_write", lambda *a, **k: None)


# ---------------------------------------------------------------------------
# R1 P1-1: the digest never emails a piece older than 48 hours before its cutoff
# ---------------------------------------------------------------------------


def _feed_row(cid: str, title: str, published: str) -> dict:
    return _sealed_row(content_id=cid, title=title, published_at_utc=published,
                       url=f"https://capitalchronicle.substack.com/p/{cid.split(':')[1]}")


def test_r1_p1_1_first_digest_after_the_pause_skips_the_21_and_22_nov_articles(tmp_path):
    store = ContentOpsDurableStore(tmp_path / "digest.sqlite3")
    rows = [_feed_row("substack:19", "Gold before the minutes", "2026-11-19T09:00:00Z")]
    feed = _write_feed(tmp_path / "published.jsonl", rows)
    last = digest.prepare_daily_digest(store, feed, now=_utc("2026-11-19T12:15:00Z"))["packet"]
    confirm(store, last, object_id="19", email=False)  # the last digest before the pause

    rows += [
        _feed_row("substack:21", "What waiting to enter cost in our historical test", "2026-11-21T03:53:00Z"),
        _feed_row("substack:22", "Weekend Market Wrap, November 22, 2026", "2026-11-22T13:38:00Z"),
        _feed_row("substack:1214", "Yen before the BoJ", "2026-12-14T03:00:00Z"),
        _feed_row("substack:1215", "Dollar after the payrolls", "2026-12-15T09:00:00Z"),
    ]
    _write_feed(feed, rows)
    resumed = digest.prepare_daily_digest(store, feed, now=_utc("2026-12-15T12:15:00Z"))
    ids = [a["content_id"] for a in resumed["packet"]["articles"]]
    # 14 Dec 03:00Z is inside 48 hours of the 15 Dec 12:00Z cutoff; 21 and 22 Nov are not.
    assert ids == ["substack:1214", "substack:1215"]
    assert digest.FEED_LOOKBACK_CAP.total_seconds() == 48 * 3600


def test_r1_p1_1_cap_leaves_a_refused_digests_held_titles_alone(tmp_path):
    store = ContentOpsDurableStore(tmp_path / "digest.sqlite3")
    rows = [_feed_row("substack:19", "Gold before the minutes", "2026-11-19T09:00:00Z")]
    feed = _write_feed(tmp_path / "published.jsonl", rows)
    first = digest.prepare_daily_digest(store, feed, now=_utc("2026-11-19T12:15:00Z"))["packet"]
    confirm(store, first, object_id="19", email=False)
    rows.append(_feed_row("substack:20", "Oil after the stocks report", "2026-11-20T09:00:00Z"))
    _write_feed(feed, rows)
    refused = digest.prepare_daily_digest(store, feed, now=_utc("2026-11-20T12:15:00Z"))["packet"]
    _register_definite_no_write(store, refused)  # CC-548: its articles were never sent
    rows.append(_feed_row("substack:1215", "Dollar after the payrolls", "2026-12-15T09:00:00Z"))
    _write_feed(feed, rows)
    later = digest.prepare_daily_digest(store, feed, now=_utc("2026-12-15T12:15:00Z"))["packet"]
    assert [a["content_id"] for a in later["articles"]] == ["substack:20", "substack:1215"]


# ---------------------------------------------------------------------------
# R1 P2-1: the 19:00 route refuses to run while Jim's pause holds
# ---------------------------------------------------------------------------


def _pause(control: Path, name: str = "pause-20261123") -> Path:
    folder = control / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_text(json.dumps({"resume_at_utc": "2026-12-14T17:00:00Z"}), encoding="utf-8")
    return folder


def test_r1_p2_1_pause_blockers_follow_the_claude_task_rule(tmp_path):
    control = tmp_path / "control"
    control.mkdir()
    stop = tmp_path / "digest-1900.stop"
    assert route.pause_blockers(control_root=control, stop_path=stop) == []
    folder = _pause(control)
    assert route.pause_blockers(control_root=control, stop_path=stop) == ["JIM_PAUSE_NOT_RESTORED:pause-20261123"]
    stop.write_text("held\n", encoding="utf-8")
    assert route.pause_blockers(control_root=control, stop_path=stop) == [
        "JIM_PAUSE_NOT_RESTORED:pause-20261123", "STOP_SENTINEL_ACTIVE"]
    (folder / "restored.json").write_text("{}", encoding="utf-8")
    stop.unlink()
    assert route.pause_blockers(control_root=control, stop_path=stop) == []
    # A test never reads the live control folder or the live stop file.
    assert route.pause_blockers(control_root=route.LIVE_CONTROL_ROOT, stop_path=route.DEFAULT_STOP_PATH) == []


def test_r1_p2_1_paused_route_does_nothing_until_restored_json_exists(tmp_path, monkeypatch):
    store, store_path, _, output_root, rollout_path = _setup_isolated_env(tmp_path, monkeypatch)
    control = Path(llm_control.RUNTIME_CONTROL_ROOT)
    folder = _pause(control)
    lock_path, stop_path = tmp_path / "digest.lock", tmp_path / "digest.stop"
    at = _utc("2026-12-05T12:15:00Z")

    class _NeverCalled:
        def __getattr__(self, name):
            pytest.fail("the browser is never contacted while the pause holds: " + name)

    held = route.run_digest_1900(rollout_path, now=at, lock_path=lock_path, stop_path=stop_path,
                                 endpoint_client=_NeverCalled(), stored_only_readback=True)
    assert held["route_state"] == "JIM_PAUSE_NOT_RESTORED"
    assert held["blockers"] == ["JIM_PAUSE_NOT_RESTORED:pause-20261123"]
    assert held["public_write_performed"] is False
    assert not lock_path.exists() and not (output_root / "owner-manual").exists()
    assert digest.packets(store) == []

    pre = route.preflight(rollout_path, now=at, stop_path=stop_path)
    assert pre["route_state"] == "BLOCKED" and "JIM_PAUSE_NOT_RESTORED:pause-20261123" in pre["blockers"]
    resumed = route.resume(rollout_path, "label", now=at, stop_path=stop_path)
    assert resumed["route_state"] == "BLOCKED" and resumed["public_write_performed"] is False
    assert digest.packets(store) == []  # the owner froze nothing

    # The stop file alone also holds preflight and resume.
    (folder / "restored.json").write_text("{}", encoding="utf-8")
    stop_path.write_text("held\n", encoding="utf-8")
    assert route.preflight(rollout_path, now=at, stop_path=stop_path)["blockers"] == ["STOP_SENTINEL_ACTIVE"]
    assert route.resume(rollout_path, "label", now=at, stop_path=stop_path)["blockers"] == ["STOP_SENTINEL_ACTIVE"]
    stop_path.unlink()

    # Restored: the same route runs and confirms the digest.
    client = _FakeDigestNeoClient(email_initially_checked=False, email_recipients=5)
    done = route.run_digest_1900(rollout_path, now=at, lock_path=lock_path, stop_path=stop_path,
                                 endpoint_client=client, stored_only_readback=True)
    assert done["route_state"] == "CONFIRMED" and client.publish_clicks == 1


def test_r1_p2_1_pause_appearing_during_pass_1_holds_the_catch_up_pass(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    control = Path(llm_control.RUNTIME_CONTROL_ROOT)
    _pause(control, "pause-later")
    pre = route.preflight(tmp_path / "native_desktop_rollout_v1.json", now=_utc("2026-12-05T12:15:01Z"),
                          stop_path=tmp_path / "digest.stop")
    assert pre["route_state"] == "BLOCKED" and pre["blockers"] == ["JIM_PAUSE_NOT_RESTORED:pause-later"]


# ---------------------------------------------------------------------------
# R1 P2-2: the routes file holds every API transport too
# ---------------------------------------------------------------------------


class _ApiTransport:
    def __init__(self):
        self.publish_calls = []
        self.readback_calls = []

    def publish(self, *, destination, intent, authorization_context):
        self.publish_calls.append(destination)
        return {"status": "SUCCESS", "id": f"{destination}-1", "public_url": f"https://example.test/{destination}/1"}

    def readback(self, *, destination, public_object_id, public_object_url, intent):
        self.readback_calls.append(destination)
        return {"status": "SUCCESS", "verified": True, "public_object_id": public_object_id,
                "public_object_url": public_object_url}


def _api_plan(destination: str) -> dict:
    registration = registration_for_destination(destination)
    payload = f"exact payload for {destination} https://capitalchronicle.substack.com/p/test"
    from hashlib import sha256
    return {
        "schema_version": "contentops.publication_plan.v1",
        "plan_hash": sha256(("pause-plan:" + destination).encode()).hexdigest(),
        "story_identity": "story-1", "article_identity": "article-1", "package_identity": "package-1",
        "publication_window": {"window_identity": "window-1"},
        "transport_registry_version": REGISTRY_VERSION,
        "policy_mode_version": "AUTONOMOUS_DEFAULT:test.v1",
        "destinations": [{
            "destination": destination, "platform": registration.platform, "surface": registration.surface,
            "transport_type": registration.transport_type, "transport_registry_version": REGISTRY_VERSION,
            "payload": payload, "payload_hash": sha256(payload.encode()).hexdigest(),
            "canonical_url": "https://capitalchronicle.substack.com/p/test",
            "canonical_url_dependency": registration.canonical_url_dependency,
            "expected_destination_identity": registration.expected_identity,
            "readiness_state": "READY_NON_BROWSER_BINDING",
        }],
    }


def _api_coordinator(tmp_path):
    store = ContentOpsDurableStore(tmp_path / "store.sqlite3")
    store.create_work_item(story_id="story-1", title="pause fixture", target_surface="MULTI_PLATFORM",
                           work_item_id="work-1", actor_ref="controlled_test", correlation_id="c-1")
    transport = _ApiTransport()
    return store, transport, DurablePublicationCoordinator(
        store=store, transport_runtime=transport,
        readiness_provider=lambda d: {"readiness_state": "READY_NON_BROWSER_BINDING"})


@pytest.mark.parametrize("destination", ["telegram", "discord", "facebook_page", "instagram_business", "threads"])
def test_r1_p2_2_routes_file_holds_each_api_transport(tmp_path, monkeypatch, destination):
    registration = registration_for_destination(destination)
    assert registration.transport_type != "BROWSEROS_NEO_MCP"
    routes = tmp_path / "suspended_routes.json"
    routes.write_text(json.dumps({destination: "JIM_PAUSE_TEST"}), encoding="utf-8")
    monkeypatch.setattr(handoff, "SUSPENDED_ROUTES_FILE", routes)
    store, transport, coordinator = _api_coordinator(tmp_path)
    registered = coordinator.register_plan("work-1", _api_plan(destination))["registered"][0]
    message = store.get_outbox_message(registered["message_id"])

    held = coordinator._dispatch_message(message, canonical_url="https://capitalchronicle.substack.com/p/test")
    assert held["status"] == ROUTE_SUSPENDED_HELD and held["reason_code"] == "JIM_PAUSE_TEST"
    assert held["publish_called"] is False and transport.publish_calls == []
    assert store.get_platform_dispatch(registered["dispatch_id"]) is None
    assert store.get_outbox_message(registered["message_id"])["status"] == "READY"  # still owed

    # The route reopens: the same copy goes out once.
    routes.write_text("{}", encoding="utf-8")
    sent = coordinator._dispatch_message(store.get_outbox_message(registered["message_id"]),
                                         canonical_url="https://capitalchronicle.substack.com/p/test")
    assert sent["status"] == DISPATCH_CONFIRMED and transport.publish_calls == [destination]


def test_r1_p2_2_routes_file_also_holds_an_api_retry(tmp_path, monkeypatch):
    routes = tmp_path / "suspended_routes.json"
    routes.write_text(json.dumps({"telegram": "JIM_PAUSE_TEST"}), encoding="utf-8")
    monkeypatch.setattr(handoff, "SUSPENDED_ROUTES_FILE", routes)
    store, transport, coordinator = _api_coordinator(tmp_path)
    registered = coordinator.register_plan("work-1", _api_plan("telegram"))["registered"][0]
    store.register_platform_dispatch(dispatch_id=registered["dispatch_id"], message_id=registered["message_id"],
                                     platform="telegram", status=RECONCILED_ABSENT_SAFE_TO_RETRY)
    store.register_reconciliation(reconciliation_id=registered["reconciliation_id"], work_item_id="work-1",
                                  status=RECONCILED_ABSENT_SAFE_TO_RETRY)
    held = coordinator._dispatch_message(store.get_outbox_message(registered["message_id"]),
                                         canonical_url="https://capitalchronicle.substack.com/p/test",
                                         explicit_reconciled_absent_retry=True)
    assert held["status"] == ROUTE_SUSPENDED_HELD and transport.publish_calls == []
    assert store.get_platform_dispatch(registered["dispatch_id"])["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY


# ---------------------------------------------------------------------------
# R1 P2-3: a Neo write on X is refused in code (no other destination added)
# ---------------------------------------------------------------------------


@pytest.fixture
def x_bar_on(monkeypatch):
    """tests/conftest.py lifts the X Neo-write bar for the suite; these tests turn it back on."""
    monkeypatch.setattr(handoff, "NEO_WRITE_PROHIBITED", dict(handoff.NEO_WRITE_PROHIBITED_DEFAULT))


def test_r1_p2_3_x_neo_writes_are_barred_in_code_and_nothing_else_changed(x_bar_on):
    assert handoff.NON_API_AUTOMATION_PROHIBITED == {"instagram_business": "INSTAGRAM_NON_API_AUTOMATION_PROHIBITED"}
    assert dict(handoff.NEO_WRITE_PROHIBITED_DEFAULT) == {"x": "JIM_POSTS_BY_HAND_20261123"}
    # The decision checks read this exact cause as "handed to Jim" (CC-731).
    from live_contentops.public_decision_checks_v1 import HAND_POSTING_FROM
    assert handoff.HAND_POSTED_CAUSE in HAND_POSTING_FROM
    assert handoff.suspended_routes() == {}  # the live routes file is never read here
    assert handoff._prohibited_write("x")["reason_code"] == "JIM_POSTS_BY_HAND_20261123"
    for destination in ("substack_notes", "linkedin_company", "youtube", "substack"):
        assert handoff._prohibited_write(destination) is None
    # X is not a barred browser destination: it stays required, and its readback stays.
    assert barred_browser_destinations() == {}
    from live_contentops.destination_transport_registry_v1 import V1_REQUIRED_DERIVATIVE_DESTINATIONS
    assert "x" in V1_REQUIRED_DERIVATIVE_DESTINATIONS
    for action in ("PUBLISH", "EDIT_EXISTING"):
        with pytest.raises(ValueError, match="JIM_POSTS_BY_HAND_20261123"):
            handoff.NeoDestinationHandoff().request(destination="x", action=action, intent={"work_item_id": "w"})
    refused = handoff.NeoDestinationHandoff().publish(destination="x", intent={"work_item_id": "w"},
                                                      authorization_context={})
    assert refused["definite_no_write"] is True and refused["public_write_performed"] is False


def test_r1_p2_3_a_fresh_x_copy_is_one_local_no_write_even_with_the_routes_file_open(tmp_path, monkeypatch, x_bar_on):
    routes = tmp_path / "suspended_routes.json"
    routes.write_text("{}", encoding="utf-8")  # a restore that dropped the "x" key
    monkeypatch.setattr(handoff, "SUSPENDED_ROUTES_FILE", routes)
    store, transport, coordinator = _api_coordinator(tmp_path)
    registered = coordinator.register_plan("work-1", _api_plan("x"))["registered"][0]
    message = store.get_outbox_message(registered["message_id"])
    first = coordinator._dispatch_message(message, canonical_url="https://capitalchronicle.substack.com/p/test")
    assert first["status"] == DEFINITE_NO_WRITE
    assert first["reason_code"] == "JIM_POSTS_BY_HAND_20261123"
    assert transport.publish_calls == []
    second = coordinator._dispatch_message(store.get_outbox_message(registered["message_id"]),
                                           canonical_url="https://capitalchronicle.substack.com/p/test")
    assert second["status"] == DEFINITE_NO_WRITE and transport.publish_calls == []  # settled once, no churn
    reconciliation = [r for r in store.get_reconciliations_for_work_item("work-1")
                      if r["reconciliation_id"] == registered["reconciliation_id"]]
    assert [r["status"] for r in reconciliation] == ["JIM_POSTS_BY_HAND_20261123"]


def test_r1_p2_3_a_possibly_sent_x_copy_is_still_read_back(tmp_path, x_bar_on):
    store, transport, coordinator = _api_coordinator(tmp_path)
    registered = coordinator.register_plan("work-1", _api_plan("x"))["registered"][0]
    store.register_platform_dispatch(dispatch_id=registered["dispatch_id"], message_id=registered["message_id"],
                                     platform="x", status=UNKNOWN_WRITE, public_object_id="x-1",
                                     public_object_url="https://x.com/Capitalnicle/status/1")
    coordinator.readback_existing_dispatch(registered["dispatch_id"])
    assert transport.readback_calls == ["x"] and transport.publish_calls == []


# ---------------------------------------------------------------------------
# R1 P2-4: the digest task limit fits two passes
# ---------------------------------------------------------------------------


def test_r1_p2_4_task_limit_fits_two_polling_passes():
    xml = render_digest_task_xml()
    assert "<ExecutionTimeLimit>PT75M</ExecutionTimeLimit>" in xml
    assert 2 * DEFAULT_EMAIL_STATS_POLL_TIMEOUT_SECONDS < 75 * 60


# ---------------------------------------------------------------------------
# R1 P3-2 / R3 #8: plan-page staleness runs before an explicit reconciled-absent retry
# ---------------------------------------------------------------------------


def test_r1_p3_2_stale_plan_page_is_never_retried(tmp_path):
    store = ContentOpsDurableStore(tmp_path / "store.sqlite3")
    _set_autonomous_mode(store)
    seeded = _seed_plan_analysis_page(
        store, plan_id="plan_4f58a311", entry_deadline_utc="2026-11-23T19:45:00Z",
        outbox_status=RECONCILED_ABSENT_SAFE_TO_RETRY, dispatch_status=RECONCILED_ABSENT_SAFE_TO_RETRY,
        reconciliation_status=RECONCILED_ABSENT_SAFE_TO_RETRY, public_object_id="draft-1")
    transport = _RecordingTransport()
    coordinator = DurablePublicationCoordinator(
        store=store, transport_runtime=transport,
        readiness_provider=lambda _: {"readiness_state": "READY_AUTHENTICATED"},
        clock=lambda: datetime(2026, 12, 14, 17, 5, tzinfo=timezone.utc))
    result = coordinator.retry_reconciled_absent_substack(seeded["dispatch_id"])
    assert result["status"] == "RETRY_BLOCKED_PLAN_PAGE_STALE"
    assert result["reason_code"] == "SUBSTACK_PLAN_ENTRY_DEADLINE_PASSED"
    assert result["publish_called"] is False and transport.publish_calls == []
    assert store.get_platform_dispatch(seeded["dispatch_id"])["status"] == RECONCILED_ABSENT_SAFE_TO_RETRY


# ---------------------------------------------------------------------------
# R3 #1 and #2: owed CC-603 results stay owed; a posted call is never a dead parent
# ---------------------------------------------------------------------------


def test_r3_1_the_cc603_retirement_option_is_gone():
    assert "retire_cc603_backfill" not in inspect.signature(reconciler.apply_preunpause_reconciliation).parameters
    assert "retire_cc603_backfill" not in inspect.signature(reconciler.audit_preunpause_outbox).parameters
    with pytest.raises(SystemExit):
        reconciler.build_parser().parse_args(["--apply", "--db", "x.sqlite3", "--retire-cc603-backfill"])


def _posted_call_fixture(tmp_path):
    db = tmp_path / "store.sqlite3"
    store = ContentOpsDurableStore(db)
    parent = "plan-status-post-2696e75f"
    store.create_work_item(story_id=parent, work_item_id=parent, title="XAUUSD setup", target_surface="MULTI_PLATFORM")
    store.register_outbox_message(message_id=parent, work_item_id=parent, destination="internal:plan-status-post",
                                  payload=json.dumps({"key": parent, "kind": "setup"}), status="SUPERSEDED_NOT_POSTED")

    def child(mid, destination, outbox_status, dispatch_status):
        store.register_outbox_message(message_id=mid, work_item_id=parent, destination=destination,
            payload=json.dumps({"work_item_id": parent, "plan_hash": "h", "plan_status_post": parent}),
            status=outbox_status)
        if dispatch_status:
            store.register_platform_dispatch(dispatch_id="dispatch_" + mid, message_id=mid, platform=destination,
                                             status=dispatch_status)

    child("outbox_telegram", "telegram", DISPATCH_CONFIRMED, DISPATCH_CONFIRMED)  # the call went out
    child("outbox_x", "x", UNKNOWN_WRITE, UNKNOWN_WRITE)
    child("outbox_notes", "substack_notes", NATIVE_NEO_PENDING, NATIVE_NEO_PENDING)
    from contextlib import closing
    with closing(store.get_connection()) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return db, store


def test_r3_2_a_posted_call_is_not_a_dead_parent(tmp_path):
    db, store = _posted_call_fixture(tmp_path)
    audit = reconciler.audit_preunpause_outbox(db, now=_utc("2026-11-29T18:00:00Z"))
    assert audit["counts"]["dead_parent_unknown_write_polling_targets"] == 0
    assert audit["counts"]["subgroup_d_dead_parent_native_neo_pending"] == 0
    assert [r["message_id"] for r in audit["other_unknown_writes_preserved"]] == ["outbox_x"]

    rc, applied = reconciler.apply_preunpause_reconciliation(
        db, now=_utc("2026-11-29T18:00:00Z"), allow_copied_state_clock_override=True,
        control_dir=tmp_path / "control", check_live_processes=False)
    assert rc == reconciler.EXIT_OK
    assert applied["mutations"]["dead_parent_unknown_writes_settled"] == []
    assert store.get_outbox_message("outbox_x")["status"] == UNKNOWN_WRITE  # its readback keeps going
    assert store.get_outbox_message("outbox_notes")["status"] == NATIVE_NEO_PENDING


def test_r3_2_a_parent_with_no_confirmed_copy_is_still_dead(tmp_path):
    db, store = _posted_call_fixture(tmp_path)
    from contextlib import closing
    with closing(store.get_connection()) as conn:
        conn.execute("UPDATE platform_dispatches SET status='DEFINITE_NO_WRITE' WHERE dispatch_id='dispatch_outbox_telegram'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    audit = reconciler.audit_preunpause_outbox(db, now=_utc("2026-11-29T18:00:00Z"))
    assert [r["message_id"] for r in audit["dead_parent_unknown_write_polling_targets"]] == ["outbox_x"]
    assert audit["counts"]["subgroup_d_dead_parent_native_neo_pending"] == 1


# ---------------------------------------------------------------------------
# R4B: keepalive priority and log, the feed's self-heal, the Neo health task
# ---------------------------------------------------------------------------


def test_r4b_1_task_priority_is_normal_band():
    x_meta = keepalive.validate_task_scheduler_xml(keepalive.render_x_list_feed_keepalive_xml(),
                                                   expected_task_name=keepalive.X_FEED_TASK_NAME)
    assert x_meta["priority"] == "5" and x_meta["logon_trigger"] is True
    committed = (Path(__file__).resolve().parents[1] / "config" / "task_scheduler"
                 / "CapitalChronicle_ContentOps_X_List_Feed_Keepalive_CC711.xml").read_text(encoding="utf-8")
    assert "<Priority>5</Priority>" in committed and "<Priority>7</Priority>" not in committed
    with pytest.raises(ValueError, match="PRIORITY_MISMATCH:7"):
        keepalive.validate_task_scheduler_xml(
            keepalive.render_x_list_feed_keepalive_xml().replace("<Priority>5<", "<Priority>7<"),
            expected_task_name=keepalive.X_FEED_TASK_NAME)


def test_r4b_2_each_keepalive_result_is_kept_in_a_bounded_log_and_holds_exit_non_zero(tmp_path, monkeypatch):
    log = tmp_path / "keepalive.log"
    results = iter([
        {"action": "LAUNCHED_RUNNER", "pid": 4242, "launched": True, "checked_at_utc": "t1"},
        {"action": "HOLD_RUNNING_WITHOUT_CDP", "reason": "CANONICAL_PROFILE_ACTIVE_WITHOUT_CDP_9222",
         "cdp": {"state": "RUNNING_WITHOUT_CDP"}, "checked_at_utc": "t2"},
        {"action": "ALREADY_RUNNING", "checked_at_utc": "t3"},
    ])
    monkeypatch.setattr(keepalive_cli, "keepalive_x_list_feed", lambda **kw: next(results))
    assert keepalive_cli.main(["x-feed", "--apply", "--log-path", str(log)]) == 0
    assert keepalive_cli.main(["x-feed", "--apply", "--log-path", str(log)]) == keepalive_cli.EXIT_HELD
    assert keepalive_cli.main(["x-feed", "--apply", "--log-path", str(log)]) == 0
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [r["action"] for r in rows] == ["LAUNCHED_RUNNER", "HOLD_RUNNING_WITHOUT_CDP", "ALREADY_RUNNING"]
    assert rows[0]["pid"] == 4242 and rows[1]["cdp_state"] == "RUNNING_WITHOUT_CDP"
    assert all(r["command"] == "x-feed" for r in rows)
    for i in range(10):
        keepalive_cli.record_result(log, "x-feed", {"action": f"A{i}"}, keep_lines=4)
    assert [json.loads(x)["action"] for x in log.read_text(encoding="utf-8").splitlines()] == ["A6", "A7", "A8", "A9"]
    # A test never writes the live logs.
    assert keepalive_cli.record_result(keepalive_cli.X_FEED_KEEPALIVE_LOG, "x-feed", {"action": "X"}) is False


def test_r4b_3_heal_with_listing_down_never_closes_jims_sign_in_tab(tmp_path):
    cdp = StarvedDiscoveryCDP()
    h = Harness(tmp_path, cdp=cdp)
    assert h.tick(0)["state"] == "CAPTURED"
    h.capture.close_session()
    cdp.pages[0]["url"] = LOGIN_URL  # Jim signs in in the feed's own tab
    cdp.discovery_error = TimeoutError("fixture /json/list starved")
    h.tick(15)
    t2 = h.tick(30)
    heal = t2["tab_replacement"]
    assert heal["state"] == "TAB_REPLACED" and "closed_target_ids" not in heal
    assert "list" in {row["id"] for row in cdp.pages}
    cdp.discovery_error = None
    t3 = h.tick(45)
    assert t3["target_id"] == "fresh-1"
    assert "list" in {row["id"] for row in cdp.pages}  # the sign-in tab is never closed


def test_r4b_4_neo_health_task_has_no_sign_in_trigger_and_rechecks_before_a_start(tmp_path):
    neo_xml = keepalive.render_neo_health_keepalive_xml()
    meta = keepalive.validate_task_scheduler_xml(neo_xml, expected_task_name=keepalive.NEO_HEALTH_TASK_NAME)
    assert meta["logon_trigger"] is False and meta["enabled"] is False and meta["priority"] == "5"
    assert "<LogonTrigger>" not in neo_xml
    with pytest.raises(ValueError, match="LOGON_TRIGGER_FORBIDDEN"):
        keepalive.validate_task_scheduler_xml(keepalive.render_x_list_feed_keepalive_xml().replace(
            keepalive.X_FEED_TASK_NAME, keepalive.NEO_HEALTH_TASK_NAME), expected_task_name=keepalive.NEO_HEALTH_TASK_NAME)

    exe = tmp_path / "BrowserClaw" / "Application" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    profile = tmp_path / "BrowserClaw" / "User Data"
    profile.mkdir(parents=True)
    probes = iter([[], [{"pid": 9, "name": "chrome.exe"}]])  # Neo appears during the probe

    def spawn(*_a):
        pytest.fail("no second BrowserOS start while one is running")

    result = keepalive.recover_browseros_neo(
        dry_run=False, keepalive_lock_path=tmp_path / "neo.lock", stop_path=tmp_path / "STOP_NEO",
        browser_exe=exe, user_data_dir=profile, config_path=tmp_path / "absent.json",
        cdp_probe=lambda p: {"cdp_alive": False, "cdp_port": p},
        mcp_probe=lambda u: {"mcp_alive": False, "endpoint": u},
        process_probe=lambda: next(probes), listener_pid_probe=lambda port: None, spawner=spawn)
    assert result["action"] == "HOLD_NEO_STARTED_DURING_PROBE" and result["launched"] is False

    unproven = iter([[], None])
    result = keepalive.recover_browseros_neo(
        dry_run=False, keepalive_lock_path=tmp_path / "neo.lock", stop_path=tmp_path / "STOP_NEO",
        browser_exe=exe, user_data_dir=profile, config_path=tmp_path / "absent.json",
        cdp_probe=lambda p: {"cdp_alive": False, "cdp_port": p},
        mcp_probe=lambda u: {"mcp_alive": False, "endpoint": u},
        process_probe=lambda: next(unproven), listener_pid_probe=lambda port: None, spawner=spawn)
    assert result["action"] == "HOLD_PROCESS_PROBE_UNPROVEN"


# ---------------------------------------------------------------------------
# Item 10 (Ops Product, 30 Nov 2026): the Claude cut-off is one runtime setting
# ---------------------------------------------------------------------------


def test_item10_a_later_date_in_the_setting_file_moves_the_cut_off(tmp_path, monkeypatch):
    from live_contentops import native_desktop_editorial_v1 as editorial

    setting = tmp_path / "claude_sunset.json"
    monkeypatch.setattr(editorial, "CLAUDE_SUNSET_FILE", setting)
    old_cutoff = datetime(2026, 12, 3, 17, 0, tzinfo=timezone.utc)
    assert editorial.claude_sunset_utc() == old_cutoff  # absent file: the default
    setting.write_text(json.dumps({"sunset_at_utc": "2027-01-31T17:00:00Z"}), encoding="utf-8")
    assert editorial.claude_sunset_utc() == datetime(2027, 1, 31, 17, 0, tzinfo=timezone.utc)
    assert editorial.claude_sunset_active(old_cutoff, env={}) is False
    assert editorial.assert_new_editorial_agent_allowed("claude", now="2026-12-10T00:00:00Z", env={}) == "claude"
    assert editorial.claude_sunset_active("2027-01-31T17:00:00Z", env={}) is True
    assert route.claude_sunset_utc() == datetime(2027, 1, 31, 17, 0, tzinfo=timezone.utc)
    # null: no cut-off at all (the env flag and force still retire Claude).
    setting.write_text(json.dumps({"sunset_at_utc": None}), encoding="utf-8")
    assert editorial.claude_sunset_utc() is None
    assert editorial.claude_sunset_active("2030-01-01T00:00:00Z", env={}) is False
    assert editorial.claude_sunset_active("2030-01-01T00:00:00Z", env={"CC_CLAUDE_SUNSET_ACTIVE": "1"}) is True


@pytest.mark.parametrize("content", [
    b"{not json", b"[]", b'{"other": 1}', b'{"sunset_at_utc": 5}',
    b'{"sunset_at_utc": "next week"}', b'{"sunset_at_utc": "2027-01-31T17:00:00"}',
])
def test_item10_a_bad_setting_file_keeps_the_default(tmp_path, monkeypatch, content):
    from live_contentops import native_desktop_editorial_v1 as editorial

    setting = tmp_path / "claude_sunset.json"
    setting.write_bytes(content)
    monkeypatch.setattr(editorial, "CLAUDE_SUNSET_FILE", setting)
    assert editorial.claude_sunset_utc() == datetime(2026, 12, 3, 17, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match=editorial.CLAUDE_EDITORIAL_AGENT_RETIRED):
        editorial.assert_new_editorial_agent_allowed("claude", now="2026-12-03T17:00:00Z", env={})
