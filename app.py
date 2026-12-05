"""手摇纸带琴裁接工坊 —— Flask 应用。

页面：GET /            单页裁接工作台（templates/index.html + static/）
接口：
  GET  /healthz                  健康检查
  GET  /api/state                 全量工作台状态（参数/错孔/清单/完工记录/历史）
  POST /api/plan                  提交总列数、可下刀位置、错孔列、接缝最小间距并排版
  POST /api/report                追加报错孔列，按已存参数对“补后重排”
  POST /api/patches/<id>/complete 工人勾记某补段接好（消去该段错孔）
  POST /api/reset                 清空全部演示数据
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from flask import Flask, g, jsonify, render_template, request

import database as db
import optimizer as opt

DEFAULT_DB = os.environ.get(
    "TAPE_DB", str(Path(__file__).resolve().parent / "data" / "tape.db")
)
MAX_COLUMNS = 500


def _as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "是", "开"}


def _payload() -> dict[str, Any]:
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    return request.form.to_dict()


def _config_from_payload(p: dict[str, Any]) -> dict[str, Any]:
    """从 /api/plan 载荷校验并归一化纸带配置；非法输入抛 ValueError。"""
    if p.get("total_columns") is None and p.get("n") is None:
        raise ValueError("请填写总列数（最多 500 列）")
    n_raw = p.get("total_columns", p.get("n"))
    try:
        n = int(str(n_raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"总列数必须是整数，收到 {n_raw!r}") from exc
    if not 1 <= n <= MAX_COLUMNS:
        raise ValueError(f"总列数必须在 1..{MAX_COLUMNS} 之间，收到 {n}")

    cuts = opt.parse_int_list(
        p.get("cut_positions", p.get("cuts", "")), lo=0, hi=n, what="可下刀的列间位置"
    )
    cuts = sorted(set(cuts))

    gap_raw = p.get("min_gap", p.get("gap", 0))
    try:
        gap = int(str(gap_raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"接缝最小间距必须是整数，收到 {gap_raw!r}") from exc
    if not 0 <= gap <= n:
        raise ValueError(f"接缝最小间距必须在 0..{n} 列之间，收到 {gap}")

    include_edges = _as_bool(p.get("include_edges"), True)
    cut_set = opt.build_cut_set(n, cuts, include_edges=include_edges)
    return {
        "total_columns": n,
        "cut_positions": cuts,
        "include_edges": include_edges,
        "min_gap": gap,
        "cut_set": cut_set,
    }


def _config_from_settings(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "total_columns": s["total_columns"],
        "cut_positions": s["cut_positions"],
        "include_edges": s["include_edges"],
        "min_gap": s["min_gap"],
        "cut_set": opt.build_cut_set(
            s["total_columns"], s["cut_positions"], include_edges=s["include_edges"]
        ),
    }


def _config_snapshot(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "total_columns": cfg["total_columns"],
        "cut_positions": cfg["cut_positions"],
        "include_edges": cfg["include_edges"],
        "min_gap": cfg["min_gap"],
    }


def run_planning(conn, cfg: dict[str, Any], new_defects: list[int] | None = None,
                 defect_source: str = "form") -> dict[str, Any]:
    """落参数 -> 登记错孔 -> 汇总已补段/旧接缝 -> 求解 -> 落方案或撤清单。"""
    db.save_settings(conn, cfg["total_columns"], cfg["cut_positions"],
                     cfg["min_gap"], cfg["include_edges"])

    if new_defects is not None:
        db.add_defect_reports(conn, new_defects, defect_source)

    active = db.active_defect_columns(conn)
    done = db.done_patches(conn)
    fixed = [(p["start_cut"], p["end_cut"]) for p in done]
    old_seams = db.confirmed_seam_positions(conn)

    result = opt.solve(
        n=cfg["total_columns"],
        cuts=cfg["cut_set"],
        defects=active,
        min_gap=cfg["min_gap"],
        fixed_patches=fixed,
        old_seams=old_seams,
    )

    if result.ok:
        superseded = db.supersede_active_plan(conn)
        plan_id = db.create_plan_from_result(conn, _config_snapshot(cfg), result.segments)
        conn.commit()
        return {
            "ok": True,
            "plan_id": plan_id,
            "superseded_plan_id": superseded,
            "result": result.to_dict(),
            "active_defects": active,
            "fixed_patches": fixed,
            "old_seams": old_seams,
        }

    # 补不齐：撤下当前待剪清单（若有），说明原因；没有在途清单则留一条撤回记录。
    withdrawn_id = db.withdraw_active_plan(conn, result.reason or "无法排程")
    if withdrawn_id is None:
        withdrawn_id = db.insert_plan(
            conn, _config_snapshot(cfg), status="withdrawn", reason=result.reason
        )
    db.log_event(conn, "planning_failed",
                 {"plan_id": withdrawn_id, "reason": result.reason,
                  "minimal_gap_needed": result.minimal_gap_needed})
    conn.commit()
    return {
        "ok": False,
        "reason": result.reason,
        "minimal_gap_needed": result.minimal_gap_needed,
        "withdrawn_plan_id": withdrawn_id,
        "active_defects": active,
        "fixed_patches": fixed,
        "old_seams": old_seams,
    }


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or DEFAULT_DB
    db.init_db(app.config["DB_PATH"])

    def get_conn() -> sqlite3.Connection:  # type: ignore[name-defined]
        if "conn" not in g:
            g.conn = db.connect(app.config["DB_PATH"])
        return g.conn

    @app.teardown_appcontext
    def _close_conn(_exc: Any) -> None:
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "service": "paper-tape-cut-splice", "max_columns": MAX_COLUMNS})

    @app.get("/api/state")
    def api_state():
        return jsonify(db.get_state(get_conn()))

    @app.post("/api/plan")
    def api_plan():
        p = _payload()
        try:
            cfg = _config_from_payload(p)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        new_defects = None
        if p.get("defects", p.get("wrong_columns")) is not None:
            try:
                new_defects = opt.parse_int_list(
                    p.get("defects", p.get("wrong_columns", "")),
                    lo=1, hi=cfg["total_columns"], what="错孔列",
                )
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400

        try:
            outcome = run_planning(get_conn(), cfg, new_defects=new_defects,
                                   defect_source="initial" if not db.get_settings(get_conn())
                                   else "form")
        except Exception as exc:  # 兜底：任何意外都返回 JSON 而不是 HTML 500
            return jsonify({"ok": False, "error": f"排程服务异常：{exc}"}), 500
        return jsonify(outcome), 200 if outcome["ok"] else 200

    @app.post("/api/report")
    def api_report():
        p = _payload()
        conn = get_conn()
        settings = db.get_settings(conn)
        if settings is None:
            return jsonify({"ok": False,
                            "error": "尚未建立纸带参数，请先在上方表单填写并生成初排方案。"}), 400
        try:
            columns = opt.parse_int_list(
                p.get("columns", p.get("defects", "")),
                lo=1, hi=settings["total_columns"], what="新报错孔列",
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if not columns:
            return jsonify({"ok": False, "error": "请至少填写一个错孔列。"}), 400
        cfg = _config_from_settings(settings)
        try:
            outcome = run_planning(conn, cfg, new_defects=columns, defect_source="report")
        except Exception as exc:
            return jsonify({"ok": False, "error": f"重排服务异常：{exc}"}), 500
        return jsonify(outcome)

    @app.post("/api/patches/<int:patch_id>/complete")
    def api_complete_patch(patch_id: int):
        conn = get_conn()
        patch = db.complete_patch(conn, patch_id)
        if patch is None:
            return jsonify({"ok": False, "error": f"补段 #{patch_id} 不存在。"}), 404
        conn.commit()
        return jsonify({"ok": True, "patch": patch, "state": db.get_state(conn)})

    @app.post("/api/reset")
    def api_reset():
        conn = get_conn()
        db.reset_all(conn)
        return jsonify({"ok": True, "state": db.get_state(conn)})

    return app


# gunicorn / docker 入口：app:app
app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False)
