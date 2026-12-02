"""Review 2026-12-01, "email" slice: Graph subscriptions + renew cron.

#7  create/renew merge into freshly loaded state under the lock, and a
    re-create deletes the subscription it replaces.
#8  the renew cron exits non-zero on failure and waits long enough.
#9  subscriptions watch every folder, carry a lifecycleNotificationUrl, and
    lifecycle events renew / recreate / scan.
#10 a display-name MS365_FOLDER is resolved for the subscription resource.
"""
import importlib
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import inventory_tracker as it
import integrations.email_scanner as ES
import integrations.graph_subscriptions as gs

HERE = Path(__file__).resolve().parent.parent


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(it, "DATA_DIR", tmp_path)
    monkeypatch.setattr(gs, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(gs, "_STATE_FILE", tmp_path / "graph_subscriptions.json")
    monkeypatch.setenv("GRAPH_SUB_CLIENT_STATE", "cs")
    monkeypatch.setenv("GRAPH_WEBHOOK_BASE", "https://example.onrender.com")
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com,info@hhbagels.com")
    monkeypatch.delenv("MS365_FOLDER", raising=False)
    monkeypatch.delenv("MS365_SCAN_ALL_FOLDERS", raising=False)
    monkeypatch.delenv("GRAPH_SUB_LIFECYCLE", raising=False)
    monkeypatch.setattr(gs.EmailInboxClient, "_ms365_token", lambda self: "tok")
    monkeypatch.setattr(gs, "_EXCLUDED_FOLDER_CACHE", {})
    it._FILE_CACHE.clear()
    yield tmp_path
    it._FILE_CACHE.clear()


def _later(h=40):
    return (datetime.now(timezone.utc) + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Graph:
    def __init__(self):
        self.calls, self.n = [], 0

    def __call__(self, method, url, token, body=None):
        self.calls.append((method, url, body))
        if method == "POST":
            self.n += 1
            return {"id": f"new-{self.n}", "resource": body["resource"],
                    "expirationDateTime": "2099-01-01T00:00:00Z"}
        return {"expirationDateTime": "2099-01-01T00:00:00Z"}

    def methods(self):
        return [(m, u.rsplit("/", 1)[-1]) for m, u, _b in self.calls]


# --- #9 ----------------------------------------------------------------------

def test_create_watches_all_folders_with_a_lifecycle_url(env, monkeypatch):
    g = _Graph()
    monkeypatch.setattr(gs, "_graph_request", g)
    gs.create_subscriptions()
    bodies = [b for m, _u, b in g.calls if m == "POST"]
    assert [b["resource"] for b in bodies] == ["users/jd@hhbagels.com/messages",
                                               "users/info@hhbagels.com/messages"]
    assert all(b["lifecycleNotificationUrl"]
               == "https://example.onrender.com/webhooks/graph/lifecycle" for b in bodies)
    monkeypatch.setenv("GRAPH_SUB_LIFECYCLE", "off")
    assert "lifecycleNotificationUrl" not in gs._subscription_body("r", "e")


def test_renew_replaces_an_inbox_only_subscription(env, monkeypatch):
    gs._save_state({"subscriptions": [
        {"id": "old-jd", "user": "jd@hhbagels.com", "expiration_date_time": _later(),
         "resource": "users/jd@hhbagels.com/mailFolders('Inbox')/messages"}]})
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com")
    g = _Graph()
    monkeypatch.setattr(gs, "_graph_request", g)
    out = gs.renew_subscriptions()
    assert out["ok"] is True
    assert g.methods() == [("POST", "subscriptions"), ("DELETE", "old-jd")]   # new first
    [s] = gs.list_subscriptions()
    assert s["id"] == "new-1" and s["resource"] == "users/jd@hhbagels.com/messages"
    # Next day: nothing to migrate, a plain PATCH.
    g.calls.clear()
    gs.renew_subscriptions()
    assert g.methods() == [("PATCH", "new-1")]


def test_notification_from_sent_items_is_skipped(env, monkeypatch):
    monkeypatch.setattr(gs, "_EXCLUDED_FOLDER_CACHE",
                        {"jd@hhbagels.com": {"sentitems-id"}})
    monkeypatch.setattr(gs, "_fetch_message", lambda u, m, t: {
        "id": m, "subject": "Daily Production OCALA", "parentFolderId": "sentitems-id",
        "from": {"emailAddress": {"address": "jd@hhbagels.com"}},
        "hasAttachments": True, "internetMessageId": "<s@x>"})
    monkeypatch.setattr(gs, "_fetch_first_pdf", lambda *a: pytest.fail("fetched a PDF"))
    import integrations.production_store as ps
    monkeypatch.setattr(ps, "seen_message_ids", lambda *a: set())
    monkeypatch.setattr(it, "load_production", lambda: [])
    out = gs.handle_notification({"value": [{
        "clientState": "cs", "resource": "Users/jd@hhbagels.com/Messages/g-1"}]})
    assert out["skipped"] == 1 and out["ingested"] == 0


def test_lifecycle_events(env, monkeypatch):
    gs._save_state({"subscriptions": [
        {"id": "s-jd", "user": "jd@hhbagels.com", "expiration_date_time": _later(2)},
        {"id": "s-info", "user": "info@hhbagels.com", "expiration_date_time": _later(2)}]})
    g = _Graph()
    monkeypatch.setattr(gs, "_graph_request", g)
    scans = []
    out = gs.handle_lifecycle_notification({"value": [
        {"clientState": "cs", "subscriptionId": "s-jd",
         "lifecycleEvent": "reauthorizationRequired"},
        {"clientState": "cs", "subscriptionId": "s-info",
         "lifecycleEvent": "subscriptionRemoved"},
        {"clientState": "cs", "subscriptionId": "s-jd", "lifecycleEvent": "missed"},
        {"clientState": "WRONG", "subscriptionId": "s-jd",
         "lifecycleEvent": "subscriptionRemoved"},
    ]}, trigger_scan=lambda senders: scans.append(senders) or "scanned")
    assert out["ok"] is True and out["scan"] == "scanned" and len(scans) == 1
    assert [a["action"] for a in out["actions"]] == ["reauthorized", "recreated", "scan"]
    assert g.methods() == [("PATCH", "s-jd"), ("POST", "subscriptions")]
    subs = {s["user"]: s for s in gs.list_subscriptions()}
    assert subs["jd@hhbagels.com"]["id"] == "s-jd"
    assert subs["jd@hhbagels.com"]["expiration_date_time"] == "2099-01-01T00:00:00Z"
    assert subs["info@hhbagels.com"]["id"] == "new-1"
    assert subs["info@hhbagels.com"]["recreated_from"] == "s-info"
    # No valid clientState: nothing is done.
    g.calls.clear()
    bad = gs.handle_lifecycle_notification({"value": [
        {"clientState": "nope", "subscriptionId": "s-jd",
         "lifecycleEvent": "subscriptionRemoved"}]})
    assert bad["ok"] is False and g.calls == []


# --- #10 ---------------------------------------------------------------------

def test_display_name_folder_resolves_for_the_subscription(env, monkeypatch):
    monkeypatch.setattr(ES, "_FOLDER_ID_CACHE", {})
    monkeypatch.setenv("MS365_FOLDER", "Distributors")
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com")
    g = _Graph()

    def graph(method, url, token, body=None):
        if method == "GET" and "displayName" in url:
            return {"value": [{"id": "AAMkDistId="}]}
        return g(method, url, token, body)
    monkeypatch.setattr(gs, "_graph_request", graph)
    gs.create_subscriptions()
    [body] = [b for m, _u, b in g.calls if m == "POST"]
    assert body["resource"] == "users/jd@hhbagels.com/mailFolders('AAMkDistId=')/messages"


# --- #7 ----------------------------------------------------------------------

def test_create_deletes_the_subscription_it_replaces(env, monkeypatch):
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com")
    gs._save_state({"subscriptions": [
        {"id": "old-jd", "user": "jd@hhbagels.com", "expiration_date_time": _later()}]})
    g = _Graph()
    monkeypatch.setattr(gs, "_graph_request", g)
    gs.create_subscriptions()
    assert g.methods() == [("POST", "subscriptions"), ("DELETE", "old-jd")]
    assert [s["id"] for s in gs.list_subscriptions()] == ["new-1"]


def test_renew_does_not_overwrite_a_concurrent_state_change(env, monkeypatch):
    """While renew is talking to Graph, the notification worker / a lifecycle
    recreate writes the file. Renew used to save its stale snapshot over it."""
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com,info@hhbagels.com")
    gs._save_state({"subscriptions": [
        {"id": "s-jd", "user": "jd@hhbagels.com", "expiration_date_time": _later()},
        {"id": "s-info", "user": "info@hhbagels.com", "expiration_date_time": _later()}]})
    g = _Graph()

    def graph(method, url, token, body=None):
        if method == "PATCH" and url.endswith("/s-info"):
            # Concurrent writer: info@'s subscription was just recreated and
            # a notification stamped the file.
            def _apply(st):
                st["subscriptions"] = [s for s in st["subscriptions"]
                                       if s["user"] != "info@hhbagels.com"] + [
                    {"id": "fresh-info", "user": "info@hhbagels.com",
                     "expiration_date_time": _later(60)}]
                st["last_notification_at"] = "now"
            gs._update_state(_apply)
            raise RuntimeError(f"Graph PATCH {url} failed: 503 Service Unavailable: {{}}")
        return g(method, url, token, body)
    monkeypatch.setattr(gs, "_RETRY_PAUSE_S", 0)
    monkeypatch.setattr(gs, "_graph_request", graph)
    gs.renew_subscriptions()
    st = gs._load_state()
    assert {s["user"]: s["id"] for s in st["subscriptions"]} == {
        "jd@hhbagels.com": "s-jd", "info@hhbagels.com": "fresh-info"}
    assert st["last_notification_at"] == "now"


# --- #8 ----------------------------------------------------------------------

class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _renew_cli(monkeypatch, answer):
    sys.path.insert(0, str(HERE / "scripts"))
    import renew_graph_subscriptions
    R = importlib.reload(renew_graph_subscriptions)
    seen = {}

    def urlopen(req, timeout):
        seen["timeout"] = timeout
        return _Resp(json.dumps(answer).encode())
    monkeypatch.setattr(R.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("APP_URL", "https://app")
    return R.main(), seen


def test_renew_cron_exit_codes_and_timeout(monkeypatch):
    rc, seen = _renew_cli(monkeypatch, {"ok": True, "results": [{"user": "a", "ok": True}]})
    assert rc == 0 and seen["timeout"] >= 300
    rc, _ = _renew_cli(monkeypatch, {"ok": False, "results": [
        {"user": "a", "ok": False, "transient": True, "error": "503"}]})
    assert rc == 1
    rc, _ = _renew_cli(monkeypatch, {"ok": False, "error": "renew failed"})
    assert rc == 1
    rc, _ = _renew_cli(monkeypatch, {"ok": True, "results": [{"user": "a", "ok": False}]})
    assert rc == 1


def test_lifecycle_reauthorize_keeps_the_subscription_on_a_transient_failure(env, monkeypatch):
    # PR27 review f-be65d4f1: a 503 on the reauthorize PATCH used to delete
    # the still-valid subscription and, with the recreate failing too, leave
    # the mailbox with none and no renew issue.
    import urllib.error
    from core import feed_health
    gs._save_state({"subscriptions": [
        {"id": "s-jd", "user": "jd@hhbagels.com", "expiration_date_time": _later(2)}]})
    calls = []

    def graph(method, url, token, body=None):
        calls.append(method)
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)
    monkeypatch.setattr(gs, "_graph_request", graph)
    out = gs.handle_lifecycle_notification({"value": [
        {"clientState": "cs", "subscriptionId": "s-jd",
         "lifecycleEvent": "reauthorizationRequired"}]})
    assert [a["action"] for a in out["actions"]] == ["deferred"]
    assert calls == ["PATCH"]                      # no DELETE, no recreate
    assert gs.list_subscriptions()[0]["id"] == "s-jd"
    assert "graph-subscriptions:renew" in feed_health.snapshot()["issues"]
    assert gs.renew_failure_pending()
