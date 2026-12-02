"""The Pending-POs UI answers the PO endpoints' "are you sure?" refusals.

blueprints/pos.py refuses some writes with a body the operator can act on:
  * 409 {freight_verified}   -> ask for a reason, re-send override_freight
  * 400 {needs_force}        -> show the warnings, "Save anyway?" -> force
  * 400 {needs_arrival_date} -> point at the Modify-PO arrival date field
and a successful write can carry a `note` (future arrival) or `warnings`
(on-hand clamped at zero). These used to surface as a generic error toast,
or not at all. Behaviour is checked by loading the real static/app.js into
the node vm harness from the frontend review.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "static" / "app.js"
INDEX = ROOT / "templates" / "index.html"
HARNESS = ROOT / "tests" / "fixtures" / "review_frontend" / "harness.js"

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="node not installed")


def run_js(tmp_path, scenario: str):
    sc = tmp_path / "scenario.js"
    sc.write_text(scenario)
    env = dict(os.environ, TZ="America/New_York")
    out = subprocess.run([NODE, str(HARNESS), str(APP_JS), str(sc)],
                         capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout)
    assert not (isinstance(data, dict) and "error" in data), data.get("error")
    return data


# Shared setup: records toasts / api calls / modal closes, and a fake
# Modify-PO modal. `answers` is a list of functions (payload) -> result or
# throw, consumed one per api() call.
SETUP = r"""
  const toasts = [], calls = [], closed = [];
  const ApiError = h.run('ApiError');
  const refuse = (status, body) => { throw new ApiError(body.error || 'no', status, body); };
  ctx.toast = (m, t) => toasts.push([t || 'success', m]);
  ctx.closeModal = id => closed.push(id);
  ctx.loadPendingPOs = async () => {};
  ctx.loadDashboard = () => {};
  let answers = [];
  ctx.api = async (url, method, body) => {
    calls.push({ url, body: JSON.parse(JSON.stringify(body)) });
    const f = answers.shift();
    if (!f) throw new Error('unexpected api call ' + url);
    return f(body);
  };
  function modal(status, arrival, ship) {
    const arr = {
      value: arrival || '', cls: new Set(), attrs: {}, focused: false, listeners: [],
      classList: { add: c => arr.cls.add(c), remove: c => arr.cls.delete(c) },
      setAttribute: (k, v) => { arr.attrs[k] = v; },
      removeAttribute: k => { delete arr.attrs[k]; },
      addEventListener: (ev, fn) => arr.listeners.push(fn),
      removeEventListener: () => {},
      focus: () => { arr.focused = true; },
    };
    const els = {
      'modify-po-status': { value: status },
      'modify-po-ship': { value: ship || '' },
      'modify-po-arrival': arr,
      'modify-po-arrival-group': { style: { display: 'none' } },
    };
    ctx.document = { getElementById: id => els[id] || null };
    return els;
  }
"""


def scenario(body: str) -> str:
    return "async function (ctx, h) {" + SETUP + body + "}"


# ---------------------------------------------------------------------------
# set-status (Modify PO)
# ---------------------------------------------------------------------------

def test_set_status_freight_refusal_asks_reason_and_resends(tmp_path):
    out = run_js(tmp_path, scenario(r"""
      h.run("modifyPoMap = {P1: {source: 'inventory', state: 'arrived', rolled: true, override: ''}}; modifySelectedPo = 'P1';");
      modal('in_transit');
      let asked = '';
      ctx.prompt = msg => { asked = msg; return '  invoice was for the wrong PO '; };
      answers = [
        () => refuse(409, { ok: false, freight_verified: true,
                            error: 'This PO is verified by a Lineage freight invoice.' }),
        () => ({ ok: true, moved_back_on_order: { cs: 40, onhand_removed_cs: 40,
                 warnings: ['Plain: only 10 of 40 cs were on hand'] } }),
      ];
      await ctx._saveModifyPO();
      return { calls, toasts, closed, asked };
    """))
    assert [c["url"] for c in out["calls"]] == ["/api/pending/set-status"] * 2
    assert "override_freight" not in out["calls"][0]["body"]
    assert out["calls"][1]["body"]["override_freight"] is True
    assert out["calls"][1]["body"]["reason"] == "invoice was for the wrong PO"
    assert out["calls"][1]["body"]["status"] == "in_transit"
    assert "freight invoice" in out["asked"] and "Why" in out["asked"]
    assert out["closed"] == ["modify-po-modal"]
    assert not any(t == "error" for t, _ in out["toasts"])
    assert any(t == "warn" and "only 10 of 40" in m for t, m in out["toasts"])


def test_set_status_freight_refusal_cancelled_keeps_modal_open(tmp_path):
    out = run_js(tmp_path, scenario(r"""
      h.run("modifyPoMap = {P1: {source: 'inventory', state: 'arrived', rolled: true, override: ''}}; modifySelectedPo = 'P1';");
      modal('open');
      ctx.prompt = () => null;
      answers = [() => refuse(409, { ok: false, freight_verified: true, error: 'verified' })];
      await ctx._saveModifyPO();
      return { calls, toasts, closed };
    """))
    assert len(out["calls"]) == 1
    assert out["closed"] == []
    assert not any(t == "error" for t, _ in out["toasts"])
    assert any(t == "info" and "Not saved" in m for t, m in out["toasts"])


def test_set_status_needs_arrival_date_flags_the_field(tmp_path):
    out = run_js(tmp_path, scenario(r"""
      h.run("modifyPoMap = {P1: {source: 'inventory', state: 'open', rolled: false, override: ''}}; modifySelectedPo = 'P1';");
      const els = modal('arrived', '');
      answers = [() => refuse(400, { ok: false, needs_arrival_date: true, pending_cs: 120,
                                     error: 'PO P1 still has 120 cs on order; marking it Arrived needs the arrival date' })];
      await ctx._saveModifyPO();
      const a = els['modify-po-arrival'];
      const flagged = { cls: [...a.cls], invalid: a.attrs['aria-invalid'], focused: a.focused,
                        group: els['modify-po-arrival-group'].style.display };
      a.listeners.forEach(f => f());          // typing a date clears the flag
      return { calls, toasts, closed, flagged, after: [...a.cls] };
    """))
    assert len(out["calls"]) == 1
    assert out["closed"] == []
    f = out["flagged"]
    assert f["cls"] == ["field-needs-attention"] and f["invalid"] == "true"
    assert f["focused"] is True and f["group"] == ""
    errs = [m for t, m in out["toasts"] if t == "error"]
    assert len(errs) == 1 and "120 cs on order" in errs[0] and "arrival date" in errs[0]
    assert not any("Save failed" in m for _, m in out["toasts"])
    assert out["after"] == []


def test_set_status_future_arrival_note_is_an_info_toast(tmp_path):
    out = run_js(tmp_path, scenario(r"""
      h.run("modifyPoMap = {P1: {source: 'inventory', state: 'open', rolled: false, override: ''}}; modifySelectedPo = 'P1';");
      modal('arrived', '2026-12-20');
      answers = [() => ({ ok: true, arrival_stamped_lines: 2, arrival_confirmed: false,
                          arrival_date: '2026-12-20',
                          note: 'arrival date is in the future: recorded as the expected arrival' })];
      await ctx._saveModifyPO();
      return { calls, toasts, closed };
    """))
    assert out["calls"][0]["body"]["arrival_date"] == "2026-12-20"
    assert ["info", "Arrival date is in the future: recorded as the expected arrival"] in out["toasts"]
    ok = [m for t, m in out["toasts"] if t == "success"]
    assert len(ok) == 1 and "on-hand updates now" not in ok[0] and "stays on order" in ok[0]
    assert out["closed"] == ["modify-po-modal"]


def test_set_status_needs_force_confirms_then_forces(tmp_path):
    out = run_js(tmp_path, scenario(r"""
      h.run("modifyPoMap = {P1: {source: 'inventory', state: 'open', rolled: false, override: ''}}; modifySelectedPo = 'P1';");
      modal('arrived', '2025-01-02');
      let shown = '';
      ctx.confirm = msg => { shown = msg; return true; };
      answers = [
        () => refuse(400, { ok: false, needs_force: true,
                            error: 'arrival_date 2025-01-02 is more than 60 days in the past -- check the year' }),
        () => ({ ok: true, arrival_stamped_lines: 1, arrival_confirmed: true, arrival_date: '2025-01-02' }),
      ];
      await ctx._saveModifyPO();
      return { calls, toasts, closed, shown };
    """))
    assert len(out["calls"]) == 2 and out["calls"][1]["body"]["force"] is True
    assert "2025-01-02 is more than 60 days" in out["shown"] and "Save anyway?" in out["shown"]
    assert out["closed"] == ["modify-po-modal"]


# ---------------------------------------------------------------------------
# arrived/adjust
# ---------------------------------------------------------------------------

def test_arrived_adjust_needs_force_shows_warnings_and_save_anyway(tmp_path):
    out = run_js(tmp_path, scenario(r"""
      let shown = '';
      ctx.confirm = msg => { shown = msg; return true; };
      answers = [
        () => refuse(400, { ok: false, needs_force: true, error: 'x',
                            warnings: ['ship_date 2062-01-05 is far in the future',
                                       'arrival_date is before ship_date'] }),
        () => ({ ok: true, po_number: 'P9', onhand_delta_cs: 0, changes: [], warnings: [] }),
      ];
      const r = await ctx._postArrivedAdjust({ po_number: 'P9', ship_date: '2062-01-05' });
      return { calls, toasts, shown, ok: !!(r && r.ok) };
    """))
    assert [c["body"].get("force") for c in out["calls"]] == [None, True]
    assert "2062-01-05 is far in the future" in out["shown"]
    assert "arrival_date is before ship_date" in out["shown"]
    assert "Save anyway?" in out["shown"]
    assert out["ok"] is True
    assert not any(t == "error" for t, _ in out["toasts"])


def test_arrived_adjust_needs_force_declined_does_not_resend(tmp_path):
    out = run_js(tmp_path, scenario(r"""
      ctx.confirm = () => false;
      answers = [() => refuse(400, { ok: false, needs_force: true,
                                     error: 'arrival_date 2025-01-02 is more than 60 days in the past' })];
      const r = await ctx._postArrivedAdjust({ po_number: 'P9', arrival_date: '2025-01-02' });
      return { calls, toasts, r };
    """))
    assert len(out["calls"]) == 1 and out["r"] is None
    assert not any(t == "error" for t, _ in out["toasts"])


def test_arrived_adjust_success_warnings_are_shown(tmp_path):
    out = run_js(tmp_path, scenario(r"""
      answers = [() => ({ ok: true, po_number: 'P9', onhand_delta_cs: -4, changes: [],
                          warnings: ['Plain: only 4 of 10 cs were on hand to take back -- on-hand stopped at 0'] })];
      await ctx._postArrivedAdjust({ po_number: 'P9', lines: [{ item_key: 'plain', qty: 0 }] });
      return { toasts };
    """))
    assert any(t == "success" and "P9" in m for t, m in out["toasts"])
    assert any(t == "warn" and "on-hand stopped at 0" in m for t, m in out["toasts"])


def test_arrived_adjust_freight_refusal_asks_reason(tmp_path):
    # The row's verified flag can be stale (invoice landed after render), so
    # the server's 409 is answered too, not only the pre-emptive prompt.
    out = run_js(tmp_path, scenario(r"""
      ctx.prompt = () => 'carrier re-dated the BOL';
      answers = [
        () => refuse(409, { ok: false, freight_verified: true, error: 'verified by a Lineage freight invoice' }),
        () => ({ ok: true, po_number: 'P9', onhand_delta_cs: 0, changes: [], warnings: [] }),
      ];
      await ctx.onArrivedPoAdjust('P9', 'ship_date', '2026-11-20', false);
      return { calls, toasts };
    """))
    assert len(out["calls"]) == 2
    b = out["calls"][1]["body"]
    assert b["override_freight"] is True and b["reason"] == "carrier re-dated the BOL"
    assert not any(t == "error" for t, _ in out["toasts"])


def test_arrived_adjust_other_refusal_still_an_error_toast(tmp_path):
    out = run_js(tmp_path, scenario(r"""
      answers = [() => refuse(404, { ok: false, error: 'No arrived lines found for this PO' })];
      const r = await ctx._postArrivedAdjust({ po_number: 'P9', arrival_date: '2026-11-20' });
      return { calls, toasts, r };
    """))
    assert out["r"] is None and len(out["calls"]) == 1
    assert ["error", "Adjust failed: No arrived lines found for this PO"] in out["toasts"]


# ---------------------------------------------------------------------------
# api() carries the refusal body, and the page styles the new toast kinds
# ---------------------------------------------------------------------------

def test_api_error_carries_status_and_body(tmp_path):
    out = run_js(tmp_path, r"""async function (ctx, h) {
      ctx.fetch = async () => ({
        status: 409, ok: false,
        headers: { get: () => 'application/json' },
        text: async () => JSON.stringify({ ok: false, freight_verified: true, error: 'verified' }),
      });
      try { await ctx.api('/api/pending/set-status', 'POST', { po_number: 'P1' }); return 'no throw'; }
      catch (e) { return { status: e.status, fv: e.body.freight_verified, msg: e.message }; }
    }""")
    assert out == {"status": 409, "fv": True, "msg": "verified"}


def test_index_styles_info_warn_toasts_and_flagged_field():
    html = INDEX.read_text()
    assert ".toast-msg.info" in html and ".toast-msg.warn" in html
    assert ".field-needs-attention" in html
    assert "Leave blank to only change the label" not in html
