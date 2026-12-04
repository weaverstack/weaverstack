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
    shorter: Callable[[T], Iterable[str | None]],
    ambiguous: Callable[[list[str]], Exception],
) -> list[T]:
    r"""The objects one pattern selects, by whole name.

    Every object answers to its ``full`` name, the identity with its item
    (``Lakehouse/Sales/Tables/Sales.Customer``), and to each of its ``shorter``
    spellings, such as ``Tables/Sales.Customer`` and ``Sales.Customer``. A
    pattern selects an object when it matches any of them whole.

    A shorter spelling the pattern matches must name one object, unless the
    pattern also matches the full name of every object answering to it. So
    ``Sales.Customer``, ``(Tables/)?Sales\.Customer`` and
    ``Sales\.Customer|Lakehouse/Sales/Tables/Sales\.Customer`` are all refused
    where a Lakehouse table and Folder share that name, while
    ``.*/Sales\.Customer`` reaches both. A refusal raises
    ``ambiguous(names)``, each object named by its shortest spelling that no
    other object answers to. An empty list means the pattern matched nothing;
    the caller says so in its own terms.
    """

    named = {
        index
        for index, candidate in enumerate(candidates)
        if pattern.fullmatch(full(candidate))
    }
    selected = set(named)
    unclear: set[int] = set()
    for indexes, spellings in _answering(candidates, shorter).values():
        if not any(pattern.fullmatch(spelling) for spelling in spellings):
            continue
        selected |= indexes
        if len(indexes) > 1 and not indexes <= named:
            unclear |= indexes
    if unclear:
        raise ambiguous(
            sorted(_shortest(candidates, sorted(unclear), full=full, shorter=shorter))
        )
    return [candidates[index] for index in sorted(selected)]


def _answering(candidates, shorter) -> dict[str, tuple[set[int], set[str]]]:
    """Each shorter spelling, ignoring case: who answers to it, and as written."""

    answering: dict[str, tuple[set[int], set[str]]] = {}
    for index, candidate in enumerate(candidates):
        for spelling in shorter(candidate):
            if spelling:
                indexes, written = answering.setdefault(
                    spelling.casefold(), (set(), set())
                )
                indexes.add(index)
                written.add(spelling)
    return answering


def _shortest(candidates, indexes, *, full, shorter) -> list[str]:
    """Each candidate's first shorter spelling no other object answers to, else its full name."""

    answering = _answering(candidates, shorter)
    return [
        next(
            (
                spelling
                for spelling in shorter(candidates[index])
                if spelling and len(answering[spelling.casefold()][0]) == 1
            ),
            full(candidates[index]),
        )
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
