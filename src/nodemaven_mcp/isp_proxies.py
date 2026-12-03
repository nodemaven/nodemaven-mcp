"""Tools for NodeMaven ISP proxies: static IPs bought in orders from the dashboard.

Unlike the residential gateway, every ISP proxy is its own server: an IP address, a
port, and a username and password of its own. An order is either HTTP or SOCKS5 for
all of its IPs. The dashboard serves the orders under ``/api/v1/isp/`` with the same
API key as the rest of the account.

Proxy passwords stay in this process and are replaced with a placeholder unless
``NODEMAVEN_MCP_REVEAL_PASSWORD=1`` is set, as for the residential proxy.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import time
import urllib.request
from typing import Any, Optional
from urllib.parse import quote, unquote, urlsplit

from mcp.server.mcpserver.exceptions import ToolError

from . import server as srv
from .products import ApiError, _id, _request
from .server import PASSWORD_PLACEHOLDER, READ_ONLY, SIGNUP_URL, server

ISP_BASE_URL = "https://api.nodemaven.com/api/v1/isp/"
#: Answers with the caller's address in plain text; used to read an ISP proxy's exit IP.
EXIT_IP_URL = "https://api.ipify.org/"
MAX_CHECKS = 10
ORDER_FIELDS = (
    "order_id",
    "status",
    "protocol",
    "country",
    "country_name",
    "city_name",
    "ips_amount",
    "provider_expiry_at",
    "auto_renew",
    "is_extendable",
    "notes",
)
SOCKS_REPLIES = {
    1: "general failure",
    2: "not allowed by the proxy's rules",
    3: "network unreachable",
    4: "host unreachable",
    5: "connection refused by the target",
    6: "TTL expired",
    7: "command not supported",
    8: "address type not supported",
}


# -- API ----------------------------------------------------------------------


def _isp(path: str, query: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    key = os.environ.get("NODEMAVEN_APIKEY")
    if not key:
        raise ToolError(
            "NODEMAVEN_APIKEY is not set. Create an API key in the Profile section of the "
            f"NodeMaven dashboard. No account yet? Sign up at {SIGNUP_URL} - {srv.PROMO}."
        )
    base = os.environ.get("NODEMAVEN_ISP_BASE_URL", ISP_BASE_URL)
    if query:
        path += "?" + "&".join(f"{k}={quote(str(v), safe='')}" for k, v in query.items())
    try:
        data = _request(base, path, {"Authorization": f"x-api-key {key}"})
    except ApiError as exc:
        if "access denied" in exc.message.lower():
            raise ToolError("ISP proxies are not enabled for this account. They are bought "
                            "on the ISP page of the NodeMaven dashboard.") from None
        if exc.status in (401, 403):
            raise ToolError(f"{exc.message or 'unauthorized'}. Check NODEMAVEN_APIKEY: it is "
                            "the key from the Profile section of the dashboard.") from None
        raise ToolError(f"ISP API error {exc.status}: {exc.message}") from None
    payload = data.get("payload") if isinstance(data, dict) else None
    if not isinstance(payload, dict):
        raise ToolError("The ISP API answered without a payload.")
    return payload


def _order(order_id: str) -> tuple[str, dict[str, Any]]:
    """An order's protocol and its active IPs, keyed by proxy id. The detail endpoint
    carries no protocol, so it is read from the order list."""
    listed = _isp("", {"search": order_id, "page_size": 10}).get("orders") or []
    match = [o for o in listed if isinstance(o, dict) and o.get("order_id") == order_id]
    if not match:
        raise ToolError(f"No ISP order {order_id} on this account; list_isp_proxies shows "
                        "the orders and their ids.")
    if match[0].get("status") == "processing":
        raise ToolError("This order is still being set up and has no IPs yet. Try again in "
                        "a few minutes.")
    detail = _isp(_id(order_id))
    ips = detail.get("ips") if isinstance(detail.get("ips"), dict) else {}
    protocol = "socks5" if str(match[0].get("protocol", "")).lower().startswith("socks") \
        else "http"
    return protocol, ips


def _url(protocol: str, row: dict[str, Any], reveal: bool) -> str:
    scheme = "socks5h" if protocol == "socks5" else "http"
    password = quote(str(row["password"]), safe="") if reveal else PASSWORD_PLACEHOLDER
    host = f"[{row['ip']}]" if ":" in str(row["ip"]) else row["ip"]
    return f"{scheme}://{quote(str(row['username']), safe='')}:{password}@{host}:{row['port']}"


def _rows(order_id: str, ip: Optional[str] = None) -> tuple[str, list[dict[str, Any]]]:
    protocol, ips = _order(order_id)
    rows = [{"proxy_id": pid, **r} for pid, r in ips.items()
            if isinstance(r, dict) and {"ip", "port", "username", "password"} <= set(r)]
    if ip is not None:
        rows = [r for r in rows if r["ip"] == ip]
        if not rows:
            raise ToolError(f"{ip} is not an active IP of order {order_id}.")
    if not rows:
        raise ToolError("This order has no active IPs.")
    return protocol, rows


def _scrub(message: str, rows: list[dict[str, Any]]) -> str:
    for row in rows:
        secret = str(row["password"])
        if secret:
            for form in (quote(secret, safe=""), secret):
                message = message.replace(form, PASSWORD_PLACEHOLDER)
    return message


# -- SOCKS5 -------------------------------------------------------------------


def _recv(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise OSError("the SOCKS5 proxy closed the connection")
        data += chunk
    return data


def _socks5_connect(proxy: str, host: str, port: int, timeout: float) -> socket.socket:
    """A socket tunnelled to host:port through a SOCKS5 proxy URL (RFC 1928, RFC 1929).
    The target name is resolved by the proxy, as socks5h does."""
    parts = urlsplit(proxy)
    user, password = unquote(parts.username or ""), unquote(parts.password or "")
    sock = socket.create_connection((parts.hostname, parts.port), timeout)
    try:
        methods = b"\x02" if user else b"\x00"
        sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
        version, method = _recv(sock, 2)
        if version != 5:
            raise OSError("the proxy does not speak SOCKS5")
        if method == 2:
            u, p = user.encode(), password.encode()
            sock.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
            if _recv(sock, 2)[1] != 0:
                raise OSError("SOCKS5 authentication failed: wrong username or password")
        elif method != 0:
            raise OSError("the SOCKS5 proxy refused the offered authentication methods")
        try:
            addr = ipaddress.ip_address(host)
            target = (b"\x01" if addr.version == 4 else b"\x04") + addr.packed
        except ValueError:
            name = host.encode("idna")
            target = b"\x03" + bytes([len(name)]) + name
        sock.sendall(b"\x05\x01\x00" + target + port.to_bytes(2, "big"))
        _, reply, _, atyp = _recv(sock, 4)
        if reply != 0:
            raise OSError(f"SOCKS5 connect failed: {SOCKS_REPLIES.get(reply, reply)}")
        bound = {1: 4, 4: 16}.get(atyp)
        _recv(sock, (bound if bound is not None else _recv(sock, 1)[0]) + 2)
        return sock
    except BaseException:
        sock.close()
        raise


class _SocksHTTP(http.client.HTTPConnection):
    def __init__(self, host: str, proxy: str, **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        self._proxy = proxy

    def connect(self) -> None:
        self.sock = _socks5_connect(self._proxy, self.host, self.port, self.timeout)


class _SocksHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, proxy: str, **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        self._proxy = proxy

    def connect(self) -> None:
        sock = _socks5_connect(self._proxy, self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _SocksHandler(urllib.request.HTTPHandler):
    def __init__(self, proxy: str) -> None:
        super().__init__()
        self._proxy = proxy

    def http_open(self, req):  # type: ignore[no-untyped-def]
        return self.do_open(lambda host, **kw: _SocksHTTP(host, self._proxy, **kw), req)


class _SocksHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy: str) -> None:
        super().__init__()
        self._proxy = proxy

    def https_open(self, req):  # type: ignore[no-untyped-def]
        return self.do_open(lambda host, **kw: _SocksHTTPS(host, self._proxy, **kw), req,
                            context=self._context)


def _fetch(proxy_url: str, url: str) -> tuple[int, str, bytes]:
    """One GET through an ISP proxy, HTTP or SOCKS5."""
    if urlsplit(proxy_url).scheme.startswith("socks5"):
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _SocksHandler(proxy_url),
            _SocksHTTPSHandler(proxy_url), srv._HttpRedirectsOnly)
        return srv._get(opener, url)
    return srv._fetch_through(proxy_url, url)


# -- tools --------------------------------------------------------------------


@server.tool(annotations=READ_ONLY)
def isp_availability() -> dict[str, Any]:
    """Countries where ISP proxies can be bought now, with how many IPs are in stock,
    and the smallest order. ISP proxies are static IPs that keep the same address for
    the whole order; they are bought on the ISP page of the NodeMaven dashboard."""
    info = _isp("info")
    countries = [
        {k: c[k] for k in ("country_code", "country_name", "in_stock") if k in c}
        for c in info.get("available_countries") or [] if isinstance(c, dict)
    ]
    return {"countries": countries, "minimum_quantity": info.get("minimum_quantity")}


@server.tool(annotations=READ_ONLY)
def list_isp_proxies(page: int = 1, search: Optional[str] = None) -> dict[str, Any]:
    """The account's ISP proxy orders: status, HTTP or SOCKS5, location, number of
    IPs and when the order expires. search matches an IP address, a note or an order
    id. Use isp_proxy_urls with an order_id to connect."""
    if page < 1:
        raise ToolError("page starts at 1")
    query: dict[str, Any] = {"page": page, "page_size": srv.MAX_ROWS}
    if search:
        query["search"] = search
    listed = _isp("", query)
    orders = [srv._pick(o, ORDER_FIELDS) for o in listed.get("orders") or []]
    for order in orders:
        if str(order.get("protocol", "")).lower().startswith("socks"):
            order["protocol"] = "socks5"
    total = listed.get("total")
    out: dict[str, Any] = {"orders": orders, "total": total}
    if isinstance(total, int) and page * srv.MAX_ROWS < total:
        out["next_page"] = page + 1
    if not orders and page == 1 and not search:
        out["note"] = ("No ISP orders yet. isp_availability shows where they can be bought; "
                       "orders are placed on the ISP page of the NodeMaven dashboard.")
    return out


@server.tool(annotations=READ_ONLY)
def isp_proxy_urls(order_id: str, page: int = 1) -> dict[str, Any]:
    """Proxy URLs for every active IP of an ISP order: each IP is its own proxy with
    its own username and password, and keeps its address. The order decides HTTP or
    SOCKS5 for all of them. Passwords are a placeholder unless the server allows
    revealing them. Paged from page 1, 100 IPs a page; when next_page is returned,
    call again with it for the rest."""
    if page < 1:
        raise ToolError("page starts at 1")
    protocol, rows = _rows(order_id)
    reveal = srv._reveal_password()
    start = (page - 1) * srv.MAX_ROWS
    out: dict[str, Any] = {
        "order_id": order_id,
        "protocol": protocol,
        "password_included": reveal,
        "proxies": [
            {"proxy_id": r["proxy_id"], "ip": r["ip"], "port": int(r["port"]),
             "username": r["username"], "url": _url(protocol, r, reveal)}
            for r in rows[start : start + srv.MAX_ROWS]
        ],
        "total": len(rows),
    }
    if start + srv.MAX_ROWS < len(rows):
        out["next_page"] = page + 1
    return out


@server.tool(annotations=READ_ONLY)
def check_isp_proxy(order_id: str, ip: Optional[str] = None) -> dict[str, Any]:
    """Connect through the IPs of an ISP order and read the exit IP of each.

    Checks one IP when ip is given, otherwise the first 10 of the order. Each check
    is one small HTTPS request. exit_matches says whether the site saw the proxy's own
    address, which is what a static ISP proxy promises."""
    protocol, rows = _rows(order_id, ip)
    results = []
    for row in rows[:MAX_CHECKS]:
        started = time.monotonic()
        entry: dict[str, Any] = {"ip": row["ip"], "port": int(row["port"])}
        try:
            status, _, body = _fetch(_url(protocol, row, reveal=True), EXIT_IP_URL)
        except (OSError, ValueError, http.client.HTTPException) as e:
            entry.update(ok=False, error=f"{type(e).__name__}: {_scrub(str(e), rows)}")
        else:
            exit_ip = body.decode("ascii", "replace").strip()[:45] if status == 200 else None
            entry.update(ok=status == 200, status=status, exit_ip=exit_ip,
                         exit_matches=exit_ip == row["ip"] if exit_ip else None)
        entry["seconds"] = round(time.monotonic() - started, 3)
        results.append(entry)
    return {"order_id": order_id, "protocol": protocol, "checked": results,
            "not_checked": max(0, len(rows) - MAX_CHECKS)}


@server.tool(annotations=READ_ONLY)
def test_isp_proxy_on_site(url: str, order_id: str, ip: Optional[str] = None) -> dict[str, Any]:
    """Request one page of a site through an ISP proxy and say whether it answered.

    Uses the given IP of the order, or its first one. Sends one GET and reads at most
    2 MB; returns the status, final URL, size, time and a block reason, not the page.
    A plain HTTP request is a weaker test than a browser."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ToolError("url must be an http or https address, e.g. https://example.com")
    protocol, rows = _rows(order_id, ip)
    row = rows[0]
    started = time.monotonic()
    try:
        status, final_url, body = _fetch(_url(protocol, row, reveal=True), url)
    except (OSError, ValueError, http.client.HTTPException) as e:
        return {"ip": row["ip"], "ok": False,
                "error": f"{type(e).__name__}: {_scrub(str(e), rows)}",
                "seconds": round(time.monotonic() - started, 3)}
    blocked = srv._block_reason(status, body)
    return {
        "ip": row["ip"],
        "ok": blocked is None and 200 <= status < 400,
        "status": status,
        "final_url": final_url,
        "bytes": len(body),
        "seconds": round(time.monotonic() - started, 3),
        "blocked": blocked,
    }
