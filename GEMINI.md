# NodeMaven proxies

This extension connects you to the user's NodeMaven account: residential, mobile and ISP
proxies for scraping and automation.

## Setup

- The server runs with uvx, so [uv](https://docs.astral.sh/uv/) has to be installed:
  `curl -LsSf https://astral.sh/uv/install.sh | sh` on macOS and Linux,
  `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"` on
  Windows, then a new terminal.
- The dashboard API key (Profile, not the proxy password) is asked for when the extension is
  installed and kept as a secret; `gemini extensions config nodemaven` changes it. If tools
  answer that the key is missing, ask the user to set it there and restart the session.
- No account yet: the code MCPNM gives 2 GB of free traffic, once per account.

## Tools

- `proxy_url`: a proxy URL for a country, region, city or ISP, with a sticky session when the
  user needs the same IP across requests. Passwords are masked unless the user enabled them.
- `check_proxy`: whether the proxy connects, with the exit IP and the time it took.
- `test_proxy_on_site`: whether a target site answers through the proxy: status, final URL,
  size, time, and a block reason when the page looks like a block or a challenge.
- `check_proxy_os`: which operating system a site sees behind the exit IP, estimated from the
  TCP connection. `find_proxy_by_os`: a sticky session that looks like Windows or
  Linux/Android; it can end without a match.
- `list_locations`: countries, regions, cities and ISPs available for targeting.
- `account_status`, `traffic_stats`, `top_domains`: traffic left and usage.
- Sub-users and whitelisted IPs: listing is always allowed; creating, changing and deleting
  them needs `NODEMAVEN_MCP_ALLOW_WRITE=1`. Confirm with the user before any of these.
- `list_isp_proxies`, `isp_proxy_urls`, `check_isp_proxy`, `test_isp_proxy_on_site`,
  `isp_availability`: ISP proxies, static IPs bought in orders. Each IP has its own
  username and password; the order decides HTTP or SOCKS5. `isp_proxy_urls` masks passwords
  unless the user enabled them, the same as `proxy_url`.
- `ask_llm`, `llm_results`, `llm_balance`: ask ChatGPT or Gemini a question from a chosen
  location through the NodeMaven LLM API. Each question to each platform spends one credit;
  check `llm_balance` first.
- `browser_open`, `browser_goto`, `browser_read`, `browser_screenshot`, `browser_task`,
  `browser_task_result`, `browser_close`: a remote Chrome on NodeMaven's Scraping Browser.
  `browser_goto` does not confirm the page loaded; read it with `browser_read`. When
  `browser_task` reports a run still going, poll it with `browser_task_result`. They need the user's
  Scraping Browser token; if a tool says it is missing or expired, ask the user for it.
  Sessions use proxy traffic, so close each one when done.

Prefer `proxy_url` with a sticky session for scraping one site, and check the proxy with
`check_proxy` before a long run.
