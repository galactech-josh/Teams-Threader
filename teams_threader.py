#!/usr/bin/env python3
"""
teams_threader.py  -  Teams Threader

Reads a Purview eDiscovery PST export, rebuilds Teams chats and shows them in a
Teams-style viewer. The app window is an HTML UI hosted by pywebview (same
approach as SubSleuth); chats can be exported as standalone HTML transcripts, an
index page, a combined CSV, and PDFs (colour or mono black and white to save ink;
PDFs are printed offline through Edge or Chrome headless).

Design: the interface follows the "Violet Issue" design system by chef,
https://designmd.ai/chef/violet-issue  (author: https://designmd.ai/chef).
Accent colours and light/dark themes are additions on top of it.

Fully offline: no network calls, no external fonts, no telemetry.

Requires:  pip install libpff-python pywebview   (the app offers to install them)
Run app :  python teams_threader.py
Run CLI :  python teams_threader.py --pst export.pst --out C:\\out --users alice bob
Selftest:  python teams_threader.py --selftest --out ./demo   (no PST needed)

Timestamps are shown as stored in the PST (UTC).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import getaddresses
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterable

APP_VERSION = "1.0.0"

# ----------------------------------------------------------------------------
# Model
# ----------------------------------------------------------------------------

@dataclass
class Msg:
    folder: str
    subject: str
    sender: str
    when: datetime | None
    body: str
    headers: str = ""
    msg_class: str = ""
    recipients: list[str] = field(default_factory=list)
    thread: str | None = None
    emails: list[str] = field(default_factory=list)   # sender address(es), for user matching
    chat_type: str = ""                               # Teams chat kind, e.g. P2PChat / GroupChat

    @property
    def participants(self) -> set[str]:
        out = {p.strip() for p in self.recipients if p.strip()}
        if self.sender.strip():
            out.add(self.sender.strip())
        return out


@dataclass
class Chat:
    key: str
    msgs: list[Msg]

    @property
    def participants(self) -> list[str]:
        seen: dict[str, str] = {}
        for m in self.msgs:
            for p in m.participants:
                seen.setdefault(p.lower(), p)
        return sorted(seen.values(), key=str.lower)

    @property
    def is_group(self) -> bool:
        """True for group/meeting chats. Uses Teams' own chat type when the PST has it
        (P2PChat vs GroupChat), then the thread id form (1:1 threads end in
        @unq.gbl.spaces), and only then the number of people."""
        kinds = {m.chat_type.lower() for m in self.msgs if m.chat_type}
        if kinds:
            return not all("p2p" in k or "oneonone" in k for k in kinds)
        if self.key.endswith("@unq.gbl.spaces"):
            return False
        if self.key.endswith(("@thread.v2", "@thread.skype")):
            return True
        return len(self.participants) > 2

    @property
    def identities(self) -> list[str]:
        """Lower-case names and email addresses, used to match the users you typed."""
        ids = {p.lower() for p in self.participants}
        for m in self.msgs:
            ids.update(e.lower() for e in m.emails if e)
        return sorted(ids)

    @property
    def senders(self) -> list[str]:
        seen: dict[str, str] = {}
        for m in self.msgs:
            if m.sender.strip():
                seen.setdefault(m.sender.lower(), m.sender)
        return list(seen.values())

    @property
    def start(self) -> datetime | None:
        ts = [m.when for m in self.msgs if m.when]
        return min(ts) if ts else None

    @property
    def end(self) -> datetime | None:
        ts = [m.when for m in self.msgs if m.when]
        return max(ts) if ts else None


# ----------------------------------------------------------------------------
# PST reading
# ----------------------------------------------------------------------------

THREAD_RE = re.compile(
    r"19:[0-9a-zA-Z\-_.=]+@(?:unq\.gbl\.spaces|thread\.v2|thread\.skype)", re.I
)
TEAMS_FOLDER_HINTS = ("team", "conversation history", "teamsmessagesdata")


class _Strip(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "blockquote", "h1", "h2", "h3", "h4"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self._skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag == "img":
            alt = dict(attrs).get("alt") or ""
            if alt:
                self.out.append(alt)

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head"):
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(raw: str) -> str:
    p = _Strip()
    try:
        p.feed(raw)
    except Exception:
        return re.sub(r"<[^>]+>", " ", raw)
    text = "".join(p.out)
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def _decode(b) -> str:
    if b is None:
        return ""
    if isinstance(b, str):
        return b
    for enc in ("utf-8", "cp1252"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", errors="replace")


def _get(obj, name, default=None):
    try:
        v = getattr(obj, name)
        return default if v is None else v
    except Exception:
        return default


def _msg_class(message) -> str:
    """PidTagMessageClass (0x001A) from the record sets, best effort."""
    try:
        for rs in message.record_sets:
            for e in rs.entries:
                if e.entry_type == 0x001A:
                    return e.get_data_as_string() or ""
    except Exception:
        pass
    return ""


def _walk(folder, path: str = ""):
    name = _get(folder, "name", "") or ""
    here = f"{path}/{name}" if path else name
    yield here, folder
    try:
        n = folder.number_of_sub_folders
    except Exception:
        n = 0
    for i in range(n):
        try:
            sub = folder.get_sub_folder(i)
        except Exception:
            continue
        yield from _walk(sub, here)


def read_pst(path: str, log: Callable[[str], None], scan_all: bool = False) -> list[Msg]:
    try:
        import pypff  # type: ignore
    except ImportError:
        raise SystemExit("Missing dependency. Run: pip install libpff-python")

    pf = pypff.file()
    pf.open(path)
    root = pf.get_root_folder()
    out: list[Msg] = []
    folders_seen = 0

    def collect(only_teams: bool) -> list[Msg]:
        nonlocal folders_seen
        res: list[Msg] = []
        for fpath, folder in _walk(root):
            low = fpath.lower()
            if only_teams and not any(h in low for h in TEAMS_FOLDER_HINTS):
                continue
            try:
                count = folder.number_of_sub_messages
            except Exception:
                count = 0
            if not count:
                continue
            folders_seen += 1
            log(f"  folder: {fpath or '(root)'}  ({count} items)")
            for i in range(count):
                try:
                    m = folder.get_sub_message(i)
                except Exception as e:
                    log(f"    skip item {i}: {e}")
                    continue
                res.append(_to_msg(m, fpath))
        return res

    out = collect(only_teams=not scan_all)
    if not out and not scan_all:
        log("No Teams-style folders found, scanning every folder instead.")
        out = collect(only_teams=False)
    pf.close()
    return out


def _props(item) -> dict:
    """Raw MAPI properties of an item, {tag: value}. Purview stores Teams messages
    as generic items (no subject/body attributes in pypff), so everything is read
    from the record sets. First value wins; empty values are skipped."""
    out: dict = {}
    try:
        for rs in item.record_sets:
            for e in rs.entries:
                t = e.entry_type
                if t in out:
                    continue
                vt = e.value_type
                try:
                    if vt == 0x1F:          # unicode string
                        v = e.get_data_as_string()
                    elif vt == 0x1E:        # 8-bit string
                        v = _decode(e.data)
                    elif vt == 0x40:        # time
                        v = e.get_data_as_datetime()
                    elif vt == 0x102:       # binary (HTML body is here)
                        v = e.data
                    else:
                        continue
                except Exception:
                    continue
                if v not in (None, "", b""):
                    out[t] = v
    except Exception:
        pass
    return out


def _split_names(s: str) -> list[str]:
    return [p.strip() for p in re.split(r"[;\n]", s or "") if p.strip()]


def _to_msg(m, fpath: str) -> Msg:
    p = _props(m)
    s = lambda t: (p.get(t) if isinstance(p.get(t), str) else _decode(p.get(t))).strip() if p.get(t) else ""

    subject = s(0x0037)
    sender = s(0x0C1A) or s(0x0042)
    email = s(0x0C1F) or s(0x0065) or s(0x5D01)
    headers = s(0x007D)

    # Body: plain text, else the HTML body (0x1013), else Teams' short preview (0x3FD9).
    body = s(0x1000)
    if not body and p.get(0x1013):
        body = html_to_text(_decode(p[0x1013]))
    body = body or s(0x3FD9)

    # Time: submit time, then delivery, then the Teams original-arrival time.
    when = next((p[t] for t in (0x0039, 0x0E06, 0x8033, 0x3007) if isinstance(p.get(t), datetime)), None)

    recips = _split_names(s(0x0E04)) + _split_names(s(0x0E03))
    for hdr in ("To", "Cc"):
        for mm in re.finditer(rf"^{hdr}:(.*(?:\r?\n[ \t].*)*)", headers, re.M | re.I):
            for name, addr in getaddresses([mm.group(1).replace("\r", "").replace("\n", " ")]):
                recips.append(name or addr)
    if not sender:
        mm = re.search(r"^From:(.*)$", headers, re.M | re.I)
        if mm:
            name, addr = getaddresses([mm.group(1)])[0]
            sender, email = name or addr, email or addr

    # Teams thread (chat) id: dedicated properties first, then headers/subject.
    thread = None
    for t in (0x366D, 0x8031, 0x366B):
        mm = THREAD_RE.search(s(t))
        if mm:
            thread = mm.group(0).lower()
            break
    if not thread:
        mm = THREAD_RE.search(headers) or THREAD_RE.search(subject)
        thread = mm.group(0).lower() if mm else None

    return Msg(
        folder=fpath,
        subject=subject,
        sender=sender or "(unknown)",
        when=when,
        body=body,
        headers=headers,
        msg_class=s(0x001A),
        recipients=recips,
        thread=thread,
        emails=[email] if email else [],
        chat_type=s(0x803C),
    )


# ----------------------------------------------------------------------------
# Grouping / filtering
# ----------------------------------------------------------------------------

def dedupe(msgs: Iterable[Msg]) -> list[Msg]:
    seen: set[str] = set()
    out = []
    for m in msgs:
        t = m.when.replace(microsecond=0).isoformat() if m.when else ""
        h = hashlib.sha1(f"{m.sender.lower()}|{t}|{' '.join(m.body.split())}".encode()).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        out.append(m)
    return out


def group_chats(msgs: list[Msg]) -> list[Chat]:
    buckets: dict[str, list[Msg]] = defaultdict(list)
    for m in msgs:
        if m.thread:
            key = m.thread
        elif m.recipients:
            key = "p:" + "|".join(sorted(p.lower() for p in m.participants))
        else:
            key = "unthreaded"
        buckets[key].append(m)
    chats = []
    for k, ms in buckets.items():
        ms.sort(key=lambda x: x.when or datetime.min)
        chats.append(Chat(k, ms))
    chats.sort(key=lambda c: c.start or datetime.min)
    return chats


def filter_chats(
    chats: list[Chat],
    users: list[str],
    one_to_one: bool,
    d_from: datetime | None,
    d_to: datetime | None,
) -> list[Chat]:
    out = []
    for c in chats:
        ms = c.msgs
        if d_from:
            ms = [m for m in ms if m.when and m.when >= d_from]
        if d_to:
            ms = [m for m in ms if m.when and m.when < d_to + timedelta(days=1)]
        if not ms:
            continue
        c2 = Chat(c.key, ms)
        # `one_to_one` is the "Hide group chats" option. It applies with or without users.
        if one_to_one and c2.is_group:
            continue
        if users:
            haystack = c2.identities
            if not all(any(u.lower() in p for p in haystack) for u in users):
                continue
        out.append(c2)
    return out


# ----------------------------------------------------------------------------
# Rendering: Teams-style chat (bubbles, avatars, day dividers) in Violet Issue
# colours. Accent is configurable; "mono" mode is black on white for printing.
# ----------------------------------------------------------------------------

DEFAULT_ACCENT = "#5E6AD2"
ACCENTS = (("Violet", "#5E6AD2"), ("Blue", "#2E90FA"), ("Teal", "#14B8A6"),
           ("Emerald", "#3DD68C"), ("Pink", "#E5509F"), ("Orange", "#F7953D"))
_HEX6 = re.compile(r"^#[0-9a-fA-F]{6}$")


def _lum(h: str) -> float:
    n = int(h[1:], 16)
    c = []
    for v in ((n >> 16) & 255, (n >> 8) & 255, n & 255):
        v /= 255
        c.append(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def _on_color(h: str) -> str:
    """Readable text colour on an accent background."""
    return "#101014" if _lum(h) > 0.2 else "#ffffff"


def _accent(h: str | None) -> str:
    return h if h and _HEX6.match(h) else DEFAULT_ACCENT


CHAT_CSS = """
:root{--accent:#5E6AD2;--on:#ffffff;
--bg:#f7f7fa;--card:#ffffff;--fg:#1b1b25;--mfg:#6b7080;--border:#dedee8;--them:#ffffff;
--me:color-mix(in srgb,var(--accent) 14%,#fff);--chip:color-mix(in srgb,var(--accent) 14%,#fff);
--hover:rgba(27,27,37,.05);color-scheme:light;
--body:Inter,"Segoe UI",system-ui,-apple-system,"Helvetica Neue",Arial,sans-serif;
--mono:"JetBrains Mono",Consolas,"Cascadia Mono",Menlo,monospace}
:root[data-theme=dark]{--bg:#101014;--card:#1B1B25;--fg:#F1F1F4;--mfg:#8A8F98;--border:#2C2C3A;--them:#1B1B25;
--me:color-mix(in srgb,var(--accent) 38%,#1B1B25);--chip:color-mix(in srgb,var(--accent) 24%,#1B1B25);
--hover:rgba(255,255,255,.05);color-scheme:dark}
@page{size:A4;margin:14mm}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:400 14px/1.5 var(--body);
-webkit-print-color-adjust:exact;print-color-adjust:exact}
.mono{font-family:var(--mono)}
.topbar{position:sticky;top:0;z-index:5;background:var(--card);border-bottom:1px solid var(--border)}
.topbar-inner{max-width:900px;margin:0 auto;display:flex;align-items:center;gap:8px;padding:8px 24px}
.brand{font-weight:600;letter-spacing:-.02em;color:var(--accent);white-space:nowrap;margin-right:auto}
.tb{height:28px;padding:0 10px;background:transparent;border:1px solid var(--border);border-radius:6px;
color:var(--fg);font:500 13px var(--body);cursor:pointer;transition:border-color .1s}
.tb:hover{border-color:var(--mfg)}
.sw{width:16px;height:16px;border-radius:9999px;border:2px solid transparent;padding:0;cursor:pointer}
.sw.on{border-color:var(--fg)}
.wrap{max-width:900px;margin:0 auto;padding:24px 24px 64px}
.emb .wrap{max-width:none;padding:16px 20px 40px}
h1{font-size:20px;font-weight:600;letter-spacing:-.03em;margin:0 0 4px}
.meta{color:var(--mfg);font-size:12px;font-weight:500}
.meta .mono{color:var(--fg)}
header.top{border-bottom:1px solid var(--border);padding-bottom:14px;margin-bottom:8px}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.chip{height:20px;line-height:20px;padding:0 8px;border-radius:4px;font-size:11px;font-weight:500;background:var(--chip);color:var(--fg)}
.day{display:flex;align-items:center;gap:12px;margin:22px 0 10px;color:var(--mfg);font-size:11px;font-weight:600;
text-transform:uppercase;letter-spacing:.05em}
.day:before,.day:after{content:"";flex:1;height:1px;background:var(--border)}
.msg{display:flex;gap:10px;margin:2px 0;align-items:flex-start;max-width:78%}
.msg.me{flex-direction:row-reverse;margin-left:auto}
.msg.first{margin-top:12px}
.av{flex:none;width:32px;height:32px;border-radius:9999px;color:#fff;font-size:12px;font-weight:600;
display:flex;align-items:center;justify-content:center;user-select:none}
.msg.cont .av{visibility:hidden;height:0}
.bub{background:var(--them);border:1px solid var(--border);border-radius:8px;padding:7px 12px;min-width:0}
.msg.me .bub{background:var(--me);border-color:transparent}
.hd{font-size:12px;margin-bottom:2px;display:flex;gap:8px;align-items:baseline}
.hd b{font-weight:600}
.hd .t{color:var(--mfg);font-size:11px}
.msg.cont .hd{display:none}
.msg.cont:hover .hd{display:flex;position:absolute;margin-top:-16px;background:var(--card);border:1px solid var(--border);
border-radius:4px;padding:0 6px}
.tx{white-space:pre-wrap;word-wrap:break-word;overflow-wrap:anywhere}
a{color:var(--accent)}
.list{background:var(--card);border:1px solid var(--border);border-radius:8px;overflow:hidden}
.list a.item{display:grid;grid-template-columns:1fr auto;gap:16px;padding:9px 14px;text-decoration:none;
color:var(--fg);border-bottom:1px solid var(--border)}
.list a.item:last-child{border-bottom:0}
.list a.item:hover{background:var(--hover)}
.list .t{font-weight:500}
@media print{
.topbar{display:none}
:root,:root[data-theme=dark]{--bg:#fff;--card:#fff;--fg:#1b1b25;--mfg:#555;--border:#d6d6de;--them:#fff;
--me:color-mix(in srgb,var(--accent) 14%,#fff);--chip:color-mix(in srgb,var(--accent) 14%,#fff)}
.wrap{padding:0;max-width:none}
.msg{break-inside:avoid;max-width:88%}
}
/* Compact: one line per message (time, name, text), no avatars or bubbles,
   smaller type and tighter spacing. Cuts the printed page count a lot. */
.compact body{font-size:11px;line-height:1.3}
.compact .wrap{padding:0}
.compact .emb .wrap,.emb.compact .wrap{padding:10px 14px 24px}
.compact h1{font-size:15px}
.compact header.top{padding-bottom:6px;margin-bottom:2px}
.compact .chips{margin-top:6px}
.compact .chip{height:16px;line-height:16px;font-size:10px}
.compact .day{margin:8px 0 3px;font-size:10px}
.compact .av{display:none}
.compact .msg,.compact .msg.me{display:block;max-width:none;margin:0;flex-direction:row}
.compact .msg.first{margin-top:3px}
.compact .bub,.compact .msg.me .bub{background:none;border:0;border-radius:0;padding:1px 0;display:flex;gap:8px;align-items:baseline}
.compact .hd,.compact .msg.cont .hd,.compact .msg.cont:hover .hd{display:flex;flex:none;width:11.5em;margin:0;position:static;
background:none;border:0;padding:0;flex-direction:row-reverse;justify-content:flex-end;gap:6px;overflow:hidden;white-space:nowrap}
.compact .hd b{overflow:hidden;text-overflow:ellipsis}
.compact .hd .t,.compact .msg.me .hd .t{font-size:10px;color:var(--mfg);opacity:1}
.compact .msg.cont .hd b{visibility:hidden}
.compact .msg.me .hd b{color:var(--accent)}
.compact .tx{flex:1;min-width:0}
/* Mono (class .bw): black on white, no fills, no colour. Saves ink. */
:root.bw,:root.bw[data-theme=dark]{--accent:#000;--on:#fff;--bg:#fff;--card:#fff;--fg:#000;--mfg:#444;
--border:#9a9a9a;--them:#fff;--me:#fff;--chip:#fff;--hover:none;color-scheme:light}
.bw .av{background:#fff!important;color:#000;border:1px solid #777}
.bw .bub{border:1px solid #777;border-radius:4px}
.bw .msg.me .bub{border:1px solid #777}
.bw .chip{border:1px solid #999}
.bw a{color:#000}
.bw.compact .hd b,.bw .msg.me .hd b{color:#000}
.bw.compact .msg.me .hd b{font-weight:700}
.bw.compact .bub,.bw.compact .msg.me .bub{border:0;border-radius:0}
.bw.compact .chip{border:0;padding:0 6px 0 0}
@media (max-width:640px){.msg{max-width:96%}.wrap{padding:14px}}
"""

AV_COLORS = ("#6264A7", "#038387", "#C239B3", "#0078D4", "#498205",
             "#8764B8", "#B146C2", "#5E6AD2", "#E3008C", "#005B70", "#4F6BED", "#986F0B")

_ACC_JSON = json.dumps([h for _n, h in ACCENTS])

# Standalone pages: apply saved theme/mono/compact before paint (no flash).
THEME_HEAD_JS = (
    "<script>try{var r=document.documentElement,g=function(k){return localStorage.getItem('pst-'+k)},"
    "t=g('theme');if(!t)t=matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';"
    "r.dataset.theme=t;if(g('mono')==='1')r.classList.add('bw');"
    "if(g('compact')==='1')r.classList.add('compact');else if(g('compact')==='0')r.classList.remove('compact')}catch(e){}</script>"
)
THEME_BODY_JS = (
    "<script>(function(){var r=document.documentElement,A=" + _ACC_JSON + ";"
    "function p(k,v){try{localStorage.setItem('pst-'+k,v)}catch(e){}}"
    "var th=document.getElementById('theme'),pl=document.getElementById('mono'),cp=document.getElementById('compact');"
    "function s(){th.textContent=r.dataset.theme==='dark'?'Light mode':'Dark mode';"
    "pl.textContent=r.classList.contains('bw')?'Colour':'Mono';"
    "cp.textContent=r.classList.contains('compact')?'Standard':'Compact'}s();"
    "th.onclick=function(){r.dataset.theme=r.dataset.theme==='dark'?'light':'dark';p('theme',r.dataset.theme);s()};"
    "pl.onclick=function(){r.classList.toggle('bw');p('mono',r.classList.contains('bw')?'1':'0');s()};"
    "cp.onclick=function(){r.classList.toggle('compact');p('compact',r.classList.contains('compact')?'1':'0');s()};"
    "document.getElementById('print').onclick=function(){print()}})();</script>"
)


def _topbar(tagline: str) -> str:
    return (
        "<div class='topbar'><div class='topbar-inner'><span class='brand'>Teams Threader</span>"
        "<button id='theme' class='tb' type='button'>Dark mode</button>"
        "<button id='mono' class='tb' type='button' title='Black and white, saves ink'>Mono</button>"
        "<button id='compact' class='tb' type='button' title='One line per message, fewer printed pages'>Compact</button>"
        "<button id='print' class='tb' type='button' title='Print or save as PDF'>Print / PDF</button>"
        "</div></div>"
    )


def _fmt_day(d: datetime) -> str:
    return d.strftime("%A %d %B %Y")


def _slug(s: str, n: int = 70) -> str:
    s = re.sub(r"[^\w\-]+", "_", s, flags=re.U).strip("_")
    return (s or "chat")[:n]


def _initials(name: str) -> str:
    parts = [p for p in re.split(r"[\s.@_\-]+", name.strip()) if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[1][0]).upper()


def _av_color(name: str) -> str:
    return AV_COLORS[int(hashlib.md5(name.lower().encode()).hexdigest(), 16) % len(AV_COLORS)]


def chat_title(c: Chat) -> str:
    names = c.participants or c.senders or ["chat"]
    title = " and ".join(names[:4]) + (f" +{len(names) - 4}" if len(names) > 4 else "")
    return title + ("  (unthreaded)" if c.key == "unthreaded" else "")


def _file_base(c: Chat, used: set[str], compact: bool = False) -> str:
    """File name without extension. Compact exports end in _compact so they never
    overwrite or get mixed up with the standard version of the same chat."""
    names = c.participants or c.senders or ["chat"]
    stamp = f"{c.start:%Y-%m-%d}_" if c.start else ""
    base = stamp + _slug(" ".join(names[:4]))
    tail = "_compact" if compact else ""
    cand, n = base + tail, 2
    while cand.lower() in used:
        cand, n = f"{base}_{n}{tail}", n + 1
    used.add(cand.lower())
    return cand


def render_chat(c: Chat, title: str, theme: str | None = None, accent: str = DEFAULT_ACCENT,
                mono: bool = False, compact: bool = False) -> str:
    """Standalone page (theme=None: top bar, toggles, scripts) or embedded view
    (theme='dark'|'light': no scripts; used in the app's sandboxed iframe and for PDFs).
    compact=True gives the one-line-per-message layout (far fewer printed pages)."""
    embedded = theme is not None
    accent = _accent(accent)
    me = c.senders[0].lower() if c.senders else ""
    rows: list[str] = []
    last_day = None
    prev: Msg | None = None
    for m in c.msgs:
        if m.when and m.when.date() != last_day:
            last_day = m.when.date()
            rows.append(f'<div class="day">{html.escape(_fmt_day(m.when))}</div>')
            prev = None
        cont = bool(
            prev and prev.sender.lower() == m.sender.lower() and prev.when and m.when
            and (m.when - prev.when) < timedelta(minutes=5)
        )
        cls = "msg " + ("me" if m.sender.lower() == me else "them") + (" cont" if cont else " first")
        t = m.when.strftime("%H:%M") if m.when else "--:--"
        rows.append(
            f'<div class="{cls}"><div class="av" style="background:{_av_color(m.sender)}">'
            f'{html.escape(_initials(m.sender))}</div><div class="bub"><div class="hd">'
            f'<b>{html.escape(m.sender)}</b><span class="t mono">{t}</span></div>'
            f'<div class="tx">{html.escape(m.body) or "(no text)"}</div></div></div>'
        )
        prev = m
    chips = "".join(f'<span class="chip">{html.escape(p)}</span>' for p in c.participants)
    span = f"{c.start:%d %b %Y} to {c.end:%d %b %Y}" if c.start and c.end else "undated"
    if embedded:
        root = f" data-theme='{theme}' class='emb{' bw' if mono else ''}{' compact' if compact else ''}'"
    else:
        root = " class='compact'" if compact else ""
    return (
        f"<!doctype html><html lang='en'{root}><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'><title>{html.escape(title)}</title>"
        f"<style>{CHAT_CSS}:root{{--accent:{accent};--on:{_on_color(accent)}}}"
        f"{'@page{margin:8mm}' if compact else ''}</style>{'' if embedded else THEME_HEAD_JS}</head><body>"
        f"{'' if embedded else _topbar('Teams chat transcript')}"
        f"<div class='wrap'><header class='top'><h1>{html.escape(title)}</h1>"
        f"<div class='meta'><span class='mono'>{len(c.msgs)}</span> messages &nbsp;|&nbsp; {span} &nbsp;|&nbsp; times in UTC</div>"
        f"<div class='chips'>{chips}</div></header>{''.join(rows)}</div>"
        f"{'' if embedded else THEME_BODY_JS}</body></html>"
    )


def render_index(entries: list[tuple[str, str, Chat]], source: str, accent: str = DEFAULT_ACCENT) -> str:
    accent = _accent(accent)

    def item(fn: str, title: str, c: Chat) -> str:
        span = f" &nbsp; {c.start:%d %b %Y} to {c.end:%d %b %Y}" if c.start and c.end else ""
        return (
            f'<a class="item" href="{html.escape(fn)}"><span class="t">{html.escape(title)}</span>'
            f'<span class="meta"><span class="mono">{len(c.msgs)}</span> msgs{span}</span></a>'
        )

    items = "".join(item(*e) for e in entries)
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Teams chat export</title>"
        f"<style>{CHAT_CSS}:root{{--accent:{accent};--on:{_on_color(accent)}}}</style>{THEME_HEAD_JS}</head>"
        f"<body>{_topbar('Index of conversations')}"
        "<div class='wrap'><header class='top'><h1>Teams chat export</h1>"
        f"<div class='meta'>Source: <span class='mono'>{html.escape(source)}</span> &nbsp;|&nbsp; "
        f"{len(entries)} conversations</div></header><div class='list'>{items}</div></div>"
        f"{THEME_BODY_JS}</body></html>"
    )


def write_output(chats: list[Chat], out_dir: Path, source: str, log: Callable[[str], None],
                 accent: str = DEFAULT_ACCENT, compact: bool = False) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    used: set[str] = set()
    entries: list[tuple[str, str, Chat]] = []
    for c in chats:
        title = chat_title(c)
        fn = _file_base(c, used, compact) + ".html"
        (out_dir / fn).write_text(render_chat(c, title, accent=accent, compact=compact), encoding="utf-8")
        entries.append((fn, title, c))
        log(f"  wrote {fn}  ({len(c.msgs)} msgs)")
    (out_dir / "index.html").write_text(render_index(entries, source, accent), encoding="utf-8")
    with open(out_dir / "all_messages.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["chat_file", "time_utc", "sender", "participants", "body"])
        for fn, _t, c in entries:
            for m in c.msgs:
                w.writerow([fn, m.when.isoformat(sep=" ") if m.when else "", m.sender,
                            "; ".join(c.participants), m.body])
    return len(entries)


# ----------------------------------------------------------------------------
# PDF export: print the same HTML through Edge/Chrome headless (offline)
# ----------------------------------------------------------------------------

def find_browser() -> str | None:
    cands = []
    for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if base:
            cands += [Path(base) / "Microsoft/Edge/Application/msedge.exe",
                      Path(base) / "Google/Chrome/Application/chrome.exe"]
    for p in cands:
        if p.is_file():
            return str(p)
    for name in ("msedge", "microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
        w = shutil.which(name)
        if w:
            return w
    return None


def html_to_pdf(exe: str, html_path: Path, pdf_path: Path) -> tuple[bool, str]:
    prof = tempfile.mkdtemp(prefix="pstpdf_")
    err = ""
    try:
        for headless in ("--headless=new", "--headless"):
            if pdf_path.exists():
                pdf_path.unlink()
            p = subprocess.run(
                [exe, headless, "--disable-gpu", "--no-first-run", "--no-pdf-header-footer",
                 "--print-to-pdf-no-header", f"--user-data-dir={prof}", f"--print-to-pdf={pdf_path}",
                 html_path.as_uri()],
                capture_output=True, text=True, timeout=90,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            err = (p.stderr or p.stdout or "")[-300:]
            if pdf_path.is_file() and pdf_path.stat().st_size > 0:
                return True, ""
        return False, err or "no PDF produced"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    finally:
        shutil.rmtree(prof, ignore_errors=True)


def write_pdfs(chats: list[Chat], out_dir: Path, mono: bool, accent: str,
               log: Callable[[str], None], compact: bool = False, target: Path | None = None) -> int:
    """PDFs into out_dir/pdf, or - for exactly one chat - straight to `target` (a file
    path the user picked in a Save dialog)."""
    exe = find_browser()
    if not exe:
        log("ERROR: no Edge or Chrome found for PDF output. Export HTML, open it, and use Print / PDF.")
        return 0
    pdf_dir = out_dir / "pdf"
    if target:
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        pdf_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="pstpdf_html_"))
    used: set[str] = set()
    ok_n = 0
    try:
        for c in chats:
            base = _file_base(c, used, compact)
            h = tmp / (base + ".html")
            h.write_text(render_chat(c, chat_title(c), "light", accent, mono, compact), encoding="utf-8")
            dest = target if (target and len(chats) == 1) else pdf_dir / (base + ".pdf")
            ok, err = html_to_pdf(exe, h, dest)
            if ok:
                ok_n += 1
                log(f"  wrote {dest if target else 'pdf/' + base + '.pdf'}")
            else:
                log(f"ERROR: {dest.name} failed: {err}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return ok_n


# ----------------------------------------------------------------------------
# Pipeline
# ----------------------------------------------------------------------------

def parse_date(s: str) -> datetime | None:
    s = (s or "").strip()
    return datetime.strptime(s, "%Y-%m-%d") if s else None


def read_chats(pst: str, scan_all: bool, log: Callable[[str], None]) -> list[Chat]:
    """Read the PST and group it into conversations (slow part, no filters)."""
    log(f"Reading {pst}")
    msgs = read_pst(pst, log, scan_all)
    log(f"{len(msgs)} items read")
    if msgs:
        classes: dict[str, int] = defaultdict(int)
        for m in msgs:
            classes[m.msg_class or "(none)"] += 1
        log("Message classes: " + ", ".join(f"{k} x{v}" for k, v in sorted(classes.items())))
    msgs = dedupe(msgs)
    log(f"{len(msgs)} after de-duplication")
    chats = group_chats(msgs)
    n_threaded = sum(1 for c in chats if c.key != "unthreaded")
    log(f"{len(chats)} conversation groups ({n_threaded} with a Teams thread id)")
    return chats


def select_chats(chats: list[Chat], users: list[str], one_to_one: bool, d_from: str, d_to: str,
                 log: Callable[[str], None]) -> list[Chat]:
    """Apply the filters (users, dates, Hide group chats). Fast; does not touch the PST."""
    chats = filter_chats(chats, users, one_to_one, parse_date(d_from), parse_date(d_to))
    log(f"{len(chats)} conversations after filters")
    if not chats:
        log("Nothing found. Loosen the filters or untick Hide group chats.")
    return chats


def load_chats(pst: str, users: list[str], one_to_one: bool, d_from: str, d_to: str,
               scan_all: bool, log: Callable[[str], None]) -> list[Chat]:
    parse_date(d_from), parse_date(d_to)   # fail early on a bad date, before the slow read
    return select_chats(read_chats(pst, scan_all, log), users, one_to_one, d_from, d_to, log)


def run(pst: str, out: str, users: list[str], one_to_one: bool, d_from: str, d_to: str,
        scan_all: bool, log: Callable[[str], None], pdf: str = "", accent: str = DEFAULT_ACCENT,
        compact: bool = False) -> None:
    chats = load_chats(pst, users, one_to_one, d_from, d_to, scan_all, log)
    if not chats:
        return
    n = write_output(chats, Path(out), pst, log, accent, compact)
    log(f"Done: {n} files + index.html + all_messages.csv in {out}")
    if pdf:
        k = write_pdfs(chats, Path(out), pdf == "mono", accent, log, compact)
        log(f"{k} PDF file(s) in {Path(out) / 'pdf'}")


def selftest(out: str, log: Callable[[str], None]) -> None:
    """Synthetic data through the real grouping, rendering and PDF path."""
    t0 = datetime(2026, 11, 3, 9, 14, 2)
    th = "19:3f2a9c10-77aa-4b2e-9d11-5c0a1e8b2f44_8d6e1c52-0a3b-4f7e-b2c9-71e4a9d05b63@unq.gbl.spaces"
    th2 = "19:aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb@thread.v2"
    mk = lambda s, mins, b, t, rec: Msg("Conversation History/Team Chat", "", s, t0 + timedelta(minutes=mins),
                                        b, thread=t, recipients=rec)
    msgs = [
        mk("Priya Raman", 0, "Did the supplier invoice come through?", th, ["Tomas Eklund"]),
        mk("Tomas Eklund", 3, "Yes, forwarded it to accounts just now.", th, ["Priya Raman"]),
        mk("Priya Raman", 4, "Thanks <b>both</b> & done.", th, ["Tomas Eklund"]),
        mk("Priya Raman", 5, "Also, can you confirm the rota?", th, ["Tomas Eklund"]),
        mk("Tomas Eklund", 1500, "Morning. Any update on the rota?", th, ["Priya Raman"]),
        mk("Tomas Eklund", 10, "Group chat, should be excluded in 1:1 mode", th2, ["Priya Raman", "Kofi Mensah"]),
    ]
    msgs.append(msgs[0])  # duplicate, must be removed
    msgs = dedupe(msgs)
    chats = filter_chats(group_chats(msgs), ["priya", "tomas"], True, None, None)
    assert len(chats) == 1 and len(chats[0].msgs) == 5, (len(chats), [len(c.msgs) for c in chats])
    n = write_output(chats, Path(out), "selftest", log)
    page = render_chat(chats[0], chat_title(chats[0]), "dark")
    assert "<script" not in page and "&lt;b&gt;both" in page
    assert "class='emb bw'" in render_chat(chats[0], "t", "light", mono=True)
    assert _on_color("#5E6AD2") == "#ffffff" and _on_color("#3DD68C") == "#101014"
    if find_browser():
        for style in ("colour", "mono"):
            k = write_pdfs(chats, Path(out) / style, style == "mono", DEFAULT_ACCENT, log)
            assert k == 1, f"{style} pdf failed"
    else:
        log("PDF check skipped: no Edge/Chrome found")
    log(f"selftest OK: {n} chat file(s) in {out}")


# ----------------------------------------------------------------------------
# App window: HTML UI in pywebview (Violet Issue chrome, Teams-style chats)
# ----------------------------------------------------------------------------

APP_HTML = r"""<!doctype html><html lang="en" data-theme="dark"><head><meta charset="utf-8">
<title>Teams Threader</title>
<style>
:root{--bg:#101014;--neu:#1B1B25;--surf:#1F1F2E;--elev:#252536;--bd:#2C2C3A;--tx:#F1F1F4;--mu:#8A8F98;
--primary:#5E6AD2;--on-primary:#fff;--err:#EB5757;--ok:#3DD68C;
--primary-h:color-mix(in srgb,var(--primary) 85%,#000);--sel:color-mix(in srgb,var(--primary) 10%,transparent);
--ring:color-mix(in srgb,var(--primary) 15%,transparent);
--body:Inter,"Segoe UI",system-ui,-apple-system,sans-serif;--mono:"JetBrains Mono",Consolas,Menlo,monospace;color-scheme:dark}
:root[data-theme=light]{--bg:#f7f7fa;--neu:#ffffff;--surf:#efeff5;--elev:#ffffff;--bd:#dedee8;--tx:#1b1b25;--mu:#6b7080;color-scheme:light}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{background:var(--bg);color:var(--tx);font:400 14px/1.5 var(--body);display:flex;flex-direction:column;overflow:hidden}
.topbar{height:44px;display:flex;align-items:center;gap:8px;padding:0 16px;background:var(--neu);border-bottom:1px solid var(--bd);flex:none}
.brand{font-size:16px;font-weight:600;letter-spacing:-.03em}
.brand i{font-style:normal;color:var(--primary)}
.tagline{flex:1;color:var(--mu);font-size:13px;margin-left:8px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sw{width:16px;height:16px;border-radius:9999px;border:2px solid transparent;padding:0;cursor:pointer;transition:transform .1s}
.sw:hover{transform:scale(1.15)}.sw.on{border-color:var(--tx)}
kbd{display:inline-flex;align-items:center;height:20px;padding:0 6px;border-radius:9999px;background:var(--surf);
border:1px solid var(--bd);color:var(--mu);font:400 11px var(--mono);margin-left:6px}
.btn.primary kbd{background:rgba(0,0,0,.18);border-color:transparent;color:inherit}
.btn{height:32px;padding:0 12px;display:inline-flex;align-items:center;background:transparent;border:1px solid var(--bd);
border-radius:6px;color:var(--tx);font:500 13px var(--body);cursor:pointer;transition:border-color .1s,background .1s;white-space:nowrap}
.btn:hover:not(:disabled){border-color:var(--mu)}
.btn.sm{height:28px}
.btn:focus-visible,input:focus-visible,select:focus-visible{outline:none;border-color:var(--primary);box-shadow:0 0 0 2px var(--ring)}
.btn:disabled{opacity:.45;cursor:default}
.btn.primary{background:var(--primary);border-color:var(--primary);color:var(--on-primary)}
.btn.primary:hover:not(:disabled){background:var(--primary-h);border-color:var(--primary-h)}
.btn.on{border-color:var(--primary);background:var(--sel)}
.btn.ghost{border-color:transparent;color:var(--mu)}.btn.ghost:hover:not(:disabled){color:var(--tx);background:var(--surf);border-color:transparent}
main{flex:1;min-height:0;display:grid;grid-template-columns:300px 280px 1fr}
.col{min-height:0;display:flex;flex-direction:column;border-right:1px solid var(--bd)}
.col:last-child{border-right:0}
.side{background:var(--neu)}
.pad{padding:16px;overflow:auto}
label.l{display:block;font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--mu);margin:14px 0 4px}
.pad>label.l:first-child{margin-top:0}
input[type=text],select{width:100%;height:32px;padding:4px 10px;background:var(--bg);border:1px solid var(--bd);border-radius:6px;
color:var(--tx);font:400 14px var(--body)}
input::placeholder{color:var(--mu)}
input[type=text]:focus,select:focus{border-color:var(--primary);box-shadow:0 0 0 2px var(--ring);outline:none}
.row{display:flex;gap:8px}.row>input{flex:1;min-width:0}
.two{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.chk{display:flex;gap:8px;align-items:flex-start;margin-top:10px;font-size:13px;color:var(--mu);cursor:pointer}
.chk input{accent-color:var(--primary);margin-top:3px}
.dwrap{position:relative}
.dwrap input[type=text]{padding-right:30px}
.cal{position:absolute;right:3px;top:50%;transform:translateY(-50%);width:24px;height:24px;display:flex;align-items:center;
justify-content:center;background:transparent;border:0;border-radius:4px;color:var(--mu);cursor:pointer}
.cal:hover,.cal:focus-visible{color:var(--tx);background:var(--surf);outline:none}
.dwrap input[type=date]{position:absolute;left:0;bottom:0;width:100%;height:1px;opacity:0;pointer-events:none;border:0;padding:0}
.chk{position:relative}
.info{display:inline-flex;align-items:center;justify-content:center;color:var(--mu);font-size:14px;line-height:1;cursor:help;
margin-top:1px;border-radius:9999px;outline:none}
.info:hover,.info:focus-visible{color:var(--tx)}
.info:focus-visible{box-shadow:0 0 0 2px var(--ring)}
.tip{display:none;position:absolute;left:0;right:0;top:calc(100% + 6px);z-index:8;padding:6px 10px;background:var(--elev);
border:1px solid var(--bd);border-radius:6px;color:var(--tx);font:400 12px/1.45 var(--body);text-align:left;
box-shadow:0 8px 24px rgba(0,0,0,.3);pointer-events:none}
.info:hover .tip,.info:focus .tip{display:block}
.actions{display:flex;gap:8px;margin-top:16px;flex-wrap:wrap}
#log{margin-top:16px;background:var(--bg);border:1px solid var(--bd);border-radius:8px;padding:8px 12px;
font:400 12px/1.6 var(--mono);color:var(--mu);height:170px;overflow:auto;white-space:pre-wrap;word-break:break-word}
#log .err{color:var(--err)}#log .ok{color:var(--ok)}
.hdr{height:36px;display:flex;align-items:center;padding:0 16px;border-bottom:1px solid var(--bd);flex:none;
font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--mu)}
#list{overflow:auto;flex:1}
.item{min-height:36px;padding:6px 16px;cursor:pointer;border-left:2px solid transparent}
.item:hover{background:var(--surf)}
.item.on{background:var(--sel);border-left-color:var(--primary);box-shadow:0 0 24px color-mix(in srgb,var(--primary) 15%,transparent)}
.item .t{font-weight:500;font-size:14px;overflow:hidden;text-overflow:ellipsis;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.item .m{font:400 11px var(--mono);color:var(--mu)}
.empty{padding:24px 16px;color:var(--mu);font-size:13px}
iframe{flex:1;border:0;width:100%;background:transparent}
#pal{position:fixed;inset:0;background:rgba(0,0,0,.4);backdrop-filter:blur(4px);display:none;align-items:flex-start;justify-content:center;padding-top:14vh;z-index:9}
#pal.open{display:flex}
#pbox{width:560px;max-width:92vw;background:var(--surf);border:1px solid var(--bd);border-radius:12px;box-shadow:0 24px 48px rgba(0,0,0,.4);overflow:hidden}
#pq{width:100%;height:44px;border:0;border-bottom:1px solid var(--bd);border-radius:0;background:transparent;font-size:16px;padding:0 16px}
#pq:focus{box-shadow:none}
#pres{max-height:340px;overflow:auto;padding:4px}
.pi{height:36px;display:flex;align-items:center;gap:8px;padding:0 12px;border-radius:8px;cursor:pointer;font-size:14px}
.pi .g{font-size:11px;color:var(--mu);width:56px;text-transform:uppercase;letter-spacing:.05em;font-weight:600;flex:none}
.pi .n{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pi.on{background:var(--sel)}
@media (max-width:1100px){main{grid-template-columns:300px 1fr}.col.viewer{display:none}}
</style></head><body>
<div class="topbar"><span class="brand">Teams <i>Threader</i></span>
<span class="tagline">Purview PST to readable Teams chats. Runs offline.</span>
<button class="btn sm ghost" id="theme">Light mode<kbd>Ctrl T</kbd></button></div>
<main>
<section class="col side"><div class="pad">
<label class="l" for="pst">PST file</label><div class="row"><input type="text" id="pst" spellcheck="false"><button class="btn" id="bpst">Browse</button></div>
<label class="l" for="out">Save exports to (asks each time)</label><div class="row"><input type="text" id="out" spellcheck="false"><button class="btn" id="bout">Browse</button></div>
<label class="l" for="u1">Filter user / email 1</label><input type="text" id="u1" spellcheck="false" placeholder="optional: name or email">
<label class="l" for="u2">Filter user / email 2</label><input type="text" id="u2" spellcheck="false" placeholder="optional: name or email">
<div class="two"><div><label class="l" for="df">From</label><div class="dwrap"><input type="text" id="df" placeholder="YYYY-MM-DD" autocomplete="off"><button type="button" class="cal" aria-label="Pick a From date" title="Pick a date"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="12" height="11" rx="2"/><path d="M2 6.5h12M5.5 1.5v3M10.5 1.5v3"/></svg></button><input type="date" tabindex="-1" aria-hidden="true"></div></div>
<div><label class="l" for="dt">To</label><div class="dwrap"><input type="text" id="dt" placeholder="YYYY-MM-DD" autocomplete="off"><button type="button" class="cal" aria-label="Pick a To date" title="Pick a date"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="12" height="11" rx="2"/><path d="M2 6.5h12M5.5 1.5v3M10.5 1.5v3"/></svg></button><input type="date" tabindex="-1" aria-hidden="true"></div></div></div>
<label class="chk" title="Show only one-to-one chats. Group chats and meeting chats are left out."><input type="checkbox" id="one"><span>Hide group chats</span></label>
<label class="chk"><input type="checkbox" id="all"><span>Also scan non-Teams folders</span>
<span class="info" tabindex="0" role="note" aria-label="About scanning non-Teams folders" onclick="event.preventDefault()">&#9432;<span class="tip">Normally only Teams folders (such as TeamsMessagesData) are read. Tick this to read every folder in the PST, including ordinary email. Only needed if no chats are found.</span></span></label>
<div class="actions"><button class="btn primary" id="load">Load chats<kbd>Ctrl ↵</kbd></button></div>
<label class="l" for="pscope">Export</label>
<select id="pscope" aria-label="What to export"><option value="all">All conversations (into a folder)</option><option value="sel">Selected conversation (choose a file)</option></select>
<div class="two" style="margin-top:8px"><div><select id="pstyle" aria-label="Colour style (preview, HTML and PDF)"><option value="colour">Colour</option><option value="mono">Mono (saves ink)</option></select></div>
<div><button class="btn" id="compactbtn" aria-pressed="false" style="width:100%;justify-content:center" title="One line per message in the chat view and exports (far fewer printed pages). Ctrl+M">Compact mode</button></div></div>
<div class="actions" style="margin-top:8px"><button class="btn" id="export" disabled>Export HTML</button>
<button class="btn" id="pdf" disabled>Export PDF</button><button class="btn ghost" id="open" disabled>Open folder</button></div>
<div id="log" aria-live="polite"></div>
</div></section>
<section class="col"><div class="hdr" id="count">Conversations</div><div id="list"><div class="empty">Load a PST to list its chats.</div></div></section>
<section class="col viewer"><div class="hdr" id="vh">Chat</div><iframe id="view" sandbox="" title="Chat"></iframe></section>
</main>
<div id="pal"><div id="pbox"><input type="text" id="pq" placeholder="Type a command or conversation..." spellcheck="false"><div id="pres"></div></div></div>
<script>
const $=id=>document.getElementById(id);
const ACC=[["Violet","#5E6AD2"],["Blue","#2E90FA"],["Teal","#14B8A6"],["Emerald","#3DD68C"],["Pink","#E5509F"],["Orange","#F7953D"]];
let api=null,offset=0,version=-1,sel=-1,chats=[],compact=false,loaded=false,pending=false,S={theme:'dark',accent:'#5E6AD2'};
const logEl=$('log');
function addLog(s){const d=document.createElement('div');if(/^ERROR/.test(s))d.className='err';else if(/^Done|PDF file/.test(s))d.className='ok';
  d.textContent=s;logEl.appendChild(d);logEl.scrollTop=logEl.scrollHeight}
function lum(h){const n=parseInt(h.slice(1),16),c=[n>>16&255,n>>8&255,n&255].map(v=>{v/=255;return v<=.03928?v/12.92:Math.pow((v+.055)/1.055,2.4)});return .2126*c[0]+.7152*c[1]+.0722*c[2]}
function opts(){return{pst:$('pst').value.trim(),out:$('out').value.trim(),u1:$('u1').value.trim(),u2:$('u2').value.trim(),
d_from:$('df').value.trim(),d_to:$('dt').value.trim(),one:$('one').checked,all:$('all').checked,
style:$('pstyle').value,compact:compact,scope:$('pscope').value,sel:sel,accent:S.accent}}
function setBusy(b){$('load').firstChild.textContent=b?'Working...':'Load chats';[...document.querySelectorAll('#load,#export,#pdf')].forEach(x=>x.disabled=b||(x.id!=='load'&&!chats.length))}
function applyTheme(){document.documentElement.dataset.theme=S.theme;
  $('theme').firstChild.textContent=S.theme==='light'?'Dark mode':'Light mode';
  const r=document.documentElement.style;r.setProperty('--primary',S.accent);r.setProperty('--on-primary',lum(S.accent)>.2?'#101014':'#fff');
  if(sel>=0)showChat(sel)}
async function save(){await api.set_settings(S);applyTheme()}
function toggleTheme(){S.theme=S.theme==='light'?'dark':'light';save()}
function setAccent(h){S.accent=h;save()}
function renderList(list){
  chats=list;loaded=true;const el=$('list');el.textContent='';sel=-1;$('view').srcdoc='';
  $('count').textContent='Conversations ('+list.length+')';
  ['export','pdf','open'].forEach(i=>$(i).disabled=!list.length);
  if(!list.length){const d=document.createElement('div');d.className='empty';d.textContent='No conversations matched.';el.appendChild(d);return}
  list.forEach((c,i)=>{const d=document.createElement('div');d.className='item';d.dataset.i=i;
    const t=document.createElement('div');t.className='t';t.textContent=c.title;
    const m=document.createElement('div');m.className='m';m.textContent=c.n+' msgs'+(c.span?'  |  '+c.span:'');
    d.append(t,m);d.onclick=()=>showChat(i);el.appendChild(d)});
  showChat(0)}
async function showChat(i){sel=i;document.querySelectorAll('.item').forEach(e=>e.classList.toggle('on',+e.dataset.i===i));
  $('vh').textContent='Chat ('+($('pstyle').value==='mono'?'mono':'colour')+', '+(compact?'compact':'standard')+' preview)';
  $('view').srcdoc=await api.get_chat(i,S.theme,S.accent,$('pstyle').value==='mono',compact)}
async function poll(){
  const s=await api.poll(offset,version);offset=s.offset;s.log.forEach(addLog);
  if(s.chats){version=s.version;renderList(s.chats)}
  if(s.busy)setTimeout(poll,250);else{setBusy(false);if(pending){pending=false;reload()}}}
async function start(call){const r=await call;if(r.cancel)return;if(!r.ok){addLog('ERROR: '+r.error);return}setBusy(true);poll()}
function load(){if(!$('pst').value.trim()){addLog('ERROR: choose a PST file first.');return}start(api.load(opts()))}
/* Ticking Hide group chats / Also scan non-Teams folders reloads the list. Hide group chats
   only re-filters the already-read PST; scan non-Teams folders re-reads it. Waits if busy. */
function reload(){
  if(!loaded||!$('pst').value.trim())return;
  if($('load').disabled){pending=true;return}
  start(api.load({...opts(),refilter:true}))}
$('one').onchange=$('all').onchange=reload;
/* Calendar buttons: typing a date still works; the button opens a picker and fills the box. */
document.querySelectorAll('.dwrap').forEach(w=>{
  const t=w.querySelector('input[type=text]'),d=w.querySelector('input[type=date]'),b=w.querySelector('.cal');
  b.onclick=()=>{d.value=/^\d{4}-\d{2}-\d{2}$/.test(t.value.trim())?t.value.trim():'';
    try{d.showPicker()}catch(e){d.focus()}};
  d.onchange=()=>{if(d.value){t.value=d.value;t.dispatchEvent(new Event('input'))}}});
/* Every export asks where to save, whatever the layout or scope: "All conversations" opens a
   folder picker (starting in the Save-to folder), "Selected conversation" opens a Save dialog. */
async function doExport(kind,style){
  const o0=opts();
  if(o0.scope==='sel'&&o0.sel<0){addLog('ERROR: select a conversation first.');return}
  if(o0.scope!=='sel'&&!(await browseOut()))return;   /* cancelled: don't export */
  const o=opts();if(style)o.style=style;
  start(kind==='pdf'?api.export_pdf(o):api.export_html(o))}
function exportHtml(){doExport('html')}
function exportPdf(style){doExport('pdf',style)}
async function browsePst(){const p=await api.browse_pst();if(p){$('pst').value=p;if(!$('out').value)$('out').value=p.replace(/\.pst$/i,'')+'_readable'}}
async function browseOut(){const p=await api.browse_out($('out').value.trim());if(p){$('out').value=p;api.remember_out(p)}return p}
async function openOut(){const r=await api.open_folder($('out').value.trim());if(!r.ok)addLog('ERROR: '+r.error)}
$('bpst').onclick=browsePst;$('bout').onclick=browseOut;$('load').onclick=load;$('export').onclick=exportHtml;
$('pdf').onclick=()=>exportPdf();$('open').onclick=openOut;$('theme').onclick=toggleTheme;
$('pstyle').onchange=()=>{if(sel>=0)showChat(sel)};
/* Compact mode: the top-bar toggle and the Layout dropdown drive the same setting. */
function setCompact(on,persist=true){
  compact=on;$('compactbtn').classList.toggle('on',on);$('compactbtn').setAttribute('aria-pressed',on);
  if(sel>=0)showChat(sel);
  if(persist&&api){S.compact=on;api.set_settings(S)}}
$('compactbtn').onclick=()=>setCompact(!compact);
/* command palette */
let pitems=[],pi=0;
function allItems(){
  const a=[['Action','Load chats','Ctrl Enter',load],['Action','Export HTML','',exportHtml],
   ['Action','Export PDF (colour)','',()=>exportPdf('colour')],['Action','Export PDF (mono, saves ink)','',()=>exportPdf('mono')],
   ['Action','Toggle light / dark','Ctrl T',toggleTheme],['Action','Browse for PST','Ctrl O',browsePst],
   ['Action','Browse for output folder','',browseOut],['Action','Open output folder','',openOut],
   ['Action','Preview: colour','',()=>{$('pstyle').value='colour';$('pstyle').onchange()}],
   ['Action','Preview: mono','',()=>{$('pstyle').value='mono';$('pstyle').onchange()}],
   ['Action','Compact mode: on','Ctrl M',()=>setCompact(true)],
   ['Action','Compact mode: off','',()=>setCompact(false)]];
  ACC.forEach(([n,h])=>a.push(['Accent','Accent: '+n,'',()=>setAccent(h)]));
  chats.forEach((c,i)=>a.push(['Chat',c.title,'',()=>showChat(i)]));return a}
function renderPal(){
  const q=$('pq').value.toLowerCase();pitems=allItems().filter(x=>x[1].toLowerCase().includes(q));pi=Math.min(pi,Math.max(0,pitems.length-1));
  const el=$('pres');el.textContent='';
  pitems.forEach((x,i)=>{const d=document.createElement('div');d.className='pi'+(i===pi?' on':'');
    const g=document.createElement('span');g.className='g';g.textContent=x[0];const n=document.createElement('span');n.className='n';n.textContent=x[1];
    d.append(g,n);if(x[2]){const k=document.createElement('kbd');k.textContent=x[2];d.appendChild(k)}
    d.onclick=()=>runPal(i);el.appendChild(d)})}
function openPal(){$('pal').classList.add('open');$('pq').value='';pi=0;renderPal();$('pq').focus()}
function closePal(){$('pal').classList.remove('open')}
function runPal(i){const x=pitems[i];closePal();if(x)x[3]()}
$('pal').onclick=e=>{if(e.target===$('pal'))closePal()};
$('pq').oninput=()=>{pi=0;renderPal()};
document.addEventListener('keydown',e=>{
  if($('pal').classList.contains('open')){
    if(e.key==='Escape'){closePal()}
    else if(e.key==='ArrowDown'){e.preventDefault();pi=Math.min(pi+1,pitems.length-1);renderPal()}
    else if(e.key==='ArrowUp'){e.preventDefault();pi=Math.max(pi-1,0);renderPal()}
    else if(e.key==='Enter'){e.preventDefault();runPal(pi)}
    return}
  if(!e.ctrlKey)return;
  if(e.key==='Enter'){e.preventDefault();load()}
  else if(e.key==='t'){e.preventDefault();toggleTheme()}
  else if(e.key==='m'){e.preventDefault();$('compactbtn').click()}
  else if(e.key==='o'){e.preventDefault();browsePst()}
  else if(e.key==='k'){e.preventDefault();openPal()}});
window.addEventListener('pywebviewready',async()=>{api=window.pywebview.api;S=await api.get_settings();applyTheme();setCompact(!!S.compact,false);
  if(S.out&&!$('out').value)$('out').value=S.out;
  addLog('Ready. Choose a PST, enter the two users, then Load chats.')});
</script></body></html>"""

_CFG_FILE = Path.home() / ".pst_chat_export.json"
_APP_BG = {"dark": "#101014", "light": "#f7f7fa"}


def _load_cfg() -> dict:
    try:
        d = json.loads(_CFG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    out = d.get("out") if isinstance(d.get("out"), str) else ""
    return {"theme": d.get("theme") if d.get("theme") in _APP_BG else "dark",
            "accent": _accent(d.get("accent")),
            "compact": d.get("compact") is True,
            "out": out if out and Path(out).is_dir() else ""}


def _save_cfg(**changes) -> None:
    cfg = _load_cfg()
    cfg.update(changes)
    try:
        _CFG_FILE.write_text(json.dumps(cfg), encoding="utf-8")
    except OSError:
        pass


class Api:
    """Bridge exposed to the page as window.pywebview.api.*  (state is _private
    so pywebview does not try to introspect it)."""

    def __init__(self) -> None:
        self._window = None
        self._lock = threading.Lock()
        self._log: list[str] = []
        self._busy = False
        self._chats: list[Chat] = []
        self._raw: list[Chat] | None = None      # whole PST, grouped but unfiltered
        self._raw_key: tuple | None = None       # (pst path, scan_all) the cache belongs to
        self._source = ""
        self._version = 0

    def set_window(self, w) -> None:
        self._window = w

    def _say(self, s: str) -> None:
        with self._lock:
            self._log.append(s)

    def _start(self, fn: Callable[[], None]) -> dict:
        with self._lock:
            if self._busy:
                return {"ok": False, "error": "Already working."}
            self._busy = True

        def work() -> None:
            try:
                fn()
            except SystemExit as e:
                self._say(f"ERROR: {e}")
            except Exception as e:  # surface everything in the log pane
                self._say(f"ERROR: {type(e).__name__}: {e}")
            finally:
                with self._lock:
                    self._busy = False

        threading.Thread(target=work, daemon=True).start()
        return {"ok": True}

    # --- settings persisted between launches ---
    def get_settings(self) -> dict:
        return _load_cfg()

    def set_settings(self, s: dict) -> bool:
        _save_cfg(theme=s.get("theme") if s.get("theme") in _APP_BG else "dark", accent=_accent(s.get("accent")),
                  compact=s.get("compact") is True)
        return True

    def remember_out(self, path: str) -> bool:
        """Last chosen save folder, offered again next launch."""
        if isinstance(path, str) and Path(path).is_dir():
            _save_cfg(out=path)
        return True

    # --- native file dialogs ---
    def _dialog(self, kind: str, **kw):
        import webview
        try:
            dt = getattr(webview.FileDialog, kind)
        except AttributeError:  # older pywebview
            dt = getattr(webview, kind + "_DIALOG")
        r = self._window.create_file_dialog(dt, **kw)
        if r:
            return r[0] if isinstance(r, (list, tuple)) else r
        return ""

    def browse_pst(self) -> str:
        return self._dialog("OPEN", file_types=("PST files (*.pst)", "All files (*.*)"))

    def browse_out(self, start: str = "") -> str:
        """Folder picker, opening in `start` when that folder exists."""
        kw = {"directory": start} if start and Path(start).is_dir() else {}
        return self._dialog("FOLDER", **kw)

    # --- load / poll / view / export ---
    def load(self, o: dict) -> dict:
        users = [u for u in (o.get("u1", ""), o.get("u2", "")) if u]

        key = (o["pst"], bool(o.get("all")))

        def job() -> None:
            parse_date(o.get("d_from", "")), parse_date(o.get("d_to", ""))   # bad date: fail before reading
            if o.get("refilter") and self._raw is not None and self._raw_key == key:
                self._say("Re-applying filters (PST already read)...")
                raw = self._raw
            else:
                raw = read_chats(o["pst"], bool(o.get("all")), self._say)
                self._raw, self._raw_key = raw, key
            chats = select_chats(raw, users, bool(o.get("one")), o.get("d_from", ""), o.get("d_to", ""), self._say)
            with self._lock:
                self._chats, self._source = chats, o["pst"]
                self._version += 1

        return self._start(job)

    def poll(self, offset: int, version: int) -> dict:
        with self._lock:
            lines = self._log[offset:]
            res = {"log": lines, "offset": offset + len(lines), "busy": self._busy, "version": self._version,
                   "chats": None}
            if self._version != version:
                res["chats"] = [
                    {"title": chat_title(c), "n": len(c.msgs),
                     "span": f"{c.start:%d %b %Y} to {c.end:%d %b %Y}" if c.start and c.end else ""}
                    for c in self._chats
                ]
            return res

    def get_chat(self, i: int, theme: str, accent: str, mono: bool, compact: bool = False) -> str:
        c = self._chats[int(i)]
        return render_chat(c, chat_title(c), theme if theme in _APP_BG else "dark", _accent(accent),
                           bool(mono), bool(compact))

    def export_html(self, o: dict) -> dict:
        if not self._chats:
            return {"ok": False, "error": "Nothing loaded."}
        accent, compact = _accent(o.get("accent")), bool(o.get("compact"))
        out = o.get("out") or ""
        if o.get("scope") == "sel":
            i = int(o.get("sel", -1))
            if not 0 <= i < len(self._chats):
                return {"ok": False, "error": "Select a conversation first."}
            c = self._chats[i]
            start = out if out and Path(out).is_dir() else str(Path.home() / "Downloads")
            picked = self._dialog("SAVE", directory=start, save_filename=_file_base(c, set(), compact) + ".html",
                                  file_types=("HTML files (*.html)",))
            if not picked:
                return {"ok": False, "cancel": True}
            target = Path(picked)
            if target.suffix.lower() not in (".html", ".htm"):
                target = target.with_suffix(".html")

            def one() -> None:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(render_chat(c, chat_title(c), accent=accent, compact=compact), encoding="utf-8")
                self._say(f"Done: wrote {target}")

            return self._start(one)

        def job() -> None:
            n = write_output(self._chats, Path(out), self._source, self._say, accent, compact)
            self._say(f"Done: {n} files + index.html + all_messages.csv in {out}")

        return self._start(job)

    def export_pdf(self, o: dict) -> dict:
        if not self._chats:
            return {"ok": False, "error": "Nothing loaded."}
        chats = self._chats
        target: Path | None = None
        out = o.get("out") or ""
        compact = bool(o.get("compact"))
        if o.get("scope") == "sel":
            i = int(o.get("sel", -1))
            if not 0 <= i < len(chats):
                return {"ok": False, "error": "Select a chat first."}
            chats = [chats[i]]
            # One chat: let the user choose exactly where the PDF goes.
            start = out if out and Path(out).is_dir() else str(Path.home() / "Downloads")
            picked = self._dialog("SAVE", directory=start, save_filename=_file_base(chats[0], set(), compact) + ".pdf",
                                  file_types=("PDF files (*.pdf)",))
            if not picked:
                return {"ok": False, "cancel": True}
            target = Path(picked)
            if target.suffix.lower() != ".pdf":
                target = target.with_suffix(".pdf")
        mono = o.get("style") == "mono"

        def job() -> None:
            self._say(f"Writing PDF{'s' if len(chats) > 1 else ''} ({'mono' if mono else 'colour'}, "
                      f"{'compact' if compact else 'standard'}), {len(chats)} chat(s)...")
            k = write_pdfs(chats, Path(out or "."), mono, _accent(o.get("accent")), self._say, compact, target)
            self._say(f"{k} PDF file(s) in {target.parent if target else Path(out) / 'pdf'}")

        return self._start(job)

    def open_folder(self, path: str) -> dict:
        try:
            if not path or not Path(path).is_dir():
                return {"ok": False, "error": "Output folder does not exist yet. Export first."}
            if os.name == "nt":
                os.startfile(path)  # noqa
            else:
                subprocess.Popen(["xdg-open", path])
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def app() -> None:
    import webview
    api = Api()
    window = webview.create_window(
        "Teams Threader", html=APP_HTML, js_api=api, width=1280, height=820, min_size=(900, 600),
        background_color=_APP_BG[_load_cfg()["theme"]],
    )
    api.set_window(window)
    webview.start()


# ----------------------------------------------------------------------------
# Dependencies
# ----------------------------------------------------------------------------

# import name -> pip name
DEPS_READ = {"pypff": "libpff-python"}
DEPS_APP = {"pypff": "libpff-python", "webview": "pywebview"}


def _importable(mod: str) -> bool:
    import importlib
    importlib.invalidate_caches()
    try:
        importlib.import_module(mod)
        return True
    except ImportError:
        return False


def _pip_install(deps: dict[str, str]) -> tuple[bool, str]:
    """Install into the interpreter running this script; retry with --user."""
    pkgs = list(deps.values())
    last = ""
    for extra in ([], ["--user"]):
        p = subprocess.run([sys.executable, "-m", "pip", "install", *pkgs, *extra],
                           capture_output=True, text=True)
        last = (p.stdout + p.stderr).strip()[-1500:]
        if p.returncode == 0 and all(_importable(m) for m in deps):
            return True, last
    return False, last


def ensure_dependencies(deps: dict[str, str], use_gui: bool) -> bool:
    """True when every dependency imports, offering to pip install any missing."""
    missing = {m: p for m, p in deps.items() if not _importable(m)}
    if not missing:
        return True
    names = ", ".join(missing.values())
    msg = f"This tool needs: {names}\nThey are not installed.\n\nInstall now with pip?"
    manual = f"{sys.executable} -m pip install {' '.join(missing.values())}"
    if use_gui:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk(); r.withdraw()
        if not messagebox.askyesno("Missing dependencies", msg):
            r.destroy(); return False
        ok, out = _pip_install(missing)
        if ok:
            messagebox.showinfo("Installed", f"Installed: {names}")
        else:
            messagebox.showerror("Install failed", f"Could not install {names}.\n\nTry manually:\n  {manual}\n\nLast output:\n{out}")
        r.destroy()
        return ok
    try:
        ans = input(msg.replace("\n\n", " ").replace("\n", " ") + " [y/N] ").strip().lower()
    except EOFError:  # non-interactive run: never install silently
        ans = ""
    if ans not in ("y", "yes"):
        print(f"Install manually: {manual}")
        return False
    ok, out = _pip_install(missing)
    print("Installed." if ok else f"Install failed:\n{out}")
    return ok


def main() -> None:
    ap = argparse.ArgumentParser(description="Export Teams chats from a Purview PST to readable HTML/PDF.")
    ap.add_argument("--pst"); ap.add_argument("--out")
    ap.add_argument("--users", nargs="*", default=[])
    ap.add_argument("--hide-groups", action="store_true", help="hide group chats (default shows them)")
    ap.add_argument("--from", dest="d_from", default=""); ap.add_argument("--to", dest="d_to", default="")
    ap.add_argument("--scan-all", action="store_true")
    ap.add_argument("--pdf", choices=["colour", "mono"], default="", help="also write PDFs (mono = black and white, saves ink)")
    ap.add_argument("--accent", default=DEFAULT_ACCENT, help="accent colour as #RRGGBB")
    ap.add_argument("--compact", action="store_true", help="one line per message, far fewer printed pages")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest(a.out or "./selftest_out", print); return
    cli = bool(a.pst and a.out)
    if not ensure_dependencies(DEPS_READ if cli else DEPS_APP, use_gui=not cli):
        sys.exit(1)
    if cli:
        run(a.pst, a.out, a.users, a.hide_groups,a.d_from, a.d_to, a.scan_all, print, a.pdf, _accent(a.accent), a.compact)
        return
    app()


if __name__ == "__main__":
    main()
