"""Regression coverage for the consolidated benchmark evaluator."""
import pytest

from ai_wagvid.benchmark import (
    BenchmarkCase,
    RankedCandidate,
    StateAgreementCase,
    TimingDetectionCase,
    evaluate_state_agreement,
    evaluate_timing_detection,
)


def test_timing_misses_remain_visible():
    result = evaluate_timing_detection((
        TimingDetectionCase("a", 1000, 1010),
        TimingDetectionCase("b", 2000, 1960),
        TimingDetectionCase("c", 3000, None),
    ))
    assert result["missed_count"] == 1
    assert result["detection_recall"] == pytest.approx(2 / 3)
    assert result["mean_absolute_error_ms"] == 25
    assert result["median_absolute_error_ms"] == 25
    assert result["max_absolute_error_ms"] == 40


def test_state_agreement_keeps_failure_records():
    result = evaluate_state_agreement((
        StateAgreementCase("a", "continuous", "continuous"),
        StateAgreementCase("b", "interrupted", "unresolved"),
    ))
    assert result["exact_agreement"] == 0.5
    assert result["mismatches"][0]["case_id"] == "b"


def test_duplicate_cases_and_empty_inputs_rejected():
    item = TimingDetectionCase("a", 0, None)
    with pytest.raises(ValueError):
        evaluate_timing_detection((item, item))
    with pytest.raises(ValueError):
        evaluate_state_agreement(())


def test_duplicate_labels_and_reserved_slices_rejected():
    candidate = RankedCandidate("a", 0.3)
    with pytest.raises(ValueError, match="unique"):
        BenchmarkCase("a", "VT", "a", (candidate, candidate), 0.1)
    with pytest.raises(ValueError, match="slice"):
        BenchmarkCase("a", "VT", "a", (candidate,), 0.1, slices=("apparatus:VT",))


def test_nonfinite_timing_rejected():
    with pytest.raises(ValueError, match="finite"):
        BenchmarkCase("a", "VT", None, (), 1.0, event_timing_error_ms=float("nan"))
