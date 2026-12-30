"""Lays out the alert email (HTML plus a plain-text twin).

One card per thing JD has to do, most urgent first: what, why it matters, and
the one next step, with a button when the step is an email. What the tracker is
handling itself is a single quiet line at the bottom. H&H Brand Guidelines
v1.2: the real Seal, Navy copy, Flour ground, Accent Blue for buttons only.
"""
from __future__ import annotations

import base64
from html import escape
from pathlib import Path

NAVY, BLUE, FLOUR, KETCHUP = "#051747", "#0068FF", "#FBF6F0", "#8D0404"
LINE = "#D9DCE4"
_SANS = "'GT Walsheim HH','GT Walsheim','Century Gothic',Arial,sans-serif"
_SERIF = "'Caslon Ionic',Georgia,serif"
_LOGO = Path(__file__).resolve().parent.parent / "static" / "email-logo.png"
LOGO_CID = "hh-seal"
MAX_CARDS = 12


def logo_attachment() -> list:
    """inline_images entry for the Seal; [] when the file is not there."""
    try:
        raw = _LOGO.read_bytes()
    except OSError:
        return []
    return [{"cid": LOGO_CID, "content_type": "image/png", "name": "hh-seal.png",
             "content_b64": base64.b64encode(raw).decode("ascii")}]




def subject(you: list) -> str:
    """The first thing to do, in the subject line itself."""
    urgent = [d for d in you if d["tier"] == "now"]
    head = (urgent or you)[0]["title"].rstrip(".")
    more = len(you) - 1
    return (("Today: " if urgent else "Tracker: ") + head
            + (f" (+{more} more)" if more else ""))[:150]


def _count_words(you: list) -> str:
    n = len(you)
    return f"{n} thing{'' if n == 1 else 's'} for you"


def _footer_bits(handled: list, stats: dict) -> list:
    bits = []
    if handled:
        bits.append(f"The tracker is working on {len(handled)} other"
                    f"{'' if len(handled) == 1 else 's'} (nothing for you to do): "
                    + "; ".join(d["title"].rstrip(".") for d in handled[:6])
                    + (f"; and {len(handled) - 6} more" if len(handled) > 6 else "") + ".")
    if stats.get("cleared_7d"):
        n = stats["cleared_7d"]
        bits.append(f"{n} alert{'' if n == 1 else 's'} cleared in the last 7 days.")
    if stats.get("prev_7d") is not None:
        bits.append(f"New alerts this week: {stats.get('new_7d', 0)}, "
                    f"against {stats['prev_7d']} the week before.")
    return bits


def text(you: list, handled: list, stats: dict, app_url: str) -> str:
    out = [_count_words(you), ""]
    for tier, label in (("now", "TODAY"), ("soon", "THIS WEEK")):
        rows = [d for d in you if d["tier"] == tier]
        if not rows:
            continue
        out += [label, ""]
        for d in rows[:MAX_CARDS]:
            out.append("* " + d["title"])
            if d["why"]:
                out.append("  " + d["why"])
            if d["do"]:
                out.append("  Do this: " + d["do"])
            out.append("")
        if len(rows) > MAX_CARDS:
            out += [f"...and {len(rows) - MAX_CARDS} more in the app.", ""]
    out += _footer_bits(handled, stats)
    out += ["", "Open the tracker: " + app_url]
    return "\n".join(out)


def _card(d: dict) -> str:
    edge = KETCHUP if d["tier"] == "now" else NAVY
    btn = ""
    if d.get("link"):
        label, href = d["link"]
        btn = (f'<div style="padding-top:12px"><a href="{escape(href, quote=True)}" '
               f'style="display:inline-block;background:{BLUE};color:#FFFFFF;'
               f'font:bold 14px {_SANS};text-decoration:none;padding:9px 16px">'
               f'{escape(label)}</a></div>')
    why = (f'<div style="font:14px/20px {_SANS};color:{NAVY};padding-top:4px">'
           f'{escape(d["why"])}</div>' if d["why"] else "")
    do = (f'<div style="font:14px/20px {_SANS};color:{NAVY};padding-top:8px">'
          f'<b>Do this:</b> {escape(d["do"])}</div>' if d["do"] else "")
    return (f'<tr><td style="padding:0 0 12px"><table role="presentation" width="100%" '
            f'cellpadding="0" cellspacing="0" style="background:#FFFFFF;border:1px solid '
            f'{LINE};border-left:4px solid {edge}"><tr><td style="padding:14px 16px">'
            f'<div style="font:bold 16px/21px {_SANS};color:{NAVY}">'
            f'{escape(d["title"])}</div>{why}{do}{btn}</td></tr></table></td></tr>')


def html(you: list, handled: list, stats: dict, app_url: str,
         logo: bool = True) -> str:
    rows = []
    for tier, label in (("now", "Today"), ("soon", "This Week")):
        cards = [d for d in you if d["tier"] == tier]
        if not cards:
            continue
        rows.append(f'<tr><td style="font:15px {_SERIF};color:{NAVY};'
                    f'padding:8px 0 8px">{label}</td></tr>')
        rows += [_card(d) for d in cards[:MAX_CARDS]]
        if len(cards) > MAX_CARDS:
            rows.append(f'<tr><td style="font:14px {_SANS};color:{NAVY};padding:0 0 12px">'
                        f'And {len(cards) - MAX_CARDS} more in the app.</td></tr>')
    foot = "".join(f'<div style="padding-bottom:6px">{escape(b)}</div>'
                   for b in _footer_bits(handled, stats))
    seal = (f'<img src="cid:{LOGO_CID}" width="72" alt="H&amp;H Bagels" '
            f'style="display:block;border:0">' if logo else
            f'<b style="font:bold 18px {_SANS};color:{NAVY}">H&amp;H Bagels</b>')
    return (
        f'<html><body style="margin:0;padding:0;background:{FLOUR}">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{FLOUR}"><tr><td align="center" style="padding:24px 16px">'
        f'<table role="presentation" width="600" cellpadding="0" cellspacing="0" '
        f'style="width:100%;max-width:600px;text-align:left">'
        f'<tr><td style="padding:0 0 14px">{seal}</td></tr>'
        f'<tr><td style="font:bold 24px/26px {_SANS};letter-spacing:1px;'
        f'text-transform:uppercase;color:{NAVY};padding:0 0 10px">'
        f'{_count_words(you)}</td></tr>{"".join(rows)}'
        f'<tr><td style="border-top:1px solid {LINE};padding:14px 0 0;'
        f'font:13px/19px {_SANS};color:{NAVY}">{foot}'
        f'<a href="{escape(app_url, quote=True)}" style="color:{BLUE}">Open the tracker</a>'
        f'</td></tr></table></td></tr></table></body></html>')
