<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/hero-dark.webp">
    <img src="./docs/assets/hero-light.webp" width="840" alt="UniFi Access Intercom for Home Assistant">
  </picture>
</p>

<p align="center">
  This integration brings your UniFi Access Intercom G3 into Home Assistant:<br>
  see who rings, open the door and let guests in, all within your own network.
</p>

<p align="center">
  <a href="https://github.com/huelsevoort/access-intercom-homeassistant/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/huelsevoort/access-intercom-homeassistant/ci.yml?branch=main&style=flat&label=CI" alt="CI status"></a>
  <a href="docs/setup.md#install-the-integration"><img src="https://img.shields.io/badge/HACS-custom_repository-006FFF?style=flat" alt="HACS custom repository"></a>
  <a href="docs/setup.md#what-you-need"><img src="https://img.shields.io/badge/Home_Assistant-2027.1_or_newer-006FFF?style=flat" alt="Home Assistant 2027.1 or newer"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-MIT-006FFF?style=flat" alt="MIT licence"></a>
</p>

<!-- ha-marketplace:exclude-start -->
<p align="center">
  <a href="#installation-hacs"><b>Quick start</b></a> ·
  <a href="#what-you-get"><b>What you get</b></a> ·
  <a href="#examples"><b>Examples</b></a> ·
  <a href="#troubleshooting"><b>Help</b></a>
</p>
<!-- ha-marketplace:exclude-end -->

## What you get

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/feature-ring-dark.webp">
    <img src="./docs/assets/feature-ring-light.webp" width="270" alt="A doorbell per flat. Only the flat that was rung chimes.">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/feature-door-dark.webp">
    <img src="./docs/assets/feature-door-light.webp" width="270" alt="Your door, live. Unlock it and see whether it is open.">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/feature-camera-dark.webp">
    <img src="./docs/assets/feature-camera-light.webp" width="270" alt="Live camera. See the entrance and send pictures to your phone.">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/feature-homekit-dark.webp">
    <img src="./docs/assets/feature-homekit-light.webp" width="270" alt="Apple Home. A real video doorbell with recording and talkback.">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/feature-visitors-dark.webp">
    <img src="./docs/assets/feature-visitors-light.webp" width="270" alt="PINs for guests. A PIN or QR code for just the right time.">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/feature-modes-dark.webp">
    <img src="./docs/assets/feature-modes-light.webp" width="270" alt="Lock rules. Keep open, keep locked, evacuation, lockdown.">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/feature-setup-dark.webp">
    <img src="./docs/assets/feature-setup-light.webp" width="270" alt="Set up in minutes. Your console is found by itself. Add one token, done.">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/feature-performance-dark.webp">
    <img src="./docs/assets/feature-performance-light.webp" width="270" alt="Light and fast. Rings in under a second, hardly any load.">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/feature-local-dark.webp">
    <img src="./docs/assets/feature-local-light.webp" width="270" alt="All local. No cloud between console and Home Assistant.">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/performance-dark.webp">
    <img src="./docs/assets/performance-light.webp" width="810" alt="Rings by webhook arrive in under a second on a real console. The video buffer takes 0.3 percent of one CPU core, without FFmpeg (before: 0.8 percent). A snapshot reads 155 KB of video (before: 8.3 MB). The camera video is passed through, not re-encoded. Measured with a 6.8 Mbps test stream in a cloud container, not on a Raspberry Pi.">
  </picture>
</p>

The optional night picture for Apple Home is the one exception: it needs real computing power. [All numbers](docs/how-it-works.md#performance).

## Installation (HACS)

Three steps, a few minutes: create a token, install the integration, connect. Home Assistant finds your console by itself.

**What you need**

- A UniFi Access Intercom G3 that already works in the UniFi Access app (Access 2.2 or newer).
- Home Assistant 2027.1 or newer, the release of January 2027. If yours is older, update it first.
- Administrator rights in both, and a free GitHub account (Home Assistant asks for it in step 2).

### 1. Create an API token

An API token is a password that lets Home Assistant talk to UniFi Access. It is the only thing you have to enter later.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/step-1-token-dark.webp">
    <img src="./docs/assets/step-1-token-light.webp" width="840" alt="Settings, Security, Advanced, API Token in the UniFi Access app, with the seven permissions listed below">
  </picture>
</p>

1. In the UniFi Access app, open **Settings > Security > Advanced > API Token**.
2. Create a token with these seven permissions:
   - **Edit**: Visitors, Locations, Device, Webhooks
   - **View**: Users and groups, System log, Credentials
3. Select **Create** and copy the token.

### 2. Install the integration

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/step-2-install-dark.webp">
    <img src="./docs/assets/step-2-install-light.webp" width="840" alt="The Marketplace in Home Assistant: Add from link, the address of this repository, Add, and then Install next to UniFi Access Intercom">
  </picture>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/marketplace_repository/?owner=huelsevoort&repository=access-intercom-homeassistant&category=integration"><img src="https://img.shields.io/badge/Open_in_your_Home_Assistant-006FFF?style=flat" height="30" alt="Open in your Home Assistant"></a>
</p>

The button takes you to the right page. If you prefer to go there yourself:

1. In Home Assistant, open **Settings > Marketplace** and select **Add from link**.
2. Paste `https://github.com/huelsevoort/access-intercom-homeassistant`.
3. Select **Add**. Home Assistant may ask you to connect your GitHub account first.
4. Open **UniFi Access Intercom** in the list and select **Install**. Restart Home Assistant if it asks you to.

The Marketplace used to be a separate download called HACS. It is now part of Home Assistant.

### 3. Connect

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/step-3-connect-dark.webp">
    <img src="./docs/assets/step-3-connect-light.webp" width="840" alt="Home Assistant has found the console, a Dream Machine at 192.168.1.1. You paste the API token and select Submit. The camera on the next page is optional.">
  </picture>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/config_flow_start/?domain=unifi_access_intercom"><img src="https://img.shields.io/badge/Start_the_setup-006FFF?style=flat" height="30" alt="Start the setup in your Home Assistant"></a>
</p>

Select the button, or open **Settings > Devices & services** and pick **UniFi Access Intercom** under **Discovered**. Your console is already filled in.

1. Paste the **API token** from step 1.
2. Select **Submit**. If something is wrong, the form tells you what.
3. The next page asks for the camera. Leave it empty for now and select **Submit** again.

Done. Home Assistant now shows a device for the Intercom, for each indoor screen, for the door and for each name on the Intercom.

If your console was not found, type its IP address into **Host**, for example `192.168.1.1`, and leave the port at `12445`. [When this happens](docs/setup.md#how-the-console-is-found).

### Check that it works

Open **Settings > Devices & services > UniFi Access Intercom** and select the Intercom. Now go to the door and ring. The time next to **Doorbell** should change within about a second.

If it takes several seconds, or Home Assistant shows the notice "Rings arrive late", your console cannot reach Home Assistant yet. [Here is how to fix that](docs/troubleshooting.md#rings-arrive-late).

### Add the camera (optional)

1. In UniFi Protect, open the settings of the Intercom, turn on **RTSPS** for the **High** channel and copy the address. RTSPS is an encrypted video stream.
2. In Home Assistant, open **Settings > Devices & services > UniFi Access Intercom**, then the menu of the entry, then **Reconfigure**.
3. Paste the address into **RTSPS URL** and select **Submit**. Home Assistant opens the stream once to check it.

### Add to Apple Home (optional)

Each name on the Intercom can become its own video doorbell in the Home app, without a bridge or extra software. Add the camera first, then select **Add HomeKit doorbell** on the page of the integration and scan the code that Home Assistant shows. [HomeKit doorbell](docs/homekit.md) has every step, including recording and Talkback.

Every setting is explained in [Setup](docs/setup.md).

## How it works

### The connections

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/diagram-overview-dark.svg">
    <img src="./docs/assets/diagram-overview-light.svg" width="840" alt="Intercom, Intercom Viewer and Door belong to the UniFi console. The console and Home Assistant exchange live state, actions, Rings and, if you want, the camera stream. Home Assistant passes them on to your phone, a chime, a dashboard and Apple Home.">
  </picture>
</p>

The Intercom, its Intercom Viewers (the indoor screens) and the Door belong to your UniFi console. Home Assistant talks to the console: through the official UniFi Access developer API and, for the camera, UniFi Protect. The console announces changes by itself. Only Talkback goes straight to the Intercom.

### When someone rings

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/diagram-ring-dark.svg">
    <img src="./docs/assets/diagram-ring-light.svg" width="840" alt="A visitor taps Flat 2. The console reports the Ring by webhook in under a second. If the webhook fails, the system log steps in, 2 to 9 seconds late. The doorbells of the Intercom and of Flat 2 fire. They start your automation and, if you want, ring in Apple Home.">
  </picture>
</p>

A **Call target** is an entry in the Intercom's directory that a visitor can ring, such as "Flat 2". A **Ring** is one call to it. Each Ring fires two doorbells: the one of the Intercom, and the one of the Call target. More in [Doorbell](docs/doorbell.md) and [How it works](docs/how-it-works.md).

## Supported devices

<p align="center">
  <img src="./docs/assets/intercom-turntable.webp" width="300" alt="The Intercom G3 turning from side to side: light bar, camera, display, keypad and bell button">
</p>

| Device | In Home Assistant |
| --- | --- |
| UniFi Access Intercom G3 (`UA-G3-Intercom`) | Doorbell, camera (optional), motion (optional), latest Door picture, evacuation and lockdown, connectivity, sensors for PIN entry and QR code |
| Intercom Viewer (`UA-Int-Viewer`) | Connectivity |
| Door that an Intercom releases | Lock, open or closed, access events, lock rule, connectivity |
| Call target | Doorbell, and a video doorbell in Apple Home (optional) |

Doors without an Intercom, readers, hubs and other Access devices are left to the `unifi_access` integration that comes with Home Assistant. Both run side by side, and so do `hass-unifi-access` and `unifiprotect`. Tested with UniFi Access 4.3 on a UDM SE.

## Use cases

- Get a notification with a picture when someone rings, and open the Door from it.
- Ring a chime or flash the lights only in the flat that was rung.
- Keep the front Door unlocked during a party or opening hours, and lock it at night.
- Send a guest a PIN that works for the weekend.
- See the visitor in Apple Home, talk to them and open the Door.
- Log how the Door was opened (Touch Pass, PIN, Intercom Viewer, app) without storing names.

## Examples

A notification with the latest picture of the Door and a button that opens it. In Home Assistant, open **Settings > Automations & scenes**, create an automation, choose **Edit in YAML** and paste:

```yaml
alias: Someone rings at flat 2
mode: restart
triggers:
  - trigger: doorbell.rang
    target:
      entity_id: event.flat_2
actions:
  - action: notify.mobile_app_phone
    data:
      message: Someone is at the door
      data:
        image: /api/image_proxy/image.front_door_front_door_thumbnail
        actions:
          - action: UNLOCK_FRONT_DOOR
            title: Open
  - wait_for_trigger:
      - trigger: event
        event_type: mobile_app_notification_action
        event_data:
          action: UNLOCK_FRONT_DOOR
    timeout: "00:02:00"
    continue_on_timeout: false
  - action: lock.unlock
    target:
      entity_id: lock.front_door
```

Replace the four names `event.flat_2`, `notify.mobile_app_phone`, `image.front_door_front_door_thumbnail` and `lock.front_door` with your own. You find them on the device pages.

<details>
<summary><b>Keep the Door unlocked for 30 minutes</b></summary>

<br>

```yaml
action: unifi_access_intercom.set_lock_rule
target:
  entity_id: select.front_door_lock_rule
data:
  rule: custom
  interval: 30
```

</details>

<details>
<summary><b>Create a PIN for a guest and send it to your phone</b></summary>

<br>

```yaml
sequence:
  - action: unifi_access_intercom.create_visitor
    data:
      door: "{{ device_id('lock.front_door') }}"
      first_name: Alex
      last_name: Guest
      end: "{{ (now() + timedelta(days=2)).isoformat() }}"
    response_variable: visitor
  - action: notify.mobile_app_phone
    data:
      message: "PIN for the front door: {{ visitor.pin }}"
```

</details>

More in [Automations](docs/automations.md).

## Data updates

The console pushes changes to Home Assistant over one open connection. Once an hour the integration reads everything again, in case a message got lost. If the connection is gone for more than 10 seconds, the entities become unavailable until it is back. The integration reconnects by itself, checks its webhook and repairs it. [The details](docs/how-it-works.md#data-updates).

## Known limitations

- You can speak through the Intercom only from Apple Home, with a HomeKit doorbell, not from a Home Assistant dashboard.
- The HomeKit doorbell is new. Automated tests cover it, but the test at a real door is still pending.
- With several Intercoms on one console, only one of them gets the camera and the evacuation and lockdown switches.
- A console that is neither Home Assistant's router nor in its network is not found by itself. You enter its address by hand.
- Users, groups, access policies and schedules stay in the UniFi Access app.

[The full list](docs/troubleshooting.md#known-limitations).

## Troubleshooting

| What you see | What to do |
| --- | --- |
| The console is not found | Type its IP address into **Host** and leave the port at `12445`. |
| Cannot connect | Check the IP address and port `12445`, and turn *Verify SSL certificate* off. |
| A permission is missing | Edit the token in the UniFi Access app and add the permission the form names. |
| Rings arrive late | Your console must be able to reach Home Assistant. [Check its address](docs/troubleshooting.md#rings-arrive-late). |
| The camera does not open | Copy the address again in UniFi Protect. It changes when RTSPS is turned off and on. |
| Everything is unavailable | The connection to the console is down. If the console keeps refusing the token, Home Assistant asks for a new one. |
| The HomeKit doorbell looks offline or records nothing | [Check the connection and the recording switch](docs/troubleshooting.md#homekit-doorbell). |

Still stuck? Read [Troubleshooting](docs/troubleshooting.md) or [open an issue](https://github.com/huelsevoort/access-intercom-homeassistant/issues).

## Removal

1. Open **Settings > Devices & services > UniFi Access Intercom**, then the menu of the entry, and select **Delete**. This also removes the webhook from your console and the HomeKit doorbells with their pairings.
2. Open the integration in the Marketplace, then the three dots, and select **Uninstall**. Restart Home Assistant if it asks you to.
3. If you like, delete the API token in the UniFi Access app.

## Documentation

| Page | What it covers |
| --- | --- |
| [Setup](docs/setup.md) | Token, installation, how the console is found, camera, options, later changes |
| [Doorbell](docs/doorbell.md) | Call targets, Rings and what their events contain |
| [Door](docs/door.md) | Lock, access events, lock rules, evacuation and lockdown |
| [HomeKit doorbell](docs/homekit.md) | Apple Home: pairing, live video, recording, Talkback, previews, night picture |
| [Visitors](docs/visitors.md) | PINs and QR codes for guests |
| [Automations](docs/automations.md) | More examples to copy |
| [How it works](docs/how-it-works.md) | Data updates, webhook, self-repair, performance and firmware |
| [Troubleshooting](docs/troubleshooting.md) | Problems, messages and known limitations |

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

Every pull request also runs hassfest and the HACS validation. The integration follows the Home Assistant [quality scale](custom_components/unifi_access_intercom/quality_scale.yaml) up to Platinum and uses its own client library, [`unifi-access-intercom`](https://github.com/huelsevoort/unifi-access-intercom). The words we use are in the [glossary](GLOSSARY.md), and the decisions behind the code are in [docs/adr](https://github.com/huelsevoort/access-intercom-homeassistant/tree/main/docs/adr).

## Licence and trademarks

The code is under the [MIT licence](LICENSE).

This is an independent project. It is not affiliated with, endorsed by or supported by Ubiquiti. UniFi and Ubiquiti are trademarks of Ubiquiti Inc. HomeKit and Apple Home are trademarks of Apple Inc. All other trademarks belong to their owners. The pictures on this page show an illustration of the device.
