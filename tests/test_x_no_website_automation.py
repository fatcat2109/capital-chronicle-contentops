"""Jim posts X by hand (23 Nov 2026): a Neo post or edit on X is refused in code (R1 P2-3, 30 Nov 2026).

Decision 112 (10 Nov) had restored X's Neo route. Only its writes are barred again; X is not a
barred browser destination, so X's readbacks and X's official API stay as they were.
"""
from pathlib import Path

import pytest

from live_contentops import neo_destination_handoff_v1 as handoff
from live_contentops.publication_coordinator_v1 import DEFINITE_NO_WRITE, normalize_dispatch_result


@pytest.fixture(autouse=True)
def x_bar_on(monkeypatch):
    """tests/conftest.py lifts the X Neo-write bar for the suite; this file tests the bar itself."""
    monkeypatch.setattr(handoff, "NEO_WRITE_PROHIBITED", dict(handoff.NEO_WRITE_PROHIBITED_DEFAULT))


def test_platform_prohibitions_apply_to_neo_only():
    # 280439b3 (CC-454, decision 121, 11 Nov) reopened the LinkedIn company page and YouTube
    # Community Neo routes; f4367ae1 (CC-684, 21 Nov) reopened the LinkedIn member account.
    # Instagram's browser bar is the one left; X's Neo writes are barred on their own map.
    assert handoff.NON_API_AUTOMATION_PROHIBITED == {
        "instagram_business": "INSTAGRAM_NON_API_AUTOMATION_PROHIBITED",
    }
    assert handoff.NEO_WRITE_PROHIBITED == dict(handoff.NEO_WRITE_PROHIBITED_DEFAULT) == {"x": "JIM_POSTS_BY_HAND_20261123"}
    for destination in ("substack", "substack_notes"):
        assert handoff._prohibited_write(destination) is None


@pytest.mark.parametrize("action", ["publish", "amend_existing"])
def test_an_x_write_is_a_definite_no_write_before_any_request(action):
    neo = handoff.NeoDestinationHandoff()
    neo.request = lambda **kw: pytest.fail("no request is built for an X write")
    kwargs = {"destination": "x", "intent": {"work_item_id": "w"}, "authorization_context": {}}
    if action == "amend_existing":
        kwargs.update(public_object_id="1", public_object_url="https://x.com/Capitalnicle/status/1")
    result = getattr(neo, action)(**kwargs)
    assert result["status"] == "FAILED_BEFORE_WRITE" and result["definite_no_write"] is True
    assert result["reason_code"] == "JIM_POSTS_BY_HAND_20261123"
    assert result["public_write_performed"] is False


def test_the_coordinator_records_the_refusal_as_a_definite_no_write():
    refused = handoff._prohibited_write("x")
    result = normalize_dispatch_result(refused, destination="x", surface="X_THREAD", transport_type="BROWSEROS_NEO_MCP")
    assert result["status"] == DEFINITE_NO_WRITE


def test_latest_repository_contract_bars_x_writes_and_keeps_replies_parked():
    text = (Path(__file__).parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    assert "## X is posted by hand" in text and "NEO_WRITE_PROHIBITED" in text
    assert "replies stay parked" in text.lower()
