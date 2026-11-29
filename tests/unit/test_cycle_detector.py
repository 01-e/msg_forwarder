import pytest

from fwd.domain.cycle_detector import find_cycle


@pytest.mark.parametrize(
    "graph",
    [
        {},
        {"A": []},
        {"A": ["B", "C", "D"]},
        {"A": ["B", "C"], "B": ["D"], "C": ["D"], "D": ["E"]},
        {"A": ["B", "B"], "C": ["D"], "E": []},
        {"A": ["B"], "C": ["A"]},
    ],
    ids=["empty", "isolated", "fan-out", "diamond", "disconnected", "finished-target"],
)
def test_acyclic_graph(graph: dict[str, list[str]]) -> None:
    assert find_cycle(graph) is None


@pytest.mark.parametrize(
    ("graph", "expected"),
    [
        ({"A": ["A"]}, ["A", "A"]),
        ({"A": ["B"], "B": ["A"]}, ["A", "B", "A"]),
        ({"A": ["B"], "B": ["C"], "C": ["A"]}, ["A", "B", "C", "A"]),
        (
            {"X": ["Y"], "root": ["leaf", "A"], "A": ["B"], "B": ["C"], "C": ["B"]},
            ["B", "C", "B"],
        ),
    ],
    ids=["self-loop", "two-nodes", "three-nodes", "later-component-with-prefix"],
)
def test_reports_only_the_closed_directed_path(
    graph: dict[str, list[str]], expected: list[str]
) -> None:
    assert find_cycle(graph) == expected


def test_disabled_rule_edge_participates_when_supplied() -> None:
    active_rules = {"A": ["B"]}
    disabled_rules = {"B": ["A"]}
    assert find_cycle(active_rules) is None
    assert find_cycle(active_rules | disabled_rules) == ["A", "B", "A"]


def test_deep_graph_with_and_without_back_edge() -> None:
    nodes = [str(index) for index in range(5000)]
    graph = {source: [target] for source, target in zip(nodes, nodes[1:])}
    assert find_cycle(graph) is None

    graph[nodes[-1]] = [nodes[0]]
    assert find_cycle(graph) == nodes + [nodes[0]]
