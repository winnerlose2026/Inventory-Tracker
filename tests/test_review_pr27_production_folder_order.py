"""The production mailbox scan skips Sent/Drafts/Deleted/Junk BEFORE the
sender check, so a sent copy never raises production-sender-refused
(f-ee14e4fb)."""
import json

from core import feed_health


def _run(monkeypatch, msgs, excluded):
    import blueprints.production as bp
    from app import app
    from integrations.email_scanner import EmailInboxClient
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com")
    monkeypatch.setenv("INVENTORY_API_TOKEN", "k")
    monkeypatch.delenv("PRODUCTION_SENDERS", raising=False)
    monkeypatch.setattr(EmailInboxClient, "_ms365_token", lambda self: "tok")
    monkeypatch.setattr(bp, "_excluded_folder_ids", lambda c, t, u: set(excluded))
    monkeypatch.setattr(bp, "_graph_page", lambda url, token, **kw: {"value": msgs})
    monkeypatch.setattr(EmailInboxClient, "_graph_get",
                        lambda self, url, token: (json.dumps({"value": []}).encode(), {}))
    with app.test_request_context(json={"dry_run": True},
                                  headers={"X-Inventory-Token": "k"}):
        return bp.api_production_scan().get_json()


def _msg(i, sender, folder):
    return {"id": f"m{i}", "subject": "Daily Production",
            "from": {"emailAddress": {"address": sender}},
            "receivedDateTime": "2026-11-30T12:00:00Z",
            "internetMessageId": f"<p{i}>", "parentFolderId": folder}


def test_sent_copy_from_unlisted_sender_raises_nothing(monkeypatch):
    out = _run(monkeypatch, [_msg(1, "jd@hhbagels.com", "SENT-ID"),
                             _msg(2, "spam@x.example", "JUNK-ID")],
               {"SENT-ID", "JUNK-ID"})
    assert out["messages_qualifying"] == 0
    assert not [k for k in feed_health.snapshot()["issues"]
                if k.startswith("production-sender-refused:")]


def test_inbox_mail_from_unlisted_sender_still_raises(monkeypatch):
    _run(monkeypatch, [_msg(1, "someone@hhbagels.com", "INBOX")], {"SENT-ID"})
    assert "production-sender-refused:someone@hhbagels.com" in feed_health.snapshot()["issues"]


def test_excluded_folder_ids_takes_junk_when_it_resolves():
    import blueprints.production as bp

    class C:
        def _graph_get(self, url, token):
            name = url.split("/mailFolders/")[1].split("?")[0]
            if name == "outbox":
                raise OSError("no outbox")
            return json.dumps({"id": name.upper()}).encode(), {}
    assert bp._excluded_folder_ids(C(), "t", "u") == {
        "SENTITEMS", "DRAFTS", "DELETEDITEMS", "JUNKEMAIL"}
