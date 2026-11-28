from __future__ import annotations

import itertools
import random

import pytest

import planner


def all_matchings(items):
    if not items:
        yield []
        return
    first = items[0]
    for index in range(1, len(items)):
        second = items[index]
        rest = items[1:index] + items[index + 1 :]
        for tail in all_matchings(rest):
            yield [(first, second)] + tail


def candidate(cid, pairs, label=""):
    return planner.Candidate(
        id=cid,
        label=label,
        pairs=frozenset(frozenset(pair) for pair in pairs),
    )


def method(mid, a, b, seconds=1, plugs=1, label=""):
    return planner.TestMethod(
        id=mid, label=label, socket_a=a, socket_b=b, seconds=seconds, plugs=plugs
    )


def three_candidates():
    return [
        candidate(1, [("A", "B"), ("C", "D")], "主表"),
        candidate(2, [("A", "C"), ("B", "D")], "备表"),
        candidate(3, [("A", "D"), ("B", "C")]),
    ]


def walk_leaves(node, path=()):
    if node["type"] != "test":
        yield path, node["table_id"]
        return
    yield from walk_leaves(node["yes"], path + (("yes", node),))
    yield from walk_leaves(node["no"], path + (("no", node),))


def evaluate_outcomes(plan, candidate_pairs):
    """Follow a plan using the real wiring; ensure it names that table."""
    node = plan
    seconds = 0
    plugs = 0
    while node["type"] == "test":
        pair = frozenset((node["socket_a"], node["socket_b"]))
        seconds += node["seconds"]
        plugs += node["plugs"]
        node = node["yes"] if pair in candidate_pairs else node["no"]
    return node["table_id"], seconds, plugs


def test_three_tables_plan_identifies_every_wiring():
    candidates = three_candidates()
    methods = [
        method(1, "A", "B", 5, 1),
        method(2, "A", "C", 7, 2),
        method(3, "A", "D", 3, 1),
    ]
    result = planner.plan(candidates, methods, 100, 100)
    assert result.ok
    assert planner.count_leaves(result.plan) == 3
    leaves = set(leaf for _, leaf in walk_leaves(result.plan))
    assert leaves == {1, 2, 3}
    for candidate_item in candidates:
        table_id, seconds, plugs = evaluate_outcomes(result.plan, candidate_item.pairs)
        assert table_id == candidate_item.id
        assert seconds <= result.seconds
        assert plugs <= result.plugs


def test_plan_respects_both_budgets_exactly():
    candidates = three_candidates()
    methods = [
        method(1, "A", "B", 5, 1),
        method(2, "A", "C", 7, 2),
        method(3, "A", "D", 3, 1),
    ]
    ok = planner.plan(candidates, methods, 8, 2)
    assert ok.ok and (ok.seconds, ok.plugs) == (8, 2)
    seconds_short = planner.plan(candidates, methods, 7, 2)
    assert not seconds_short.ok
    assert "秒" in " ".join(seconds_short.details)
    plugs_short = planner.plan(candidates, methods, 8, 1)
    assert not plugs_short.ok


def test_plan_is_adaptive_not_fixed_order():
    candidates = three_candidates()
    methods = [method(1, "A", "B", 5, 1), method(2, "A", "C", 7, 2)]
    result = planner.plan(candidates, methods, 100, 100)
    assert result.ok
    # Tables 2 and 3 both answer "open" to A-B; only a *second* test (A-C)
    # can tell them apart, so the tree must be adaptive rather than a fixed
    # sequence containing both tests for every path.
    assert result.plan["type"] == "test"
    assert result.plan["yes"]["type"] == "table"
    assert result.plan["no"]["type"] == "test"


def test_candidates_that_cannot_be_distinguished_are_reported():
    candidates = [
        candidate(1, [("X1", "X2"), ("X3", "X4")], "甲"),
        candidate(2, [("X1", "X3"), ("X2", "X4")], "乙"),
    ]
    methods = [method(1, "X1", "X4")]
    result = planner.plan(candidates, methods, 1000, 1000)
    assert not result.ok
    assert "无法区分" in result.reason
    joined = " ".join(result.details)
    assert "表 #1" in joined and "表 #2" in joined


def test_single_candidate_needs_no_test():
    result = planner.plan(three_candidates()[:1], [], 0, 0)
    assert result.ok
    assert result.plan["type"] == "table"
    assert result.seconds == 0 and result.plugs == 0


def test_no_methods_at_all():
    result = planner.plan(three_candidates(), [], 100, 100)
    assert not result.ok
    assert "没有" in result.reason


def test_identical_partitions_prefer_cheaper_method():
    candidates = three_candidates()
    methods = [
        method(1, "A", "B", 9, 4),
        method(2, "B", "A", 2, 1),  # same partition, cheaper
        method(3, "A", "C", 4, 2),
    ]
    result = planner.plan(candidates, methods, 100, 100)
    assert result.ok
    tests = planner.collect_tests(result.plan)
    used = {test["method_id"] for test in tests}
    assert 1 not in used if used else True


def test_plan_costs_are_worst_case_max_not_sum():
    # T1 splits {1,2} | {3,4}; the two branches are then resolved by T2 and
    # T3 respectively.  Worst case is T1 + max(T2, T3) = 4 + 6 = 10, not the
    # 4 + 6 + 6 = 16 a fixed test sequence would cost.
    candidates = [
        candidate(1, [("A", "B"), ("C", "D"), ("E", "F")]),
        candidate(2, [("A", "B"), ("C", "E"), ("D", "F")]),
        candidate(3, [("A", "D"), ("B", "C"), ("E", "F")]),
        candidate(4, [("A", "D"), ("B", "E"), ("C", "F")]),
    ]
    methods = [
        method(1, "A", "B", 4, 1),
        method(2, "C", "D", 6, 1),
        method(3, "B", "C", 6, 1),
    ]
    result = planner.plan(candidates, methods, 100, 100)
    assert result.ok
    assert result.seconds == 10
    assert result.plugs == 2
    assert planner.count_leaves(result.plan) == 4


def test_random_instances_are_sound():
    rng = random.Random(11)
    sockets = [f"S{i}" for i in range(1, 7)]
    matchings = list(all_matchings(sockets))
    rng.shuffle(matchings)
    candidates = [
        candidate(index + 1, matching) for index, matching in enumerate(matchings[:10])
    ]
    pairs = list(itertools.combinations(sockets, 2))
    rng.shuffle(pairs)
    methods = [
        method(index + 1, a, b, rng.randint(1, 6), rng.randint(1, 2))
        for index, (a, b) in enumerate(pairs[:20])
    ]
    for budget_seconds in (12, 30, 80):
        for budget_plugs in (4, 8, 20):
            result = planner.plan(candidates, methods, budget_seconds, budget_plugs)
            if not result.ok:
                continue
            assert planner.count_leaves(result.plan) == len(candidates)
            for candidate_item in candidates:
                table_id, seconds, plugs = evaluate_outcomes(
                    result.plan, candidate_item.pairs
                )
                assert table_id == candidate_item.id
                assert seconds <= budget_seconds
                assert plugs <= budget_plugs
                assert seconds <= result.seconds
                assert plugs <= result.plugs


def test_find_node_and_plan_sockets():
    candidates = three_candidates()
    methods = [
        method(1, "A", "B", 5, 1),
        method(2, "A", "C", 7, 2),
        method(3, "A", "D", 3, 1),
    ]
    result = planner.plan(candidates, methods, 100, 100)
    assert planner.find_node(result.plan, "r") is not None
    assert planner.find_node(result.plan, "r.y") is not None
    assert planner.find_node(result.plan, "nope") is None
    sockets = planner.plan_sockets(result.plan)
    assert sockets <= {"A", "B", "C", "D"}
    assert sockets


def test_negative_budget_rejected():
    assert not planner.plan(three_candidates(), [], -1, 10).ok
