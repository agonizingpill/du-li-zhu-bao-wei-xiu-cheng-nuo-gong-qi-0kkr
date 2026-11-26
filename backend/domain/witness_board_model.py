from sqlalchemy import CheckConstraint, Column, ForeignKey, Integer, JSON, String, Table

from core.db import metadata


# 开算批次：开算瞬间冻结“已有第一签、尚缺第二签”的候选、各自期望日与原排序。
# 计算中断/恢复后都接着这一批算，排序不随后续见证状态变化。
witness_batches = Table('witness_batches', metadata,
    Column('code', String(64), primary_key=True),
    Column('day', String(16), nullable=True),
    Column('backlog', Integer, nullable=False, default=0),
    Column('state', String(32), nullable=False, default='ready'),
    Column('token', String(96), nullable=True),
    Column('expectations', JSON, nullable=False),
    Column('candidates', JSON, nullable=False),
    Column('ordering', JSON, nullable=True),
    Column('snapshot', JSON, nullable=True),
    Column('result', JSON, nullable=True),
    Column('note', String(200), nullable=True),
    Column('created_by', String(160), nullable=True),
    Column('created_at', String(40), nullable=False),
    CheckConstraint('backlog between 0 and 24'),
)


# 落账邀约：每个见证日最多一行（每天一个补第二签名额），日期唯一约束兜底并发。
witness_invites = Table('witness_invites', metadata,
    Column('code', String(64), primary_key=True),
    Column('batch', String(64), ForeignKey('witness_batches.code'), nullable=True),
    Column('day', String(16), nullable=False, unique=True),
    Column('piece', String(64), ForeignKey('pieces.code'), nullable=False),
    Column('task', String(64), nullable=True),
    Column('rank_no', Integer, nullable=True),
    Column('expected_day', String(16), nullable=True),
    Column('upper_days', Integer, nullable=True),
    Column('latest_finish', String(16), nullable=True),
    Column('margin_days', Integer, nullable=True),
    Column('timing', String(16), nullable=True),
    Column('timing_label', String(8), nullable=True),
    Column('created_by', String(160), nullable=True),
    Column('created_at', String(40), nullable=False),
)
