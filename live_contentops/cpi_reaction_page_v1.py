"""CC-425: carry Data's CPI tables through the existing article consumer.

The writer supplies the argument. Structured tables retain the producer's cells;
this module computes no return, surprise, forecast or outcome and sends no post.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter

RECORD_ID = "report:cc-cpi-reactions-since-2024"
TOKEN = "[[CPI_REACTION_TABLES]]"
POLICY = "CC425_CPI_REACTION_PAGE_V1"
LINK_POLICY = "CC425_CONFIRMED_REFERENCE_LINK_V1"
TITLE = "What gold, the euro and the S&P did after each CPI since 2024"


def descriptive_reference_page(article, documents=None):
    """CC-425's 12 Nov publish-through-October direction needs no invented odds."""
    binding = article.get("cpi_reaction_page") or {}
    if (binding.get("policy") != POLICY or binding.get("record_id") != RECORD_ID
            or article.get("title") != TITLE or article.get("scenario_analysis")
            or article.get("social_scenarios")):
        return False
    validate_bound_tables(article)
    if documents is not None:
        sources = [d for d in documents if (d.get("cpi_reaction_page") or {}).get("record_id") == RECORD_ID]
        if len(sources) != 1:
            raise ValueError("CPI_REACTION_SOURCE_AMBIGUOUS")
        projection = sources[0]["cpi_reaction_page"]
        if any(binding.get(k) != projection.get(k) for k in
               ("policy", "record_id", "export_bytes_sha256", "source_body_sha256")):
            raise ValueError("CPI_REACTION_SOURCE_CHANGED")
    return True


def reference_link_revision(store, *, run_id, proposal, result):
    """Append one checked canonical link to an exact confirmed CPI post."""
    from copy import deepcopy
    from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
    from live_contentops.native_desktop_editorial_v1 import native_review_revision
    if (proposal.get("policy") != LINK_POLICY or proposal.get("run_id") != run_id
            or proposal.get("owner_authority_ref") != "human:BACKLOG_CC425"
            or proposal.get("base_result_sha256") != sha256_of(result)
            or proposal.get("prior_revision") != native_review_revision(result)
            or proposal.get("source_sha256") != sha256_of(result.get("evidence", []))):
        raise ValueError("CPI_REFERENCE_LINK_ORIGINAL_CHANGED")
    if "cpi" not in (str(result.get("article", {}).get("title", "")) + run_id).casefold():
        raise ValueError("CPI_REFERENCE_LINK_CPI_POST_REQUIRED")
    identity = proposal.get("objects", {}).get("substack") or {}
    original = store.get_platform_dispatch(identity.get("dispatch_id")) or {}
    target = store.get_platform_dispatch(proposal.get("reference_dispatch_id")) or {}
    if (set(proposal.get("objects", {})) != {"substack"}
            or original.get("status") != "DISPATCH_CONFIRMED"
            or any(original.get(k) != identity.get(k) for k in
                   ("message_id", "platform", "public_object_id", "public_object_url"))
            or target.get("platform") != "substack" or target.get("status") != "DISPATCH_CONFIRMED"
            or target.get("public_object_url") != proposal.get("reference_url")
            or not re.fullmatch(r"https://capitalchronicle\.substack\.com/p/[a-zA-Z0-9-]+", str(proposal.get("reference_url")))):
        raise ValueError("CPI_REFERENCE_LINK_CONFIRMED_OBJECTS_REQUIRED")
    message = store.get_outbox_message(target["message_id"])
    if not message:
        raise ValueError("CPI_REFERENCE_LINK_TARGET_NOT_BOUND")
    import json
    from live_contentops.article_publication_quality_v1 import article_inputs
    article, _, _ = article_inputs(json.loads(message["payload"]))
    if (article.get("cpi_reaction_page") or {}).get("record_id") != RECORD_ID:
        raise ValueError("CPI_REFERENCE_LINK_TARGET_NOT_CPI_PAGE")
    validate_bound_tables(article)
    suffix = "\n\n## Historical CPI comparisons\n\n[Compare the market reactions in our CPI history tables](" + proposal["reference_url"] + ")."
    before = result["article"]["substack_body_markdown"]
    if (proposal.get("body_before") != before or proposal["reference_url"] in before
            or proposal.get("body_after") != before.rstrip() + suffix):
        raise ValueError("CPI_REFERENCE_LINK_APPEND_ONLY_REQUIRED")
    view = deepcopy(result)
    view["article"]["substack_body_markdown"] = proposal["body_after"]
    return view

# CC-468 extends the same table consumer. CPI's issued projection and policy
# retain their exact shape; new families carry their own source identity.
EVENT_PAGES = {
    "CPI": {"record_id": RECORD_ID, "title": TITLE},
    "NFP": {"record_id": "report:cc-nfp-reactions-since-2024",
            "title": "What gold, the euro and the S&P did after each payrolls release"},
    "FOMC": {"record_id": "report:cc-fomc-reactions-since-2024",
             "title": "What gold, the euro and the S&P did after each Fed decision"},
    "PPI": {"record_id": "report:cc-ppi-reactions-since-2024",
            "title": "What gold, the euro and the S&P did after each PPI release"},
}


def event_family(record_id):
    return next((family for family, spec in EVENT_PAGES.items()
                 if spec["record_id"] == record_id), None)

# Reader names only. Exact vendor instruments remain in the source binding.
# CC-024: Yahoo Finance series are excluded from public projections; CC_HELD_CFD:* and
# DUKASCOPY:USATECH.IDX/USD map to compliant reader names with zero "CFD" leaks.
LABELS = {
    "DUKASCOPY:USA500.IDX/USD": "Dukascopy S&P 500 index",
    "DUKASCOPY:USATECH.IDX/USD": "Dukascopy Nasdaq 100 index",
    "DUKASCOPY:EUR/USD": "Dukascopy EUR/USD",
    "DUKASCOPY:USD/JPY": "Dukascopy USD/JPY",
    "DUKASCOPY:XAU/USD": "Dukascopy gold/USD",
    "HISTDATA:SPXUSD": "HistData S&P 500 index",
    "HISTDATA:USDJPY": "HistData USD/JPY",
    "HISTDATA:XAUUSD": "HistData gold/USD",
    "BINANCE:BTCUSDT": "Binance Bitcoin/USDT",
    "CC_HELD_CFD:XAUUSD": "Capital Chronicle held gold price proxy",
    "CC_HELD_CFD:US500": "Capital Chronicle held S&P 500 price proxy",
    "CC_HELD_CFD:EURUSD": "Capital Chronicle held EUR/USD price proxy",
    "CC_HELD_CFD:USDJPY": "Capital Chronicle held USD/JPY price proxy",
    "CC_HELD_CFD:USOIL": "Capital Chronicle held WTI oil price proxy",
    "CC_HELD_CFD:BTCUSD": "Capital Chronicle held Bitcoin price proxy",
    "CC_HELD_CFD:USTEC": "Capital Chronicle held Nasdaq 100 price proxy",
    "CPI_HEADLINE_MOM": "Headline CPI, monthly",
    "CPI_CORE_MOM": "Core CPI, monthly",
    "FEWER_THAN_12_PRIOR_SURPRISES": "too few earlier forecast errors",
    "ZERO_DISPERSION": "no earlier error dispersion",
    "CONSENSUS_NOT_HELD_FOR_RELEASE": "forecast unavailable",
    "ACTUAL_NOT_HELD_FOR_RELEASE": "first print unavailable",
    "PRE_RELEASE_ENDPOINT_ABSENT": "release baseline unavailable",
    "EXACT_ENDPOINT_ABSENT": "exact endpoint unavailable",
    "next_session_close": "Next close",
    "session_close": "Close",
    "UNCLASSIFIED": "Unclassified",
    "IN_LINE": "In line",
    "HOT": "Hot",
    "COOL": "Cool",
    "XAUUSD": "Gold",
    "US500": "S&P 500",
    "EURUSD": "EUR/USD",
    "USDJPY": "USD/JPY",
    "USOIL": "WTI oil",
    "BTCUSD": "Bitcoin",
    "USTEC": "Nasdaq 100",
}
PUBLIC_LABELS = {
    "PRE_RELEASE_CAPTURE": "forecast saved before release",
    "RETAINED_LATER_OBSERVATION": "forecast retrieved later",
    "UNAVAILABLE": "Unavailable",
}
_YAHOO_TABLE_ROW_RE = re.compile(
    r"YAHOO_FINANCE:|YAHOO_UNADJUSTED_CHART_OHLC:|YFINANCE:|yahoo\s+finance|\byahoo\b|\byfinance\b",
    re.I,
)
_PUBLIC_EXTERNAL_PROVIDERS = {
    "HISTDATA": "HistData",
    "DUKASCOPY": "Dukascopy",
    "BINANCE": "Binance",
    "US_TREASURY": "US Treasury",
}
_HELD_DATA_PREFIXES = frozenset({
    "CC_HELD_CFD",
    "NATIVE_BROKER",
    "NATIVE_DAILY_ROUTE",
    "EXNESS",
    "EXNESS_DEMO",
    "DESK_ODDS",
    "MT5_DEMO_CAPTURE",
})
_HELD_SERIES_TOKEN_RE = re.compile(
    r"(?<![\w])(?:(CC_HELD_CFD|EXNESS_DEMO|EXNESS|DESK_ODDS|MT5_DEMO_CAPTURE):([A-Za-z0-9_./=-]+)"
    r"|(NATIVE_BROKER|NATIVE_DAILY_ROUTE)(?::([A-Za-z0-9_./=-]+))?)(?![\w])",
    re.I,
)
_PROVIDER_SERIES_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]{1,31}):([A-Za-z0-9][A-Za-z0-9_./=-]*)"
)
_FORBIDDEN_PUBLIC_COPY_RE = re.compile(
    r"(?:exness|mt5|yahoo|yfinance|(?<![a-z])cfd(?![a-z])|(?<![a-z])broker(?![a-z]))",
    re.I,
)
_MARKET_DISPLAY_TO_KEY = {
    LABELS[k].casefold(): k
    for k in ("XAUUSD", "US500", "EURUSD", "USDJPY", "USOIL", "BTCUSD", "USTEC")
}


def _rewrite_held_series_match(match: re.Match) -> str:
    sym = (match.group(2) or match.group(4) or "").strip()
    if sym:
        direct = LABELS.get(f"CC_HELD_CFD:{sym.upper()}")
        if direct:
            return direct
        mapped_key = _MARKET_DISPLAY_TO_KEY.get(sym.casefold())
        if mapped_key and f"CC_HELD_CFD:{mapped_key}" in LABELS:
            return LABELS[f"CC_HELD_CFD:{mapped_key}"]
    return "Held market data"


def _rewrite_provider_series_match(match: re.Match) -> str:
    prefix_raw, sym = match.group(1), match.group(2)
    prefix = prefix_raw.upper()
    if prefix in {"HTTP", "HTTPS", "URN", "MAILTO", "SOURCE"}:
        return match.group(0)
    if "YAHOO" in prefix or "YFINANCE" in prefix or "yahoo" in sym.casefold() or "yfinance" in sym.casefold():
        raise ValueError("CC024_YAHOO_PUBLIC_COPY_FORBIDDEN")
    if prefix in _PUBLIC_EXTERNAL_PROVIDERS:
        return f"{_PUBLIC_EXTERNAL_PROVIDERS[prefix]} {LABELS.get(sym.upper(), sym)}"
    raise ValueError(f"CPI_REACTION_UNALLOWED_SERIES_PROVIDER:{prefix}")


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tables(text):
    """Contiguous Markdown tables, with no interpretation of numeric cells."""
    return re.findall(r"(?m)^\|[^\n]*(?:\n\|[^\n]*)+", text)


def _filter_yahoo_table(table_md):
    """Exclude Yahoo Finance data rows from a Markdown table; return (table_or_None, excluded_count)."""
    lines = table_md.splitlines()
    if len(lines) < 2:
        return table_md, 0
    header, separator, data_rows = lines[0], lines[1], lines[2:]
    kept, excluded = [], 0
    for row in data_rows:
        if _YAHOO_TABLE_ROW_RE.search(row):
            excluded += 1
        else:
            kept.append(row)
    if excluded and not kept:
        return None, excluded
    return "\n".join([header, separator, *kept]), excluded


def reader_names(text, *, final_copy=False):
    # First rewrite held/broker prefixes (EXNESS:*, EXNESS_DEMO:*, MT5_DEMO_CAPTURE:*,
    # CC_HELD_CFD:*, NATIVE_BROKER, NATIVE_DAILY_ROUTE, DESK_ODDS:*) before short market
    # symbol expansion so compound tokens never become e.g. "EXNESS:Gold".
    text = _HELD_SERIES_TOKEN_RE.sub(_rewrite_held_series_match, text)
    mapping = {**LABELS, **(PUBLIC_LABELS if final_copy else {})}
    # Replace longest keys first so compound series ids (e.g. DUKASCOPY:USATECH.IDX/USD)
    # always resolve before short market symbols (e.g. USTEC).
    for old in sorted(mapping, key=len, reverse=True):
        new = mapping[old]
        text = re.sub(r"(?<![\w])" + re.escape(old) + r"(?![\w])", lambda _: new, text)
    # Enforce explicit public external provider allowlist on any remaining PREFIX:SYMBOL token.
    text = _PROVIDER_SERIES_TOKEN_RE.sub(_rewrite_provider_series_match, text)
    if re.search(r"yahoo|yfinance", text, re.I):
        raise ValueError("CC024_YAHOO_PUBLIC_COPY_FORBIDDEN")
    if _FORBIDDEN_PUBLIC_COPY_RE.search(text):
        raise ValueError("RES4_FORBIDDEN_PUBLIC_TOKEN")
    return text


def record_projection(record):
    family = event_family(record["binding"]["record_id"])
    if family is None:
        return None
    field = next((f for f in record["binding"]["fields"]
                  if f["field_path"] == "/sections/reaction-tables/body_markdown"), None)
    if not field or not isinstance(field.get("value"), str):
        raise ValueError("CPI_REACTION_SOURCE_TABLE_REQUIRED")
    body = field["value"]
    blocks = []
    excluded_yahoo_rows = 0
    heading = "Market reactions"
    for part in re.split(r"(?m)(^## [^\n]+$)", body):
        if part.startswith("## "):
            heading = part[3:]
        else:
            for t in tables(part):
                filtered, dropped = _filter_yahoo_table(t)
                excluded_yahoo_rows += dropped
                if filtered is None:
                    continue
                blocks.append({
                    "heading": heading,
                    "markdown": reader_names(filtered),
                    "source_table_sha256": digest(t),
                })
    if not blocks:
        raise ValueError("CPI_REACTION_SOURCE_TABLE_REQUIRED")
    result = {"policy": POLICY, "record_id": record["binding"]["record_id"],
            "export_bytes_sha256": record["binding"]["export_bytes_sha256"],
            "source_field_citation": field["citation"],
            "source_body_sha256": digest(body), "tables": blocks}
    if excluded_yahoo_rows:
        result["cc024_yahoo_rows_excluded"] = excluded_yahoo_rows
    if family != "CPI":
        clock = next((f for f in record["binding"]["fields"]
                      if f["field_path"] == "/sections/source-data-cutoff/body_markdown"), None)
        result["data_cutoff_utc"] = clock["value"] if clock else None
        result["data_clock_binding"] = ({"citation": clock["citation"], "value": clock["value"]}
                                       if clock else None)
    return result


def writer_guidance(documents):
    if not any(d.get("cpi_reaction_page") for d in documents):
        return ""
    projections = [d["cpi_reaction_page"] for d in documents if d.get("cpi_reaction_page")]
    titles = [EVENT_PAGES[event_family(p["record_id"])]["title"] for p in projections]
    return ("\nCC425_CPI_REACTION_PAGE_V1: Write the source-bound reader argument under "
            f"the title '{titles[0]}'. Place {TOKEN} once where the historical tables belong. "
            "Code inserts the exact structured source tables before source validation; "
            "do not copy, round, reorder or invent their cells. Write all prose yourself. "
            "Distinguish monthly first prints or policy decisions, source-specific surprise buckets, the desk's "
            "normal-spread yardstick and descriptive price changes. Preserve series and proxy "
            "labels, sample counts, eligible denominators and gaps. Do not pool sources or "
            "infer causation, a trading edge or a forecast from a sample mean. A dash is not zero. "
            "Keep the source-data-cutoff field in metadata; never paste that internal clock into the article. "
            "State the actual last release covered. The old map/result description retains "
            "its original clock: never call a past release upcoming or its result not yet due. "
            "Use only a supplied Main map, result and scenario set; never invent absent ones. "
            + ("CC-425's 12 November amendment replaces the Ops table read: recompute every cell "
               "of the newest three releases and five older releases selected with a fixed seed "
               "from the bound store; a mismatch stops publication and names its cell. "
               "If November is absent, publish through October and state that coverage. "
               if any(p["record_id"] == RECORD_ID for p in projections) else
               "Keep the FOMC statement and press conference distinct; do not combine overlapping windows. ")
            + "Retain CC-403, "
            "rights, media, identity and readback rules. A refreshed source requires the "
            "existing editorial revision and coordinator, not a second post or scheduler.\n")


def bind_tables(article, documents):
    """Expand a writer-chosen placement, then bind the exact structured output."""
    article = dict(article)
    article.pop("cpi_reaction_page", None)
    sources = [d for d in documents if d.get("cpi_reaction_page")]
    if not sources:
        return article
    if len(sources) != 1:
        raise ValueError("CPI_REACTION_SOURCE_AMBIGUOUS")
    source = sources[0]
    projection = source["cpi_reaction_page"]
    # Presentation labels can improve while an immutable source packet remains
    # frozen. Original table/body hashes retain the producer's exact bytes.
    projected_tables = [{**t, "markdown": reader_names(t["markdown"], final_copy=True)} for t in projection["tables"]]
    body = str(article.get("substack_body_markdown") or "")
    if body.count(TOKEN) > 1:
        raise ValueError("CPI_REACTION_TABLES_DUPLICATED")
    if TOKEN in body:
        sid = source["source_id"]
        assembled = "\n\n".join("## " + t["heading"] + "\n\n" + t["markdown"]
                                  + f"\n[[SOURCE:{sid}]]" for t in projected_tables)
        body = body.replace(TOKEN, assembled)
        article["substack_body_markdown"] = body
    expected = [digest(t["markdown"]) for t in projected_tables]
    actual = [digest(t) for t in tables(body)]
    if any(actual.count(h) != count for h, count in Counter(expected).items()):
        raise ValueError("CPI_REACTION_TABLE_CHANGED_OR_MISSING")
    article["cpi_reaction_page"] = {k: projection[k] for k in (
        "policy", "record_id", "export_bytes_sha256", "source_field_citation", "source_body_sha256")}
    article["cpi_reaction_page"]["table_sha256"] = expected
    field = next(f for f in source["desk_record_binding"]["fields"]
                 if f["field_path"] == "/sections/reaction-tables/body_markdown")
    citation = {k: field.get(k) for k in ("citation", "value", "display", "decimals", "unit")}
    article["desk_record_citations"] = [c for c in article.get("desk_record_citations", [])
                                         if c.get("citation") != citation["citation"]] + [citation]
    return article


def validate_bound_tables(article):
    binding = article.get("cpi_reaction_page")
    if not binding:
        return
    actual = [digest(t) for t in tables(str(article.get("substack_body_markdown") or ""))]
    if (binding.get("policy") != POLICY or not binding.get("table_sha256")
            or any(actual.count(h) != count for h, count in Counter(binding["table_sha256"]).items())):
        raise ValueError("CPI_REACTION_TABLE_CHANGED_OR_MISSING")


def validate_chart_cell(packet, point, operand, document):
    """Admit an unchanged public report cell to the existing chart renderer."""
    from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of

    binding = document["desk_record_binding"]
    if (event_family(binding.get("record_id")) is None
            or document.get("url") != "urn:cc-public-report:desk:" + sha256_of(binding)):
        raise ValueError("CPI_REACTION_CHART_SOURCE_CHANGED")
    projection = record_projection({"binding": binding})
    basis = operand.get("period_basis") or {}
    source = next((t for t in projection["tables"]
                   if t["source_table_sha256"] == basis.get("source_table_sha256")), None)
    # Locate the original row, before reader-name substitutions.
    field = next(f for f in binding["fields"]
                 if f["field_path"] == "/sections/reaction-tables/body_markdown")
    original = next((t for t in tables(field["value"])
                     if digest(t) == basis.get("source_table_sha256")), None)
    if not source or not original or basis.get("basis") != "CC425_EXACT_TABLE_CELL":
        raise ValueError("CPI_REACTION_CHART_CELL_UNBOUND")
    lines = original.splitlines()
    row_index, column = basis.get("row_index"), basis.get("column_index")
    if (type(row_index) is not int or not 0 <= row_index < len(lines) - 2
            or type(column) is not int):
        raise ValueError("CPI_REACTION_CHART_CELL_UNBOUND")
    row = lines[row_index + 2]
    cells = [v.strip() for v in row.strip().strip("|").split("|")]
    headers = [v.strip() for v in lines[0].strip().strip("|").split("|")]
    if not 0 <= column < min(len(cells), len(headers)):
        raise ValueError("CPI_REACTION_CHART_CELL_UNBOUND")
    token = cells[column]
    if (not re.fullmatch(r"[+-]?\d+(?:\.\d+)?%", token)
            or operand.get("value_text") != token
            or operand.get("support_excerpt") != row
            or operand.get("metric") != headers[column]
            or not operand.get("source_period_text")
            or operand["source_period_text"] not in row
            or operand.get("prepared_period") != point.get("period")
            or operand.get("source_content_sha256") != digest(document["canonical_content_text"])
            or operand.get("unit") != "percent" or packet.get("unit") != "percent"
            or point.get("transform", "IDENTITY") != "IDENTITY" or point.get("scale", 1) != 1
            or len(point.get("inputs", [])) != 1
            or point.get("observation_kind") != "REPORTED_ACTUAL"
            or type(point.get("value")) not in (float, int)
            or point["value"] != float(token[:-1])):
        raise ValueError("CPI_REACTION_CHART_EXACT_CELL_REQUIRED")
    expected = {k: projection[k] for k in ("record_id", "export_bytes_sha256", "source_body_sha256")}
    if packet.get("cpi_reaction_source") != expected:
        raise ValueError("CPI_REACTION_CHART_SOURCE_CHANGED")
