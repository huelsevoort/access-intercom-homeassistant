# Door

The lock, the access events, the lock rules and the two emergency modes. [Back to the README](../README.md)

A **Door** in Home Assistant is a door in UniFi Access that an Intercom releases. It gets its own device, linked to that Intercom.

## Unlock and door position

The **lock** shows whether the Door is locked, and the **door position** whether it is open. The console pushes both as they change. Without a door position sensor at the Door, UniFi Access may always report it as open.

*Unlock* opens the Door once, and the console locks it again. The system log of UniFi Access names "Home Assistant" as who unlocked it, or "HomeKit" if it was unlocked in Apple Home.

Because of that, *Lock* is refused with an explanation. To keep a Door locked, use a [lock rule](#lock-rules).

## Access events

Each Door has an **Access** event that fires for every attempt to get in. The event type says how:

| Event type | How somebody tried to get in |
| --- | --- |
| `viewer` | Opened from an Intercom Viewer |
| `app` | Opened from the UniFi Access app |
| `remote` | Opened in another remote way, for example through the API |
| `pin` | PIN |
| `nfc` | NFC card |
| `touch_pass` | Touch Pass on an iPhone or Apple Watch |
| `qr` | QR code |
| `face` | Face |
| `other` | Something the integration does not know yet |

| Attribute | Content |
| --- | --- |
| `result` | `granted`, `blocked` or `unknown` |
| `actor_type` | What kind of actor it was, such as `user`, `visitor` or `intercom` |
| `credential_provider` | The method as UniFi Access writes it |
| `capture_id` | The id of the picture taken |

The event never contains names of residents or visitors. UniFi Access logs a missed Ring as a blocked unlock, and the integration leaves those entries out.

Touch Pass and PIN are confirmed on a real console. For NFC card, QR code and face, the integration uses the names we expect UniFi Access to send. If one of them shows up as `other` for you, please [open an issue](https://github.com/huelsevoort/access-intercom-homeassistant/issues) with the value of `credential_provider`.

## Lock rules

The device page of each Door has a **Lock rule** to pick from:

| Option | What it does |
| --- | --- |
| Schedule | Returns to the schedule the Door has in UniFi Access |
| Keep unlocked | Keeps the Door unlocked until you choose something else |
| Keep locked | Keeps the Door locked until you choose something else |
| Lock now | Ends a temporary unlock and a running unlock schedule. The option then returns to *Schedule*. |
| Unlocked for a while | Appears while a timed unlock is active. You start one with the action below. |

### The action `set_lock_rule`

`unifi_access_intercom.set_lock_rule` sets the same rules from an automation or a script, and can also unlock the Door for a set time. Its target is the lock rule entity.

| `rule` | In the user interface | What it does |
| --- | --- | --- |
| `keep_unlock` | Keep unlocked | Keeps the Door unlocked |
| `keep_lock` | Keep locked | Keeps the Door locked |
| `custom` | Unlock for an interval | Keeps the Door unlocked for `interval` minutes (1 to 1440) |
| `reset` | Back to schedule | Ends a temporary rule |
| `lock_early` | End the schedule early | Ends a running unlock schedule |
| `lock_now` | Lock now | Ends both |

`interval` is required for `custom` and not allowed for the others.

### Changes in the UniFi Access app

If somebody changes a lock rule in the UniFi Access app, the console reports it and Home Assistant shows the new rule. The integration also reads all lock rules after a reconnect and once an hour.

## Evacuation and lockdown

The Intercom has two configuration switches for the whole site. **Evacuation** unlocks every Door in UniFi Access and **Lockdown** locks every Door, including those without an Intercom. If somebody changes a mode elsewhere, the switch follows. With several Intercoms, only one of them has the switches, see [Known limitations](troubleshooting.md#known-limitations).

[ADR 0002](adr/0002-management-scope.md) explains why the integration has these controls and no others.
