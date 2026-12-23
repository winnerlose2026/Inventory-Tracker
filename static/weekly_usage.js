// Weekly Usage tab (blueprints/usage_check.py). Loaded after app.js.
let _wu = null, _wuWeeks = 12, _wuSeq = 0, _wuChart = null;
const _wuOpen = new Set();

function setUsageWeeks(n) {
  _wuWeeks = n;
  [8, 12, 26].forEach(w => document.getElementById('wu-w-' + w).classList.toggle('active', w === n));
  loadWeeklyUsage();
}
function loadWeeklyUsage() {
  return loadPage('weekly-usage', async () => {
    const seq = ++_wuSeq;
    const r = await api('/api/usage/own-weekly?weeks=' + _wuWeeks);
    if (seq !== _wuSeq) return;
    _wu = r;
    renderWeeklyUsage();
  });
}

const _wuN = v => (v === null || v === undefined) ? '<span style="color:var(--muted)">&mdash;</span>'
  : Number(v).toLocaleString(undefined, { maximumFractionDigits: 1 });
function _wuGap(x) {
  if (x.gap_pct === null || x.gap_pct === undefined) return _wuN(null);
  const t = `${x.gap_pct > 0 ? '+' : ''}${x.gap_pct}%`;
  if (x.flag === 'rep_high') return `<span class="badge badge-yellow">rep ${t}</span>`;
  if (x.flag === 'rep_low') return `<span class="badge badge-red">rep ${t}</span>`;
  return `<span style="color:var(--muted)">${t}</span>`;
}

function renderWeeklyUsage() { renderWuSummary(); renderWuWarehouses(); }

function renderWuSummary() {
  const r = _wu, whs = r.warehouses;
  const high = whs.filter(w => w.flag === 'rep_high'), low = whs.filter(w => w.flag === 'rep_low');
  const stale = whs.filter(w => w.rep_stale), place = w => w.warehouse.split(',')[0];
  const card = (label, val, sub) => `<div class="card" style="padding:16px 20px">
    <div style="color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.5px">${label}</div>
    <div style="font-size:28px;font-weight:700">${val}</div>
    <div style="color:var(--muted);font-size:12px">${sub}</div></div>`;
  const cs = v => `${Math.round(v).toLocaleString()} <span style="color:var(--muted);font-size:14px">cs/wk</span>`;
  const names = l => l.length ? escHtml(l.map(place).join(', ')) : 'none';
  document.getElementById('wu-cards').innerHTML =
    card('Our 4-week average', cs(r.total.own_4w), 'from counts and deliveries')
    + card('Reps&rsquo; figure', cs(r.total.rep), r.total.gap_pct === null ? '' : `${r.total.gap_pct > 0 ? '+' : ''}${r.total.gap_pct}% against ours`)
    + card(`Off by ${r.rules.dc_gap_pct}% or more`, `${high.length + low.length} of ${whs.length}`, `Rep high: ${names(high)}<br>Rep low: ${names(low)}`)
    + card('Rep figure is old', stale.length, `over ${r.rules.rep_stale_days} days, or no date: ${names(stale)}`);

  // Chart
  const wk = r.weeks.filter(w => w.own !== null);
  if (_wuChart) { _wuChart.destroy(); _wuChart = null; }
  if (wk.length && typeof Chart !== 'undefined') {
    _wuChart = new Chart(document.getElementById('wu-chart').getContext('2d'), {
      data: { labels: wk.map(w => _wkLabel(w.week_of)), datasets: [
        { type: 'bar', label: 'Our usage', data: wk.map(w => w.own), order: 2,
          backgroundColor: wk.map(w => w.holidays.length ? '#F0B323' : 'rgba(5,23,71,.80)') },
        { type: 'line', label: 'Reps\u2019 figure', data: wk.map(w => w.rep), order: 1, borderColor: '#EC5039',
          backgroundColor: '#EC5039', borderWidth: 2, pointRadius: 3, spanGaps: true, tension: 0 } ] },
      options: { responsive: true, maintainAspectRatio: false, animation: false,
        scales: { y: { beginAtZero: true, title: { display: true, text: 'cases' } }, x: { grid: { display: false } } },
        plugins: { legend: { position: 'top' }, tooltip: { callbacks: { afterBody: i => wk[i[0].dataIndex].holidays } } } },
    });
  }
  const hot = wk.filter(w => w.holidays.length);
  document.getElementById('wu-chart-note').textContent = 'Weeks run Monday to Sunday. '
    + (hot.length ? `Gold = a holiday week (${hot.map(w => `${_wkLabel(w.week_of)}, ${w.holidays.join(' and ')}`).join('; ')}). ` : '')
    + 'A single week swings with the day the count was taken, so judge the reps on the 4-week average.';

  // Holidays
  document.getElementById('wu-holidays').innerHTML = `<table class="ins-table">
    <thead><tr><th>Holiday</th><th>Next</th><th>Warehouses, run-up to the last one</th><th>Our stores, last season</th></tr></thead>
    <tbody>${r.holidays.map(h => {
      const m = h.warehouses;
      const when = !h.next_start ? '&mdash;' : `${formatDate(h.next_start)}${h.days_away <= 45 ? ` <span class="badge badge-yellow">${h.days_away <= 0 ? 'now' : h.days_away === 1 ? 'tomorrow' : `in ${h.days_away} days`}</span>` : ''}`;
      return `<tr><td style="font-weight:600">${escHtml(h.label)}</td><td style="white-space:nowrap">${when}</td>
        <td>${m ? `<strong>${m.change_pct > 0 ? '+' : ''}${m.change_pct}%</strong> <span style="color:var(--muted)">${_wuN(m.cs_wk)} cs/wk against a usual ${_wuN(m.usual_cs_wk)} (${_wkLabel(m.run_up_from)}\u2013${_wkLabel(m.run_up_to)}, ${m.year})</span>` : '<span style="color:var(--muted)">no counts from the last one yet; will fill in after this one</span>'}</td>
        <td>${escHtml(h.stores)}</td></tr>`;
    }).join('')}</tbody></table>`;
  document.getElementById('wu-notes').innerHTML = `How it works: used = last count + deliveries &minus; this count. The average covers the ${r.rules.avg_days} days up to each SKU&rsquo;s latest count, and stretches where stock rose with no delivery on record are left out.
    A holiday&rsquo;s run-up is the ${r.rules.lead_days} days before it through its last day, against ordinary weeks around it; Rosh Hashana and Yom Kippur overlap. Store figures are Toast sales, a different customer from the warehouses, so read them as a hint. Counts on file since ${r.counts_since ? formatDate(r.counts_since) : 'today'}. LTO items are left out.`;
}

function renderWuWarehouses() {
  const whs = _wu.warehouses;
  document.getElementById('wu-whs').innerHTML = `<table class="ins-table">
    <thead><tr><th>Warehouse</th><th style="text-align:right">Our 4-wk avg</th><th style="text-align:right">Reps say</th><th>Difference</th><th style="text-align:right">Last full week</th><th>Rep figure from</th><th>Plan uses</th></tr></thead>
    <tbody>${whs.map((w, i) => {
      const done = w.weeks.filter(x => x.own !== null), last = done[done.length - 1];
      const opened = _wuOpen.has(w.warehouse), spikes = w.skus.filter(s => s.spike).length;
      return `<tr onclick="toggleWuWh(${i})" style="cursor:pointer">
        <td><button class="btn-link" aria-expanded="${opened}" style="background:none;border:0;padding:0;font:inherit;font-weight:700;color:var(--accent);cursor:pointer">${opened ? '&#9662;' : '&#9656;'} ${escHtml(w.warehouse)}</button>${spikes ? ` <span class="badge badge-yellow" title="SKUs whose last week ran 1.5x or more over their previous four">${spikes} spiked</span>` : ''}</td>
        <td style="text-align:right;font-weight:700">${_wuN(w.own_4w)}</td><td style="text-align:right">${_wuN(w.rep)}</td><td>${_wuGap(w)}</td>
        <td style="text-align:right">${last ? _wuN(last.own) : _wuN(null)}</td>
        <td>${w.rep_reported_at ? formatDate(w.rep_reported_at) : 'no date'}${w.rep_stale ? ' <span class="badge badge-red">old</span>' : ''}</td>
        <td>${w.plan_basis === 'counts' ? 'our counts' : 'reps'}</td></tr>${opened ? `<tr><td colspan="7" style="padding:0 0 12px">${_wuSkus(w)}</td></tr>` : ''}`;
    }).join('')}</tbody></table>`;
}

function toggleWuWh(i) {
  const w = _wu.warehouses[i].warehouse;
  if (_wuOpen.has(w)) _wuOpen.delete(w); else _wuOpen.add(w);
  renderWuWarehouses();
}

function _wuSkus(w) {
  const idx = w.weeks.map((_, i) => i).filter(i => w.skus.some(s => s.weeks[i].own !== null)).slice(-8);
  return `<div style="overflow-x:auto;background:var(--surface2);border-radius:6px;margin:0 12px"><table class="ins-table">
    <thead><tr><th>Variety</th><th style="text-align:right">Our 4-wk avg</th><th style="text-align:right">Rep says</th><th>Difference</th>${idx.map(i => `<th style="text-align:right">${_wkLabel(w.weeks[i].week_of)}</th>`).join('')}</tr></thead>
    <tbody>${w.skus.map(s => `<tr><td style="font-weight:600">${escHtml(s.variety)}${s.spike ? ' <span class="badge badge-yellow">spike</span>' : ''}</td>
      <td style="text-align:right;font-weight:700" title="${s.own_4w === null ? 'Not enough usable counts yet' : `${s.own_4w_days} of 28 days covered by counts`}">${_wuN(s.own_4w)}</td>
      <td style="text-align:right">${_wuN(s.rep)}</td><td>${_wuGap(s)}</td>
      ${idx.map(i => `<td style="text-align:right">${_wuN(s.weeks[i].own)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
