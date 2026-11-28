"""Adaptive continuity-test planning.

A candidate wiring table is one possible perfect matching of the sockets.
A continuity test joins two sockets and returns "connected" for exactly the
candidates that contain that pair, "open" for the rest.  The planner builds a
decision tree whose leaves are single candidate tables.  Every root-to-leaf
path must fit both the seconds budget and the plug/unplug budget.

This module is pure Python (no Flask / database imports) so it can be tested
and reasoned about on its own.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Candidate:
    id: int
    label: str
    pairs: frozenset[frozenset[str]]


@dataclass(frozen=True)
class TestMethod:
    id: int
    label: str
    socket_a: str
    socket_b: str
    seconds: int
    plugs: int

    @property
    def pair(self) -> frozenset[str]:
        return frozenset((self.socket_a, self.socket_b))


@dataclass
class PlanResult:
    ok: bool
    plan: Optional[dict] = None
    seconds: int = 0
    plugs: int = 0
    reason: str = ""
    details: list[str] = field(default_factory=list)


class _Node:
    """A node in the computed decision tree.

    Leaf nodes have ``test is None`` and refer to ``candidate``.  Internal
    nodes refer to a test and two children (connected / open).
    """

    __slots__ = ("seconds", "plugs", "test", "candidate", "yes", "no")

    def __init__(self, seconds, plugs, test=None, candidate=None, yes=None, no=None):
        self.seconds = seconds
        self.plugs = plugs
        self.test = test
        self.candidate = candidate
        self.yes = yes
        self.no = no


def _candidate_name(candidate: Candidate) -> str:
    if candidate.label:
        return f"表 #{candidate.id}「{candidate.label}」"
    return f"表 #{candidate.id}"


def _usable_tests(candidates: list[Candidate], methods: list[TestMethod]):
    """Return tests with their connected-candidate bitmask.

    Tests that return the same answer for every candidate carry no information
    and are removed.  Identical partitions are Pareto-pruned on (seconds,
    plugs): a cheaper-or-equal test with the same partition always dominates.
    """
    n = len(candidates)
    full = (1 << n) - 1
    by_mask: dict[int, list[tuple[TestMethod, int, int]]] = {}
    for method in methods:
        mask = 0
        for index, candidate in enumerate(candidates):
            if method.pair in candidate.pairs:
                mask |= 1 << index
        if mask == 0 or mask == full:
            continue
        by_mask.setdefault(mask, []).append((method, method.seconds, method.plugs))

    tests: list[tuple[TestMethod, int, int, int]] = []
    for mask, options in by_mask.items():
        # Keep tests that are not dominated on both costs by another test
        # with exactly the same partition.
        options.sort(key=lambda item: (item[1], item[2], item[0].id))
        frontier: list[tuple[TestMethod, int, int]] = []
        best_plugs = None
        for method, seconds, plugs in options:
            if best_plugs is not None and plugs >= best_plugs:
                continue
            frontier.append((method, seconds, plugs))
            best_plugs = plugs
        for method, seconds, plugs in frontier:
            tests.append((method, mask, seconds, plugs))
    tests.sort(key=lambda item: (item[2], item[3], item[0].id))
    return tests


def _pareto(options: list[_Node]) -> list[_Node]:
    """Keep options that are not dominated in both cost dimensions."""
    best: dict[tuple[int, int], _Node] = {}
    for option in options:
        key = (option.seconds, option.plugs)
        if key not in best:
            best[key] = option
    ordered = sorted(best.items(), key=lambda item: (item[0][0], item[0][1]))
    result: list[_Node] = []
    best_plugs = None
    for (seconds, plugs), option in ordered:
        if best_plugs is not None and plugs >= best_plugs:
            continue
        result.append(option)
        best_plugs = plugs
    return result


def _build_2d(
    candidates: list[Candidate],
    tests: list[tuple[TestMethod, int, int, int]],
    budget_seconds: int,
    budget_plugs: int,
) -> list[_Node]:
    """Exact subset DP for the (seconds, plugs) Pareto frontier.

    ``frontier[mask]`` holds non-dominated ways to identify every candidate
    in ``mask``.  Options already above either budget are discarded; a parent
    can only be more expensive, so this is safe.
    """
    n = len(candidates)
    full = (1 << n) - 1
    frontier: list[list[_Node]] = [[] for _ in range(1 << n)]
    for index in range(n):
        frontier[1 << index] = [_Node(0, 0, candidate=index)]

    for mask in range(1, 1 << n):
        if mask & (mask - 1) == 0:
            continue
        generated: list[_Node] = []
        for method, test_mask, seconds, plugs in tests:
            yes_mask = mask & test_mask
            if yes_mask == 0 or yes_mask == mask:
                continue
            no_mask = mask ^ yes_mask
            yes_options = frontier[yes_mask]
            no_options = frontier[no_mask]
            if not yes_options or not no_options:
                continue
            for yes_option in yes_options:
                for no_option in no_options:
                    total_seconds = seconds + max(yes_option.seconds, no_option.seconds)
                    if total_seconds > budget_seconds:
                        continue
                    total_plugs = plugs + max(yes_option.plugs, no_option.plugs)
                    if total_plugs > budget_plugs:
                        continue
                    generated.append(
                        _Node(
                            total_seconds,
                            total_plugs,
                            test=method,
                            yes=yes_option,
                            no=no_option,
                        )
                    )
        frontier[mask] = _pareto(generated)
    return frontier[full]


def _scalar_plan(
    candidates: list[Candidate],
    tests: list[tuple[TestMethod, int, int, int]],
    metric: str,
) -> tuple[Optional[_Node], int, int]:
    """Find the plan minimising one metric (used for failure diagnostics).

    Returns (tree, worst-case seconds, worst-case plugs) where the two costs
    are evaluated on the chosen tree.
    """
    n = len(candidates)
    full = (1 << n) - 1
    infinity = float("inf")
    best = [infinity] * (1 << n)
    choice: list[Optional[tuple[TestMethod, Optional[_Node], Optional[_Node]]]] = [None] * (1 << n)
    leaves: list[Optional[int]] = [None] * (1 << n)
    for index in range(n):
        best[1 << index] = 0
        leaves[1 << index] = index

    for mask in range(1, 1 << n):
        if mask & (mask - 1) == 0:
            continue
        for method, test_mask, seconds, plugs in tests:
            yes_mask = mask & test_mask
            if yes_mask == 0 or yes_mask == mask:
                continue
            no_mask = mask ^ yes_mask
            if best[yes_mask] == infinity or best[no_mask] == infinity:
                continue
            cost = (seconds if metric == "seconds" else plugs) + max(
                best[yes_mask], best[no_mask]
            )
            if cost < best[mask]:
                best[mask] = cost
                choice[mask] = (method, yes_mask, no_mask)

    if best[full] == infinity:
        return None, 0, 0

    nodes: dict[int, _Node] = {1 << i: _Node(0, 0, candidate=i) for i in range(n)}

    def build(mask: int) -> _Node:
        if mask in nodes:
            return nodes[mask]
        method, yes_mask, no_mask = choice[mask]
        yes_node = build(yes_mask)
        no_node = build(no_mask)
        node = _Node(
            method.seconds + max(yes_node.seconds, no_node.seconds),
            method.plugs + max(yes_node.plugs, no_node.plugs),
            test=method,
            yes=yes_node,
            no=no_node,
        )
        nodes[mask] = node
        return node

    root = build(full)
    return root, root.seconds, root.plugs


def _signature_groups(
    candidates: list[Candidate],
    methods: list[TestMethod],
) -> list[list[Candidate]]:
    """Group candidates that no available method can distinguish.

    Only *informative* methods matter here: a method that answers the same
    for every candidate adds no separation.  Two candidates that agree on
    every informative method can never be told apart.
    """
    informative = []
    for method in methods:
        answers = {method.pair in candidate.pairs for candidate in candidates}
        if len(answers) > 1:
            informative.append(method)
    if not informative:
        return [list(candidates)] if len(candidates) > 1 else []
    groups: dict[tuple[int, ...], list[Candidate]] = {}
    for candidate in candidates:
        signature = tuple(
            1 if method.pair in candidate.pairs else 0 for method in informative
        )
        groups.setdefault(signature, []).append(candidate)
    return [group for group in groups.values() if len(group) > 1]


def _serialize(node: _Node, candidates: list[Candidate], path: str = "r") -> dict:
    if node.test is None:
        candidate = candidates[node.candidate]
        return {
            "type": "table",
            "node_id": path,
            "table_id": candidate.id,
            "table_label": candidate.label,
            "max_seconds": 0,
            "max_plugs": 0,
        }
    test = node.test
    return {
        "type": "test",
        "node_id": path,
        "method_id": test.id,
        "label": test.label,
        "socket_a": test.socket_a,
        "socket_b": test.socket_b,
        "seconds": test.seconds,
        "plugs": test.plugs,
        "max_seconds": node.seconds,
        "max_plugs": node.plugs,
        "yes": _serialize(node.yes, candidates, path + ".y"),
        "no": _serialize(node.no, candidates, path + ".n"),
    }


def find_node(plan: Optional[dict], node_id: str) -> Optional[dict]:
    if plan is None:
        return None
    if plan.get("node_id") == node_id:
        return plan
    if plan.get("type") == "test":
        found = find_node(plan["yes"], node_id)
        if found is not None:
            return found
        found = find_node(plan["no"], node_id)
        if found is not None:
            return found
    return None


def plan_sockets(node: Optional[dict]) -> set[str]:
    """Sockets referenced by a (sub)plan."""
    if node is None:
        return set()
    if node.get("type") != "test":
        return set()
    sockets = {node["socket_a"], node["socket_b"]}
    sockets.update(plan_sockets(node["yes"]))
    sockets.update(plan_sockets(node["no"]))
    return sockets


def count_leaves(node: Optional[dict]) -> int:
    if node is None:
        return 0
    if node.get("type") != "test":
        return 1
    return count_leaves(node["yes"]) + count_leaves(node["no"])


def collect_tests(node: Optional[dict], out: Optional[list[dict]] = None) -> list[dict]:
    if out is None:
        out = []
    if node is None or node.get("type") != "test":
        return out
    out.append(node)
    collect_tests(node["yes"], out)
    collect_tests(node["no"], out)
    return out


def plan(
    candidates: list[Candidate],
    methods: list[TestMethod],
    budget_seconds: int,
    budget_plugs: int,
) -> PlanResult:
    """Build a plan whose every path fits both budgets."""
    if budget_seconds < 0 or budget_plugs < 0:
        return PlanResult(False, reason="预算不能为负数。")

    if not candidates:
        return PlanResult(False, reason="还没有候选接线表，无法规划。")

    if len(candidates) == 1:
        candidate = candidates[0]
        tree = {
            "type": "table",
            "node_id": "r",
            "table_id": candidate.id,
            "table_label": candidate.label,
            "max_seconds": 0,
            "max_plugs": 0,
        }
        return PlanResult(
            True,
            plan=tree,
            seconds=0,
            plugs=0,
            details=[f"只有一份候选表 {_candidate_name(candidate)}，无需测试即可查清。"],
        )

    if not methods:
        names = "、".join(_candidate_name(c) for c in candidates)
        return PlanResult(
            False,
            reason="没有可用于当前空闲插口的通断测法，无法区分候选接线表。",
            details=[f"候选表：{names}。"],
        )

    tests = _usable_tests(candidates, methods)
    if not tests:
        return PlanResult(
            False,
            reason="现有测法对每一份候选接线表都给出相同结果，无法区分接法。",
            details=_failure_details(candidates, methods),
        )

    frontier = _build_2d(candidates, tests, budget_seconds, budget_plugs)
    if frontier:
        best = min(frontier, key=lambda node: (node.seconds, node.plugs))
        tree = _serialize(best, candidates)
        return PlanResult(
            True,
            plan=tree,
            seconds=best.seconds,
            plugs=best.plugs,
            details=[
                f"已找到自适应测法：最坏情况 {best.seconds} 秒、{best.plugs} 次拔插"
                f"（预算 {budget_seconds} 秒、{budget_plugs} 次）。",
                f"决策树共 {count_leaves(tree)} 个出口，对应 {len(candidates)} 份候选表。",
            ],
        )

    # No plan within both budgets.  Diagnose why.
    groups = _signature_groups(candidates, methods)
    details: list[str] = []
    if groups:
        reason = "现有可用测法无法区分部分候选接线表，因此无论预算多少都不能保证查清。"
        for group in groups:
            names = "、".join(_candidate_name(c) for c in group)
            details.append(f"这些候选表在现有测法下每种结果都相同：{names}。")
    else:
        reason = "两类预算内找不到能保证查清接法的自适应测法。"
        min_seconds_tree, min_seconds_sec, min_seconds_plugs = _scalar_plan(
            candidates, tests, "seconds"
        )
        min_plugs_tree, min_plugs_sec, min_plugs_plugs = _scalar_plan(
            candidates, tests, "plugs"
        )
        if min_seconds_tree is not None:
            details.append(
                f"最省秒的方案需要 {min_seconds_sec} 秒、{min_seconds_plugs} 次拔插。"
            )
        if min_plugs_tree is not None:
            details.append(
                f"最省拔插的方案需要 {min_plugs_sec} 秒、{min_plugs_plugs} 次拔插。"
            )
        details.append(
            f"当前预算为 {budget_seconds} 秒、{budget_plugs} 次拔插。"
            "可放开一条或两条预算后重试。"
        )

    return PlanResult(False, reason=reason, details=details)


def _failure_details(candidates: list[Candidate], methods: list[TestMethod]) -> list[str]:
    details = ["所有可用测法对每一份候选表都给出同一个结果。"]
    groups = _signature_groups(candidates, methods)
    for group in groups:
        names = "、".join(_candidate_name(c) for c in group)
        details.append(f"无法区分：{names}。")
    return details

