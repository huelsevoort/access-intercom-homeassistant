## Native HomeKit doorbell served by the integration, HomeKit Bridge optional

The integration runs its own HomeKit accessory server and exposes each doorbell as a standalone HomeKit video doorbell with live video, HomeKit Secure Video, Ring notifications and **Talkback**. HA's HomeKit Bridge (2026.12) covers video, HKSV and Rings but has no return-audio path, while Protect accepts a talkback session for the **Intercom** (Opus 48 kHz over RTP, verified 2026-12-21, #18); the owner wants the most native experience, without Scrypted or Homebridge. The HomeKit Bridge path stays supported as an option, documented with what it lacks (Talkback and the other improvements of the native server), and the Intercom's entities must be excluded from the Bridge when the native server is used, so the Door does not appear twice.

### Considered Options

- **HomeKit Bridge only**: least work, but no Talkback.
- **Add Talkback to HA's HomeKit Bridge upstream**: smallest change and benefits every camera, but depends on core review and timeline, and limits us to what the Bridge exposes.
- **Separate HAP-NodeJS service (add-on / container)**: protocol work done by the library, but a second runtime and install path outside the integration.
- **Scrypted / Homebridge**: rejected by the owner.

### Consequences

- Talkback needs a UniFi OS API key for the Protect Integration API in addition to the Access token: a second, optional credential in the config flow.
- The integration owns HAP pairing, mDNS, SRTP streaming and the HKSV data stream, and must be re-tested after iOS / tvOS updates.
- The Intercom has no motion or smart detection in Protect, so HKSV recordings are triggered by Rings (synthetic motion).
