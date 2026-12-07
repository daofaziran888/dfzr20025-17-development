"""独立复核工作流的兼容入口。

争议签收 / 独立复核的完整实现位于 :mod:`app.dispute_feature`；本模块以
``review_feature`` 之名重新导出同一套用例函数与路由，便于按
“review / 独立复核” 命名约定直接导入。
"""

from __future__ import annotations

from app.dispute_feature import (
    DISPUTE_STATUS_CLOSED,
    DISPUTE_STATUS_PENDING,
    DISPUTE_STATUS_REVIEWING,
    ORIGINAL_KEY,
    STATE_CLOSED,
    STATE_ORIGINAL_VERIFIED,
    STATE_PENDING_REVIEW,
    STATE_REVIEWED,
    add_supplement,
    build_view,
    close_scope,
    conclusion_polarity,
    database,
    get_case,
    get_receipt,
    list_cases,
    register_case,
    router,
    safety_dispute_view,
    sign_dispute,
    submit_review,
)

# 更贴近“复核”语义的别名。
register_review_dispute = register_case
sign_review = sign_dispute
review_material = submit_review
settle_dispute = close_scope
query_review = get_case
receipt_lookup = get_receipt

__all__ = [
    "router",
    "database",
    "register_case",
    "register_review_dispute",
    "sign_dispute",
    "sign_review",
    "list_cases",
    "get_case",
    "query_review",
    "get_receipt",
    "receipt_lookup",
    "submit_review",
    "review_material",
    "close_scope",
    "settle_dispute",
    "add_supplement",
    "safety_dispute_view",
    "build_view",
    "conclusion_polarity",
    "DISPUTE_STATUS_PENDING",
    "DISPUTE_STATUS_REVIEWING",
    "DISPUTE_STATUS_CLOSED",
    "STATE_PENDING_REVIEW",
    "STATE_ORIGINAL_VERIFIED",
    "STATE_REVIEWED",
    "STATE_CLOSED",
    "ORIGINAL_KEY",
]
