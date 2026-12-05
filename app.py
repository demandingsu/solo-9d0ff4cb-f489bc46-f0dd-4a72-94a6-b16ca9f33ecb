"""手摇纸带琴裁接工坊 —— Flask 应用。

页面：GET /            单页裁接工作台（templates/index.html + static/）
接口：
  GET  /healthz                  健康检查
  GET  /api/state                 全量工作台状态（参数/错孔/清单/完工记录/借还/历史）
  POST /api/plan                  提交总列数、可下刀位置、错孔列、接缝最小间距并排版
  POST /api/report                追加报错孔列；在库则“补后重排”，借出则只登记不重排
  POST /api/patches/<id>/complete 工人勾记某补段接好（消去该段错孔）
  POST /api/loans/lend            借出纸带（在库且无待修错孔才允许，发借条）
  POST /api/loans/return          凭借条号归还，按原规则重排（无解/出错照样收回）
  POST /api/replan                对在册错孔手动重排（重排失败提示后可再试）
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


def _lending_lock_error(conn) -> dict[str, Any] | None:
    """纸带借出期间锁住参数、暂停发清单与完工确认。"""
    loan = db.get_active_loan(conn)
    if loan is None:
        return None
    return {
        "ok": False,
        "error": (f"纸带已借出（借条号 {loan['receipt_no']}，领用人 {loan['borrower_name']}），"
                  "期间参数锁定、不发待剪清单、不能确认完工；请先凭借条号归还。"),
        "receipt_no": loan["receipt_no"],
    }


def _clean_text(value: Any, field: str, max_len: int = 50) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"请填写{field}。")
    if len(text) > max_len:
        raise ValueError(f"{field}长度不能超过 {max_len} 个字符。")
    return text


def _return_receipt(loan: dict[str, Any]) -> dict[str, Any]:
    """构造（或复刻）归还回执；重复归还时字段保持不变。"""
    if loan["status"] != "returned":
        return {"receipt_no": loan["receipt_no"], "status": "out"}
    if loan["return_ok"]:
        replan_status = "ok"
        note = "已按原规则重排，新待剪清单已下发。"
    else:
        replan_status = "failed"
        note = "重排无解或出错：纸带已收回，错孔全部保留，可调整参数后点击“重新排版”。"
    return {
        "receipt_no": loan["receipt_no"],
        "borrower_name": loan["borrower_name"],
        "borrower_contact": loan["borrower_contact"],
        "lent_at": loan["lent_at"],
        "returned_at": loan["returned_at"],
        "replan_status": replan_status,
        "replan_reason": loan["return_reason"],
        "replan_error": loan["return_error"],
        "plan_id": loan["return_plan_id"],
        "defect_count": loan["return_defect_count"],
        "defect_columns": loan["return_defect_columns"],
        "note": note,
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
        conn = get_conn()
        locked = _lending_lock_error(conn)
        if locked is not None:
            return jsonify(locked), 409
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

        loan = db.get_active_loan(conn)
        if loan is not None:
            # 借出期间照收错孔报告，但不重排、不动清单；错孔关联到当前借条。
            inserted = db.add_defect_reports(conn, columns, "report", loan_id=loan["id"])
            conn.commit()
            return jsonify({
                "ok": True,
                "mode": "registered_only",
                "inserted": inserted,
                "message": (f"错孔已登记（新增列：{inserted or '无，列号已在册'}）。"
                            f"纸带仍由 {loan['borrower_name']} 借走，"
                            f"请联系 {loan['borrower_contact']}；归还后再统一重排。"),
                "receipt_no": loan["receipt_no"],
                "borrower_name": loan["borrower_name"],
                "borrower_contact": loan["borrower_contact"],
                "active_defect_columns": db.active_defect_columns(conn),
                "state": db.get_state(conn),
            })

        cfg = _config_from_settings(settings)
        try:
            outcome = run_planning(conn, cfg, new_defects=columns, defect_source="report")
        except Exception as exc:
            return jsonify({"ok": False, "error": f"重排服务异常：{exc}"}), 500
        outcome["mode"] = "replanned"
        return jsonify(outcome)

    @app.post("/api/loans/lend")
    def api_lend():
        p = _payload()
        conn = get_conn()
        if db.get_settings(conn) is None:
            return jsonify({"ok": False,
                            "error": "纸带尚未建档：请先填写纸带参数并生成初排方案，再办理借出。"}), 400
        active_loan = db.get_active_loan(conn)
        if active_loan is not None:
            return jsonify({
                "ok": False,
                "error": (f"纸带已被 {active_loan['borrower_name']} 借走"
                          f"（借条号 {active_loan['receipt_no']}），未归还前不能再次借出。"),
                "active_loan": active_loan,
            }), 409
        active_defects = db.active_defect_columns(conn)
        if active_defects:
            return jsonify({
                "ok": False,
                "error": (f"纸带存在 {len(active_defects)} 个待修错孔（列 "
                          f"{'、'.join(map(str, active_defects))}），须处理完毕才能借出。"),
                "active_defect_columns": active_defects,
            }), 409
        try:
            name = _clean_text(p.get("borrower_name"), "领用人姓名")
            contact = _clean_text(p.get("borrower_contact"), "联系方式")
            note = str(p.get("note", "") or "").strip() or None
            if note and len(note) > 200:
                raise ValueError("备注长度不能超过 200 个字符。")
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        loan = db.create_loan(conn, name, contact, note)
        conn.commit()
        return jsonify({"ok": True, "loan": loan, "state": db.get_state(conn)})

    @app.post("/api/loans/return")
    def api_return():
        p = _payload()
        conn = get_conn()
        receipt_no = str(p.get("receipt_no", p.get("receipt", "")) or "").strip()
        if not receipt_no:
            return jsonify({"ok": False, "error": "请填写借条号。"}), 400
        loan = db.get_loan_by_receipt(conn, receipt_no)
        if loan is None:
            return jsonify({"ok": False, "error": f"借条号 {receipt_no} 不存在。"}), 404
        if loan["status"] == "returned":
            # 重复归还：原样返回原回执，不触发任何重排或新登记。
            return jsonify({
                "ok": True,
                "duplicate": True,
                "message": f"借条 {receipt_no} 已归还过，以下为原回执，未重复处理。",
                "loan": loan,
                "receipt": _return_receipt(loan),
                "state": db.get_state(conn),
            })

        # 1) 先收回纸带并定格在册错孔（归还与报错交错时，已登记的错孔全部带入）。
        defect_columns = db.active_defect_columns(conn)
        db.mark_loan_returned(conn, loan["id"], defect_columns)
        conn.commit()

        # 2) 按原规则重排；无解或异常都不影响收回结果，错孔原样保留。
        settings = db.get_settings(conn)
        cfg = _config_from_settings(settings) if settings else None
        outcome: dict[str, Any]
        if cfg is None:
            outcome = {"ok": False, "reason": "纸带参数缺失，无法重排。"}
            db.finish_loan_replan(conn, loan["id"], ok=False, plan_id=None,
                                  reason=outcome["reason"])
            conn.commit()
        else:
            try:
                outcome = run_planning(conn, cfg, new_defects=None,
                                       defect_source="return")
            except Exception as exc:
                # run_planning 内部已写未提交的数据先回滚，绝不波及上面已提交的收回记录。
                conn.rollback()
                db.finish_loan_replan(conn, loan["id"], ok=False, plan_id=None,
                                      reason="重排服务异常", error=str(exc))
                conn.commit()
                outcome = {"ok": False, "reason": f"重排服务异常：{exc}"}
            else:
                plan_id = outcome.get("plan_id") or outcome.get("withdrawn_plan_id")
                db.finish_loan_replan(
                    conn, loan["id"], ok=bool(outcome["ok"]), plan_id=plan_id,
                    reason=None if outcome["ok"] else outcome.get("reason"))
                conn.commit()

        loan_after = db.get_loan(conn, loan["id"])
        return jsonify({
            "ok": True,
            "duplicate": False,
            "loan": loan_after,
            "replan": outcome,
            "replannable": not outcome.get("ok", False),
            "receipt": _return_receipt(loan_after),
            "state": db.get_state(conn),
        })

    @app.post("/api/replan")
    def api_replan():
        conn = get_conn()
        locked = _lending_lock_error(conn)
        if locked is not None:
            return jsonify(locked), 409
        settings = db.get_settings(conn)
        if settings is None:
            return jsonify({"ok": False, "error": "尚未建立纸带参数，无法重排。"}), 400
        cfg = _config_from_settings(settings)
        try:
            outcome = run_planning(conn, cfg, new_defects=None, defect_source="manual_replan")
        except Exception as exc:
            return jsonify({"ok": False, "error": f"重排服务异常：{exc}"}), 500
        return jsonify(outcome)

    @app.post("/api/patches/<int:patch_id>/complete")
    def api_complete_patch(patch_id: int):
        conn = get_conn()
        locked = _lending_lock_error(conn)
        if locked is not None:
            return jsonify(locked), 409
        patch = db.complete_patch(conn, patch_id)
        if patch is None:
            return jsonify({"ok": False, "error": f"补段 #{patch_id} 不存在。"}), 404
        conn.commit()
        return jsonify({"ok": True, "patch": patch, "state": db.get_state(conn)})

    @app.get("/api/loans/<receipt_no>")
    def api_get_loan(receipt_no: str):
        conn = get_conn()
        loan = db.get_loan_by_receipt(conn, receipt_no.strip())
        if loan is None:
            return jsonify({"ok": False, "error": f"借条号 {receipt_no} 不存在。"}), 404
        body = {"ok": True, "loan": loan}
        if loan["status"] == "returned":
            body["receipt"] = _return_receipt(loan)
        return jsonify(body)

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
