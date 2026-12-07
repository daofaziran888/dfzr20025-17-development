"""安全审查领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class SafetyService(BaseModuleService):
    MODULE = "safety"
    ENTITY = "安全审查"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["矿区编号", "审查日期", "审查项目", "审查结论", "整改项", "审查员", "完成期限"]
    REQUIRED_FIELDS = ["矿区编号", "审查日期", "审查项目"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "提交安全审查": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    #: 争议复核流程允许在安全检查记录上保留的追溯字段（不改变七项契约字段）。
    LINK_FIELDS = ["争议号", "dispute_no", "复核凭据号", "回执号", "补送类型", "证据类型"]

    def _create_entry(self, values: dict) -> tuple[dict | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is not None:
            for field in self.LINK_FIELDS:
                if values.get(field) not in (None, ""):
                    entry[field] = values[field]
        return entry, missing
