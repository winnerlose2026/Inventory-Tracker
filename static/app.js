// -------------------------------------------------------------------------
// State
// -------------------------------------------------------------------------
let currentPage = 'inventory';
let editingName = null;   // null = add mode, string = edit mode
let txnType = 'use';      // 'use' | 'restock'
let txnItemName = '';
let warehouseCatalog = {}; // { "Cheney Brothers": [...], "US Foods": [...] }
let inventoryCache = [];   // last-loaded inventory list, used for Edit lookups

function findCachedItem(name) {
  return inventoryCache.find(i => i.name === name);
}

async function ensureWarehouses() {
  if (Object.keys(warehouseCatalog).length) return warehouseCatalog;
  warehouseCatalog = await api('/api/warehouses');
  return warehouseCatalog;
}

function populateWarehouseSelect(selectEl, distributor, selected = '', includeAll = false) {
  const options = [];
  if (includeAll) options.push('<option value="">All warehouses</option>');
  else options.push('<option value="">—</option>');
  const list = distributor ? (warehouseCatalog[distributor] || [])
                           : [].concat(...Object.values(warehouseCatalog));
  for (const wh of list) {
    options.push(`<option value="${escHtml(wh)}" ${wh === selected ? 'selected' : ''}>${escHtml(wh)}</option>`);
  }
  selectEl.innerHTML = options.join('');
}


async function onFormDistributorChange() {
  await ensureWarehouses();
  populateWarehouseSelect(
    document.getElementById('f-warehouse'),
    document.getElementById('f-distributor').value,
    '',
    false
  );
}

// -------------------------------------------------------------------------
// Navigation
// -------------------------------------------------------------------------
function showPage(page) {
  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
  document.getElementById('page-' + page).classList.add('active');
  // Called from a nav item's onclick; highlight that item. Without a click
  // (a programmatic call) fall back to the nav item that opens this page.
  const ev = window.event;
  const nav = (ev && ev.currentTarget && ev.currentTarget.classList && ev.currentTarget.classList.contains('nav-item'))
    ? ev.currentTarget
    : document.querySelector(`.nav-item[onclick="showPage('${page}')"]`);
  if (nav) nav.classList.add('active');
  currentPage = page;
  refresh(page);
}

function refresh(page) {
  refreshHealthBanner();
  if (page === 'inventory') loadInventory();
  else if (page === 'usage') loadUsage();
  else if (page === 'report') loadReport();
  else if (page === 'pending-pos') loadPendingPOs();
  else if (page === 'freight') { loadFreight(); loadFreightLeadTimes(); }
  else if (page === 'production') { loadProduction(); loadQuality(); }
  else if (page === 'planner') loadProductionGuide();
  else if (page === 'traceability') initTraceability();
  else if (page === 'history') loadHistory();
  else if (page === 'activity') loadActivity();
}

function distributorBadge(name) {
  if (!name) return '<span style="color:var(--muted)">—</span>';
  const cls = name === 'Cheney Brothers' ? 'badge-cheney'
            : name === 'US Foods' ? 'badge-yellow'
            : name === 'Chefs Warehouse' ? 'badge-violet'
            : 'badge-purple';
  return `<span class="badge ${cls}">${escHtml(name)}</span>`;
}

// -------------------------------------------------------------------------
// Toast
// -------------------------------------------------------------------------
function toast(msg, type = 'success') {
  const el = document.createElement('div');
  el.className = `toast-msg ${type}`;
  el.textContent = msg;
  // An error must be readable before it goes: it stays three times as long
  // and a click dismisses it.
  el.title = 'Click to dismiss';
  el.addEventListener('click', () => el.remove());
  document.getElementById('toast').appendChild(el);
  setTimeout(() => el.remove(), (type === 'error' || type === 'warn') ? 10000 : 3500);
}

// The words to show a person for a thrown error (no "Error: " prefix).
function errText(e) {
  if (!e) return 'unknown error';
  if (typeof e === 'string') return e;
  return e.message || String(e);
}

// Run fn() with a button disabled, so a second click (or Enter) while the
// POST is in flight cannot send it twice. `btn` is an element or an id; if
// it is already busy the call is dropped.
async function withBusy(btn, fn) {
  const el = (typeof btn === 'string') ? document.getElementById(btn) : btn;
  if (el && el.dataset.busy === '1') return undefined;
  if (el) {
    el.dataset.busy = '1';
    el.disabled = true;
    el.classList.add('is-busy');
  }
  try {
    return await fn();
  } finally {
    if (el) {
      delete el.dataset.busy;
      el.disabled = false;
      el.classList.remove('is-busy');
    }
  }
}

// A fresh id per submit: the server uses it to drop a repeated request
// (double click, retry after a timeout) instead of booking it twice.
function newRequestId() {
  try { if (window.crypto && crypto.randomUUID) return crypto.randomUUID(); } catch (e) { /* fall through */ }
  return 'r-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
}

// Anything that still escapes a try/catch is shown, not swallowed. Before
// this, a failed save in an async onclick handler left the page looking as
// if it had worked.
window.addEventListener('unhandledrejection', ev => {
  const e = ev.reason;
  if (e && e.silent) return;
  console.error('Unhandled error:', e);
  toast('Something went wrong: ' + errText(e), 'error');
});

// -------------------------------------------------------------------------
// API helpers — auth is handled by the Flask session cookie (set when the
// user signs in at /login). Browsers attach it automatically, so there's no
// X-Inventory-Token header to manage from the page anymore.
// -------------------------------------------------------------------------
function authHeaders() {
  return { 'Content-Type': 'application/json' };
}

// Thrown by api() when the server said no. `status` is the HTTP status and
// `body` the parsed JSON (when there was one), for callers that need details
// such as a 409's `current` item.
class ApiError extends Error {
  constructor(message, status, body) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
  }
}

// api() THROWS when the request did not succeed: a non-2xx status, or a JSON
// body that says {ok:false}. It used to hand the error body back as if it
// were data, so every caller that did not check `.ok` -- most of the writes
// -- showed a green "Saved" toast for a change the server had refused.
//
// opts.raw = true restores the old behaviour for the few callers that read
// details out of an error body themselves (a JSON body is returned as-is
// whatever the status).
async function api(url, method = 'GET', body = null, opts = {}) {
  const fopts = {
    method,
    headers: authHeaders(),
    credentials: 'same-origin', // ensure session cookie is sent
  };
  if (body) fopts.body = JSON.stringify(body);
  let r;
  try {
    r = await fetch(url, fopts);
  } catch (e) {
    throw new ApiError('Could not reach the server (check your connection and try again).', 0, null);
  }
  if (r.status === 401) {
    // Session expired or never existed — bounce to the login page,
    // preserving the current page so we land back here after signing in.
    toast('Session expired. Redirecting to sign-in…', 'error');
    setTimeout(() => {
      const next = encodeURIComponent(location.pathname + location.search);
      location.href = '/login?next=' + next;
    }, 800);
    const err = new ApiError('Session expired — signing in again.', 401, null);
    err.silent = true;      // already told the user; don't toast it twice
    throw err;
  }
  // Never call r.json() blind. A Render 502, a Flask 500 traceback page, an
  // nginx error page or an empty body are all non-JSON, and parsing them threw
  //   SyntaxError: Unexpected token '<' ... is not valid JSON
  // which told the operator nothing about what actually failed and masked
  // every 5xx behind a "json error" toast. (Reported against the Pending POs
  // ship-date box, 2026-08-03.)
  const raw = await r.text();
  const ctype = (r.headers.get('content-type') || '').toLowerCase();
  if (ctype.includes('json') && raw.trim()) {
    let data, parsed = false;
    try {
      data = JSON.parse(raw);
      parsed = true;
    } catch (e) {
      // Content-Type lied, or the body was truncated mid-flight.
    }
    if (parsed) {
      if (opts.raw) return data;
      const saysNo = data && typeof data === 'object' && !Array.isArray(data) && data.ok === false;
      if (!r.ok || saysNo) {
        let msg = data && (data.error || data.message);
        if (msg && typeof msg !== 'string') msg = JSON.stringify(msg);
        if (!msg) msg = `The server refused the request (HTTP ${r.status}).`;
        throw new ApiError(msg, r.status, data);
      }
      return data;
    }
  }
  if (r.ok && !raw.trim()) return {};   // 204 / empty success
  // Plain text of the error page via the browser's own parser (no scripts run
  // in a DOMParser document); a regex tag filter misses forms like
  // </script > (CodeQL js/bad-tag-filter).
  let snippet = '';
  try {
    const doc = new DOMParser().parseFromString(raw, 'text/html');
    doc.querySelectorAll('script, style').forEach(el => el.remove());
    snippet = (doc.body ? doc.body.textContent : '') || '';
  } catch (_) {
    snippet = '';
  }
  snippet = snippet.replace(/\s+/g, ' ').trim().slice(0, 180);
  const where = `${method} ${url}`;
  const status = `HTTP ${r.status}${r.statusText ? ' ' + r.statusText : ''}`;
  if (r.status === 502 || r.status === 503 || r.status === 504) {
    throw new ApiError(`${where} -> ${status}. The server is restarting or `
      + `overloaded; wait a few seconds and retry.`, r.status, null);
  }
  throw new ApiError(`${where} -> ${status} (non-JSON response)`
    + (snippet ? `: ${snippet}` : ''), r.status, null);
}

// -------------------------------------------------------------------------
// Page loads: one wrapper for every tab's data load.
//
// A failed read used to leave the tab showing whatever it had (or nothing)
// with no sign anything was wrong. loadPage() keeps the last good render on
// screen, shows a red bar saying the data is old and from when, and stamps
// each tab with the time it last loaded. `soft(label, fallback)` is for the
// secondary reads a tab can render without: it records that the part is
// missing instead of silently substituting an empty value.
// -------------------------------------------------------------------------
const _pageLoads = {};   // page key -> { at: Date|null, error: string|null, soft: [labels] }

function _clock(d) {
  return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
}

function _pageStatusEl(key) {
  const page = document.getElementById('page-' + key);
  if (!page) return null;
  let el = page.querySelector(':scope > .load-status');
  if (!el) {
    el = document.createElement('div');
    el.className = 'load-status';
    const header = page.querySelector(':scope > .page-header');
    if (header && header.nextSibling) page.insertBefore(el, header.nextSibling);
    else page.insertBefore(el, page.firstChild);
  }
  return el;
}

function renderPageStatus(key) {
  const el = _pageStatusEl(key);
  const st = _pageLoads[key];
  if (!el || !st) return;
  let html = '';
  if (st.error) {
    const from = st.at
      ? `showing data from ${escHtml(_clock(st.at))}`
      : 'nothing has loaded yet';
    html += `<div class="page-bar page-bar-red" role="alert">
      <span><strong>Could not load</strong> &mdash; ${from}. <span class="page-bar-detail">${escHtml(st.error)}</span></span>
      <button class="btn btn-ghost btn-sm" onclick="refresh('${escAttr(key)}')">Try again</button>
    </div>`;
  } else if (st.soft && st.soft.length) {
    html += `<div class="page-bar page-bar-amber" role="status">
      <span><strong>Some of this page did not load:</strong> ${st.soft.map(escHtml).join(', ')}. The rest is current.</span>
      <button class="btn btn-ghost btn-sm" onclick="refresh('${escAttr(key)}')">Try again</button>
    </div>`;
  }
  if (st.at) html += `<div class="load-stamp">Loaded ${escHtml(_clock(st.at))}</div>`;
  el.innerHTML = html;
}

async function loadPage(key, fn) {
  const st = _pageLoads[key] || (_pageLoads[key] = { at: null, error: null, soft: [] });
  const softNow = [];
  const soft = (label, fallback) => (e) => {
    if (e && e.silent) throw e;
    console.warn(`[${key}] ${label} failed to load:`, e);
    softNow.push(label);
    return fallback;
  };
  try {
    await fn(soft);
    st.at = new Date();
    st.error = null;
    st.soft = softNow;
  } catch (e) {
    if (e && e.silent) return;
    console.error(`[${key}] load failed:`, e);
    st.error = errText(e);
  }
  renderPageStatus(key);
}

// -------------------------------------------------------------------------
// Health banner: GET /api/feeds/health on every tab load and every 5 minutes.
// When a background feed has stopped or a specific problem needs a person,
// a slim strip at the top says how many things need a look.
// -------------------------------------------------------------------------
const FEED_LABELS = [
  // [test, label] -- first match wins; feed names are matched loosely so a
  // new job shows with a sensible name without a code change.
  [/production.*(webhook|live|notif)/i, 'Production sheets (live delivery)'],
  [/production/i, 'Production sheets'],
  [/toast/i, 'Toast sales'],
  [/bakery|workbook/i, 'Bakery workbook'],
  [/forecast|burn|decrement/i, 'Daily usage burn'],
  [/deliver|lineage/i, 'Lineage delivery sync'],
  [/backup/i, 'Backups'],
  [/notif|alert|mail-send|email-send|smtp/i, 'Mail notifications'],
  [/mailbox|email|inbox|scan/i, 'Mailbox scan'],
];
let _healthOpen = false;
let _healthData = null;

function feedLabel(name) {
  for (const [re, label] of FEED_LABELS) if (re.test(name)) return label;
  return String(name || 'Background job').replace(/[-_]+/g, ' ').replace(/^./, c => c.toUpperCase());
}

// "3 hours ago (Tue 11/10, 6:05 PM)" in plain words.
function agoWords(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '';
  const mins = Math.max(0, Math.round((Date.now() - d.getTime()) / 60000));
  let ago;
  if (mins < 2) ago = 'just now';
  else if (mins < 90) ago = `${mins} minutes ago`;
  else if (mins < 36 * 60) ago = `${Math.round(mins / 60)} hours ago`;
  else ago = `${Math.round(mins / 1440)} days ago`;
  const when = d.toLocaleString([], { weekday: 'short', month: 'numeric', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  return `${ago} (${when})`;
}

function toggleHealth() {
  _healthOpen = !_healthOpen;
  renderHealthBanner(_healthData);
}

function renderHealthBanner(h) {
  const el = document.getElementById('health-strip');
  if (!el) return;
  _healthData = h;
  if (!h || h.ok !== false) { el.style.display = 'none'; el.innerHTML = ''; return; }
  // Only what a person has to act on; one line per problem (same grouping as
  // the alert email). What the tracker is fixing itself is counted, not listed.
  const all = Array.isArray(h.issues) ? h.issues : [];
  const mine = new Map();
  all.filter(i => i.tier !== 'tracker').forEach(i => mine.set(i.group || i.key, i));
  const issues = [...mine.values()];
  const handled = all.length - all.filter(i => i.tier !== 'tracker').length;
  const feeds = Object.entries(h.feeds || {})
    .filter(([, f]) => f && (f.ok === false || f.stale))
    .map(([name, f]) => ({ name, ...f }));
  const n = issues.length + feeds.length;
  if (!n) { el.style.display = 'none'; el.innerHTML = ''; return; }
  const red = feeds.some(f => f.ok === false) || issues.some(i => (i.tier ? i.tier === 'now' : (i.severity || '') === 'error'));
  const rows = [];
  feeds.forEach(f => {
    const last = f.last_ok ? `last worked ${agoWords(f.last_ok)}` : 'has not worked yet';
    const what = f.ok === false ? 'is failing' : 'has not run on time';
    rows.push(`<li><strong>${escHtml(feedLabel(f.name))}</strong> ${what} &mdash; ${escHtml(last)}.${f.detail ? ` <span class="health-detail">${escHtml(f.detail)}</span>` : ''}</li>`);
  });
  issues.forEach(i => {
    const since = i.first_seen ? ` <span class="health-detail">since ${escHtml(agoWords(i.first_seen))}</span>` : '';
    rows.push(i.title
      ? `<li><strong>${escHtml(i.title)}</strong> ${escHtml(i.action || '')}${since}</li>`
      : `<li>${escHtml(i.message || i.key || 'Needs a look')}${since}</li>`);
  });
  if (handled) rows.push(`<li class="health-detail">${handled} more being handled automatically.</li>`);
  el.className = 'health-strip ' + (red ? 'health-red' : 'health-amber');
  el.style.display = '';
  el.innerHTML = `<button class="health-head" onclick="toggleHealth()" aria-expanded="${_healthOpen ? 'true' : 'false'}">
      <span class="health-dot"></span>
      <span><strong>${n} thing${n === 1 ? '' : 's'} need${n === 1 ? 's' : ''} a look</strong></span>
      <span class="health-chev">${_healthOpen ? 'Hide' : 'Show'}</span>
    </button>
    ${_healthOpen ? `<ul class="health-list">${rows.join('')}</ul>` : ''}`;
}

async function refreshHealthBanner() {
  let h = null;
  try {
    const r = await fetch('/api/feeds/health', { credentials: 'same-origin', headers: authHeaders() });
    // 404 = the endpoint is not deployed yet; any other failure = we simply
    // don't know. Neither is a reason to show (or keep) a banner.
    if (r.ok && (r.headers.get('content-type') || '').toLowerCase().includes('json')) h = await r.json();
  } catch (e) { h = null; }
  renderHealthBanner(h);
}
setInterval(refreshHealthBanner, 5 * 60 * 1000);

// -------------------------------------------------------------------------
// Dashboard
// -------------------------------------------------------------------------
// Weeks-of-supply lines. Keep in step with core/stock_status.py (the order
// plan and the weekly rep warning email use the same numbers);
// tests/test_stock_status.py checks they match. A PO takes 3-5 weeks to land.
const STOCK_LOW_WEEKS = 3;
const STOCK_SHORT_WEEKS = 6;

function invStatusInfo(item) {
  // Single source of truth for threshold classification, shared by the
  // inventory table and the Low Stock Alerts card.
  //   qty <= 0                    -> OUT   (flashing red)
  //   weeks < 3                   -> Low   (red)
  //   3 <= weeks < 6              -> Short (yellow)
  //   weeks >= 6 / no usage rate  -> OK    (green / standard)
  const qty = +(item.quantity || 0);
  const weekly = +(item.weekly_usage || 0);
  const weeks = weekly > 0 ? (qty / weekly) : null;
  let key, badge;
  if (qty <= 0) {
    key = 'OUT';
    badge = '<span class="badge badge-out" title="Out of stock">OUT</span>';
  } else if (weeks !== null && weeks < STOCK_LOW_WEEKS) {
    key = 'Low';
    badge = `<span class="badge badge-red" title="Under ${STOCK_LOW_WEEKS} weeks of supply">Low</span>`;
  } else if (weeks !== null && weeks < STOCK_SHORT_WEEKS) {
    key = 'Short';
    badge = `<span class="badge badge-yellow" title="Between ${STOCK_LOW_WEEKS} and ${STOCK_SHORT_WEEKS} weeks of supply">Short</span>`;
  } else {
    key = 'OK';
    badge = '<span class="badge badge-green">OK</span>';
  }
  const weeksColor = weeks === null ? 'color:var(--muted)'
    : weeks < STOCK_LOW_WEEKS ? 'color:var(--red);font-weight:600'
    : weeks < STOCK_SHORT_WEEKS ? 'color:var(--yellow);font-weight:600'
    : '';
  return { key, badge, weeks, weeksColor, qty, weekly };
}

function _invDisplayName(name) {
  return (name || '')
    .replace(/\s*\[[^\]]*\]\s*$/, '')
    .replace(/\s+\d+\s*oz\b/i, '')
    .replace(/\s{2,}/g, ' ')
    .trim();
}

// One alert row, matching the Inventory table's columns exactly.
function alertRowHtml(i) {
  const stat = invStatusInfo(i);
  const weekly = stat.weekly, weeks = stat.weeks;
  const qtyCritical = (stat.key === 'OUT' || stat.key === 'Low');
  return `<tr class="sku-row">
    <td data-label="Variety" style="font-weight:600">${escHtml(_invDisplayName(i.name))}</td>
    <td data-label="Qty" style="font-weight:600;${qtyCritical ? 'color:var(--red)' : ''}">${(+(i.quantity || 0)).toFixed(0)}</td>
    <td data-label="On Order">${renderOnOrder(i)}</td>
    <td data-label="Unit">${escHtml(i.unit)}</td>
    <td data-label="Price">${i.price > 0 ? '$' + i.price.toFixed(2) : '<span style="color:var(--muted)">&mdash;</span>'}</td>
    <td data-label="Weekly Usage">${weekly > 0 ? weekly.toFixed(1) + '/wk' : '<span style="color:var(--muted)">&mdash;</span>'}</td>
    <td data-label="Weeks Remaining" style="${stat.weeksColor}">${weeks !== null ? weeks.toFixed(1) + ' wk' : '<span style="color:var(--muted)">&mdash;</span>'}</td>
    <td data-label="Status">${stat.badge}</td>
  </tr>`;
}

// Low Stock Alerts: every SKU in Short / Low / OUT, grouped by warehouse,
// using the same columns as the Inventory table. Pass the grouped data
// (distributor -> warehouse -> items) when you already have it; otherwise
// it fetches /api/distributors itself.
// Collapse/expand one warehouse block inside the Low Stock Alerts card.
function toggleAlertWh(id, head) {
  const box = document.getElementById(id);
  if (!box) return;
  const open = box.style.display !== 'none';
  box.style.display = open ? 'none' : '';
  const chev = head.querySelector('.chev');
  if (chev) chev.textContent = open ? '▸' : '▾';
}

async function refreshLowStock(groups) {
  const lowCard = document.getElementById('low-stock-card');
  const body = document.getElementById('low-stock-body');
  const countEl = document.getElementById('low-stock-count');
  if (!lowCard || !body) return;
  if (!groups) {
    try { groups = await api('/api/distributors'); }
    catch (e) { return; }
  }
  const byWh = {};
  (groups || []).forEach(g => (g.warehouses || []).forEach(w => (w.items || []).forEach(it => {
    const key = invStatusInfo(it).key;
    if (key === 'Short' || key === 'Low' || key === 'OUT') {
      (byWh[w.warehouse] = byWh[w.warehouse] || []).push(it);
    }
  })));
  const warehouses = Object.keys(byWh).sort();
  const total = warehouses.reduce((s, w) => s + byWh[w].length, 0);
  if (total === 0) {
    lowCard.style.display = 'none';
    body.innerHTML = '';
    if (countEl) countEl.textContent = '';
    return;
  }
  lowCard.style.display = '';
  if (countEl) countEl.textContent = `· ${total} SKU${total === 1 ? '' : 's'} need attention`;
  const sev = { OUT: 0, Low: 1, Short: 2 };
  body.innerHTML = warehouses.map((w, idx) => {
    const items = byWh[w].slice().sort((a, b) => {
      const sa = invStatusInfo(a), sb = invStatusInfo(b);
      if (sev[sa.key] !== sev[sb.key]) return sev[sa.key] - sev[sb.key];
      const wa = sa.weeks === null ? Infinity : sa.weeks;
      const wb = sb.weeks === null ? Infinity : sb.weeks;
      return wa - wb;
    });
    // Each warehouse is a collapsible dropdown (default collapsed) so the
    // section stays compact. Count badge is red when the warehouse has any
    // Low/OUT SKU, yellow when it's only Short.
    const worst = items.reduce((m, it) => Math.min(m, sev[invStatusInfo(it).key]), 3);
    const countClass = worst <= 1 ? 'badge-red' : 'badge-yellow';
    const boxId = 'alert-wh-' + idx;
    return `
      <div style="border-top:1px solid var(--border)">
        <div onclick="toggleAlertWh('${boxId}', this)" style="cursor:pointer;display:flex;align-items:center;gap:10px;padding:12px 16px;user-select:none">
          <span class="chev" style="display:inline-block;width:12px;color:var(--muted)">&#9656;</span>
          <span style="font-family:var(--font-display);font-weight:700;font-size:18px;color:var(--accent)">${escHtml(w)}</span>
          <span class="badge ${countClass}" title="${items.length} SKU${items.length === 1 ? '' : 's'} need attention">${items.length}</span>
        </div>
        <div id="${boxId}" style="display:none;padding:0 16px 12px">
          <table class="inv-table">
            <colgroup>
              <col style="width:28%"><col style="width:8%"><col style="width:13%"><col style="width:7%">
              <col style="width:9%"><col style="width:13%"><col style="width:13%"><col style="width:9%">
            </colgroup>
            <thead>
              <tr>
                <th>Variety</th><th title="Today's estimate: the latest count, plus deliveries since, minus the daily usage burn">Theoretical</th><th>On Order</th><th>Unit</th><th>Price</th>
                <th>Weekly Usage</th><th><span class="wks-full">Weeks Remaining</span><span class="wks-abbr">Wks</span></th><th>Status</th>
              </tr>
            </thead>
            <tbody>${items.map(alertRowHtml).join('')}</tbody>
          </table>
        </div>
      </div>`;
  }).join('');
}

// Back-compat: sync, reversal, and PO-cancel flows call loadDashboard() to
// refresh at-a-glance state. The Dashboard tab is gone, so this now just
// refreshes the Low Stock Alerts card on the Inventory page.
async function loadDashboard() {
  return refreshLowStock();
}

// The Reverse cell for one usage-log row. Shared by the flat Activity log
// and the grouped Usage Log so both offer Reverse on exactly the rows the
// server will reverse, and both send the same row identity.
function _activityActionHtml(e) {
  const dash = '<span style="color:var(--muted);font-size:11px">—</span>';
  if (e.source === 'reversal' || e.reversed) return dash;
  // PO receipts and distributor counts are corrected on the Pending POs tab
  // (Reopen / Adjust) or by the next count -- the server refuses them here.
  const poOrCountRow = ['on_order_rollover', 'on_order_absorbed', 'arrived-po-adjust', 'vendor-truth'].includes(e.source)
    || !!e.po_number || ('reversal_of_revision' in e)
    || /^(Email on-hand sync|Synced from )/.test(e.note || '');
  if (poOrCountRow) {
    return '<span style="color:var(--muted);font-size:11px" title="PO receipts: Reopen / Adjust on the Pending POs tab. Counts: corrected by the next report or a quantity edit.">—</span>';
  }
  // Timestamp alone is shared by every row of one scan / burn; send the
  // SKU and amount (and PO) so the server reverses THIS row or none.
  return `<button class="btn btn-ghost btn-sm" onclick="reverseActivity('${escAttr(e.timestamp)}', '${escAttr(e.item_key || '')}', ${Number(e.amount) || 0}, '${escAttr(e.po_number || '')}')" title="Undo this entry">↶ Reverse</button>`;
}

// Renders a usage/restock row with a Reverse button. Also handles reversal
// records (source: 'reversal') and already-reversed entries differently so
// the activity log stays auditable.
function renderActivityRow(e, _colspan) {
  const ts = (e.timestamp || '').replace('T',' ').slice(0,19);
  const isRestock = e.amount < 0;
  const isReversal = e.source === 'reversal';
  const alreadyReversed = !!e.reversed;

  let typeBadge;
  if (isReversal) {
    typeBadge = `<span class="badge badge-purple">↶ Reversal</span>`;
  } else if (isRestock) {
    typeBadge = `<span class="badge badge-green">▲ Restock</span>`;
  } else {
    typeBadge = `<span class="badge badge-red">▼ Use</span>`;
  }

  const noteHtml = escHtml(e.note || '')
    + (alreadyReversed ? ' <span class="badge badge-yellow" style="margin-left:6px">reversed</span>' : '');

  const actionHtml = _activityActionHtml(e);

  const rowStyle = (alreadyReversed || isReversal)
    ? ' style="opacity:.7"' : '';

  return `<tr${rowStyle}>
    <td style="color:var(--muted);font-size:12px;white-space:nowrap">${ts}</td>
    <td>${escHtml(e.item_name)}</td>
    <td>${typeBadge}</td>
    <td class="${isRestock ? 'type-restock' : 'type-use'}" style="font-weight:600">${isRestock ? '+' : '-'}${Math.abs(e.amount).toFixed(2)}${e.unit ? ' ' + escHtml(e.unit) : ''}</td>
    <td style="color:var(--muted)">${noteHtml}</td>
    <td class="actions-col">${actionHtml}</td>
  </tr>`;
}

async function reverseActivity(timestamp, itemKey, amount, poNumber) {
  if (!timestamp) return;
  if (!confirm('Reverse this entry? This will undo its effect on inventory and add a reversal record to the log.')) return;
  let res;
  try {
    res = await api('/api/usage/reverse', 'POST', {
      timestamp, item_key: itemKey || '', amount, po_number: poNumber || '' });
  } catch (err) {
    if (err && err.silent) return;
    toast('Reverse failed: ' + errText(err), 'error');
    return;
  }
  if (!res || !res.ok) {
    toast(`Reverse failed: ${(res && res.error) || 'unknown error'}`, 'error');
    return;
  }
  toast(`Reversed ${res.reversed_amount > 0 ? 'use' : 'restock'} of "${res.item_name}".`);
  // Refresh whatever's visible.
  loadDashboard();
  if (currentPage === 'usage') loadUsage();
  if (currentPage === 'inventory') loadInventory();
}

// -------------------------------------------------------------------------
// Inventory
// -------------------------------------------------------------------------
// Per-warehouse count-freshness chip. A "count" is a rep inventory
// worksheet (or vendor on-hand true-up). Worksheets land weekly, so a count
// within 8 days is current (green); older or never is stale (red).
function renderWarehouseFreshness(iso) {
  if (!iso) {
    return '<span class="wh-fresh wh-fresh-red" title="No inventory count received yet">\u2717 No count</span>';
  }
  // A bare "YYYY-MM-DD" is a calendar day, not an instant: new Date() reads it
  // as UTC midnight, which renders as the PREVIOUS day in US time zones (a
  // 2026-10-03 count showed "Counted Oct 2"). Build it as local midnight.
  const dOnly = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso).trim());
  const then = dOnly ? new Date(+dOnly[1], +dOnly[2] - 1, +dOnly[3]) : new Date(iso);
  const days = Math.floor((Date.now() - then.getTime()) / 86400000);
  const ok = days <= 8;
  const dateStr = then.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  const ageStr = days <= 0 ? 'today' : (days === 1 ? '1 day ago' : days + ' days ago');
  const mark = ok ? '\u2713' : '\u2717';
  const cls = ok ? 'wh-fresh-green' : 'wh-fresh-red';
  return `<span class="wh-fresh ${cls}" title="Latest count received ${dateStr} (${ageStr})">${mark} Counted ${dateStr}</span>`;
}

// SKUs the warehouse's count does NOT cover. The "Counted" chip is the newest
// count across the warehouse's SKUs, so a SKU no report ever lists looked
// counted too (Pumpernickel at Manassas / Chicago: 20 cs on file since 8/28,
// never counted, under "Counted Oct 19"). Same rule as /api/scan/health
// sku_count_gaps: never counted, or last counted > 7 days before the
// warehouse's newest count.
function renderWarehouseCountGaps(items) {
  const STALE_DAYS = 7;
  const t = i => { const d = Date.parse(i.last_count_at || ''); return isNaN(d) ? null : d; };
  const times = (items || []).map(t).filter(x => x !== null);
  if (!times.length) return '';               // whole warehouse uncounted: the chip says so
  const newest = Math.max(...times);
  const gaps = (items || []).filter(i => {
    const d = t(i);
    return d === null || (newest - d) > STALE_DAYS * 86400000;
  });
  if (!gaps.length) return '';
  const label = i => {
    const v = String(i.name || '').split(' Bagel')[0];
    const d = t(i);
    return v + (d === null ? ' (never counted)'
      : ' (last ' + new Date(d).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) + ')');
  };
  const list = gaps.map(label).join(', ');
  return ` <span class="wh-fresh wh-fresh-red" title="${escHtml('Not covered by the latest count: ' + list)}">⚠ ${gaps.length} SKU${gaps.length === 1 ? '' : 's'} not in count: ${escHtml(list)}</span>`;
}

// Bottom-of-page SKU editor. Per-row actions were removed to slim the table;
// pick a SKU here and edit it. Options are rebuilt from inventoryCache on
// every inventory load.
function populateSkuEditSelect() {
  const sel = document.getElementById('sku-edit-select');
  if (!sel) return;
  const prev = sel.value;
  const items = inventoryCache.slice().sort((a, b) => (a.name < b.name ? -1 : 1));
  const hidden = window._hiddenSkus || [];
  sel.innerHTML = '<option value="">Select a SKU\u2026</option>' +
    items.map(i => `<option value="${escHtml(i.name)}">${escHtml(i.name)}</option>`).join('') +
    (hidden.length ? `<optgroup label="Hidden from Inventory (${hidden.length})">` +
      hidden.map(n => `<option value="${escHtml(n)}">${escHtml(n)}</option>`).join('') +
      '</optgroup>' : '');
  if (prev) sel.value = prev;
}

function editSelectedSku() {
  const sel = document.getElementById('sku-edit-select');
  const name = sel && sel.value;
  if (!name) { toast('Pick a SKU to edit first.', 'error'); return; }
  openEditModal(name);
}

function loadInventory() {
  return loadPage('inventory', _loadInventory);
}

// Usage columns: the rep's figure, then what the warehouse's own counts say
// (/api/usage/own). Ours stays quiet unless the rep is wildly off.
let _ownUsage = {};
function usageCells(item, weekly) {
  const none = '<span style="color:var(--muted)">&mdash;</span>';
  const o = _ownUsage[(item.name || '').trim().toLowerCase()];
  // Read off the item, not `o`: a count-usage SKU's weekly_usage is OUR
  // figure, and must never pass for the rep's when `o` is missing.
  const onCounts = item.usage_source === 'counts';
  const rep = onCounts ? +(item.rep_weekly_usage || 0) : weekly;
  const repTip = onCounts ? 'What the rep says. This warehouse plans on our figure.' : '';
  const repCell = `<td data-label="Rep Usage"${repTip ? ` title="${repTip}"` : ''}>${rep > 0 ? rep.toFixed(1) + '/wk' : none}</td>`;
  // The weeks remaining come from this figure, so always show it.
  if (!o && onCounts && weekly > 0) return repCell + `<td data-label="Our Usage" title="From our counts and deliveries." style="color:var(--muted)">${weekly.toFixed(1)}/wk</td>`;
  if (!o) return repCell + `<td data-label="Our Usage" title="Not enough counts yet">${none}</td>`;
  const tip = [o.plan === 'counts' ? 'From our counts and deliveries.' : `From our counts and deliveries, ${o.days} of the last 28 days.`];
  if (o.off) tip.push(`The rep's figure is ${o.off === 'high' ? 'well above' : 'well below'} what was used.`);
  if (o.rep_at) tip.push(`Rep figure from ${formatDate(o.rep_at)}.`);
  if (o.holidays.length) tip.push(`Includes the run-up to ${o.holidays.join(' and ')}.`);
  return repCell + `<td data-label="Our Usage" title="${escHtml(tip.join(' '))}" style="${o.off ? 'color:var(--red);font-weight:600' : 'color:var(--muted)'}">${o.own.toFixed(1)}/wk</td>`;
}

// " (ours 264)" after a warehouse's weekly total: same SKUs on both sides, and
// not where the total already is our figure.
function ownTotalNote(items) {
  const own = items.filter(i => (i.weekly_usage || 0) > 0 || _ownUsage[(i.name || '').trim().toLowerCase()])
    .map(i => _ownUsage[(i.name || '').trim().toLowerCase()]);
  if (!own.length || own.some(o => !o || o.plan === 'counts')) return '';
  return ` <span title="What our counts show was used, 4-week average">(ours ${own.reduce((a, o) => a + o.own, 0).toFixed(0)})</span>`;
}

async function _loadInventory(soft) {
  // Inventory now uses the grouped (distributor -> warehouse -> SKU) layout
  // that used to live on the Distributors tab. It also pulls the lot map
  // so each row can expand a lot-history sub-table.
  // Inventory is the landing page now. Build the grouped data once and feed
  // it to the Low Stock Alerts card so its rows match the table exactly.
  const [groups, lotMap, insights, hiddenSkus, own] = await Promise.all([
    api('/api/distributors'),
    api('/api/production/lots-by-pair').catch(soft('lot history', {})),
    api('/api/insights').catch(soft('count checks and order suggestions', null)),
    api('/api/hidden-skus').catch(soft('the hidden-SKU list', [])),
    api('/api/usage/own').catch(soft('our own usage', null)),
  ]);
  _ownUsage = (own && own.items) || {};
  window._hiddenSkus = Array.isArray(hiddenSkus) ? hiddenSkus : [];
  window._lotMapByPair = lotMap || {};
  window._insights = (insights && insights.ok) ? insights : null;
  refreshLowStock(groups);
  renderCountCheckCard(window._insights);
  refreshFlowAlerts();

  // Cache flat items for Edit/Use/Restock modal lookups.
  inventoryCache = [];
  groups.forEach(g => g.warehouses.forEach(w => w.items.forEach(it => inventoryCache.push(it))));
  populateSkuEditSelect();

  const container = document.getElementById('inventory-container');
  if (!container) return;
  if (!groups.length) {
    container.innerHTML = '<div class="empty">No inventory yet.</div>';
    return;
  }
  container.innerHTML = groups.map(g => {
    const costs = new Set(
      g.warehouses.flatMap(w => w.items.map(i => i.case_cost || 0)).filter(c => c > 0)
    );
    const caseCost = costs.size === 1 ? [...costs][0] : null;
    const caseSizes = new Set(
      g.warehouses.flatMap(w => w.items.map(i => i.case_size || 0)).filter(c => c > 0)
    );
    const caseSize = caseSizes.size === 1 ? [...caseSizes][0] : null;
    const weeklyTotal = g.warehouses.reduce(
      (s, w) => s + w.items.reduce((a, i) => a + (i.weekly_usage || 0), 0), 0);
    const _cnt = (items, keys) => items.filter(i => keys.includes(invStatusInfo(i).key)).length;
    const lowCount = g.warehouses.reduce((s, w) => s + _cnt(w.items, ['OUT', 'Low']), 0);
    const shortCount = g.warehouses.reduce((s, w) => s + _cnt(w.items, ['Short']), 0);

    return `
    <div class="card">
      <div class="card-header">
        <span class="card-title"><span class="dist-badge-lg">${distributorBadge(g.distributor === 'Unassigned' ? '' : g.distributor)}</span>${g.distributor === 'Unassigned' ? ' Unassigned' : ''}</span>
        <span style="color:var(--muted);font-size:12px">
          ${g.warehouses.length} warehouse(s) &middot; ${g.item_count} SKU(s) &middot; ${g.total_quantity.toFixed(0)} units &middot; $${g.total_value.toFixed(2)}
          ${caseCost !== null ? ` &middot; case $${caseCost.toFixed(2)}${caseSize ? '/' + caseSize : ''}` : ''}
          &middot; ${weeklyTotal.toFixed(0)}/wk
          ${(g.total_on_order || 0) > 0 ? ` &middot; <span style="color:var(--accent)">${g.total_on_order.toFixed(0)} on order</span>` : ''}
          ${lowCount > 0 ? ` &middot; <span style="color:var(--red)">${lowCount} low/out (&lt;${STOCK_LOW_WEEKS} wk)</span>` : ''}
          ${shortCount > 0 ? ` &middot; <span style="color:var(--yellow)">${shortCount} short (&lt;${STOCK_SHORT_WEEKS} wk)</span>` : ''}
        </span>
      </div>
      <div style="padding:0 4px 8px">
        ${g.warehouses.map(w => {
          const whWeekly = w.items.reduce((a, i) => a + (i.weekly_usage || 0), 0);
          const whLow = _cnt(w.items, ['OUT', 'Low']);
          const whShort = _cnt(w.items, ['Short']);
          const whFresh = renderWarehouseFreshness(w.last_count_at) + renderWarehouseCountGaps(w.items)
                        + renderWarehouseInsightChips(w.warehouse);
          return `
          <div style="padding:14px 16px 4px">
            <div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px;gap:12px;flex-wrap:wrap">
              <div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap">
                <div style="font-family:var(--font-display);font-weight:700;font-size:20px;color:var(--accent);letter-spacing:-.005em">${escHtml(w.warehouse)}</div>
                ${whFresh}
              </div>
              <div style="color:var(--muted);font-size:12px">
                ${w.item_count} SKU(s) &middot; ${w.total_quantity.toFixed(0)} units &middot; $${w.total_value.toFixed(2)}
                &middot; ${whWeekly.toFixed(0)}/wk${ownTotalNote(w.items)}
                ${whLow > 0 ? ` &middot; <span style="color:var(--red)">${whLow} low/out</span>` : ''}
                ${whShort > 0 ? ` &middot; <span style="color:var(--yellow)">${whShort} short</span>` : ''}
              </div>
            </div>
            <table class="inv-table inv-main">
              <colgroup>
                <col style="width:22%">
                <col style="width:11%">
                <col style="width:9%">
                <col style="width:12%">
                <col style="width:5%">
                <col style="width:7%">
                <col style="width:8%">
                <col style="width:8%">
                <col style="width:9%">
                <col style="width:9%">
              </colgroup>
              <thead>
                <tr>
                  <th>Variety</th>
                  <th title="The distributor's latest count (actual)">Counted</th>
                  <th title="Today's estimate: the latest count, plus deliveries since, minus the daily usage burn">Theoretical</th>
                  <th>On Order</th><th>Unit</th><th>Price</th>
                  <th title="The weekly usage the warehouse's rep reports">Rep Usage</th>
                  <th title="What the counts and deliveries show was used, 4-week average. Red = the rep is off by half or more">Our Usage</th><th><span class="wks-full">Weeks Remaining</span><span class="wks-abbr">Wks</span></th><th>Status</th>
                </tr>
              </thead>
              <tbody>
                ${w.items.map(i => {
                  const stat = invStatusInfo(i);
                  const weekly = stat.weekly;
                  const weeks = stat.weeks;
                  const weeksColor = stat.weeksColor;
                  const qtyCritical = (stat.key === 'OUT' || stat.key === 'Low');
                  const variety = (i.name || '').split(' Bagel')[0];
                  const pairKey = `${w.warehouse}|${variety}`;
                  const lots = (window._lotMapByPair && window._lotMapByPair[pairKey]) || [];
                  // Lots come back from the API oldest-first with cs_produced
                  // / cs_remaining already FIFO-applied. Fall back to L.cs if
                  // we're talking to an older server that hasn't redeployed.
                  const lotCs = lots.reduce((s, L) => s + (L.cs_produced ?? L.cs ?? 0), 0);
                  const lotRemainingCs = lots.reduce((s, L) => s + (L.is_in_transit ? 0 : (L.cs_remaining ?? L.cs ?? 0)), 0);
                  const lotInTransitCs = lots.reduce((s, L) => s + (L.is_in_transit ? (L.cs_produced ?? L.cs ?? 0) : 0), 0);
                  const activeLotCount = lots.filter(L => !L.is_in_transit && (L.cs_remaining ?? L.cs ?? 0) > 0).length;
                  const hasLots = lots.length > 0;
                  const rowId = 'lots-' + Math.random().toString(36).slice(2, 10);
                  const chevron = hasLots
                    ? `<span style="cursor:pointer;display:inline-block;width:14px;color:var(--muted);user-select:none" onclick="toggleLotRow('${rowId}', this)">&#9656;</span>`
                    : '<span style="display:inline-block;width:14px"></span>';
                  // Display name strips the "4oz" size and the trailing
                  // "[CB - Ocala]" / "[USF - Alcoa]" distributor+DC tag —
                  // both are already conveyed by the surrounding distributor
                  // card and warehouse header, so they're noise in the row.
                  const displayName = (i.name || '')
                    .replace(/\s*\[[^\]]*\]\s*$/, '')
                    .replace(/\s+\d+\s*oz\b/i, '')
                    .replace(/\s{2,}/g, ' ')
                    .trim();
                  return `<tr class="sku-row">
                    <td data-label="Variety" style="font-weight:600">${chevron} ${escHtml(displayName)}${hasLots ? ' <span class="badge badge-blue" title="' + activeLotCount + ' active lot(s), ' + fmtCs(lotRemainingCs) + ' cs counted toward on-hand (FIFO). ' + lots.length + ' lot(s) on record, ' + fmtCs(lotCs) + ' cs total.">' + activeLotCount + ' lot' + (activeLotCount === 1 ? '' : 's') + '</span>' : ''}${lotInTransitCs > 0 ? ' <span class="badge" style="background:rgba(5,23,71,.06);color:var(--muted)" title="Produced but not yet arrived; not counted toward on-hand until the arrival date.">+' + fmtCs(lotInTransitCs) + ' in transit</span>' : ''}</td>
                    <td data-label="Counted">${renderCountedCell(i)}</td>
                    <td data-label="Theoretical" style="font-weight:600;${qtyCritical ? 'color:var(--red)' : ''}" title="Today's estimate: the latest count, plus deliveries since, minus the daily usage burn">${i.quantity.toFixed(0)}</td>
                    <td data-label="On Order">${renderOnOrder(i)}</td>
                    <td data-label="Unit">${escHtml(i.unit)}</td>
                    <td data-label="Price">${i.price > 0 ? '$' + i.price.toFixed(2) : '<span style="color:var(--muted)">&mdash;</span>'}</td>
                    ${usageCells(i, weekly)}
                    <td data-label="Weeks Remaining" style="${weeksColor}">${weeks !== null ? weeks.toFixed(1) + ' wk' : '<span style="color:var(--muted)">&mdash;</span>'}</td>
                    <td data-label="Status">${stat.badge}</td>
                  </tr>
                  ${hasLots ? (() => {
                    // FIFO rule: each (warehouse, variety) lot list comes
                    // back from /api/production/lots-by-pair sorted
                    // oldest-first, with cs_remaining and is_next_out
                    // pre-computed on the server. The "Next out" lot is the
                    // oldest one with cs_remaining > 0 — that's the lot the
                    // next usage event will draw down.
                    const lotRemaining = lots.reduce((s, L) => s + (L.is_in_transit ? 0 : (L.cs_remaining ?? L.cs ?? 0)), 0);
                    const inTransitCs = lots.reduce((s, L) => s + (L.is_in_transit ? (L.cs_produced ?? L.cs ?? 0) : 0), 0);
                    const inTransitCount = lots.filter(L => L.is_in_transit).length;
                    const activeCount = lots.filter(L => !L.is_in_transit && (L.cs_remaining ?? L.cs ?? 0) > 0).length;
                    const depletedCount = lots.filter(L => !L.is_in_transit && (L.cs_remaining ?? L.cs ?? 0) <= 0 && (L.cs_produced ?? 0) > 0).length;
                    return `<tr id="${rowId}" class="lot-detail-row" style="display:none;background:var(--surface-alt,#f7f7f9)">
                    <td colspan="10" style="padding:8px 16px 12px 30px">
                      <div style="font-size:12px;color:var(--muted);margin-bottom:6px">
                        <strong style="color:var(--text)">FIFO &middot; oldest production date first.</strong>
                        ${lots.length} lot${lots.length === 1 ? '' : 's'} &middot;
                        ${fmtCs(lotCs)} cs produced &middot;
                        <span style="color:var(--green)">${fmtCs(lotRemaining)} cs on-hand</span> &middot;
                        ${activeCount} active${depletedCount ? ` &middot; ${depletedCount} depleted` : ''}${inTransitCount ? ` &middot; <span style="color:var(--accent)">${inTransitCount} in transit (${fmtCs(inTransitCs)} cs incoming)</span>` : ''}
                      </div>
                      <table style="margin:0;font-size:12px;width:auto;min-width:60%">
                        <thead><tr>
                          <th style="text-align:left">Lot #</th>
                          <th style="text-align:right">cs remaining</th>
                          <th style="text-align:right">cs produced</th>
                          <th>Production date</th>
                          <th>PO #</th>
                          <th>Status</th>
                        </tr></thead>
                        <tbody>
                          ${lots.map(L => {
                            const produced = L.cs_produced ?? L.cs ?? 0;
                            const inTransit = !!L.is_in_transit;
                            const remaining = L.cs_remaining ?? produced;
                            const consumed = L.cs_consumed ?? (produced - remaining);
                            const nextOut = !inTransit && !!L.is_next_out;
                            const depleted = !inTransit && remaining <= 0 && produced > 0;
                            const rowBg = nextOut ? 'background:rgba(240,179,35,.18)' : inTransit ? 'background:rgba(5,23,71,.04)' : '';
                            const statusHtml = inTransit
                              ? '<span class="badge badge-blue" title="Produced but not yet arrived; not counted toward on-hand until the arrival date">In Transit</span>'
                              : nextOut
                              ? '<span class="badge badge-yellow" title="FIFO: next usage draws from this lot first">Next out</span>'
                              : depleted
                                ? '<span class="badge badge-red" title="Lot fully consumed under FIFO">Depleted</span>'
                                : (remaining < produced && remaining > 0)
                                  ? '<span class="badge badge-blue" title="Partially consumed under FIFO">Partial</span>'
                                  : '<span class="badge badge-green">Active</span>';
                            const remainingStyle = inTransit
                              ? 'color:var(--muted);font-style:italic'
                              : depleted
                              ? 'color:var(--muted);text-decoration:line-through'
                              : nextOut
                                ? 'color:var(--accent);font-weight:700'
                                : 'font-weight:600';
                            return `<tr style="${rowBg}">
                              <td style="font-family:monospace">${escHtml(L.lot)}</td>
                              <td style="text-align:right;${remainingStyle}">${fmtCs(remaining)}${consumed > 0 && consumed < produced ? ` <span style="color:var(--muted);font-weight:400">(−${fmtCs(consumed)})</span>` : ''}</td>
                              <td style="text-align:right;color:var(--muted)">${fmtCs(produced)}</td>
                              <td>${fmtProdDate(L.production_date)}</td>
                              <td>${escHtml(L.po_number || '')}</td>
                              <td>${statusHtml}</td>
                            </tr>`;
                          }).join('')}
                        </tbody>
                      </table>
                    </td>
                  </tr>`;
                  })() : ''}`;
                }).join('')}
              </tbody>
            </table>
          </div>
        `;}).join('')}
      </div>
    </div>
  `;}).join('');
}


// -------------------------------------------------------------------------
// Lot-row helpers used by the Distributors expandable rows.
function toggleLotRow(rowId, chev) {
  const row = document.getElementById(rowId);
  if (!row) return;
  if (row.style.display === 'none') {
    row.style.display = '';
    chev.textContent = '▾';
  } else {
    row.style.display = 'none';
    chev.textContent = '▸';
  }
}
// fmtCs — display case counts: integers stay clean (no '.00'); fractional
// values round to 2 decimals so the dashboard never shows long tails like
// '4.8171'. Used everywhere cs_remaining / cs_consumed / cs_produced are
// rendered in the lot detail table and FIFO summary line.
function fmtCs(n) {
  const v = Number(n);
  if (!isFinite(v)) return String(n);
  if (Math.abs(v - Math.round(v)) < 0.005) return String(Math.round(v));
  return v.toFixed(2);
}
function fmtProdDate(iso) {
  if (!iso) return '<span style="color:var(--muted)">—</span>';
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  return m ? `${m[2]}/${m[3]}/${m[1]}` : iso;
}

// -------------------------------------------------------------------------
// Distributors (unified view)
// -------------------------------------------------------------------------
// loadDistributors() now aliases to loadInventory() (tabs merged 2026-05-14)
async function loadDistributors() { return loadInventory(); }


// -------------------------------------------------------------------------
// Usage Log
// -------------------------------------------------------------------------
// Usage Log — PO-grouped view with cs / lot # detail and pagination.
let usagePageSize = 10;
let usagePage = 0;
let usageView = 'chrono';      // 'chrono' (flat, newest-first) | 'grouped' (by PO)
let _usageCache = [];          // last fetched flat list
let _usageLotMap = {};         // {po_number: {variety: lot_number}}

// Toggle between the flat chronological feed (default) and the PO-grouped
// roll-up. Resets to page 1 and re-labels the pager so it reads correctly.
function setUsageView(view) {
  usageView = (view === 'grouped') ? 'grouped' : 'chrono';
  usagePage = 0;
  const cb = document.getElementById('usage-view-chrono');
  const gb = document.getElementById('usage-view-grouped');
  if (cb) cb.classList.toggle('active', usageView === 'chrono');
  if (gb) gb.classList.toggle('active', usageView === 'grouped');
  const psLabel = document.getElementById('usage-pagesize-label');
  if (psLabel) psLabel.textContent = usageView === 'grouped' ? 'POs / page' : 'rows / page';
  renderUsage();
}

// Dispatch to whichever view is active.
function renderUsage() {
  if (usageView === 'grouped') renderUsageGroups();
  else renderUsageChrono();
}

// Shared type filter for both views. Mirrors the Type dropdown:
//   restock  -> PO-arrival rollovers (amount < 0, source on_order_rollover)
//   use      -> consumption (amount > 0, non-reversal)
//   reversal -> reversal records
function _applyUsageTypeFilter(rows) {
  const typeF = document.getElementById('filter-usage-type')?.value || '';
  if (typeF === 'restock') return rows.filter(e => e.source !== 'reversal' && e.amount < 0 && e.source === 'on_order_rollover');
  if (typeF === 'use')      return rows.filter(e => e.source !== 'reversal' && e.amount > 0);
  if (typeF === 'reversal') return rows.filter(e => e.source === 'reversal');
  return rows;
}

function onUsageFilterChange() {
  usagePage = 0;
  loadUsage();
}
function onUsagePageSizeChange() {
  const v = parseInt(document.getElementById('usage-page-size').value, 10);
  usagePageSize = (v > 0 ? v : 10);
  usagePage = 0;
  renderUsage();
}
function onUsagePageNav(delta) {
  usagePage = Math.max(0, usagePage + delta);
  renderUsage();
}

function _updateUsagePager(first, last, total) {
  const info = document.getElementById('usage-pager-info');
  const ind  = document.getElementById('usage-page-indicator');
  const prev = document.getElementById('usage-page-prev');
  const next = document.getElementById('usage-page-next');
  if (!info || !ind || !prev || !next) return;
  if (total === 0) {
    info.textContent = 'No records';
    ind.textContent = '';
    prev.disabled = true;
    next.disabled = true;
    return;
  }
  const noun = usageView === 'grouped' ? 'PO groups' : 'entries';
  info.textContent = `Showing ${noun} ${first.toLocaleString()}–${last.toLocaleString()} of ${total.toLocaleString()}`;
  const totalPages = Math.max(1, Math.ceil(total / usagePageSize));
  ind.textContent = `Page ${usagePage + 1} of ${totalPages}`;
  prev.disabled = usagePage <= 0;
  next.disabled = usagePage >= totalPages - 1;
}

function _varietyFromItemName(name) {
  return (name || '').split(' Bagel')[0];
}

function loadUsage() {
  return loadPage('usage', _loadUsage);
}

async function _loadUsage(soft) {
  // Populate item filter dropdown from inventory.
  const inv = await api('/api/inventory');
  const sel = document.getElementById('filter-item');
  const current = sel.value;
  sel.innerHTML = '<option value="">All items</option>' +
    inv.map(i => `<option value="${escHtml(i.name)}" ${i.name === current ? 'selected' : ''}>${escHtml(i.name)}</option>`).join('');

  const name = document.getElementById('filter-item').value;
  const limit = document.getElementById('filter-limit').value || 500;
  const usageUrl = `/api/usage?limit=${limit}${name ? '&name=' + encodeURIComponent(name) : ''}`;

  // Fetch usage + production in parallel. Production gives us the
  // {po_number, variety -> lot_number} lookup we need to show lot
  // codes alongside the cs amounts.
  const [usage, production] = await Promise.all([
    api(usageUrl),
    api('/api/production').catch(soft('lot numbers', [])),
  ]);
  _usageCache = usage || [];

  // Build {po -> {variety -> lot}} from production records.
  const m = {};
  (production || []).forEach(r => {
    const po = (r.po_number || '').trim();
    if (!po) return;
    m[po] = m[po] || {};
    (r.lines || []).forEach(L => {
      const v = L.variety || '';
      if (!v) return;
      // Prefer the first non-empty lot we see; ingest order is
      // newest-first so this picks the most recent lot for that
      // PO/variety pair (which is what arrived).
      if (!m[po][v] && L.lot_number) m[po][v] = L.lot_number;
    });
  });
  _usageLotMap = m;

  renderUsage();
}

function renderUsageGroups() {
  const container = document.getElementById('usage-container');
  if (!container) return;

  // Apply type filter (shared with the chronological view). NB: on_order_rollover
  // entries deduct off "on order" while ADDING to qty, so amount < 0 reads as a
  // restock in the usage feed -- _applyUsageTypeFilter handles that mapping.
  let rows = _applyUsageTypeFilter(_usageCache.slice());

  // Group by po_number (fallback: 'Manual' for entries without a PO).
  const groups = {};
  rows.forEach(e => {
    const key = (e.po_number || '').trim() || '__manual__';
    (groups[key] = groups[key] || []).push(e);
  });

  // Convert to array sorted by latest timestamp in group, desc.
  const list = Object.keys(groups).map(k => {
    const entries = groups[k];
    entries.sort((a, b) => (a.timestamp < b.timestamp ? 1 : -1));
    const tsLatest = entries[0]?.timestamp || '';
    const tsEarliest = entries[entries.length - 1]?.timestamp || '';
    const totalCs = entries.reduce((s, e) => s + Math.abs(e.amount || 0), 0);
    return { key: k, entries, tsLatest, tsEarliest, totalCs };
  }).sort((a, b) => (a.tsLatest < b.tsLatest ? 1 : -1));

  if (list.length === 0) {
    container.innerHTML = '<div class="empty" style="padding:24px">No records match this filter.</div>';
    _updateUsagePager(0, 0, 0);
    return;
  }

  // Pagination
  const totalGroups = list.length;
  const totalPages = Math.max(1, Math.ceil(totalGroups / usagePageSize));
  if (usagePage >= totalPages) usagePage = totalPages - 1;
  if (usagePage < 0) usagePage = 0;
  const sliceStart = usagePage * usagePageSize;
  const sliceEnd = Math.min(sliceStart + usagePageSize, totalGroups);
  const paged = list.slice(sliceStart, sliceEnd);
  _updateUsagePager(sliceStart + 1, sliceEnd, totalGroups);

  container.innerHTML = paged.map(grp => {
    const isManual = grp.key === '__manual__';
    const label = isManual ? 'Manual usage / adjustments' : grp.key;
    const rowId = 'use-grp-' + Math.random().toString(36).slice(2, 10);
    const sample = grp.entries[0];
    const distGuess = (() => {
      // Best-effort distributor + location inference from any item_name
      // in the group. Item names look like "Plain Bagel 4oz [CB - Ocala]".
      const map = {
        CB: 'Cheney Brothers', USF: 'US Foods', CW: 'Chefs Warehouse',
        DB: 'DeliBag', CF: 'Carmela Foods', HH: 'H&H Bagels',
      };
      for (const e of grp.entries) {
        const m = /\[([A-Z]+)\s*-\s*([^\]]+)\]/.exec(e.item_name || '');
        if (m) {
          const full = map[m[1]] || m[1];
          const loc  = (m[2] || '').trim();
          return loc ? `${full} - ${loc}` : full;
        }
        // Fall-back: no bracket present (older entries)
        const n = e.item_name || '';
        if (n.includes('[CB'))  return 'Cheney Brothers';
        if (n.includes('[USF')) return 'US Foods';
        if (n.includes('[CW'))  return 'Chefs Warehouse';
        if (n.includes('[DB'))  return 'DeliBag';
        if (n.includes('[CF'))  return 'Carmela Foods';
      }
      return '';
    })();
    const tsRange = grp.tsLatest === grp.tsEarliest
      ? grp.tsLatest.replace('T', ' ').slice(0, 16)
      : `${grp.tsEarliest.replace('T',' ').slice(0,16)} → ${grp.tsLatest.replace('T',' ').slice(0,16)}`;
    // Counts
    const restockN = grp.entries.filter(e => e.source !== 'reversal' && e.amount < 0).length;
    const useN     = grp.entries.filter(e => e.source !== 'reversal' && e.amount > 0).length;
    const revN     = grp.entries.filter(e => e.source === 'reversal').length;
    const typeBits = [];
    if (restockN) typeBits.push(`<span class="badge badge-green">▲ ${restockN} restock${restockN===1?'':'s'}</span>`);
    if (useN)     typeBits.push(`<span class="badge badge-red">▼ ${useN} use${useN===1?'':'s'}</span>`);
    if (revN)     typeBits.push(`<span class="badge badge-purple">↶ ${revN} reversal${revN===1?'':'s'}</span>`);

    // Per-line detail rows
    const lotsForPo = !isManual ? (_usageLotMap[grp.key] || {}) : {};
    const detailRows = grp.entries.map(e => {
      const ts = e.timestamp.replace('T',' ').slice(0,19);
      const variety = _varietyFromItemName(e.item_name);
      const lot = lotsForPo[variety] || '';
      const isUse = e.amount > 0 && e.source !== 'reversal';
      const isReversal = e.source === 'reversal';
      const reversed = !!e.reversed;
      let typeBadge;
      if (isReversal) typeBadge = `<span class="badge badge-purple">↶ Reversal</span>`;
      else if (isUse) typeBadge = `<span class="badge badge-red">▼ Use</span>`;
      else            typeBadge = `<span class="badge badge-green">▲ Restock</span>`;
      const amt = `${e.amount < 0 ? '+' : '-'}${Math.abs(e.amount).toFixed(0)} ${escHtml(e.unit || 'cs')}`;
      const act = _activityActionHtml(e);
      const rowStyle = (reversed || isReversal) ? ' style="opacity:.7"' : '';
      return `<tr${rowStyle}>
        <td style="color:var(--muted);font-size:11px;white-space:nowrap">${ts}</td>
        <td>${escHtml(e.item_name)}</td>
        <td>${typeBadge}</td>
        <td style="text-align:right;font-weight:600;${e.amount<0?'color:var(--success,#0a0)':'color:var(--red)'}">${amt}</td>
        <td style="font-family:ui-monospace,monospace;font-size:12px">${lot ? escHtml(lot) : '<span style="color:var(--muted)">—</span>'}</td>
        <td style="color:var(--muted);font-size:11px">${escHtml(e.note || '')}${reversed ? ' <span class="badge badge-yellow" style="margin-left:6px">reversed</span>' : ''}</td>
        <td class="actions-col">${act}</td>
      </tr>`;
    }).join('');

    return `<div style="border-top:1px solid var(--border)">
      <div style="padding:10px 16px;display:flex;justify-content:space-between;align-items:center;cursor:pointer;user-select:none" onclick="(function(el){const r=el.nextElementSibling; if(r.style.display==='none'){r.style.display='';el.querySelector('.chev').textContent='▾';} else {r.style.display='none';el.querySelector('.chev').textContent='▸';}})(this)">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <span class="chev" style="color:var(--muted);width:14px">▸</span>
          <span style="font-weight:600;font-family:ui-monospace,monospace">${isManual ? '—' : escHtml(grp.key)}</span>
          ${distGuess ? `<span style="color:var(--muted);font-size:12px">${escHtml(distGuess)}</span>` : ''}
          ${typeBits.join(' ')}
        </div>
        <div style="display:flex;align-items:center;gap:14px;font-size:12px">
          <span style="color:var(--muted)">${tsRange}</span>
          <span style="font-weight:600">${grp.totalCs.toFixed(0)} cs</span>
          <span style="color:var(--muted)">· ${grp.entries.length} line${grp.entries.length===1?'':'s'}</span>
        </div>
      </div>
      <div id="${rowId}" style="display:none;padding:0 16px 12px 32px">
        <table style="margin:0;font-size:12px">
          <thead><tr>
            <th>Timestamp</th><th>Item</th><th>Type</th>
            <th style="text-align:right">Amount</th>
            <th>Lot #</th><th>Note</th><th>Actions</th>
          </tr></thead>
          <tbody>${detailRows}</tbody>
        </table>
      </div>
    </div>`;
  }).join('');
}


// Flat, newest-first activity feed -- the old Dashboard "Recent Activity"
// view, merged in as the default Usage Log view. Reuses renderActivityRow so
// the row markup + Reverse button match, and paginates by entry (vs. the
// grouped view, which paginates by PO).
function renderUsageChrono() {
  const container = document.getElementById('usage-container');
  if (!container) return;

  let rows = _applyUsageTypeFilter(_usageCache.slice());
  rows.sort((a, b) => (a.timestamp < b.timestamp ? 1 : -1));

  const total = rows.length;
  if (total === 0) {
    container.innerHTML = '<div class="empty" style="padding:24px">No movements match this filter.</div>';
    _updateUsagePager(0, 0, 0);
    return;
  }

  const totalPages = Math.max(1, Math.ceil(total / usagePageSize));
  if (usagePage >= totalPages) usagePage = totalPages - 1;
  if (usagePage < 0) usagePage = 0;
  const start = usagePage * usagePageSize;
  const end = Math.min(start + usagePageSize, total);
  const paged = rows.slice(start, end);
  _updateUsagePager(start + 1, end, total);

  container.innerHTML = `
    <table>
      <thead><tr>
        <th>Time</th><th>Item</th><th>Type</th>
        <th>Amount</th><th>Note</th><th>Actions</th>
      </tr></thead>
      <tbody>${paged.map(e => renderActivityRow(e, 6)).join('')}</tbody>
    </table>`;
}


// -------------------------------------------------------------------------
// Report
// -------------------------------------------------------------------------
// Production cache shared by the Top Variety by Location chart. Records
// come from /api/production (= what was BAKED per warehouse).
let vrankProdCache = [];

function loadReport() {
  return loadPage('report', _loadReport);
}

async function _loadReport(soft) {
  // Bakery Sales vs. Labor sits at the top of the page now -- kick it off
  // first so it has data on screen by the time the lower cards finish.
  const plh = loadPlhChart().catch(soft('the Sales vs Labor chart', null));
  // Toast sales feed (Top Consumed card) reports its own errors in place.
  loadToastSales();
  await plh;
  const [report, prod] = await Promise.all([
    api('/api/report'),
    api('/api/production'),
  ]);
  vrankProdCache = prod || [];

  // Populate the Top Variety warehouse dropdown immediately after
  // production data loads. Run it BEFORE any other render so a later
  // error can't block it.
  try { _populateRestockWarehouseDropdown(); } catch (e) { console.warn('warehouse dropdown:', e); }

  // Sync date input + render Top Variety chart up front, again with a
  // try/catch so renderChart issues below don't prevent it.
  try { _restockSyncDateInput(); renderRestockedByVarietyLocation(); }
  catch (e) { console.warn('renderRestockedByVarietyLocation:', e); }

  function renderChart(containerId, data, color) {
    const el = document.getElementById(containerId);
    if (!el) return;
    if (!data || !data.length) { el.innerHTML = '<div class="empty">No data yet.</div>'; return; }
    const max = data[0].total || 1;
    el.innerHTML = data.map(d => `
      <div class="chart-bar-row">
        <div class="chart-bar-label" title="${escHtml(d.name)}">${escHtml(d.name)}</div>
        <div class="chart-bar-track">
          <div class="chart-bar-fill" style="width:${Math.round(d.total/max*100)}%;background:${color}"></div>
        </div>
        <div class="chart-bar-val">${d.total.toFixed(1)} ${escHtml(d.unit)}</div>
      </div>`).join('');
  }

  try { renderChart('chart-consumed', report.top_consumed || [], 'var(--red)'); }
  catch (e) { console.warn('chart-consumed:', e); }

}

// ---- Top Variety by Location: variety × location, weekly/monthly ----------
let restockPeriod = 'week';   // 'week' | 'month'

// Anchor date drives which window is shown. Default = a date inside
// the LAST COMPLETED week (= 7 days ago), so the first render lands on
// the most recent Mon-Sun window with full data, not the current
// partial week.
function _restockDefaultAnchor() {
  const d = new Date();
  d.setDate(d.getDate() - 7);
  return _localISODate(d);
}
let restockRefDate = _restockDefaultAnchor();

// Optional warehouse filter. Empty string = show all warehouses.
let restockWarehouse = '';

function setRestockPeriod(p) {
  restockPeriod = p;
  ['week','month','year'].forEach(m => {
    const btn = document.getElementById('restock-period-' + m);
    if (btn) btn.classList.toggle('active', m === p);
  });
  // Snap the date picker to the current window's anchor so the user
  // sees the active period reflected on the input itself.
  _restockSyncDateInput();
  renderRestockedByVarietyLocation();
}
function _restockRef() {
  if (restockRefDate) return new Date(restockRefDate + 'T00:00:00');
  return new Date();
}
function _restockSyncDateInput() {
  const inp = document.getElementById('restock-ref-date');
  if (!inp) return;
  const [since] = _restockWindow();
  inp.value = since;
}
function shiftRestockOffset(delta) {
  const ref = _restockRef();
  if (restockPeriod === 'week') {
    ref.setDate(ref.getDate() + 7 * delta);
  } else if (restockPeriod === 'year') {
    ref.setFullYear(ref.getFullYear() + delta);
  } else {
    ref.setMonth(ref.getMonth() + delta);
  }
  restockRefDate = _localISODate(ref);
  _restockSyncDateInput();
  renderRestockedByVarietyLocation();
}
function resetRestockOffset() {
  // Today = the period containing today (current week or month).
  restockRefDate = _localISODate();
  _restockSyncDateInput();
  renderRestockedByVarietyLocation();
}

function onRestockWarehouseChange() {
  const sel = document.getElementById('restock-warehouse');
  restockWarehouse = sel ? sel.value : '';
  renderRestockedByVarietyLocation();
}
function onRestockRefDateChange() {
  const v = document.getElementById('restock-ref-date').value;
  if (v) {
    restockRefDate = v;
    renderRestockedByVarietyLocation();
  }
}

function _restockWindow() {
  const ref = _restockRef();
  if (restockPeriod === 'week') {
    const day = ref.getDay() || 7;
    const monday = new Date(ref);
    monday.setDate(ref.getDate() - (day - 1));
    const sunday = new Date(monday);
    sunday.setDate(monday.getDate() + 6);
    return [_localISODate(monday), _localISODate(sunday)];
  }
  if (restockPeriod === 'year') {
    const start = new Date(ref.getFullYear(), 0,  1);
    const end   = new Date(ref.getFullYear(), 11, 31);
    return [_localISODate(start), _localISODate(end)];
  }
  const start = new Date(ref.getFullYear(), ref.getMonth(), 1);
  const end   = new Date(ref.getFullYear(), ref.getMonth() + 1, 0);
  return [_localISODate(start), _localISODate(end)];
}

let plhGrain = 'week';        // 'week' | 'month' | 'quarter'
let plhOffset = 0;            // 0 = current window; step is 1 week / 1 month / 1 year
let plhSelectedIndex = null;  // null = window totals; int = drill into that bucket
let _lastPlhData = null;      // cached response so we can re-render KPIs on click
let plhChart = null;

function setPlhGrain(g) {
  plhGrain = g;
  plhOffset = 0;
  plhSelectedIndex = null;
  ['week','month','quarter'].forEach(m => {
    const btn = document.getElementById('plh-grain-' + m);
    if (btn) btn.classList.toggle('active', m === g);
  });
  loadPlhChart();
}

// Bumped by every loadPlhChart(): a response (or a deferred paint) from an
// older call -- the user clicked week, then month -- is dropped instead of
// painting over the newer one.
let _plhSeq = 0;
const _PLH_PAINT_MAX_TRIES = 50;

async function loadPlhChart() {
  const seq = ++_plhSeq;
  const data = await api('/api/report/plh?grain=' + encodeURIComponent(plhGrain) +
                       '&offset=' + encodeURIComponent(plhOffset));
  if (seq !== _plhSeq) return;
  // Defer paint to the next frame so the canvas has real dimensions if the
  // page just transitioned from display:none. Without this, the first
  // chart paint after opening the Report page can render to a 0x0 canvas
  // and show nothing until the user clicks a button. Retries are capped:
  // with the Report page hidden (or Chart.js blocked) this used to spin
  // forever; the next loadReport() repaints anyway.
  let tries = 0;
  const paint = () => {
    if (seq !== _plhSeq) return;
    if (++tries > _PLH_PAINT_MAX_TRIES) return;
    const canvas = document.getElementById('plh-chart');
    if (!canvas || typeof Chart === 'undefined') {
      // Try again shortly if Chart.js or the canvas isn't ready yet.
      setTimeout(paint, 60);
      return;
    }
    const w = canvas.clientWidth || canvas.offsetWidth || 0;
    if (w < 10) {
      // Canvas not laid out yet -- come back next frame.
      requestAnimationFrame(paint);
      return;
    }
    _lastPlhData = data;
    // If the trimmed/changed window shrank past the selected index, drop it.
    if (plhSelectedIndex != null) {
      const n = (data.buckets || []).length;
      if (plhSelectedIndex < 0 || plhSelectedIndex >= n) plhSelectedIndex = null;
    }
    renderPlhChart(data);
    renderPlhSummary(data);
    renderPlhWindowNav(data);
  };
  requestAnimationFrame(paint);
}

// "Data through week of 11/02 · uploaded 3 days ago" under the Sales vs Labor
// chart; red once the newest week ended more than 10 days ago. The chart
// slides its window back to the last populated week, which used to make a
// month-old workbook look like this week's numbers.
function renderBakeryDataThrough(bd) {
  const el = document.getElementById('plh-data-through');
  if (!el) return;
  if (!bd) { el.innerHTML = '&nbsp;'; return; }
  if (!bd.data_through) {
    el.innerHTML = '<span style="color:var(--red);font-weight:600">No bakery workbook data yet — upload the workbook.</span>';
    return;
  }
  const days = bd.days_since_data_through;
  const through = `Data through week of ${formatDate(bd.data_through)}`
    + (bd.data_through_end ? ` (ends ${formatDate(bd.data_through_end)})` : '');
  const up = bd.uploaded_at ? ` · uploaded to the server ${agoWords(bd.uploaded_at)}` : ' · last loaded from the laptop script';
  if (bd.stale) {
    el.innerHTML = `<span style="color:var(--red);font-weight:600">${escHtml(through)} — ${days} days ago. The chart is showing old weeks; upload the current workbook.</span><span>${escHtml(up)}</span>`;
  } else {
    el.innerHTML = `<span style="font-weight:600;color:var(--text)">${escHtml(through)}</span><span>${escHtml(up)}</span>`;
  }
}

function _bakeryMsg(html, kind) {
  const el = document.getElementById('bakery-workbook-msg');
  if (!el) return;
  el.innerHTML = html ? `<div class="notice ${kind === 'error' ? 'notice-red' : 'notice-amber'}" style="margin:8px 0 0 0">${html}</div>` : '';
}

// Upload the "Bakery Model - Sales v. Labor" workbook straight to the server
// (POST /api/admin/bakery-workbook/upload) -- no laptop, no Dropbox copy.
function onBakeryWorkbookChosen(input, force) {
  const file = input && input.files && input.files[0];
  if (!file) return;
  return withBusy('bakery-workbook-btn', async () => {
    _bakeryMsg('', '');
    let r, body = null;
    try {
      r = await fetch('/api/admin/bakery-workbook/upload' + (force ? '?force=1' : ''), {
        method: 'POST', credentials: 'same-origin', body: file,
        headers: { 'Content-Type': 'application/octet-stream',
                   'X-Filename': encodeURIComponent(file.name || '') },
      });
      try { body = await r.json(); } catch (e) { body = null; }
    } catch (e) {
      _bakeryMsg('<strong>Upload failed.</strong> Could not reach the server — check your connection and try again.', 'error');
      return;
    } finally {
      if (!force) input.value = '';        // allow choosing the same file again
    }
    if (r.status === 401) { location.href = '/login?next=' + encodeURIComponent(location.pathname); return; }
    if (!r.ok || !body || body.ok === false) {
      const why = (body && body.error) || `The server refused the file (HTTP ${r.status}).`;
      const probs = (body && body.problems) || [];
      const list = probs.length ? `<ul>${probs.slice(0, 8).map(p => `<li>${escHtml(p)}</li>`).join('')}</ul>` : '';
      _bakeryMsg(`<strong>Workbook not loaded — nothing was changed.</strong> ${escHtml(why)}${list}`, 'error');
      toast('Bakery workbook was not loaded: ' + why, 'error');
      return;
    }
    if (body.unchanged) {
      toast('That is the same workbook as last time — nothing to update.');
    } else {
      toast(`Bakery workbook loaded: ${body.weeks} weeks, data through week of ${formatDate(body.data_through)}.`);
      const notes = (body.notes || []).concat(body.problems || []);
      if (notes.length) _bakeryMsg(`<strong>Loaded, with notes:</strong><ul>${notes.slice(0, 8).map(n => `<li>${escHtml(n)}</li>`).join('')}</ul>`, 'warn');
    }
    plhOffset = 0;
    loadPlhChart();
  });
}

function renderPlhWindowNav(data) {
  renderBakeryDataThrough(data && data.bakery_data);
  const lbl = document.getElementById('plh-window-label');
  if (lbl) lbl.textContent = data && data.window_label ? data.window_label : '';
  const nextBtn = document.getElementById('plh-next');
  if (nextBtn) {
    if (plhOffset <= 0) {
      nextBtn.disabled = true;
      nextBtn.classList.add('disabled');
    } else {
      nextBtn.disabled = false;
      nextBtn.classList.remove('disabled');
    }
  }
  const todayBtn = document.getElementById('plh-today');
  if (todayBtn) {
    if (plhOffset === 0) {
      todayBtn.disabled = true;
      todayBtn.classList.add('disabled');
    } else {
      todayBtn.disabled = false;
      todayBtn.classList.remove('disabled');
    }
  }
}

function shiftPlh(delta) {
  plhOffset = Math.max(0, plhOffset + delta);
  plhSelectedIndex = null;
  loadPlhChart();
}

function resetPlh() {
  if (plhOffset === 0 && plhSelectedIndex == null) return;
  plhOffset = 0;
  plhSelectedIndex = null;
  loadPlhChart();
}

// Toggle bucket selection from a chart click or a programmatic source.
function selectPlhBucket(idx) {
  plhSelectedIndex = (plhSelectedIndex === idx) ? null : idx;
  if (_lastPlhData) {
    // Re-render the bars (so the highlight updates) and the summary
    // (so it switches between window totals and bucket detail).
    renderPlhChart(_lastPlhData);
    renderPlhSummary(_lastPlhData);
  }
}
function clearPlhSelection() {
  if (plhSelectedIndex == null) return;
  plhSelectedIndex = null;
  if (_lastPlhData) {
    renderPlhChart(_lastPlhData);
    renderPlhSummary(_lastPlhData);
  }
}

function _fmtUSD(n) {
  return new Intl.NumberFormat('en-US',
    { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(n || 0);
}
function _fmtUSDFine(n) {
  return new Intl.NumberFormat('en-US',
    { style: 'currency', currency: 'USD', maximumFractionDigits: 2 }).format(n || 0);
}

function renderPlhChart(data) {
  const canvas = document.getElementById('plh-chart');
  if (!canvas || typeof Chart === 'undefined') return;
  const buckets = data.buckets || [];
  const labels       = buckets.map(b => b.label || b.key);
  const salesSeries  = buckets.map(b => b.bakery_sales_dollars || 0);
  const splhSeries   = buckets.map(b =>
    b.splh == null ? null : Math.round(b.splh * 100) / 100);
  // Labor % of sales -- plotted as a percent (0..100) on its own axis.
  
  const laborPctSeries = buckets.map(b =>
    b.labor_pct_of_sales == null
      ? null
      : Math.round(b.labor_pct_of_sales * 1000) / 10);  // 0.437 -> 43.7

  if (plhChart) { plhChart.destroy(); plhChart = null; }
  plhChart = new Chart(canvas.getContext('2d'), {
    type: 'bar',
    data: {
      labels,
      datasets: [
        {
          type: 'bar',
          label: 'Bakery sales',
          data: salesSeries,
          backgroundColor: buckets.map((_, i) =>
            i === plhSelectedIndex ? 'rgba(236, 80, 57, 0.85)'   // accent red
                                   : 'rgba(5, 23, 71, 0.78)'),   // brand navy
          borderColor: buckets.map((_, i) =>
            i === plhSelectedIndex ? 'rgba(236, 80, 57, 1)'
                                   : 'rgba(5, 23, 71, 0.95)'),
          borderWidth: buckets.map((_, i) => i === plhSelectedIndex ? 2.5 : 1),
          yAxisID: 'ySales',
          order: 3,
        },
        {
          type: 'line',
          label: '$ sales per labor hour',
          data: splhSeries,
          borderColor: 'rgba(220, 38, 38, 0.95)',       // red
          backgroundColor: 'rgba(220, 38, 38, 0.15)',
          tension: 0.25,
          pointRadius: 4,
          yAxisID: 'ySplh',
          spanGaps: true,
          order: 1,
        },
        {
          type: 'line',
          label: 'Labor % of sales',
          data: laborPctSeries,
          borderColor: 'rgba(217, 154, 24, 0.95)',      // amber
          backgroundColor: 'rgba(217, 154, 24, 0.15)',
          tension: 0.25,
          pointRadius: 4,
          yAxisID: 'yPct',
          spanGaps: true,
          order: 2,
        },
      ],
    },
    options: {
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      onHover: (event, elements, chart) => {
        // Show a pointer on bars so the user knows they're clickable.
        chart.canvas.style.cursor = elements.length ? 'pointer' : '';
      },
      onClick: (event, elements) => {
        // Use Chart.js's hit-test rather than just the first element so a
        // click anywhere along the index (lines + bars stack on top of
        // each other) selects the correct bucket.
        const hit = (elements && elements.length) ? elements[0].index : null;
        if (hit != null) selectPlhBucket(hit);
      },
      scales: {
        ySales: {
          beginAtZero: true,
          position: 'left',
          title: { display: true, text: 'Bakery sales ($)' },
          ticks: {
            callback: v => '$' + Number(v).toLocaleString(),
          },
        },
        ySplh: {
          beginAtZero: true,
          position: 'right',
          grid: { drawOnChartArea: false },
          title: { display: true, text: '$ sales / labor hour' },
          ticks: {
            callback: v => '$' + Number(v).toFixed(0),
          },
        },
        yPct: {
          beginAtZero: true,
          position: 'right',
          // Cap y-axis around the worst observed week + a little headroom.
          // Computed dynamically so a 50% labor-cost week is still on chart.
          suggestedMax: Math.max(
            10,
            Math.ceil(Math.max(...laborPctSeries.filter(v => v != null), 0) + 10)
          ),
          offset: true,
          grid: { drawOnChartArea: false },
          title: { display: true, text: 'Labor % of sales' },
          ticks: {
            callback: v => Number(v).toFixed(0) + '%',
          },
        },
      },
      plugins: {
        tooltip: {
          callbacks: {
            label(ctx) {
              // Default label formatting per series.
              const lbl = ctx.dataset.label || '';
              const v   = ctx.parsed.y;
              if (v == null) return `${lbl}: --`;
              if (lbl.startsWith('Bakery sales'))
                return `${lbl}: ${_fmtUSD(v)}`;
              if (lbl.startsWith('$ sales per labor hour'))
                return `${lbl}: ${_fmtUSDFine(v)}`;
              if (lbl.startsWith('Labor %'))
                return `${lbl}: ${v.toFixed(1)}%`;
              return `${lbl}: ${v}`;
            },
            afterBody(ctx) {
              const i = ctx[0].dataIndex;
              const b = buckets[i] || {};
              const out = [];
              const bxH = b.bakery_xlsx_labor_hours || 0;
              const bxD = b.bakery_xlsx_labor_dollars || 0;
              if (bxH || bxD) {
                out.push(`Labor (bakery model): ${bxH.toFixed(1)} hrs · ${_fmtUSD(bxD)}`);
              }
              return out;
            },
          },
        },
        legend: { position: 'top', labels: { boxWidth: 16 } },
      },
    },
  });
}

function renderPlhSummary(data) {
  const wrap = document.getElementById('plh-summary');
  if (!wrap) return;
  const buckets = data.buckets || [];

  // Build a "totals" object scoped either to the whole window (default)
  // or to the single bucket the user clicked on. SPLH + labor % use
  // bakery-model labor only, matching the workbook (I11 hours, O10 SPLH).
  const selected = (plhSelectedIndex != null && buckets[plhSelectedIndex])
    ? buckets[plhSelectedIndex]
    : null;

  let total, scopeLabel, headerHtml;
  if (selected) {
    total = {
      cs:    selected.total_cs || 0,
      hrs:   selected.bakery_xlsx_labor_hours   || 0,
      cost:  selected.bakery_xlsx_labor_dollars || 0,
      sales: selected.bakery_sales_dollars || 0,
      byCh:  Object.assign({}, selected.bakery_sales_by_channel || {}),
    };
    scopeLabel = selected.label || selected.key || 'Selected period';
    headerHtml = `
      <div style="grid-column:1 / -1;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:4px">
        <div style="font-size:13px;color:var(--muted)">
          Showing detail for <strong style="color:var(--text)">${escHtml(scopeLabel)}</strong>
        </div>
        <button class="btn btn-ghost btn-sm" onclick="clearPlhSelection()">
          Show window total
        </button>
      </div>`;
  } else {
    total = buckets.reduce((acc, b) => {
      acc.cs    += (b.total_cs || 0);
      acc.hrs   += (b.bakery_xlsx_labor_hours   || 0);
      acc.cost  += (b.bakery_xlsx_labor_dollars || 0);
      acc.sales += (b.bakery_sales_dollars || 0);
      for (const [ch, v] of Object.entries(b.bakery_sales_by_channel || {})) {
        acc.byCh[ch] = (acc.byCh[ch] || 0) + (Number(v) || 0);
      }
      return acc;
    }, { cs: 0, hrs: 0, cost: 0, sales: 0, byCh: {} });
    scopeLabel = data.window_label || 'Window';
    headerHtml = `
      <div style="grid-column:1 / -1;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:4px">
        <div style="font-size:13px;color:var(--muted)">
          Window total &middot; <strong style="color:var(--text)">${escHtml(scopeLabel)}</strong>
          ${buckets.length > 1 ? '&nbsp;&nbsp;<span style="font-size:12px">Click a bar to drill into a single period.</span>' : ''}
        </div>
        <div></div>
      </div>`;
  }
  const splh    = total.hrs   ? total.sales / total.hrs : null;
  const laborPc = total.sales ? total.cost  / total.sales : null;

  // Headline cards (the three the user wants front-and-center) get the
  // 'kpi-hero' tag; everything else uses the default style.
  const cards = [
    { hero: true,  label: 'Bakery sales (window)', value: total.sales ? _fmtUSD(total.sales) : '—' },
    { hero: true,  label: '$SPLH (sales/hr)',      value: splh == null ? '—' : _fmtUSDFine(splh) },
    { hero: true,  label: 'Labor % of sales',
      value: laborPc == null ? '—' : (laborPc * 100).toFixed(1) + '%' },
    { hero: false, label: 'Labor cost',            value: _fmtUSD(total.cost) },
    { hero: false, label: 'Labor hours',           value: total.hrs ? total.hrs.toFixed(1) : '—' },
    { hero: false, label: 'Cases produced',        value: total.cs.toLocaleString() },
  ];

  // Channel breakdown card -- spans full row, lists each channel + $.
  const chEntries = Object.entries(total.byCh)
    .sort((a, b) => b[1] - a[1]);
  const channelHtml = chEntries.length
    ? `
      <div class="card" style="padding:12px 14px;grid-column:1 / -1">
        <div style="color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:6px">
          Bakery sales by channel (window)
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:18px;font-size:14px">
          ${chEntries.map(([ch, v]) => `
            <div>
              <div style="color:var(--muted);font-size:11px">${escHtml(ch)}</div>
              <div style="font-weight:600">${escHtml(_fmtUSD(v))}
                <span style="color:var(--muted);font-weight:400;font-size:12px">
                  (${total.sales ? ((v / total.sales) * 100).toFixed(1) : '0.0'}%)
                </span>
              </div>
            </div>`).join('')}
        </div>
      </div>`
    : '';

  wrap.innerHTML = headerHtml + cards.map(c => {
    const heroStyle = c.hero
      ? 'padding:14px 16px;background:var(--surface);border:1px solid var(--border);box-shadow:0 1px 2px rgba(5,23,71,0.04)'
      : 'padding:12px 14px';
    const valueStyle = c.hero
      ? 'font-size:26px;font-weight:800;letter-spacing:-0.01em'
      : 'font-size:20px;font-weight:700';
    let toneColor = '';
    if (c.tone === 'green') toneColor = 'color:var(--green)';
    else if (c.tone === 'amber') toneColor = 'color:#B07F0E';
    else if (c.tone === 'red') toneColor = 'color:var(--red)';
    return `
      <div class="card" style="${heroStyle}">
        <div style="color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:0.5px">${escHtml(c.label)}</div>
        <div style="${valueStyle};${toneColor}">${escHtml(c.value)}</div>
      </div>`;
  }).join('') + channelHtml;
}

// Collapse warehouse aliases so the dropdown and chart don't show
// duplicate buckets for the same physical location. Add to this map
// whenever a new shorthand appears in production data.
const _RESTOCK_WAREHOUSE_ALIASES = {
  'CWF':   'Chefs Warehouse, FL',
  'CWFL':  'Chefs Warehouse, FL',
  'CWNY':  'Chefs Warehouse, NY',
  'CWC':   'Chefs Warehouse, Chicago',
  'CWMID': 'Chefs Warehouse, Mid-Atlantic',
};
function _normalizeWarehouseName(raw) {
  if (!raw) return '';
  const t = String(raw).trim();
  return _RESTOCK_WAREHOUSE_ALIASES[t.toUpperCase()] || t;
}

// Map raw_variety patterns (PARB-EVERYTHING, PLAIN SLICED, CINN RAISIN,
// JALAPENO-CHEDDAR, etc.) back to a canonical flavor name. Used when
// the structured variety field is missing or set to a non-flavor
// sentinel like "In-House Inventory" — the parser sometimes leaves
// that placeholder when it can't classify a line.
const _VARIETY_PATTERNS = [
  // order matters: more specific first
  { rx: /JALAPENO[\s\-]*CHEDDAR/i, name: 'Jalapeno Cheddar' },
  { rx: /WHOLE[\s\-]*WHEAT[\s\-]*EVERYTHING/i, name: 'Whole Wheat Everything' },
  { rx: /WHOLE[\s\-]*WHEAT/i, name: 'Whole Wheat' },
  { rx: /CINN[\.\s\-]*RAISIN/i, name: 'Cinnamon Raisin' },
  { rx: /CINNAMON[\s\-]*RAISIN/i, name: 'Cinnamon Raisin' },
  // Bare "CINNAMON" (e.g. PARB-CINNAMON) collapses into Cinnamon
  // Raisin - that's the only cinnamon-bearing bagel variety on the
  // H&H menu, and the parser sometimes drops the "RAISIN" suffix.
  { rx: /CINNAMON/i, name: 'Cinnamon Raisin' },
  { rx: /BLUEBERRY/i, name: 'Blueberry' },
  { rx: /POPPY/i, name: 'Poppy Seed' },
  { rx: /SESAME/i, name: 'Sesame' },
  { rx: /ASIAGO/i, name: 'Asiago' },
  { rx: /PUMPERNICKEL/i, name: 'Pumpernickel' },
  { rx: /ONION/i, name: 'Onion' },
  { rx: /EVERYTHING/i, name: 'Everything' },
  { rx: /\bEGG\b/i, name: 'Egg' },
  { rx: /\bPLAIN\b/i, name: 'Plain' },
];

// Variety strings that aren't real flavors. Anything matching these
// gets routed through raw_variety pattern matching; if that fails we
// bucket as "Other" so the chart never shows them as a top variety.
const _VARIETY_BLOCKLIST = new Set([
  'in-house inventory',
  'in house inventory',
  'unknown',
  'total',
  'assorted',
  'asst',
  'mini asst',
  '',
]);

// Canonical aliases applied to the final variety name after pattern
// matching - lets us consolidate real-flavor strings that should map
// onto a parent variety. (e.g. "Cinnamon" on its own means Cinnamon
// Raisin in the H&H menu - there is no plain Cinnamon bagel.)
const _VARIETY_ALIASES = {
  'cinnamon': 'Cinnamon Raisin',
};

function _normalizeVarietyName(variety, raw_variety) {
  const cooked = String(variety || '').trim();
  const cookedLower = cooked.toLowerCase();
  const isBadCooked = _VARIETY_BLOCKLIST.has(cookedLower);
  // If the structured variety is a real flavor (not blocklisted), use
  // it - but still pass through the alias map in case it's a synonym
  // of another variety.
  if (cooked && !isBadCooked) {
    return _VARIETY_ALIASES[cookedLower] || cooked;
  }
  // Try to extract a known flavor from the raw_variety string.
  const raw = String(raw_variety || '').trim();
  if (raw) {
    for (const p of _VARIETY_PATTERNS) {
      if (p.rx.test(raw)) {
        return _VARIETY_ALIASES[p.name.toLowerCase()] || p.name;
      }
    }
  }
  return 'Other';
}

function _populateRestockWarehouseDropdown() {
  const sel = document.getElementById('restock-warehouse');
  if (!sel) return;
  // Collect unique normalized warehouses across the full production
  // cache so the user can pick any one even if it had no rows in the
  // current window.
  const names = new Set();
  (vrankProdCache || []).forEach(r => {
    const wh = _normalizeWarehouseName(r.warehouse || r.warehouse_raw || '');
    if (wh) names.add(wh);
  });
  const sorted = [...names].sort((a, b) => a.localeCompare(b));
  const current = restockWarehouse;
  sel.innerHTML = '<option value="">All warehouses</option>' +
    sorted.map(n => `<option value="${escHtml(n)}"${n === current ? ' selected' : ''}>${escHtml(n)}</option>`).join('');
}

function renderRestockedByVarietyLocation() {
  const el = document.getElementById('chart-restocked');
  if (!el) return;

  _populateRestockWarehouseDropdown();

  const [since, until] = _restockWindow();
  const lbl = document.getElementById('restock-range-label');
  if (lbl) {
    const whNote = restockWarehouse ? ` · ${escHtml(restockWarehouse)}` : ' · all warehouses';
    const periodWord = restockPeriod === 'year'  ? 'one year, broken into quarters'
                     : restockPeriod === 'month' ? 'one month'
                     : 'one week';
    lbl.innerHTML = `Showing ${formatDate(since)} \u2013 ${formatDate(until)} (${periodWord})${whNote}`;
  }
  // Filter production records to the window (and warehouse if set)
  const records = (vrankProdCache || []).filter(r => {
    const d = (r.production_date || '').slice(0, 10);
    if (!d) return false;
    if (since && d < since) return false;
    if (until && d > until) return false;
    if (restockWarehouse) {
      const wh = _normalizeWarehouseName(r.warehouse || r.warehouse_raw || '');
      if (wh !== restockWarehouse) return false;
    }
    return true;
  });

  if (records.length === 0) {
    const where = restockWarehouse ? ` at ${escHtml(restockWarehouse)}` : '';
    el.innerHTML = `<div class="empty">No production logged in this window${where}.</div>`;
    return;
  }

  // Variety -> { total, byWarehouse, byQuarter }. variety is the
  // canonical flavor name; "In-House Inventory" and other placeholder
  // values get re-mapped from raw_variety so they don't appear as
  // their own row. byQuarter is only populated in 'year' mode so we
  // can render the Q1/Q2/Q3/Q4 mini-breakdown inline.
  const byVariety = {};
  let grandTotal = 0;
  records.forEach(r => {
    const wh = _normalizeWarehouseName(r.warehouse || r.warehouse_raw || '') || 'Unassigned';
    const dateStr = (r.production_date || '').slice(0, 10);
    const m = parseInt((dateStr.split('-')[1] || '0'), 10);  // 1..12
    const qIdx = m ? Math.floor((m - 1) / 3) : -1;            // 0..3
    (r.lines || []).forEach(L => {
      const v = _normalizeVarietyName(L.variety, L.raw_variety);
      const cs = Number(L.cs_count) || 0;
      if (cs <= 0) return;
      const slot = byVariety[v] = byVariety[v] || {
        variety: v, total: 0, byWh: {}, byQuarter: [0, 0, 0, 0],
      };
      slot.total += cs;
      slot.byWh[wh] = (slot.byWh[wh] || 0) + cs;
      if (qIdx >= 0) slot.byQuarter[qIdx] += cs;
      grandTotal += cs;
    });
  });

  // Sort varieties by total cs descending, but always pin the
  // "Other" bucket to the very bottom - it's an aggregation of rows
  // we couldn't classify, not a true bagel variety. The user wanted
  // it visible (for transparency) but not competing with real
  // flavors in the ranking.
  const sorted = Object.values(byVariety).sort((a, b) => {
    if (a.variety === 'Other' && b.variety !== 'Other') return  1;
    if (b.variety === 'Other' && a.variety !== 'Other') return -1;
    return b.total - a.total;
  });
  // overallMax uses the largest non-"Other" total so the bar widths
  // reflect real-flavor scale, not a possibly outsized Other bucket.
  const overallMax = (sorted.find(v => v.variety !== 'Other') || sorted[0] || { total: 1 }).total || 1;

  el.innerHTML = sorted.map((v, i) => {
    const barPct = Math.round((v.total / overallMax) * 100);
    // Stack rank position. The "Other" bucket is intentionally pinned
    // below the ranking, so it gets a dash instead of a number to keep
    // the rank sequence honest (real flavors number 1..N).
    const rankLabel = (v.variety === 'Other') ? '—' : `${i + 1}.`;

    // Breakdown line: quarter view in 'year' mode, warehouse list otherwise.
    let breakdown, subtitle;
    if (restockPeriod === 'year') {
      // Q1-Q4 mini-bars sized against the largest quarter for THIS variety
      // so users can eyeball seasonality (which quarters skew high vs low).
      const qMax = Math.max(...v.byQuarter) || 1;
      const parts = ['Q1','Q2','Q3','Q4'].map((lbl, i) => {
        const n     = v.byQuarter[i];
        const pct   = Math.round((n / qMax) * 100);
        const share = v.total ? Math.round((n / v.total) * 100) : 0;
        return `<span title="${lbl}: ${n} cs (${share}% of variety total)" style="display:inline-flex;align-items:center;gap:4px;white-space:nowrap">
          <span style="color:var(--muted);font-weight:600">${lbl}</span>
          <span style="display:inline-block;width:36px;height:6px;background:var(--border);border-radius:3px;overflow:hidden;vertical-align:middle">
            <span style="display:block;width:${pct}%;height:100%;background:var(--green)"></span>
          </span>
          <span style="color:var(--muted)">${n}</span>
        </span>`;
      }).join('&nbsp;&nbsp;');
      breakdown = parts;
      subtitle = '4 quarters';
    } else {
      const sortedWh = Object.entries(v.byWh).sort((a, b) => b[1] - a[1]);
      const head = sortedWh.slice(0, 4).map(([w, n]) =>
        `<span style="white-space:nowrap">${escHtml(w)}&nbsp;<span style="color:var(--muted)">${n}</span></span>`
      ).join(' · ');
      const more = sortedWh.length > 4
        ? ` · <span style="color:var(--muted)">+${sortedWh.length - 4} more</span>` : '';
      breakdown = head + more;
      subtitle = `${sortedWh.length} location${sortedWh.length === 1 ? '' : 's'}`;
    }

    const isOther = v.variety === 'Other';
    const labelTitle = isOther
      ? 'Production rows whose variety couldn\'t be classified (ASSORTED, MINI ASST, TOTAL, sliced totals, or blank lines). Working to resolve the underlying parser ambiguity so these get attributed to a real bagel variety.'
      : v.variety;
    const labelSubtitle = isOther
      ? '<span style="font-style:italic">unclassified rows</span>'
      : subtitle;
    return `<div class="chart-bar-row" style="align-items:flex-start;gap:12px;padding:6px 0${isOther ? ';opacity:0.75' : ''}">
      <div class="chart-bar-label" title="${escHtml(labelTitle)}" style="min-width:140px">
        <div style="font-weight:600;display:flex;align-items:baseline;gap:6px">
          <span style="color:var(--muted);font-weight:500;min-width:22px;text-align:right;font-variant-numeric:tabular-nums">${rankLabel}</span>
          <span>${escHtml(v.variety)}</span>
        </div>
        <div style="color:var(--muted);font-size:11px;margin-top:2px;padding-left:28px">${labelSubtitle}</div>
      </div>
      <div style="flex:1;min-width:120px">
        <div class="chart-bar-track">
          <div class="chart-bar-fill" style="width:${barPct}%;background:var(--green)"></div>
        </div>
        <div style="font-size:11px;color:var(--muted);margin-top:4px">${breakdown}</div>
      </div>
      <div class="chart-bar-val">${v.total.toFixed(0)} <span style="color:var(--muted);font-size:11px">cs &middot; ${grandTotal ? ((v.total / grandTotal) * 100).toFixed(1) : '0.0'}%</span></div>
    </div>`;
  }).join('');
}

// -------------------------------------------------------------------------
// Modals – Add / Edit item
// -------------------------------------------------------------------------
async function openAddModal() {
  await ensureWarehouses();
  editingName = null;
  document.getElementById('modal-title').textContent = 'Add Item';
  const hw = document.getElementById('f-hidden-wrap');
  if (hw) hw.style.display = 'none';
  ['f-name','f-qty','f-unit','f-cat','f-price','f-threshold',
   'f-case-cost','f-case-size','f-weekly'].forEach(id => {
    document.getElementById(id).value = '';
  });
  document.getElementById('f-distributor').value = '';
  populateWarehouseSelect(document.getElementById('f-warehouse'), '', '', false);
  document.getElementById('f-name').removeAttribute('readonly');
  document.getElementById('item-modal').classList.add('open');
  document.getElementById('f-name').focus();
}

// What the Edit modal showed when it opened: {fields as the form holds them,
// updated: the item's server stamp}. Save sends ONLY the fields that differ
// from this, plus the stamp, so (a) changing a price no longer rewrites
// on-hand and books a "manual correction", and (b) a tab left open cannot
// overwrite a count that landed since.
let _editBaseline = null;

function _itemFormValues() {
  const num = id => document.getElementById(id).value.trim();
  const hb = document.getElementById('f-hidden');
  return {
    quantity: num('f-qty'),
    unit: document.getElementById('f-unit').value.trim(),
    category: document.getElementById('f-cat').value.trim(),
    price: num('f-price'),
    distributor: document.getElementById('f-distributor').value,
    warehouse: document.getElementById('f-warehouse').value,
    low_stock_threshold: num('f-threshold'),
    case_cost: num('f-case-cost'),
    case_size: num('f-case-size'),
    weekly_usage: num('f-weekly'),
    hidden: hb ? !!hb.checked : false,
  };
}

async function openEditModal(name, forceReload) {
  await ensureWarehouses();
  // Resolve the item from the cache; refetch if it isn't there yet.
  let item = forceReload ? null : findCachedItem(name);
  if (!item) {
    try {
      // include_hidden: a hidden SKU must still be editable (to un-hide it).
      inventoryCache = await api('/api/inventory?include_hidden=1');
    } catch (e) {
      toast(`Could not load "${name}" for editing: ${errText(e)}`, 'error');
      return;
    }
    item = findCachedItem(name);
  }
  if (!item) {
    toast(`Could not load "${name}" for editing.`, 'error');
    return;
  }
  editingName = item.name;
  document.getElementById('modal-title').textContent = 'Edit Item';
  document.getElementById('f-name').value = item.name;
  document.getElementById('f-name').setAttribute('readonly', true);
  document.getElementById('f-qty').value = item.quantity;
  document.getElementById('f-unit').value = item.unit;
  document.getElementById('f-cat').value = item.category;
  document.getElementById('f-price').value = item.price || '';
  document.getElementById('f-distributor').value = item.distributor || '';
  populateWarehouseSelect(
    document.getElementById('f-warehouse'),
    item.distributor || '',
    item.warehouse || '',
    false
  );
  document.getElementById('f-threshold').value = item.low_stock_threshold;
  document.getElementById('f-case-cost').value = item.case_cost || '';
  document.getElementById('f-case-size').value = item.case_size || '';
  document.getElementById('f-weekly').value = item.weekly_usage || '';
  const hw = document.getElementById('f-hidden-wrap');
  if (hw) hw.style.display = '';
  const hb = document.getElementById('f-hidden');
  if (hb) hb.checked = !!item.hidden;
  // Snapshot AFTER filling the form, so "changed" means "the user changed it".
  _editBaseline = { name: item.name, updated: item.updated || '', values: _itemFormValues() };
  document.getElementById('item-modal').classList.add('open');
}

function submitItem() {
  return withBusy('item-submit', _submitItem);
}

async function _submitItem() {
  const name = document.getElementById('f-name').value.trim();
  const qty  = Math.round(parseFloat(document.getElementById('f-qty').value));
  const unit = document.getElementById('f-unit').value.trim();
  const cat  = document.getElementById('f-cat').value.trim() || 'general';
  const price = parseFloat(document.getElementById('f-price').value) || 0;
  const distributor = document.getElementById('f-distributor').value;
  const warehouse = document.getElementById('f-warehouse').value;
  const threshold = Math.round(parseFloat(document.getElementById('f-threshold').value)) || 1;
  const caseCost = parseFloat(document.getElementById('f-case-cost').value) || 0;
  const caseSize = parseInt(document.getElementById('f-case-size').value) || 0;
  const weekly = parseFloat(document.getElementById('f-weekly').value) || 0;

  if (!name || isNaN(qty) || !unit) {
    toast('Name, quantity and unit are required.', 'error');
    return;
  }

  const full = {
    quantity: qty, unit, category: cat, price, distributor, warehouse,
    low_stock_threshold: threshold,
    case_cost: caseCost, case_size: caseSize, weekly_usage: weekly,
  };

  try {
    if (editingName) {
      const hb = document.getElementById('f-hidden');
      if (hb) full.hidden = hb.checked;
      // Only what the user actually changed. On-hand in particular is sent
      // ONLY when the Quantity box was edited: the box shows a rounded
      // number, and sending it back on every save rewrote 212.4 cs as 212
      // and logged a manual correction nobody made.
      const base = (_editBaseline && _editBaseline.name === editingName) ? _editBaseline : null;
      const now = _itemFormValues();
      const payload = {};
      Object.keys(full).forEach(k => {
        if (!base || String(now[k]) !== String(base.values[k])) payload[k] = full[k];
      });
      if (!Object.keys(payload).length) {
        toast(`No changes to "${editingName}".`);
        closeModal('item-modal');
        return;
      }
      if (base && base.updated) payload.expected_updated = base.updated;
      await api(`/api/inventory/${encodeURIComponent(editingName)}`, 'PUT', payload);
      toast(`Updated "${editingName}".`);
    } else {
      await api('/api/inventory', 'POST', { name, ...full });
      toast(`Added "${name}".`);
    }
  } catch (e) {
    if (e && e.silent) return;
    const changed = e && e.status === 409 && e.body && e.body.error === 'changed';
    if (changed && editingName) {
      // Someone (or a count) changed this item after the modal opened.
      // Nothing was saved; show the item as it is now and let them redo it.
      toast(`"${editingName}" was changed by someone else while this window was open. `
        + 'Nothing was saved — it has been reloaded with the current numbers; make your change again.', 'error');
      await loadInventory();
      await openEditModal(editingName, true);
      return;
    }
    toast((editingName ? 'Could not save: ' : 'Could not add: ') + errText(e), 'error');
    return;
  }
  closeModal('item-modal');
  loadInventory();
  loadDashboard();
}

// -------------------------------------------------------------------------
// Modals – Use / Restock
// -------------------------------------------------------------------------


function submitTxn() {
  return withBusy('txn-submit', _submitTxn);
}

async function _submitTxn() {
  const amount = Math.round(parseFloat(document.getElementById('txn-amount').value));
  const note = document.getElementById('txn-note').value.trim();
  if (isNaN(amount) || amount <= 0) {
    toast('Enter a valid whole-case amount.', 'error');
    return;
  }
  const url = txnType === 'use' ? '/api/use' : '/api/restock';
  try {
    await api(url, 'POST', { name: txnItemName, amount, note, request_id: newRequestId() });
  } catch (e) {
    if (e && e.silent) return;
    toast(`Could not ${txnType === 'use' ? 'record the usage' : 'add the stock'}: ${errText(e)}`, 'error');
    return;
  }
  toast(`${txnType === 'use' ? 'Used' : 'Restocked'} ${amount} of "${txnItemName}".`);
  closeModal('txn-modal');
  if (currentPage === 'inventory') loadInventory();
  else if (currentPage === 'usage') loadUsage();
  loadDashboard();
}

// -------------------------------------------------------------------------
// Modal helpers
// -------------------------------------------------------------------------
function closeModal(id) {
  document.getElementById(id).classList.remove('open');
}
// Close on backdrop click
document.querySelectorAll('.modal-overlay').forEach(overlay => {
  overlay.addEventListener('click', e => {
    if (e.target === overlay) overlay.classList.remove('open');
  });
});
// Close on Escape
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') document.querySelectorAll('.modal-overlay.open').forEach(m => m.classList.remove('open'));
});
// Submit on Enter in modal inputs
document.addEventListener('keydown', e => {
  if (e.key === 'Enter' && e.target.tagName === 'INPUT') {
    const itemModal = document.getElementById('item-modal');
    const txnModal = document.getElementById('txn-modal');
    if (itemModal.classList.contains('open')) submitItem();
    else if (txnModal.classList.contains('open')) submitTxn();
  }
});

// -------------------------------------------------------------------------
// On-order column rendering
// -------------------------------------------------------------------------
function renderOnOrder(item) {
  const qty = +(item.on_order_qty || 0);
  if (!qty) return '<span style="color:var(--muted)">—</span>';
  // The next arrival date and where it came from (on_order_next_kind). Nothing
  // still on order is a CONFIRMED arrival -- a confirmed delivery rolls into
  // on-hand -- so only a date staff typed gets the check ("set by you");
  // Lineage's appointment reads "appt", anything else "est.".
  const dateStr = item.on_order_next_arrival || item.on_order_next_eta || '';
  const kind = item.on_order_next_kind || (item.on_order_next_is_actual ? 'operator' : 'estimate');
  const dateFormatted = formatDate(dateStr);
  const badge = `<span class="badge badge-blue" title="${escHtml(qty.toFixed(0) + ' cs on order')}">+${qty.toFixed(0)}</span>`;
  if (!dateFormatted) {
    return badge + ` <span style="color:var(--muted);font-size:11px" title="pending lead time">pending</span>`;
  }
  if (kind === 'operator') {
    const tip = `Arrival ${dateFormatted} set by you on the Pending POs tab`;
    return badge + ` <span style="color:var(--green);font-weight:600;font-size:11px" title="${escHtml(tip)}">&#10003; ${dateFormatted} <span style="font-weight:400">set by you</span></span>`;
  }
  if (kind === 'appointment') {
    const tip = `Lineage delivery appointment ${dateFormatted} - not yet confirmed delivered`;
    return badge + ` <span style="color:var(--muted);font-size:11px" title="${escHtml(tip)}">appt ${dateFormatted}</span>`;
  }
  const tip = `Estimated arrival ${dateFormatted} - not confirmed`;
  return badge + ` <span style="color:var(--muted);font-style:italic;font-size:11px" title="${escHtml(tip)}">est. ${dateFormatted}</span>`;
}

// -------------------------------------------------------------------------
// Column sort state for the inventory table.
// Single source of truth: clicking a header toggles asc -> desc -> none.
// -------------------------------------------------------------------------
let invSortKey = null;
let invSortDir = 0;   // 1 = asc, -1 = desc, 0 = none

function _sortValue(item, key) {
  if (key === 'status') {
    if (item.quantity <= item.low_stock_threshold) return 0;
    if (item.quantity <= item.low_stock_threshold * 1.5) return 1;
    return 2;
  }
  const v = item[key];
  if (v == null) return '';
  if (typeof v === 'number') return v;
  return String(v).toLowerCase();
}


function updateSortIndicators(tbodyId) {
  // Walk the matching thead and set sort-asc / sort-desc classes.
  const map = { 'inv-tbody': 'inv-thead-row', 'pending-tbody': 'pending-thead-row' };
  const headRow = document.getElementById(map[tbodyId]);
  if (!headRow) return;
  const state = tbodyId === 'inv-tbody'
    ? { key: invSortKey, dir: invSortDir }
    : { key: pendingSortKey, dir: pendingSortDir };
  headRow.querySelectorAll('th.sortable').forEach(th => {
    th.classList.remove('sort-asc', 'sort-desc');
    if (th.dataset.sort === state.key && state.dir === 1) th.classList.add('sort-asc');
    else if (th.dataset.sort === state.key && state.dir === -1) th.classList.add('sort-desc');
  });
}


// -------------------------------------------------------------------------
// Pending POs page
// -------------------------------------------------------------------------
let pendingSortKey = 'ordered_at';
let pendingSortDir = 1;        // earliest first by default
let pendingFilterMode = 'all'; // 'all' | 'overdue' | 'noship' | 'pallet'
let pendingCache = [];          // flat list of {entry, item} pairs
let editingPos = new Set();     // PO#s ticked into inline-edit via the row checkbox
let pendingSearchQuery = '';    // PO# substring filter (full or partial)

function onPendingSearchInput() {
  const el = document.getElementById('pending-filter-search');
  pendingSearchQuery = ((el && el.value) || '').trim().toLowerCase();
  renderPendingPOs();
}

function setPendingFilter(mode) {
  pendingFilterMode = mode;
  ['all', 'overdue', 'noship', 'pallet'].forEach(m => {
    const btn = document.getElementById('pending-filter-' + m);
    if (btn) btn.classList.toggle('active', m === mode);
  });
  renderPendingPOs();
}


// Stash of Chefs Warehouse PO groups, kept separate from `pendingCache`
// (which is built from inventory `on_order` pairs). CW POs don't live
// in inventory.json by design — they're merged into the Pending POs
// page render only, never the Inventory tab. We fetch the FULL CW set
// (status=all) once and filter client-side so the Status dropdown and
// the In Production section can both work off one dataset.
let cwPendingGroups = [];
let ledgerGroups = [];        // Phase 2b: records from /api/pos/ledger (single source)
let usingLedger = false;      // true when the ledger read succeeded (else legacy fallback)
// Arrived inventory-side POs (USF/Cheney) reconstructed from the usage
// log by /api/arrived-pos. These no longer live in `on_order` (they
// rolled over into quantity), so without this the Arrived view could
// only ever show Chefs Warehouse POs.
let arrivedInvGroups = [];
let freightShipIndex = {};      // normalized PO key -> verified ship date (Lineage freight)
let statusOverrides = {};       // normalized PO key -> manual status override
let modifyPoMap = {};           // po_number -> modify-modal info
let modifyPoOrder = [];         // PO numbers in display order (for the filter list)
let modifySelectedPo = '';      // currently selected PO in the Modify modal

// Status dropdown changed — re-render. All status slices are computed
// client-side from the full dataset, so no reload is required.
function onPendingStatusChange() {
  renderPendingPOs();
}

function _currentPendingStatus() {
  const el = document.getElementById('pending-filter-status');
  return (el && el.value) || 'pending';
}

function loadPendingPOs() {
  return loadPage('pending-pos', _loadPendingPOs);
}

// Shown above the Pending POs table when the canonical PO ledger could not
// be read and the tab fell back to stitching the older sources together.
// That fallback used to be announced with a console.warn only.
let pendingLegacyReason = '';

function renderPendingLegacyNotice() {
  const page = document.getElementById('page-pending-pos');
  if (!page) return;
  let el = document.getElementById('pending-legacy-notice');
  if (!pendingLegacyReason) { if (el) el.remove(); return; }
  if (!el) {
    el = document.createElement('div');
    el.id = 'pending-legacy-notice';
    el.className = 'notice notice-amber';
    const status = page.querySelector(':scope > .load-status');
    const anchor = status || page.querySelector(':scope > .page-header');
    if (anchor && anchor.nextSibling) page.insertBefore(el, anchor.nextSibling);
    else page.appendChild(el);
  }
  el.innerHTML = `<strong>Showing a simpler backup view of the POs.</strong> The main PO list could not be loaded
    (${escHtml(pendingLegacyReason)}), so statuses, baked totals and delivery notes below may be incomplete.
    <button class="btn btn-ghost btn-sm" style="margin-left:8px" onclick="loadPendingPOs()">Try again</button>`;
}

async function _loadPendingPOs(soft) {
  refreshFlowAlerts();
  await ensureWarehouses();
  // Populate warehouse filter dropdown
  const wSel = document.getElementById('pending-filter-warehouse');
  if (wSel.options.length <= 1) {
    populateWarehouseSelect(wSel, '', '', true);
  }
  // Phase 2b: read the canonical PO ledger as the single source. Fall
  // back to the legacy multi-source stitch only if the ledger read fails.
  let ledgerOk = false, ledgerRows = [];
  pendingLegacyReason = '';
  try {
    const lg = await api('/api/pos/ledger');
    if (lg && Array.isArray(lg.pos)) { ledgerRows = lg.pos; ledgerOk = true; }
    else pendingLegacyReason = 'the server sent an unexpected reply';
  } catch (e) {
    if (e && e.silent) throw e;
    console.warn('PO ledger fetch failed; using legacy sources:', e);
    pendingLegacyReason = errText(e);
  }
  // Only swap the data in once the read has succeeded, so a failed refresh
  // leaves the last good table on screen.
  if (ledgerOk) { ledgerGroups = ledgerRows; usingLedger = true; }
  else { usingLedger = false; ledgerGroups = []; }
  renderPendingLegacyNotice();
  if (!usingLedger) {
  const items = await api('/api/inventory');
  const pairs = [];
  items.forEach(item => {
    (item.on_order || []).forEach(entry => {
      pairs.push({ item, entry });
    });
  });
  pendingCache = pairs;

  // Pull the full Chefs Warehouse PO set (active + arrived + canceled)
  // from the parallel data store. They never appear in /api/inventory.
  // Each record carries a server-computed `status`. A network failure
  // here must not break the rest of the page — log it and render
  // without CW rows.
  try {
    const cwResp = await api('/api/chefs-warehouse/pos?status=all');
    cwPendingGroups = (cwResp && cwResp.pos) ? cwResp.pos : [];
  } catch (e) {
    soft('Chefs Warehouse POs', null)(e);
    cwPendingGroups = [];
  }

  // Pull arrived inventory-side POs (reconstructed from rollover usage
  // rows). Non-fatal on failure.
  try {
    const arrResp = await api('/api/arrived-pos');
    arrivedInvGroups = (arrResp && arrResp.pos) ? arrResp.pos : [];
  } catch (e) {
    soft('arrived POs', null)(e);
    arrivedInvGroups = [];
  }

  // Freight ship-date index: normalized PO key -> verified ship date from a
  // Lineage freight invoice. Non-fatal on failure.
  try {
    const fr = await api('/api/freight/ship-date-index');
    freightShipIndex = (fr && fr.index) || {};
  } catch (e) {
    soft('freight-verified ship dates', null)(e);
    freightShipIndex = {};
  }

  try {
    const so = await api('/api/pending/status-overrides');
    statusOverrides = (so && so.overrides) || {};
  } catch (e) {
    soft('manual PO statuses', null)(e);
    statusOverrides = {};
  }
  }  // end legacy fallback

  renderPendingPOs();
}

// Build a "PO group" from one or more pendingCache pairs sharing a
// po_number. Aggregates qty across line items and preserves a list of
// {variety, qty, unit} for the Items column. Each PO has one warehouse,
// one ordered_at, one ship_date, and one arrival_date in normal use —
// take those from the first entry but fall back across entries in case
// of partial data.
function _buildPoGroups(pairs) {
  const byPo = new Map();
  pairs.forEach(p => {
    const po = p.entry.po_number || '__no_po__';
    if (!byPo.has(po)) {
      byPo.set(po, {
        po_number:   p.entry.po_number || '',
        distributor: p.item.distributor || '',
        warehouse:   p.item.warehouse || '',
        ordered_at:  p.entry.ordered_at || '',
        eta:         p.entry.eta || '',
        ship_date:   p.entry.ship_date || '',
        arrival_date: p.entry.arrival_date || '',
        total_cs:    0,
        lines:       [],   // [{variety, qty, unit, name}]
      });
    }
    const g = byPo.get(po);
    g.total_cs += Number(p.entry.qty) || 0;
    // Pull variety from the SKU name if not on the entry itself
    const variety = (p.item.name || '').split('Bagel')[0].trim() || p.item.name;
    g.lines.push({
      variety, name: p.item.name,
      qty: Number(p.entry.qty) || 0,
      unit: p.entry.unit || 'cs',
    });
    // Prefer a non-empty ship_date / arrival from any line (they should
    // be uniform across the PO since ship_date is set per-PO).
    if (!g.ship_date    && p.entry.ship_date)    g.ship_date    = p.entry.ship_date;
    if (!g.arrival_date && p.entry.arrival_date) g.arrival_date = p.entry.arrival_date;
  });
  return Array.from(byPo.values());
}

function _pendingSortValue(group, key) {
  if (key === 'po_number')   return (group.po_number || '').toLowerCase();
  if (key === 'distributor') return (group.distributor || '').toLowerCase();
  if (key === 'warehouse')   return (group.warehouse || '').toLowerCase();
  if (key === 'ordered_at')  return (group.ordered_at || '');
  if (key === 'eta')         return (group.eta || '');
  if (key === 'total_cs')    return Number(group.total_cs) || 0;
  return '';
}

// Header click on the Pending POs table: asc -> desc -> unsorted, like the
// Production table. The headers carried data-sort but nothing listened.
function onPendingSortClick(key) {
  if (pendingSortKey !== key) { pendingSortKey = key; pendingSortDir = 1; }
  else if (pendingSortDir === 1) pendingSortDir = -1;
  else if (pendingSortDir === -1) { pendingSortKey = null; pendingSortDir = 0; }
  else pendingSortDir = 1;
  renderPendingPOs();
}

function _wirePendingSortHeaders() {
  const head = document.getElementById('pending-thead-row');
  if (!head || head.dataset.sortWired) return;
  head.querySelectorAll('th.sortable').forEach(th => {
    th.style.cursor = 'pointer';
    th.addEventListener('click', () => onPendingSortClick(th.dataset.sort));
  });
  head.dataset.sortWired = '1';
}

function renderPendingPOs() {
  const tbody = document.getElementById('pending-tbody');
  if (!tbody) return;
  _wirePendingSortHeaders();

  // Assemble the full PO set (inventory pending + Chefs Warehouse +
  // reconstructed arrived inventory POs), each tagged with a computed
  // _state, then slice it for the main table and the In Production
  // section.
  let groups = _assemblePendingGroups();

  // Shared filters apply to BOTH the In Production section and the main
  // table: distributor, warehouse, and the PO# search box.
  const distF = document.getElementById('pending-filter-distributor').value;
  const whF   = document.getElementById('pending-filter-warehouse').value;
  if (distF) groups = groups.filter(g => (g.distributor || '') === distF);
  if (whF)   groups = groups.filter(g => (g.warehouse  || '') === whF);
  if (pendingSearchQuery) {
    groups = groups.filter(g =>
      (g.po_number || '').toLowerCase().includes(pendingSearchQuery));
  }

  // --- In Production section ------------------------------------------
  // "Anything with a ship date within the next 7 days" — independent of
  // the Status dropdown and quick-filter buttons. Excludes arrived /
  // cancelled POs. A PO can carry an Overdue tag here (if it's also >30
  // days old) and still belong in this section; that's intentional.
  // Boxes follow the calendar week (Monday-Sunday, JD 2026-12-11):
  //   Shipping this week = ship date today through this Sunday
  //   Shipping next week = ship date next Monday through next Sunday
  const now = new Date();
  const wk = _shipWeekBounds(now);
  const _activeShip = (g, from, to) => {
    if (g._state === 'arrived' || g._state === 'cancelled') return false;
    const ship = _poDate(g.ship_date);
    return !!ship && ship >= from && ship <= to;
  };
  renderInProductionSection(groups.filter(g => _activeShip(g, wk.today, wk.thisSunday)));
  renderInProductionSection(groups.filter(g => _activeShip(g, wk.nextMonday, wk.nextSunday)),
    'pending-nextweek');

  // --- In Transit section ---------------------------------------------
  // POs already shipped (ship date passed) and not yet arrived -- en route
  // between ship and arrival. Like In Production, this is window-based
  // (independent of the Overdue tag) so a shipped-but-overdue PO still shows
  // here. Honors the same shared distributor/warehouse/search filters.
  renderInTransitSection(groups.filter(g => {
    if (g._state === 'arrived' || g._state === 'cancelled') return false;
    if (g._state === 'late') return false;   // not proven shipped -- see Late tag
    const ship = _poDate(g.ship_date);
    if (!ship) return false;
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    return ship < today;
  }));

  // --- Cases On Order breakdown (production planning) -----------------
  // Rollup of every active (not-arrived/cancelled) PO by variety and
  // warehouse. Respects the shared distributor/warehouse/search filters.
  renderOnOrderBreakdown(groups);

  // --- Main table -----------------------------------------------------
  // Status dropdown maps onto the computed tag state.
  const statusF = _currentPendingStatus();
  if (statusF === 'pending') {
    groups = groups.filter(g => g._state !== 'arrived' && g._state !== 'cancelled');
  } else if (statusF === 'arrived') {
    groups = groups.filter(g => g._state === 'arrived');
  } else if (statusF === 'canceled') {
    groups = groups.filter(g => g._state === 'cancelled');
  } // 'all' -> no status filter

  // Quick-filter buttons.
  if (pendingFilterMode === 'overdue') {
    // Unified on the order-date + 30-day rule (same as the Overdue tag).
    groups = groups.filter(g => g._state === 'overdue' || g._state === 'late');
  } else if (pendingFilterMode === 'noship') {
    groups = groups.filter(g => !g.ship_date);
  } else if (pendingFilterMode === 'pallet') {
    groups = groups.filter(g => (Number(g.total_cs) % 56) !== 0);
  }

  // Sort
  if (pendingSortKey && pendingSortDir) {
    const k = pendingSortKey;
    const d = pendingSortDir;
    groups.sort((a, b) => {
      const va = _pendingSortValue(a, k);
      const vb = _pendingSortValue(b, k);
      if (va < vb) return -1 * d;
      if (va > vb) return  1 * d;
      return 0;
    });
  }

  if (groups.length === 0) {
    tbody.innerHTML = '<tr><td colspan="10" class="empty">No POs match this filter.</td></tr>';
    updateSortIndicators('pending-tbody');
    return;
  }

  tbody.innerHTML = groups.map(g => _pendingRowHtml(g, now)).join('');
  updateSortIndicators('pending-tbody');
}

// ---------------------------------------------------------------------------
// PO status tags
// ---------------------------------------------------------------------------
// Exactly one tag per PO, chosen by precedence:
//   Cancelled > Arrived > Late > Overdue > In Production > In Transit > Open
//   - Late = the ship date has gone by and nothing proves it shipped (no
//     freight/Lineage pickup, not fully baked, no operator In Transit). The
//     server decides it (ledger row .shipping, integrations/po_shipping.py)
//     with the same rule as the Production Planner, so the two tabs agree.
//   - Cancelled / Arrived are terminal states.
//   - Overdue = ordered_at + 30 days in the past (ops rule: ANY PO older
//     than 30 days from its order date is overdue). Outranks the ship-
//     date states so a stale PO keeps flagging even after a ship date is
//     entered.
//   - In Production = ship date set within the next 7 days (today -> +7);
//     the order is being made and ships imminently.
//   - In Transit = ship date set but outside that window (already shipped
//     or scheduled further out), not yet arrived.
//   - Open = pending, under 30 days old, no ship date yet.
const PENDING_TAGS = {
  arrived:       { label: 'Arrived',       cls: 'badge-green'  },
  in_transit:    { label: 'In Transit',    cls: 'badge-blue'   },
  late:          { label: 'Late',          cls: 'badge-red'    },
  in_production: { label: 'In Production', cls: 'badge-violet' },
  overdue:       { label: 'Overdue',       cls: 'badge-red'    },
  cancelled:     { label: 'Cancelled',     cls: 'badge-gray'   },
  open:          { label: 'Open',          cls: 'badge-yellow' },
};

function _poTagHtml(state) {
  const t = PENDING_TAGS[state] || PENDING_TAGS.open;
  return `<span class="badge ${t.cls}" style="font-size:10px">${t.label}</span>`;
}

// Ledger flags shown next to the status tag:
//  - rebooked_after_count: the PO was re-sent after a count already absorbed
//    its earlier delivery; the server holds it out of on-hand until someone
//    confirms it is a new shipment by setting its ship date.
//  - canceled_remainder: canceled after part of it arrived; the arrived lines
//    stay (they are real stock), the rest was canceled.
// PO numbers whose "count already includes this PO" prompt is on its
// are-you-sure step (an in-page confirm; no window.confirm).
let absorbConfirming = new Set();

function _mdShort(iso) {
  const m = String(iso || '').match(/^(\d{4})-(\d{2})-(\d{2})/);
  return m ? `${Number(m[2])}/${Number(m[3])}` : '';
}

// "The 11/10 count of 212 already looks like it includes this PO" -- shown
// when the ledger row carries suggest_absorb. One button, then a confirm
// step in the row itself, then POST suggest_absorb.payload to
// suggest_absorb.endpoint and reload.
function _poAbsorbPromptHtml(g) {
  const sa = g.suggest_absorb;
  if (!sa || !sa.endpoint) return '';
  const po = g.po_number || '';
  const poAttr = escAttr(po);
  const when = _mdShort(sa.count_at);
  const counted = (sa.counted === undefined || sa.counted === null) ? '' : ` of ${_actNum(sa.counted)}`;
  const detail = (sa.projected_without !== undefined && sa.projected_with !== undefined
                  && sa.projected_without !== null && sa.projected_with !== null)
    ? ` We expected about ${_actNum(sa.projected_without)} cs without this PO and ${_actNum(sa.projected_with)} with it.`
    : '';
  const reason = sa.reason ? ` <span style="opacity:.8">${escHtml(sa.reason)}</span>` : '';
  const confirming = absorbConfirming.has(po);
  const buttons = confirming
    ? `<span class="inline-confirm"><strong>Mark PO ${escHtml(po)} as received in the ${escHtml(when || 'last')} count?</strong>
         On-hand stays at the count; the PO stops showing as on order.
         <button class="btn btn-primary btn-sm" id="absorb-yes-${escHtml(po)}" onclick="confirmAbsorbPO('${poAttr}', this)">Yes, mark received</button>
         <button class="btn btn-ghost btn-sm" onclick="cancelAbsorbPO('${poAttr}')">No</button></span>`
    : `<button class="btn btn-ghost btn-sm" onclick="askAbsorbPO('${poAttr}')">Mark as received in that count</button>`;
  // Its own full-width row under the PO: the status column is far too
  // narrow to hold a sentence and two buttons.
  return `<tr class="po-prompt-row"><td colspan="10" style="padding-top:0;border-top:0">
    <div class="po-prompt">The ${escHtml(when)} count${escHtml(counted)} already looks like it includes this PO &mdash; mark as received in that count?${escHtml(detail)}${reason}
    <div style="margin-top:6px">${buttons}</div></div></td></tr>`;
}

// "Stuck N days" / "Needs a person" -- shown beside the PO number.
function _poAttentionBadgesHtml(g) {
  let h = '';
  if (g.stuck) {
    const n = (g.held_days === null || g.held_days === undefined) ? null : Math.round(g.held_days);
    const d = n === null ? '' : ` ${n} day${n === 1 ? '' : 's'}`;
    h += `<br><span class="badge badge-red" style="font-size:10px;cursor:help;white-space:nowrap;margin-top:3px" title="This PO has been waiting${d} without moving to the next step">Stuck${d}</span>`;
  }
  if (g.needs_human) {
    h += `<br><span class="badge badge-red" style="font-size:10px;cursor:help;white-space:nowrap;margin-top:3px" title="The system cannot settle this PO on its own — someone needs to decide">Needs a person</span>`;
  }
  // A span, not a div: the phone layout hides divs in the PO-number cell.
  return h ? `<span style="font-family:var(--font-body)">${h}</span>` : '';
}

function askAbsorbPO(po) { absorbConfirming.add(po); renderPendingPOs(); }
function cancelAbsorbPO(po) { absorbConfirming.delete(po); renderPendingPOs(); }

function confirmAbsorbPO(po, btn) {
  return withBusy(btn, async () => {
    const g = (ledgerGroups || []).find(r => (r.po_number || '') === po);
    const sa = g && g.suggest_absorb;
    // Only ever post to this app's own API.
    if (!sa || typeof sa.endpoint !== 'string' || !/^\/api\//.test(sa.endpoint)) {
      toast('This suggestion is no longer available — reloading.', 'error');
      absorbConfirming.delete(po);
      await loadPendingPOs();
      return;
    }
    try {
      await api(sa.endpoint, 'POST', sa.payload || {});
    } catch (e) {
      if (e && e.silent) return;
      toast(`Could not mark PO ${po} as received: ${errText(e)}`, 'error');
      return;
    }
    absorbConfirming.delete(po);
    toast(`PO ${po} marked as received in the ${_mdShort(sa.count_at) || 'last'} count.`);
    await loadPendingPOs();
    loadDashboard();
  });
}

function _poFlagsHtml(g) {
  let h = '';
  if (g.rebooked_after_count) {
    h += ` <span class="badge badge-red" style="font-size:10px;cursor:help" title="${escHtml('Held out of on-hand. A count on ' + g.rebooked_after_count + ' already included the earlier delivery of this PO.')}">Re-sent after a count — confirm it's a new shipment (set the ship date to confirm)</span>`;
  }
  if (g.canceled_remainder) {
    const c = g.canceled_remainder;
    const cs = (c.removed_cs === null || c.removed_cs === undefined) ? '' : ` (${Number(c.removed_cs).toFixed(0)} cs)`;
    h += ` <span class="badge badge-gray" style="font-size:10px;cursor:help" title="${escHtml('Canceled ' + (c.canceled_at || '').slice(0, 10) + (c.reason ? ': ' + c.reason : '') + '. The lines shown arrived and are in on-hand.')}">Rest canceled${cs}</span>`;
  }
  return h;
}

// A Date as local YYYY-MM-DD. toISOString().slice(0, 10) is the UTC date,
// which in New York is already tomorrow after 7pm (EST) -- so "today"
// jumped a day every evening and local-midnight window bounds could land a
// day early east of UTC. Use this for every calendar date the UI builds.
function _localISODate(d) {
  d = d || new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

// Parse a stored date (ISO date or datetime) to a local midnight Date.
function _poDate(s) {
  const m = String(s || '').match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!m) return null;
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
}

// True when a ship date is set AND lands in [today, today+7].
// Calendar-week bounds for the Pending POs ship boxes. Weeks run Monday
// through Sunday. All values are local midnight.
function _shipWeekBounds(now) {
  now = now || new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const sinceMonday = (today.getDay() + 6) % 7;   // Mon=0 ... Sun=6
  const thisSunday = new Date(today);
  thisSunday.setDate(today.getDate() + (6 - sinceMonday));
  const nextMonday = new Date(thisSunday);
  nextMonday.setDate(thisSunday.getDate() + 1);
  const nextSunday = new Date(nextMonday);
  nextSunday.setDate(nextMonday.getDate() + 6);
  return { today, thisSunday, nextMonday, nextSunday };
}

function _shipInProductionWindow(shipDate, now) {
  const ship = _poDate(shipDate);
  if (!ship) return false;
  now = now || new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const plus7 = new Date(today);
  plus7.setDate(plus7.getDate() + 7);
  return ship >= today && ship <= plus7;
}

// True when the PO's effective arrival trigger is in the past, or it has
// been explicitly reconstructed / flagged as arrived.
function _isPoArrived(g, now) {
  if (g.status === 'arrived' || g._source === 'arrived') return true;
  const trg = (g.arrival_date || g.eta || '').trim();
  if (!trg) return false;
  // new Date('YYYY-MM-DD') is UTC midnight -- 7pm the evening before in
  // New York, so a PO flipped to Arrived a day early. A date-only value is
  // local midnight; a value with a clock time keeps its time.
  const d = /T\d/.test(trg) ? new Date(trg) : _poDate(trg);
  return !!d && !isNaN(d.getTime()) && d <= (now || new Date());
}

// True when a stored date's calendar day is before today (local).
function _isPastDay(s, now) {
  const d = _poDate(s);
  if (!d) return false;
  now = now || new Date();
  return d < new Date(now.getFullYear(), now.getMonth(), now.getDate());
}

function _poState(g, now, trustServer) {
  now = now || new Date();
  if (g.status === 'canceled' || g.canceled) return 'cancelled';
  // With the ledger as the source, a PO is arrived only when the server says
  // so (its rollover is what credits on-hand); a past date alone is not.
  if (trustServer ? (g.status === 'arrived') : _isPoArrived(g, now)) return 'arrived';
  if (trustServer && g.shipping && g.shipping.late) return 'late';
  const ordered = _poDate(g.ordered_at);
  if (ordered) {
    const cutoff = new Date(ordered);
    cutoff.setDate(cutoff.getDate() + 30);
    if (cutoff < now) return 'overdue';
  }
  if (_shipInProductionWindow(g.ship_date, now)) return 'in_production';
  const ship = _poDate(g.ship_date);
  if (ship) {
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    // Ship date already passed = en route between ship and arrival; a ship
    // date still in the future = being produced to ship.
    return ship < today ? 'in_transit' : 'in_production';
  }
  return 'open';
}

// Merge inventory on_order pairs, Chefs Warehouse POs, and reconstructed
// arrived inventory POs into one normalized list, each carrying _source
// and a computed _state. Dedupes arrived records against any PO already
// represented by a live (inventory / CW) group.
// Normalize a PO/reference token for matching against the freight index.
// Mirrors _norm_po_key() on the server (uppercase, drop HHB- prefix, strip
// surrounding dots/space; leading zeros preserved on purpose).
function _normPoKey(s) {
  let t = String(s || '').trim().toUpperCase();
  if (t.startsWith('HHB-') || t.startsWith('HHB ')) t = t.slice(4);
  return t.replace(/^\.+|\.+$/g, '').trim();
}

// Add n days to a YYYY-MM-DD (or ISO) date, returning YYYY-MM-DD.
function _addDaysISO(iso, n) {
  const m = String(iso || '').match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!m) return iso || '';
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  d.setDate(d.getDate() + n);
  const p = x => String(x).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

// Green check shown when a ship date is verified by a Lineage freight invoice.
function _shipVerifiedMark() {
  return ' <span title="Ship date verified by a Lineage freight invoice" style="color:var(--green);font-weight:700;cursor:help">&#10003;</span>';
}

function _assemblePendingGroups() {
  // Phase 2b: prefer the canonical ledger (one source). Rendering below is
  // unchanged -- _poState still computes the display state from the same
  // date fields -- so this only swaps the DATA SOURCE.
  if (usingLedger) return _groupsFromLedger(ledgerGroups);
  return _assemblePendingGroupsLegacy();
}

function _groupsFromLedger(records) {
  const now = new Date();
  return (records || []).map(r => {
    const src = (r.source_kind === 'chefs_warehouse') ? 'chefs_warehouse'
              : (r.source_kind === 'arrived') ? 'arrived' : 'inventory';
    const g = {
      po_number: r.po_number || '', po_revision: r.po_revision || '',
      distributor: r.distributor || '', warehouse: r.warehouse || '',
      dc_code: r.dc_code || '', ordered_at: r.ordered_at || '', eta: r.eta || '',
      ship_date: r.ship_date || '', ship_date_source: r.ship_date_source || '',
      arrival_date: r.arrival_date || '', total_cs: Number(r.total_cs) || 0,
      status: r.status || '', transfer_group: r.transfer_group || null,
      lines: (r.lines || []).map(L => ({ variety: L.variety || '', qty: Number(L.qty) || 0,
                                         unit: L.unit || 'cs', name: L.name || L.variety || '',
                                         // Needed by the arrived-PO received-qty editor; without
                                         // it every line rendered read-only ("Nothing to save").
                                         item_key: L.item_key || '',
                                         arrived: !!L.arrived })),
      partial: !!r.partial,
      rebooked_after_count: r.rebooked_after_count || '',
      canceled_remainder: r.canceled_remainder || null,
      rolled_at: r.rolled_at || '',
      delivery: r.delivery || null,
      arrival_kind: r.arrival_kind || '',
      transit_days: (r.transit_days === undefined || r.transit_days === null) ? null : Number(r.transit_days),
      transit_basis: r.transit_basis || '',
      production: r.production || null,
      shipping: (r.shipping && typeof r.shipping === 'object') ? r.shipping : null,
      // Hardening fields from the ledger (absent on older servers).
      stuck: !!r.stuck,
      held_days: (r.held_days === undefined || r.held_days === null) ? null : Number(r.held_days),
      needs_human: !!r.needs_human,
      suggest_absorb: (r.suggest_absorb && typeof r.suggest_absorb === 'object') ? r.suggest_absorb : null,
      _source: src,
    };
    // The server is the authority on arrived vs pending: on-hand is only
    // credited when IT rolls the PO over. Freight ship dates are now stamped
    // onto the pending rows server-side (arrival = ship + the location's
    // learned transit, Freight > Lead Times), so the ledger's
    // status already reflects them; inferring an arrival here made the tab
    // hide a PO as "arrived" while the Inventory tab still carried it On
    // Order and the edit path then found nothing to edit.
    g._stateOverride = r.override || '';
    g._state = g._stateOverride || (g.status === 'arrived' ? 'arrived'
                                    : _poState(g, now, /*trustServer*/ true));
    return g;
  });
}

function _assemblePendingGroupsLegacy() {
  let groups = _buildPoGroups(pendingCache).map(g => {
    g._source = 'inventory';
    return g;
  });

  const cw = (cwPendingGroups || []).map(g => ({
    po_number:    g.po_number || '',
    po_revision:  g.po_revision || '',
    distributor:  'Chefs Warehouse',
    warehouse:    g.warehouse || '',
    dc_code:      g.dc_code || '',
    ordered_at:   g.ordered_at || '',
    eta:          g.eta || '',
    ship_date:    g.ship_date || '',
    arrival_date: g.arrival_date || '',
    total_cs:     Number(g.total_cs) || 0,
    status:       g.status || '',
    ship_date_source: g.ship_date_source || '',
    lines:        (g.lines || []).map(L => ({
      variety: L.variety || '', qty: Number(L.qty) || 0,
      unit: L.unit || 'cs', name: L.name || '',
    })),
    _source: 'chefs_warehouse',
  }));

  const seen = new Set(groups.concat(cw).map(g => g.po_number));
  const arrived = (arrivedInvGroups || [])
    .filter(g => !seen.has(g.po_number || ''))
    .map(g => ({
      po_number:    g.po_number || '',
      po_revision:  g.po_revision || '',
      distributor:  g.distributor || '',
      warehouse:    g.warehouse || '',
      ordered_at:   g.ordered_at || '',
      eta:          g.eta || '',
      ship_date:    g.ship_date || '',
      arrival_date: g.arrival_date || '',
      total_cs:     Number(g.total_cs) || 0,
      status:       'arrived',
      ship_date_source: g.ship_date_source || '',
      lines:        (g.lines || []).map(L => ({
        variety: L.variety || '', qty: Number(L.qty) || 0,
        unit: L.unit || 'cs', name: L.name || '',
      })),
      _source: 'arrived',
    }));

  groups = groups.concat(cw).concat(arrived);

  // Freight verification: a matching Lineage freight invoice carries the
  // ACTUAL ship date, so it is authoritative -- it overrides any manual
  // entry, sets a derived arrival (ship + 7; legacy fallback only -- the
  // ledger path uses the learned per-location transit) for not-yet-arrived POs, and
  // tags the source so the UI shows a verified check mark. Arrived POs keep
  // their real arrival_date (the rollover timestamp).
  groups.forEach(g => {
    const fd = freightShipIndex[_normPoKey(g.po_number || '')];
    if (!fd) return;
    g.ship_date = fd;
    g.ship_date_source = 'freight';
    const isArrived = g.status === 'arrived' || g._source === 'arrived';
    if (!isArrived) g.arrival_date = _addDaysISO(fd, 7);
  });

  const now = new Date();
  groups.forEach(g => {
    const ov = statusOverrides[_normPoKey(g.po_number || '')];
    g._stateOverride = ov || '';
    g._state = ov || _poState(g, now);
  });
  return groups;
}

// "Baked <date> · N cs" under the PO number, from the ledger's per-PO
// Daily Production total. Several bake days show the latest plus a count.
function _poBakedNoteHtml(g) {
  const p = g && g.production;
  if (!p || !(Number(p.baked_cs) > 0)) return '';
  const dates = p.dates || [];
  const last = p.last_date || dates[dates.length - 1] || '';
  const more = dates.length > 1 ? ` (+${dates.length - 1} day${dates.length === 2 ? '' : 's'})` : '';
  const tip = escHtml('Production Log: ' + dates.join(', ') + ((p.lots || []).length ? '\nLots: ' + p.lots.join(', ') : ''));
  return `<div title="${tip}" style="font-size:11px;color:var(--muted);cursor:help">Baked ${last ? formatDate(last) : ''}${more} &middot; ${(Number(p.baked_cs) || 0).toFixed(0)} cs</div>`;
}

// Items column (shared by the main table and the In Production section).
function _poItemsCellHtml(g) {
  const sortedLines = (g.lines || []).slice()
    .sort((a, b) => (a.variety || '').localeCompare(b.variety || ''));
  const head = sortedLines.slice(0, 4).map(L =>
    `${escHtml(L.variety)}&nbsp;<span style="color:var(--muted)">${(Number(L.qty) || 0).toFixed(0)}</span>`
  ).join(' · ');
  const more = sortedLines.length > 4
    ? ` · <span style="color:var(--muted)">+${sortedLines.length - 4} more</span>` : '';
  const tipText = sortedLines.map(L =>
    `${L.variety}: ${(Number(L.qty) || 0).toFixed(0)} ${L.unit || 'cs'}`).join('\n');
  return `<td title="${escHtml(tipText)}" style="font-size:12px">
        <div>${head}${more}</div>
        <div style="color:var(--muted);font-size:11px">${sortedLines.length} item${sortedLines.length === 1 ? '' : 's'}</div>
      </td>`;
}

function _poWarehouseLabel(g) {
  return (g._source === 'chefs_warehouse' && g.dc_code)
    ? `${escHtml(g.warehouse || '')} <span style="color:var(--muted);font-size:11px">(${escHtml(g.dc_code)})</span>`
    : escHtml(g.warehouse || '');
}

// Editable line quantities for an ARRIVED inventory PO. What was actually
// received often differs from what the PO said (short ship, damage, an extra
// pallet), and until now the only way to say so was to Reopen the whole PO.
function _poItemsCellEditableHtml(g) {
  const po = escAttr(g.po_number || '');
  const lines = (g.lines || []).slice()
    .sort((a, b) => (a.variety || '').localeCompare(b.variety || ''));
  const rows = lines.map(L => {
    const qty = (Number(L.qty) || 0).toFixed(0);
    if (!L.item_key) {
      // Pre-ledger rows have no key to address, so they stay read-only rather
      // than offering an edit that would quietly do nothing.
      return `<div style="font-size:11px;color:var(--muted)">${escHtml(L.variety)} ${qty}
          <span title="This line predates per-line keys, so its quantity can't be edited here. Reopen the PO to change it." style="cursor:help">&#128274;</span></div>`;
    }
    return `<div style="display:flex;align-items:center;gap:5px;margin:2px 0">
        <span style="font-size:11px;min-width:104px">${escHtml(L.variety)}</span>
        <input type="number" min="0" step="1" class="arrived-qty-input"
               data-po="${escHtml(g.po_number || '')}" data-key="${escHtml(L.item_key)}" value="${qty}"
               style="width:64px;font-size:11px;padding:2px 4px" />
        <span style="font-size:10px;color:var(--muted)">${escHtml(L.unit || 'cs')}</span>
      </div>`;
  }).join('');
  return `<td style="font-size:12px">
      ${rows}
      <button class="btn btn-ghost btn-sm" style="margin-top:5px;font-size:11px;padding:2px 8px"
              onclick="saveArrivedPoQtys('${po}')">Save received qty</button>
    </td>`;
}

// The PO write endpoints answer two "are you sure?" refusals that the
// operator can settle on the spot rather than see as a failed save:
//   409 {freight_verified}  the PO is backed by a Lineage freight invoice;
//                           re-send with override_freight + a reason.
//   400 {needs_force}       a date looks like a typo (wrong year, arrival
//                           before ship); re-send with force once confirmed.
// Reason and confirm use prompt()/confirm(), like onArrivedPoAdjust's
// freight override. Returns the success body, or null when the operator
// backed out (already told). Any other refusal is thrown as the ApiError;
// hooks.onNeedsArrivalDate(body) takes a 400 {needs_arrival_date} instead.
async function _poWriteWithConfirms(url, body, hooks = {}) {
  let payload = Object.assign({}, body);
  for (let attempt = 0; attempt < 4; attempt++) {
    try {
      return await api(url, 'POST', payload);
    } catch (e) {
      const b = e && !e.silent && e.body;
      if (!b || typeof b !== 'object') throw e;
      if (b.freight_verified && !payload.override_freight) {
        const reason = _askFreightOverrideReason(b);
        if (!reason) {
          toast('Not saved — a freight-verified PO needs a reason to override.', 'info');
          return null;
        }
        payload = Object.assign({}, payload, { override_freight: true, reason });
        continue;
      }
      if (b.needs_force && !payload.force) {
        if (!confirm(_saveAnywayText(b))) {
          toast('Not saved — check the date and try again.', 'info');
          return null;
        }
        payload = Object.assign({}, payload, { force: true });
        continue;
      }
      if (b.needs_arrival_date && hooks.onNeedsArrivalDate) {
        hooks.onNeedsArrivalDate(b);
        return null;
      }
      throw e;
    }
  }
  throw new ApiError('The server kept refusing the save.', 0, null);
}

function _askFreightOverrideReason(b) {
  const why = (b && b.error) || 'This PO is verified by a Lineage freight invoice.';
  const reason = prompt(why + '\n\nWhy are you overriding it? (recorded on the PO)');
  return (reason && reason.trim()) || '';
}

// The warnings behind a needs_force refusal, one per line: `warnings` when
// the server lists them, else its `error`.
function _poWarningList(b) {
  const w = (b && Array.isArray(b.warnings)) ? b.warnings.filter(Boolean).map(String) : [];
  if (w.length) return w;
  return (b && b.error) ? [String(b.error)] : [];
}

function _saveAnywayText(b) {
  const lines = _poWarningList(b).map(w => '• ' + w).join('\n');
  return 'This date looks unusual:\n\n' + (lines || '• (no detail)') +
    '\n\nSave anyway?';
}

// Warnings on a SUCCESSFUL write (e.g. on-hand stopped at 0): the save
// happened, but the operator has something to reconcile.
function _toastPoWarnings(warnings) {
  const w = Array.isArray(warnings) ? warnings.filter(Boolean) : [];
  if (w.length) toast('Heads up: ' + w.join(' • '), 'warn');
}

// Point the operator at the Modify-PO arrival date after a set-status
// refusal: show it, highlight it, focus it.
function _flagModifyArrivalDate(b) {
  const grp = document.getElementById('modify-po-arrival-group');
  if (grp) grp.style.display = '';
  const el = document.getElementById('modify-po-arrival');
  if (el) {
    el.classList.add('field-needs-attention');
    el.setAttribute('aria-invalid', 'true');
    el.addEventListener('input', function clear() {
      el.classList.remove('field-needs-attention');
      el.removeAttribute('aria-invalid');
      el.removeEventListener('input', clear);
    });
    try { el.focus(); } catch (_) { /* hidden in some layouts */ }
  }
  toast(((b && b.error) || 'Marking this PO Arrived needs its arrival date.') +
    ' Enter the arrival date, then Save.', 'error');
}

// POST one adjustment and report what actually moved. The response separates
// on-hand movement from record-only corrections, because "I changed the number
// and nothing moved" is correct behaviour when a count already superseded the
// receipt -- and deeply confusing if we don't say so.
async function _postArrivedAdjust(payload) {
  let r;
  try {
    // A freight-verified ship date asks for a reason, an implausible date
    // asks "Save anyway?" -- both answered here and re-sent.
    r = await _poWriteWithConfirms('/api/pos/arrived/adjust', payload);
  } catch (e) {
    if (e && e.silent) return null;
    toast('Adjust failed: ' + errText(e), 'error');
    await loadPendingPOs();
    return null;
  }
  if (!r) {                    // operator backed out: put the inputs back
    await loadPendingPOs();
    return null;
  }
  const moved = Number(r.onhand_delta_cs) || 0;
  const recordOnly = (r.changes || []).filter(c => c.record_only).length;
  let msg = `PO ${r.po_number} updated`;
  if (r.unrolled) {
    msg = `PO ${r.po_number} hasn't arrived yet \u2014 moved back on order` +
      (moved ? ` (on-hand ${moved.toFixed(0)} cs)` : ' (on-hand unchanged: a count already covers it)');
  } else if (moved) {
    msg += ` — on-hand ${moved > 0 ? '+' : ''}${moved.toFixed(0)} cs`;
  } else if (recordOnly) {
    msg += ' — PO record corrected; on-hand left on the count';
  } else {
    msg += ' — no on-hand change';
  }
  toast(msg);
  _toastPoWarnings(r.warnings);
  await loadPendingPOs();
  loadDashboard();
  return r;
}

// A PO date <input> saves on blur or Enter only -- never on `change`.
// Chromium fires `change` for every keyboard edit that forms a valid date,
// so typing "2026" into the year posted 0002, 0020, 0202 ... and the
// re-render after each save yanked the box out from under the cursor.
// Escape puts the stored value back. `commitJs` is an inline JS function
// expression taking the new value, e.g. "v => onShipDateChange('PO1', v)".
function _poDateInputHtml(iso, title, commitJs, allowEmpty) {
  const v = escHtml(iso || '');
  return `<input type="date" class="ship-date-input" value="${v}" data-orig="${v}"`
    + (allowEmpty ? ' data-allow-empty="1"' : '')
    + (title ? ` title="${escHtml(title)}"` : '')
    + ` onclick="try{this.showPicker()}catch(e){}"`
    + ` onkeydown="if(event.key==='Enter'){event.preventDefault();this.blur();}else if(event.key==='Escape'){this.value=this.dataset.orig||'';this.blur();}"`
    + ` onblur="_commitPoDateInput(this, ${commitJs})" />`;
}

// A typed PO date has to land in 2020 .. next year. Anything else is a
// half-typed year (0202) or a typo (2062) -- refuse it before it reaches
// the server, where it would move on-hand.
function _poDateYearOk(iso, now) {
  const m = String(iso || '').match(/^(\d{4})-\d{2}-\d{2}$/);
  if (!m) return false;
  const y = Number(m[1]);
  return y >= 2020 && y <= (now || new Date()).getFullYear() + 1;
}

// Returns true when `commit` was called. Skips an unchanged value, and
// refuses an out-of-range year with a toast (restoring the stored value).
function _commitPoDateInput(el, commit, now) {
  if (!el) return false;
  const v = el.value || '';
  const orig = el.dataset.orig || '';
  if (v === orig) return false;
  // A half-typed date reads as '' with validity.badInput; an empty box is
  // only a "clear" where clearing is allowed (an open PO's ship date).
  const bad = el.validity && el.validity.badInput;
  if (bad || (!v && el.dataset.allowEmpty !== '1')) {
    if (bad) toast('That date is incomplete. Not saved.', 'error');
    el.value = orig;
    return false;
  }
  if (v && !_poDateYearOk(v, now)) {
    const maxY = (now || new Date()).getFullYear() + 1;
    toast(`${formatDate(v) || v} is not a real PO date (year must be 2020\u2013${maxY}). Not saved.`, 'error');
    el.value = orig;
    return false;
  }
  el.dataset.orig = v;     // a second blur must not post it again
  commit(v);
  return true;
}

async function onArrivedPoAdjust(po, field, value, shipVerified) {
  if (!po || !value) return;
  const payload = { po_number: po };
  payload[field] = value;
  if (field === 'ship_date' && shipVerified) {
    const reason = prompt(
      'This ship date is verified by a Lineage freight invoice.\n\n' +
      'Why are you overriding it? (recorded on the PO)');
    if (!reason || !reason.trim()) { await loadPendingPOs(); return; }
    payload.override_freight = true;
    payload.reason = reason.trim();
  }
  await _postArrivedAdjust(payload);
}

async function saveArrivedPoQtys(po) {
  if (!po) return;
  const inputs = Array.from(
    document.querySelectorAll(`.arrived-qty-input[data-po="${CSS.escape(po)}"]`));
  const lines = [];
  for (const el of inputs) {
    const qty = Number(el.value);
    if (!Number.isFinite(qty) || qty < 0) {
      toast('Quantities must be zero or more', 'error');
      return;
    }
    lines.push({ item_key: el.dataset.key, qty });
  }
  if (!lines.length) { toast('Nothing to save', 'error'); return; }
  await _postArrivedAdjust({ po_number: po, lines });
}

function togglePoRowEdit(po) {
  if (!po) return;
  if (editingPos.has(po)) editingPos.delete(po); else editingPos.add(po);
  renderPendingPOs();
}

// Lineage delivery line under the Arrival date: the booked appointment, the
// "awaiting confirmation" warning once it passes (the PO is held out of
// on-hand until Lineage confirms), or the confirmed delivery time.
function _deliveryTime(iso) {
  const m = String(iso || '').match(/T(\d{2}):(\d{2})/);
  if (!m || (m[1] === '00' && m[2] === '00')) return '';
  let h = Number(m[1]); const ap = h >= 12 ? 'PM' : 'AM';
  h = h % 12 || 12;
  return ` ${h}:${m[2]} ${ap}`;
}

function _deliveryNoteHtml(g) {
  const d = g && g.delivery;
  if (!d || !d.status) return '';
  return _deliveryStatusHtml(d) + _unmatchedDateHtml(d);
}

// A Lineage / DC date on this PO's thread that named no PO (JD 11/11): show
// it so someone matches it to the right order instead of it being missed.
function _unmatchedDateHtml(d) {
  const notes = (d && d.unmatched) || [];
  return notes.map(n => {
    const who = String(n.sender || '').split('@')[0];
    const when = n.sent ? formatDate(String(n.sent).slice(0, 10)) : '';
    const tip = escHtml(`"${n.quote}" — ${n.sender || ''}${n.subject ? ' · ' + n.subject : ''}. No PO # in the reply; labeled "PO ? - needs review" in Outlook.`);
    return `<div title="${tip}" style="font-size:11px;white-space:normal;line-height:1.3;cursor:help;color:#9A6B00;font-weight:600">&#9888; Date with no PO #: &ldquo;${escHtml(n.quote)}&rdquo; (${escHtml(who)}${when ? ', ' + when : ''}) &middot; which order?</div>`;
  }).join('');
}

function _deliveryStatusHtml(d) {
  const q = (d.last_event && d.last_event.quote) ? d.last_event.quote : '';
  const who = (d.last_event && d.last_event.sender) ? d.last_event.sender : '';
  const tip = escHtml(q ? `"${q}" (${who})` : `${d.carrier || 'Lineage'} delivery tracking`);
  const st = 'font-size:11px;white-space:normal;line-height:1.3;cursor:help';
  if (d.status === 'delivered' && d.awaiting_final) {
    // Delivered on a third-party carrier's word (counts as arrived); Lineage still to confirm
    const by = escHtml(d.delivery_confirmed_by || 'carrier');
    const when = d.delivered_date_estimated ? `by ${formatDate(d.delivered_local)}`
      : `${formatDate(d.delivered_local)}${_deliveryTime(d.delivered_local)}`;
    return `<div title="${tip}" style="${st};color:var(--green);font-weight:600">&#10003; Delivered ${when} (per ${by})</div>`
      + `<div style="${st};color:#9A6B00">Awaiting Lineage final confirmation</div>`;
  }
  if (d.status === 'delivered' && d.delivered_date_estimated) {
    // Confirmed with no delivery date: dated to the confirmation email (the latest it can have arrived)
    return `<div title="${tip}" style="${st};color:var(--green);font-weight:600">&#10003; Delivered by ${formatDate(d.delivered_local)} (confirmed &middot; no delivery date given)</div>`;
  }
  if (d.status === 'delivered') {
    return `<div title="${tip}" style="${st};color:var(--green);font-weight:600">&#10003; Delivered ${formatDate(d.delivered_local)}${_deliveryTime(d.delivered_local)} (confirmed)</div>`;
  }
  if (d.status === 'scheduled' && d.awaiting_confirmation) {
    return `<div title="${tip}" style="${st};color:var(--red);font-weight:600">Awaiting delivery confirmation &middot; appt ${formatDate(d.delivery_appt_local)}${_deliveryTime(d.delivery_appt_local)}</div>`;
  }
  if (d.status === 'scheduled') {
    const conf = d.confirmation_no ? ` &middot; #${escHtml(d.confirmation_no)}` : '';
    return `<div title="${tip}" style="${st};color:var(--muted)">${escHtml(d.carrier || 'Lineage')} appt${_deliveryTime(d.delivery_appt_local)}${conf}</div>`;
  }
  if (d.status === 'requested') {
    return `<div title="${tip}" style="${st};color:var(--muted)">Sent to ${escHtml(d.carrier || 'Lineage')} &middot; awaiting schedule</div>`;
  }
  return '';
}

// Under an estimated Arrival: how it was estimated -- this location's
// learned ship -> delivery transit (Freight tab > Lead Times), or the 7-day
// default until enough Lineage-confirmed deliveries exist.
function _arrivalEstimateNoteHtml(g, state) {
  if (g.arrival_kind !== 'estimate' || state === 'arrived' || state === 'cancelled') return '';
  // Scheduled / delivered POs carry Lineage's own date (arrival_kind isn't
  // 'estimate' then); "Sent to Lineage, awaiting schedule" still rides on our
  // estimate, so show how it was made under that note too.
  const ds = g.delivery && g.delivery.status;
  if (ds && ds !== 'requested') return '';
  const d = g.transit_days;
  const basis = g.transit_basis || '';
  const label = (d === null || d === undefined) ? 'est.' : `est. &middot; ${d}-day transit`;
  const learned = /^avg of/.test(basis);
  const tip = escHtml('Ship date + ' + (d === null || d === undefined ? '?' : d) + ' days: '
    + (basis || 'default transit') + '. See Freight > Lead Times.');
  return `<div title="${tip}" style="font-size:11px;color:var(--muted);cursor:help">${label}${learned ? '' : ' (default)'}</div>`;
}

function _pendingRowHtml(g, now) {
  now = now || new Date();
  const state = g._state || _poState(g, now);
  const shipISO = (g.ship_date || '').slice(0, 10);
  const arrival = g.arrival_date ? formatDate(g.arrival_date) : '<span style="color:var(--muted)">—</span>';
  const eta = g.eta ? formatDate(g.eta) : '<span style="color:var(--muted)">—</span>';
  const palletMismatch = (Number(g.total_cs) % 56) !== 0;
  const rowStyle = (state === 'overdue' || state === 'late')
    ? ' style="background:var(--surface2)"'
    : palletMismatch
      ? ' style="background:rgba(217, 119, 6, 0.08)"'
      : '';
  const palletBadge = palletMismatch
    ? ` <span class="badge badge-yellow" title="Total cs (${g.total_cs}) is not a multiple of 56" style="margin-left:4px;font-size:10px">⚠ not ×56</span>`
    : '';
  const source = g._source || 'inventory';
  const terminal = (state === 'arrived' || state === 'cancelled');
  const shipVerified = g.ship_date_source === 'freight';
  const isArrived = state === 'arrived';
  const isCancelled = state === 'cancelled';
  // Cancelled rows are read-only. Everything else is editable once its row
  // checkbox is ticked (opt-in per PO), including Arrived.
  //
  // Inventory-side Arrived rows used to be locked here, with "use Reopen to
  // change" as the only way out -- and Reopen un-rolls every line and blanks
  // ship/ETA/ordered_at, so correcting one date meant re-keying the PO. They
  // now edit in place via /api/pos/arrived/adjust, which moves on-hand only
  // when the count-absorption state actually changes.
  //
  // A freight-verified ship date is still the invoice's word by default, but
  // it is no longer a dead end: changing one prompts for a reason and is
  // recorded as an override rather than silently refused.
  const invArrived = isArrived && source !== 'chefs_warehouse';
  const editable = !isCancelled;
  const editing = editingPos.has(g.po_number || '');
  const poAttr = escAttr(g.po_number || '');
  let shipCell;
  if (editable && editing) {
    const commitJs = invArrived
      ? `v => onArrivedPoAdjust('${poAttr}', 'ship_date', v, ${shipVerified ? 'true' : 'false'})`
      : `v => onShipDateChange('${poAttr}', v, '${escAttr(source)}')`;
    shipCell = _poDateInputHtml(shipISO, '', commitJs, !invArrived)
      + (shipVerified ? _shipVerifiedMark() : '');
  } else {
    shipCell = shipISO
      ? (formatDate(shipISO) + (shipVerified ? _shipVerifiedMark() : ''))
      : '<span style="color:var(--muted)">&mdash;</span>';
  }
  // Arrival is the field that decides whether a delivery sits inside a count,
  // so on an arrived inventory PO it is the most important thing to be able
  // to correct -- that is what "it landed after we counted" means.
  let arrivalCell = arrival + _deliveryNoteHtml(g) + _arrivalEstimateNoteHtml(g, state);
  if (invArrived && editing) {
    const arrISO = (g.arrival_date || '').slice(0, 10);
    arrivalCell = _poDateInputHtml(arrISO, 'The date the truck actually landed',
      `v => onArrivedPoAdjust('${poAttr}', 'arrival_date', v, false)`);
  }
  const itemsCell = (invArrived && editing)
    ? _poItemsCellEditableHtml(g)
    : _poItemsCellHtml(g);
  const chkTitle = invArrived
    ? 'Tick to edit this arrived PO (arrival date, ship date, received qty)'
    : 'Tick to modify this PO ship date';
  return `<tr${rowStyle}>
      <td style="white-space:nowrap"><input type="checkbox" class="po-row-chk" title="${chkTitle}" ${editing ? 'checked' : ''} onclick="togglePoRowEdit('${poAttr}')" style="margin-right:7px;vertical-align:middle;cursor:pointer"><span style="font-family:ui-monospace,monospace;font-size:12px">${escHtml(g.po_number || '—')}</span>${_poAttentionBadgesHtml(g)}${_poBakedNoteHtml(g)}</td>
      <td>${distributorBadge(g.distributor)}</td>
      <td>${_poWarehouseLabel(g)}</td>
      ${itemsCell}
      <td style="text-align:right;font-weight:600">${(Number(g.total_cs) || 0).toFixed(0)} <span style="color:var(--muted);font-size:11px">cs</span>${palletBadge}</td>
      <td style="white-space:nowrap">${formatDate(g.ordered_at)}</td>
      <td>${shipCell}</td>
      <td style="white-space:nowrap">${arrivalCell}</td>
      <td style="white-space:nowrap;color:var(--muted)">${eta}</td>
      <td>${_poTagHtml(state)}${_poFlagsHtml(g)}</td>
    </tr>${_poAbsorbPromptHtml(g)}`;
}

// Renders a ship-date box on the Pending POs tab. idPrefix picks the box:
// 'pending-inprod' (Shipping this week) or 'pending-nextweek'.
function renderInProductionSection(list, idPrefix) {
  idPrefix = idPrefix || 'pending-inprod';
  const card = document.getElementById(idPrefix + '-card');
  const tbody = document.getElementById(idPrefix + '-tbody');
  const countEl = document.getElementById(idPrefix + '-count');
  if (!card || !tbody) return;
  list = (list || []).slice()
    .sort((a, b) => (a.ship_date || '').localeCompare(b.ship_date || ''));
  if (list.length === 0) {
    card.style.display = 'none';
    tbody.innerHTML = '';
    if (countEl) countEl.textContent = '';
    return;
  }
  card.style.display = '';
  if (countEl) countEl.textContent = `· ${list.length} PO${list.length === 1 ? '' : 's'}`;
  tbody.innerHTML = list.map(g => {
    const ship = g.ship_date ? (formatDate(g.ship_date) + (g.ship_date_source === 'freight' ? _shipVerifiedMark() : '')) : '<span style="color:var(--muted)">—</span>';
    const arrival = (g.arrival_date ? formatDate(g.arrival_date) : '<span style="color:var(--muted)">—</span>') + _deliveryNoteHtml(g) + _arrivalEstimateNoteHtml(g, g._state);
    return `<tr>
      <td style="font-family:ui-monospace,monospace;font-size:12px">${escHtml(g.po_number || '—')}${_poAttentionBadgesHtml(g)}${_poBakedNoteHtml(g)}</td>
      <td>${distributorBadge(g.distributor)}</td>
      <td>${_poWarehouseLabel(g)}</td>
      ${_poItemsCellHtml(g)}
      <td style="text-align:right;font-weight:600">${(Number(g.total_cs) || 0).toFixed(0)} <span style="color:var(--muted);font-size:11px">cs</span></td>
      <td style="white-space:nowrap">${g.ordered_at ? formatDate(g.ordered_at) : '<span style="color:var(--muted)">&mdash;</span>'}</td>
      <td style="white-space:nowrap;font-weight:600">${ship}</td>
      <td style="white-space:nowrap">${arrival}</td>
      <td style="white-space:nowrap;color:var(--muted)">${g.eta ? formatDate(g.eta) : '<span style="color:var(--muted)">&mdash;</span>'}</td>
      <td>${_poTagHtml(g._state || 'in_production')}${_poFlagsHtml(g)}</td>
    </tr>${_poAbsorbPromptHtml(g)}`;
  }).join('');
}

// In Transit: POs already shipped (ship date passed) and not yet arrived.
// Sorted by soonest arrival so what's landing next is on top. Arrival is the
// emphasized column here (vs. ship date in the In Production section).
function renderInTransitSection(list) {
  const card = document.getElementById('pending-intransit-card');
  const tbody = document.getElementById('pending-intransit-tbody');
  const countEl = document.getElementById('pending-intransit-count');
  if (!card || !tbody) return;
  list = (list || []).slice()
    .sort((a, b) => (a.arrival_date || a.eta || '').localeCompare(b.arrival_date || b.eta || ''));
  if (list.length === 0) {
    card.style.display = 'none';
    tbody.innerHTML = '';
    if (countEl) countEl.textContent = '';
    return;
  }
  card.style.display = '';
  if (countEl) countEl.textContent = `· ${list.length} PO${list.length === 1 ? '' : 's'}`;
  tbody.innerHTML = list.map(g => {
    const ship = g.ship_date ? (formatDate(g.ship_date) + (g.ship_date_source === 'freight' ? _shipVerifiedMark() : '')) : '<span style="color:var(--muted)">&mdash;</span>';
    const arrival = (g.arrival_date ? formatDate(g.arrival_date) : '<span style="color:var(--muted)">&mdash;</span>') + _deliveryNoteHtml(g) + _arrivalEstimateNoteHtml(g, g._state);
    return `<tr>
      <td style="font-family:ui-monospace,monospace;font-size:12px">${escHtml(g.po_number || '—')}${_poAttentionBadgesHtml(g)}${_poBakedNoteHtml(g)}</td>
      <td>${distributorBadge(g.distributor)}</td>
      <td>${_poWarehouseLabel(g)}</td>
      ${_poItemsCellHtml(g)}
      <td style="text-align:right;font-weight:600">${(Number(g.total_cs) || 0).toFixed(0)} <span style="color:var(--muted);font-size:11px">cs</span></td>
      <td style="white-space:nowrap">${g.ordered_at ? formatDate(g.ordered_at) : '<span style="color:var(--muted)">&mdash;</span>'}</td>
      <td style="white-space:nowrap">${ship}</td>
      <td style="white-space:nowrap;font-weight:600">${arrival}</td>
      <td style="white-space:nowrap;color:var(--muted)">${g.eta ? formatDate(g.eta) : '<span style="color:var(--muted)">&mdash;</span>'}</td>
      <td>${_poTagHtml(g._state || 'in_transit')}${_poFlagsHtml(g)}</td>
    </tr>${_poAbsorbPromptHtml(g)}`;
  }).join('');
}

// Cases On Order breakdown for production planning. Rolls up every active
// (not-arrived, not-cancelled) PO by variety (what to bake) and by warehouse
// (where it ships). Driven off the same filtered group set as the sections.
function renderOnOrderBreakdown(groups) {
  const card = document.getElementById('pending-onorder-card');
  const body = document.getElementById('pending-onorder-body');
  const totalEl = document.getElementById('pending-onorder-total');
  if (!card || !body) return;
  const active = (groups || []).filter(g => g._state !== 'arrived' && g._state !== 'cancelled');
  const byVar = {}, byWh = {}, varPOs = {}, whPOs = {};
  let totalCs = 0;
  active.forEach(g => {
    const wh = (g.warehouse || '').trim() || 'Unassigned';
    let gCs = 0;
    (g.lines || []).forEach(L => {
      const v = (L.variety || '').trim() || '(unspecified)';
      const cs = Number(L.qty) || 0;
      byVar[v] = (byVar[v] || 0) + cs;
      (varPOs[v] = varPOs[v] || new Set()).add(g.po_number || ('_' + Math.random()));
      gCs += cs;
    });
    byWh[wh] = (byWh[wh] || 0) + gCs;
    (whPOs[wh] = whPOs[wh] || new Set()).add(g.po_number || ('_' + Math.random()));
    totalCs += gCs;
  });
  if (totalCs <= 0) {
    card.style.display = 'none';
    body.innerHTML = '';
    if (totalEl) totalEl.textContent = '';
    return;
  }
  card.style.display = '';
  if (totalEl) totalEl.textContent =
    `${totalCs.toFixed(0)} cs (${(totalCs / 56).toFixed(1)} pallets) \u00b7 ${Object.keys(byVar).length} varieties \u00b7 ${active.length} PO${active.length === 1 ? '' : 's'}`;
  const varRows = Object.keys(byVar).sort((a, b) => byVar[b] - byVar[a]).map(v =>
    `<tr><td style="font-weight:600">${escHtml(v)}</td><td style="text-align:right;font-weight:700">${byVar[v].toFixed(0)}</td><td style="text-align:right">${(byVar[v] / 56).toFixed(1)}</td><td style="text-align:right;color:var(--muted)">${varPOs[v].size}</td></tr>`).join('');
  const whRows = Object.keys(byWh).sort((a, b) => byWh[b] - byWh[a]).map(w =>
    `<tr><td style="font-weight:600">${escHtml(w)}</td><td style="text-align:right;font-weight:700">${byWh[w].toFixed(0)}</td><td style="text-align:right">${(byWh[w] / 56).toFixed(1)}</td><td style="text-align:right;color:var(--muted)">${whPOs[w].size}</td></tr>`).join('');
  const totalRow = (lbl) => `<tr style="border-top:2px solid var(--border)"><td style="font-weight:700">Total</td><td style="text-align:right;font-weight:700">${totalCs.toFixed(0)}</td><td style="text-align:right;font-weight:700">${(totalCs / 56).toFixed(1)}</td><td></td></tr>`;
  body.innerHTML = `
    <div style="display:grid;gap:24px;grid-template-columns:repeat(auto-fit,minmax(260px,1fr))">
      <div>
        <div style="font-family:var(--font-display);font-weight:700;font-size:15px;color:var(--accent);margin:4px 0 6px">By Variety <span style="color:var(--muted);font-weight:400;font-size:12px">&mdash; what to bake</span></div>
        <table style="margin:0">
          <thead><tr><th>Variety</th><th style="text-align:right">cs on order</th><th style="text-align:right">pallets</th><th style="text-align:right">POs</th></tr></thead>
          <tbody>${varRows}</tbody>
          <tfoot>${totalRow()}</tfoot>
        </table>
      </div>
      <div>
        <div style="font-family:var(--font-display);font-weight:700;font-size:15px;color:var(--accent);margin:4px 0 6px">By Warehouse <span style="color:var(--muted);font-weight:400;font-size:12px">&mdash; where it ships</span></div>
        <table style="margin:0">
          <thead><tr><th>Warehouse</th><th style="text-align:right">cs on order</th><th style="text-align:right">pallets</th><th style="text-align:right">POs</th></tr></thead>
          <tbody>${whRows}</tbody>
          <tfoot>${totalRow()}</tfoot>
        </table>
      </div>
    </div>`;
}

function openModifyModal(presetPo) {
  const groups = _assemblePendingGroups()
    .filter(g => (g.po_number || '').trim())
    .sort((a, b) => (a.po_number || '').localeCompare(b.po_number || ''));
  modifyPoMap = {};
  modifyPoOrder = [];
  groups.forEach(g => {
    modifyPoMap[g.po_number] = {
      source: g._source || 'inventory',
      total_cs: Number(g.total_cs) || 0,
      lines: (g.lines || []).length,
      ship_date: (g.ship_date || '').slice(0, 10),
      ship_date_source: g.ship_date_source || '',
      override: g._stateOverride || '',
      state: g._state || '',
      distributor: g.distributor || '',
      warehouse: g.warehouse || '',
      rolled: g._source === 'arrived',
    };
    modifyPoOrder.push(g.po_number);
  });
  modifySelectedPo = (presetPo && modifyPoMap[presetPo]) ? presetPo : (modifyPoOrder[0] || '');
  const f = document.getElementById('modify-po-filter');
  if (f) f.value = '';
  renderModifyList('');
  onModifyPoSelect();
  document.getElementById('modify-po-modal').classList.add('open');
}

// Type-to-filter the PO list by PO #, distributor, warehouse, status, or date.
function onModifyPoFilter() {
  const el = document.getElementById('modify-po-filter');
  renderModifyList(((el && el.value) || '').trim().toLowerCase());
}

function renderModifyList(q) {
  const box = document.getElementById('modify-po-list');
  const empty = document.getElementById('modify-po-empty');
  if (!box) return;
  const rows = modifyPoOrder.filter(po => {
    if (!q) return true;
    const i = modifyPoMap[po] || {};
    const tag = (PENDING_TAGS[i.state] || {}).label || '';
    return [po, i.distributor, i.warehouse, i.state, tag, i.ship_date]
      .join(' ').toLowerCase().indexOf(q) !== -1;
  });
  if (modifySelectedPo && rows.indexOf(modifySelectedPo) === -1) {
    modifySelectedPo = rows[0] || '';
    onModifyPoSelect();
  }
  if (empty) empty.style.display = rows.length ? 'none' : '';
  box.innerHTML = rows.map(po => {
    const i = modifyPoMap[po] || {};
    const tag = (PENDING_TAGS[i.state] || PENDING_TAGS.open || {}).label || '';
    const sel = po === modifySelectedPo;
    const ship = i.ship_date ? formatDate(i.ship_date) : '\u2014';
    return `<div onclick="selectModifyPo('${escAttr(po)}')" role="option" aria-selected="${sel}" style="padding:7px 10px;cursor:pointer;border-bottom:1px solid var(--border);${sel ? 'background:var(--surface2)' : ''}">
        <span style="font-family:ui-monospace,monospace;font-size:12px">${escHtml(po)}</span>
        <span style="color:var(--muted);font-size:11px"> &middot; ${escHtml(i.distributor || '')} &middot; ${escHtml(i.warehouse || '')} &middot; ${escHtml(tag)} &middot; ship ${escHtml(ship)}</span>
      </div>`;
  }).join('');
}

function selectModifyPo(po) {
  modifySelectedPo = po;
  const el = document.getElementById('modify-po-filter');
  renderModifyList(((el && el.value) || '').trim().toLowerCase());
  onModifyPoSelect();
}

function onModifyPoSelect() {
  const po = modifySelectedPo;
  const info = modifyPoMap[po] || {};
  const statusSel = document.getElementById('modify-po-status');
  const shipInput = document.getElementById('modify-po-ship');
  const note = document.getElementById('modify-po-ship-note');
  const verified = info.ship_date_source === 'freight';
  const invArrived = (info.source !== 'chefs_warehouse') && (info.state === 'arrived');
  const locked = verified || invArrived;
  if (statusSel) statusSel.value = info.override || '';
  if (shipInput) {
    shipInput.value = info.ship_date || '';
    shipInput.disabled = !!locked;
  }
  if (note) note.textContent = verified
    ? 'Ship date is verified by a freight invoice and is locked.'
    : invArrived
      ? 'This PO has already arrived \u2014 set a not-arrived status above to move it back on order, or use Reopen on its row.'
      : 'Arrival auto-sets to ship date + this location\u2019s learned transit (Freight > Lead Times; 7 days until it has 2 confirmed deliveries). Leave blank to use the 30-day ETA.';
  const arrIn = document.getElementById('modify-po-arrival');
  if (arrIn) arrIn.value = '';
  onModifyStatusChange();
}

const _NOT_ARRIVED_STATES = ['open', 'overdue', 'late', 'in_transit', 'in_production'];

// Status drives stock now (server: /api/pending/set-status). Show the arrival
// date only for "Arrived" on an inventory PO that is still on order, and let a
// rolled PO being moved back on order take a ship date in the same save.
function onModifyStatusChange() {
  const po = modifySelectedPo;
  const info = modifyPoMap[po] || {};
  const status = (document.getElementById('modify-po-status') || {}).value || '';
  const isCW = info.source === 'chefs_warehouse';
  const arrGroup = document.getElementById('modify-po-arrival-group');
  const arrInput = document.getElementById('modify-po-arrival');
  const showArrival = !isCW && status === 'arrived' && !info.rolled;
  if (arrGroup) arrGroup.style.display = showArrival ? '' : 'none';
  if (arrInput && showArrival && !arrInput.value) {
    arrInput.value = _localISODate();
  }
  const shipInput = document.getElementById('modify-po-ship');
  const note = document.getElementById('modify-po-ship-note');
  const verified = info.ship_date_source === 'freight';
  if (!isCW && info.rolled && !verified && shipInput) {
    const unrolling = _NOT_ARRIVED_STATES.indexOf(status) !== -1;
    shipInput.disabled = !unrolling;
    if (note && unrolling) note.textContent = 'Saving moves this PO back on order (its cases come out of on-hand unless a count already covers them). Set the ship date if you know it.';
  }
}

function saveModifyPO() {
  return withBusy('modify-po-save', _saveModifyPO);
}

async function _saveModifyPO() {
  const po = modifySelectedPo;
  if (!po) { closeModal('modify-po-modal'); return; }
  const info = modifyPoMap[po] || {};
  const newStatus = document.getElementById('modify-po-status').value;
  const shipInput = document.getElementById('modify-po-ship');
  const newShip = shipInput ? shipInput.value : '';
  const verified = info.ship_date_source === 'freight';
  let invArrived = (info.source !== 'chefs_warehouse') && (info.state === 'arrived');
  const isCWpo = info.source === 'chefs_warehouse';
  let changed = false;
  let movedMsg = '';
  const notes = [];
  const warnings = [];
  try {
    const arrivalEl = document.getElementById('modify-po-arrival');
    const arrivalDate = (!isCWpo && newStatus === 'arrived' && !info.rolled && arrivalEl) ? (arrivalEl.value || '') : '';
    const unrolling = !isCWpo && info.rolled && _NOT_ARRIVED_STATES.indexOf(newStatus) !== -1;
    if ((newStatus || '') !== (info.override || '') || arrivalDate || unrolling) {
      const body = { po_number: po, status: newStatus };
      if (arrivalDate) body.arrival_date = arrivalDate;
      // A freight / typo-date refusal is settled in place; a missing
      // arrival date points at the field. Any other refusal lands in the
      // catch below. null = not saved, modal stays open.
      const sr = await _poWriteWithConfirms('/api/pending/set-status', body,
        { onNeedsArrivalDate: _flagModifyArrivalDate });
      if (!sr) return;
      changed = true;
      const mb = sr && sr.moved_back_on_order;
      if (mb) {
        invArrived = false;          // its lines are on order again
        movedMsg = ` \u2014 moved back on order (${Number(mb.cs).toFixed(0)} cs` +
          (Number(mb.onhand_removed_cs) ? `, on-hand \u2212${Number(mb.onhand_removed_cs).toFixed(0)} cs)` : ', on-hand unchanged: a count already covers it)');
      } else if (sr && sr.arrival_stamped_lines) {
        movedMsg = sr.arrival_confirmed === false
          ? ` \u2014 expected arrival ${formatDate(sr.arrival_date)} recorded; stays on order until then`
          : ` \u2014 arrival ${formatDate(sr.arrival_date)} recorded; on-hand updates now`;
      }
      if (sr && sr.arrival_confirmed === false && sr.note) notes.push(sr.note);
      if (mb && mb.warnings) warnings.push(...mb.warnings);
    }
    if (!verified && !invArrived && (newShip || '') !== (info.ship_date || '')) {
      const isCW = info.source === 'chefs_warehouse';
      const r = await _poWriteWithConfirms(isCW ? '/api/chefs-warehouse/ship-date' : '/api/on-order/ship-date',
                isCW ? { po_number: po, ship_date: newShip || '' }
                     : { po_number: po, ship_date: newShip || null });
      if (!r) {
        // Backed out of the ship date; a status saved above still stands.
        if (changed) { await loadPendingPOs(); loadDashboard(); }
        return;
      }
      if (!isCW && r.entries_updated === 0) {
        toast(`No pending lines for PO ${po} \u2014 ship date unchanged (it may have already arrived; use Reopen).`, 'error');
      } else {
        changed = true;
      }
    }
  } catch (e) {
    if (e && e.silent) return;
    toast('Save failed: ' + errText(e), 'error');
    // The status may have saved before the ship date failed: show the truth.
    if (changed) await loadPendingPOs();
    return;
  }
  toast(changed ? `Updated PO ${po}${movedMsg}` : `No changes for PO ${po}`);
  notes.forEach(n => toast(n.charAt(0).toUpperCase() + n.slice(1), 'info'));
  _toastPoWarnings(warnings);
  closeModal('modify-po-modal');
  await loadPendingPOs();
  loadDashboard();
}

async function cancelModifyPO() {
  const po = modifySelectedPo;
  if (!po) return;
  const info = modifyPoMap[po] || {};
  closeModal('modify-po-modal');
  await cancelPendingPO(po, info.lines || 0, (info.total_cs || 0).toFixed(0), info.source || 'inventory');
}


async function cancelPendingPO(poNumber, lineCount, totalCs, source) {
  if (!poNumber) return;
  source = source || 'inventory';
  const isCW = source === 'chefs_warehouse';
  const msg = isCW
    ? `Cancel Chefs Warehouse PO ${poNumber}?\n\nThis removes ${lineCount} line${lineCount===1?'':'s'} (${totalCs} cs) from the Pending POs tab. Inventory is not affected (Chefs Warehouse POs never enter the Inventory tab).`
    : `Cancel PO ${poNumber}?\n\nThis removes ${lineCount} on-order line${lineCount===1?'':'s'} (${totalCs} cs) and the PO will disappear from Pending POs.\n\nAlready-arrived quantity in inventory is NOT affected.`;
  if (!confirm(msg)) return;
  let result;
  try {
    const endpoint = isCW ? '/api/chefs-warehouse/cancel' : '/api/admin/remove-po';
    result = await api(endpoint, 'POST', { po_number: poNumber });
  } catch (e) {
    if (e && e.silent) return;
    toast('Cancel failed: ' + errText(e), 'error');
    return;
  }
  if (isCW) {
    toast(`Canceled CW PO ${poNumber}`);
  } else {
    toast(`Canceled PO ${poNumber} (${result.removed_entries} entries removed from ${result.affected_items.length} item${result.affected_items.length===1?'':'s'})`);
  }
  // Refresh both the Pending POs view and the Inventory cache.
  await loadPendingPOs();
  loadDashboard();
}

// -------------------------------------------------------------------------
// Daily Production page
// -------------------------------------------------------------------------
// Build {po_number: aggregated PO info} from the inventory 's on_order
// entries. Each PO has one ship_date / arrival_date / eta because the
// API ship-date endpoint fans out across all line items.
// PO status for the Production tab comes from the canonical PO ledger
// (/api/pos/ledger), keyed by PO number -- USF, Cheney AND Chefs Warehouse.
// It used to be "not in inventory on_order = Arrived", which showed every
// Chefs Warehouse PO as Arrived the day it was baked (CWFL 1202942: baked
// 10/7, arrived 10/21) since CW POs never live in on_order.
function _prodPoKey(po) {
  return String(po || '').trim().toUpperCase().replace(/^HHB[- ]/, '').replace(/^\.+|\.+$/g, '').trim();
}
function _buildProdPoLookup(ledgerPos) {
  const map = {};
  (ledgerPos || []).forEach(r => {
    const k = _prodPoKey(r.po_number);
    if (!k) return;
    map[k] = {
      po_number:    r.po_number || '',
      status:       r.status || '',
      ship_date:    r.ship_date || '',
      arrival_date: r.arrival_date || '',
      eta:          r.eta || '',
      warehouse:    r.warehouse || '',
    };
  });
  return map;
}

let prodPeriod = 'week';        // 'day' | 'week' | 'month'
let prodSortKey = 'production_date';
let prodSortDir = -1;            // newest first by default
let prodCache = [];
let prodPageSize = 10;           // rows per page
let prodPage = 0;                // 0-indexed current page

function onProdSearchInput() {
  prodPage = 0;                  // any filter change snaps back to page 1
  renderProductionDetail();
}
function onProdPageSizeChange() {
  const v = parseInt(document.getElementById('prod-page-size').value, 10);
  prodPageSize = (v > 0 ? v : 10);
  prodPage = 0;
  renderProductionDetail();
}
function onProdPageNav(delta) {
  prodPage = Math.max(0, prodPage + delta);
  renderProductionDetail();
}

// Pagination state for the Production-by-period (summary) table.
let prodSummaryPageSize = 10;
let prodSummaryPage = 0;
let _prodSummaryBuckets = [];   // cache of last-rendered buckets, for pager-only re-renders

function onProdSummaryPageSizeChange() {
  const v = parseInt(document.getElementById('prod-summary-page-size').value, 10);
  prodSummaryPageSize = (v > 0 ? v : 10);
  prodSummaryPage = 0;
  if (_prodSummaryBuckets.length) renderProductionSummary({ buckets: _prodSummaryBuckets });
}
function onProdSummaryPageNav(delta) {
  prodSummaryPage = Math.max(0, prodSummaryPage + delta);
  if (_prodSummaryBuckets.length) renderProductionSummary({ buckets: _prodSummaryBuckets });
}
function _updateProdSummaryPager(first, last, total) {
  const info = document.getElementById('prod-summary-pager-info');
  const ind  = document.getElementById('prod-summary-page-indicator');
  const prev = document.getElementById('prod-summary-page-prev');
  const next = document.getElementById('prod-summary-page-next');
  if (!info || !ind || !prev || !next) return;
  if (total === 0) {
    info.textContent = '';
    ind.textContent  = '';
    prev.disabled = true;
    next.disabled = true;
    return;
  }
  info.textContent = `\u00b7 Showing ${first.toLocaleString()}\u2013${last.toLocaleString()} of ${total.toLocaleString()}`;
  const totalPages = Math.max(1, Math.ceil(total / prodSummaryPageSize));
  ind.textContent  = `Page ${prodSummaryPage + 1} of ${totalPages}`;
  prev.disabled = prodSummaryPage <= 0;
  next.disabled = prodSummaryPage >= totalPages - 1;
}

function setProdPeriod(p) {
  prodPeriod = p;
  prodSummaryPage = 0;
  ['week','month','day'].forEach(m => {
    const btn = document.getElementById('prod-period-' + m);
    if (btn) btn.classList.toggle('active', m === p);
  });
  loadProductionSummary();
}

function onProdSortClick(key) {
  if (prodSortKey !== key) { prodSortKey = key; prodSortDir = 1; }
  else if (prodSortDir === 1) prodSortDir = -1;
  else if (prodSortDir === -1) { prodSortKey = null; prodSortDir = 0; }
  else prodSortDir = 1;
  renderProductionDetail();
}

function _updateProdPager(first, last, total) {
  const info = document.getElementById('prod-pager-info');
  const ind  = document.getElementById('prod-page-indicator');
  const prev = document.getElementById('prod-page-prev');
  const next = document.getElementById('prod-page-next');
  if (!info || !ind || !prev || !next) return;
  if (total === 0) {
    info.textContent = 'No records';
    ind.textContent  = '';
    prev.disabled = true;
    next.disabled = true;
    return;
  }
  info.textContent = `Showing ${first.toLocaleString()}–${last.toLocaleString()} of ${total.toLocaleString()}`;
  const totalPages = Math.max(1, Math.ceil(total / prodPageSize));
  ind.textContent  = `Page ${prodPage + 1} of ${totalPages}`;
  prev.disabled = prodPage <= 0;
  next.disabled = prodPage >= totalPages - 1;
}

let prodPoLookup = {};  // po_number -> aggregated on_order info

// -------------------------------------------------------------------------
// Freight Costs (Lineage outbound shipping)
// -------------------------------------------------------------------------
// Pulls Lineage Freight Management LLC invoices ingested via the 6h
// mailbox scan. The same scan that picks up distributor POs (US Foods,
// Cheney, Chefs Warehouse) also picks up the "Billable Invoice(s)
// from LINEAGE FREIGHT MANAGEMENT LLC" emails sent by their TMS
// (noreply@tms.blujaysolutions.net); the .zip attachment is unpacked
// to PDFs server-side and each PDF turns into one freight_invoices.json
// row.
//
// Ship dates from those invoices are matched against pending POs by
// (distributor, dest_dc, po_number/shipper_ref) so the table shows
// which inventory line a shipment actually backed.

let _freightInvoices = [];
let _freightAllInvoices = [];          // unfiltered server payload
let _freightSummary    = {};
let _freightRangeDays  = 90;           // 90 / 180 / 365 / 0 (all)
let _freightMetric     = "total";      // total | per_pallet | per_case | pallets
let _freightChart      = null;
let _leadtimeChart     = null;

function setFreightRange(days) {
  _freightRangeDays = days;
  document.querySelectorAll('[id^="freight-range-"]').forEach(b => b.classList.remove('active'));
  const id = "freight-range-" + (days === 0 ? "all" : String(days));
  const btn = document.getElementById(id);
  if (btn) btn.classList.add('active');
  loadFreight();
}

function setFreightMetric(m) {
  _freightMetric = m;
  document.querySelectorAll('[id^="freight-metric-"]').forEach(b => b.classList.remove('active'));
  const btn = document.getElementById(
    "freight-metric-" + ({total: "cost", per_pallet: "pp", per_case: "pc", pallets: "pallets"})[m]
  );
  if (btn) btn.classList.add('active');
  drawFreightChart();
}

async function loadFreightLeadTimes() {
  const kpis = document.getElementById('freight-leadtime-kpis');
  const note = document.getElementById('freight-leadtime-note');
  const canvas = document.getElementById('freight-leadtime-chart');
  const tbody = document.getElementById('freight-leadtime-tbody');
  const dbody = document.getElementById('freight-leadtime-deliveries');
  if (!kpis || !canvas) return;
  let data;
  try { data = await api('/api/freight/lead-times'); }
  catch (e) { kpis.innerHTML = '<div class="subtitle">Lead-time data unavailable.</div>'; return; }
  if (!data || !data.ok) { kpis.innerHTML = '<div class="subtitle">Lead-time data unavailable.</div>'; return; }
  const locs = data.locations || [];
  const dels = data.deliveries || [];
  const o = (data.overall || {}).transit || {};
  const learned = locs.filter(l => l.learned).length;
  const kpi = (label, value, sub) => `<div><div class="subtitle" style="margin-bottom:2px">${label}</div>` +
    `<div style="font-size:22px;font-weight:700">${value}` +
    (sub ? ` <span style="color:var(--muted);font-size:12px;font-weight:400">${sub}</span>` : '') +
    `</div></div>`;
  const dash = '<span style="color:var(--muted)">&mdash;</span>';
  kpis.innerHTML =
    // A truck carrying several POs is ONE delivery (shipment_count); the
    // table below still lists every PO.
    kpi('Confirmed deliveries', String(data.shipment_count != null ? data.shipment_count : dels.length),
        `trucks &middot; ${dels.length} PO${dels.length === 1 ? '' : 's'}, Lineage / DC confirmations`) +
    kpi('Avg transit, all lanes', o.n ? `${o.avg} days` : dash, o.n ? `(median ${o.median}, range ${o.min}&ndash;${o.max})` : '') +
    kpi('Locations dialed in', `${learned} of ${locs.length}`, `need ${data.min_samples || 2}+ deliveries`);

  const days = v => (v === null || v === undefined) ? dash : `${v} d`;
  if (tbody) {
    tbody.innerHTML = locs.map(l => {
      const range = l.transit_n ? `${l.transit_min}&ndash;${l.transit_max} d` : dash;
      const uses = l.learned
        ? `<strong>${l.used_days} days</strong> <span style="color:var(--muted);font-size:11px">${escHtml(l.basis)}</span>`
        : `<span style="color:var(--muted)">${l.used_days} days &middot; ${escHtml(l.basis)}</span>`;
      return `<tr>
        <td>${escHtml(l.location)}</td>
        <td style="text-align:right">${l.transit_n || 0}</td>
        <td style="text-align:right;font-weight:600">${days(l.trend_avg)}</td>
        <td style="text-align:right">${days(l.transit_median)}</td>
        <td style="text-align:right">${range}</td>
        <td>${l.last_delivered ? formatDate(l.last_delivered) : dash}</td>
        <td>${uses}</td></tr>`;
    }).join('') || `<tr><td colspan="7" style="color:var(--muted)">No locations yet.</td></tr>`;
  }
  if (dbody) {
    dbody.innerHTML = dels.map(d => {
      const ev = d.evidence || {};
      const who = escHtml((ev.sender || '').split('@')[0] || '');
      const quote = escHtml(ev.quote || '');
      const mates = (d.shipment_pos || []).filter(p => p !== d.po_number);
      const truck = mates.length
        ? `<div style="font-family:inherit;font-size:11px;color:var(--muted)">same truck as ${escHtml(mates.join(', '))}</div>` : '';
      return `<tr>
        <td style="font-family:ui-monospace,monospace;font-size:12px">${escHtml(d.po_number)}${truck}</td>
        <td>${escHtml(d.location)}</td>
        <td>${formatDate(d.ship_date)} <span style="color:var(--muted);font-size:11px">${escHtml(d.ship_source || '')}</span></td>
        <td>${formatDate(d.delivered_at)}${d.delivered_at && d.delivered_at.slice(11, 16) !== '00:00' ? ' ' + d.delivered_at.slice(11, 16) : ''}</td>
        <td style="text-align:right;font-weight:600">${d.transit_days} d</td>
        <td title="${quote}" style="color:var(--muted);cursor:help">${who}</td></tr>`;
    }).join('') || `<tr><td colspan="6" style="color:var(--muted)">No confirmed deliveries yet.</td></tr>`;
  }

  if (_leadtimeChart) { _leadtimeChart.destroy(); _leadtimeChart = null; }
  const charted = locs.filter(l => l.transit_n);
  if (!charted.length || typeof Chart === 'undefined') {
    if (note) note.textContent = 'No confirmed deliveries yet. Until a location has '
      + (data.min_samples || 2) + ' confirmed deliveries, its arrival estimate is ship date + 7 days.';
    return;
  }
  if (note) note.textContent = 'Transit = confirmed delivery date minus the ship date (the pickup Lineage reported when we have it, else the Lineage freight invoice ship date, else the PO ship date). '
    + 'A delivery is one truck: POs that shipped and delivered together count once. '
    + 'Trend avg = the last ' + (data.trend_window || 5) + ' deliveries to that location. A location needs '
    + (data.min_samples || 2) + '+ confirmed deliveries before its trend replaces the 7-day default in the Pending POs Arrival column.';
  _leadtimeChart = new Chart(canvas.getContext('2d'), {
    type: 'bar',
    data: {
      labels: charted.map(l => l.location),
      datasets: [
        { label: 'Measured transit (trend avg, days)',
          data: charted.map(l => l.trend_avg),
          backgroundColor: 'rgba(21, 101, 192, 0.80)' },
        { label: 'Old blanket estimate (days)',
          data: charted.map(l => l.default_days),
          backgroundColor: 'rgba(120, 120, 120, 0.30)' },
      ],
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      scales: { x: { beginAtZero: true, title: { display: true, text: 'days' } } },
      plugins: { legend: { position: 'top' } },
    },
  });
}

let _freightSeq = 0;
async function loadFreight() {
  const seq = ++_freightSeq;
  const params = new URLSearchParams();
  if (_freightRangeDays > 0) {
    const since = new Date();
    since.setDate(since.getDate() - _freightRangeDays);
    params.set("since", _localISODate(since));
  }
  let payload;
  try {
    payload = await api("/api/freight/invoices?" + params.toString());
  } catch (err) {
    if (seq !== _freightSeq) return;
    toast("Failed to load freight: " + err.message, 'error');
    return;
  }
  if (seq !== _freightSeq) return;   // an older range answered late
  _freightAllInvoices = payload.invoices || [];
  _freightSummary     = payload.summary || {};
  // Populate the DC filter dropdown from the unfiltered set so users
  // see every DC even when filtering returns no rows for one of them.
  const dcs = Array.from(new Set(_freightAllInvoices.map(r => r.dest_dc).filter(Boolean))).sort();
  const sel = document.getElementById("freight-filter-dc");
  if (sel) {
    const cur = sel.value;
    sel.innerHTML = '<option value="">All</option>' +
      dcs.map(d => `<option value="${escHtml(d)}">${escHtml(d)}</option>`).join("");
    sel.value = cur;
  }
  renderFreight();
}

function renderFreight() {
  const dc   = (document.getElementById("freight-filter-dc")   || {}).value || "";
  const dist = (document.getElementById("freight-filter-dist") || {}).value || "";
  _freightInvoices = _freightAllInvoices.filter(r =>
    (!dc   || r.dest_dc     === dc) &&
    (!dist || r.distributor === dist)
  );
  // KPI tiles
  let cost = 0, pallets = 0, cases = 0;
  for (const r of _freightInvoices) {
    cost    += Number(r.total_due) || 0;
    pallets += Number(r.pallets)   || 0;
    cases   += Number(r.cases)     || 0;
  }
  const $ = id => document.getElementById(id);
  $("freight-kpi-count").textContent   = _freightInvoices.length.toLocaleString();
  $("freight-kpi-cost").textContent    = "$" + cost.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
  $("freight-kpi-pallets").textContent = pallets.toLocaleString();
  $("freight-kpi-cases").textContent   = cases.toLocaleString();
  $("freight-kpi-pp").textContent      = pallets ? ("$" + (cost / pallets).toFixed(2)) : "—";
  $("freight-kpi-pc").textContent      = cases   ? ("$" + (cost / cases).toFixed(2))   : "—";
  // Category tiles — sum line_items by description across visible rows.
  const cats = {};
  for (const r of _freightInvoices) {
    for (const li of (r.line_items || [])) {
      const d = (li.description || "Other").trim();
      cats[d] = (cats[d] || 0) + (Number(li.total) || 0);
    }
  }
  const catSorted = Object.entries(cats).sort((a, b) => b[1] - a[1]);
  const catBox = $("freight-kpi-categories");
  if (catBox) {
    if (!catSorted.length) {
      catBox.innerHTML = `<div class="subtitle">No line-item breakdown available for this filter.</div>`;
    } else {
      catBox.innerHTML = catSorted.map(([d, v]) => {
        const pct = cost ? (v / cost * 100).toFixed(1) : "0.0";
        const color = _freightCatColor(d);
        return `<div>
          <div class="subtitle" style="margin-bottom:2px">
            <span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:${color};vertical-align:middle;margin-right:6px"></span>${escHtml(d)}
          </div>
          <div style="font-size:18px;font-weight:700">$${v.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</div>
          <div class="subtitle" style="font-size:11px">${pct}% of spend</div>
        </div>`;
      }).join("");
    }
  }
  // Table
  renderFreightTable();
  drawFreightChart();
}

function freightPoMatch(r) {
  // Lineage PDFs put the distributor PO in the "PO:" reference. Strip
  // an "HHB-" prefix if present (Lineage's correction invoices reuse
  // the shipper ref as the PO).
  const raw = (r.po_number || "").toString();
  return raw.replace(/^HHB-/i, "");
}

function renderFreightTable() {
  const tbody = document.getElementById("freight-tbody");
  if (!tbody) return;
  const rows = _freightInvoices.slice().sort((a, b) => {
    return (b.ship_date || "").localeCompare(a.ship_date || "");
  });
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;padding:24px;color:var(--muted)">No freight invoices in this range.</td></tr>`;
  } else {
    tbody.innerHTML = rows.map(r => {
      const inv = escHtml(r.invoice_number || "");
      const sd  = escHtml(r.ship_date      || "");
      const dest= escHtml(r.dest_dc || r.consignee_name || "");
      const dist= distributorBadge(r.distributor);
      const po  = escHtml(freightPoMatch(r));
      const pal = (r.pallets || 0).toLocaleString();
      const cs  = (r.cases   || 0).toLocaleString();
      const tot = "$" + (Number(r.total_due) || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
      const pp  = r.pallets ? ("$" + (Number(r.cost_per_pallet) || 0).toFixed(2)) : "—";
      const pc  = r.cases   ? ("$" + (Number(r.cost_per_case)   || 0).toFixed(2)) : "—";
      const bd  = renderFreightBreakdown(r);
      return `<tr>
        <td>${sd}</td>
        <td><code>${inv}</code></td>
        <td>${dest}</td>
        <td>${dist}</td>
        <td>${po ? '<code>' + po + '</code>' : '<span style="color:var(--muted)">—</span>'}</td>
        <td style="text-align:right">${pal}</td>
        <td style="text-align:right">${cs}</td>
        <td style="text-align:right">${tot}</td>
        <td style="text-align:right">${pp}</td>
        <td style="text-align:right">${pc}</td>
        <td>${bd}</td>
      </tr>`;
    }).join("");
  }
  // Footer totals
  let cost = 0, pallets = 0, cases = 0;
  for (const r of rows) {
    cost    += Number(r.total_due) || 0;
    pallets += Number(r.pallets)   || 0;
    cases   += Number(r.cases)     || 0;
  }
  const tfoot = document.getElementById("freight-tfoot");
  if (tfoot) {
    tfoot.innerHTML = rows.length ? `<tr style="font-weight:600;background:var(--surface2)">
      <td colspan="5">Total (${rows.length} shipments)</td>
      <td style="text-align:right">${pallets.toLocaleString()}</td>
      <td style="text-align:right">${cases.toLocaleString()}</td>
      <td style="text-align:right">$${cost.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}</td>
      <td style="text-align:right">${pallets ? ('$' + (cost / pallets).toFixed(2)) : '—'}</td>
      <td style="text-align:right">${cases ? ('$' + (cost / cases).toFixed(2)) : '—'}</td>
      <td></td>
    </tr>` : "";
  }
}

function _freightBucket(sd, grain) {
  if (!sd) return "";
  if (grain === "day")   return sd;
  if (grain === "month") return sd.slice(0, 7);  // YYYY-MM
  // week: ISO week start (Monday)
  const d = new Date(sd + "T00:00:00Z");
  if (isNaN(d.getTime())) return sd;
  const day = (d.getUTCDay() + 6) % 7;           // Mon=0..Sun=6
  d.setUTCDate(d.getUTCDate() - day);
  return d.toISOString().slice(0, 10);
}

// Color palette for cost categories — stable across reloads.
const _FREIGHT_CAT_COLORS = {
  "BASIS ITEM":            "#1F77B4",
  "FUEL SURCHARGE":        "#FF7F0E",
  "LUMPER":                "#2CA02C",
  "DETENTION (UNLOADING)": "#D62728",
  "DETENTION":             "#D62728",
  "LAYOVER":               "#9467BD",
  "TONU":                  "#8C564B",
  "ACCESSORIAL":           "#E377C2",
};
function _freightCatColor(cat) {
  const k = (cat || "").toUpperCase();
  if (_FREIGHT_CAT_COLORS[k]) return _FREIGHT_CAT_COLORS[k];
  // Hash-based fallback so unknown categories still get a stable color.
  let h = 0; for (let i = 0; i < k.length; i++) h = ((h << 5) - h + k.charCodeAt(i)) | 0;
  const hue = Math.abs(h) % 360;
  return `hsl(${hue}, 65%, 48%)`;
}

function renderFreightBreakdown(r) {
  // Compact inline breakdown for the table — e.g. "Basis $608.58 · Fuel $319.50".
  const items = (r.line_items || []);
  if (!items.length) return '<span style="color:var(--muted)">—</span>';
  // Aggregate by description in case a single invoice has two BASIS ITEM lines.
  const byDesc = new Map();
  for (const li of items) {
    const d = (li.description || "Other").trim();
    byDesc.set(d, (byDesc.get(d) || 0) + (Number(li.total) || 0));
  }
  const SHORT = {
    "BASIS ITEM": "Basis", "FUEL SURCHARGE": "Fuel", "LUMPER": "Lumper",
    "DETENTION (UNLOADING)": "Detention", "DETENTION": "Detention",
    "LAYOVER": "Layover", "TONU": "TONU",
  };
  const parts = Array.from(byDesc.entries())
    .sort((a, b) => b[1] - a[1])
    .map(([d, v]) => {
      const label = SHORT[d.toUpperCase()] || d.toLowerCase().replace(/\b\w/g, c => c.toUpperCase());
      const color = _freightCatColor(d);
      return `<span style="display:inline-block;margin-right:8px;white-space:nowrap">
        <span style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${color};vertical-align:middle;margin-right:4px"></span>
        ${escHtml(label)} <strong>$${v.toFixed(2)}</strong>
      </span>`;
    });
  return `<div style="font-size:12px;line-height:1.7">${parts.join("")}</div>`;
}

function drawFreightChart() {
  const canvas = document.getElementById("freight-chart");
  if (!canvas || typeof Chart === "undefined") return;
  const grain = (document.getElementById("freight-group-by") || {}).value || "week";
  const metric = _freightMetric;
  // Group: bucket -> dest_dc -> running sums
  const bucketSet = new Set();
  const dcMap = new Map();   // dc -> {bucket: {cost, pallets, cases}}
  for (const r of _freightInvoices) {
    const b = _freightBucket(r.ship_date, grain);
    if (!b) continue;
    bucketSet.add(b);
    const dc = r.dest_dc || r.consignee_name || "Unknown";
    if (!dcMap.has(dc)) dcMap.set(dc, {});
    const tmap = dcMap.get(dc);
    if (!tmap[b]) tmap[b] = {cost: 0, pallets: 0, cases: 0};
    tmap[b].cost    += Number(r.total_due) || 0;
    tmap[b].pallets += Number(r.pallets)   || 0;
    tmap[b].cases   += Number(r.cases)     || 0;
  }
  const buckets = Array.from(bucketSet).sort();
  const dcs = Array.from(dcMap.keys()).sort();

  // "By category" mode — stacked bar chart of line-item totals per bucket.
  if (metric === "categories") {
    const catSeries = {};   // category -> [bucket totals]
    const bucketIdx = Object.fromEntries(buckets.map((b, i) => [b, i]));
    for (const r of _freightInvoices) {
      const b = _freightBucket(r.ship_date, grain);
      if (!b) continue;
      for (const li of (r.line_items || [])) {
        const d = (li.description || "Other").trim();
        if (!catSeries[d]) catSeries[d] = new Array(buckets.length).fill(0);
        catSeries[d][bucketIdx[b]] += Number(li.total) || 0;
      }
    }
    const catList = Object.keys(catSeries).sort((a, b) =>
      catSeries[b].reduce((s, x) => s + x, 0) - catSeries[a].reduce((s, x) => s + x, 0)
    );
    const datasets = catList.map(cat => ({
      label: cat,
      data: catSeries[cat].map(v => Number(v.toFixed(2))),
      backgroundColor: _freightCatColor(cat),
      borderColor: _freightCatColor(cat),
      stack: "cost",
    }));
    const sub = document.getElementById("freight-chart-sub");
    if (sub) sub.textContent = "Cost categories per " + grain;
    if (_freightChart) _freightChart.destroy();
    _freightChart = new Chart(canvas.getContext("2d"), {
      type: "bar",
      data: { labels: buckets, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { position: "bottom" },
          tooltip: {
            callbacks: {
              label: ctx => ctx.dataset.label + ": $" + Number(ctx.parsed.y).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})
            }
          }
        },
        scales: {
          x: { stacked: true },
          y: { stacked: true, beginAtZero: true,
               ticks: { callback: v => "$" + Number(v).toLocaleString() } }
        }
      }
    });
    return;
  }

  // Stable color per DC
  const palette = [
    "#1F77B4","#FF7F0E","#2CA02C","#D62728","#9467BD",
    "#8C564B","#E377C2","#7F7F7F","#BCBD22","#17BECF",
    "#3B82F6","#F59E0B","#10B981","#EF4444","#8B5CF6",
  ];
  const datasets = dcs.map((dc, i) => {
    const buckets_for_dc = dcMap.get(dc) || {};
    return {
      label: dc,
      data: buckets.map(b => {
        const v = buckets_for_dc[b];
        if (!v) return null;
        if (metric === "total")      return Number(v.cost.toFixed(2));
        if (metric === "per_pallet") return v.pallets ? Number((v.cost / v.pallets).toFixed(2)) : null;
        if (metric === "per_case")   return v.cases   ? Number((v.cost / v.cases).toFixed(4))   : null;
        if (metric === "pallets")    return v.pallets;
        return null;
      }),
      borderColor: palette[i % palette.length],
      backgroundColor: palette[i % palette.length] + "33",
      tension: 0.25,
      spanGaps: true,
      pointRadius: 3,
    };
  });
  // Subtitle
  const labels = {
    total: "Total $ per " + grain,
    per_pallet: "$ per pallet per " + grain,
    per_case: "$ per case per " + grain,
    pallets: "Pallets shipped per " + grain,
  };
  const sub = document.getElementById("freight-chart-sub");
  if (sub) sub.textContent = labels[metric] || "";
  // Chart
  if (_freightChart) _freightChart.destroy();
  const ctx = canvas.getContext("2d");
  _freightChart = new Chart(ctx, {
    type: "line",
    data: { labels: buckets, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { position: "bottom" },
        tooltip: {
          callbacks: {
            label: function(ctx) {
              const v = ctx.parsed.y;
              if (v == null) return ctx.dataset.label + ": —";
              const fmt = (metric === "pallets")
                ? v.toLocaleString()
                : "$" + Number(v).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
              return ctx.dataset.label + ": " + fmt;
            }
          }
        }
      },
      scales: {
        y: {
          beginAtZero: true,
          ticks: {
            callback: v => (metric === "pallets")
                ? v
                : "$" + Number(v).toLocaleString()
          }
        }
      }
    }
  });
}


function loadProduction() {
  return loadPage('production', _loadProduction);
}

async function _loadProduction(soft) {
  await ensureWarehouses();
  // Pull production records AND the PO ledger in parallel — the ledger
  // gives each production row its PO's status / ship / arrival by po_number.
  const [records, ledger] = await Promise.all([
    api('/api/production'),
    api('/api/pos/ledger').catch(soft('PO status for each sheet', null)),
  ]);
  prodCache = records;
  prodPoLookup = _buildProdPoLookup((ledger && ledger.pos) || []);

  // Populate warehouse filter from the records actually present
  // Rebuilt on every load (it used to fill once, so a warehouse whose first
  // sheet arrived later never appeared); the current pick is kept if present.
  const wSel = document.getElementById('prod-filter-warehouse');
  const presentWh = Array.from(new Set(records.map(r => r.warehouse).filter(Boolean))).sort();
  if (wSel) {
    const cur = wSel.value;
    wSel.innerHTML = '<option value="">All</option>' +
      presentWh.map(w => `<option value="${escHtml(w)}">${escHtml(w)}</option>`).join('');
    wSel.value = presentWh.includes(cur) ? cur : '';
  }

  // Wire sort click handlers once
  const head = document.getElementById('prod-thead-row');
  if (head && !head.dataset.sortWired) {
    head.querySelectorAll('th.sortable').forEach(th => {
      th.addEventListener('click', () => onProdSortClick(th.dataset.sort));
    });
    head.dataset.sortWired = '1';
  }

  renderProductionDetail();
  await loadProductionSummary();
}

let _prodSummarySeq = 0;
async function loadProductionSummary() {
  const seq = ++_prodSummarySeq;
  const data = await api('/api/production/summary?period=' + encodeURIComponent(prodPeriod));
  if (seq !== _prodSummarySeq) return;   // a newer period was picked meanwhile
  renderProductionSummary(data);
  renderProductionHealth('production', data.health || null);
}

// Red banner + "Needs attention" block for the Daily Production feed. Shown
// on the Production tab (from the summary's `health`) and on the Planner
// (from GET /api/production/health): no sheet for 3+ business days, a scan
// that did not finish, sheets that could not be read or whose lines don't
// add up. Before this, a ten-week gap looked exactly like a quiet week.
function renderProductionHealth(pageKey, h) {
  const page = document.getElementById('page-' + pageKey);
  if (!page) return;
  const id = 'prod-health-' + pageKey;
  let el = document.getElementById(id);
  const attention = (h && Array.isArray(h.needs_attention)) ? h.needs_attention : [];
  const showAttention = pageKey === 'production' && attention.length;
  if (!h || (!h.stale && !showAttention)) { if (el) el.remove(); return; }
  if (!el) {
    el = document.createElement('div');
    el.id = id;
    const status = page.querySelector(':scope > .load-status');
    const anchor = status || page.querySelector(':scope > .page-header');
    if (anchor && anchor.nextSibling) page.insertBefore(el, anchor.nextSibling);
    else page.insertBefore(el, page.firstChild);
  }
  let html = '';
  if (h.stale) {
    const reasons = (h.reasons || []).map(r => `<li>${escHtml(r)}</li>`).join('');
    const scan = h.scan || {};
    const scanLine = scan.last_attempt
      ? `Last mailbox scan for sheets: ${escHtml(agoWords(scan.last_attempt))}${scan.last_ok && scan.last_ok !== scan.last_attempt ? `; last complete scan ${escHtml(agoWords(scan.last_ok))}` : ''}.`
      : 'The nightly mailbox scan for sheets has not reported in yet.';
    html += `<div class="notice notice-red" role="alert">
      <strong>The Production Log may be out of date.</strong>${pageKey === 'planner' ? ' What has been baked for each PO below comes from these sheets, so the bake queue may overstate what is left.' : ''}
      <ul>${reasons}</ul>
      <div style="margin-top:4px;font-size:12px;opacity:.85">${scanLine}</div>
    </div>`;
  }
  if (showAttention) {
    const rows = attention.slice(0, 12).map(a => {
      const subj = (a.subject || '').replace(/^Daily [Pp]roduction\s*/, '') || '(no subject)';
      const when = a.received_at ? formatDate(a.received_at) : '';
      const what = a.kind === 'unreadable'
        ? `could not be read (${escHtml(a.detail || 'unreadable')})${a.will_retry ? ' — will be tried again tonight' : ' — tried on 3 days; ask for a text PDF to be re-sent'}`
        : escHtml(a.detail || 'needs a look');
      return `<li><strong>${escHtml(subj)}</strong>${when ? ` <span style="opacity:.75">(${when})</span>` : ''}: ${what}</li>`;
    }).join('');
    const more = attention.length > 12 ? `<div style="font-size:12px;opacity:.8;margin-top:4px">+ ${attention.length - 12} more</div>` : '';
    html += `<div class="notice notice-amber">
      <strong>Needs attention &mdash; ${attention.length} sheet${attention.length === 1 ? '' : 's'}</strong>
      <ul>${rows}</ul>${more}
    </div>`;
  }
  el.innerHTML = html;
}

function renderProductionSummary(data) {
  const buckets = data.buckets || [];
  const periodLabel = { day: 'Daily', week: 'Weekly', month: 'Monthly' }[prodPeriod] || 'Weekly';
  document.getElementById('prod-period-label').textContent =
    `Rolled up by ${periodLabel.toLowerCase()}, newest first`;

  // Summary cards — current period totals
  // "This week" is the CURRENT period (the server flags it and zero-fills
  // it), not the newest period that happens to have data.
  const current = buckets.find(b => b.current)
    || buckets.find(b => data.current_key && b.key === data.current_key)
    || buckets[0] || { total_cs: 0, by_distributor: {}, by_variety: {} };
  const withData = buckets.filter(b => !b.empty).length;
  const cumulative = buckets.reduce((acc, b) => {
    acc.total_cs += b.total_cs || 0;
    return acc;
  }, { total_cs: 0 });
  const cards = document.getElementById('prod-summary-cards');
  const topDist = Object.entries(current.by_distributor || {})
    .sort((a, b) => b[1] - a[1]);
  const cardHtml = [
    `<div class="card" style="padding:16px 20px">
       <div style="color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:0.5px">This ${prodPeriod}</div>
       <div style="font-size:28px;font-weight:700">${(current.total_cs || 0).toFixed(0)} <span style="color:var(--muted);font-size:14px">cs</span></div>
       <div style="color:var(--muted);font-size:12px">${current.start ? formatDate(current.start) : ''}${current.end && current.end !== current.start ? ' – ' + formatDate(current.end) : ''}</div>
       ${current.empty ? '<div style="color:var(--red);font-size:12px;margin-top:2px">No production sheets received for this period yet.</div>' : ''}
     </div>`,
    `<div class="card" style="padding:16px 20px">
       <div style="color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:0.5px">Cumulative (${withData} ${prodPeriod}${withData === 1 ? '' : 's'} with production)</div>
       <div style="font-size:28px;font-weight:700">${cumulative.total_cs.toFixed(0)} <span style="color:var(--muted);font-size:14px">cs</span></div>
       <div style="color:var(--muted);font-size:12px">all production logged to date</div>
     </div>`,
  ];
  topDist.slice(0, 3).forEach(([name, n]) => {
    cardHtml.push(
      `<div class="card" style="padding:16px 20px">
         <div style="color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:0.5px">This ${prodPeriod} — ${escHtml(name)}</div>
         <div style="font-size:28px;font-weight:700">${n.toFixed(0)} <span style="color:var(--muted);font-size:14px">cs</span></div>
       </div>`
    );
  });
  cards.innerHTML = cardHtml.join('');

  // Build a {date -> [records]} index from prodCache so we can compute
  // distinct production dates per bucket (the API summary only ships
  // aggregates).
  const recordsByDate = {};
  (prodCache || []).forEach(r => {
    const d = (r.production_date || '').slice(0, 10);
    if (!d) return;
    (recordsByDate[d] = recordsByDate[d] || []).push(r);
  });

  // Cache the buckets so the pager handlers can re-render without
  // re-fetching the summary endpoint.
  _prodSummaryBuckets = buckets.slice();

  // Bucket table
  const tbody = document.getElementById('prod-summary-tbody');
  if (buckets.length === 0) {
    tbody.innerHTML = '<tr><td colspan="7" class="empty">No production records yet.</td></tr>';
    _updateProdSummaryPager(0, 0, 0);
    return;
  }

  // Pagination — slice to the current page.
  const _totalBuckets = buckets.length;
  const _totalPages = Math.max(1, Math.ceil(_totalBuckets / prodSummaryPageSize));
  if (prodSummaryPage >= _totalPages) prodSummaryPage = _totalPages - 1;
  if (prodSummaryPage < 0) prodSummaryPage = 0;
  const _sliceStart = prodSummaryPage * prodSummaryPageSize;
  const _sliceEnd = Math.min(_sliceStart + prodSummaryPageSize, _totalBuckets);
  const _pagedBuckets = buckets.slice(_sliceStart, _sliceEnd);
  _updateProdSummaryPager(_sliceStart + 1, _sliceEnd, _totalBuckets);

  const todayISO = _localISODate();
  tbody.innerHTML = _pagedBuckets.map(b => {
    const dist = Object.entries(b.by_distributor || {})
      .sort((x, y) => y[1] - x[1])
      .map(([n, c]) => `${escHtml(n)}&nbsp;<span style="color:var(--muted)">${c}</span>`)
      .join(' · ');
    const variety = Object.entries(b.by_variety || {})
      .sort((x, y) => y[1] - x[1])
      .slice(0, 5)
      .map(([n, c]) => `${escHtml(n)}&nbsp;<span style="color:var(--muted)">${c}</span>`)
      .join(' · ');
    const rangeLabel = b.start === b.end ? formatDate(b.start) : `${formatDate(b.start)} – ${formatDate(b.end)}`;

    // ---- Production-day gap analysis ---------------------------------
    // Expected production days = every Mon-Sat (skip Sunday) in the
    // bucket range, BUT clipped at today so we don't flag the future
    // half of an in-progress week / month.
    const start = new Date(b.start + 'T00:00:00');
    const end   = new Date(b.end   + 'T00:00:00');
    const expected = [];
    for (let d = new Date(start); d <= end; d.setDate(d.getDate() + 1)) {
      const iso = _localISODate(d);
      if (iso > todayISO) break;
      if (d.getDay() === 0) continue;  // 0 = Sunday
      expected.push(iso);
    }
    const actualSet = new Set(expected.filter(d => recordsByDate[d]));
    const missing   = expected.filter(d => !actualSet.has(d));
    const inProgress = b.end > todayISO;
    const daysOk     = inProgress
      ? actualSet.size >= 1   // current bucket: just need at least one day so far
      : actualSet.size >= 5;  // closed bucket: 5+ days is healthy
    const daysCellStyle = daysOk ? '' : 'color:var(--warning,#c00);font-weight:600';
    const missingLabel = missing.length === 0
      ? '<span style="color:var(--muted)">—</span>'
      : missing.slice(0, 3).map(d => formatDate(d)).join(', ')
        + (missing.length > 3 ? ` <span style="color:var(--muted)">+${missing.length - 3} more</span>` : '');
    const expectedCount = expected.length || (inProgress ? '—' : 0);
    const rowStyle = !daysOk ? ' style="background:rgba(217, 119, 6, 0.08)"' : '';

    return `<tr${rowStyle}>
      <td style="font-weight:600">${escHtml(b.key)}${inProgress ? ' <span style="color:var(--muted);font-size:11px">in progress</span>' : ''}</td>
      <td>${rangeLabel}</td>
      <td style="text-align:right;font-weight:600">${(b.total_cs || 0).toFixed(0)}</td>
      <td style="text-align:center;${daysCellStyle}">${actualSet.size}<span style="color:var(--muted);font-weight:normal"> / ${expectedCount}</span></td>
      <td style="font-size:12px">${missingLabel}</td>
      <td>${dist || '<span style="color:var(--muted)">—</span>'}</td>
      <td>${variety || '<span style="color:var(--muted)">—</span>'}</td>
    </tr>`;
  }).join('');
}

function _prodSortValue(r, key) {
  if (key === 'production_date') return r.production_date || '';
  if (key === 'warehouse')       return (r.warehouse || '').toLowerCase();
  if (key === 'distributor')     return (r.distributor || '').toLowerCase();
  if (key === 'total_cases')     return Number(r.total_cases) || 0;
  return '';
}

// PDF-header PO vs subject PO: unresolved conflicts are flagged for review;
// auto-resolved ones say which PO was used and why it isn't the header's.
function _prodPoConflictHtml(r) {
  const c = r && r.po_conflict;
  if (c) {
    return `<div><span class="badge badge-red" style="font-size:10px" title="${escHtml('The PDF header says PO ' + (c.body || '?') + ' but the subject says PO ' + (c.subject || '?') + '. Neither or both are in the PO ledger, so the header PO is kept. Check which is right.')}">PO conflict: subject ${escHtml(c.subject || '')}</span></div>`;
  }
  const v = r && r.po_resolved;
  if (v && v.chosen) {
    const other = (v.chosen === v.body) ? v.subject : v.body;
    return `<div style="font-size:10px;color:var(--muted)" title="${escHtml('Header PO ' + (v.body || '?') + ' vs subject PO ' + (v.subject || '?') + ': used the one in the PO ledger.')}">not ${escHtml(other || '')}</div>`;
  }
  return '';
}

function renderProductionDetail() {
  const tbody = document.getElementById('prod-tbody');
  if (!tbody) return;
  let rows = prodCache.slice();
  const distF = document.getElementById('prod-filter-distributor').value;
  const whF   = document.getElementById('prod-filter-warehouse').value;
  const qRaw  = (document.getElementById('prod-filter-search')?.value || '').trim().toLowerCase();
  if (distF) rows = rows.filter(r => (r.distributor || '') === distF);
  if (whF)   rows = rows.filter(r => (r.warehouse  || '') === whF);
  if (qRaw) {
    rows = rows.filter(r => {
      const po = (r.po_number || '').toLowerCase();
      const dIso = (r.production_date || '').toLowerCase();        // 2026-05-08
      const dFmt = formatDate(r.production_date || '').toLowerCase(); // 05/08/2026
      if (po.includes(qRaw) || dIso.includes(qRaw) || dFmt.includes(qRaw)) return true;
      // Also match any lot code on a line of this record (case-insensitive)
      const lines = r.lines || [];
      for (const L of lines) {
        const lot = (L.lot_number || '').toLowerCase();
        if (lot && lot.includes(qRaw)) return true;
      }
      return false;
    });
  }

  if (prodSortKey && prodSortDir) {
    const k = prodSortKey;
    const d = prodSortDir;
    rows.sort((a, b) => {
      const va = _prodSortValue(a, k);
      const vb = _prodSortValue(b, k);
      if (va < vb) return -1 * d;
      if (va > vb) return  1 * d;
      return 0;
    });
  }

  if (rows.length === 0) {
    tbody.innerHTML = '<tr><td colspan="10" class="empty">No production records match this filter.</td></tr>';
    updateSortIndicators('prod-tbody');
    _updateProdPager(0, 0, 0);
    return;
  }

  // Pagination — slice to the current page.
  const totalRows = rows.length;
  const totalPages = Math.max(1, Math.ceil(totalRows / prodPageSize));
  if (prodPage >= totalPages) prodPage = totalPages - 1;
  if (prodPage < 0) prodPage = 0;
  const sliceStart = prodPage * prodPageSize;
  const sliceEnd = Math.min(sliceStart + prodPageSize, totalRows);
  rows = rows.slice(sliceStart, sliceEnd);
  _updateProdPager(sliceStart + 1, sliceEnd, totalRows);

  tbody.innerHTML = rows.map(r => {
    const lines = (r.lines || []).slice().sort((a, b) => (a.variety || '').localeCompare(b.variety || ''));
    const head = lines.slice(0, 4).map(L =>
      `${escHtml(L.variety || '?')}&nbsp;<span style="color:var(--muted)">${L.cs_count}</span>`
    ).join(' · ');
    const more = lines.length > 4 ? ` · <span style="color:var(--muted)">+${lines.length - 4} more</span>` : '';
    const tipText = lines.map(L => {
      const lot = L.lot_number ? `  [lot ${L.lot_number}]` : '';
      return `${L.variety || '?'}: ${L.cs_count} cs${lot}`;
    }).join('\n');
    const errBadge = r.parse_error
      ? '<div style="color:var(--warning,#c00);font-size:11px;margin-top:2px">PDF needs re-scan</div>'
      : (r.warning
        ? `<div style="margin-top:3px"><span class="badge badge-yellow" style="font-size:10px" title="${escHtml(r.warning)}">needs a look</span> <span style="color:#B07F0E;font-size:11px">${escHtml(r.warning)}</span></div>`
        : '');
    const srcSubj = (r.source_subject || '').replace(/^Daily [Pp]roduction\s*/, '');
    const srcSender = (r.source_sender || '').match(/<([^>]+)>/)?.[1] || r.source_sender || '';
    // Cross-link to the PO ledger's status for this PO number.
    const po = (r.po_number || '').trim();
    const linked = po ? prodPoLookup[_prodPoKey(po)] : null;
    let shipCell, arrivalCell, statusCell;
    if (linked) {
      shipCell = linked.ship_date
        ? formatDate(linked.ship_date)
        : '<span style="color:var(--muted)">—</span>';
      arrivalCell = linked.arrival_date
        ? formatDate(linked.arrival_date)
        : '<span style="color:var(--muted)">—</span>';
      const trigger = linked.arrival_date || linked.eta;
      const overdue = !!trigger && _isPastDay(trigger);
      if (linked.status === 'arrived') {
        statusCell = `<span class="badge badge-green" style="font-size:10px">Arrived</span>`;
      } else if (linked.status === 'canceled' || linked.status === 'cancelled') {
        statusCell = `<span class="badge badge-red" style="font-size:10px">Canceled</span>`;
      } else if (overdue) {
        statusCell = `<span class="badge badge-red" style="font-size:10px">Overdue</span>`;
      } else if (linked.ship_date) {
        statusCell = `<span class="badge badge-blue" style="font-size:10px">In transit</span>`;
      } else {
        statusCell = `<span class="badge badge-yellow" style="font-size:10px">Open</span>`;
      }
    } else if (po) {
      // Not in the PO ledger at all (typo'd PO, untracked customer): don't
      // claim it arrived.
      shipCell    = '<span style="color:var(--muted)">—</span>';
      arrivalCell = '<span style="color:var(--muted)">—</span>';
      statusCell  = `<span class="badge" style="font-size:10px;color:var(--muted)" title="No PO with this number in the PO ledger">Not on file</span>`;
    } else {
      shipCell    = '<span style="color:var(--muted)">—</span>';
      arrivalCell = '<span style="color:var(--muted)">—</span>';
      statusCell  = '<span style="color:var(--muted)">—</span>';
    }
    return `<tr>
      <td style="white-space:nowrap;font-weight:600">${r.production_date ? formatDate(r.production_date) : '<span style="color:var(--warning,#c00)">—</span>'}</td>
      <td>${escHtml(r.warehouse || '')}${r.warehouse_raw && r.warehouse_raw !== r.warehouse ? ` <span style="color:var(--muted);font-size:11px">(${escHtml(r.warehouse_raw)})</span>` : ''}</td>
      <td>${distributorBadge(r.distributor || '')}</td>
      <td style="font-family:ui-monospace,monospace;font-size:12px">${escHtml(r.po_number || '—')}${_prodPoConflictHtml(r)}</td>
      <td title="${escHtml(tipText)}" style="font-size:12px">
        <div>${head}${more}${errBadge}</div>
        <div style="color:var(--muted);font-size:11px">${lines.length} item${lines.length === 1 ? '' : 's'}</div>
      </td>
      <td style="text-align:right;font-weight:600">${(r.total_cases || 0).toFixed(0)} <span style="color:var(--muted);font-size:11px">cs</span></td>
      <td style="white-space:nowrap;font-size:12px">${shipCell}</td>
      <td style="white-space:nowrap;font-size:12px">${arrivalCell}</td>
      <td>${statusCell}</td>
      <td style="font-size:11px;color:var(--muted)">
        <div>${escHtml(srcSubj || '—')}</div>
        <div>${escHtml(srcSender)}</div>
      </td>
    </tr>`;
  }).join('');
  updateSortIndicators('prod-tbody');
}

// Hook prod-tbody into the shared updateSortIndicators map
(function _wireProdSortIndicators() {
  const _old = window.updateSortIndicators;
  window.updateSortIndicators = function(tbodyId) {
    if (tbodyId === 'prod-tbody') {
      const head = document.getElementById('prod-thead-row');
      if (!head) return;
      head.querySelectorAll('th.sortable').forEach(th => {
        th.classList.remove('sort-asc', 'sort-desc');
        if (th.dataset.sort === prodSortKey && prodSortDir === 1) th.classList.add('sort-asc');
        else if (th.dataset.sort === prodSortKey && prodSortDir === -1) th.classList.add('sort-desc');
      });
      return;
    }
    _old(tbodyId);
  };
})();

async function onShipDateChange(poNumber, shipDate, source) {
  if (!poNumber) return;
  source = source || 'inventory';
  const isCW = source === 'chefs_warehouse';
  try {
    const endpoint = isCW
      ? '/api/chefs-warehouse/ship-date'
      : '/api/on-order/ship-date';
    const payload = isCW
      ? { po_number: poNumber, ship_date: shipDate || '' }
      : { po_number: poNumber, ship_date: shipDate || null };
    // api() throws on ok:false / non-2xx, so reaching here means it saved.
    const r = (await api(endpoint, 'POST', payload)) || {};
    const est = (shipDate && r.arrival_date && r.transit_days)
      ? ` \u2014 arrival est. ${formatDate(r.arrival_date)} (${r.transit_days}-day transit)` : '';
    if (isCW) {
      toast(`Ship date ${shipDate || 'cleared'} for CW PO ${poNumber}${est}`);
    } else {
      const n = Number(r.entries_updated) || 0;
      toast(`Ship date ${shipDate || 'cleared'} for PO ${poNumber} (${n} line${n === 1 ? '' : 's'})${est}`);
    }
    loadPendingPOs();
  } catch (exc) {
    if (exc && exc.silent) return;
    toast('Ship date was NOT saved: ' + errText(exc), 'error');
    loadPendingPOs();      // put the box back to what is actually stored
  }
}

// -------------------------------------------------------------------------
// Date helper — render an ISO datetime / "YYYY-MM-DD" string as MM/DD/YYYY.
// Returns the input unchanged if it doesn't start with a parseable date.
// -------------------------------------------------------------------------
function formatDate(s) {
  if (!s) return '';
  const m = String(s).match(/^(\d{4})-(\d{2})-(\d{2})/);
  // Not a date we recognise: hand it back, but escaped -- this value goes
  // straight into innerHTML at most call sites.
  if (!m) return escHtml(String(s));
  return m[2] + '/' + m[3] + '/' + m[1];
}

// -------------------------------------------------------------------------
// Escape HTML helpers
// -------------------------------------------------------------------------
// escHtml: for text AND for plain double-quoted attribute values such as
// <option value="...">. (An apostrophe is fine inside double quotes.)
function escHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
// escAttr: ONLY for a value placed inside a quoted JS string in an inline
// handler -- onclick="fn('...')". It backslash-escapes the apostrophe, which
// is wrong in a plain attribute: <option value="O\'Hare"> never matched the
// name it was built from.
function escAttr(s) {
  // '&' first: inside an onclick="..." attribute an entity like &#39; decodes
  // before the JS is parsed, which would end the quoted string early.
  return String(s).replace(/&/g,'&amp;').replace(/\\/g,'\\\\').replace(/'/g,"\\'").replace(/"/g,'&quot;');
}

// -------------------------------------------------------------------------
// Boot — session cookie handles auth, so just load the dashboard. If the
// session has expired, api() bounces the user to /login.
// -------------------------------------------------------------------------
loadInventory();
refreshHealthBanner();
// -------------------------------------------------------------------------
// Traceability tab
// -------------------------------------------------------------------------
let _traceLastResults = [];      // raw API records cached for paging
let tracePageSize = 10;
let tracePage = 0;
let _traceMfgCodeMap = {};       // {"1150": "Plain", ...}
let _traceInitialized = false;

async function initTraceability() {
  if (_traceInitialized) return;
  _traceInitialized = true;
  // Populate mfg-code dropdown.
  try {
    const r = await api('/api/traceability/search?to=1900-01-01');  // empty result, just to read mfg_code_map
    _traceMfgCodeMap = r.mfg_code_map || {};
  } catch (e) { /* fall through */ }
  const mfgSel = document.getElementById('trace-filter-mfg');
  if (mfgSel && Object.keys(_traceMfgCodeMap).length) {
    const opts = Object.keys(_traceMfgCodeMap).sort().map(code =>
      `<option value="${escHtml(code)}">${escHtml(code)} &mdash; ${escHtml(_traceMfgCodeMap[code])}</option>`
    );
    mfgSel.innerHTML = '<option value="">All varieties</option>' + opts.join('');
  }
  // Populate warehouse dropdown from production records (only DCs that
  // have ever shown up — keeps the picker tight).
  try {
    const recs = await api('/api/production');
    const whs = Array.from(new Set(recs.map(r => r.warehouse).filter(Boolean))).sort();
    const sel = document.getElementById('trace-filter-warehouse');
    if (sel) {
      sel.innerHTML = '<option value="">All</option>' +
        whs.map(w => `<option>${escHtml(w)}</option>`).join('');
    }
  } catch (e) { /* ignore */ }
}
function onTraceFilterChange() {
  tracePage = 0;
  // Debounce a search for typed input fields.
  clearTimeout(window._traceDebounce);
  window._traceDebounce = setTimeout(runTraceabilitySearch, 200);
}
function onTracePageSizeChange() {
  const v = parseInt(document.getElementById('trace-page-size').value, 10);
  tracePageSize = (v > 0 ? v : 10);
  tracePage = 0;
  renderTraceResults();
}
function onTracePageNav(delta) {
  tracePage = Math.max(0, tracePage + delta);
  renderTraceResults();
}
function _updateTracePager(first, last, total) {
  const info = document.getElementById('trace-pager-info');
  const ind  = document.getElementById('trace-page-indicator');
  const prev = document.getElementById('trace-page-prev');
  const next = document.getElementById('trace-page-next');
  if (!info || !ind || !prev || !next) return;
  if (total === 0) {
    info.textContent = 'No production records match the current filters.';
    ind.textContent = '';
    prev.disabled = true;
    next.disabled = true;
    return;
  }
  info.textContent = `Showing dates ${first.toLocaleString()}–${last.toLocaleString()} of ${total.toLocaleString()}`;
  const totalPages = Math.max(1, Math.ceil(total / tracePageSize));
  ind.textContent = `Page ${tracePage + 1} of ${totalPages}`;
  prev.disabled = tracePage <= 0;
  next.disabled = tracePage >= totalPages - 1;
}
function resetTraceabilityFilters() {
  document.getElementById('trace-filter-from').value = '';
  document.getElementById('trace-filter-to').value = '';
  document.getElementById('trace-filter-lot').value = '';
  document.getElementById('trace-filter-mfg').value = '';
  document.getElementById('trace-filter-warehouse').value = '';
  document.getElementById('trace-filter-distributor').value = '';
  runTraceabilitySearch();
}
let _traceSeq = 0;
async function runTraceabilitySearch() {
  const qs = new URLSearchParams();
  const from = document.getElementById('trace-filter-from').value;
  const to   = document.getElementById('trace-filter-to').value;
  const lot  = document.getElementById('trace-filter-lot').value.trim();
  const mfg  = document.getElementById('trace-filter-mfg').value;
  const wh   = document.getElementById('trace-filter-warehouse').value;
  const dist = document.getElementById('trace-filter-distributor').value;
  if (from) qs.set('from', from);
  if (to)   qs.set('to', to);
  if (lot)  qs.set('lot', lot);
  if (mfg)  qs.set('mfg_code', mfg);
  if (wh)   qs.set('warehouse', wh);
  if (dist) qs.set('distributor', dist);
  const seq = ++_traceSeq;
  let res;
  try {
    res = await api('/api/traceability/search?' + qs.toString());
  } catch (e) {
    if (seq !== _traceSeq) return;
    document.getElementById('trace-results-container').innerHTML =
      `<div class="empty" style="padding:24px;color:var(--red)">Search failed: ${escHtml(errText(e))}</div>`;
    return;
  }
  if (seq !== _traceSeq) return;   // an older search answered late
  _traceLastResults = res.records || [];
  tracePage = 0;
  renderTraceResults();
}

function _poStatusBadge(status, ship, arrival, eta) {
  if (status === 'canceled') return '<span class="badge badge-red">canceled</span>';
  if (status === 'arrived')  return '<span class="badge badge-green">arrived</span>';
  if (status === 'pending') {
    const trig = arrival || eta;
    const overdue = !!trig && _isPastDay(trig);
    if (overdue) return '<span class="badge badge-red">overdue</span>';
    if (ship)    return '<span class="badge badge-blue">in transit</span>';
    return '<span class="badge badge-yellow">open</span>';
  }
  return '<span class="badge" style="color:var(--muted)">—</span>';
}

function renderTraceResults() {
  const container = document.getElementById('trace-results-container');
  if (!container) return;
  const recs = _traceLastResults || [];
  if (recs.length === 0) {
    container.innerHTML = '<div class="empty" style="padding:24px">No production records match the current filters.</div>';
    _updateTracePager(0, 0, 0);
    return;
  }
  // Group by production_date.
  const byDate = {};
  recs.forEach(r => {
    const d = (r.production_date || '').slice(0, 10) || '__unknown__';
    (byDate[d] = byDate[d] || []).push(r);
  });
  const dateKeys = Object.keys(byDate).sort((a,b) => a < b ? 1 : -1);  // newest first
  const totalDates = dateKeys.length;
  const totalPages = Math.max(1, Math.ceil(totalDates / tracePageSize));
  if (tracePage >= totalPages) tracePage = totalPages - 1;
  if (tracePage < 0) tracePage = 0;
  const sliceStart = tracePage * tracePageSize;
  const sliceEnd = Math.min(sliceStart + tracePageSize, totalDates);
  const pageDates = dateKeys.slice(sliceStart, sliceEnd);
  _updateTracePager(sliceStart + 1, sliceEnd, totalDates);

  container.innerHTML = pageDates.map(d => {
    const records = byDate[d];
    const dayCs = records.reduce((s, r) => s + (r.total_cases || 0), 0);
    const dayLabel = (d === '__unknown__') ? 'Unknown date' : formatDate(d);
    const cards = records.map(r => {
      const ship    = r.ship_date    ? formatDate(r.ship_date)    : '<span style="color:var(--muted)">—</span>';
      const arrival = r.arrival_date ? formatDate(r.arrival_date) : '<span style="color:var(--muted)">—</span>';
      const eta     = r.eta          ? formatDate(r.eta)          : '<span style="color:var(--muted)">—</span>';
      const badge   = _poStatusBadge(r.po_status, r.ship_date, r.arrival_date, r.eta);
      const lineRows = (r.lines || []).map(L => {
        const usage = L.usage_total_cs > 0
          ? `${(L.usage_total_cs).toFixed(0)} cs <span style="color:var(--muted);font-size:11px">(${L.usage_event_count})</span>`
          : '<span style="color:var(--muted)">—</span>';
        const onHand = L.on_hand_now > 0
          ? `${(L.on_hand_now).toFixed(0)} cs`
          : '<span style="color:var(--muted)">—</span>';
        return `<tr>
          <td style="font-family:ui-monospace,monospace;font-size:12px">${escHtml(L.lot_number || '')}</td>
          <td style="font-family:ui-monospace,monospace;font-size:12px;color:var(--muted)">${escHtml((L.lot_number || '').slice(0,4))}</td>
          <td>${escHtml(L.variety || '')}</td>
          <td style="text-align:right;font-weight:600">${(L.cs_count || 0).toFixed(0)} cs</td>
          <td style="text-align:right">${onHand}</td>
          <td style="text-align:right">${usage}</td>
        </tr>`;
      }).join('');
      return `<div style="padding:14px 16px;border-top:1px solid var(--border)">
        <div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:8px">
          <div>
            <span style="font-weight:600">${escHtml(r.warehouse || '—')}</span>
            <span style="color:var(--muted);font-size:12px;margin-left:8px">${distributorBadge(r.distributor || '')} ${escHtml(r.distributor || '')}</span>
            <span style="color:var(--muted);font-size:12px;margin-left:8px">PO <span style="font-family:ui-monospace,monospace">${escHtml(r.po_number || '—')}</span></span>
          </div>
          <div style="font-size:12px;color:var(--muted)">
            Status ${badge}
            &middot; Ship ${ship} &middot; Arrival ${arrival} &middot; ETA ${eta}
          </div>
        </div>
        <table style="margin:0;font-size:12px">
          <thead><tr>
            <th>Lot #</th>
            <th>Mfg code</th>
            <th>Variety</th>
            <th style="text-align:right">Cases produced</th>
            <th style="text-align:right">On hand now</th>
            <th style="text-align:right">Usage cs (events)</th>
          </tr></thead>
          <tbody>${lineRows}</tbody>
        </table>
      </div>`;
    }).join('');
    return `<div style="border-top:2px solid var(--border)">
      <div style="padding:10px 16px;background:var(--surface-alt,#f7f7f9);display:flex;justify-content:space-between;align-items:center">
        <div style="font-weight:600">${dayLabel}</div>
        <div style="font-size:12px;color:var(--muted)">${records.length} record${records.length===1?'':'s'} &middot; ${dayCs.toFixed(0)} cs</div>
      </div>
      ${cards}
    </div>`;
  }).join('');
}


// -------------------------------------------------------------------------
// Report -> Top Consumed (Toast sales)
// -------------------------------------------------------------------------
let toastSalesPeriod = 'week';
let _toastSalesLocationsLoaded = false;
// Always a YYYY-MM-DD - the report now shows exactly the bucket
// containing this date. Seeded to today's date on first declaration so
// the initial page load renders one bucket (the current week/month)
// rather than the most-recent-N-with-data view.
let toastSalesAnchor = _localISODate();
function setToastSalesPeriod(p) {
  toastSalesPeriod = p;
  ['week','month'].forEach(m => {
    const b = document.getElementById('toast-sales-period-' + m);
    if (b) b.classList.toggle('active', m === p);
  });
  loadToastSales();
}
function _toastSalesRef() {
  return toastSalesAnchor ? new Date(toastSalesAnchor + 'T00:00:00') : new Date();
}
function shiftToastSalesOffset(delta) {
  const d = _toastSalesRef();
  if (toastSalesPeriod === 'week') d.setDate(d.getDate() + 7 * delta);
  else d.setMonth(d.getMonth() + delta);
  toastSalesAnchor = _localISODate(d);
  const inp = document.getElementById('toast-sales-date');
  if (inp) inp.value = toastSalesAnchor;
  loadToastSales();
}
function resetToastSalesOffset() {
  // Today = explicitly select today's date so the report shows the
  // bucket containing today (one week or month, not the historical
  // tail). Previously this cleared the anchor and showed multiple
  // buckets.
  toastSalesAnchor = _localISODate();
  const inp = document.getElementById('toast-sales-date');
  if (inp) inp.value = toastSalesAnchor;
  loadToastSales();
}
function onToastSalesDateChange() {
  const v = document.getElementById('toast-sales-date').value;
  if (v) {
    toastSalesAnchor = v;
    loadToastSales();
  }
}
async function ensureToastLocationDropdown() {
  if (_toastSalesLocationsLoaded) return;
  _toastSalesLocationsLoaded = true;
  try {
    const r = await api('/api/sales/locations');
    const sel = document.getElementById('toast-sales-location');
    if (sel && r.locations) {
      const opts = r.locations.map(L => {
        const name  = L.location || L.restaurant_guid;
        const state = L.state || '';
        const label = escHtml(state ? `${name}, ${state}` : name);
        return `<option value="${escHtml(L.restaurant_guid)}">${label}</option>`;
      });
      sel.innerHTML = '<option value="">All locations</option>' + opts.join('');
    }
  } catch (e) { /* fallthrough */ }
  // Pre-fill the date picker with the active anchor so the user can
  // see what period they're looking at.
  const inp = document.getElementById('toast-sales-date');
  if (inp && !inp.value) inp.value = toastSalesAnchor;
}
// Opening the tab (or changing the period) reads the STORE -- the nightly
// pull keeps it current. Only this button asks Toast for the data live.
function refreshToastSales() {
  return withBusy('toast-sales-refresh', () => loadToastSales(true));
}

let _toastSalesSeq = 0;
async function loadToastSales(live) {
  const seq = ++_toastSalesSeq;
  await ensureToastLocationDropdown();
  if (seq !== _toastSalesSeq) return;
  const loc = document.getElementById('toast-sales-location').value;
  const qs = new URLSearchParams();
  qs.set('period', toastSalesPeriod);
  if (loc) qs.set('location', loc);
  if (toastSalesAnchor) qs.set('end_date', toastSalesAnchor);
  if (live) qs.set('live', '1');
  const subtitle = document.getElementById('toast-sales-subtitle');
  const container = document.getElementById('toast-sales-container');
  if (live) {
    // A live pull can take up to ~30s: say so, but keep the current table
    // on screen underneath rather than blanking it.
    if (subtitle) subtitle.textContent = `Pulling ${loc ? 'the selected location' : 'all retail locations'} from Toast now (up to 30 seconds)…`;
  }

  let res;
  try {
    res = await api('/api/report/toast-sales?' + qs.toString());
  } catch (e) {
    if (seq !== _toastSalesSeq) return;
    if (e && e.silent) return;
    if (subtitle) {
      subtitle.innerHTML = `<span style="color:var(--red);font-weight:600">Could not ${live ? 'refresh from Toast' : 'load Toast sales'}: ${escHtml(errText(e))}</span>`
        + (container.querySelector('table') ? ' <span>The table below is what was on screen before.</span>' : '');
    }
    if (!container.querySelector('table')) {
      container.innerHTML =
        `<div class="empty" style="padding:18px;color:var(--red)">Failed: ${escHtml(errText(e))}</div>`;
    }
    return;
  }
  // A slow live pull (up to 30s) or an earlier period must not paint over
  // whatever the user picked after it.
  if (seq !== _toastSalesSeq) return;
  const buckets = (res && res.buckets) || [];
  const fetchMeta = (res && res.fetch) || {};
  const store = (res && res.store) || {};
  if (!buckets.length) {
    container.innerHTML = '<div class="empty" style="padding:18px">No Toast sales stored yet. The nightly pull fills this in; press &ldquo;Refresh from Toast&rdquo; to pull this period now.</div>';
    return;
  }
  // Say plainly how current the numbers are, and whether a refresh worked.
  if (subtitle && toastSalesAnchor) {
    let tag = '', bad = false;
    if (fetchMeta.fetch_error === 'toast_not_configured') {
      tag = 'Live refresh is not set up on the server (Toast credentials missing) — showing stored data.';
      bad = true;
    } else if (fetchMeta.fetch_error) {
      // e.g. "12 of 119 location-days failed" -- NOT "no new orders".
      tag = `Refresh from Toast did not fully work: ${fetchMeta.fetch_error}. Numbers below may be incomplete — try again in a minute.`;
      bad = true;
    } else if (fetchMeta.live && fetchMeta.rows_fetched > 0) {
      tag = `Refreshed from Toast just now (${fetchMeta.rows_fetched} rows).`;
    } else if (fetchMeta.live && fetchMeta.requested > 0) {
      tag = 'Refreshed from Toast just now — nothing new.';
    } else if (fetchMeta.live) {
      tag = 'Already up to date with Toast.';
    }
    let asOf = '';
    if (store.newest_fetched_at) {
      asOf = `Stored data last pulled from Toast ${agoWords(store.newest_fetched_at)}`
        + (store.oldest_fetched_at && store.oldest_fetched_at !== store.newest_fetched_at
            ? `; oldest day in this period pulled ${agoWords(store.oldest_fetched_at)}` : '') + '.';
    } else if (!fetchMeta.live) {
      asOf = 'Showing stored data.';
    }
    const missing = Number(store.location_days_not_pulled) || 0;
    const missTxt = missing
      ? ` ${missing} of ${store.location_days} location-days in this period have not been pulled yet.` : '';
    subtitle.innerHTML =
      `Top-selling items by retail $ from Toast POS, by ${escHtml(toastSalesPeriod)}. `
      + (tag ? `<span style="${bad ? 'color:var(--red);font-weight:600' : 'color:var(--green);font-weight:600'}">${escHtml(tag)}</span> ` : '')
      + `<span>${escHtml(asOf)}</span>`
      + (missTxt ? `<span style="color:#B07F0E;font-weight:600">${escHtml(missTxt)}</span>` : '');
  }
  container.innerHTML = buckets.map(b => {
    const headerLabel = b.label || b.key;
    const items = b.items || [];
    const itemsHtml = items.map((it, idx) => `<tr>
      <td style="color:var(--muted);width:28px;text-align:right">${idx + 1}.</td>
      <td>${escHtml(it.item)}${it.menu_group ? ` <span style="color:var(--muted);font-size:11px">[${escHtml(it.menu_group)}]</span>` : ''}</td>
      <td style="text-align:right;font-weight:600">$${it.gross.toFixed(2)}</td>
      <td style="text-align:right;color:var(--muted)">${it.qty.toLocaleString()}</td>
      <td style="text-align:right;font-weight:600">${it.mix_pct.toFixed(1)}%</td>
    </tr>`).join('');
    const emptyHelp = fetchMeta.fetch_error
      ? `The refresh from Toast failed (${escHtml(fetchMeta.fetch_error)}), and nothing is stored for this ${toastSalesPeriod}.`
      : `Nothing is stored for this ${toastSalesPeriod}${loc ? ' at this location' : ''}. Either there were no orders, or it has not been pulled yet — press “Refresh from Toast”.`;
    const body = items.length
      ? `<table style="margin:0;font-size:12px">
        <thead><tr>
          <th></th><th>Item</th>
          <th style="text-align:right">Gross $</th>
          <th style="text-align:right">Qty</th>
          <th style="text-align:right">Mix %</th>
        </tr></thead>
        <tbody>${itemsHtml}</tbody>
      </table>`
      : `<div class="empty" style="padding:12px;color:var(--muted);font-size:12px">${emptyHelp}</div>`;
    return `<div style="border-top:1px solid var(--border);padding:10px 0">
      <div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:6px">
        <div style="font-weight:600">${escHtml(headerLabel)}</div>
        <div style="color:var(--muted);font-size:12px">$${(b.total_gross || 0).toFixed(2)} gross &middot; ${b.item_count} items</div>
      </div>
      ${body}
    </div>`;
  }).join('');
}

// -------------------------------------------------------------------------
// Production Planning tab -- renders /api/planning/guide (Phase 4 output).
// -------------------------------------------------------------------------
function openPlanner() {
  const nav = document.getElementById('nav-planner');
  if (nav) nav.click();
}

function loadProductionGuide() {
  return loadPage('planner', _loadProductionGuide);
}

// "count 3 days old · usage 12 days old" badge for one DC (Suggested Orders,
// Buffer Watch). Red when either is past its limit -- an order suggestion
// built on a month-old usage figure used to look exactly like a fresh one.
function dataAgeBadge(w) {
  if (!w || (w.count_age_days === undefined && w.usage_age_days === undefined)) return '';
  const part = (label, days) => (days === null || days === undefined)
    ? `no ${label} on file` : `${label} ${days} day${days === 1 ? '' : 's'} old`;
  const usage = part('usage', w.usage_age_days)
    + (w.usage_age_basis === 'count' ? ' (by count date)' : '');
  const txt = `${part('count', w.count_age_days)} · ${usage}`;
  const tip = w.data_stale
    ? 'Check this warehouse\'s latest inventory/usage report before ordering: ' + (w.data_stale_reasons || []).join('; ')
    : 'How old the count and the usage figure behind this suggestion are';
  return `<span class="badge ${w.data_stale ? 'badge-red' : 'badge-gray'}" style="font-size:10px" title="${escHtml(tip)}">${escHtml(txt)}</span>`;
}

async function _loadProductionGuide(soft) {
  // The order plan and the sheet-freshness banner load alongside the guide;
  // neither blocks it.
  const planP = loadOrderPlan().catch(soft('the order plan', null));
  const healthP = api('/api/production/health').catch(() => null);
  const sum = document.getElementById('planner-summary');
  const body = document.getElementById('planner-body');
  if (!sum || !body) return;
  if (!sum.innerHTML.trim()) sum.innerHTML = '<div style="color:var(--muted)">Loading the weekly guide…</div>';
  // Throws on failure: loadPage shows the red bar and whatever guide was on
  // screen stays there.
  const g = await api('/api/planning/guide');
  renderProductionHealth('planner', await healthP);
  await planP;
  const s = g.summary || {}, cap = g.capacity || {}, ba = g.buildahead || {};
  const chip = (l, v, c) => `<span class="badge ${c || 'badge-gray'}" style="font-size:12px;margin-right:6px">${escHtml(l)}: ${escHtml(String(v))}</span>`;
  sum.innerHTML = `<div class="card" style="padding:14px 18px">
    <div style="margin-bottom:8px">
      ${chip('Bake now', (s.produce_now_cs || 0) + ' cs / ' + (s.produce_now_pos || 0) + ' POs', (s.produce_now_cs ? 'badge-red' : 'badge-green'))}
      ${s.late_pos ? chip('Late', s.late_pos + ' PO' + (s.late_pos === 1 ? '' : 's') + ' past ship date', 'badge-red') : ''}
      ${chip('Top-4', (s.produce_now_top4_cs || 0) + ' cs', 'badge-yellow')}
      ${chip('Buffer watch', s.buffer_watch || 0, (s.buffer_watch ? 'badge-yellow' : 'badge-green'))}
    </div>
    <div style="font-size:13px">Capacity: <strong>${cap.committed_cs || 0}</strong> cs (${cap.committed_pallets || 0} pallets) to bake / ${cap.weekly_capacity_cs || cap.weekly_max_cs || 0} cs a week at ${cap.capacity_pallets_per_day || 6} pallets/day (${cap.utilization_pct === undefined ? (cap.utilization_pct_of_dependable || 0) : (cap.utilization_pct || 0)}% of one week) &mdash; ${escHtml(cap.note || '')}</div>
    <div style="font-size:13px;margin-top:4px">Build-ahead spare: <strong>${ba.spare_capacity_pallets_max || 0}</strong> pallets (within ${ba.freezer_pallet_cap || '—'}-pallet freezer).</div>
    ${g.toast_note ? `<div style="font-size:13px;margin-top:6px;color:var(--accent)">&#128200; ${escHtml(g.toast_note)}</div>` : ''}
  </div>`;
  const q = g.production_queue || [];
  const qTbl = q.length ? `<div class="card" style="margin-bottom:16px">
    <div style="padding:10px 16px;border-bottom:1px solid var(--border)"><span class="badge badge-red" style="font-size:10px">PRODUCTION QUEUE</span> <strong>${q.length}</strong> open PO(s) to bake &middot; ${g.summary.produce_now_cs || 0} cs</div>
    <table class="table"><thead><tr><th>PO</th><th>Dist</th><th>Warehouse</th><th style="text-align:right">Cases</th><th>Produce by</th><th>Status</th></tr></thead><tbody>${
      q.map(r => `<tr>
        <td style="font-family:ui-monospace,monospace;font-size:12px">${escHtml(r.po_number)}${r.has_top4 ? ' <span class="badge badge-yellow" style="font-size:10px">top-4</span>' : ''}</td>
        <td>${distributorBadge(r.distributor)}</td>
        <td>${escHtml(r.warehouse)}${r.transfer_group ? ' <span class="badge badge-cheney" style="font-size:10px">pool</span>' : ''}</td>
        <td style="text-align:right;font-weight:600">${Number(r.total_cs || 0).toFixed(0)}</td>
        <td style="white-space:nowrap">${r.produce_by ? escHtml(r.produce_by) : '<span style="color:var(--accent)">ASAP</span>'}${r.late ? ` <span class="badge badge-red" style="font-size:10px" title="Its ship date has passed and the production sheets do not show it fully baked, nor does freight/Lineage show it picked up">LATE ${r.late_days} day${r.late_days === 1 ? '' : 's'}</span>` : ''}</td>
        <td><span class="badge badge-gray" style="font-size:10px">${escHtml(r.late ? 'not shipped' : r.status)}</span>${r.baked_cs ? ` <span style="color:var(--muted);font-size:11px">${Number(r.baked_cs).toFixed(0)} of ${Number(r.ordered_cs).toFixed(0)} baked</span>` : ''}</td>
      </tr>`).join('')
    }</tbody></table></div>` : '<div style="color:var(--muted);padding:8px">No open POs to bake &mdash; production queue is clear.</div>';
  const bake = g.bake_by_variety || [];
  const bakeTbl = bake.length ? `<div class="card" style="margin-bottom:16px">
    <div style="padding:10px 16px;border-bottom:1px solid var(--border)"><strong>Bake this cycle &mdash; by variety</strong></div>
    <table class="table"><thead><tr><th>Variety</th><th style="text-align:right">Cases</th><th style="text-align:right">Pallets</th></tr></thead><tbody>${
      bake.map(b => `<tr><td>${escHtml(b.variety)}${b.top4 ? ' <span class="badge badge-yellow" style="font-size:10px">top-4</span>' : ''}</td><td style="text-align:right;font-weight:600">${b.cs}</td><td style="text-align:right">${b.pallets}</td></tr>`).join('')
    }</tbody></table></div>` : '';
  const bw = g.buffer_watch || [];
  const bwTbl = bw.length ? `<div class="card" style="margin-bottom:16px">
    <div style="padding:10px 16px;border-bottom:1px solid var(--border)"><span class="badge badge-yellow" style="font-size:10px">BUFFER WATCH</span> <strong>${bw.length}</strong> running down with nothing (or not enough) on order to cover it</div>
    <table class="table"><thead><tr><th>Dist</th><th>Unit</th><th>Variety</th><th style="text-align:right">On-hand</th><th style="text-align:right">Cover</th><th>Why</th></tr></thead><tbody>${
      bw.map(r => `<tr${r.confidence === 'low' ? ' class="dim-stale"' : ''}><td>${distributorBadge(r.distributor)}</td><td>${escHtml(r.unit)}${r.is_pool ? ' <span class="badge badge-cheney" style="font-size:10px">pool</span>' : ''}</td><td>${escHtml(r.variety)}${r.top4 ? ' <span class="badge badge-yellow" style="font-size:10px">top-4</span>' : ''}</td><td style="text-align:right">${r.on_hand}</td><td style="text-align:right">${r.cover_days}d</td><td style="font-size:12px">${r.open_po_cs ? escHtml(`Open PO of ${r.open_po_cs} cs won't cover it by ${formatDate(r.cover_floor_date)}`) : 'No open PO'}${r.confidence === 'low' ? ' <span class="badge badge-red" style="font-size:10px" title="The usage figure for this warehouse is more than 14 days old">old usage — check data first</span>' : ''}</td></tr>`).join('')
    }</tbody></table></div>` : '';
  body.innerHTML = qTbl + bakeTbl + bwTbl;
}


// -------------------------------------------------------------------------
// Activity Log + Pending POs <-> Inventory flow check
// (/api/activity, /api/activity/flow-check -- blueprints/activity.py)
// -------------------------------------------------------------------------
var activityData = null;
var activityPage = 0;
var activityExpanded = new Set();
var activityLastCategory = '';
const ACT_PAGE_SIZE = 50;
const ACT_CATEGORIES = {
  count:      { label: 'Count',        cls: 'badge-cheney' },
  po:         { label: 'PO booking',   cls: 'badge-yellow' },
  arrival:    { label: 'Arrival',      cls: 'badge-green'  },
  action:     { label: 'Edit / run',   cls: 'badge-violet' },
  usage:      { label: 'Usage rate',   cls: 'badge-gray'   },
  correction: { label: 'Correction',   cls: 'badge-red'    },
  burn:       { label: 'Daily burn',   cls: 'badge-gray'   },
};
const FLOW_KIND_TEXT = {
  open_but_in_on_hand: 'Open on Pending POs, but already in on-hand',
  qty_mismatch: 'Case counts disagree',
  arrived_but_on_order: 'Arrived on Pending POs, still on order in Inventory',
  arrived_future_date: 'In on-hand with an arrival date still ahead',
  on_order_not_on_pending_tab: 'On order in Inventory, missing from Pending POs',
  on_order_without_po: 'On order with no PO number',
};

// Server stamps are naive server-local time; show them in the viewer's time.
function _actDate(ts, offsetMin) {
  const m = String(ts || '').match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?/);
  if (!m) return null;
  const utc = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0)) - (Number(offsetMin) || 0) * 60000;
  return new Date(utc);
}

function _actWhen(ts, offsetMin) {
  const d = _actDate(ts, offsetMin);
  if (!d) return escHtml(ts || '');
  const mon = d.toLocaleString(undefined, { month: 'short' });
  const t = d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  return `<span style="white-space:nowrap">${mon} ${d.getDate()}</span> <span style="color:var(--muted);white-space:nowrap">${t}</span>`;
}

function _actNum(v) {
  const n = Number(v) || 0;
  return (Math.abs(n - Math.round(n)) < 0.05) ? n.toFixed(0) : n.toFixed(1);
}

async function refreshFlowAlerts() {
  let flow = null;
  try { flow = await api('/api/activity/flow-check'); } catch (e) { return; }
  const n = (flow && flow.issue_count) || 0;
  const flag = document.getElementById('nav-activity-flag');
  if (flag) { flag.style.display = n ? '' : 'none'; flag.textContent = n; }
  const html = n ? `<strong>Pending POs and Inventory disagree on ${n} item${n === 1 ? '' : 's'}.</strong> ` +
    (flow.issues || []).slice(0, 3).map(i =>
      `PO <span class="po-link" onclick="openActivityForPo('${escAttr(i.po_number || '')}')">${escHtml(i.po_number || '?')}</span> (${escHtml(i.warehouse || '')}): ${escHtml(FLOW_KIND_TEXT[i.kind] || i.kind)}`).join(' &middot; ') +
    ` &mdash; <a href="#" onclick="openActivityForPo('');return false">open the Activity Log</a>` : '';
  ['inv-flow-alert', 'pending-flow-alert'].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    el.style.display = n ? '' : 'none';
    el.innerHTML = html;
  });
}

function openActivityForPo(po) {
  const poEl = document.getElementById('act-po');
  if (poEl) poEl.value = po || '';
  const nav = document.getElementById('nav-activity');
  if (nav) nav.click();
}

function renderFlowCheck(flow) {
  const body = document.getElementById('flow-body');
  const sum = document.getElementById('flow-summary');
  if (!body) return;
  if (!flow || flow.ok === undefined) {
    body.innerHTML = '<div style="color:var(--muted)">Flow check unavailable.</div>';
    if (sum) sum.textContent = '';
    return;
  }
  const whs = flow.warehouses || [];
  const bad = whs.filter(w => !w.ok).length;
  if (sum) sum.innerHTML = flow.ok
    ? `<span class="badge badge-green">All ${whs.length} warehouses in sync</span>`
    : `<span class="badge badge-red">${flow.issue_count} issue${flow.issue_count === 1 ? '' : 's'} &middot; ${bad} warehouse${bad === 1 ? '' : 's'}</span>`;
  const issues = (flow.issues || []).map(i => `<div class="flow-issue">
      <strong>${escHtml(FLOW_KIND_TEXT[i.kind] || i.kind)}</strong> &mdash;
      ${i.po_number ? `PO <span class="po-link" onclick="filterActivityPo('${escAttr(i.po_number)}')">${escHtml(i.po_number)}</span> &middot; ` : ''}${escHtml(i.warehouse || '')}
      <div style="color:var(--muted);margin-top:2px">${escHtml(i.detail || '')}</div></div>`).join('');
  const notes = (flow.notes || []).map(i => `<div class="flow-note">
      PO <span class="po-link" onclick="filterActivityPo('${escAttr(i.po_number || '')}')">${escHtml(i.po_number || '')}</span> &middot; ${escHtml(i.warehouse || '')}
      <div style="color:var(--muted);margin-top:2px">${escHtml(i.detail || '')}</div></div>`).join('');
  const grid = whs.map(w => `<div class="flow-wh${w.ok ? '' : ' bad'}">
      <div style="display:flex;justify-content:space-between;gap:6px"><strong>${escHtml(w.warehouse)}</strong><span>${w.ok ? '<span style="color:var(--green)">&#10003;</span>' : '<span style="color:var(--red)">&#10007;</span>'}</span></div>
      <div style="color:var(--muted)">${escHtml(w.distributor || '')}</div>
      <div>${w.open_pos} open PO${w.open_pos === 1 ? '' : 's'} &middot; ${_actNum(w.pending_pos_cs)} cs on Pending POs</div>
      <div${w.ok ? '' : ' style="color:var(--red);font-weight:600"'}>${_actNum(w.inventory_on_order_cs)} cs on order in Inventory</div>
    </div>`).join('');
  const cw = (flow.chefs_warehouse || []);
  const cwLine = cw.length ? `<div style="margin-top:10px;font-size:12px;color:var(--muted)">Chefs Warehouse (Pending POs only &mdash; no inventory feed): ` +
    cw.map(c => `${escHtml(c.warehouse)} (${escHtml(c.dc_code || '')}) ${c.open_pos} PO${c.open_pos === 1 ? '' : 's'} / ${_actNum(c.open_cs)} cs`).join(' &middot; ') + '</div>' : '';
  body.innerHTML = issues + notes + `<div class="flow-grid" style="margin-top:${issues || notes ? '10px' : '0'}">${grid}</div>` + cwLine;
}

function filterActivityPo(po) {
  const el = document.getElementById('act-po');
  if (el) el.value = po || '';
  activityPage = 0;
  renderActivity();
}

function onActivityCategoryChange() {
  const cat = document.getElementById('act-category').value;
  // The daily burn is only fetched when asked for (it is ~13 rows/warehouse/day).
  if ((cat === 'burn') !== (activityLastCategory === 'burn')) { loadActivity(); return; }
  activityLastCategory = cat;
  activityPage = 0;
  renderActivity();
}

async function loadActivity() {
  const info = document.getElementById('act-info');
  if (info) info.textContent = 'Loading\u2026';
  const days = document.getElementById('act-days').value || '7';
  const cat = document.getElementById('act-category').value || '';
  activityLastCategory = cat;
  const qs = new URLSearchParams({ days, limit: '3000' });
  if (cat === 'burn') qs.set('include_burn', '1');
  let data = null, flow = null;
  try {
    [data, flow] = await Promise.all([
      api('/api/activity?' + qs.toString()),
      api('/api/activity/flow-check').catch(() => null),
    ]);
  } catch (e) {
    if (info) info.textContent = 'Could not load the activity log: ' + errText(e);
    return;
  }
  activityData = data || { events: [] };
  activityPage = 0;
  renderFlowCheck(flow);
  const sel = document.getElementById('act-warehouse');
  if (sel) {
    const cur = sel.value;
    const whs = new Set();
    (activityData.events || []).forEach(e => { if (e.warehouse) whs.add(e.warehouse); });
    ((flow && flow.warehouses) || []).forEach(w => whs.add(w.warehouse));
    ((flow && flow.chefs_warehouse) || []).forEach(w => whs.add(w.warehouse));
    sel.innerHTML = '<option value="">All warehouses</option>' +
      Array.from(whs).sort().map(w => `<option${w === cur ? ' selected' : ''}>${escHtml(w)}</option>`).join('');
  }
  renderActivity();
}

function _activityFiltered() {
  const evs = (activityData && activityData.events) || [];
  const wh = (document.getElementById('act-warehouse') || {}).value || '';
  const cat = (document.getElementById('act-category') || {}).value || '';
  const po = _normPoKey((document.getElementById('act-po') || {}).value || '');
  const q = ((document.getElementById('act-q') || {}).value || '').trim().toLowerCase();
  return evs.filter(e => {
    if (wh && e.warehouse !== wh) return false;
    if (cat && e.category !== cat) return false;
    if (po && _normPoKey(e.po_number || '').indexOf(po) === -1) return false;
    if (q) {
      const hay = [e.label, e.warehouse, e.po_number, e.detail, e.actor, e.distributor,
                   (e.items || []).map(i => i.name).join(' ')].join(' ').toLowerCase();
      if (hay.indexOf(q) === -1) return false;
    }
    return true;
  });
}

function onActivityPage(dir) {
  activityPage = Math.max(0, activityPage + dir);
  renderActivity();
}

function toggleActivityRow(key) {
  if (activityExpanded.has(key)) activityExpanded.delete(key); else activityExpanded.add(key);
  renderActivity();
}

function _actItemsHtml(e) {
  const items = (e.items || []).slice().sort((a, b) => (a.name || '').localeCompare(b.name || ''));
  return `<div class="act-items">` + items.map(i => {
    let v = '';
    if (i.from !== undefined && i.to !== undefined && e.category !== 'arrival') {
      v = `${_actNum(i.from)} \u2192 ${_actNum(i.to)}`;
    } else if (i.absorbed !== undefined) {
      v = `${_actNum(i.absorbed)} cs (already counted)`;
    } else if (i.on_order !== undefined) {
      v = `on order ${Number(i.on_order) > 0 ? '+' : ''}${_actNum(i.on_order)} cs`;
    } else {
      v = `${Number(i.delta) > 0 ? '+' : ''}${_actNum(i.delta)} cs`;
    }
    return `<div>${escHtml((i.name || '').replace(/ Bagel 4oz/i, '').replace(/\s*\[.*\]$/, ''))}: <span style="color:var(--text)">${escHtml(v)}</span></div>`;
  }).join('') + `</div>`;
}

function renderActivity() {
  const body = document.getElementById('act-body');
  if (!body) return;
  const rows = _activityFiltered();
  const pages = Math.max(1, Math.ceil(rows.length / ACT_PAGE_SIZE));
  if (activityPage >= pages) activityPage = pages - 1;
  const start = activityPage * ACT_PAGE_SIZE;
  const slice = rows.slice(start, start + ACT_PAGE_SIZE);
  const off = activityData ? activityData.tz_offset_min : 0;
  const info = document.getElementById('act-info');
  if (info) {
    const total = (activityData && activityData.events || []).length;
    info.textContent = rows.length
      ? `Showing ${start + 1}\u2013${start + slice.length} of ${rows.length} event${rows.length === 1 ? '' : 's'}` + (rows.length !== total ? ` (filtered from ${total})` : '')
      : 'No activity matches these filters.';
  }
  const pg = document.getElementById('act-page');
  if (pg) pg.textContent = `Page ${activityPage + 1} / ${pages}`;
  const prev = document.getElementById('act-prev'), next = document.getElementById('act-next');
  if (prev) prev.disabled = activityPage <= 0;
  if (next) next.disabled = activityPage >= pages - 1;

  body.innerHTML = slice.map((e, idx) => {
    const key = `${e.ts}|${e.label}|${e.warehouse}|${e.po_number}|${e.source}`;
    const open = activityExpanded.has(key);
    const cat = ACT_CATEGORIES[e.category] || { label: e.category, cls: 'badge-gray' };
    const d = Number(e.delta_cs) || 0;
    let delta = d ? `<span class="${d > 0 ? 'act-pos' : 'act-neg'}">${d > 0 ? '+' : '\u2212'}${_actNum(Math.abs(d))} cs</span>` : '<span style="color:var(--muted)">\u2014</span>';
    if (e.on_order_cs) delta += `<div style="font-size:11px;color:var(--muted)">on order ${e.on_order_cs > 0 ? '+' : ''}${_actNum(e.on_order_cs)} cs</div>`;
    if (e.absorbed_cs) delta += `<div style="font-size:11px;color:var(--muted)">${_actNum(e.absorbed_cs)} cs already counted</div>`;
    const n = e.item_count || 0;
    const more = n ? ` <span style="color:var(--muted);font-size:11px">${open ? '\u25be' : '\u25b8'} ${n} SKU${n === 1 ? '' : 's'}</span>` : '';
    const label = e.failed ? `<span style="color:var(--red)">${escHtml(e.label)}</span>` : escHtml(e.label);
    const detail = e.detail ? `<div style="color:var(--muted);font-size:11.5px;margin-top:2px">${escHtml(e.detail)}</div>` : '';
    const po = e.po_number ? `<span class="po-link" onclick="event.stopPropagation();filterActivityPo('${escAttr(e.po_number)}')">${escHtml(e.po_number)}</span>` : '';
    const row = `<tr class="act-row" onclick="toggleActivityRow('${escAttr(key)}')">
        <td>${_actWhen(e.ts, off)}</td>
        <td><span class="badge ${cat.cls}" style="font-size:10px">${escHtml(cat.label)}</span></td>
        <td>${escHtml(e.warehouse || '')}${e.distributor ? `<div style="font-size:11px;color:var(--muted)">${escHtml(e.distributor)}</div>` : ''}</td>
        <td>${po}</td>
        <td><strong style="font-weight:600">${label}</strong>${more}${detail}</td>
        <td style="text-align:right">${delta}</td>
        <td style="font-size:12px">${escHtml(e.actor || '')}</td>
      </tr>`;
    return row + (open && n ? `<tr class="act-detail"><td colspan="7">${_actItemsHtml(e)}</td></tr>` : '');
  }).join('') || '<tr><td colspan="7" style="color:var(--muted);text-align:center;padding:24px">Nothing here yet.</td></tr>';
}


// -------------------------------------------------------------------------
// Theoretical vs actual (Count Check) + Suggested Orders
// (/api/insights -- integrations/stock_insights.py)
// -------------------------------------------------------------------------
function _insItemCheck(item) {
  const ins = window._insights;
  if (!ins || !ins.count_checks) return null;
  return (ins.count_checks.items || {})[String(item.name || '').toLowerCase()] || null;
}

function _insMd(iso) {
  if (!iso) return '';
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso).trim());
  const d = m ? new Date(+m[1], +m[2] - 1, +m[3]) : new Date(iso);
  if (isNaN(d.getTime())) return String(iso).slice(5, 10);
  return `${d.getMonth() + 1}/${d.getDate()}`;
}

function _insNum(v, dp) {
  const n = Number(v) || 0;
  return (dp === undefined) ? ((Math.abs(n - Math.round(n)) < 0.05) ? n.toFixed(0) : n.toFixed(1)) : n.toFixed(dp);
}

function _ccBadge(c, short) {
  if (!c || !c.flag) return '';
  const v = Number(c.variance) || 0;
  const cls = v > 0 ? 'cc-up' : 'cc-down';
  return `<span class="cc-badge ${cls}">${v > 0 ? '+' : '−'}${_insNum(Math.abs(v))}${short ? '' : ' vs proj.'}</span>`;
}

function renderCountedCell(i) {
  const counted = i.last_count_qty;
  if (counted === null || counted === undefined || !i.last_count_at) {
    return '<span style="color:var(--muted)" title="No count on file for this SKU">&mdash;</span>';
  }
  const c = _insItemCheck(i);
  let tip = `Counted ${_insNum(counted)} cs on ${_insMd(i.last_count_at)} (distributor report).`;
  if (c) {
    const v = Number(c.variance) || 0;
    tip += `\nProjected for that date: ${_insNum(c.projected)} cs → ${v >= 0 ? '+' : '−'}${_insNum(Math.abs(v))} cs`;
    if (c.variance_weeks !== null && c.variance_weeks !== undefined) tip += ` (${Math.abs(c.variance_weeks).toFixed(1)} wk of usage)`;
    tip += '.';
    if (c.usage_4w !== undefined && c.usage_4w !== null) tip += `\nCounts show ~${_insNum(c.usage_4w)} cs/wk used over the last ~${Math.round((c.usage_4w_days || 0) / 7)} wk, vs ${_insNum(c.weekly_usage)} cs/wk forecast.`;
    if (c.unexplained_rise) tip += `\nStock rose ${_insNum(c.unexplained_rise)} cs since the previous count with no delivery on record.`;
  }
  return `<span title="${escHtml(tip)}" style="cursor:help">${_insNum(counted, 0)}</span>`
    + ` <span style="color:var(--muted);font-size:11px">${_insMd(i.last_count_at)}</span>`
    + _ccBadge(c, true);
}

function renderWarehouseInsightChips(warehouse) {
  const ins = window._insights;
  if (!ins) return '';
  let h = '';
  const cw = ((ins.count_checks || {}).warehouses || []).find(w => w.warehouse === warehouse);
  if (cw && cw.flag) {
    const v = Number(cw.net_variance) || 0;
    const tip = (cw.hints || []).join('\n\n');
    h += ` <span class="wh-fresh ${v >= 0 ? '' : 'wh-fresh-red'}" style="${v >= 0 ? 'background:rgba(240,179,35,.16);color:#8a6400;' : ''}cursor:help" title="${escHtml(tip)}" onclick="document.getElementById('countcheck-card').scrollIntoView({behavior:'smooth'})">Count ${_insMd(cw.count_at)}: ${v >= 0 ? '+' : '−'}${_insNum(Math.abs(v))} cs vs projected</span>`;
  }
  const rw = ((ins.orders || {}).warehouses || []).find(w => w.warehouse === warehouse);
  if (rw && (rw.short_count || rw.order_now)) {
    const label = rw.short_count
      ? `${rw.short_count} SKU${rw.short_count === 1 ? '' : 's'} run short`
      : (rw.check_data_first ? 'Check data first' : `Order ${rw.order_now.pallets} pallets`);
    h += ` <span class="wh-fresh ${rw.short_count ? 'wh-fresh-red' : ''}" style="${rw.short_count ? '' : 'background:rgba(5,23,71,.08);color:var(--accent);'}cursor:pointer" title="See Suggested Orders on the Production Planner" onclick="openPlanner()">&#128230; ${escHtml(label)}</span>`;
  }
  return h;
}

function renderCountCheckCard(ins) {
  const card = document.getElementById('countcheck-card');
  const body = document.getElementById('countcheck-body');
  const countEl = document.getElementById('countcheck-count');
  if (!card || !body) return;
  const whs = ((ins && ins.count_checks) || {}).warehouses || [];
  if (!whs.length) { card.style.display = 'none'; body.innerHTML = ''; return; }
  card.style.display = '';
  const flagged = whs.filter(w => w.flag).length;
  if (countEl) countEl.textContent = flagged
    ? `· ${flagged} warehouse${flagged === 1 ? '' : 's'} counted well off the projection`
    : '· every latest count landed close to the projection';
  const p = (ins.count_checks || {}).params || {};
  body.innerHTML = `<div class="ins-note info" style="margin:8px 12px">At each new count we compare what the distributor counted with what we projected for that day (previous count + deliveries − daily usage burn). Flagged when the gap is at least ${p.min_cs || 10} cs and ${p.min_weeks || 0.5} week of that SKU's usage.</div>` +
  whs.map((w, idx) => {
    const boxId = 'cc-wh-' + idx;
    const v = Number(w.net_variance) || 0;
    const hints = (w.hints || []).map(h => `<div class="ins-note">${escHtml(h)}</div>`).join('');
    return `
      <div style="border-top:1px solid var(--border)">
        <div onclick="toggleAlertWh('${boxId}', this)" style="cursor:pointer;display:flex;align-items:center;gap:10px;padding:12px 16px;user-select:none;flex-wrap:wrap">
          <span class="chev" style="display:inline-block;width:12px;color:var(--muted)">&#9656;</span>
          <span style="font-family:var(--font-display);font-weight:700;font-size:18px;color:var(--accent)">${escHtml(w.warehouse)}</span>
          <span style="color:var(--muted);font-size:12px">count ${_insMd(w.count_at)}</span>
          <span class="badge ${w.flag ? (v >= 0 ? 'badge-yellow' : 'badge-red') : 'badge-green'}">${v >= 0 ? '+' : '−'}${Math.round(Math.abs(v))} cs vs projected</span>
          ${w.flag ? `<span style="color:var(--muted);font-size:12px">${w.flagged} of ${w.skus} SKUs flagged</span>` : ''}
          ${w.usage_4w_skus ? `<span style="color:var(--muted);font-size:12px">· counts show ~${Math.round(w.usage_4w)} cs/wk used vs ${Math.round(w.weekly_usage)} forecast (last ~6 wks)</span>` : ''}
        </div>
        <div id="${boxId}" style="display:none;padding:0 16px 12px">
          ${hints}
          <div style="overflow-x:auto"><table class="ins-table">
            <thead><tr>
              <th>Variety</th><th style="text-align:right">Projected</th><th style="text-align:right">Counted</th>
              <th style="text-align:right">Gap</th><th style="text-align:right">Gap (wks)</th>
              <th style="text-align:right">Forecast /wk</th><th style="text-align:right">Last week (counts)</th><th style="text-align:right">~6 wks (counts)</th>
            </tr></thead>
            <tbody>${(w.lines || []).map(l => {
              const g = Number(l.variance) || 0;
              return `<tr${l.flag ? ' style="background:rgba(240,179,35,.08)"' : ''}>
                <td style="font-weight:600">${escHtml(l.variety)}</td>
                <td style="text-align:right">${_insNum(l.projected)}</td>
                <td style="text-align:right;font-weight:600">${_insNum(l.counted)}</td>
                <td style="text-align:right;${l.flag ? 'font-weight:700;' : ''}${g > 0 ? 'color:#8a6400' : (g < 0 ? 'color:var(--red)' : '')}">${g >= 0 ? '+' : '−'}${_insNum(Math.abs(g))}</td>
                <td style="text-align:right">${l.variance_weeks === null || l.variance_weeks === undefined ? '&mdash;' : (l.variance_weeks >= 0 ? '+' : '−') + Math.abs(l.variance_weeks).toFixed(1)}</td>
                <td style="text-align:right">${_insNum(l.weekly_usage)}</td>
                <td style="text-align:right">${l.unexplained_rise ? `<span style="color:var(--red)" title="Stock rose with no delivery on record">rose +${_insNum(l.unexplained_rise)}</span>` : (l.week === null || l.week === undefined ? '&mdash;' : _insNum(l.week))}</td>
                <td style="text-align:right">${l.usage_4w === null || l.usage_4w === undefined ? '&mdash;' : _insNum(l.usage_4w)}</td>
              </tr>`;
            }).join('')}</tbody>
          </table></div>
        </div>
      </div>`;
  }).join('');
}

// -------------------------------------------------------------------------
// Production Planner: order plan, load, bake schedule, reps vs counts
// (/api/planning/plan -- integrations/order_plan.py, usage_compare.py)
// -------------------------------------------------------------------------
var _planData = null;

function _pal(cs) { return (Number(cs) || 0) / 56; }
function _palTxt(cs) { const p = _pal(cs); return (Math.abs(p - Math.round(p)) < 0.05 ? p.toFixed(0) : p.toFixed(1)); }
function _wkLabel(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso || '');
  if (!m) return iso || '';
  const d = new Date(+m[1], +m[2] - 1, +m[3]);
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}
function _dayLabel(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso || '');
  if (!m) return iso || '';
  const d = new Date(+m[1], +m[2] - 1, +m[3]);
  return d.toLocaleDateString(undefined, { weekday: 'short', month: 'numeric', day: 'numeric' });
}
function _pct(v) { return (v === null || v === undefined) ? '&mdash;' : `${v > 0 ? '+' : ''}${v}%`; }

let _orderPlanSeq = 0;
async function loadOrderPlan() {
  const seq = ++_orderPlanSeq;
  const basisEl = document.getElementById('plan-basis');
  const basis = (basisEl && basisEl.value) || 'reps';
  ['plan-load', 'plan-schedule', 'plan-orders', 'plan-compare'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.innerHTML = '<div style="color:var(--muted);padding:6px 0">Loading&hellip;</div>';
  });
  let r;
  try { r = await api('/api/planning/plan?basis=' + encodeURIComponent(basis)); }
  catch (e) {
    if (seq !== _orderPlanSeq) return;   // a newer basis is loading
    if (e && e.silent) throw e;
    // Put the last good plan back (if there is one) and say it is old,
    // rather than leaving four "Loading…" boxes or a bare "unavailable".
    if (_planData) { renderPlanLoad(_planData); renderPlanSchedule(_planData); renderPlanOrders(_planData); renderPlanCompare(_planData); }
    else ['plan-schedule', 'plan-orders', 'plan-compare'].forEach(id => { const x = document.getElementById(id); if (x) x.innerHTML = ''; });
    if (!_planData) {
      const el = document.getElementById('plan-load');
      if (el) el.innerHTML = '<div style="color:var(--red);padding:6px 0">The order plan could not be loaded: ' + escHtml(errText(e)) + '</div>';
    }
    throw e;
  }
  if (seq !== _orderPlanSeq) return;     // an older basis answered late
  _planData = r;
  const note = document.getElementById('plan-basis-note');
  if (note) {
    note.style.display = r.basis === r.default_basis ? 'none' : '';
    note.innerHTML = r.basis === 'counts'
      ? '<strong>What-if view:</strong> usage taken from our count-to-count history (last ~6 weeks) instead of the reps&rsquo; figures. Nothing in the system changes &mdash; the plan, the daily burn and the Inventory tab stay on the reps.'
      : '';
  }
  renderPlanLoad(r);
  renderPlanSchedule(r);
  renderPlanOrders(r);
  renderPlanCompare(r);
}

function renderPlanLoad(r) {
  const el = document.getElementById('plan-load');
  const sub = document.getElementById('plan-load-sub');
  const L = r.load || {};
  const weeks = L.weeks || [];
  const capDay = _palTxt(L.cap_cs_per_day || 336);
  if (sub) sub.textContent = `capacity ${capDay} pallets/day, Mon–Fri · Chefs Warehouse at its recent run-rate (${_palTxt(L.cw_weekly_runrate_cs)} pallets/wk) from 5 weeks out`;
  const other = r.basis === 'reps' ? 'counts' : 'reps';
  const tot = b => ((((r.compare || {}).load_totals || {})[b]) || []).reduce((a, w) => a + (Number(w.total_cs) || 0), 0);
  const rows = weeks.filter(w => w.capacity_cs || w.total_cs).map(w => {
    const util = w.capacity_cs ? Math.min(140, Math.round(w.total_cs / w.capacity_cs * 100)) : 0;
    const over = w.over_cs > 0;
    const color = over ? 'var(--red)' : (util >= 85 ? '#B07F0E' : 'var(--green)');
    const note = over
      ? `<span style="color:var(--red)">${_palTxt(w.over_cs)} pallets over</span>` + (w.pull_forward_possible_cs ? ` &mdash; bake ${_palTxt(w.pull_forward_possible_cs)} early in a lighter week` : ' &mdash; no spare earlier')
      : (w.capacity_cs ? `${_palTxt(w.capacity_cs - w.total_cs)} pallets free` : 'no production days left');
    const tip = (w.committed_pos || []).map(p => `${p.po_number} ${p.warehouse} ${p.cs} cs (bake by ${p.bake_by})`)
      .concat((w.projected || []).map(p => `${p.now ? 'Suggested now' : 'Projected'}: ${p.warehouse} ${p.cs} cs (order ${p.order_date}, bake by ${p.bake_by})`)).join('\n');
    return `<tr title="${escHtml(tip)}">
      <td style="white-space:nowrap">${_wkLabel(w.week_of)}</td>
      <td style="text-align:right">${_palTxt(w.capacity_cs)}</td>
      <td style="text-align:right">${w.committed_cs ? _palTxt(w.committed_cs) : '&mdash;'}</td>
      <td style="text-align:right">${w.suggested_now_cs ? _palTxt(w.suggested_now_cs) : '&mdash;'}</td>
      <td style="text-align:right">${w.projected_cs ? _palTxt(w.projected_cs) : '&mdash;'}</td>
      <td style="text-align:right">${w.cw_runrate_cs ? _palTxt(w.cw_runrate_cs) : '&mdash;'}</td>
      <td style="text-align:right;font-weight:700">${_palTxt(w.total_cs)}</td>
      <td><div class="load-bar"><span style="width:${Math.min(100, util)}%;background:${color}"></span></div><div style="font-size:10.5px;color:var(--muted)">${w.utilization_pct === null ? '' : w.utilization_pct + '%'}</div></td>
      <td style="font-size:12px">${note}</td>
    </tr>`;
  }).join('');
  el.innerHTML = `<div style="overflow-x:auto"><table class="ins-table">
      <thead><tr><th>Week of</th><th style="text-align:right">Capacity</th><th style="text-align:right">POs in hand</th>
      <th style="text-align:right">Suggested now</th><th style="text-align:right">Projected POs</th><th style="text-align:right">Chefs Whse</th>
      <th style="text-align:right">Total</th><th>Load</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table></div>
    <div style="font-size:12px;color:var(--muted);margin-top:8px">All figures in pallets (56 cs); bake-by = the day before the PO ships (arrival &minus; 7 days transit). Hover a week for its POs.
    Over 8 weeks: <strong>${_palTxt(tot(r.basis))}</strong> pallets on ${r.basis === 'reps' ? 'the reps&rsquo; usage' : 'our counts'}, vs <strong>${_palTxt(tot(other))}</strong> on ${other === 'reps' ? 'the reps&rsquo; usage' : 'our counts'}.
    ${(L.overdue_pos || []).length ? `<span style="color:var(--red)">Past their bake-by: ${escHtml(L.overdue_pos.join(', '))}.</span>` : ''}</div>`;
}

function renderPlanSchedule(r) {
  const el = document.getElementById('plan-schedule');
  const sub = document.getElementById('plan-sched-sub');
  const S = r.schedule || {};
  const days = S.days || [];
  const cap = Number(S.cap_pallets_per_day) || 6;
  if (sub) sub.textContent = 'earliest bake-by first, up to ' + cap + ' pallets a day';
  const lateSet = new Set((S.late || []).map(l => l.label + '|' + l.warehouse));
  const warn = (S.late || []).length
    ? `<div class="flow-issue" style="margin:0 0 8px">Finishes after its bake-by: ${(S.late || []).map(l => `${escHtml(l.label)} (${escHtml(l.warehouse)}) due ${_dayLabel(l.due)}, done ${_dayLabel(l.done)}`).join('; ')}</div>` : '';
  el.innerHTML = warn + `<div style="overflow-x:auto"><table class="ins-table">
    <thead><tr><th>Day</th><th style="text-align:right">Pallets</th><th>Load</th><th>Bake</th></tr></thead>
    <tbody>${days.map(d => {
      const pct = Math.min(100, Math.round((Number(d.pallets) || 0) / cap * 100));
      return `<tr>
        <td style="white-space:nowrap">${_dayLabel(d.date)}</td>
        <td style="text-align:right;font-weight:600">${d.pallets ? Number(d.pallets).toFixed(1) : '&mdash;'}</td>
        <td><div class="load-bar" style="min-width:90px"><span style="width:${pct}%;background:${pct >= 100 ? '#B07F0E' : 'var(--green)'}"></span></div></td>
        <td>${(d.jobs || []).map(j => `<span class="job-chip${j.kind === 'projected' ? ' proj' : ''}${lateSet.has(j.label + '|' + j.warehouse) ? ' late' : ''}" title="${escHtml('bake by ' + j.due)}">${escHtml(j.label)} &middot; ${escHtml((j.warehouse || '').split(',')[0])} &middot; ${j.cs} cs</span>`).join('') || '<span style="color:var(--muted);font-size:12px">open capacity</span>'}</td>
      </tr>`;
    }).join('')}</tbody></table></div>`;
}

function renderPlanOrders(r) {
  const el = document.getElementById('plan-orders');
  const sub = document.getElementById('plan-orders-sub');
  const O = r.orders || {};
  const whs = O.warehouses || [];
  const p = O.params || {};
  // Suggestions standing on old data are counted apart: they are a prompt
  // to check the DC's report, not an order to place.
  const nowCs = whs.reduce((a, w) => a + (w.order_now && !w.check_data_first ? w.order_now.total_cs : 0), 0);
  const checkN = whs.filter(w => w.check_data_first).length;
  const shorts = whs.reduce((a, w) => a + (w.short_count || 0), 0);
  if (sub) sub.textContent = `${_palTxt(nowCs)} pallets suggested now`
    + (checkN ? ` · ${checkN} warehouse${checkN === 1 ? '' : 's'} need a data check first` : '')
    + (shorts ? ` · ${shorts} SKU${shorts === 1 ? '' : 's'} run short before a new PO could land` : '');
  const seas = (O.seasonal && O.seasonal.configured) || [];
  const seasTxt = seas.length
    ? ' Seasonal uplift: ' + seas.map(x => `${x.label} ×${x.factor} for ${x.from.replace('-', '/')}–${x.to.replace('-', '/')}`).join('; ') + ' (applied to the usage on those dates).'
    : '';
  const lim = O.data_age_limits || {};
  const excl = O.excluded_varieties || [];
  el.innerHTML = `<div class="ins-note info" style="margin:8px 12px">Lead time ${p.lead_days || 30} days. A DC orders when any SKU&rsquo;s on-hand + on-order drops below ${p.lead_days || 30} days + safety (${p.safety_days_top4 || 14} d top-4, ${p.safety_days_other || 10} d others) of usage; it orders every SKU back up to that + a ${p.review_days || 7}-day cycle, in 8-cs layers mixed on pallets, padded to its PO minimum (${p.min_po_pallets_default || 2} pallets; 6 at Riviera Beach, La Mirada, Ocala, US Foods Chicago, Zebulon). ${excl.length ? 'Not planned: ' + escHtml(excl.join(', ')) + ' (LTO).' : ''}${escHtml(seasTxt)} A suggestion is greyed out as &ldquo;check data first&rdquo; when the warehouse&rsquo;s count is more than ${lim.count_max_days || 10} days old or its usage figure more than ${lim.usage_max_days || 21}.</div>` +
  whs.map((w, idx) => {
    const id = 'plan-wh-' + idx;
    const o = w.order_now;
    const stale = !!w.check_data_first;
    const seasNote = (o && o.seasonal_note) ? ` <span class="badge badge-yellow" style="font-size:10px" title="Seasonal uplift from the planning settings">${escHtml(o.seasonal_note)}</span>` : '';
    const head = o
      ? (stale
          ? `<span class="badge badge-gray dim-stale" title="${escHtml((w.data_stale_reasons || []).join('; '))}">check data first: ${o.pallets} pallets (${o.total_cs} cs) on old numbers</span>`
          : `<span class="badge badge-blue">order now: ${o.pallets} pallets (${o.total_cs} cs)</span>`)
        + (o.padded_cs ? ` <span style="color:var(--muted);font-size:12px">needs ${o.needed_cs} cs, padded +${o.padded_cs} to the ${o.min_pallets}-pallet minimum</span>` : '')
        + seasNote
      : (w.next_order_date ? `<span style="color:var(--muted);font-size:12px">next PO ~${_wkLabel(w.next_order_date)}</span>` : '<span style="color:var(--muted);font-size:12px">no PO needed in the next 8 weeks</span>');
    const proj = (w.projected_orders || []).map(x => `<tr>
        <td>${x.now ? '<strong>now</strong>' : _wkLabel(x.order_date)}${x.seasonal_note ? ` <span title="${escHtml(x.seasonal_note)}" style="cursor:help;color:#B07F0E">&#9650;</span>` : ''}</td><td style="text-align:right">${x.pallets}</td>
        <td style="text-align:right">${x.total_cs}</td><td>${_wkLabel(x.bake_by)}</td><td>${_wkLabel(x.ship_date)}</td><td>${_wkLabel(x.arrival_date)}</td>
        <td style="font-size:11.5px;color:var(--muted)">${x.lines.map(l => escHtml(l.variety) + ' ' + l.qty).join(' · ')}</td></tr>`).join('');
    return `<div style="border-top:1px solid var(--border)">
      <div onclick="toggleAlertWh('${id}', this)" style="cursor:pointer;display:flex;align-items:center;gap:10px;padding:12px 16px;user-select:none;flex-wrap:wrap">
        <span class="chev" style="display:inline-block;width:12px;color:var(--muted)">&#9656;</span>
        <span style="font-family:var(--font-display);font-weight:700;font-size:18px;color:var(--accent)">${escHtml(w.warehouse)}</span>
        ${w.short_count ? `<span class="badge badge-red">${w.short_count} run short</span>` : ''}
        ${head}
        ${dataAgeBadge(w)}
        <span style="color:var(--muted);font-size:12px">· ${_actNum(w.weekly_usage)} cs/wk · min ${w.min_pallets} pallets</span>
      </div>
      <div id="${id}" style="display:none;padding:0 16px 12px">
        <div style="overflow-x:auto"><table class="ins-table">
          <thead><tr><th>Variety</th><th style="text-align:right">Theoretical</th><th style="text-align:right">Usage /wk</th><th>On order</th>
          <th style="text-align:right">Cover</th><th>Runs out</th><th style="text-align:right">${stale ? 'Check data first' : 'Order now'}</th></tr></thead>
          <tbody>${(w.lines || []).map(l => `<tr>
            <td style="font-weight:600">${escHtml(l.variety)}${l.short ? ' <span class="badge badge-red" style="font-size:10px" title="Runs out before a PO placed today could land">short</span>' : ''}</td>
            <td style="text-align:right">${_actNum(l.theoretical)}</td>
            <td style="text-align:right" title="${escHtml('Basis: ' + l.basis + ' · reps say ' + l.reps_weekly_usage + '/wk')}">${_actNum(l.weekly_usage)}</td>
            <td>${l.on_order ? `${_actNum(l.on_order)} cs <span style="color:var(--muted);font-size:11px">next ${_wkLabel(l.next_arrival)}</span>` : '<span style="color:var(--muted)">none</span>'}</td>
            <td style="text-align:right">${l.weeks_cover === null ? '&mdash;' : l.weeks_cover + ' wk'}</td>
            <td style="${l.short ? 'color:var(--red);font-weight:600' : ''}">${l.stockout_date ? _wkLabel(l.stockout_date) : '<span style="color:var(--muted)">&mdash;</span>'}</td>
            <td style="text-align:right;font-weight:700"${stale ? ' class="dim-stale"' : ''}>${l.suggest_cs ? l.suggest_cs + ' cs' : '<span style="color:var(--muted);font-weight:400">&mdash;</span>'}</td></tr>`).join('')}</tbody>
        </table></div>
        ${proj ? `<div style="font-size:12px;font-weight:600;margin:10px 0 4px">Projected POs (next 8 weeks)</div>
        <div style="overflow-x:auto"><table class="ins-table"><thead><tr><th>Order</th><th style="text-align:right">Pallets</th><th style="text-align:right">cs</th><th>Bake by</th><th>Ships</th><th>Arrives</th><th>Mix</th></tr></thead><tbody>${proj}</tbody></table></div>` : ''}
      </div></div>`;
  }).join('');
}

function renderPlanCompare(r) {
  const el = document.getElementById('plan-compare');
  const sub = document.getElementById('plan-compare-sub');
  const C = r.compare || {};
  const bt = C.backtest || {};
  const sc = C.scenarios || {};
  const whs = bt.warehouses || [];
  if (sub) sub.textContent = bt.from ? `backtest ${_wkLabel(bt.from)} – ${_wkLabel(bt.to)}` : '';
  const t = bt.total || {};
  const orders8 = (b, wh) => { const s = (sc[b] || {})[wh]; return s ? _palTxt(s.ordered_cs) : '&mdash;'; };
  const rows = whs.map(w => {
    const better = (w.counts_miss_per_sku_wk !== null && w.reps_miss_same_windows !== null)
      ? (w.counts_miss_per_sku_wk < w.reps_miss_same_windows ? 'counts' : 'reps') : '';
    return `<tr>
      <td style="font-weight:600">${escHtml(w.warehouse)}</td>
      <td style="text-align:right">${w.windows}${w.excluded_windows ? ` <span style="color:var(--muted);font-size:10.5px" title="Windows left out: stock rose with no delivery on record (or the window before one)">(−${w.excluded_windows})</span>` : ''}</td>
      <td style="text-align:right">${w.actual_cs}</td>
      <td style="text-align:right">${w.reps_cs} <span style="color:${Math.abs(w.reps_bias_pct || 0) >= 15 ? 'var(--red)' : 'var(--muted)'};font-size:11px">${_pct(w.reps_bias_pct)}</span></td>
      <td style="text-align:right">${w.counts_bias_pct === null ? '&mdash;' : `<span style="color:${Math.abs(w.counts_bias_pct) >= 15 ? 'var(--red)' : 'var(--muted)'}">${_pct(w.counts_bias_pct)}</span> <span style="color:var(--muted);font-size:10.5px">(reps ${_pct(w.reps_bias_same_windows_pct)})</span>`}</td>
      <td style="text-align:right">${w.reps_miss_same_windows === null ? w.reps_miss_per_sku_wk : w.reps_miss_same_windows} / ${w.counts_miss_per_sku_wk === null ? '&mdash;' : w.counts_miss_per_sku_wk}
        ${better ? `<span class="badge ${better === 'reps' ? 'badge-green' : 'badge-yellow'}" style="font-size:10px;margin-left:4px">${better}</span>` : ''}</td>
      <td style="text-align:right">${orders8('reps', w.warehouse)} / ${orders8('counts', w.warehouse)}</td>
    </tr>`;
  }).join('');
  const pools = (bt.pools || []).map(pl => `<div class="ins-note info">Cheney FL as one pool (they move cases between DCs): reps ${_pct(pl.reps_bias_pct)} vs what was used, counts ${_pct(pl.counts_bias_pct)}.</div>`).join('');
  const repsWins = whs.filter(w => w.counts_miss_per_sku_wk !== null && w.reps_miss_same_windows !== null && w.reps_miss_same_windows <= w.counts_miss_per_sku_wk).length;
  const judged = whs.filter(w => w.counts_miss_per_sku_wk !== null && w.reps_miss_same_windows !== null).length;
  const big = whs.filter(w => Math.abs(w.reps_bias_pct || 0) >= 20).map(w => `${w.warehouse.split(',')[0]} (${_pct(w.reps_bias_pct)})`);
  el.innerHTML = `<div class="ins-note" style="border-left-color:var(--accent);background:var(--surface2)">
      Across all DCs the reps&rsquo; figures came to <strong>${t.reps_cs}</strong> cs against <strong>${t.actual_cs}</strong> cs actually used (${_pct(t.reps_bias_pct)}).
      SKU by SKU, the reps were as close or closer at <strong>${repsWins} of ${judged}</strong> DCs.
      ${big.length ? `Where they drift: ${escHtml(big.join(', '))} &mdash; worth a word with those reps before trusting either number there.` : ''}
    </div>
    <div style="overflow-x:auto"><table class="ins-table">
      <thead><tr><th>DC</th><th style="text-align:right" title="SKU count windows judged">Windows</th><th style="text-align:right">Actually used (cs)</th>
      <th style="text-align:right">Reps predicted</th><th style="text-align:right" title="Counts-based prediction from earlier windows only; reps on the same windows in brackets">Counts predicted</th>
      <th style="text-align:right" title="Typical miss per SKU per week, in cs: reps / counts (same windows)">Miss/SKU-wk reps / counts</th>
      <th style="text-align:right" title="Projected POs over the next 8 weeks, in pallets">8-wk POs reps / counts</th></tr></thead>
      <tbody>${rows}</tbody></table></div>
    ${pools}
    <div style="font-size:12px;color:var(--muted);margin-top:8px">${escHtml(bt.method || '')} Houston&rsquo;s reps figures were placeholders until Tom&rsquo;s 10/13 numbers, so its history understates them.</div>`;
}

// ---------------------------------------------------------------------------
// Mobile "card" tables: tag data tables with .mcards and copy each <th> label
// onto its cells (data-label) so the phone CSS can show every column as a
// compact labelled card instead of a sideways-scrolling table. Re-runs when
// the app re-renders a tbody. Desktop layout is unaffected (CSS is <=640px).
// ---------------------------------------------------------------------------
(function () {
  const SEL = '.inv-table, .po-table, #page-production table, #page-freight table, ' +
              '#page-activity table.act-table, #page-planner table.table, .ins-table';
  function labelOf(th) {
    const c = th.cloneNode(true);
    c.querySelectorAll('.wks-abbr, .sort-ind').forEach(n => n.remove());
    return (c.textContent || '').replace(/\s+/g, ' ').trim();
  }
  function stamp() {
    document.querySelectorAll(SEL).forEach(tbl => {
      if (tbl.closest('.lot-detail-row')) return;
      const hr = tbl.querySelector(':scope > thead > tr:last-child');
      if (!hr) return;
      tbl.classList.add('mcards');
      const labels = Array.from(hr.children).map(labelOf);
      tbl.querySelectorAll(':scope > tbody > tr').forEach(tr => {
        const cells = Array.from(tr.children);
        if (cells.some(c => c.hasAttribute('colspan'))) return;
        cells.forEach((td, i) => {
          if (labels[i] && !td.hasAttribute('data-label')) td.setAttribute('data-label', labels[i]);
        });
      });
    });
  }
  let queued = false;
  function schedule() {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; stamp(); });
  }
  function start() {
    stamp();
    new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
