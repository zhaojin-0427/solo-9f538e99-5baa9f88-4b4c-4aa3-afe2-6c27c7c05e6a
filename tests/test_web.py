from __future__ import annotations

import json
import os

import pytest

import app as app_module
import planner


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture()
def application(db_path):
    application = app_module.create_app(database_path=db_path, testing=True)
    yield application


@pytest.fixture()
def client(application):
    return application.test_client()


def set_budget(client, seconds, plugs):
    response = client.post(
        "/settings",
        data={"total_seconds": str(seconds), "total_plugs": str(plugs)},
        follow_redirects=True,
    )
    assert response.status_code == 200
    return response


def add_table(client, label, lines):
    response = client.post(
        "/tables",
        data={"label": label, "pairs": "\n".join(lines)},
        follow_redirects=True,
    )
    assert response.status_code == 200
    return response


def add_method(client, a, b, seconds=5, plugs=1, label=""):
    response = client.post(
        "/methods",
        data={
            "socket_a": a,
            "socket_b": b,
            "seconds": str(seconds),
            "plugs": str(plugs),
            "label": label,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    return response


def seed_three_tables(client):
    add_table(client, "主表", ["A = B", "C = D"])
    add_table(client, "备表", ["A = C", "B = D"])
    add_table(client, "应急表", ["A = D", "B = C"])


def seed_methods(client):
    add_method(client, "A", "B", 5, 1)
    add_method(client, "A", "C", 7, 2)
    add_method(client, "A", "D", 3, 1)


def state(client):
    return client.get("/api/state").get_json()


def order_json(client, order_id):
    return client.get(f"/api/orders/{order_id}").get_json()


def current_test(client, order_id):
    data = order_json(client, order_id)
    return planner.find_node(data["plan"], data["current_node"])


def report(client, order_id, node_id, outcome):
    return client.post(
        f"/orders/{order_id}/report",
        data={"node_id": node_id, "outcome": outcome},
        follow_redirects=True,
    )


def start(client, order_id):
    return client.post(f"/orders/{order_id}/start", follow_redirects=True)


def create_order(client):
    response = client.post("/orders", follow_redirects=False)
    assert response.status_code == 302
    location = response.headers["Location"]
    return int(location.rstrip("/").split("/")[-1])


def toggle(client, name, status):
    return client.post(
        "/sockets/toggle",
        data={"name": name, "status": status},
        follow_redirects=True,
    )


def test_page_renders_empty(client):
    assert client.get("/").status_code == 200


def test_limits_for_tables_and_methods(client):
    for index in range(12):
        add_table(client, f"表{index}", [f"S{2 * index} = C{2 * index}",
                                         f"S{2 * index + 1} = C{2 * index + 1}"])
    response = add_table(client, "第13份", ["X = Y"])
    assert "最多 12 份" in response.get_data(as_text=True)
    assert len(state(client)["tables"]) == 12

    for index in range(24):
        add_method(client, f"S{index}", f"C{index}")
    response = add_method(client, "S0", "C99")
    assert "最多 24 项" in response.get_data(as_text=True)
    assert len(state(client)["methods"]) == 24


def test_pending_order_is_not_charged_and_start_charges_reservation(client):
    set_budget(client, 30, 10)
    seed_three_tables(client)
    seed_methods(client)
    before = state(client)["budgets"]
    assert (before["remaining_seconds"], before["remaining_plugs"]) == (30, 10)

    order_id = create_order(client)
    after = state(client)["budgets"]
    assert (after["remaining_seconds"], after["remaining_plugs"]) == (30, 10)
    assert state(client)["unfinished_order"]["status"] == "pending"

    start(client, order_id)
    active = state(client)["budgets"]
    data = order_json(client, order_id)
    assert data["status"] == "active"
    assert (
        active["reserved_seconds"],
        active["reserved_plugs"],
    ) == (data["planned_seconds"], data["planned_plugs"])
    assert active["remaining_seconds"] == 30 - data["planned_seconds"]
    assert active["remaining_plugs"] == 10 - data["planned_plugs"]


def test_full_run_identifies_table_and_reports_usage(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    start(client, order_id)

    seen = []
    while True:
        data = order_json(client, order_id)
        node = planner.find_node(data["plan"], data["current_node"])
        if node["type"] == "table":
            break
        seen.append(node["node_id"])
        assert len(seen) <= 3
        # The real wiring is table #2 (A=C, B=D).
        is_connected = frozenset((node["socket_a"], node["socket_b"])) in {
            frozenset(("A", "C")),
            frozenset(("B", "D")),
        }
        report(client, order_id, node["node_id"], "connected" if is_connected else "open")

    final = order_json(client, order_id)
    assert final["status"] == "completed"
    assert final["identified_table_id"] == 2
    assert final["identified_table_label"] == "备表"
    assert final["current_node"] == node["node_id"]
    page = client.get(f"/orders/{order_id}").get_data(as_text=True)
    assert "已查清" in page and "表 #2" in page
    assert f"{final['actual_seconds']} 秒" in page
    assert f"{final['actual_plugs']} 次拔插" in page
    # Completed order releases the unfinished slot but keeps actual usage.
    balances = state(client)["budgets"]
    assert balances["reserved_seconds"] == 0
    assert balances["completed_seconds"] == final["actual_seconds"]
    assert state(client)["unfinished_order"] is None


def test_duplicate_report_does_not_advance(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    start(client, order_id)
    data = order_json(client, order_id)
    node_id = data["current_node"]
    node = planner.find_node(data["plan"], node_id)
    report(client, order_id, node_id, "open")
    after_first = order_json(client, order_id)
    report(client, order_id, node_id, "open")
    after_duplicate = order_json(client, order_id)
    assert after_first["current_node"] == after_duplicate["current_node"]
    assert after_first["actual_seconds"] == after_duplicate["actual_seconds"]
    assert after_first["actual_plugs"] == after_duplicate["actual_plugs"]
    assert after_first["status"] == after_duplicate["status"]


def test_old_order_report_is_rejected(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    start(client, order_id)
    # Drive to completion along table #1.
    wiring = {frozenset(("A", "B")), frozenset(("C", "D"))}
    while True:
        data = order_json(client, order_id)
        node = planner.find_node(data["plan"], data["current_node"])
        if node["type"] == "table":
            break
        connected = frozenset((node["socket_a"], node["socket_b"])) in wiring
        report(client, order_id, node["node_id"], "connected" if connected else "open")
    completed = order_json(client, order_id)
    assert completed["status"] == "completed"

    # Re-send an old node id to the completed order.
    response = report(client, order_id, "r", "open")
    page = response.get_data(as_text=True)
    assert "旧单" in page or "已查清" in page
    again = order_json(client, order_id)
    assert again["status"] == "completed"
    assert again["identified_table_id"] == completed["identified_table_id"]
    assert again["actual_seconds"] == completed["actual_seconds"]


def test_only_one_unfinished_order(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    first = create_order(client)
    response = client.post("/orders", follow_redirects=True)
    assert "同一轮只能保留一张" in response.get_data(as_text=True)
    assert state(client)["unfinished_order"]["id"] == first


def test_pending_order_kept_when_plan_still_works(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    # Methods that avoid A can still separate all three tables: C-D isolates
    # table 1 and B-C isolates table 3.
    add_method(client, "A", "B", 5, 1)
    add_method(client, "A", "C", 7, 2)
    add_method(client, "A", "D", 3, 1)
    add_method(client, "C", "D", 2, 1)
    add_method(client, "B", "C", 2, 1)
    order_id = create_order(client)
    before = order_json(client, order_id)
    pending_plan = before["planned_seconds"]

    response = toggle(client, "A", "busy")
    page = response.get_data(as_text=True)
    assert "仍能保证查清" in page
    data = order_json(client, order_id)
    assert data["status"] == "pending"
    tests = planner.collect_tests(data["plan"])
    assert tests
    for node in tests:
        assert "A" not in {node["socket_a"], node["socket_b"]}
    # Still not charged.
    assert state(client)["budgets"]["remaining_seconds"] == 50
    assert state(client)["budgets"]["reserved_seconds"] == 0


def test_pending_order_voided_when_busy_socket_breaks_plan(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)  # every method touches A
    order_id = create_order(client)
    response = toggle(client, "A", "busy")
    page = response.get_data(as_text=True)
    assert "已作废" in page and "不扣账" in page
    data = order_json(client, order_id)
    assert data["status"] == "voided"
    assert data["void_reason"]
    assert data["actual_seconds"] == 0 and data["actual_plugs"] == 0
    balances = state(client)["budgets"]
    assert balances["completed_seconds"] == 0
    assert balances["completed_plugs"] == 0
    assert balances["remaining_seconds"] == 50
    assert balances["remaining_plugs"] == 10
    assert state(client)["unfinished_order"] is None


def test_pending_order_replanned_on_budget_shrink(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    set_budget(client, 20, 10)
    data = order_json(client, order_id)
    assert data["status"] == "pending"
    assert data["planned_seconds"] <= 20

    response = set_budget(client, 1, 10)
    page = response.get_data(as_text=True)
    # Budget below the achievable minimum: order gets voided, no charge.
    data = order_json(client, order_id)
    assert data["status"] == "voided"
    assert "不扣账" in page or "作废" in page


def test_busy_socket_on_current_test_requires_report_first(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    start(client, order_id)
    node = current_test(client, order_id)
    response = toggle(client, node["socket_a"], "busy")
    page = response.get_data(as_text=True)
    assert "须先回报" in page
    assert node["socket_a"] not in state(client)["busy_sockets"]
    assert order_json(client, order_id)["status"] == "active"

    report(client, order_id, node["node_id"], "open")
    # Now that test is behind us, the socket can be marked busy if the rest
    # can still be finished.
    node2 = current_test(client, order_id)
    other = node["socket_a"]
    if other in {node2.get("socket_a"), node2.get("socket_b")}:
        report(client, order_id, node2["node_id"], "open")
    toggle(client, node["socket_a"], "busy")
    assert node["socket_a"] in state(client)["busy_sockets"]


def test_busy_socket_that_breaks_active_remaining_plan_is_refused(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    start(client, order_id)
    node = current_test(client, order_id)
    assert node["type"] == "test"
    # Pick a socket used only in the *remaining* branch, not on the current
    # test.  With three candidate tables the second test needs it.
    remaining_sockets = set()
    active_plan = order_json(client, order_id)["plan"]
    for branch in ("yes", "no"):
        child = active_plan[branch]
        if child["type"] == "test":
            remaining_sockets |= {child["socket_a"], child["socket_b"]}
    candidates = remaining_sockets - {node["socket_a"], node["socket_b"]}
    assert candidates, "expected a socket used later in the tree"
    target = sorted(candidates)[0]

    before = order_json(client, order_id)
    response = toggle(client, target, "busy")
    page = response.get_data(as_text=True)
    assert "无法在上限内重排" in page
    assert target not in state(client)["busy_sockets"]
    after = order_json(client, order_id)
    assert after["status"] == "active"
    assert after["current_node"] == before["current_node"]
    assert after["plan"] == before["plan"]


def test_busy_socket_not_needed_by_remaining_plan_is_kept(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    add_method(client, "X", "Y", 1, 1)  # unused, safe to take busy
    order_id = create_order(client)
    start(client, order_id)
    node = current_test(client, order_id)
    other = "C" if "C" not in {node["socket_a"], node["socket_b"]} else "D"
    # C may still be needed by the remaining branch; use X instead, which no
    # plan needs.
    response = toggle(client, "X", "busy")
    page = response.get_data(as_text=True)
    assert "已标为忙" in page
    assert "X" in state(client)["busy_sockets"]
    assert order_json(client, order_id)["status"] == "active"


def test_restart_keeps_active_order_and_accepts_reports(db_path):
    first = app_module.create_app(database_path=db_path, testing=True)
    client = first.test_client()
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    start(client, order_id)
    node = current_test(client, order_id)
    assert node is not None

    # Simulate a process restart: brand new app + client on the same SQLite file.
    restarted = app_module.create_app(database_path=db_path, testing=True)
    client2 = restarted.test_client()
    data = order_json(client2, order_id)
    assert data["status"] == "active"
    assert data["current_node"] == node["node_id"]
    page = client2.get(f"/orders/{order_id}").get_data(as_text=True)
    assert "当前测试" in page
    report(client2, order_id, node["node_id"], "open")
    after = order_json(client2, order_id)
    assert after["current_node"] != node["node_id"]
    assert after["actual_seconds"] == node["seconds"]
    assert after["actual_plugs"] == node["plugs"]


def test_cannot_publish_when_budget_too_small(client):
    set_budget(client, 2, 1)
    seed_three_tables(client)
    seed_methods(client)
    response = client.post("/orders", follow_redirects=True)
    page = response.get_data(as_text=True)
    assert "做不到" in page
    assert "秒" in page
    assert state(client)["unfinished_order"] is None


def test_indistinguishable_tables_explained(client):
    set_budget(client, 100, 20)
    add_table(client, "甲", ["X1 = X2", "X3 = X4"])
    add_table(client, "乙", ["X1 = X3", "X2 = X4"])
    add_method(client, "X1", "X4", 1, 1)
    response = client.post("/orders", follow_redirects=True)
    page = response.get_data(as_text=True)
    assert "做不到" in page
    assert "无法区分" in page
    assert state(client)["unfinished_order"] is None


def test_start_after_change_voids_without_charge(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    # Marking A busy voids the pending order; starting it again is impossible.
    toggle(client, "A", "busy")
    assert order_json(client, order_id)["status"] == "voided"
    start(client, order_id)
    data = order_json(client, order_id)
    assert data["status"] == "voided"
    assert state(client)["budgets"]["reserved_seconds"] == 0


def test_manual_void_is_free(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    response = client.post(
        f"/orders/{order_id}/void", data={}, follow_redirects=True
    )
    assert response.status_code == 200
    data = order_json(client, order_id)
    assert data["status"] == "voided"
    balances = state(client)["budgets"]
    assert balances["remaining_seconds"] == 50
    assert balances["remaining_plugs"] == 10
    assert state(client)["unfinished_order"] is None


def test_new_order_allowed_after_completion(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    first = create_order(client)
    start(client, first)
    wiring = {frozenset(("A", "B")), frozenset(("C", "D"))}
    while True:
        data = order_json(client, first)
        node = planner.find_node(data["plan"], data["current_node"])
        if node["type"] == "table":
            break
        connected = frozenset((node["socket_a"], node["socket_b"])) in wiring
        report(client, first, node["node_id"], "connected" if connected else "open")
    second = create_order(client)
    assert second != first
    assert order_json(client, second)["status"] == "pending"


def test_active_replan_keeps_current_test_and_tightens_reservation(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    add_method(client, "C", "D", 8, 3)
    order_id = create_order(client)
    start(client, order_id)
    before = order_json(client, order_id)
    node = planner.find_node(before["plan"], before["current_node"])
    assert node["type"] == "test"
    other = sorted({"A", "B", "C", "D"} - {node["socket_a"], node["socket_b"]})[0]
    response = toggle(client, other, "busy")
    page = response.get_data(as_text=True)
    after = order_json(client, order_id)
    if "无法在上限内重排" in page:
        assert after["plan"] == before["plan"]
        assert other not in state(client)["busy_sockets"]
        return
    assert after["status"] == "active"
    assert after["current_node"] == before["current_node"]
    new_node = planner.find_node(after["plan"], after["current_node"])
    assert new_node["socket_a"] == node["socket_a"]
    assert new_node["socket_b"] == node["socket_b"]
    # Reservation may only shrink, never grow.
    assert after["planned_seconds"] <= before["planned_seconds"]
    assert after["planned_plugs"] <= before["planned_plugs"]
    for test_node in planner.collect_tests(after["plan"]):
        assert other not in {test_node["socket_a"], test_node["socket_b"]}
    assert state(client)["budgets"]["reserved_seconds"] == after["planned_seconds"]


def test_restart_rejects_duplicate_and_old_reports(db_path):
    first = app_module.create_app(database_path=db_path, testing=True)
    client = first.test_client()
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    start(client, order_id)
    node = current_test(client, order_id)
    wiring = {frozenset(("A", "B")), frozenset(("C", "D"))}
    connected = frozenset((node["socket_a"], node["socket_b"])) in wiring
    report(client, order_id, node["node_id"], "connected" if connected else "open")
    advanced = order_json(client, order_id)

    restarted = app_module.create_app(database_path=db_path, testing=True)
    client2 = restarted.test_client()
    # Duplicate of the already-reported node is rejected after restart.
    response = report(client2, order_id, node["node_id"], "open")
    assert "重复回报" in response.get_data(as_text=True) or "未采用" in response.get_data(as_text=True)
    data = order_json(client2, order_id)
    assert data["current_node"] == advanced["current_node"]
    assert data["actual_seconds"] == advanced["actual_seconds"]

    # Finish the order after the restart.
    while True:
        data = order_json(client2, order_id)
        node2 = planner.find_node(data["plan"], data["current_node"])
        if node2["type"] == "table":
            break
        connected2 = frozenset((node2["socket_a"], node2["socket_b"])) in wiring
        report(client2, order_id, node2["node_id"], "connected" if connected2 else "open")
    assert order_json(client2, order_id)["status"] == "completed"

    # Another restart: completed order must not move.
    restarted2 = app_module.create_app(database_path=db_path, testing=True)
    client3 = restarted2.test_client()
    final = order_json(client3, order_id)
    response = report(client3, order_id, "r", "open")
    assert "旧单" in response.get_data(as_text=True)
    after = order_json(client3, order_id)
    assert after["status"] == "completed"
    assert after["actual_seconds"] == final["actual_seconds"]
    assert after["identified_table_id"] == final["identified_table_id"]


def test_report_on_pending_order_rejected(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    order_id = create_order(client)
    response = report(client, order_id, "r", "open")
    assert "只有已开测" in response.get_data(as_text=True)
    data = order_json(client, order_id)
    assert data["status"] == "pending"
    assert data["actual_seconds"] == 0


def test_socket_busy_toggle_roundtrip(client):
    set_budget(client, 50, 10)
    seed_three_tables(client)
    seed_methods(client)
    toggle(client, "D", "busy")
    assert "D" in state(client)["busy_sockets"]
    toggle(client, "D", "free")
    assert "D" not in state(client)["busy_sockets"]
