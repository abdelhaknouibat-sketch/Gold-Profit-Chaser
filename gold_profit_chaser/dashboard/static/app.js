const $ = (id) => document.getElementById(id);
let latestSnapshot = null;
let toastTimer = null;

function text(id, value) {
  const node = $(id);
  if (node) node.textContent = (value === null || value === undefined || value === '') ? '—' : String(value);
}

function setTag(id, label, kind = 'muted') {
  const node = $(id);
  if (!node) return;
  node.textContent = label;
  node.className = 'tag tag-' + kind;
}

function shortDate(value) {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toISOString().replace('T', ' ').slice(0, 19) + 'Z';
}

function num(value, digits = 2) {
  if (value === null || value === undefined || value === '' || !Number.isFinite(Number(value))) return '—';
  return Number(value).toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function toast(message, error = false) {
  const node = $('toast');
  node.textContent = message;
  node.style.borderColor = error ? 'rgba(223, 84, 97, 0.6)' : 'rgba(212, 168, 67, 0.5)';
  node.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove('show'), 4200);
}

async function api(path, body) {
  const options = body === undefined
    ? { headers: { Accept: 'application/json' } }
    : { method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json' }, body: JSON.stringify(body) };
  const response = await fetch(path, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.message || `Request failed (${response.status})`);
  return payload;
}

function renderChecklist(id, checks, emptyText) {
  const list = $(id);
  list.replaceChildren();
  if (!checks || !checks.length) {
    const li = document.createElement('li');
    li.className = 'checklist-empty';
    li.textContent = emptyText;
    list.append(li);
    return;
  }
  for (const c of checks) {
    const li = document.createElement('li');
    li.className = 'checklist-item';
    const badge = document.createElement('span');
    badge.className = 'check-badge ' + (c.passed ? 'check-pass' : 'check-fail');
    badge.textContent = c.passed ? '✓' : '×';
    const mid = document.createElement('div');
    const lbl = document.createElement('div');
    lbl.className = 'check-label';
    lbl.textContent = c.label;
    const req = document.createElement('div');
    req.className = 'check-req';
    req.textContent = c.requirement || '';
    mid.append(lbl, req);
    const val = document.createElement('div');
    val.className = 'check-val';
    val.textContent = c.value || '—';
    li.append(badge, mid, val);
    list.append(li);
  }
}

function renderTable(id, rows, columns, emptyText) {
  const body = $(id);
  body.replaceChildren();
  if (!rows || !rows.length) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = columns.length;
    td.className = 'empty-cell';
    td.textContent = emptyText;
    tr.append(td);
    body.append(tr);
    return;
  }
  for (const row of rows) {
    const tr = document.createElement('tr');
    for (const column of columns) {
      const td = document.createElement('td');
      const value = column.value(row);
      td.textContent = (value === null || value === undefined || value === '') ? '—' : String(value);
      if (column.className) {
        td.className = typeof column.className === 'function' ? column.className(row) : column.className;
      }
      tr.append(td);
    }
    body.append(tr);
  }
}

function updateCountdown() {
  const target = latestSnapshot && latestSnapshot.next_cycle_at;
  const status = latestSnapshot && latestSnapshot.system_status;
  if (!target || status !== 'Running') {
    text('next-countdown', status === 'Paused' ? 'Paused' : '—');
    return;
  }
  const diffSec = Math.round((new Date(target).getTime() - Date.now()) / 1000);
  if (Number.isNaN(diffSec)) {
    text('next-countdown', '—');
  } else if (diffSec <= 0) {
    text('next-countdown', 'Evaluating now…');
  } else {
    const m = Math.floor(diffSec / 60);
    const s = diffSec % 60;
    text('next-countdown', `in ${m}m ${String(s).padStart(2, '0')}s`);
  }
}

function render(data) {
  latestSnapshot = data;
  $('offline-banner').classList.add('hidden');

  const status = data.system_status || 'Stopped';
  text('system-status', status);
  text('mode-label', data.mode || 'GPC Strategy Engine');
  text('control-message', data.control_message || '—');
  const statusDot = $('status-dot');
  statusDot.className = 'status-dot status-' + status.toLowerCase();

  // Control buttons strictly match 7-state lifecycle
  const isActive = status === 'Running' || status === 'Connecting' || status === 'Initializing' || status === 'Paused';
  $('start-btn').disabled = isActive || status === 'Stopping';
  $('pause-btn').disabled = status !== 'Running';
  $('resume-btn').disabled = status !== 'Paused';
  $('stop-btn').disabled = status === 'Stopped' || status === 'Stopping';

  // Error banner
  const errBanner = $('error-banner');
  if (data.last_error) {
    text('error-banner-text', data.last_error);
    errBanner.classList.remove('hidden');
  } else {
    errBanner.classList.add('hidden');
  }

  // GoldPilot contract notice
  const contract = data.signal_contract || {};
  const contractBanner = $('contract-banner');
  if (contract.verified) {
    contractBanner.classList.add('hidden');
  } else {
    text('contract-banner-text', contract.status || 'GoldPilot contract pending verification; Telegram signal delivery is blocked.');
    contractBanner.classList.remove('hidden');
  }

  // Market & MT5 panel
  const mt5 = Boolean(data.mt5_connected);
  setTag('mt5-tag', mt5 ? 'CONNECTED' : 'DISCONNECTED', mt5 ? 'ok' : (status === 'Error' ? 'err' : 'muted'));
  text('price', data.price !== null && data.price !== undefined ? num(data.price, 2) : '—');
  text('bid', data.bid !== null && data.bid !== undefined ? num(data.bid, 2) : '—');
  text('ask', data.ask !== null && data.ask !== undefined ? num(data.ask, 2) : '—');
  text('spread-pts', data.spread_points !== null && data.spread_points !== undefined ? `${num(data.spread_points, 1)} pts` : '—');
  text('broker-server', (data.broker || data.server) ? `${data.broker || '—'} / ${data.server || '—'}` : '—');
  text('market-availability', data.market_data_available ? `Fresh (${data.market_data_source || 'MT5 LIVE'})` : (data.market_data_source === 'NO FEED' ? 'No feed' : 'Stale / Unavailable'));
  text('market-timestamp', shortDate(data.market_timestamp));
  if (data.broker_offset_seconds !== null && data.broker_offset_seconds !== undefined) {
    const hrs = (Number(data.broker_offset_seconds) / 3600).toFixed(2);
    text('broker-offset', `UTC${Number(hrs) >= 0 ? '+' : ''}${hrs}h (${data.broker_offset_source || '—'})`);
  } else {
    text('broker-offset', '—');
  }
  const ss = data.series_summary;
  text('derived-counts', ss ? `M1:${ss.m1_count} · M15:${ss.m15_count} · H1:${ss.h1_count}` : '—');
  const dq = data.data_quality;
  if (dq) {
    text('data-quality-summary', dq.is_valid ? `OK (age ${dq.latest_age_seconds ?? 0}s)` : (dq.errors && dq.errors[0]) || 'Invalid');
  } else {
    text('data-quality-summary', '—');
  }
  const offsetWarn = $('offset-warning');
  if (data.broker_offset_warning) {
    offsetWarn.textContent = data.broker_offset_warning;
    offsetWarn.classList.remove('hidden');
  } else {
    offsetWarn.classList.add('hidden');
  }

  // Schedule & latest signal
  const evalLabel = data.strategy_evaluation || 'Idle';
  const evalKind = evalLabel.includes('BUY') || evalLabel.includes('SELL') ? 'gold'
    : evalLabel === 'Invalid Data' ? 'err'
    : evalLabel === 'Paused' ? 'warn' : 'muted';
  setTag('evaluation-tag', evalLabel.toUpperCase(), evalKind);
  text('last-analysis', shortDate(data.last_successful_analysis_at || data.analysis_timestamp));
  text('next-cycle', shortDate(data.next_cycle_at));
  text('cycle-meta', `${data.cycle_count ?? 0}${data.duration_ms ? ` (${num(data.duration_ms, 0)} ms)` : ''}`);
  text('active-setups', data.active_setups_count ?? 0);
  text('signal-reason', data.signal_reason || '—');
  updateCountdown();

  const ls = data.latest_signal;
  if (ls) {
    const dKind = ls.delivery_status === 'SENT' ? 'ok' : (ls.delivery_status === 'FAILED' || ls.delivery_status === 'DELIVERY_UNKNOWN' ? 'err' : 'warn');
    setTag('latest-signal-delivery', ls.delivery_status || 'PENDING', dKind);
    text('latest-signal-body', `${ls.symbol || 'GOLD'} ${ls.direction} @ ${num(ls.reference_price ?? ls.entry_price, 2)} | ${ls.setup_id || ''} | ${shortDate(ls.confirmation_time_utc || ls.timestamp)}`);
  } else {
    setTag('latest-signal-delivery', 'NONE', 'muted');
    text('latest-signal-body', 'No trading signal recorded yet.');
  }

  // Indicators
  const ind = data.indicators || {};
  const trend = data.trend || 'Unavailable';
  setTag('trend-tag', trend.toUpperCase(), trend === 'Bullish' ? 'ok' : (trend === 'Bearish' ? 'err' : 'muted'));
  text('h1-close', num(ind.h1_close, 2));
  text('h1-ema50', num(ind.h1_ema50 ?? ind.EMA50, 2));
  text('h1-ema200', num(ind.h1_ema200 ?? ind.EMA200, 2));
  text('m15-ema20', num(ind.m15_ema20 ?? ind.EMA20, 2));
  text('m15-rsi14', num(ind.m15_rsi14 ?? ind.RSI14, 2));
  text('m15-atr14', num(ind.m15_atr14 ?? ind.ATR14, 3));

  // Checklists
  const buyChecks = data.buy_checks || [];
  const sellChecks = data.sell_checks || [];
  const buyPassed = buyChecks.filter((c) => c.passed).length;
  const sellPassed = sellChecks.filter((c) => c.passed).length;
  setTag('buy-summary-tag', buyChecks.length ? `${buyPassed}/${buyChecks.length}` : '—', buyChecks.length && buyPassed === buyChecks.length ? 'ok' : 'muted');
  setTag('sell-summary-tag', sellChecks.length ? `${sellPassed}/${sellChecks.length}` : '—', sellChecks.length && sellPassed === sellChecks.length ? 'err' : 'muted');
  renderChecklist('buy-checklist', buyChecks, data.buy_conditions || 'Awaiting first strategy evaluation.');
  renderChecklist('sell-checklist', sellChecks, data.sell_conditions || 'Awaiting first strategy evaluation.');

  // Telegram
  const tgConfig = data.telegram_config || {};
  const configured = Boolean(data.telegram_configured || tgConfig.configured);
  const tgStatus = data.telegram_status || (configured ? 'Configured' : 'Not configured');
  const tgKind = tgStatus.toLowerCase().includes('connected') ? 'ok' : (tgStatus.toLowerCase().includes('fail') || tgStatus.toLowerCase().includes('unknown') ? 'err' : (configured ? 'warn' : 'muted'));
  setTag('telegram-tag', configured ? tgStatus.toUpperCase() : 'NOT CONFIGURED', tgKind);
  text('telegram-status', tgStatus);
  text('telegram-chat', data.telegram_chat_id || tgConfig.chat_id);
  text('credential-storage', tgConfig.persistent_storage ? 'Windows DPAPI (encrypted)' : 'Environment variables');
  text('telegram-attempt', shortDate(data.telegram_last_attempt_at));
  text('telegram-result', data.telegram_last_result);
  const st = data.telegram_stats || {};
  text('telegram-stats', `${st.sent ?? 0} / ${st.failed ?? 0} / ${st.unknown ?? 0}`);
  if (configured && !$('chat-id').value) $('chat-id').placeholder = tgConfig.chat_id || 'Configured';

  // Tables
  renderTable('signals-table', data.signals, [
    { value: (r) => r.setup_id || '—', className: 'mono' },
    { value: (r) => r.direction, className: (r) => r.direction === 'BUY' ? 'direction-buy' : 'direction-sell' },
    { value: (r) => num(r.reference_price ?? r.entry_price, 2), className: 'mono' },
    { value: (r) => shortDate(r.confirmation_time_utc || r.timestamp), className: 'mono' },
    { value: (r) => r.delivery_status || 'PENDING' },
    { value: (r) => r.reassessment_status ? `${r.reassessment_status} (${r.reassessment_count || 0})` : (r.active ? 'Monitoring' : '—') },
    { value: (r) => r.reason || '' },
  ], 'No signals recorded yet.');

  renderTable('analysis-table', data.analysis_history, [
    { value: (r) => shortDate(r.timestamp), className: 'mono' },
    { value: (r) => r.evaluation || r.status },
    { value: (r) => r.trend || '—' },
    { value: (r) => Array.isArray(r.buy_conditions) ? `${r.buy_conditions.filter((x) => x.passed).length}/${r.buy_conditions.length}` : (r.buy_conditions || '—'), className: 'mono' },
    { value: (r) => Array.isArray(r.sell_conditions) ? `${r.sell_conditions.filter((x) => x.passed).length}/${r.sell_conditions.length}` : (r.sell_conditions || '—'), className: 'mono' },
    { value: (r) => r.duration_ms !== null && r.duration_ms !== undefined ? `${num(r.duration_ms, 0)} ms` : '—', className: 'mono' },
    { value: (r) => r.reason || '' },
  ], 'No evaluation history yet.');

  renderTable('reassessments-table', data.reassessments, [
    { value: (r) => shortDate(r.timestamp_utc), className: 'mono' },
    { value: (r) => r.setup_id, className: 'mono' },
    { value: (r) => r.status },
    { value: (r) => r.summary },
  ], 'No 10-minute reassessments recorded yet.');

  renderTable('logs-table', data.logs, [
    { value: (r) => shortDate(r.timestamp), className: 'mono' },
    { value: (r) => r.level, className: (r) => 'level-' + String(r.level || '').toLowerCase() },
    { value: (r) => r.message },
  ], 'No diagnostic logs yet.');

  text('last-updated', 'Updated ' + shortDate(data.updated_at));
}

async function refresh() {
  try {
    render(await api('/api/status'));
  } catch (err) {
    $('offline-banner').classList.remove('hidden');
  }
}

async function control(action) {
  try {
    const result = await api('/api/control/' + action, {});
    toast(result.message || `Action '${action}' accepted.`);
    await refresh();
  } catch (err) {
    toast(err.message, true);
    await refresh();
  }
}

$('start-btn').addEventListener('click', () => control('start'));
$('pause-btn').addEventListener('click', () => control('pause'));
$('resume-btn').addEventListener('click', () => control('resume'));
$('stop-btn').addEventListener('click', () => control('stop'));
$('refresh-btn').addEventListener('click', refresh);

$('check-telegram-btn').addEventListener('click', async () => {
  try {
    const result = await api('/api/telegram/check', {});
    toast(result.message || 'Checked.', !result.ok);
    await refresh();
  } catch (err) {
    toast(err.message, true);
  }
});

$('test-telegram-btn').addEventListener('click', async () => {
  try {
    const result = await api('/api/telegram/test', {});
    toast(result.message || 'Sent.', !result.ok);
    await refresh();
  } catch (err) {
    toast(err.message, true);
  }
});

$('telegram-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const token = $('bot-token').value.trim();
  const chat = $('chat-id').value.trim();
  if (!token || !chat) {
    toast('Enter both Bot Token and Chat ID.', true);
    return;
  }
  try {
    const result = await api('/api/settings/telegram', { bot_token: token, chat_id: chat });
    $('bot-token').value = '';
    text('telegram-form-note', result.message || 'Credentials saved securely.');
    toast(result.message || 'Credentials saved securely.');
    await refresh();
  } catch (err) {
    text('telegram-form-note', err.message);
    toast(err.message, true);
  }
});

document.querySelectorAll('[data-tab]').forEach((button) => {
  button.addEventListener('click', () => {
    document.querySelectorAll('[data-tab]').forEach((b) => b.classList.toggle('active', b === button));
    document.querySelectorAll('.tab-panel').forEach((panel) => panel.classList.toggle('active', panel.id === button.dataset.tab));
  });
});

refresh();
setInterval(refresh, 2000);
setInterval(updateCountdown, 1000);
