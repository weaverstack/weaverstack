"""A Table without ``Track changes`` builds and loads exactly as it always has.

The tracked load is a body of its own on a Warehouse and a branch of its own
on a Lakehouse, so nothing an untracked Table generates or submits moves:
its create definition, its load procedure or module, and the statements its
Lakehouse load runs. Each is hashed here and held to the hash of what Weaver
rendered for the same document before the header existed: the branch this
one is built on, whose load procedures call ``_.[Reconcile keys]`` and
report a repair (``TSQL_LOAD_VERSION`` 27).

A deliberate change to what an untracked Table renders moves
``TSQL_LOAD_VERSION`` or ``SPARK_LOAD_VERSION``, and these hashes with it.
"""

from __future__ import annotations

import hashlib

import pytest
from support.weaver_test import weaver_test
from test_delta_load_execution_boundary import BUSY, CLAIMED, _contract, _load, _Staged

from weaver.declaration import read_source_document
from weaver.declaration.ddl import KEYED_TABLE_VERSION
from weaver.declaration.load import SPARK_LOAD_VERSION, TSQL_LOAD_VERSION
from weaver.declaration.model import LAKEHOUSE, WAREHOUSE, WeaverItemId
from weaver.spark import FabricSparkTarget

SALES = FabricSparkTarget(workspace="Demo", lakehouse="Sales_LH")
REPORTING = WeaverItemId("Warehouse", "Reporting")

_TSQL = """/*
Table ID: Sales.Customer

Description: Customers.

Lineage: The sales system.

{headers}*/
{body}
"""

_TSQL_SCHEMA = (
    "Schema:\n  Customer id: varchar(50)\n  Customer name: varchar(200)\n"
    "  Email: varchar(200)\n"
)
_TSQL_QUERY = "select [Customer id], [Customer name], [Email] from [Src].[Raw]"
_TSQL_CLAIM = _TSQL_QUERY + ";\n\nselect [Customer id] from [Src].[Retired]"

_SPARK = """/*
Table ID: Sales.Customer

Description: Customers.

Lineage: The sales system.

Dependencies: []

{headers}*/
select `Customer id`, `Customer name`, `Email` from sales.raw;
"""

_SPARK_SCHEMA = (
    "Schema:\n  Customer id: string\n  Customer name: string\n  Email: string\n"
)

_PYTHON = '''"""
Table ID: Sales.Customer

Description: Customers.

Lineage: The sales system.

Primary key: Customer id

Schema:
  Customer id: string
  Customer name: string
  Email: string
"""

from weaver import Table


class Sales__Customer(Table):
    def read(self):
        return self.spark.table("sales.raw")
'''

KEY = "Primary key: Customer id\n\n"

#: Each Warehouse document a load procedure is generated for: headers, body.
WAREHOUSE_TABLES = {
    "keyed": (KEY + _TSQL_SCHEMA, _TSQL_QUERY),
    "keyed, inferred": (KEY, _TSQL_QUERY),
    "keyed, incremental": (KEY + "Incremental: true\n\n" + _TSQL_SCHEMA, _TSQL_QUERY),
    "keyed, incremental, claiming deletes": (
        KEY + "Incremental: true\n\n" + _TSQL_SCHEMA,
        _TSQL_CLAIM,
    ),
    "keyed, incremental, unique key": (
        KEY + "Incremental: true\n\nUnique keys:\n  - Email\n\n" + _TSQL_SCHEMA,
        _TSQL_CLAIM,
    ),
    "keyed, every option": (
        KEY
        + "Identity: Customer key\n\nStatic: true\n\nNot null:\n  - Customer name\n\n"
        + "Unique keys:\n  - Email\n\nComparison columns: Customer name\n\n"
        + "Delete percentage threshold: 10\n\nUpdate percentage threshold: 30\n\n"
        + "Stability row threshold: 100\n\nReject percentage threshold: 2\n\n"
        + "Cluster by: Customer name\n\n"
        + _TSQL_SCHEMA,
        _TSQL_QUERY,
    ),
    "unkeyed": (_TSQL_SCHEMA, _TSQL_QUERY),
    "unkeyed, incremental": (
        "Incremental: true\n\nUnique keys:\n  - Email\n\n" + _TSQL_SCHEMA,
        _TSQL_QUERY,
    ),
}

#: Each Lakehouse document a load module is generated for.
LAKEHOUSE_TABLES = {
    "keyed": KEY + _SPARK_SCHEMA,
    "keyed, inferred": KEY,
    "keyed, incremental, clustered": (
        KEY + "Incremental: true\n\nCluster by: Email\n\n" + _SPARK_SCHEMA
    ),
    "unkeyed": _SPARK_SCHEMA,
}

#: Each load a Lakehouse runs, by the statements it submits: the contract, what
#: the load finds, and what ``read()`` returned beside staging.
LAKEHOUSE_LOADS = {
    "full": ({}, BUSY, None),
    "full, into an empty table": ({}, {**BUSY, "files": 0}, None),
    "full, unique key": ({"unique_keys": (("Email",),)}, BUSY, None),
    "incremental": ({"incremental": True}, CLAIMED, None),
    "incremental, claiming deletes": ({"incremental": True}, CLAIMED, "claim"),
    "incremental, unique key, claiming deletes": (
        {"incremental": True, "unique_keys": (("Email",),)},
        CLAIMED,
        "claim",
    ),
    "judged by the stability gate": (
        {"stability_rows": 1, "delete_threshold": 90, "update_threshold": 90},
        BUSY,
        None,
    ),
    "unkeyed": ({"primary_key": ()}, BUSY, None),
    "unkeyed, incremental": ({"primary_key": (), "incremental": True}, BUSY, None),
}

#: What each rendered before ``Track changes`` existed.
RENDERED = {
    "lakehouse create: keyed": (
        "f51d3280f2be2b31d3be4394b1af16a1ccf71a5c7c373b868415a6846adca74a"
    ),
    "lakehouse create: keyed, incremental, clustered": (
        "75c32b8a9d31098f12d483fee16e5cf2ef68ec720a24dc6a44d1ab41752d2a22"
    ),
    "lakehouse create: keyed, inferred": (
        "f0c9c41bfaad827b041b5a770a640206569cc04cee3044caa08f7832f748bdf4"
    ),
    "lakehouse create: python": (
        "325e4bde663551cf7313d8b2ad82c817c9bb1e78e7a6e1298844a8769ad96220"
    ),
    "lakehouse create: unkeyed": (
        "56412e5271889ec114755f6a3820f2dd74fbf0ba5763fc1f22df7bcce75b0aa6"
    ),
    "lakehouse load: keyed": (
        "f2466dab9448b266d083b32a63745db0cc2ad53e7f547ad552adcfe386567276"
    ),
    "lakehouse load: keyed, incremental, clustered": (
        "2d97865c50b7ddc31b8cbc7a55c3e50754ec71218df48805c6bef76536712705"
    ),
    "lakehouse load: keyed, inferred": (
        "02d3d58b5c3da671fbe189ba2ba64e029058a3adf3407a504668e7b7b319d612"
    ),
    "lakehouse load: unkeyed": (
        "e9d8eb0873ae7499bced47f0d753d5bed4ddb04dc8b62979253431fb83b9dd0d"
    ),
    "lakehouse statements: full": (
        "40672960665cf6da64df1de49632598e8e6128b2aadb05bf6227e5983f69a63c"
    ),
    "lakehouse statements: full, into an empty table": (
        "012226acf61447eaf4f1729953c96fa1c5822f794f2f9cf9a0233edbe9974c93"
    ),
    "lakehouse statements: full, unique key": (
        "4d401aaf6c5b6238ef87626bdf194e5e73205881e8b69544fe65e44c0ef14fd0"
    ),
    "lakehouse statements: incremental": (
        "13cc4066962b3be06d085e074fb2e20882b45885b0002e86d4a58ed9771f8d47"
    ),
    "lakehouse statements: incremental, claiming deletes": (
        "b992e9da6acb84d3ba553311f80e0e09e1f324f75c09f822ff6211675a454747"
    ),
    "lakehouse statements: incremental, unique key, claiming deletes": (
        "9b0996cc76fe6546e258797daec6bcee93f8206cb8945adaeea50da33fb44577"
    ),
    "lakehouse statements: judged by the stability gate": (
        "f5ada5a88b2c531ae7099893de2b954f9c1f80edf2c264e6b87afd72cade7f0d"
    ),
    "lakehouse statements: unkeyed": (
        "592247522cd8178fc759e88b5d9caa6327137a700447320a54131b7152d3411f"
    ),
    "lakehouse statements: unkeyed, incremental": (
        "6f99975c0f525413e090cd04054cb51cec4038334d42691dc42286f7273608fc"
    ),
    "warehouse create: keyed": (
        "43c8d9413813065a5ae07e415ebcdafd021be8fa166d0405c731774f2ff1962d"
    ),
    "warehouse create: keyed, every option": (
        "07ffd79e462d887a9140f7004fdd391ef6e9d4de1fc2d6cb1ceb51270abd6404"
    ),
    "warehouse create: keyed, incremental": (
        "43c8d9413813065a5ae07e415ebcdafd021be8fa166d0405c731774f2ff1962d"
    ),
    "warehouse create: keyed, incremental, claiming deletes": (
        "ed456281b94fc4982ccaab6223b69a2966d3ebff5af9cc0c7f7949505e23f470"
    ),
    "warehouse create: keyed, incremental, unique key": (
        "0d952ddc2e7d572710104c7f9c70f20d2217a068995d9491f79ed827523095d1"
    ),
    "warehouse create: keyed, inferred": (
        "8a86b1850e09da1ab584331423b52d6f7f0944724f37fea5979f3ca77d4bb9ec"
    ),
    "warehouse create: unkeyed": (
        "1c3f1c55ded38617efeb72155a0b5b26abb1afe6c16d60b9e2dcc86a49f2c604"
    ),
    "warehouse create: unkeyed, incremental": (
        "32a62798374b1b036e5e25ac79d5c039995fc92d56cc579ead04b0a870e380de"
    ),
    "warehouse load: keyed": (
        "b42b554554e6e99070388c02f471734a56be9be64a9e87b65a95285d2df44793"
    ),
    "warehouse load: keyed, every option": (
        "c8ae3590e7ea663209ed35f3dd6cc42e60ae511af94fd9b19e41b6ef59a46dc4"
    ),
    "warehouse load: keyed, incremental": (
        "f1f01f0fb68a59eb427a9ee997aae2bb537932d318eb92dd63d1aa782c7e51b0"
    ),
    "warehouse load: keyed, incremental, claiming deletes": (
        "4365b3cc2b17e5935820f4161b1112489928cbcd1cdcb23255b002dfb323f09b"
    ),
    "warehouse load: keyed, incremental, unique key": (
        "5d45da6f33650181d1e0224f39d8ad77ec38d083e6aa493c37ee9cdef1d084c2"
    ),
    "warehouse load: keyed, inferred": (
        "4367d6060fcfd65dc657814074f94940f612fe402ef7188707224b5a91f0e946"
    ),
    "warehouse load: unkeyed": (
        "e6ad20cba847cfcaf041eae0572abb4b828d7341703f16482ce896a75baf8179"
    ),
    "warehouse load: unkeyed, incremental": (
        "70d379ed1cb7a4f075644c2a2d31f6b1db7fa761a5d67998c360f57bf8af526d"
    ),
}


def _hash(text) -> str:
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _warehouse(case):
    headers, body = WAREHOUSE_TABLES[case]
    return read_source_document(
        "Sales.Customer.sql",
        _TSQL.format(headers=headers, body=body).encode("utf-8"),
        WAREHOUSE,
    )


def _lakehouse(case):
    return read_source_document(
        "Sales.Customer.sql",
        _SPARK.format(headers=LAKEHOUSE_TABLES[case]).encode("utf-8"),
        LAKEHOUSE,
    )


def _submitted(case) -> str:
    overrides, counts, claim = LAKEHOUSE_LOADS[case]
    deletes = None if claim is None else _Staged(("Customer id",), empty=False)
    spark, _result = _load(counts, contract=_contract(**overrides), deletes=deletes)
    return "\n;\n".join(spark.statements)


def rendered() -> dict:
    """The hash of everything an untracked Table renders, by what rendered it."""

    found = {}
    for case in WAREHOUSE_TABLES:
        source = _warehouse(case)
        found[f"warehouse create: {case}"] = _hash(source.create_ddl().content)
        found[f"warehouse load: {case}"] = _hash(
            source.create_load(item=REPORTING).payload
        )
    for case in LAKEHOUSE_TABLES:
        source = _lakehouse(case)
        found[f"lakehouse create: {case}"] = _hash(
            source.create_ddl(destination=SALES).content
        )
        found[f"lakehouse load: {case}"] = _hash(
            source.create_load(destination=SALES, item=None).payload
        )
    python = read_source_document(
        "Sales__Customer.py", _PYTHON.encode("utf-8"), LAKEHOUSE
    )
    found["lakehouse create: python"] = _hash(
        python.create_ddl(destination=SALES).content
    )
    for case in LAKEHOUSE_LOADS:
        found[f"lakehouse statements: {case}"] = _hash(_submitted(case))
    return found


@weaver_test()
@pytest.mark.parametrize("what", sorted(RENDERED))
def test_an_untracked_table_renders_what_it_rendered_before_the_header(what):
    assert rendered()[what] == RENDERED[what]


@weaver_test()
def test_every_rendering_is_held_to_its_hash():
    assert sorted(rendered()) == sorted(RENDERED)


@weaver_test()
def test_no_implementation_version_moved():
    assert (TSQL_LOAD_VERSION, SPARK_LOAD_VERSION, KEYED_TABLE_VERSION) == (27, 9, 1)
