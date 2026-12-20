# IQ EV Charger live power

The integration prefers a usable per-charger MQTT reading and falls back to an estimate from lifetime energy changes. The [Live Status capture](#active-charging-capture) below shows how the homeowner app received charging watts. The public Monitoring API exposes different measurements with different freshness guarantees.

## Public Monitoring API

| Read | Documented measurement |
| --- | --- |
| `GET /api/v4/systems/{system_id}/live_data` | SSE with `evse_data[].evse_consumption_power` in watts, summed across active chargers, and `evse_serial_number[]` listing their serials. The spec includes a sample with 595 W and one charger. The optional `duration` header sets the stream length, with a 30-second default and a 30–300 second range. |
| `GET /api/v4/systems/{system_id}/latest_telemetry` | `devices.evse[]` can supply `serial_number`, `power` in watts, `last_report_at`, and `operational_mode` per charger. Freshness remains unspecified. The spec describes null data after seven days and shows an EVSE entry that omits `power`. |
| `GET /api/v4/systems/{system_id}/{serial_no}/evse_telemetry` | Interval `wh_consumed`, with positive values for charging and negative values for discharging. Intervals are 15 minutes or 5 minutes on eligible sites. |

The live sum can be attributed to a single charger when that frame lists exactly one active serial. With multiple active serials, the stream supplies the combined watts. The EVSE export sign remains unspecified for both watts fields. The interval endpoint documents the sign of its Wh values. The Monitoring API uses developer OAuth and an application key, and Enphase lists Streaming API access under its Kilowatt and Megawatt plans. The VPP API documents a separate partner `latest_telemetry` route. [Monitoring API schema](https://developer-v4.enphase.com/swagger/spec/System_API.json) · [Developer plans](https://developer-v4.enphase.com/developer-plans) · [VPP API](https://developer-v4.enphase.com/docs/vpp_api)

## Homeowner Live Status and Live Vitals

### Connection and subscription order

- The archived EVSE-only Live Status component requests the EVSE authorizer, connects over MQTT, waits for connection success, calls `start_live_stream`, and requests subscription to each returned topic. Gateway-backed Live Status obtains the EVSE topic list and subscribes over the gateway MQTT connection. Gateway-backed Live Vitals gets the gateway live-debug authorizer, calls `start_live_stream`, adds the returned topics to the gateway's live-debug topic list, then connects and subscribes. EVSE-only Live Vitals requests the authorizer and `start_live_stream` in parallel before connecting. The Live Vitals IQ charger card matches `streamData.sn` to the charger serial and reads `power_W`, `ac_rms_v`, and `ac_rms_i` and their phase suffixes from that object. [Archived `live.js`][archived] (`getLiveStreamTopic`, `handleEvWebSocketTopicData`, `fetchLiveVitals`, `fetchEvseOnlyLiveVitals`, `getEvLiveVitalData`) · [Observed gateway Live Vitals payload](api_spec.md#292b-site-live-debug-mqtt-authorizer)
- The shared archived MQTT helper sets `site-id`, `evse-count` and `env=prod` on the ordinary production hostname. The IQ Gateway 3 branch selects its environment separately, and the HEMS branch adds `iqer=True`. The [follow-up trace](#active-charging-capture) confirms the ordinary production fields for one charger. The site's basic gateway read documents `env=production`. Broker acknowledgement alone establishes that the broker accepted the subscription. [Archived `core.js`][archived] (`getConnectionDetails`, module `10585`) · [Gateway Live Status protocol](api_spec.md#292a-site-live-status-mqtt-authorizer) · [EVSE probe results](api_spec.md#23-start-live-stream)
- Both Live Status paths call a helper immediately after requesting subscription. It checks that the site country is listed under `region: EU` in the supported-countries catalog, then gets v2 status and asks plugged-in chargers for `MeterValues` through the OCPP trigger route. The archive's fallback catalog labels Australia and New Zealand `EU`, so both qualify when that fallback is in use. The cached supported-countries catalog takes precedence when it has EU entries. The HTTP response acknowledges the telemetry request, and its relationship to actual frame delivery is unverified. The per-charger retry can return `data.liveStreamTopic`, which the Live Vitals component adds to its subscriptions. [Archived `core.js` and `live.js`][archived] (`EVSE_EU_COUNTRYS`, `q4`, `subscribeToTopics`, `handleEvWebSocketTopicData`, `retryToEnableEvseLiveStream`) · [OCPP trigger contract](api_spec.md#33-trigger-ocpp-message) · [Charger v2 status](api_spec.md#21-status-snapshot)

### Payload versions

The archived broker handler parses JSON from `v<digits>/evse/<environment>/live-stream/<serial>` and identifies the parser from the topic version. For v1 it passes the decoded object through. The non-v1 branch converts the fields below. The flag catalog declares `EVSE_V2_LIVESTREAM`, and the documented site response has a per-charger `evse_v2_livestream` boolean. The inspected bundle dispatches on the version in the returned topic. It does not establish what the backend requires to return a versioned topic. [Archived `core.js`][archived] (`EVSE_LIVESTREAM_TOPIC_REGEX_PATTERN`, `JD`, `EVSE_V2_LIVESTREAM`) · [EVSE capability response](api_spec.md#223-ev-feature-flags)

| Reading | V1 display field | Non-v1 source in archived parser |
| --- | --- | --- |
| Charger draw in W | `power_W` | `power_imp.agg` |
| EV discharge in W | `power_W_exp` | `power_exp.agg` |
| Voltage and current | `ac_rms_v`, `ac_rms_i` | `ac_rms_v_imp.agg`, `ac_rms_i_imp.agg` |
| Grid meter | `meter` | `meter.agg` |

Non-v1 per-phase input keys are `l1`, `l2`, and `l3`. The parser writes their corresponding `_l1`, `_l2`, and `_l3` fields. In the absence of `agg`, the frontend's normalization takes the largest available phase reading. An aggregate-watts sensor needs a verified total or independent evidence for summing the phases. The UI derives net EV demand by subtracting discharge watts from charging watts in the home-power calculation. Until a live frame confirms both directions and units, the separate fields are a code-derived mapping. [Archived `core.js` and `live.js`][archived] (`JD`, `getEvLiveVitalData`, EVSE-only energy flow)

## Other telemetry routes

- IQ Energy Router Live Vitals follows a separate path. When enabled for the site, the frontend can subscribe to the topic returned by the HEMS `/live-stream/vitals` toggle. It matches a HEMS asset identifier to `hems-device-facet-id` and reads `metrics["power.in"]` in W for its HEMS device card, alongside `connector-status` and `charging-state` for the EV charger case. The native IQ charger card matches a serial and uses the EVSE MQTT payload above, even on a mixed HEMS and EV site. There is no current capture tying a native IQ charger serial to a HEMS wattage message. `/live-stream/status` and `/live-stream/vitals` change monitoring subscriptions via PUT. The frontend's HEMS EVSE `charge-status` method is a separate PUT control. [Archived `core.js` and `live.js`][archived] (`liveStream`, `updateEvseChargeStatus`, `setLiveStreamEnabledState`, `renderDeviceLiveVitals`) · [HEMS stream captures](api_spec.md#221-hems-live-stream-status-toggle-monitoring-transport)
- The gateway protobuf files describe site meters and other gateway data. The inspected schemas contain no explicit per-charger power field. The EVSE status payload and event stream provide charging state. The Manager `evse_power_timeseries` and EVSE energy endpoints provide historical values, which are distinct from the live MQTT samples. [Gateway protobuf](https://assets-enlighten.enphaseenergy.com/mobile/static/proto/DataMsg.proto) · [Gateway meter schema](https://assets-enlighten.enphaseenergy.com/mobile/static/proto/MeterSummaryData.proto) · [EVSE status](api_spec.md#21-status-snapshot) · [Manager power series](api_spec.md#2265-ev-charging-power-timeseries)
- Enphase lists OCPP, local APIs, and Modbus TCP in its European IQ EV Charger 2 data sheet. These are hardware integration capabilities. The data sheet gives no charger model-specific meter register or local watts endpoint, and the VPP specification describes OCPP registration as setting up communication with a partner charging-station management system. [IQ EV Charger 2 data sheet](https://enphase.com/media/20625#page=3) · [VPP API](https://developer-v4.enphase.com/docs/vpp_api)

## Verification

Earlier direct probes received subscription acknowledgements and gateway frames during active charging. The EVSE topic stayed silent. The archived Australia fallback entry establishes the trigger path the app expects when it uses that fallback. The trace did not establish which catalog was active. [Earlier EVSE probe results](api_spec.md#23-start-live-stream) · [Archived assets][archived]

### Active charging capture

On December 5, 2026, Safari observed one MQTT connection, one CONNACK, two SUBACKs, 91 gateway publishes and nine EVSE publishes. All nine charger payloads were JSON on `v1/evse/<environment>/live-stream/<charger-serial>` and carried a serial matching their topic. The median interval between local receipts was 10.01 seconds. The charger stayed in **Charging**, and its Live Status card showed **7.1 kW**. A preceding preview recorded HTTP 200 for both `start_live_stream` and `trigger_message`.

| Local receipt (AEDT) | `power_W` (W) | `ac_rms_v` (V) | `ac_rms_i` (A) |
| --- | ---: | ---: | ---: |
| 10:26:23.451 | 7080.29 | 235.57 | 30.07 |
| 10:26:35.023 | 7074.62 | 235.51 | 30.06 |
| 10:26:43.222 | 7074.55 | 235.30 | 30.09 |
| 10:26:53.233 | 7076.81 | 235.39 | 30.09 |
| 10:27:03.235 | 7075.24 | 235.39 | 30.09 |
| 10:27:13.262 | 7096.36 | 235.27 | 30.16 |
| 10:27:23.238 | 7057.18 | 235.30 | 29.97 |
| 10:27:33.236 | 7076.42 | 235.47 | 30.07 |
| 10:27:43.260 | 7078.78 | 235.31 | 30.12 |

A second first-party trace confirmed MQTT 3.1.1 with `env=prod`, `evse-count=1` and a `site-id` field in MQTT CONNECT. The app requested `start_live_stream`, subscribed to the EVSE and gateway topics on the same socket, and sent `trigger_message` with `requestedMessage: "MeterValues"`. A per-charger `retry_start_live_stream` also appeared around startup. The trace establishes the order in Enlighten. These app traces do not establish delivery to Home Assistant or show idle readings, discharge watts or v2 payloads. [EVSE protocol](api_spec.md#23-start-live-stream)

### Archived assets

The September 27, 2026 capture kept Enphase's homeowner bundles under `enphase-curtailment/`. The inspected `core.js` has SHA-256 prefix `b192ed6e9bd1`. The inspected `live.js` has SHA-256 prefix `5cdddc1e3794`. The function and field names above identify the relevant code in these minified assets.

[archived]: #archived-assets
