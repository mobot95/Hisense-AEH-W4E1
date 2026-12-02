# Changelog

Notable changes are grouped here using the Keep a Changelog structure. The
project follows semantic versioning for published releases.

## [Unreleased]

### Added

- Offer Quiet as a climate preset.

### Changed

- Disable the display backlight switch by default when it is first registered.

### Fixed

- Restrict LAN key exchanges and command polls to the configured module's
  address. Require a signed datapoint before marking the module available,
  releasing queued writes, or saving a rediscovered address.
- Keep the requested HVAC mode visible while the module confirms the HVAC
  transition. Confirm each write before proceeding and skip the mode write
  when the module already reports the requested mode.
- Allow saving options with the advertised IP and scan network left blank.
- Keep the requested preset visible while the module confirms the change.
  Switch directly between sleep curves and recognize the lower fan speed
  reported by Smart-1 when Quiet is active.
- Show an unknown state for display and double-frequency switches until the
  module reports their values.

### Removed

- The standalone silent-mode switch is replaced by the Quiet climate preset.

## [1.0.0] - 2026-11-14

### Added

- Initial public release: local Ayla LAN control for AEH-W4E1-family modules
  with climate, switch, sensor and binary-sensor entities, one-time cloud key
  bootstrap, manual setup, reconfigure flow, diagnostics with redaction,
  repair issues and MAC-based address recovery for cloud-created entries.
- Local encrypted channel with transactional receive-state handling, so a
  datapoint tried against the wrong device key can never corrupt another
  unit's session in multi-unit installations.
- Availability requires an authenticated callback from the module; repeated
  MAC-based rediscovery recovers from address changes, and a new IP is
  persisted only after an authenticated exchange.
- One-time Ayla cloud login with bounded, deterministically closed requests;
  credentials are used for that flow only and are never stored.
- Validated options flow (intervals, ports, IP addresses, scan-network sizes)
  and clear Home Assistant errors for invalid raw enum commands.
- Privacy-conscious diagnostics and scan events: LAN keys, key IDs, addresses
  and identifiers are redacted, and scan results expose only allow-listed
  model/build metadata.
- Push entities on every platform with asynchronous parallel updates, icon
  translations and a voltage device class/unit.
- Climate entities use Home Assistant's native temperature API, with a runtime
  compatibility path for Home Assistant 2026.10 (the legacy API is scheduled
  for removal in Home Assistant 2027.11).
- Mode changes are written while the unit is still off before power-on, so the
  unit never briefly starts in its previously stored mode (verified on the
  Hisense TQ25XE0CG with Smart-1 firmware).
- Brand icon and logo bundled with the integration (`brand/`) so Home
  Assistant and HACS can display them without the central brands repository.
- Regression and import smoke tests for the protocol, encryption, scanner,
  climate behavior and startup ordering, plus CI with tests, Ruff, HACS
  validation and hassfest.
