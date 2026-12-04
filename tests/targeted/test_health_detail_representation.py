"""What a Health finding's detail keeps.

Recorded text comes through as the catalogue holds it, and each finding's
detail fits a fixed size.
"""

from __future__ import annotations

import json

from support.weaver_test import weaver_test

from weaver.health_detail import (
    DETAIL_LIMIT,
    FindingDetail,
    RecordedError,
    capped,
    finding_detail,
)

GUID = "0f5e3c1a-2b4d-4e6f-8a9b-1c2d3e4f5a6b"


@weaver_test()
def test_recorded_text_comes_through_as_the_catalogue_holds_it():
    text = (
        f"SqlError: code=42000 reading abfss://{GUID}@onelake.dfs.fabric.microsoft.com"
        f"/{GUID}/Files/a.csv"
    )
    detail = finding_detail(
        log={
            "message": text + f"\n  at /lakehouse/default/Files/{GUID}",
            "details": json.dumps(
                {"messages": [{"severity": "warning", "code": "x", "message": text}]}
            ),
        },
        error=True,
        caused_by=((f"Lakehouse/Raw/{GUID}", "failed"),),
    )

    assert detail.error.message == text
    assert detail.error.trace == f"  at /lakehouse/default/Files/{GUID}"
    assert detail.messages[0]["message"] == text
    assert detail.caused_by[0].object_id == f"Lakehouse/Raw/{GUID}"


@weaver_test()
def test_one_line_is_kept_per_message_and_a_trace_keeps_its_first_lines():
    lines = "\n".join(f"  frame {n}" for n in range(50))
    detail = finding_detail(
        log={"message": "RuntimeError: " + "x" * 900 + "\n" + lines}, error=True
    )

    assert len(detail.error.message) == 500 and detail.error.message.endswith("…")
    assert detail.error.trace.splitlines() == [f"  frame {n}" for n in range(20)]
    assert detail.error.type == "RuntimeError"


@weaver_test()
def test_a_detail_never_exceeds_its_limit():
    """The trace goes first, then the run's messages from the last."""

    many = [
        {"severity": "warning", "code": "w", "message": "m" * 480} for _ in range(5)
    ]
    trace = "\n".join("t" * 100 for _ in range(20))
    detail = finding_detail(
        log={
            "message": "ValueError: " + "v" * 480 + "\n" + trace,
            "details": json.dumps({"messages": many}),
        },
        error=True,
    )

    assert len(json.dumps(detail.to_mapping(), ensure_ascii=False)) <= DETAIL_LIMIT
    assert detail.truncated is True
    assert detail.error.trace is None
    assert len(detail.messages) == 5

    tighter = capped(detail, limit=1500)

    assert len(json.dumps(tighter.to_mapping(), ensure_ascii=False)) <= 1500
    assert 0 < len(tighter.messages) < 5
    assert tighter.error.message == detail.error.message


@weaver_test()
def test_a_detail_within_its_limit_is_not_marked_truncated():
    detail = FindingDetail(error=RecordedError(message="KeyError: 'a'"))

    assert capped(detail) is detail
    assert detail.to_mapping()["truncated"] is False


@weaver_test()
def test_details_cut_at_the_column_width_still_give_the_message():
    """``Details`` is cut at 4000 characters, so a long one is not JSON."""

    detail = finding_detail(
        log={"message": "x raised KeyError: 'a'", "details": '{"rows": {"err'},
        error=True,
    )

    assert detail.error.message == "x raised KeyError: 'a'"
    assert detail.error.type == "KeyError"


@weaver_test()
def test_nothing_recorded_is_no_detail():
    assert finding_detail() is None
    assert finding_detail(log={"message": None, "details": None}, error=True) is None


@weaver_test()
def test_blank_recorded_error_text_falls_back_to_the_message():
    """A whitespace-only result error is no error text; the run's message is."""

    log = {
        "message": "KeyError: 'Region'",
        "details": json.dumps({"rows": {"error_message": " \n "}}),
    }

    detail = finding_detail(log=log, error=True)

    assert detail.error.message == "KeyError: 'Region'"


@weaver_test()
def test_only_blank_error_text_is_no_error():
    detail = finding_detail(log={"message": "\n  \n", "details": None}, error=True)

    assert detail is None


@weaver_test()
def test_a_recorded_zero_or_odd_value_keeps_the_status_count():
    """Only finite, non-zero, non-boolean numbers count."""

    log = {
        "details": json.dumps(
            {
                "rows": {
                    "failure_count": 0,
                    "missing_count": True,
                    "unexpected_count": 3,
                    "violation_count": None,
                }
            }
        )
    }

    detail = finding_detail(
        log=log,
        counts={"failure_count": 4, "rows_rejected": float("nan")},
    )

    assert detail.counts == {"failure_count": 4, "unexpected_count": 3}


@weaver_test()
def test_infinite_counts_are_left_out():
    detail = finding_detail(counts={"failure_count": float("inf"), "missing_count": 2})

    assert detail.counts == {"missing_count": 2}


@weaver_test()
def test_a_wide_primary_key_and_many_causes_still_fit():
    from weaver.health_detail import Rule

    detail = finding_detail(
        rule=Rule(
            kind="test",
            description="d",
            primary_key=tuple(f"Column{n}" * 20 for n in range(200)),
        ),
        caused_by=tuple(
            (f"Lakehouse/Raw/Tables/Sales.T{n}", "failed") for n in range(400)
        ),
    )

    assert len(json.dumps(detail.to_mapping(), ensure_ascii=False)) <= DETAIL_LIMIT
    assert detail.truncated
    assert detail.caused_by and detail.rule.kind == "test"


@weaver_test()
def test_one_enormous_key_column_still_fits():
    from weaver.health_detail import Rule

    detail = capped(FindingDetail(rule=Rule(kind="test", primary_key=("x" * 50_000,))))

    assert len(json.dumps(detail.to_mapping(), ensure_ascii=False)) <= DETAIL_LIMIT


@weaver_test()
def test_escaped_text_cannot_overrun_the_limit():
    """Control characters escape to six characters each in JSON."""

    from weaver.health_detail import Cause, Rule

    noise = "\x01" * 10_000
    detail = capped(
        FindingDetail(
            error=RecordedError(message=noise, type=noise, code=noise),
            rule=Rule(kind=noise, description=noise),
            caused_by=(Cause(object_id=noise, status=noise),),
            counts={"failure_count": 2},
        )
    )

    assert len(json.dumps(detail.to_mapping(), ensure_ascii=False)) <= DETAIL_LIMIT
    assert detail.counts == {"failure_count": 2}


@weaver_test()
def test_an_assumption_summary_reads_as_the_test_run_does():
    from weaver.run.result import findings
    from weaver.runtime.validation_result import AssumptionResult

    for count in (1, 2):
        detail = finding_detail(
            counts={"failure_count": count, "violation_count": count}
        )

        assert detail.summary() == findings(AssumptionResult(violation_count=count))
    assert finding_detail(counts={"violation_count": 1}).summary() == "1 violation"
    assert finding_detail(counts={"violation_count": 2}).summary() == "2 violations"


@weaver_test()
def test_a_test_summary_reads_as_the_test_run_does():
    detail = finding_detail(
        counts={"failure_count": 2, "missing_count": 1, "unexpected_count": 1}
    )

    assert detail.summary() == "1 missing, 1 unexpected"


@weaver_test()
def test_a_failure_count_alone_says_failing_rows():
    assert finding_detail(counts={"failure_count": 2}).summary() == "2 failing rows"
    assert finding_detail(counts={"failure_count": 1}).summary() == "1 failing row"


@weaver_test()
def test_rejected_rows_read_as_rejected():
    assert finding_detail(counts={"rows_rejected": 12}).summary() == "12 rejected"
