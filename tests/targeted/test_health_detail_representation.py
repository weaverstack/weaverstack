"""What a Health finding's detail keeps, and what it never publishes.

A published report travels further than the catalogue it was read from, so
everything recorded text contributes is scrubbed of storage addresses, Fabric
GUIDs and credentials, and each finding's detail fits a fixed size.
"""

from __future__ import annotations

import json

import pytest
from support.weaver_test import weaver_test

from weaver.health_detail import (
    DETAIL_LIMIT,
    FindingDetail,
    RecordedError,
    Rule,
    capped,
    finding_detail,
    scrub,
)

GUID = "0f5e3c1a-2b4d-4e6f-8a9b-1c2d3e4f5a6b"


@pytest.mark.parametrize(
    "recorded, published",
    [
        (
            f"abfss://{GUID}@onelake.dfs.fabric.microsoft.com/{GUID}/Files/a.csv",
            "<path>",
        ),
        (
            "https://onelake.dfs.fabric.microsoft.com/Sales/Raw.Lakehouse/Files/a",
            "<url>",
        ),
        (
            "https://acct.blob.core.windows.net/c/a.csv?sv=2024&sig=Zm9v%3D",
            "<url>",
        ),
        ("/lakehouse/default/Files/landing/a.csv", "<path>"),
        (f"workspace {GUID} item", "workspace <guid> item"),
        (
            "GET /files?sig=Zm9vYmFy&key=secret&name=a",
            "GET /files?sig=<redacted>&key=<redacted>&name=a",
        ),
        (
            "Server=tcp:x1y2.datawarehouse.fabric.microsoft.com,1433;"
            "Database=Sales;Password=hunter2;",
            "Server=<redacted>;Database=<redacted>;Password=<redacted>;",
        ),
        (
            "DefaultEndpointsProtocol=https;AccountName=a;AccountKey=Zm9vYmFyYmF6==;",
            "DefaultEndpointsProtocol=https;AccountName=a;AccountKey=<redacted>;",
        ),
        ("Authorization: Bearer abc.def-ghi", "Authorization: Bearer <redacted>"),
        ("token eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl here", "token <token> here"),
        ("secret " + "a1" * 24 + " end", "secret <token> end"),
    ],
)
@weaver_test()
def test_recorded_text_loses_addresses_identifiers_and_secrets(recorded, published):
    assert scrub(recorded) == published


@pytest.mark.parametrize(
    "ordinary",
    [
        "KeyError: 'Region'",
        "Lakehouse/Raw/Tables/Sales.Order raised ValueError: bad date 2026-04-23",
        "Cannot run Warehouse/Reporting/Sales.Order: Sales.Line did not succeed",
        "Sales_OrderLineAggregatedByRegionAndMonthForTheWholeEstate",
    ],
)
@weaver_test()
def test_ordinary_diagnostic_text_is_left_as_it_reads(ordinary):
    assert scrub(ordinary) == ordinary


@weaver_test()
def test_scrubbing_reaches_every_text_a_detail_carries():
    text = f"OSError: cannot open abfss://{GUID}@onelake/x\n  at {GUID}"
    detail = finding_detail(
        log={
            "message": text,
            "details": json.dumps(
                {
                    "messages": [
                        {
                            "severity": "warning",
                            "code": "x",
                            "message": f"read {GUID}",
                        }
                    ]
                }
            ),
        },
        error=True,
        rule=Rule(kind="test", description="checks"),
        caused_by=((f"Lakehouse/Raw/{GUID}", "failed"),),
    )

    assert GUID not in json.dumps(detail.to_mapping())
    assert detail.error.message == "OSError: cannot open <path>"
    assert detail.error.trace == "  at <guid>"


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
