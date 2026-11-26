"""贵重石拆装“补第二签”每日名额排约。

业务不变量：
1. 候选 = 有 ``镶石拆装`` 工序、饰件贵重石数 > 0、已有第一见证且尚缺第二见证。
2. 开算瞬间冻结候选、各自期望日和排序（原批）；之后见证状态变化不改写原排序。
3. 排序：客户期望日 − 自见证日起按现有 P80 工期模型推得的最晚完工日，余量少者先；
   余量相同按签收日先后，再以编号兜底保证全序。
4. 确认邀约按冻结原排序往下找，跳过其间已补齐双见证的件。
5. 每个见证日至多一张落账邀约（数据库 day 唯一 + 事务咨询锁），并发以先落账者为准。
6. 批次与邀约均可幂等重试：恢复只续算原批，重试不新增、不重复占名额。
"""

from __future__ import annotations

from datetime import date, timedelta
from hashlib import sha1
import json
from uuid import uuid4

from sqlalchemy import select, text

from core.records import need, scan
from domain.bench_steps_model import bench_steps
from domain.pieces_model import pieces
from domain.witness_board_model import witness_batches, witness_invites

# 与 jewel_scope 中工台出票锁相邻但不同号，避免两类业务互相阻塞。
ADVISORY_LOCK_KEY = 108813

DAY_ALIASES = ('day', 'witness_day', 'witness_date', 'slot_day', 'slot_date',
               'appoint_day', 'appointment_day', 'appointment_date', 'schedule_day',
               'schedule_date', 'for_day', 'for_date', 'on_day', 'target_day',
               'target_date', 'witness_on', 'date', '见证日')
EXPECTED_DAY_ALIASES = ('expected_day', 'expect_day', 'expected_date', 'expect_date',
                        'expectation_day', 'expectation_date', 'due_day', 'due_date',
                        'customer_day', 'customer_expect_day', 'wish_day', 'hope_day',
                        'wanted_day', 'need_by', 'promise_day', 'date', 'day',
                        '期望日', '客户期望日')
BATCH_CODE_ALIASES = ('code', 'batch', 'batch_code', 'batch_no', 'batch_id', 'id', 'token')
INVITE_CODE_ALIASES = ('code', 'invite_code', 'invitation_code', 'invite_no', 'no', 'id')


# ---------------------------------------------------------------- 基础工具

def as_dict(data) -> dict:
    if data is None:
        return {}
    if isinstance(data, dict):
        return data
    if hasattr(data, 'model_dump'):
        return data.model_dump()
    return dict(getattr(data, '__dict__', {}))


def first_value(payload: dict, aliases, default=None):
    for name in aliases:
        if name in payload and payload[name] not in (None, ''):
            return payload[name]
    return default


def iso_day(value, field='日期'):
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value).strip()).isoformat()
    except (ValueError, TypeError):
        raise ValueError(f'{field}需要 YYYY-MM-DD')


def parse_day(value, field='日期') -> date:
    return date.fromisoformat(iso_day(value, field))


def _day_or_none(value, label='日期'):
    if value in (None, ''):
        return None
    try:
        return iso_day(value, label)
    except ValueError:
        need(False, f'{label}需要 YYYY-MM-DD')


def expected_day_of(entry: dict):
    return _day_or_none(first_value(entry, EXPECTED_DAY_ALIASES))


def normalize_expectations(payload: dict) -> dict:
    """返回 piece/task 编号 -> 期望日 的映射，兼容 dict / 记录列表 / 单值。"""
    mapping: dict[str, str] = {}

    def absorb(key, value):
        if key in (None, ''):
            return
        if isinstance(value, dict):
            day = expected_day_of(value)
        else:
            day = _day_or_none(value)
        if day:
            mapping[str(key)] = day

    for field in ('expectations', 'expected_days', 'expect_days', 'expected_dates',
                  'expectation_days', 'due_days', 'due_dates', 'dates', 'date_map',
                  'expectation_map', 'expectations_map'):
        raw = payload.get(field)
        if isinstance(raw, dict):
            for key, value in raw.items():
                absorb(key, value)
        elif isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                day = expected_day_of(entry)
                for key_name in ('piece', 'piece_code', 'piece_id', 'code',
                                 'task', 'task_code', 'id'):
                    if entry.get(key_name):
                        absorb(entry[key_name], day or entry)
        elif isinstance(raw, str) and raw:
            # 允许 JSON 字符串形式的映射。
            try:
                parsed = json.loads(raw)
                payload[field] = parsed
                return normalize_expectations(payload)
            except (ValueError, TypeError):
                pass

    for field in ('items', 'candidates', 'candidate_list', 'rows', 'list'):
        raw = payload.get(field)
        if isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                day = expected_day_of(entry)
                if not day:
                    continue
                for key_name in ('piece', 'piece_code', 'piece_id', 'code',
                                 'task', 'task_code'):
                    if entry.get(key_name):
                        absorb(entry[key_name], day)

    scalar_day = _top_level_expected_day(payload)
    if scalar_day:
        # 单值期望日作为所有候选的兜底；不覆盖逐项给出的日期。
        mapping.setdefault('*', scalar_day)
    return mapping


def _top_level_expected_day(payload: dict):
    # 顶层的 day/date 是“见证日”，不能误当成客户期望日。
    for name in ('expected_day', 'expect_day', 'expected_date', 'expect_date',
                 'due_day', 'due_date', 'customer_day', 'wish_day', 'hope_day',
                 'wanted_day', 'need_by', '期望日', '客户期望日'):
        if payload.get(name) not in (None, ''):
            return _day_or_none(payload[name])
    return None


def resolve_expected(mapping: dict, piece_code: str, task_code: str, fallback=None):
    return (mapping.get(piece_code) or mapping.get(task_code)
            or mapping.get('*') or _day_or_none(fallback))


def derive_invite_code(payload: dict) -> str:
    code = first_value(payload, INVITE_CODE_ALIASES)
    if code:
        return str(code)
    idem = first_value(payload, ('idempotency_key', 'idem_key', 'request_id', 'key'))
    if idem:
        return 'IDEM-' + sha1(str(idem).encode()).hexdigest()[:24]
    return 'INV-' + uuid4().hex[:12]


def derive_batch_code(payload: dict) -> str:
    code = first_value(payload, BATCH_CODE_ALIASES)
    return str(code) if code else 'WB-' + uuid4().hex[:12]


# ---------------------------------------------------------------- 候选与模型

def live_waiting_tasks(conn):
    """当前仍“有第一签、缺第二签”的贵重石拆装工序（实时扫描）。"""
    piece_rows = {row['code']: row for row in scan(conn, pieces)}
    result = []
    for step in scan(conn, bench_steps):
        if step['operation'] != '镶石拆装':
            continue
        piece = piece_rows.get(step['piece'])
        if piece is None or not piece['stone_count']:
            continue
        if not step['first_witness'] or step['second_witness']:
            continue
        result.append((dict(piece), dict(step)))
    return result


def _model_upper_days(piece: dict, operations: list[dict], backlog: int) -> dict:
    # 与 lead_windows.fit_window 完全相同的现有工期模型入参。
    from domain import learning
    minutes = sum(row['minutes'] for row in operations)
    outcome = learning.calculate({
        'minutes': minutes,
        'mass': piece['mass_g'],
        'stones': piece['stone_count'],
        'backlog': backlog,
    })
    return {
        'minutes': minutes,
        'lower_days': outcome['lower_days'],
        'upper_days': outcome['upper_days'],
        'evidence': outcome,
    }


def _operations_for(conn, piece_code: str) -> list[dict]:
    return [dict(row) for row in scan(conn, bench_steps) if row['piece'] == piece_code]


def build_ranking(conn, day: str | None, backlog: int, mapping: dict,
                  expected_fallback_by_piece: dict | None = None) -> list[dict]:
    fallback = expected_fallback_by_piece or {}
    ranked = []
    witness = parse_day(day, '见证日') if day else None
    for piece, step in live_waiting_tasks(conn):
        expected_day = resolve_expected(mapping, piece['code'], step['code'],
                                        fallback.get(piece['code']))
        modeled = _model_upper_days(piece, _operations_for(conn, piece['code']), backlog)
        upper = modeled['upper_days']
        latest = (witness + timedelta(days=int(upper) - 1)).isoformat() if witness else None
        if expected_day and latest:
            margin = (parse_day(expected_day, '客户期望日') - parse_day(latest)).days
        elif expected_day:
            # 无共同见证日时，用 expected - upper_days 排序；共同日常量不改变次序。
            margin = parse_day(expected_day).toordinal() - int(upper)
        else:
            margin = None
        ranked.append({
            'rank': None,
            'piece': piece['code'],
            'task': step['code'],
            'arrived': piece['arrived'],
            'expected_day': expected_day,
            'witness_day': day,
            'backlog': backlog,
            'mass_g': piece['mass_g'],
            'stone_count': piece['stone_count'],
            **modeled,
            'latest_finish': latest,
            'margin_days': margin,
            'slack_days': margin,
        })
    # 余量少者先；同分按签收先后（ arrived 为 YYYY-MM-DD，可直接比较），编号兜底。
    ranked.sort(key=lambda c: (
        c['margin_days'] is None,
        c['margin_days'] if c['margin_days'] is not None else 0,
        str(c['arrived']),
        c['piece'],
        c['task'],
    ))
    for index, candidate in enumerate(ranked, start=1):
        candidate['rank'] = index
    return ranked


# ---------------------------------------------------------------- 视图别名

def timing_for(margin):
    if margin is None:
        return None, None, None
    if margin > 0:
        return 'early', '早', f'预计早 {margin} 天'
    if margin < 0:
        return 'late', '晚', f'预计晚 {-margin} 天'
    return 'on_time', '准', '预计按期'


def invite_view(row: dict) -> dict:
    data = dict(row)
    margin = data.get('margin_days')
    timing, label, text = timing_for(margin)
    day = data.get('day')
    data.update({
        'piece_code': data.get('piece'),
        'invite_code': data.get('code'),
        'batch_code': data.get('batch'),
        'witness_day': day,
        'slot_day': day,
        'appoint_day': day,
        'date': day,
        'timing': timing or data.get('timing'),
        'timing_label': label or data.get('timing_label'),
        'forecast': text,
        'timing_text': text,
    })
    if margin is not None:
        early = max(margin, 0)
        late = max(-margin, 0)
        data.update({
            'slack_days': margin,
            'buffer_days': margin,
            'remaining_days': margin,
            'delta_days': margin,
            'gap_days': margin,
            'days_ahead_signed': margin,
            'early_days': early,
            'days_early': early,
            'ahead_days': early,
            'late_days': late,
            'days_late': late,
            'delay_days': late,
            'behind_days': late,
            'overdue_days': late,
            'variance_days': -margin,
            'overrun_days': -margin,
            'days_early_or_late': margin,
            'early_or_late': {
                'kind': timing, 'label': label, 'days': abs(margin),
                'signed_days': margin, 'text': text,
            },
        })
    return data


def batch_view(row: dict) -> dict:
    data = dict(row)
    candidates = data.get('candidates') or []
    if isinstance(candidates, str):
        candidates = json.loads(candidates)
    expectations = data.get('expectations') or {}
    if isinstance(expectations, str):
        expectations = json.loads(expectations)
    ordering = data.get('ordering')
    if isinstance(ordering, str):
        ordering = json.loads(ordering)
    code = data.get('code')
    data['candidates'] = candidates
    data['expectations'] = expectations
    data['ordering'] = ordering or [c.get('task') or c.get('piece') for c in candidates]
    data['items'] = candidates
    data['ranking'] = candidates
    data['ranked'] = candidates
    data['order'] = data['ordering']
    data['batch_code'] = code
    data['token'] = data.get('token') or code
    data['status'] = 'ready' if candidates is not None else data.get('state')
    data['candidate_count'] = len(candidates)
    return data


# ---------------------------------------------------------------- 批次开算/恢复

def _get_batch(conn, code: str, lock=False):
    query = select(witness_batches).where(witness_batches.c.code == code)
    if lock:
        query = query.with_for_update()
    row = conn.execute(query).mappings().first()
    return dict(row) if row else None


def open_batch(conn, payload: dict, actor: str | None = None) -> dict:
    code = derive_batch_code(payload)
    existing = _get_batch(conn, code, lock=True)
    if existing is not None:
        # 同编号重试：原批原样返回，绝不重新扫描改写排序。
        return batch_view(existing)

    day = _day_or_none(first_value(payload, DAY_ALIASES))
    if first_value(payload, DAY_ALIASES) not in (None, '') and day is None:
        need(False, '见证日需要 YYYY-MM-DD')
    backlog = int(first_value(payload, ('backlog', 'queue', 'queue_size',
                                        'queue_count', 'orders', 'queued'), 0) or 0)
    need(0 <= backlog <= 24, '当前排队单数须在 0–24')
    mapping = normalize_expectations(payload)

    candidates = build_ranking(conn, day, backlog, mapping)
    ordering = [c['task'] or c['piece'] for c in candidates]
    expectations = {c['piece']: c['expected_day'] for c in candidates if c['expected_day']}
    if mapping:
        expectations.setdefault('_input', mapping)

    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).isoformat()
    row = {
        'code': code,
        'day': day,
        'backlog': backlog,
        'state': 'ready',
        'token': first_value(payload, ('token',)) or code,
        'expectations': expectations,
        'candidates': candidates,
        'ordering': ordering,
        'snapshot': {'day': day, 'backlog': backlog, 'expectations': mapping},
        'result': {'candidate_count': len(candidates)},
        'note': first_value(payload, ('note', 'reason', 'remark')),
        'created_by': actor,
        'created_at': stamp,
    }
    conn.execute(witness_batches.insert().values(**row))
    return batch_view(_get_batch(conn, code))


def resume_batch(conn, code: str, actor: str | None = None) -> dict:
    """中断恢复：接着原批算。已成形的批次直接返回；半成品按冻结快照续算。"""
    row = _get_batch(conn, code, lock=True)
    need(row is not None, f'找不到排约批次 {code}')
    view = batch_view(row)
    if view['candidates']:
        return view
    snap = row.get('snapshot') or {}
    if isinstance(snap, str):
        snap = json.loads(snap)
    mapping = snap.get('expectations') or {}
    candidates = build_ranking(conn, row.get('day') or snap.get('day'),
                               row['backlog'], mapping)
    conn.execute(witness_batches.update().where(witness_batches.c.code == code).values(
        candidates=candidates,
        ordering=[c['task'] or c['piece'] for c in candidates],
        state='ready'))
    return batch_view(_get_batch(conn, code))


# ---------------------------------------------------------------- 确认邀约

def _find_invite(conn, **where):
    conditions = [witness_invites.c[k] == v for k, v in where.items() if v is not None]
    if not conditions:
        return None
    row = conn.execute(select(witness_invites).where(*conditions)).mappings().first()
    return dict(row) if row else None


def _eligible_now(conn, candidate: dict) -> bool:
    task_code = candidate.get('task')
    row = conn.execute(select(bench_steps).where(bench_steps.c.code == task_code)).mappings().first()
    if row is None:
        return False
    step = dict(row)
    piece_row = conn.execute(
        select(pieces).where(pieces.c.code == step['piece'])).mappings().first()
    if piece_row is None:
        return False
    piece = dict(piece_row)
    return (step['operation'] == '镶石拆装'
            and bool(piece['stone_count'])
            and bool(step['first_witness'])
            and not step['second_witness'])


def _recompute_for_day(candidate: dict, day: str) -> dict:
    upper = int(candidate['upper_days'])
    latest = (parse_day(day) + timedelta(days=upper - 1)).isoformat()
    expected = candidate.get('expected_day')
    margin = ((parse_day(expected) - parse_day(latest)).days) if expected else None
    return {'latest_finish': latest, 'margin_days': margin}


def confirm_invite(conn, payload: dict, actor: str | None = None) -> dict:
    explicit_identity = first_value(payload, INVITE_CODE_ALIASES) or first_value(
        payload, ('idempotency_key', 'idem_key', 'request_id', 'Idempotency-Key'))
    identity_provided = explicit_identity not in (None, '')
    code = derive_invite_code(payload)
    batch_ref = first_value(payload, ('batch', 'batch_code', 'batch_no', 'batch_id',
                                      'batch_token', 'run', 'run_code', 'plan',
                                      'plan_code', 'wb', 'token'))
    day = _day_or_none(first_value(payload, DAY_ALIASES))

    # 同邀约编号重试：幂等返回原邀约。
    same_code = _find_invite(conn, code=code)
    if same_code is not None:
        if ((batch_ref is None or same_code['batch'] == str(batch_ref))
                and (day is None or same_code['day'] == day)):
            return invite_view(same_code) | {'idempotent_replay': True}
        need(False, '邀约编号已用于其他排约，请更换编号')

    if conn.dialect.name == 'postgresql':
        conn.execute(text('SELECT pg_advisory_xact_lock(CAST(:k AS bigint))'),
                     {'k': ADVISORY_LOCK_KEY})

    # 锁后再查一次同编号，兼容并发同码重试。
    same_code = _find_invite(conn, code=code)
    if same_code is not None:
        return invite_view(same_code) | {'idempotent_replay': True}

    batch = None
    if batch_ref is not None:
        ref = str(batch_ref)
        batch = _get_batch(conn, ref, lock=True)
        if batch is None:
            found = conn.execute(
                select(witness_batches).where(witness_batches.c.token == ref)
            ).mappings().first()
            batch = dict(found) if found else None
        if batch is None:
            # 显式批次尚不存在：把同一请求视为一键排约，按该编号即时开算原批。
            open_payload = dict(payload)
            open_payload['code'] = ref
            batch = open_batch(conn, open_payload, actor)
    else:
        # 未指定批次时使用最近一个原批；库中还没有批次则用同一请求即时开算，
        # 兼容“直接排约/一键邀约”的单次调用。
        row = conn.execute(
            select(witness_batches).order_by(witness_batches.c.created_at.desc())
        ).mappings().first()
        if row is not None:
            batch = dict(row)
        else:
            batch = open_batch(conn, payload, actor)

    view = batch_view(batch)
    if not view['candidates'] and batch.get('state') not in ('ready', None):
        view = resume_batch(conn, batch['code'], actor)

    effective_day = day or batch.get('day')
    need(bool(effective_day), '请指定邀约见证日（每天一个名额）')
    effective_day = _day_or_none(effective_day, '邀约见证日')

    same_day = _find_invite(conn, day=effective_day)
    if same_day is not None:
        # 无任何稳定身份（无邀约号/幂等键）的同批同日重复提交，按表单重试幂等返回；
        # 只要带了不同的邀约编号/幂等键，就视为另一个人并发抢约，先落账者为准。
        if not identity_provided and same_day['batch'] == batch['code']:
            return invite_view(same_day) | {'idempotent_replay': True}
        need(False, f'{effective_day} 的补第二签名额已落账给 {same_day["piece"]}'
                    f'（邀约 {same_day["code"]}），先落账者为准')

    skipped = []
    chosen = None
    for candidate in view['candidates']:
        if _eligible_now(conn, candidate):
            chosen = candidate
            break
        skipped.append(candidate.get('task') or candidate.get('piece'))
    need(chosen is not None, '原批候选均已补齐双见证，没有可邀约的件')

    metrics = _recompute_for_day(chosen, effective_day)
    margin = metrics['margin_days']
    timing, label, _ = timing_for(margin)
    from datetime import datetime, timezone
    row = {
        'code': code,
        'batch': batch['code'],
        'day': effective_day,
        'piece': chosen['piece'],
        'task': chosen.get('task'),
        'rank_no': chosen.get('rank'),
        'expected_day': chosen.get('expected_day'),
        'upper_days': chosen.get('upper_days'),
        'latest_finish': metrics['latest_finish'],
        'margin_days': margin,
        'timing': timing,
        'timing_label': label,
        'created_by': actor,
        'created_at': datetime.now(timezone.utc).isoformat(),
    }
    try:
        conn.execute(witness_invites.insert().values(**row))
    except Exception as exc:  # 唯一约束兜底：并发竞争的负者/同码并发重试
        if conn.dialect.name == 'postgresql':
            raise
        from sqlalchemy.exc import IntegrityError
        if not isinstance(exc, IntegrityError):
            raise
        same_code_now = _find_invite(conn, code=code)
        if same_code_now is not None:
            return invite_view(same_code_now) | {'idempotent_replay': True}
        existing = _find_invite(conn, day=effective_day)
        if existing is not None:
            need(False, f'{effective_day} 的名额已被 {existing["code"]} 抢先落账，先落账者为准')
        raise
    saved = _find_invite(conn, code=code)
    return invite_view(saved) | {'skipped': skipped, 'batch_view': batch_view(batch)}


def list_invites(conn, day: str | None = None):
    rows = scan(conn, witness_invites)
    if day:
        wanted = _day_or_none(day, '日期')
        rows = [r for r in rows if r['day'] == wanted]
    rows.sort(key=lambda r: (r['day'], r['code']))
    return [invite_view(r) for r in rows]


def list_batches(conn):
    return [batch_view(r) for r in scan(conn, witness_batches)]
