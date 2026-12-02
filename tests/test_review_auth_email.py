"""Review fixes (auth slice): /api/email/send dedupe key, reply restrictions
for API-key callers, inline images + orphan drafts on the reply path, and
/api/email/ingest-events input validation."""
import json
import urllib.error

import pytest

from blueprints.email import _send_dedup_key
from core import auth
from integrations import email_scanner as ES
from ingest_fakes import isolate

H = {"X-Inventory-Token": "tok"}
DRAFT = {"id": "draft1", "body": {"contentType": "html", "content": "<body>q</body>"}}
PNG_B64 = "iVBORw0KGgo="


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


@pytest.fixture
def mail(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    monkeypatch.setenv("MS365_USER", "JD@ms.hhbagels.com")
    monkeypatch.setenv("INVENTORY_USERNAMES", "jd")
    monkeypatch.setenv("INVENTORY_PASSWORD", "pw1")
    for k in ("MS365_SEND_AS", "EMAIL_SEND_ALLOWED_FROM", "EMAIL_SEND_ALLOWED_DOMAINS",
              "INVENTORY_API_TOKENS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(ES.EmailInboxClient, "_ms365_token", lambda self: "t")
    state = {"calls": [], "orig_from": "MFiltidor@chefswarehouse.com", "fail_send": False}

    def urlopen(req, timeout=30):
        body = json.loads(req.data.decode()) if req.data else None
        state["calls"].append((req.get_method(), req.full_url, body))
        if req.full_url.endswith("/createReply"):
            return _Resp(json.dumps(DRAFT).encode())
        if req.get_method() == "GET":
            return _Resp(json.dumps({"from": {"emailAddress": {
                "address": state["orig_from"]}}}).encode())
        if req.full_url.endswith("/send") and state["fail_send"]:
            raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)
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


# --- 5. dedupe key -------------------------------------------------------------

def test_dedup_key_covers_everything_the_recipient_sees():
    base = dict(sender="jd@hhbagels.com", to=["a@usfoods.com"], subject="s",
                content="hi")
    k = _send_dedup_key(**base)
    assert k == _send_dedup_key(**base)
    assert k != _send_dedup_key(**base, reply_to="thread-2")
    assert k != _send_dedup_key(**base, cc=["b@usfoods.com"])
    assert k != _send_dedup_key(**base, content_type="HTML")
    img = {"contentId": "logo", "contentType": "image/png", "contentBytes": PNG_B64}
    assert k != _send_dedup_key(**base, attachments=[img])
    assert _send_dedup_key(**base, attachments=[img]) != _send_dedup_key(
        **base, attachments=[dict(img, contentBytes="AAAA")])


def test_same_text_to_two_threads_both_send(mail):
    c, st = mail
    assert c.post("/api/email/send", headers=H, json=_reply()).get_json()["sent"]
    d = c.post("/api/email/send", headers=H,
               json=_reply(reply_to_message_id="orig2")).get_json()
    assert d["sent"] is True and d["duplicate"] is False


# --- 7. API-key callers ---------------------------------------------------------

def test_key_cannot_reply_to_internal_mail(mail):
    c, st = mail
    st["orig_from"] = "jay@hhbagels.com"
    r = c.post("/api/email/send", headers=H, json=_reply(quote_original=True))
    assert r.status_code == 400 and r.get_json()["ok"] is False
    assert not any(u.endswith("/createReply") for _, u, _ in st["calls"])
    # the refusal released its dedupe reservation
    st["orig_from"] = "MFiltidor@chefswarehouse.com"
    assert c.post("/api/email/send", headers=H, json=_reply(quote_original=True)
                  ).get_json()["sent"] is True


def test_signed_in_user_may_reply_to_any_message(mail):
    c, st = mail
    st["orig_from"] = "jay@hhbagels.com"
    with c.session_transaction() as s:
        s["user"] = "jd"
        s["pwv"] = auth.password_version()
    assert c.post("/api/email/send", json=_reply()).get_json()["sent"] is True
    assert [m for m, _, _ in st["calls"]] == ["POST", "PATCH", "POST"]


def test_key_cannot_skip_sent_items(mail):
    c, st = mail
    d = c.post("/api/email/send", headers=H, json={
        "to": ["a@usfoods.com"], "body": "x", "save_to_sent_items": False}).get_json()
    assert d["sent"] and d["saved_to_sent_items"] is True
    send = [b for m, u, b in st["calls"] if u.endswith("/sendMail")][0]
    assert send["saveToSentItems"] is True


# --- 8. reply path: inline images, orphan drafts --------------------------------

def test_reply_attaches_inline_images_before_send(mail):
    c, st = mail
    d = c.post("/api/email/send", headers=H, json=_reply(inline_images=[
        {"cid": "logo", "name": "logo.png", "content_type": "image/png",
         "content_b64": PNG_B64}])).get_json()
    assert d["sent"] and d["inline_images"] == 1
    urls = [(m, u.rsplit("/", 1)[-1]) for m, u, _ in st["calls"]]
    assert urls[-2:] == [("POST", "attachments"), ("POST", "send")]
    att = [b for m, u, b in st["calls"] if u.endswith("/attachments")][0]
    assert att["contentId"] == "logo" and att["isInline"] is True


def test_failed_reply_send_deletes_the_draft(mail):
    c, st = mail
    st["fail_send"] = True
    d = c.post("/api/email/send", headers=H, json=_reply()).get_json()
    assert d["ok"] is False
    assert st["calls"][-1][0] == "DELETE" and st["calls"][-1][1].endswith("/draft1")


# --- 9. ingest-events input validation -------------------------------------------

@pytest.mark.parametrize("body", [
    {"messages_seen": "abc", "events": []},
    {"messages_parsed": [1], "events": []},
    {"events": [1]},
    {"events": [{"event_type": "on_hand", "item": "x"}]},
    {"events": [], "errors": {"a": 1}},
    [1, 2],
])
def test_ingest_events_rejects_malformed_input_with_400(mail, body):
    c, _ = mail
    r = c.post("/api/email/ingest-events", headers=H, json=body)
    assert r.status_code == 400 and r.get_json()["ok"] is False


def test_ingest_events_accepts_a_string_error(mail):
    c, _ = mail
    r = c.post("/api/email/ingest-events", headers=H,
               json={"events": [], "errors": "scanner hiccup", "messages_seen": "3"})
    assert r.status_code == 200
