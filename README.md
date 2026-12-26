<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme-banner-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/readme-banner-light.png">
  <img src="docs/images/readme-banner-light.png" alt="Energy Manager for Enphase — Control your Enphase system from Home Assistant, illustrated with a solar home, battery and EV charger." width="1200">
</picture>

<p align="center">
  <a href="https://github.com/barneyonline/ha-energy-manager-for-enphase/releases"><img src="https://img.shields.io/github/v/release/barneyonline/ha-energy-manager-for-enphase?display_name=tag&amp;sort=semver" alt="Latest release"></a>
  <a href="https://github.com/barneyonline/ha-energy-manager-for-enphase/wiki/Service-Status-History"><img src="https://img.shields.io/endpoint?url=https%3A%2F%2Fcdn.jsdelivr.net%2Fgh%2Fbarneyonline%2Fha-energy-manager-for-enphase%40service-status%2Fstatus_badge.json&amp;cacheSeconds=60" alt="Enphase service status"></a>
</p>

<p align="center">Monitor solar, batteries and charging. Control your Enphase system from Home Assistant.</p>

<p align="center">
  <a href="#get-started">Install</a> ·
  <a href="#key-features">Features</a> ·
  <a href="#at-a-glance">Screenshots</a> ·
  <a href="https://github.com/barneyonline/ha-energy-manager-for-enphase/wiki">Documentation</a>
</p>

> [!IMPORTANT]
> **Energy Manager for Enphase** is an independent community integration for Home Assistant. It is not affiliated with, sponsored by, endorsed by or supported by Enphase Energy, Inc.
>
> Enphase, Enlighten and related product names are trademarks of their respective owners and are used here to identify compatible products. This integration relies on undocumented Enphase cloud interfaces that may change or stop working without notice.

## Key features

- **Energy monitoring:** Solar, grid, battery and site telemetry, Energy Dashboard support, and optional per-microinverter sensors.
- **EV charging:** Charge modes, current limits, charging status, session history and automatic phase switching on supported three-phase chargers.
- **Battery controls:** Profiles, reserve settings, grid charging, schedules and supported PowerMatch controls.
- **System controls:** Editable tariffs, supported export limits, Storm Guard and installer grid controls.
- **Heat-pump monitoring:** Status, SG-Ready mode and energy usage.
- **Automation and diagnostics:** Home Assistant actions, events, alarms, calendars, firmware information and recovery tools.

Available features depend on your equipment and account access.

## At a glance

EV charging modes, current and session controls alongside battery reserve, grid charging and schedules.

<!-- Inline images wrap onto separate rows on narrow screens. Keep their natural proportions. -->
<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/charger-controls-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/charger-controls-light.png">
    <img src="docs/images/charger-controls-light.png" alt="EV charging controls: charger switch, charge mode, charging current, default charge level, and battery charging options" width="320" align="top">
  </picture>
  &nbsp;
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/battery-controls-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/battery-controls-light.png">
    <img src="docs/images/battery-controls-light.png" alt="Battery controls: reserve, shutdown level, grid charging, minimum battery for EV charging, PowerMatch, and discharge schedule" width="320" align="top">
  </picture>
</p>

<details>
<summary>More screenshots · devices, gateway, solar and cloud</summary>

### Connected devices

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/devices-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/devices-light.png">
  <img src="docs/images/devices-light.png" alt="Home Assistant device overview with IQ Battery, IQ EV Charger, IQ Gateway, IQ Microinverters, and Enphase Cloud" width="1000">
</picture>

### Gateway controls and microinverter sensors

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/gateway-controls-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/gateway-controls-light.png">
    <img src="docs/images/gateway-controls-light.png" alt="Gateway controls: export limit, system profile, Storm Guard, and Storm Alert opt in and opt out" width="320" align="top">
  </picture>
  &nbsp;
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/microinverters-sensors-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/microinverters-sensors-light.png">
    <img src="docs/images/microinverters-sensors-light.png" alt="Microinverter array sensors: current power and lifetime energy for the North and West arrays" width="320" align="top">
  </picture>
</p>

### EV charger status outages

When Enphase returns a server error for charger status, the integration continues
checking the v2 charger summary on the normal idle schedule. **Last reported**
and **Lifetime energy** can show historical readings from a successful summary
for up to ten minutes. A lower meter reading cannot confirm a reset during an outage.

**Charger status**, **Electrical phase** and connectivity also require a charger
report less than ten minutes old. A new cloud response cannot renew an old report.
Charger connectivity requires matching health and connection flags. Gateway
connectivity remains unknown when the evidence is missing or inconsistent.

The summary cannot establish whether a vehicle is plugged in or charging.
Controls that require live status wait for automatic recovery. The explicit
Stop action remains available during ordinary polling outages. After a cached
reload, Stop requires an unexpired status observation for that charger.
Site readings and the charger status retry schedule continue independently
during HTTP 5xx errors. If Home Assistant restarts during an outage, the
integration waits until the saved retry time and resumes the retry schedule
where it left off. Authentication failures, rate limits and transport
failures without reusable status data still follow the normal integration-wide
error and retry rules.

### IQ Gateway connectivity

The IQ Gateway **Connectivity** sensor includes **Data Update Pending**
(`data_update_pending`). It shows whether Enphase reports a pending site data
update, even when the gateway is connected and live power readings are available.
The flag applies to the whole site and does not identify the cause of the update.

When IQ Gateway is selected, the integration checks the site's `/today` response
during gateway inventory refreshes, normally every ten minutes. It also uses
scheduled heat pump readings from the same endpoint. Forcing a device inventory
refresh reuses a fresh gateway flag. All readers respect the shared retry delay
after connection failures, rate limits or server errors.
A missing, invalid or expired reading is unknown. An automation that requires
a direct change from `true` to `false` will miss a transition through unknown.

### EV charger gateway connectivity

Each EV charger has a diagnostic **Gateway connectivity** binary sensor. It uses
existing Enphase summary reads; it makes no extra requests or reconnection attempts.
The sensor shows the local connectivity Enphase reports in its charger summary.
Missing or contradictory gateway data and failed summary reads show **Unknown**.

Attributes show the number of reported gateways, the number with observed status
code `0`, the latest connection event, and separate cloud-receipt and charger-report
timestamps when available. These timestamps provide context for the reported state.
Counts describe reported entries, not a configured expected inventory;
unknown status codes do not establish disconnection. No gateway identifiers,
network addresses or raw payloads are exposed by this sensor. Green Charging
operation and physical-link reliability cannot be inferred from this diagnostic
alone.

### Cloud energy sensors

Production, Grid and Battery Power are cloud energy-derived averages over their
source-report windows. Production Power uses the same lifetime-energy feed as
Site Solar Production. These readings can lag local gateway power; batched cloud
updates can produce spikes even when daily energy totals agree.

The separate cloud power reading in diagnostics is cached for five minutes.
This cache does not change how often Production Power updates. When MQTT
provides usable power readings, the integration skips this diagnostic request.

**Cloud Reachable** can turn on before individual readings recover. After a
first connection error or timeout, the integration retries affected site energy,
battery, tariff and inverter reads on the next eligible poll after 30 seconds.
Your polling interval still applies. For example, with five-minute polling,
the retry normally runs at the next five-minute poll. Repeated failures and
longer waits requested by Enphase can delay recovery.
Power sensors need fresh source reports before they can resume updating.

Enable **Use 15-minute Power Average** under **Configure → Polling** to smooth
Production, Grid and Battery Power over a rolling 15-minute window. Consumption
Power uses matching windows for its power balance and smooths its energy fallback.
The option defaults to off, preserving the previous calculations. Smoothing makes
readings respond more slowly. During startup, averages use the available history
and expose the actual window in `last_window_seconds`. Changing the option reloads
the integration and starts a new calculation history. Other power sensors and
energy counters are unchanged.

If the grid meters stop advancing while other meters show demand for grid
power, Grid Power shows **Unknown**. Consumption Power also shows **Unknown**
if its only available estimate is zero. When imports catch up, the integration
spreads the increase over the observed delay, including when averaging is on.
This is an estimate of past usage. The meters cannot show exactly when the
power was used during the delay.

### Live Power

On supported IQ Gateway sites, turn on **Live Power** to stream Production
Power. Sites without batteries also show Consumption Power and Grid Power
when those meters are available. Battery sites require all five readings,
including Battery Power and Battery Overall Charge. Keep the corresponding
sensors enabled. The switch turns itself off after up to 15 minutes or when
the stream becomes unavailable.

Turn on **Enable MQTT Readings** under **Configure → Polling** to update the
site sensors from one MQTT frame at the active polling interval between live
sessions. MQTT follows the configured fast or slow interval as the integration
switches between them. Site-only samples can share a connection for up to
15 minutes when Enphase allows it. This option is off by default. MQTT readings are
instantaneous. The cloud power calculation and its averaging setting apply when
the sensors fall back to polling. Energy totals, control inputs, and grid
operations continue to use their existing data sources.

On supported IQ EV Chargers, the existing **Power** sensor also uses measured
charging watts during Live Power and when scheduled MQTT samples an active
charger. The charger sends its own readings, so its timestamp can differ from
the site sensors. The sensor uses its energy-based estimate when fresh
charger readings are unavailable.

If Enphase rate-limits MQTT, scheduled readings wait for the requested
delay or two minutes if Enphase gives no delay. A charger rate limit
pauses charger requests during both scheduled readings and Live Power.
Site readings can continue. If two combined attempts return no readings
but site-only requests succeed, scheduled readings use site data alone
for five minutes before trying the chargers again.

When a shared MQTT frame contains a usable relay state, **Grid Mode** updates
with the same frame. If a scheduled sample has no usable relay, the integration
uses the dedicated reading. During an on-demand Live Power session, routine
relay requests wait until the session ends because they use the same stream.
A dedicated relay read still takes priority when needed to confirm a grid
change.

When the gateway reports them, **Battery Mode** shows the operating mode in
`gateway_battery_mode` and **Grid Mode** shows the generator relay in
`generator_relay_status`. These attributes expire with the MQTT reading.
They leave the configured System Profile and grid permissions unchanged.

To add the bundled **Enphase Live Power** dashboard card, register
`/enphase_energy/live-power-card.js` as a **JavaScript module** under
**Settings → Dashboards → Resources**. Then edit your dashboard, choose
**Add card → Enphase Live Power**, and select the site's **Live Power** switch.
The card follows the available site sensors and shows their current source.
Tap **Profile** to choose from the site's available system profiles, even when
Live Power is stopped. If the effective profile differs from the selection,
the card shows both. It displays the requested profile while confirmation
is pending and disables further changes until the request finishes. If the
System Profile select entity is unavailable, the card shows the read-only
profile sensor when available.

Small nonzero readings below 50 W appear in whole watts, with values below
1 W shown as `<1 W`. Coloured arrows connect each active source to the active
destinations. The meters report totals, so the diagram does not show how
much each source contributes to each destination.
[Live Power behavior and diagnostics](docs/api/live_status_trial.md)


<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/cloud-sensors-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/cloud-sensors-light.png">
    <img src="docs/images/cloud-sensors-light.png" alt="Cloud sensors: battery, consumption, grid and production power, site energy totals, EV charging, and system event history" width="320">
  </picture>
</p>

</details>

## Get started

Already using **Enphase Energy**? The integration has a new name and icon. Keep your existing setup and entity IDs.

<!-- ha-marketplace:exclude-start -->

1. <a href="https://my.home-assistant.io/redirect/marketplace_repository/?owner=barneyonline&amp;repository=ha-energy-manager-for-enphase&amp;category=integration"><img src="https://my.home-assistant.io/badges/marketplace_repository.svg" alt="Open Energy Manager for Enphase in Home Assistant Marketplace"></a>
2. Select **Install** to open the integration setup.

Enter your Home Assistant URL if prompted by the link.

<!-- ha-marketplace:exclude-end -->

Sign in with your Enlighten credentials. MFA is supported.

Requires **Home Assistant 2026.12.0+** (Python 3.14+).

See the [Wiki](https://github.com/barneyonline/ha-energy-manager-for-enphase/wiki) for installation, setup and troubleshooting.

<details>
<summary>Supported devices and features</summary>

### Supported device categories

- IQ Gateway / System Controller entities and controls
- IQ Battery telemetry and BatteryConfig controls (where supported)
- IQ EV Charger controls and session telemetry
- IQ Microinverter connectivity, inventory, lifetime production, and optional installer-level parameter telemetry
- Site and cloud energy telemetry (including supported HEMS channels such as Heat Pump and Water Heater lifetime energy)

### Feature details

- Guided setup with site, device-category, and multi-gateway selection
- Heat pump inventory, operating status and energy breakdowns can recover from an expired or rejected HEMS token using a second valid token for the same account. The integration can retry once without signing in again. If readings remain unavailable, check `coordinator.hems_credential_selection` in the integration diagnostics.
- Site and battery energy monitoring for the Home Assistant Energy Dashboard. After a downward correction to earlier days, solar production, consumption, grid import/export and battery charge/discharge can keep counting increases shared by the daily and lifetime readings. Displayed totals can stay above Enphase's figures.
  - When upgrading without a saved daily checkpoint, the integration checks Home Assistant Recorder for the sensor's value just before local midnight. If it and all later readings match the restored total, the first complete daily report establishes a baseline. New growth can count from the next report. Missing or conflicting history keeps the conservative hold to avoid counting energy twice. Existing checkpoints keep their saved credit.
  - In downloaded diagnostics, check `site_energy.flows.<flow>.continuity`. A positive `gap_wh` can coexist with normal growth. Look for `holding` and `remaining_credit_wh` to see how much daily growth is still treated as already counted. When the status is `awaiting_daily_report`, the remaining credit is unknown. `reserved_wh` shows increases already published without a comparable report.
  - This adjustment requires daily channels that can be added directly. Grid import calculated by subtraction and incomplete reports still rely on the lifetime total.
  - The sensor may miss usage during a correction. If today's counter drops, the adjustment waits for it to exceed its previous high or for a new day. An upgrade without saved daily readings can also require waiting until the next day.
  - If Enphase moves missing historical energy into today's reading, both counters can rise together. The sensor cannot distinguish that redistribution from new usage and can overcount.
- Directional battery energy on the IQ Battery device for sites with verified daily Enphase lifetime reporting. Home Assistant 2026.12 can use the four cumulative kWh sensors for energy from the grid and solar into the battery and from the battery to the home and grid. Configure all four together in the Energy Dashboard. The sensors are enabled by default and can be turned off under **Features → Device Features → Enable Directional Battery Energy**. When Enphase corrects its totals, the sensors preserve previously reported values and count only net increases in charging or discharging energy. If an older day is incomplete, the sensors continue from the saved baseline using verified daily readings. Without a baseline they start with today’s readings. Later repairs to older days do not increase those totals. If today’s readings fail validation, the sensors keep their last verified totals with `using_stale: true`. They show **Unknown** before the first verified reading.
- **Enable Directional Battery Power** adds four opt-in IQ Battery sensors for the same directions. They appear as **Unknown** while waiting for their first verified readings. They report watts derived from Enphase cloud data and support **Use 15-minute Power Average**. If older daily readings are incomplete or inconsistent, power can resume after a verified window today independently of cumulative energy. Check `site_energy.meta.directional_battery_issue` in downloaded diagnostics for details. When Enphase moves energy between directions and the direct meters confirm the net increase, power readings continue using only new energy. Other corrections can hold the last reading until a fresh window is available or the reading expires. Check `site_energy.meta.directional_power_last_revision` for the affected counters and the action taken. Expect delays from Enphase reporting and the five-minute lifetime-energy refresh cadence. Configure all four power inputs together in the Home Assistant 2026.12 Energy Dashboard, which treats omitted directions as zero. [Source-window details](docs/api/directional_battery_power.md)
- EV charging controls, actual charging status, and session history
  - In **Manual** mode on supported non-Gen1 chargers, **Charging Current** changes the persistent **Default Charge Level** without restarting the session. If support changes during an adjustment, check the mode and retry after the next refresh. Other chargers keep their existing current controls.
  - For a single session, specify `charging_level` in **Start Charging**. Without it, supported Manual chargers use their stored default. Automatic recovery uses the original connector and explicit limit. If a competing command makes the accepted start uncertain, issue a fresh Start to enable recovery.
  - In **Smart** and **Green** modes, omit `charging_level` from **Start Charging**. These modes control the current. When you specify a charging level or a non-default connector, retries must support those settings. An explicit level outside the charger’s supported range is rejected. A newer Start or Stop cancels pending retries for the same charger. If Enphase rate-limits a command, the action fails immediately. Automatic retries wait for the provider’s retry deadline. You can still issue a manual Stop.
  - In **Scheduled Charging** mode, the charger follows its Enphase schedule even when **Enable EV Charger Scheduler** is off in Home Assistant. Before resuming automatically, the integration verifies **Manual Charging** with Enphase. You can still use **Start Charging** to start a session explicitly.
- Switches that send commands to Enphase show your requested state immediately. Check **Update Status** for confirmation. If the command fails, is cancelled or remains unconfirmed after ten minutes, the switch returns to the latest confirmed state when available. A later confirmation still updates the switch.
  - For automations that need to know whether the vehicle is drawing power, use charging status or measured power. The **Charging** switch can turn on before charging starts.
- **Export Limit**, **System Profile**, and **Charge Mode** show the requested selection while it is pending. Further selections are rejected while the write is blocked. Use **Update Status** for progress and the corresponding read-only sensor for the confirmed value.
  - The **Export Limit** sensor and dropdown show the same `last_successful_readback` timestamp as **IQ Gateway Update Status** under `updates.export_limit`. A newer timestamp means the settings were checked again. The limit can stay the same.
  - If the dashboard returns a server error while identifying the gateway, the integration automatically checks Enphase Activation for one matching, provisioned gateway. This works after a restart even without a cached value. Conflicting gateway details keep the control unavailable.
  - During a temporary read failure, the sensor can show the last confirmed limit for up to ten minutes from verification, including across restarts. Check `readback_stale` before using it in automations. The dropdown stays unavailable until verification succeeds. On **IQ Gateway Update Status**, look under `updates.export_limit` for `read_error` and `next_retry_at`. Automatic retries back off to five minutes unless Enphase asks for a longer wait.
  - If the gateway settings endpoint returns 404, the integration checks Enphase site configuration against the current gateway serial. The sensor shows `readback_source: site_config` when this succeeds. If Enphase reports a zero slew rate or omits it while disabled, save a known positive rate under **Advanced → Export Limit → Default Settings** before changing the limit. The sensor then shows the effective rate in `slew_rate`, the API value in `reported_slew_rate`, and `slew_rate_verified: false`. An explicit rate change can remain unconfirmed if Enphase does not report the requested rate.
  - If **Export Limit** is still **Unconfirmed** after ten minutes, check the gateway settings. To retry from the IQ Gateway device page, select **Enabled** again for the same saved wattage or **Disabled** again for a pending disable request. The dropdown uses the latest request timestamp automatically. The action, wattage and slew rate must match. If Enphase reports a zero site configuration rate and the original request changed only the limit using your saved rate, the dropdown can retry with that same unchanged default. An explicit rate change still requires Enphase to confirm the rate. If the dropdown is unavailable, use **Refresh export limit** once connectivity returns.
  - Each retry starts another ten-minute wait. Longer Enphase cooldowns still apply. A fresh gateway check skips the write if an earlier request has already taken effect.
  - For a request that differs from the dropdown defaults, an administrator can use **Set export limit** with the original wattage or **Disable export limiting**. Copy the sensor’s latest `pending_requested_at` into `retry_pending_at` and quote the timestamp in YAML. If the original request changed only the limit using the unchanged saved default, omit `slew_rate` so the limit can be confirmed independently. For an explicit rate change, copy `requested_slew_rate` into `slew_rate`. Supplying a rate requires Enphase to confirm it, even if it matches the saved default.
- When Enphase confirms a **System Profile** change requested through Home Assistant, the integration requests fresh **Charge Mode** choices for each available charger. The refresh waits for a charge mode change in progress. During scheduler backoff it skips the immediate request, so the previous choices can remain until the next successful scheduler read. Smart can be available under both AI Optimisation and Self-Consumption. The dropdown follows the Enphase scheduler’s choices for each charger, even when Manual or Scheduled stays selected.
- **Current Amps** (formerly **Set Amps**) shows the charging setpoint in Manual and Scheduled modes. It does not measure current drawn by the vehicle. In Green and Smart modes, Enphase manages the current and the sensor shows **Unknown**. Its attributes identify the managing mode. An offline charger shows **Unavailable**.
- Charging and schedule sync actions can target an area or group and exclude individual charger devices.
  - Battery and charger schedule editors keep your unsaved changes while refreshing untouched fields. If Enphase changes the same field, your edit takes priority. If a schedule with unsaved edits disappears, saving is blocked until it returns or you select a different schedule. Select the schedule again to reload its saved values. A new draft stays separate from existing schedules until creation is confirmed.
  - You can edit a charger schedule again as soon as Enphase confirms the saved settings, even if it recalculates the reminder time or clears the schedule source. **Update Status** shows the requested and confirmed values.
  - The charger **Schedule** select lists the charger's schedules, except Enphase-managed off-peak ones, in its `schedules` attribute, with start and end times, days, current (`null` when the schedule sets none) and whether the schedule is enabled. Automations can use it to follow the schedules set in the Enphase app. The attribute is `null` until the integration first reads the charger's schedules.
  - Battery schedules keep the time zone reported by Enphase for the schedule or its schedule type. When that information is missing, schedules and tariffs use the site's time zone from battery settings or cloud metadata, then Home Assistant's time zone.
- Battery profiles, reserve settings, schedules, and supported PowerMatch controls
  - Open the **System Profile** or **Restrict Battery Discharge Schedule** control details to see the status of its latest request.
  - On MQTT-capable sites, a matching Enphase response can trigger a fresh System Profile read if the initial refresh still shows the previous mode. The fresh read confirms the change when it returns the requested mode.
  - In AI Optimisation, **Minimum battery for EV charging** shows the Battery Reserve. The affected battery charging and discharging entities report their effective state with a `read_only` attribute. Home Assistant still renders its standard controls. The integration rejects changes to these settings, including battery schedule actions that would write to the same controls.
  - **Charge From Grid** and **Charge From Grid Schedule** have separate states. In AI Optimisation the schedule switch stays unavailable unless Enphase explicitly supports the schedule and reports its state. An unavailable schedule does not mean grid charging is off.
- Array monitoring and optional per-microinverter energy and power sensors
- Heat-pump status, SG-Ready mode, and energy monitoring
- Gateway and charger firmware information with release-note links when available. If there is no applicable catalog release, the IQ Gateway shows up to date only when Enphase confirms it. The `latest_version_source` attribute identifies `catalog` or `gateway_status`. If Enphase asks the integration to wait before checking IQ Gateway firmware progress again, even a forced refresh respects that delay.
- Editable tariffs, optional installer Grid Profile controls, and OTP-confirmed Grid Mode changes
  - For guided tariff changes, periods without a day group ID are grouped by their days. If you reuse an ID, use the same days each time. Enter valid clock times such as `15:30` or whole minutes from midnight. Weekdays, months, and billing intervals must be whole numbers.
  - A dated export rate expires at site-local midnight. If no current rate is available, **Current Export Rate** becomes unavailable until a refresh provides one. Rate changes follow the site clock through daylight saving transitions.
  - For seasonal time-of-use tariffs, **Current Import Rate** and **Current Export Rate** use the active day-group period. For periods with distinct start and end times, the sensors include the last minute if it falls immediately before the next start or midnight. Equal start and end times remain unrestricted. For example, 15:00–15:59 stays active until a 16:00 start. Other gaps keep the reported end time. Within a day group, a shorter period takes priority over an all-day price, which takes priority over an untimed fallback. When two periods share a boundary, the new rate takes effect at that time. The season's off-peak rate applies when no period in that season covers the current time. The sensors show unavailable if overlapping seasons or day groups leave the current rate ambiguous.
- Opted-in Grid Profile and Export Limit readings can remain available during an Activation outage. Export Limit verifies the editable Enlighten form, and Grid Profile can submit a confirmed change for a verified gateway when legacy installer status is inconclusive. Enphase decides whether to accept either write.
- Battery settings and Storm Guard normally refresh every five minutes. Schedule changes made outside Home Assistant and new standing alarms can take 15 minutes plus up to 90 seconds and the next poll to appear. Schedule edits and Savings After Peak changes recheck older data before saving.
- After rate limits, server errors or connection failures, affected Enphase services keep their retry delays across Home Assistant restarts and integration reloads. Manual refresh can retry an isolated failure early. While controls await confirmation, unrelated reads keep their usual schedule. When two or more endpoints are rate-limited, battery, outage and system event polling can pause even during manual refresh. Grid Profile catalogue and write confirmation requests still respect their own retry limits.
  - After five consecutive charger status server errors (HTTP 5xx), the integration chooses a fresh random delay of 8 to 10 minutes for each retry. Site energy and charger energy history reads each track their own transient failures and use 13½ to 15 minutes from the fifth failure onward. Longer waits requested by Enphase take precedence. Rate limits (HTTP 429) use a separate shared cooldown.
- During a server outage, the current Grid Profile name can come from Settings after the integration verifies the gateway. Only a fresh Activation reading can confirm a profile change.
- Storm Alert controls and guided battery profile recovery through Repairs
  - During an active Storm Alert, the **Battery profile sources disagree** warning stays hidden. After the alert, the warning requires ten minutes of continued disagreement.
- On supported AI Optimisation sites, authorized users can edit Battery Reserve while Enphase locks the restricted discharge schedule, provided Enphase exposes the reserve control.
- A reserve edit keeps the last valid reading visible if Enphase's battery profile omits the reserve or returns an unusable value. If the change remains unconfirmed after ten minutes, use **Check again** in Repairs.
- If a battery profile appears stuck after opting out of Storm Guard, open the warning in **Settings → System → Repairs** and choose **Check again** to refresh the profile and battery status from Enphase.
- System events, alarms, and calendars, plus optional VPP/ELRP monitoring
- Optional site weather from Enphase. After setup, Home Assistant logs weather service connection outages and recovery at the info level.
- Cloud recovery, health diagnostics, and automation actions
- User-facing strings localized in more than 20 languages

For a manual Grid Mode change, open the integration's options and select
**Advanced → Grid Mode**. Enter the one-time code in that form. Administrators
can see codes submitted through the `enphase_ev.set_grid_mode` action in
**Settings → Tools → Action history**.

</details>

<details>
<summary>Migrating from Enphase Envoy</summary>

Users migrating from the core Enphase Envoy integration can preserve compatible Energy-dashboard history with the [Envoy History Migration](https://github.com/barneyonline/ha-energy-manager-for-enphase/wiki/Envoy-History-Migration) assistant. Create a full Home Assistant backup first.

</details>

[![Tests](https://img.shields.io/github/actions/workflow/status/barneyonline/ha-energy-manager-for-enphase/tests.yml?branch=main&label=tests)](https://github.com/barneyonline/ha-energy-manager-for-enphase/actions/workflows/tests.yml)
[![codecov](https://codecov.io/gh/barneyonline/ha-energy-manager-for-enphase/graph/badge.svg?token=ichJ6LKzFK)](https://codecov.io/gh/barneyonline/ha-energy-manager-for-enphase)
[![Hassfest](https://img.shields.io/github/actions/workflow/status/barneyonline/ha-energy-manager-for-enphase/hassfest.yml?branch=main&label=hassfest)](https://github.com/barneyonline/ha-energy-manager-for-enphase/actions/workflows/hassfest.yml)
[![Quality Scale](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fbarneyonline%2Fha-energy-manager-for-enphase%2Fmain%2Fcustom_components%2Fenphase_ev%2Fmanifest.json&query=%24.quality_scale&label=quality%20scale&cacheSeconds=3600)](https://developers.home-assistant.io/docs/integration_quality_scale_index)
[![Stars](https://img.shields.io/github/stars/barneyonline/ha-energy-manager-for-enphase)](https://github.com/barneyonline/ha-energy-manager-for-enphase/stargazers)
[![License](https://img.shields.io/github/license/barneyonline/ha-energy-manager-for-enphase)](LICENSE)
[![Open Issues](https://img.shields.io/github/issues/barneyonline/ha-energy-manager-for-enphase)](https://github.com/barneyonline/ha-energy-manager-for-enphase/issues)
![Development Status](https://img.shields.io/badge/development-active-success?style=flat-square)
