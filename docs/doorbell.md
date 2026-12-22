# Doorbell

Who can be rung, which doorbell fires, and what its event contains. [Back to the README](../README.md)

## Call targets

A **Call target** is an entry in the Intercom's directory that a visitor can ring, for example "Flat 2". It can ring Intercom Viewers, people in the UniFi Access app, or both.

Every Call target gets its own device in Home Assistant, linked to the Intercom, even if nobody has rung it yet. It can also become a video doorbell in Apple Home, see [HomeKit doorbell](homekit.md). When you delete the entry in UniFi Access, the device disappears from Home Assistant about 10 minutes later. If two Intercoms list the same Call target, it stays one device, and its doorbell rings for both.

The Intercom sends its directory over the live connection. If it stops doing so, the integration falls back to the Call targets it finds in the system log of UniFi Access. It then removes none of them by itself. You can delete a Call target on its device page once neither the directory nor the system log names it.

The names come from Rings and the last 30 days of the system log, without the order number of the directory, and the integration remembers them. A Call target that nobody has rung yet carries the name of the Intercom Viewer it rings, until its first Ring brings the real name. For the same reason, a new name in the directory arrives with the next Ring. The device takes it over unless you gave it a name of your own; entity ids stay.

## Rings

A **Ring** is one call from a visitor to a Call target.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/diagram-ring-dark.svg">
    <img src="assets/diagram-ring-light.svg" width="840" alt="A visitor taps Flat 2. The console reports the Ring by webhook in under a second. If the webhook fails, the system log steps in, 2 to 9 seconds late. The doorbells of the Intercom and of Flat 2 fire. They start your automation and, if you want, ring in Apple Home.">
  </picture>
</p>

It triggers two `event` entities: the doorbell of the **Intercom**, which fires for every Ring, and the doorbell of the **Call target**, which fires for its own Rings only.

Both fire `ring` first. When the call ends, they fire `answered` if somebody answered or `missed` if nobody did. A Ring that ends in another way fires nothing more.

| Attribute | Content |
| --- | --- |
| `request_id` | The id of this Ring. `ring` and its `answered` or `missed` share it. |
| `call_target_id` | The id of the Call target |
| `call_target_name` | The name of the Call target |
| `capture_path` | Where the console keeps the picture of this Ring. Empty if the Ring came from the system log. |

In an automation, use the trigger **Doorbell rang** (`doorbell.rang`). [Automations](automations.md) has examples.

## How fast a Ring arrives

A Ring usually arrives in under a second. The console sends it to a webhook, an address in Home Assistant that the integration registers for this purpose. No other source reports every Ring right away, including those that go only to Intercom Viewers.

If the webhook does not work, or has never delivered yet, the integration reads the system log of UniFi Access every 5 seconds and fires the same events from it. Such a Ring is 2 to 9 seconds late, its `capture_path` is empty, and a missed one shows up after about 60 seconds. A Ring that both report fires once.

A working webhook is checked against the system log every 5 minutes and after each missed Ring. [How it works](how-it-works.md#rings) describes how the integration repairs it.
