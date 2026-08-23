from __future__ import annotations

import gzip
import sys
from datetime import date
from http.client import IncompleteRead
from types import SimpleNamespace

import duckdb
import pandas as pd
import pytest
from tenacity import wait_none

from aios.factor_batch import DecisionScopedFactorStore
from aios.factors import composite as composite_factor
from aios.factors import quality as quality_factor
from aios.factors import value as value_factor
from aios.factors.common import (
    deduped_history,
    factor_cache_scope,
    factor_price_history,
    metric_value,
    positive_number,
    ttm_sum,
)
from aios.factors.common import (
    latest_price as factor_latest_price,
)
from aios.factors.market_factors import MarketFactorSnapshot
from aios.factors.policy import (
    BASELINE_FACTOR_WEIGHTS,
    REGIME_FACTOR_WEIGHTS,
    qvml_weights_for_regime,
)
from aios.factors.quality import QualitySnapshot
from aios.factors.value import ValueSnapshot, compute_value_raw
from aios.ingest import edgar
from aios.ingest import fred as fred_ingest
from aios.macro.regime import GROWTH_SERIES, compute_regime
from aios.raw_snapshots import verify_raw_snapshots
from aios.storage.store import Store


def _fundamental(
    ticker: str,
    period_end: str,
    as_of: str,
    metric: str,
    value: float,
    *,
    quarter_value: float | None = None,
    fiscal_period: str = "Q1_2023",
) -> dict:
    return {
        "ticker": ticker,
        "period_end": period_end,
        "as_of_date": as_of,
        "fiscal_period": fiscal_period,
        "statement": "income",
        "metric": metric,
        "value": value,
        "quarter_value": value if quarter_value is None else quarter_value,
        "unit": "USD",
        "source": "test",
    }


def test_pit_fundamentals_selects_only_known_latest_row(tmp_path):
    store = Store(tmp_path / "pit.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental("TEST", "2023-12-31", "2024-02-01", "revenue", 100),
                _fundamental("TEST", "2023-12-31", "2024-03-01", "revenue", 110),
                _fundamental("TEST", "2023-12-31", "2025-01-01", "revenue", 120),
            ]
        )

        before_restatement = store.pit_fundamentals("TEST", "2024-02-15", ["revenue"])
        after_restatement = store.pit_fundamentals("TEST", "2024-12-31", ["revenue"])

        assert before_restatement[0]["value"] == 100
        assert after_restatement[0]["value"] == 110
    finally:
        store.close()


def test_factor_cache_batches_reads_and_expires_after_decision_scope(monkeypatch, tmp_path):
    store = Store(tmp_path / "factor-cache.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental(
                    "TEST",
                    "2023-12-31",
                    "2024-02-01",
                    "revenue",
                    100,
                    fiscal_period="FY2023",
                ),
                _fundamental(
                    "TEST",
                    "2023-12-31",
                    "2024-02-01",
                    "total_assets",
                    500,
                    fiscal_period="FY2023",
                ),
            ]
        )
        snapshot_calls = 0
        original_snapshot = store.pit_factor_fundamentals

        def counted_snapshot(ticker, as_of, metrics):
            nonlocal snapshot_calls
            snapshot_calls += 1
            return original_snapshot(ticker, as_of, metrics)

        monkeypatch.setattr(store, "pit_factor_fundamentals", counted_snapshot)

        with factor_cache_scope(store):
            assert metric_value(store, "TEST", "2024-12-31", "revenue", True) == 100
            assert metric_value(store, "TEST", "2024-12-31", "total_assets", False) == 500
            assert deduped_history(store, "TEST", "2024-12-31", "revenue") == [
                {
                    "period_end": date(2023, 12, 31),
                    "fiscal_period": "FY2023",
                    "quarter_value": 100.0,
                }
            ]
            assert ttm_sum(store, "TEST", "2024-12-31", "revenue") == 100
            assert snapshot_calls == 1

        # A later filing inserted between decisions must be visible in the next
        # scope; no cache survives the previous decision.
        store.upsert_fundamentals(
            [
                _fundamental(
                    "TEST",
                    "2023-12-31",
                    "2024-03-01",
                    "revenue",
                    110,
                    fiscal_period="FY2023",
                )
            ]
        )
        with factor_cache_scope(store):
            assert metric_value(store, "TEST", "2024-12-31", "revenue", True) == 110
            assert (
                deduped_history(store, "TEST", "2024-12-31", "revenue")[0]["quarter_value"] == 110
            )
            assert snapshot_calls == 2
    finally:
        store.close()


def test_decision_scoped_factor_store_uses_bounded_batch_reads(monkeypatch, tmp_path):
    store = Store(tmp_path / "factor-cache-universe.duckdb")
    try:
        tickers = ["ALPHA", "BETA", "GAMMA"]
        store.upsert_fundamentals(
            [
                _fundamental(
                    ticker,
                    "2023-12-31",
                    "2024-02-01",
                    "revenue",
                    value,
                    fiscal_period="FY2023",
                )
                for ticker, value in zip(tickers, [100, 200, 300], strict=True)
            ]
        )
        store.upsert_prices(
            [
                {
                    "ticker": ticker,
                    "date": price_date,
                    "close": value + offset,
                    "actions_complete": True,
                    "close_split_adjusted": False,
                    "source": "test",
                }
                for ticker, value in zip(tickers, [10, 20, 30], strict=True)
                for price_date, offset in [("2024-01-31", 0), ("2024-02-01", 1)]
            ]
        )

        query_count = 0
        original_query = store.query

        def counted_query(sql, params=None):
            nonlocal query_count
            query_count += 1
            return original_query(sql, params)

        monkeypatch.setattr(store, "query", counted_query)
        monkeypatch.setattr(
            store,
            "pit_factor_fundamentals",
            lambda *_args, **_kwargs: pytest.fail("scalar fundamental fallback was used"),
        )
        monkeypatch.setattr(
            store,
            "latest_price",
            lambda *_args, **_kwargs: pytest.fail("scalar latest-price fallback was used"),
        )
        monkeypatch.setattr(
            store,
            "pit_factor_price_history",
            lambda *_args, **_kwargs: pytest.fail("scalar price-history fallback was used"),
        )

        factor_store = DecisionScopedFactorStore(store, tickers)
        with factor_cache_scope(factor_store, tickers):
            assert [
                metric_value(factor_store, ticker, "2024-12-31", "revenue", True)
                for ticker in tickers
            ] == [100, 200, 300]
            assert [
                factor_latest_price(factor_store, ticker, "2024-12-31") for ticker in tickers
            ] == [11, 21, 31]
            assert [
                [
                    row["close"]
                    for row in factor_price_history(
                        factor_store,
                        ticker,
                        "2024-12-31",
                        observations=2,
                    )
                ]
                for ticker in tickers
            ] == [[10, 11], [20, 21], [30, 31]]

        # One SIC read, then identity + data reads for fundamentals, latest
        # prices, and price histories. The count is fixed as the universe grows.
        assert query_count == 7
    finally:
        store.close()


def test_price_upsert_preserves_provider_source(tmp_path):
    store = Store(tmp_path / "prices.duckdb")
    try:
        store.upsert_prices(
            [
                {
                    "ticker": "TEST",
                    "date": date(2024, 1, 2),
                    "open": 1,
                    "high": 2,
                    "low": 0.5,
                    "close": 1.5,
                    "adj_close": None,
                    "volume": 100,
                    "dividends": 0,
                    "split_ratio": 1,
                    "source": "stooq",
                }
            ]
        )

        assert store.price_on("TEST", "2024-01-02")["source"] == "stooq"
        assert store.latest_price_date("TEST") == date(2024, 1, 2)
    finally:
        store.close()


@pytest.mark.parametrize("invalid_close", [None, 0, -1, float("nan"), float("inf")])
def test_price_upsert_rejects_unusable_close_without_overwriting_valid_row(
    tmp_path,
    invalid_close,
):
    store = Store(tmp_path / "invalid-price.duckdb")
    try:
        store.upsert_prices(
            [
                {
                    "ticker": "TEST",
                    "date": "2024-01-02",
                    "close": 100,
                    "source": "yfinance",
                }
            ]
        )

        with pytest.raises(ValueError, match="price close must be positive and finite"):
            store.upsert_prices(
                [
                    {
                        "ticker": "TEST",
                        "date": "2024-01-02",
                        "open": 110,
                        "high": 120,
                        "low": 90,
                        "close": invalid_close,
                        "source": "yfinance",
                    }
                ]
            )

        stored = store.price_on("TEST", "2024-01-02")
        assert stored["close"] == 100
        assert stored["open"] is None
    finally:
        store.close()


def test_price_upsert_rejects_invalid_batch_atomically(tmp_path):
    store = Store(tmp_path / "invalid-price-batch.duckdb")
    try:
        with pytest.raises(ValueError, match="BROKEN@2024-01-03"):
            store.upsert_prices(
                [
                    {
                        "ticker": "VALID",
                        "date": "2024-01-02",
                        "close": 100,
                        "source": "yfinance",
                    },
                    {
                        "ticker": "BROKEN",
                        "date": "2024-01-03",
                        "close": None,
                        "source": "yfinance",
                    },
                ]
            )

        assert store.query("SELECT COUNT(*) AS n FROM prices")[0]["n"] == 0
    finally:
        store.close()


def test_value_restores_contemporaneous_price_before_combining_sec_facts(tmp_path):
    store = Store(tmp_path / "split-factor-price.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental("TEST", "2023-12-31", "2024-02-01", "shares_out", 10),
                _fundamental("TEST", "2023-12-31", "2024-02-01", "debt_total", 0),
                _fundamental("TEST", "2023-12-31", "2024-02-01", "cash", 0),
                _fundamental("TEST", "2023-12-31", "2024-02-01", "stockholders_equity", 100),
            ]
        )
        store.upsert_prices(
            [
                {
                    "ticker": "TEST",
                    "date": "2024-02-01",
                    "close": 20,
                    "actions_complete": True,
                    "close_split_adjusted": True,
                    "split_normalization_factor": 5,
                    "split_normalization_through": "2025-01-01",
                    "source": "yfinance",
                }
            ]
        )

        snap = compute_value_raw("TEST", "2024-02-01", store)

        assert snap.price == 100
        assert snap.market_cap == 1_000
    finally:
        store.close()


@pytest.mark.parametrize("shares_out", [0.0, -10.0])
def test_value_withholds_nonpositive_share_counts(tmp_path, shares_out):
    store = Store(tmp_path / "invalid-share-factor.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental("TEST", "2023-12-31", "2024-02-01", "shares_out", shares_out),
                _fundamental("TEST", "2023-12-31", "2024-02-01", "debt_total", 20),
                _fundamental("TEST", "2023-12-31", "2024-02-01", "cash", 5),
            ]
        )
        store.upsert_prices(
            [
                {
                    "ticker": "TEST",
                    "date": "2024-02-01",
                    "close": 100,
                    "actions_complete": True,
                    "close_split_adjusted": False,
                    "source": "test",
                }
            ]
        )

        snap = compute_value_raw("TEST", "2024-02-01", store)

        assert snap.market_cap is None
        assert snap.enterprise_value is None
        assert "shares_out" in snap.missing
    finally:
        store.close()


def test_ingest_history_records_success_and_failure(tmp_path):
    store = Store(tmp_path / "audit.duckdb")
    try:
        success_id = store.record_ingest(
            source="test",
            table_name="prices",
            rows_inserted=4,
        )
        failure_id = store.record_ingest(
            source="test",
            table_name="fundamentals",
            status="failed",
            error="fixture failure",
        )

        history = store.ingest_history(2)

        assert history[0]["run_id"] == failure_id
        assert history[0]["status"] == "failed"
        assert history[0]["error"] == "fixture failure"
        assert history[1]["run_id"] == success_id
        assert history[1]["rows_inserted"] == 4
    finally:
        store.close()


def test_data_quality_report_flags_legacy_ebitda(tmp_path):
    store = Store(tmp_path / "quality.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental("TEST", "2023-12-31", "2024-02-01", "ebitda", 999),
            ]
        )

        report = {row["check"]: row for row in store.data_quality_report()}

        assert report["fundamentals_missing_as_of_date"]["status"] == "ok"
        assert report["legacy_mislabeled_ebitda"]["status"] == "warn"
        assert report["legacy_mislabeled_ebitda"]["count"] == 1
    finally:
        store.close()


def test_data_quality_report_rejects_nonpositive_and_nonfinite_direct_price_rows(
    tmp_path,
):
    store = Store(tmp_path / "invalid-direct-prices.duckdb")
    try:
        store.execute(
            """
            INSERT INTO prices (ticker, date, close)
            VALUES ('ZERO', '2024-01-02', 0),
                   ('NAN', '2024-01-03', ?)
            """,
            (float("nan"),),
        )

        report = {row["check"]: row for row in store.data_quality_report()}

        assert report["prices_missing_close"]["status"] == "fail"
        assert report["prices_missing_close"]["count"] == 2
    finally:
        store.close()


def test_sec_ticker_override_wins_over_bad_master_map(monkeypatch):
    class FakeHttp:
        def get_json(self, _url):
            return {
                "0": {"cik_str": 2115436, "ticker": "XOM", "title": "Holdings"},
            }

    monkeypatch.setattr(edgar, "get_http", lambda: FakeHttp())

    assert edgar.load_ticker_cik_map()["XOM"] == 34088


def test_edgar_extract_rejects_fact_filed_before_period_end(monkeypatch):
    monkeypatch.setattr(
        edgar,
        "fetch_submissions",
        lambda cik, **_kwargs: {
            "cik": cik,
            "name": "Test Corp",
            "exchanges": ["NYSE"],
        },
    )
    payload = {
        "cik": 1,
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "start": "2024-01-01",
                                "end": "2024-03-31",
                                "filed": "2024-05-01",
                                "fp": "Q1",
                                "fy": 2024,
                                "accn": "valid",
                                "val": 100,
                            },
                            {
                                "start": "2024-04-01",
                                "end": "2024-06-30",
                                "filed": "2024-05-01",
                                "fp": "Q2",
                                "fy": 2024,
                                "accn": "invalid",
                                "val": 200,
                            },
                        ]
                    }
                }
            }
        },
    }

    rows, meta = edgar.extract_fundamentals("TEST", 1, facts_payload=payload)

    assert [row["period_end"] for row in rows] == ["2024-03-31"]
    assert meta["rows_rejected_future_period"] == 1


def test_purge_legacy_ebitda_is_narrow(tmp_path):
    store = Store(tmp_path / "cleanup.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental("TEST", "2023-12-31", "2024-02-01", "ebitda", 999),
                _fundamental("TEST", "2023-12-31", "2024-02-01", "revenue", 100),
            ]
        )

        assert store.purge_legacy_ebitda() == 1
        assert store.query("SELECT COUNT(*) AS n FROM fundamentals")[0]["n"] == 1
        assert store.query("SELECT metric FROM fundamentals")[0]["metric"] == "revenue"
    finally:
        store.close()


def test_quarantine_fundamental_rows_moves_only_the_exact_key(tmp_path):
    store = Store(tmp_path / "quarantine-fundamentals.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental("BAD", "2026-04-20", "2026-04-28", "shares_out", 774878436.0),
                _fundamental("BAD", "2026-04-20", "2026-04-28", "revenue", 100.0),
                _fundamental("GOOD", "2026-04-20", "2026-04-28", "shares_out", 31673346.0),
            ]
        )

        moved = store.quarantine_fundamental_rows(
            [("BAD", date(2026, 4, 20), date(2026, 4, 28), "shares_out")],
            reason="Implausible relative to issuer's own real share count; SEC filing"
            " re-verified live and confirms the filer's own XBRL fact is wrong.",
        )

        assert moved == 1
        remaining = store.query("SELECT ticker, metric FROM fundamentals ORDER BY ticker, metric")
        assert [(row["ticker"], row["metric"]) for row in remaining] == [
            ("BAD", "revenue"),
            ("GOOD", "shares_out"),
        ]
        quarantined = store.query(
            "SELECT ticker, metric, value, quarantine_reason FROM fundamentals_quarantine"
        )
        assert len(quarantined) == 1
        assert quarantined[0]["ticker"] == "BAD"
        assert quarantined[0]["value"] == 774878436.0
        assert "Implausible" in quarantined[0]["quarantine_reason"]
        tombstones = store.query(
            "SELECT is_deleted FROM fundamental_versions "
            "WHERE ticker = 'BAD' AND metric = 'shares_out' AND is_deleted = TRUE"
        )
        assert len(tombstones) == 1
    finally:
        store.close()


def test_quarantine_fundamental_rows_requires_a_reason(tmp_path):
    store = Store(tmp_path / "quarantine-fundamentals-reason.duckdb")
    try:
        store.upsert_fundamentals(
            [_fundamental("BAD", "2026-04-20", "2026-04-28", "shares_out", 774878436.0)]
        )
        with pytest.raises(ValueError, match="requires a reason"):
            store.quarantine_fundamental_rows(
                [("BAD", date(2026, 4, 20), date(2026, 4, 28), "shares_out")],
                reason="   ",
            )
        assert store.query("SELECT COUNT(*) AS n FROM fundamentals")[0]["n"] == 1
    finally:
        store.close()


def test_quarantine_fundamental_rows_refuses_an_unknown_key(tmp_path):
    store = Store(tmp_path / "quarantine-fundamentals-unknown.duckdb")
    try:
        with pytest.raises(ValueError, match="key not found"):
            store.quarantine_fundamental_rows(
                [("NOPE", date(2026, 4, 20), date(2026, 4, 28), "shares_out")],
                reason="test",
            )
    finally:
        store.close()


def test_value_score_requires_minimum_multiple_coverage(monkeypatch, tmp_path):
    store = Store(tmp_path / "coverage.duckdb")
    try:

        def fake_raw(ticker, as_of, store):
            return ValueSnapshot(ticker=ticker, as_of=str(as_of), pe=10)

        monkeypatch.setattr(value_factor, "compute_value_raw", fake_raw)
        snap = value_factor.compute_value_ranked(["TEST"], "2024-02-01", store)["TEST"]

        assert snap.multiples_available == 1
        assert snap.value_score is None
        assert "minimum_value_multiples:2" in snap.missing
    finally:
        store.close()


def test_composite_does_not_publish_one_sided_score(monkeypatch, tmp_path):
    store = Store(tmp_path / "composite-coverage.duckdb")
    try:
        monkeypatch.setattr(
            composite_factor,
            "compute_value_ranked",
            lambda tickers, as_of, store: {
                "TEST": ValueSnapshot(
                    ticker="TEST",
                    as_of=str(as_of),
                    value_score=80,
                    multiples_available=2,
                )
            },
        )
        monkeypatch.setattr(
            composite_factor,
            "compute_quality",
            lambda ticker, as_of, store: QualitySnapshot(
                ticker=ticker,
                as_of=str(as_of),
                roic=0.2,
            ),
        )

        row = composite_factor.compute_composite(["TEST"], "2024-02-01", store)[0]

        assert row.quality_components_available == 1
        assert row.quality_score is None
        assert row.value_score == 80
        assert row.qv_score is None
        assert row.grade == "N/A"
    finally:
        store.close()


def test_ttm_sum_uses_four_known_quarters(tmp_path):
    store = Store(tmp_path / "ttm.duckdb")
    try:
        rows = []
        for i, (period_end, quarter_value) in enumerate(
            [
                ("2023-03-31", 10),
                ("2023-06-30", 20),
                ("2023-09-30", 30),
                ("2023-12-31", 40),
            ],
            start=1,
        ):
            rows.append(
                _fundamental(
                    "TEST",
                    period_end,
                    "2024-02-01",
                    "revenue",
                    quarter_value,
                    quarter_value=quarter_value,
                    fiscal_period=f"Q{i}_2023",
                )
            )
        rows.append(
            _fundamental(
                "TEST",
                "2024-03-31",
                "2025-01-01",
                "revenue",
                999,
                quarter_value=999,
                fiscal_period="Q1_2024",
            )
        )
        store.upsert_fundamentals(rows)

        assert ttm_sum(store, "TEST", "2024-12-31", "revenue") == 100
    finally:
        store.close()


def test_ttm_sum_rolls_fy_forward_with_matching_prior_q1(tmp_path):
    store = Store(tmp_path / "ttm-fy-q1.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental(
                    "TEST",
                    "2023-12-30",
                    "2024-02-01",
                    "revenue",
                    10,
                    fiscal_period="Q1_2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-03-30",
                    "2024-05-01",
                    "revenue",
                    20,
                    fiscal_period="Q2_2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-06-29",
                    "2024-08-01",
                    "revenue",
                    30,
                    fiscal_period="Q3_2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-09-28",
                    "2024-11-01",
                    "revenue",
                    100,
                    fiscal_period="FY2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-12-28",
                    "2025-02-01",
                    "revenue",
                    15,
                    fiscal_period="Q1_2025",
                ),
            ]
        )

        assert ttm_sum(store, "TEST", "2025-02-15", "revenue") == 105
        assert quality_factor.compute_quality("TEST", "2025-02-15", store).ttm_revenue == 105
    finally:
        store.close()


def test_ttm_sum_rolls_non_calendar_fy_forward_through_q2(tmp_path):
    store = Store(tmp_path / "ttm-non-calendar-q2.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental(
                    "TEST",
                    "2023-09-30",
                    "2023-11-01",
                    "revenue",
                    10,
                    fiscal_period="Q1_2024",
                ),
                _fundamental(
                    "TEST",
                    "2023-12-30",
                    "2024-02-01",
                    "revenue",
                    20,
                    fiscal_period="Q2_2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-03-30",
                    "2024-05-01",
                    "revenue",
                    30,
                    fiscal_period="Q3_2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-06-29",
                    "2024-08-01",
                    "revenue",
                    100,
                    fiscal_period="FY2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-09-28",
                    "2024-11-01",
                    "revenue",
                    15,
                    fiscal_period="Q1_2025",
                ),
                _fundamental(
                    "TEST",
                    "2024-12-28",
                    "2025-02-01",
                    "revenue",
                    25,
                    fiscal_period="Q2_2025",
                ),
            ]
        )

        assert ttm_sum(store, "TEST", "2025-02-15", "revenue") == 110
    finally:
        store.close()


def test_ttm_sum_fails_closed_without_exact_prior_quarter_match(tmp_path):
    store = Store(tmp_path / "ttm-missing-match.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental(
                    "TEST",
                    "2023-09-30",
                    "2023-11-01",
                    "revenue",
                    10,
                    fiscal_period="Q1_2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-03-30",
                    "2024-05-01",
                    "revenue",
                    30,
                    fiscal_period="Q3_2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-06-29",
                    "2024-08-01",
                    "revenue",
                    100,
                    fiscal_period="FY2024",
                ),
                _fundamental(
                    "TEST",
                    "2024-09-28",
                    "2024-11-01",
                    "revenue",
                    15,
                    fiscal_period="Q1_2025",
                ),
                _fundamental(
                    "TEST",
                    "2024-12-28",
                    "2025-02-01",
                    "revenue",
                    25,
                    fiscal_period="Q2_2025",
                ),
            ]
        )

        assert ttm_sum(store, "TEST", "2025-02-15", "revenue") is None
    finally:
        store.close()


def test_ttm_sum_without_annual_requires_consecutive_quarters(tmp_path):
    store = Store(tmp_path / "ttm-quarter-gap.duckdb")
    try:
        store.upsert_fundamentals(
            [
                _fundamental(
                    "TEST",
                    "2023-03-31",
                    "2024-02-01",
                    "revenue",
                    10,
                    fiscal_period="Q1_2023",
                ),
                _fundamental(
                    "TEST",
                    "2023-06-30",
                    "2024-02-01",
                    "revenue",
                    20,
                    fiscal_period="Q2_2023",
                ),
                _fundamental(
                    "TEST",
                    "2023-12-31",
                    "2024-02-01",
                    "revenue",
                    40,
                    fiscal_period="Q4_2023",
                ),
                _fundamental(
                    "TEST",
                    "2024-03-31",
                    "2024-05-01",
                    "revenue",
                    50,
                    fiscal_period="Q1_2024",
                ),
            ]
        )

        assert ttm_sum(store, "TEST", "2024-12-31", "revenue") is None
    finally:
        store.close()


def test_compute_quality_routes_sic_financials(monkeypatch, tmp_path):
    store = Store(tmp_path / "quality-financial-routing.duckdb")
    try:
        store.execute("INSERT INTO securities (ticker, sic_code) VALUES ('BANK', '6021')")
        routed: list[str] = []

        def fake_financial_quality(ticker, as_of, store, snap):
            routed.append(ticker)
            snap._is_financials = True
            return snap

        monkeypatch.setattr(quality_factor, "compute_quality_financials", fake_financial_quality)

        snap = quality_factor.compute_quality("BANK", "2024-12-31", store)

        assert routed == ["BANK"]
        assert snap._is_financials is True
    finally:
        store.close()


def test_composite_scores_financials_with_bank_components(monkeypatch, tmp_path):
    store = Store(tmp_path / "quality-financial-composite.duckdb")
    try:
        quality = {
            "BANKA": QualitySnapshot(
                ticker="BANKA",
                as_of="2024-12-31",
                roic=-1,
                fcf_margin=-1,
                gross_margin=-1,
                piotroski_f=4,
                piotroski_evaluated=4,
                _is_financials=True,
                _bank_roe=0.20,
                _bank_equity_ratio=0.12,
                _bank_net_margin=0.30,
            ),
            "BANKB": QualitySnapshot(
                ticker="BANKB",
                as_of="2024-12-31",
                roic=1,
                fcf_margin=1,
                gross_margin=1,
                piotroski_f=4,
                piotroski_evaluated=4,
                _is_financials=True,
                _bank_roe=0.10,
                _bank_equity_ratio=0.06,
                _bank_net_margin=0.15,
            ),
        }
        monkeypatch.setattr(
            composite_factor,
            "compute_quality",
            lambda ticker, as_of, store: quality[ticker],
        )
        monkeypatch.setattr(
            composite_factor,
            "compute_value_ranked",
            lambda tickers, as_of, store: {
                ticker: ValueSnapshot(
                    ticker=ticker,
                    as_of=str(as_of),
                    value_score=50,
                    multiples_available=2,
                )
                for ticker in tickers
            },
        )
        no_regime = SimpleNamespace(
            as_of="2024-12-31",
            is_pit_ready=False,
            regime="unknown",
            missing=[],
        )

        rows = {
            row.ticker: row
            for row in composite_factor.compute_composite(
                ["BANKA", "BANKB"],
                "2024-12-31",
                store,
                regime_snapshot=no_regime,
            )
        }

        assert rows["BANKA"].quality_components_available == 4
        assert rows["BANKB"].quality_components_available == 4
        assert rows["BANKA"].quality_score > rows["BANKB"].quality_score
    finally:
        store.close()


def test_piotroski_counts_only_criteria_with_available_inputs(tmp_path):
    store = Store(tmp_path / "piotroski-evaluated.duckdb")
    try:
        score, evaluated = quality_factor._piotroski_f_score(
            store=store,
            ticker="TEST",
            as_of="2024-12-31",
            prior_as_of="2023-12-31",
            ttm_net_income=None,
            ttm_cfo=None,
            ttm_gross_profit=None,
            ttm_revenue=None,
            cur_roa=0.10,
            prior_roa=None,
            total_assets=None,
            debt_total=None,
            current_assets=None,
            current_liabilities=None,
            shares_out=None,
        )

        assert score == 1
        assert evaluated == 1
    finally:
        store.close()


def test_piotroski_does_not_score_a_nonpositive_current_share_count(tmp_path):
    store = Store(tmp_path / "piotroski-invalid-shares.duckdb")
    try:
        store.upsert_fundamentals(
            [_fundamental("TEST", "2023-09-30", "2023-12-01", "shares_out", 100)]
        )

        score, evaluated = quality_factor._piotroski_f_score(
            store=store,
            ticker="TEST",
            as_of="2024-12-31",
            prior_as_of="2023-12-31",
            ttm_net_income=None,
            ttm_cfo=None,
            ttm_gross_profit=None,
            ttm_revenue=None,
            cur_roa=None,
            prior_roa=None,
            total_assets=None,
            debt_total=None,
            current_assets=None,
            current_liabilities=None,
            shares_out=positive_number(0.0),
        )

        assert score is None
        assert evaluated == 0
    finally:
        store.close()


def test_value_derives_ebitda_instead_of_using_mislabeled_net_income(tmp_path):
    store = Store(tmp_path / "value.duckdb")
    try:
        rows = []
        periods = ["2023-03-31", "2023-06-30", "2023-09-30", "2023-12-31"]
        for i, period_end in enumerate(periods, start=1):
            as_of = "2024-02-01"
            fp = f"Q{i}_2023"
            rows.extend(
                [
                    _fundamental(
                        "TEST", period_end, as_of, "operating_income", 10, fiscal_period=fp
                    ),
                    _fundamental("TEST", period_end, as_of, "depreciation", 2, fiscal_period=fp),
                    _fundamental("TEST", period_end, as_of, "eps_diluted", 1, fiscal_period=fp),
                    _fundamental("TEST", period_end, as_of, "cfo", 8, fiscal_period=fp),
                    _fundamental("TEST", period_end, as_of, "capex", -2, fiscal_period=fp),
                    _fundamental("TEST", period_end, as_of, "revenue", 100, fiscal_period=fp),
                ]
            )
        # This row represents the historical bug: net income was stored under
        # the ebitda metric. The value factor must not read it.
        rows.append(
            _fundamental(
                "TEST",
                "2023-12-31",
                "2024-02-01",
                "ebitda",
                999,
                fiscal_period="Q4_2023",
            )
        )
        rows.extend(
            [
                _fundamental("TEST", "2023-12-31", "2024-02-01", "shares_out", 10),
                _fundamental("TEST", "2023-12-31", "2024-02-01", "debt_total", 20),
                _fundamental("TEST", "2023-12-31", "2024-02-01", "cash", 5),
                _fundamental("TEST", "2023-12-31", "2024-02-01", "stockholders_equity", 50),
            ]
        )
        store.upsert_fundamentals(rows)
        store.upsert_prices(
            [
                {
                    "ticker": "TEST",
                    "date": "2024-01-31",
                    "open": 10,
                    "high": 10,
                    "low": 10,
                    "close": 10,
                    "adj_close": 10,
                    "volume": 100,
                    "dividends": 0,
                    "split_ratio": 1,
                    "source": "test",
                }
            ]
        )

        snap = compute_value_raw("TEST", "2024-02-01", store)

        assert snap.ttm_ebitda == 48
        assert snap.ev_ebitda == 115 / 48
    finally:
        store.close()


def _macro(
    series_id: str,
    observation_date: str,
    release_date: str,
    value: float,
    *,
    source: str = "test",
) -> dict:
    return {
        "series_id": series_id,
        "date": observation_date,
        "release_date": release_date,
        "value": value,
        "unit": "test",
        "source": source,
    }


def test_macro_upsert_requires_release_date(tmp_path):
    store = Store(tmp_path / "macro-required-release.duckdb")
    try:
        try:
            store.upsert_macro(
                [
                    {
                        "series_id": "GDP",
                        "date": "2024-01-01",
                        "value": 1,
                    }
                ]
            )
        except ValueError as exc:
            assert "release_date" in str(exc)
        else:
            raise AssertionError("macro rows without release_date must be rejected")
    finally:
        store.close()


def test_fred_fetch_preserves_observation_and_release_dates(monkeypatch):
    class FakeFred:
        def __init__(self, api_key):
            assert api_key == "test-key"

        def get_series_vintage_dates(self, series_id):
            assert series_id == "GDP"
            return [pd.Timestamp("2020-01-30")]

        def get_series_all_releases(self, series_id, realtime_start=None, realtime_end=None):
            assert series_id == "GDP"
            assert realtime_start == "2020-01-30"
            assert realtime_end == "2020-01-30"
            return pd.DataFrame(
                {
                    "date": [pd.Timestamp("2019-10-01")],
                    "realtime_start": [pd.Timestamp("2020-01-30")],
                    "value": [100.0],
                }
            )

    monkeypatch.setattr(
        fred_ingest,
        "settings",
        SimpleNamespace(fred_api_key="test-key"),
    )
    monkeypatch.setitem(sys.modules, "fredapi", SimpleNamespace(Fred=FakeFred))

    rows = fred_ingest.fetch_series_fred("GDP", realtime_start="2020-01-01")

    assert rows[0]["date"] == "2019-10-01"
    assert rows[0]["release_date"] == "2020-01-30"


def test_fred_normalized_export_is_linked_and_replay_verified(
    monkeypatch,
    tmp_path,
):
    class FakeFred:
        def __init__(self, api_key):
            assert api_key == "test-key"

        def get_series_vintage_dates(self, series_id):
            assert series_id == "GDP"
            return [pd.Timestamp("2020-01-30")]

        def get_series_all_releases(
            self,
            series_id,
            realtime_start=None,
            realtime_end=None,
        ):
            assert series_id == "GDP"
            return pd.DataFrame(
                {
                    "date": [pd.Timestamp("2019-10-01")],
                    "realtime_start": [pd.Timestamp(realtime_start)],
                    "value": [100.0],
                }
            )

    monkeypatch.setattr(
        fred_ingest,
        "settings",
        SimpleNamespace(fred_api_key="test-key"),
    )
    monkeypatch.setitem(sys.modules, "fredapi", SimpleNamespace(Fred=FakeFred))
    store = Store(tmp_path / "data" / "test.duckdb")
    try:
        rows = fred_ingest.fetch_series_fred(
            "GDP",
            realtime_start="2020-01-01",
            store=store,
            ingest_run_id="macro-run",
            project_root=tmp_path,
        )

        snapshot = store.query(
            """
            SELECT snapshot_id, artifact_kind, parsed_row_count,
                   parsed_rows_sha256, payload_sha256
            FROM raw_snapshots
            """
        )[0]
        assert snapshot["artifact_kind"] == "normalized_provider_export"
        assert snapshot["parsed_row_count"] == 1
        assert snapshot["parsed_rows_sha256"]
        assert store.query("SELECT run_id, role FROM ingest_raw_snapshots") == [
            {"run_id": "macro-run", "role": "macro:GDP"}
        ]
        payload_record = store.raw_payload_record(snapshot["payload_sha256"])
        payload = gzip.decompress((tmp_path / payload_record["relative_path"]).read_bytes())
        assert fred_ingest.parse_fred_normalized_export(payload) == rows
        assert (
            verify_raw_snapshots(
                store=store,
                project_root=tmp_path,
            ).replayed_snapshots
            == 1
        )
    finally:
        store.close()


def test_fred_fetch_chunks_oversized_vintage_histories(monkeypatch):
    calls: list[tuple[str, str]] = []

    class FakeFred:
        def __init__(self, api_key):
            assert api_key == "test-key"

        def get_series_vintage_dates(self, _series_id):
            return [pd.Timestamp(f"2020-01-0{day}") for day in range(1, 6)]

        def get_series_all_releases(self, _series_id, realtime_start, realtime_end):
            calls.append((realtime_start, realtime_end))
            return pd.DataFrame(
                {
                    "date": [pd.Timestamp("2019-10-01")],
                    "realtime_start": [pd.Timestamp(realtime_end)],
                    "value": [float(len(calls))],
                }
            )

    monkeypatch.setattr(
        fred_ingest,
        "settings",
        SimpleNamespace(fred_api_key="test-key"),
    )
    monkeypatch.setattr(fred_ingest, "FRED_VINTAGE_CHUNK_SIZE", 2)
    monkeypatch.setitem(sys.modules, "fredapi", SimpleNamespace(Fred=FakeFred))

    rows = fred_ingest.fetch_series_fred("DGS2")

    assert calls == [
        ("2020-01-01", "2020-01-02"),
        ("2020-01-03", "2020-01-04"),
        ("2020-01-05", "2020-01-05"),
    ]
    assert [row["release_date"] for row in rows] == [
        "2020-01-02",
        "2020-01-04",
        "2020-01-05",
    ]


def test_fred_fetch_retries_truncated_responses(monkeypatch):
    attempts = 0

    class FakeFred:
        def __init__(self, api_key):
            assert api_key == "test-key"

        def get_series_vintage_dates(self, _series_id):
            return [pd.Timestamp("2020-01-01")]

        def get_series_all_releases(self, _series_id, realtime_start, realtime_end):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise IncompleteRead(b"partial", 100)
            return pd.DataFrame(
                {
                    "date": [pd.Timestamp("2019-10-01")],
                    "realtime_start": [pd.Timestamp(realtime_end)],
                    "value": [1.0],
                }
            )

    monkeypatch.setattr(
        fred_ingest,
        "settings",
        SimpleNamespace(fred_api_key="test-key"),
    )
    monkeypatch.setattr(
        fred_ingest,
        "_fetch_release_window",
        fred_ingest._fetch_release_window.retry_with(wait=wait_none()),
    )
    monkeypatch.setitem(sys.modules, "fredapi", SimpleNamespace(Fred=FakeFred))

    rows = fred_ingest.fetch_series_fred("DGS2")

    assert attempts == 2
    assert rows[0]["release_date"] == "2020-01-01"


def test_macro_ingest_continues_after_one_series_fails(monkeypatch, tmp_path):
    store = Store(tmp_path / "macro-resilient.duckdb")
    calls: list[str] = []

    def fake_fetch(
        series_id,
        realtime_start=None,
        realtime_end=None,
        **_kwargs,
    ):
        calls.append(series_id)
        if series_id == "BAD":
            raise ValueError("fixture failure")
        return [_macro(series_id, "2024-01-01", "2024-02-01", 1.0)]

    monkeypatch.setattr(fred_ingest, "get_store", lambda: store)
    monkeypatch.setattr(fred_ingest, "fetch_series_fred", fake_fetch)
    monkeypatch.setattr(
        fred_ingest,
        "fetch_treasury_yield_curve",
        lambda **_kwargs: [],
    )
    try:
        with pytest.raises(fred_ingest.MacroIngestError, match="BAD"):
            fred_ingest.ingest_macro(["BAD", "GOOD"])

        assert calls == ["BAD", "GOOD"]
        assert store.query("SELECT COUNT(*) AS n FROM macro WHERE series_id = 'GOOD'")[0]["n"] == 1
        run = store.ingest_history(1)[0]
        assert run["status"] == "failed"
        assert run["rows_inserted"] == 1
        assert "BAD: fixture failure" in run["error"]
    finally:
        store.close()


def test_macro_ingest_accepts_treasury_for_a_failed_fred_yield(
    monkeypatch,
    tmp_path,
):
    store = Store(tmp_path / "macro-yield-fallback.duckdb")

    def failed_fred(*_args, **_kwargs):
        raise ConnectionError("FRED unavailable")

    monkeypatch.setattr(
        fred_ingest,
        "settings",
        SimpleNamespace(fred_api_key="test-key"),
    )
    monkeypatch.setattr(fred_ingest, "fetch_series_fred", failed_fred)
    monkeypatch.setattr(
        fred_ingest,
        "fetch_treasury_yield_curve",
        lambda **_kwargs: [
            _macro(
                "DGS10",
                "2026-07-24",
                "2026-07-24",
                4.69,
                source="treasury",
            )
        ],
    )
    try:
        assert fred_ingest.ingest_macro(["DGS10"], store=store) == 1
        run = store.ingest_history(1)[0]
        assert run["status"] == "warning"
        assert "official Treasury fallback succeeded" in run["error"]
        assert store.pit_macro_history("DGS10", "2026-07-24")[0]["source"] == ("treasury")
    finally:
        store.close()


def test_macro_pit_history_selects_vintage_known_on_date(tmp_path):
    store = Store(tmp_path / "macro-pit.duckdb")
    try:
        store.upsert_macro(
            [
                _macro("GDP", "2020-01-01", "2020-02-01", 100),
                _macro("GDP", "2020-01-01", "2020-04-01", 110),
                _macro("GDP", "2020-04-01", "2020-05-01", 120),
            ]
        )

        before_revision = store.pit_macro_history("GDP", "2020-03-01")
        after_revision = store.pit_macro_history("GDP", "2020-12-31")

        assert [(row["date"], row["value"]) for row in before_revision] == [
            (date(2020, 1, 1), 100.0)
        ]
        assert [(row["date"], row["value"]) for row in after_revision] == [
            (date(2020, 1, 1), 110.0),
            (date(2020, 4, 1), 120.0),
        ]
        assert store.pit_macro_latest(["GDP"], "2020-03-01")[0]["value"] == 100.0
        assert store.latest_macro_release_date("GDP", source="test") == date(2020, 5, 1)
    finally:
        store.close()


def test_macro_pit_prefers_fred_when_treasury_has_the_same_vintage(tmp_path):
    store = Store(tmp_path / "macro-source-priority.duckdb")
    try:
        store.upsert_macro(
            [
                _macro(
                    "DGS10",
                    "2026-07-24",
                    "2026-07-24",
                    4.69,
                    source="fred",
                )
            ]
        )
        # Insert the cross-check second. Fetch order must never override the
        # declared primary provider when both describe the same vintage.
        store.upsert_macro(
            [
                _macro(
                    "DGS10",
                    "2026-07-24",
                    "2026-07-24",
                    4.70,
                    source="treasury",
                )
            ]
        )

        history = store.pit_macro_history("DGS10", "2026-07-24")
        latest = store.pit_macro_latest(["DGS10"], "2026-07-24")
        assert history[-1]["source"] == "fred"
        assert history[-1]["value"] == 4.69
        assert latest[0]["source"] == "fred"
        assert latest[0]["value"] == 4.69
        report = {row["check"]: row for row in store.data_quality_report()}
        assert report["macro_primary_fallback_divergence"]["status"] == "ok"
    finally:
        store.close()


def test_macro_quality_flags_material_fred_treasury_divergence(tmp_path):
    store = Store(tmp_path / "macro-source-divergence.duckdb")
    try:
        store.upsert_macro(
            [
                _macro(
                    "DGS2",
                    "2026-07-24",
                    "2026-07-25",
                    4.30,
                    source="fred",
                ),
                _macro(
                    "DGS2",
                    "2026-07-24",
                    "2026-07-24",
                    4.40,
                    source="treasury",
                ),
            ]
        )

        report = {row["check"]: row for row in store.data_quality_report()}
        assert report["macro_primary_fallback_divergence"]["status"] == "warn"
        assert report["macro_primary_fallback_divergence"]["count"] == 1
    finally:
        store.close()


def test_old_macro_schema_is_migrated_and_excluded_from_pit(tmp_path):
    db_path = tmp_path / "macro-migration.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE macro (
                series_id VARCHAR NOT NULL,
                date DATE NOT NULL,
                value DOUBLE,
                unit VARCHAR,
                source VARCHAR,
                fetched_at TIMESTAMP,
                PRIMARY KEY (series_id, date)
            )
            """
        )
        con.execute(
            """
            INSERT INTO macro VALUES
            ('GDP', '2020-01-01', 100, 'test', 'fred', CURRENT_TIMESTAMP)
            """
        )
    finally:
        con.close()

    store = Store(db_path, allow_schema_upgrade=True)
    try:
        columns = {row["column_name"] for row in store.query("DESCRIBE macro")}
        assert "release_date" in columns
        assert store.query("SELECT COUNT(*) AS n FROM macro_legacy")[0]["n"] == 1
        assert store.query("SELECT source, release_date FROM macro WHERE series_id = 'GDP'")[0] == {
            "source": "legacy_unversioned",
            "release_date": None,
        }
        report = {row["check"]: row for row in store.data_quality_report()}
        assert report["macro_unversioned_rows"]["status"] == "fail"
        assert store.pit_macro_history("GDP", "2020-12-31") == []

        with pytest.raises(ValueError, match="replacements are missing"):
            store.purge_legacy_macro()
        store.upsert_macro([_macro("GDP", "2020-01-01", "2020-02-01", 101)])
        assert store.purge_legacy_macro() == 1
        assert store.query("SELECT COUNT(*) AS n FROM macro_legacy")[0]["n"] == 1
        assert store.pit_macro_history("GDP", "2020-12-31")[0]["value"] == 101.0
        store.close()

        store = Store(db_path)
        assert (
            store.query("SELECT COUNT(*) AS n FROM macro WHERE release_date IS NULL")[0]["n"] == 0
        )
        assert store.query("SELECT COUNT(*) AS n FROM macro_legacy")[0]["n"] == 1
        reopened_report = {row["check"]: row for row in store.data_quality_report()}
        assert reopened_report["macro_unversioned_rows"]["status"] == "ok"
    finally:
        store.close()


def test_macro_regime_uses_revision_only_after_release(tmp_path):
    store = Store(tmp_path / "regime.duckdb")
    try:
        store.upsert_macro(
            [
                _macro(GROWTH_SERIES, "2024-09-30", "2024-11-01", 2.0),
                _macro(GROWTH_SERIES, "2024-09-30", "2025-02-01", -1.0),
                _macro("CPIAUCSL", "2022-12-01", "2023-01-15", 95.0),
                _macro("CPIAUCSL", "2023-12-01", "2024-01-15", 100.0),
                _macro("CPIAUCSL", "2024-12-01", "2025-01-15", 105.0),
                _macro("T10Y2Y", "2024-12-31", "2024-12-31", -0.5),
                _macro("VIXCLS", "2024-12-31", "2024-12-31", 15.0),
                _macro("VIXCLS", "2025-01-31", "2025-02-01", 35.0),
                _macro("BAA10Y", "2024-12-31", "2024-12-31", 1.0),
            ]
        )

        before_revision = compute_regime("2024-12-31", store)
        after_revision = compute_regime("2025-03-01", store)

        assert before_revision.regime == "reflation"
        assert before_revision.growth_state == "expansion"
        assert after_revision.regime == "risk_off"
        assert after_revision.growth_state == "contraction"
        assert after_revision.metrics["inflation_yoy_pct"] == pytest.approx(5.0)
        assert after_revision.is_pit_ready
        assert all(
            release_date is None or release_date <= after_revision.as_of
            for release_date in after_revision.release_dates.values()
        )
    finally:
        store.close()


def test_regime_factor_weights_are_explicit_and_normalized():
    assert set(REGIME_FACTOR_WEIGHTS) == {
        "goldilocks",
        "reflation",
        "stagflation",
        "deflationary",
        "risk_off",
        "unknown",
    }
    for weights in REGIME_FACTOR_WEIGHTS.values():
        assert weights.quality >= 0
        assert weights.value >= 0
        assert weights.quality + weights.value == pytest.approx(1.0)


def test_qvml_weights_preserve_regime_qv_tilt_and_are_normalized():
    for regime, qv_weights in REGIME_FACTOR_WEIGHTS.items():
        weights = qvml_weights_for_regime(regime)
        assert (
            weights.quality,
            weights.value,
            weights.momentum,
            weights.low_volatility,
        ) == pytest.approx(
            (
                qv_weights.quality * 0.60,
                qv_weights.value * 0.60,
                0.25,
                0.15,
            )
        )
        assert sum(
            (
                weights.quality,
                weights.value,
                weights.momentum,
                weights.low_volatility,
            )
        ) == pytest.approx(1.0)


def test_qvml_is_opt_in_and_requires_all_four_factor_scores(monkeypatch, tmp_path):
    store = Store(tmp_path / "qvml-composite.duckdb")
    try:
        quality = {
            "A": QualitySnapshot(
                ticker="A",
                as_of="2024-12-31",
                roic=0.20,
                fcf_margin=0.10,
            ),
            "B": QualitySnapshot(
                ticker="B",
                as_of="2024-12-31",
                roic=0.10,
                fcf_margin=0.05,
            ),
        }
        monkeypatch.setattr(
            composite_factor,
            "compute_quality",
            lambda ticker, as_of, store: quality[ticker],
        )
        monkeypatch.setattr(
            composite_factor,
            "compute_value_ranked",
            lambda tickers, as_of, store: {
                ticker: ValueSnapshot(
                    ticker=ticker,
                    as_of=str(as_of),
                    value_score=80.0 if ticker == "A" else 40.0,
                    multiples_available=2,
                )
                for ticker in tickers
            },
        )
        market_calls = 0

        def market_snapshots(tickers, as_of, store):
            nonlocal market_calls
            market_calls += 1
            return {
                "A": MarketFactorSnapshot(
                    ticker="A",
                    as_of=str(as_of),
                    momentum_score=70.0,
                    low_volatility_score=90.0,
                ),
                "B": MarketFactorSnapshot(
                    ticker="B",
                    as_of=str(as_of),
                    momentum_score=30.0,
                    low_volatility_score=None,
                ),
            }

        monkeypatch.setattr(
            composite_factor,
            "compute_market_factors_ranked",
            market_snapshots,
        )
        no_regime = SimpleNamespace(
            as_of="2024-12-31",
            is_pit_ready=False,
            regime="unknown",
            missing=[],
        )

        qv_rows = composite_factor.compute_composite(
            ["A", "B"], "2024-12-31", store, regime_snapshot=no_regime
        )
        assert market_calls == 0
        assert all(row.qvml_score is None for row in qv_rows)

        qvml_rows = {
            row.ticker: row
            for row in composite_factor.compute_composite(
                ["A", "B"],
                "2024-12-31",
                store,
                regime_snapshot=no_regime,
                include_market_factors=True,
            )
        }
        assert market_calls == 1
        assert qvml_rows["A"].qvml_score == pytest.approx(
            0.36 * qvml_rows["A"].quality_score
            + 0.24 * qvml_rows["A"].value_score
            + 0.25 * qvml_rows["A"].momentum_score
            + 0.15 * qvml_rows["A"].low_volatility_score
        )
        assert qvml_rows["A"].qvml_rank == 1
        assert qvml_rows["B"].qvml_score is None
        assert qvml_rows["B"].qvml_rank is None
    finally:
        store.close()


def test_composite_uses_pit_regime_weights(monkeypatch, tmp_path):
    store = Store(tmp_path / "regime-composite.duckdb")
    try:
        store.upsert_macro(
            [
                _macro(GROWTH_SERIES, "2024-09-30", "2024-11-01", 2.0),
                _macro(GROWTH_SERIES, "2024-09-30", "2025-02-01", -1.0),
                _macro("CPIAUCSL", "2022-12-01", "2023-01-15", 95.0),
                _macro("CPIAUCSL", "2023-12-01", "2024-01-15", 100.0),
                _macro("CPIAUCSL", "2024-12-01", "2025-01-15", 105.0),
                _macro("T10Y2Y", "2024-12-31", "2024-12-31", -0.5),
                _macro("VIXCLS", "2024-12-31", "2024-12-31", 15.0),
                _macro("VIXCLS", "2025-01-31", "2025-02-01", 35.0),
                _macro("BAA10Y", "2024-12-31", "2024-12-31", 1.0),
            ]
        )
        monkeypatch.setattr(
            composite_factor,
            "compute_value_ranked",
            lambda tickers, as_of, store: {
                "TEST": ValueSnapshot(
                    ticker="TEST",
                    as_of=str(as_of),
                    value_score=80,
                    multiples_available=2,
                )
            },
        )
        monkeypatch.setattr(
            composite_factor,
            "compute_quality",
            lambda ticker, as_of, store: QualitySnapshot(
                ticker=ticker,
                as_of=str(as_of),
                roic=0.2,
                fcf_margin=0.1,
            ),
        )

        before_revision = composite_factor.compute_composite(["TEST"], "2024-12-31", store)[0]
        after_revision = composite_factor.compute_composite(["TEST"], "2025-03-01", store)[0]

        assert before_revision.macro_regime == "reflation"
        assert before_revision.regime_pit_ready is True
        assert before_revision.quality_weight == pytest.approx(0.45)
        assert before_revision.value_weight == pytest.approx(0.55)
        assert before_revision.qv_score == pytest.approx(
            before_revision.quality_score * 0.45 + before_revision.value_score * 0.55
        )

        assert after_revision.macro_regime == "risk_off"
        assert after_revision.regime_pit_ready is True
        assert after_revision.quality_weight == pytest.approx(0.70)
        assert after_revision.value_weight == pytest.approx(0.30)
        assert after_revision.qv_score == pytest.approx(
            after_revision.quality_score * 0.70 + after_revision.value_score * 0.30
        )
        assert before_revision.qv_score != after_revision.qv_score
    finally:
        store.close()


def test_composite_uses_baseline_and_marks_missing_macro_regime(monkeypatch, tmp_path):
    store = Store(tmp_path / "unknown-regime-composite.duckdb")
    try:
        monkeypatch.setattr(
            composite_factor,
            "compute_value_ranked",
            lambda tickers, as_of, store: {
                "TEST": ValueSnapshot(
                    ticker="TEST",
                    as_of=str(as_of),
                    value_score=80,
                    multiples_available=2,
                )
            },
        )
        monkeypatch.setattr(
            composite_factor,
            "compute_quality",
            lambda ticker, as_of, store: QualitySnapshot(
                ticker=ticker,
                as_of=str(as_of),
                roic=0.2,
                fcf_margin=0.1,
            ),
        )

        row = composite_factor.compute_composite(["TEST"], "2024-02-01", store)[0]

        assert row.macro_regime == "unknown"
        assert row.regime_pit_ready is False
        assert row.quality_weight == BASELINE_FACTOR_WEIGHTS.quality
        assert row.value_weight == BASELINE_FACTOR_WEIGHTS.value
        assert row.qv_score == pytest.approx(
            row.quality_score * BASELINE_FACTOR_WEIGHTS.quality
            + row.value_score * BASELINE_FACTOR_WEIGHTS.value
        )
        assert "macro_regime_pit_unavailable" in row.missing
        assert "macro:growth" in row.missing
    finally:
        store.close()
