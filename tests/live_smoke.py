"""Call every tool of the installed `nodemaven-mcp` over stdio against the live API.

Needs NODEMAVEN_APIKEY in the environment. Prints results without secrets, and
fails if the account's proxy password appears in any tool result. With
NODEMAVEN_MCP_ALLOW_WRITE=1 it also creates a sub-user and a whitelisted IP
(SMOKE_WHITELIST_IP, default 192.0.2.10), changes them and deletes them. With
SMOKE_PRODUCTS=1 (and NODEMAVEN_BROWSER_TOKEN) it also asks the LLM API one question
and drives one Scraping Browser session end to end. The key and the browser token are
searched for in every result too. When the account has ISP orders, the first one is
listed as URLs, checked and tried on a site, and its proxy passwords are searched for too.
Run: python tests/live_smoke.py
"""

import asyncio
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from nodemaven import Client

CALLS = (
    ("account_status", {}),
    ("list_locations", {"kind": "countries", "limit": 3}),
    ("list_locations", {"kind": "regions", "country_code": "us", "limit": 100}),
    ("list_locations", {"kind": "regions", "country_code": "us", "limit": 100, "offset": 100}),
    ("proxy_url", {"country": "us", "session_id": "smoke1", "ttl": "10m"}),
    ("check_proxy", {"country": "us"}),
    ("check_proxy", {"country": "us", "session_id": "smoke1", "ttl": "10m"}),
    ("check_proxy_os", {"country": "us", "session_id": "smoke1", "ttl": "10m"}),
    ("find_proxy_by_os", {"os": "windows", "max_tries": 8}),
    ("traffic_stats", {}),
    ("top_domains", {"limit": 3}),
    ("list_sub_users", {}),
    ("list_sub_users", {"page": 2}),
    ("list_whitelist_ips", {}),
    ("test_proxy_on_site", {"url": "https://example.com", "country": "us"}),
    ("test_proxy_on_site", {"url": "https://example.com", "country": "de",
                            "session_id": "smoke1", "ttl": "10m"}),
)


def isp_passwords() -> list:
    """The proxy passwords of the account's ISP orders, read here so the leak check
    knows them; never printed."""
    base = os.environ.get("NODEMAVEN_ISP_BASE_URL", "https://api.nodemaven.com/api/v1/isp/")
    auth = {"Authorization": f"x-api-key {os.environ['NODEMAVEN_APIKEY']}"}

    def get(path):
        with urllib.request.urlopen(urllib.request.Request(base + path, headers=auth),
                                    timeout=30) as r:
            return json.loads(r.read())["payload"]

    try:
        orders = get("?page_size=100").get("orders") or []
    except urllib.error.HTTPError:
        return []  # ISP proxies not enabled for this account; the ISP calls report it
    found = []
    for order in orders:
        if order.get("status") != "processing":
            ips = get(order["order_id"]).get("ips") or {}
            found += [row.get("password") for row in ips.values()]
    return [p for p in found if p]


def isp_calls(results: dict) -> list:
    """Read-only ISP calls; the order ones need an order on the account."""
    order = lambda: results["list_isp_proxies"]["orders"][0]["order_id"]  # noqa: E731
    return [
        ("isp_availability", lambda: {}),
        ("list_isp_proxies", lambda: {}),
        ("isp_proxy_urls", lambda: {"order_id": order()}),
        ("check_isp_proxy", lambda: {"order_id": order()}),
        ("test_isp_proxy_on_site", lambda: {"order_id": order(), "url": "https://example.com"}),
    ]


def write_calls(results: dict) -> list:
    """The write cycle, built step by step from earlier results."""
    name = f"smoke_delete_me_{int(time.time())}"
    ip = os.environ.get("SMOKE_WHITELIST_IP", "192.0.2.10")
    return [
        ("create_sub_user", lambda: {"username": name, "traffic_limit": 1000}),
        ("update_sub_user", lambda: {"sub_user_id": str(results["create_sub_user"]["id"]),
                                     "traffic_limit": 2000}),
        ("reset_sub_user_usage", lambda: {"sub_user_ids": [str(results["create_sub_user"]["id"])]}),
        ("delete_sub_user", lambda: {"sub_user_id": str(results["create_sub_user"]["id"])}),
        ("add_whitelist_ip", lambda: {"ip": ip, "ports_count": 1, "name": "smoke"}),
        ("list_whitelist_ips", lambda: {}),
        ("remove_whitelist_ip", lambda: {"ip_id": str(results["add_whitelist_ip"]["ip_id"])}),
    ]


def product_calls(results: dict) -> list:
    """LLM API and Scraping Browser: one LLM credit, one browser session (closed at the
    end) and one short browser task, which is billed."""
    sid = lambda: results["browser_open"]["session_id"]  # noqa: E731
    return [
        ("llm_balance", lambda: {}),
        ("ask_llm", lambda: {"question": "What is a residential proxy? One sentence.",
                             "platforms": ["chatgpt"], "country": "us"}),
        ("llm_results", lambda: {"request_id": results["ask_llm"]["request_id"]}),
        ("browser_open", lambda: {"country": "us"}),
        ("browser_goto", lambda: {"session_id": sid(), "url": "https://example.com"}),
        ("browser_read", lambda: {"session_id": sid(), "max_chars": 300}),
        ("browser_read", lambda: {"session_id": sid(), "format": "html", "max_chars": 300}),
        ("browser_screenshot", lambda: {"session_id": sid()}),
        ("browser_task", lambda: {"session_id": sid(), "wait_seconds": 120,
                                  "prompt": "Return the main heading of this page."}),
        ("browser_task_result", lambda: {"run_id": results["browser_task"]["run_id"]}),
        ("browser_close", lambda: {"session_id": sid()}),
    ]


def describe(result) -> object:
    if result.structured_content:
        return result.structured_content
    return [c.text if getattr(c, "type", "") == "text" else
            f"<{c.type} {getattr(c, 'mimeType', '')} {len(getattr(c, 'data', '') or '')} b64 chars>"
            for c in result.content]


def os_check_failed(name: str, payload) -> bool:
    """The exit OS tools report a failed check as data; no match is not a failure."""
    if name == "check_proxy_os":
        return not payload["ok"]
    return name == "find_proxy_by_os" and set(payload["seen"]) <= {"failed"}


async def main() -> int:
    if not os.environ.get("NODEMAVEN_APIKEY"):
        print("set NODEMAVEN_APIKEY first")
        return 2
    products = os.environ.get("SMOKE_PRODUCTS") == "1"
    if products and not os.environ.get("NODEMAVEN_BROWSER_TOKEN"):
        # Checked before the LLM call, which spends a credit.
        print("SMOKE_PRODUCTS=1 needs NODEMAVEN_BROWSER_TOKEN too")
        return 2
    password = Client().me()["proxy_password"]
    secrets = (password, *(os.environ.get(k) for k in (
        "NODEMAVEN_PASSWORD", "NODEMAVEN_APIKEY", "NODEMAVEN_BROWSER_TOKEN")),
        *isp_passwords())
    # Without the reveal flag, so no password - the account's or a new sub-user's - is printed.
    env = {k: v for k, v in os.environ.items() if k != "NODEMAVEN_MCP_REVEAL_PASSWORD"}
    params = StdioServerParameters(command=shutil.which("nodemaven-mcp"), env=env)
    leaks = failures = 0
    product_names = {n for n, _ in product_calls({})} | {"check_proxy_os", "find_proxy_by_os"}
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            results: dict = {}
            calls = [(n, (lambda a=a: a)) for n, a in CALLS] + isp_calls(results)
            if os.environ.get("NODEMAVEN_MCP_ALLOW_WRITE") == "1":
                calls += write_calls(results)
            if products:
                calls += product_calls(results)
            try:
                for name, make_args in calls:
                    try:
                        args = make_args()
                    except (KeyError, TypeError, IndexError):
                        print(f"{name}: skipped, an earlier step failed")
                        failures += name in product_names
                        continue
                    result = await session.call_tool(name, args)
                    payload = describe(result)
                    if result.is_error:
                        failures += name in product_names
                    else:
                        results[name] = payload
                        failures += os_check_failed(name, payload)
                    text = json.dumps(payload)
                    if any(s and s in text for s in secrets):
                        leaks += 1
                        print(f"{name}: LEAK - result contains a password, key or token")
                        continue
                    if name == "list_sub_users" and not result.is_error:
                        text = (f"{len(payload.get('rows', []))} sub-users, "
                                f"next_page={payload.get('next_page')}")
                    elif (name == "list_locations" and args.get("kind") == "regions"
                          and not result.is_error):
                        text = (f"{len(payload.get('rows', []))} rows, "
                                f"total={payload.get('total')}, "
                                f"next_offset={payload.get('next_offset')}")
                    print(f"{name} {args}: error={result.is_error} {text[:300]}")
            finally:
                # A session left open keeps using proxy traffic until its idle timeout.
                opened = results.get("browser_open")
                if isinstance(opened, dict) and "browser_close" not in results:
                    closed = await session.call_tool(
                        "browser_close", {"session_id": opened["session_id"]})
                    if closed.is_error:
                        failures += 1
                        print("browser_close: could not close the session after a failed "
                              "step; it ends at its idle timeout")
                    else:
                        print("browser_close: closed the session after a failed step")
    print("LEAKS:", leaks, "FAILED CALLS:", failures)
    return 1 if leaks or failures else 0


sys.exit(asyncio.run(main()))
