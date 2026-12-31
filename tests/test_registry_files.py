"""The MCP Registry entries: server.json for the package, server-llm.json for the hosted server."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(name: str) -> dict:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def _hosted_card() -> dict:
    (card,) = [e["data"] for e in _read("deploy/ai-catalog.json")["entries"] if "data" in e]
    return card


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


def test_the_catalog_describes_the_hosted_server_as_the_registry_does():
    entry = _read("server-llm.json")
    card = _hosted_card()
    assert {k: v for k, v in card.items() if k != "$schema"} == {
        k: v for k, v in entry.items() if k != "$schema"}


def test_catalog_entries_are_unique_and_have_one_source():
    entries = _read("deploy/ai-catalog.json")["entries"]
    assert len({e["identifier"] for e in entries}) == len(entries)
    for entry in entries:
        assert entry["type"].startswith("application/mcp-server")
        assert ("url" in entry) != ("data" in entry)
    assert {e["identifier"]: e["url"] for e in entries if "url" in e} == {
        f"urn:air:nodemaven.com:{name}:mcp":
            f"https://raw.githubusercontent.com/nodemaven/{name}/main/server.json"
        for name in ("nodemaven-mcp", "serpmaven", "stealthmaven")}


def test_the_catalog_is_served_and_installed():
    site = (ROOT / "deploy" / "nodemaven-mcp.caddy").read_text(encoding="utf-8")
    script = (ROOT / "deploy" / "deploy.sh").read_text(encoding="utf-8")
    assert "handle /.well-known/ai-catalog.json {" in site
    folder = re.search(r"root \* (\S+)", site).group(1)
    assert f"{folder}/ai-catalog.json" in script


def test_a_deploy_writes_its_own_version_into_the_catalog():
    script = (ROOT / "deploy" / "deploy.sh").read_text(encoding="utf-8")
    assert '\\"version\\": \\"$version\\"' in script
    # deploy.sh replaces every "version" in the file, so there has to be only the card's.
    text = (ROOT / "deploy" / "ai-catalog.json").read_text(encoding="utf-8")
    assert text.count('"version":') == 1
