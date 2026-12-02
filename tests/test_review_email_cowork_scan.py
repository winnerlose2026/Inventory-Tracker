"""Review 2026-12-01, "email" slice: scripts/cowork_graph_scan.py local mode.

#2 only messages that processed cleanly are marked seen.
#3 Sent / Drafts / Deleted / Junk / Outbox are excluded; a Lineage subject
   from a non-Lineage sender is not ingested.
#4 listing pre-qualifies by sender (keeps body-pasted reports), orders by
   receivedDateTime, and a page-cap truncation fails the run.
"""
import importlib
import sys
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "scripts"))

REP = "maria.hernandez@usfoods.com"
TABLE = ("<table><tr><td>ITEM</td><td>Vendor#</td><td>CURRENT ON HAND</td></tr>"
         "<tr><td>7095637</td><td>1150</td><td>{q}</td></tr></table>")


def _G():
    import cowork_graph_scan
    return importlib.reload(cowork_graph_scan)


def _m(mid, sender=REP, subject="Weekly numbers", folder="inbox-id", atts=True):
    return {"id": mid, "subject": subject, "parentFolderId": folder,
            "from": {"emailAddress": {"address": sender}},
            "toRecipients": [{"emailAddress": {"address": "jd@hhbagels.com"}}],
            "receivedDateTime": "2026-11-30T14:00:00Z",
            "sentDateTime": "2026-11-30T14:00:00Z", "hasAttachments": atts}


def _env(monkeypatch, G):
    for k in ("MS365_TENANT_ID", "MS365_CLIENT_ID", "MS365_CLIENT_SECRET"):
        monkeypatch.setenv(k, "x")
    monkeypatch.delenv("LOOKBACK_HOURS_OVERRIDE", raising=False)
    monkeypatch.setattr(G, "_graph_token", lambda *a, **k: "t")


# --- #2 ----------------------------------------------------------------------

def test_failed_messages_are_not_marked_seen(monkeypatch, tmp_path):
    G = _G()
    _env(monkeypatch, G)
    msgs = [_m("fetch-fails"), _m("body-ok", atts=False), _m("po-blocked"),
            _m("list-fails")]
    monkeypatch.setattr(G, "_list_recent_messages", lambda *a, **k: list(msgs))

    def list_atts(token, mb, mid, verbose=False):
        if mid == "list-fails":
            raise RuntimeError("Graph 503")
        return [{"id": "a1", "name": "PO.pdf", "contentType": "application/pdf"}]
    monkeypatch.setattr(G, "_list_message_attachments", list_atts)

    def fetch(token, mb, mid, aid, verbose=False):
        if mid == "fetch-fails":
            raise RuntimeError("Graph 504")
        return b"%PDF-1.4"
    monkeypatch.setattr(G, "_fetch_attachment_bytes", fetch)
    monkeypatch.setattr(G, "_usfoods_po_to_events",
                        lambda *a, **k: ([], ["PO 123: ship-to DC not mapped"]))
    monkeypatch.setattr(G, "_fetch_message_body",
                        lambda token, mb, mid, verbose=False:
                        (TABLE.format(q=5), "") if mid == "body-ok" else ("", ""))
    posted = []
    monkeypatch.setattr(G, "_post_ingest", lambda url, tok, payload, **k: (
        posted.append(payload) or (200, {"reports": [{"status": "ok"}]})))
    state = tmp_path / "seen"
    rc = G.run(["--mode", "local", "--app-url", "https://app", "--api-token", "tok",
                "--mailboxes", "jd@ms.hhbagels.com", "--state", str(state)])
    assert rc == 2                                       # the dropped PO fails the run
    assert posted and posted[0]["events"]                # body-ok's events applied
    assert state.read_text().split() == ["body-ok"]      # only the clean one


# --- #3 / #4: the listing ------------------------------------------------------

class _FakeGraph:
    def __init__(self, messages, page_size=2, fail=()):
        self.messages, self.page_size, self.fail = messages, page_size, set(fail)
        self.calls = []

    def __call__(self, token, path, verbose=False):
        self.calls.append(path)
        p = urllib.parse.urlparse(path)
        if "/mailFolders/" in p.path and not p.path.endswith("/messages"):
            name = p.path.rsplit("/", 1)[1]
            if name in self.fail:
                raise RuntimeError("403")
            if name == "childFolders":
                return {"value": []}
            return {"id": f"{name}-id", "childFolderCount": 0}
        q = urllib.parse.parse_qs(p.query)
        skip = int((q.get("$skip") or ["0"])[0])
        page = {"value": self.messages[skip:skip + self.page_size]}
        if skip + self.page_size < len(self.messages):
            page["@odata.nextLink"] = (path.split("&$skip=")[0]
                                       + f"&$skip={skip + self.page_size}")
        return page


def test_listing_excludes_folders_and_prequalifies_by_sender(monkeypatch):
    from datetime import datetime, timezone
    G = _G()
    g = _FakeGraph([
        _m("inbox", folder="inbox-id"),
        _m("subfolder", folder="rule-subfolder-id"),
        _m("pasted", atts=False),                                 # Zebulon-style
        _m("sent", folder="sentitems-id"),
        _m("junk", folder="junkemail-id"),
        _m("deleted", folder="deleteditems-id"),
        _m("noise", sender="news@ordoro.com"),
        _m("fake-lineage", sender="billing@evil.example",
           subject="Billable Invoice(s) from LINEAGE FREIGHT MANAGEMENT LLC"),
        _m("real-lineage", sender="noreply@tms.blujaysolutions.net",
           subject="Billable Invoice(s) from LINEAGE FREIGHT MANAGEMENT LLC"),
    ], page_size=50)
    monkeypatch.setattr(G, "_graph_get", g)
    out = G._list_recent_messages("t", "jd@x", datetime(2026, 11, 1, tzinfo=timezone.utc))
    ids = [m["id"] for m in out]
    assert ids == ["inbox", "subfolder", "pasted", "fake-lineage", "real-lineage"]
    assert out.truncated is False
    lst = [c for c in g.calls if "/messages?" in c][0]
    q = urllib.parse.parse_qs(urllib.parse.urlparse(lst).query)
    assert q["$orderby"] == ["receivedDateTime desc"]
    assert "/mailFolders/" not in lst
    # Listed for the log, but never classified as Lineage -> never ingested.
    assert G._classify("billing@evil.example",
                       "Billable Invoice(s) from LINEAGE FREIGHT MANAGEMENT LLC") is None
    assert G._classify("noreply@tms.blujaysolutions.net", "x") == "Lineage Freight"


def test_unresolvable_sent_folder_falls_back_to_inbox(monkeypatch):
    from datetime import datetime, timezone
    G = _G()
    g = _FakeGraph([_m("a")], fail={"sentitems"})
    monkeypatch.setattr(G, "_graph_get", g)
    out = G._list_recent_messages("t", "jd@x", datetime(2026, 11, 1, tzinfo=timezone.utc))
    assert [m["id"] for m in out] == ["a"] and out.inbox_only
    assert any("/mailFolders/inbox/messages?" in c for c in g.calls)


def test_page_cap_truncation_fails_the_run(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    G = _G()
    monkeypatch.setattr(G, "MAX_LIST_PAGES", 2)
    g = _FakeGraph([_m(f"n{i}", sender="news@ordoro.com") for i in range(10)])
    monkeypatch.setattr(G, "_graph_get", g)
    out = G._list_recent_messages("t", "jd@x", datetime(2026, 11, 1, tzinfo=timezone.utc))
    assert out.truncated is True and list(out) == []
    _env(monkeypatch, G)
    rc = G.run(["--mode", "local", "--app-url", "https://app", "--api-token", "tok",
                "--mailboxes", "jd@ms.hhbagels.com", "--state", str(tmp_path / "s")])
    assert rc == 1
