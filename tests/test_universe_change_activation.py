from __future__ import annotations

from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest

from aios.ingest.universe import UniverseEvent
from aios.storage.store import Store
from aios.universe_change import capture_universe_change_state
from aios.universe_change_activation import (
    ACTIVATION_POLICY_VERSION,
    _addition_tickers,
    _apply_activation_transaction,
    _deletion_tickers,
    _load_reference_projections,
    _mutate_reference_state,
    _validate_event_batch,
    _validate_staged_prices,
    parse_ivv_holdings,
)


def _seed_before(store: Store, tickers: tuple[str, ...] = ("AAA", "EA")) -> None:
    store.upsert_universe_membership(
        [
            {
                "universe_id": "sp500",
                "ticker": ticker,
                "security_id": f"security:{ticker.lower()}",
                "effective_start": "2026-01-02",
                "effective_end": "2026-08-04",
                "known_date": "2025-12-20",
                "end_known_date": "2026-08-03",
                "source": "reviewed:test",
            }
            for ticker in tickers
        ]
    )
    store.upsert_security_identities(
        [
            {
                "universe_id": "sp500",
                "ticker": ticker,
                "security_id": f"security:{ticker.lower()}",
                "effective_start": "2026-01-02",
                "effective_end": "2026-08-04",
                "known_date": "2025-12-20",
                "identity_status": "bounded_ticker",
                "source": "reviewed:test",
            }
            for ticker in tickers
        ]
    )
    store.upsert_reference_identities(
        issuers=[
            {
                "issuer_id": f"issuer:{ticker.lower()}",
                "canonical_name": f"{ticker} Inc.",
                "canonical_ticker": ticker,
                "source": "sec:test",
            }
            for ticker in tickers
        ],
        cik_history=[
            {
                "issuer_id": f"issuer:{ticker.lower()}",
                "cik": f"{position:010d}",
                "effective_start": "2026-01-02",
                "effective_end": "2026-08-04",
                "verified_date": "2026-08-03",
                "source": "sec:test",
            }
            for position, ticker in enumerate(tickers, 1)
        ],
        security_issuers=[
            {
                "security_id": f"security:{ticker.lower()}",
                "issuer_id": f"issuer:{ticker.lower()}",
                "effective_start": "2026-01-02",
                "effective_end": "2026-08-04",
                "verified_date": "2026-08-03",
                "source": "sec:test",
            }
            for ticker in tickers
        ],
        provider_symbols=[
            {
                "provider": "yfinance",
                "provider_symbol": ticker,
                "security_id": f"security:{ticker.lower()}",
                "data_start": "2026-01-02",
                "data_end": "2026-08-04",
                "mapping_status": "verified",
                "verified_date": "2026-08-03",
                "source": "provider:test",
            }
            for ticker in tickers
        ],
    )


def _base_plan(before_state_sha256: str, before_member_set_sha256: str) -> dict:
    event_id = "uce-" + "a" * 64
    changes = [
        {
            "effective_date": "2026-08-05",
            "action": "addition",
            "company_name": "Ferguson Enterprises Inc.",
            "ticker": "FERG",
        },
        {
            "effective_date": "2026-08-05",
            "action": "deletion",
            "company_name": "Electronic Arts Inc.",
            "ticker": "EA",
        },
    ]
    return {
        "event_id": event_id,
        "universe_id": "sp500",
        "source_attestation_id": "attestation:test",
        "official_release_url": "https://press.spglobal.com/test-event",
        "announcement_date": "2026-07-31",
        "effective_date": "2026-08-05",
        "prior_coverage_through": "2026-08-03",
        "requested_coverage_through": "2026-08-06",
        "before_state": {"member_count": 2},
        "before_state_sha256": before_state_sha256,
        "before_member_set_sha256": before_member_set_sha256,
        "change_rows": changes,
        "change_rows_sha256": "b" * 64,
        "evidence": [
            {
                "role": "candidate_release_detail_000",
                "snapshot_id": "raw-detail",
            },
            {
                "role": "independent_component_snapshot",
                "snapshot_id": "raw-component",
            },
        ],
    }


def _reference() -> dict:
    return {
        "ticker": "FERG",
        "security_id": "security:ferg",
        "issuer_id": "issuer:ferg",
        "cik": "0000000003",
        "issuer": {
            "issuer_id": "issuer:ferg",
            "canonical_name": "Ferguson Enterprises Inc.",
            "canonical_ticker": "FERG",
            "cik": "0000000003",
            "effective_start": "2026-08-05",
            "effective_end": "2026-08-07",
            "verified_date": "2026-08-07",
            "source": "https://data.sec.gov/submissions/CIK0000000003.json",
        },
        "owner": {
            "security_id": "security:ferg",
            "issuer_id": "issuer:ferg",
            "effective_start": "2026-08-05",
            "effective_end": "2026-08-07",
            "verified_date": "2026-08-07",
            "source": "https://data.sec.gov/submissions/CIK0000000003.json",
        },
        "provider": {
            "provider": "yfinance",
            "provider_symbol": "FERG",
            "security_id": "security:ferg",
            "data_start": "2026-08-05",
            "data_end": "2026-08-07",
            "mapping_status": "verified",
            "verified_date": "2026-08-07",
            "source": "https://query1.finance.yahoo.com/v8/finance/chart/FERG",
        },
        "review": {
            "review_status": "accepted",
            "sec_payload_sha256": "c" * 64,
            "price_payload_sha256": "d" * 64,
        },
    }


def _prices() -> list[dict]:
    return [
        {
            "ticker": "FERG",
            "security_id": "security:ferg",
            "provider_symbol": "FERG",
            "date": day,
            "open": 250.0,
            "high": 260.0,
            "low": 245.0,
            "close": close,
            "adj_close": close,
            "volume": 1000,
            "dividends": 0.0,
            "split_ratio": 1.0,
            "actions_complete": True,
            "close_split_adjusted": True,
            "split_normalization_factor": 1.0,
            "split_normalization_through": "2026-08-06",
            "source": "yfinance",
        }
        for day, close in (("2026-08-05", 255.0), ("2026-08-06", 257.0))
    ]


def _insert_attestation(store: Store) -> None:
    store.execute(
        """
        INSERT INTO universe_coverage_attestations
        (attestation_id, run_id, universe_id, prior_coverage_through,
         requested_coverage_through, checked_at, completed_new_york_date,
         status, official_source_url, component_source_url,
         official_release_count, relevant_release_count, reviewed_member_count,
         component_count, reviewed_member_set_sha256, component_set_sha256,
         identity_match_count, identity_mismatch_count, candidate_releases_json,
         mismatch_detail_json, membership_rows_extended, security_rows_extended,
         owner_rows_extended, cik_rows_extended, provider_rows_extended, detail)
        VALUES ('attestation:test', 'attestation-run', 'sp500', DATE '2026-08-03',
                DATE '2026-08-06', now(), DATE '2026-08-06',
                'blocked_review_required', 'https://press.spglobal.com/archive',
                'https://example.test/components', 1, 1, 2, 2, ?, ?, 2, 0,
                '[]', '{}', 0, 0, 0, 0, 0, 'review required')
        """,
        ("e" * 64, "e" * 64),
    )


def test_parse_ivv_holdings_requires_post_event_ticker_set() -> None:
    header = (
        "Ticker,Name,Sector,Asset Class,Market Value,Weight (%),Notional Value,"
        "Quantity,Price,Location,Exchange,Currency,FX Rate,Market Currency,Accrual Date"
    )
    equities = [
        f'"T{position:03d}","Company {position}","Industrials","Equity","1","0.1",'
        '"1","1","1","United States","NYSE","USD","1","USD","-"'
        for position in range(489)
    ]
    equities.append(
        '"FERG","FERGUSON ENTERPRISES INC","Industrials","Equity","1","0.1",'
        '"1","1","1","United States","NYSE","USD","1","USD","-"'
    )
    payload = (
        "iShares Core S&P 500 ETF\n"
        'Fund Holdings as of,"Aug 05, 2026"\n'
        'Inception Date,"May 15, 2000"\nShares Outstanding,"1"\n'
        'Stock,"-"\nBond,"-"\nCash,"-"\nOther,"-"\n\n'
        f"{header}\n" + "\n".join(equities) + "\n"
    ).encode()

    parsed = parse_ivv_holdings(payload)

    assert parsed["as_of"] == "2026-08-05"
    assert parsed["equity_count"] == 490
    assert "FERG" in parsed["tickers"]
    assert "EA" not in parsed["tickers"]


def test_atomic_activation_receipt_reopens_and_paper_is_untouched(tmp_path: Path) -> None:
    database = tmp_path / "aios.duckdb"
    store = Store(database)
    try:
        _seed_before(store)
        _insert_attestation(store)
        before = capture_universe_change_state(
            store=store,
            universe_id="sp500",
            coverage_through=date(2026, 8, 3),
            expected_member_count=2,
        )
        base = _base_plan(before.state_sha256, before.member_set_sha256)
        store.execute("BEGIN TRANSACTION")
        counts = _mutate_reference_state(
            store=store,
            base_plan=base,
            references=[_reference()],
            price_rows_by_ticker={"FERG": _prices()},
        )
        after = capture_universe_change_state(
            store=store,
            universe_id="sp500",
            coverage_through=date(2026, 8, 6),
            expected_member_count=2,
        )
        store.execute("ROLLBACK")
        fundamental_run = str(uuid4())
        price_run = str(uuid4())
        activation_run = str(uuid4())
        store.record_ingest(
            run_id=fundamental_run,
            source="test",
            table_name="fundamentals_staging",
            status="warning",
        )
        store.record_ingest(
            run_id=price_run,
            source="test",
            table_name="prices_staging",
            status="success",
        )
        plan = {
            "event_id": base["event_id"],
            "actor": "owner:test",
            "activation_run_id": activation_run,
            "base_plan": base,
            "references": [_reference()],
            "stage_evidence": {
                "price_run_id": price_run,
                "fundamental_run_id": fundamental_run,
                "entrants": [
                    {
                        "ticker": "FERG",
                        "security_id": "security:ferg",
                        "prices": {"run_id": price_run, "rows": _prices()},
                        "fundamentals": {
                            "run_id": fundamental_run,
                            "status": "fundamentals_pending",
                        },
                    }
                ],
                "holdings": {"review": {"as_of": "2026-08-05"}},
            },
            "backup": {"manifest_sha256": "f" * 64},
            "expected_after": {
                "member_count": 2,
                "member_set_sha256": after.member_set_sha256,
                "state_sha256": after.state_sha256,
                "counts": counts,
            },
        }
        result = _apply_activation_transaction(
            store=store,
            project_root=tmp_path,
            plan=plan,
            plan_sha256="1" * 64,
            actor="owner:test",
        )
    finally:
        store.close()

    refreshed = Store(database)
    try:
        refreshed.execute(
            """
            UPDATE prices
            SET open = 251.0, high = 261.0, low = 246.0, close = 256.0,
                adj_close = 256.0, volume = 2000,
                source = 'yfinance:ohlc-envelope-v1'
            WHERE ticker = 'FERG' AND date = DATE '2026-08-05'
            """
        )
    finally:
        refreshed.close()

    reopened = Store(database, read_only=True)
    try:
        rows = reopened.query("SELECT * FROM universe_constituent_change_activations")
        current = capture_universe_change_state(
            store=reopened,
            universe_id="sp500",
            coverage_through=date(2026, 8, 6),
            expected_member_count=2,
        )
    finally:
        reopened.close()

    assert len(rows) == 1
    assert rows[0]["policy_version"] == ACTIVATION_POLICY_VERSION
    assert result.after_state_sha256 == current.state_sha256
    assert [row["ticker"] for row in current.payload["members"]] == ["AAA", "FERG"]
    assert result.paper_mutated is False
    assert result.broker_used is False


# ---------------------------------------------------------------------------
# `prepare_sp500_constituent_activation` was originally hardcoded end-to-end
# for the exact EA-to-FERG event: literal ticker string comparisons in event,
# reference, and price validation meant no other addition/deletion pair could
# ever be prepared. These tests prove the generalized helpers accept an
# arbitrary reviewed ticker pair and still reject a mismatched one, rather
# than trusting that "tests pass" when no test ever exercised a second event.
# ---------------------------------------------------------------------------


def _event(ticker: str, action: str, *, effective: str, known: str, source: str) -> UniverseEvent:
    return UniverseEvent(
        universe_id="sp500",
        ticker=ticker,
        effective_date=date.fromisoformat(effective),
        action=action,
        known_date=date.fromisoformat(known),
        source=source,
    )


def test_validate_event_batch_accepts_an_arbitrary_addition_deletion_pair() -> None:
    source = "https://press.spglobal.com/example-release"
    events = [
        _event("AVB", "deletion", effective="2026-08-18", known="2026-08-13", source=source),
        _event("RDDT", "addition", effective="2026-08-18", known="2026-08-13", source=source),
    ]
    projection = _validate_event_batch(
        events,
        official_release_url=source,
        expected_effective_date=date(2026, 8, 18),
    )
    assert _addition_tickers(projection) == ["RDDT"]
    assert _deletion_tickers(projection) == ["AVB"]


def test_validate_event_batch_accepts_additions_without_deletions() -> None:
    source = "https://press.spglobal.com/example-release"
    events = [
        _event("RDDT", "addition", effective="2026-08-18", known="2026-08-13", source=source),
        _event("AVB", "addition", effective="2026-08-18", known="2026-08-13", source=source),
    ]
    projection = _validate_event_batch(
        events,
        official_release_url=source,
        expected_effective_date=date(2026, 8, 18),
    )
    assert _addition_tickers(projection) == ["AVB", "RDDT"]
    assert _deletion_tickers(projection) == []


def test_validate_event_batch_rejects_a_deletion_only_release() -> None:
    source = "https://press.spglobal.com/example-release"
    events = [
        _event("AVB", "deletion", effective="2026-08-18", known="2026-08-13", source=source),
    ]
    with pytest.raises(ValueError, match="at least one official addition"):
        _validate_event_batch(
            events,
            official_release_url=source,
            expected_effective_date=date(2026, 8, 18),
        )


def test_validate_event_batch_accepts_several_balanced_pairs() -> None:
    source = "https://press.spglobal.com/example-release"
    events = [
        _event("BE", "addition", effective="2026-09-21", known="2026-09-04", source=source),
        _event("TAP", "deletion", effective="2026-09-21", known="2026-09-04", source=source),
        _event("ILMN", "addition", effective="2026-09-21", known="2026-09-04", source=source),
        _event("TTD", "deletion", effective="2026-09-21", known="2026-09-04", source=source),
        _event("P", "addition", effective="2026-09-21", known="2026-09-04", source=source),
        _event("BLDR", "deletion", effective="2026-09-21", known="2026-09-04", source=source),
    ]
    projection = _validate_event_batch(
        events,
        official_release_url=source,
        expected_effective_date=date(2026, 9, 21),
    )
    assert _addition_tickers(projection) == ["BE", "ILMN", "P"]
    assert _deletion_tickers(projection) == ["BLDR", "TAP", "TTD"]


def test_validate_event_batch_accepts_unbalanced_sides() -> None:
    source = "https://press.spglobal.com/example-release"
    events = [
        _event("BE", "addition", effective="2026-09-21", known="2026-09-04", source=source),
        _event("ILMN", "addition", effective="2026-09-21", known="2026-09-04", source=source),
        _event("TAP", "deletion", effective="2026-09-21", known="2026-09-04", source=source),
    ]
    projection = _validate_event_batch(
        events,
        official_release_url=source,
        expected_effective_date=date(2026, 9, 21),
    )
    assert _addition_tickers(projection) == ["BE", "ILMN"]
    assert _deletion_tickers(projection) == ["TAP"]


def test_validate_event_batch_rejects_same_ticker_on_both_sides() -> None:
    source = "https://press.spglobal.com/example-release"
    events = [
        _event("RDDT", "deletion", effective="2026-08-18", known="2026-08-13", source=source),
        _event("RDDT", "addition", effective="2026-08-18", known="2026-08-13", source=source),
    ]
    with pytest.raises(ValueError, match="at least one official addition"):
        _validate_event_batch(
            events,
            official_release_url=source,
            expected_effective_date=date(2026, 8, 18),
        )


def test_validate_event_batch_rejects_wrong_release_url() -> None:
    events = [
        _event(
            "AVB",
            "deletion",
            effective="2026-08-18",
            known="2026-08-13",
            source="https://press.spglobal.com/example-release",
        ),
        _event(
            "RDDT",
            "addition",
            effective="2026-08-18",
            known="2026-08-13",
            source="https://press.spglobal.com/a-different-release",
        ),
    ]
    with pytest.raises(ValueError, match="at least one official addition"):
        _validate_event_batch(
            events,
            official_release_url="https://press.spglobal.com/example-release",
            expected_effective_date=date(2026, 8, 18),
        )


def test_validate_staged_prices_checks_the_given_ticker_not_a_literal() -> None:
    rows = [
        {
            "date": "2026-08-18",
            "ticker": "RDDT",
            "security_id": "aios:bounded:sp500:rddt",
            "source": "yfinance",
            "close": 100.0,
            "adj_close": 100.0,
            "volume": 1,
        }
    ]
    result = _validate_staged_prices(
        rows, ticker="RDDT", start=date(2026, 8, 18), end=date(2026, 8, 19)
    )
    assert result["rows"] == 1

    # Rows correctly labeled for a different ticker than requested still fail.
    with pytest.raises(ValueError, match="staged FERG prices"):
        _validate_staged_prices(rows, ticker="FERG", start=date(2026, 8, 18), end=date(2026, 8, 19))


def _write_reference_batch(stem: Path, *, ticker: str, cik: str, effective: str) -> None:
    issuer_id = f"aios:issuer:sec:{cik}"
    security_id = f"aios:bounded:sp500:{ticker.lower()}"
    end = date.fromisoformat(effective) + (date(2026, 8, 7) - date(2026, 8, 5))
    end_iso = end.isoformat()
    stem.parent.mkdir(parents=True, exist_ok=True)
    Path(f"{stem}_issuer_ciks.csv").write_text(
        "issuer_id,canonical_name,canonical_ticker,cik,effective_start,effective_end,"
        "verified_date,source\n"
        f"{issuer_id},{ticker} Inc.,{ticker},{cik},{effective},{end_iso},{effective},"
        f"https://data.sec.gov/submissions/CIK{cik}.json\n",
        encoding="utf-8",
    )
    Path(f"{stem}_security_issuers.csv").write_text(
        "security_id,issuer_id,effective_start,effective_end,verified_date,source\n"
        f"{security_id},{issuer_id},{effective},{end_iso},{effective},"
        f"https://data.sec.gov/submissions/CIK{cik}.json\n",
        encoding="utf-8",
    )
    Path(f"{stem}_provider_symbols.csv").write_text(
        "provider,provider_symbol,security_id,data_start,data_end,mapping_status,"
        "verified_date,source\n"
        f"yfinance,{ticker},{security_id},{effective},{end_iso},verified,{effective},"
        f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}\n",
        encoding="utf-8",
    )
    sec_hash = "b" * 64
    price_hash = "c" * 64
    Path(f"{stem}_review.csv").write_text(
        "ticker,security_id,issuer_id,cik,sec_name,sec_ticker,assignment_start,"
        "assignment_end,provider,provider_symbol,provider_rows,provider_first_date,"
        "provider_last_date,sec_payload_sha256,sec_history_sources,price_payload_sha256,"
        "review_status,reason,verified_date,sec_source,provider_source\n"
        f"{ticker},{security_id},{issuer_id},{cik},{ticker} Inc.,{ticker},{effective},"
        f"{end_iso},yfinance,{ticker},2,{effective},{end_iso},{sec_hash},,{price_hash},"
        f"accepted,,{effective},https://data.sec.gov/submissions/CIK{cik}.json,"
        f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}\n",
        encoding="utf-8",
    )


def _reference_files(stem: Path) -> dict[str, Path]:
    return {
        "reference_00_issuer_ciks": Path(f"{stem}_issuer_ciks.csv"),
        "reference_00_security_issuers": Path(f"{stem}_security_issuers.csv"),
        "reference_00_provider_symbols": Path(f"{stem}_provider_symbols.csv"),
        "reference_00_review": Path(f"{stem}_review.csv"),
    }


def test_load_reference_projections_accepts_the_expected_ticker(tmp_path: Path) -> None:
    stem = tmp_path / "reference_batch"
    _write_reference_batch(stem, ticker="RDDT", cik="0009999999", effective="2026-08-18")
    references = _load_reference_projections(
        _reference_files(stem),
        expected_effective_date=date(2026, 8, 18),
        expected_tickers=["RDDT"],
    )
    assert [reference["ticker"] for reference in references] == ["RDDT"]
    assert references[0]["cik"] == "0009999999"


def test_load_reference_projections_rejects_a_ticker_mismatch(tmp_path: Path) -> None:
    stem = tmp_path / "reference_batch"
    _write_reference_batch(stem, ticker="RDDT", cik="0009999999", effective="2026-08-18")
    # A reference batch reviewed for RDDT must not be silently accepted when
    # a different ticker (e.g. a stale FERG batch) is the one actually
    # expected for this event.
    with pytest.raises(ValueError, match="do not match the official additions"):
        _load_reference_projections(
            _reference_files(stem),
            expected_effective_date=date(2026, 8, 18),
            expected_tickers=["FERG"],
        )


def test_load_reference_projections_requires_one_batch_per_addition(tmp_path: Path) -> None:
    stem = tmp_path / "reference_batch"
    _write_reference_batch(stem, ticker="RDDT", cik="0009999999", effective="2026-08-18")
    with pytest.raises(ValueError, match="one complete accepted reference per addition"):
        _load_reference_projections(
            _reference_files(stem),
            expected_effective_date=date(2026, 8, 18),
            expected_tickers=["RDDT", "FERG"],
        )


def test_load_reference_projections_merges_several_entrants(tmp_path: Path) -> None:
    first = tmp_path / "ref_be"
    second = tmp_path / "ref_p"
    _write_reference_batch(first, ticker="BE", cik="0001664703", effective="2026-09-21")
    _write_reference_batch(second, ticker="P", cik="0001474432", effective="2026-09-21")
    files = {
        **_reference_files(first),
        **{
            label.replace("reference_00", "reference_01"): path
            for label, path in _reference_files(second).items()
        },
    }
    references = _load_reference_projections(
        files,
        expected_effective_date=date(2026, 9, 21),
        expected_tickers=["P", "BE"],
    )
    assert [reference["ticker"] for reference in references] == ["BE", "P"]
    assert references[0]["security_id"] == "aios:bounded:sp500:be"


# ---------------------------------------------------------------------------
# Multi-pair releases (several simultaneous additions/deletions) and securities
# that return to the index must activate atomically through the same path as a
# single replacement, and their receipts must still verify on reopen.
# ---------------------------------------------------------------------------


def _entering_reference(ticker: str, cik: str, *, effective: str = "2026-08-05") -> dict:
    security_id = f"security:{ticker.lower()}"
    issuer_id = f"issuer:{ticker.lower()}"
    source = f"https://data.sec.gov/submissions/CIK{cik}.json"
    return {
        "ticker": ticker,
        "security_id": security_id,
        "issuer_id": issuer_id,
        "cik": cik,
        "issuer": {
            "issuer_id": issuer_id,
            "canonical_name": f"{ticker} Inc.",
            "canonical_ticker": ticker,
            "cik": cik,
            "effective_start": effective,
            "effective_end": "2026-08-07",
            "verified_date": "2026-08-07",
            "source": source,
        },
        "owner": {
            "security_id": security_id,
            "issuer_id": issuer_id,
            "effective_start": effective,
            "effective_end": "2026-08-07",
            "verified_date": "2026-08-07",
            "source": source,
        },
        "provider": {
            "provider": "yfinance",
            "provider_symbol": ticker,
            "security_id": security_id,
            "data_start": effective,
            "data_end": "2026-08-07",
            "mapping_status": "verified",
            "verified_date": "2026-08-07",
            "source": f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
        },
        "review": {
            "review_status": "accepted",
            "sec_payload_sha256": "c" * 64,
            "price_payload_sha256": "d" * 64,
        },
    }


def _entering_prices(ticker: str) -> list[dict]:
    return [
        {
            **row,
            "ticker": ticker,
            "security_id": f"security:{ticker.lower()}",
            "provider_symbol": ticker,
        }
        for row in _prices()
    ]


def _multi_base_plan(
    store: Store,
    *,
    additions: tuple[str, ...],
    deletions: tuple[str, ...],
    member_count: int,
) -> dict:
    before = capture_universe_change_state(
        store=store,
        universe_id="sp500",
        coverage_through=date(2026, 8, 3),
        expected_member_count=member_count,
    )
    base = _base_plan(before.state_sha256, before.member_set_sha256)
    base["before_state"] = {"member_count": member_count}
    base["change_rows"] = [
        {
            "effective_date": "2026-08-05",
            "action": action,
            "company_name": f"{ticker} Inc.",
            "ticker": ticker,
        }
        for action, tickers in (("addition", additions), ("deletion", deletions))
        for ticker in tickers
    ]
    return base


def test_two_pair_activation_is_atomic_and_receipt_reopens(tmp_path: Path) -> None:
    database = tmp_path / "aios.duckdb"
    additions = ("FERG", "NEWC")
    store = Store(database)
    try:
        _seed_before(store, ("AAA", "BBB", "EA", "GE"))
        _insert_attestation(store)
        base = _multi_base_plan(store, additions=additions, deletions=("EA", "GE"), member_count=4)
        references = [
            _entering_reference("FERG", "0000000013"),
            _entering_reference("NEWC", "0000000015"),
        ]
        prices = {ticker: _entering_prices(ticker) for ticker in additions}
        store.execute("BEGIN TRANSACTION")
        counts = _mutate_reference_state(
            store=store, base_plan=base, references=references, price_rows_by_ticker=prices
        )
        after = capture_universe_change_state(
            store=store,
            universe_id="sp500",
            coverage_through=date(2026, 8, 6),
            expected_member_count=4,
        )
        store.execute("ROLLBACK")
        assert counts["membership_added"] == 2
        assert counts["membership_deleted"] == 2
        assert counts["security_master_added"] == 2
        assert counts["price_rows_added"] == 4

        entrants = []
        for ticker in additions:
            price_run, fundamental_run = str(uuid4()), str(uuid4())
            store.record_ingest(
                run_id=fundamental_run,
                source="test",
                table_name="fundamentals_staging",
                status="warning",
            )
            store.record_ingest(
                run_id=price_run, source="test", table_name="prices_staging", status="success"
            )
            entrants.append(
                {
                    "ticker": ticker,
                    "security_id": f"security:{ticker.lower()}",
                    "prices": {"run_id": price_run, "rows": prices[ticker]},
                    "fundamentals": {
                        "run_id": fundamental_run,
                        "status": "fundamentals_pending",
                    },
                }
            )
        aggregate_price, aggregate_fundamental = str(uuid4()), str(uuid4())
        store.record_ingest(
            run_id=aggregate_fundamental,
            source="test",
            table_name="fundamentals_staging",
            status="warning",
        )
        store.record_ingest(
            run_id=aggregate_price, source="test", table_name="prices_staging", status="success"
        )
        plan = {
            "event_id": base["event_id"],
            "actor": "owner:test",
            "activation_run_id": str(uuid4()),
            "base_plan": base,
            "references": references,
            "stage_evidence": {
                "price_run_id": aggregate_price,
                "fundamental_run_id": aggregate_fundamental,
                "entrants": entrants,
                "holdings": {"review": {"as_of": "2026-08-05"}},
            },
            "backup": {"manifest_sha256": "f" * 64},
            "expected_after": {
                "member_count": 4,
                "member_set_sha256": after.member_set_sha256,
                "state_sha256": after.state_sha256,
                "counts": counts,
            },
        }
        result = _apply_activation_transaction(
            store=store,
            project_root=tmp_path,
            plan=plan,
            plan_sha256="1" * 64,
            actor="owner:test",
        )
    finally:
        store.close()

    # Reopening replays semantic verification of the append-only receipt.
    reopened = Store(database, read_only=True)
    try:
        rows = reopened.query("SELECT * FROM universe_constituent_change_activations")
        current = capture_universe_change_state(
            store=reopened,
            universe_id="sp500",
            coverage_through=date(2026, 8, 6),
            expected_member_count=4,
        )
    finally:
        reopened.close()
    assert len(rows) == 1
    assert result.after_state_sha256 == current.state_sha256
    assert [row["ticker"] for row in current.payload["members"]] == [
        "AAA",
        "BBB",
        "FERG",
        "NEWC",
    ]


def test_two_pair_activation_rejects_references_that_miss_an_addition(tmp_path: Path) -> None:
    store = Store(tmp_path / "aios.duckdb")
    try:
        _seed_before(store, ("AAA", "BBB", "EA", "GE"))
        base = _multi_base_plan(
            store, additions=("FERG", "NEWC"), deletions=("EA", "GE"), member_count=4
        )
        store.execute("BEGIN TRANSACTION")
        with pytest.raises(ValueError, match="do not match the official additions"):
            _mutate_reference_state(
                store=store,
                base_plan=base,
                references=[_entering_reference("FERG", "0000000013")],
                price_rows_by_ticker={"FERG": _entering_prices("FERG")},
            )
        store.execute("ROLLBACK")
    finally:
        store.close()


def test_spin_off_addition_without_a_deletion_grows_the_universe(tmp_path: Path) -> None:
    store = Store(tmp_path / "aios.duckdb")
    try:
        _seed_before(store)
        base = _multi_base_plan(store, additions=("FERG",), deletions=(), member_count=2)
        store.execute("BEGIN TRANSACTION")
        counts = _mutate_reference_state(
            store=store,
            base_plan=base,
            references=[_entering_reference("FERG", "0000000013")],
            price_rows_by_ticker={"FERG": _entering_prices("FERG")},
        )
        after = capture_universe_change_state(
            store=store,
            universe_id="sp500",
            coverage_through=date(2026, 8, 6),
            expected_member_count=3,
        )
        store.execute("ROLLBACK")
    finally:
        store.close()

    assert counts["membership_deleted"] == 0
    assert counts["membership_added"] == 1
    assert counts["membership_extended"] == 2
    assert [row["ticker"] for row in after.payload["members"]] == ["AAA", "EA", "FERG"]


def test_net_deletion_release_shrinks_the_universe(tmp_path: Path) -> None:
    store = Store(tmp_path / "aios.duckdb")
    try:
        _seed_before(store, ("AAA", "BBB", "EA", "GE"))
        base = _multi_base_plan(store, additions=("FERG",), deletions=("EA", "GE"), member_count=4)
        base["before_state"] = {"member_count": 4}
        store.execute("BEGIN TRANSACTION")
        counts = _mutate_reference_state(
            store=store,
            base_plan=base,
            references=[_entering_reference("FERG", "0000000013")],
            price_rows_by_ticker={"FERG": _entering_prices("FERG")},
        )
        after = capture_universe_change_state(
            store=store,
            universe_id="sp500",
            coverage_through=date(2026, 8, 6),
            expected_member_count=3,
        )
        store.execute("ROLLBACK")
    finally:
        store.close()

    assert counts["membership_deleted"] == 2
    assert counts["membership_added"] == 1
    assert [row["ticker"] for row in after.payload["members"]] == ["AAA", "BBB", "FERG"]


def _seed_returning_security(store: Store, *, cik: str = "0000000009") -> None:
    store.upsert_universe_membership(
        [
            {
                "universe_id": "sp500",
                "ticker": "RET",
                "security_id": "security:ret",
                "effective_start": "2024-01-02",
                "effective_end": "2025-06-02",
                "known_date": "2023-12-20",
                "end_known_date": "2025-05-30",
                "source": "reviewed:test",
            }
        ]
    )
    store.upsert_security_identities(
        [
            {
                "universe_id": "sp500",
                "ticker": "RET",
                "security_id": "security:ret",
                "effective_start": "2024-01-02",
                "effective_end": "2025-06-02",
                "known_date": "2023-12-20",
                "identity_status": "bounded_ticker",
                "source": "reviewed:test",
            }
        ]
    )
    store.upsert_reference_identities(
        issuers=[
            {
                "issuer_id": "issuer:ret",
                "canonical_name": "RET Inc.",
                "canonical_ticker": "RET",
                "source": "sec:test",
            }
        ],
        cik_history=[
            {
                "issuer_id": "issuer:ret",
                "cik": cik,
                "effective_start": "2024-01-02",
                "effective_end": "2025-06-02",
                "verified_date": "2025-05-30",
                "source": "sec:test",
            }
        ],
        security_issuers=[
            {
                "security_id": "security:ret",
                "issuer_id": "issuer:ret",
                "effective_start": "2024-01-02",
                "effective_end": "2025-06-02",
                "verified_date": "2025-05-30",
                "source": "sec:test",
            }
        ],
        provider_symbols=[
            {
                "provider": "yfinance",
                "provider_symbol": "RET",
                "security_id": "security:ret",
                "data_start": "2024-01-02",
                "data_end": "2025-06-02",
                "mapping_status": "verified",
                "verified_date": "2025-05-30",
                "source": "provider:test",
            }
        ],
    )


def test_returning_security_reuses_its_identity_and_adds_new_intervals(tmp_path: Path) -> None:
    store = Store(tmp_path / "aios.duckdb")
    try:
        _seed_before(store)
        _seed_returning_security(store)
        base = _multi_base_plan(store, additions=("RET",), deletions=("EA",), member_count=2)
        store.execute("BEGIN TRANSACTION")
        counts = _mutate_reference_state(
            store=store,
            base_plan=base,
            references=[_entering_reference("RET", "0000000009")],
            price_rows_by_ticker={"RET": _entering_prices("RET")},
        )
        intervals = store.query(
            "SELECT effective_start, effective_end FROM universe_membership "
            "WHERE ticker = 'RET' ORDER BY effective_start"
        )
        masters = store.query("SELECT 1 FROM security_master WHERE security_id = 'security:ret'")
        store.execute("ROLLBACK")
    finally:
        store.close()

    assert counts["membership_added"] == 1
    assert counts["security_master_added"] == 0
    assert counts["issuer_added"] == 0
    assert [str(row["effective_start"]) for row in intervals] == ["2024-01-02", "2026-08-05"]
    assert len(masters) == 1


def test_returning_security_with_a_different_cik_is_rejected(tmp_path: Path) -> None:
    store = Store(tmp_path / "aios.duckdb")
    try:
        _seed_before(store)
        _seed_returning_security(store, cik="0000000009")
        base = _multi_base_plan(store, additions=("RET",), deletions=("EA",), member_count=2)
        store.execute("BEGIN TRANSACTION")
        with pytest.raises(ValueError, match="returning security identity differs"):
            _mutate_reference_state(
                store=store,
                base_plan=base,
                references=[_entering_reference("RET", "0000000777")],
                price_rows_by_ticker={"RET": _entering_prices("RET")},
            )
        store.execute("ROLLBACK")
    finally:
        store.close()


def test_member_that_never_left_cannot_be_added_again(tmp_path: Path) -> None:
    store = Store(tmp_path / "aios.duckdb")
    try:
        _seed_before(store)
        base = _multi_base_plan(store, additions=("AAA",), deletions=("EA",), member_count=2)
        store.execute("BEGIN TRANSACTION")
        with pytest.raises(ValueError, match="already exists or activation is partial"):
            _mutate_reference_state(
                store=store,
                base_plan=base,
                references=[_entering_reference("AAA", "0000000001")],
                price_rows_by_ticker={"AAA": _entering_prices("AAA")},
            )
        store.execute("ROLLBACK")
    finally:
        store.close()


def _insert_stray_price(store: Store, *, ticker: str, day: str, security_id: str | None) -> None:
    store.execute(
        """
        INSERT INTO prices (ticker, security_id, date, close, source)
        VALUES (?, ?, CAST(? AS DATE), 1.0, 'yfinance')
        """,
        (ticker, security_id, day),
    )


def test_ungoverned_prefetched_prices_are_replaced_by_staged_rows(tmp_path: Path) -> None:
    store = Store(tmp_path / "aios.duckdb")
    try:
        _seed_before(store)
        _insert_stray_price(store, ticker="FERG", day="2026-08-05", security_id=None)
        base = _multi_base_plan(store, additions=("FERG",), deletions=("EA",), member_count=2)
        store.execute("BEGIN TRANSACTION")
        counts = _mutate_reference_state(
            store=store,
            base_plan=base,
            references=[_entering_reference("FERG", "0000000013")],
            price_rows_by_ticker={"FERG": _entering_prices("FERG")},
        )
        stored = store.query(
            "SELECT security_id, close FROM prices WHERE ticker = 'FERG' ORDER BY date"
        )
        store.execute("ROLLBACK")
    finally:
        store.close()

    assert counts["price_rows_replaced"] == 1
    assert counts["price_rows_added"] == 2
    assert [row["security_id"] for row in stored] == ["security:ferg", "security:ferg"]
    assert stored[0]["close"] == 255.0


def test_governed_prefetched_prices_block_activation(tmp_path: Path) -> None:
    store = Store(tmp_path / "aios.duckdb")
    try:
        _seed_before(store)
        _insert_stray_price(store, ticker="FERG", day="2026-08-05", security_id="security:ferg")
        base = _multi_base_plan(store, additions=("FERG",), deletions=("EA",), member_count=2)
        store.execute("BEGIN TRANSACTION")
        with pytest.raises(ValueError, match="already exist under a governed identity"):
            _mutate_reference_state(
                store=store,
                base_plan=base,
                references=[_entering_reference("FERG", "0000000013")],
                price_rows_by_ticker={"FERG": _entering_prices("FERG")},
            )
        store.execute("ROLLBACK")
    finally:
        store.close()
