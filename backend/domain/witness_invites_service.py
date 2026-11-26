"""兼容性别名：排约/邀约服务的常见模块命名。"""
from domain.witness_board import (  # noqa: F401
    open_batch as start_batch,
    confirm_invite,
    resume_batch,
    build_ranking,
    list_invites,
    list_batches,
    invite_view,
    batch_view,
)
from domain.witness_board_api import router  # noqa: F401
from domain.witness_board_model import witness_batches, witness_invites  # noqa: F401
