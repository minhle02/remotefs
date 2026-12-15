"""The names that make part sets: ``x.7z.001``, ``x.7z.002`` or ``x.z01``, ``x.z02``, ``x.zip``."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

PlainName = Callable[[str], str | None]

_RAW = re.compile(r"^(?P<base>.+)\.(?P<number>\d{3,})$", re.IGNORECASE)
_SPAN = re.compile(r"^(?P<stem>.+)\.z(?P<number>\d{2,})$", re.IGNORECASE)
_ZIP = re.compile(r"^(?P<stem>.+)\.zip$", re.IGNORECASE)


@dataclass(frozen=True)
class PartSet:
    """The parts of one archive, in archive order.

    ``name`` is the archive's name (``x.7z``, ``x.zip``), after ``plain_name``.
    ``parts`` are the names as given. ``missing`` are the names of the parts
    absent below the highest one seen; a missing last part cannot show here.
    """

    name: str
    kind: Literal["raw", "spanned"]
    parts: list[str]
    missing: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Grouping:
    sets: list[PartSet]
    singles: list[str]


def group_part_sets(names: list[str], plain_name: PlainName | None = None) -> Grouping:
    """Group the names of one folder into part sets, and the names that are in none.

    Case does not matter. A raw set needs its ``.001``; a spanned set its ``.zip``
    and its ``.z01`` (a ``.zip`` alone is a single file). With ``plain_name``, a
    name it renames is grouped by its plain name: ``x.z01.enc`` goes with ``x.zip.enc``.
    """
    raw: dict[str, list[tuple[int, str, str]]] = {}     # key -> (number, name, plain)
    span: dict[str, list[tuple[int, str, str]]] = {}
    zips: dict[str, tuple[str, str]] = {}                # key -> (name, plain)
    other: list[str] = []
    for name in names:
        plain = (plain_name(name) if plain_name else None) or name
        if match := _SPAN.match(plain):
            span.setdefault(match["stem"].lower(), []).append((int(match["number"]), name, plain))
        elif match := _ZIP.match(plain):
            zips[match["stem"].lower()] = (name, plain)
        elif match := _RAW.match(plain):
            raw.setdefault(match["base"].lower(), []).append((int(match["number"]), name, plain))
        else:
            other.append(name)

    sets: list[PartSet] = []
    singles = other
    for items in raw.values():
        items.sort()
        if items[0][0] != 1:
            singles += [name for _, name, _ in items]
            continue
        base = _RAW.match(items[0][2])["base"]  # type: ignore[index]
        width = len(re.search(r"\d+$", items[0][2])[0])  # type: ignore[index]
        present = {number for number, _, _ in items}
        missing = [f"{base}.{n:0{width}d}" for n in range(1, items[-1][0]) if n not in present]
        sets.append(PartSet(base, "raw", [name for _, name, _ in items], missing))
    for key, items in span.items():
        items.sort()
        if key not in zips or items[0][0] != 1:
            singles += [name for _, name, _ in items]
            continue
        last_name, last_plain = zips.pop(key)
        stem = _ZIP.match(last_plain)["stem"]  # type: ignore[index]
        present = {number for number, _, _ in items}
        missing = [f"{stem}.z{n:02d}" for n in range(1, items[-1][0]) if n not in present]
        sets.append(PartSet(f"{stem}.zip", "spanned",
                            [name for _, name, _ in items] + [last_name], missing))
    singles += [name for name, _ in zips.values()]
    order = {name: i for i, name in enumerate(names)}
    singles.sort(key=order.__getitem__)
    sets.sort(key=lambda s: order[s.parts[0]])
    return Grouping(sets, singles)


def order_parts(names: list[str], plain_name: PlainName | None = None) -> list[str]:
    """The names of one remote file's parts in archive order (R-ID-1b).

    ``.001``, ``.002``, ...; or ``.z01``, ``.z02``, ..., then ``.zip`` last.
    Raises ``ValueError`` unless the names make exactly one set with no part missing.
    """
    grouping = group_part_sets(names, plain_name)
    if len(grouping.sets) != 1 or grouping.singles:
        raise ValueError(f"the names must make exactly one set of parts, "
                         f"not {len(grouping.sets)} sets and {len(grouping.singles)} others")
    only = grouping.sets[0]
    if only.missing:
        raise ValueError(f"parts are missing: {', '.join(only.missing)}")
    return only.parts
