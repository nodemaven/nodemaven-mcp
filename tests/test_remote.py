"""Remote mode over real HTTP: the key comes from each request and from nowhere else."""

import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest
import uvicorn

from nodemaven_mcp import remote
import nodemaven_mcp.products as prod  # noqa: I001

from test_products import KEY, api  # noqa: F401  (fixture)

OTHER_KEY = "second-callers-key-789"


@pytest.fixture
def mcp_url(api):  # noqa: F811
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(remote.app(), host="127.0.0.1", port=port,
                                           log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


def rpc(base, method, params=None, auth=None, path="/mcp"):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": "2025-06-18"}
    if auth is not None:
        headers["Authorization"] = auth
    req = urllib.request.Request(base + path, json.dumps(body).encode(), headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


def call(base, tool, args=None, auth=None):
    return rpc(base, "tools/call", {"name": tool, "arguments": args or {}}, auth)["result"]


def text(result):
    return " ".join(c.get("text", "") for c in result["content"])


def test_api_key_header_forms():
    assert remote.api_key("x-api-key abc") == "abc"
    assert remote.api_key("Bearer abc") == "abc"
    assert remote.api_key("  X-API-KEY   abc ") == "abc"
    for bad in (None, "", "abc", "Basic abc", "Bearer", "Bearer a b"):
        assert remote.api_key(bad) is None


def test_lists_only_llm_tools_without_a_key(mcp_url):
    tools = rpc(mcp_url, "tools/list")["result"]["tools"]
    assert sorted(t["name"] for t in tools) == ["ask_llm", "llm_balance", "llm_results"]


def test_each_request_uses_its_own_key(api, mcp_url):  # noqa: F811
    api.on("GET", "balance/", (200, {"balance": 4}))
    assert call(mcp_url, "llm_balance", auth=f"x-api-key {OTHER_KEY}")["structuredContent"] == {
        "balance": 4}
    assert call(mcp_url, "llm_balance", auth="Bearer third-key")["isError"] is False
    assert [r["auth"] for r in api.requests] == [f"x-api-key {OTHER_KEY}", "x-api-key third-key"]


def test_no_key_never_falls_back_to_the_servers_own(api, mcp_url):  # noqa: F811
    # The fixture sets NODEMAVEN_APIKEY for the process; remote mode must not use it.
    result = call(mcp_url, "llm_balance")
    assert result["isError"] is True
    assert "Authorization" in text(result)
    result = call(mcp_url, "llm_balance", auth="Basic dXNlcjpwYXNz")
    assert result["isError"] is True
    assert api.requests == []


def test_key_not_echoed_and_error_names_the_header(api, mcp_url):  # noqa: F811
    api.on("GET", "balance/", (401, {"detail": f"Invalid API key {OTHER_KEY}"}))
    result = call(mcp_url, "llm_balance", auth=f"x-api-key {OTHER_KEY}")
    assert result["isError"] is True
    assert "Authorization header" in text(result)
    assert "NODEMAVEN_APIKEY" not in text(result)


def test_ask_llm_over_http(api, mcp_url, monkeypatch):  # noqa: F811
    api.on("POST", "submit/", (200, {"request_id": "r1"}))
    api.on("GET", "results/r1/", (200, {"results": [
        {"platform": "chatgpt", "status": "done", "country": "de", "question": "q",
         "raw_response": {"text": "answer", "sources": [{"title": "t", "url": "https://e.x"}]}}]}))
    out = call(mcp_url, "ask_llm", {"question": "q", "country": "DE", "wait_seconds": 5},
               auth=f"x-api-key {OTHER_KEY}")["structuredContent"]
    assert out["pending"] == 0 and out["answers"][0]["answer"] == "answer"
    assert api.requests[0]["body"]["locations"] == [{"country": "de"}]
    assert {r["auth"] for r in api.requests} == {f"x-api-key {OTHER_KEY}"}


def test_local_mode_still_reads_the_environment(api):  # noqa: F811
    api.on("GET", "balance/", (200, {"balance": 2}))
    assert prod.llm_balance() == {"balance": 2}
    assert api.requests[-1]["auth"] == f"x-api-key {KEY}"


def test_health(mcp_url):
    with urllib.request.urlopen(mcp_url + "/health", timeout=5) as resp:
        assert json.loads(resp.read()) == {"status": "ok"}


def test_allowed_host_refuses_other_hosts(api):  # noqa: F811
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        remote.app(allowed_hosts=["mcp.example.com"], host="0.0.0.0"), host="127.0.0.1",
        port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    try:
        with pytest.raises(urllib.error.HTTPError) as err:
            rpc(f"http://127.0.0.1:{port}", "tools/list")
        assert err.value.code in (400, 421)
    finally:
        server.should_exit = True
        thread.join(5)


def test_parallel_requests_keep_their_keys(api, mcp_url):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor

    api.on("GET", "balance/", (200, {"balance": 1}))
    keys = [f"key-{i}" for i in range(12)]
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda k: call(mcp_url, "llm_balance", auth=f"x-api-key {k}"),
                                keys))
    assert all(r["isError"] is False for r in results)
    assert sorted(r["auth"] for r in api.requests) == sorted(f"x-api-key {k}" for k in keys)
