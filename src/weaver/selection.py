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
    key: Callable[[T], str],
    bare: Callable[[T], str | None],
    item: Callable[[T], object],
    ambiguous: Callable[[list[str]], Exception],
) -> list[T]:
    """The objects one pattern selects, by whole name.

    A pattern matches ``key``, the area-qualified name (``Tables/Sales.Customer``
    in a Lakehouse, ``Sales.Customer`` in a Warehouse), or ``bare``, the
    ``Schema.Object`` spelling, where that names one object in its item: a
    Lakehouse Folder and table of one ``Schema.Object`` are told apart only by
    area, and ``ambiguous(keys)`` is raised for them. An empty list means the
    pattern matched nothing; the caller says so in its own terms.
    """

    precise = [
        candidate for candidate in candidates if pattern.fullmatch(key(candidate))
    ]
    loose = [
        candidate
        for candidate in candidates
        if candidate not in precise and pattern.fullmatch(bare(candidate) or "")
    ]
    areas: dict[tuple, set[str]] = {}
    for candidate in loose:
        written = (bare(candidate) or "").casefold()
        areas.setdefault((item(candidate), written), set()).add(key(candidate))
    for keys in areas.values():
        if len(keys) > 1:
            raise ambiguous(sorted(keys))
    return precise + loose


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
