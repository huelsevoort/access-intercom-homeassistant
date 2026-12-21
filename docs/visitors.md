# Visitors

Let a guest in with a PIN or a QR code that works for a time you choose. [Back to the README](../README.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/diagram-visitor-dark.svg">
    <img src="assets/diagram-visitor-light.svg" width="840" alt="Your script calls create_visitor. The integration checks that the Intercom accepts PIN or QR code, UniFi Access creates the visitor, your script gets the PIN or QR code, and the guest opens the Door with it. Home Assistant then gets an access event.">
  </picture>
</p>

## Before you start

The Intercom has to accept PINs or QR codes. You turn them on in the UniFi Access app, in the settings of the Intercom under access methods. The integration never changes this setting, but it shows it with two diagnostic sensors, **PIN entry** and **QR code**. The QR code sensor is disabled at first, and you can enable it on the device page.

## Create a visitor

The action `unifi_access_intercom.create_visitor` takes these fields:

| Field | Required | Content |
| --- | --- | --- |
| `door` | Yes | The device of the Door the guest may open |
| `first_name`, `last_name` | Yes | The name of the guest |
| `end` | Yes | When access ends |
| `start` | No | When access starts (default: now) |
| `pin` | No | Whether the guest gets a PIN (default: yes) |
| `qr_code` | No | Whether the guest gets a QR code (default: no) |

It returns:

| Value | Content |
| --- | --- |
| `visitor_id` | The id you need to cancel or delete the visitor |
| `pin` | The PIN, or nothing if you did not ask for one |
| `qr_code` | The QR code as a PNG image in base64, or nothing if you did not ask for one |

The console generates the PIN in the length your site uses. Only the script or automation that called the action receives the PIN and the QR code, and the integration never writes them to its log. [Automations](automations.md#send-a-pin-to-a-guest) shows how to send the PIN on.

## When it is refused

The action creates nothing if the Intercom does not accept the method you asked for, if you asked for neither a PIN nor a QR code, or if the visit would end before it starts. If a later step fails, the integration deletes the half-created visitor.

## End a visit early

`unifi_access_intercom.cancel_visitor` takes the access away and keeps the visitor in the history of UniFi Access. `unifi_access_intercom.delete_visitor` deletes the visitor for good. Both need the `visitor_id` and the UniFi Access Intercom entry (`config_entry_id`).

You manage users, groups, policies and schedules in the UniFi Access app ([ADR 0002](adr/0002-management-scope.md)).
