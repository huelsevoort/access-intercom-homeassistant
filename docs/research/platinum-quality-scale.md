# What the Platinum quality scale demands of this integration

Research for issue #6. Question: what does the Home Assistant Integration Quality Scale (IQS) demand at Platinum, and at the Bronze, Silver and Gold tiers below it, of this integration specifically? For each rule: what it requires, whether it applies to a custom (HACS) integration, and the concrete consequence here.

Researched 2026-12-13.

## Sources

All claims trace back to these primary sources, read at the commits named:

- **[DEV]** Developer docs, `home-assistant/developers.home-assistant` @ `50b5188` (2026-10-16): `docs/core/integration-quality-scale/index.md`, `_includes/tiers.json` and every page under `rules/` (published at <https://developers.home-assistant.io/docs/core/integration-quality-scale/>, one page per rule at `.../rules/<rule-id>`). Also `docs/creating_integration_manifest.md`, `docs/creating_integration_file_structure.md` and `docs/api_lib_index.md`.
- **[CORE]** `home-assistant/core` @ `8c86e45` (2026-12-13):
  - `script/hassfest/quality_scale.py`: the rule list, the `quality_scale.yaml` schema and the tier check.
  - `script/hassfest/quality_scale_validation/*.py`: the 11 automated rule checks.
  - `script/hassfest/manifest.py` and `script/hassfest/requirements.py`: manifest and requirements checks for custom integrations.
  - `script/hassfest/docker/entrypoint.sh`: what the hassfest GitHub Action runs.
  - `homeassistant/loader.py` (`Integration.quality_scale`).
  - `homeassistant/helpers/aiohttp_client.py`.
  - `homeassistant/components/unifi_access/` and `unifiprotect/`: manifest and `quality_scale.yaml`.
  - `homeassistant/components/unifi_discovery/`.
  - `requirements.txt`, `requirements_all.txt`, `homeassistant/package_constraints.txt` and `.strict-typing`.
- **[HACS]** HACS docs, `hacs/documentation` @ `4f06a5b` (2026-10-17): `source/docs/publish/{start,integration,include,action}.md`.
- **[PYPI]** The `py-unifi-access==1.6.2` wheel and its metadata from PyPI. This is the library core `unifi_access` uses.

## Headline findings

1. **A custom integration cannot formally *be* Platinum.** Two places in core enforce this:
   - `Integration.quality_scale` in `loader.py` returns `"custom"` for every non-built-in integration, whatever its manifest says [CORE].
   - hassfest's quality-scale check starts with `if not integration.core: return`, so it never reads a custom integration's `quality_scale.yaml` [CORE]. The tier exists only as a self-assessment.

   The IQS index defines a separate special tier, "📦 Custom", and invites custom authors to align with the scale [DEV]. The manifest schema still accepts a `quality_scale` key for custom integrations. The one effect it has: a tier of Silver or higher without `codeowners` becomes a hassfest manifest error [CORE].

   **Consequence:** "Platinum" for this project means meeting all 54 rules and recording that in `custom_components/<domain>/quality_scale.yaml`, in core's format. Because hassfest skips the file, we must validate it in our own CI: run the schema and the 11 rule checks against our code, or a small test that does the same.

2. **The three Platinum rules define the client library.** Together with Bronze `dependency-transparency` they require:
   - all protocol code (REST and WebSocket) lives in a separate package on PyPI;
   - that package is OSI-licensed, built and published from a public CI pipeline, and each PyPI version matches a tagged release;
   - it is asyncio-native;
   - it accepts an injected `aiohttp.ClientSession` (or httpx client);
   - it ships `py.typed` (PEP 561).

   `docs/api_lib_index.md` adds that the library must publish a source distribution, must not rely on binary-only packages, must have an issue tracker, and must publish to PyPI automatically [DEV]. In core, the `strict-typing` check also fails if any requirement lacks `py.typed` and has no `types-*` stub package [CORE].
3. **Reusing `py-unifi-access` is Platinum-compatible, but it couples us to core.** The library is MIT-licensed, async, takes an externally owned `aiohttp.ClientSession`, ships `py.typed`, and already models doorbell/`remote_view` WebSocket events [PYPI]. Core `unifi_access` pins it as `py-unifi-access==1.6.2`, so it is in `requirements_all.txt` [CORE].

   hassfest's custom-requirements check errors when a custom integration pins (`==`) a package that Home Assistant ships. It wants a minimum bound (`>=`) instead, so the package "can follow along when Home Assistant updates it" [CORE]. If we use it, we have to accept whatever version core installs, in the same Python environment, side by side with core `unifi_access`. The alternative is our own library, under its own PyPI name.
4. **Discovery (Gold) is the hardest rule to justify as exempt.**
   - Core `unifi_access` and `unifiprotect` mark `discovery` exempt because `unifi_discovery` hands them discovered consoles [CORE].
   - `unifi_discovery` routes discoveries through a hard-coded `CONSUMER_MAPPING` to the core domains `unifi_access` and `unifiprotect`. A custom domain cannot join that mapping [CORE].
   - Our options:
     - our own `dhcp`/`ssdp`/`zeroconf` matchers in the manifest (custom integrations may declare them), for example the Ubiquiti MAC prefixes that `unifi_discovery` uses;
     - a step that consumes `unifi_discovery` results some other way, which is unverified;
     - a documented exemption.

   This needs a decision. The same applies to `discovery-update-info`.
5. **Tests are a hard gate, starting at Bronze.**
   - The config flow needs **100 %** coverage, including reauth, reconfigure and options flows, error recovery, an assertion on the unique ID, and a test that the duplicate entry is aborted (Bronze) [DEV].
   - All modules need **>95 %** coverage (Silver) [DEV].
   - Without hardware in CI, this needs recorded REST/WebSocket fixtures and Home Assistant's test harness for custom components. The usual choice is the PyPI package `pytest-homeassistant-custom-component`, a third-party package that extracts core's test plugins [PYPI].
6. **Strict typing for a custom integration means running mypy ourselves.** Core enforces the rule through the `.strict-typing` file and `mypy.ini` generation, neither of which applies outside core [CORE]. We need mypy in strict mode, mirroring core's settings, over `custom_components/<domain>` in CI.

   Also, once `strict-typing` is done, every `async_setup_entry`, `async_unload_entry`, diagnostics function, platform `async_setup_entry` and `async_get_options_flow` must annotate the entry with a custom alias that matches `^[A-Za-z][A-Za-z0-9]+ConfigEntry$`, for example `type UnifiAccessIntercomConfigEntry = ConfigEntry[RuntimeData]` [CORE `runtime_data.py`].

## How `quality_scale.yaml` works

The schema comes from `script/hassfest/quality_scale.py` [CORE]:

```yaml
rules:
  config-flow: done              # bare status: todo | done
  appropriate-polling:
    status: exempt               # exempt always needs a comment
    comment: Push via WebSocket, no polling.
  discovery:
    status: todo                 # todo/done may carry a comment
    comment: <what is missing>
```

- Every one of the 54 rule IDs must be present as a key (`probatio.Required(rule.name)` for every rule in `ALL_RULES`).
- A comment that references a pull request (`#123`, `PR 123`, `owner/repo#1`, a GitHub PR URL) is an error. The comment must say what is missing or why the rule is exempt.
- A bare `todo` on a rule that an automated check finds implemented produces a warning.
- For a tier declared in the manifest, every rule of that tier and of all lower tiers must be `done` or `exempt`.
- Automated checks run only for rules marked `done`:

  | Rule | What the check verifies |
  |---|---|
  | `config-flow` | manifest sets `config_flow` and `config_flow.py` exists |
  | `runtime-data` | `async_setup_entry` assigns `entry.runtime_data`; typed-entry check when strict-typing is done |
  | `test-before-setup` | the code raises `ConfigEntryNotReady`/`ConfigEntryAuthFailed`/`ConfigEntryError`, or awaits `async_config_entry_first_refresh`/`async_ensure_token_valid` |
  | `unique-config-entry` | `async_set_unique_id` together with `_abort_if_unique_id_configured`, or `_async_abort_entries_match` |
  | `config-entry-unloading` | `async_unload_entry` exists in `__init__.py` |
  | `reauthentication-flow` | `async_step_reauth` exists |
  | `devices` | `DeviceInfo`, `_attr_device_info` or `device_info` appears somewhere |
  | `diagnostics` | `diagnostics.py` defines a config-entry or device diagnostics function |
  | `discovery` | a manifest matcher, or an `async_step_<source>` discovery step |
  | `reconfiguration-flow` | `async_step_reconfigure` on the main flow, not a subentry flow |
  | `strict-typing` | domain listed in `.strict-typing`; requirements are PEP 561 typed |

Note: hassfest and the developer-docs examples now use `probatio` where `voluptuous` used to be (for example the `config-flow` example uses `probatio.Schema`). Check whether config-flow schemas in our minimum supported HA version should use `probatio` or `voluptuous`. This research did not establish when the switch happened.

## Rule-by-rule table

Columns:

- **Applies?** Whether the rule applies to this integration as a custom integration. "Yes" means it applies in full. "Self-check" means it applies, but nothing in hassfest or HACS enforces it for custom code, so our own CI or review has to. "Likely exempt" means the rule's own exemption clause probably fits.
- **Auto-check** means core hassfest has an automated validator for the rule, which runs only for core.

Terms (see `GLOSSARY.md`): **Intercom**, **Access chain**, **Intercom Viewer**, **Door**, **Call target**, **Ring**.

### 🥉 Bronze (20 rules)

| Rule | Requirement [DEV] | Applies? | Consequence for this integration |
|---|---|---|---|
| `action-setup` | Custom service actions are registered in `async_setup`, not `async_setup_entry`; input is validated inside the action, which raises `ServiceValidationError`. | Yes if we add custom actions, otherwise exempt | Any management action from stage 3 (for example a timed unlock with a duration, if not expressible via `lock`/`button`) goes in `services.yaml` and is registered in `async_setup`. It resolves the target config entry itself and raises a translated error when that entry is not loaded. |
| `appropriate-polling` | Polling integrations use a sensible interval. | Exempt (push) | `iot_class: local_push`; mark exempt: "Push via the UniFi Access WebSocket." Any fallback polling, for example a periodic full resync after reconnect, still needs a justified interval. |
| `brands` | Branding assets exist. | Yes | Ship `custom_components/<domain>/brand/icon.png` (and logo). Custom integrations may carry their own `brand/` directory [DEV]. HACS also requires at least `icon.png` [HACS]. |
| `common-modules` | Coordinator in `coordinator.py`, base entity in `entity.py`. | Self-check | Put the WebSocket/session owner in `coordinator.py` (push coordinator) and the shared device-info and availability logic in `entity.py`. |
| `config-flow-test-coverage` | 100 % coverage of config, reauth, reconfigure and options flows; error-recovery tests; assert the unique ID; test the duplicate abort. | Self-check | Fixture-driven flow tests for: cannot_connect, invalid_auth (bad API token), unknown → recovery → success; already_configured; reauth; reconfigure; options. Gate CI on 100 % for `config_flow.py`. |
| `config-flow` | UI setup; proper selectors; `data_description` for every field; connection settings in `ConfigEntry.data`, other settings in `ConfigEntry.options`. | Yes (Auto-check) | Host, port, API token and verify-SSL go in `data`. Choices such as which Call targets or Doors to expose go in `options`. Add `data_description` for each field in `translations/en.json` (custom integrations use `translations/en.json`, not `strings.json` [CORE `services.py`/`translations.py`]). |
| `dependency-transparency` | Dependencies: OSI-licensed source; on PyPI; built and published from public CI; PyPI version matches a tagged release. | Yes | The client library is a separate public repo with an OSI license, tag-triggered CI publishing to PyPI (trusted publishing), and an sdist. Vendored protocol code or a `git+https` requirement would fail this rule. |
| `docs-actions` | Docs describe every custom action and its parameters. | If actions exist | Document them in the integration docs (README or docs site linked from the manifest `documentation`). |
| `docs-conditions` | Each integration-provided condition gets its own documented page. | Exempt unless we add conditions | Probably exempt. Core `unifi_access` marks it exempt [CORE]. |
| `docs-triggers` | Each integration-provided trigger gets its own documented page. | Exempt unless we add triggers | Model Rings as `event` entities rather than custom triggers, and this stays exempt. A dedicated "Ring for Call target X" trigger would need its own doc page. |
| `docs-high-level-description` | Describes brand/product, with a link. | Yes | README/docs: what the UniFi Access Intercom G3 is, with a link to Ubiquiti. |
| `docs-installation-instructions` | Step-by-step install, including prerequisites. | Yes | HACS install steps, plus creating the UniFi Access API token (permission scopes) and the network/port prerequisites. |
| `docs-removal-instructions` | How to remove. | Yes | Remove the config entry, uninstall via HACS, and revoke the API token in UniFi Access. |
| `entity-event-setup` | Subscribe to library events in `async_added_to_hass`; unsubscribe in `async_will_remove_from_hass`. | Yes | Every entity that listens to WebSocket messages registers its callback in `async_added_to_hass` (or via `async_on_remove`). |
| `entity-unique-id` | Every entity has a unique ID. | Yes | Derive unique IDs from Access IDs (device ID, door ID, Call target ID) plus a key, namespaced so they cannot collide with `unifi_access` / `hass-unifi-access` (open question in #2). |
| `has-entity-name` | `_attr_has_entity_name = True`. | Yes | Set it in the base entity. |
| `runtime-data` | Store runtime objects in `entry.runtime_data`, typed. | Yes (Auto-check) | `type XConfigEntry = ConfigEntry[XRuntimeData]`; set in `async_setup_entry`. |
| `test-before-configure` | The config flow tests the connection and reports DNS, firewall, credential and unsupported-device errors. | Yes | The user/reauth/reconfigure steps call an authenticated API endpoint. They also check that an Intercom is present (an "unsupported" abort if the controller has no Intercom G3). |
| `test-before-setup` | Setup verifies it can work: `ConfigEntryNotReady` (temporary), `ConfigEntryAuthFailed` (bad token), `ConfigEntryError` (permanent). | Yes (Auto-check) | The first REST fetch plus WebSocket connect in `async_setup_entry` maps library exceptions to these three. |
| `unique-config-entry` | The same device/service cannot be added twice; discovery flows must be uniquely identifiable. | Yes (Auto-check) | Unique ID per UniFi Access controller (for example the console/controller ID or MAC), not the host. Ties into the coexistence/unique-ID question in #2. |

### 🥈 Silver (10 rules)

| Rule | Requirement [DEV] | Applies? | Consequence for this integration |
|---|---|---|---|
| `action-exceptions` | Actions raise exceptions on failure (`HomeAssistantError` / `ServiceValidationError`). | Yes (we have `lock`/`button`/actions) | An unlock that the API rejects or that times out raises a translated `HomeAssistantError`. It must not just log. |
| `config-entry-unloading` | Support unload. | Yes (Auto-check) | `async_unload_entry` closes the WebSocket and cancels the reconnect task. The injected session is shared and must not be closed. |
| `docs-configuration-parameters` | Document every options-flow option. | If an options flow exists | Document each option, or mark exempt if there is no options flow. |
| `docs-installation-parameters` | Document every setup field. | Yes | Host, port (12445?), API token, verify SSL: what each is and where to find it. |
| `entity-unavailable` | Unavailable when data can't be fetched; `unknown` for missing pieces. | Yes | WebSocket down or controller unreachable → all entities in the Access chain become unavailable. A Door whose position sensor isn't wired → `unknown`/not created. |
| `integration-owner` | A code owner exists. | Yes | `codeowners` in the manifest (HACS also requires it [HACS]; hassfest errors if Silver+ is declared without it [CORE]). |
| `log-when-unavailable` | Log once at `info` when unavailable and once when back. | Yes | The reconnect loop logs exactly one info line on disconnect and one on reconnect, with no per-retry warnings. |
| `parallel-updates` | Set `PARALLEL_UPDATES` explicitly per platform. | Yes | Set `PARALLEL_UPDATES = 0` on read-only push platforms. Use `1` (or a measured value) on platforms that send commands (`lock`, `button`), so unlocks are not flooded. |
| `reauthentication-flow` | Reauth via the UI. | Yes (Auto-check) | `async_step_reauth` / `reauth_confirm` asks for a new API token. Raising `ConfigEntryAuthFailed` (also on WebSocket 401) triggers it. |
| `test-coverage` | >95 % coverage of all integration modules. | Self-check | CI gate `--cov-fail-under=95` (or higher) over `custom_components/<domain>`, with recorded REST/WebSocket fixtures. |

### 🥇 Gold (21 rules)

| Rule | Requirement [DEV] | Applies? | Consequence for this integration |
|---|---|---|---|
| `devices` | Create devices with full device info. | Yes (Auto-check) | Devices for the Intercom, the Intercom Viewer(s) and the Door(s), with manufacturer, model, firmware, serial/MAC and `via_device` (open question in #2). |
| `diagnostics` | Diagnostics without secrets. | Yes (Auto-check) | `diagnostics.py` with config-entry diagnostics (and device diagnostics if useful). Pass the API token, host, and user/Call target PII through `async_redact_data`. |
| `discovery-update-info` | Use discovery info to update the host/IP of an already-configured device, only when it is certainly the same device. | Tied to discovery | If we implement DHCP discovery: match on the unique ID and update the host with `_abort_if_unique_id_configured(updates=...)`. |
| `discovery` | Discoverable via Bluetooth/DHCP/HomeKit/mDNS/MQTT/SSDP/USB/app. | **Decision needed** | See headline 4. Core gets this via `unifi_discovery`, which only routes to core domains [CORE]. Either declare our own manifest matchers or argue an exemption. |
| `docs-data-update` | Describe how data updates. | Yes | "Local push over the UniFi Access WebSocket; reconnect with backoff; no polling except …" |
| `docs-examples` | Automation examples or blueprints. | Yes | For example: Ring → notify a phone with a camera snapshot; Ring for Call target X → unlock Door after confirmation. |
| `docs-known-limitations` | Known limitations (not bugs). | Yes | Public API only (no port-8080 device API); which Intercom Viewer features are not exposed; firmware minimums. |
| `docs-supported-devices` | Supported/unsupported devices. | Yes | Intercom G3 (and the Viewer models tested); other Access readers out of scope. |
| `docs-supported-functions` | List entities and platforms. | Yes | A table of each entity per device. |
| `docs-troubleshooting` | Symptom → fix. | Yes | Token permissions, self-signed certificate / verify SSL, firewall to port 12445, WebSocket not connecting. |
| `docs-use-cases` | Use cases. | Yes | Short section. |
| `dynamic-devices` | New devices appear automatically after setup. | Yes (hub with a changeable Access chain) | When a Door or Intercom Viewer is added in UniFi Access (via a WebSocket device/config update or a resync), create its device and entities at runtime. |
| `entity-category` | Correct `EntityCategory`. | Yes | Firmware, signal and diagnostic values → `DIAGNOSTIC`; settings → `CONFIG`. |
| `entity-device-class` | Use device classes. | Yes | `binary_sensor` door → `BinarySensorDeviceClass.DOOR`; `event` Ring → `EventDeviceClass.DOORBELL`; `camera` n/a. |
| `entity-disabled-by-default` | Noisy or rarely used entities disabled by default. | Yes, or exempt with a reason | For example, disable diagnostic sensors and per-Call-target entities beyond the main Ring event by default. |
| `entity-translations` | Translated entity names via `translation_key`. | Yes | Every non-primary entity has a `translation_key` and a name in `translations/en.json`. |
| `exception-translations` | `HomeAssistantError` messages are translatable (`translation_domain`/`translation_key`). | Yes | All raised errors (setup, actions) use translation keys in the `exceptions` section. |
| `icon-translations` | Icons via `icons.json`, not `_attr_icon`. | Yes if custom icons are used | `icons.json` for entities whose device class doesn't supply an icon. |
| `reconfiguration-flow` | Reconfigure flow for changeable settings. | Yes (Auto-check) | `async_step_reconfigure` to change host/port/verify SSL (the token goes through reauth). Validate the unique ID so the user can't switch to a different controller. |
| `repair-issues` | Actionable repair issues/flows where the user can fix something. | Yes, or exempt with a reason | Candidates: API token lacks a required permission scope; controller firmware below the minimum; detected conflicting setup. Must be actionable, not informational. Core `unifi_access` marks it exempt [CORE]. |
| `stale-devices` | Remove devices that are gone; otherwise implement `async_remove_config_entry_device`. | Yes | On resync, remove Door/Viewer devices no longer present in the Access chain. Also implement `async_remove_config_entry_device` for manual cleanup. |

### 🏆 Platinum (3 rules)

| Rule | Requirement [DEV] | Applies? | Consequence for this integration |
|---|---|---|---|
| `async-dependency` | The dependency uses asyncio (no executor threads). Exempt only if there are no external dependencies or they do no I/O. | Yes | The client library is asyncio-native for REST and WebSocket. No `requests`, `websocket-client` or threads. The integration itself must never block the event loop (the tier definition says "fully asynchronous integration code base" [DEV]). |
| `inject-websession` | The dependency accepts an injected web session; HA supports `aiohttp` and `httpx`. Exempt only for non-HTTP protocols. | Yes | The library constructor takes an `aiohttp.ClientSession`. The integration passes `async_get_clientsession(hass, verify_ssl=...)` [CORE `aiohttp_client.py`], and the WebSocket uses the same session's `ws_connect`. This matches core `unifi_access` [CORE]. Do not list `aiohttp` in manifest `requirements`: it is a Home Assistant core requirement, and hassfest errors on that for custom integrations [CORE `requirements.py`]. |
| `strict-typing` | Fully typed; library PEP 561 (`py.typed`); in core, listed in `.strict-typing`; with `runtime-data`, a custom typed `XConfigEntry` used throughout. No exceptions. | Yes (self-check) | Library: `py.typed`, mypy `--strict` in its CI. Integration: mypy strict over `custom_components/<domain>` in our CI. The typed `ConfigEntry` alias goes in every entry-point signature (see headline 6). |

## Rules that drive the design most

1. **Client library.** `dependency-transparency` + `async-dependency` + `inject-websession` + `strict-typing` together mean a separate public, OSI-licensed, typed, asyncio library on PyPI, released from CI and accepting an `aiohttp.ClientSession`. The decision to make: reuse `py-unifi-access` (constrained `>=`, coupled to core `unifi_access`'s version) or write our own.
2. **Tests.** `config-flow-test-coverage` (100 %) and `test-coverage` (>95 %) require a fixture-based test harness from the first ticket, which feeds the test-strategy question in #2.
3. **Discovery.** `discovery` / `discovery-update-info` need either our own DHCP matchers or an exemption argued in `quality_scale.yaml`.
4. **Flows.** `reauthentication-flow`, `reconfiguration-flow`, `test-before-configure` and `unique-config-entry` fix the config-flow shape: `user`, `reauth_confirm`, `reconfigure`, and possibly `options`. The unique ID is per controller.
5. **Device lifecycle.** `devices`, `dynamic-devices` and `stale-devices` mean the Access chain is modelled as a set of devices that is reconciled on every resync.
6. **Translations.** `entity-translations`, `exception-translations` and `icon-translations` mean no hard-coded English strings in Python. Everything goes through `translations/en.json` and `icons.json`.

## HACS requirements relevant here [HACS]

- One integration per repo, under `custom_components/<domain>/`.
- `hacs.json` at the root with `name`; optionally the `homeassistant` minimum version.
- `manifest.json` must have `domain`, `documentation`, `issue_tracker`, `codeowners`, `name` and `version`. `version` is also required by hassfest for custom integrations [CORE].
- A `brand/` directory with at least `icon.png`.
- A public GitHub repo with a description, topics, a README, issues enabled, and an OSI license that GitHub can identify.
- For HACS **default** inclusion: the HACS Action and hassfest must pass, and there must be a full GitHub release. The domain must not collide with a core domain, and integrations that override core ones are not accepted. So `unifi_access` is unavailable as our domain.
- The hassfest Action runs `python3 -m script.hassfest --action validate --integration-path custom_components/<domain>` in core's Docker image [CORE `docker/entrypoint.sh`]. For custom integrations it validates the manifest, translations, services, icons and requirements, but skips the quality scale.

## Uncertainties

- **Whether a custom integration can feed off `unifi_discovery`.** Its mapping is a static dict of core domains [CORE]. Other hooks (dispatcher, discovery flow sources) were not investigated.
- **Whether `py-unifi-access` covers the Intercom-specific API** (Call targets, Intercom Viewer, Ring per Call target). Only its public surface was skimmed: it has doorbell/`remote_view` events and doors, users, devices and settings [PYPI]. Whether the owner wants to depend on, or contribute to, a library also owned by core's `unifi_access` code owners is a decision, not a research finding.
- **Coverage thresholds for custom integrations.** No tool enforces them. The numbers (100 % config flow, >95 % overall) come from the rule pages; how core measures them (per-module or overall, branch or line) was not verified.
- **`probatio` vs `voluptuous`** for config-flow schemas across the HA versions we support (see the note above).
- **The rule set changes over time.** The index says tiers are re-evaluated when rules change [DEV]. `docs-triggers` and `docs-conditions` are recent Bronze additions. Re-check `tiers.json` before claiming conformance.
