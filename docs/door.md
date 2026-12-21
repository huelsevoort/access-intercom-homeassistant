# Door

This page explains the lock, the access events, the lock rules and the two emergency modes. [Back to the README](../README.md).

A **Door** in Home Assistant is a door in UniFi Access that an Intercom releases. It gets a device of its own, linked to that Intercom.

## Unlock and door position

- The **lock** shows whether the Door is locked. *Unlock* opens it once, and the console locks it again by itself. In the system log of UniFi Access, "Home Assistant" appears as who unlocked it, or "HomeKit" if it was unlocked in Apple Home.
- The **door position** shows whether the Door is open or closed.

The console pushes both to Home Assistant as they change.

*Lock* is refused with an explanation. To keep a Door locked, use a [lock rule](#lock-rules).

## Access events

Each Door has an **Access** event that fires for every attempt to get in, as it happens. The event type says how:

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

The event also carries this data:

| Attribute | Content |
| --- | --- |
| `result` | `granted`, `blocked` or `unknown` |
| `actor_type` | What kind of actor it was, such as `user`, `visitor` or `intercom` |
| `credential_provider` | The method as UniFi Access writes it |
| `capture_id` | The id of the picture taken |
| `log_id` | The id of the entry in the system log |

It never contains names of residents or visitors. UniFi Access logs a missed Ring as a blocked unlock. Such an entry does not fire the event.

Touch Pass and PIN are confirmed on a real console. NFC card, QR code and face are recognised by the names we expect UniFi Access to use. If yours shows up as `other`, please [open an issue](https://github.com/huelsevoort/access-intercom-homeassistant/issues) with the value of `credential_provider`.

## Lock rules

Each Door has a **Lock rule** that you can pick on its device page:

| Option | What it does |
| --- | --- |
| Schedule | Back to the schedule the Door has in UniFi Access |
| Keep unlocked | The Door stays unlocked until you choose something else |
| Keep locked | The Door stays locked until you choose something else |
| Lock now | Ends a temporary unlock and a running unlock schedule |
| Unlocked for a while | Shown only while a timed unlock is active. You start one with the action below. |

After *Lock now* the option goes back to *Schedule*, because no temporary rule is left.

### The action `set_lock_rule`

`unifi_access_intercom.set_lock_rule` does the same from an automation or a script, and adds the timed unlock. Its target is the lock rule entity.

| `rule` | In the user interface | What it does |
| --- | --- | --- |
| `keep_unlock` | Keep unlocked | Holds the Door unlocked |
| `keep_lock` | Keep locked | Holds the Door locked |
| `custom` | Unlock for an interval | Holds the Door unlocked for `interval` minutes (1 to 1440) |
| `reset` | Back to schedule | Ends a temporary rule |
| `lock_early` | End the schedule early | Ends a running unlock schedule |
| `lock_now` | Lock now | Ends both |

`interval` is required for `custom` and not allowed for the others.

### Changes in the UniFi Access app

A lock rule that somebody changes in the UniFi Access app shows up in Home Assistant at once. The console reports the change, and the integration reads the new rule. It also reads all lock rules again after a reconnect and once an hour, in case a message got lost.

## Evacuation and lockdown

The Intercom has two configuration switches for the whole site:

- **Evacuation** unlocks every Door of the site.
- **Lockdown** locks every Door of the site.

They act on all Doors in UniFi Access, not only on those with an Intercom. If somebody changes a mode elsewhere, the switch follows at once. With several Intercoms, only one of them has the switches, see [Known limitations](troubleshooting.md#known-limitations).

Why these controls exist and others do not is explained in [ADR 0002](adr/0002-management-scope.md).
