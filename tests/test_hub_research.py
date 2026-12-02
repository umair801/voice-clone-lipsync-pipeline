import socket

import pytest
import requests

from hub import research
from hub.research import ResearchError, collect_evidence, fetch_page_text, html_to_text, is_public_url


def _fake_dns(mapping):
    def getaddrinfo(host, port, proto=0, **kw):
        if host not in mapping:
            raise socket.gaierror("unknown host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (mapping[host], port))]
    return getaddrinfo


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    monkeypatch.setattr(
        research.socket, "getaddrinfo",
        _fake_dns({
            "example.com": "93.184.216.34",
            "other.com": "8.8.8.8",
            "localhost": "127.0.0.1",
            "internal.corp": "10.0.0.5",
            "metadata": "169.254.169.254",
            "rebind.com": "192.168.1.10",
        }),
    )


class FakeResp:
    def __init__(self, status=200, body="", ctype="text/html", headers=None):
        self.status_code = status
        self._body = body.encode()
        self.headers = {"Content-Type": ctype, **(headers or {})}

    def iter_content(self, chunk_size=1):
        yield self._body


def test_public_url_checks():
    assert is_public_url("https://example.com/a")
    assert not is_public_url("ftp://example.com/a")
    assert not is_public_url("http://localhost/admin")
    assert not is_public_url("http://internal.corp/")
    assert not is_public_url("http://metadata/latest")
    assert not is_public_url("http://unknown.invalid/")
    assert not is_public_url("not a url")


def test_html_to_text_strips_scripts_and_styles():
    html = "<html><head><title>x</title></head><body><script>evil()</script><style>p{}</style><p>Hello   <b>world</b></p></body></html>"
    assert html_to_text(html) == "Hello world"


def test_fetch_returns_text():
    resp = FakeResp(body="<p>Customers want faster onboarding.</p>")
    assert fetch_page_text("https://example.com", lambda u: resp) == "Customers want faster onboarding."


def test_fetch_refuses_private_target_without_calling_http():
    calls = []
    with pytest.raises(ResearchError):
        fetch_page_text("http://localhost/secret", lambda u: calls.append(u))
    assert calls == []


def test_redirect_to_private_host_is_blocked():
    def get(url):
        return FakeResp(302, headers={"Location": "http://rebind.com/x"})
    with pytest.raises(ResearchError, match="non-public"):
        fetch_page_text("https://example.com", get)


def test_redirect_followed_to_public_host():
    def get(url):
        if "example.com" in url:
            return FakeResp(301, headers={"Location": "https://other.com/page"})
        return FakeResp(body="<p>final</p>")
    assert fetch_page_text("https://example.com", get) == "final"


def test_too_many_redirects():
    def get(url):
        return FakeResp(302, headers={"Location": "https://example.com/loop"})
    with pytest.raises(ResearchError, match="redirects"):
        fetch_page_text("https://example.com", get)


def test_non_text_and_error_status_rejected():
    with pytest.raises(ResearchError):
        fetch_page_text("https://example.com", lambda u: FakeResp(ctype="application/pdf", body="x"))
    with pytest.raises(ResearchError):
        fetch_page_text("https://example.com", lambda u: FakeResp(status=404))


def test_network_error_becomes_research_error():
    def get(url):
        raise requests.exceptions.ConnectionError("down")
    with pytest.raises(ResearchError):
        fetch_page_text("https://example.com", get)


def test_text_is_capped():
    resp = FakeResp(body="<p>" + ("word " * 5000) + "</p>")
    assert len(fetch_page_text("https://example.com", lambda u: resp)) <= research.MAX_CHARS_PER_PAGE


def test_collect_evidence_labels_and_problems():
    def get(url):
        return FakeResp(body="<p>page text</p>")
    evidence, problems = collect_evidence(
        "my notes", ["https://example.com", "http://localhost/x"], http_get=get
    )
    assert [e.label for e in evidence] == ["E1", "E2"]
    assert evidence[0].source == "notes"
    assert evidence[1].source == "https://example.com"
    assert len(problems) == 1 and "localhost" in problems[0]


def test_collect_evidence_without_notes_starts_at_e1():
    evidence, _ = collect_evidence("", ["https://example.com"], http_get=lambda u: FakeResp(body="<p>x</p>"))
    assert [e.label for e in evidence] == ["E1"]


def test_collect_evidence_all_fail_returns_empty():
    evidence, problems = collect_evidence("  ", ["http://localhost/x"], http_get=lambda u: None)
    assert evidence == [] and len(problems) == 1
