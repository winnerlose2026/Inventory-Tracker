// Production Log -> "Lots & quality" (blueprints/quality.py). Loaded after app.js.
let _qc = null, _qcEditing = null, _qcRid = '', _qcLotPage = 0, _qcCheckPage = 0;
const QC_PAGE = 25;
const QC_STATUS = {
  hold: ['On hold', 'badge-red'], issue: ['Open issue', 'badge-yellow'],
  resolved: ['Issue resolved', 'badge-blue'], checked: ['Checked', 'badge-green'],
  unchecked: ['Not checked', 'badge-gray'],
};
const QC_FIELDS = ['lot', 'date', 'variety', 'bake_type', 'bake_time', 'color', 'appearance', 'crust',
  'crumb', 'flavor', 'reviewer', 'notes', 'issue_type', 'severity', 'cases_affected', 'issue_status', 'action'];
const _qf = k => document.getElementById('qf-' + k);

function setProdView(v) {
  const lots = v === 'lots';
  document.getElementById('prod-lots').style.display = lots ? '' : 'none';
  document.getElementById('prod-runs').style.display = lots ? 'none' : '';
  document.getElementById('prod-view-lots').classList.toggle('active', lots);
  document.getElementById('prod-view-runs').classList.toggle('active', !lots);
}

async function loadQuality() {
  try { _qc = await api('/api/quality'); }
  catch (e) {
    if (e && e.silent) return;
    document.getElementById('qc-lots').innerHTML =
      `<div class="empty">The lots could not be loaded: ${escHtml(errText(e))}</div>`;
    return;
  }
  const v = document.getElementById('qc-variety'), cur = v.value;
  v.innerHTML = '<option value="">All</option>' + _qcOpts(_qc.choices.varieties);
  v.value = cur;
  renderQuality();
}

function _qcOpts(list, blank) {
  return (blank === undefined ? '' : `<option value="">${escHtml(blank)}</option>`)
    + list.map(x => `<option value="${escHtml(x)}">${escHtml(x)}</option>`).join('');
}

function qcFilter() { _qcLotPage = _qcCheckPage = 0; renderQuality(); }
function qcPage(which, d) { if (which === 'lots') _qcLotPage += d; else _qcCheckPage += d; renderQuality(); }

function _qcPager(which, page, total) {
  const pages = Math.max(1, Math.ceil(total / QC_PAGE));
  document.getElementById(`qc-${which}-info`).textContent = total
    ? `Showing ${page * QC_PAGE + 1}\u2013${Math.min(total, (page + 1) * QC_PAGE)} of ${total.toLocaleString()}` : '';
  document.getElementById(`qc-${which}-nav`).innerHTML = pages < 2 ? '' :
    `<button class="btn btn-ghost btn-sm" onclick="qcPage('${which}',-1)" ${page <= 0 ? 'disabled' : ''}>&laquo; Prev</button>
     <button class="btn btn-ghost btn-sm" onclick="qcPage('${which}',1)" ${page >= pages - 1 ? 'disabled' : ''}>Next &raquo;</button>`;
}

function _qcBadge(s) { const b = QC_STATUS[s] || QC_STATUS.unchecked; return `<span class="badge ${b[1]}">${b[0]}</span>`; }
function _qcPlace(w) { return (w || '').split(',')[0]; }

function renderQuality() {
  if (!_qc) return;
  const q = document.getElementById('qc-search').value.trim().toLowerCase();
  const variety = document.getElementById('qc-variety').value;
  const st = document.getElementById('qc-status').value;
  const open = c => c.issue_status === 'open';
  const hitLot = l => !q || l.lot.toLowerCase().includes(q)
    || l.shipments.some(s => (s.po_number + ' ' + s.warehouse).toLowerCase().includes(q));
  const lots = _qc.lots.filter(l => (!variety || l.variety === variety) && hitLot(l)
    && (!st || (st === 'any' ? l.checks > 0 : st === 'open' ? ['hold', 'issue'].includes(l.status) : l.status === st)));
  const found = new Set(lots.map(l => l.lot));
  const checks = _qc.checks.filter(c => (!variety || c.variety === variety)
    && (!q || found.has(c.lot) || (c.notes + ' ' + c.issue_type).toLowerCase().includes(q))
    && (!st || (st === 'any' ? true : st === 'open' ? open(c) : st === 'resolved' ? c.issue_status === 'resolved' : false)));

  // Cards: always the whole log, not the filtered view.
  const since = new Date(_qc.today + 'T12:00:00'); since.setDate(since.getDate() - 30);
  const recent = _qc.lots.filter(l => l.on_sheet && l.bake_date >= _localISODate(since));
  const done = recent.filter(l => l.checks > 0).length;
  const issues = _qc.checks.filter(open), holds = issues.filter(c => c.hold);
  const last = _qc.checks[0];
  const card = (label, val, sub, red) => `<div class="card" style="padding:16px 20px">
    <div style="color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.5px">${label}</div>
    <div style="font-size:28px;font-weight:700${red ? ';color:var(--red)' : ''}">${val}</div>
    <div style="color:var(--muted);font-size:12px">${sub}</div></div>`;
  document.getElementById('qc-cards').innerHTML =
    card('Lots baked, last 30 days', recent.length, 'from the production sheets')
    + card('Of those, checked', `${done} of ${recent.length}`, last ? `last check ${formatDate(last.date)}` : 'no checks logged yet')
    + card('Open issues', issues.length, issues.length ? 'listed below' : 'nothing open', issues.length > 0)
    + card('Lots on hold', new Set(holds.map(c => c.lot || c.id)).size, 'flag only, stock is not moved', holds.length > 0);
  const flag = document.getElementById('prod-view-flag');
  flag.style.display = issues.length ? '' : 'none';
  flag.textContent = issues.length;
  document.getElementById('qc-attention').innerHTML = issues.length ? `<div class="notice notice-amber" style="margin-bottom:20px">
    <strong>Open quality issues</strong><ul>${issues.map(c => {
      const lot = _qc.lots.find(l => l.lot === c.lot);
      const to = lot ? [...new Set(lot.shipments.map(s => `${_qcPlace(s.warehouse)}${s.po_number ? ' PO ' + s.po_number : ''}`))] : [];
      return `<li><a href="#" style="color:inherit" onclick="qcOpen('${escHtml(c.id)}');return false"><strong>${escHtml(c.lot || 'No lot number')}</strong></a> ${escHtml(c.variety)}: ${escHtml(c.issue_type)}, ${escHtml(c.severity.toLowerCase())}${c.hold ? ', <strong>on hold</strong>' : ''}${c.cases_affected ? `, ${c.cases_affected} cs` : ''}${to.length ? `. Went to ${escHtml(to.join('; '))}` : ''}</li>`;
    }).join('')}</ul></div>` : '';

  _qcLotPage = Math.max(0, Math.min(_qcLotPage, Math.ceil(lots.length / QC_PAGE) - 1));
  _qcCheckPage = Math.max(0, Math.min(_qcCheckPage, Math.ceil(checks.length / QC_PAGE) - 1));
  const dash = '<span style="color:var(--muted)">&mdash;</span>';
  document.getElementById('qc-lots').innerHTML = lots.length ? `<table class="ins-table">
    <thead><tr><th>Lot</th><th>Variety</th><th>Type</th><th>Baked</th><th style="text-align:right">Cases</th><th>Went to</th><th>Quality</th><th style="text-align:right">Score /20</th><th></th></tr></thead>
    <tbody>${lots.slice(_qcLotPage * QC_PAGE, (_qcLotPage + 1) * QC_PAGE).map(l => `<tr>
      <td style="font-family:ui-monospace,monospace;white-space:nowrap">${escHtml(l.lot)}${l.lot_date_odd ? ' <span class="badge badge-yellow" title="The date in this lot number does not match its production sheet">check number</span>' : ''}</td>
      <td style="font-weight:600">${escHtml(l.variety) || dash}</td><td>${escHtml(l.bake_type) || dash}</td>
      <td style="white-space:nowrap">${l.bake_date ? formatDate(l.bake_date) : dash}</td>
      <td style="text-align:right">${l.on_sheet ? Math.round(l.cases) : dash}</td>
      <td>${l.on_sheet ? l.shipments.map(s => `<div>${escHtml(_qcPlace(s.warehouse) || 'Not stated')}${s.po_number ? ` <span style="color:var(--muted)">PO ${escHtml(s.po_number)}</span>` : ''}</div>`).join('') : '<span style="color:var(--muted)">not on a production sheet</span>'}</td>
      <td>${_qcBadge(l.status)}</td>
      <td style="text-align:right">${l.avg_score === null ? dash : l.avg_score}</td>
      <td style="text-align:right"><button class="btn btn-ghost btn-sm" onclick="qcOpen(null,'${escHtml(l.lot)}')">Log check</button></td></tr>`).join('')}</tbody></table>`
    : '<div class="empty">No lots match.</div>';
  _qcPager('lots', _qcLotPage, lots.length);

  document.getElementById('qc-checks-sub').textContent = `${_qc.checks.length} logged`;
  document.getElementById('qc-checks').innerHTML = checks.length ? `<table class="ins-table">
    <thead><tr><th>Date</th><th>Lot</th><th>Variety</th><th>Color</th><th title="Appearance, crust, crumb, flavor">App / Crust / Crumb / Flavor</th><th style="text-align:right">Score</th><th style="text-align:right">Avg oz</th><th>Notes</th><th>By</th><th></th></tr></thead>
    <tbody>${checks.slice(_qcCheckPage * QC_PAGE, (_qcCheckPage + 1) * QC_PAGE).map(c => `<tr>
      <td style="white-space:nowrap">${formatDate(c.date)}${c.bake_time ? `<div style="color:var(--muted);font-size:11px">${escHtml(c.bake_time)}</div>` : ''}</td>
      <td style="font-family:ui-monospace,monospace">${escHtml(c.lot) || dash}</td>
      <td><span style="font-weight:600">${escHtml(c.variety)}</span><div style="color:var(--muted);font-size:11px">${escHtml(c.bake_type)}</div></td>
      <td>${escHtml(c.color) || dash}</td>
      <td style="white-space:nowrap">${['appearance', 'crust', 'crumb', 'flavor'].map(k => c[k] === null ? '&ndash;' : c[k]).join(' / ')}</td>
      <td style="text-align:right;font-weight:600">${c.score === null ? dash : c.score}</td>
      <td style="text-align:right">${c.avg_weight === null ? dash : c.avg_weight.toFixed(2)}</td>
      <td style="min-width:220px">${c.issue_type ? `${_qcBadge(c.hold ? 'hold' : c.issue_status === 'open' ? 'issue' : 'resolved')} <strong>${escHtml(c.issue_type)}</strong> ` : ''}${c.tag ? `<span class="badge badge-gray">${escHtml(c.tag)}</span> ` : ''}${escHtml(c.notes)}${c.action ? `<div style="color:var(--muted)">Done: ${escHtml(c.action)}</div>` : ''}</td>
      <td>${escHtml(c.reviewer) || dash}</td>
      <td><button class="btn btn-ghost btn-sm" onclick="qcOpen('${escHtml(c.id)}')">Edit</button></td></tr>`).join('')}</tbody></table>`
    : `<div class="empty">${_qc.checks.length ? 'No checks match.' : 'No checks yet. Import your spreadsheet or log the first one.'}</div>`;
  _qcPager('checks', _qcCheckPage, checks.length);
}

// ---- form ----
function qcOpen(id, lot) {
  if (!_qc) return;
  const c = _qc.choices;
  _qcEditing = id ? _qc.checks.find(x => x.id === id) || null : null;
  _qcRid = newRequestId();
  _qf('variety').innerHTML = _qcOpts(c.varieties, 'Choose');
  _qf('bake_type').innerHTML = _qcOpts(c.bake_types, 'Not set');
  _qf('bake_time').innerHTML = _qcOpts(c.bake_times, 'Not set');
  _qf('color').innerHTML = _qcOpts(c.colors, 'Not set');
  _qf('issue_type').innerHTML = _qcOpts(c.issue_types, 'No issue');
  _qf('severity').innerHTML = _qcOpts(c.severities);
  _qf('reviewers').innerHTML = _qcOpts(c.reviewers);
  ['appearance', 'crust', 'crumb', 'flavor'].forEach(k => {
    _qf(k).innerHTML = `<option value="">${k[0].toUpperCase() + k.slice(1)}</option>`
      + [5, 4, 3, 2, 1].map(n => `<option value="${n}">${k[0].toUpperCase() + k.slice(1)}: ${n}</option>`).join('');
  });
  const e = _qcEditing || { lot: lot || '', date: _qc.today, severity: 'Minor', issue_status: 'open' };
  QC_FIELDS.forEach(k => { _qf(k).value = e[k] === null || e[k] === undefined ? '' : e[k]; });
  if (!_qf('severity').value) _qf('severity').value = 'Minor';
  if (!_qf('issue_status').value) _qf('issue_status').value = 'open';
  _qf('weights').value = (e.weights || []).join(', ');
  _qf('hold').checked = !!e.hold;
  _qf('delete').style.visibility = _qcEditing ? 'visible' : 'hidden';
  document.getElementById('qc-title').textContent = _qcEditing ? 'Edit check' : 'Log a check';
  if (!_qcEditing) qcLotTyped();
  qcIssueToggle(); qcScore();
  document.getElementById('qc-modal').classList.add('open');
}

// The first four digits of a lot say which bagel it is.
function qcLotTyped() {
  const hit = _qc.choices.codes[_qf('lot').value.trim().slice(0, 4)];
  if (hit) { _qf('variety').value = hit.variety; _qf('bake_type').value = hit.bake_type; }
}
function qcIssueToggle() {
  _qf('issue').style.display = _qf('issue_type').value ? '' : 'none';
  const done = _qf('issue_status').value === 'resolved';
  _qf('hold-wrap').style.visibility = done ? 'hidden' : 'visible';
  if (done) _qf('hold').checked = false;
}
function qcScore() {
  const v = ['appearance', 'crust', 'crumb', 'flavor'].map(k => Number(_qf(k).value));
  _qf('score').textContent = v.every(Boolean) ? `\u2014 score ${v.reduce((a, b) => a + b, 0)} of 20` : '';
}

function qcSave() {
  return withBusy('qf-save', async () => {
    const body = { request_id: _qcRid, weights: _qf('weights').value, hold: !!_qf('issue_type').value && _qf('hold').checked,
                   tag: _qcEditing ? _qcEditing.tag || '' : '' };
    QC_FIELDS.forEach(k => { body[k] = _qf(k).value; });
    try {
      if (_qcEditing) await api('/api/quality/checks/' + encodeURIComponent(_qcEditing.id), 'PUT', body);
      else await api('/api/quality/checks', 'POST', body);
    } catch (e) { if (!(e && e.silent)) toast(errText(e), 'error'); return; }
    closeModal('qc-modal');
    toast('Check saved.');
    await loadQuality();
  });
}

function qcDelete() {
  if (!_qcEditing || !confirm('Delete this quality check? This cannot be undone here.')) return;
  return withBusy('qf-delete', async () => {
    try { await api('/api/quality/checks/' + encodeURIComponent(_qcEditing.id), 'DELETE'); }
    catch (e) { if (!(e && e.silent)) toast(errText(e), 'error'); return; }
    closeModal('qc-modal');
    toast('Check deleted.');
    await loadQuality();
  });
}

function qcImport(input) {
  const file = input.files && input.files[0];
  if (!file) return;
  return withBusy('qc-import-btn', async () => {
    try {
      const fd = new FormData();
      fd.append('file', file);
      const headers = Object.assign({}, authHeaders());
      delete headers['Content-Type'];              // the browser sets the boundary
      const r = await fetch('/api/quality/import', { method: 'POST', body: fd, headers, credentials: 'same-origin' });
      const d = await r.json().catch(() => ({}));
      if (!r.ok || !d.ok) throw new Error(d.error || `The import failed (${r.status}).`);
      toast(`${d.added} check${d.added === 1 ? '' : 's'} added${d.already_there ? `, ${d.already_there} already here` : ''}.`);
      if (d.problems.length) toast(`${d.problems.length} row(s) skipped. ${d.problems.slice(0, 3).join(' | ')}`, 'warn');
      await loadQuality();
    } catch (e) { toast(errText(e), 'error'); }
    finally { input.value = ''; }
  });
}
