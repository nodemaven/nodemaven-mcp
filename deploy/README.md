# Deploying mcp.nodemaven.com

The `deploy` workflow (Actions → deploy → Run workflow) installs a released version from
PyPI on one server, over SSH. systemd keeps it running on `127.0.0.1:8000`, and Caddy serves
it at `https://mcp.nodemaven.com` with a certificate it gets and renews itself.

## Setup, once

1. A server with Debian 12+ or Ubuntu 24.04+, with nothing else on ports 80 and 443. Open
   both to the internet (80 is used for the certificate) and keep 8000 closed. Outbound
   HTTPS has to be allowed.
2. An A record for `mcp.nodemaven.com` with the server's IP. Add it before the first deploy:
   the certificate depends on it.
3. A user on the server that logs in with an SSH key and has passwordless `sudo`.
4. A `production` environment in the repository settings, limited to the `main` branch, with
   these secrets:

   | Secret | Value |
   | --- | --- |
   | `DEPLOY_HOST` | The server's IP |
   | `DEPLOY_USER` | The user from step 3 |
   | `DEPLOY_SSH_KEY` | That user's private key |
   | `DEPLOY_KNOWN_HOSTS` | Output of `ssh-keyscan <server IP>`, checked against the server's own host key |

## Afterwards

- **Server list:** `ai-catalog.json` is served at
  `https://mcp.nodemaven.com/.well-known/ai-catalog.json`. It comes from this folder, not from
  PyPI, so a deploy of the version already running is enough to update it.
- **Roll back:** run the workflow with an older version, 0.2.6 or later (remote mode starts
  there). A version that fails its health check is rolled back by itself.
- **Logs:** `journalctl -u nodemaven-mcp` and `journalctl -u caddy`. Requests are not logged by
  Caddy, because the `Authorization` header holds the user's API key.
- **Restarts:** a deploy cuts off requests still running after 30 seconds.
