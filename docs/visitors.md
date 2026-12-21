# Visitors

This page explains how to let a guest in with a PIN or a QR code that works only for a time you choose. [Back to the README](../README.md).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/diagram-visitor-dark.svg">
    <img src="assets/diagram-visitor-light.svg" width="840" alt="Your script calls create_visitor. The integration checks that the Intercom accepts PIN or QR code, UniFi Access creates the visitor, your script gets the PIN or QR code, and the guest opens the Door with it. Home Assistant then gets an access event.">
  </picture>
</p>

## Before you start

A PIN or a QR code opens the Door only if the Intercom accepts it. You turn this on in the UniFi Access app, in the settings of the Intercom under access methods. The integration never turns an access method on or off.

The Intercom has two diagnostic sensors that show the setting: **PIN entry** and **QR code**. The QR code sensor is disabled at first. You can enable it on the device page.

## Create a visitor

The action `unifi_access_intercom.create_visitor` takes these fields:

| Field | Required | Content |
| --- | --- | --- |
| `door` | Yes | The device of the Door the guest may open |
| `first_name`, `last_name` | Yes | The name of the guest |
| `end` | Yes | When access ends |
| `start` | No | When access starts. Now, if you leave it out. |
| `pin` | No | Give the guest a PIN. On, if you leave it out. |
| `qr_code` | No | Give the guest a QR code. Off, if you leave it out. |

It returns:

| Value | Content |
| --- | --- |
| `visitor_id` | The id you need to cancel or delete the visitor |
| `pin` | The PIN, or nothing if you did not ask for one |
| `qr_code` | The QR code as a PNG image in base64, or nothing if you did not ask for one |

The console generates the PIN, so it has the PIN length of your site. The PIN and the QR code are returned only to the script or automation that called the action. The integration never writes them to its log.

An example that sends the PIN on is in [Automations](automations.md#send-a-pin-to-a-guest).

## When it is refused

The action checks first, and creates nothing if

- the Intercom does not accept the method you asked for
- you asked for neither a PIN nor a QR code
- the visit would end before it starts.

If a later step fails, the integration deletes the half-created visitor again.

## End a visit early

Both actions need the UniFi Access Intercom entry (`config_entry_id`) and the `visitor_id`:

- `unifi_access_intercom.cancel_visitor` takes the access away and keeps the visitor in the history of UniFi Access.
- `unifi_access_intercom.delete_visitor` deletes the visitor for good.

## What stays in UniFi Access

Users, groups, policies and schedules stay in the UniFi Access app. The reason is in [ADR 0002](adr/0002-management-scope.md).
