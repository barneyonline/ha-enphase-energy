# Live Power and Live Status diagnostics

The **Live Power** switch starts a read-only site stream. One complete frame
supplies the available power and charge sensors. Sites without batteries
require production and any discovered consumption and grid channels.
Battery sites still require all five sensors. The switch shows when the
session is running and provides its expiry to the dashboard card. A session
honors the authorizer duration and expires after at most 15 minutes. An
authorizer without a valid duration is limited to 60 seconds. The live overlay
ends if the connection closes or no valid frame arrives for five seconds after
the first complete frame. The switch cancels a connection that hasn't delivered
a complete frame within 25 seconds.

**Enable MQTT Readings** is off by default. When enabled, the integration
requests one fresh sample at the active fast or slow polling interval.
For site-only sampling, a subscription can stay open until the earlier of
the Enphase deadline and 15 minutes if the next poll and its 15-second read timeout fit. The integration
ignores intervening publishes and waits for a fresh frame at each poll.
A dedicated grid read, Live Power or a combined charger read takes priority.
A combined read collects a complete site frame and allows time for readings from active
chargers on the same connection. Changes to the active interval also reschedule
the next MQTT read. The last sample can supply the site sensors between live
sessions for up to two polling intervals. The sensors fall back to cloud
readings after that. Home Assistant reports the source and frame receipt time.
The integration skips a scheduled connection during a live session or grid
readback and honors longer HTTP retry delays. A usable MQTT frame also defers
the cloud current-power request used for endpoint diagnostics.

The Battery Mode sensor can include `gateway_battery_mode` (`backup_only`,
`self-consumption` or `cost_savings`). The gateway mode does not identify AI
Optimisation. Grid Mode can include `generator_relay_status` independently of
the grid relay. Each optional attribute has its own `_received_at_utc`
timestamp and disappears when missing, unrecognised or expired. Diagnostic
display temporarily hides these attributes and the shared grid relay so
trial data cannot be mistaken for an operational reading.

The dashboard card shows PowerMatch and the active and total battery
microinverter counts when the gateway includes supported PowerMatch data. The
Battery Overall Charge entity carries these readings in its `power_match`
attribute with the same receipt time as the power readings. The card displays
System Profile, Grid Mode, and each charger’s Vehicle Connection from the
corresponding Home Assistant entities when available.

For an IQ EV Charger with an enabled **Power** sensor, Live Power also
subscribes to that charger's v1 MQTT topic on the same socket. Scheduled MQTT
includes active chargers. The site and each charger publish as their frames
arrive. Each charger uses its own receipt time for expiry, and a missing charger
reading can fall back without delaying the site sensors. Live charger values
expire after 25 seconds without a fresh charger message. Scheduled charger
watts also yield when the charger reports a newer timestamped stop or plug-out.
The sensor uses its energy-based estimate when MQTT readings are unavailable.
Charger energy and control inputs continue to use their existing cloud sources.
Scheduled and on-demand reads reuse the charger topics during Enphase's
advertised fast-stream window. Starting Live Power can refresh a window that
would expire before the session ends. Closing the monitoring socket lets that
shared window expire naturally. Automatic charger command cleanup leaves the
window open while a combined MQTT read starts or uses it. The existing EVSE
stop action can end it early and clears the saved topic list.

The **Grid Mode** sensor uses the relay state from the same frame during Live
Power sessions and when scheduled MQTT readings are enabled. A routine relay
read uses a usable shared relay as soon as it arrives. If no shared relay is
available, it waits until the bounded scheduled read finishes before opening a
dedicated subscription. This gives slower charger frames a chance to arrive on
the shared socket. During on-demand Live Power, routine relay reads wait for the
session to finish. Dedicated readback keeps priority during grid commands and
supersedes any older shared relay after a successful read.

The live and sampled paths both leave cloud energy totals, integration control
inputs, and grid operations on their existing sources. Cloud polling supplies
the fallback and retains its existing averaging behavior. Because Live Power
updates the existing sensor entities, their Home Assistant automations use the
same readings as the dashboard.

## Diagnostic capture

Battery-free sites can capture the available meter groups. The diagnostic
display trial still requires evidence of battery charging and grid import
on the same gateway. Use the Live Power switch for normal streaming on
battery-free sites. The procedure below covers the battery pilot.

The `enphase_ev.live_status_trial` action compares a single Enphase Live Status
frame with the existing estimates during a household load change. It uses a
separate capture of up to 60 seconds. Use capture mode to inspect the mappings
and missing fields without changing the displayed readings.

## Capture and compare

1. Choose an Enphase site with an IQ Gateway, site metering, a battery, and the five existing entities enabled. The entities are **Production Power**, **Consumption Power**, **Grid Power**, **Battery Power**, and **Battery Overall Charge**.
2. Open **Settings → Tools → Actions** (or **Developer Tools → Actions**), select **Live Status Trial**, choose the site, and run it in `capture` mode. The entities continue showing their scheduled MQTT sample or cloud readings while the action collects frames for comparison. Observe a normal household load change and note its time. Take another short capture during normal battery charging or grid import if the first capture misses either direction. Use the corresponding Enlighten view or a gateway reference to label direction without changing battery or grid settings.
3. Run `status` before the load change, near the change, and again after the new load settles. Save each response for the polling timeline. Each report includes the newest complete frames and the current polling values with their units, availability, and available source times and windows. `polling_state_source` identifies whether `comparison_updated_at_utc` comes from the published Home Assistant state or the separate polling cache used during display. `received_at_utc` is when the trial received each frame. The capture does not establish gateway measurement time. The report retains up to 60 complete frames and 60 rejection summaries, with separate totals. Rejection summaries record the receipt time and any missing field paths. They let you compare field omission with an independently observed zero and distinguish missing fields from silence or malformed data. The report omits auth details, topic names, site and gateway identifiers, and raw payloads.
4. Compare watts and direction over stable periods or equivalent averaging windows. Positive grid power means import, and positive battery power means discharge. Battery charging and grid export should be negative. Compare charge at the site level. When the latest battery poll matches the comparison percentage, the report includes its cloud receipt time and whether Home Assistant used a capacity-weighted calculation (`computed`) or the Enphase site percentage (`site_current_charge`). During the load change, check how closely home watts match solar plus signed grid and signed battery watts. Compare that residual against a polled baseline only if its home power reading is independent. Use the capture to establish the comparison tolerance and check that the five-second expiry suits the observed cadence.

## Diagnostic display mode

Display mode requires read-only captures of both battery charging and grid import from the same gateway since the integration loaded. Check both directions against their independent labels, then select **Confirm display trial** with `display` mode. Use a test instance where no active automations or external controls read the five entities. Home Assistant publishes the trial readings as regular entity states, so check all consumers before starting. If the production instance cannot meet that condition, use an isolated Home Assistant instance.

Each display update takes all five readings from one complete frame. `source: live_status` identifies the active override, and `live_status_received_at_utc` lets you check that the updates share the same frame. Home Assistant emits one state event per entity. The trial publishes at most about once per second. `status` still reports the current polling inputs for comparison.

Run the action in `stop` mode to clear the diagnostic display immediately. The entities resume showing an eligible scheduled MQTT sample, or cloud readings when no sample is available. The same fallback occurs on disconnect, at the end of the session, or five seconds after the last valid frame if the connection stays open. A complete fresh frame can restore the display during a gap within the same session. The integration uses its normal polled availability and freshness rules when it falls back to cloud readings. Cumulative energy, integration control inputs, and grid operations continue to use their existing sources.

Grid Mode readback takes priority and ends an active trial before opening its own subscription. A trial requested during a readback can be retried when the readback finishes.

The [Live Status field mapping](api_spec.md#292a-site-live-status-mqtt-authorizer) describes the capture evidence and unresolved mappings. A complete reading requires all discovered meter messages on battery-free sites and all four meter messages on battery sites. Within a complete reading, omitted power and charge scalars use their documented protobuf zero defaults.
