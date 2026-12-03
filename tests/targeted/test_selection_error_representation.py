"""What a selector that matches nothing says about the installed names."""

from __future__ import annotations

from support.weaver_test import weaver_test

from weaver.selection import known_names


@weaver_test()
def test_a_short_installed_list_is_given_whole():
    said = known_names("Sales.Missing", ["Sales.Order", "Sales.Customer"], listing="x")

    assert said == "Installed: Sales.Customer, Sales.Order"


@weaver_test()
def test_a_long_installed_list_names_the_closest_and_how_to_see_all():
    names = [f"Sales.Region{index:03}" for index in range(180)] + ["Sales.Order"]

    said = known_names("sales.ordr", names, listing="the JSON of a load dry run")

    assert (
        said
        == "Closest: Sales.Order. 181 are installed; the JSON of a load dry run lists them"
    )


@weaver_test()
def test_a_long_list_with_nothing_close_gives_only_the_count():
    names = [f"Sales.Region{index:03}" for index in range(30)]

    said = known_names("Inventory.Stock", names, listing="the JSON of a load dry run")

    assert said == "30 are installed; the JSON of a load dry run lists them"


@weaver_test()
def test_nothing_installed_says_none():
    assert known_names("Sales.Order", [], listing="x") == "Installed: none"


@weaver_test()
def test_source_validations_are_named_as_the_projects():
    said = known_names(
        "Sales.Missing", ["Sales.Check"], listing="x", where="in the project"
    )

    assert said == "In the project: Sales.Check"
