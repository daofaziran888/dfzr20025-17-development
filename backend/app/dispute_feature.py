"""争议签收与独立复核工作流。

现场安全检查（``safety`` 模块）仍是后续提交结论的办理入口；本模块在其之上提供：

* 争议案（``dispute``）：以原安全检查记录与整改项为锚，记录原检查人（甲）；
* 争议签收（``sign``）：独立复核审计员（乙）签收有争议的检查，留下一份
  「独立复核凭据 / 原回执」，凭据同时确定后续复查的归属办理人（签收审计员）；
* 审计日志承接：每一次**新增**签收都向 ``audit`` 模块写入一条「争议签收」日志，
  重复提交原签收只返回原回执，不重复落日志、不改动已核对的证据范围；
* 补送检查记录：原检查人可继续通过现有安全检查登记新记录；系统按
  「同一矿区 + 同一整改项」把补送记录关联到争议，并识别新旧结论冲突；
  一项补送检查只能用于它实际覆盖的整改项；
* 独立复核与结清：只有凭据归属复核人可以提交复核决定、结清范围；原检查人对
  复核决定只读（403）。原范围可凭签收时已核验结论先结清；冲突的补报材料须
  经归属复核人独立复核后才能结清；全部在范围材料结清后争议案才结案。

持久化采用独立 sqlite（与 ``dispatch_feature`` 同一风格），路径由
``DISPUTE_DB`` 覆盖，默认落在 ``backend/runtime/dispute_review.sqlite3``。
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.store import store

router = APIRouter(tags=["争议签收与独立复核"])

# ---------------------------------------------------------------------------
# 领域常量与词表
# ---------------------------------------------------------------------------

DISPUTE_STATUS_PENDING = "待签收"
DISPUTE_STATUS_REVIEWING = "复核中"
DISPUTE_STATUS_CLOSED = "已结清"

STATE_ORIGINAL_VERIFIED = "已现场核验"
STATE_PENDING_REVIEW = "待独立复核"
STATE_REVIEWED = "已独立复核"
STATE_CLOSED = "已结清"

ORIGINAL_KEY = "original"

#: 身份类字段的各种可能命名（中文业务键 / 英文键 / 常见别名）。
OPERATOR_KEYS = (
    "operator", "actor", "handler", "reviewer", "auditor", "signer", "decider",
    "经办人", "办理人", "提交人", "操作人",
    "复核人", "审计员", "签收人", "签收审计员", "独立复核人", "复核经办人",
)
SIGNER_KEYS = (
    "auditor", "reviewer", "signer", "operator", "actor",
    "审计员", "复核人", "签收人", "签收审计员", "独立复核人", "操作人", "经办人", "办理人",
)
INSPECTOR_KEYS = (
    "inspector", "checker", "examiner", "recorder",
    "审查员", "检查人", "原检查人", "登记人", "记录员", "记录人",
)
DISPUTE_NO_KEYS = (
    "dispute_no", "disputeId", "dispute_id", "case_no", "case_id", "reference",
    "争议号", "争议编号", "争议案号", "案件编号", "争议编号",
)
SAFETY_ID_KEYS = (
    "safety_id", "safetyId", "safety_entry_id", "inspection_id", "inspectionId",
    "check_id", "record_id", "entry_id",
    "安全检查ID", "安全检查记录ID", "检查记录ID", "原检查ID", "安全审查ID", "安全检查编号",
)
CONCLUSION_KEYS = (
    "verified_conclusion", "review_conclusion", "conclusion", "decision_conclusion",
    "verified_result",
    "核验结论", "复核结论", "已核验结论", "签收结论", "现场核验结论",
    "审查结论", "检查结论", "结论",
)
SCOPE_KEYS = (
    "evidence_scope", "verified_evidence", "evidence", "scope", "checked_scope",
    "evidence_items", "materials",
    "核验范围", "证据范围", "已核验证据", "现场核验证据", "核验证据",
    "已核对材料范围", "证据清单", "核验材料",
)
TARGET_KEYS = (
    "scope", "scope_key", "target", "material", "material_key", "safety_id",
    "record_id", "target_scope",
    "范围", "结清范围", "复核范围", "材料", "目标材料", "检查记录", "记录ID",
)
DECISION_KEYS = (
    "decision", "decision_text", "settlement", "review_decision", "remark",
    "复核决定", "结清结论", "处理决定", "决定", "意见", "备注",
)
VERDICT_KEYS = (
    "verdict", "result", "review_result", "outcome",
    "复核结果", "核验结果", "认定", "认定结论", "处理结果", "结论判定",
)

POSITIVE_MARKERS = (
    "合格", "达标", "符合要求", "符合", "运行正常", "正常", "通过", "完好",
    "无隐患", "已整改", "整改完成", "满足要求", "无异常", "验收通过",
)
NEGATIVE_STRONG_MARKERS = (
    "不合格", "不符合", "不达标", "未达标", "验收不通过", "不予通过", "未通过",
)
NEGATIVE_MARKERS = (
    "裂缝", "裂隙", "渗漏", "漏水", "积水", "超标", "超限", "偏低", "缺陷",
    "隐患", "违章", "违规", "事故", "破损", "变形", "腐蚀", "缺失", "缺少",
    "未整改", "待整改", "异常", "有问题", "不完整",
)
NEGATION_PREFIXES = ("无", "未", "没有", "未见", "未发现", "无明显")


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------

def _norm(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value).strip()


def _same(a: Any, b: Any) -> bool:
    na, nb = _norm(a), _norm(b)
    return bool(na) and bool(nb) and na.casefold() == nb.casefold()


def _pick(data: Any, *keys: str, default: Any = None) -> Any:
    """按候选键取值；先精确匹配，再做大小写不敏感匹配。"""
    if not isinstance(data, dict):
        return default
    for key in keys:
        if key in data and data[key] is not None and _norm(data[key]) != "":
            return data[key]
    lowered = {str(k).strip().casefold(): v for k, v in data.items()}
    for key in keys:
        value = lowered.get(str(key).strip().casefold())
        if value is not None and _norm(value) != "":
            return value
    return default


def _unwrap(payload: Any) -> dict[str, Any]:
    """兼容裸业务体与通用资源接口的 ``{values: {...}}`` 信封。"""
    if not isinstance(payload, dict):
        return {}
    merged: dict[str, Any] = {}
    for envelope in ("values", "data", "payload", "body"):
        inner = payload.get(envelope)
        if isinstance(inner, dict):
            merged.update(inner)
    merged.update(payload)
    return merged


def _as_id(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    match = re.search(r"\d+", str(value))
    return int(match.group()) if match else None


def _resolve_safety_row(data: dict[str, Any]) -> dict[str, Any] | None:
    """按安全检查ID解析原记录；未给ID时按 矿区编号+审查项目(+日期) 业务键兜底。"""
    safety_id = _as_id(_pick(data, *SAFETY_ID_KEYS))
    if safety_id is not None:
        row = store.find("safety", safety_id)
        if row is not None:
            return row
    zone = _pick(data, "矿区编号", "zone_no", "mine_code", "zone")
    project = _pick(data, "审查项目", "inspect_project", "project", "check_item")
    date = _pick(data, "审查日期", "inspect_date", "date")
    if zone or project:
        candidates = [
            row for row in store.rows("safety")
            if (not zone or _same(row.get("矿区编号"), zone))
            and (not project or _same(row.get("审查项目"), project))
            and (not date or _same(row.get("审查日期"), date))
        ]
        if candidates:
            return sorted(candidates, key=lambda r: int(r.get("id", 0)))[-1]
    return None


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_dispute_no() -> str:
    return f"ZD-{datetime.now():%Y%m%d}-{uuid4().hex[:8].upper()}"


def _new_receipt_no() -> str:
    return f"RCPT-{datetime.now():%Y%m%d}-{uuid4().hex[:8].upper()}"


def conclusion_polarity(text: Any) -> str:
    """把检查结论归为 合格 / 不合格 / 未知，用于新旧证据冲突判定。"""
    t = _norm(text)
    if not t:
        return "未知"
    for marker in NEGATIVE_STRONG_MARKERS:
        if marker in t:
            return "不合格"
    for marker in NEGATIVE_MARKERS:
        start = 0
        while True:
            idx = t.find(marker, start)
            if idx < 0:
                break
            prefix = t[max(0, idx - 3):idx]
            if not any(neg in prefix for neg in NEGATION_PREFIXES):
                return "不合格"
            start = idx + len(marker)
    for marker in POSITIVE_MARKERS:
        if marker in t:
            return "合格"
    return "未知"


def _parse_scope(value: Any) -> list[dict[str, Any]]:
    """把签收时核验的证据范围规整为 ``[{"name": ...}, ...]``。"""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        parts = [p.strip() for p in re.split(r"[，,；;\n、]+", value) if p.strip()]
        return [{"name": part} for part in parts]
    if isinstance(value, (list, tuple)):
        items: list[dict[str, Any]] = []
        for raw in value:
            if isinstance(raw, dict):
                item = dict(raw)
                name = _pick(
                    raw, "name", "证据名称", "范围名称", "项目", "evidence",
                    "item", "title", "材料名称",
                )
                item["name"] = _norm(name) or _norm(raw)
                items.append(item)
            else:
                items.append({"name": _norm(raw)})
        return [item for item in items if item.get("name")]
    if isinstance(value, dict):
        item = dict(value)
        item["name"] = _norm(_pick(value, "name", "证据名称", "范围", "item")) or _norm(value)
        return [item]
    return [{"name": _norm(value)}]


def _scope_names(scope: list[dict[str, Any]]) -> list[str]:
    return [str(item.get("name") or "") for item in scope if item.get("name")]


def _scope_digest(scope: list[dict[str, Any]]) -> str:
    encoded = json.dumps(scope, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _item_matches(safety_row: dict[str, Any], case: sqlite3.Row | dict[str, Any]) -> bool:
    """补送检查记录实际覆盖的整改项是否与争议锚定的整改项一致。"""
    case_item = _norm(case["rectification_item"] if not isinstance(case, dict) else case.get("rectification_item"))
    zone = _norm(case["zone_no"] if not isinstance(case, dict) else case.get("zone_no"))
    record_item = _norm(safety_row.get("整改项"))
    record_zone = _norm(safety_row.get("矿区编号"))
    if not case_item or case_item in {"无", "—", "-", "/", "待确认"}:
        # 争议未锚定具体整改项时，不按整改项限制（仍要求同矿区）。
        return not zone or _same(record_zone, zone)
    if record_item != case_item:
        return False
    return not zone or _same(record_zone, zone)


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS disputes (
    dispute_no TEXT PRIMARY KEY,
    safety_id INTEGER,
    safety_ref TEXT NOT NULL DEFAULT '',
    zone_no TEXT NOT NULL DEFAULT '',
    inspect_project TEXT NOT NULL DEFAULT '',
    rectification_item TEXT NOT NULL DEFAULT '',
    original_inspector TEXT NOT NULL DEFAULT '',
    original_conclusion TEXT NOT NULL DEFAULT '',
    original_evidence TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '待签收',
    handler TEXT NOT NULL DEFAULT '',
    receipt_no TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    created_text TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0,
    updated_text TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS receipts (
    receipt_no TEXT PRIMARY KEY,
    dispute_no TEXT NOT NULL UNIQUE,
    signer TEXT NOT NULL,
    signer_role TEXT NOT NULL DEFAULT '独立复核审计员',
    verified_conclusion TEXT NOT NULL DEFAULT '',
    evidence_scope TEXT NOT NULL DEFAULT '[]',
    scope_digest TEXT NOT NULL DEFAULT '',
    signed_at REAL NOT NULL DEFAULT 0,
    signed_text TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS review_materials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dispute_no TEXT NOT NULL,
    material_key TEXT NOT NULL,
    safety_id INTEGER,
    material_kind TEXT NOT NULL DEFAULT 'supplement',
    covered_item TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT '',
    conclusion TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '待独立复核',
    created_at REAL NOT NULL DEFAULT 0,
    created_text TEXT NOT NULL DEFAULT '',
    UNIQUE(dispute_no, material_key)
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dispute_no TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    safety_id INTEGER,
    decider TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    created_text TEXT NOT NULL DEFAULT '',
    UNIQUE(dispute_no, scope_key)
);
"""


@contextmanager
def database():
    default_path = Path(__file__).resolve().parent.parent / "runtime" / "dispute_review.sqlite3"
    path = Path(os.environ.get("DISPUTE_DB", str(default_path)))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        conn.executescript(_SCHEMA)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _fetch_case(conn: sqlite3.Connection, dispute_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM disputes WHERE dispute_no=?", (dispute_no,)
    ).fetchone()


def _fetch_receipt(conn: sqlite3.Connection, dispute_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM receipts WHERE dispute_no=?", (dispute_no,)
    ).fetchone()


def _insert_case_from_safety(
    conn: sqlite3.Connection,
    dispute_no: str,
    safety_row: dict[str, Any],
    payload: dict[str, Any] | None = None,
    *,
    status: str = DISPUTE_STATUS_PENDING,
) -> sqlite3.Row:
    payload = payload or {}
    now = time.time()
    text = _now_text()
    evidence = _norm(_pick(
        payload, "original_evidence", "evidence_name", "original_material",
        "原证据", "原排水证据", "证据名称",
        default="",
    ))
    if not evidence:
        evidence = _norm(safety_row.get("审查项目")) and f"{_norm(safety_row.get('审查项目'))}证据"
    safety_ref = _norm(_pick(
        payload, "safety_ref", "reference", "检查编号",
        default=f"{safety_row.get('矿区编号', '')}/{safety_row.get('审查日期', '')}/{safety_row.get('审查项目', '')}",
    ))
    conn.execute(
        """
        INSERT INTO disputes (
            dispute_no, safety_id, safety_ref, zone_no, inspect_project,
            rectification_item, original_inspector, original_conclusion,
            original_evidence, status, handler, receipt_no,
            created_at, created_text, updated_at, updated_text
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, ?, ?, ?)
        """,
        (
            dispute_no,
            int(safety_row["id"]),
            safety_ref,
            _norm(safety_row.get("矿区编号")),
            _norm(safety_row.get("审查项目")),
            _norm(safety_row.get("整改项")),
            _norm(safety_row.get("审查员")),
            _norm(safety_row.get("审查结论")),
            evidence,
            status,
            now, text, now, text,
        ),
    )
    return _fetch_case(conn, dispute_no)  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# 视图组装：把争议凭据、安全检查材料、复核/结清状态拼成可查询的办理视图
# ---------------------------------------------------------------------------

def _receipt_view(row: sqlite3.Row) -> dict[str, Any]:
    scope = json.loads(row["evidence_scope"] or "[]")
    names = _scope_names(scope)
    return {
        "receipt_no": row["receipt_no"],
        "回执号": row["receipt_no"],
        "dispute_no": row["dispute_no"],
        "争议号": row["dispute_no"],
        "signer": row["signer"],
        "签收人": row["signer"],
        "审计员": row["signer"],
        "signer_role": row["signer_role"],
        "签收角色": row["signer_role"],
        "verified_conclusion": row["verified_conclusion"],
        "已核验结论": row["verified_conclusion"],
        "核验结论": row["verified_conclusion"],
        "evidence_scope": scope,
        "证据范围": scope,
        "核验范围": names,
        "scope_names": names,
        "scope_text": "；".join(names),
        "scope_digest": row["scope_digest"],
        "signed_at": row["signed_text"],
        "签收时间": row["signed_text"],
        "handler": row["signer"],
        "后续复查办理人": row["signer"],
        "state": "有效",
        "凭据类型": "独立复核签收凭据（原回执）",
    }


def _material_views(
    conn: sqlite3.Connection, case: sqlite3.Row
) -> list[dict[str, Any]]:
    reviews = {
        row["material_key"]: dict(row)
        for row in conn.execute(
            "SELECT * FROM review_materials WHERE dispute_no=?", (case["dispute_no"],)
        )
    }
    decisions = {
        row["scope_key"]: dict(row)
        for row in conn.execute(
            "SELECT * FROM decisions WHERE dispute_no=?", (case["dispute_no"],)
        )
    }
    safety_rows = store.rows("safety")
    anchor = next(
        (row for row in safety_rows if int(row.get("id", -1)) == int(case["safety_id"] or -1)),
        None,
    )

    linked: list[tuple[str, dict[str, Any], str]] = []
    if anchor is not None:
        linked.append((ORIGINAL_KEY, anchor, "original"))
    case_item = _norm(case["rectification_item"])
    case_zone = _norm(case["zone_no"])
    for row in safety_rows:
        rid = int(row.get("id", 0))
        if anchor is not None and rid == int(anchor["id"]):
            continue
        explicit_no = _norm(row.get("争议号") or row.get("dispute_no"))
        same_item = (
            bool(case_item)
            and case_item not in {"无", "—", "-", "/", "待确认"}
            and _norm(row.get("整改项")) == case_item
            and (not case_zone or _same(row.get("矿区编号"), case_zone))
        )
        if explicit_no == case["dispute_no"] or same_item:
            linked.append((f"safety:{rid}", row, "supplement"))

    original_conclusion = case["original_conclusion"]
    materials: list[dict[str, Any]] = []
    for key, row, kind in linked:
        review = reviews.get(key)
        decision = decisions.get(key)
        conclusion = _norm(row.get("审查结论"))
        polarity = conclusion_polarity(conclusion)
        if decision:
            state = STATE_CLOSED
        elif review and review["state"] == STATE_REVIEWED:
            state = STATE_REVIEWED
        elif kind == "original" and _fetch_receipt(conn, case["dispute_no"]) is not None:
            state = STATE_ORIGINAL_VERIFIED
        elif review:
            state = review["state"] or STATE_PENDING_REVIEW
        else:
            state = STATE_PENDING_REVIEW

        in_scope = _item_matches(row, case)
        conflict = (
            kind == "supplement"
            and polarity in ("合格", "不合格")
            and conclusion_polarity(original_conclusion) in ("合格", "不合格")
            and polarity != conclusion_polarity(original_conclusion)
        )
        label = "原检查记录" if kind == "original" else "补送检查记录"
        materials.append({
            "material_key": key,
            "safety_id": int(row.get("id", 0)),
            "kind": kind,
            "kind_label": label,
            "审查日期": row.get("审查日期", ""),
            "审查项目": row.get("审查项目", ""),
            "审查结论": conclusion,
            "整改项": row.get("整改项", ""),
            "审查员": row.get("审查员", ""),
            "covered_item": _norm(row.get("整改项")),
            "实际覆盖整改项": _norm(row.get("整改项")),
            "in_scope": in_scope,
            "usable_for_dispute": in_scope,
            "conclusion_polarity": polarity,
            "结论倾向": polarity,
            "conflict_with_original": conflict,
            "结论冲突": conflict,
            "review_state": state,
            "复核状态": state,
            "reviewer": (review or {}).get("reviewer", ""),
            "review_conclusion": (review or {}).get("conclusion", ""),
            "verdict": (review or {}).get("verdict", ""),
            "decision": decision or None,
            "decision_text": (decision or {}).get("decision", ""),
            "decider": (decision or {}).get("decider", ""),
        })
    return materials


def build_view(conn: sqlite3.Connection, case: sqlite3.Row) -> dict[str, Any]:
    receipt_row = _fetch_receipt(conn, case["dispute_no"])
    receipt = _receipt_view(receipt_row) if receipt_row else None
    materials = _material_views(conn, case)
    in_scope_materials = [m for m in materials if m["in_scope"]]
    out_of_scope = [m for m in materials if not m["in_scope"]]
    original = next((m for m in materials if m["kind"] == "original"), None)
    supplements = [m for m in materials if m["kind"] == "supplement" and m["in_scope"]]
    pending = [m for m in in_scope_materials if m["review_state"] == STATE_PENDING_REVIEW]
    reviewed_unclosed = [
        m for m in in_scope_materials
        if m["review_state"] == STATE_REVIEWED
    ]
    original_closed = original is not None and original["review_state"] == STATE_CLOSED
    all_closed = bool(in_scope_materials) and all(
        m["review_state"] == STATE_CLOSED for m in in_scope_materials
    )
    handler = case["handler"] or (receipt["signer"] if receipt else "")

    blockers: list[str] = []
    for material in pending:
        blockers.append(
            f"补送检查记录#{material['safety_id']}覆盖整改项「{material['covered_item']}」，"
            f"结论「{material['审查结论']}」"
            + ("与原结论冲突，" if material["conflict_with_original"] else "")
            + f"当前{STATE_PENDING_REVIEW}；须由争议凭据归属复核人「{handler or '审计员'}」"
            "提交独立复核结论后，该材料范围才能结清"
        )
    if original is None:
        blockers.append("原安全检查记录已不存在，无法核对原范围")

    conditions: list[str] = []
    if receipt is not None:
        if not original_closed and original is not None:
            conditions.append(
                f"原范围（安全检查#{case['safety_id']}，整改项「{case['rectification_item']}」）"
                f"已经审计员「{receipt['signer']}」签收时现场核验"
                f"（回执 {receipt['receipt_no']}，核验结论：{receipt['verified_conclusion'] or '已记录'}），"
                "可先结清原范围，无需等待补料"
            )
        elif original_closed:
            conditions.append(f"原范围已由「{original['decider'] or handler}」结清")
    # blockers 与 pending 一一对应，直接逐条给出待复核材料与结清条件。
    for blocker in blockers:
        conditions.append(blocker)
    for material in reviewed_unclosed:
        conditions.append(
            f"补报记录#{material['safety_id']}已由「{material['reviewer']}」独立复核，"
            "可立即结清该补报范围"
        )
    if all_closed:
        conditions.append(
            f"同一争议的原范围与全部在范围补报材料均已结清，争议案 {case['dispute_no']} 结案；"
            f"原签收回执 {case['receipt_no']} 仍可按原争议号查得"
        )

    settlement = {
        "handler": handler,
        "后续复查办理人": handler,
        "receipt_no": case["receipt_no"],
        "回执号": case["receipt_no"],
        "original_scope": {
            "material_key": ORIGINAL_KEY,
            "label": f"原范围（安全检查#{case['safety_id']}）",
            "state": original["review_state"] if original else STATE_PENDING_REVIEW,
            "closable": receipt is not None and not original_closed,
            "closed": original_closed,
        },
        "supplement_scopes": [
            {
                "material_key": m["material_key"],
                "safety_id": m["safety_id"],
                "整改项": m["covered_item"],
                "审查结论": m["审查结论"],
                "conflict_with_original": m["conflict_with_original"],
                "review_state": m["review_state"],
                "closable": m["review_state"] == STATE_REVIEWED,
                "closed": m["review_state"] == STATE_CLOSED,
            }
            for m in supplements
        ],
        "pending_review": [
            {
                "material_key": m["material_key"],
                "safety_id": m["safety_id"],
                "整改项": m["covered_item"],
                "审查结论": m["审查结论"],
                "conflict_with_original": m["conflict_with_original"],
                "review_state": m["review_state"],
            }
            for m in pending
        ],
        "out_of_scope_materials": [
            {
                "safety_id": m["safety_id"],
                "整改项": m["covered_item"],
                "usable_for_dispute": False,
                "reason": "补送检查仅能用于它实际覆盖的整改项，与本争议锚定整改项不一致",
            }
            for m in out_of_scope
        ],
        "can_close_original": receipt is not None and not original_closed,
        "can_close_all": not pending and original is not None,
        "overall_closed": all_closed or case["status"] == DISPUTE_STATUS_CLOSED,
        "blockers": blockers,
        "close_condition": "；".join(part for part in conditions if part),
        "可先结清原范围": receipt is not None and not original_closed,
        "待独立复核材料": [f"安全检查#{m['safety_id']}" for m in pending],
    }

    decisions = [
        dict(row) for row in conn.execute(
            "SELECT * FROM decisions WHERE dispute_no=? ORDER BY id", (case["dispute_no"],)
        )
    ]
    reviews = [
        dict(row) for row in conn.execute(
            "SELECT * FROM review_materials WHERE dispute_no=? ORDER BY id", (case["dispute_no"],)
        )
    ]

    return {
        "ok": True,
        "dispute_no": case["dispute_no"],
        "争议号": case["dispute_no"],
        "status": case["status"],
        "案件状态": case["status"],
        "safety_id": case["safety_id"],
        "原安全检查ID": case["safety_id"],
        "safety_ref": case["safety_ref"],
        "矿区编号": case["zone_no"],
        "审查项目": case["inspect_project"],
        "整改项": case["rectification_item"],
        "original_inspector": case["original_inspector"],
        "原检查人": case["original_inspector"],
        "甲": case["original_inspector"],
        "original_conclusion": case["original_conclusion"],
        "原现场结论": case["original_conclusion"],
        "original_evidence": case["original_evidence"],
        "原证据": case["original_evidence"],
        "handler": handler,
        "后续复查办理人": handler,
        "复核归属人": handler,
        "receipt_no": case["receipt_no"],
        "回执号": case["receipt_no"],
        "created_at": case["created_text"],
        "登记时间": case["created_text"],
        "updated_at": case["updated_text"],
        "receipt": receipt,
        "凭据": receipt,
        "materials": materials,
        "materials_count": len(materials),
        "supplements": supplements,
        "conflicts": [
            {
                "supplement_safety_id": m["safety_id"],
                "original_conclusion": case["original_conclusion"],
                "supplement_conclusion": m["审查结论"],
                "整改项": m["covered_item"],
            }
            for m in supplements if m["conflict_with_original"]
        ],
        "settlement": settlement,
        "reviews": reviews,
        "decisions": decisions,
    }


# ---------------------------------------------------------------------------
# 审计日志承接
# ---------------------------------------------------------------------------

def _write_sign_audit(case: sqlite3.Row, receipt: dict[str, Any], scope: list[dict[str, Any]]) -> dict[str, Any]:
    """把新增的复核签收写入通用 audit 模块（审计日志）。"""
    from app.services import service_for

    audit_service = service_for("audit")
    if audit_service is None:  # pragma: no cover - 注册表始终包含 audit
        return {"logged": False, "audit_id": None}
    scope_names = _scope_names(scope) or [case["original_evidence"] or case["inspect_project"] or "原现场证据"]
    detail = (
        f"审计员「{receipt['signer']}」签收争议 {case['dispute_no']}"
        f"（原安全检查#{case['safety_id']}，矿区 {case['zone_no']}，"
        f"项目「{case['inspect_project']}」，整改项「{case['rectification_item']}」）；"
        f"签收时已现场核验证据范围：{'、'.join(scope_names)}；"
        f"已核验结论：{receipt['verified_conclusion'] or '（未填写）'}；"
        f"生成独立复核凭据/原回执 {receipt['receipt_no']}，后续复查由「{receipt['signer']}」办理。"
    )
    entry, missing = audit_service.create_entry({
        "操作时间": receipt["signed_at"],
        "操作端": "独立复核审计端",
        "操作类型": "争议签收",
        "操作对象": case["dispute_no"],
        "操作详情": detail,
        "操作人": receipt["signer"],
        "结果": "签收成功",
    })
    if missing or entry is None:
        raise HTTPException(422, detail={"audit_missing": missing})
    # 经既有动作把审计日志确认为已确认，便于审计列表直接呈现。
    audit_service.run_action(int(entry["id"]), "提交审计日志")
    return {"logged": True, "audit_module": "audit", "audit_id": entry["id"],
            "audit_action": "争议签收"}


# ---------------------------------------------------------------------------
# 授权与目标解析
# ---------------------------------------------------------------------------

def _authorize_handler(case: sqlite3.Row, operator: Any) -> str:
    op = _norm(operator)
    if not op:
        raise HTTPException(
            status_code=400,
            detail="缺少经办人身份：请在请求中提供 operator / 复核人 / 审计员",
        )
    if not case["receipt_no"]:
        raise HTTPException(
            status_code=409,
            detail=f"争议 {case['dispute_no']} 尚未经独立复核审计员签收，缺少复核凭据，不能提交复核决定",
        )
    original = _norm(case["original_inspector"])
    if original and _same(op, original):
        raise HTTPException(
            status_code=403,
            detail=(
                f"原检查人「{original}」已登记该争议的原现场结论，对复核决定只读；"
                "不能由其本人确认争议结论或代为作出复核决定，须由独立复核凭据归属审计员办理"
            ),
        )
    handler = _norm(case["handler"])
    if handler and not _same(op, handler):
        raise HTTPException(
            status_code=403,
            detail=(
                f"争议 {case['dispute_no']} 的独立复核凭据归属「{handler}」，"
                f"当前经办人「{op}」不是凭据确定的后续复查办理人；"
                "按争议案归属核验，越权经办不能改动已经核对的材料范围"
            ),
        )
    return op


def _resolve_target(
    payload: dict[str, Any], case: sqlite3.Row
) -> tuple[str, dict[str, Any] | None, str]:
    """返回 (material_key, safety_row, kind)；默认目标为原范围。"""
    raw = _pick(payload, *TARGET_KEYS)
    if isinstance(raw, dict):
        raw = _pick(raw, "safety_id", "id", "material_key", "scope_key", "key") or raw
    if raw is None or _norm(raw) == "":
        anchor = store.find("safety", int(case["safety_id"])) if case["safety_id"] else None
        return ORIGINAL_KEY, anchor, "original"
    text = _norm(raw)
    if text.lower() in {ORIGINAL_KEY, "orig", "original-scope"} or text in {
        "原", "原范围", "原始", "原检查", "原检查记录", "原争议范围", "original_scope",
    }:
        anchor = store.find("safety", int(case["safety_id"])) if case["safety_id"] else None
        return ORIGINAL_KEY, anchor, "original"
    if text in {"all", "全部", "整体", "整个争议", "全案", "所有范围"}:
        return "all", None, "all"
    safety_id = _as_id(raw)
    if safety_id is None and isinstance(raw, int):
        safety_id = raw
    if safety_id is not None:
        row = store.find("safety", safety_id)
        if row is None:
            raise HTTPException(404, f"安全检查记录 {safety_id} 不存在")
        if int(row.get("id", 0)) == int(case["safety_id"] or -1):
            return ORIGINAL_KEY, row, "original"
        return f"safety:{safety_id}", row, "supplement"
    raise HTTPException(400, f"无法识别的复核/结清目标材料：{raw!r}")


# ---------------------------------------------------------------------------
# 核心用例函数（可被测试直接导入调用，风格对齐 dispatch_feature）
# ---------------------------------------------------------------------------

def register_case(payload: dict[str, Any]) -> dict[str, Any]:
    """登记争议案：锚定一份已登记的原安全检查记录，生成原争议号。"""
    data = _unwrap(payload)
    safety_row = _resolve_safety_row(data)
    if safety_row is None:
        raise HTTPException(
            status_code=404,
            detail="原安全检查记录不存在（需提供 safety_id / 安全检查ID，或 矿区编号+审查项目），"
                   "无法登记争议；请先通过安全检查登记原现场结论",
        )
    dispute_no = _norm(_pick(data, *DISPUTE_NO_KEYS)) or _new_dispute_no()
    with database() as conn:
        existing = _fetch_case(conn, dispute_no)
        if existing is not None:
            view = build_view(conn, existing)
            view["replayed"] = True
            view["message"] = f"争议号 {dispute_no} 已存在，返回原争议案"
            return view
        case = _insert_case_from_safety(conn, dispute_no, safety_row, data)
        view = build_view(conn, case)
    view["replayed"] = False
    view["message"] = (
        f"争议案 {dispute_no} 已登记：原检查人「{safety_row.get('审查员', '')}」的"
        f"安全检查#{safety_row['id']}（{safety_row.get('整改项', '')}）待独立复核审计员签收"
    )
    return view


def sign_dispute(payload: dict[str, Any]) -> dict[str, Any]:
    """争议签收：审计员乙签收争议检查并生成不可变原回执（重复提交返回原回执）。"""
    data = _unwrap(payload)
    dispute_no = _norm(_pick(data, *DISPUTE_NO_KEYS))
    signer = _norm(_pick(data, *SIGNER_KEYS))
    conclusion = _norm(_pick(data, *CONCLUSION_KEYS))
    scope = _parse_scope(_pick(data, *SCOPE_KEYS))
    signer_role = _norm(_pick(data, "signer_role", "role", "auditor_role", "签收角色", "角色")) or "独立复核审计员"

    if not dispute_no:
        if _resolve_safety_row(data) is None:
            raise HTTPException(422, detail="争议签收必须提交原争议号（dispute_no / 争议号）")
        dispute_no = _new_dispute_no()
    if not signer:
        raise HTTPException(422, detail="争议签收必须提供签收审计员身份（auditor / 审计员 / 签收人）")

    with database() as conn:
        case = _fetch_case(conn, dispute_no)
        if case is None:
            safety_row = _resolve_safety_row(data)
            if safety_row is None:
                raise HTTPException(
                    404,
                    f"争议案 {dispute_no} 尚未登记，且未提供有效的原安全检查记录"
                    "（safety_id / 安全检查ID，或 矿区编号+审查项目），无法签收",
                )
            case = _insert_case_from_safety(conn, dispute_no, safety_row, data)
            case = _fetch_case(conn, dispute_no)  # type: ignore[assignment]

        # 职责分离：原检查人不能签收自己登记的争议结论。
        original_inspector = _norm(case["original_inspector"])
        if original_inspector and _same(signer, original_inspector):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"「{signer}」是该争议原现场结论的登记检查人，原检查人对复核决定只读，"
                    "不能签收/确认自己已经登记的争议结论；争议签收须由独立复核审计员办理"
                ),
            )

        existing_receipt = _fetch_receipt(conn, dispute_no)
        if existing_receipt is not None:
            if not _same(signer, existing_receipt["signer"]):
                raise HTTPException(
                    status_code=403,
                    detail=(
                        f"争议 {dispute_no} 的原签收凭据归属审计员「{existing_receipt['signer']}」，"
                        f"「{signer}」无权重新签收；已核对的材料范围与原回执不得改动"
                    ),
                )
            # 幂等回放：任何重提（含结清后重新提交原签收）都返回原回执。
            receipt_view = _receipt_view(existing_receipt)
            view = build_view(conn, case)
            return {
                "ok": True,
                "replayed": True,
                "idempotent": True,
                "message": f"争议 {dispute_no} 已有签收凭据，返回原回执 {existing_receipt['receipt_no']}；已核对范围保持不变",
                "dispute_no": dispute_no,
                "争议号": dispute_no,
                "status": view["status"],
                "案件状态": view["status"],
                "receipt_no": existing_receipt["receipt_no"],
                "回执号": existing_receipt["receipt_no"],
                "signer": existing_receipt["signer"],
                "签收人": existing_receipt["signer"],
                "handler": existing_receipt["signer"],
                "receipt": receipt_view,
                "凭据": receipt_view,
                "case": view,
                "dispute": view,
            }

        if not scope:
            scope = [{"name": case["original_evidence"] or case["inspect_project"] or "原现场证据"}]
        if not conclusion:
            conclusion = case["original_conclusion"]

        receipt_no = _new_receipt_no()
        signed_text = _now_text()
        signed_at = time.time()
        conn.execute(
            """
            INSERT INTO receipts (
                receipt_no, dispute_no, signer, signer_role, verified_conclusion,
                evidence_scope, scope_digest, signed_at, signed_text
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt_no, dispute_no, signer, signer_role, conclusion,
                json.dumps(scope, ensure_ascii=False), _scope_digest(scope),
                signed_at, signed_text,
            ),
        )
        conn.execute(
            "UPDATE disputes SET status=?, handler=?, receipt_no=?, updated_at=?, updated_text=? "
            "WHERE dispute_no=?",
            (DISPUTE_STATUS_REVIEWING, signer, receipt_no, signed_at, signed_text, dispute_no),
        )
        polarity = conclusion_polarity(conclusion)
        verdict = _norm(_pick(data, *VERDICT_KEYS)) or (
            "核验合格" if polarity == "合格" else "核验不合格" if polarity == "不合格" else "已现场核验"
        )
        conn.execute(
            """
            INSERT INTO review_materials (
                dispute_no, material_key, safety_id, material_kind, covered_item,
                reviewer, conclusion, verdict, state, created_at, created_text
            ) VALUES (?, ?, ?, 'original', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dispute_no, material_key) DO UPDATE SET
                reviewer=excluded.reviewer, conclusion=excluded.conclusion,
                verdict=excluded.verdict, state=excluded.state,
                created_at=excluded.created_at, created_text=excluded.created_text
            """,
            (
                dispute_no, ORIGINAL_KEY, case["safety_id"],
                case["rectification_item"], signer, conclusion, verdict,
                STATE_ORIGINAL_VERIFIED, signed_at, signed_text,
            ),
        )
        case = _fetch_case(conn, dispute_no)  # type: ignore[assignment]
        receipt_row = _fetch_receipt(conn, dispute_no)
        receipt_view = _receipt_view(receipt_row)  # type: ignore[arg-type]
        view = build_view(conn, case)

    # 事务提交后由审计日志承接本次新增签收（回放不会走到这里）。
    audit_info = _write_sign_audit(case, receipt_view, scope)

    return {
        "ok": True,
        "replayed": False,
        "message": (
            f"争议 {dispute_no} 签收成功：审计员「{signer}」已现场核验 "
            f"{'、'.join(_scope_names(scope)) or '原证据'}，生成独立复核凭据与原回执 {receipt_no}，"
            f"后续复查由「{signer}」办理；签收已记入审计日志"
        ),
        "dispute_no": dispute_no,
        "争议号": dispute_no,
        "receipt_no": receipt_no,
        "回执号": receipt_no,
        "signer": signer,
        "签收人": signer,
        "auditor": signer,
        "handler": signer,
        "后续复查办理人": signer,
        "status": DISPUTE_STATUS_REVIEWING,
        "receipt": receipt_view,
        "凭据": receipt_view,
        "audit": audit_info,
        "case": view,
        "dispute": view,
    }


def list_cases(
    *,
    status: str | None = None,
    handler: str | None = None,
    keyword: str | None = None,
) -> list[dict[str, Any]]:
    with database() as conn:
        rows = conn.execute(
            "SELECT * FROM disputes ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
        views = [build_view(conn, row) for row in rows]
    if status:
        views = [v for v in views if v["status"] == status or status in v.get("案件状态", "")]
    if handler:
        views = [v for v in views if _same(v.get("handler"), handler)]
    if keyword:
        kw = keyword.casefold()
        views = [
            v for v in views
            if kw in _norm(v.get("dispute_no")).casefold()
            or kw in _norm(v.get("safety_ref")).casefold()
            or kw in _norm(v.get("整改项")).casefold()
            or kw in _norm(v.get("original_inspector")).casefold()
            or kw in _norm(v.get("handler")).casefold()
        ]
    return views


def get_case(dispute_no: str) -> dict[str, Any]:
    with database() as conn:
        case = _fetch_case(conn, dispute_no)
        if case is None:
            raise HTTPException(404, f"争议案 {dispute_no} 不存在")
        return build_view(conn, case)


def get_receipt(key: str) -> dict[str, Any]:
    """按回执号或争议号查原回执。"""
    with database() as conn:
        row = conn.execute("SELECT * FROM receipts WHERE receipt_no=? OR dispute_no=?", (key, key)).fetchone()
        if row is None:
            raise HTTPException(404, f"未找到回执/签收凭据：{key}")
        view = _receipt_view(row)
        case = _fetch_case(conn, row["dispute_no"])
        if case is not None:
            view["dispute_status"] = case["status"]
            view["争议状态"] = case["status"]
        return view


def submit_review(dispute_no: str, payload: dict[str, Any]) -> dict[str, Any]:
    """归属复核人对某一份材料（原范围或某份补送检查记录）提交独立复核结论。"""
    data = _unwrap(payload)
    reviewer = _pick(data, *OPERATOR_KEYS)
    conclusion = _norm(_pick(data, *CONCLUSION_KEYS))
    verdict = _norm(_pick(data, *VERDICT_KEYS))
    with database() as conn:
        case = _fetch_case(conn, dispute_no)
        if case is None:
            raise HTTPException(404, f"争议案 {dispute_no} 不存在")
        op = _authorize_handler(case, reviewer)
        key, row, kind = _resolve_target(data, case)
        if key == "all":
            raise HTTPException(400, "复核请指定具体材料（original / 原范围 / 补送检查记录ID）；整体结清请调用 close")
        if kind == "supplement" and row is not None and not _item_matches(row, case):
            raise HTTPException(
                409,
                f"补送检查记录#{row['id']}实际覆盖整改项「{row.get('整改项', '')}」，"
                f"与争议 {dispute_no} 锚定的整改项「{case['rectification_item']}」不一致；"
                "一项补送检查仅能用于它实际覆盖的整改项，不能用于本争议",
            )
        if not conclusion:
            conclusion = _norm(row.get("审查结论")) if row else case["original_conclusion"]
        if not verdict:
            polarity = conclusion_polarity(conclusion)
            verdict = "复核合格" if polarity == "合格" else "复核不合格" if polarity == "不合格" else "已复核"
        now_text = _now_text()
        now_ts = time.time()
        covered = _norm(row.get("整改项")) if row is not None else case["rectification_item"]
        safety_id = int(row["id"]) if row is not None else case["safety_id"]
        material_kind = "original" if key == ORIGINAL_KEY else "supplement"
        conn.execute(
            """
            INSERT INTO review_materials (
                dispute_no, material_key, safety_id, material_kind, covered_item,
                reviewer, conclusion, verdict, state, created_at, created_text
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dispute_no, material_key) DO UPDATE SET
                safety_id=excluded.safety_id, material_kind=excluded.material_kind,
                covered_item=excluded.covered_item, reviewer=excluded.reviewer,
                conclusion=excluded.conclusion, verdict=excluded.verdict,
                state=excluded.state, created_at=excluded.created_at, created_text=excluded.created_text
            """,
            (
                dispute_no, key, safety_id, material_kind, covered,
                op, conclusion, verdict, STATE_REVIEWED, now_ts, now_text,
            ),
        )
        view = build_view(conn, _fetch_case(conn, dispute_no))  # type: ignore[arg-type]
    material = next((m for m in view["materials"] if m["material_key"] == key), None)
    return {
        "ok": True,
        "message": f"归属复核人「{op}」已对{('原范围' if key == ORIGINAL_KEY else f'补送记录#{safety_id}')}提交独立复核结论：{verdict}",
        "dispute_no": dispute_no,
        "material_key": key,
        "review": material,
        "case": view,
        "dispute": view,
    }


def close_scope(dispute_no: str, payload: dict[str, Any]) -> dict[str, Any]:
    """结清指定范围（默认原范围）；scope=all 时要求全部在范围材料均已具备复核依据。"""
    data = _unwrap(payload)
    operator = _pick(data, *OPERATOR_KEYS)
    decision_text = _norm(_pick(data, *DECISION_KEYS))
    result = _norm(_pick(data, *VERDICT_KEYS))
    with database() as conn:
        case = _fetch_case(conn, dispute_no)
        if case is None:
            raise HTTPException(404, f"争议案 {dispute_no} 不存在")
        op = _authorize_handler(case, operator)
        target_raw = _pick(data, *TARGET_KEYS)
        key, row, kind = _resolve_target(data, case)

        existing_decision = conn.execute(
            "SELECT * FROM decisions WHERE dispute_no=? AND scope_key=?",
            (dispute_no, key),
        ).fetchone()
        if existing_decision is not None:
            view = build_view(conn, case)
            return {
                "ok": True,
                "replayed": True,
                "message": f"范围 {key} 已结清，返回原结清决定（不重复经办）",
                "decision": dict(existing_decision),
                "case": view,
                "dispute": view,
            }

        now_text = _now_text()
        now_ts = time.time()

        if key == "all":
            materials = _material_views(conn, case)
            in_scope = [m for m in materials if m["in_scope"]]
            pending = [m for m in in_scope if m["review_state"] == STATE_PENDING_REVIEW]
            if pending:
                detail = "；".join(
                    f"安全检查#{m['safety_id']}（整改项「{m['covered_item']}」，结论「{m['审查结论']}」）"
                    f"{STATE_PENDING_REVIEW}"
                    for m in pending
                )
                raise HTTPException(
                    409,
                    f"争议 {dispute_no} 尚有材料待独立复核，不能整体结清：{detail}。"
                    f"请由凭据归属复核人「{case['handler']}」逐份复核后再结清；原范围可先行结清",
                )
            for material in in_scope:
                if material["decision"] is None:
                    conn.execute(
                        """
                        INSERT INTO decisions (
                            dispute_no, scope_key, safety_id, decider, decision, result,
                            created_at, created_text
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            dispute_no, material["material_key"], material["safety_id"], op,
                            decision_text or f"复核结清：{material['review_conclusion'] or material['审查结论']}",
                            result or material["verdict"] or "结清",
                            now_ts, now_text,
                        ),
                    )
            conn.execute(
                """
                INSERT INTO decisions (dispute_no, scope_key, safety_id, decider, decision, result, created_at, created_text)
                VALUES (?, 'all', NULL, ?, ?, ?, ?, ?)
                """,
                (dispute_no, op, decision_text or "同一争议全部在范围材料复核结清，争议案结案",
                 result or "已结清", now_ts, now_text),
            )
            conn.execute(
                "UPDATE disputes SET status=?, updated_at=?, updated_text=? WHERE dispute_no=?",
                (DISPUTE_STATUS_CLOSED, now_ts, now_text, dispute_no),
            )
            message = f"争议 {dispute_no} 全部范围已由「{op}」复核结清并结案"
        else:
            if kind == "supplement":
                if row is not None and not _item_matches(row, case):
                    raise HTTPException(
                        409,
                        f"补送检查记录#{row['id']}覆盖整改项「{row.get('整改项', '')}」，"
                        f"不属于本争议锚定整改项「{case['rectification_item']}」，不能结清到本争议",
                    )
                review = conn.execute(
                    "SELECT * FROM review_materials WHERE dispute_no=? AND material_key=?",
                    (dispute_no, key),
                ).fetchone()
                if review is None or review["state"] != STATE_REVIEWED:
                    raise HTTPException(
                        409,
                        f"补送检查记录#{row['id'] if row else key} 仍为「{STATE_PENDING_REVIEW}」："
                        f"须由凭据归属复核人「{case['handler']}」先提交独立复核结论，才能结清该补报范围",
                    )
            if not decision_text:
                if key == ORIGINAL_KEY:
                    decision_text = (
                        f"结清原范围，按签收时已核验结论「{case['original_conclusion']}」办理"
                    )
                else:
                    decision_text = (
                        f"结清补报材料#{row['id'] if row else key}，按归属复核人的独立复核结论办理"
                    )
            # 原范围凭签收时的现场核验即可结清；补料凭上面的复核记录结清。
            conn.execute(
                """
                INSERT INTO decisions (
                    dispute_no, scope_key, safety_id, decider, decision, result,
                    created_at, created_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dispute_no, key,
                    int(row["id"]) if row is not None else case["safety_id"],
                    op,
                    decision_text,
                    result or ("维持原核验结论" if key == ORIGINAL_KEY else "复核后结清"),
                    now_ts, now_text,
                ),
            )
            # 重算案件状态：所有在范围材料均已结清才结案；否则保持复核中（原范围可先结）。
            view_after = build_view(conn, _fetch_case(conn, dispute_no))  # type: ignore[arg-type]
            if view_after["settlement"]["overall_closed"]:
                conn.execute(
                    "UPDATE disputes SET status=?, updated_at=?, updated_text=? WHERE dispute_no=?",
                    (DISPUTE_STATUS_CLOSED, now_ts, now_text, dispute_no),
                )
            else:
                conn.execute(
                    "UPDATE disputes SET status=?, updated_at=?, updated_text=? WHERE dispute_no=?",
                    (DISPUTE_STATUS_REVIEWING, now_ts, now_text, dispute_no),
                )
            label = "原范围" if key == ORIGINAL_KEY else f"补送记录#{row['id'] if row else key}"
            message = f"「{op}」已结清争议 {dispute_no} 的{label}；其余材料继续按归属复核办理"

        view = build_view(conn, _fetch_case(conn, dispute_no))  # type: ignore[arg-type]
        decision_rows = [d for d in view["decisions"] if d["scope_key"] == key]
        return {
            "ok": True,
            "replayed": False,
            "message": message,
            "dispute_no": dispute_no,
            "scope_key": key,
            "decision": decision_rows[-1] if decision_rows else None,
            "case": view,
            "dispute": view,
        }


def add_supplement(dispute_no: str, payload: dict[str, Any]) -> dict[str, Any]:
    """原检查人补录一份针对同一整改项的现场检查记录（仍写入现有 safety 模块）。

    权限限定：补录人必须是该争议的原检查人（本人登记的记录范围）；新记录的
    整改项必须与争议覆盖项一致，否则不能作为本争议的补送检查。
    """
    from app.services import service_for

    data = _unwrap(payload)
    with database() as conn:
        case = _fetch_case(conn, dispute_no)
        if case is None:
            raise HTTPException(404, f"争议案 {dispute_no} 不存在")
        case_row = dict(case)

    inspector = _norm(_pick(data, *INSPECTOR_KEYS))
    original = _norm(case_row.get("original_inspector"))
    if inspector and original and not _same(inspector, original):
        raise HTTPException(
            403,
            f"补收现场资料的权限限于原检查人「{original}」本人记录；「{inspector}」无权为争议 {dispute_no} 补录",
        )

    record = data.get("record") if isinstance(data.get("record"), dict) else data
    values = {
        "矿区编号": _norm(_pick(record, "矿区编号", "zone_no", "mine_code")) or case_row.get("zone_no", ""),
        "审查日期": _norm(_pick(record, "审查日期", "date", "inspect_date")) or datetime.now().strftime("%Y-%m-%d"),
        "审查项目": _norm(_pick(record, "审查项目", "inspect_project", "project")) or case_row.get("inspect_project", ""),
        "审查结论": _norm(_pick(record, "审查结论", "conclusion", "结论")),
        "整改项": _norm(_pick(record, "整改项", "rectification_item", "item")) or case_row.get("rectification_item", ""),
        "审查员": _norm(_pick(record, "审查员", "inspector", "checker")) or inspector or original,
        "完成期限": _norm(_pick(record, "完成期限", "deadline")),
    }
    if not values["审查结论"]:
        raise HTTPException(422, detail="补送检查记录必须包含审查结论（审查结论 / conclusion）")
    if not values["审查员"]:
        values["审查员"] = original

    safety_service = service_for("safety")
    entry, missing = safety_service.create_entry(values)
    if missing or entry is None:
        raise HTTPException(422, detail={"missing": missing})

    # 显式绑定争议号，便于按编号追溯（普通按整改项匹配仍然生效）。
    with store.edit("safety"):
        records = store.rows("safety")
        target = next((r for r in records if int(r.get("id", -1)) == int(entry["id"])), None)
        if target is not None:
            target["争议号"] = dispute_no
            target["补送类型"] = "争议补送检查"

    view = get_case(dispute_no)
    return {
        "ok": True,
        "message": f"原检查人「{values['审查员']}」已补录安全检查#{entry['id']}，覆盖整改项「{values['整改项']}」；"
                   "该补送记录作为新证据进入同一争议的独立复核范围，不改动签收时已核对的原范围",
        "dispute_no": dispute_no,
        "safety": entry,
        "entry": entry,
        "case": view,
        "dispute": view,
    }


def safety_dispute_view(safety_id: int) -> dict[str, Any]:
    """从现有安全检查入口查询其争议办理视图（返回后继续用安全检查提交）。"""
    safety_row = store.find("safety", safety_id)
    if safety_row is None:
        raise HTTPException(404, f"安全检查记录 {safety_id} 不存在")
    with database() as conn:
        case = conn.execute(
            "SELECT * FROM disputes WHERE safety_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (safety_id,),
        ).fetchone()
        if case is None:
            raise HTTPException(
                404,
                f"安全检查#{safety_id}（{safety_row.get('审查项目', '')}）尚未登记争议或签收，"
                "暂无独立复核办理范围；可先 POST /api/disputes 登记争议",
            )
        view = build_view(conn, case)
    view["safety_entry"] = {
        k: safety_row.get(k) for k in
        ("id", "矿区编号", "审查日期", "审查项目", "审查结论", "整改项", "审查员", "完成期限", "status")
    }
    return view


# ---------------------------------------------------------------------------
# HTTP 路由（多路径别名，兼容不同调用约定；业务逻辑全部在上面的用例函数中）
# ---------------------------------------------------------------------------

async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        return {}
    if isinstance(body, dict):
        return body
    return {"_raw": body}


def _with_path_no(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    no = request.path_params.get("dispute_no") or request.path_params.get("key")
    if no and not _pick(payload, *DISPUTE_NO_KEYS):
        payload = {**payload, "dispute_no": no}
    return payload


@router.post("/api/disputes")
@router.post("/api/dispute")
@router.post("/api/dispute/cases")
@router.post("/api/disputes/cases")
@router.post("/api/review/disputes")
@router.post("/api/reviews/disputes")
async def register_route(request: Request) -> dict[str, Any]:
    return register_case(await _json_body(request))


@router.get("/api/disputes")
@router.get("/api/dispute")
@router.get("/api/review/disputes")
@router.get("/api/reviews/disputes")
async def list_route(
    request: Request,
    status: str | None = None,
    handler: str | None = None,
    keyword: str | None = None,
) -> list[dict[str, Any]]:
    q = request.query_params
    return list_cases(
        status=status or q.get("status"),
        handler=handler or q.get("handler") or q.get("办理人") or q.get("复核人"),
        keyword=keyword or q.get("keyword") or q.get("q"),
    )


@router.post("/api/disputes/sign")
@router.post("/api/dispute/sign")
@router.post("/api/review/sign")
@router.post("/api/reviews/sign")
@router.post("/api/disputes/{dispute_no}/sign")
@router.post("/api/dispute/{dispute_no}/sign")
@router.post("/api/review/disputes/{dispute_no}/sign")
@router.post("/api/reviews/disputes/{dispute_no}/sign")
async def sign_route(request: Request) -> dict[str, Any]:
    return sign_dispute(_with_path_no(await _json_body(request), request))


@router.get("/api/disputes/{dispute_no}")
@router.get("/api/dispute/{dispute_no}")
@router.get("/api/review/disputes/{dispute_no}")
@router.get("/api/reviews/disputes/{dispute_no}")
async def detail_route(dispute_no: str) -> dict[str, Any]:
    return get_case(dispute_no)


@router.get("/api/disputes/{dispute_no}/receipt")
@router.get("/api/dispute/{dispute_no}/receipt")
@router.get("/api/review/disputes/{dispute_no}/receipt")
@router.get("/api/reviews/disputes/{dispute_no}/receipt")
@router.get("/api/receipts/{receipt_no}")
async def receipt_route(request: Request, dispute_no: str | None = None, receipt_no: str | None = None) -> dict[str, Any]:
    key = receipt_no or dispute_no or request.path_params.get("receipt_no") or ""
    return get_receipt(key)


@router.post("/api/disputes/{dispute_no}/review")
@router.post("/api/dispute/{dispute_no}/review")
@router.post("/api/review/disputes/{dispute_no}/review")
@router.post("/api/reviews/disputes/{dispute_no}/review")
@router.post("/api/disputes/{dispute_no}/reviews")
@router.post("/api/dispute/{dispute_no}/reviews")
async def review_route(dispute_no: str, request: Request) -> dict[str, Any]:
    return submit_review(dispute_no, await _json_body(request))


@router.post("/api/disputes/{dispute_no}/close")
@router.post("/api/dispute/{dispute_no}/close")
@router.post("/api/review/disputes/{dispute_no}/close")
@router.post("/api/reviews/disputes/{dispute_no}/close")
@router.post("/api/disputes/{dispute_no}/settle")
@router.post("/api/dispute/{dispute_no}/settle")
@router.post("/api/review/disputes/{dispute_no}/settle")
@router.post("/api/disputes/{dispute_no}/complete")
@router.post("/api/dispute/{dispute_no}/complete")
async def close_route(dispute_no: str, request: Request) -> dict[str, Any]:
    return close_scope(dispute_no, await _json_body(request))


@router.post("/api/disputes/{dispute_no}/supplements")
@router.post("/api/dispute/{dispute_no}/supplements")
@router.post("/api/disputes/{dispute_no}/supplement")
@router.post("/api/dispute/{dispute_no}/supplement")
async def supplement_route(dispute_no: str, request: Request) -> dict[str, Any]:
    return add_supplement(dispute_no, await _json_body(request))


@router.get("/api/safety/{safety_id}/dispute")
@router.get("/api/safety/{safety_id}/review")
@router.get("/api/safety/{safety_id}/dispute-review")
async def safety_dispute_route(safety_id: int) -> dict[str, Any]:
    return safety_dispute_view(safety_id)


@router.post("/api/safety/{safety_id}/dispute")
async def safety_register_route(safety_id: int, request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    payload = {**payload, "safety_id": safety_id}
    return register_case(payload)


@router.post("/api/dispute/{key}/actions")
@router.post("/api/disputes/{key}/actions")
@router.post("/api/review/{key}/actions")
async def action_adapter_route(key: str, request: Request) -> dict[str, Any]:
    """兼容通用资源动作风格 ``POST /api/{module}/{id}/actions``。"""
    payload = _unwrap(await _json_body(request))
    action = _norm(payload.get("action"))
    payload = {**payload, "dispute_no": key}
    if "签收" in action or action in {"sign", "sign-off"}:
        return sign_dispute(payload)
    if "结清" in action or "结案" in action or "关闭" in action or "完成" in action or action in {"close", "settle"}:
        return close_scope(key, payload)
    if "补" in action:
        return add_supplement(key, payload)
    if "复核" in action or action in {"review", "review-decision"}:
        return submit_review(key, payload)
    raise HTTPException(400, f"动作「{action}」不属于争议复核可执行范围")
