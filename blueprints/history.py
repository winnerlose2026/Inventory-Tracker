"""History tab: months and years side by side (integrations/history_store.py)."""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from core import feed_health
from core.errors import _log_exc

history_bp = Blueprint("history", __name__)


@history_bp.route("/api/history")
def api_history():
    """?metric= &period=week|month|quarter|year &split=total|warehouse|variety|
    distributor &warehouse= &variety= &from= &to= . Read-only."""
    from integrations import history_store as hs
    a = request.args
    metric, period = a.get("metric") or "used", a.get("period") or "month"
    split = a.get("split") or "total"
    if metric not in hs.METRICS or period not in hs.PERIODS or split not in hs.SPLITS:
        return jsonify({"ok": False, "error": "unknown metric, period or split"}), 400
    since, until = a.get("from") or "", a.get("to") or ""
    if any(d and hs._day(d) != d for d in (since, until)):
        return jsonify({"ok": False, "error": "from / to must be YYYY-MM-DD"}), 400
    try:
        out = hs.query(metric, period, split, a.get("warehouse") or "",
                       a.get("variety") or "", since, until)
        label, unit = hs.METRICS[metric]
        return jsonify({"ok": True, "metric": metric, "label": label, "unit": unit,
                        "period": period, "split": split, "choices": hs.choices(), **out})
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "history")
        return jsonify({"ok": False, "error": "internal error"}), 500


@history_bp.route("/api/history/build", methods=["POST"])
def api_history_build():
    """Bring the history up to yesterday (scheduler.py, nightly)."""
    from integrations import history_store as hs
    try:
        res = hs.build()
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "history build")
        feed_health.record("history", False, "the build crashed (see server log)")
        return jsonify({"ok": False, "error": "internal error"}), 500
    for kind in hs.FLOW_KINDS:
        n = res["held"].get(kind)
        if n:
            feed_health.raise_issue(
                f"history-held:{kind}",
                f"{n} recent '{kind}' records are missing from their source file; "
                "the history kept them.")
        else:
            feed_health.clear_issue(f"history-held:{kind}")
    feed_health.record("history", True, f"through {res['through']}: {res['sku_days']} SKU-days, "
                                        f"{sum(res['flows'].values())} event rows")
    return jsonify(res)
