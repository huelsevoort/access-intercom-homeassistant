## Own API client library instead of py-unifi-access

_Status: proposed, awaiting the owner's decision on #13._

The integration talks to the UniFi Access developer API only through its own async, typed client library, published on PyPI as `unifi-access-intercom` from a separate repository, and pinned with `==` in the manifest. The integration's domain is `unifi_access_intercom`. We did not build on `py-unifi-access` (the library core `unifi_access` and `hass-unifi-access` use) because core installs it too: hassfest would only let us require a minimum version, so we would share whatever version core runs, and an upgrade we need could break core `unifi_access` running side by side. It also lacks most of what the **Access chain** needs (system log, webhooks, the Intercom directory, Intercom and Intercom Viewer device types), and its maintainer declined **Call target** resolution in the HACS integration.

### Considered Options

- **Contribute to `py-unifi-access`**: less code to own, but `>=` pinning, release pace tied to another maintainer, and a shared install with core.
- **Library inside this repository**: possible, but a separate repository keeps tagged releases and the public release CI that the quality scale asks for (`dependency-transparency`) independent of the integration's HACS releases.
