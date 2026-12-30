"""Tools for two more NodeMaven products: the LLM API and the Scraping Browser.

The LLM API asks ChatGPT and Gemini a question from a chosen country and returns the
rendered answer; it spends account credits (2 free a month, then a credit pack). The
Scraping Browser runs a remote Chrome on NodeMaven's side through the account's proxy;
its sessions use proxy traffic.

Neither product is in the ``nodemaven`` SDK, so requests are made here with urllib. Keys and
tokens stay in this process; error messages carry only the API's own short message.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from contextvars import ContextVar, copy_context
from typing import Any, Callable, Literal, Optional
from urllib.parse import quote, urlsplit

from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError

from .server import READ_ONLY, WRITE, server, state

LLM_BASE_URL = "https://api.nodemaven.com/api/v2/base/llm/"
BROWSER_BASE_URL = "https://api.browser.nodemaven.com/api/v2/browser/"
TIMEOUT = 60
POLL_SECONDS = 5
MAX_WAIT = 300
#: ask_llm's limit in remote mode, submitting included. The response starts only when the
#: wait is over, and clients drop a remote call that sends nothing for 60 seconds: the
#: credit would be spent and the request_id lost.
REMOTE_MAX_WAIT = 45
REMOTE_SUBMIT_TIMEOUT = 50
#: ApiError.status of a request that was sent and got no answer: it may have been carried out.
NO_ANSWER = -1
ANSWER_CHARS = 12000
MAX_SOURCES = 10
PAGE_CHARS = 20000
MAX_RESPONSE_BYTES = 10 * 1024 * 1024

Platform = Literal["chatgpt", "gemini"]


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _message(body: bytes) -> str:
    """The API's own short reason, from whichever key it used; never the whole body."""
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    if isinstance(data, dict):
        for key in ("detail", "error", "message", "reason", "description"):
            if isinstance(data.get(key), str):
                return data[key][:300]
        fields = [f"{k}: {v[0]}" for k, v in data.items()
                  if isinstance(v, list) and v and isinstance(v[0], str)]
        if fields:
            return "; ".join(fields)[:300]
    return ""


def _origin(url: str) -> tuple[str, str, Optional[int]]:
    """The (scheme, host, port) an Authorization header is scoped to."""
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:  # a malformed port in a redirect target
        port = -1
    return parts.scheme.lower(), (parts.hostname or "").lower(), port


class _ApiRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows http(s) redirects, but drops Authorization on an origin change.

    urllib's default handler copies every header to the redirected request, so a
    cross-host redirect -- or an https-to-http downgrade -- would send the API
    key or token to the new host in the clear. Same-origin redirects keep it.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if urlsplit(newurl).scheme not in ("http", "https"):
            return None
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _origin(req.full_url) != _origin(newurl):
            for store in (redirected.headers, redirected.unredirected_hdrs):
                for name in [k for k in store if k.lower() == "authorization"]:
                    del store[name]
        return redirected


def _read_body(resp: Any) -> bytes:
    """The whole answer, refused past MAX_RESPONSE_BYTES so a broken or hostile
    upstream cannot exhaust memory; screenshots are the largest legit answers."""
    raw = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ApiError(0, "the API answered with an unexpectedly large response")
    return raw


def _request(base: str, path: str, auth: dict[str, str], method: str = "GET",
             body: Optional[dict] = None, timeout: float = TIMEOUT) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    headers = {**auth, "Accept": "application/json", "User-Agent": state.user_agent()}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        opener = urllib.request.build_opener(_ApiRedirectHandler)
        with opener.open(req, timeout=timeout) as resp:
            raw = _read_body(resp)
    except urllib.error.HTTPError as exc:
        raise ApiError(exc.code,
                       _message(exc.read(MAX_RESPONSE_BYTES + 1)) or exc.reason) from None
    except urllib.error.URLError as exc:  # failed before the request was sent
        raise ApiError(0, f"cannot reach the API: {type(exc).__name__}") from None
    except OSError as exc:
        raise ApiError(NO_ANSWER, f"no answer from the API: {type(exc).__name__}") from None
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        raise ApiError(200, "the API answered with something that is not JSON") from None


# -- LLM API ------------------------------------------------------------------


def _id(value: str) -> str:
    """An id from the caller, safe to put in a URL path."""
    return quote(str(value), safe="")


def _timeout(deadline: Optional[float]) -> float:
    """The HTTP timeout left before a polling deadline (at least a few seconds)."""
    if deadline is None:
        return TIMEOUT
    return max(5.0, min(TIMEOUT, deadline - time.monotonic()))


#: The caller's own API key, set for each request by the remote (HTTP) server. While it
#: is set, NODEMAVEN_APIKEY is never read: a request without a key must not spend the
#: credits of whoever runs the server.
REQUEST_KEY: ContextVar[Optional[str]] = ContextVar("nodemaven_request_key", default=None)
#: True while the remote server handles a request.
REMOTE: ContextVar[bool] = ContextVar("nodemaven_remote", default=False)


def _key_name() -> str:
    """How an error names the key: the header in remote mode, the variable otherwise."""
    return "the API key in the Authorization header" if REMOTE.get() else "NODEMAVEN_APIKEY"


def _within(seconds: float, func: Callable[[], Any]) -> Any:
    """func() with a limit on its total time. urllib's timeout covers each socket operation
    on its own, so a slow answer can take several times longer."""
    done: dict[str, Any] = {}

    def run() -> None:
        try:
            done["value"] = func()
        except Exception as exc:
            done["error"] = exc

    worker = threading.Thread(target=copy_context().run, args=(run,), daemon=True)
    worker.start()
    worker.join(seconds)
    if "error" in done:
        raise done["error"]
    if "value" not in done:
        raise ApiError(NO_ANSWER, "no answer from the API: TimeoutError")
    return done["value"]


def _llm_key() -> str:
    if REMOTE.get():
        key = REQUEST_KEY.get()
        if not key:
            raise ToolError("No API key: send it in the Authorization header, as "
                            "'Bearer <key>' or the key alone. It is the key from the Profile "
                            "section of the NodeMaven dashboard.")
        return key
    key = os.environ.get("NODEMAVEN_APIKEY")
    if not key:
        raise ToolError("NODEMAVEN_APIKEY is not set. The LLM API uses the API key from the "
                        "Profile section of the NodeMaven dashboard.")
    return key


def _llm(path: str, method: str = "GET", body: Optional[dict] = None,
         timeout: float = TIMEOUT) -> Any:
    key = _llm_key()
    base = os.environ.get("NODEMAVEN_LLM_BASE_URL", LLM_BASE_URL)

    def send() -> Any:
        return _request(base, path, {"Authorization": f"x-api-key {key}"}, method, body,
                        timeout)

    try:
        return _within(timeout, send) if REMOTE.get() else send()
    except ApiError as exc:
        # An auth error may quote the key it refused; it must not reach the client.
        exc.message = exc.message.replace(key, "<API_KEY>")
        raise ToolError(_llm_reason(exc, results=path.startswith("results/"),
                                    submit=path == "submit/")) from None


def _llm_reason(exc: ApiError, results: bool = False, submit: bool = False) -> str:
    low = exc.message.lower()
    if "credit" in low or "purchase" in low:
        return (f"{exc.message}. The LLM API needs credits: the account needs a credit "
                "pack bought in the NodeMaven dashboard, which also unlocks 2 free credits "
                "a month.")
    if exc.status in (401, 403) and ("api key" in low or "credentials" in low):
        return (f"{exc.message}. Check {_key_name()}: it is the key from the Profile "
                "section of the NodeMaven dashboard.")
    if exc.status == 404 and results:
        return "No such request_id on this account."
    if exc.status == NO_ANSWER and submit:
        return (f"LLM API: {exc.message}. The question may still have been accepted: check "
                "llm_balance before asking it again.")
    return f"LLM API error {exc.status}: {exc.message}"


def _answers(rows: list) -> list[dict[str, Any]]:
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        item = {k: row[k] for k in ("platform", "status", "question", "country", "region",
                                    "city") if row.get(k) not in (None, "")}
        raw = row.get("raw_response") or {}
        if isinstance(raw, dict) and isinstance(raw.get("text"), str):
            text = raw["text"]
            item["answer"] = text[:ANSWER_CHARS]
            if len(text) > ANSWER_CHARS:
                item["answer_truncated"] = True
            sources = [{k: s[k] for k in ("title", "url") if isinstance(s, dict) and s.get(k)}
                       for s in (raw.get("sources") or [])[:MAX_SOURCES]]
            item["sources"] = [s for s in sources if s]
        out.append(item)
    return out


def _results(request_id: str, deadline: Optional[float] = None) -> dict[str, Any]:
    data = _llm(f"results/{_id(request_id)}/", timeout=_timeout(deadline))
    answers = _answers(data.get("results") if isinstance(data, dict) else None)
    pending = sum(1 for a in answers if a.get("status") == "pending")
    return {"request_id": request_id, "pending": pending, "answers": answers}


@server.tool(annotations=READ_ONLY)
def llm_balance() -> dict[str, Any]:
    """Credits left for the NodeMaven LLM API (one credit = one question to one platform
    in one location). Not proxy traffic: it does not show how many GB are left. Checking
    also grants this month's free credits."""
    data = _llm("balance/")
    return {"balance": data.get("balance") if isinstance(data, dict) else None}


@server.tool(annotations=WRITE)
def ask_llm(
    question: str,
    platforms: Optional[list[Platform]] = None,
    country: str = "us",
    region: Optional[str] = None,
    city: Optional[str] = None,
    wait_seconds: int = 90,
) -> dict[str, Any]:
    """Ask ChatGPT and/or Gemini a question as a user in a given country sees it, through
    the NodeMaven LLM API, and return the answers with their cited sources. Spends one
    credit per platform (refunded if that answer fails). Most answers take 20-90 seconds;
    whatever is not ready after wait_seconds comes back as pending, with a request_id for
    llm_results. The hosted server waits 45 seconds at most. platforms defaults to
    ["chatgpt"]; country is a 2-letter code."""
    platforms = list(dict.fromkeys(["chatgpt"] if platforms is None else platforms))
    if not platforms:
        raise ToolError("platforms is empty: name chatgpt, gemini or both")
    if not question.strip():
        raise ToolError("question is empty")
    location = {"country": country.strip().lower()}
    if region:
        location["region"] = region
    if city:
        location["city"] = city
    started = time.monotonic()
    data = _llm("submit/", "POST", {"questions": [question], "platforms": platforms,
                                    "locations": [location]},
                REMOTE_SUBMIT_TIMEOUT if REMOTE.get() else TIMEOUT)
    request_id = data.get("request_id") if isinstance(data, dict) else None
    if not request_id:
        raise ToolError("the LLM API accepted the question but returned no request_id")
    deadline = time.monotonic() + max(0, min(wait_seconds, MAX_WAIT))
    limit = started + REMOTE_MAX_WAIT if REMOTE.get() else None
    if limit is not None:
        deadline = min(deadline, limit)
        if time.monotonic() >= limit:  # submitting took all the time
            return {"request_id": request_id, "pending": len(platforms), "answers": []}
    while True:
        try:
            out = _results(request_id, deadline)
        except ToolError as exc:
            raise ToolError(f"{exc} The question was accepted as request_id {request_id}; "
                            "call llm_results with it later.") from None
        left = deadline - time.monotonic()
        if not out["pending"] or left <= 0:
            return out
        if limit is not None and limit - time.monotonic() <= POLL_SECONDS:
            return out  # the next results request would start after the limit
        time.sleep(min(POLL_SECONDS, left))


@server.tool(annotations=READ_ONLY)
def llm_results(request_id: str) -> dict[str, Any]:
    """Answers for an earlier ask_llm call by its request_id; rows still being rendered are
    marked pending. Does not spend credits."""
    return _results(request_id)


# -- Scraping Browser -----------------------------------------------------------


def _browser(path: str, method: str = "GET", body: Optional[dict] = None,
             timeout: float = TIMEOUT) -> Any:
    token = os.environ.get("NODEMAVEN_BROWSER_TOKEN")
    if not token:
        raise ToolError("NODEMAVEN_BROWSER_TOKEN is not set. Copy the API token from the "
                        "Scraping Browser page of the NodeMaven dashboard.")
    base = os.environ.get("NODEMAVEN_BROWSER_BASE_URL", BROWSER_BASE_URL)
    try:
        data = _request(base, path, {"Authorization": f"Bearer {token}"}, method, body,
                        timeout)
    except ApiError as exc:
        if exc.status == 401:
            raise ToolError(f"{exc.message or 'unauthorized'}. The Scraping Browser token has "
                            "expired or is wrong: copy the current one from the dashboard's "
                            "Scraping Browser page into NODEMAVEN_BROWSER_TOKEN.") from None
        if exc.status == 404:
            raise ToolError("No such session (or run) on this account; it may have ended.") \
                from None
        raise ToolError(f"Scraping Browser error {exc.status}: {exc.message}") from None
    return data.get("data") if isinstance(data, dict) and "data" in data else data


@server.tool(annotations=WRITE)
def browser_open(
    country: Optional[str] = None,
    region: Optional[str] = None,
    city: Optional[str] = None,
    extra_stealth: bool = True,
) -> dict[str, Any]:
    """Start a remote Chrome on NodeMaven's Scraping Browser, routed through the account's
    proxy (optionally from a country/region/city). Returns a session_id for the other
    browser_* tools and, when the API gives one, a live_view_url a person can open to
    watch it. The session uses
    proxy traffic until browser_close or its idle timeout; close it when done."""
    _, password = state.credentials()
    body: dict[str, Any] = {"proxy_password": password, "extra_stealth": extra_stealth}
    for key, value in (("country", country), ("region", region), ("city", city)):
        if value:
            body[key] = value
    created = _browser("sessions", "POST", body)
    session_id = created.get("id") if isinstance(created, dict) else None
    if not session_id:
        raise ToolError("the Scraping Browser created no session id")
    out: dict[str, Any] = {"session_id": session_id, "status": created.get("status")}
    try:
        conn = _browser(f"sessions/{_id(session_id)}/connection")
        if isinstance(conn, dict) and conn.get("live_view_url"):
            out["live_view_url"] = conn["live_view_url"]
    except ToolError:
        pass
    return out


@server.tool(annotations=WRITE)
def browser_goto(session_id: str, url: str) -> dict[str, Any]:
    """Load a URL in a Scraping Browser session's page. The API confirms only that the
    navigation was sent, not that the page loaded: check with browser_read (a failed load
    reads as Chrome's "This site can't be reached" page)."""
    _browser("tools/navigate", "POST", {"session_id": session_id, "url": url})
    return {"session_id": session_id, "url": url, "status": "sent"}


def _script_value(data: Any) -> Any:
    """What a script run with execute-code returned: the documented `result`, a JSON
    string of it, or a CDP-style `{value: ...}` wrapper."""
    value = data.get("result") if isinstance(data, dict) else None
    if isinstance(value, dict) and "value" in value and len(value) <= 3:
        value = value["value"]
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return value


def _html_text(html: str) -> tuple[str, str]:
    """Visible text and title of an HTML page, without scripts and styles."""
    from html.parser import HTMLParser

    class Text(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.parts: list[str] = []
            self.title = ""
            self._skip = 0
            self._in_title = False

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style", "noscript", "template"):
                self._skip += 1
            elif tag == "title":
                self._in_title = True
            elif tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "section"):
                self.parts.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style", "noscript", "template") and self._skip:
                self._skip -= 1
            elif tag == "title":
                self._in_title = False

        def handle_data(self, data):
            if self._in_title:
                self.title += data
            elif not self._skip:
                self.parts.append(data)

    parser = Text()
    parser.feed(html)
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line), " ".join(parser.title.split())


@server.tool(annotations=READ_ONLY)
def browser_read(session_id: str, format: Literal["text", "html"] = "text",
                 max_chars: int = PAGE_CHARS) -> dict[str, Any]:
    """The current page of a Scraping Browser session: its visible text (default) or its
    full rendered HTML, cut to max_chars."""
    result: Any = None
    if format == "text":
        data = _browser("tools/execute-code", "POST", {
            "session_id": session_id,
            "code": "JSON.stringify({url: location.href, title: document.title, "
                    "text: document.body ? document.body.innerText : ''})",
        })
        result = _script_value(data)
    content = result.get("text") if isinstance(result, dict) else None
    # An empty string is a page with no visible text; only a missing value falls back.
    if format == "html" or not isinstance(content, str):
        data = _browser("tools/content", "POST", {"session_id": session_id})
        html = data.get("content") if isinstance(data, dict) else None
        html = html if isinstance(html, str) else ""
        if format == "html":
            content = html
        else:
            # The script gave nothing back: read the text out of the rendered HTML.
            content, title = _html_text(html)
            result = {**(result if isinstance(result, dict) else {}), "title": title}
    content = content if isinstance(content, str) else ""
    limit = max(1, min(max_chars, 200000))
    out: dict[str, Any] = {"session_id": session_id, "format": format,
                           "content": content[:limit]}
    if format == "text" and isinstance(result, dict):
        out.update({k: result[k] for k in ("url", "title") if isinstance(result.get(k), str)
                    and result[k]})
    if len(content) > limit:
        out["truncated"] = True
    return out


@server.tool(annotations=READ_ONLY)
def browser_screenshot(session_id: str) -> Image:
    """A PNG screenshot of the current page of a Scraping Browser session."""
    import base64

    data = _browser("tools/screenshot", "POST", {"session_id": session_id})
    shot = data.get("screenshot") if isinstance(data, dict) else None
    if not isinstance(shot, str):
        raise ToolError("the Scraping Browser returned no screenshot")
    return Image(data=base64.b64decode(shot), format="png")


@server.tool(annotations=WRITE)
def browser_task(session_id: str, prompt: str, output_schema: Optional[dict] = None,
                 wait_seconds: int = 120) -> dict[str, Any]:
    """Give a Scraping Browser session a task in plain English ("find the price of the
    first product"); NodeMaven's agent navigates, clicks and extracts on its own. With an
    output_schema (JSON Schema) the result comes back in that shape. Agent steps are
    billed. Returns the result, or status running and a run_id if it takes longer than
    wait_seconds (call browser_task_result later)."""
    body: dict[str, Any] = {"session_id": session_id, "prompt": prompt}
    if output_schema:
        body["output_schema"] = output_schema
    run = _browser("tools/perform-web-task", "POST", body)
    run_id = run.get("id") if isinstance(run, dict) else None
    if not run_id:
        raise ToolError("the Scraping Browser started no task run")
    deadline = time.monotonic() + max(0, min(wait_seconds, MAX_WAIT))
    while True:
        try:
            out = _task_result(run_id, deadline)
        except ToolError as exc:
            raise ToolError(f"{exc} The task is running as run_id {run_id}; call "
                            "browser_task_result with it later rather than starting it "
                            "again.") from None
        left = deadline - time.monotonic()
        if out["status"] != "running" or left <= 0:
            return out
        time.sleep(min(POLL_SECONDS, left))


@server.tool(annotations=READ_ONLY)
def browser_task_result(run_id: str) -> dict[str, Any]:
    """The state and result of a browser_task run: running, done or error."""
    return _task_result(run_id)


def _task_result(run_id: str, deadline: Optional[float] = None) -> dict[str, Any]:
    data = _browser(f"tools/perform-web-task/{_id(run_id)}", timeout=_timeout(deadline))
    data = data if isinstance(data, dict) else {}
    out = {"run_id": run_id, "status": data.get("status")}
    if "result" in data:
        out["result"] = data["result"]
    if data.get("error"):
        out["error"] = str(data["error"])[:300]
    return out


@server.tool(annotations=WRITE)
def browser_close(session_id: str) -> dict[str, Any]:
    """End a Scraping Browser session, so it stops using proxy traffic."""
    _browser(f"sessions/{_id(session_id)}", "DELETE")
    return {"session_id": session_id, "status": "closed"}
