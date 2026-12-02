"""Review fixes for the Cheney CSV / order-guide / 810 feed parsers."""
import pytest
from integrations.cheney_csv_inventory import parse_inventory_csv
from integrations.cheney_order_guide import parse_order_guide


def test_order_guide_never_resolves_variety_from_third_party_brand():
    """EGGLANDS / PLAINVIL / ONIONRNG ... used to keyword-match H&H varieties,
    and the duplicate-collapse then kept the third-party row's bigger qty."""
    stamp = "20260803113325"
    rows = ["10153018,H & H,05,4,001 60CT,30.00," + stamp]    # real H&H Plain
    for i, brand in enumerate(["EGGLANDS", "PLAINVIL", "ONIONRNG", "SESAMEST",
                               "POPPYS", "RAISINBR"]):
        rows.append(f"9000000{i},{brand},05,250,012 1DZ,40.00,{stamp}")
    text = "\n".join(rows) + "\n"
    fn = "OrderGuide-20260803-113325_0060458212.csv"
    parsed, _errs, _meta = parse_order_guide(text, filename=fn)
    assert [r["variety"] for r in parsed if r["variety"]] == ["Plain"], parsed
    events, errors = parse_inventory_csv(text, filename=fn)
    assert [(e["item"]["variety"], e["item"]["quantity"]) for e in events] == [("Plain", 4.0)]
    unmapped = [e for e in errors if "not H&H items we track" in e]
    assert unmapped and "6 catalog row(s)" in unmapped[0] and "90000000" in unmapped[0]


# --- finding 13: EDI 810 money conventions + BOM -------------------------
from integrations.edi_810 import parse_810  # noqa: E402


def _doc(it1_price="30", ctp="60", txi="0", tds="6700", sac="700", bom=False):
    isa = ("ISA*00*          *00*          *ZZ*0032831471     *ZZ*HHBAGELS       "
           "*260803*0134*U*00401*064835173*0*T*>~")
    body = "~".join([
        "ST*810*1", "BIG*20260731*9100000001*20260730*WP1***DI*00",
        f"IT1*000010*2.000*CA*{it1_price}**VN*10153018",
        f"TXI*LS*{txi}", f"CTP**SUM******{ctp}", "PO4*001*60*CT",
        f"TDS*{tds}", f"SAC*C*D270***{sac}", "CTT*1", "SE*9*1"]) + "~"
    return ("﻿" if bom else "") + isa + body


def test_r_fields_are_face_value_n2_fields_implied():
    inv = parse_810(_doc())
    assert len(inv) == 1
    line = inv[0]["lines"][0]
    assert line["unit_price"] == 30.0, line          # IT104 "30" is $30, not $0.30
    assert line["extended_reported"] == 60.0, line   # CTP08 R field
    assert inv[0]["total"] == 67.00                   # TDS01 N2
    assert inv[0]["reconciles"] is True, inv[0]


def test_bom_before_isa_still_reads_envelope():
    # Non-default delimiters ("|" elements, "^" segments) only parse when the
    # ISA envelope is read -- a BOM in front of "ISA" used to hide it.
    doc = _doc(bom=True).replace("*", "|").replace("~", "^")
    assert parse_810(doc.lstrip("\ufeff"))[0]["invoice_number"] == "9100000001"
    inv = parse_810(doc)
    assert len(inv) == 1 and inv[0]["invoice_number"] == "9100000001"


# --- findings 6 / 11 / 13: FTPS + feed bridge hardening -------------------
import json  # noqa: E402
import ssl  # noqa: E402
import sys  # noqa: E402
import urllib.error  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from integrations import sftp_inbox as S  # noqa: E402
from test_cheney_feed_bridge import BRIDGE, env  # noqa: E402


class _FakeFTP:
    def __init__(self, context=None, timeout=None):
        self.context, self.host, self.calls = context, "", []

    def connect(self, host, port):
        self.host = host

    def auth(self):
        self.calls.append(("auth", self.host))

    def login(self, user, passwd):
        pass

    def prot_p(self):
        pass

    def mlsd(self, path):
        return iter([("good.csv", {"type": "file", "size": "1"}),
                     ("../../etc/evil.csv", {"type": "file"}),
                     ("a/b.csv", {"type": "file"}),
                     ("..\\x.csv", {"type": "file"}),
                     ("", {"type": "file"})])


def test_ftps_hostname_checked_against_host_when_no_override(monkeypatch):
    """Without FTPS_TLS_SERVER_NAME the certificate's name is still checked
    (after the handshake): a cert for another domain never gets the password."""
    class _Sock:
        def __init__(self, name):
            self.name = name

        def getpeercert(self):
            return {"subjectAltName": (("DNS", self.name),)}

    class _Named(_FakeFTP):
        cert_name = "evil.example"

        def auth(self):
            super().auth()
            self.sock = _Sock(self.cert_name)

        def login(self, user, passwd):
            self.calls.append(("login", user))

        def close(self):
            pass

    monkeypatch.setattr(S.ftplib, "FTP_TLS", _Named)
    monkeypatch.delenv("FTPS_TLS_SERVER_NAME", raising=False)
    with pytest.raises(ssl.SSLCertVerificationError):
        S._connect("sftp.hhbagels.com", 21, "u", "p")
    _Named.cert_name = "*.prod.phx3.secureserver.net"
    ftp = S._connect("sftp.hhbagels.com", 21, "u", "p")
    assert ftp.context.verify_mode == ssl.CERT_REQUIRED
    assert ("auth", "sftp.hhbagels.com") in ftp.calls
    assert ("login", "u") in ftp.calls


def test_unsafe_remote_names_are_dropped_from_listing():
    names = [rf.name for rf in S._list_incoming(_FakeFTP(), "incoming")]
    assert names == ["good.csv"]
    for bad in ("", ".", "..", "../x", "a/b", "a\\b", "x..y"):
        assert S.safe_remote_name(bad) is None, bad
    assert S.safe_remote_name("OrderGuide-20260803 1.csv") == "OrderGuide-20260803 1.csv"


class _Conn:
    scheme, label = "ftps", "ftps://fake"

    def __init__(self, files):
        self.files, self.filed = files, []

    def listdir(self, path):
        return list(self.files)

    def download(self, remote_path):
        return self.files[remote_path.rsplit("/", 1)[-1]]

    def file_away(self, remote_dir, name, processed_dir):
        self.filed.append(name)

    def close(self):
        pass


def _run_bridge(conn, urlopen, monkeypatch, tmp_path):
    monkeypatch.setattr(BRIDGE, "_open_transport", lambda: conn)
    monkeypatch.setattr(BRIDGE.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(BRIDGE.tempfile, "mkdtemp", lambda prefix="": str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["sync_cheney_feeds.py", "--commit"])
    with env(CHENEY_SFTP_HOST="h", CHENEY_SFTP_USER="u", CHENEY_SFTP_PASSWORD="x"):
        return BRIDGE.main()


class _Resp:
    status = 200

    def __init__(self, body=b'{"ok": true}'):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_filename_is_url_quoted_and_network_errors_dont_kill_run(monkeypatch, tmp_path):
    csv = b"Item #,Description,DC,Cases On Hand\n10153018,BAGEL PLAIN,Ocala,4\n"
    conn = _Conn({"stock one.csv": csv, "stock two.csv": csv})
    urls = []

    def urlopen(req, timeout=None):
        urls.append(req.full_url)
        if "stock%20one" in req.full_url or "stock+one" in req.full_url:
            raise urllib.error.URLError("connection reset")
        return _Resp()

    rc = _run_bridge(conn, urlopen, monkeypatch, tmp_path)
    assert rc == 1                                    # one file failed
    assert all(" " not in u for u in urls), urls
    assert any("stock+two.csv" in u or "stock%20two.csv" in u for u in urls)
    beats = [u for u in urls if u.endswith("/api/feeds/cheney/heartbeat")]
    assert beats, urls                                # heartbeat still sent
    assert conn.filed == ["stock two.csv"]


def test_unsafe_name_in_bridge_listing_is_not_written(monkeypatch, tmp_path):
    conn = _Conn({"../escape.csv": b"x"})
    rc = _run_bridge(conn, lambda req, timeout=None: _Resp(), monkeypatch, tmp_path / "d")
    assert rc == 1 and not (tmp_path / "escape.csv").exists()


def test_non_empty_810_with_zero_invoices_fails_and_stays(monkeypatch, tmp_path):
    conn = _Conn({"broken.edi": b"this is not an X12 document"})
    urls = []

    def urlopen(req, timeout=None):
        urls.append(req.full_url)
        return _Resp()

    rc = _run_bridge(conn, urlopen, monkeypatch, tmp_path)
    assert rc == 1 and conn.filed == []
    assert not any("cheney-810" in u for u in urls)
    beat = [u for u in urls if u.endswith("heartbeat")]
    assert beat


def test_post_returns_status_zero_on_invalid_url(monkeypatch):
    def boom(req, timeout=None):
        raise ValueError("URL can't contain control characters")
    monkeypatch.setattr(BRIDGE.urllib.request, "urlopen", boom)
    status, body = BRIDGE._post("https://x/a", b"", "t")
    assert status == 0 and "ValueError" in body
    assert json  # keep import used


# --- finding 12: CSV DC column carries a Cheney DC code ------------------
def test_csv_dc_column_resolves_dc_codes():
    header = "Item #,Description,DC,Cases On Hand\n"
    body = ("10153018,BAGEL PLAIN PARBAKED,05,14\n"
            "10153048,BAGEL EVERYTHING PARBAKED,3001,9\n"
            "10153041,BAGEL SESAME PARBAKED,Punta Gorda,3\n")
    events, errors = parse_inventory_csv(header + body, filename="dc.csv")
    got = {e["item"]["variety"]: e["item"]["warehouse"] for e in events}
    assert got == {"Plain": "Ocala, FL", "Everything": "Riviera Beach, FL",
                   "Sesame": "Punta Gorda, FL"}, (got, errors)
