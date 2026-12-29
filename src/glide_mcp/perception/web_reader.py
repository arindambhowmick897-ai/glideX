"""Lightweight background webpage reader for Teach Mode (zero external APIs).

Fetches a public webpage URL in the background via httpx (~200-500ms), strips scripts/styles,
and returns a compact structured summary (title, description, headings, nav links, text) so
the AI agent understands what a website does without clicking through every corner first.
Strictly blocks Banking/Payments, WhatsApp, and private/local network addresses.
"""

from __future__ import annotations

import ipaddress
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import httpx

from glide_mcp.security import RESTRICTED_TITLE_KEYWORDS

_PRIVATE_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})


class _CompactHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._cur_tag = ""
        self._in_title = False
        self._in_heading = False
        self._heading_tag = ""
        self._in_link = False
        self._in_button = False
        self.title = ""
        self.description = ""
        self.headings: list[str] = []
        self.nav_links: list[str] = []
        self.buttons: list[str] = []
        self.inputs: list[str] = []
        self.text_parts: list[str] = []
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        self._cur_tag = t
        if t in ("script", "style", "noscript", "svg", "iframe"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "title":
            self._in_title = True
            self._buf.clear()
        elif t == "meta" and attr_map.get("name", "").lower() == "description":
            desc = " ".join(attr_map.get("content", "").split())
            if desc and not self.description:
                self.description = desc[:280]
        elif t in ("h1", "h2", "h3"):
            self._in_heading = True
            self._heading_tag = t.upper()
            self._buf.clear()
        elif t == "a":
            self._in_link = True
            self._buf.clear()
        elif t == "button" or attr_map.get("role", "").lower() == "button":
            self._in_button = True
            self._buf.clear()
        elif t in ("input", "select", "textarea"):
            itype = attr_map.get("type", t).lower()
            if itype != "hidden":
                label = (
                    attr_map.get("aria-label")
                    or attr_map.get("placeholder")
                    or attr_map.get("name")
                    or itype
                ).strip()
                desc = f"{itype}:{label[:50]}" if label else itype
                if desc not in self.inputs and len(self.inputs) < 16:
                    self.inputs.append(desc)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg", "iframe"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if t == "title" and self._in_title:
            self._in_title = False
            self.title = " ".join("".join(self._buf).split())[:160]
        elif t in ("h1", "h2", "h3") and self._in_heading:
            self._in_heading = False
            h = " ".join("".join(self._buf).split())[:110]
            tagged = f"{self._heading_tag}: {h}" if h else ""
            if tagged and tagged not in self.headings and len(self.headings) < 20:
                self.headings.append(tagged)
        elif t == "a" and self._in_link:
            self._in_link = False
            lbl = " ".join("".join(self._buf).split())[:55]
            if lbl and len(lbl) >= 2 and lbl not in self.nav_links and len(self.nav_links) < 22:
                self.nav_links.append(lbl)
        elif (t == "button" or self._in_button) and self._in_button:
            self._in_button = False
            lbl = " ".join("".join(self._buf).split())[:60]
            if lbl and len(lbl) >= 2 and lbl not in self.buttons and len(self.buttons) < 18:
                self.buttons.append(lbl)

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        cleaned = " ".join(data.split())
        if not cleaned:
            return
        if self._in_title or self._in_heading or self._in_link or self._in_button:
            self._buf.append(cleaned)
        if len(self.text_parts) < 220:
            self.text_parts.append(cleaned)


def normalize_browser_url(raw: str | None) -> str | None:
    """Normalize a browser address-bar string into a clean http(s) URL if valid."""
    if not raw:
        return None
    s = raw.strip()
    if not s or " " in s:
        return None
    if not re.match(r"^https?://", s, flags=re.IGNORECASE):
        if re.match(r"^[a-z0-9.-]+\.[a-z]{2,}(/|$|\?)", s, flags=re.IGNORECASE):
            s = "https://" + s
        else:
            return None
    parsed = urlparse(s)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return s


def is_url_safe_to_fetch(url: str) -> tuple[bool, str]:
    """Block Banking/Payments, WhatsApp, and local/private network URLs (SSRF protection)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False, "Only http:// and https:// URLs are supported."
    host = (parsed.hostname or "").strip().lower()
    if not host or host in _PRIVATE_HOSTS or host.endswith(".local"):
        return False, f"Blocked local/private host '{host}'."
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False, f"Blocked private/reserved IP '{host}'."
    except ValueError:
        pass

    full_low = url.lower()
    for kw in RESTRICTED_TITLE_KEYWORDS:
        if kw in full_low:
            return (
                False,
                f"Restricted URL matched '{kw}' (Banking/Payments/WhatsApp) — ask the user before inspecting it.",
            )
    return True, "ok"


def parse_html_summary(html_text: str, url: str) -> dict[str, Any]:
    """Extract rich structured site overview (headings, CTAs, forms, full excerpt) from raw HTML."""
    parser = _CompactHTMLParser()
    parser.feed(html_text[:260_000])
    body_preview = " ".join(parser.text_parts)[:3200]
    return {
        "ok": True,
        "url": url,
        "title": parser.title,
        "description": parser.description,
        "headings": parser.headings,
        "buttons_and_ctas": parser.buttons,
        "forms_and_inputs": parser.inputs,
        "key_links": parser.nav_links,
        "summary_excerpt": body_preview,
    }


def fetch_page_summary(url: str, timeout: float = 5.0) -> dict[str, Any]:
    """Fetch a public webpage in the background and return a compact Teach Mode overview."""
    norm = normalize_browser_url(url)
    if not norm:
        return {"ok": False, "reason": f"Invalid URL: '{url}'"}
    safe, reason = is_url_safe_to_fetch(norm)
    if not safe:
        return {"ok": False, "ask_user_first": "Restricted URL" in reason, "reason": reason}
    try:
        resp = httpx.get(
            norm,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) glideX-Teach/1.0"},
        )
        # Re-check final redirected URL against Banking/WhatsApp/SSRF rules!
        final_url = str(resp.url)
        safe_final, reason_final = is_url_safe_to_fetch(final_url)
        if not safe_final:
            return {"ok": False, "ask_user_first": "Restricted URL" in reason_final, "reason": reason_final}
        ctype = (resp.headers.get("content-type") or "").lower()
        if "html" not in ctype and "text" not in ctype:
            return {"ok": False, "url": final_url, "reason": f"Non-HTML content-type: {ctype}"}
        return parse_html_summary(resp.text, final_url)
    except Exception as exc:
        return {"ok": False, "url": norm, "reason": f"Background fetch failed: {exc}"}
