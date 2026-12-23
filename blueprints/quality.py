"""Production lots and quality checks (integrations/quality_log.py)."""
from __future__ import annotations

import io
import uuid
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request, session

from core.errors import _log_exc
from core.util import business_today, with_data_lock
from integrations import quality_log as ql

quality_bp = Blueprint("quality", __name__)

MAX_UPLOAD = 5 * 1024 * 1024


def _load() -> list:
    import inventory_tracker as it
    rows = it._read_json(it.QC_LOG_FILE, [])
    return list(rows) if isinstance(rows, list) else []


def _save(rows: list) -> None:
    import inventory_tracker as it
    it._write_json(it.QC_LOG_FILE, rows)


def _who() -> str:
    return str(session.get("user") or "api")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@quality_bp.route("/api/quality")
def api_quality():
    """Every lot, every check, the form's choices."""
    try:
        from inventory_tracker import load_production
        log = _load()
        return jsonify({
            "ok": True, "today": business_today().isoformat(),
            "lots": ql.build_lots(load_production(), log),
            "checks": [ql.view(e) for e in sorted(
                log, key=lambda e: (e.get("date") or "", e.get("created_at") or ""),
                reverse=True)],
            "choices": {"varieties": ql.VARIETIES, "bake_times": ql.BAKE_TIMES,
                        "bake_types": ql.BAKE_TYPES, "colors": ql.COLORS,
                        "issue_types": ql.ISSUE_TYPES, "severities": ql.SEVERITIES,
                        "reviewers": sorted(set(ql.REVIEWERS)
                                            | {e["reviewer"] for e in log if e.get("reviewer")}),
                        "codes": {c: {"variety": v, "bake_type": t} for t, m in
                                  (("ParBake", ql.HH_MFG_CODE_TO_VARIETY),
                                   ("Full Bake", ql.FULL_BAKE_CODES)) for c, v in m.items()}},
        })
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "quality")
        return jsonify({"ok": False, "error": "internal error"}), 500


def _entry_from_request():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return None, (jsonify({"ok": False, "error": "a JSON body is required"}), 400)
    e, errors = ql.clean_entry(body, business_today())
    if errors:
        msg = "; ".join(errors)
        return None, (jsonify({"ok": False, "error": msg[:1].upper() + msg[1:] + "."}), 400)
    return e, None


@quality_bp.route("/api/quality/checks", methods=["POST"])
@with_data_lock
def api_quality_add():
    e, bad = _entry_from_request()
    if bad:
        return bad
    rows = _load()
    # A double click or a retry sends the same request_id: answer with the
    # check it already made.
    rid = str((request.get_json(silent=True) or {}).get("request_id") or "")[:64]
    if rid:
        for r in rows:
            if r.get("request_id") == rid:
                return jsonify({"ok": True, "check": ql.view(r), "repeat": True})
    e.update(id=uuid.uuid4().hex[:16], source="app", created_at=_now(), created_by=_who(),
             request_id=rid)
    rows.append(e)
    _save(rows)
    return jsonify({"ok": True, "check": ql.view(e)})


@quality_bp.route("/api/quality/checks/<check_id>", methods=["PUT"])
@with_data_lock
def api_quality_edit(check_id):
    e, bad = _entry_from_request()
    if bad:
        return bad
    rows = _load()
    for i, r in enumerate(rows):
        if r.get("id") != check_id:
            continue
        new = dict(r, **e, updated_at=_now(), updated_by=_who())
        if e["issue_status"] == "resolved":
            if r.get("issue_status") != "resolved":
                new.update(resolved_at=_now(), resolved_by=_who())
        else:
            new.pop("resolved_at", None)
            new.pop("resolved_by", None)
        rows[i] = new
        _save(rows)
        return jsonify({"ok": True, "check": ql.view(new)})
    return jsonify({"ok": False, "error": "That check no longer exists."}), 404


@quality_bp.route("/api/quality/checks/<check_id>", methods=["DELETE"])
@with_data_lock
def api_quality_delete(check_id):
    rows = _load()
    keep = [r for r in rows if r.get("id") != check_id]
    if len(keep) == len(rows):
        return jsonify({"ok": False, "error": "That check no longer exists."}), 404
    _save(keep)
    return jsonify({"ok": True, "deleted": check_id})


@quality_bp.route("/api/quality/import", methods=["POST"])
def api_quality_import():
    """The QC spreadsheet as multipart ``file``. ?dry_run=1 only reports.
    Rows already imported are skipped, so the same file can be sent again."""
    from inventory_tracker import data_lock
    up = request.files.get("file")
    raw = up.read(MAX_UPLOAD + 1) if up else b""
    if not raw:
        return jsonify({"ok": False, "error": "Choose the quality log spreadsheet first."}), 400
    if len(raw) > MAX_UPLOAD:
        return jsonify({"ok": False, "error": "That file is over 5 MB."}), 413
    try:
        entries, problems = ql.read_workbook(io.BytesIO(raw), business_today())
    except Exception as exc:  # noqa: BLE001 -- not a workbook, or a damaged one
        _log_exc(exc, "quality import")
        return jsonify({"ok": False, "error": "That file could not be read as an .xlsx spreadsheet."}), 400
    dry = (request.args.get("dry_run") or "").lower() in ("1", "true", "yes")
    with data_lock():
        rows = _load()
        have = {r.get("id") for r in rows}
        new = [e for e in entries if e["id"] not in have]
        if new and not dry:
            for e in new:
                e.update(created_at=_now(), created_by=_who())
            _save(rows + new)
    return jsonify({"ok": True, "dry_run": dry, "rows_read": len(entries), "added": len(new),
                    "already_there": len(entries) - len(new), "problems": problems[:50]})
