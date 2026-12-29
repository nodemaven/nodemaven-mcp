"""The MCP Registry entries: server.json for the package, server-llm.json for the hosted server."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(name: str) -> dict:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def test_both_entries_carry_the_package_version():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = re.search(r'^version = "([^"]+)"', pyproject, re.MULTILINE).group(1)
    package = _read("server.json")
    assert package["version"] == version  # bump all of them with every release
    assert [p["version"] for p in package["packages"]] == [version]
    assert _read("server-llm.json")["version"] == version


def test_the_hosted_entry_is_the_address_that_is_deployed():
    (remote,) = _read("server-llm.json")["remotes"]
    site = (ROOT / "deploy" / "nodemaven-mcp.caddy").read_text(encoding="utf-8")
    host = re.search(r"^(\S+) \{", site, re.MULTILINE).group(1)
    assert remote["url"] == f"https://{host}/mcp"


def test_the_hosted_entry_asks_for_the_key_as_a_secret():
    (remote,) = _read("server-llm.json")["remotes"]
    (header,) = remote["headers"]
    assert header["name"] == "Authorization"
    assert header["value"] == "Bearer {api_key}"
    key = header["variables"]["api_key"]
    assert key["isRequired"] is True and key["isSecret"] is True
