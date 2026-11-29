"""Global directed-cycle checks for forwarding configurations (BR-03)."""

from collections.abc import Iterable, Iterator, Mapping


def find_cycle(graph: Mapping[str, Iterable[str]]) -> list[str] | None:
    """Return the first closed path in traversal order, or None for an acyclic graph.

    Sources and targets use the same endpoint identifiers. The caller combines
    rules sharing a source and selects the edges to validate. Every supplied
    edge participates, including edges from disabled rules if supplied.
    """
    finished: set[str] = set()
    for source in graph:
        if source in finished:
            continue

        stack: list[tuple[str, Iterator[str]]] = [(source, iter(graph[source]))]
        active_index = {source: 0}
        while stack:
            node, targets = stack[-1]
            target = next(targets, None)
            if target is None:
                stack.pop()
                del active_index[node]
                finished.add(node)
            elif target in active_index:
                # The prefix before the ancestor is outside the cycle.
                start = active_index[target]
                return [ancestor for ancestor, _ in stack[start:]] + [target]
            elif target not in finished:
                active_index[target] = len(stack)
                stack.append((target, iter(graph.get(target, ()))))
    return None
