"""Remote mode over real HTTP: the key comes from each request and from nowhere else."""

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from importlib.metadata import version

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
    assert remote.api_key(" abc ") == "abc"
    for bad in (None, "", " ", "Basic abc", "Bearer", "x-api-key ", "Bearer a b", "a b"):
        assert remote.api_key(bad) is None


def test_lists_only_llm_tools_without_a_key(mcp_url):
    tools = rpc(mcp_url, "tools/list")["result"]["tools"]
    assert sorted(t["name"] for t in tools) == ["ask_llm", "llm_balance", "llm_results"]


def test_every_tool_has_a_title_and_a_read_only_hint(mcp_url):
    for tool in rpc(mcp_url, "tools/list")["result"]["tools"]:
        assert tool.get("title"), tool["name"]
        assert tool["annotations"].get("title") == tool["title"]
        assert tool["annotations"]["readOnlyHint"] is (tool["name"] != "ask_llm")


def test_a_key_without_a_scheme_reaches_the_api(api, mcp_url):  # noqa: F811
    api.on("GET", "balance/", (200, {"balance": 4}))
    assert call(mcp_url, "llm_balance", auth=OTHER_KEY)["isError"] is False
    assert [r["auth"] for r in api.requests] == [f"x-api-key {OTHER_KEY}"]


def test_instructions_describe_and_do_not_direct():
    words = remote.remote.instructions
    assert "one credit per platform and location" in words
    assert "tell the user" not in words and "call llm_balance" not in words


def test_names_its_version(mcp_url):
    info = rpc(mcp_url, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"}})["result"]["serverInfo"]
    assert info["name"] == "nodemaven-llm"
    assert info["version"] == version("nodemaven-mcp")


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
    assert OTHER_KEY not in json.dumps(result)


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


def test_remote_wait_is_capped_and_keeps_the_request_id(api, mcp_url, monkeypatch):  # noqa: F811
    monkeypatch.setattr(prod, "REMOTE_MAX_WAIT", 2)
    monkeypatch.setattr(prod, "POLL_SECONDS", 1.2)
    api.on("POST", "submit/", (200, {"request_id": "r1"}))
    api.on("GET", "results/r1/", (200, {"results": [
        {"platform": "chatgpt", "status": "pending", "country": "us", "question": "q"}]}))
    started = time.monotonic()
    out = call(mcp_url, "ask_llm", {"question": "q", "wait_seconds": 8},
               auth=f"x-api-key {OTHER_KEY}")["structuredContent"]
    assert time.monotonic() - started < 5
    assert out["request_id"] == "r1" and out["pending"] == 1
    # Asked at 0 and 1.2 seconds; the next request would start after the limit.
    assert [r["path"] for r in api.requests] == ["submit/", "results/r1/", "results/r1/"]


def test_remote_timeout_covers_the_whole_request(api, mcp_url, monkeypatch):  # noqa: F811
    # Every byte arrives in time for the socket timeout, the answer as a whole does not.
    monkeypatch.setattr(prod, "REMOTE_SUBMIT_TIMEOUT", 1)
    api.on("POST", "submit/", (200, {"request_id": "r1"}))
    api.drip[("POST", "submit/")] = 0.2
    started = time.monotonic()
    result = call(mcp_url, "ask_llm", {"question": "q", "wait_seconds": 0},
                  auth=f"x-api-key {OTHER_KEY}")
    assert time.monotonic() - started < 2.5
    assert result["isError"] is True and "llm_balance" in text(result)


def test_remote_wait_answers_within_a_minute():
    # Clients drop a remote call that sends nothing for 60 seconds; the last results
    # request may add 5 seconds after the wait is over.
    assert prod.REMOTE_MAX_WAIT + 5 < 60
    assert prod.REMOTE_SUBMIT_TIMEOUT < 60


def test_remote_slow_submit_returns_the_request_id_without_polling(api, mcp_url, monkeypatch):  # noqa: F811
    monkeypatch.setattr(prod, "REMOTE_MAX_WAIT", 1, raising=False)
    api.on("POST", "submit/", (200, {"request_id": "r1"}))
    api.delays[("POST", "submit/")] = 1.5
    api.delays[("GET", "results/r1/")] = 4
    out = call(mcp_url, "ask_llm", {"question": "q", "platforms": ["chatgpt", "gemini"]},
               auth=f"x-api-key {OTHER_KEY}")["structuredContent"]
    assert out == {"request_id": "r1", "pending": 2, "answers": []}
    assert [r["path"] for r in api.requests] == ["submit/"]


def test_remote_submit_timeout_warns_before_asking_again(api, mcp_url, monkeypatch):  # noqa: F811
    monkeypatch.setattr(prod, "REMOTE_SUBMIT_TIMEOUT", 1, raising=False)
    api.on("POST", "submit/", (200, {"request_id": "r1"}))
    api.delays[("POST", "submit/")] = 3
    started = time.monotonic()
    result = call(mcp_url, "ask_llm", {"question": "q", "wait_seconds": 0},
                  auth=f"x-api-key {OTHER_KEY}")
    assert time.monotonic() - started < 2.5
    assert result["isError"] is True and "llm_balance" in text(result)


def test_local_wait_is_not_capped(api, monkeypatch):  # noqa: F811
    monkeypatch.setattr(prod, "REMOTE_MAX_WAIT", 0, raising=False)
    monkeypatch.setattr(prod, "POLL_SECONDS", 0.1)
    api.on("POST", "submit/", (200, {"request_id": "r1"}))
    api.on("GET", "results/r1/", (200, {"results": [
        {"platform": "chatgpt", "status": "pending", "country": "us", "question": "q"}]}))
    started = time.monotonic()
    prod.ask_llm("q", wait_seconds=1)
    assert time.monotonic() - started >= 1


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
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    try:
        with pytest.raises(urllib.error.HTTPError) as err:
            rpc(f"http://127.0.0.1:{port}", "tools/list")
        assert err.value.code in (400, 421)
    finally:
        server.should_exit = True
        thread.join(5)


def test_parallel_requests_keep_their_keys(mcp_url, monkeypatch):
    """Overlapping calls with different keys: each caller gets the answer for its own key."""
    from concurrent.futures import ThreadPoolExecutor
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Echo(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(0.2)  # keep the calls in flight together
            n = int(self.headers["Authorization"].rsplit("-", 1)[1])
            raw = json.dumps({"balance": n}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    echo = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=echo.serve_forever, daemon=True).start()
    monkeypatch.setenv("NODEMAVEN_LLM_BASE_URL", f"http://127.0.0.1:{echo.server_port}/llm/")
    try:
        with ThreadPoolExecutor(12) as pool:
            balances = list(pool.map(
                lambda n: call(mcp_url, "llm_balance", auth=f"x-api-key key-{n}")
                ["structuredContent"]["balance"], range(12)))
    finally:
        echo.shutdown()
        echo.server_close()
    assert balances == list(range(12))


def test_submit_without_an_answer_warns_before_asking_again(api, mcp_url):  # noqa: F811
    api.drop.add(("POST", "submit/"))
    result = call(mcp_url, "ask_llm", {"question": "q"}, auth=f"x-api-key {OTHER_KEY}")
    assert result["isError"] is True and "llm_balance" in text(result)


def test_submit_that_never_connected_does_not_warn(api, mcp_url, monkeypatch):  # noqa: F811
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    monkeypatch.setenv("NODEMAVEN_LLM_BASE_URL", f"http://127.0.0.1:{port}/")
    result = call(mcp_url, "ask_llm", {"question": "q"}, auth=f"x-api-key {OTHER_KEY}")
    assert result["isError"] is True and "cannot reach the API" in text(result)
    assert "llm_balance" not in text(result)
