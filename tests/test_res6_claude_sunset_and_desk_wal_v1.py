"""Hermetic regression tests for RES-6 post-04 Dec Claude sunset interlock,
RES-7 V6 Anthropic env-probe cleanup, and run_native_desktop_editorial.py:906
(`desk`) SQLite WAL / hot-journal / handle-close hardening (B16 C23b).

Strictly offline and isolated under tmp_path: zero live browser, zero network,
zero writes outside tmp_path, zero live A:\\ opens.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import gc
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import types
import warnings

import pytest

from live_contentops import ai_provider_gate_v6 as provider_gate
from live_contentops import native_desktop_editorial_v1 as editorial
from live_contentops import unified_capability_env_readiness_v6 as env_readiness
from live_contentops.capital_chronicle_latest_report_consumer_v1 import canonical_bytes, sha256_of
from live_contentops.durable_operational_store_v1 import ContentOpsDurableStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EDITORIAL_CLI = REPO_ROOT / "scripts" / "run_native_desktop_editorial.py"


@lru_cache(maxsize=1)
def _load_editorial_cli_once():
    spec = importlib.util.spec_from_file_location("run_native_desktop_editorial_res6", EDITORIAL_CLI)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _load_editorial_cli(_name: str = "run_native_desktop_editorial_res6"):
    return _load_editorial_cli_once()


def _isolated_profile(tmp_path: Path, db_name: str = "state.sqlite3", *, init_store: bool = False) -> dict[str, str]:
    store_path = tmp_path / db_name
    if init_store:
        ContentOpsDurableStore(store_path)
    out_root = tmp_path / "editorial"
    pub_root = tmp_path / "published"
    out_root.mkdir(parents=True, exist_ok=True)
    pub_root.mkdir(parents=True, exist_ok=True)
    pointer = tmp_path / "feed_pointer.json"
    pointer.write_text(json.dumps({"research_root": str(tmp_path / "research")}), encoding="utf-8")
    return {
        "schema_version": "contentops.native_desktop_operator_profile.v1",
        "store_path": str(store_path),
        "editorial_output_root": str(out_root),
        "feed_pointer_path": str(pointer),
        "published_memory_store": str(store_path),
        "published_memory_output_root": str(pub_root),
    }


def _dir_fingerprint(directory: Path) -> dict[str, tuple[int, str]]:
    snap: dict[str, tuple[int, str]] = {}
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.is_file():
            raw = entry.read_bytes()
            snap[entry.name] = (len(raw), hashlib.sha256(raw).hexdigest())
    return snap


def _create_desk_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS outbox_messages (id TEXT PRIMARY KEY, payload TEXT);
        CREATE TABLE IF NOT EXISTS review_records (id TEXT PRIMARY KEY, payload TEXT);
        CREATE TABLE IF NOT EXISTS platform_dispatches (id TEXT PRIMARY KEY, payload TEXT);
        CREATE TABLE IF NOT EXISTS reconciliations (id TEXT PRIMARY KEY, payload TEXT);
        CREATE TABLE IF NOT EXISTS destination_readiness (id TEXT PRIMARY KEY, payload TEXT);
        """
    )


# ---------------------------------------------------------------------------
# RES-6: Unconditional post-04 Dec wall-clock Claude sunset + OverflowError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "wall_now",
    [
        datetime(2026, 12, 3, 17, 0, 0, tzinfo=timezone.utc),
        "2026-12-03T17:00:00Z",
        datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc),
        "2026-12-05T12:00:00Z",
    ],
)
def test_res6_backdated_cutoff_refused_post_sunset_across_entry_points(tmp_path, monkeypatch, wall_now):
    cli = _load_editorial_cli("run_native_desktop_editorial_res6_backdated")
    profile = _isolated_profile(tmp_path)
    req = "Prepare one clean analysis note covering US Treasury auction demand."
    backdated_dt = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    backdated_iso = "2026-12-01T12:00:00Z"
    monkeypatch.delenv(editorial.CLAUDE_SUNSET_ENV, raising=False)

    assert editorial.claude_sunset_active(backdated_iso, wall_now=wall_now, env={}) is True
    assert editorial.claude_sunset_active(None, wall_now=wall_now, env={}) is True

    with pytest.raises(ValueError, match=editorial.CLAUDE_EDITORIAL_AGENT_RETIRED):
        editorial.assert_new_editorial_agent_allowed(
            "claude", now=backdated_iso, wall_now=wall_now, env={}
        )

    with pytest.raises(ValueError, match=editorial.CLAUDE_EDITORIAL_AGENT_RETIRED):
        cli.resolve_owner_operation(
            profile,
            operation_id="claude-backdated-post-sunset",
            request=req,
            now=backdated_dt,
            wall_now=wall_now,
            editorial_agent="claude",
        )
    assert not (Path(profile["editorial_output_root"]) / "claude-backdated-post-sunset").exists()

    forged_new_binding = {
        "schema_version": cli.BINDING_SCHEMA,
        "run_id": "claude-forged-backdated",
        "editorial_agent": "claude",
        "cutoff_utc": backdated_iso,
        "output_dir": str(Path(profile["editorial_output_root"]) / "claude-forged-backdated"),
        "store_path": profile["store_path"],
        "feed_pointer_path": profile["feed_pointer_path"],
        "published_memory_store": profile["published_memory_store"],
        "published_memory_output_root": profile["published_memory_output_root"],
        "owner_manual_validation": True,
    }
    with pytest.raises(ValueError, match=editorial.CLAUDE_EDITORIAL_AGENT_RETIRED):
        cli.validate_binding(forged_new_binding, new_binding=True, wall_now=wall_now)

    # Codex remains unaffected under the exact same post-sunset wall_now.
    assert (
        editorial.assert_new_editorial_agent_allowed("codex", now=backdated_iso, wall_now=wall_now, env={})
        == "codex"
    )
    codex_path, codex_binding = cli.resolve_owner_operation(
        profile,
        operation_id="codex-same-wall-now",
        request=req,
        now=backdated_dt,
        wall_now=wall_now,
        editorial_agent="codex",
    )
    assert codex_path.is_file()
    assert "editorial_agent" not in codex_binding


def test_res6_default_wall_now_reads_live_utc_clock_when_omitted(tmp_path, monkeypatch):
    cli = _load_editorial_cli("run_native_desktop_editorial_res6_live_wall")
    profile = _isolated_profile(tmp_path)
    req = "Prepare one clean analysis note covering US Treasury auction demand."
    backdated_dt = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.delenv(editorial.CLAUDE_SUNSET_ENV, raising=False)

    class _PostSunsetDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
            return base if tz is None else base.astimezone(tz)

    monkeypatch.setattr(editorial, "datetime", _PostSunsetDatetime)

    # Without explicit wall_now, live UTC clock blocks backdated cutoff_utc everywhere.
    with pytest.raises(ValueError, match=editorial.CLAUDE_EDITORIAL_AGENT_RETIRED):
        editorial.assert_new_editorial_agent_allowed("claude", now="2026-12-01T12:00:00Z", env={})

    with pytest.raises(ValueError, match=editorial.CLAUDE_EDITORIAL_AGENT_RETIRED):
        cli.resolve_owner_operation(
            profile,
            operation_id="claude-live-wall-blocked",
            request=req,
            now=backdated_dt,
            editorial_agent="claude",
        )
    assert not (Path(profile["editorial_output_root"]) / "claude-live-wall-blocked").exists()

    # Explicit pre-sunset wall_now keeps hermetic pre-sunset unit tests green past 04 Dec.
    pre = datetime(2026, 12, 3, 16, 59, 59, tzinfo=timezone.utc)
    assert editorial.assert_new_editorial_agent_allowed("claude", now=pre, wall_now=pre, env={}) == "claude"
    pre_path, pre_binding = cli.resolve_owner_operation(
        profile,
        operation_id="claude-pinned-pre-sunset",
        request=req,
        now=pre,
        wall_now=pre,
        editorial_agent="claude",
    )
    assert pre_path.is_file()
    assert pre_binding["editorial_agent"] == "claude"


@pytest.mark.parametrize(
    "bad_clock",
    [
        "9999-12-31T23:59:59-05:00",
        "0001-01-01T00:00:00+05:00",
        datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-5))),
        datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=5))),
        "",
        "   ",
        "not-a-timestamp",
        12345,
    ],
)
def test_res6_extreme_iso_overflow_and_malformed_clocks_normalize_to_value_error(bad_clock):
    pre_wall = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="CLAUDE_SUNSET_CLOCK_INVALID"):
        editorial._parse_utc_moment(bad_clock)

    with pytest.raises(ValueError, match="CLAUDE_SUNSET_CLOCK_INVALID"):
        editorial.claude_sunset_active(bad_clock, env={})

    with pytest.raises(ValueError, match="CLAUDE_SUNSET_CLOCK_INVALID"):
        editorial.claude_sunset_active(pre_wall, wall_now=bad_clock, env={})

    with pytest.raises(ValueError, match="CLAUDE_SUNSET_CLOCK_INVALID"):
        editorial.assert_new_editorial_agent_allowed("claude", now=bad_clock, wall_now=pre_wall, env={})


def test_res6_native_desktop_turn_normalizes_forged_extreme_and_malformed_cutoffs(tmp_path):
    store = ContentOpsDurableStore(tmp_path / "turn.sqlite3")
    for idx, bad_clock in enumerate(
        (
            "9999-12-31T23:59:59-05:00",
            "0001-01-01T00:00:00+05:00",
            "",
            "   ",
            "not-a-timestamp",
            12345,
        )
    ):
        run = f"forged-bad-clock-{idx}"
        work = "cc-opportunity-" + sha256_of(run)
        store.create_work_item(story_id=work, work_item_id=work, title="bad", target_surface="CONTENTOPS_EDITORIAL_ONLY")
        forged = {"run_id": run, "output_dir": str(tmp_path), "editorial_agent": "claude", "cutoff_utc": bad_clock}
        store.register_outbox_message(
            message_id="native-operation-binding-" + sha256_of(run),
            work_item_id=work,
            destination="internal:native-desktop-editorial",
            payload=canonical_bytes(forged).decode("utf-8"),
            status="EDITORIAL_INTERNAL",
        )
        with pytest.raises(ValueError, match="CLAUDE_SUNSET_CLOCK_INVALID"):
            editorial.NativeDesktopTurn(store, run_id=run, output_dir=tmp_path, owner_manual_validation=True)


@pytest.mark.parametrize(
    "cutoff_utc,known_at",
    [
        ("9999-12-31T23:59:59-05:00", "2026-11-05T10:00:00Z"),
        ("0001-01-01T00:00:00+05:00", "2026-11-05T10:00:00Z"),
        ("2026-11-05T10:00:00Z", "9999-12-31T23:59:59-05:00"),
        ("2026-11-05T10:00:00Z", "0001-01-01T00:00:00+05:00"),
        ("9999-12-31T23:59:59-05:00", "9999-12-31T23:59:59-05:00"),
        ("2026-11-05T10:00:00", "2026-11-05T09:59:00Z"),
        ("2026-11-05T10:00:00Z", "2026-11-05T09:59:00"),
        ("2026-11-05T10:00:00Z", 12345),
        (12345, "2026-11-05T09:59:00Z"),
    ],
)
def test_res6_validate_binding_known_at_cutoff_normalizes_overflow_and_type_errors(tmp_path, cutoff_utc, known_at):
    cli = _load_editorial_cli("run_native_desktop_editorial_res6_known_at")
    profile = _isolated_profile(tmp_path)
    binding = {
        "schema_version": cli.BINDING_SCHEMA,
        "run_id": "known-at-overflow",
        "cutoff_utc": cutoff_utc,
        "input_known_at_cutoff_utc": known_at,
        "output_dir": str(Path(profile["editorial_output_root"]) / "known-at-overflow"),
        "store_path": profile["store_path"],
        "feed_pointer_path": profile["feed_pointer_path"],
        "published_memory_store": profile["published_memory_store"],
        "published_memory_output_root": profile["published_memory_output_root"],
        "owner_manual_validation": True,
    }
    with pytest.raises(ValueError, match="NATIVE_INPUT_KNOWN_AT_CUTOFF_INVALID"):
        cli.validate_binding(binding)


def test_res6_cc300_missing_cutoff_and_historical_replay_preserved_post_sunset(tmp_path, monkeypatch):
    cli = _load_editorial_cli()
    profile = _isolated_profile(tmp_path, init_store=True)
    req = "Historical pre-sunset Claude editorial operation for readback proof."
    hist_now = datetime(2026, 11, 5, 10, 0, 0, tzinfo=timezone.utc)
    hist_path, hist_binding = cli.resolve_owner_operation(
        profile,
        operation_id="hist-claude-replay",
        request=req,
        now=hist_now,
        wall_now=hist_now,
        editorial_agent="claude",
    )

    class _PostSunsetDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
            return base if tz is None else base.astimezone(tz)

    monkeypatch.setattr(editorial, "datetime", _PostSunsetDatetime)

    # Resuming an existing pre-sunset Claude binding remains intact post-sunset.
    resumed_path, resumed_binding = cli.resolve_owner_operation(profile, operation_id="hist-claude-replay")
    assert resumed_path == hist_path
    assert resumed_binding == hist_binding

    # Historical CC-300 fixture WITHOUT cutoff_utc remains compatible in NativeDesktopTurn.
    store = ContentOpsDurableStore(profile["store_path"])
    run = "cc300-missing-cutoff"
    work = "cc-opportunity-" + sha256_of(run)
    store.create_work_item(story_id=work, work_item_id=work, title="cc300", target_surface="CONTENTOPS_EDITORIAL_ONLY")
    cc300_binding = {"run_id": run, "output_dir": str(tmp_path), "editorial_agent": "claude"}
    store.register_outbox_message(
        message_id="native-operation-binding-" + sha256_of(run),
        work_item_id=work,
        destination="internal:native-desktop-editorial",
        payload=canonical_bytes(cc300_binding).decode("utf-8"),
        status="EDITORIAL_INTERNAL",
    )
    turn = editorial.NativeDesktopTurn(store, run_id=run, output_dir=tmp_path, owner_manual_validation=True)
    assert turn.editorial_agent == "claude"


# ---------------------------------------------------------------------------
# RES-7: Dormant V6 env-probe cleanup (ANTHROPIC_API_KEY removed)
# ---------------------------------------------------------------------------


def test_res7_v6_env_probes_exclude_retired_anthropic_api_key():
    creds = provider_gate.inspect_provider_credentials()
    assert "ANTHROPIC_API_KEY" not in creds
    assert {"OPENAI_API_KEY", "VERTEX_CREDENTIALS", "NINE_ROUTER_API_KEY"} == set(creds)

    assert "ANTHROPIC_API_KEY" not in env_readiness.known_key_names()
    pkt = env_readiness.make_unified_capability_env_readiness_packet(
        env={"ANTHROPIC_API_KEY": "retired-key-must-not-enable"},
        dotenv_path="missing.env",
        scan_mode="process_env_only",
    )
    caps = {c["capability_id"]: c for c in pkt.capabilities}
    assert caps["ai_provider_research_writer"]["capability_status"] == "unavailable"
    assert "missing_ai_provider_key_name" in caps["ai_provider_research_writer"]["blockers"]
    assert "ANTHROPIC_API_KEY" not in caps["ai_provider_research_writer"]["optional_key_names"]


# ---------------------------------------------------------------------------
# L906 (`desk`): SQLite WAL / Hot -journal / URI #% / Handle-Close Hardening
# ---------------------------------------------------------------------------


def test_desk_sqlite_clean_wal_0202_special_uri_zero_sidecars_and_handle_closed(tmp_path):
    cli = _load_editorial_cli("run_native_desktop_editorial_wal_clean")
    db_dir = tmp_path / "wal #100% clean"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "desk #100% clean.sqlite3"

    writer = sqlite3.connect(str(db_path))
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        _create_desk_tables(writer)
        writer.execute("INSERT INTO outbox_messages VALUES ('m1', '{\"ok\":true}')")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        writer.close()

    hdr = db_path.read_bytes()[:100]
    assert hdr[18:20] == b"\x02\x02"
    assert sorted(p.name for p in db_dir.iterdir()) == [db_path.name]
    before = _dir_fingerprint(db_dir)

    with cli._open_desk_readonly_sqlite(db_path, use_shared_helper=False) as conn:
        during = _dir_fingerprint(db_dir)
        assert during == before
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        rows = [dict(r) for r in conn.execute("SELECT * FROM outbox_messages ORDER BY rowid")]
        assert rows == [{"id": "m1", "payload": '{"ok":true}'}]
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO outbox_messages VALUES ('m2', '{}')")

    after = _dir_fingerprint(db_dir)
    assert after == before
    assert sorted(p.name for p in db_dir.iterdir()) == [db_path.name]

    # Connection handle MUST be closed (0 leaked handles -> unlinks cleanly on Windows).
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    db_path.unlink()
    assert not db_path.exists()


def test_desk_sqlite_active_wal_reads_uncheckpointed_rows_zero_shm_mutation(tmp_path):
    cli = _load_editorial_cli("run_native_desktop_editorial_wal_active")
    db_dir = tmp_path / "wal #active% dir"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "desk #active% wal.sqlite3"

    writer = sqlite3.connect(str(db_path))
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _create_desk_tables(writer)
        writer.execute("INSERT INTO outbox_messages VALUES ('base_row', '{\"v\":1}')")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        # Commit an uncheckpointed row into -wal while keeping writer open.
        writer.execute("INSERT INTO outbox_messages VALUES ('wal_frame_2', '{\"v\":2}')")
        writer.commit()

        wal_path = db_path.with_name(db_path.name + "-wal")
        shm_path = db_path.with_name(db_path.name + "-shm")
        assert wal_path.is_file() and wal_path.stat().st_size > 0
        assert shm_path.is_file() and shm_path.stat().st_size > 0
        before = _dir_fingerprint(db_dir)

        snap_dir: Path | None = None
        with cli._open_desk_readonly_sqlite(db_path, use_shared_helper=False) as conn:
            # Verify snapshot lives in a private temp directory, NOT db_dir.
            db_list = conn.execute("PRAGMA database_list").fetchall()
            opened_file = Path(db_list[0]["file"])
            snap_dir = opened_file.parent
            assert snap_dir != db_dir
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
            rows = [dict(r) for r in conn.execute("SELECT * FROM outbox_messages ORDER BY rowid")]
            assert [r["id"] for r in rows] == ["base_row", "wal_frame_2"]
            assert _dir_fingerprint(db_dir) == before
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO outbox_messages VALUES ('bad', '{}')")

        assert _dir_fingerprint(db_dir) == before
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        assert snap_dir is not None and not snap_dir.exists()
    finally:
        writer.close()


def test_desk_sqlite_hot_rollback_journal_fails_closed_zero_dirty_rows(tmp_path):
    cli = _load_editorial_cli("run_native_desktop_editorial_hot_journal")
    live_dir = tmp_path / "live_writer"
    crashed_dir = tmp_path / "crashed_copy"
    live_dir.mkdir(parents=True)
    crashed_dir.mkdir(parents=True)
    live_db = live_dir / "desk.sqlite3"
    crashed_db = crashed_dir / "desk.sqlite3"

    writer = sqlite3.connect(str(live_db), isolation_level=None)
    try:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() == "delete"
        writer.execute("PRAGMA page_size=4096")
        writer.execute("PRAGMA cache_size=2")
        _create_desk_tables(writer)
        writer.execute("BEGIN")
        writer.executemany(
            "INSERT INTO outbox_messages VALUES (?, ?)",
            [(f"row_{i:04d}", "CLEAN_" + "A" * 2000) for i in range(400)],
        )
        writer.execute("COMMIT")

        # Start an uncommitted in-place update spilling dirty pages and populating hot -journal.
        writer.execute("BEGIN IMMEDIATE")
        writer.executemany(
            "UPDATE outbox_messages SET payload = ? WHERE id = ?",
            [("DIRTY_" + "X" * 2000, f"row_{i:04d}") for i in range(400)],
        )
        live_journal = live_db.with_name(live_db.name + "-journal")
        assert live_journal.is_file() and live_journal.stat().st_size > 0
        assert live_journal.read_bytes()[:28] != b"\x00" * 28

        # Snapshot crashed (db, -journal) mid-transaction before rolling back the writer.
        shutil.copy2(live_db, crashed_db)
        shutil.copy2(live_journal, crashed_db.with_name(crashed_db.name + "-journal"))
        writer.execute("ROLLBACK")
    finally:
        writer.close()

    before = _dir_fingerprint(crashed_dir)

    # Confirm unguarded immutable=1 WOULD leak uncommitted dirty rows (e.g. 399/400) on this fixture.
    naive = sqlite3.connect(crashed_db.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        dirty_count = naive.execute(
            "SELECT COUNT(*) FROM outbox_messages WHERE payload LIKE 'DIRTY_%'"
        ).fetchone()[0]
    finally:
        naive.close()
    assert dirty_count >= 350

    # Hardened reader MUST fail closed with OperationalError and mutate 0 bytes.
    with pytest.raises(
        sqlite3.OperationalError,
        match=r"SQLITE_HOT_JOURNAL_ACTIVE.*SQLITE_HOT_ROLLBACK_JOURNAL_PRESENT",
    ):
        with cli._open_desk_readonly_sqlite(crashed_db, use_shared_helper=False):
            pytest.fail("Hot rollback journal must never yield a connection")

    assert _dir_fingerprint(crashed_dir) == before


def test_desk_sqlite_persist_zeroed_journal_succeeds_zero_write(tmp_path):
    cli = _load_editorial_cli("run_native_desktop_editorial_persist_journal")
    db_dir = tmp_path / "persist_dir"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "persist.sqlite3"

    writer = sqlite3.connect(str(db_path))
    try:
        assert writer.execute("PRAGMA journal_mode=PERSIST").fetchone()[0].lower() == "persist"
        _create_desk_tables(writer)
        writer.execute("INSERT INTO outbox_messages VALUES ('persisted_1', 'ok')")
        writer.commit()
    finally:
        writer.close()

    journal_path = db_path.with_name(db_path.name + "-journal")
    assert journal_path.is_file() and journal_path.stat().st_size >= 28
    assert journal_path.read_bytes()[:28] == b"\x00" * 28
    before = _dir_fingerprint(db_dir)

    with cli._open_desk_readonly_sqlite(db_path, use_shared_helper=False) as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        rows = [dict(r) for r in conn.execute("SELECT * FROM outbox_messages")]
        assert rows == [{"id": "persisted_1", "payload": "ok"}]

    assert _dir_fingerprint(db_dir) == before
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_desk_sqlite_oversized_active_wal_limit_and_explicit_ro(tmp_path):
    cli = _load_editorial_cli("run_native_desktop_editorial_oversized_wal")
    db_path = tmp_path / "oversized.sqlite3"

    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _create_desk_tables(writer)
        writer.execute("INSERT INTO outbox_messages VALUES ('big_row', 'ok')")
        writer.commit()

        with pytest.raises(sqlite3.OperationalError, match="SQLITE_ACTIVE_WAL_SNAPSHOT_LIMIT_EXCEEDED"):
            with cli._open_desk_readonly_sqlite(
                db_path,
                max_snapshot_bytes=1,
                allow_oversized_live_wal=False,
                use_shared_helper=False,
            ):
                pytest.fail("Oversized active WAL must fail closed when allow_oversized_live_wal=False")

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with cli._open_desk_readonly_sqlite(
                db_path,
                max_snapshot_bytes=1,
                allow_oversized_live_wal=True,
                use_shared_helper=False,
            ) as conn:
                assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
                rows = [dict(r) for r in conn.execute("SELECT * FROM outbox_messages")]
                assert rows == [{"id": "big_row", "payload": "ok"}]
        assert any("LIVE_ACTIVE_WAL_SHARED_MEMORY_READ" in str(w.message) for w in caught)
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    finally:
        writer.close()


def test_desk_sqlite_header_validation_concurrent_mutation_and_b11_c39_delegation(tmp_path, monkeypatch):
    cli = _load_editorial_cli("run_native_desktop_editorial_edge_cases")

    # Missing DB fails closed.
    with pytest.raises(sqlite3.OperationalError, match="SQLITE_DATABASE_MISSING"):
        with cli._open_desk_readonly_sqlite(tmp_path / "missing.sqlite3", use_shared_helper=False):
            pass

    # Invalid header fails closed.
    bad_db = tmp_path / "corrupt.sqlite3"
    bad_db.write_bytes(b"NOT_A_SQLITE_FILE" * 10)
    with pytest.raises(sqlite3.OperationalError, match="SQLITE_HEADER_INVALID"):
        with cli._open_desk_readonly_sqlite(bad_db, use_shared_helper=False):
            pass

    # Concurrent mutation during double-SHA-256 verification fails closed cleanly after retries.
    active_db = tmp_path / "racing.sqlite3"
    writer = sqlite3.connect(str(active_db))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _create_desk_tables(writer)
        writer.execute("INSERT INTO outbox_messages VALUES ('r1', 'v1')")
        writer.commit()

        call_counter = {"n": 0}

        def _mutating_sha256(_path: Path) -> str:
            call_counter["n"] += 1
            return f"changing-digest-{call_counter['n']}"

        monkeypatch.setattr(cli, "_desk_file_sha256", _mutating_sha256)
        monkeypatch.setattr(cli, "_DESK_SQLITE_RETRY_SLEEP_SECONDS", 0.0)
        with pytest.raises(sqlite3.OperationalError, match="SQLITE_SNAPSHOT_CONCURRENT_MUTATION"):
            with cli._open_desk_readonly_sqlite(active_db, snapshot_retries=2, use_shared_helper=False):
                pass
    finally:
        writer.close()

    # When live_contentops.sqlite_readonly_v1.open_readonly_sqlite is present (B11 C39),
    # _open_desk_readonly_sqlite delegates directly with matching keyword arguments.
    delegated_calls: list[tuple[Path | str, dict[str, object]]] = []
    mem_conn = sqlite3.connect(":memory:")
    mem_conn.row_factory = sqlite3.Row

    @contextmanager
    def _fake_open_readonly_sqlite(path, **kwargs):
        delegated_calls.append((path, kwargs))
        try:
            yield mem_conn
        finally:
            mem_conn.close()

    fake_mod = types.ModuleType("live_contentops.sqlite_readonly_v1")
    fake_mod.open_readonly_sqlite = _fake_open_readonly_sqlite  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "live_contentops.sqlite_readonly_v1", fake_mod)

    with cli._open_desk_readonly_sqlite(active_db, max_snapshot_bytes=12345, snapshot_retries=2) as conn:
        assert conn is mem_conn
    assert len(delegated_calls) == 1
    assert delegated_calls[0][0] == active_db
    assert delegated_calls[0][1] == {
        "row_factory": sqlite3.Row,
        "max_snapshot_bytes": 12345,
        "allow_oversized_live_wal": False,
        "snapshot_retries": 2,
    }


def test_desk_cli_subcommand_zero_write_wal_and_hot_journal_refusal(tmp_path, monkeypatch, capsys):
    cli = _load_editorial_cli("run_native_desktop_editorial_desk_cli")
    from live_contentops import capital_chronicle_report_editorial_workspace_v1 as workspace
    from live_contentops import native_newsroom_learning_v1 as learning

    db_dir = tmp_path / "desk #cli% store"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "state #100%.sqlite3"
    # Build a Clean WAL 0202 store with the 5 desk tables and zero sidecars on disk.
    w = sqlite3.connect(str(db_path))
    try:
        assert w.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        _create_desk_tables(w)
        w.execute("INSERT INTO outbox_messages VALUES ('desk_m1', '{\"ok\":true}')")
        w.commit()
        w.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        w.close()
    assert db_path.read_bytes()[18:20] == b"\x02\x02"
    assert sorted(p.name for p in db_dir.iterdir()) == [db_path.name]
    before = _dir_fingerprint(db_dir)

    seen_counts: dict[str, int] = {}

    def _fake_projection(rows, *, review_records, dispatches, reconciliations, readiness):
        seen_counts["rows"] = len(rows)
        seen_counts["reviews"] = len(review_records)
        seen_counts["dispatches"] = len(dispatches)
        seen_counts["reconciliations"] = len(reconciliations)
        seen_counts["readiness"] = len(readiness)
        return {"audience_learning": {}, "native_edition": []}

    monkeypatch.setattr(workspace, "report_workspace_projection", _fake_projection)
    monkeypatch.setattr(learning, "learning_context", lambda *_args, **_kwargs: {"sample_count": 0})
    monkeypatch.setattr(cli.subprocess, "run", lambda *_args, **_kwargs: types.SimpleNamespace(returncode=0))

    profile_path = tmp_path / "profile.json"
    out_root = tmp_path / "desk_out"
    profile_path.write_text(
        json.dumps(
            {
                "store_path": str(db_path),
                "published_memory_store": str(db_path),
                "editorial_output_root": str(out_root),
            }
        ),
        encoding="utf-8",
    )

    rc = cli.main(["desk", "--profile", str(profile_path)])
    assert rc == 0
    assert _dir_fingerprint(db_dir) == before
    assert (out_root / "desk" / "workspace.json").is_file()
    assert seen_counts == {"rows": 1, "reviews": 0, "dispatches": 0, "reconciliations": 0, "readiness": 0}
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["mode"] == "OFFLINE_READ_ONLY_OWNER_REVIEW"
    assert out["publication_authority"] is False

    # Hot rollback -journal on the desk store causes `desk` CLI to fail closed cleanly.
    hot_dir = tmp_path / "hot_desk_store"
    hot_dir.mkdir(parents=True)
    hot_db = hot_dir / "state.sqlite3"
    shutil.copy2(db_path, hot_db)
    # Prove desk closed its handle on db_path cleanly (0 leaked handles -> unlink succeeds).
    db_path.unlink()
    assert not db_path.exists()
    # Write a non-zero rollback journal beside hot_db.
    hot_db.with_name(hot_db.name + "-journal").write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\x01" * 4088)
    hot_out = tmp_path / "hot_desk_out"
    hot_profile = tmp_path / "hot_profile.json"
    hot_profile.write_text(
        json.dumps(
            {
                "store_path": str(hot_db),
                "published_memory_store": str(hot_db),
                "editorial_output_root": str(hot_out),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        sqlite3.OperationalError,
        match=r"SQLITE_HOT_ROLLBACK_JOURNAL_PRESENT|SQLITE_HOT_JOURNAL_ACTIVE",
    ):
        cli.main(["desk", "--profile", str(hot_profile)])
    assert not (hot_out / "desk" / "workspace.json").exists()


# ---------------------------------------------------------------------------
# CC-1057 M1 & L1 regressions (B1 C49b)
# ---------------------------------------------------------------------------


def test_cc1057_m1_desk_cli_oversized_wal_uses_sized_snapshot_zero_shm_and_consistent_tables(
    tmp_path, monkeypatch, capsys
):
    cli = _load_editorial_cli("run_native_desktop_editorial_cc1057_m1_desk")
    from live_contentops import capital_chronicle_report_editorial_workspace_v1 as workspace
    from live_contentops import native_newsroom_learning_v1 as learning

    # Build an active WAL store containing committed WAL rows, then stage a clean source
    # directory holding ONLY (db, -wal) with NO -shm sidecar (exact CC-1057 M1 fixture).
    build_dir = tmp_path / "build_wal"
    src_dir = tmp_path / "src_wal_no_shm"
    build_dir.mkdir(parents=True)
    src_dir.mkdir(parents=True)
    build_db = build_dir / "state.sqlite3"
    src_db = src_dir / "state.sqlite3"

    writer = sqlite3.connect(str(build_db))
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _create_desk_tables(writer)
        writer.execute("INSERT INTO outbox_messages VALUES ('ob1', '{\"v\":1}')")
        writer.execute("INSERT INTO review_records VALUES ('rv1', '{\"v\":1}')")
        writer.commit()
        build_wal = build_db.with_name(build_db.name + "-wal")
        assert build_wal.is_file() and build_wal.stat().st_size > 0
        shutil.copy2(build_db, src_db)
        shutil.copy2(build_wal, src_db.with_name(src_db.name + "-wal"))
    finally:
        writer.close()

    assert sorted(p.name for p in src_dir.iterdir()) == ["state.sqlite3", "state.sqlite3-wal"]
    before_no_shm = _dir_fingerprint(src_dir)

    # Simulate a production-sized DB exceeding the base 256 MiB snapshot cap by shrinking the base cap.
    monkeypatch.setattr(cli, "_DESK_SQLITE_MAX_SNAPSHOT_BYTES", 1024)
    assert src_db.stat().st_size + src_db.with_name(src_db.name + "-wal").stat().st_size > 1024

    # Default direct _open_desk_readonly_sqlite under tiny explicit cap fails closed with 0 -shm created.
    with pytest.raises(sqlite3.OperationalError, match="SQLITE_ACTIVE_WAL_SNAPSHOT_LIMIT_EXCEEDED"):
        with cli._open_desk_readonly_sqlite(src_db, max_snapshot_bytes=1024):
            pytest.fail("Default desk opener must refuse oversized live WAL rather than create -shm")
    assert sorted(p.name for p in src_dir.iterdir()) == ["state.sqlite3", "state.sqlite3-wal"]
    assert _dir_fingerprint(src_dir) == before_no_shm

    seen: dict[str, int] = {}

    def _capture_projection(rows, *, review_records, dispatches, reconciliations, readiness):
        seen["rows"] = len(rows)
        seen["reviews"] = len(review_records)
        seen["dispatches"] = len(dispatches)
        seen["reconciliations"] = len(reconciliations)
        seen["readiness"] = len(readiness)
        return {"audience_learning": {}, "native_edition": []}

    monkeypatch.setattr(workspace, "report_workspace_projection", _capture_projection)
    monkeypatch.setattr(learning, "learning_context", lambda *_args, **_kwargs: {"sample_count": 0})
    monkeypatch.setattr(cli.subprocess, "run", lambda *_args, **_kwargs: types.SimpleNamespace(returncode=0))

    # Exercise `desk` CLI on the (db, -wal)-only store under reduced base cap:
    # must dynamically size max_snapshot_bytes, take private scratch snapshot, read committed WAL
    # rows (1, 1), create ZERO -shm sidecar, and preserve source manifest & SHA-256 bit-exact.
    out_root = tmp_path / "desk_out_no_shm"
    profile_path = tmp_path / "profile_no_shm.json"
    profile_path.write_text(
        json.dumps(
            {
                "store_path": str(src_db),
                "published_memory_store": str(src_db),
                "editorial_output_root": str(out_root),
            }
        ),
        encoding="utf-8",
    )
    assert cli.main(["desk", "--profile", str(profile_path)]) == 0
    assert seen == {"rows": 1, "reviews": 1, "dispatches": 0, "reconciliations": 0, "readiness": 0}
    assert sorted(p.name for p in src_dir.iterdir()) == ["state.sqlite3", "state.sqlite3-wal"]
    assert _dir_fingerprint(src_dir) == before_no_shm
    assert not src_db.with_name(src_db.name + "-shm").exists()
    capsys.readouterr()

    # Now verify cross-table consistency under an active intervening two-table writer during `desk`
    # while base cap stays reduced to 1024 B: desk reads private snapshot -> (1, 1), never torn (1, 2).
    live_dir = tmp_path / "live_intervening"
    live_dir.mkdir(parents=True)
    live_db = live_dir / "state.sqlite3"
    live_writer = sqlite3.connect(str(live_db), isolation_level=None)
    try:
        assert live_writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        live_writer.execute("PRAGMA wal_autocheckpoint=0")
        _create_desk_tables(live_writer)
        live_writer.execute("BEGIN")
        live_writer.execute("INSERT INTO outbox_messages VALUES ('ob1', '{\"v\":1}')")
        live_writer.execute("INSERT INTO review_records VALUES ('rv1', '{\"v\":1}')")
        live_writer.execute("COMMIT")

        orig_read = cli._read_desk_projection_tables

        def _read_with_intervening_commit(conn):
            with cli._desk_read_transaction(conn):
                rows = [dict(r) for r in conn.execute("SELECT * FROM outbox_messages ORDER BY rowid")]
                # Intervening writer commits a coordinated two-table change mid-desk-read.
                live_writer.execute("BEGIN IMMEDIATE")
                live_writer.execute("INSERT INTO outbox_messages VALUES ('ob2', '{\"v\":2}')")
                live_writer.execute("INSERT INTO review_records VALUES ('rv2', '{\"v\":2}')")
                live_writer.execute("COMMIT")
                reviews = [dict(r) for r in conn.execute("SELECT * FROM review_records ORDER BY rowid")]
                dispatches = [dict(r) for r in conn.execute("SELECT * FROM platform_dispatches ORDER BY rowid")]
                reconciliations = [dict(r) for r in conn.execute("SELECT * FROM reconciliations ORDER BY rowid")]
                readiness = [dict(r) for r in conn.execute("SELECT * FROM destination_readiness ORDER BY rowid")]
            return rows, reviews, dispatches, reconciliations, readiness

        monkeypatch.setattr(cli, "_read_desk_projection_tables", _read_with_intervening_commit)
        live_profile = tmp_path / "profile_live.json"
        live_out = tmp_path / "desk_out_live"
        live_profile.write_text(
            json.dumps(
                {
                    "store_path": str(live_db),
                    "published_memory_store": str(live_db),
                    "editorial_output_root": str(live_out),
                }
            ),
            encoding="utf-8",
        )
        assert cli.main(["desk", "--profile", str(live_profile)]) == 0
        assert (seen["rows"], seen["reviews"]) == (1, 1)

        # Next desk read observes the newly committed WAL rows (2, 2) consistently.
        monkeypatch.setattr(cli, "_read_desk_projection_tables", orig_read)
        assert cli.main(["desk", "--profile", str(live_profile)]) == 0
        assert (seen["rows"], seen["reviews"]) == (2, 2)
    finally:
        live_writer.close()


@pytest.mark.parametrize("use_shared_helper", [False, True])
def test_cc1057_m1_explicit_oversized_live_wal_read_transaction_prevents_torn_reads(
    tmp_path, use_shared_helper
):
    cli = _load_editorial_cli("run_native_desktop_editorial_cc1057_m1_tx")
    db_path = tmp_path / f"oversized_tx_{use_shared_helper}.sqlite3"

    writer = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _create_desk_tables(writer)
        writer.execute("BEGIN")
        writer.execute("INSERT INTO outbox_messages VALUES ('ob1', '{\"v\":1}')")
        writer.execute("INSERT INTO review_records VALUES ('rv1', '{\"v\":1}')")
        writer.execute("COMMIT")

        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            with cli._open_desk_readonly_sqlite(
                db_path,
                max_snapshot_bytes=1,
                allow_oversized_live_wal=True,
                use_shared_helper=use_shared_helper,
            ) as conn:
                assert conn.in_transaction is True
                c1 = conn.execute("SELECT COUNT(*) FROM outbox_messages").fetchone()[0]
                # Commit a two-table update mid-read while the explicit oversized live WAL reader is open.
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("INSERT INTO outbox_messages VALUES ('ob2', '{\"v\":2}')")
                writer.execute("INSERT INTO review_records VALUES ('rv2', '{\"v\":2}')")
                writer.execute("COMMIT")
                c2 = conn.execute("SELECT COUNT(*) FROM review_records").fetchone()[0]
                assert (c1, c2) == (1, 1)

        # Fresh read after closing the first transaction sees the committed (2, 2) state cleanly.
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            with cli._open_desk_readonly_sqlite(
                db_path,
                max_snapshot_bytes=1,
                allow_oversized_live_wal=True,
                use_shared_helper=use_shared_helper,
            ) as conn2:
                rows, reviews, *_ = cli._read_desk_projection_tables(conn2)
                assert (len(rows), len(reviews)) == (2, 2)
    finally:
        writer.close()


def test_cc1057_l1_standalone_sunset_predicate_agrees_with_binding_wrapper_at_boundary(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(editorial.CLAUDE_SUNSET_ENV, raising=False)
    earlier = "2026-12-01T12:00:00Z"
    pre_boundary = datetime(2026, 12, 3, 16, 59, 59, tzinfo=timezone.utc)
    at_boundary = datetime(2026, 12, 3, 17, 0, 0, tzinfo=timezone.utc)

    class _BoundaryDatetime(datetime):
        _fixed = at_boundary

        @classmethod
        def now(cls, tz=None):
            return cls._fixed if tz is None else cls._fixed.astimezone(tz)

    monkeypatch.setattr(editorial, "datetime", _BoundaryDatetime)

    # At exact sunset boundary (2026-12-03T17:00:00Z), passing an earlier cutoff alone MUST
    # activate sunset in BOTH standalone predicate and binding wrapper.
    assert editorial.claude_sunset_active(earlier, env={}) is True
    assert editorial.claude_sunset_active(None, env={}) is True
    with pytest.raises(ValueError, match=editorial.CLAUDE_EDITORIAL_AGENT_RETIRED):
        editorial.assert_new_editorial_agent_allowed("claude", now=earlier, env={})

    # Explicit pre-boundary wall_now makes BOTH agree on pre-sunset acceptance.
    assert editorial.claude_sunset_active(earlier, wall_now=pre_boundary, env={}) is False
    assert (
        editorial.assert_new_editorial_agent_allowed("claude", now=earlier, wall_now=pre_boundary, env={})
        == "claude"
    )

    # Historical pre-sunset binding replay in NativeDesktopTurn remains intact at/after the boundary.
    store = ContentOpsDurableStore(tmp_path / "hist_l1.sqlite3")
    run = "hist-l1-replay"
    work = "cc-opportunity-" + sha256_of(run)
    store.create_work_item(story_id=work, work_item_id=work, title="hist", target_surface="CONTENTOPS_EDITORIAL_ONLY")
    binding = {"run_id": run, "output_dir": str(tmp_path), "editorial_agent": "claude", "cutoff_utc": earlier}
    store.register_outbox_message(
        message_id="native-operation-binding-" + sha256_of(run),
        work_item_id=work,
        destination="internal:native-desktop-editorial",
        payload=canonical_bytes(binding).decode("utf-8"),
        status="EDITORIAL_INTERNAL",
    )
    turn = editorial.NativeDesktopTurn(store, run_id=run, output_dir=tmp_path, owner_manual_validation=True)
    assert turn.editorial_agent == "claude"

    # 1 second before boundary: standalone predicate and binding wrapper agree on pre-sunset False / "claude".
    _BoundaryDatetime._fixed = pre_boundary
    assert editorial.claude_sunset_active(earlier, env={}) is False
    assert editorial.claude_sunset_active(None, env={}) is False
    assert editorial.assert_new_editorial_agent_allowed("claude", now=earlier, env={}) == "claude"


# ---------------------------------------------------------------------------
# CC-1121 Charter A5: Real unpatched desk CLI learning_context zero-write proofs
# ---------------------------------------------------------------------------


def _dir_fingerprint_with_mtime(directory: Path) -> dict[str, tuple[int, int, str]]:
    snap: dict[str, tuple[int, int, str]] = {}
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.is_file():
            raw = entry.read_bytes()
            st = entry.stat()
            snap[entry.name] = (len(raw), st.st_mtime_ns, hashlib.sha256(raw).hexdigest())
    return snap


def _build_durable_learning_fixture(
    stage_dir: Path,
    target_dir: Path,
    *,
    name: str,
    mode: str,
    policy_version: str,
    obs_id: str,
    collected_at_utc: str,
    sample_count: int,
) -> Path:
    """Create a real ContentOpsDurableStore DB in either active-WAL-no-shm or clean 0101 rollback mode."""
    stage_dir.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    stage_db = stage_dir / name

    store = ContentOpsDurableStore(stage_db)
    work_id = f"wi-{obs_id}"
    msg_id = f"msg-{obs_id}"
    dispatch_id = f"dispatch-{obs_id}"
    store.create_work_item(
        story_id=work_id,
        work_item_id=work_id,
        title="CC-1121 controlled learning fixture",
        target_surface="CONTENTOPS_EDITORIAL_ONLY",
    )
    store.register_outbox_message(
        message_id=msg_id,
        work_item_id=work_id,
        destination="substack",
        payload=json.dumps({"headline": "Controlled CC-1121 fixture"}),
        status="DISPATCHED",
    )
    store.register_platform_dispatch(
        dispatch_id=dispatch_id,
        message_id=msg_id,
        platform="substack",
        status="CONFIRMED",
        public_object_id=f"post-{obs_id}",
    )
    # ContentOpsDurableStore holds reference cycles via authorizer/UDF callbacks until GC.
    del store
    gc.collect()

    policy_payload = {
        "provenance": "LEARNED",
        "timing": {},
        "content": {"recommendations": [f"Prefer crisp lead ({policy_version})"]},
        "seo": {"recommendations": [f"Preserve exact ticker ({policy_version})"]},
        "package": {"by_destination": {"substack": {"recommendations": ["Lead with primary print"]}}},
    }
    policy_payload_json = json.dumps(policy_payload, sort_keys=True)
    policy_row = (
        policy_version,
        None,
        "2026-11-28T12:00:00Z",
        "ACTIVE",
        "HOLD",
        sample_count,
        0.82,
        "qualified_engagement_v1",
        json.dumps([obs_id]),
        "cc1121-window",
        "[]",
        "{}",
        None,
        "CONTROLLED_CC1121_ACTIVE_POLICY",
        policy_payload_json,
        sha256_of([policy_version, policy_payload_json]),
    )
    obs_row = (
        obs_id,
        "performance_observation_v1",
        dispatch_id,
        work_id,
        "substack",
        f"post-{obs_id}",
        None,
        "24h",
        "2026-11-28T18:00:00Z",
        collected_at_utc,
        "v1",
        "COLLECTED",
        json.dumps({"total_views": 420}),
        json.dumps({"total_views": "AVAILABLE"}),
        "CONTROLLED_CC1121",
        sha256_of([obs_id, collected_at_utc]),
        1,
    )

    if mode == "active_wal_no_shm":
        conn = sqlite3.connect(str(stage_db), isolation_level=None)
        try:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO learning_policy_versions (
                    policy_version, parent_policy_version, created_at_utc, status, decision,
                    sample_count, confidence, formula_version, observation_ids_json,
                    evaluation_window, accepted_changes_json, bounded_delta_json,
                    rollback_reference, decision_reason, policy_payload_json, policy_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                policy_row,
            )
            conn.execute(
                """
                INSERT INTO performance_observations (
                    observation_id, schema_version, dispatch_id, work_item_id, platform,
                    public_object_id, public_object_url_hash, observation_window,
                    scheduled_for_utc, collected_at_utc, collector_capability_version,
                    collection_status, metrics_native_json, metric_availability_json,
                    source_identity, observation_hash, learning_eligible
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                obs_row,
            )
            conn.execute("COMMIT")
            stage_wal = stage_db.with_name(stage_db.name + "-wal")
            assert stage_wal.is_file() and stage_wal.stat().st_size > 0
            target_db = target_dir / name
            target_wal = target_db.with_name(target_db.name + "-wal")
            shutil.copyfile(stage_db, target_db)
            shutil.copyfile(stage_wal, target_wal)
        finally:
            conn.close()
        target_shm = target_db.with_name(target_db.name + "-shm")
        assert target_db.read_bytes()[18:20] == b"\x02\x02"
        assert target_wal.is_file() and target_wal.stat().st_size > 0
        assert not target_shm.exists()
        return target_db

    if mode == "rollback_0101":
        conn = sqlite3.connect(str(stage_db), isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO learning_policy_versions (
                    policy_version, parent_policy_version, created_at_utc, status, decision,
                    sample_count, confidence, formula_version, observation_ids_json,
                    evaluation_window, accepted_changes_json, bounded_delta_json,
                    rollback_reference, decision_reason, policy_payload_json, policy_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                policy_row,
            )
            conn.execute(
                """
                INSERT INTO performance_observations (
                    observation_id, schema_version, dispatch_id, work_item_id, platform,
                    public_object_id, public_object_url_hash, observation_window,
                    scheduled_for_utc, collected_at_utc, collector_capability_version,
                    collection_status, metrics_native_json, metric_availability_json,
                    source_identity, observation_hash, learning_eligible
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                obs_row,
            )
            conn.execute("COMMIT")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() == "delete"
        finally:
            conn.close()
        target_db = target_dir / name
        shutil.copyfile(stage_db, target_db)
        assert target_db.read_bytes()[18:20] == b"\x01\x01"
        assert sorted(p.name for p in target_dir.iterdir()) == [name]
        return target_db

    raise ValueError(f"Unsupported mode: {mode}")


def test_cc1121_desk_cli_separate_stores_committed_wal_no_shm_unpatched_learning(
    tmp_path, monkeypatch, capsys
):
    """Fixture 1 (CC-1121): Separate primary & secondary DBs, committed WAL + no -shm, learning_context UNPATCHED."""
    cli = _load_editorial_cli("run_native_desktop_editorial_cc1121_sep_wal")
    monkeypatch.setattr(cli.subprocess, "run", lambda *_args, **_kwargs: types.SimpleNamespace(returncode=0))

    primary_dir = tmp_path / "primary_wal"
    secondary_dir = tmp_path / "secondary_wal"
    primary_db = _build_durable_learning_fixture(
        tmp_path / "stage_primary",
        primary_dir,
        name="primary.sqlite3",
        mode="active_wal_no_shm",
        policy_version="pol-primary-not-used",
        obs_id="obs-primary-1",
        collected_at_utc="2026-11-28T10:00:00Z",
        sample_count=2,
    )
    secondary_db = _build_durable_learning_fixture(
        tmp_path / "stage_secondary",
        secondary_dir,
        name="published.sqlite3",
        mode="active_wal_no_shm",
        policy_version="pol-secondary-wal-v1",
        obs_id="obs-secondary-wal-1",
        collected_at_utc="2026-11-28T18:30:00Z",
        sample_count=7,
    )

    before_primary = _dir_fingerprint_with_mtime(primary_dir)
    before_secondary = _dir_fingerprint_with_mtime(secondary_dir)

    out_root = tmp_path / "out_sep_wal"
    profile_path = tmp_path / "profile_sep_wal.json"
    profile_path.write_text(
        json.dumps(
            {
                "store_path": str(primary_db),
                "published_memory_store": str(secondary_db),
                "editorial_output_root": str(out_root),
            }
        ),
        encoding="utf-8",
    )

    rc = cli.main(["desk", "--profile", str(profile_path)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["mode"] == "OFFLINE_READ_ONLY_OWNER_REVIEW"

    ws = json.loads((out_root / "desk" / "workspace.json").read_text(encoding="utf-8"))
    current = ws["audience_learning"]["current"]
    assert current["policy"]["policy_version"] == "pol-secondary-wal-v1"
    assert current["policy"]["decision"] == "HOLD"
    assert current["policy"]["sample_count"] == 7
    assert current["policy"]["policy_created_at_utc"] == "2026-11-28T12:00:00Z"
    assert current["policy"]["latest_collected_at_utc"] == "2026-11-28T18:30:00Z"
    assert current["observation_counts"] == {"COLLECTED": 1}

    assert _dir_fingerprint_with_mtime(primary_dir) == before_primary
    assert _dir_fingerprint_with_mtime(secondary_dir) == before_secondary
    assert not primary_db.with_name(primary_db.name + "-shm").exists()
    assert not secondary_db.with_name(secondary_db.name + "-shm").exists()


def test_cc1121_desk_cli_same_store_active_wal_no_shm_reuses_snapshot_unpatched(
    tmp_path, monkeypatch, capsys
):
    """Fixture 2 (CC-1121): Same active-WAL DB for both paths (canonical match), reuses 1 snapshot, UNPATCHED."""
    cli = _load_editorial_cli("run_native_desktop_editorial_cc1121_same_wal")
    monkeypatch.setattr(cli.subprocess, "run", lambda *_args, **_kwargs: types.SimpleNamespace(returncode=0))

    store_dir = tmp_path / "same_wal"
    db_path = _build_durable_learning_fixture(
        tmp_path / "stage_same",
        store_dir,
        name="shared.sqlite3",
        mode="active_wal_no_shm",
        policy_version="pol-same-wal-v2",
        obs_id="obs-same-wal-1",
        collected_at_utc="2026-11-28T19:15:00Z",
        sample_count=9,
    )
    before = _dir_fingerprint_with_mtime(store_dir)

    orig_open = cli._open_desk_readonly_sqlite
    open_calls: list[str] = []

    @contextmanager
    def _counting_open(store_path, **kwargs):
        open_calls.append(str(store_path))
        with orig_open(store_path, **kwargs) as conn:
            yield conn

    monkeypatch.setattr(cli, "_open_desk_readonly_sqlite", _counting_open)

    # Use an unnormalized equivalent path ('.' segment + POSIX slashes) to prove canonical path reuse.
    alt_same_path = (db_path.parent / "." / db_path.name).as_posix()
    out_root = tmp_path / "out_same_wal"
    profile_path = tmp_path / "profile_same_wal.json"
    profile_path.write_text(
        json.dumps(
            {
                "store_path": str(db_path),
                "published_memory_store": alt_same_path,
                "editorial_output_root": str(out_root),
            }
        ),
        encoding="utf-8",
    )

    rc = cli.main(["desk", "--profile", str(profile_path)])
    assert rc == 0
    _ = capsys.readouterr()
    assert len(open_calls) == 1

    ws = json.loads((out_root / "desk" / "workspace.json").read_text(encoding="utf-8"))
    current = ws["audience_learning"]["current"]
    assert current["policy"]["policy_version"] == "pol-same-wal-v2"
    assert current["policy"]["sample_count"] == 9
    assert current["policy"]["latest_collected_at_utc"] == "2026-11-28T19:15:00Z"
    assert current["observation_counts"] == {"COLLECTED": 1}

    assert _dir_fingerprint_with_mtime(store_dir) == before
    assert not db_path.with_name(db_path.name + "-shm").exists()


@pytest.mark.parametrize("separate_stores", [False, True])
def test_cc1121_desk_cli_clean_0101_rollback_db_preserves_0101_header_unpatched(
    tmp_path, monkeypatch, capsys, separate_stores
):
    """Fixture 3 (CC-1121): Clean 0101 rollback DB keeps exact 0101 header (never 0202) and zero writes."""
    cli = _load_editorial_cli("run_native_desktop_editorial_cc1121_0101")
    monkeypatch.setattr(cli.subprocess, "run", lambda *_args, **_kwargs: types.SimpleNamespace(returncode=0))

    primary_dir = tmp_path / f"primary_0101_{separate_stores}"
    primary_db = _build_durable_learning_fixture(
        tmp_path / f"stage_p0101_{separate_stores}",
        primary_dir,
        name="primary_0101.sqlite3",
        mode="rollback_0101",
        policy_version="pol-0101-primary",
        obs_id="obs-0101-p",
        collected_at_utc="2026-11-28T15:00:00Z",
        sample_count=4,
    )
    if separate_stores:
        secondary_dir = tmp_path / "secondary_0101"
        secondary_db = _build_durable_learning_fixture(
            tmp_path / "stage_s0101",
            secondary_dir,
            name="secondary_0101.sqlite3",
            mode="rollback_0101",
            policy_version="pol-0101-secondary",
            obs_id="obs-0101-s",
            collected_at_utc="2026-11-28T16:45:00Z",
            sample_count=5,
        )
        expected_policy = "pol-0101-secondary"
        expected_count = 5
        expected_collected = "2026-11-28T16:45:00Z"
        before_secondary = _dir_fingerprint_with_mtime(secondary_dir)
    else:
        secondary_dir = primary_dir
        secondary_db = primary_db
        expected_policy = "pol-0101-primary"
        expected_count = 4
        expected_collected = "2026-11-28T15:00:00Z"
        before_secondary = None

    before_primary = _dir_fingerprint_with_mtime(primary_dir)

    out_root = tmp_path / f"out_0101_{separate_stores}"
    profile_path = tmp_path / f"profile_0101_{separate_stores}.json"
    profile_path.write_text(
        json.dumps(
            {
                "store_path": str(primary_db),
                "published_memory_store": str(secondary_db),
                "editorial_output_root": str(out_root),
            }
        ),
        encoding="utf-8",
    )

    rc = cli.main(["desk", "--profile", str(profile_path)])
    assert rc == 0
    _ = capsys.readouterr()

    ws = json.loads((out_root / "desk" / "workspace.json").read_text(encoding="utf-8"))
    current = ws["audience_learning"]["current"]
    assert current["policy"]["policy_version"] == expected_policy
    assert current["policy"]["sample_count"] == expected_count
    assert current["policy"]["latest_collected_at_utc"] == expected_collected
    assert current["observation_counts"] == {"COLLECTED": 1}

    assert primary_db.read_bytes()[18:20] == b"\x01\x01"
    assert secondary_db.read_bytes()[18:20] == b"\x01\x01"
    assert _dir_fingerprint_with_mtime(primary_dir) == before_primary
    if before_secondary is not None:
        assert _dir_fingerprint_with_mtime(secondary_dir) == before_secondary


def test_cc1121_desk_cli_absent_secondary_store_creates_no_file_unpatched(
    tmp_path, monkeypatch, capsys
):
    """Fixture 4 (CC-1121): Separate, initially absent published_memory_store returns UNAVAILABLE with ZERO file creation."""
    cli = _load_editorial_cli("run_native_desktop_editorial_cc1121_absent_sec")
    monkeypatch.setattr(cli.subprocess, "run", lambda *_args, **_kwargs: types.SimpleNamespace(returncode=0))

    primary_dir = tmp_path / "primary_for_absent"
    primary_db = _build_durable_learning_fixture(
        tmp_path / "stage_primary_absent",
        primary_dir,
        name="primary.sqlite3",
        mode="rollback_0101",
        policy_version="pol-primary-only",
        obs_id="obs-primary-only",
        collected_at_utc="2026-11-28T11:00:00Z",
        sample_count=3,
    )
    absent_dir = tmp_path / "absent_sec_dir"
    absent_dir.mkdir(parents=True)
    absent_db = absent_dir / "never_created_published.sqlite3"
    assert not absent_db.exists()

    before_primary = _dir_fingerprint_with_mtime(primary_dir)
    before_absent_dir = _dir_fingerprint_with_mtime(absent_dir)

    out_root = tmp_path / "out_absent_sec"
    profile_path = tmp_path / "profile_absent_sec.json"
    profile_path.write_text(
        json.dumps(
            {
                "store_path": str(primary_db),
                "published_memory_store": str(absent_db),
                "editorial_output_root": str(out_root),
            }
        ),
        encoding="utf-8",
    )

    rc = cli.main(["desk", "--profile", str(profile_path)])
    assert rc == 0
    _ = capsys.readouterr()

    assert not absent_db.exists()
    assert sorted(p.name for p in absent_dir.iterdir()) == []
    assert _dir_fingerprint_with_mtime(absent_dir) == before_absent_dir
    assert _dir_fingerprint_with_mtime(primary_dir) == before_primary

    ws = json.loads((out_root / "desk" / "workspace.json").read_text(encoding="utf-8"))
    current = ws["audience_learning"]["current"]
    assert current["policy"]["decision"] == "UNAVAILABLE"
    assert current["policy"]["policy_version"] is None
    assert current["policy"]["sample_count"] == 0
    assert current["observation_counts"] == {}
    assert current["feedback"] == []
    assert current["follow_up_briefs"] == []


def test_cc1121_desk_cli_secondary_hot_journal_and_sidecar_junction_fail_closed_zero_write(
    tmp_path, monkeypatch
):
    """Secondary publication-history store enforces hot -journal and sidecar junction/reparse guards with 0 writes."""
    cli = _load_editorial_cli("run_native_desktop_editorial_cc1121_sec_guards")
    real_subprocess_run = cli.subprocess.run
    monkeypatch.setattr(cli.subprocess, "run", lambda *_args, **_kwargs: types.SimpleNamespace(returncode=0))

    primary_dir = tmp_path / "primary_guard"
    primary_db = _build_durable_learning_fixture(
        tmp_path / "stage_primary_guard",
        primary_dir,
        name="primary.sqlite3",
        mode="rollback_0101",
        policy_version="pol-primary-guard",
        obs_id="obs-primary-guard",
        collected_at_utc="2026-11-28T11:00:00Z",
        sample_count=1,
    )
    secondary_dir = tmp_path / "secondary_guard"
    secondary_db = _build_durable_learning_fixture(
        tmp_path / "stage_secondary_guard",
        secondary_dir,
        name="secondary.sqlite3",
        mode="rollback_0101",
        policy_version="pol-secondary-guard",
        obs_id="obs-secondary-guard",
        collected_at_utc="2026-11-28T11:30:00Z",
        sample_count=2,
    )

    # 1. Hot rollback -journal on secondary store MUST fail closed with 0 writes.
    hot_journal = secondary_db.with_name(secondary_db.name + "-journal")
    hot_journal.write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\x00" * 504)
    before_primary = _dir_fingerprint_with_mtime(primary_dir)
    before_secondary = _dir_fingerprint_with_mtime(secondary_dir)

    profile_path = tmp_path / "profile_sec_hot.json"
    profile_path.write_text(
        json.dumps(
            {
                "store_path": str(primary_db),
                "published_memory_store": str(secondary_db),
                "editorial_output_root": str(tmp_path / "out_sec_hot"),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        sqlite3.OperationalError,
        match=r"SQLITE_HOT_JOURNAL_ACTIVE|SQLITE_HOT_ROLLBACK_JOURNAL_PRESENT",
    ):
        cli.main(["desk", "--profile", str(profile_path)])
    assert _dir_fingerprint_with_mtime(primary_dir) == before_primary
    assert _dir_fingerprint_with_mtime(secondary_dir) == before_secondary
    hot_journal.unlink()

    # 2. Non-regular directory / Windows junction at each sidecar position (-journal, -wal, -shm)
    # MUST fail closed in BOTH standalone fallback and default desk CLI with 0 writes.
    decoy_target = tmp_path / "junction_decoy_target"
    decoy_target.mkdir()
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = secondary_db.with_name(secondary_db.name + suffix)
        if sys.platform == "win32":
            real_subprocess_run(
                ["cmd", "/c", "mklink", "/J", str(sidecar), str(decoy_target)],
                check=True,
                capture_output=True,
            )
        else:
            sidecar.mkdir()
        assert sidecar.lstat() is not None
        try:
            with pytest.raises(
                sqlite3.OperationalError,
                match=r"SQLITE_HOT_JOURNAL_ACTIVE|SQLITE_HOT_ROLLBACK_JOURNAL_PRESENT|SQLITE_HEADER_INVALID",
            ):
                with cli._open_desk_readonly_sqlite(secondary_db, use_shared_helper=False):
                    pytest.fail(f"Standalone fallback must refuse non-regular {suffix} sidecar")
            with pytest.raises(
                sqlite3.OperationalError,
                match=r"SQLITE_HOT_JOURNAL_ACTIVE|SQLITE_HOT_ROLLBACK_JOURNAL_PRESENT|SQLITE_HEADER_INVALID",
            ):
                cli.main(["desk", "--profile", str(profile_path)])
        finally:
            sidecar.rmdir()
    assert secondary_db.read_bytes()[18:20] == b"\x01\x01"
    assert _dir_fingerprint_with_mtime(primary_dir) == before_primary
