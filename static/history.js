// History tab (blueprints/history.py). Loaded after app.js.
let _hist = null, _histView = 'time', _histChart = null, _histSeq = 0, _histTable = null;
const HIST_COLORS = ['#051747', '#0068FF', '#EC5039', '#C98B3A', '#2E7D5B', '#7A5BA8', '#5E9BD6', '#8A8F9C'];
const HIST_NO_VARIETY = ['shipped', 'freight', 'bakery_sales'];
const HIST_NOTES = {
  used: 'Cases that left the warehouses, worked out from each count and the deliveries in between. Before June 2026 it comes from old rep reports, so there are gaps.',
  rep_usage: 'The weekly usage each rep reported, spread over the days it was in force. Before June 2026 it comes from old emails and spreadsheets.',
  on_hand: 'Cases in the warehouses at the end of each period.',
  ordered: 'By PO date, canceled POs left out.',
  delivered: 'By delivery date.',
  produced: 'From the Daily Production sheets, by bake date.',
  shipped: 'From Lineage invoices, by ship date. Before 2026 it covers only the invoices we have on file.',
  freight: 'Lineage invoices, by ship date. Before 2026 it covers only the invoices we have on file.',
  store_usage: 'Cases the NYC stores used, from the Bagel Usage YTD workbook. Entered by hand, one month at a time.',
  bakery_sales: 'From the bakery workbook, by the week it started. Channels were not split out before 2024.',
};
const _hel = id => document.getElementById('hist-' + id);

function setHistView(v) {
  _histView = v;
  _hel('view-time').classList.toggle('active', v === 'time');
  _hel('view-years').classList.toggle('active', v === 'years');
  loadHistory();
}

function _histControls() {
  const m = _hel('metric').value, years = _histView === 'years';
  const bakery = m === 'bakery_sales', split = _hel('split'), period = _hel('period');
  split.querySelector('[value=warehouse]').textContent = bakery ? 'Channel' : 'Warehouse';
  split.querySelector('[value=variety]').disabled = HIST_NO_VARIETY.includes(m);
  split.querySelector('[value=warehouse]').disabled = m === 'store_usage';
  split.querySelector('[value=distributor]').disabled = bakery || m === 'store_usage';
  if (split.selectedOptions[0].disabled) split.value = 'total';
  split.disabled = years;
  period.querySelector('[value=year]').disabled = years;
  if (years && period.value === 'year') period.value = 'month';
  // The workbook has whole months only.
  period.querySelector('[value=week]').disabled = m === 'store_usage';
  if (m === 'store_usage' && period.value === 'week') period.value = 'month';
  _hel('variety').disabled = HIST_NO_VARIETY.includes(m);
  _hel('warehouse').disabled = bakery || m === 'store_usage';
}

async function loadHistory() {
  _histControls();
  const seq = ++_histSeq;
  const pick = id => (_hel(id).disabled ? '' : _hel(id).value);
  const q = new URLSearchParams({ metric: _hel('metric').value, period: _hel('period').value,
    split: pick('split') || 'total', warehouse: pick('warehouse'), variety: pick('variety') });
  let d;
  try { d = await api('/api/history?' + q); }
  catch (e) {
    if ((e && e.silent) || seq !== _histSeq) return;
    if (_histChart) { _histChart.destroy(); _histChart = null; }
    _hist = _histTable = null;
    _hel('table').innerHTML = `<div class="empty">The history could not be loaded: ${escHtml(errText(e))}</div>`;
    return;
  }
  if (seq !== _histSeq) return;
  _hist = d;
  const fill = (id, rows, blank) => {
    const el = _hel(id), cur = el.value;
    el.innerHTML = (blank ? '<option value="">All</option>' : '')
      + rows.map(r => `<option value="${escHtml(r[0])}">${escHtml(r[1])}</option>`).join('');
    el.value = cur;
  };
  fill('metric', d.choices.metrics.map(m => [m.key, m.label]));
  fill('warehouse', d.choices.warehouses.map(x => [x, x]), true);
  fill('variety', d.choices.varieties.map(x => [x, x]), true);
  renderHistory();
}

// Bars past the palette are added together, so the stack still totals right.
function _histTop(series) {
  if (series.length <= HIST_COLORS.length) return series;
  const keep = series.slice(0, HIST_COLORS.length - 1), rest = series.slice(HIST_COLORS.length - 1);
  return keep.concat([{ name: `${rest.length} others`, values: rest[0].values.map((_, i) =>
    rest.reduce((t, s) => t + (s.values[i] || 0), 0)) }]);
}

function _histSlot(period, slot) {
  if (period === 'quarter') return 'Q' + slot;
  if (period === 'week') return 'Wk ' + slot;
  return new Date(2024, slot - 1, 1).toLocaleString('en-US', { month: 'short' });
}

function _histChange(now, then) {
  if (now == null || !then) return '';
  const p = Math.round((now - then) / then * 100);
  return (p > 0 ? '+' : '') + p.toLocaleString() + '%';
}

function renderHistory() {
  const d = _hist, P = d.periods;
  const fmt = v => (v == null ? '\u2014' : (d.unit === '$' ? '$' : '') + Math.round(v).toLocaleString());
  _hel('title').textContent = d.label + (d.unit === '$' ? '' : ' (cases)');
  if (_histChart) { _histChart.destroy(); _histChart = null; }
  if (!P.length) {
    _histTable = null;
    _hel('note').textContent = '';
    _hel('table').innerHTML = '<div class="empty">Nothing recorded for this choice yet.</div>';
    return;
  }
  let labels, sets, head, rows;
  if (_histView === 'years') {
    const vals = d.series[0].values, at = {};
    P.forEach((p, i) => { at[p.year + '|' + p.slot] = { v: vals[i], partial: p.partial }; });
    const years = [...new Set(P.map(p => p.year))];
    const n = { week: Math.max(...P.map(p => p.slot)), month: 12, quarter: 4 }[d.period];
    const slots = Array.from({ length: n }, (_, i) => i + 1);
    const get = (y, s) => at[y + '|' + s];
    labels = slots.map(s => _histSlot(d.period, s));
    // Newest year always navy, so the colors do not shift as years are added.
    sets = years.map((y, i) => ({ label: String(y), data: slots.map(s => (get(y, s) || {}).v ?? null),
      partial: slots.map(s => !!(get(y, s) || {}).partial),
      color: HIST_COLORS[Math.min(years.length - 1 - i, HIST_COLORS.length - 1)] }));
    const [prev, last] = years.slice(-2);
    head = ['', ...years.map(String)].concat(years.length > 1 ? [`${last} vs ${prev}`] : []);
    rows = slots.map((s, i) => {
      const a = get(prev, s), b = get(last, s);
      return [labels[i], ...years.map(y => { const c = get(y, s); return c ? [c.v, c.partial] : [null, false]; })]
        .concat(years.length > 1 ? [a && b && !a.partial && !b.partial ? _histChange(b.v, a.v) : ''] : []);
    });
  } else {
    const series = _histTop(d.series), one = d.split === 'total';
    labels = P.map(p => p.label);
    sets = series.map((s, i) => ({ label: s.name, data: s.values, partial: P.map(p => p.partial), color: HIST_COLORS[i] }));
    const yearAgo = {};
    P.forEach((p, i) => { yearAgo[p.year + '|' + p.slot] = i; });
    head = [''].concat(d.series.map(s => (one ? d.label : s.name)), one ? ['vs a year before'] : ['Total']);
    rows = P.map((p, i) => {
      const cells = d.series.map(s => [s.values[i], p.partial]);
      if (!one) {
        const got = cells.filter(c => c[0] != null);
        return [p.label, ...cells, [got.length ? got.reduce((t, c) => t + c[0], 0) : null, p.partial]];
      }
      const j = yearAgo[(p.year - 1) + '|' + p.slot];
      return [p.label, ...cells, j != null && !p.partial && !P[j].partial
        ? _histChange(d.series[0].values[i], d.series[0].values[j]) : ''];
    }).reverse();
  }
  const partial = P.some(p => p.partial);
  _hel('note').textContent = (HIST_NOTES[d.metric] || '')
    + (partial ? ' Lighter bars and * mark periods we only have part of the data for.' : '');
  if (typeof Chart !== 'undefined') {
    const stacked = _histView === 'time';
    _histChart = new Chart(_hel('chart').getContext('2d'), {
      type: 'bar',
      data: { labels, datasets: sets.map(s => ({ label: s.label, data: s.data,
        backgroundColor: s.partial.map(x => s.color + (x ? '66' : '')), maxBarThickness: 64 })) },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        interaction: { mode: 'index', intersect: false },
        scales: { x: { stacked, grid: { display: false } },
          y: { stacked, beginAtZero: true, ticks: { callback: v => fmt(v) } } },
        plugins: {
          legend: { display: sets.length > 1, position: 'bottom',
            labels: { generateLabels: c => c.data.datasets.map((x, i) => ({ text: x.label, datasetIndex: i,
              fillStyle: sets[i].color, strokeStyle: sets[i].color, hidden: !c.isDatasetVisible(i) })) } },
          tooltip: { callbacks: { label: c => `${c.dataset.label}: ${fmt(c.parsed.y)}${sets[c.datasetIndex].partial[c.dataIndex] ? ' (partial)' : ''}` } },
        },
      },
    });
  }
  _histTable = { head, rows };
  const cell = c => (Array.isArray(c) ? fmt(c[0]) + (c[1] && c[0] != null ? '*' : '') : escHtml(c));
  const right = ' style="text-align:right;white-space:nowrap"';
  _hel('table').innerHTML = `<table><thead><tr>${head.map((h, i) =>
    `<th${i ? right : ''}>${escHtml(h)}</th>`).join('')}</tr></thead><tbody>${rows.map(r =>
    `<tr>${r.map((c, i) => `<td${i ? right : ' style="white-space:nowrap"'}>${cell(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
}

function downloadHistory() {
  if (!_histTable) return;
  const q = v => '"' + String(v ?? '').replace(/"/g, '""') + '"';
  const partial = r => (r.some(c => Array.isArray(c) && c[1]) ? 'yes' : '');
  const lines = [[..._histTable.head, 'Partial data'].map(q).join(',')].concat(
    _histTable.rows.map(r => [...r.map(c => (Array.isArray(c) ? c[0] : c)), partial(r)].map(q).join(',')));
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob(['\ufeff' + lines.join('\r\n')], { type: 'text/csv' }));
  a.download = `hh-history-${_hist.metric}-${_hist.period}.csv`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
