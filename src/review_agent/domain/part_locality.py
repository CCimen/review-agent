"""Use direct imports as scheduling hints, never as evidence of a dependency."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from itertools import islice

from .repository_paths import MAX_REPOSITORY_PATH_CHARS

# Bound the hints retained per file while projecting a Git or REST patch.
_MAX_IMPORTS = 16
_FROM = re.compile(r"^(?:[+ ]|@@ [^@\n]*@@ )from ([.\w]+) import ", re.MULTILINE)


def patch_imports(patch: str) -> tuple[str, ...]:
    """Read top-level additions, context lines and Git's hunk labels."""
    if "from " not in patch:
        return ()
    remaining = MAX_REPOSITORY_PATH_CHARS
    modules: list[str] = []
    for match in islice(_FROM.finditer(patch), _MAX_IMPORTS):
        remaining -= match.end(1) - match.start(1)
        if remaining < 0:
            break
        modules.append(match[1])
    return tuple(modules)


def _module_path(path: str, module: str, files: Mapping[str, Sequence[str]]) -> str | None:
    name = module.lstrip(".")
    if not name or ".." in name or name.endswith("."):
        return None
    target = name.replace(".", "/") + ".py"
    levels = len(module) - len(name)
    if levels:
        segments = path.split("/")
        if levels >= len(segments):
            return None
        return "/".join([*segments[:-levels], target])
    # Don't guess between the flat and src layouts when both exist.
    if "src/" + target in files:
        return None if target in files else "src/" + target
    return target


def colocate_imports(
    parts: list[tuple[str, ...]],
    imports: Mapping[str, Sequence[str]],
    costs: Mapping[str, int],
    budget: int,
) -> list[tuple[str, ...]]:
    """Use slack without separating an already local link or emptying a part."""
    owner = {path: i for i, part in enumerate(parts) for path in part}
    links: dict[str, set[str]] = defaultdict(set)
    for path, modules in imports.items():
        if path not in owner:
            continue
        for module in modules:
            target = _module_path(path, module, imports)
            if target and target != path and target in imports and target in owner:
                links[path].add(target)
                links[target].add(path)
    if not links:
        return parts

    room = [budget - sum(costs[path] for path in part) for part in parts]
    counts = list(map(len, parts))
    # Consider the most connected files first. Each move makes at least
    # one link local, so the file and its partner will stay together.
    for path in sorted(links, key=lambda p: (-len(links[p]), p)):
        current = owner[path]
        if counts[current] == 1:
            continue
        votes = Counter(owner[other] for other in links[path])
        if current in votes:
            continue
        cost = costs[path]
        fits = (i for i in votes if room[i] >= cost)
        dest = min(fits, key=lambda i: (-votes[i], i), default=None)
        if dest is not None:
            owner[path] = dest
            counts[current] -= 1
            counts[dest] += 1
            room[current] += cost
            room[dest] -= cost
    grouped: list[list[str]] = [[] for _ in parts]
    for path, i in owner.items():
        grouped[i].append(path)
    return [tuple(group) for group in grouped]
