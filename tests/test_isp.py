import asyncio
import json
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import nodemaven_mcp.isp_proxies as isp
import nodemaven_mcp.server as srv

KEY = "test-api-key-123"
ORDER = "6f1c2a9e-0000-4000-8000-000000000001"
SECRET = "isp:pw/7#x"
SECRET_ENCODED = "isp%3Apw%2F7%23x"
ISP_TOOLS = {"isp_availability", "list_isp_proxies", "isp_proxy_urls", "check_isp_proxy",
             "test_isp_proxy_on_site"}


def envelope(payload, success=True, description=""):
    return {"success": success, "payload": payload, "errors": {}, "description": description}


class Api:
    def __init__(self):
        self.routes = {}
        self.requests = []


@pytest.fixture
def api(monkeypatch):
    state = Api()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("/isp/", 1)[1]
            state.requests.append({"path": path, "auth": self.headers.get("Authorization")})
            status, payload = state.routes.get(path.split("?")[0], (404, {"detail": "Not found"}))
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("NODEMAVEN_ISP_BASE_URL", f"http://127.0.0.1:{httpd.server_port}/isp/")
    monkeypatch.setenv("NODEMAVEN_APIKEY", KEY)
    monkeypatch.delenv("NODEMAVEN_MCP_REVEAL_PASSWORD", raising=False)
    yield state
    httpd.shutdown()
    httpd.server_close()


def order_routes(api, protocol="socks", ips=None, status="active"):
    ips = ips if ips is not None else {
        "p1": {"ip": "127.0.0.1", "port": "1080", "username": "u1", "password": SECRET},
        "p2": {"ip": "127.0.0.2", "port": "1080", "username": "u2", "password": "pw2"},
    }
    api.routes[""] = (200, envelope({"orders": [{
        "order_id": ORDER, "status": status, "protocol": protocol, "country": "US",
        "country_name": "United States", "city_name": "", "ips_amount": len(ips),
        "provider_expiry_at": "2027-01-01T00:00:00+00:00", "auto_renew": True,
        "is_extendable": True, "notes": "", "scamalytics_zero": False}],
        "total": 1, "page": 1, "page_size": 10}))
    api.routes[ORDER] = (200, envelope({"ips": ips, "order_id": ORDER, "total_price": 9.5}))


def test_isp_tools_are_registered_read_only():
    tools = {t.name: t.annotations for t in asyncio.run(srv.server.list_tools())}
    assert ISP_TOOLS <= set(tools)
    assert all(tools[n].read_only_hint for n in ISP_TOOLS)


def test_availability_keeps_country_fields(api):
    api.routes["info"] = (200, envelope({
        "available_quantities": [1, 5], "minimum_quantity": 1,
        "available_countries": [{"country_code": "US", "country_name": "United States",
                                 "in_stock": 120, "internal": "x"}]}))
    out = isp.isp_availability()
    assert out == {"countries": [{"country_code": "US", "country_name": "United States",
                                  "in_stock": 120}], "minimum_quantity": 1}
    assert api.requests[0]["auth"] == f"x-api-key {KEY}"


def test_list_names_socks5_and_drops_other_fields(api):
    order_routes(api)
    out = isp.list_isp_proxies()
    (order,) = out["orders"]
    assert order["protocol"] == "socks5" and order["order_id"] == ORDER
    assert "scamalytics_zero" not in order and "next_page" not in out


def test_empty_list_points_to_where_orders_are_bought(api):
    api.routes[""] = (200, envelope({"orders": [], "total": 0, "page": 1, "page_size": 100}))
    assert "isp_availability" in isp.list_isp_proxies()["note"]


def test_feature_off_is_explained(api):
    api.routes[""] = (400, envelope({}, False, "ISP Proxy Access Denied"))
    with pytest.raises(ToolError, match="not enabled for this account"):
        isp.list_isp_proxies()


def test_urls_hide_passwords_by_default(api):
    order_routes(api)
    out = isp.isp_proxy_urls(ORDER)
    assert out["protocol"] == "socks5" and out["password_included"] is False
    assert out["proxies"][0]["url"] == "socks5h://u1:<PROXY_PASSWORD>@127.0.0.1:1080"
    assert SECRET not in json.dumps(out) and "pw2" not in json.dumps(out)


def test_urls_reveal_encoded_passwords_when_allowed(api, monkeypatch):
    monkeypatch.setenv("NODEMAVEN_MCP_REVEAL_PASSWORD", "1")
    order_routes(api, protocol="http")
    url = isp.isp_proxy_urls(ORDER)["proxies"][0]["url"]
    assert url == "http://u1:" + SECRET_ENCODED + "@127.0.0.1:1080"


def test_urls_page_through_large_orders(api):
    ips = {f"p{i}": {"ip": f"10.0.{i // 250}.{i % 250}", "port": "8080", "username": f"u{i}",
                     "password": "pw"} for i in range(150)}
    order_routes(api, ips=ips)
    first = isp.isp_proxy_urls(ORDER)
    assert len(first["proxies"]) == 100 and first["next_page"] == 2 and first["total"] == 150
    second = isp.isp_proxy_urls(ORDER, page=2)
    assert len(second["proxies"]) == 50 and "next_page" not in second
    assert len({p["proxy_id"] for p in first["proxies"] + second["proxies"]}) == 150


def test_unknown_order_and_unknown_ip_are_tool_errors(api):
    order_routes(api)
    with pytest.raises(ToolError, match="No ISP order"):
        isp.isp_proxy_urls("6f1c2a9e-0000-4000-8000-000000000999")
    with pytest.raises(ToolError, match="not an active IP"):
        isp.check_isp_proxy(ORDER, ip="10.0.0.1")


def test_processing_order_has_no_ips_yet(api):
    order_routes(api, status="processing")
    with pytest.raises(ToolError, match="being set up"):
        isp.isp_proxy_urls(ORDER)


# -- SOCKS5 -------------------------------------------------------------------


class Socks5(socketserver.BaseRequestHandler):
    """A SOCKS5 proxy that is also the target: after CONNECT it answers one HTTP
    request with the address the client asked for."""

    seen = []
    password = SECRET

    def handle(self):
        s = self.request
        n = s.recv(2)[1]
        methods = s.recv(n)
        if 2 not in methods:
            s.sendall(b"\x05\xff")
            return
        s.sendall(b"\x05\x02")
        _, ulen = s.recv(2)
        user = s.recv(ulen).decode()
        plen = s.recv(1)[0]
        password = s.recv(plen).decode()
        if password != Socks5.password:
            s.sendall(b"\x01\x01")
            return
        s.sendall(b"\x01\x00")
        _, cmd, _, atyp = s.recv(4)
        host = s.recv(s.recv(1)[0]).decode() if atyp == 3 else socket.inet_ntoa(s.recv(4))
        port = int.from_bytes(s.recv(2), "big")
        Socks5.seen.append((user, host, port))
        s.sendall(b"\x05\x00\x00\x01" + bytes(4) + b"\x00\x00")
        request = b""
        while b"\r\n\r\n" not in request:
            chunk = s.recv(1024)
            if not chunk:
                return
            request += chunk
        body = b"127.0.0.1"
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                  % (len(body), body))


@pytest.fixture
def socks(monkeypatch):
    Socks5.seen, Socks5.password = [], SECRET
    srv_ = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Socks5)
    srv_.daemon_threads = True
    threading.Thread(target=srv_.serve_forever, daemon=True).start()
    monkeypatch.setattr(isp, "EXIT_IP_URL", "http://ip.example.invalid/")
    yield srv_.server_address[1]
    srv_.shutdown()
    srv_.server_close()


def test_check_goes_through_socks5_with_remote_dns(api, socks):
    order_routes(api, ips={"p1": {"ip": "127.0.0.1", "port": str(socks), "username": "u1",
                                  "password": SECRET}})
    out = isp.check_isp_proxy(ORDER)
    (row,) = out["checked"]
    assert row["ok"] is True and row["exit_ip"] == "127.0.0.1" and row["exit_matches"] is True
    assert Socks5.seen == [("u1", "ip.example.invalid", 80)]


def test_wrong_socks5_password_is_reported_without_it(api, socks):
    Socks5.password = "something-else"
    order_routes(api, ips={"p1": {"ip": "127.0.0.1", "port": str(socks), "username": "u1",
                                  "password": SECRET}})
    (row,) = isp.check_isp_proxy(ORDER)["checked"]
    assert row["ok"] is False and "authentication failed" in row["error"]
    assert SECRET not in json.dumps(row)


def test_site_test_through_socks5(api, socks):
    order_routes(api, ips={"p1": {"ip": "127.0.0.1", "port": str(socks), "username": "u1",
                                  "password": SECRET}})
    out = isp.test_isp_proxy_on_site("http://shop.example.invalid/item", ORDER)
    assert out["ok"] is True and out["status"] == 200 and out["blocked"] is None
    assert Socks5.seen == [("u1", "shop.example.invalid", 80)]


# -- HTTP ---------------------------------------------------------------------


class HttpProxy(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        HttpProxy.seen.append((self.path, self.headers.get("Proxy-Authorization")))
        self.send_response(200)
        self.send_header("Content-Length", "9")
        self.end_headers()
        self.wfile.write(b"127.0.0.9")

    def log_message(self, *args):
        pass


def test_http_order_goes_through_an_http_proxy(api, monkeypatch):
    HttpProxy.seen = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), HttpProxy)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(isp, "EXIT_IP_URL", "http://ip.example.invalid/")
    order_routes(api, protocol="http", ips={"p1": {
        "ip": "127.0.0.1", "port": str(httpd.server_port), "username": "u1", "password": "pw"}})
    try:
        (row,) = isp.check_isp_proxy(ORDER)["checked"]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert row["ok"] is True and row["exit_ip"] == "127.0.0.9" and row["exit_matches"] is False
    assert HttpProxy.seen == [("http://ip.example.invalid/", "Basic dTE6cHc=")]


def test_unreachable_proxy_is_a_failed_check_not_a_crash(api):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    order_routes(api, ips={"p1": {"ip": "127.0.0.1", "port": str(port), "username": "u1",
                                  "password": SECRET}})
    (row,) = isp.check_isp_proxy(ORDER)["checked"]
    assert row["ok"] is False and SECRET not in row["error"]
