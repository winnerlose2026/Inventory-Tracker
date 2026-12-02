"""Review 2026-12-01, "email" slice: email_scanner fixes.

#1  X-Auto-Response-Suppress is not an auto-reply; a data attachment always
    reaches the unparsed queue.
#5  IMAP scan peeks (never sets \\Seen as a side effect) and queues unparsed
    report mail like the ms365 path.
#6  msg_id falls back to Graph's internetMessageId, then a content hash.
#10 MS365_FOLDER display names resolve to folder ids.
"""
import email

from integrations import email_scanner as ES

from ingest_fakes import XLSX, mime

REP = "maria.hernandez@usfoods.com"
TABLE = ("<table><tr><td>ITEM</td><td>Vendor#</td><td>CURRENT ON HAND</td></tr>"
         "<tr><td>7095637</td><td>1150</td><td>{q}</td></tr></table>")


def _reparse(m):
    return email.message_from_bytes(m.as_bytes())


# --- #1 ----------------------------------------------------------------------

def test_auto_response_suppress_header_is_not_an_auto_reply():
    m = mime(REP, "Weekly Inventory Report",
             attachments=[("Customer Metric Source.xlsx", b"PK\x03\x04junk", XLSX)])
    m["X-Auto-Response-Suppress"] = "All"
    m = _reparse(m)
    assert ES._is_auto_reply(m, m["Subject"]) is False
    assert ES._carries_report_payload(m, m["Subject"]) is True


def test_data_attachment_beats_auto_reply_signals():
    m = mime(REP, "Weekly Inventory Report",
             attachments=[("report.xlsx", b"PK\x03\x04junk", XLSX)])
    m["Auto-Submitted"] = "auto-generated"     # automated report sender
    m = _reparse(m)
    assert ES._is_auto_reply(m, m["Subject"]) is True
    assert ES._carries_report_payload(m, m["Subject"]) is True
    # ... while a genuine OOO with only a signature logo stays out.
    ooo = _reparse(mime(REP, "Automatic reply: Weekly Inventory Report",
                        text="I am out of the office until Monday.",
                        attachments=[("image001.png", b"\x89PNG", ("image", "png"))]))
    assert ES._carries_report_payload(ooo, ooo["Subject"]) is False


# --- #6 ----------------------------------------------------------------------

def _no_msgid(msgid=None):
    m = mime(REP, "Weekly numbers", html=TABLE.format(q=12))
    del m["Message-ID"]
    return _reparse(m)


def test_message_id_falls_back_to_graph_id_then_content_hash():
    ev, _e, _c = ES.parse_message_with_errors(
        _no_msgid(), message_id="<graph-internet-id@x>")
    assert ev and {e.source_message_id for e in ev} == {"<graph-internet-id@x>"}
    raw = _no_msgid().as_bytes()           # the same mail, scanned twice
    ev1, _e, _c = ES.parse_message_with_errors(email.message_from_bytes(raw))
    ev2, _e, _c = ES.parse_message_with_errors(email.message_from_bytes(raw))
    ids = {e.source_message_id for e in ev1}
    assert len(ids) == 1 and next(iter(ids)).startswith("<sha1-")
    assert ids == {e.source_message_id for e in ev2}      # stable


def test_ms365_scan_passes_internet_message_id(monkeypatch):
    from ingest_fakes import FakeGraph, scan_with
    m = mime(REP, "Weekly numbers", html=TABLE.format(q=7))
    del m["Message-ID"]
    g = FakeGraph([{"id": "g1", "sender": REP, "subject": "Weekly numbers",
                    "internet_id": "<from-graph@x>", "mime": m}])
    res = scan_with(monkeypatch, g)
    assert res.events and {e.source_message_id for e in res.events} == {"<from-graph@x>"}


# --- #10 ---------------------------------------------------------------------

def test_display_name_folder_is_resolved_and_cached(monkeypatch):
    monkeypatch.setattr(ES, "_FOLDER_ID_CACHE", {})
    calls = []

    def get_json(url):
        calls.append(url)
        if "/childFolders" in url:
            return {"value": []}
        return {"value": [{"id": "AAMkFolderId=", "displayName": "Distributors"}]}
    assert ES.resolve_mail_folder("Inbox", "jd@x", get_json) == "Inbox"
    assert ES.resolve_mail_folder("sentitems", "jd@x", get_json) == "sentitems"
    long_id = "AAMkAGI2" + "A" * 80 + "="
    assert ES.resolve_mail_folder(long_id, "jd@x", get_json) == long_id
    assert calls == []
    assert ES.resolve_mail_folder("Distributors", "jd@x", get_json) == "AAMkFolderId="
    assert ES.resolve_mail_folder("distributors", "JD@x", get_json) == "AAMkFolderId="
    assert len(calls) == 1 and "displayName+eq+%27Distributors%27" in calls[0]


def test_unknown_display_name_is_a_mailbox_failure_not_a_silent_404(monkeypatch):
    from ingest_fakes import FakeGraph, scan_with
    monkeypatch.setattr(ES, "_FOLDER_ID_CACHE", {})
    monkeypatch.setenv("MS365_FOLDER", "No Such Folder")
    g = FakeGraph([])

    def graph(url, token, accept="application/json"):
        if "displayName" in url:
            g.calls.append(url)
            return b'{"value": []}', {}
        return g(url, token, accept)
    res = scan_with(monkeypatch, graph)
    assert any(ES.is_mailbox_failure(e) for e in res.errors)
    assert not any("/messages?" in u for u in g.calls)


# --- #5 ----------------------------------------------------------------------

class _FakeIMAP:
    instances = []

    def __init__(self, host, port, ssl_context=None):
        self.msgs = {}
        self.fetch_specs, self.stores = [], []
        _FakeIMAP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, u, p):
        pass

    def select(self, folder):
        pass

    def search(self, charset, crit):
        return "OK", [b" ".join(self.msgs)]

    def fetch(self, mid, spec):
        self.fetch_specs.append(spec)
        return "OK", [(b"1 (BODY[] {1}", self.msgs[mid])]

    def store(self, mid, op, flag):
        self.stores.append((mid, op, flag))
        return "OK", []


def _imap(monkeypatch, mark_read):
    good = mime(REP, "Weekly numbers", html=TABLE.format(q=9), msgid="<good@x>")
    bad = mime(REP, "Weekly Inventory Report", msgid="<bad@x>",
               attachments=[("Customer Metric Source.xlsx", b"PK\x03\x04junk", XLSX)])
    _FakeIMAP.instances.clear()

    class F(_FakeIMAP):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.msgs = {b"1": good.as_bytes(), b"2": bad.as_bytes()}
    monkeypatch.setattr(ES.imaplib, "IMAP4_SSL", F)
    for k, v in {"EMAIL_IMAP_HOST": "imap.x", "EMAIL_IMAP_USER": "u",
                 "EMAIL_IMAP_PASSWORD": "p", "EMAIL_IMAP_SEARCH": "ALL"}.items():
        monkeypatch.setenv(k, v)
    if mark_read:
        monkeypatch.setenv("EMAIL_IMAP_MARK_READ", "1")
    else:
        monkeypatch.delenv("EMAIL_IMAP_MARK_READ", raising=False)
    res = ES.ScanResult(source="imap")
    ES.EmailInboxClient()._scan_imap(res, 50)
    return res, _FakeIMAP.instances[0]


def test_imap_peeks_and_leaves_flags_alone_by_default(monkeypatch):
    res, imap = _imap(monkeypatch, mark_read=False)
    assert imap.fetch_specs == ["(BODY.PEEK[])", "(BODY.PEEK[])"]
    assert imap.stores == []
    assert res.messages_parsed == 1 and len(res.events) == 1
    # The report it could not read is queued, like the ms365 path.
    assert [(u["id"], u["kind"]) for u in res.unparsed] == [("<bad@x>", "report")]


def test_imap_marks_read_only_messages_that_produced_events(monkeypatch):
    _res, imap = _imap(monkeypatch, mark_read=True)
    assert imap.stores == [(b"1", "+FLAGS", "\\Seen")]
