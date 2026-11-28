"""Stage-to-console continuity test book.

A small Flask application that keeps candidate wiring tables and continuity
test methods, plans an adaptive test order that is guaranteed to identify the
wiring within the seconds / plug budgets, and records the crew's progress in
SQLite so that an in-progress order survives a restart.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from flask import (
    Flask,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

import planner

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATABASE = BASE_DIR / "data" / "app.db"
SCHEMA_PATH = BASE_DIR / "schema.sql"

MAX_TABLES = 12
MAX_METHODS = 24

STATUS_LABELS = {
    "pending": "待测",
    "active": "在测",
    "completed": "已查清",
    "voided": "已作废",
}


class ValidationError(ValueError):
    pass


class RollbackRequest(Exception):
    """Request the enclosing write transaction to roll back (message shown)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# Database plumbing
# ---------------------------------------------------------------------------


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(database_path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(database_path, timeout=15, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


def init_db(connection: sqlite3.Connection) -> None:
    with open(SCHEMA_PATH, "r", encoding="utf-8") as handle:
        connection.executescript(handle.read())
    connection.execute(
        "INSERT OR IGNORE INTO settings(key, value) VALUES ('total_seconds', '0')"
    )
    connection.execute(
        "INSERT OR IGNORE INTO settings(key, value) VALUES ('total_plugs', '0')"
    )


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exception=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


@contextmanager
def write_tx(db: sqlite3.Connection):
    """Serialize every state-changing request on one write lock.

    All decision logic for a request must run *inside* this transaction and
    read its inputs again after acquiring the lock: a value read before the
    ``BEGIN IMMEDIATE`` can be stale by the time we write (e.g. another page
    just reported a continuity result and advanced the order).  Planning is
    fast enough (< 0.5 s at the supported sizes) to hold the lock.

    ``TX_HOOK`` on the Flask config, when set, is invoked once the write lock
    is held but before any statement of the protected section runs.  It is a
    test seam used to make concurrent-request ordering deterministic; nothing
    sets it in production.
    """
    db.execute("BEGIN IMMEDIATE")
    hook = current_app.config.get("TX_HOOK") if current_app else None
    if hook is not None:
        hook()
    try:
        yield
    except Exception:
        db.execute("ROLLBACK")
        raise
    else:
        db.execute("COMMIT")


# ---------------------------------------------------------------------------
# Domain helpers
# ---------------------------------------------------------------------------


def get_setting(db: sqlite3.Connection, key: str, default: int = 0) -> int:
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return default


def set_setting(db: sqlite3.Connection, key: str, value: int) -> None:
    db.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def load_budgets(db: sqlite3.Connection) -> tuple[int, int]:
    return (
        get_setting(db, "total_seconds"),
        get_setting(db, "total_plugs"),
    )


def load_candidates(db: sqlite3.Connection) -> list[planner.Candidate]:
    rows = db.execute("SELECT * FROM wiring_tables ORDER BY id").fetchall()
    candidates: list[planner.Candidate] = []
    for row in rows:
        raw_pairs = json.loads(row["pairs_json"])
        pairs = frozenset(frozenset(str(name) for name in pair) for pair in raw_pairs)
        candidates.append(
            planner.Candidate(id=row["id"], label=row["label"], pairs=pairs)
        )
    return candidates


def load_methods(db: sqlite3.Connection) -> list[planner.TestMethod]:
    rows = db.execute("SELECT * FROM test_methods ORDER BY id").fetchall()
    return [
        planner.TestMethod(
            id=row["id"],
            label=row["label"],
            socket_a=row["socket_a"],
            socket_b=row["socket_b"],
            seconds=row["seconds"],
            plugs=row["plugs"],
        )
        for row in rows
    ]


def busy_sockets(db: sqlite3.Connection) -> set[str]:
    rows = db.execute("SELECT name FROM sockets WHERE status = 'busy'").fetchall()
    return {row["name"] for row in rows}


def method_is_free(method: planner.TestMethod, busy: set[str]) -> bool:
    return method.socket_a not in busy and method.socket_b not in busy


def free_methods(db: sqlite3.Connection) -> list[planner.TestMethod]:
    busy = busy_sockets(db)
    return [method for method in load_methods(db) if method_is_free(method, busy)]


def all_socket_names(db: sqlite3.Connection) -> list[str]:
    names: set[str] = set()
    for candidate in load_candidates(db):
        for pair in candidate.pairs:
            names.update(pair)
    for method in load_methods(db):
        names.add(method.socket_a)
        names.add(method.socket_b)
    names.update(busy_sockets(db))
    return sorted(names, key=lambda value: (len(value), value))


def socket_rows(db: sqlite3.Connection) -> list[dict]:
    busy = busy_sockets(db)
    return [
        {"name": name, "busy": name in busy} for name in all_socket_names(db)
    ]


def usage_snapshot(db: sqlite3.Connection) -> dict:
    """Charge completed orders by actual use, active orders by reservation.

    Pending orders are deliberately not charged: the requirement is that an
    order only draws on the budget once testing starts.
    """
    total_seconds, total_plugs = load_budgets(db)
    completed = db.execute(
        "SELECT COALESCE(SUM(actual_seconds), 0) AS seconds, "
        "COALESCE(SUM(actual_plugs), 0) AS plugs "
        "FROM orders WHERE status = 'completed'"
    ).fetchone()
    active = db.execute(
        "SELECT COALESCE(SUM(planned_seconds), 0) AS seconds, "
        "COALESCE(SUM(planned_plugs), 0) AS plugs "
        "FROM orders WHERE status = 'active'"
    ).fetchone()
    used_seconds = completed["seconds"] + active["seconds"]
    used_plugs = completed["plugs"] + active["plugs"]
    return {
        "total_seconds": total_seconds,
        "total_plugs": total_plugs,
        "completed_seconds": completed["seconds"],
        "completed_plugs": completed["plugs"],
        "reserved_seconds": active["seconds"],
        "reserved_plugs": active["plugs"],
        "remaining_seconds": max(0, total_seconds - used_seconds),
        "remaining_plugs": max(0, total_plugs - used_plugs),
        "used_seconds": used_seconds,
        "used_plugs": used_plugs,
    }


def remaining_budget(db: sqlite3.Connection) -> tuple[int, int]:
    snapshot = usage_snapshot(db)
    return snapshot["remaining_seconds"], snapshot["remaining_plugs"]


def get_order(db: sqlite3.Connection, order_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()


def unfinished_order(db: sqlite3.Connection) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM orders WHERE status IN ('pending', 'active') "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()


def order_reports(db: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM order_reports WHERE order_id = ? ORDER BY id",
        (order_id,),
    ).fetchall()


def order_events(db: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM order_events WHERE order_id = ? ORDER BY id",
        (order_id,),
    ).fetchall()


def add_event(
    db: sqlite3.Connection, order_id: int, event: str, detail: str = ""
) -> None:
    db.execute(
        "INSERT INTO order_events(order_id, event, detail, created_at) "
        "VALUES (?, ?, ?, ?)",
        (order_id, event, detail, utcnow()),
    )


def build_plan(db: sqlite3.Connection) -> planner.PlanResult:
    budget_seconds, budget_plugs = remaining_budget(db)
    return planner.plan(
        load_candidates(db),
        free_methods(db),
        budget_seconds,
        budget_plugs,
    )


def _void_pending(
    db: sqlite3.Connection,
    order: sqlite3.Row,
    reason: str,
    detail: str = "",
) -> None:
    db.execute(
        "UPDATE orders SET status = 'voided', unfinished_slot = NULL, "
        "void_reason = ?, finished_at = ? WHERE id = ?",
        ((reason + (("\n" + detail) if detail else "")).strip(), utcnow(), order["id"]),
    )
    add_event(db, order["id"], "voided", reason)
    flash(f"待测单 #{order['id']} 已作废，不扣账：{reason}", "warning")


def refresh_pending(db: sqlite3.Connection, reason: str) -> None:
    """Keep a pending order only if it can still guarantee identification."""
    order = db.execute(
        "SELECT * FROM orders WHERE status = 'pending' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if order is None:
        return
    result = build_plan(db)
    if result.ok:
        db.execute(
            "UPDATE orders SET plan_json = ?, planned_seconds = ?, planned_plugs = ? "
            "WHERE id = ?",
            (
                json.dumps(result.plan, ensure_ascii=False),
                result.seconds,
                result.plugs,
                order["id"],
            ),
        )
        add_event(
            db,
            order["id"],
            "replanned",
            f"{reason}；新方案最坏 {result.seconds} 秒、{result.plugs} 次拔插，待测单保留。",
        )
        flash(
            f"{reason}；待测单 #{order['id']} 仍能保证查清，已按新余量重排"
            f"（最坏 {result.seconds} 秒 / {result.plugs} 次拔插）。",
            "info",
        )
    else:
        detail = "；".join(result.details)
        _void_pending(
            db,
            order,
            f"{reason}；{result.reason}",
            detail,
        )


def leaf_table_ids(node: dict) -> set[int]:
    if node.get("type") != "test":
        return {node["table_id"]} if "table_id" in node else set()
    return leaf_table_ids(node["yes"]) | leaf_table_ids(node["no"])


def rebase_node_ids(node: dict, node_id: str) -> dict:
    node["node_id"] = node_id
    if node.get("type") == "test":
        rebase_node_ids(node["yes"], node_id + ".y")
        rebase_node_ids(node["no"], node_id + ".n")
    return node


def replan_active_remaining(
    db: sqlite3.Connection, order: sqlite3.Row, reason: str
) -> tuple[bool, str]:
    """Re-plan the still-open branches of an active order.

    The test currently on screen is preserved; only the two branches below it
    are rebuilt against the currently free sockets.  Each branch gets the
    worst-case allowance that was already reserved for it, so a replan can
    never exceed the order's reservation.  If either branch can no longer be
    guaranteed, the caller rolls the socket change back.
    """
    plan = json.loads(order["plan_json"])
    current = planner.find_node(plan, order["current_node"])
    if current is None:
        return False, "找不到当前测试节点。"
    if current.get("type") != "test":
        return True, ""

    branch_seconds = int(current["max_seconds"]) - int(current["seconds"])
    branch_plugs = int(current["max_plugs"]) - int(current["plugs"])
    methods = free_methods(db)
    all_candidates = load_candidates(db)

    replacements: dict[str, dict] = {}
    for key, suffix in (("yes", ".y"), ("no", ".n")):
        child = current[key]
        if child.get("type") == "table":
            continue
        table_ids = leaf_table_ids(child)
        candidates = [c for c in all_candidates if c.id in table_ids]
        result = planner.plan(candidates, methods, branch_seconds, branch_plugs)
        if not result.ok:
            detail = "；".join(result.details)
            return False, f"{result.reason}{('：' + detail) if detail else ''}"
        if result.plan.get("type") == "table":
            # Should not happen for a branch with several candidates, but a
            # table leaf is still a valid identification.
            pass
        replacements[key] = rebase_node_ids(result.plan, current["node_id"] + suffix)

    for key, replacement in replacements.items():
        current[key] = replacement

    current["max_seconds"] = int(current["seconds"]) + max(
        int(current["yes"]["max_seconds"]), int(current["no"]["max_seconds"])
    )
    current["max_plugs"] = int(current["plugs"]) + max(
        int(current["yes"]["max_plugs"]), int(current["no"]["max_plugs"])
    )

    new_planned_seconds = int(order["actual_seconds"]) + int(current["max_seconds"])
    new_planned_plugs = int(order["actual_plugs"]) + int(current["max_plugs"])
    db.execute(
        "UPDATE orders SET plan_json = ?, planned_seconds = ?, planned_plugs = ? "
        "WHERE id = ?",
        (
            json.dumps(plan, ensure_ascii=False),
            new_planned_seconds,
            new_planned_plugs,
            order["id"],
        ),
    )
    add_event(
        db,
        order["id"],
        "replanned",
        f"{reason}；后续分支已重排，当前测试保留，最坏仍在上限 "
        f"{current['max_seconds']} 秒 / {current['max_plugs']} 次拔插内，"
        f"整单预留收紧为 {new_planned_seconds} 秒 / {new_planned_plugs} 次。",
    )
    return True, ""


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------


def parse_nonnegative_int(raw: str | None, label: str) -> int:
    if raw is None or str(raw).strip() == "":
        raise ValidationError(f"{label}不能为空。")
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise ValidationError(f"{label}必须是整数。") from exc
    if value < 0:
        raise ValidationError(f"{label}不能为负数。")
    return value


def clean_socket(raw: str, label: str) -> str:
    name = (raw or "").strip()
    if not name:
        raise ValidationError(f"{label}不能为空。")
    if len(name) > 40:
        raise ValidationError(f"{label}过长（最多 40 个字符）。")
    if any(ch in name for ch in "\r\n\t"):
        raise ValidationError(f"{label}不能包含换行或制表符。")
    return name


def parse_pairs(raw: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    used: set[str] = set()
    for number, line in enumerate((raw or "").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts: list[str] = []
        for separator in ("->", "→", "=", "，", ",", "；", ";", "\t"):
            if separator in line:
                parts = [part.strip() for part in line.split(separator, 1)]
                break
        if not parts:
            parts = line.split()
        if len(parts) != 2:
            raise ValidationError(
                f"接线第 {number} 行无法解析，请用 “A = B” 或 “A ↔ B” 的形式。"
            )
        left = clean_socket(parts[0], f"接线第 {number} 行左端")
        right = clean_socket(parts[1], f"接线第 {number} 行右端")
        if left == right:
            raise ValidationError(f"接线第 {number} 行两端相同（{left}）。")
        if left in used or right in used:
            raise ValidationError(
                f"接线第 {number} 行重复使用了插口，接线表必须是两两配对。"
            )
        used.update((left, right))
        pairs.append((left, right))
    if not pairs:
        raise ValidationError("接线表至少需要一对插口。")
    return pairs


def normalize_outcome(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    if value in {"connected", "yes", "y", "tong", "通", "相通", "1"}:
        return "connected"
    if value in {"open", "no", "n", "duan", "断", "不通", "0"}:
        return "open"
    raise ValidationError("回报结果只能是“通”或“断”。")


# ---------------------------------------------------------------------------
# Presentation helpers
# ---------------------------------------------------------------------------


def plan_lines(
    node: dict | None,
    current_node: str | None = None,
    reported_nodes: set[str] | None = None,
    depth: int = 0,
    branch: str = "",
) -> list[str]:
    if node is None:
        return ["（无方案）"]
    reported_nodes = reported_nodes or set()
    prefix = "  " * depth + ("└─ " if branch else "")
    if node.get("type") != "test":
        return [
            f"{prefix}■ 表 #{node.get('table_id')}「{node.get('table_label') or ''}」"
            + ("  ← 现已查清" if node.get("node_id") == current_node else "")
        ]
    marker = ""
    if node.get("node_id") == current_node:
        marker = "  ◀ 当前测试"
    elif node.get("node_id") in reported_nodes:
        marker = "  ✓ 已回报"
    label = f"（{node['label']}）" if node.get("label") else ""
    lines = [
        f"{prefix}◇ {node['socket_a']} ↔ {node['socket_b']}{label}"
        f"  每次 {node['seconds']} 秒 / {node['plugs']} 次拔插"
        f"；本节点最坏 {node.get('max_seconds', 0)} 秒 / {node.get('max_plugs', 0)} 次{marker}"
    ]
    lines += plan_lines(node["yes"], current_node, reported_nodes, depth + 1, "通：")
    lines += plan_lines(node["no"], current_node, reported_nodes, depth + 1, "断：")
    return lines


def format_time(raw: str | None) -> str:
    if not raw:
        return "—"
    return raw.replace("T", " ")[:16]


def order_view(db: sqlite3.Connection, order: sqlite3.Row) -> dict:
    plan = json.loads(order["plan_json"]) if order["plan_json"] else None
    reports = order_reports(db, order["id"])
    current = planner.find_node(plan, order["current_node"]) if plan else None
    return {
        "order": order,
        "plan": plan,
        "current": current,
        "reports": reports,
        "reported_nodes": {row["node_id"] for row in reports},
        "events": order_events(db, order["id"]),
        "plan_lines": plan_lines(
            plan,
            order["current_node"],
            {row["node_id"] for row in reports},
        ),
        "status_label": STATUS_LABELS.get(order["status"], order["status"]),
        "leaf_count": planner.count_leaves(plan),
    }


def _safe_next(raw: str | None, fallback: str) -> str:
    if raw and raw.startswith("/") and not raw.startswith("//"):
        return raw
    return fallback


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------


def create_app(database_path: str | None = None, testing: bool = False) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "stage-patch-testing-local-key"),
        DATABASE=str(
            Path(database_path)
            if database_path
            else Path(os.environ.get("DATABASE_PATH", DEFAULT_DATABASE))
        ),
        TESTING=testing,
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)

    app.teardown_appcontext(close_db)

    with app.app_context():
        init_db(get_db())

    @app.context_processor
    def inject_globals():
        return {
            "status_labels": STATUS_LABELS,
            "format_time": format_time,
            "max_tables": MAX_TABLES,
            "max_methods": MAX_METHODS,
        }

    def render_index(status: int = 200):
        db = get_db()
        unfinished = unfinished_order(db)
        orders = db.execute(
            "SELECT * FROM orders ORDER BY id DESC LIMIT 30"
        ).fetchall()
        snapshot = usage_snapshot(db)
        view = order_view(db, unfinished) if unfinished else None
        return (
            render_template(
                "index.html",
                tables=load_candidates(db),
                methods=load_methods(db),
                sockets=socket_rows(db),
                busy=busy_sockets(db),
                snapshot=snapshot,
                unfinished=unfinished,
                order_view=view,
                orders=orders,
                free_method_count=len(free_methods(db)),
            ),
            status,
        )

    @app.get("/")
    def index():
        return render_index()

    # -- budgets ---------------------------------------------------------
    @app.post("/settings")
    def update_settings():
        db = get_db()
        try:
            seconds = parse_nonnegative_int(
                request.form.get("total_seconds"), "总秒数"
            )
            plugs = parse_nonnegative_int(request.form.get("total_plugs"), "总拔插次数")
        except ValidationError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))

        active = db.execute(
            "SELECT * FROM orders WHERE status = 'active' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        completed = db.execute(
            "SELECT COALESCE(SUM(actual_seconds), 0) AS seconds, "
            "COALESCE(SUM(actual_plugs), 0) AS plugs FROM orders "
            "WHERE status = 'completed'"
        ).fetchone()
        minimum_seconds = completed["seconds"] + (
            active["planned_seconds"] if active else 0
        )
        minimum_plugs = completed["plugs"] + (active["planned_plugs"] if active else 0)
        if seconds < minimum_seconds or plugs < minimum_plugs:
            flash(
                f"预算不能低于已用与在测预留：至少需要 {minimum_seconds} 秒、"
                f"{minimum_plugs} 次拔插。",
                "error",
            )
            return redirect(url_for("index"))

        with write_tx(db):
            set_setting(db, "total_seconds", seconds)
            set_setting(db, "total_plugs", plugs)
            refresh_pending(db, "总预算已修改")
        flash(f"预算已更新为 {seconds} 秒、{plugs} 次拔插。", "success")
        return redirect(url_for("index"))

    # -- candidate wiring tables ----------------------------------------
    @app.post("/tables")
    def add_table():
        db = get_db()
        count = db.execute("SELECT COUNT(*) AS n FROM wiring_tables").fetchone()["n"]
        if count >= MAX_TABLES:
            flash(f"候选接线表最多 {MAX_TABLES} 份。", "error")
            return redirect(url_for("index"))
        active = db.execute(
            "SELECT id FROM orders WHERE status = 'active' LIMIT 1"
        ).fetchone()
        if active:
            flash(
                f"在测单 #{active['id']} 的候选表集合已锁定，结束后才能增删接线表。",
                "error",
            )
            return redirect(url_for("index"))
        try:
            pairs = parse_pairs(request.form.get("pairs", ""))
        except ValidationError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        label = (request.form.get("label") or "").strip()[:80]
        with write_tx(db):
            db.execute(
                "INSERT INTO wiring_tables(label, pairs_json, created_at) "
                "VALUES (?, ?, ?)",
                (
                    label,
                    json.dumps([list(pair) for pair in pairs], ensure_ascii=False),
                    utcnow(),
                ),
            )
            refresh_pending(db, "候选接线表已变化")
        flash("候选接线表已录入。", "success")
        return redirect(url_for("index"))

    @app.post("/tables/<int:table_id>/delete")
    def delete_table(table_id: int):
        db = get_db()
        active = db.execute(
            "SELECT id FROM orders WHERE status = 'active' LIMIT 1"
        ).fetchone()
        if active:
            flash(
                f"在测单 #{active['id']} 期间不能删除候选接线表。",
                "error",
            )
            return redirect(url_for("index"))
        with write_tx(db):
            db.execute("DELETE FROM wiring_tables WHERE id = ?", (table_id,))
            refresh_pending(db, "候选接线表已删除")
        flash("候选接线表已删除。", "success")
        return redirect(url_for("index"))

    # -- test methods ----------------------------------------------------
    @app.post("/methods")
    def add_method():
        db = get_db()
        count = db.execute("SELECT COUNT(*) AS n FROM test_methods").fetchone()["n"]
        if count >= MAX_METHODS:
            flash(f"通断测法最多 {MAX_METHODS} 项。", "error")
            return redirect(url_for("index"))
        try:
            socket_a = clean_socket(request.form.get("socket_a"), "插口 A")
            socket_b = clean_socket(request.form.get("socket_b"), "插口 B")
            if socket_a == socket_b:
                raise ValidationError("测法两端必须是不同插口。")
            seconds = parse_nonnegative_int(request.form.get("seconds"), "预计秒数")
            plugs = parse_nonnegative_int(request.form.get("plugs"), "拔插次数")
        except ValidationError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        label = (request.form.get("label") or "").strip()[:80]
        with write_tx(db):
            db.execute(
                "INSERT INTO test_methods(label, socket_a, socket_b, seconds, plugs, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (label, socket_a, socket_b, seconds, plugs, utcnow()),
            )
            refresh_pending(db, "通断测法已新增")
        flash("通断测法已录入。", "success")
        return redirect(url_for("index"))

    @app.post("/methods/<int:method_id>/delete")
    def delete_method(method_id: int):
        db = get_db()
        active = db.execute(
            "SELECT * FROM orders WHERE status = 'active' LIMIT 1"
        ).fetchone()
        if active:
            active_plan = json.loads(active["plan_json"])
            used_ids = {test["method_id"] for test in planner.collect_tests(active_plan)}
            if method_id in used_ids:
                flash(
                    f"测法 #{method_id} 仍在未结束的试线单 #{active['id']} 的剩余方案中，"
                    "不能删除。",
                    "error",
                )
                return redirect(url_for("index"))
        with write_tx(db):
            db.execute("DELETE FROM test_methods WHERE id = ?", (method_id,))
            refresh_pending(db, "通断测法已删除")
        flash("通断测法已删除。", "success")
        return redirect(url_for("index"))

    # -- sockets ---------------------------------------------------------
    @app.post("/sockets/toggle")
    def toggle_socket():
        db = get_db()
        fallback = url_for("index")
        next_url = _safe_next(request.form.get("next"), fallback)
        try:
            name = clean_socket(request.form.get("name"), "插口")
        except ValidationError as exc:
            flash(str(exc), "error")
            return redirect(next_url)

        requested = (request.form.get("status") or "").strip().lower()
        # Every decision below is made inside one write transaction and on
        # rows re-read after the lock is acquired.  Otherwise a report landing
        # concurrently could advance the order while this request still reasons
        # about the old node / old plan, which is how a continuity result got
        # booked against a different socket pair.
        try:
            with write_tx(db):
                row = db.execute(
                    "SELECT * FROM sockets WHERE name = ?", (name,)
                ).fetchone()
                current_busy = bool(row and row["status"] == "busy")
                if requested in {"busy", "忙"}:
                    target_busy = True
                elif requested in {"free", "空闲", "解忙"}:
                    target_busy = False
                else:
                    target_busy = not current_busy
                if target_busy == current_busy:
                    flash(
                        f"插口 {name} 已经是{'忙' if target_busy else '空闲'}状态。",
                        "info",
                    )
                    return redirect(next_url)

                active = db.execute(
                    "SELECT * FROM orders WHERE status = 'active' "
                    "ORDER BY id DESC LIMIT 1"
                ).fetchone()

                if target_busy and active:
                    current = planner.find_node(
                        json.loads(active["plan_json"]), active["current_node"]
                    )
                    if current and current.get("type") == "test" and name in {
                        current["socket_a"],
                        current["socket_b"],
                    }:
                        raise RollbackRequest(
                            f"插口 {name} 位于在测试线单 #{active['id']} 的当前测试上，"
                            "须先回报该次通断，才能标忙。"
                        )

                reason = f"插口 {name} 已标为{'忙' if target_busy else '空闲'}"
                db.execute(
                    "INSERT INTO sockets(name, status, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET status = excluded.status, "
                    "updated_at = excluded.updated_at",
                    (name, "busy" if target_busy else "free", utcnow()),
                )
                if active:
                    # Reads the just-updated socket table and the still-current
                    # order row; on failure the socket change rolls back too, so
                    # the original socket status and test progress are preserved.
                    ok, detail = replan_active_remaining(db, active, reason)
                    if not ok:
                        raise RollbackRequest(
                            f"不能把插口 {name} 标为忙：在测单 #{active['id']} 的"
                            f"剩余方案无法在上限内重排（{detail}）。"
                        )
                    if target_busy:
                        flash(
                            f"{reason}；在测单 #{active['id']} 的剩余方案已重排，"
                            "已发出的当前测试保持不变。",
                            "info",
                        )
                refresh_pending(db, reason)
        except RollbackRequest as exc:
            # The whole transaction (including the socket status change) has
            # rolled back: original socket state and test progress are intact.
            flash(exc.message, "error")
            return redirect(next_url)
        flash(
            f"{reason}（待测单若仍能保证查清则保留，否则已自动作废且不扣账）。",
            "success" if not target_busy else "info",
        )
        return redirect(next_url)

    # -- orders ----------------------------------------------------------
    @app.post("/orders")
    def create_order():
        db = get_db()
        try:
            with write_tx(db):
                existing = unfinished_order(db)
                if existing:
                    raise RollbackRequest(
                        f"同一轮只能保留一张未结束的试线单；#{existing['id']} 仍是"
                        f"{STATUS_LABELS.get(existing['status'])}状态。"
                    )
                candidates = load_candidates(db)
                if not candidates:
                    raise RollbackRequest("还没有候选接线表，无法发试线单。")
                result = build_plan(db)
                if not result.ok:
                    raise RollbackRequest(
                        "做不到，未发试线单：" + result.reason
                        + ("；" + "；".join(result.details) if result.details else "")
                    )
                budget_seconds, budget_plugs = remaining_budget(db)
                cursor = db.execute(
                    "INSERT INTO orders(status, unfinished_slot, plan_json, "
                    "planned_seconds, planned_plugs, actual_seconds, actual_plugs, "
                    "current_node, created_at) "
                    "VALUES ('pending', 1, ?, ?, ?, 0, 0, ?, ?)",
                    (
                        json.dumps(result.plan, ensure_ascii=False),
                        result.seconds,
                        result.plugs,
                        "r",
                        utcnow(),
                    ),
                )
                order_id = cursor.lastrowid
                add_event(
                    db,
                    order_id,
                    "created",
                    f"方案最坏 {result.seconds} 秒 / {result.plugs} 次拔插；"
                    f"预算余量 {budget_seconds} 秒 / {budget_plugs} 次。"
                    + ("；".join(result.details)),
                )
        except RollbackRequest as exc:
            flash(exc.message, "error")
            return redirect(url_for("index"))
        except sqlite3.IntegrityError:
            flash("同一轮只能保留一张未结束的试线单，发单未成功。", "error")
            return redirect(url_for("index"))
        flash(
            f"试线单 #{order_id} 已生成（待测，不扣账）："
            f"最坏 {result.seconds} 秒、{result.plugs} 次拔插。",
            "success",
        )
        return redirect(url_for("order_detail", order_id=order_id))

    @app.get("/orders/<int:order_id>")
    def order_detail(order_id: int):
        db = get_db()
        order = get_order(db, order_id)
        if order is None:
            abort(404)
        return render_template(
            "order.html",
            view=order_view(db, order),
            snapshot=usage_snapshot(db),
            sockets=socket_rows(db),
        )

    @app.post("/orders/<int:order_id>/void")
    def void_order(order_id: int):
        db = get_db()
        order = get_order(db, order_id)
        if order is None:
            abort(404)
        if order["status"] != "pending":
            flash("只有在测单（尚未开测）可以作废；在测单不能直接作废。", "error")
            return redirect(url_for("order_detail", order_id=order_id))
        with write_tx(db):
            _void_pending(db, order, "人工作废", "")
        return redirect(url_for("order_detail", order_id=order_id))

    @app.post("/orders/<int:order_id>/start")
    def start_order(order_id: int):
        db = get_db()
        try:
            with write_tx(db):
                order = get_order(db, order_id)
                if order is None:
                    abort(404)
                if order["status"] != "pending":
                    raise RollbackRequest("这张单不是待测状态，不能开测。")
                result = build_plan(db)
                if not result.ok:
                    detail = "；".join(result.details)
                    _void_pending(
                        db,
                        order,
                        f"开测前复核失败：{result.reason}",
                        detail,
                    )
                    start_ok = False
                else:
                    start_ok = True
                    if result.plan.get("type") != "test":
                        # Only one candidate table: identification is immediate,
                        # but the order still had to be started explicitly.
                        db.execute(
                            "UPDATE orders SET status = 'completed', "
                            "unfinished_slot = NULL, plan_json = ?, "
                            "planned_seconds = ?, planned_plugs = ?, "
                            "current_node = 'r', identified_table_id = ?, "
                            "identified_table_label = ?, started_at = ?, "
                            "finished_at = ? WHERE id = ?",
                            (
                                json.dumps(result.plan, ensure_ascii=False),
                                result.seconds,
                                result.plugs,
                                result.plan["table_id"],
                                result.plan["table_label"],
                                utcnow(),
                                utcnow(),
                                order_id,
                            ),
                        )
                        add_event(
                            db,
                            order_id,
                            "started",
                            "只有一份候选接线表，开测即查清，用量 0 秒 / 0 次。",
                        )
                        add_event(
                            db,
                            order_id,
                            "completed",
                            f"查清为表 #{result.plan['table_id']}。",
                        )
                    else:
                        db.execute(
                            "UPDATE orders SET status = 'active', plan_json = ?, "
                            "planned_seconds = ?, planned_plugs = ?, "
                            "current_node = 'r', started_at = ? WHERE id = ?",
                            (
                                json.dumps(result.plan, ensure_ascii=False),
                                result.seconds,
                                result.plugs,
                                utcnow(),
                                order_id,
                            ),
                        )
                        add_event(
                            db,
                            order_id,
                            "started",
                            f"开测，按单预留 {result.seconds} 秒 / "
                            f"{result.plugs} 次拔插。",
                        )
        except RollbackRequest as exc:
            flash(exc.message, "error")
            return redirect(url_for("order_detail", order_id=order_id))

        if not start_ok:
            flash("开测前复核未通过，试线单已作废且不扣账。", "warning")
            return redirect(url_for("order_detail", order_id=order_id))

        if result.plan.get("type") != "test":
            flash(
                f"试线单 #{order_id} 开测即查清：表 #{result.plan['table_id']}"
                f"「{result.plan['table_label']}」，用量 0 秒 / 0 次拔插。",
                "success",
            )
        else:
            flash(
                f"试线单 #{order_id} 已开测，按单预留 {result.seconds} 秒、"
                f"{result.plugs} 次拔插。",
                "success",
            )
        return redirect(url_for("order_detail", order_id=order_id))

    @app.post("/orders/<int:order_id>/report")
    def report_order(order_id: int):
        db = get_db()
        # Input-only validation; every state/plan read happens inside the
        # transaction below so a concurrent mark-busy can never make us book a
        # result against a stale plan or advance onto a node that no longer
        # exists in the effective plan.
        node_id = (request.form.get("node_id") or "").strip()
        try:
            outcome = normalize_outcome(request.form.get("outcome"))
        except ValidationError as exc:
            flash(str(exc), "error")
            return redirect(url_for("order_detail", order_id=order_id))

        try:
            with write_tx(db):
                order = get_order(db, order_id)
                if order is None:
                    abort(404)
                if order["status"] in {"completed", "voided"}:
                    raise RollbackRequest(
                        f"试线单 #{order_id} 当前状态为"
                        f"{STATUS_LABELS.get(order['status'])}，"
                        "旧单回报不能推进任何状态。"
                    )
                if order["status"] != "active":
                    raise RollbackRequest("只有已开测的试线单才能回报通断。")
                if node_id != order["current_node"]:
                    raise RollbackRequest(
                        "该回报的节点不是当前测试节点（重复回报或过期回报），"
                        "单状态未改变。"
                    )

                # Plan re-read inside the lock: this is the plan currently in
                # effect, including any replan committed by a mark-busy page.
                plan = json.loads(order["plan_json"])
                current = planner.find_node(plan, node_id)
                if current is None or current.get("type") != "test":
                    raise RollbackRequest(
                        "当前节点不是可回报的测试节点，单状态未改变。"
                    )

                child = current["yes"] if outcome == "connected" else current["no"]
                db.execute(
                    "INSERT INTO order_reports(order_id, node_id, step_index, "
                    "test_label, socket_a, socket_b, outcome, seconds, plugs, "
                    "reported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order_id,
                        node_id,
                        len(order_reports(db, order_id)) + 1,
                        current.get("label") or "",
                        current["socket_a"],
                        current["socket_b"],
                        outcome,
                        current["seconds"],
                        current["plugs"],
                        utcnow(),
                    ),
                )
                actual_seconds = order["actual_seconds"] + current["seconds"]
                actual_plugs = order["actual_plugs"] + current["plugs"]
                if child.get("type") == "test":
                    db.execute(
                        "UPDATE orders SET actual_seconds = ?, actual_plugs = ?, "
                        "current_node = ? WHERE id = ?",
                        (actual_seconds, actual_plugs, child["node_id"], order_id),
                    )
                    add_event(
                        db,
                        order_id,
                        "report",
                        f"节点 {node_id} 回报"
                        f"“{'通' if outcome == 'connected' else '断'}”，"
                        f"用 {current['seconds']} 秒 / {current['plugs']} 次。",
                    )
                    message = (
                        f"已回报：{'通' if outcome == 'connected' else '断'}。"
                        f"下一步测 {child['socket_a']} ↔ {child['socket_b']}。"
                    )
                    category = "success"
                else:
                    db.execute(
                        "UPDATE orders SET status = 'completed', "
                        "unfinished_slot = NULL, actual_seconds = ?, "
                        "actual_plugs = ?, current_node = ?, "
                        "identified_table_id = ?, identified_table_label = ?, "
                        "finished_at = ? WHERE id = ?",
                        (
                            actual_seconds,
                            actual_plugs,
                            child["node_id"],
                            child["table_id"],
                            child["table_label"],
                            utcnow(),
                            order_id,
                        ),
                    )
                    add_event(
                        db,
                        order_id,
                        "report",
                        f"节点 {node_id} 回报"
                        f"“{'通' if outcome == 'connected' else '断'}”，"
                        f"用 {current['seconds']} 秒 / {current['plugs']} 次。",
                    )
                    add_event(
                        db,
                        order_id,
                        "completed",
                        f"查清为表 #{child['table_id']}「{child['table_label']}」，"
                        f"实际用量 {actual_seconds} 秒 / {actual_plugs} 次拔插。",
                    )
                    message = (
                        f"已查清：表 #{child['table_id']}"
                        f"「{child['table_label']}」；两项用量 "
                        f"{actual_seconds} 秒、{actual_plugs} 次拔插。"
                    )
                    category = "success"
        except RollbackRequest as exc:
            flash(exc.message, "error")
            return redirect(url_for("order_detail", order_id=order_id))
        except sqlite3.IntegrityError:
            # Defense in depth for a duplicate (order_id, node_id) report: the
            # current-node check above normally catches this first.
            flash("该节点已有回报，重复回报未采用。", "error")
            return redirect(url_for("order_detail", order_id=order_id))
        flash(message, category)
        return redirect(url_for("order_detail", order_id=order_id))

    # -- small read-only JSON view --------------------------------------
    @app.get("/api/state")
    def api_state():
        db = get_db()
        unfinished = unfinished_order(db)
        return jsonify(
            {
                "budgets": usage_snapshot(db),
                "tables": [
                    {
                        "id": c.id,
                        "label": c.label,
                        "pairs": sorted(sorted(pair) for pair in c.pairs),
                    }
                    for c in load_candidates(db)
                ],
                "methods": [
                    {
                        "id": m.id,
                        "label": m.label,
                        "socket_a": m.socket_a,
                        "socket_b": m.socket_b,
                        "seconds": m.seconds,
                        "plugs": m.plugs,
                    }
                    for m in load_methods(db)
                ],
                "busy_sockets": sorted(busy_sockets(db)),
                "unfinished_order": (
                    {
                        "id": unfinished["id"],
                        "status": unfinished["status"],
                        "planned_seconds": unfinished["planned_seconds"],
                        "planned_plugs": unfinished["planned_plugs"],
                        "actual_seconds": unfinished["actual_seconds"],
                        "actual_plugs": unfinished["actual_plugs"],
                        "current_node": unfinished["current_node"],
                    }
                    if unfinished
                    else None
                ),
            }
        )

    @app.get("/api/orders/<int:order_id>")
    def api_order(order_id: int):
        db = get_db()
        order = get_order(db, order_id)
        if order is None:
            abort(404)
        view = order_view(db, order)
        return jsonify(
            {
                "id": order["id"],
                "status": order["status"],
                "planned_seconds": order["planned_seconds"],
                "planned_plugs": order["planned_plugs"],
                "actual_seconds": order["actual_seconds"],
                "actual_plugs": order["actual_plugs"],
                "current_node": order["current_node"],
                "identified_table_id": order["identified_table_id"],
                "identified_table_label": order["identified_table_label"],
                "void_reason": order["void_reason"],
                "plan": view["plan"],
                "reports": [dict(row) for row in view["reports"]],
            }
        )

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)
