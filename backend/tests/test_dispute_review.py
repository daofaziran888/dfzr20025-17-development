"""争议签收 / 独立复核工作流的场景测试。

按业务叙述编排：甲登记原排水安全结论 → 乙签收并核验原证据（生成原回执）→
甲补送同整改项的合格新记录（结论冲突）→ 查询原范围可先结清、补料待独立复核 →
越权经办被拒 → 原范围先结清 → 补料经归属复核后结清 → 结清后重提原签收仍得原回执。
"""

import os
import tempfile
import unittest
from unittest.mock import patch

# 必须在导入 app.store 之前把持久化指到临时目录，保证测试互不污染。
_TMP = tempfile.mkdtemp(prefix="dispute-unittest-")
os.environ.setdefault("WORKBENCH_DB", os.path.join(_TMP, "workbench.sqlite3"))

from fastapi import HTTPException  # noqa: E402

from app.dispute_feature import (  # noqa: E402
    add_supplement,
    close_scope,
    get_case,
    get_receipt,
    register_case,
    safety_dispute_view,
    sign_dispute,
    submit_review,
)
from app.services import service_for  # noqa: E402
from app.store import store  # noqa: E402


class DisputeScenarioTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"DISPUTE_DB": os.path.join(self.temp, "dispute.sqlite3")})
        )
        self.safety = service_for("safety")
        self.audit = service_for("audit")
        self.no = "ZD-排水-001"

    def _create_safety(self, *, inspector="甲", conclusion, item="整改排水沟槽并复测",
                        project="现场排水系统核查", zone="ZONE-TEST-01", date="2026-12-01"):
        entry, missing = self.safety.create_entry({
            "矿区编号": zone,
            "审查日期": date,
            "审查项目": project,
            "审查结论": conclusion,
            "整改项": item,
            "审查员": inspector,
            "完成期限": "2026-12-20",
        })
        self.assertEqual(missing, [])
        return entry

    def _audit_rows(self, dispute_no):
        return [
            row for row in store.rows("audit")
            if str(row.get("操作对象")) == dispute_no
        ]

    def test_full_narrative_lifecycle(self):
        # 1) 甲已经登记原现场结论（原排水证据：不合格）。
        original = self._create_safety(
            conclusion="原排水证据不足：排水沟槽淤积，排水能力不合格",
        )
        self.assertEqual(original["审查员"], "甲")

        # 2) 登记原争议号，锚定原安全检查与整改项。
        case = register_case({"safety_id": original["id"], "dispute_no": self.no})
        self.assertEqual(case["status"], "待签收")
        self.assertEqual(case["original_inspector"], "甲")
        self.assertEqual(case["整改项"], "整改排水沟槽并复测")

        # 原检查人不能签收自己已经登记的争议结论。
        with self.assertRaises(HTTPException) as cm:
            sign_dispute({
                "争议号": self.no, "审计员": "甲",
                "核验结论": "自己确认合格", "证据范围": ["原排水证据"],
            })
        self.assertEqual(cm.exception.status_code, 403)

        # 3) 乙签收：只提交原争议号 + 现场已核验的结论与证据范围。
        signed = sign_dispute({
            "dispute_no": self.no,
            "auditor": "乙",
            "signer_role": "独立复核审计员",
            "verified_conclusion": "乙现场核验原排水证据：沟槽淤积属实，原结论不合格",
            "evidence_scope": ["原排水证据", "排水沟槽现场实测记录"],
        })
        self.assertTrue(signed["receipt_no"].startswith("RCPT-"))
        receipt_no = signed["receipt_no"]
        self.assertEqual(signed["handler"], "乙")
        self.assertEqual(signed["status"], "复核中")
        self.assertFalse(signed["replayed"])
        self.assertEqual(
            signed["receipt"]["scope_names"],
            ["原排水证据", "排水沟槽现场实测记录"],
        )

        # 审计日志承接新增的复核签收。
        audit_rows = self._audit_rows(self.no)
        self.assertEqual(len(audit_rows), 1)
        self.assertEqual(audit_rows[0]["操作类型"], "争议签收")
        self.assertEqual(audit_rows[0]["操作人"], "乙")
        self.assertIn(receipt_no, audit_rows[0]["操作详情"])
        self.assertEqual(audit_rows[0]["结果"], "签收成功")

        # 4) 乙签收后，甲通过现有安全检查补送一张同整改项的新记录（合格）。
        supplement = self._create_safety(
            conclusion="补报排水复测材料齐全：整改后排水系统合格、运行正常",
            date="2026-12-03",
        )
        self.assertNotEqual(supplement["id"], original["id"])

        # 5) 用现有安全检查入口 / 争议视图查出同一争议的办理态势。
        view = safety_dispute_view(original["id"])
        self.assertEqual(view["dispute_no"], self.no)
        view = get_case(self.no)
        materials = {m["material_key"]: m for m in view["materials"]}
        self.assertIn("original", materials)
        self.assertIn(f"safety:{supplement['id']}", materials)
        sup = materials[f"safety:{supplement['id']}"]
        self.assertTrue(sup["conflict_with_original"])
        self.assertEqual(sup["conclusion_polarity"], "合格")
        self.assertEqual(materials["original"]["conclusion_polarity"], "不合格")
        self.assertEqual(sup["review_state"], "待独立复核")

        settlement = view["settlement"]
        self.assertTrue(settlement["can_close_original"])
        self.assertFalse(settlement["can_close_all"])
        self.assertEqual(
            [m["safety_id"] for m in settlement["pending_review"]],
            [supplement["id"]],
        )
        self.assertIn("可先结清原范围", settlement["close_condition"])
        self.assertIn("待独立复核", settlement["close_condition"])
        self.assertIn("乙", settlement["close_condition"])

        # 6) 原检查人对复核决定只读；其他审计员也不能越权经办归属案件。
        with self.assertRaises(HTTPException) as cm:
            submit_review(self.no, {"operator": "甲", "safety_id": supplement["id"],
                                   "conclusion": "甲自己复核"})
        self.assertEqual(cm.exception.status_code, 403)
        with self.assertRaises(HTTPException) as cm:
            close_scope(self.no, {"operator": "甲", "scope": "original"})
        self.assertEqual(cm.exception.status_code, 403)
        with self.assertRaises(HTTPException) as cm:
            close_scope(self.no, {"operator": "丙", "scope": "original"})
        self.assertEqual(cm.exception.status_code, 403)

        # 补料未经独立复核，不能单独结清；整体结清也必须被拦截并指明材料。
        with self.assertRaises(HTTPException) as cm:
            close_scope(self.no, {"operator": "乙", "safety_id": supplement["id"]})
        self.assertEqual(cm.exception.status_code, 409)
        with self.assertRaises(HTTPException) as cm:
            close_scope(self.no, {"operator": "乙", "scope": "all"})
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn(str(supplement["id"]), cm.exception.detail)

        # 7) 一项补送检查仅能用于它实际覆盖的整改项：异项记录不能进入本争议复核。
        other_item = self._create_safety(
            conclusion="通风设备验收合格",
            item="更换主通风机",
            project="通风系统改造",
        )
        with self.assertRaises(HTTPException) as cm:
            submit_review(self.no, {"operator": "乙", "safety_id": other_item["id"]})
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn("实际覆盖整改项", cm.exception.detail)

        # 8) 乙先结清原范围（凭签收时已核验结论），补报仍另行待复核。
        closed_orig = close_scope(self.no, {
            "operator": "乙", "scope": "original",
            "decision": "维持原现场核验结论：原排水范围不合格，先予结清",
        })
        self.assertTrue(closed_orig["ok"])
        view = get_case(self.no)
        self.assertTrue(view["settlement"]["original_scope"]["closed"])
        self.assertFalse(view["settlement"]["overall_closed"])
        self.assertEqual(view["status"], "复核中")
        sup = next(m for m in view["materials"] if m["safety_id"] == supplement["id"])
        self.assertEqual(sup["review_state"], "待独立复核")

        # 9) 复核结清后重新提交原签收：查得的必须是同一份原回执，范围不被改动。
        replay = sign_dispute({
            "dispute_no": self.no,
            "auditor": "乙",
            "verified_conclusion": "乙现场核验原排水证据：沟槽淤积属实，原结论不合格",
            "evidence_scope": ["原排水证据", "排水沟槽现场实测记录"],
        })
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["receipt_no"], receipt_no)
        self.assertEqual(replay["receipt"]["scope_names"],
                         ["原排水证据", "排水沟槽现场实测记录"])
        self.assertEqual(len(self._audit_rows(self.no)), 1)

        # 10) 乙对冲突补料完成独立复核，随后结清该补报范围，全案结案。
        reviewed = submit_review(self.no, {
            "operator": "乙", "safety_id": supplement["id"],
            "conclusion": "补报合格材料经独立现场复核属实，覆盖同一排水整改项",
            "verdict": "复核合格",
        })
        self.assertEqual(
            reviewed["case"]["materials"] and
            next(m for m in reviewed["case"]["materials"] if m["safety_id"] == supplement["id"])["review_state"],
            "已独立复核",
        )
        closed_sup = close_scope(self.no, {
            "operator": "乙", "safety_id": supplement["id"],
            "decision": "补报材料复核合格，结清该补报范围",
        })
        self.assertTrue(closed_sup["ok"])
        view = get_case(self.no)
        self.assertTrue(view["settlement"]["overall_closed"])
        self.assertEqual(view["status"], "已结清")

        # 11) 结案后再次重提原签收，仍返回原回执；回执可按回执号/争议号查得。
        replay2 = sign_dispute({
            "dispute_no": self.no, "auditor": "乙",
            "verified_conclusion": "任何改动尝试",
            "evidence_scope": ["试图替换的新范围"],
        })
        self.assertTrue(replay2["replayed"])
        self.assertEqual(replay2["receipt_no"], receipt_no)
        self.assertEqual(
            replay2["receipt"]["scope_names"],
            ["原排水证据", "排水沟槽现场实测记录"],
        )
        self.assertEqual(get_receipt(receipt_no)["receipt_no"], receipt_no)
        self.assertEqual(get_receipt(self.no)["receipt_no"], receipt_no)
        self.assertEqual(len(self._audit_rows(self.no)), 1)

        # 异项补送始终未被并入本争议材料范围。
        self.assertFalse(
            any(m["safety_id"] == other_item["id"] for m in view["materials"])
        )

    def test_sign_auto_creates_case_and_rejects_other_signer(self):
        original = self._create_safety(conclusion="边坡裂缝仍存在，不合格", item="边坡加固")
        no = "ZD-AUTO-002"
        first = sign_dispute({
            "dispute_no": no, "safety_id": original["id"], "auditor": "乙",
            "evidence_scope": ["原边坡证据"], "verified_conclusion": "裂缝属实",
        })
        self.assertFalse(first["replayed"])
        receipt_no = first["receipt_no"]

        again = sign_dispute({
            "dispute_no": no, "safety_id": original["id"], "auditor": "乙",
            "evidence_scope": ["原边坡证据"], "verified_conclusion": "裂缝属实",
        })
        self.assertTrue(again["replayed"])
        self.assertEqual(again["receipt_no"], receipt_no)

        with self.assertRaises(HTTPException) as cm:
            sign_dispute({"dispute_no": no, "auditor": "丁",
                          "evidence_scope": ["x"], "verified_conclusion": "y"})
        self.assertEqual(cm.exception.status_code, 403)

        # 结清时未给决定文案，系统按签收核验结论生成默认结清决定。
        closed = close_scope(no, {"operator": "乙", "scope": "original"})
        self.assertTrue(closed["ok"])
        self.assertIn("结清原范围", closed["decision"]["decision"])

    def test_supplement_endpoint_enforces_original_inspector(self):
        original = self._create_safety(conclusion="瓦斯抽采不达标", item="加密钻孔")
        register_case({"safety_id": original["id"], "dispute_no": "ZD-SUP-003"})
        sign_dispute({"dispute_no": "ZD-SUP-003", "auditor": "乙",
                      "evidence_scope": ["瓦斯证据"], "verified_conclusion": "不达标"})

        ok = add_supplement("ZD-SUP-003", {
            "inspector": "甲",
            "record": {
                "审查结论": "加密钻孔后抽采达标，合格",
                "整改项": "加密钻孔",
            },
        })
        self.assertTrue(ok["ok"])
        self.assertIn("case", ok)

        with self.assertRaises(HTTPException) as cm:
            add_supplement("ZD-SUP-003", {
                "inspector": "外人丙",
                "record": {"审查结论": "冒充补录", "整改项": "加密钻孔"},
            })
        self.assertEqual(cm.exception.status_code, 403)

    def test_missing_identity_and_unknown_case(self):
        with self.assertRaises(HTTPException) as cm:
            sign_dispute({"dispute_no": "ZD-NOPE", "auditor": ""})
        self.assertEqual(cm.exception.status_code, 422)

        with self.assertRaises(HTTPException) as cm:
            get_case("ZD-MISSING")
        self.assertEqual(cm.exception.status_code, 404)

        with self.assertRaises(HTTPException) as cm:
            close_scope("ZD-排水-001", {"operator": "乙", "scope": "original"})
        # 该用例的争议在另一个临时 DISPUTE_DB（setUp 每用例刷新），故不存在。
        self.assertEqual(cm.exception.status_code, 404)

    def test_app_wires_dispute_routes(self):
        from app.main import app

        # 新版 Starlette 把 include_router 表示为 _IncludedRouter，
        # 以 OpenAPI 路径表作为路由是否生效的契约。
        paths = set(app.openapi()["paths"].keys())
        for expected in (
            "/api/disputes/sign",
            "/api/dispute/sign",
            "/api/disputes/{dispute_no}",
            "/api/disputes/{dispute_no}/receipt",
            "/api/disputes/{dispute_no}/review",
            "/api/disputes/{dispute_no}/close",
            "/api/safety/{safety_id}/dispute",
            "/api/dispatch/jobs",
            "/api/intake/safety",
        ):
            self.assertIn(expected, paths, f"缺少路由 {expected}")


if __name__ == "__main__":
    unittest.main()
