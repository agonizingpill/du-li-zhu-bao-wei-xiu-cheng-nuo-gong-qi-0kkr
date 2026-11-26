"""兼容性别名：每日补第二签名额/邀约。"""
from domain.witness_board import (  # noqa: F401
    open_batch, confirm_invite, resume_batch, build_ranking,
    list_invites, list_batches, invite_view, batch_view,
)
from domain.witness_board_api import router  # noqa: F401
from domain.witness_board_model import witness_batches, witness_invites  # noqa: F401

# 常见函数命名
schedule_makeup = open_batch
start_calculation = open_batch
rank_candidates = build_ranking
confirm_invitation = confirm_invite
book_slot = confirm_invite
foreman_board = list_invites
