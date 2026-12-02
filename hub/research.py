"""
Evidence gathering for the brief agent: pasted market notes plus public web
pages.

Fetching a user-supplied URL from a server is a classic SSRF risk (a URL
pointing at localhost, a cloud metadata address or an internal network
host). This module only fetches http/https URLs whose every resolved
address is public, re-checks that on every redirect hop, caps the download
size, and treats a failed fetch as "no evidence from that URL", never as a
crash.
"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from typing import Callable
from urllib.parse import urljoin, urlparse

import requests

from core.logging import get_logger

logger = get_logger(__name__)

MAX_BYTES = 1_000_000
MAX_CHARS_PER_PAGE = 6000
MAX_REDIRECTS = 3
USER_AGENT = "VoiceCloneLipsyncResearchBot/1.0"


class ResearchError(Exception):
    """A page could not be fetched safely."""


@dataclass
class EvidenceItem:
    label: str  # "E1", "E2", ... the brief must cite these
    source: str  # "notes" or the URL
    text: str

    def to_dict(self) -> dict:
        return asdict(self)


def is_public_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False
    if not infos:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (
            ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified
        ):
            return False
    return True


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if not self._skip_depth and data.strip():
            self.parts.append(data.strip())


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    return " ".join(" ".join(parser.parts).split())


def _default_get(url: str) -> requests.Response:
    return requests.get(
        url, timeout=15, allow_redirects=False, stream=True, headers={"User-Agent": USER_AGENT}
    )


def fetch_page_text(url: str, http_get: Callable[[str], requests.Response] = _default_get) -> str:
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not is_public_url(current):
            raise ResearchError(f"Refusing to fetch non-public or invalid URL: {current}")
        try:
            resp = http_get(current)
        except requests.exceptions.RequestException as exc:
            raise ResearchError(f"Could not fetch {current}: {exc}") from exc
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location")
            if not location:
                raise ResearchError(f"Redirect without a target from {current}")
            current = urljoin(current, location)
            continue
        if resp.status_code != 200:
            raise ResearchError(f"{current} returned HTTP {resp.status_code}")
        content_type = resp.headers.get("Content-Type", "")
        if "html" not in content_type and "text/plain" not in content_type:
            raise ResearchError(f"{current} is {content_type or 'an unknown type'}, not a text page")
        raw = next(resp.iter_content(chunk_size=MAX_BYTES), b"")
        body = raw.decode("utf-8", errors="replace")
        text = html_to_text(body) if "html" in content_type else " ".join(body.split())
        if not text:
            raise ResearchError(f"{current} had no readable text")
        return text[:MAX_CHARS_PER_PAGE]
    raise ResearchError(f"Too many redirects from {url}")


def collect_evidence(
    notes: str,
    urls: list[str],
    http_get: Callable[[str], requests.Response] = _default_get,
) -> tuple[list[EvidenceItem], list[str]]:
    """Return (evidence, problems). Problems are per-URL failures, not fatal."""
    evidence: list[EvidenceItem] = []
    problems: list[str] = []
    if notes and notes.strip():
        evidence.append(EvidenceItem(label="E1", source="notes", text=notes.strip()[:MAX_CHARS_PER_PAGE]))
    for url in urls:
        try:
            text = fetch_page_text(url, http_get)
        except ResearchError as exc:
            logger.warning("Evidence fetch skipped: %s", exc)
            problems.append(str(exc))
            continue
        evidence.append(EvidenceItem(label=f"E{len(evidence) + 1}", source=url, text=text))
    return evidence, problems
