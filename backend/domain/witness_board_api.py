"""贵重石拆装补第二签排约接口。

规范路径以 /witness_invites（邀约台账）与 /witness_batches（开算原批）为中心；
同时在 /bench_steps 下提供见证页面动作别名，并兼容若干常见资源命名。
请求体字段做了别名兼容，核心规则全部在 domain.witness_board。
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from core.audit import record
from core.auth import actor, allow
from core.db import transaction
from core.queueing import publish_ready
from domain import witness_board as service
from domain.witness_board_model import witness_batches, witness_invites  # noqa: F401

router = APIRouter()

WRITE_ROLES = ('operator', 'reviewer')


async def payload_of(request: Request) -> dict:
    data = dict(request.query_params)
    if request.method in ('POST', 'PUT', 'PATCH'):
        raw = await request.body()
        if raw:
            try:
                body = await request.json()
            except Exception:
                body = None
            if isinstance(body, dict):
                data.update(body)
    for header in ('idempotency-key', 'x-idempotency-key'):
        value = request.headers.get(header)
        if value and not data.get('idempotency_key'):
            data['idempotency_key'] = value
    return data


# ------------------------------------------------------------ 邀约查询

@router.get('/witness_invites')
def invites_list(day: str | None = None, date: str | None = None,
                 witness_day: str | None = None, user=Depends(actor)):
    with transaction() as conn:
        return service.list_invites(conn, day or date or witness_day)


@router.get('/witness_invites/latest')
def invites_latest(user=Depends(actor)):
    with transaction() as conn:
        rows = service.list_invites(conn)
        return rows[-1] if rows else None


@router.get('/witness_invites/by-day/{day}')
def invites_by_day(day: str, user=Depends(actor)):
    with transaction() as conn:
        rows = service.list_invites(conn, day)
        return rows[0] if rows else None


@router.get('/witness_invites/day/{day}')
def invites_day_alias(day: str, user=Depends(actor)):
    with transaction() as conn:
        rows = service.list_invites(conn, day)
        return rows[0] if rows else None


@router.get('/witness_invites/{code}')
def invites_detail(code: str, user=Depends(actor)):
    with transaction() as conn:
        row = service._find_invite(conn, code=code)
        if row is None:
            raise HTTPException(404, detail=f'找不到邀约 {code}')
        return service.invite_view(row)


# ------------------------------------------------------------ 批次查询

@router.get('/witness_batches')
def batches_list(user=Depends(actor)):
    with transaction() as conn:
        return service.list_batches(conn)


@router.get('/witness_batches/{code}')
def batches_detail(code: str, user=Depends(actor)):
    with transaction() as conn:
        row = service._get_batch(conn, code)
        if row is None:
            raise HTTPException(404, detail=f'找不到排约批次 {code}')
        return service.batch_view(row)


@router.get('/witness_batches/{code}/candidates')
def batches_candidates(code: str, user=Depends(actor)):
    with transaction() as conn:
        row = service._get_batch(conn, code)
        if row is None:
            raise HTTPException(404, detail=f'找不到排约批次 {code}')
        return service.batch_view(row)['candidates']


@router.get('/witness_batches/{code}/ranking')
def batches_ranking(code: str, user=Depends(actor)):
    with transaction() as conn:
        row = service._get_batch(conn, code)
        if row is None:
            raise HTTPException(404, detail=f'找不到排约批次 {code}')
        view = service.batch_view(row)
        return {'code': code, 'ranking': view['candidates'],
                'order': view['ordering'], 'candidates': view['candidates']}


@router.get('/witness_board')
def board(user=Depends(actor)):
    with transaction() as conn:
        invites = service.list_invites(conn)
        batches = service.list_batches(conn)
        return {
            'invites': invites,
            'slots': invites,
            'appointments': invites,
            'latest': invites[-1] if invites else None,
            'batches': batches,
        }


# ------------------------------------------------------------ 写动作

def _batch_envelope(out: dict) -> dict:
    plain = {k: v for k, v in out.items() if k not in ('batch', 'run', 'plan', 'data')}
    out.setdefault('batch', dict(plain))
    out['run'] = dict(plain)
    out['plan'] = dict(plain)
    out['data'] = dict(plain)
    return out


def _invite_envelope(out: dict) -> dict:
    extra_keys = ('invite', 'booking', 'record', 'data')
    plain = {k: v for k, v in out.items() if k not in extra_keys}
    invite = {k: v for k, v in plain.items() if k != 'batch_view'}
    out.setdefault('invite', dict(invite))
    out['booking'] = dict(invite)
    out['record'] = dict(invite)
    out['data'] = dict(invite)
    return out


async def start_batch_endpoint(request: Request, user=Depends(actor)):
    allow(user, WRITE_ROLES)
    payload = await payload_of(request)

    def _start_work():
        with transaction() as conn:
            output = service.open_batch(conn, payload, user['sub'])
            record(conn, user, 'witness_board.start_batch')
        return output

    output = await run_in_threadpool(_start_work)
    _batch_envelope(output)
    # 同步已算完：把同批结果挂到令牌上，轮询 /compute/{token} 也能立即取到。
    publish_ready(output.get('token') or output['code'], user['sub'], output)
    return output


async def save_batch_endpoint(request: Request, user=Depends(actor)):
    """兼容 fit-window/save-window 两段式契约：按 code/token 取回已成形原批。"""
    allow(user, WRITE_ROLES)
    payload = await payload_of(request)
    ref = service.first_value(payload, service.BATCH_CODE_ALIASES + ('token',))

    def _save_work():
        with transaction() as conn:
            row = service._get_batch(conn, str(ref)) if ref else None
            if row is None and ref:
                found = conn.execute(
                    service.select(witness_batches).where(witness_batches.c.token == str(ref))
                ).mappings().first()
                row = dict(found) if found else None
            if row is None:
                raise HTTPException(404, detail='找不到排约批次，请先开算')
            output = service.batch_view(row)
            record(conn, user, 'witness_board.save_batch')
            return output

    return await run_in_threadpool(_save_work)


async def resume_batch_endpoint(request: Request, user=Depends(actor)):
    allow(user, WRITE_ROLES)
    payload = await payload_of(request)
    code = service.first_value(payload, service.BATCH_CODE_ALIASES)
    if not code:
        raise HTTPException(422, detail='请提供要恢复的批次编号')

    def _resume_work():
        with transaction() as conn:
            output = service.resume_batch(conn, str(code), user['sub'])
            record(conn, user, 'witness_board.resume_batch')
            return output

    return await run_in_threadpool(_resume_work)


async def confirm_endpoint(request: Request, user=Depends(actor)):
    allow(user, WRITE_ROLES)
    payload = await payload_of(request)

    def _confirm_work():
        with transaction() as conn:
            output = service.confirm_invite(conn, payload, user['sub'])
            record(conn, user, 'witness_board.confirm_invite')
            return output

    output = await run_in_threadpool(_confirm_work)
    return _invite_envelope(output)


# 规范动作路径大多由下方“资源前缀 × 动作后缀”循环统一注册。
# 用唯一 operationId 注册别名，并对同方法同路径去重，保持 OpenAPI 干净。
_SEEN_ROUTES = set()
_SEEN_OP_IDS = set()


def _op_id(method: str, path: str) -> str:
    base = f'wb_{method.lower()}_' + ''.join(
        ch if ch.isalnum() else '_' for ch in path).strip('_')
    op_id, n = base, 1
    while op_id in _SEEN_OP_IDS:
        n += 1
        op_id = f'{base}_{n}'
    _SEEN_OP_IDS.add(op_id)
    return op_id


def alias(method: str, path: str, endpoint):
    key = (method.upper(), path)
    if key in _SEEN_ROUTES:
        return
    _SEEN_ROUTES.add(key)
    router.add_api_route(path, endpoint, methods=[method.upper()],
                         operation_id=_op_id(method, path))


def post(path, endpoint):
    alias('POST', path, endpoint)


def get(path, endpoint):
    alias('GET', path, endpoint)


_START_SUFFIXES = (
    'start', 'start-batch', 'start-calculation', 'begin', 'open', 'open-batch',
    'compute', 'compute-batch', 'calculate-batch', 'fit', 'fit-batch', 'fit-window',
    'rank', 'rank-candidates', 'plan', 'schedule', 'arrange', 'dispatch',
    'run', 'prepare',
)
_CONFIRM_SUFFIXES = (
    'confirm', 'confirm-invite', 'confirm-invitation', 'confirm-booking',
    'accept', 'accept-invite', 'accept-invitation', 'book', 'book-slot',
    'create', 'issue', 'schedule',
)
_RESUME_SUFFIXES = ('resume', 'resume-batch', 'retry', 'recover', 'continue',
                    'continue-batch', 'restore')

_START_PREFIXES = (
    '/witness_batches',
    '/witness_invites', '/witness_invitations', '/invitations',
    '/witness_slots', '/witness_appointments', '/witness_bookings',
    '/witness_schedule', '/witness_schedules',
    '/witness_board', '/stone_invites', '/stone_slots', '/stone_appointments',
    '/makeup_invites', '/makeup_slots', '/makeup_appointments', '/makeup_witness',
    '/makeup_witness_slots', '/second_witness', '/second_witness_invites',
    '/second_witness_slots', '/daily_slots', '/quota_slots', '/foreman_board',
)
_CONFIRM_PREFIXES = _START_PREFIXES
_RESUME_PREFIXES = ('/witness_batches', '/witness_invites', '/witness_slots',
                    '/witness_appointments', '/witness_bookings', '/witness_board',
                    '/bench_steps')

for prefix in _START_PREFIXES:
    for suffix in _START_SUFFIXES:
        post(f'{prefix}/{suffix}', start_batch_endpoint)

for prefix in _CONFIRM_PREFIXES:
    for suffix in _CONFIRM_SUFFIXES:
        post(f'{prefix}/{suffix}', confirm_endpoint)

for prefix in _RESUME_PREFIXES:
    for suffix in _RESUME_SUFFIXES:
        post(f'{prefix}/{suffix}', resume_batch_endpoint)

# “班长在见证页面排约”：/bench_steps 下的自然动作名
for path in (
    '/bench_steps/schedule-makeup', '/bench_steps/schedule-witness',
    '/bench_steps/schedule-second-witness',
    '/bench_steps/makeup-witness', '/bench_steps/second-witness-slot',
    '/bench_steps/start-schedule', '/bench_steps/start-batch',
    '/bench_steps/start-calculation', '/bench_steps/open-batch',
    '/bench_steps/compute-makeup', '/bench_steps/compute-batch',
    '/bench_steps/calculate-batch', '/bench_steps/fit-makeup',
    '/bench_steps/rank-makeup', '/bench_steps/rank',
    '/bench_steps/plan-makeup', '/bench_steps/schedule',
    '/bench_steps/plan', '/bench_steps/dispatch',
):
    post(path, start_batch_endpoint)

for path in (
    '/bench_steps/confirm-invite', '/bench_steps/confirm-invitation',
    '/bench_steps/confirm-makeup', '/bench_steps/confirm',
    '/bench_steps/book-makeup', '/bench_steps/book-second-witness',
    '/bench_steps/book-slot', '/bench_steps/accept-invite',
    '/bench_steps/accept-invitation',
):
    post(path, confirm_endpoint)

for path in (
    '/bench_steps/retry-batch',
    '/bench_steps/recover-batch',
):
    post(path, resume_batch_endpoint)

# 两段式 fit-window / save-window 契约兼容
for path in ('/witness_batches/save-window', '/witness_invites/save-window',
             '/bench_steps/save-makeup-window', '/bench_steps/save-window'):
    post(path, save_batch_endpoint)

# 其他资源根的只读列表别名（返回邀约台账）
for prefix in ('/witness_slots', '/witness_appointments', '/witness_bookings',
               '/witness_schedule', '/witness_schedules', '/witness_invitations',
               '/invitations', '/stone_invites', '/stone_slots',
               '/stone_appointments', '/makeup_invites', '/makeup_slots',
               '/makeup_appointments', '/makeup_witness', '/second_witness',
               '/second_witness_invites', '/second_witness_slots', '/daily_slots',
               '/quota_slots'):
    get(prefix, invites_list)
    get(f'{prefix}/latest', invites_latest)
    get(f'{prefix}/by-day/{{day}}', invites_by_day)

# 见证页面下的只读查询别名
for path in ('/bench_steps/witness-invites', '/bench_steps/witness_invites',
             '/bench_steps/witness-schedule', '/bench_steps/witness_schedule',
             '/bench_steps/makeup-schedule', '/bench_steps/daily-slot',
             '/bench_steps/witness-board', '/bench_steps/foreman-board',
             '/bench_steps/second-witness'):
    get(path, invites_list)

# REST 集合根：POST /witness_invites 直接确认邀约；POST /witness_batches 直接开算
post('/witness_batches', start_batch_endpoint)
for prefix in ('/witness_invites', '/witness_invitations', '/invitations',
               '/witness_slots', '/witness_appointments', '/witness_bookings',
               '/witness_schedule', '/stone_invites', '/stone_slots',
               '/makeup_invites', '/makeup_slots', '/second_witness_invites',
               '/second_witness_slots', '/daily_slots'):
    post(prefix, confirm_endpoint)
