"""``app.dispute_review`` 兼容入口：争议签收与独立复核，实现见 :mod:`app.dispute_feature`。"""

from __future__ import annotations

from app.dispute_feature import *  # noqa: F401,F403
from app.dispute_feature import (  # noqa: F401
    add_supplement,
    close_scope,
    get_case,
    get_receipt,
    list_cases,
    register_case,
    sign_dispute,
    submit_review,
    safety_dispute_view,
    router,
)
