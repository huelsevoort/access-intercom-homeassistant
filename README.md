<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/hero-dark.webp">
    <img src="./docs/assets/hero-light.webp" width="840" alt="UniFi Access Intercom for Home Assistant">
  </picture>
</p>

<p align="center">
  Home Assistant integration for the UniFi Access Intercom G3, with a doorbell for every flat,<br>
  control of the door and a video doorbell for Apple Home. It runs in your own network.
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

The night picture for Apple Home is off at first, because it keeps about two cores of a Raspberry Pi 4 busy while someone is watching. [All measurements](docs/how-it-works.md#performance).

## Installation (HACS)

You create a token in UniFi Access, install the integration from the Marketplace in Home Assistant and paste the token. The camera and Apple Home are optional and can wait until later.

You need:

- a UniFi Access Intercom G3 that is set up in the UniFi Access app (Access 2.2 or newer)
- Home Assistant 2027.1 or newer, which is due in January 2027
- administrator rights in both
- a free GitHub account, which the Marketplace asks for

### 1. Create an API token

The token lets Home Assistant read and control UniFi Access, so keep it as safe as a password.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/step-1-token-dark.webp">
    <img src="./docs/assets/step-1-token-light.webp" width="840" alt="Settings, Security, Advanced, API Token in the UniFi Access app, with the seven permissions listed below">
  </picture>
</p>

1. In the UniFi Access app, open **Settings > Security > Advanced > API Token**.
2. Create a token with these permissions:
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

The button opens the right page. To get there by hand:

1. In Home Assistant, open **Settings > Marketplace** and select **Add from link**.
2. Paste `https://github.com/huelsevoort/access-intercom-homeassistant` and select **Add**. If your GitHub account is not connected yet, Home Assistant asks for it now.
3. Open **UniFi Access Intercom** in the list and select **Install**. Restart Home Assistant if it asks you to.

Older guides call the Marketplace HACS. It was a separate download until Home Assistant 2026.11.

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

The button starts the setup. You can also open **Settings > Devices & services** and pick **UniFi Access Intercom** under **Discovered**, where the address of your console is already filled in.

1. Paste the **API token** and select **Submit**. If the token is wrong or lacks a permission, the form tells you which.
2. The next page asks for the camera. Leave it empty for now and select **Submit** again.

Home Assistant now has a device for the Intercom, for every indoor screen, for the door and for every name in the Intercom's directory.

If your console was not found, enter its IP address as **Host**, for example `192.168.1.1`, and keep the port `12445`. [Setup](docs/setup.md#how-the-console-is-found) explains when that happens.

### Test the doorbell

Open the Intercom under **Settings > Devices & services > UniFi Access Intercom** and ring at the door. The time next to **Doorbell** changes within about a second. If it takes longer, or Home Assistant reports "Rings arrive late", the console cannot reach Home Assistant yet. [Rings arrive late](docs/troubleshooting.md#rings-arrive-late) shows what to check.

### Add the camera (optional)

1. In UniFi Protect, open the settings of the Intercom, turn on **RTSPS** for the **High** channel and copy the address.
2. In Home Assistant, open **Settings > Devices & services > UniFi Access Intercom** and select **Reconfigure** in the menu of the entry.
3. Paste the address into **RTSPS URL** and select **Submit**. Home Assistant opens the stream once to check it.

### Add to Apple Home (optional)

Once the camera works, select **Add HomeKit doorbell** on the page of the integration and scan the code with the Home app. Every name in the directory can get its own doorbell there. [HomeKit doorbell](docs/homekit.md) also covers recording and speaking to the visitor.

All fields and options are described in [Setup](docs/setup.md).

## How it works

### Connections

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/diagram-overview-dark.svg">
    <img src="./docs/assets/diagram-overview-light.svg" width="840" alt="Intercom, Intercom Viewer and Door belong to the UniFi console. The console and Home Assistant exchange live state, actions, Rings and, if you want, the camera stream. Home Assistant passes them on to your phone, a chime, a dashboard and Apple Home.">
  </picture>
</p>

Home Assistant talks to your UniFi console: to UniFi Access through the official developer API and, for the camera, to UniFi Protect. The console pushes changes as they happen. Only your voice (Talkback) takes a shorter way, from Home Assistant directly to the Intercom.

### When someone rings

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/diagram-ring-dark.svg">
    <img src="./docs/assets/diagram-ring-light.svg" width="840" alt="A visitor taps Flat 2. The console reports the Ring by webhook in under a second. If the webhook fails, the system log steps in, 2 to 9 seconds late. The doorbells of the Intercom and of Flat 2 fire. They start your automation and, if you want, ring in Apple Home.">
  </picture>
</p>

This documentation calls a name in the Intercom's directory, such as "Flat 2", a **Call target**, and a call to it a **Ring**. Every Ring triggers two doorbells in Home Assistant: the one of the Intercom and the one of the Call target. [Doorbell](docs/doorbell.md) lists what their events contain, and [How it works](docs/how-it-works.md) follows a Ring from the button to your automation.

## Supported devices

<p align="center">
  <img src="./docs/assets/intercom-turntable.webp" width="240" alt="The Intercom G3 turning from side to side: light bar, camera, display, keypad and bell button">
</p>

| Device | In Home Assistant |
| --- | --- |
| UniFi Access Intercom G3 (`UA-G3-Intercom`) | Doorbell, camera (optional), motion (optional), latest Door picture, evacuation and lockdown, connectivity, sensors for PIN entry and QR code |
| Intercom Viewer (`UA-Int-Viewer`) | Connectivity |
| Door that an Intercom releases | Lock, open or closed, access events, lock rule, connectivity |
| Call target | Doorbell, and a video doorbell in Apple Home (optional) |

For readers, hubs and doors without an Intercom, use the `unifi_access` integration that comes with Home Assistant. You can run both at the same time, also together with `hass-unifi-access` and `unifiprotect`. Tested with UniFi Access 4.3 on a UDM SE.

## Use cases

- Get a notification with a picture when someone rings, and open the Door from it.
- Flash the hall light only in the flat that was rung.
- Keep the front Door unlocked during a party and locked at night.
- Send a weekend guest a PIN that stops working on Sunday evening.
- Talk to a courier from your iPhone and let them in.
- Log whether the Door was opened with Touch Pass, a PIN or the app, without storing names.

## Examples

This automation sends the latest picture of the Door with a button that opens it. Open **Settings > Automations & scenes**, create an automation, choose **Edit in YAML** and paste:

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

Replace `event.flat_2`, `notify.mobile_app_phone`, `image.front_door_front_door_thumbnail` and `lock.front_door` with your own, which you find on the device pages.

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

[Automations](docs/automations.md) has more examples, among them missed Rings and locking at night.

## Data updates

The console pushes changes over an open connection. Once an hour the integration also reads the complete state, in case a message got lost. When the connection has been down for 10 seconds, the entities become unavailable until it is back. [How it works](docs/how-it-works.md#data-updates) describes the reconnect and the webhook that delivers Rings.

## Known limitations

- You can speak through the Intercom from Apple Home, but not from a Home Assistant dashboard.
- The HomeKit doorbell is new. Ringing, recording and Talkback still have to be tested at a real door.
- With several Intercoms on one console, only one of them gets the camera and the evacuation and lockdown switches.
- If the console is neither Home Assistant's router nor in one of its networks, you enter its address by hand.
- Users, groups, access policies and schedules are managed in the UniFi Access app.

[All limitations](docs/troubleshooting.md#known-limitations)

## Troubleshooting

| What you see | What to do |
| --- | --- |
| The console is not found | Enter its IP address as **Host** and keep the port `12445`. |
| Failed to connect | Check the IP address and port `12445`, and turn *Verify SSL certificate* off. |
| The API token lacks permissions | Edit the token in the UniFi Access app and add the permission that the form names. |
| Rings arrive late | The console cannot reach Home Assistant. [Check the internal URL and the firewall](docs/troubleshooting.md#rings-arrive-late). |
| The camera does not open | Copy the address again in UniFi Protect. It changes when RTSPS is turned off and on. |
| Everything is unavailable | The connection to the console is down. The integration reconnects without your help. If the token is no longer valid, Home Assistant asks for a new one. |
| The HomeKit doorbell looks offline or records nothing | [Check the connection and the recording switch](docs/troubleshooting.md#homekit-doorbell). |

[Troubleshooting](docs/troubleshooting.md) covers every message. If it does not help, [open an issue](https://github.com/huelsevoort/access-intercom-homeassistant/issues).

## Removal

1. Open **Settings > Devices & services > UniFi Access Intercom** and select **Delete** in the menu of the entry. This also removes the webhook from your console, and the HomeKit doorbells with their pairings.
2. Open the integration in the Marketplace and select **Uninstall** in the menu with the three dots. Restart Home Assistant if it asks you to.
3. Delete the API token in the UniFi Access app if nothing else uses it.

## Documentation

| Page | Contents |
| --- | --- |
| [Setup](docs/setup.md) | Token, installation, camera, options, later changes |
| [Doorbell](docs/doorbell.md) | Call targets, Rings and their events |
| [Door](docs/door.md) | Lock, access events, lock rules, evacuation and lockdown |
| [HomeKit doorbell](docs/homekit.md) | Pairing, live video, recording, Talkback, previews, night picture |
| [Visitors](docs/visitors.md) | PINs and QR codes for guests |
| [Automations](docs/automations.md) | Examples to copy |
| [How it works](docs/how-it-works.md) | Data updates, webhook, recovery, measurements, firmware |
| [Troubleshooting](docs/troubleshooting.md) | Messages, problems, known limitations |

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

Pull requests also run hassfest and the HACS validation. The integration follows the Home Assistant [quality scale](custom_components/unifi_access_intercom/quality_scale.yaml) up to Platinum and uses its own client library, [`unifi-access-intercom`](https://github.com/huelsevoort/unifi-access-intercom). Terms are defined in the [glossary](GLOSSARY.md), design decisions in [docs/adr](https://github.com/huelsevoort/access-intercom-homeassistant/tree/main/docs/adr).

## Licence and trademarks

The code is under the [MIT licence](LICENSE).

This is an independent project. It is not affiliated with, endorsed by or supported by Ubiquiti. UniFi and Ubiquiti are trademarks of Ubiquiti Inc. HomeKit and Apple Home are trademarks of Apple Inc. The pictures of the device are illustrations.
