"""Weekly Usage tab: our count-derived usage next to the reps' figures
(integrations/own_usage.py). Read-only, bar the one import of older counts."""
from __future__ import annotations

import copy

from flask import Blueprint, jsonify, request

from core.auth import admin_required
from core.cache import _AGG_CACHE, _data_sig
from core.errors import _log_exc
from core.util import business_now, with_data_lock

usage_check_bp = Blueprint("usage_check", __name__)


@usage_check_bp.route("/api/usage/own-weekly")
def api_usage_own_weekly():
    """?weeks=4..26 (default 12)."""
    try:
        from inventory_tracker import (load_count_history, load_inventory,
                                       load_inventory_audit, load_usage, merge_count_rows)
        from integrations.own_usage import build_report
        try:
            weeks = max(4, min(26, int(request.args.get("weeks", 12))))
        except (TypeError, ValueError):
            weeks = 12
        now = business_now()
        sig = (now.date().isoformat(), weeks) + _data_sig(
            "inventory.json", "usage.json", "inventory_audit.json", "count_history.json")
        hit = _AGG_CACHE.get("own-weekly-usage")
        if hit and hit[0] == sig:
            return jsonify(hit[1])
        hist = copy.deepcopy(load_count_history())
        merge_count_rows(hist, load_inventory_audit(0))
        out = {"ok": True, **build_report(load_inventory(), load_usage(), hist, now, weeks)}
        _AGG_CACHE["own-weekly-usage"] = (sig, out)
        return jsonify(out)
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "own weekly usage")
        return jsonify({"ok": False, "error": "internal error"}), 500


@usage_check_bp.route("/api/admin/count-history/import", methods=["POST"])
@admin_required
@with_data_lock
def api_count_history_import():
    """Add older counts from saved audit snapshots to the permanent history.
    Body: {"entries": [audit rows], "dry_run": bool (default true)}. Only adds;
    a count already there is left alone, and on-hand is never touched."""
    from inventory_tracker import (add_count_history, load_count_history,
                                   load_inventory_audit, merge_count_rows)
    body = request.get_json(silent=True) or {}
    entries = body.get("entries")
    if not isinstance(entries, list):
        return jsonify({"ok": False, "error": "entries must be a list"}), 400
    rows = entries + load_inventory_audit(0)
    dry = body.get("dry_run", True) is not False
    added = (merge_count_rows(copy.deepcopy(load_count_history()), rows) if dry
             else add_count_history(rows))
    return jsonify({"ok": True, "dry_run": dry, "added": added})
