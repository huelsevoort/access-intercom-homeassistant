## Apple Home: our own HomeKit doorbell accessory, HomeKit Bridge only as a fallback

The integration exposes the **Intercom** to Apple Home through its **own HomeKit accessory**: a standalone (unbridged) video doorbell that we pair and run ourselves, not through HA's HomeKit Bridge. Goal: the doorbell feels as native as a first-party one. That means live video with sound, **two-way audio**, Ring notifications on HomePod, Apple TV and iPhone, and HKSV recordings that start on the **Ring**, with a prebuffer. It runs side by side with the user's HomeKit Bridge. The Intercom's camera and doorbell entities are then excluded from the Bridge, so the door is not shown twice.

HomeKit Bridge support stays as an **optional fallback**. It uses the `camera` and `event.doorbell` entities on one HA device (ADR 0003). When the user picks this path, the integration tells them what they lose compared with our own accessory:
- No two-way audio.
- HKSV recordings start on motion only. The Intercom has none, so we would need a synthetic motion trigger. No prebuffer.
- One HomeKit instance per Call target camera.
- Every optimisation we build into our own accessory is missing. Examples: recording on Ring, a snapshot cached at the Ring, portrait sizes for the 1200x1600 stream.

Why: HA's HomeKit Bridge (HAP-python) has no return-audio path and records HKSV only on motion with no prebuffer (#7, #18). Live tests on Protect 7.4.119 showed that the Intercom is a Protect camera with `hasSpeaker` and `hasMic`. Protect also accepts a talkback session for it (`POST /cameras/:id/talkback-session` returns RTP on port 8181, Opus, 48 kHz, 16 bit). So the Intercom side of two-way audio exists, and the only missing piece was the HomeKit side. A HomeKit accessory of our own closes that gap without Scrypted or Homebridge.

Consequences:
- Talkback needs a **UniFi OS / Protect API key** as a second, optional credential in the config flow, plus the Protect camera id of the Intercom. The Access token is rejected by Protect (401).
- We own the HomeKit side: pairing, the pairing code and QR in HA, video, audio, HKSV. We build on an existing HAP library, never on our own implementation of the protocol. Which library and runtime (inside the integration or as a companion add-on) is still open (see the map).
- Ring events keep coming from Access (ADR 0003). The Protect Integration API carries no Ring.

### Considered Options

- **HA HomeKit Bridge only**: no extra code, but no talkback, motion-only HKSV and no prebuffer.
- **Scrypted / Homebridge (homebridge-unifi-protect)**: talkback and HKSV work today, but this is a second system and a second HomeKit camera for the same door. The owner wants to stay independent of Scrypted.
- **Implementing HAP ourselves**: rejected. Pairing (SRP), the encrypted session, SRTP and the HomeKit Data Stream for HKSV are barely documented. Most of the cost would be in testing and in keeping up with iOS updates.
- **Adding talkback to HA's HomeKit Bridge upstream**: the biggest benefit for everyone, but the longest path, and out of our control.
