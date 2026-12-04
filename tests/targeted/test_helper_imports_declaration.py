"""Which ``lib/`` helpers a Python file imports, spelling by spelling.

Imports are found statically, by the scanner documents use: every ``import``
and ``from`` statement, wherever it stands in the file, and nothing in a
comment or a string. A helper is named only through ``lib``, absolutely or,
inside ``lib/``, relatively; an absolute ``import dates`` is a top-level
module. Each case writes one table importing one way, asks which documents run
a changed ``lib/dates.py`` (:func:`weaver.build_bundle.incremental.helper_reach`),
and which helpers the table runs (``WeaverRepository.helper_imports``).
"""

from __future__ import annotations

import pytest
from factories import _write
from support.weaver_test import weaver_test

from weaver.build_bundle.incremental import helper_reach
from weaver.declaration import parse_item_repository
from weaver.declaration.model import WeaverDocumentId, WeaverItemId
from weaver.errors import DiscoveryError
from weaver.etl import helper_identity
from weaver.locations import Location

SALES = "Lakehouse/Sales"
ITEM = WeaverItemId.parse(SALES)
TABLE = WeaverDocumentId.parse(f"{SALES}/Tables/Sales.Orders")
DATES = helper_identity(ITEM, "lib/dates.py")


def table(imports: str) -> str:
    return f'''"""
Table ID: Sales.Orders
Description: Orders.
Lineage: A source system.
Primary key: Id
Schema:
  Id: string
"""
{imports}
from weaver import Table

class Sales__Orders(Table):
    def read(self):
        return [], []
'''


def repository(tmp_path, *, imports: str = "", helpers=None):
    files = {
        f"{SALES}/schemas/Sales.yml": "Schema ID: Sales\nDescription: Sales.\n",
        f"{SALES}/Tables/Sales__Orders.py": table(imports),
        f"{SALES}/lib/dates.py": "def parse(value):\n    return value\n",
        f"{SALES}/lib/text.py": "def clean(value):\n    return value\n",
        **{f"{SALES}/{path}": text for path, text in (helpers or {}).items()},
    }
    for relative, text in files.items():
        _write(tmp_path, relative, text)
    return parse_item_repository(Location(str(tmp_path)))


def reached(repository, *roots: str, cut=()) -> set[str]:
    found, _ = helper_reach(
        repository,
        roots={helper_identity(ITEM, root) for root in roots},
        cut={helper_identity(ITEM, path) for path in cut},
    )
    return {str(identity) for identity in found}


IMPORTS = {
    "import": "import lib.dates",
    "import-as": "import lib.dates as dates",
    "import-among-others": "import json, lib.dates",
    "from-package": "from lib import dates",
    "from-package-as": "from lib import dates as d",
    "from-package-parenthesised": "from lib import (\n    dates,\n    text,\n)",
    "from-module": "from lib.dates import parse",
    "from-module-as": "from lib.dates import parse as read",
    "from-module-star": "from lib.dates import *",
    "inside-a-function": "def _late():\n    import lib.dates\n    return lib.dates",
    "inside-a-method": (
        "class _Late:\n    def load(self):\n"
        "        from lib.dates import parse\n        return parse"
    ),
    "behind-import-error": (
        "try:\n    from lib.dates import parse\nexcept ImportError:\n    parse = None"
    ),
    "behind-type-checking": (
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from lib import dates"
    ),
}

NOT_IMPORTS = {
    "comment": "# import lib.dates",
    "string": "NOTE = 'from lib.dates import parse'",
    "docstring": 'def _f():\n    """import lib.dates"""\n    return None',
    "top-level-module-of-the-same-name": "import dates",
    "from-a-top-level-module-of-the-same-name": "from dates import parse",
    "standard-library": "from datetime import date",
    "a-helper-that-does-not-exist": "import lib.datestamp",
    "another-helper": "from lib import text",
    "a-name-in-another-helper": "from lib.text import dates",
}


@weaver_test()
@pytest.mark.parametrize("spelling", list(IMPORTS))
def test_each_spelling_of_an_import_runs_the_helper(tmp_path, spelling):
    found = repository(tmp_path, imports=IMPORTS[spelling])
    assert reached(found, "lib/dates.py") == {str(TABLE)}
    assert ("lib", "dates") in found.helper_imports.closure(TABLE)


@weaver_test()
@pytest.mark.parametrize("spelling", list(NOT_IMPORTS))
def test_a_mention_that_is_not_an_import_of_it_runs_nothing(tmp_path, spelling):
    found = repository(tmp_path, imports=NOT_IMPORTS[spelling])
    assert reached(found, "lib/dates.py") == set()
    assert ("lib", "dates") not in found.helper_imports.closure(TABLE)


RELATIVE = [
    # (helper path, its text, whether a table importing it runs lib/dates.py)
    ("sibling-module", "lib/fiscal.py", "from . import dates\n", True),
    ("sibling-name", "lib/fiscal.py", "from .dates import parse\n", True),
    ("parent-module", "lib/pkg/fiscal.py", "from .. import dates\n", True),
    ("parent-name", "lib/pkg/fiscal.py", "from ..dates import parse\n", True),
    ("grandparent", "lib/pkg/deep/fiscal.py", "from ... import dates\n", True),
    ("sibling-that-is-not-there", "lib/pkg/fiscal.py", "from . import dates\n", False),
    ("above-lib", "lib/pkg/fiscal.py", "from ... import dates\n", False),
    ("absolute-top-level", "lib/pkg/fiscal.py", "import dates\n", False),
]


@weaver_test()
@pytest.mark.parametrize(
    "path, text, runs", [case[1:] for case in RELATIVE], ids=[c[0] for c in RELATIVE]
)
def test_a_relative_import_inside_lib_resolves_from_its_package(
    tmp_path, path, text, runs
):
    """``from . import dates`` in ``lib/pkg/`` names ``lib/pkg/dates.py``."""

    module = path[: -len(".py")].replace("/", ".")
    found = repository(tmp_path, imports=f"import {module}", helpers={path: text})
    assert reached(found, "lib/dates.py") == ({str(TABLE)} if runs else set())


@weaver_test()
def test_a_package_helper_is_told_apart_from_a_top_level_one(tmp_path):
    found = repository(
        tmp_path,
        imports="import lib.pkg.dates",
        helpers={"lib/pkg/dates.py": "VALUE = 1\n"},
    )
    assert reached(found, "lib/dates.py") == set()
    assert reached(found, "lib/pkg/dates.py") == {str(TABLE)}


@weaver_test()
def test_helpers_importing_each_other_in_a_cycle_end_the_walk(tmp_path):
    found = repository(
        tmp_path,
        imports="from lib import ring_a",
        helpers={
            "lib/ring_a.py": "from lib import ring_b\nimport lib.ring_a\n",
            "lib/ring_b.py": "from . import ring_c\n",
            "lib/ring_c.py": "from .ring_a import VALUE\nimport lib.dates\n",
        },
    )
    for root in ("lib/dates.py", "lib/ring_a.py", "lib/ring_b.py", "lib/ring_c.py"):
        assert reached(found, root) == {str(TABLE)}, root
    assert found.helper_imports.closure(TABLE) == (
        ("lib", "dates"),
        ("lib", "ring_a"),
        ("lib", "ring_b"),
        ("lib", "ring_c"),
    )
    # A cut anywhere on the only path stops it; the cycle does not route round.
    assert reached(found, "lib/dates.py", cut=("lib/ring_b.py",)) == set()
    assert reached(found, "lib/dates.py", cut=("lib/ring_c.py",)) == set()


@weaver_test()
def test_a_diamond_reaches_once_and_a_cut_on_one_side_leaves_the_other(tmp_path):
    found = repository(
        tmp_path,
        imports="import lib.top",
        helpers={
            "lib/top.py": "import lib.left\nimport lib.right\n",
            "lib/left.py": "from lib.dates import parse\n",
            "lib/right.py": "from lib import dates\n",
        },
    )
    assert reached(found, "lib/dates.py") == {str(TABLE)}
    assert reached(found, "lib/dates.py", cut=("lib/left.py",)) == {str(TABLE)}
    assert reached(found, "lib/dates.py", cut=("lib/left.py", "lib/right.py")) == set()
    _, held = helper_reach(
        found,
        roots={DATES},
        cut={
            helper_identity(ITEM, "lib/left.py"),
            helper_identity(ITEM, "lib/right.py"),
        },
    )
    assert {str(identity) for identity in held} == {str(TABLE)}


@weaver_test()
def test_a_helper_that_cannot_be_parsed_imports_nothing_but_is_still_run(tmp_path):
    found = repository(
        tmp_path,
        imports="import lib.broken",
        helpers={"lib/broken.py": "def broken(:\n    import lib.dates\n"},
    )
    assert reached(found, "lib/broken.py") == {str(TABLE)}
    assert reached(found, "lib/dates.py") == set()


@weaver_test()
@pytest.mark.parametrize("path", ["lib/__init__.py", "lib/pkg/__init__.py"])
def test_a_package_init_under_lib_is_refused(tmp_path, path):
    """So importing a package runs no helper code of its own to follow."""

    with pytest.raises(DiscoveryError, match="must not include __init__.py"):
        repository(
            tmp_path,
            imports="from lib import dates",
            helpers={path: "from .dates import parse\n"},
        )


@weaver_test()
def test_a_validation_importing_a_helper_is_run_by_it(tmp_path):
    from factories import lakehouse_test

    test = lakehouse_test("Sales.Check").replace(
        "from weaver import Test",
        "from lib.dates import parse\nfrom weaver import Test",
    )
    _write(tmp_path, f"{SALES}/tests/Sales__Check.py", test)
    found = repository(tmp_path)
    assert reached(found, "lib/dates.py") == {f"{SALES}/Sales.Check"}
