"""A Dashboard data section, sized and read without joining its text."""

from __future__ import annotations

import pytest
from support.weaver_test import weaver_test

from weaver.dashboard_model import (
    QUERY_ROWS,
    measure_expressions,
    rows_part,
    section_in_parts,
    section_parts,
    size_expression,
)
from weaver.errors import CommandError

SECTION = """VAR _f = UNICHAR(57345)
VAR _rows = FILTER('Column dictionary', NOT ISBLANK([Column name]) && [Is identity])
RETURN
    _t & "columns" & _f & "name"
    & CONCATENATEX(_rows, _r & [@name] & _f & IF([@x] = "a&b", "1"), "")
    // Ordered rows keep their order when read row by row.
    & _t & "keys"
    & CONCATENATEX(_keys, [@key], ",", [@start], DESC, [@code])"""


@weaver_test()
def test_a_section_splits_at_its_result_into_text_and_joined_rows():
    split = section_parts(SECTION)

    assert split.variables.startswith("VAR _f") and split.variables.endswith(
        "[Is identity])"
    )
    assert split.parts[:4] == ("_t", '"columns"', "_f", '"name"')
    rows = rows_part(split.parts[4])
    assert rows.table == "_rows" and rows.delimiter == '""' and rows.order == ()
    # "&" inside a string or a call, and "&&", stay inside their part.
    assert rows.row == '_r & [@name] & _f & IF([@x] = "a&b", "1")'
    keys = rows_part(split.parts[-1])
    assert keys.delimiter == '","'
    assert keys.order == (("[@start]", "DESC"), ("[@code]", "ASC"))
    assert rows_part('IF(TRUE(), CONCATENATEX(_rows, [@name], ""))') is None


@weaver_test()
def test_a_sections_size_sums_its_rows_and_never_joins_them():
    size = size_expression(SECTION)

    assert size.startswith("VAR _f = UNICHAR(57345)")
    result = size.split("RETURN", 1)[1]
    assert "CONCATENATEX" not in result
    assert 'LEN(_t & "columns" & _f & "name")' in result
    assert 'SUMX(_rows, LEN(_r & [@name] & _f & IF([@x] = "a&b", "1")))' in result
    assert 'SUMX(_keys, LEN([@key]) + LEN(",")) - LEN(",")' in result


@weaver_test()
def test_a_deployed_measure_is_read_whether_fenced_or_indented():
    fenced = "table T\n\tmeasure 'A data' = ```\n\t\tVAR x = 1\n\t\tRETURN\n\t\t\tx\n\t\t```\n\t\tdisplayFolder: Data\n"
    # Fabric returns a multi-line expression indented beneath its properties' depth.
    indented = (
        "table T\n\n\tmeasure 'A data' =\n\t\t\tVAR x = 1\n\n\t\t\tRETURN\n"
        "\t\t\t\tx\n\t\tdisplayFolder: Data\n\n\tmeasure B = 1\n\t\tisHidden\n"
    )

    assert measure_expressions(fenced) == {"A data": "VAR x = 1\nRETURN\nx"}
    assert measure_expressions(indented) == {
        "A data": "VAR x = 1\n\nRETURN\nx",
        "B": "1",
    }


class Rows:
    """Answers each query with the rows it was given for that query's table."""

    def __init__(self, tables, many=None):
        self.tables, self.many, self.queries = tables, many, []

    def __call__(self, query):
        self.queries.append(query)
        if "EVALUATE ROW(" in query:
            return [
                {
                    "[p0]": "\ue003columns\ue001name",
                    "[d1]": "",
                    "[p2]": "\ue003keys",
                    "[d3]": ",",
                }
            ]
        table = query.split("EVALUATE SELECTCOLUMNS(", 1)[1].split(",", 1)[0]
        if table == self.many:
            return [{"[v]": "x"}] * QUERY_ROWS
        return [{"[v]": value} for value in self.tables[table]]


@weaver_test()
def test_a_section_is_read_part_by_part_as_the_measure_would_join_it():
    query = Rows({"_rows": ["\ue002a", None, "\ue002c"], "_keys": ["k1", "k2"]})

    text = section_in_parts(SECTION, query)

    assert text == "\ue003columns\ue001name\ue002a\ue002c\ue003keysk1,k2"
    assert len(query.queries) == 3
    for each in query.queries:
        # Every query declares the measure's variables, and no text is joined.
        assert each.startswith("DEFINE\nVAR _f = UNICHAR(57345)")
        assert "CONCATENATEX" not in each.split("EVALUATE", 1)[1]
    assert query.queries[1].endswith("ORDER BY [o0] DESC, [o1] ASC")
    assert '"v", "" & ([@key]), "o0", [@start], "o1", [@code]' in query.queries[1]


@weaver_test()
def test_rows_past_what_one_query_returns_are_refused_not_truncated():
    query = Rows({"_keys": []}, many="_rows")

    with pytest.raises(CommandError, match="more than one Power BI query returns"):
        section_in_parts(SECTION, query)
