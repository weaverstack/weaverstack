"""Select objects by regular expressions over their names.

Each pattern must match a whole name, ignoring case, as identifiers in Fabric
do. Every pattern must select something.
"""

from __future__ import annotations

import difflib
import re
from typing import Callable, Iterable, Sequence, TypeVar

T = TypeVar("T")


def name_patterns(
    names: str | Iterable[str] | None, *, error: type[Exception]
) -> tuple[tuple[str, re.Pattern], ...]:
    """Each written name and its compiled pattern, in the order given."""

    if names is None:
        return ()
    values = (names,) if isinstance(names, str) else tuple(names)
    found = []
    for written in values:
        text = str(written).strip()
        if not text:
            raise error("a name must be a non-empty regular expression")
        try:
            found.append((text, re.compile(text, re.IGNORECASE)))
        except re.error as exc:
            raise error(f"'{text}' is not a valid regular expression: {exc}") from None
    return tuple(found)


def matching(
    patterns: Sequence[tuple[str, re.Pattern]],
    candidates: Sequence[T],
    *,
    name: Callable[[T], str],
    unmatched: Callable[[str], Exception],
) -> tuple[T, ...]:
    """The candidates any pattern matches, in candidate order.

    A pattern that matches nothing raises ``unmatched(pattern)``.
    """

    chosen = set()
    for text, pattern in patterns:
        found = {
            index
            for index, candidate in enumerate(candidates)
            if pattern.fullmatch(name(candidate))
        }
        if not found:
            raise unmatched(text)
        chosen |= found
    return tuple(candidates[index] for index in sorted(chosen))


def matching_objects(
    pattern: re.Pattern,
    candidates: Sequence[T],
    *,
    full: Callable[[T], str],
    key: Callable[[T], str],
    bare: Callable[[T], str | None],
    ambiguous: Callable[[list[str]], Exception],
) -> list[T]:
    """The objects one pattern selects, by whole name.

    A pattern matches one of three spellings, each whole: ``full``, the identity
    with its item (``Lakehouse/Sales/Tables/Sales.Customer``); ``key``, the name
    within the item (``Tables/Sales.Customer`` in a Lakehouse, ``Sales.Customer``
    in a Warehouse); or ``bare``, ``Schema.Object``. A shorter spelling may name
    only one object. One that names a Lakehouse table and Folder of one
    ``Schema.Object``, or one object name in two items, raises
    ``ambiguous(full names)``, so a short name never reaches further than the
    person writing it can see. An empty list means the pattern matched nothing;
    the caller says so in its own terms.
    """

    named = {
        index
        for index, candidate in enumerate(candidates)
        if pattern.fullmatch(full(candidate))
    }
    spellings: dict[str, list[int]] = {}
    for index, candidate in enumerate(candidates):
        if index in named:
            continue
        for spelling in (key(candidate), bare(candidate)):
            if spelling and pattern.fullmatch(spelling):
                spellings.setdefault(spelling.casefold(), []).append(index)
                break
    for indexes in spellings.values():
        if len(indexes) > 1:
            raise ambiguous(
                sorted(_shortest(candidates, indexes, full=full, key=key, bare=bare))
            )
        named.update(indexes)
    return [candidates[index] for index in sorted(named)]


def _shortest(candidates, indexes, *, full, key, bare) -> list[str]:
    """Each candidate's key where no other object answers to it, else its full name."""

    answering: dict[str, int] = {}
    for candidate in candidates:
        for spelling in {key(candidate).casefold(), (bare(candidate) or "").casefold()}:
            answering[spelling] = answering.get(spelling, 0) + 1
    return [
        key(candidates[index])
        if answering[key(candidates[index]).casefold()] == 1
        else full(candidates[index])
        for index in indexes
    ]


#: Installed names an error lists in full; a longer list names the closest.
LISTED = 10
#: The most close names an error suggests.
SUGGESTED = 5


def known_names(
    text: str, names: Iterable[str], *, listing: str, where: str = "installed"
) -> str:
    """What an error says about the known names ``text`` did not match.

    A short list is given whole. A long one gives the names closest to
    ``text`` and ``listing``, a way to see them all, so a large estate does not
    bury the error. ``where`` says where the names are known.
    """

    known = sorted(set(names), key=str.casefold)
    label = where[:1].upper() + where[1:]
    if not known:
        return f"{label}: none"
    if len(known) <= LISTED:
        return f"{label}: " + ", ".join(known)
    folded = {name.casefold(): name for name in known}
    close = [
        folded[name]
        for name in difflib.get_close_matches(
            text.casefold(), folded, n=SUGGESTED, cutoff=0.6
        )
    ]
    lead = f"Closest: {', '.join(close)}. " if close else ""
    return f"{lead}{len(known)} are {where}; {listing} lists them"


__all__ = ["known_names", "matching", "matching_objects", "name_patterns"]
