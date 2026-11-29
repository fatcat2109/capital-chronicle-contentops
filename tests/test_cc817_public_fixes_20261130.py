"""Ops Product, 30 Nov 2026: the R2 (rights and voice) and R4A (newsroom and forces) fixes for CC-817.

The reviews are OPS_PRODUCT_CONTENTOPS_R2_RIGHTS_AND_VOICE_20261130.md (findings 1 to 13) and
OPS_PRODUCT_CONTENTOPS_R4A_NEWSROOM_AND_FORCES_20261130.md (its six P2s), in the Tower's
fork_audit_20261116/t3_live_audit_20261130/. Each test reuses the reviewers' probe strings: the exact
strings they printed are now refused or dropped, and a normal sentence still passes.

Offline: tmp_path only. No publication route, no browser, no network, no model call.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import json

import pytest

from live_contentops import event_article_guard_v1 as guard
from live_contentops import market_attention_map_public_v1 as attention
from live_contentops import market_forces_high_interval_v1 as hi
from live_contentops import market_wrap_editorial_v1 as wrap_editorial
from live_contentops import market_wrap_job_v1 as wrap_job
from live_contentops import plan_analysis_pages_v1 as pages
from live_contentops import privateapp_newsroom_summary_v1 as summary_mod
from live_contentops.durable_operational_store_v1 import ContentOpsDurableStore
from live_contentops.plan_reader_copy_v1 import et
from test_market_attention_map_cc817 import SUN_6_DEC, THU_3_DEC, _tv_asset, sample_register
from test_market_forces_high_interval_cc817 import T0, _live_map
from test_market_wrap_cc689 import cash, pack, select_first  # noqa: F401

# Main's own worked CC-807 snapshot (theme 1), as the R2 reviewer rendered it.
WORKED_BASE = ("The US-Japan rate gap widens to cycle highs, pushing USDJPY to test 160 and above before "
               "Ministry of Finance intervention risk caps upside.")
WORKED_ROUGH = "+1.0 to +1.8 normal days into 160; -1.5 to -2.5 normal days on direct MoF intervention"
X_LIST_CANARY = "Private X-list wire rumor about unnamed central bank officials leaking early."


def _weekly_pack(pack, register, **spec):
    weekly = deepcopy(pack)
    weekly["slot"] = {
        "id": "cc689-weekly-2026-12-06",
        "edition": "weekly",
        "day_et": "2026-12-06",
        "start_utc": SUN_6_DEC.isoformat(),
        "deadline_utc": "2026-12-06T18:00:00+00:00",
    }
    weekly["source_pack_as_of_utc"] = SUN_6_DEC.isoformat()
    weekly["market_close_date"] = "2026-12-04"
    weekly["attention_map"] = {"register": register, **spec}
    return weekly


def _gaps(article):
    return article[wrap_editorial.ATTENTION_INTERNAL_KEY]["gaps"]


# ---------------------------------------------------------------------------
# R2 #1: no price destination; a level only as a watch line or an invalidation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    "Base case (55%, Capital Chronicle estimate): " + WORKED_BASE,
    "USD/JPY rallies to 162 before intervention.",
    "Markets affected: USD/JPY (6J futures reference) via carry demand (upside pressure, " + WORKED_ROUGH + ").",
    "Gold could fall to $4,200 by spring.",
    "Bitcoin heads toward 100k.",
    "Nasdaq 100 to 26,000 on the earnings beat.",
])
def test_r2_1_validator_refuses_a_price_destination(bad):
    with pytest.raises(ValueError, match="ATTENTION_MAP_PRICE_DESTINATION_FORBIDDEN"):
        attention.validate_attention_map_copy(bad, require_notice=False)


@pytest.mark.parametrize("good", [
    "What would prove the base case wrong: USD/JPY falls to 150 on intervention.",
    "- Wed 9 Dec, 2:00 PM ET — FOMC policy decision. Watch signals: 160.00 yen intervention watch line.",
    "Markets affected: Nasdaq 100 (NQ futures) via earnings revision (upside pressure, +0.8 to +1.4 normal days).",
    "Capital Chronicle's estimate for the base case shifted materially higher to 55%.",
    "The rate gap widens to cycle highs while intervention risk caps upside near the watch zone.",
    "Rate futures lean toward a steady path into 2027.",
])
def test_r2_1_watch_lines_invalidations_and_ordinary_prose_still_pass(good):
    assert attention.validate_attention_map_copy(good, require_notice=False)["status"] == "PASS"


def test_r2_1_projection_drops_the_destination_sentence_and_clause_and_records_them():
    raw = sample_register(SUN_6_DEC)
    raw["themes"][0]["branches"][0]["summary"] = WORKED_BASE + " Carry demand stays firm."
    raw["themes"][0]["causal_chains"][0]["rough_size"] = WORKED_ROUGH
    public = attention.project_public_register(raw, as_of_utc=SUN_6_DEC)
    theme = public["themes"][0]
    assert theme["branches"][0]["summary"] == "Carry demand stays firm."
    assert theme["causal_chains"][0]["rough_size"] == "-1.5 to -2.5 normal days on direct MoF intervention"
    fields = {(n["theme_id"], n["field"], n["cause"]) for n in public["projection_notes"]}
    assert ("fed-boj-usdjpy", "branches.base.summary", "ATTENTION_MAP_PRICE_DESTINATION_DROPPED") in fields
    assert ("fed-boj-usdjpy", "causal_chains.USDJPY.rough_size", "ATTENTION_MAP_PRICE_DESTINATION_DROPPED") in fields

    markdown = attention.render_weekly_section(public, as_of_utc=SUN_6_DEC)["markdown"]
    assert "test 160" not in markdown and "into 160" not in markdown
    assert "Carry demand stays firm." in markdown

    # A base case that is only a destination leaves the theme out; the other themes stay.
    raw_only = sample_register(SUN_6_DEC)
    raw_only["themes"][0]["branches"][0]["summary"] = WORKED_BASE
    public_only = attention.project_public_register(raw_only, as_of_utc=SUN_6_DEC)
    assert "fed-boj-usdjpy" not in [t["theme_id"] for t in public_only["themes"]]
    assert public_only["dropped_themes"] == [
        {"theme_id": "fed-boj-usdjpy", "cause": "ATTENTION_MAP_BRANCH_SUMMARY_REQUIRED"}
    ]
    assert len(public_only["top_theme_ids"]) == 5


# ---------------------------------------------------------------------------
# R2 #2: words-only fields carry no odds figure
# ---------------------------------------------------------------------------

def test_r2_2_words_only_fields_drop_any_odds_figure_and_the_validator_refuses_the_sentences(tmp_path):
    raw = sample_register(SUN_6_DEC)
    theme = raw["themes"][0]
    theme["market_lean_words"] = "Rate futures put about 95% on a quarter-point Fed hike."
    theme["priced_in_words"] = "Traders see a 95% chance the Fed hikes in December."
    theme["branches"][1]["market_lean_words"] = "Swaps price 70 cents on a hold."
    public = attention.project_public_register(raw, as_of_utc=SUN_6_DEC)
    projected = public["themes"][0]
    assert projected["market_lean_words"] == "" and projected["priced_in_words"] == ""
    assert projected["branches"][1]["market_lean_words"] is None
    dropped_fields = {n["field"] for n in public["projection_notes"]
                      if n["cause"] == "ATTENTION_MAP_WORDS_ONLY_FIGURE_DROPPED"}
    assert dropped_fields == {"market_lean_words", "priced_in_words", "branches.bull.market_lean_words"}

    page = attention.render_theme_page(projected, as_of_utc=SUN_6_DEC, private_texts=public["_private_texts"])
    section = attention.render_weekly_section(public, as_of_utc=SUN_6_DEC)
    for text in (page["native_payload"]["body_markdown"], section["markdown"]):
        assert "95%" not in text and "70 cents" not in text

    for sentence in ("Rate futures put about 95% on a quarter-point Fed hike.",
                     "Traders see a 95% chance the Fed hikes in December.",
                     "Market lean: markets lean 3 pp toward a cut."):
        with pytest.raises(ValueError, match="ATTENTION_MAP_MARKET_ODDS_NUMBER_FORBIDDEN"):
            attention.validate_attention_map_copy(sentence, require_notice=False)
    with pytest.raises(ValueError, match="PREDICTION_MARKET_NUMBER_FORBIDDEN"):
        attention.validate_attention_map_copy("CME FedWatch shows a 95% chance the Fed hikes.", require_notice=False)
    assert attention.validate_attention_map_copy(
        "Market lean: rate futures lean toward a steady path.", require_notice=False)["status"] == "PASS"


# ---------------------------------------------------------------------------
# R2 #3: the merged calendar rows pass the attention map's own filters
# ---------------------------------------------------------------------------

def test_r2_3_merged_calendar_rows_are_checked_and_a_bad_row_drops_alone():
    raw = sample_register(SUN_6_DEC)
    raw["themes"][0]["decision_points"].append({
        "id": "dp-boj",
        "title": "@DeItaone BOJ SOURCES: DECEMBER HIKE LIKELY, per Jim's X list, 12:00 Tokyo time",
        "at_utc": "2026-12-10T03:00:00Z",
        "source_url": "https://www.boj.or.jp/en/mopo/mpmdeci/index.htm",
    })
    public = attention.project_public_register(raw, as_of_utc=SUN_6_DEC)
    dropped = []
    merged = attention.merge_weekly_calendar([], public, start_utc=SUN_6_DEC,
                                             end_utc=SUN_6_DEC + timedelta(days=7), dropped=dropped)
    assert "theme-dp-fed-boj-usdjpy-dp-boj" not in [row["id"] for row in merged]
    assert "theme-dp-fed-boj-usdjpy-dp-fed-boj-usdjpy" in [row["id"] for row in merged]
    assert [(d["id"], d["part"]) for d in dropped] == [("dp-boj", "coming_week_events")]
    assert dropped[0]["cause"] == "ATTENTION_MAP_NON_ET_CLOCK_FORBIDDEN"
    # Each part of the reviewer's row is refused on its own too.
    for part, cause in (("@DeItaone BOJ SOURCES: DECEMBER HIKE LIKELY", "ATTENTION_MAP_X_HANDLE_FORBIDDEN"),
                        ("BOJ SOURCES: DECEMBER HIKE LIKELY, per Jim's X list", "PLAN_ANALYSIS_PRIVATE_X_LIST_FORBIDDEN")):
        with pytest.raises(ValueError, match=cause):
            attention.validate_attention_map_copy(part, public_register=public, require_notice=False)


def test_r2_3_wrap_body_carries_no_x_text(tmp_path, pack):
    raw = sample_register(SUN_6_DEC)
    raw["themes"][0]["decision_points"].append({
        "id": "dp-boj",
        "title": "@DeItaone BOJ SOURCES: DECEMBER HIKE LIKELY, per Jim's X list, 12:00 Tokyo time",
        "at_utc": "2026-12-10T03:00:00Z",
        "source_url": "https://www.boj.or.jp/en/mopo/mpmdeci/index.htm",
    })
    weekly = _weekly_pack(pack, raw)
    manuscript = wrap_editorial.draft(weekly, tmp_path / "weekly", call=select_first)
    article, _ = wrap_editorial.article_for(weekly, manuscript)
    body = article["substack_body_markdown"]
    assert body.startswith("## The week ahead: what the market is watching")
    assert "FOMC policy decision (Fed and Bank of Japan rate gap)" in body
    for leak in ("DeItaone", "BOJ SOURCES", "Jim", "Tokyo time", "X list"):
        assert leak not in body
    assert any(g["part"] == "coming_week_events" and g["id"] == "dp-boj" for g in _gaps(article))


# ---------------------------------------------------------------------------
# R2 #4: model names refused only where they describe us; one bad theme drops alone
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("news", [
    "OpenAI's funding round lifts AI capex expectations.",
    "Gemini exchange outage hits Bitcoin liquidity.",
    "Terra's Luna collapse still shapes crypto regulation.",
    "Siri, powered by Gemini, lifts the services outlook.",
    "AI spending lifts chipmaker earnings across the Nasdaq 100.",
])
def test_r2_4_company_names_in_market_news_pass(news):
    assert pages.public_filter(news)["status"] == "PASS"


@pytest.mark.parametrize("label", [
    "Written by Claude.",
    "Capital Chronicle is powered by Claude.",
    "We use Claude to draft these notes.",
    "Our GPT desk expects a rise.",
    "Drafted on gpt-6.2-sol.",
    "Analysis by Opus 5.5.",
    "Prepared with Codex.",
    "The desk is AI-run.",
])
def test_r2_4_self_descriptions_stay_refused(label):
    with pytest.raises(ValueError, match="PLAN_ANALYSIS_DESK_AI_LABEL_FORBIDDEN"):
        pages.public_filter(label)


def test_r2_4_one_bad_theme_drops_alone_and_the_wrap_and_its_social_copy_stand(tmp_path, pack):
    raw = sample_register(SUN_6_DEC)
    raw["themes"][2]["branches"][0]["summary"] += " The BoJ decision lands at 12:00 Tokyo time."
    raw["themes"][1]["one_line"] = "Written by Claude for our readers."
    public = attention.project_public_register(raw, as_of_utc=SUN_6_DEC)
    section = attention.render_weekly_section(public, as_of_utc=SUN_6_DEC)
    assert "us-real-yields-gold" not in section["top_theme_ids"]
    assert {"theme_id": "us-real-yields-gold", "part": "weekly_section",
            "cause": "ATTENTION_MAP_NON_ET_CLOCK_FORBIDDEN"} in section["dropped_themes"]
    # The theme whose one-line fails stays in the section but leaves the social lead.
    assert "ai-capex-nasdaq" in section["top_theme_ids"]
    assert "ai-capex-nasdaq" not in section["social_theme_ids"]
    assert "Fed and Bank of Japan rate gap" in section["markdown"]

    weekly = _weekly_pack(pack, raw)
    manuscript = wrap_editorial.draft(weekly, tmp_path / "weekly", call=select_first)
    article, _ = wrap_editorial.article_for(weekly, manuscript)
    assert article["substack_body_markdown"].startswith("## The week ahead: what the market is watching")
    assert "US real yields and gold demand (" not in article["substack_body_markdown"].split("## What changed")[0]
    canonical = "https://capitalchronicle.substack.com/p/weekend-market-wrap-2026-12-06"
    for dest in ("x", "threads", "telegram"):
        social = wrap_editorial.derivative_payload(article, [], canonical, dest)
        assert "Fed and Bank of Japan rate gap" in social["full_text"]
        assert "Written by Claude" not in social["full_text"]
        assert "AI spending and chip leadership" not in social["full_text"]


# ---------------------------------------------------------------------------
# R2 #5: a default age cap; the next decision point is in the future
# ---------------------------------------------------------------------------

def test_r2_5_a_stale_map_is_left_out_whether_raw_or_projected(tmp_path, pack):
    late_clock = THU_3_DEC + timedelta(days=5, hours=1)
    raw = sample_register(THU_3_DEC)
    projected = attention.project_public_register(sample_register(THU_3_DEC), as_of_utc=THU_3_DEC)
    for register, cause in ((raw, "MARKET_FORCES_LIVE_MAP_STALE"), (projected, "ATTENTION_MAP_REGISTER_STALE")):
        weekly = _weekly_pack(pack, register)
        weekly["source_pack_as_of_utc"] = late_clock.isoformat()
        manuscript = wrap_editorial.draft(weekly, tmp_path / cause, call=select_first)
        article, _ = wrap_editorial.article_for(weekly, manuscript)
        assert "The week ahead: what the market is watching" not in article["substack_body_markdown"]
        assert [g["cause"] for g in _gaps(article) if g["part"] == "weekly_section"] == [cause]
    # Four days (Thursday's pass to the Sunday wrap) is inside the cap.
    weekly = _weekly_pack(pack, projected)
    article, _ = wrap_editorial.article_for(weekly, wrap_editorial.draft(weekly, tmp_path / "ok", call=select_first))
    assert article["substack_body_markdown"].startswith("## The week ahead: what the market is watching")


def test_r2_5_a_past_decision_point_is_never_the_next_one():
    raw = sample_register(THU_3_DEC)
    raw["themes"][0]["decision_points"].append({
        "id": "dp-claims", "title": "US weekly jobless claims", "at_utc": "2026-12-04T13:30:00Z",
        "source_url": "https://www.dol.gov/ui/data.pdf",
    })
    public = attention.project_public_register(raw, as_of_utc=THU_3_DEC)
    theme = public["themes"][0]
    assert theme["decision_points"][0]["id"] == "dp-claims"
    assert attention.next_decision_point(theme, THU_3_DEC)["id"] == "dp-claims"
    assert attention.next_decision_point(theme, SUN_6_DEC)["id"] == "dp-fed-boj-usdjpy"
    markdown = attention.render_weekly_section(public, as_of_utc=SUN_6_DEC)["markdown"]
    block = markdown.split("### Fed and Bank of Japan rate gap")[1].split("###")[0]
    assert "Next decision point: Wed 9 Dec, 2:00 PM ET — FOMC policy decision." in block
    assert "jobless claims" not in block


# ---------------------------------------------------------------------------
# R2 #6: page triggers follow Main's structured fields
# ---------------------------------------------------------------------------

def test_r2_6_rewording_makes_no_page_and_structured_changes_do():
    first = hi.project_live_attention_map(_live_map(T0), as_of_utc=T0)["public_register"]
    prior_pages = {
        theme["theme_id"]: {
            "page_id": f"attention-theme-{theme['theme_id']}-2026-12-03",
            "canonical_url": f"https://capitalchronicle.substack.com/p/{theme['theme_id']}-dec-3",
            "published_at_utc": T0.isoformat(),
            **attention.page_trigger_fields(theme),
        }
        for theme in first["themes"][:5]
    }
    sun = _live_map(SUN_6_DEC)
    reworded = sun["themes"][0]["branches"][0]
    reworded["summary"] = "The rate differential widens, as the Fed holds firm and the Bank of Japan stays gradual!"
    reworded["probability_pct"], reworded["cc_probability_pct"] = 56, 56.0
    sun["themes"][1]["active_branch_id"] = "ai-capex-nasdaq_bear"
    sun["themes"][2]["branches"][0]["invalidation"] = "Real yields fall for three straight sessions."
    sun["themes"][3]["branches"][0]["probability_pct"], sun["themes"][3]["branches"][0]["cc_probability_pct"] = 65, 65.0
    sun["themes"][4]["branch_flipped"] = True
    sun["themes"][4]["branch_flip_at_utc"] = "2026-12-05T14:00:00Z"
    second = hi.project_live_attention_map(sun, as_of_utc=SUN_6_DEC)["public_register"]
    by_id = {d["theme_id"]: d for d in attention.plan_theme_pages(second, prior_pages, as_of_utc=SUN_6_DEC)}
    assert by_id["fed-boj-usdjpy"]["action"] == "UNCHANGED_LINK_LATEST"
    assert (by_id["ai-capex-nasdaq"]["action"], by_id["ai-capex-nasdaq"]["reason"]) == ("NEW_DATED_PAGE", "BRANCH_FLIPPED")
    assert by_id["us-real-yields-gold"]["reason"] == "BASE_CASE_CHANGED"
    assert by_id["oil-supply-geopolitics"]["reason"] == "BASE_CASE_CHANGED"
    assert by_id["eurozone-growth-spread"]["reason"] == "BRANCH_FLIPPED"


# ---------------------------------------------------------------------------
# R2 #7: private strings stay out of the public article record
# ---------------------------------------------------------------------------

def test_r2_7_stage_keeps_private_texts_in_their_own_internal_file(tmp_path, pack):
    raw = sample_register(SUN_6_DEC)
    links = {tid: f"https://capitalchronicle.substack.com/p/{tid}-dec-6"
             for tid in attention.project_public_register(raw, as_of_utc=SUN_6_DEC)["top_theme_ids"]}
    weekly = _weekly_pack(pack, raw, page_links=links)
    folder = tmp_path / "wrap"
    store = ContentOpsDurableStore(tmp_path / "store.sqlite3")
    packet = wrap_job.stage(store, weekly, wrap_editorial.draft(weekly, folder, call=select_first), folder,
                            media=lambda pack, article, markets, folder: (article, []))
    public_files = ("article_manifest_v1.json", "run_context_v1.json", "native_derivative_previews_v1.json")
    for name in public_files:
        text = (folder / name).read_text(encoding="utf-8")
        assert X_LIST_CANARY not in text and "_private_texts" not in text
        assert wrap_editorial.ATTENTION_INTERNAL_KEY not in text
    internal = json.loads((folder / wrap_editorial.ATTENTION_INTERNAL_FILE).read_text(encoding="utf-8"))
    assert X_LIST_CANARY in internal["private_texts"]
    assert wrap_editorial.ATTENTION_INTERNAL_FILE in packet["artifact_hashes"]

    article = json.loads((folder / "article_manifest_v1.json").read_text(encoding="utf-8"))
    canonical = "https://capitalchronicle.substack.com/p/weekend-market-wrap-2026-12-06"
    for dest in ("x", "telegram"):
        with_private = wrap_editorial.derivative_payload(article, [], canonical, dest,
                                                         private_texts=internal["private_texts"])
        assert with_private == wrap_editorial.derivative_payload(article, [], canonical, dest)
        assert "Fed and Bank of Japan rate gap" in with_private["full_text"]


# ---------------------------------------------------------------------------
# R2 #8: public clocks are ET only
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    "The BoJ decision lands at 12:00 Tokyo time.",
    "Data at 13:30 GMT.",
    "The ECB speaks at 9:00 a.m. CET.",
    "The fix is set at 4 pm London.",
    "Trading resumes on London time.",
])
def test_r2_8_non_et_clocks_are_refused(bad):
    with pytest.raises(ValueError, match="ATTENTION_MAP_NON_ET_CLOCK_FORBIDDEN"):
        attention.validate_attention_map_copy(bad, require_notice=False)


def test_r2_8_et_clocks_pass_and_gmt7_keeps_its_own_cause():
    assert attention.validate_attention_map_copy(
        "The decision lands Wed 9 Dec, 2:00 PM ET.", require_notice=False)["status"] == "PASS"
    with pytest.raises(ValueError, match="PUBLIC_TIMEZONE_ET_REQUIRED"):
        attention.validate_attention_map_copy("Release arrives at 20:30 GMT+7.", require_notice=False)


# ---------------------------------------------------------------------------
# R2 #9: an ended-before-entry page is not a CC-760 fallback
# ---------------------------------------------------------------------------

def test_r2_9_ended_before_entry_page_keeps_its_setup_chart_through_registration_and_write(tmp_path, monkeypatch):
    from datetime import timezone

    from live_contentops import publication_image_contract_v1 as contract
    from live_contentops import tradingview_snapshot_v1 as tv
    from live_contentops.publication_coordinator_v1 import DurablePublicationCoordinator
    from test_cc760_tv_chart_fallback_v1 import _make_bound_setup_dir, _make_btc_plan_env, _write_frozen_timeout

    monkeypatch.setattr(tv, "OUTCOMES", tmp_path / "outcomes.jsonl")
    monkeypatch.setattr(tv, "capture", lambda *a, **k: pytest.fail("an ended page must not start a browser"))
    run_root, _, plan, manuscript, frozen = _make_btc_plan_env(tmp_path)
    setup_dir, setup_asset = _make_bound_setup_dir(tmp_path, plan, captured_at=frozen + timedelta(minutes=7))
    (setup_dir / "tradingview_capture_v1.json").write_text(json.dumps({
        "key": setup_dir.name, "market": plan["asset_id"], "status": "CAPTURED",
        "snapshot": setup_asset["tradingview_snapshot"],
    }), encoding="utf-8")
    page_dir = tmp_path / "page"
    # The reused page folder still holds the active page's earlier timed-out capture.
    _write_frozen_timeout(page_dir, plan, started_at=frozen + timedelta(minutes=19))
    ended_at = frozen + timedelta(hours=13)
    final_status = {"status": "EXPIRED", "status_at_utc": ended_at.isoformat().replace("+00:00", "Z"),
                    "ended_before_entry_deadline": True, "no_entry": True}
    packet = pages.render(plan, manuscript, run_root=run_root, output_dir=page_dir,
                          final_status=final_status, setup_post_dir=setup_dir, now=ended_at)
    card = packet["media_assets"][0]
    assert card["modality"] == "tradingview_chart_snapshot"
    assert "cached_chart_fallback" not in card

    store = ContentOpsDurableStore(tmp_path / "page.sqlite3")
    coordinator = DurablePublicationCoordinator(store=store, transport_runtime=None,
                                                clock=lambda: ended_at.astimezone(timezone.utc) + timedelta(minutes=1))
    registered = pages.register_page(store, packet)
    coordinator.register_plan(registered["page_id"], registered["plan"])
    pages.validate_plan(store, registered["page_id"], registered["plan"])
    row, = store.list_outbox_messages(destination="substack")
    validation = contract.validate_write(coordinator, json.loads(row["payload"]), "substack")
    assert validation["first_image_type"] == "TRADINGVIEW_MARKET_CHART"
    assert not validation.get("cached_chart_fallback_causes")


# ---------------------------------------------------------------------------
# R2 #10: page links are our own Substack; "official schedule" only for official hosts
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://capitalchronicle-preview.r2.dev/p/theme",
    "https://capitalchronicle.web.app/p/theme",
    "https://capitalchronicle.onrender.com/p/theme",
    "https://othernewsletter.substack.com/p/theme",
])
def test_r2_10_borrowed_hosts_are_not_page_links(url):
    with pytest.raises(ValueError, match="ATTENTION_MAP_PAGE_LINK_NOT_ALLOWED"):
        attention.require_page_link(url)


def test_r2_10_a_bad_page_link_drops_its_theme_and_rows_name_their_source_honestly():
    assert attention.require_page_link("https://capitalchronicle.substack.com/p/fed-boj-usdjpy-dec-6")
    with pytest.raises(ValueError, match="PREVIEW_HOST_LINK_FORBIDDEN"):
        attention.require_page_link("https://fatcat2109.github.io/capital-chronicle-preview/theme")
    public = attention.project_public_register(sample_register(SUN_6_DEC), as_of_utc=SUN_6_DEC)
    section = attention.render_weekly_section(
        public, page_links={"fed-boj-usdjpy": "https://capitalchronicle.onrender.com/p/theme"}, as_of_utc=SUN_6_DEC)
    assert "fed-boj-usdjpy" not in section["top_theme_ids"]
    assert "onrender" not in section["markdown"]
    assert section["dropped_themes"][0]["cause"] == "ATTENTION_MAP_PAGE_LINK_NOT_ALLOWED"
    assert attention.source_label("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm") == "official schedule"
    assert attention.source_label("https://www.boj.or.jp/en/mopo/mpmdeci/index.htm") == "official schedule"
    assert attention.source_label("https://www.mof.go.jp/english/policy/index.htm") == "official schedule"
    assert attention.source_label("https://nvidianews.nvidia.com/") == "source"
    assert attention.source_label("https://www.reuters.com/markets/") == "source"


# ---------------------------------------------------------------------------
# R2 #11: base, bull and bear cases, printed in that order
# ---------------------------------------------------------------------------

def test_r2_11_bull_and_bear_required_and_cases_print_base_bull_bear_then_others():
    raw = sample_register(SUN_6_DEC)
    base, bull, bear = raw["themes"][0]["branches"]
    alternative = {"kind": "alternative", "summary": "A carry unwind overpowers the yield gap.",
                   "probability_pct": 5, "probability_source": "capital_chronicle",
                   "invalidation": "Equity volatility stays contained."}
    raw["themes"][0]["branches"] = [alternative, bear, base, bull]
    raw["themes"][1]["branches"] = raw["themes"][1]["branches"][:1] + raw["themes"][1]["branches"][2:]
    public = attention.project_public_register(raw, as_of_utc=SUN_6_DEC)
    assert [b["kind"] for b in public["themes"][0]["branches"]] == ["base", "bull", "bear", "alternative"]
    assert {"theme_id": "ai-capex-nasdaq", "cause": "ATTENTION_MAP_BULL_AND_BEAR_CASES_REQUIRED:ai-capex-nasdaq"} \
        in public["dropped_themes"]
    block = attention.render_weekly_section(public, as_of_utc=SUN_6_DEC)["markdown"].split("###")[1]
    order = [block.index(label) for label in ("Base case", "Bull case", "Bear case", "Alternative case")]
    assert order == sorted(order)


# ---------------------------------------------------------------------------
# R2 #12: a chart at registration, the held page on a re-run, the register for daily lines
# ---------------------------------------------------------------------------

def test_r2_12_registration_needs_a_chart_and_a_rerun_gets_the_held_page(tmp_path):
    public = attention.project_public_register(sample_register(THU_3_DEC), as_of_utc=THU_3_DEC)
    theme = public["themes"][0]
    store = ContentOpsDurableStore(tmp_path / "pages.sqlite3")
    bare = attention.render_theme_page(theme, as_of_utc=THU_3_DEC)
    with pytest.raises(ValueError, match="CC817_THEME_PAGE_CHART_REQUIRED"):
        attention.register_theme_page(store, bare, output_dir=tmp_path / "pages")
    page = attention.render_theme_page(theme, as_of_utc=THU_3_DEC,
                                       chart_asset=_tv_asset(tmp_path / "tv", theme["lead_market"]))
    stored = attention.register_theme_page(store, page, output_dir=tmp_path / "pages")
    redraft = deepcopy(page)
    redraft["native_payload"]["body_markdown"] = redraft["native_payload"]["body_markdown"].replace(
        "## Scenarios", "## Scenarios (re-drafted)")
    assert attention.register_theme_page(store, redraft, output_dir=tmp_path / "pages") == stored


def test_r2_12_daily_lines_are_checked_against_the_register(tmp_path, pack):
    public = attention.project_public_register(sample_register(THU_3_DEC), as_of_utc=THU_3_DEC)
    url = "https://capitalchronicle.substack.com/p/fed-boj-usdjpy-dec-3"
    entries = [
        {"theme_name": "Fed and Bank of Japan rate gap", "date_et": "December 3, 2026",
         "summary": "Refreshed causal chains after Wednesday US close", "canonical_url": url},
        {"theme_id": "leak", "theme_name": "Fed and Bank of Japan rate gap", "summary": X_LIST_CANARY,
         "canonical_url": url},
        {"theme_id": "unbound", "theme_name": "US real yields and gold demand",
         "summary": "Base case odds rose 77.7 points", "canonical_url": url},
    ]
    dropped = []
    text = attention.render_daily_wrap_theme_updates(entries, public_register=public, dropped=dropped)
    assert text.count("\n") == 0 and "Refreshed causal chains" in text
    assert [(d["theme_id"], d["cause"].split(":")[0]) for d in dropped] == [
        ("leak", "PLAN_ANALYSIS_PRIVATE_X_LIST_FORBIDDEN"), ("unbound", "ATTENTION_MAP_UNBOUND_FIGURE")]

    daily = deepcopy(pack)
    daily["attention_map_updates"] = entries
    daily["attention_map_updates_register"] = sample_register(THU_3_DEC)
    daily["source_pack_as_of_utc"] = THU_3_DEC.isoformat()
    article, _ = wrap_editorial.article_for(daily, wrap_editorial.draft(daily, tmp_path / "daily", call=select_first))
    assert "Refreshed causal chains after Wednesday US close" in article["substack_body_markdown"]
    assert X_LIST_CANARY not in article["substack_body_markdown"]
    assert {g["theme_id"] for g in _gaps(article)} == {"leak", "unbound"}


# ---------------------------------------------------------------------------
# R2 #13: the owner stays anonymous
# ---------------------------------------------------------------------------

def test_r2_13_jim_is_refused_in_public_copy():
    with pytest.raises(ValueError, match="PLAN_ANALYSIS_PRIVATE_ACCOUNT_OR_SIZE_FORBIDDEN"):
        pages.public_filter("Jim's view is that yields rise.")
    assert guard.public_execution_copy_forbidden("Jim expects a rally.") is True
    assert guard.public_execution_copy_forbidden("Yields rose after the jobs report.") is False
    assert pages.public_filter("Jimmy Lai's case weighs on Hong Kong sentiment.")["status"] == "PASS"


# ---------------------------------------------------------------------------
# R4A #1: a reworded base summary is no flip
# ---------------------------------------------------------------------------

def test_r4a_1_flip_comes_only_from_structured_fields(tmp_path):
    ledger_path = tmp_path / "ledger.json"
    hi.seed_ledger_from_map(_live_map(T0), as_of_utc=T0, ledger_path=ledger_path)
    t1 = T0 + timedelta(minutes=15)
    reworded = _live_map(t1)
    reworded["themes"][0]["branches"][0]["summary"] = (
        "Rate differential widens, as the Fed holds firm and the Bank of Japan stays gradual!")
    result = hi.poll_live_attention_map(reworded, now_utc=t1, ledger_path=ledger_path)
    assert result["status"] == "NO_MATERIAL_SHIFT" and result["emitted_flashes"] == []

    t2 = T0 + timedelta(minutes=30)
    flipped = _live_map(t2)
    flipped["themes"][0]["active_branch_id"] = "fed-boj-usdjpy_bear"
    result = hi.poll_live_attention_map(flipped, now_utc=t2, ledger_path=ledger_path)
    assert [f["primary_reason"] for f in result["emitted_flashes"]] == [hi.TRIGGER_BRANCH_FLIPPED]


# ---------------------------------------------------------------------------
# R4A #2: the session pulse needs a fresh map and prints the map's own clock
# ---------------------------------------------------------------------------

def test_r4a_2_pulse_age_limit_own_clock_and_future_catalyst(tmp_path, pack):
    raw = _live_map(T0)
    raw["themes"][0]["decision_points"].append({
        "id": "dp-claims", "title": "US weekly jobless claims", "at_utc": (T0 - timedelta(hours=1)).isoformat()})
    with pytest.raises(ValueError, match="MARKET_FORCES_LIVE_MAP_STALE"):
        hi.render_session_sync_pulse(raw, session=hi.SESSION_PRE_US, as_of_utc=T0 + timedelta(minutes=90))
    projected = hi.project_live_attention_map(raw, as_of_utc=T0)["public_register"]
    with pytest.raises(ValueError, match="ATTENTION_MAP_REGISTER_STALE"):
        hi.render_session_sync_pulse(projected, session=hi.SESSION_PRE_US, as_of_utc=T0 + timedelta(minutes=90))

    later = T0 + timedelta(minutes=30)
    pulse = hi.render_session_sync_pulse(raw, session=hi.SESSION_PRE_US, as_of_utc=later)
    assert pulse["as_of_et"] == et(T0) and pulse["map_as_of_utc"] == T0.isoformat()
    assert f"Market forces snapshot as of {et(T0)}." in pulse["markdown"]
    assert et(later) not in pulse["markdown"]
    first = pulse["markdown"].split("\n- ")[1]
    assert "Next catalyst: Wed 9 Dec" in first and "jobless claims" not in first

    # In the wrap the stale pulse is left out with its cause; the wrap stands.
    daily = deepcopy(pack)
    daily["session_sync_pulse"] = {"register": raw, "session": hi.SESSION_PRE_US,
                                   "as_of_utc": (T0 + timedelta(minutes=90)).isoformat()}
    article, _ = wrap_editorial.article_for(daily, wrap_editorial.draft(daily, tmp_path / "daily", call=select_first))
    assert "Session-sync market forces" not in article["substack_body_markdown"]
    assert [g["cause"] for g in _gaps(article)] == ["MARKET_FORCES_LIVE_MAP_STALE"]


# ---------------------------------------------------------------------------
# R4A #3: no "Pre-US Cash Open" pulse on the Sunday wrap
# ---------------------------------------------------------------------------

def test_r4a_3_sunday_wrap_carries_no_pre_us_pulse(tmp_path, pack):
    with pytest.raises(ValueError, match="MARKET_FORCES_SESSION_WINDOW_NONE"):
        hi.render_session_sync_pulse(_live_map(SUN_6_DEC), session=None, as_of_utc=SUN_6_DEC)
    weekly = _weekly_pack(pack, sample_register(SUN_6_DEC))
    weekly["session_sync_pulse"] = {"register": _live_map(SUN_6_DEC), "as_of_utc": SUN_6_DEC.isoformat()}
    article, _ = wrap_editorial.article_for(weekly, wrap_editorial.draft(weekly, tmp_path / "weekly", call=select_first))
    body = article["substack_body_markdown"]
    assert body.startswith("## The week ahead: what the market is watching")
    assert "Pre-US Cash Open" not in body and "session_sync_pulse" not in article
    assert {"part": "session_sync_pulse", "cause": "MARKET_FORCES_SESSION_WINDOW_NONE"} in _gaps(article)


# ---------------------------------------------------------------------------
# R4A #4: market-implied drift on CC-807's own-source branches is caught cumulatively
# ---------------------------------------------------------------------------

def test_r4a_4_cc807_shape_market_implied_drift_triggers_at_10pp(tmp_path):
    """R4A #4 was not reproduced: the branch's market-implied number is kept whatever its source.

    This pins it on the CC-807 shape (every branch `capital_chronicle`, no 15-minute delta).
    """
    def cc807_shape(as_of, base_market_pct):
        live = _live_map(as_of)
        for theme in live["themes"]:
            theme["live_state"]["max_odds_delta_15m_pp"] = 0.0
            for branch in theme["branches"]:
                branch["probability_source"] = "capital_chronicle"
                branch["cc_probability_pct"] = float(branch["probability_pct"])
                branch.setdefault("market_implied_probability_pct", 23.0)
                for key in ("market_implied_delta_15m_pp", "market_implied_delta_1h_pp"):
                    branch.pop(key, None)
        live["themes"][0]["branches"][0]["market_implied_probability_pct"] = base_market_pct
        return live

    ledger_path = tmp_path / "ledger.json"
    hi.seed_ledger_from_map(cc807_shape(T0, 62.0), as_of_utc=T0, ledger_path=ledger_path)
    statuses = []
    for tick, pct in enumerate((66.0, 70.0, 73.0), start=1):
        now = T0 + timedelta(minutes=15 * tick)
        result = hi.poll_live_attention_map(cc807_shape(now, pct), now_utc=now, ledger_path=ledger_path)
        statuses.append(result["status"])
    assert statuses == ["NO_MATERIAL_SHIFT", "NO_MATERIAL_SHIFT", "MATERIAL_SHIFTS_EMITTED"]
    flash = result["emitted_flashes"][0]
    assert flash["primary_reason"] == hi.TRIGGER_PROBABILITY_SHIFT
    body = flash["flash_page"]["native_payload"]["body_markdown"]
    assert "Market-implied pricing on the base case shifted materially higher." in body
    assert "73" not in body and "62" not in body


# ---------------------------------------------------------------------------
# R4A #5: an X-feed P1 never stops the private summary
# ---------------------------------------------------------------------------

def test_r4a_5_x_feed_p1_text_moves_to_diagnostics_and_display_hygiene_replaces_not_aborts(tmp_path):
    from datetime import datetime, timezone

    now = datetime(2026, 11, 29, 8, 10, tzinfo=timezone.utc)
    raw_p1 = ("X-list feed P1: 3 consecutive capture failures; latest cause "
              "CDP_UNAVAILABLE:CDP_TARGET_DISCOVERY_TIMEOUT:TimeoutError")
    feed = tmp_path / "x_list_feed_v1.json"
    feed.write_text(json.dumps({
        "schema_version": "contentops.x_list_feed.v1", "generated_at_utc": "2026-11-29T08:09:00Z",
        "window_hours": 24.0, "row_count": 0, "capture": {"state": "FAILING"},
        "health": {"state": "P1", "stale": True, "failure_streak": 3, "p1": {"plain": raw_p1}},
    }), encoding="utf-8")
    header = summary_mod.read_x_list_feed_header(feed, now_dt=now)
    assert header["p1_active"] is True
    assert header["p1_summary"] == summary_mod.X_FEED_P1_PLAIN
    assert header["diagnostics"]["p1_plain"] == raw_p1
    summary_mod.assert_clean_primary_display({"x_list_feed": header})

    scrubbed, replaced = summary_mod.scrub_primary_display({
        "panel": {"note": "Reader said CDP_UNAVAILABLE again"}, "diagnostics": {"raw": "CDP_UNAVAILABLE"}})
    assert scrubbed["panel"]["note"] == summary_mod.DISPLAY_HYGIENE_PLACEHOLDER
    assert scrubbed["diagnostics"]["raw"] == "CDP_UNAVAILABLE"
    assert replaced == [{"path": "$.panel.note", "enum": "CDP_UNAVAILABLE"}]
    summary_mod.assert_clean_primary_display(scrubbed)


# ---------------------------------------------------------------------------
# R4A #6: audience medians withheld below five posts
# ---------------------------------------------------------------------------

def test_r4a_6_audience_median_withheld_for_fewer_than_five_posts():
    desk_state = {"sections": {"score": {"data": {
        "calls_ledger": {"total": 113, "with_result_record": 97},
        "audience": {"rows": [
            {"type": "Note", "platform": "threads", "median_views": 251, "n": 3},
            {"type": "Note", "platform": "telegram", "median_views": 420, "n": 5},
            {"type": "Note", "platform": "x", "median_views": 80, "n": 1},
            {"type": "Note", "platform": "discord", "median_views": None, "n": 0, "cause": "VIEWS_UNSUPPORTED"},
        ]},
    }}}}
    audience = summary_mod._build_audience_and_calls_section(desk_state)["audience_7d"]
    rows = {row["platform"]: row for row in audience["rows"]}
    assert rows["threads"]["display"] == "withheld (n=3)" and rows["threads"]["median_views"] is None
    assert rows["x"]["display"] == "withheld (n=1)"
    assert rows["telegram"]["display"] == "420" and rows["telegram"]["median_views"] == 420
    assert audience["platforms_with_views"] == ["telegram"]
    assert audience["pill"]["label"] == "7d Views · 1 Platform"
    assert "251" not in json.dumps(audience)


# ---------------------------------------------------------------------------
# Follow-up b (Codex pre-review of 7dfd83da, 30 Nov 2026)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["Gold rallies to 2,050 before the meeting.", "Gold falls to 1,985.5 on the data."])
def test_b1_a_separated_or_decimal_number_is_never_a_year(bad):
    assert attention.price_destination(bad)
    with pytest.raises(ValueError, match="ATTENTION_MAP_PRICE_DESTINATION_FORBIDDEN"):
        attention.validate_attention_map_copy(bad, require_notice=False)


@pytest.mark.parametrize("good", ["Rate cuts are priced by 2027.", "The easing cycle runs into 2027."])
def test_b1_a_real_year_still_passes(good):
    assert attention.price_destination(good) is None
    assert attention.validate_attention_map_copy(good, require_notice=False)["status"] == "PASS"


def test_b2_every_public_path_refuses_a_missing_clock(tmp_path, pack):
    raw = _live_map(T0)
    public = attention.project_public_register(sample_register(THU_3_DEC), as_of_utc=THU_3_DEC)
    with pytest.raises(ValueError, match="ATTENTION_MAP_CLOCK_REQUIRED"):
        attention.require_fresh_register(public, as_of_utc=None)
    with pytest.raises(ValueError, match="ATTENTION_MAP_REGISTER_CLOCK_REQUIRED"):
        attention.require_fresh_register({**public, "as_of_utc": None}, as_of_utc=THU_3_DEC)
    with pytest.raises(ValueError, match="ATTENTION_MAP_CLOCK_REQUIRED"):
        attention.render_weekly_section(public)
    with pytest.raises(ValueError, match="MARKET_FORCES_LIVE_MAP_CLOCK_REQUIRED"):
        hi.project_live_attention_map(raw, as_of_utc=None)
    with pytest.raises(ValueError, match="MARKET_FORCES_LIVE_MAP_CLOCK_REQUIRED"):
        hi.load_live_attention_map(raw, as_of_utc=None)
    with pytest.raises(ValueError, match="MARKET_FORCES_PULSE_CLOCK_REQUIRED"):
        hi.render_session_sync_pulse(raw, session=hi.SESSION_PRE_US)
    pulse = hi.render_session_sync_pulse(raw, session=hi.SESSION_PRE_US, as_of_utc=T0)
    with pytest.raises(ValueError, match="SESSION_SYNC_PULSE_CLOCK_REQUIRED"):
        hi.validate_session_sync_pulse({**pulse, "as_of_utc": None}, register_or_public=raw)

    # In the wraps: no source_pack_as_of_utc leaves the part out with its cause; the wrap stands.
    weekly = _weekly_pack(pack, sample_register(SUN_6_DEC))
    weekly.pop("source_pack_as_of_utc")
    article, _ = wrap_editorial.article_for(weekly, wrap_editorial.draft(weekly, tmp_path / "w", call=select_first))
    assert "The week ahead: what the market is watching" not in article["substack_body_markdown"]
    assert {"part": "weekly_section", "cause": "ATTENTION_MAP_SOURCE_PACK_CLOCK_REQUIRED"} in _gaps(article)
    daily = deepcopy(pack)
    daily.pop("source_pack_as_of_utc", None)
    daily["session_sync_pulse"] = {"register": raw, "session": hi.SESSION_PRE_US}
    daily["attention_map_updates"] = [{"theme_name": "Fed and Bank of Japan rate gap",
                                       "summary": "Refreshed causal chains after Wednesday US close",
                                       "canonical_url": "https://capitalchronicle.substack.com/p/fed-boj-usdjpy-dec-3"}]
    daily["attention_map_updates_register"] = sample_register(THU_3_DEC)
    article, _ = wrap_editorial.article_for(daily, wrap_editorial.draft(daily, tmp_path / "d", call=select_first))
    assert "Session-sync market forces" not in article["substack_body_markdown"]
    assert "## Theme updates" not in article["substack_body_markdown"]
    causes = {(g["part"], g["cause"]) for g in _gaps(article)}
    assert ("session_sync_pulse", "MARKET_FORCES_PULSE_CLOCK_REQUIRED") in causes
    assert ("daily_theme_updates", "ATTENTION_MAP_SOURCE_PACK_CLOCK_REQUIRED") in causes


def test_b3_earliest_future_dated_point_beats_an_undated_condition_listed_first():
    theme = {"decision_points": [
        {"id": "watch", "title": "Intervention watch", "dated": False, "at_utc": None, "scheduled_date": None,
         "watch_condition": "Ministry of Finance confirms intervention"},
        {"id": "boj", "title": "Bank of Japan statement", "dated": True, "at_utc": "2026-12-18T03:00:00+00:00"},
        {"id": "fomc", "title": "FOMC decision", "dated": True, "at_utc": "2026-12-09T19:00:00+00:00"},
        {"id": "cpi", "title": "US CPI", "dated": True, "scheduled_date": "2026-12-10", "at_utc": None},
        {"id": "past", "title": "US payrolls", "dated": True, "at_utc": "2026-12-04T13:30:00+00:00"},
    ]}
    assert attention.next_decision_point(theme, SUN_6_DEC)["id"] == "fomc"
    assert attention.next_decision_point(theme, "2026-12-09T20:00:00+00:00")["id"] == "cpi"
    assert attention.next_decision_point(theme, "2026-12-19T00:00:00+00:00")["id"] == "watch"
    assert attention.next_decision_point({"decision_points": []}, SUN_6_DEC) is None

    # An already-projected register with the undated condition first still names the dated event.
    raw = sample_register(THU_3_DEC)
    raw["themes"][0]["decision_points"].append(
        {"id": "dp-watch", "title": "Intervention watch", "watch_condition": "Ministry of Finance confirms intervention"})
    public = attention.project_public_register(raw, as_of_utc=THU_3_DEC)
    public["themes"][0]["decision_points"].reverse()
    assert public["themes"][0]["decision_points"][0]["id"] == "dp-watch"
    block = attention.render_weekly_section(public, as_of_utc=SUN_6_DEC)["markdown"].split("###")[1]
    assert "Next decision point: Wed 9 Dec, 2:00 PM ET — FOMC policy decision." in block


def test_b_no_public_payload_carries_private_register_fields(tmp_path, pack):
    """The reviewer's question: the article record, run context and native payloads hold display fields only."""
    raw = _live_map(SUN_6_DEC)
    raw["themes"][0]["branch_flipped"] = True
    raw["themes"][0]["branch_flip_at_utc"] = "2026-12-05T14:00:00Z"
    weekly = _weekly_pack(pack, raw)
    folder = tmp_path / "wrap"
    store = ContentOpsDurableStore(tmp_path / "store.sqlite3")
    wrap_job.stage(store, weekly, wrap_editorial.draft(weekly, folder, call=select_first), folder,
                   media=lambda pack, article, markets, folder: (article, []))
    private_keys = ("prepared_responses", "surprise_map", "x_list_posts", "wire_headlines", "open_positions",
                    "priced_in_gap", "linked_odds_markets", "public_boundary_notice", "live_state", "_private_texts",
                    "market_implied", "cc_probability_pct", "branch_id", "active_branch_id", "branch_flip_marker",
                    "branch_flipped", "dropped_themes", "projection_notes", wrap_editorial.ATTENTION_INTERNAL_KEY)
    private_values = ("279805139", "Kalshi private market title", X_LIST_CANARY, "INTERNAL_NUMBERS_ONLY",
                      "Private Bloomberg wire copy", "fed-boj-usdjpy_base", "2026-12-05T14:00:00")
    manifest = json.loads((folder / "article_manifest_v1.json").read_text(encoding="utf-8"))
    assert manifest["substack_body_markdown"].startswith("## The week ahead: what the market is watching")
    assert manifest["attention_map_register"]["themes"] and manifest["attention_map_social_theme_ids"]
    for name in ("article_manifest_v1.json", "run_context_v1.json", "native_derivative_previews_v1.json"):
        text = (folder / name).read_text(encoding="utf-8")
        for needle in private_keys + private_values:
            assert needle not in text, (name, needle)
    internal = json.loads((folder / wrap_editorial.ATTENTION_INTERNAL_FILE).read_text(encoding="utf-8"))
    assert X_LIST_CANARY in internal["private_texts"] and "projection_notes" in internal
