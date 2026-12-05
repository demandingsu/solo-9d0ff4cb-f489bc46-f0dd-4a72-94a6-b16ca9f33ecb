"""SQLite 持久化：纸带参数、错孔上报、排程方案、补段、接缝与事件记录。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    total_columns   INTEGER NOT NULL,
    cut_positions   TEXT NOT NULL DEFAULT '[]',   -- 用户填写的列间切口（间隙编号）JSON
    include_edges   INTEGER NOT NULL DEFAULT 1,    -- 纸带两端 0/N 是否恒为端点
    min_gap         INTEGER NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS defects (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    column_no         INTEGER NOT NULL,
    status            TEXT NOT NULL DEFAULT 'active',  -- active | repaired
    source            TEXT NOT NULL DEFAULT 'report', -- initial | form | report
    created_at        TEXT NOT NULL,
    repaired_at       TEXT,
    repaired_patch_id INTEGER REFERENCES patches(id),
    loan_id           INTEGER REFERENCES loans(id)     -- 借出期间登记的错孔关联到借条
);

CREATE TABLE IF NOT EXISTS loans (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no             TEXT NOT NULL UNIQUE,       -- 借条号（归还时凭此号）
    borrower_name          TEXT NOT NULL,              -- 领用人
    borrower_contact       TEXT NOT NULL,              -- 联系方式
    note                   TEXT,
    status                 TEXT NOT NULL DEFAULT 'out', -- out(借出中) | returned(已归还)
    lent_at                TEXT NOT NULL,
    returned_at            TEXT,
    return_defect_count    INTEGER,                    -- 归还时点在册待修错孔数
    return_defect_columns  TEXT,                       -- 同左，JSON 列号清单
    return_plan_id         INTEGER,                    -- 归还后重排产出（或撤回）的方案 id
    return_ok              INTEGER,                    -- 1 重排成功 / 0 无解或出错 / NULL 未还
    return_reason          TEXT,                       -- 无解原因
    return_error           TEXT                        -- 重排异常信息
);

CREATE TABLE IF NOT EXISTS plans (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    config_json   TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active',
                  -- active(当前待剪清单) | completed(全部接好) |
                  -- superseded(被新排程替换) | withdrawn(补不齐撤下)
    reason        TEXT,
    withdrawn_at  TEXT
);

CREATE TABLE IF NOT EXISTS patches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     INTEGER NOT NULL REFERENCES plans(id),
    seq         INTEGER NOT NULL,
    start_cut   INTEGER NOT NULL,   -- 左端间隙编号 a（覆盖列 a+1 起）
    end_cut     INTEGER NOT NULL,    -- 右端间隙编号 b（覆盖至列 b）
    length      INTEGER NOT NULL,    -- b-a，换纸列数
    status      TEXT NOT NULL DEFAULT 'pending',
                -- pending | done | superseded | withdrawn
    created_at  TEXT NOT NULL,
    done_at     TEXT,
    UNIQUE(plan_id, seq)
);

CREATE TABLE IF NOT EXISTS seams (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    patch_id    INTEGER NOT NULL REFERENCES patches(id),
    position    INTEGER NOT NULL,    -- 间隙编号（仅 0<position<n 的内部切口）
    side        TEXT NOT NULL,       -- left | right
    created_at  TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'planned'  -- planned | confirmed（补段勾记接好后）
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_defects_status ON defects(status, column_no);
CREATE INDEX IF NOT EXISTS idx_patches_plan ON patches(plan_id);
CREATE INDEX IF NOT EXISTS idx_patches_status ON patches(status);
CREATE INDEX IF NOT EXISTS idx_seams_patch ON seams(patch_id);
CREATE INDEX IF NOT EXISTS idx_seams_status ON seams(status, position);
CREATE INDEX IF NOT EXISTS idx_loans_status ON loans(status, id);
"""

# 旧库迁移：defects 新增 loan_id（新建库时 SCHEMA 已含此列）。
MIGRATIONS = (
    ("defects", "loan_id",
     "ALTER TABLE defects ADD COLUMN loan_id INTEGER REFERENCES loans(id)"),
)


def _apply_migrations(conn: sqlite3.Connection) -> None:
    for table, column, ddl in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(ddl)
    # loan_id 列就绪后再建索引（新库 SCHEMA 已含列，旧库刚由上面的 ALTER 补上）。
    conn.execute("CREATE INDEX IF NOT EXISTS idx_defects_loan ON defects(loan_id)")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(db_path: str | Path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    conn.executescript(SCHEMA)
    _apply_migrations(conn)
    conn.commit()
    return conn


def log_event(conn: sqlite3.Connection, kind: str, detail: dict[str, Any] | None = None) -> None:
    conn.execute("INSERT INTO events(created_at, kind, detail_json) VALUES (?, ?, ?)",
                 (now_iso(), kind, json.dumps(detail or {}, ensure_ascii=False)))


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------

def get_settings(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if row is None:
        return None
    return {
        "total_columns": row["total_columns"],
        "cut_positions": json.loads(row["cut_positions"]),
        "include_edges": bool(row["include_edges"]),
        "min_gap": row["min_gap"],
        "updated_at": row["updated_at"],
    }


def save_settings(conn: sqlite3.Connection, n: int, cuts: list[int], min_gap: int,
                  include_edges: bool = True) -> None:
    conn.execute(
        """INSERT INTO settings(id, total_columns, cut_positions, include_edges, min_gap, updated_at)
           VALUES (1, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             total_columns=excluded.total_columns,
             cut_positions=excluded.cut_positions,
             include_edges=excluded.include_edges,
             min_gap=excluded.min_gap,
             updated_at=excluded.updated_at""",
        (n, json.dumps(cuts), 1 if include_edges else 0, min_gap, now_iso()),
    )


# ---------------------------------------------------------------------------
# defects
# ---------------------------------------------------------------------------

def add_defect_reports(conn: sqlite3.Connection, columns: Iterable[int], source: str,
                       loan_id: int | None = None) -> list[int]:
    """登记错孔上报。同列已有 active 记录时幂等跳过；已修列再次上报会新增 active 行。

    借出期间上报的错孔带 loan_id，便于按借出单汇总“应联系哪位领用人”。
    """
    inserted: list[int] = []
    ts = now_iso()
    for col in sorted(set(int(c) for c in columns)):
        exists = conn.execute(
            "SELECT 1 FROM defects WHERE column_no=? AND status='active' LIMIT 1", (col,)
        ).fetchone()
        if exists:
            continue
        conn.execute(
            "INSERT INTO defects(column_no, status, source, created_at, loan_id) "
            "VALUES (?, 'active', ?, ?, ?)",
            (col, source, ts, loan_id),
        )
        inserted.append(col)
    if inserted:
        log_event(conn, "defects_reported",
                  {"columns": inserted, "source": source, "loan_id": loan_id})
    return inserted


def active_defect_columns(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute(
        "SELECT DISTINCT column_no FROM defects WHERE status='active' ORDER BY column_no"
    ).fetchall()
    return [r["column_no"] for r in rows]


def active_defect_loans(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """在册待修错孔涉及的借出单（领用人联系方式），按借条号排序。"""
    rows = conn.execute(
        """SELECT DISTINCT l.id, l.receipt_no, l.borrower_name, l.borrower_contact,
                  l.lent_at, l.status
           FROM defects d JOIN loans l ON l.id = d.loan_id
           WHERE d.status='active'
           ORDER BY l.id"""
    ).fetchall()
    return [dict(r) for r in rows]


def defect_counts(conn: sqlite3.Connection) -> dict[str, int]:
    row = conn.execute(
        "SELECT SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS active_rows, "
        "SUM(CASE WHEN status='repaired' THEN 1 ELSE 0 END) AS repaired_rows, "
        "COUNT(DISTINCT column_no) AS columns FROM defects"
    ).fetchone()
    return {"active_rows": row["active_rows"] or 0,
            "repaired_rows": row["repaired_rows"] or 0,
            "columns_reported": row["columns"] or 0}


# ---------------------------------------------------------------------------
# plans / patches / seams
# ---------------------------------------------------------------------------

def get_active_plan_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT id FROM plans WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
    return row["id"] if row else None


def supersede_active_plan(conn: sqlite3.Connection) -> int | None:
    pid = get_active_plan_id(conn)
    if pid is None:
        return None
    conn.execute("UPDATE plans SET status='superseded' WHERE id=?", (pid,))
    conn.execute("UPDATE patches SET status='superseded' WHERE plan_id=? AND status='pending'", (pid,))
    log_event(conn, "plan_superseded", {"plan_id": pid})
    return pid


def withdraw_active_plan(conn: sqlite3.Connection, reason: str) -> int | None:
    pid = get_active_plan_id(conn)
    ts = now_iso()
    if pid is not None:
        conn.execute("UPDATE plans SET status='withdrawn', reason=?, withdrawn_at=? WHERE id=?",
                    (reason, ts, pid))
        conn.execute("UPDATE patches SET status='withdrawn' WHERE plan_id=? AND status='pending'", (pid,))
        log_event(conn, "plan_withdrawn", {"plan_id": pid, "reason": reason})
        return pid
    return None


def insert_plan(conn: sqlite3.Connection, config: dict[str, Any], status: str = "active",
                reason: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO plans(created_at, config_json, status, reason, withdrawn_at) VALUES (?,?,?,?,?)",
        (now_iso(), json.dumps(config, ensure_ascii=False), status, reason,
         now_iso() if status == "withdrawn" else None),
    )
    return int(cur.lastrowid)


def create_plan_from_result(conn: sqlite3.Connection, config: dict[str, Any],
                            segments: list[tuple[int, int]]) -> int:
    """落盘一个可行排程：plans + patches + seams（接缝仅内部端点）。"""
    plan_id = insert_plan(conn, config, status="active")
    ts = now_iso()
    for seq, (a, b) in enumerate(segments, start=1):
        cur = conn.execute(
            """INSERT INTO patches(plan_id, seq, start_cut, end_cut, length, status, created_at)
               VALUES (?,?,?,?,?, 'pending', ?)""",
            (plan_id, seq, a, b, b - a, ts),
        )
        patch_id = int(cur.lastrowid)
        if 0 < a < config["total_columns"]:
            conn.execute(
                "INSERT INTO seams(patch_id, position, side, created_at, status) VALUES (?,?, 'left', ?, 'planned')",
                (patch_id, a, ts),
            )
        if 0 < b < config["total_columns"]:
            conn.execute(
                "INSERT INTO seams(patch_id, position, side, created_at, status) VALUES (?,?, 'right', ?, 'planned')",
                (patch_id, b, ts),
            )
    log_event(conn, "plan_created", {"plan_id": plan_id,
                                      "patches": len(segments),
                                      "total_columns": sum(b - a for a, b in segments)})
    return plan_id


def done_patches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT p.*, pl.created_at AS plan_created_at FROM patches p
           JOIN plans pl ON pl.id = p.plan_id
           WHERE p.status='done' ORDER BY p.done_at, p.id"""
    ).fetchall()
    return [dict(r) for r in rows]


def confirmed_seam_positions(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute(
        "SELECT DISTINCT position FROM seams WHERE status='confirmed' ORDER BY position"
    ).fetchall()
    return [r["position"] for r in rows]


def complete_patch(conn: sqlite3.Connection, patch_id: int) -> dict[str, Any] | None:
    """工人勾记某段接好：补段完工、接缝确认、覆盖到的 active 错孔消去。"""
    patch = conn.execute("SELECT * FROM patches WHERE id=?", (patch_id,)).fetchone()
    if patch is None:
        return None
    if patch["status"] == "done":
        return dict(patch)
    ts = now_iso()
    conn.execute("UPDATE patches SET status='done', done_at=? WHERE id=?", (ts, patch_id))
    conn.execute("UPDATE seams SET status='confirmed' WHERE patch_id=?", (patch_id,))
    cur = conn.execute(
        """UPDATE defects SET status='repaired', repaired_at=?, repaired_patch_id=?
           WHERE status='active' AND column_no > ? AND column_no <= ?""",
        (ts, patch_id, patch["start_cut"], patch["end_cut"]),
    )
    repaired = cur.rowcount
    log_event(conn, "patch_completed",
              {"patch_id": patch_id, "plan_id": patch["plan_id"],
               "range": [patch["start_cut"], patch["end_cut"]], "defects_repaired": repaired})
    # 清单内所有补段都接好 -> 方案完工。
    remaining = conn.execute(
        "SELECT COUNT(*) AS c FROM patches WHERE plan_id=? AND status='pending'",
        (patch["plan_id"],),
    ).fetchone()["c"]
    if remaining == 0:
        conn.execute("UPDATE plans SET status='completed' WHERE id=? AND status='active'",
                     (patch["plan_id"],))
        log_event(conn, "plan_completed", {"plan_id": patch["plan_id"]})
    return dict(conn.execute("SELECT * FROM patches WHERE id=?", (patch_id,)).fetchone())


# ---------------------------------------------------------------------------
# loans（纸带借出 / 归还）
# ---------------------------------------------------------------------------

def get_active_loan(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM loans WHERE status='out' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return _loan_row(conn, row)


def get_loan_by_receipt(conn: sqlite3.Connection, receipt_no: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM loans WHERE receipt_no=? LIMIT 1", (receipt_no,)).fetchone()
    return _loan_row(conn, row)


def get_loan(conn: sqlite3.Connection, loan_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM loans WHERE id=? LIMIT 1", (loan_id,)).fetchone()
    return _loan_row(conn, row)


def _loan_row(conn: sqlite3.Connection, row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["return_ok"] = None if row["return_ok"] is None else bool(row["return_ok"])
    d["return_defect_columns"] = (
        json.loads(row["return_defect_columns"]) if row["return_defect_columns"] else []
    )
    d["active_defect_count"] = conn.execute(
        "SELECT COUNT(*) AS c FROM defects WHERE status='active' AND loan_id=?", (row["id"],)
    ).fetchone()["c"]
    d["all_defect_columns"] = [
        r["column_no"] for r in conn.execute(
            "SELECT DISTINCT column_no FROM defects WHERE loan_id=? ORDER BY column_no",
            (row["id"],)).fetchall()
    ]
    return d


def _next_receipt_no(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT COUNT(*) AS c FROM loans").fetchone()
    return f"JT-{int(row['c']) + 1:04d}"


def create_loan(conn: sqlite3.Connection, borrower_name: str, borrower_contact: str,
                note: str | None) -> dict[str, Any]:
    """登记借出：借条号顺序生成，落库即视为在库纸带已交给领用人。"""
    ts = now_iso()
    receipt_no = _next_receipt_no(conn)
    cur = conn.execute(
        """INSERT INTO loans(receipt_no, borrower_name, borrower_contact, note, status, lent_at)
           VALUES (?, ?, ?, ?, 'out', ?)""",
        (receipt_no, borrower_name, borrower_contact, note, ts),
    )
    loan_id = int(cur.lastrowid)
    log_event(conn, "tape_lent",
              {"loan_id": loan_id, "receipt_no": receipt_no,
               "borrower_name": borrower_name, "borrower_contact": borrower_contact})
    out = get_loan(conn, loan_id)
    assert out is not None
    return out


def mark_loan_returned(conn: sqlite3.Connection, loan_id: int,
                       defect_columns: list[int]) -> None:
    """先收回纸带：无论后续重排成败，归还状态与在册错孔都要先落盘。"""
    ts = now_iso()
    conn.execute(
        """UPDATE loans SET status='returned', returned_at=?, return_defect_count=?,
               return_defect_columns=? WHERE id=?""",
        (ts, len(defect_columns), json.dumps(defect_columns), loan_id),
    )
    log_event(conn, "tape_returned",
              {"loan_id": loan_id, "returned_at": ts,
               "defect_count": len(defect_columns), "defect_columns": defect_columns})


def finish_loan_replan(conn: sqlite3.Connection, loan_id: int, *, ok: bool,
                       plan_id: int | None, reason: str | None,
                       error: str | None = None) -> None:
    conn.execute(
        """UPDATE loans SET return_ok=?, return_plan_id=?, return_reason=?, return_error=?
           WHERE id=?""",
        (1 if ok else 0, plan_id, reason, error, loan_id),
    )
    log_event(conn, "return_replan_recorded",
              {"loan_id": loan_id, "ok": ok, "plan_id": plan_id,
               "reason": reason, "error": error})


def list_loans(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM loans ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_loan_row(conn, r) for r in rows]


# ---------------------------------------------------------------------------
# 状态聚合
# ---------------------------------------------------------------------------

def _patch_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    seams = [dict(s) for s in conn.execute(
        "SELECT id, position, side, status FROM seams WHERE patch_id=? ORDER BY position",
        (row["id"],)).fetchall()]
    d = dict(row)
    d["seams"] = seams
    d["first_column"] = row["start_cut"] + 1
    d["last_column"] = row["end_cut"]
    return d


def get_plan_detail(conn: sqlite3.Connection, plan_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if row is None:
        return None
    patches = [_patch_dict(conn, r) for r in conn.execute(
        "SELECT * FROM patches WHERE plan_id=? ORDER BY seq", (plan_id,)).fetchall()]
    plan = dict(row)
    try:
        plan["config"] = json.loads(row["config_json"])
    except json.JSONDecodeError:
        plan["config"] = {}
    plan["patches"] = patches
    plan["seam_positions"] = sorted({s["position"] for p in patches for s in p["seams"]})
    return plan


def get_state(conn: sqlite3.Connection) -> dict[str, Any]:
    settings = get_settings(conn)
    active_id = get_active_plan_id(conn)
    active_plan = get_plan_detail(conn, active_id) if active_id is not None else None

    plans = []
    for r in conn.execute("SELECT * FROM plans ORDER BY id DESC LIMIT 30").fetchall():
        p = dict(r)
        p["config"] = json.loads(r["config_json"])
        p["patch_count"] = conn.execute(
            "SELECT COUNT(*) AS c FROM patches WHERE plan_id=?", (r["id"],)).fetchone()["c"]
        p["done_count"] = conn.execute(
            "SELECT COUNT(*) AS c FROM patches WHERE plan_id=? AND status='done'", (r["id"],)
        ).fetchone()["c"]
        plans.append(p)

    completed = [_patch_dict(conn, r) for r in conn.execute(
        """SELECT p.* FROM patches p WHERE p.status='done'
           ORDER BY p.done_at DESC, p.id DESC LIMIT 100""").fetchall()]

    defect_rows = [dict(r) for r in conn.execute(
        "SELECT column_no, status, source, created_at, repaired_at, loan_id FROM defects "
        "ORDER BY id DESC LIMIT 200").fetchall()]

    events = [dict(r) for r in conn.execute(
        "SELECT id, created_at, kind, detail_json FROM events ORDER BY id DESC LIMIT 50").fetchall()]
    for e in events:
        try:
            e["detail"] = json.loads(e["detail_json"])
        except json.JSONDecodeError:
            e["detail"] = {}

    active_loan = get_active_loan(conn)
    loans = list_loans(conn)
    return {
        "settings": settings,
        "tape_status": "out" if active_loan is not None else "in_stock",
        "active_loan": active_loan,
        "loans": loans,
        "defect_loans": active_defect_loans(conn),
        "active_defect_columns": active_defect_columns(conn),
        "defect_counts": defect_counts(conn),
        "recent_defects": defect_rows,
        "active_plan": active_plan,
        "completed_patches": completed,
        "plans": plans,
        "confirmed_seams": confirmed_seam_positions(conn),
        "done_patches_ranges": [
            {"id": p["id"], "plan_id": p["plan_id"],
             "start_cut": p["start_cut"], "end_cut": p["end_cut"],
             "first_column": p["start_cut"] + 1, "last_column": p["end_cut"],
             "length": p["length"], "done_at": p["done_at"]}
            for p in done_patches(conn)
        ],
        "events": events,
        "server_time": now_iso(),
    }


def reset_all(conn: sqlite3.Connection) -> None:
    # 子表先删：defects/seams/patches 引用 loans/plans/patches，外键才不会失败。
    for table in ("events", "seams", "defects", "patches", "plans", "loans", "settings"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute(
        "DELETE FROM sqlite_sequence WHERE name IN "
        "('loans','defects','plans','patches','seams','events')"
    )
    conn.commit()
    log_event(conn, "reset", {"note": "演示数据已清空"})
    conn.commit()
