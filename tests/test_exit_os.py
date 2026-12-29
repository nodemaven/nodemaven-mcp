import json
import threading
import time

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import nodemaven_mcp.exit_os as exit_os
import nodemaven_mcp.server as srv

SECRET = "s3cr@t:pw/1"
WINDOWS = (116, ["mss", "nop", "wscale", "nop", "nop", "sackOK"])
WINDOWS_TIMESTAMPS = (116, ["mss", "nop", "wscale", "sackOK", "timestamp"])
ANDROID = (50, ["mss", "sackOK", "timestamp", "nop", "wscale"])
APPLE = (50, ["mss", "nop", "wscale", "nop", "nop", "timestamp", "sackOK", "eol"])


def answer(packet, wrap=True):
    ttl, options = packet
    syn = {"tcp_syn": {"ttl": ttl, "options": options, "window": 65535, "src_ip": "192.0.2.9"}}
    return 200, "", json.dumps({"tcpip": syn} if wrap else syn).encode()


@pytest.fixture
def exits(monkeypatch):
    """Answers for the check service, in turn, and the proxy URLs that asked."""
    monkeypatch.setenv("NODEMAVEN_LOGIN", "acct_user")
    monkeypatch.setenv("NODEMAVEN_PASSWORD", SECRET)
    for var in ("NODEMAVEN_HOST", "NODEMAVEN_PORT", "NODEMAVEN_MCP_REVEAL_PASSWORD",
                "NODEMAVEN_MCP_OS_CHECK_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(srv, "state", srv._State())
    monkeypatch.setattr(exit_os, "PARALLEL", 1)
    answers, asked, lock = [], [], threading.Lock()

    def fetch(proxy_url, url):
        with lock:
            asked.append((proxy_url, url))
            got = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(got, Exception):
            raise got
        return got

    monkeypatch.setattr(srv, "_fetch_through", fetch)
    return answers, asked


@pytest.mark.parametrize("packet,expected", [
    (WINDOWS, "windows"),
    (WINDOWS_TIMESTAMPS, "windows"),
    (ANDROID, "linux_or_android"),
    (APPLE, "apple"),
    ((50, WINDOWS[1]), "unknown"),
    ((116, ANDROID[1]), "unknown"),
    ((250, WINDOWS[1]), "unknown"),
    ((50, ["mss"]), "unknown"),
])
def test_the_ttl_and_the_option_order_have_to_agree(packet, expected):
    ttl, options = packet
    assert exit_os.guess_os(ttl, tuple(options)) == expected


@pytest.mark.parametrize("wrap", [True, False])
def test_check_reads_the_packet_of_the_given_session(exits, wrap):
    answers, asked = exits
    answers.append(answer(WINDOWS, wrap))
    out = exit_os.check_proxy_os(country="us", session_id="abc")
    assert out["ok"] is True and out["os"] == "windows" and out["exit_ip"] == "192.0.2.9"
    assert out["tcp"] == {"ttl": 116, "window": 65535, "options": "mss,nop,wscale,nop,nop,sackOK"}
    assert "acct_user-country-us-sid-abc" in asked[0][0]
    assert asked[0][1] == "https://tls.peet.ws/api/all"
    assert SECRET not in json.dumps(out)


@pytest.mark.parametrize("got", [
    (503, "", b""), (200, "", b"<html>"), (200, "", b"[]"), (200, "", b"{}"),
    (200, "", b'{"tcp_syn": {"ttl": 1e999, "options": []}}'),
])
def test_check_reports_an_answer_it_cannot_read(exits, got):
    exits[0].append(got)
    out = exit_os.check_proxy_os()
    assert out["ok"] is False and "error" in out and "os" not in out


def test_check_keeps_the_password_out_of_errors(exits):
    exits[0].append(OSError("failed via http://acct_user:s3cr%40t%3Apw%2F1@gate:8080 " + SECRET))
    out = exit_os.check_proxy_os()
    assert "s3cr%40t" not in out["error"] and SECRET not in out["error"]


def test_the_check_service_can_be_replaced(exits, monkeypatch):
    answers, asked = exits
    answers.append(answer(ANDROID))
    monkeypatch.setenv("NODEMAVEN_MCP_OS_CHECK_URL", "https://check.example/tcp")
    exit_os.check_proxy_os()
    assert asked[0][1] == "https://check.example/tcp"
    for wrong in ("file:///etc/passwd", "https://", "http://[::1"):
        monkeypatch.setenv("NODEMAVEN_MCP_OS_CHECK_URL", wrong)
        with pytest.raises(ToolError, match="http or https"):
            exit_os.check_proxy_os()


def test_find_returns_the_session_that_matched_with_its_targeting(exits):
    answers, asked = exits
    answers += [answer(ANDROID), OSError("no route"), answer(WINDOWS)]
    out = exit_os.find_proxy_by_os("windows", country="us", ttl="1h", connection_type="mobile")
    assert out["found"] is True and out["tries"] == 3
    assert out["seen"] == {"linux_or_android": 1, "failed": 1, "windows": 1}
    username = out["proxy"]["username"]
    assert f"-sid-{out['session_id']}" in username and "-country-us" in username
    assert "-type-mobile" in username and "-ttl-1h" in username
    assert f"//{username}:" in asked[2][0]
    assert len({proxy for proxy, _ in asked}) == 3
    assert SECRET not in json.dumps(out)


def test_find_stops_at_the_limit(exits):
    answers, asked = exits
    answers.append(answer(ANDROID))
    out = exit_os.find_proxy_by_os("windows", max_tries=3)
    assert out["found"] is False and out["tries"] == 3 == len(asked)
    assert "last_error" not in out
    exit_os.find_proxy_by_os("windows", max_tries=1000)
    assert len(asked) == 3 + exit_os.MAX_TRIES


def test_find_stops_when_time_is_up(exits, monkeypatch):
    exits[0].append(answer(ANDROID))
    monkeypatch.setattr(exit_os, "SEARCH_SECONDS", 0)
    out = exit_os.find_proxy_by_os("windows")
    assert out["tries"] == 0 and "in time" in out["last_error"]


def test_find_goes_on_after_failures(exits):
    answers, asked = exits
    answers += [(503, "", b"")] * 5 + [answer(WINDOWS)]
    out = exit_os.find_proxy_by_os("windows")
    assert out["found"] is True and out["seen"] == {"failed": 5, "windows": 1}


def test_find_says_why_nothing_could_be_read(exits):
    answers, asked = exits
    answers.append((503, "", b""))
    out = exit_os.find_proxy_by_os("windows", max_tries=3)
    assert out["found"] is False and out["seen"] == {"failed": 3} and "503" in out["last_error"]


def test_find_checks_several_sessions_at_once(exits, monkeypatch):
    monkeypatch.setattr(exit_os, "PARALLEL", 4)
    together = threading.Barrier(4, timeout=10)  # breaks unless all four overlap

    def fetch(proxy_url, url):
        together.wait()
        return answer(WINDOWS)

    monkeypatch.setattr(srv, "_fetch_through", fetch)
    out = exit_os.find_proxy_by_os("windows", max_tries=6)
    assert out["found"] is True and 1 <= out["tries"] <= 4


def stall_first(monkeypatch, release, then):
    """The first session hangs until release; the others answer with `then`."""
    first = threading.Lock()

    def fetch(proxy_url, url):
        if first.acquire(blocking=False):
            release.wait(10)
        return answer(then)

    monkeypatch.setattr(srv, "_fetch_through", fetch)
    monkeypatch.setattr(exit_os, "PARALLEL", 2)


def test_a_stalled_session_does_not_hold_a_match_back(exits, monkeypatch):
    release = threading.Event()
    stall_first(monkeypatch, release, WINDOWS)
    started = time.monotonic()
    out = exit_os.find_proxy_by_os("windows")
    took = time.monotonic() - started
    release.set()
    assert out["found"] is True and out["tries"] == 1 and took < 5


def test_a_stalled_session_does_not_outlast_the_time_limit(exits, monkeypatch):
    release = threading.Event()
    stall_first(monkeypatch, release, ANDROID)
    monkeypatch.setattr(exit_os, "SEARCH_SECONDS", 0.5)
    started = time.monotonic()
    out = exit_os.find_proxy_by_os("windows", max_tries=3)
    took = time.monotonic() - started
    release.set()
    assert out["found"] is False and out["seen"] == {"linux_or_android": 2} and took < 5
