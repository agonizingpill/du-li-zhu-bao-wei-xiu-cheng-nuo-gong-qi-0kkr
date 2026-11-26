"""兼容性别名：贵重石拆装补第二签排约。"""
from domain.witness_board import (  # noqa: F401
    open_batch, confirm_invite, resume_batch, build_ranking,
    list_invites, invite_view, batch_view,
)
from domain.witness_board_api import router  # noqa: F401
from domain.witness_board_model import witness_batches, witness_invites  # noqa: F401

schedule_second_witness = open_batch
confirm_second_witness = confirm_invite
