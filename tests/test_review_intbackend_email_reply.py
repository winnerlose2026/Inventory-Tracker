"""/api/email/send for API-key callers (int-backend follow-up):

* The Chefs Warehouse ETA-replies task replies to the NEWEST message in a PO
  thread, often JD's own mail to MFiltidor@chefswarehouse.com. That reply must
  be allowed; internal-only mail (jd@ -> gabo@) must still be refused.
* The Mon/Tue chaser (new mail, "from": jd@hhbagels.com, no reply_to) still
  sends with Sent Items forced on.
"""
import json

import pytest

from integrations import email_scanner as ES
from ingest_fakes import isolate

H = {"X-Inventory-Token": "tok"}
DRAFT = {"id": "draft1", "body": {"contentType": "html", "content": "<body>q</body>"}}


class _Resp:
    status = 200

    def __init__(self, data=b""):
        self._d = data

    def read(self):
        return self._d

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _ea(a):
    return {"emailAddress": {"address": a}}


@pytest.fixture
def mail(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com")
    for k in ("MS365_SEND_AS", "EMAIL_SEND_ALLOWED_FROM", "EMAIL_SEND_ALLOWED_DOMAINS",
              "INVENTORY_API_TOKENS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(ES.EmailInboxClient, "_ms365_token", lambda self: "t")
    state = {"calls": [], "orig": {}}

    def urlopen(req, timeout=30):
        body = json.loads(req.data.decode()) if req.data else None
        state["calls"].append((req.get_method(), req.full_url, body))
        if req.full_url.endswith("/createReply"):
            return _Resp(json.dumps(DRAFT).encode())
        if req.get_method() == "GET":
            return _Resp(json.dumps(state["orig"]).encode())
        return _Resp()
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    from app import app
    app.config["TESTING"] = True
    return app.test_client(), state


def _reply(**extra):
    body = {"to": ["MFiltidor@chefswarehouse.com"], "html": "<p>ETA 11/27</p>",
            "reply_to_message_id": "orig1"}
    body.update(extra)
    return body


def test_key_may_reply_to_jds_own_message_to_chefs_warehouse(mail):
    c, st = mail
    st["orig"] = {"from": _ea("jd@hhbagels.com"),
                  "toRecipients": [_ea("MFiltidor@chefswarehouse.com")],
                  "ccRecipients": [_ea("isaiah@hhbagels.com")]}
    r = c.post("/api/email/send", headers=H, json=_reply())
    d = r.get_json()
    assert r.status_code == 200 and d["sent"] is True and d["threaded"] is True
    assert any(u.endswith("/createReply") for _, u, _ in st["calls"])
    get = [u for m, u, _ in st["calls"] if m == "GET"][0]
    assert "toRecipients" in get and "ccRecipients" in get


def test_key_may_reply_to_own_message_with_partner_only_in_cc(mail):
    c, st = mail
    st["orig"] = {"from": _ea("jd@hhbagels.com"),
                  "toRecipients": [_ea("isaiah@hhbagels.com")],
                  "ccRecipients": [_ea("rep@usfoods.com")]}
    assert c.post("/api/email/send", headers=H, json=_reply()).get_json()["sent"] is True


def test_key_cannot_reply_to_internal_only_message(mail):
    c, st = mail
    st["orig"] = {"from": _ea("jd@hhbagels.com"),
                  "toRecipients": [_ea("gabo@hhbagels.com")],
                  "ccRecipients": [_ea("isaiah@hhbagels.com")]}
    r = c.post("/api/email/send", headers=H, json=_reply())
    assert r.status_code == 400 and r.get_json()["ok"] is False
    assert not any(u.endswith("/createReply") for _, u, _ in st["calls"])


def test_key_cannot_reply_to_unknown_outside_sender(mail):
    c, st = mail
    st["orig"] = {"from": _ea("someone@gmail.com"),
                  "toRecipients": [_ea("MFiltidor@chefswarehouse.com")]}
    assert c.post("/api/email/send", headers=H, json=_reply()).status_code == 400


def test_monday_chaser_new_mail_from_jd_still_sends_to_sent_items(mail):
    c, st = mail
    d = c.post("/api/email/send", headers=H, json={
        "from": "jd@hhbagels.com", "to": ["rep@usfoods.com"],
        "subject": "Weekly inventory report", "body": "Hi -- reminder",
        "save_to_sent_items": False}).get_json()
    assert d["sent"] is True and d["from"] == "jd@hhbagels.com"
    assert d["from_overridden"] is False and d["saved_to_sent_items"] is True
    send = [(u, b) for m, u, b in st["calls"] if u.endswith("/sendMail")]
    assert len(send) == 1 and "/users/jd%40hhbagels.com/" in send[0][0]
    assert send[0][1]["saveToSentItems"] is True
    assert not any(m == "GET" for m, _, _ in st["calls"])
