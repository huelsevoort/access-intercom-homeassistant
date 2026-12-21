# Doorbell

This page explains Call targets and Rings: who can be rung, which doorbell fires, and what the event tells you. [Back to the README](../README.md).

## Call targets

A **Call target** is an entry in the Intercom's directory that a visitor can ring, for example "Flat 2". It can ring Intercom Viewers, people in the UniFi Access app, or both.

Every Call target becomes a device of its own in Home Assistant, linked to the Intercom, even if nobody has rung it yet. If you like, it also becomes a video doorbell in Apple Home, see [HomeKit doorbell](homekit.md).

**Where the list comes from.** The Intercom sends its directory over the live connection. If it ever stops doing so, the integration uses the Call targets it finds in the system log of UniFi Access instead.

**Where the names come from.** The integration reads the last 30 days of the system log, without the order number of the directory. A Call target that was never rung is named after the Intercom Viewer it rings. The first Ring brings the real name.

**Deleting an entry.** When you delete an entry in UniFi Access, its device in Home Assistant goes away too.

## Rings

A **Ring** is one call from a visitor to a Call target.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/diagram-ring-dark.svg">
    <img src="assets/diagram-ring-light.svg" width="840" alt="A visitor taps Flat 2. The console reports the Ring by webhook in under a second. If the webhook fails, the system log steps in, 2 to 9 seconds late. The doorbells of the Intercom and of Flat 2 fire. They start your automation and, if you want, ring in Apple Home.">
  </picture>
</p>

Each Ring fires two doorbells:

- the doorbell of the **Intercom**, which fires for every Ring
- the doorbell of the **Call target**, which fires only for its own Rings

Both are `event` entities. The event type is `ring` first, and then:

| Event type | Meaning |
| --- | --- |
| `ring` | Somebody rings |
| `answered` | Somebody answered |
| `missed` | Nobody answered |

A Ring that ends in another way fires nothing more.

The event also carries this data:

| Attribute | Content |
| --- | --- |
| `request_id` | The id of this Ring. `ring` and its `answered` or `missed` share it. |
| `call_target_id` | The id of the Call target |
| `call_target_name` | The name of the Call target |
| `capture_path` | Where the console keeps the picture of this Ring. Empty if the Ring came from the system log. |

To react to a Ring in an automation, use the trigger **Doorbell rang** (`doorbell.rang`). See [Automations](automations.md).

## How fast a Ring arrives

Usually in under a second. The console sends every Ring to a webhook, an address in Home Assistant that the integration registers for this purpose. This is the only source that reports every Ring, including those that ring only Intercom Viewers.

The system log of UniFi Access is the backup. The integration reads it every 5 seconds as long as the webhook has never delivered, or while it does not work, and fires the same events from it. Such a Ring is 2 to 9 seconds late, its `capture_path` is empty, and a missed one shows up after about 60 seconds. A Ring that both report fires once.

Once the webhook has delivered, the integration reads the log only every 5 minutes and after a missed Ring, to notice if the webhook stops working. It then repairs the webhook by itself.

The details are in [How it works](how-it-works.md#rings).
