"""Regression tests for the frontend review fixes (static/app.js, index.html).

The repo has no JS test runner, so behavioural checks load the real
static/app.js into a node vm with a permissive fake DOM
(tests/fixtures/review_frontend/harness.js) and call its functions; the
rest are source-level checks. Node runs with TZ=America/New_York so the
UTC-vs-local date bugs reproduce.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "static" / "app.js"
INDEX = ROOT / "templates" / "index.html"
HARNESS = ROOT / "tests" / "fixtures" / "review_frontend" / "harness.js"
VENDOR_CHART = ROOT / "static" / "vendor" / "chart.umd.min.js"
# sha256 of chart.js@4.4.0 dist/chart.umd.js from the npm registry tarball
# (tarball sha512 matched the registry's dist.integrity when vendored).
CHART_SHA256 = "321e3a3fa98da4aaa957d10be57cbb514de0989eed8f9d726b5d05902cd01904"

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE, reason="node not installed")


@pytest.fixture
def client(monkeypatch):
    """A logged-in browser session (index.html and /static/ are gated)."""
    monkeypatch.setenv("INVENTORY_USERNAMES", "jd")
    monkeypatch.setenv("INVENTORY_PASSWORD", "pw")
    import app as app_module
    from core import auth
    app_module.app.config["TESTING"] = True
    c = app_module.app.test_client()
    with c.session_transaction() as sess:
        sess["user"] = "jd"
        sess["pwv"] = auth.password_version()
    return c


def _js() -> str:
    return APP_JS.read_text()


def run_js(tmp_path, scenario: str, now: str = None):
    sc = tmp_path / "scenario.js"
    sc.write_text(scenario)
    args = [NODE, str(HARNESS), str(APP_JS), str(sc)]
    if now:
        args.append(now)
    env = dict(os.environ, TZ="America/New_York")
    out = subprocess.run(args, capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout)
    assert not (isinstance(data, dict) and "error" in data), data.get("error")
    return data


# ---------------------------------------------------------------------------
# 1. Arrived-PO date inputs commit on blur / Enter only, with a year guard
# ---------------------------------------------------------------------------

def test_po_date_inputs_have_no_onchange_commit():
    js = _js()
    # The pending-row date inputs are all built by _poDateInputHtml now.
    assert "onchange=\"onArrivedPoAdjust" not in js
    assert "onchange=\"${onChange}\"" not in js
    assert re.search(r'<input type="date"[^`]*onchange', js) is None


@needs_node
def test_po_date_input_html_commits_on_blur_not_change(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      return ctx._poDateInputHtml('2026-11-30', 'Landed', "v => onArrivedPoAdjust('PO1', 'arrival_date', v, false)");
    }""")
    assert "onchange" not in out
    assert "onblur=\"_commitPoDateInput(this, v => onArrivedPoAdjust('PO1', 'arrival_date', v, false))\"" in out
    assert "event.key==='Enter'" in out
    assert 'data-orig="2026-11-30"' in out


@needs_node
def test_commit_po_date_input_guards(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      const toasts = []; ctx.toast = (m, t) => toasts.push([m, t]);
      const posts = [];
      const mk = (value, orig, extra) => Object.assign(
        { value, dataset: { orig }, validity: { badInput: false } }, extra || {});
      const res = {};
      // half-typed year: Chromium reports 0202-11-30 as a valid date
      let el = mk('0202-11-30', '2026-11-30');
      res.halfYear = ctx._commitPoDateInput(el, v => posts.push(v));
      res.halfYearRestored = el.value;
      // far future typo
      el = mk('2062-11-30', '2026-11-30');
      res.future = ctx._commitPoDateInput(el, v => posts.push(v));
      // unchanged
      el = mk('2026-11-30', '2026-11-30');
      res.unchanged = ctx._commitPoDateInput(el, v => posts.push(v));
      // incomplete (badInput) and empty-not-allowed
      el = mk('', '2026-11-30', { validity: { badInput: true } });
      res.bad = ctx._commitPoDateInput(el, v => posts.push(v));
      el = mk('', '2026-11-30');
      res.emptyArrived = ctx._commitPoDateInput(el, v => posts.push(v));
      // empty allowed (clearing an open PO's ship date)
      el = mk('', '2026-11-30'); el.dataset.allowEmpty = '1';
      res.emptyAllowed = ctx._commitPoDateInput(el, v => posts.push(v));
      // valid change, then a second blur with the same value
      el = mk('2026-12-02', '2026-11-30');
      res.valid = ctx._commitPoDateInput(el, v => posts.push(v));
      res.again = ctx._commitPoDateInput(el, v => posts.push(v));
      // next year is fine (now = 2026-12-01)
      el = mk('2027-01-03', '2026-12-30');
      res.nextYear = ctx._commitPoDateInput(el, v => posts.push(v));
      return { res, posts, toasts: toasts.length };
    }""", now="2026-12-01T12:00:00")
    r = out["res"]
    assert r["halfYear"] is False and r["halfYearRestored"] == "2026-11-30"
    assert r["future"] is False
    assert r["unchanged"] is False
    assert r["bad"] is False
    assert r["emptyArrived"] is False
    assert r["emptyAllowed"] is True
    assert r["valid"] is True and r["again"] is False
    assert r["nextYear"] is True
    assert out["posts"] == ["", "2026-12-02", "2027-01-03"]
    assert out["toasts"] == 3   # 0202, 2062, incomplete


# ---------------------------------------------------------------------------
# 2. Chart.js is vendored, not loaded from a CDN
# ---------------------------------------------------------------------------

def test_chartjs_is_vendored_and_pinned():
    html = INDEX.read_text()
    assert "cdn.jsdelivr.net" not in html
    assert "filename='vendor/chart.umd.min.js'" in html
    data = VENDOR_CHART.read_bytes()
    assert data.startswith(b"/*!\n * Chart.js v4.4.0")
    assert hashlib.sha256(data).hexdigest() == CHART_SHA256


def test_index_renders_vendored_chart(client):
    r = client.get("/")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "/static/vendor/chart.umd.min.js" in body
    assert "cdn.jsdelivr.net" not in body


def test_vendored_chart_is_served(client):
    r = client.get("/static/vendor/chart.umd.min.js")
    assert r.status_code == 200
    assert hashlib.sha256(r.get_data()).hexdigest() == CHART_SHA256


# ---------------------------------------------------------------------------
# 3 / 11. Stale responses are dropped
# ---------------------------------------------------------------------------

@needs_node
def test_production_summary_drops_stale_response(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      const calls = [], painted = [];
      ctx.api = () => { const d = h.deferred(); calls.push(d); return d.p; };
      ctx.renderProductionSummary = d => painted.push(d.tag);
      ctx.renderProductionHealth = () => {};
      const a = ctx.loadProductionSummary();
      const b = ctx.loadProductionSummary();
      calls[1].resolve({ tag: 'new' }); await b;
      calls[0].resolve({ tag: 'old' }); await a;
      return painted;
    }""")
    assert out == ["new"]


@needs_node
def test_order_plan_drops_stale_response(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      const calls = [], painted = [];
      ctx.api = () => { const d = h.deferred(); calls.push(d); return d.p; };
      ctx.renderPlanLoad = r => painted.push(r.tag);
      ctx.renderPlanSchedule = ctx.renderPlanOrders = ctx.renderPlanCompare = () => {};
      const a = ctx.loadOrderPlan();
      const b = ctx.loadOrderPlan();
      calls[1].resolve({ tag: 'new' }); await b;
      calls[0].resolve({ tag: 'old' }); await a;
      return { painted, planData: h.run('_planData.tag') };
    }""")
    assert out == {"painted": ["new"], "planData": "new"}


@needs_node
def test_traceability_and_freight_drop_stale_responses(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      const calls = [];
      ctx.api = () => { const d = h.deferred(); calls.push(d); return d.p; };
      ctx.renderTraceResults = () => {};
      const a = ctx.runTraceabilitySearch();
      const b = ctx.runTraceabilitySearch();
      calls[1].resolve({ records: ['new'] }); await b;
      calls[0].resolve({ records: ['old'] }); await a;
      const trace = h.run('_traceLastResults');
      ctx.renderFreight = () => {};
      const c = ctx.loadFreight();
      const d = ctx.loadFreight();
      calls[3].resolve({ invoices: [{ id: 'new' }] }); await d;
      calls[2].resolve({ invoices: [{ id: 'old' }] }); await c;
      return { trace, freight: h.run('_freightAllInvoices.map(r => r.id)') };
    }""")
    assert out == {"trace": ["new"], "freight": ["new"]}


@needs_node
def test_toast_sales_drops_stale_response(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      const calls = [];
      ctx.ensureToastLocationDropdown = async () => {};
      ctx.api = () => { const d = h.deferred(); calls.push(d); return d.p; };
      const container = { innerHTML: '', querySelector: () => null };
      const subtitle = { textContent: '', innerHTML: '' };
      ctx.document = { getElementById: id =>
        id === 'toast-sales-container' ? container
        : id === 'toast-sales-subtitle' ? subtitle : { value: '' } };
      const a = ctx.loadToastSales();
      await h.tick();
      const b = ctx.loadToastSales();
      await h.tick();
      const bucket = tag => ({ buckets: [{ label: tag, items: [], total_gross: 0, item_count: 0 }] });
      calls[1].resolve(bucket('NEWBUCKET')); await b;
      calls[0].resolve(bucket('OLDBUCKET')); await a;
      return container.innerHTML;
    }""")
    assert "NEWBUCKET" in out and "OLDBUCKET" not in out


@needs_node
def test_plh_chart_drops_stale_paint_and_caps_retries(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      const calls = [], painted = [];
      ctx.api = () => { const d = h.deferred(); calls.push(d); return d.p; };
      ctx.renderPlhChart = d => painted.push(d.tag);
      ctx.renderPlhSummary = ctx.renderPlhWindowNav = () => {};
      const canvas = { clientWidth: 400 };
      ctx.document = { getElementById: () => canvas };
      ctx.Chart = function () {};
      const a = ctx.loadPlhChart();
      const b = ctx.loadPlhChart();
      calls[0].resolve({ tag: 'old', buckets: [] }); await a;
      calls[1].resolve({ tag: 'new', buckets: [] }); await b;
      // run queued frames
      let guard = 0;
      while (ctx.__timers.length && guard++ < 1000) ctx.__timers.shift()();
      const stalePaint = painted.slice();
      // Chart.js missing: paint must give up instead of retrying forever.
      delete ctx.Chart;
      const c = ctx.loadPlhChart();
      calls[2].resolve({ tag: 'never', buckets: [] }); await c;
      let spins = 0;
      while (ctx.__timers.length && spins < 10000) { spins++; ctx.__timers.shift()(); }
      return { stalePaint, spins, pending: ctx.__timers.length };
    }""")
    assert out["stalePaint"] == ["new"]
    assert out["pending"] == 0
    assert out["spins"] <= 51


# ---------------------------------------------------------------------------
# 4 / 5. Local calendar dates, not UTC
# ---------------------------------------------------------------------------

def test_no_utc_today_left():
    js = _js()
    hits = [ln for ln in js.splitlines()
            if "toISOString().slice(0, 10)" in ln and not ln.lstrip().startswith("//")]
    # Only the freight week bucket, which builds its Date in UTC on purpose.
    assert len(hits) == 1, hits
    assert "new Date(sd + \"T00:00:00Z\")" in js


@needs_node
def test_local_iso_date_after_7pm_eastern(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      return {
        today: ctx._localISODate(),
        anchor: h.run('toastSalesAnchor'),
        restockWin: (h.run("restockPeriod = 'week'; restockRefDate = '2026-12-01'; _restockWindow()")),
      };
    }""", now="2026-12-01T20:30:00")   # local NY time; UTC is already 12-02
    assert out["today"] == "2026-12-01"
    assert out["anchor"] == "2026-12-01"
    assert out["restockWin"] == ["2026-11-30", "2026-12-06"]


@needs_node
def test_po_arrival_and_overdue_use_local_days(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      const now = new ctx.Date();   // the app's (fixed) clock
      return {
        arrivedTomorrow: ctx._isPoArrived({ arrival_date: '2026-12-02' }, now),
        arrivedToday: ctx._isPoArrived({ arrival_date: '2026-12-01' }, now),
        arrivedLaterToday: ctx._isPoArrived({ arrival_date: '2026-12-01T22:00:00' }, now),
        badgeToday: ctx._poStatusBadge('pending', '2026-11-25', '2026-12-01', ''),
        badgeTomorrow: ctx._poStatusBadge('pending', '2026-11-25', '2026-12-02', ''),
        badgeYesterday: ctx._poStatusBadge('pending', '2026-11-25', '2026-11-30', ''),
      };
    }""", now="2026-12-01T20:30:00")
    assert out["arrivedTomorrow"] is False      # UTC parse said True after 7pm
    assert out["arrivedToday"] is True
    assert out["arrivedLaterToday"] is False
    assert "overdue" not in out["badgeToday"]
    assert "overdue" not in out["badgeTomorrow"]
    assert "overdue" in out["badgeYesterday"]


def test_production_status_overdue_uses_local_day():
    js = _js()
    assert "new Date(trigger) < new Date()" not in js
    assert "new Date(trig) < new Date()" not in js


# ---------------------------------------------------------------------------
# 6. Grouped Usage Log Reverse sends the row identity and hides on PO rows
# ---------------------------------------------------------------------------

@needs_node
def test_activity_action_cell_shared(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      return {
        manual: ctx._activityActionHtml({ timestamp: '2026-11-30T10:00:00', item_key: 'plain|ocala', amount: 3, source: 'manual' }),
        po: ctx._activityActionHtml({ timestamp: '2026-11-30T10:00:00', item_key: 'plain|ocala', amount: -56, po_number: '4500123' }),
        rollover: ctx._activityActionHtml({ timestamp: 't', source: 'on_order_rollover' }),
        reversed: ctx._activityActionHtml({ timestamp: 't', reversed: true }),
      };
    }""")
    assert "reverseActivity('2026-11-30T10:00:00', 'plain|ocala', 3, '')" in out["manual"]
    for k in ("po", "rollover", "reversed"):
        assert "reverseActivity" not in out[k]
    js = _js()
    assert "reverseActivity('${escAttr(e.timestamp)}')\"" not in js
    assert len(re.findall(r"= _activityActionHtml\(e\);", js)) == 2


# ---------------------------------------------------------------------------
# 7. escHtml (not escAttr) in plain attributes
# ---------------------------------------------------------------------------

def test_no_escattr_in_plain_attributes():
    js = _js()
    assert 'title="${escAttr(' not in js
    assert "data-po=\"${po}\"" not in js
    assert re.search(r'data-[a-z-]+="\$\{escAttr\(', js) is None
    for line in js.splitlines():
        if re.search(r"const (tip|quote) = escAttr\(", line):
            pytest.fail("title text built with escAttr: " + line.strip())


@needs_node
def test_arrived_qty_inputs_match_po_with_apostrophe(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      return ctx._poItemsCellEditableHtml({ po_number: "O'HARE-1",
        lines: [{ variety: 'Plain', qty: 5, item_key: 'k1' }] });
    }""")
    assert 'data-po="O\'HARE-1"' in out
    assert "saveArrivedPoQtys('O\\'HARE-1')" in out


# ---------------------------------------------------------------------------
# 8. Pending POs headers sort
# ---------------------------------------------------------------------------

@needs_node
def test_pending_sort_headers_cycle(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      let renders = 0; ctx.renderPendingPOs = () => { renders++; };
      const seen = [];
      const s = () => seen.push(h.run('[pendingSortKey, pendingSortDir]'));
      ctx.onPendingSortClick('total_cs'); s();
      ctx.onPendingSortClick('total_cs'); s();
      ctx.onPendingSortClick('total_cs'); s();
      ctx.onPendingSortClick('po_number'); s();
      // wiring
      const ths = [{ dataset: { sort: 'eta' }, style: {}, addEventListener(t, f) { this.f = f; } }];
      const head = { dataset: {}, querySelectorAll: () => ths };
      ctx.document = { getElementById: () => head };
      ctx._wirePendingSortHeaders(); ctx._wirePendingSortHeaders();
      ths[0].f(); s();
      return { seen, renders, wired: head.dataset.sortWired };
    }""")
    assert out["seen"] == [["total_cs", 1], ["total_cs", -1], [None, 0], ["po_number", 1], ["eta", 1]]
    assert out["renders"] == 5
    assert out["wired"] == "1"
    assert "_wirePendingSortHeaders();" in _js().split("function renderPendingPOs() {", 1)[1][:200]


# ---------------------------------------------------------------------------
# 9 / 10. Production tab
# ---------------------------------------------------------------------------

@needs_node
def test_production_warehouse_filter_rebuilt_each_load(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      const sel = { _opts: [], _v: '',
        set innerHTML(s) {
          this._opts = [...s.matchAll(/<option(?: value="([^"]*)")?>([^<]*)<[/]option>/g)]
            .map(m => m[1] !== undefined ? m[1] : m[2]);
          this._v = ''; },
        get innerHTML() { return ''; },
        get options() { return this._opts; },
        get value() { return this._v; },
        set value(v) { this._v = this._opts.includes(v) ? v : ''; } };
      ctx.document = { getElementById: id => id === 'prod-filter-warehouse' ? sel : null };
      ctx.ensureWarehouses = async () => {};
      ctx._buildProdPoLookup = () => ({});
      ctx.renderProductionDetail = () => {};
      ctx.loadProductionSummary = async () => {};
      let recs = [{ warehouse: 'Ocala' }];
      ctx.api = async url => url === '/api/production' ? recs : { pos: [] };
      const soft = () => () => null;
      await ctx._loadProduction(soft);
      const first = sel._opts.slice();
      sel.value = 'Ocala';
      recs = [{ warehouse: 'Ocala' }, { warehouse: 'Zebulon' }];
      await ctx._loadProduction(soft);
      const second = sel._opts.slice(), kept = sel.value;
      // Same count, different set: Punta Gorda's first sheet replaces Zebulon.
      recs = [{ warehouse: 'Ocala' }, { warehouse: 'Punta Gorda' }];
      await ctx._loadProduction(soft);
      return { first, second, kept, third: sel._opts };
    }""")
    assert out["first"] == ["", "Ocala"]
    assert out["second"] == ["", "Ocala", "Zebulon"]
    assert out["kept"] == "Ocala"
    assert out["third"] == ["", "Ocala", "Punta Gorda"]


def test_production_detail_null_variety_and_indicator():
    js = _js()
    body = js.split("function renderProductionDetail() {", 1)[1].split("\n}\n", 1)[0]
    assert "a.variety.localeCompare" not in body
    assert "(a.variety || '').localeCompare(b.variety || '')" in body
    assert "updateSortIndicators('pending-tbody')" not in body


# ---------------------------------------------------------------------------
# 12. Dead code
# ---------------------------------------------------------------------------

def test_dead_code_removed():
    js = _js()
    assert "renderSyncReport" not in js
    assert "'distributors'" not in js
    assert "sr.ok === false" not in js
    assert "Failed to update ship date" not in js


@needs_node
def test_show_page_without_click_event(tmp_path):
    out = run_js(tmp_path, """async function (ctx, h) {
      const cls = () => { const s = new Set(); return { add: c => s.add(c), remove: c => s.delete(c), contains: c => s.has(c), s }; };
      const page = { classList: cls() }, nav = { classList: cls() };
      ctx.document = {
        querySelectorAll: () => [], querySelector: q => q.includes("showPage('usage')") ? nav : null,
        getElementById: id => id === 'page-usage' ? page : null };
      ctx.refresh = () => {};
      ctx.event = undefined;
      ctx.showPage('usage');
      return { page: page.classList.contains('active'), nav: nav.classList.contains('active') };
    }""")
    assert out == {"page": True, "nav": True}
