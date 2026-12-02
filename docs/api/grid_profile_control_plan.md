# Cloud-Only Installer Grid Profile Control Plan

This plan covers the v1 grid-profile feature implemented against Enphase cloud Activation endpoints only. It intentionally excludes local Gateway `/installer/agf/*` calls, local installer authentication, and LAN verification.

## Scope

- Let the authenticated Enphase write endpoint decide access for a confirmed change when installer status is inconclusive. The Current Grid Profile sensor can display a gateway-matched classic Settings label during a device-status outage or an initial Activation metadata server failure.
- Browse and search profiles only within the derived user/site country.
- Use Activation reference data for country-scoped region options.
- Use Activation records for Gateway metadata and device status for current and requested profiles. During a legacy outage, dashboard inventory can verify one active Gateway. An explicit ensemble value from its phase map or a matching device-status row can authorize an attempt. Profile readback still requires the exact selected and requested status fields.
- A successful device-status response can restore profile reads while the record is still unavailable. Verified phase-map topology remains eligible for later writes.
- Stage profile selections in Home Assistant and apply only through the confirmed Options flow or a `set_grid_profile` call with `confirm: true`.
- Treat cloud HTTP success from `PUT /envoys` as accepted/pending, not local completion.

## Endpoint Set

- `GET https://api.enphaseenergy.com/api/v4/details/reference_data`
- `GET /service/activation_backend/api/gateway/v4/activations/<site_id>?expand=owner,host`
- `GET /service/activation_backend/api/gateway/v4/systems/<site_id>/devices/list`
- `POST /service/activation_backend_ms/api/v4/systems/<site_id>/grid_profiles_filtered`
- `PUT /service/activation_backend/api/gateway/v4/systems/<site_id>/envoys`

No local Gateway endpoints are used in v1.

## Runtime Design

- Probe Grid Profile endpoints only when the default-off Grid Profile controls option is enabled. Back off a failed Activation record separately when device status succeeds and Enphase supplies no retry deadline.
- Bootstrap the short-lived Activation JWT from the current cross-origin or legacy same-origin launch in authenticated `/systems/<site_id>/details`. Keep it in memory and synchronize it into the bearer header and `enlighten_manager_token_production` cookie for legacy Activation requests.
- Preserve the original cookie header for stored-token fallback, and force one
  bootstrap/header rebuild when an Activation backend rejects a cached JWT.
- Keep Activation access failures visible in endpoint diagnostics and backoff,
  but do not roll this optional installer capability into overall degraded service.
- Derive country from Activation/site metadata first, then BatteryConfig country, then system-dashboard country.
- Expose `regions[user_country]` only.
- Cache profile catalogs by `(country, region_code, commonly_used)`.
- Search region code/name/group label/profile name/profile ID within the selected country only.
- Keep staged region, list mode, staged profile, and pending cloud apply state in `GridProfileRuntime`.
- Create grid-profile entities only when the feature option is enabled. A Settings label supplies display state only. Keep Activation failure tracking and use the verified gateway status to reconcile pending changes.

## Public Interfaces

Services:
- `browse_grid_profiles`: response-capable browse/search result for the derived country.
- `refresh_grid_profiles`: response-capable forced Activation reference/record/catalog refresh.
- `set_grid_profile`: confirmed cloud apply. Requires a valid profile in the derived-country catalog, verified Gateway metadata, and `confirm: true`. Enphase can reject the write if the authenticated account lacks permission.

Options and entities:
- Options > Advanced: country-scoped region, commonly used/all profile mode, profile selection, and confirmed apply.
- Sensor: Current Grid Profile on the IQ Gateway device.

## Safety Rules

- Never call `https://<gateway_ip>/installer/agf/...`.
- Never expose local auth options or local verification status.
- Submit `profile_id` exactly as returned by Activation, including the `agf:` prefix.
- Apply requires the verified Gateway serial and explicit `ensemble_envoy` value. Include `part_num` when Activation provides it. The cloud endpoint has been observed accepting requests without it.
- A confirmed service call can explicitly address an active secondary Gateway when healthy Activation data verifies its metadata. The guided flow and outage fallback use the verified primary.
- Redact tokens, cookies, site IDs, serials, part numbers, URLs, and profile IDs from diagnostics.
