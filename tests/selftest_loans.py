"""借还流程端到端自测（unittest + Flask test client，临时 SQLite 库）。

覆盖需求：
 1. 未建档/有待修错孔/已借出时禁止借出；在库无错孔可借出并发借条
 2. 借出期间锁参数、暂停清单与完工；错孔照常登记且提示领用人
 3. 归还与报错交错：已登记错孔全部进入裁接流程
 4. 重排无解照样收回，保留错孔并提示可重排；/api/replan 可恢复
 5. 重排抛异常照样收回、保留错孔
 6. 重复归还只回原回执；之后再次借出不受影响
 7. 重启（重新 create_app 指向同一 DB）后借还记录可查
 8. 历史借条的错孔保留领用人线索
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as flask_app  # noqa: E402
import optimizer as opt  # noqa: E402


def base_plan(n=30, cuts=tuple(range(0, 31, 2)), gap=2, defects="7"):
    return {"total_columns": n, "cut_positions": ",".join(map(str, cuts)),
            "min_gap": gap, "defects": defects}


class LoanWorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "tape.db")
        self.app = flask_app.create_app(self.db_path)
        self.c = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, path, payload=None):
        return self.c.post(path, data=json.dumps(payload or {}),
                           content_type="application/json")

    def state(self):
        return self.c.get("/api/state").get_json()

    def create_tape(self, **overrides):
        payload = base_plan(**overrides)
        r = self.post("/api/plan", payload)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        self.assertTrue(data["ok"], data)
        return data

    def complete_active_plan(self):
        plan = self.state()["active_plan"]
        for p in plan["patches"]:
            if p["status"] == "pending":
                r = self.post(f"/api/patches/{p['id']}/complete")
                self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

    # ------------------------------------------------------------------
    def test_01_lend_guardrails_and_receipt(self):
        # 未建档不能借
        r = self.post("/api/loans/lend", {"borrower_name": "周师傅",
                                          "borrower_contact": "内线802"})
        self.assertEqual(r.status_code, 400)

        self.create_tape()
        # 有待修错孔不能借（初排方案尚未完工，错孔在册）
        r = self.post("/api/loans/lend", {"borrower_name": "周师傅",
                                          "borrower_contact": "内线802"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("待修错孔", r.get_json()["error"])

        self.complete_active_plan()
        self.assertEqual(self.state()["active_defect_columns"], [])

        # 缺字段
        r = self.post("/api/loans/lend", {"borrower_name": "", "borrower_contact": "x"})
        self.assertEqual(r.status_code, 400)

        r = self.post("/api/loans/lend", {"borrower_name": "周师傅",
                                          "borrower_contact": "内线802",
                                          "note": "排练室试机"})
        self.assertEqual(r.status_code, 200)
        loan = r.get_json()["loan"]
        self.assertEqual(loan["receipt_no"], "JT-0001")
        self.assertEqual(loan["status"], "out")
        self.assertEqual(self.state()["tape_status"], "out")

        # 已借出不能再借
        r2 = self.post("/api/loans/lend", {"borrower_name": "别人",
                                           "borrower_contact": "x"})
        self.assertEqual(r2.status_code, 409)

    def test_02_locked_while_out(self):
        self.create_tape()
        self.complete_active_plan()
        self.post("/api/loans/lend", {"borrower_name": "周师傅",
                                      "borrower_contact": "内线802"})
        # 参数锁定
        r = self.post("/api/plan", base_plan())
        self.assertEqual(r.status_code, 409)
        # 完工确认暂停
        # 先造一个 pending 补段：通过归还重排产生；此处直接验证无 active 清单时 409 语义
        r = self.post("/api/patches/1/complete")
        self.assertEqual(r.status_code, 409)
        # 手动重排也锁住
        r = self.post("/api/replan", {})
        self.assertEqual(r.status_code, 409)

    def test_03_report_during_loan_points_to_borrower(self):
        self.create_tape()
        self.complete_active_plan()
        self.post("/api/loans/lend", {"borrower_name": "周师傅",
                                      "borrower_contact": "内线802"})
        r = self.post("/api/report", {"columns": "12,23"})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["mode"], "registered_only")
        self.assertEqual(data["inserted"], [12, 23])
        self.assertIn("周师傅", data["message"])
        self.assertIn("内线802", data["message"])
        # 不产生新清单：当前无 active 计划（原计划已完工）
        self.assertIsNone(self.state()["active_plan"])
        # 幂等：重复列不重复登记
        r2 = self.post("/api/report", {"columns": "12,24"})
        self.assertEqual(r2.get_json()["inserted"], [24])
        # 状态里能查到应联系的领用人
        contacts = self.state()["defect_loans"]
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0]["borrower_contact"], "内线802")

    def test_04_return_interleaved_with_reports_enters_cut_flow(self):
        # gap=1：既有接缝（5、10）与新补段接缝仍能错开，归还重排可成功。
        self.create_tape(gap=1)
        self.complete_active_plan()
        self.post("/api/loans/lend", {"borrower_name": "周师傅",
                                      "borrower_contact": "内线802"})
        # 借出期间陆续报错（模拟与归还交错：最后一条在“点归还”前一刻到达）
        self.post("/api/report", {"columns": "12"})
        self.post("/api/report", {"columns": "23"})

        r = self.post("/api/loans/return", {"receipt_no": "JT-0001"})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertFalse(data["duplicate"])
        self.assertTrue(data["replan"]["ok"], data)
        # 归还时点定格的错孔全部进入重排
        self.assertEqual(data["loan"]["return_defect_columns"], [12, 23])
        self.assertEqual(data["loan"]["return_defect_count"], 2)
        self.assertEqual(data["receipt"]["defect_columns"], [12, 23])
        # 新待剪清单覆盖两个错孔
        plan = self.state()["active_plan"]
        self.assertIsNotNone(plan)
        covered = set()
        for p in plan["patches"]:
            covered.update(range(p["first_column"], p["last_column"] + 1))
        self.assertIn(12, covered)
        self.assertIn(23, covered)
        self.assertEqual(self.state()["tape_status"], "in_stock")

    def test_05_infeasible_replan_still_collects_tape_and_keeps_defects(self):
        # 无解场景：借出期间报错的列落在已完工补段范围内，结构上不可覆盖。
        self.create_tape(n=20, cuts=tuple(range(0, 21, 2)), gap=2, defects="3")
        self.complete_active_plan()
        fixed = self.state()["done_patches_ranges"][0]
        self.post("/api/loans/lend", {"borrower_name": "吴老师",
                                      "borrower_contact": "wx-wu"})
        trapped_col = fixed["start_cut"] + 1  # 已补段内的列，新补段依法不得进入
        self.post("/api/report", {"columns": str(trapped_col)})
        r = self.post("/api/loans/return", {"receipt_no": "JT-0001"})
        data = r.get_json()
        # 纸带照样收回
        self.assertEqual(data["loan"]["status"], "returned")
        self.assertEqual(self.state()["tape_status"], "in_stock")
        # 重排失败、清单撤回、错孔保留、提示可重排
        self.assertFalse(data["replan"]["ok"])
        self.assertTrue(data["replannable"])
        self.assertEqual(data["receipt"]["replan_status"], "failed")
        self.assertEqual(self.state()["active_defect_columns"], [trapped_col])
        self.assertIsNone(self.state()["active_plan"])
        # 重试入口可用：返回的是结构化失败而不是崩溃，错孔仍保留
        r2 = self.post("/api/replan", {})
        self.assertEqual(r2.status_code, 200)
        self.assertFalse(r2.get_json()["ok"])
        self.assertIn("已完成补段", r2.get_json()["reason"])
        self.assertEqual(self.state()["active_defect_columns"], [trapped_col])

    def test_06_replan_exception_still_collects_and_keeps_defects(self):
        # gap=1 且错孔 12 落在已补段 [5,10] 之外：异常排除后重排可以恢复。
        self.create_tape(gap=1)
        self.complete_active_plan()
        self.post("/api/loans/lend", {"borrower_name": "郑团长",
                                      "borrower_contact": "tel-110"})
        self.post("/api/report", {"columns": "12"})
        # 错孔保留、可重排
        self.assertEqual(self.state()["active_defect_columns"], [12])

        import app as appmod
        original = appmod.run_planning

        def boom(*_a, **_kw):
            raise RuntimeError("模拟重排服务崩溃")

        appmod.run_planning = boom
        try:
            r = self.post("/api/loans/return", {"receipt_no": "JT-0001"})
        finally:
            appmod.run_planning = original
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["loan"]["status"], "returned")
        self.assertFalse(data["replan"]["ok"])
        self.assertIn("崩溃", data["replan"]["reason"])
        # 错孔保留、可重排
        self.assertEqual(self.state()["active_defect_columns"], [12])
        r2 = self.post("/api/replan", {})
        self.assertTrue(r2.get_json()["ok"], r2.get_json())
        self.assertIsNotNone(self.state()["active_plan"])

    def test_07_duplicate_return_returns_same_receipt_then_relend(self):
        self.create_tape(gap=1)
        self.complete_active_plan()
        self.post("/api/loans/lend", {"borrower_name": "周师傅",
                                      "borrower_contact": "内线802"})
        self.post("/api/report", {"columns": "12"})
        first = self.post("/api/loans/return", {"receipt_no": "JT-0001"}).get_json()
        first_plan_id = first["loan"]["return_plan_id"]

        # 把重排产生的清单完工，让纸带再次满足可借条件
        self.complete_active_plan()
        dup = self.post("/api/loans/return", {"receipt_no": "JT-0001"}).get_json()
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["receipt"]["plan_id"], first_plan_id)
        self.assertEqual(dup["loan"]["returned_at"], first["loan"]["returned_at"])
        self.assertEqual(dup["loan"]["return_defect_columns"], [12])

        # 再次借出走新借条，互不影响
        r = self.post("/api/loans/lend", {"borrower_name": "冯鼓手",
                                          "borrower_contact": "wx-feng"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["loan"]["receipt_no"], "JT-0002")
        self.post("/api/report", {"columns": "17"})
        second = self.post("/api/loans/return", {"receipt_no": "JT-0002"}).get_json()
        self.assertFalse(second["duplicate"])
        self.assertEqual(second["loan"]["return_defect_columns"], [17])

        # 对旧借条再查，仍是原回执
        old = self.c.get("/api/loans/JT-0001").get_json()
        self.assertEqual(old["receipt"]["plan_id"], first_plan_id)
        self.assertEqual(old["loan"]["status"], "returned")

    def test_08_persistence_after_restart(self):
        self.create_tape(gap=1)
        self.complete_active_plan()
        self.post("/api/loans/lend", {"borrower_name": "周师傅",
                                      "borrower_contact": "内线802"})
        self.post("/api/report", {"columns": "12,19"})
        self.post("/api/loans/return", {"receipt_no": "JT-0001"})

        # 模拟重启：重新建 app 指向同一个 DB 文件
        app2 = flask_app.create_app(self.db_path)
        c2 = app2.test_client()
        st = c2.get("/api/state").get_json()
        self.assertEqual(len(st["loans"]), 1)
        loan = st["loans"][0]
        self.assertEqual(loan["receipt_no"], "JT-0001")
        self.assertEqual(loan["status"], "returned")
        self.assertEqual(loan["return_defect_columns"], [12, 19])
        got = c2.get("/api/loans/JT-0001").get_json()
        self.assertEqual(got["receipt"]["defect_columns"], [12, 19])
        # 错孔仍关联着借条，可追溯领用人
        self.assertTrue(all(d["loan_id"] == loan["id"]
                            for d in st["recent_defects"] if d["column_no"] in (12, 19)))
        # 重启后在库可再借，借条号继续递增
        self.complete_active_plan_with(c2)
        r = c2.post("/api/loans/lend", data=json.dumps(
            {"borrower_name": "新领用人", "borrower_contact": "c"}),
            content_type="application/json")
        self.assertEqual(r.get_json()["loan"]["receipt_no"], "JT-0002")

    def complete_active_plan_with(self, client):
        st = client.get("/api/state").get_json()
        plan = st["active_plan"]
        for p in plan["patches"]:
            if p["status"] == "pending":
                rr = client.post(f"/api/patches/{p['id']}/complete",
                                 data=json.dumps({}), content_type="application/json")
                self.assertEqual(rr.status_code, 200, rr.get_data(as_text=True))

    def test_09_unknown_receipt_and_reset(self):
        r = self.post("/api/loans/return", {"receipt_no": "JT-9999"})
        self.assertEqual(r.status_code, 404)
        r = self.c.get("/api/loans/nope")
        self.assertEqual(r.status_code, 404)
        self.create_tape()
        self.complete_active_plan()
        self.post("/api/loans/lend", {"borrower_name": "a", "borrower_contact": "b"})
        self.post("/api/reset", {})
        st = self.state()
        self.assertEqual(st["loans"], [])
        self.assertIsNone(st["active_loan"])
        # 重置后借条号重新从 JT-0001 起
        self.create_tape()
        self.complete_active_plan()
        r = self.post("/api/loans/lend", {"borrower_name": "a", "borrower_contact": "b"})
        self.assertEqual(r.get_json()["loan"]["receipt_no"], "JT-0001")


if __name__ == "__main__":
    unittest.main(verbosity=2)
