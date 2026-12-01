"""Secret URL paths must not reach the logs.

The root logger runs at INFO, so httpx writes every outgoing request with its
full URL. MCP servers such as Home Assistant authenticate by a secret path
segment, which then sits in the container log and in data/logs/app.log.
"""
import asyncio
import io
import json
import logging

import httpx
import pytest

from src.log_url_filter import install_log_url_filter, redact_urls_in_text

SECRET = "private_zctpwlX7ZkIAr7oqdfLPxw"


@pytest.mark.parametrize("raw, expected", [
    # The secret segment goes, host and port stay.
    (f"http://192.168.1.20:9583/{SECRET}", "http://192.168.1.20:9583/***"),
    # Known API paths stay readable: error analysis needs them.
    ("http://llm:8000/v1/chat/completions", "http://llm:8000/v1/chat/completions"),
    ("https://openrouter.ai/api/v1/models", "https://openrouter.ai/api/v1/models"),
    ("http://ollama:11434/api/tags", "http://ollama:11434/api/tags"),
    ("https://example.com/v1beta/models", "https://example.com/v1beta/models"),
    ("https://x.example/api/mcp/s/NzY0ZjQtOWQ4/mcp", "https://x.example/api/mcp/***/***/mcp"),
    ("http://ha:8123/api/webhook/a1b2c3d4", "http://ha:8123/api/***/***"),
    # Credentials and query strings never survive.
    ("https://user:pw@host.example/v1/models?key=abc#frag", "https://host.example/v1/models?***"),
    ("http://[::1]:8080/secretthing", "http://[::1]:8080/***"),
    ("https://host.example", "https://host.example"),
    ("https://host.example/", "https://host.example/"),
])
def test_redacts_url(raw, expected):
    assert redact_urls_in_text(raw) == expected


def test_surrounding_text_and_punctuation_survive():
    text = f"Client error '404 Not Found' for url 'http://ha:9583/{SECRET}'. See http://ha:9583/mcp: gone"
    assert redact_urls_in_text(text) == (
        "Client error '404 Not Found' for url 'http://ha:9583/***'. See http://ha:9583/mcp: gone"
    )


@pytest.fixture
def captured():
    install_log_url_filter()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        yield stream
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)


def test_real_httpx_request_line_is_redacted(captured, monkeypatch):
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", False)
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    with httpx.Client(transport=transport) as client:
        client.post(f"http://ha:9583/{SECRET}")

    line = captured.getvalue()
    assert SECRET not in line
    # Method, host and status are what debugging needs.
    assert 'HTTP Request: POST http://ha:9583/*** "HTTP/1.1 200 OK"' in line


@pytest.mark.parametrize("name", ["src.mcp_manager", "mcp.client.sse", "mcp.client.auth.oauth2"])
def test_mcp_error_lines_are_redacted(captured, monkeypatch, name):
    log = logging.getLogger(name)
    monkeypatch.setattr(log, "disabled", False)
    log.error("Failed to connect: %s", f"Server error for url 'http://ha:9583/{SECRET}'")

    assert SECRET not in captured.getvalue()
    assert "http://ha:9583/***" in captured.getvalue()


def test_real_streamable_http_client_does_not_leak_the_path(captured, monkeypatch):
    """The MCP library logs a failed POST with a traceback that quotes the URL,
    on its own logger. Driven through the real client so a missing logger shows."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    for name in ("httpx", "mcp.client.streamable_http"):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)

    def server(request):
        body = json.loads(request.content or b"{}")
        if body.get("method") != "initialize":
            return httpx.Response(500)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "serverInfo": {"name": "fake", "version": "1"},
        }})

    def factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(transport=httpx.MockTransport(server), headers=headers)

    async def connect():
        async with streamablehttp_client(f"http://ha:9583/{SECRET}", httpx_client_factory=factory) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                await asyncio.sleep(0.2)

    try:
        asyncio.run(asyncio.wait_for(connect(), 5))
    except BaseException:  # the failing connection is the point
        pass

    out = captured.getvalue()
    assert "Error in post_writer" in out, "the library line under test was not reached"
    assert SECRET not in out


def test_traceback_is_redacted(captured, monkeypatch):
    log = logging.getLogger("mcp.client.sse")
    monkeypatch.setattr(log, "disabled", False)
    try:
        raise RuntimeError(f"boom at http://ha:9583/{SECRET}")
    except RuntimeError:
        log.exception("Error in sse_reader")

    out = captured.getvalue()
    assert SECRET not in out
    assert "RuntimeError: boom at http://ha:9583/***" in out


def test_installing_twice_adds_one_filter():
    install_log_url_filter()
    install_log_url_filter()
    ours = [f for f in logging.getLogger("httpx").filters if type(f).__name__ == "UrlRedactionFilter"]
    assert len(ours) == 1


def test_app_installs_the_filter():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "app.py").read_text()
    assert "install_log_url_filter()" in source
