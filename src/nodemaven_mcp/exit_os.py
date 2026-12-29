"""Tools that estimate the operating system behind an exit IP.

A site can guess the system of a visitor from the first packet of the TCP
connection. Through a proxy that packet comes from the exit device, so only the
other end of the connection sees it: these tools ask a public service that
answers with the packet it received, ``OS_CHECK_URL`` or the address in
``NODEMAVEN_MCP_OS_CHECK_URL``.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Any, Literal, Optional
from urllib.parse import quote, urlsplit

from mcp.server.mcpserver.exceptions import ToolError
from nodemaven import NodeMavenError, Proxy

from . import server as srv
from .server import PASSWORD_PLACEHOLDER, READ_ONLY, server

OS_CHECK_URL = "https://tls.peet.ws/api/all"
MAX_TRIES = 40
#: Sessions checked at once by find_proxy_by_os.
PARALLEL = 4
#: The search ends after this many seconds: MCP clients give up on a slow call.
SEARCH_SECONDS = 25
NOTE = "An estimate from the TCP connection. Android and other Linux look alike."

WINDOWS = ("mss", "nop", "wscale")
LINUX = ("mss", "sackOK", "timestamp")
APPLE = ("mss", "nop", "wscale", "nop", "nop", "timestamp", "sackOK")


def guess_os(ttl: int, options: tuple[str, ...]) -> str:
    """The system whose TCP stack sends this first packet, or "unknown".

    Systems start the TTL at 64 or 128 and every router takes one off, and each
    lists the TCP options in its own order. The two must agree.
    """
    if 64 < ttl <= 128 and options[:3] == WINDOWS:
        return "windows"
    if 0 < ttl <= 64 and options[:3] == LINUX:
        return "linux_or_android"
    if 0 < ttl <= 64 and options[:7] == APPLE:
        return "apple"
    return "unknown"


def _check_url() -> str:
    url = os.environ.get("NODEMAVEN_MCP_OS_CHECK_URL") or OS_CHECK_URL
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid:
        raise ToolError("NODEMAVEN_MCP_OS_CHECK_URL must be an http or https address")
    return url


def _look(proxy: Proxy, url: str) -> dict[str, Any]:
    """One request through the proxy: the exit's IP and system, or an error."""
    started = time.monotonic()
    try:
        status, _, body = srv._fetch_through(proxy.url(), url)
        if status != 200:
            raise ValueError(f"the check service answered HTTP {status}")
        answer = json.loads(body)
        packet = answer.get("tcpip", answer)["tcp_syn"]
        ttl = int(packet["ttl"])
        options = tuple(packet["options"])
        seen = {
            "os": guess_os(ttl, options),
            "exit_ip": packet.get("src_ip"),
            "tcp": {
                "ttl": ttl,
                "window": packet.get("window"),
                "options": ",".join(options),
            },
        }
    except (KeyError, TypeError, AttributeError, OverflowError):
        seen = {"error": "the check service answered in a form this tool does not know"}
    except (OSError, ValueError) as e:
        message = str(e)
        secret = srv.state.credentials()[1]
        for form in (quote(secret, safe=""), secret):
            message = message.replace(form, PASSWORD_PLACEHOLDER)
        seen = {"error": f"{type(e).__name__}: {message}"}
    return {**seen, "seconds": round(time.monotonic() - started, 3)}


@server.tool(annotations=READ_ONLY)
def check_proxy_os(
    country: Optional[str] = None,
    region: Optional[str] = None,
    city: Optional[str] = None,
    isp: Optional[str] = None,
    session_id: Optional[str] = None,
    ttl: Optional[str] = None,
    filter: Optional[str] = None,
    connection_type: Literal["residential", "mobile"] = "residential",
) -> dict[str, Any]:
    """Estimate the operating system a site sees behind the proxy's exit IP.

    os is "windows", "linux_or_android", "apple" or "unknown", read from the
    first packet of the TCP connection, not from the browser. Pass the
    session_id you are going to use: without one every request has a new exit.
    Sends one small request through the proxy to a public service
    (tls.peet.ws unless the server is set to another).
    """
    url = _check_url()
    try:
        proxy = srv._build_proxy(
            "http",
            connection_type,
            country=country,
            region=region,
            city=city,
            isp=isp,
            sid=session_id,
            ttl=ttl,
            filter=filter,
        )
    except NodeMavenError as e:
        raise ToolError(str(e)) from e
    seen = _look(proxy, url)
    return {"ok": "error" not in seen, **seen, "note": NOTE}


@server.tool(annotations=READ_ONLY)
def find_proxy_by_os(
    os: Literal["windows", "linux_or_android"],
    country: Optional[str] = None,
    region: Optional[str] = None,
    city: Optional[str] = None,
    isp: Optional[str] = None,
    ttl: Optional[str] = None,
    filter: Optional[str] = None,
    connection_type: Literal["residential", "mobile"] = "residential",
    max_tries: int = 20,
) -> dict[str, Any]:
    """Find a sticky session whose exit looks like the given operating system.

    Opens new sessions, a few at a time, and checks each like check_proxy_os,
    up to max_tries (at most 40) and about 25 seconds. When found, use the
    returned session_id and proxy with the same targeting: the system holds
    while the session keeps its exit IP. The share of each system differs by
    country, so a search can end with found: false; seen counts what came up.
    Call again to go on with new sessions.
    """
    url = _check_url()
    max_tries = max(1, min(max_tries, MAX_TRIES))
    place = {"country": country, "region": region, "city": city, "isp": isp}
    rest = {"ttl": ttl, "filter": filter}
    seen: Counter[str] = Counter()
    last_error = None
    deadline = time.monotonic() + SEARCH_SECONDS

    def attempt(session: str) -> dict[str, Any]:
        # In proxy_url's order: the username checked is the username returned.
        proxy = srv._build_proxy("http", connection_type, **place, sid=session, **rest)
        return {"session_id": session, **_look(proxy, url)}

    pool = ThreadPoolExecutor(max_workers=PARALLEL)
    running: set[Future] = set()
    started = 0
    try:
        srv.state.credentials()  # once, before the threads that need them
        while time.monotonic() < deadline:
            while started < max_tries and len(running) < PARALLEL:
                running.add(pool.submit(attempt, secrets.token_hex(6)))
                started += 1
            done, running = wait(running, max(0, deadline - time.monotonic()), FIRST_COMPLETED)
            match = None
            for future in done:
                result = future.result()
                seen[result.get("os", "failed")] += 1
                last_error = result.get("error", last_error)
                if result.get("os") == os:
                    match = result
            if match:
                return {
                    "found": True,
                    **match,
                    "proxy": srv.proxy_url(
                        session_id=match["session_id"],
                        connection_type=connection_type,
                        **place,
                        **rest,
                    ),
                    "tries": seen.total(),
                    "seen": dict(seen),
                    "note": NOTE,
                }
            if started == max_tries and not running:
                break
            if seen.total() >= PARALLEL and seen["failed"] == seen.total():
                break  # nothing readable so far: the service or the proxy is down
    except NodeMavenError as e:
        raise ToolError(str(e)) from e
    finally:
        # A stalled session must not hold the answer; its request ends on its own timeout.
        pool.shutdown(wait=False, cancel_futures=True)
    if not seen:
        last_error = "no session answered in time"
    out = {"found": False, "tries": seen.total(), "seen": dict(seen), "note": NOTE}
    return {**out, "last_error": last_error} if last_error else out
