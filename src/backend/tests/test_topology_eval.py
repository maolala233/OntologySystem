import pytest

from scripts.eval_topology import summarize


def test_incomplete_review_cannot_claim_accuracy():
    rows = [dict(case_id="a", round=i, ms=i, failed=False, source_hash="v1") for i in (1, 2)]
    review = dict(case_id="a", round=1, source_hash="v1", correct=True, covered=True, cause="ok")
    report = summarize(rows, [review])
    assert report["correct"] is None and report["unreviewed"] == 1
    assert report["p95_ms"] == 2
    assert summarize(rows, [review, dict(review, round=2)])["correct"] == 1


@pytest.mark.parametrize("change", [
    {"source_hash": "old"}, {"round": 2}, {"request_id": "other"},
    {"cause": "retrieval"}, {"covered": "yes"},
])
def test_review_cannot_mix_runs_or_contradict_verdict(change):
    row = dict(case_id="a", round=1, ms=1, failed=False, source_hash="v1", diagnostics={"request_id": "req"})
    review = dict(case_id="a", round=1, source_hash="v1", request_id="req", correct=True, covered=True, cause="ok")
    with pytest.raises(ValueError):
        summarize([row], [review | change])


def test_case_digest_covers_expectations_and_is_key_order_independent():
    from scripts.eval_topology import case_digest

    case = {"question": "甲的签约方是谁？", "target_ids": ["a"]}
    assert case_digest(case) == case_digest(dict(reversed(list(case.items()))))
    assert case_digest(case) != case_digest(dict(case, target_ids=["b"]))
