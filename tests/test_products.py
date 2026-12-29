import base64
import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError

import nodemaven_mcp.products as prod
import nodemaven_mcp.server as srv

KEY = "test-api-key-123"
TOKEN = "browser-token-456"
PASSWORD = "pr0xy:pw/9"


class Api:
    """Scripted answers by method and path; records every request."""

    def __init__(self):
        self.routes = {}
        self.requests = []
        self.delays = {}  # seconds to wait before answering, by method and path
        self.drop = set()  # methods and paths that close the connection without an answer
        self.drip = {}  # seconds to wait before each byte of the body, by method and path

    def on(self, method, path, *answers):
        self.routes[(method, path)] = list(answers)


@pytest.fixture
def api(monkeypatch):
    state = Api()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            path = self.path.split("/", 2)[-1]  # drop the /llm/ or /browser/ prefix
            state.requests.append({"method": self.command, "path": path, "body": body,
                                   "auth": self.headers.get("Authorization"),
                                   "agent": self.headers.get("User-Agent")})
            time.sleep(state.delays.get((self.command, path), 0))
            if (self.command, path) in state.drop:
                self.close_connection = True
                return
            answers = state.routes.get((self.command, path), [(404, {"error": "Not found"})])
            status, payload = answers.pop(0) if len(answers) > 1 else answers[0]
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            pause = state.drip.get((self.command, path))
            if not pause:
                self.wfile.write(raw)
                return
            try:
                for byte in raw:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(pause)
            except OSError:  # the client gave up
                pass

        do_GET = do_POST = do_DELETE = _serve

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    monkeypatch.setenv("NODEMAVEN_LLM_BASE_URL", base + "/llm/")
    monkeypatch.setenv("NODEMAVEN_BROWSER_BASE_URL", base + "/browser/")
    monkeypatch.setenv("NODEMAVEN_APIKEY", KEY)
    monkeypatch.setenv("NODEMAVEN_BROWSER_TOKEN", TOKEN)
    monkeypatch.setenv("NODEMAVEN_LOGIN", "acct_user")
    monkeypatch.setenv("NODEMAVEN_PASSWORD", PASSWORD)
    monkeypatch.setattr(srv, "state", srv._State())
    monkeypatch.setattr(prod, "state", srv.state)
    monkeypatch.setattr(prod, "POLL_SECONDS", 0.01)
    yield state
    httpd.shutdown()


def _no_secret(value):
    text = json.dumps(value) if not isinstance(value, str) else value
    for secret in (KEY, TOKEN, PASSWORD):
        assert secret not in text


def test_llm_balance_sends_the_key_in_the_documented_header(api):
    api.on("GET", "balance/", (200, {"balance": 7}))
    assert prod.llm_balance() == {"balance": 7}
    assert api.requests[0]["auth"] == f"x-api-key {KEY}"
    assert api.requests[0]["agent"].startswith("nodemaven-mcp")


def test_ask_llm_submits_one_question_and_waits_for_the_answers(api):
    api.on("POST", "submit/", (200, {"request_id": "r1", "results": [
        {"id": "a", "platform": "chatgpt", "status": "pending", "raw_response": None}]}))
    pending = {"request_id": "r1", "results": [
        {"platform": "chatgpt", "status": "pending", "raw_response": None},
        {"platform": "gemini", "status": "pending", "raw_response": None}]}
    done = {"request_id": "r1", "results": [
        {"platform": "chatgpt", "status": "success", "question": "q", "country": "us",
         "raw_response": {"text": "answer " * 5000, "used_html_fallback": False,
                          "sources": [{"title": f"t{i}", "url": f"https://s{i}.example",
                                       "publisher": "p", "snippet": "x"} for i in range(15)]}},
        {"platform": "gemini", "status": "failed", "raw_response": None}]}
    api.on("GET", "results/r1/", (200, pending), (200, done))
    out = prod.ask_llm("best proxies?", platforms=["chatgpt", "gemini", "chatgpt"],
                       country="US", city="Austin", wait_seconds=30)
    submit = api.requests[0]["body"]
    assert submit == {"questions": ["best proxies?"], "platforms": ["chatgpt", "gemini"],
                      "locations": [{"country": "us", "city": "Austin"}]}
    assert out["request_id"] == "r1" and out["pending"] == 0
    chatgpt, gemini = out["answers"]
    assert len(chatgpt["answer"]) == prod.ANSWER_CHARS and chatgpt["answer_truncated"]
    assert len(chatgpt["sources"]) == prod.MAX_SOURCES
    assert set(chatgpt["sources"][0]) == {"title", "url"}
    assert gemini == {"platform": "gemini", "status": "failed"}


def test_ask_llm_hands_back_a_request_id_when_the_answer_is_late(api):
    api.on("POST", "submit/", (200, {"request_id": "r2", "results": []}))
    api.on("GET", "results/r2/", (200, {"request_id": "r2", "results": [
        {"platform": "chatgpt", "status": "pending", "raw_response": None}]}))
    out = prod.ask_llm("q", wait_seconds=0)
    assert out == {"request_id": "r2", "pending": 1,
                   "answers": [{"platform": "chatgpt", "status": "pending"}]}
    assert prod.llm_results("r2")["pending"] == 1


def test_llm_errors_say_what_to_fix_and_never_carry_the_key(api):
    api.on("GET", "balance/", (403, {"detail": "Public API access requires a positive "
                                               "credit balance"}))
    with pytest.raises(ToolError) as exc:
        prod.llm_balance()
    assert "credit pack" in str(exc.value)
    _no_secret(str(exc.value))
    api.on("GET", "balance/", (403, {"detail": "Invalid API Key"}))
    with pytest.raises(ToolError) as exc:
        prod.llm_balance()
    assert "NODEMAVEN_APIKEY" in str(exc.value)
    _no_secret(str(exc.value))
    api.on("POST", "submit/", (400, {"country": ["ChatGPT and Gemini are not available "
                                                 "in 'ru'"]}))
    with pytest.raises(ToolError) as exc:
        prod.ask_llm("q", country="ru")
    assert "not available in 'ru'" in str(exc.value)


def test_browser_tools_without_a_token_say_where_to_get_one(api, monkeypatch):
    monkeypatch.delenv("NODEMAVEN_BROWSER_TOKEN")
    for call in (lambda: prod.browser_open(), lambda: prod.browser_goto("s", "https://x"),
                 lambda: prod.browser_close("s")):
        with pytest.raises(ToolError) as exc:
            call()
        assert "NODEMAVEN_BROWSER_TOKEN" in str(exc.value)
    assert api.requests == []


def test_browser_open_uses_the_proxy_password_and_returns_no_secret(api, monkeypatch):
    api.on("POST", "sessions", (200, {"data": {
        "id": "ses_1", "status": "running",
        "cdp_url": f"wss://browser.nodemaven.com/sessions/ses_1?token={TOKEN}"}}))
    api.on("GET", "sessions/ses_1/connection", (200, {"data": {
        "id": "ses_1", "cdp_url": "wss://x?token=" + TOKEN,
        "live_view_url": "https://browser.nodemaven.com/live/abc"}}))
    out = prod.browser_open(country="us", city="austin")
    create = api.requests[0]
    assert create["auth"] == f"Bearer {TOKEN}"
    assert create["body"] == {"proxy_password": PASSWORD, "extra_stealth": True,
                              "country": "us", "city": "austin"}
    assert out == {"session_id": "ses_1", "status": "running",
                   "live_view_url": "https://browser.nodemaven.com/live/abc"}
    _no_secret(out)


def test_browser_read_returns_text_or_html_cut_to_size(api, monkeypatch):
    api.on("POST", "tools/execute-code", (200, {"data": {"result": {
        "url": "https://example.com/", "title": "Example", "text": "a" * 50}}}))
    api.on("POST", "tools/content", (200, {"data": {"content": "<html>" + "b" * 50}}))
    text = prod.browser_read("ses_1", max_chars=10)
    assert text == {"session_id": "ses_1", "format": "text", "content": "a" * 10,
                    "url": "https://example.com/", "title": "Example", "truncated": True}
    assert "innerText" in api.requests[0]["body"]["code"]
    html = prod.browser_read("ses_1", format="html")
    assert html["content"].startswith("<html>") and "truncated" not in html


def test_browser_read_takes_a_json_string_and_falls_back_to_the_html(api, monkeypatch):
    api.on("POST", "tools/execute-code",
           # The live API wraps the value CDP-style: {"type": ..., "value": ...}.
           (200, {"data": {"result": {"type": "string", "value": json.dumps(
               {"url": "https://a.example/", "title": "A", "text": "hello"})}}}),
           (200, {"data": {"result": None}}))
    api.on("POST", "tools/content", (200, {"data": {"content": (
        "<html><head><title> Example  Domain </title><style>p{}</style></head><body>"
        "<h1>Example Domain</h1><script>var x=1</script><p>This  domain is for use.</p>"
        "</body></html>")}}))
    first = prod.browser_read("ses_1")
    assert first["content"] == "hello" and first["title"] == "A"
    second = prod.browser_read("ses_1")
    assert second["content"] == "Example Domain\nThis domain is for use."
    assert second["title"] == "Example Domain"


def test_browser_screenshot_is_an_image(api, monkeypatch):
    png = b"\x89PNG\r\n\x1a\nfake"
    api.on("POST", "tools/screenshot", (200, {"data": {
        "screenshot": base64.b64encode(png).decode(), "format": "png"}}))
    shot = prod.browser_screenshot("ses_1")
    assert isinstance(shot, Image) and shot.data == png


def test_browser_task_waits_for_the_run(api, monkeypatch):
    api.on("POST", "tools/perform-web-task", (202, {"data": {"id": "run_1",
                                                             "status": "running"}}))
    api.on("GET", "tools/perform-web-task/run_1",
           (200, {"data": {"id": "run_1", "status": "running"}}),
           (200, {"data": {"id": "run_1", "status": "done", "result": {"price": "$73.50"}}}))
    out = prod.browser_task("ses_1", "find the price", output_schema={"type": "object"})
    assert out == {"run_id": "run_1", "status": "done", "result": {"price": "$73.50"}}
    assert api.requests[0]["body"]["output_schema"] == {"type": "object"}


def test_an_expired_browser_token_says_where_to_get_a_new_one(api, monkeypatch):
    api.on("DELETE", "sessions/ses_1", (401, {"error": "token expired"}))
    with pytest.raises(ToolError) as exc:
        prod.browser_close("ses_1")
    assert "NODEMAVEN_BROWSER_TOKEN" in str(exc.value)
    _no_secret(str(exc.value))


def test_an_empty_platform_list_is_refused_before_any_credit_is_spent(api):
    with pytest.raises(ToolError) as exc:
        prod.ask_llm("q", platforms=[])
    assert "platforms is empty" in str(exc.value)
    assert api.requests == []


def test_a_failed_poll_still_hands_back_the_request_id(api):
    api.on("POST", "submit/", (200, {"request_id": "r9", "results": []}))
    api.on("GET", "results/r9/", (503, {"detail": "temporarily unavailable"}))
    with pytest.raises(ToolError) as exc:
        prod.ask_llm("q")
    assert "request_id r9" in str(exc.value) and "llm_results" in str(exc.value)


def test_a_failed_task_poll_still_hands_back_the_run_id(api):
    api.on("POST", "tools/perform-web-task", (202, {"data": {"id": "run_9",
                                                             "status": "running"}}))
    api.on("GET", "tools/perform-web-task/run_9", (502, {"error": "upstream failed"}))
    with pytest.raises(ToolError) as exc:
        prod.browser_task("ses_1", "do it")
    assert "run_id run_9" in str(exc.value)


def test_a_page_with_no_visible_text_is_not_read_from_its_html(api):
    api.on("POST", "tools/execute-code", (200, {"data": {"result": {
        "type": "string", "value": json.dumps({"url": "https://a/", "title": "T",
                                               "text": ""})}}}))
    out = prod.browser_read("ses_1")
    assert out["content"] == "" and out["title"] == "T"
    assert [r["path"] for r in api.requests] == ["tools/execute-code"]


def test_ids_from_the_caller_are_encoded_into_the_path(api):
    api.on("GET", "results/a%2F..%2Fb/", (200, {"request_id": "x", "results": []}))
    prod.llm_results("a/../b")
    assert api.requests[0]["path"] == "results/a%2F..%2Fb/"


def test_a_404_outside_results_keeps_the_api_message(api):
    api.on("GET", "balance/", (404, {"error": "Not found"}))
    with pytest.raises(ToolError) as exc:
        prod.llm_balance()
    assert "request_id" not in str(exc.value) and "Not found" in str(exc.value)


def _local_server(respond):
    """A local HTTP server answering every GET with respond(handler)."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            respond(self)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_port}"


def test_a_redirect_to_another_origin_does_not_carry_the_authorization_header():
    seen = []

    def target(handler):
        seen.append(handler.headers.get("Authorization"))
        body = b'{"ok": true}'
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    target_httpd, target_base = _local_server(target)

    def redirect(handler):
        seen.append(handler.headers.get("Authorization"))
        handler.send_response(302)
        handler.send_header("Location", target_base + "/elsewhere")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    source_httpd, source_base = _local_server(redirect)
    try:
        out = prod._request(source_base + "/", "balance/",
                            {"Authorization": f"x-api-key {KEY}"})
    finally:
        source_httpd.shutdown()
        target_httpd.shutdown()
    assert out == {"ok": True}
    assert seen == [f"x-api-key {KEY}", None]


def test_the_redirect_handler_keeps_authorization_only_on_the_same_origin():
    handler = prod._ApiRedirectHandler()
    req = urllib.request.Request(
        "https://api.example.com/balance/",
        headers={"Authorization": f"x-api-key {KEY}"})
    same = handler.redirect_request(req, None, 302, "Found", {},
                                    "https://api.example.com/balance")
    assert same.get_header("Authorization") == f"x-api-key {KEY}"
    for newurl in ("http://api.example.com/balance/",  # https-to-http downgrade
                   "https://other.example.com/balance/",
                   "https://api.example.com:8443/balance/"):
        redirected = handler.redirect_request(req, None, 302, "Found", {}, newurl)
        assert redirected.get_header("Authorization") is None
    assert handler.redirect_request(req, None, 302, "Found", {},
                                    "file:///etc/passwd") is None


def test_an_oversized_api_response_is_refused(api, monkeypatch):
    monkeypatch.setattr(prod, "MAX_RESPONSE_BYTES", 16)
    api.on("GET", "balance/", (200, {"balance": "x" * 100}))
    with pytest.raises(ToolError) as exc:
        prod.llm_balance()
    assert "unexpectedly large" in str(exc.value)
    _no_secret(str(exc.value))
