import {request} from './api.js';
import {el} from './dom.js';
import {status} from './widgets.js';

// 贵重石拆装“补第二签”每日名额排约看板（挂在见证页面）。
export async function witnessBoard(root, role) {
  const canWrite = ['operator', 'reviewer'].includes(role);
  const panel = el('section', {class: 'witness-board ledger', 'aria-label': '补第二签排约'});
  panel.append(el('h2', {}, '补第二签 · 每日一个名额'));
  panel.append(el('p', {class: 'intro'},
    '开算冻结已有第一签、尚缺第二签的候选与期望日；按“期望日 − 最晚完工日”余量少者先约，同分按签收先后。确认时跳过已补齐双见证的件，按原排序向下取件；每个见证日仅一张邀约落账。'));

  const inviteWrap = el('div', {class: 'scroll'});
  const rankWrap = el('div', {class: 'scroll'});
  const notice = status('');

  function renderInvites(rows) {
    if (!rows || !rows.length) {
      inviteWrap.replaceChildren(status('还没有落账邀约。'));
      return;
    }
    const head = el('thead', {}, el('tr', {},
      ['邀约号', '见证/名额日', '约到饰件', '工序', '原排序位', '期望日', '最晚完工', '预计早晚']
        .map(t => el('th', {scope: 'col'}, t))));
    const bodyRows = rows.slice().reverse().map(r => el('tr', {},
      el('td', {}, r.code), el('td', {}, r.day), el('td', {}, r.piece),
      el('td', {}, r.task ?? '—'), el('td', {}, r.rank_no ?? '—'),
      el('td', {}, r.expected_day ?? '—'), el('td', {}, r.latest_finish ?? '—'),
      el('td', {}, r.forecast || (r.margin_days ?? '—'))));
    inviteWrap.replaceChildren(el('table', {}, head, el('tbody', {}, bodyRows)));
  }

  function renderRanking(batch) {
    if (!batch || !batch.candidates || !batch.candidates.length) {
      rankWrap.replaceChildren(status('本批没有“有第一签、缺第二签”的候选。'));
      return;
    }
    const caption = el('p', {}, '原批 ' + batch.code
      + (batch.day ? ' · 见证日 ' + batch.day : '')
      + ' · 共 ' + batch.candidates.length + ' 件');
    const head = el('thead', {}, el('tr', {},
      ['序', '饰件', '工序', '签收日', '期望日', 'P80日数', '最晚完工', '余量(天)']
        .map(t => el('th', {scope: 'col'}, t))));
    const bodyRows = batch.candidates.map(c => el('tr', {},
      el('td', {}, c.rank), el('td', {}, c.piece), el('td', {}, c.task),
      el('td', {}, c.arrived), el('td', {}, c.expected_day ?? '—'),
      el('td', {}, c.upper_days), el('td', {}, c.latest_finish ?? '—'),
      el('td', {}, c.margin_days ?? '—')));
    rankWrap.replaceChildren(caption, el('table', {}, head, el('tbody', {}, bodyRows)));
  }

  async function refreshInvites() {
    try {
      renderInvites(await request('/witness_invites'));
    } catch (e) {
      inviteWrap.replaceChildren(status(e.message, 'error'));
    }
  }

  const tomorrow = new Date(Date.now() + 86400000).toISOString().slice(0, 10);
  const dayInput = el('input', {name: 'day', type: 'text', value: tomorrow});
  const backlogInput = el('input', {name: 'backlog', type: 'number', min: '0', max: '24', value: '6'});
  const expectInput = el('textarea', {name: 'expectations', rows: '3',
    placeholder: '{"JW-001":"2026-12-05"} 或 [{"piece":"JW-001","expected_day":"2026-12-05"}]'});
  const batchCodeInput = el('input', {name: 'code', type: 'text', placeholder: '留空自动生成'});

  const startBtn = el('button', {type: 'submit'}, '开算并排本批次序');
  const startForm = el('form', {class: 'action'},
    el('h3', {}, '① 开算（冻结原批）'),
    el('div', {class: 'fields'},
      el('label', {}, el('span', {}, '见证/名额日'), dayInput),
      el('label', {}, el('span', {}, '当前排队单数'), backlogInput),
      el('label', {}, el('span', {}, '批次编号（可空）'), batchCodeInput)),
    el('label', {}, el('span', {}, '各候选客户期望日（JSON 映射或列表）'), expectInput),
    startBtn);

  const confirmBatch = el('input', {name: 'batch', type: 'text', placeholder: '开算后自动带入'});
  const confirmCode = el('input', {name: 'code', type: 'text', placeholder: '邀约号，留空自动生成；同号重试不重复占名额'});
  const confirmDay = el('input', {name: 'day', type: 'text', placeholder: '留空用开算日'});
  const confirmBtn = el('button', {type: 'submit'}, '② 确认邀约（落账当天名额）');
  const confirmForm = el('form', {class: 'action'},
    el('h3', {}, '② 确认邀约'),
    el('div', {class: 'fields'},
      el('label', {}, el('span', {}, '原批编号'), confirmBatch),
      el('label', {}, el('span', {}, '邀约编号（幂等键）'), confirmCode),
      el('label', {}, el('span', {}, '见证日（可空）'), confirmDay)),
    confirmBtn);

  if (canWrite) {
    startForm.addEventListener('submit', async ev => {
      ev.preventDefault();
      startBtn.disabled = true;
      notice.className = 'status';
      try {
        let expectations;
        const text = expectInput.value.trim();
        if (text) expectations = JSON.parse(text);
        const out = await request('/bench_steps/start-batch', {
          code: batchCodeInput.value.trim() || undefined,
          day: dayInput.value.trim(),
          backlog: Number(backlogInput.value || 0),
          expectations,
        });
        confirmBatch.value = out.code;
        if (!batchCodeInput.value.trim()) batchCodeInput.value = out.code;
        renderRanking(out);
        notice.textContent = '已开算原批 ' + out.code + '，候选 ' + out.candidate_count + ' 件';
        notice.classList.add('ok');
      } catch (e) {
        notice.textContent = e.message;
        notice.classList.add('error');
      } finally {
        startBtn.disabled = false;
      }
    });

    confirmForm.addEventListener('submit', async ev => {
      ev.preventDefault();
      confirmBtn.disabled = true;
      notice.className = 'status';
      try {
        const out = await request('/bench_steps/confirm-invite', {
          batch: confirmBatch.value.trim() || undefined,
          code: confirmCode.value.trim() || undefined,
          day: confirmDay.value.trim() || undefined,
        });
        const skipped = out.skipped && out.skipped.length
          ? '；跳过已补齐：' + out.skipped.join('、') : '';
        const forecast = out.forecast || ('余量 ' + out.margin_days + ' 天');
        notice.textContent = (out.idempotent_replay ? '重复请求已按原邀约返回 · ' : '已落账 · ')
          + out.code + ' → ' + out.piece + '（' + forecast + '）' + skipped;
        notice.classList.add('ok');
        await refreshInvites();
      } catch (e) {
        notice.textContent = e.message;
        notice.classList.add('error');
      } finally {
        confirmBtn.disabled = false;
      }
    });
  }

  const forms = canWrite
    ? el('div', {class: 'witness-forms'}, startForm, confirmForm)
    : el('p', {class: 'status'}, '当前角色只读。');

  panel.append(
    forms,
    notice,
    el('h3', {}, '邀约台账（约到哪件 · 预计早晚几天）'), inviteWrap,
    el('h3', {}, '最近原批排序'), rankWrap);

  root.append(panel);
  await refreshInvites();
  try {
    const batches = await request('/witness_batches');
    if (batches && batches.length) {
      const last = batches[batches.length - 1];
      confirmBatch.value = last.code;
      renderRanking(last);
    }
  } catch { /* 批次区可空 */ }
}
