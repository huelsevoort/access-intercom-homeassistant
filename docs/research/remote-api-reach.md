# Can a cloud session reach the Access developer API without the LAN?

Research for issue #5. Researched 2026-12-13.

## Answer

**Partly, and not for the part that matters most.**

- A cloud session **can** reach Ubiquiti's cloud API at `api.ui.com`. Its documented
  Cloud Connector forwards REST calls to a console, but only into UniFi OS's own
  reverse proxy on the console (`http://127.0.0.1/proxy/[path]`), never to port 12445.
  Ubiquiti documents it for Network, Protect and InnerSpace only, **not Access**.
- Whether `…/proxy/access/integration/v1/developer/…` works through the Connector is
  **undocumented and untested**. Community code shows that route exists on the
  console's port 443, so it may work for REST calls. Proving it needs a Site Manager
  API key from the owner.
- The **WebSocket** at `/api/v1/developer/devices/notifications` **cannot** be captured
  through the Connector. The Connector is documented as request/response proxying
  with a 25-second limit per request.
- Creating an API token needs the Access UI. The owner can do that from anywhere via
  unifi.ui.com. A cloud session cannot, because it would have to sign in to the
  owner's UI account.
- A generic Access API PDF is **public** and downloadable from the cloud (see below).

So the controller tickets that capture events need a session that runs on the LAN.
The minimal setup is **Remote Control on a LAN machine** (see the last section).

## Findings

### 1. Site Manager API and Cloud Connector (official)

- Base URL `https://api.ui.com`, header `X-API-Key`. You create the key at
  unifi.ui.com. Sources: [developer.ui.com/llms.txt](https://developer.ui.com/llms.txt)
  and the [Site Manager OpenAPI spec](https://developer.ui.com/site-manager/v1.0.0/openapi.json)
  (`securitySchemes.site-manager-api-key`).
- Connector endpoint: `GET|POST|PUT|PATCH|DELETE /v1/connector/consoles/{id}/*path`.
  The spec's wording: "The request is proxied through `api.ui.com` cloud endpoint to
  the remote console at `http://127.0.0.1/proxy/[path]`." Source: the
  [Site Manager OpenAPI spec](https://developer.ui.com/site-manager/v1.0.0/openapi.json).
- Documented limits (same spec):
  - console firmware >= 5.0.3
  - a non-organization key reaches only the key owner's consoles
  - **100 requests/min per console**
  - **25 s timeout** per proxied request
  - **10 MB** response cap
- The documented targets are the Network, Protect and InnerSpace APIs. The examples
  use `network/integration/...` and `protect/integration/...`. Access is not listed,
  and developer.ui.com has no Access API at all (see the
  [sitemap](https://developer.ui.com/sitemap.xml) and
  [llms.txt](https://developer.ui.com/llms.txt)).
- The Network and Protect specs list two `servers` each:
  `https://api.ui.com/v1/connector/consoles/{consoleId}/proxy/{app}/integration`
  ("UniFi API Cloud Connector") and `https://{consoleIP}/proxy/{app}/integration`
  ("Local Console"). Sources: the
  [Network spec](https://developer.ui.com/network/v11.1.61/openapi.json) and the
  [Protect spec](https://developer.ui.com/protect/v7.4.118/openapi.json).
- From this cloud container, `https://api.ui.com/v1/hosts` and a connector path both
  answered `401 unauthorized` (JSON with a `traceId`). The network allows the host;
  only a key is missing. Tested 2026-12-13.
- Community report (not Ubiquiti): on 2026-11-05, for about 4 hours, the Connector
  refused every path outside `/proxy/{app}/integration/` with "the Connector reaches
  each application's public integration API (/proxy/{app}/integration/) only". The
  behaviour was then restored. See
  [swkstudios/unifi-fabric-mcp-server#44](https://github.com/swkstudios/unifi-fabric-mcp-server/issues/44).
  This suggests Ubiquiti intends to limit the Connector to `integration` paths.

### 2. The Access developer API is documented as LAN-only

The official Access API reference is linked from help.ui.com
([Getting Started with the Official UniFi API](https://help.ui.com/hc/en-us/articles/30076656117655-Getting-Started-with-the-Official-UniFi-API),
link "here") and served at
<https://assets.identity.ui.com/unifi-access/api_reference.pdf>. The copy fetched on
2026-12-13 was built 2026-03-23, and its change log goes up to v4.2.16. It says:

- §1.2: "hosted on a server within the local network and accessed via the LAN port … port number (12445) … HTTPS".
- §2.6: "The Open API Server is hosted on port 12445 … `https://console-ip:12445`. The server certificate is self-generated and untrusted."
- §2.7: header `Authorization: Bearer <token>`.
- §1.1: you create the token in the UniFi Portal (account.ui.com) → console →
  Access > Settings > General > Advanced > API Token. The version-specific API
  documentation is downloaded from the same place.
- §11.1: WebSocket `wss://…:12445/api/v1/developer/devices/notifications`, permission
  `view:device`, Access >= 1.20.11. A doorbell ring arrives as `access.remote_view`,
  and its status changes as `access.remote_view.change`.
- §11.2–11.7: **Webhooks**. Access pushes events over HTTPS to registered endpoints.
- §1.5: "The API is not available after upgrading to Identity Enterprise."

The [Required Ports Reference](https://help.ui.com/hc/en-us/articles/218506997-Required-Ports-Reference)
lists UniFi Access TCP 12445 as "Open API".

The Connector forwards only to `127.0.0.1/proxy/...`, which is the UniFi OS proxy on
port 443. Nothing official lets it reach port 12445.

### 3. Undocumented route on port 443: `/proxy/access/integration/v1/developer`

These sources are community code, not Ubiquiti. They show that current Access
firmware also serves the developer API through the UniFi OS proxy on port 443:

- [suburbazine/Unifi-Notification-Matrix `internal/source/access/access.go`](https://github.com/suburbazine/Unifi-Notification-Matrix/blob/HEAD/internal/source/access/access.go):
  - REST base `/proxy/access/integration/v1/developer`, sent with `X-API-KEY`.
  - WebSocket at `/proxy/access/integration/v1/developer/devices/notifications` on
    current firmware. Older firmware used `/proxy/access/api/v1/developer/devices/notifications`.
  - Direct mode uses port 12445 with `Authorization: Bearer`.
- [matthewhon/barnabasunifi `testConnections.ts`](https://github.com/matthewhon/barnabasunifi/blob/HEAD/functions/src/config/testConnections.ts):
  `GET {host}/proxy/access/integration/v1/developer/doors` with `X-API-KEY`, described
  as "an Access integration key".
- [makehaven/unifi_access_sync `UnifiSettingsForm.php`](https://github.com/makehaven/unifi_access_sync/blob/HEAD/src/Form/UnifiSettingsForm.php)
  **contradicts** this. It says the 443 route "only admits UniFi OS keys, which the
  Access API then rejects", and it uses port 12445 instead.

If that route works, the Connector URL would be
`https://api.ui.com/v1/connector/consoles/{id}/proxy/access/integration/v1/developer/doors`.
**Open problem:** the Connector takes the Site Manager key in `X-API-Key`, and the
443 Access route also wants its key in `X-API-KEY`. Whether the Connector passes a
second key through, or authorizes the upstream call itself, is undocumented. No
source shows anyone doing this successfully.

### 4. Remote access to the UI

[Enabling UniFi Remote Management](https://help.ui.com/hc/en-us/articles/115012240067-Enabling-UniFi-Remote-Management)
and [Understanding UniFi Cloud Architecture](https://help.ui.com/hc/en-us/articles/30319146145175-Understanding-UniFi-Cloud-Architecture)
say that Site Manager (unifi.ui.com) "brokers a direct connection between the
administrator and each site's control plane". The console needs only outbound TCP
443 and 8883.

So **the owner** can create the Access API token and download the console's own PDF
from any browser. Doing it needs their UI account login (with MFA). A cloud session
should not, and in practice cannot, do it.

## What this means for the controller tickets

| Need | From a cloud session? | How |
|---|---|---|
| Create API token | No (needs owner's UI login) | Owner via unifi.ui.com → Access > Settings > General > Advanced > API Token. Takes about 2 minutes, from any network. |
| API PDF | **Public generic copy: yes** | `curl -LO https://assets.identity.ui.com/unifi-access/api_reference.pdf`. The console's version-specific copy is downloaded by the owner from the same settings page and committed or uploaded. |
| REST calls to the developer API | Unproven | Possibly via the Connector plus `/proxy/access/integration/v1/developer`. Needs a Site Manager API key and one test. Undocumented, and the auth handling is unclear. |
| WebSocket `devices/notifications` | **No** | The Connector is REST only, with a 25 s timeout. Needs a session on the LAN. |
| Webhook events | Theoretically | Access could push to a public HTTPS receiver, but registering one needs API reach first, and exposing a receiver is more setup than Remote Control. Not recommended. |

### Recommended setup: a session that runs on the LAN

Use a machine on the owner's LAN that can reach `192.168.10.1:12445` (a Mac, PC or
always-on box), with Claude Code on it. Then do one of these:

1. Run the controller-ticket session **on that machine**. Either use the **Claude
   desktop app**, or run **`claude remote-control`** in a terminal in the repo folder.
   A `remote-control` session also shows up in the Claude Code app, so it can be
   driven from a phone.
2. In the desktop app, under Settings → Claude Code → Remote Control, share the repo
   folder. A cloud session can then ask to attach to that folder, and its commands
   and file tools run on the LAN machine. The owner approves each attach request, and
   one session can attach to only one computer.

Source: this environment's own documentation (`remote_control.setup` and the
`request_computer_folder` tool description).

Before starting, check reachability from that machine with
`curl -sk -o /dev/null -w '%{http_code}\n' https://192.168.10.1:12445/api/v1/developer/doors`.
A `401` without a token means the API is reachable. Then use `websocat` or `wscat`
for the WebSocket capture (PDF §11.1 uses `wscat --no-check`).

The token should reach the session as an environment variable or a file outside the
repo, never in the chat or a commit.

## Uncertainties

- The Connector with an Access `integration` path is untested. The cheapest test is
  for the owner to create a Site Manager API key and run `GET /v1/hosts` (to get the
  console id), then call the connector `…/proxy/access/integration/v1/developer/doors`
  with and without a second Access key. This answers REST only. The WebSocket answer
  stays "no" either way.
- The `/proxy/access/integration/...` route and its auth come from community code
  that disagrees with itself. The WebSocket path moved between firmware versions.
- The public PDF (March 2026, up to v4.2.16) may be older than the owner's Access
  version. The console's own download is authoritative.
- The 2026-11-05 Connector restriction was a community observation. Ubiquiti made no
  announcement.
- Some community.ui.com threads relevant here render only with JavaScript and could
  not be read.
