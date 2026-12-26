# Changelog

All notable changes to this project will be documented in this file.

## Unreleased

### ✨ New features

- Show **Data Update Pending** on the IQ Gateway Connectivity sensor so you can see when Enphase reports a pending site data update.

### 🐛 Bug fixes

- Keep the requested current across a charging restart even if the charger reports native Manual support after Stop. If the requested current is no longer valid, charging stays stopped.
- Cancel a queued charging current restart if the charger switches to native Manual control or its mode becomes unknown before Stop is sent. Manual Stop commands still work.
- Ignore delayed disconnect reports from before a new Manual charging start so automatic recovery keeps the requested connector and current.
- Avoid underestimating charging power after a reload or external start when the session current is missing and the saved default is lower than the actual current.
- Preserve the requested connector when resuming native Manual charging. Skip recovery after an interrupted Start leaves the current uncertain. Reject Charging Current changes if the mode or support changes before dispatch so users can retry.
- Use the native Default Charge Level for Manual charging on chargers with confirmed non-Gen1 current control. Charging Current changes no longer stop and restart these chargers; implicit starts use the charger setting rather than a cached current. Preserve explicit current overrides across automatic recovery, including when plug telemetry is missing, and use confirmed native current settings for power estimation without clipping energy intervals at a newly reduced current. Skip native automatic recovery when the original charging intent is unknown, and prevent legacy current restarts when the native charge mode is unknown. Legacy chargers retain their existing behavior.
- Keep the last successful readback in sync across the IQ Gateway Export Limit sensor, dropdown and Update Status even when the limit stays the same.
- Allow a manual retry of a pending export limit change when Enphase reports a zero slew rate and the original request used the unchanged saved default. Explicit rate changes still require confirmation from Enphase.
- Preserve EV charger status retry delays across Home Assistant restarts during an ongoing outage.
- Refresh the schedule editor once per batch of charger reads to avoid repeated processing on multi-charger sites.

### Changed

- Renamed the integration to **Energy Manager for Enphase** and refreshed the light and dark artwork. Existing installations keep their configuration and entity IDs.
- Charger entities now use **IQ EV Charger** as the device name when Enphase supplies neither a name nor a model.

## v5.8.8 - 2026-12-23

### 🐛 Bug fixes

- Heat pump inventory, operating status and energy reads can recover from an expired or rejected HEMS bearer using a valid stored access token for the same account. Event history no longer reports false authentication recovery. Diagnostics now show credential selection and expiry status without exposing tokens. (#1117)
- Keep charger status and cloud read retries staggered during prolonged Enphase outages. Longer retry delays requested by Enphase still take precedence. (#1119)
- Log a warning when EV charger status becomes unavailable after a server error, including the HTTP status and next retry time. Log recovery at info level with the outage duration and failed request count when available. (#1118)
- Retry the main cloud refresh within five minutes during outages unless a longer slow polling interval or Enphase retry delay applies. Repeated individual schedule read failures slow polling and log one warning per affected charger until recovery. Shared scheduler outages still pause all chargers. (#1120)
- Keep eligible read-only EV charger readings available from the charger summary during status server errors. Expire stale connectivity, health and phase readings and preserve the existing restrictions on charger commands.
- Verify the active gateway through Activation v4 when the dashboard returns a server error. This lets Export Limit recover without a cached reading when both the gateway and settings can be verified.
- Preserve the last verified Export Limit across restarts for up to ten minutes from verification. Stale readings disable the dropdown. IQ Gateway Update Status shows read failures and retry times. Automatic retries now wait at most five minutes unless Enphase requests longer.
- Prevent delayed grid imports from inflating Grid and Consumption Power with 15-minute averaging enabled. When other meters indicate grid demand during a stall, Grid Power and zero Consumption Power estimates show **Unknown** until readings recover. (#1072)
- Supported IQ EV Chargers now check for Automatic Phase Switching changes made in the Enphase app on the first normal poll after five minutes. The default charge level retains its hourly refresh interval. (#1110)

## v5.8.7 - 2026-12-21

### ✨ New features

- The IQ EV Charger **Schedule** select now lists the charger's schedules, except Enphase-managed off-peak ones, in its **Schedules** attribute, with times, days, current and whether the schedule is enabled. Automations can follow the schedules set in the Enphase app, which the option labels alone could not show. The attribute is `null` until the first schedule read.

### 🐛 Bug fixes

- Fixed App Authentication becoming unavailable when a charger repeats the confirmed value in its request field. Automatic Phase Switching now uses the Enphase site country for discovery and refreshes feature flags when that country becomes available or changes. ([Discussion #814](https://github.com/barneyonline/ha-enphase-energy/discussions/814))
- Reduce Grid and Consumption Power spikes when delayed grid import catches up after other site meters have already recorded demand. (#1072)
- Restore Export Limit readings when Enphase returns HTTP 404 by checking the site configuration against the active gateway. A reported zero slew rate requires a saved or explicit positive rate for changes. Diagnostics identify failed HTTP reads.
- Home Assistant now logs connection outages for an established site weather entity at the info level. Other weather errors keep their existing severity.
- The Marketplace listing now skips the duplicate installation link and instructions while keeping sign-in and version requirements visible.
- Cache successful diagnostic power reads for five minutes and ignore pending reads when the integration stops. This leaves the Production Power sensor’s update interval unchanged.
- IQ Gateway firmware polling now honors Enphase's longer retry delays after a failed request.
- Solar array sensors reuse inverter membership and keep the expiry timer for unchanged power readings.

## v5.8.6 - 2026-12-19

### 🐛 Bug fixes

- Fixed IQ Battery power readings expiring when Enphase repeatedly moves energy between directions while the charge or discharge total advances. Diagnostics now identify which counters decreased and how the integration handled the correction. (#1096)
- Fixed a false Degraded status that could appear 30 minutes after a successful IQ Gateway inventory read. The integration now checks for updated gateway reports every 10 minutes during normal polling. (#1094)
- Enphase switches now keep the requested position while waiting for confirmation, including Automatic Phase Switching. Automations that need to confirm charging has started should use charging status or measured power. ([Discussion #814](https://github.com/barneyonline/ha-enphase-energy/discussions/814)) (#1095)

## v5.8.5 - 2026-12-18

### ✨ New features

- Use **Automatic Phase Switching** on supported three-phase IQ EV Chargers. The switch shows the confirmed setting while **Update Status** tracks pending changes. (#1091)

### 🐛 Bug fixes

- IQ Gateway firmware now shows **Up to date** when Enphase confirms the installed version is current and the firmware catalog has no applicable release. (#1090)
- IQ Battery directional energy sensors continue counting verified daily readings across restarts and gaps in older data. They retain the last verified totals when current readings are incomplete and show **Unknown** until the first verified reading. (#1090)

## v5.8.4 - 2026-12-17

### Cloud reliability

- Show outages, recovery, overdue readings and retry times on **Service Status**. The existing degraded-service Repairs setting also covers prolonged outages. (#1088)
- Retry temporary server and connection failures sooner, stagger recovery reads and limit how long event requests can delay other updates.
- Block battery changes that depend on failed settings or schedule reads until those reads recover.
- Keep verified battery energy totals visible with a stale marker. Show Unknown for expired microinverter and array measurements and unverified clear alarm states. Flag prolonged unconfirmed export limits in **Update Status**.

### 🐛 Bug fixes

- Retry an unconfirmed **Export Limit** change from the IQ Gateway dropdown by selecting the same option again. The saved settings must match. Both the dropdown and admin actions allow repeated retries with a fresh gateway check and at least ten minutes between attempts. Longer Enphase cooldowns still apply. (#1087)

## v5.8.3 - 2026-12-17

### Service monitoring

- Show availability, recent incidents and individual probe results for Enphase cloud services. Site checks continue when charger discovery fails, and rate-limited probes honour retry delays. (#1085)

### 🐛 Bug fixes

- Keep active Enphase retry delays across Home Assistant restarts and integration reloads. Manual refresh still lets you retry early. (#1082)
- Allow one explicit retry of an unconfirmed **Export Limit** request after ten minutes. The Set and Disable actions verify the original request and fresh gateway settings before resubmitting.
- Confirm IQ EV Charger schedule saves when Enphase recalculates the reminder time or clears the schedule source. This lets you make another edit without waiting ten minutes when the saved settings match. (#1080)

## v5.8.2 - 2026-12-15

### 🐛 Bug fixes

- Keep recent **Export Limit** and **Charger Authentication** readings visible during brief service interruptions. The sensors flag stale readings and stop showing them ten minutes after the last successful read. **App Authentication** changes require a successful settings read within the last five minutes.
- Prevent **Microinverter Connectivity Status**, **Reporting Count** and **Last Reported** from briefly becoming unavailable between device and inverter refreshes.
- Let directional IQ Battery power resume from verified readings today when older daily readings are missing or inconsistent. Cumulative energy totals remain protected. Site energy diagnostics now identify the affected day and counter when available.

## v5.8.1 - 2026-12-14

### ✨ Changes

- Rename the EV charger **Set Amps** sensor to **Current Amps**. Green and Smart modes now show **Unknown** with a mode-specific icon while Enphase manages charging. Existing entity IDs and history are preserved.

### 🐛 Bug fixes

- Retry site energy, battery, tariff and inverter reads sooner after a brief connection loss, so affected entities can recover on the next poll after 30 seconds. (#1072)
- Resume counting new site energy after an upgrade when Recorder confirms that the restored total was already present before midnight. Site energy diagnostics now show the gap to the source and any remaining hold.
- **Update Status** now clears failed control requests after ten minutes. For example, trying to start charging while unplugged no longer leaves the charger showing **Failed** indefinitely. Clearing the failure does not trigger a retry.
- Omit the saved current when a Start Charging retry follows a switch to Green or Smart mode.
- Refresh EV charger Smart and Green options when Enphase confirms a System Profile change, without waiting for the five-minute charge mode cache to expire.

## v5.8.0 - 2026-12-13

### 🚧 Breaking changes

- **Upgrade Home Assistant to 2026.12.0 or newer before installing Enphase Energy 5.8.0.** (#1064)

### ✨ New features

- Start a **Live Power** session to see power flow between solar, home, grid, batteries and EV chargers on the bundled dashboard card. Metered IQ Gateway sites work with or without batteries. Sessions end automatically. (#1045, #1060, #1063)
- Change the system profile from the card and see whether Enphase confirmed the change. The card also shows PowerMatch, battery microinverter counts and vehicle connection states when available. (#1045, #1065)
- Turn on **Enable MQTT Readings** for shared snapshots between live sessions. This option is off by default. Cloud polling remains available as a fallback. IQ EV Charger Power uses MQTT watts when available and an energy-based estimate otherwise. (#1045)

### 🔧 Improvements

- Follow simultaneous power flows with colour-coded arrows and whole-watt readings. The card stays in place as readings and flow directions change. (#1060, #1065)
- See pending selections for Export Limit, System Profile and Charge Mode while read-only sensors continue to show confirmed values. (#1054)
- Reuse eligible site MQTT connections and show gateway battery mode and generator relay status on Battery Mode and Grid Mode when available. (#1063)
- Keep other entities updating while hourly microinverter diagnostics run in the background. (#1067)

### 🐛 Bug fixes

- Require confirmed Manual Charging before IQ EV Charger auto-resume to protect Enphase schedules. Explicit **Start Charging** remains available. (#1051, #1055)
- Stop retrying superseded or rate-limited charger commands. Preserve connector and current choices across retries and remember only accepted currents. (#1061)
- Preserve unsaved schedule edits, disabled charger schedules, battery time zones and the Charge from Grid schedule status entity. Creating a schedule no longer overwrites one with matching times. (#1061)
- Keep import and export rates active through the final minute of PG&E EV2-A periods, including 23:59. Shorter periods take priority over all-day rates, followed by untimed fallbacks. (#1052, #1068)
- Restore seasonal off-peak tariff rates, handle daylight saving changes and expire dated export prices at local midnight. Keep distinct day groups and reject invalid or conflicting tariff periods. (#1053, #1061)
- Verify site access before replacing credentials. Preserve device selections during partial discovery and keep the configured polling interval. (#1061)
- Back off after MQTT rate limits and keep site readings available when combined charger and site requests repeatedly fail. (#1059)
- Keep site energy totals advancing after Enphase corrects historical readings without counting a recovery in earlier days as new energy. (#1066)
- Preserve Grid Profile retry deadlines across restarts and retry failed Grid Mode reads after cooldown so Cloud Service Status can recover. Report available read-only AI Optimisation battery switches correctly in diagnostics. (#1067)

### 🔄 Other changes

- Restore automatic pull request assignment using the Tests workflow, including for contributions from forks.
- Consolidate sensor handling and update the pinned setup-uv GitHub Action to 10.4.2. (#1050, #1064)

## v5.8.0b2 - 2026-12-12

### 🔧 Improvements

- Redesign the Live Power card with a colour-coded power flow diagram, directional arrows and moving dots. Show concurrent solar, grid and battery supplies on separate lines, with charge, profile and charger details alongside the readings. (#1060)

### 🐛 Bug fixes

- Keep the Live Power card from jumping while scrolling when power changes direction, Grid Mode arrives late or charger readings refresh. (#1060)
- Stop retrying superseded or rate-limited charger commands. Keep the requested connector and charging level on each attempt, and only remember a current the charger accepted. Omitted levels stay automatic in service calls and device actions. Unsupported explicit levels are rejected. (#1061)
- Keep unsaved battery and charger schedule edits during refreshes. Creating a schedule no longer targets an existing schedule with matching times. Editing a disabled charger schedule keeps it disabled. (#1061)
- Preserve the battery schedule time zone when changing a limit, and retain the site’s Charge from Grid schedule status entity during registry cleanup. (#1061)
- Verify access to the configured site before replacing credentials. Keep selected device categories during partial discovery and preserve the setup polling interval until explicitly changed. (#1061)
- Keep separate tariff day groups when their IDs are omitted, reject invalid times, fractional billing intervals and conflicting day groups, expire dated export prices at local midnight, and update rates across daylight saving changes. (#1061)
- Back off scheduled MQTT reads after rate limits, including responses without Retry-After, while retaining any readings already received. Temporarily use site-only MQTT when combined site and charger reads repeatedly fail, and avoid decoding readings already collected for the current sample. (#1059)

## v5.8.0b1 - 2026-12-11

### ✨ New features

- Add **Live Power** and an optional bundled dashboard card for metered battery sites. A session updates the five existing site power and charge sensors from one frame and ends automatically. The default-off **Enable MQTT Readings** option reads one shared MQTT snapshot at the active polling interval between live sessions, with cloud fallback. Grid Mode uses the shared relay state when available during both live sessions and scheduled MQTT readings. (#1045)
- Show PowerMatch and battery microinverter counts from the shared MQTT frame on the Live Power card, alongside the existing system profile, grid mode, and vehicle connection states. (#1045)
- Use IQ EV Charger MQTT charging watts for the existing Power sensor and Live Power card when available, with the energy-based estimate as fallback. (#1045)

### 🔧 Improvements

- Show requested Export Limit, System Profile, and Charge Mode selections while changes are pending. The read-only sensors continue to report confirmed values. (#1054)

### 🐛 Bug fixes

- Require confirmed Manual Charging for IQ EV Charger auto-resume to prevent overriding Enphase schedules. Explicit **Start Charging** actions remain available. (#1051, #1055)
- Keep Current Import Rate and Current Export Rate available for seasonal time-of-use tariffs whose seasons also include an off-peak value, such as PG&E EV2-A. The season's off-peak value now applies only when no day-group period covers the current time. (#1053)

### 🔄 Other changes

- Update the pinned setup-uv GitHub Action to 10.4.2. (#1050)

## v5.7.3 - 2026-12-05

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Restore recent verified directional IQ Battery power readings after Home Assistant restarts, so the Energy Dashboard can use them while waiting for the next sample. Restored readings retain their original freshness deadline. (#1047)

### 🔧 Improvements

- Show Enphase power, battery, and charger readings earlier at startup by loading history after entity warmup. (#1046)
- Recreate known entities sooner on manual reload. Recent charger readings can appear while controls wait for fresh status. (#1046)
- Skip redundant entity updates and full charger history copies during startup warmup. (#1048)
- Reuse one parsed daily battery report for directional energy and power. (#1048)

### 🔄 Other changes

- Include startup entity readiness and reload teardown timings in diagnostics. (#1046)

## v5.7.2 - 2026-12-04

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Suppress the **Battery profile sources disagree** Repair during active Storm Alerts. If the sources still disagree after the alert ends, the warning requires another ten minutes of disagreement. (#1041, #1042)
- Show the four directional Battery Power sensors as soon as they are enabled. They show **Unknown** while waiting for their first verified readings. (#1043)

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## v5.7.1 - 2026-12-03

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Show the effective EV charging reserve and battery charge and discharge switch states during AI Optimisation. Block edits to these settings before sending them to Enphase. (#1037)
- Keep Current Grid Profile readable from verified Enlighten Settings during an Activation outage. Grid Profile discovery uses the current Enlighten reference and catalog routes. (#1039)
- Read Export Limit directly from the verified active gateway. Check Enlighten's editable form before submitting a change, so an unavailable legacy Activation check does not block the control. (#1039)
- Let the Enphase Grid Profile write endpoint decide access for confirmed changes with verified gateway metadata when legacy installer status is inconclusive. (#1039)
- Honor Enphase's Retry-After deadline. If Enphase asks the integration to wait after an Export Limit write was sent, keep the request unconfirmed and defer readback. (#1039)
- Send a Grid Profile request once and keep it pending until Enphase confirms the exact profile on the same gateway. (#1039)

### 🔧 Improvements

- Show request status in the System Profile and Restrict Battery Discharge Schedule control details. The displayed profile and schedule state continue to follow polling. (#1038)
- Confirm System Profile changes sooner on MQTT-capable sites by using a matching BatteryConfig message to trigger one fresh Profile read after a stale initial refresh. (#1038)

### 🔄 Other changes

- None

## v5.7.0 - 2026-11-29

### ✨ New features

- Add four opt-in IQ Battery power sensors for the Home Assistant 2026.12 Energy Dashboard. They estimate power from the grid and solar into the battery, and from the battery to the home and grid using Enphase cloud data. Turn them on under **Features → Device Features → Enable Directional Battery Power**. The sensors appear after the integration verifies a measurement window and support **Use 15-minute Power Average**. (#1031, #1032)

### 🐛 Bug fixes

- Restore Battery Reserve editing on supported AI Optimisation sites when Enphase locks the discharge schedule and explicitly exposes the reserve control. (#1035)
- Keep all four directional Battery Energy sensors available when Enphase corrects a verified lifetime report. An affected sensor holds its last published total until the corrected counter catches up, preserving Home Assistant energy statistics. (#1034)
- Keep the last verified readings on the four directional Battery Power sensors while an Enphase correction resets their measurement window. The readings retain their original timestamps and expire at the usual freshness deadline. (#1034)
- Update Battery Reserve request status from Enphase’s MQTT profile-change response stream on supported sites. Reserve values still follow normal polling, and an explicit failure opens Repairs immediately. Locked AI Optimisation edits and sites without MQTT retain the existing write and readback behavior. (#1025, #1033)

## v5.6.0 - 2026-11-28

### 🚧 Breaking changes

- None

### ✨ New features

- Add four lifetime energy sensors to the IQ Battery device on supported sites. They measure energy from the grid and solar into the battery, and from the battery to the home and grid. Use all four together in the Home Assistant 2026.12 Energy Dashboard. The sensors are enabled by default and can be turned off under **Features → Device Features → Enable Directional Battery Energy**. (#1029)

### 🐛 Bug fixes

- Honor Enphase session-history cooldowns for queued reads and preserve longer Retry-After deadlines. (#1027)
- Keep the last valid battery reserve reading when Enphase omits the reserve or returns an unusable value. If an edit is still unconfirmed after ten minutes, use **Check again** in Home Assistant Repairs. (#1025, #1028)

### 🔧 Improvements

- Share overlapping session-history reads and reuse complete System Events calendar ranges. (#1027)
- Reduce System Events processing for large payloads, Repairs, and diagnostic sensor updates. (#1027)

### 🔄 Other changes

- Add a CI compatibility test for newer Home Assistant versions alongside the pinned minimum-version suite. (#1026)

## v5.5.0 - 2026-11-26

### 🚧 Breaking changes

- None

### ✨ New features

- Add a Home Assistant Repairs warning when Enphase continues to report a pending battery profile after Storm Guard opt-out, while live battery status shows Self-Consumption. **Check again** refreshes both readings and clears the warning when they confirm recovery. (#1019)

### 🐛 Bug fixes

- None

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## v5.4.1 - 2026-11-26

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Refresh the EV charger's selected charge mode even when charger status contains schedule window information. (#1020)

### 🔧 Improvements

- None

### 🔄 Other changes

- Update the `setup-uv` GitHub Action from 10.3.3 to 10.4.0. (#1018)

## v5.4.0 - 2026-11-22

### 🚧 Breaking changes

- Require Home Assistant `2026.11.0` or newer (Python `3.14`+).

### ✨ New features

- Support native Home Assistant targets and exclusions in charger schedule sync and tariff actions. A site or config entry can narrow a tariff rate selection across sites.

### 🐛 Bug fixes

- Keep empty lifetime-energy responses on the normal retry interval while preserving the age of the last accepted data.
- Finish unloading the config entry after cancellation or a cleanup error so Home Assistant can load it again.
- Stop pending charger status, startup EVSE, and device inventory reads after unload. Discard late results and errors before they can change caches, auth Repairs, or retry timers.

### 🔧 Improvements

- Reuse per-channel lifetime-energy totals across calculations.
- On Home Assistant 2026.12 and newer, log charger-status outages at info level when Enphase cannot be reached.
- Hide the manual Slew Rate in Export Limit Defaults using Home Assistant's conditional field.
- Show the one-time code field and archived-entity option after their confirmation checkboxes are selected. Show Forget Password when Enphase credentials or the remember-password setting are stored.
- Support excluding individual charger devices from area targets in charging actions. Charging and schedule sync skip non-chargers reached through a group.
- Report platform unload failures using Home Assistant's translated error and keep the integration runtime active for platforms that remain loaded.
- Keep ignored battery and export-limit Repairs through reloads and clean up
  legacy repairs when their config entry is removed.
- Preserve site-sensor freshness timers, listeners and restored history when
  entity IDs are renamed.

### 🔄 Other changes

- Use the built-in Home Assistant Marketplace in the installation guide.
- List Enphase Energy under Solar & Batteries and EV Charging in the Marketplace catalog.
- Run development and CI tests against Home Assistant `2026.11.0` and its matching `pytest-homeassistant` plugin.
- Bump the integration manifest version to `5.4.0`.

## v5.3.1 - 2026-11-14

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Prevent config-entry reloads from hanging when schedule startup overlaps an options or setup-time data update. (#1010)
- Update Charger Status, Electrical Phase, and Storm Guard as soon as their cloud data is loaded after a Home Assistant restart. (#1006)
- Show the reported EV charger Gateway connectivity state even when the charger report is older than 15 minutes. (#1006)
- Recognize definitive Export Limit write rejections even when the installer response body stalls. (#1009)
- Let automatic controllers bind Export Limit commands to the original gateway and reject a replacement observed before submission. (#1009)
- Verify the active gateway inventory before showing Export Limit settings or confirming requests, including when installer settings return one gateway. Retry failed confirmation saves on a later poll. (#1009)
- Let Energy Planner acknowledge an expired Export Limit intent after Enphase verifies that the original gateway was replaced. (#1009)
- Honor provider retry deadlines for Export Limit readback, including after a write. Retry the first Grid Profile probe after Activation throttling and isolate listener errors from Export Limit writes. (#1011)

### 🔧 Improvements

- Reuse Export Limit permission checks for up to five minutes during background polling and revalidate them when the Activation session changes. (#1011)
- Reduce repeated Consumption Power updates and discovery metadata processing. Share overlapping diagnostic power reads. (#1011)

### 🔄 Other changes

- Bump the integration manifest version to `5.3.1`.

## v5.3.0 - 2026-11-13

### 🚧 Breaking changes

- Production Power now uses changes in Site Solar Production’s lifetime energy to calculate an average between reports. Its entity identity is preserved. On upgrade, cached readings from the previous cloud power endpoint are discarded and two valid energy observations are required before power is available. Production Power becomes unavailable when its source timestamp is unchanged for 30 minutes, including overnight. (#934, #993)

### ✨ New features

- Add a Gateway Connectivity diagnostic binary sensor for each EV charger. It reports unknown when telemetry is missing, stale or conflicting, and includes gateway counts plus connection-event, charger-report and cloud-receipt timestamps. (#1002)

### 🐛 Bug fixes

- Reject malformed, future-dated and regressed lifetime-energy reports without overwriting accepted counters or refreshing cache age. Keep normal request throttling for rejected reports and isolate invalid optional HEMS timestamps from primary energy updates. (#993, #1004)
- Make rolling site power more reliable across counter resets, source changes and restarts. Require a new energy increment to confirm extreme readings, and switch to fresh consumption-energy data when the last valid power balance expires. (#999, #1004)
- Back off repeated site-energy and EV charger timeseries failures while retaining accepted readings, honor longer retry deadlines for optional HEMS reads, and share overlapping charger requests. Bound charger daily timeseries caches to three dates and clean up retired charger data. (#996)
- Allow Energy Planner to recheck Export Limit write authority immediately before the cloud request is sent. Preserve pending intent until cleanup is acknowledged and wait for in-flight Export Limit transactions before reloading. (#1003)

### 🔧 Improvements

- Add **Use 15-minute Power Average** in Polling settings, disabled by default. When enabled, use elapsed-time-weighted energy readings for Production, Grid and Battery Power, and use matching windows for the Consumption Power balance. The consumption-energy fallback is also averaged. (#999)

### 🔄 Other changes

- Restore Codecov reporting, correct fork PR coverage attribution and validate Codecov 7.1.1 against selected runs. (#991, #995, #997)
- Add a reusable managed cloud development environment based on the pinned Docker test stack. (#992)
- Update the pinned checkout action to 7.0.1. (#998)
- Bump the integration manifest version to `5.3.0`.

## v5.2.5b2 - 2026-11-10

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Confirm extreme averaged Consumption Power before publishing it, retain accepted readings and their expiry during quarantine, and discard unsafe restored averages.
- Reseed smoothed Grid and Battery Power when a contributing energy channel first appears, so its lifetime total cannot become a false power spike.
- Preserve the next averaging interval after an extreme power reading passes confirmation on large sites.
- Preserve the first accepted energy interval after a counter reset or source change when 15-minute power averaging is enabled, including a restart immediately after a source reseed. Restored points retain source-identity validation and the first live counter-reset checks.
- Keep Polling saves live when the new power-averaging option remains disabled; reload only when its effective value changes.
- Discard malformed or unsafe averaging restore data without failing sensor setup, and apply extreme-power confirmation to the calculated average as well as the raw interval.
- Ignore untagged legacy power readings when enabling smoothing, so cached estimates from the previous calculation mode cannot appear as rolling averages.
- Back off repeated site-energy and EV charger timeseries fetch failures while retaining accepted readings, and honor longer provider retry deadlines for optional HEMS lifetime reads.
- Share overlapping charger timeseries and summary acquisitions, including forced reads, without suppressing later sequential refreshes or accepting invalidated results.
- Bound EV charger daily timeseries caches to three dates and remove retired charger records and cached reads during runtime cleanup.

### 🔧 Improvements

- Add **Use 15-minute Power Average** to Polling settings, disabled by default. When enabled, smooth Production, Grid and Battery Power with elapsed-time-weighted cumulative-energy windows and require matching windows for the Consumption Power balance. Smooth the consumption-energy fallback as well; preserve the original calculations when disabled. Other power sensors and energy counters are unchanged.

### 🔄 Other changes

- Correct Codecov attribution for fork pull requests and add selected-run validation for Codecov 7.1.1. (#995, #997)
- Update the pinned checkout action to 7.0.1. (#998)
- Bump the integration manifest version to `5.2.5b2` for beta testing.

## v5.2.5b1 - 2026-11-06

### 🚧 Breaking changes

- Production Power now reports an average derived from Site Solar Production's lifetime-energy feed, matching Grid/Battery Power, instead of the `get_latest_power` reading. Its entity identity is preserved. Old latest-power cache values are discarded on upgrade; two energy observations are required to calculate a new estimate, and unchanged overnight source timestamps follow the shared 30-minute expiry.

### ✨ New features

- None

### 🐛 Bug fixes

- Use the existing `solar_production` energy flow for Production Power to avoid publishing the inaccurate daytime `get_latest_power` measurements reported in #934. Reuse Grid/Battery Power's timing, reset, outlier and restart safeguards; retain the raw endpoint only for diagnostics.
- Ignore regressed source timestamps in the shared Production/Grid/Battery power calculation so older responses cannot publish a false zero or distort the next averaging window.
- Let the first valid energy report seed an uninitialized power sensor even when its source time predates a synthetic startup placeholder; retain regression guards for real and rejected restored histories.
- Preserve newer accepted power when replayed cloud reports are older than a saved reading whose calculation baseline is absent; resume calculation once the source catches up.
- Reject non-finite lifetime-energy buckets and default non-finite reporting intervals so malformed cloud data cannot poison the production baseline or turn valid generation into zero watts.

### 🔧 Improvements

- None

### 🔄 Other changes

- Restore usable Codecov coverage reports and verify that coverage and test results are processed for the correct validation run. (#991)
- Add a reusable managed cloud development environment using the pinned Docker test stack. (#992)
- Bump the integration manifest version to `5.2.5b1` for beta testing.

## v5.2.4 - 2026-11-03

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Keep Production Power available when Enphase successfully repeats a residual 2 W dusk sample overnight. Preserve its reported watts and timestamp, source-based expiry for larger readings, and expiry after failed or invalid polls. (#988)

### 🔧 Improvements

- None

### 🔄 Other changes

- Maintain source-repository validation, issue-label coordination, and required merge checks; keep the pytest check name consistent across skipped and running validation.
- Build deterministic candidate packages with checksum and source-provenance evidence, and isolate coverage reporting from candidate test execution.
- Update the pinned setup-uv action to 10.3.3. (#986)

## v5.2.3 - 2026-10-31

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Ignore truncated MQTT packets whose remaining-length field is incomplete.
- Release HEMS inventory and heat-pump runtime retry delays when their authentication backoff is cleared, expires, or recovers, so normal polling can resume without waiting for the previous pause. (#975)
- Resolve battery activity names within their own config entry, avoiding ambiguous names and the deprecated Home Assistant device-registry lookup.

### 🔧 Improvements
- None

### 🔄 Other changes
- Require 100% integration statement and branch coverage in CI, with regression tests for malformed responses, optional capabilities, stale caches, and concurrent task cleanup.
- Refresh the README with light and dark banners matching the wiki artwork, new Home Assistant screenshots in both themes, a key features overview, a direct HACS link, a compact gallery, expandable device and feature details, and visible project badges at the bottom.
- Classify the integration under Energy for Home Assistant Marketplace discovery.
- Skip full integration tests on pull requests limited to descriptive manifest metadata or version bumps while retaining hassfest, HACS, lint, and quality checks. Validate classifier and test-workflow changes with the script suite; runtime changes still run the full integration suite.
- Capture runtime warning logs in CI, restrict Codecov uploads to generated reports, and make the HACS source-image platform explicit.
- Treat the known absence of an optional EV charger firmware documentation source as informational while retaining warnings for unverifiable history and preserving cached data for source regressions.
- Track the latest hassfest metadata validation rules independently of the minimum supported Home Assistant runtime.
- Bump the integration manifest version to `5.2.3`.

## v5.2.2 - 2026-10-26

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Send and read back the explicit empty Savings subtype when Use Battery After Peak Hours is off, allowing authoritative readback to confirm the change. (#972)
- Accept decimal IQ EV Charger Default Charge Level readback such as `10.0` so successful current changes can confirm. (#959)
- Treat non-finite IQ EV Charger current readback as unset so malformed values cannot block current changes or erase the last confirmed value during a pending write.

### 🔧 Improvements
- None

### 🔄 Other changes
- Update compatible development dependencies and limit local pins to repository-managed dependencies while preserving the minimum Home Assistant test stack. (#967, #969)
- Update `astral-sh/setup-uv` from `10.3.0` to `10.3.2` in CI workflows. (#970)
- Bump the integration manifest version to `5.2.2`.

## v5.2.1 - 2026-10-25

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Keep service-status probes and report generation running when a remote server closes the connection without a response.
- Compare battery reserve writes with the confirmed displayed value so repeating a pending target reaches the normal conflict guard or retry path instead of silently returning. (#960)
- Expose local and cloud pending state, requested reserve, and the owning control update status on Battery Reserve, and identify its BatteryConfig source so automations can distinguish outstanding intent from readback. The reported cloud/gateway reserve mismatch remains under investigation. (#960)
- Keep the IQ EV Charger Default Charge Level numeric after changes by prioritizing configuration readback over summary data and retaining the last confirmed current while numeric readback is pending. (#959)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bump the integration manifest version to `5.2.1`.

## v5.2.0 - 2026-10-24

### 🚧 Breaking changes
- Require Home Assistant `2026.10.0` or newer (Python `3.14`+).

### ✨ New features
- None

### 🐛 Bug fixes
- Normalize live battery "Savings Mode" readings so the Savings profile displays correctly, its after-peak control remains available, and profile writes confirm, while preserving AI Optimisation selections. (#952)

### 🔧 Improvements
- Use Home Assistant's target-selection API directly and avoid repeated target expansion while resolving service devices and sites.
- Remove obsolete service-target, device-ownership, and polling-interval compatibility paths and their unused tests.
- Remove 31 unused coordinator forwarding methods and the redundant device-lookup wrapper.
- Restore Production, Grid, Battery, and Consumption Power immediately after a short Home Assistant restart using the last two accepted readings and their original freshness deadlines. Keep validated calculation baselines separate from startup placeholders and cached display values.
- On Home Assistant 2026.11 and newer, hide the manual Slew Rate in Export Limit Defaults while Restore Slew Rate is checked. Older supported versions keep the existing form; restoring still clears the override after fresh gateway readback.

### 🔄 Other changes
- Run the full CI suite on the pinned Home Assistant `2026.10.0` stack and remove the duplicate minimum-version environment and compatibility job.
- Update pinned hassfest validation to Home Assistant `2026.10.2` and HACS validation to Home Assistant `2026.10.0`.
- Bump the integration manifest version to `5.2.0`.

## v5.1.5 - 2026-10-23

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Preserve the original freshness of retained Grid/Battery Power after rejected calculations or source reseeds so Consumption Power cannot treat old watts as fresh. Ignore incomplete source placeholders and report cached upstream inputs.
- Keep coordinator outage deadlines separate from accepted power-source clocks so polling recovery restores still-fresh readings, and discard out-of-range restored power history without failing entity setup.
- Recover Grid/Battery Power after an initial rejected or reseeded calculation without requiring a reload or a previously accepted reading.
- Prevent stale or future-dated responses from changing Grid/Battery Power calculation baselines and distorting the next valid reading.

### 🔧 Improvements
- Include the current power-balance blocking source/reason and effective contributing freshness clocks in consumption diagnostics, separately from historical consumption-bucket rejections.

### 🔄 Other changes
- Bump the integration manifest version to `5.1.5`.

## v5.1.4 - 2026-10-21

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Preserve charger-specific Smart/Green choices during Manual or Scheduled charging so saved Charge Mode automations remain valid, without rewriting Smart requests to Green.

### 🔧 Improvements
- None

### 🔄 Other changes
- Validate bundled brand images instead of retired Home Assistant brands repository/CDN URLs, preserving the existing CI command-line flag.
- Update `astral-sh/setup-uv` from `10.2.0` to `10.3.0` in CI workflows. (#945)
- Bump the integration manifest version to `5.1.4`.

## v5.1.3 - 2026-10-18

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Redact EV charger profile UUIDs, scheduler-mode identifier keys, and cached schedule serials from downloaded diagnostics while preserving mode entries and cache list length.
- Add bounded session-only VPP token renewal when no usable credential remains. Preserve the no-password-login protection; valid-token Grid Services rejection still does not renew credentials.
- Preserve VPP renewal Retry-After delays on authentication failures and redirects, including when credentials change during a request.
- Discard late VPP renewal credentials after runtime retirement so reloads cannot persist stale credentials or start new Grid Services requests. Skip late cooldown writes after entry removal.
- Retry a VPP HTTP 401 once with a distinct, unexpired token for the same account when available, without login or credential mutation. Honor HTTP 401 Retry-After before any retry.
- Report VPP renewal suspension only for the current credentials so explicit replacements do not appear blocked by a previous session rejection. Preserve the existing retry deadline.

### 🔧 Improvements
- Include credential-free VPP session-renewal attempt time, HTTP status, outcome, skip/suspension reasons, and next retry time in diagnostics.

### 🔄 Other changes
- Pin the HACS validator image and its Home Assistant runtime to the verified 2026.9 stack while 2026.10 execution remains paused.
- Bump the integration manifest version to `5.1.3`.

## v5.1.2 - 2026-10-17

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Preserve the cached registry metadata fast path with Home Assistant 2026.11's dataclass-based DeviceInfo while retaining dictionary support for older versions.

### 🔧 Improvements
- Add credential-free, request-time VPP diagnostics for the selected credential source, candidate expiry/eligibility, account matching, and retained-candidate exclusion. This supplies evidence for authorization failures without changing authentication or claiming to resolve HTTP 401.

### 🔄 Other changes
- Pin hassfest validation to a verified Home Assistant 2026.9.2 image digest and assert its version before validation while 2026.10 execution remains paused.
- Bump the integration manifest version to `5.1.2`.

## v5.1.1 - 2026-10-15

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Select VPP credentials from a same-account live manager token before stored credentials, prevent a retained jar token from overriding explicit credential updates, reject known-expired JWT candidates, and preserve HTTP 401 in sanitized family diagnostics without password refresh or whole-entry reauthentication.
- Reject production samples timestamped more than 60 seconds ahead of receipt, including prematurely accepted restored readings. Preserve the previous valid reading's expiry and expose the rejection in sanitized diagnostics/debug logs.
- Restore a recent Consumption Power balance after Home Assistant restarts while cloud power inputs warm up. Preserve the original sample timestamp and 30-minute expiry, and keep the cached reading separate from cumulative-energy baselines.
- Preserve a still-valid Consumption Power balance when numeric source states become stale, and carry Grid/Battery Power's oldest contributing flow deadline into its cached balance.

### 🔧 Improvements
- Align cloud production, grid, battery, consumption and heat-pump power with a 30-minute freshness limit. Apply the same limit to individual battery charge alongside aggregate charge and available energy/power; retained consumption readings now expire from their contributing sample timestamps.

### 🔄 Other changes
- Use Home Assistant's storage test helper for consumption restart coverage and keep runtime CI validation on the pinned Home Assistant `2026.9.0` environment while `2026.10` testing is paused. Run runtime checks when minimum-version dependencies change. (#936)
- Bump the integration manifest version to `5.1.1`.

## v5.1.0 - 2026-10-11

### 🚧 Breaking changes
- None

### ✨ New features
- Add Storm Alert Opt-In on IQ Gateway for unexpired opted-out advisories, with confirmation of each targeted alert.
- Add a Repair for persistent disagreement between Enphase configuration and battery status, offering fresh checks and an explicitly confirmed profile retry with the displayed reserve.

### 🐛 Bug fixes
- Render the automated missing-diagnostics issue comment with proper paragraphs and lists instead of literal newline escapes (#922).
- Fix the EV charger Charging binary sensor remaining on when the vehicle suspends charging while still plugged in. Use actual charging telemetry instead of the charging control state, including while a Start request is awaiting confirmation.
- Keep Production Power available when Enphase successfully repeats a near-zero overnight sample, while still expiring failed or invalid reads. Allow a 20-minute production freshness window to prevent dropouts at a 15-minute sample boundary (#923).

### 🔧 Improvements
- Add sanitized Production Power debug samples with source and receipt times to investigate cloud values that change within the same timestamp (#923).
- Explain that Storm Alert opt-out can leave Full Backup active and may require a manual System Profile change. Correct the API documentation's assumption of automatic restoration.

### 🔄 Other changes
- Simplify the README feature and device summaries and remove the Screenshots, Descriptive Activity entries, and battery use for EV charging beta sections.
- Update `multidict` from `6.7.1` to `6.9.1` in both pinned Docker validation environments. (#931)
- Update the development and CI validation environment to Home Assistant `2026.10.0` with its matching test plugin and refreshed security dependencies, while retaining the Home Assistant `2026.9.0` minimum-version environment. (#932)
- Bump the integration manifest version to `5.1.0`.

## v5.0.1 - 2026-10-08

### 🚧 Breaking changes
- None

### ✨ New features
- Add beta support for site-level battery use for EV charging: retain existing battery-use switches and add a minimum battery percentage number with site-specific bounds and verified paired writes. Successful live validation on the maintainer’s system remains unavailable.

### 🐛 Bug fixes
- None

### 🔧 Improvements
- None

### 🔄 Other changes
- Simplify the README by removing the Cloud updates and recovery section and detailed control-update overview.
- Bump the integration manifest version to `5.0.1`.

## v5.0.0 - 2026-10-06

### 🚧 Breaking changes
- Remove legacy AC Battery discovery, sensors, sleep controls, and cloud polling. Existing AC Battery entities and empty device records are retired on upgrade; IQ Battery support is unchanged.
- Remove the EV charger Start Charging and Stop Charging button entities. Use the charger switch or the Enphase charging actions; automations using `button.press` on the retired buttons need updating. Retired buttons are removed without waiting for inventory refresh.
- Remove the Cancel Pending Profile Change button. Recover overdue battery System Profile changes through Settings → System → Repairs instead; automations using the retired button need updating.
- For users upgrading from a 5.0.0 beta, replace the central Control Update Status sensor in dashboards and automations with the owning device’s diagnostic Update Status sensor.

### ✨ New features
- Add installer Export Limit controls, disabled by default and enabled under Features → Advanced Features. Configure default watts and slew rate, enable or disable the limit from IQ Gateway Controls, or use automation actions with an optional slew rate. Control attributes expose saved defaults, and configuration diagnostics track pending and unconfirmed updates. Enable Export Limit supports both zero and nonzero limits.
- Add per-array Lifetime Energy and Current Power sensors under IQ Microinverters, using existing inverter readings with complete-member validation and power freshness expiry. Both remain independent of the individual inverter sensor switches when the account can access the required data.
- Add Total Array Size and Total Inverter Capacity diagnostic sensors with per-array capacity attributes for IQ Microinverters, discovered independently when the account can access their required data.
- Add Enphase Cloud Site information and Account access diagnostic sensors with site metadata and explicit account-role flags.
- Add diagnostic Update Status sensors to EV chargers, gateways (including system-controller controls), and battery systems, showing each device’s control progress and requested/confirmed values without additional cloud polling. Keep charger progress visible through cloud read failures and retain tariff-only diagnostics on Enphase Cloud when tariff controls are hosted there.
- Add a battery profile Repair flow after ten minutes without confirmation, offering fresh status checks and confirmed cancellation of the specific pending request.
- Add localized descriptive Activity entries for system events, service and cloud health, charger status, gateway and microinverter connectivity, battery status, Export Limit outcomes, and heat-pump SG Ready changes without changing entity states. Enable them in Configure → Notifications; the feature is disabled by default.

### 🐛 Bug fixes
- Serialize EV charger commands and supersede obsolete starts, retries, auto-resume, and amp-change restarts when newer charging intent arrives. Require an actual Start after an amp-change Stop even when charging telemetry has not caught up.
- Serialize competing schedule writes for each charger, preserve successful edits and deletions when older cloud reads finish later, and report rejected writes to Home Assistant. Handle expired authentication consistently across schedule writes.
- Keep the last valid schedules and session history when Enphase returns malformed or incomplete responses. Deduplicate overlapping session pages so daily charging energy is not counted twice.
- Prevent scheduler option changes from replacing newer charger telemetry with an older snapshot. Preserve the discovered charger list across settings reloads so retired chargers from the original configuration do not reappear.
- Prevent retired entry runtimes and writes completing during unload from publishing late updates or restarting polling, tariff reconciliation, or scheduler work.
- Ignore battery profile, settings, and live-status responses requested before a newly accepted profile or reserve write, preventing older in-flight reads from confirming the request or replacing newer readback.
- Preserve acknowledged tariff edits through intermediate and incomplete cloud readback, and reconcile successful tariff writes when a later billing update fails.
- Isolate charger-status server failures from site polling and allow startup in degraded mode, keeping fresh battery and gateway readings available. Keep cached charger readings and writes unavailable until storage and follow-up reads are ready to publish, without treating cached state as current or using it to confirm pending commands.
- Clear obsolete charger outages when charger polling is disabled, distinguish shared retry deadlines from charger-status failures, and reset interrupted network and malformed-response failure streaks after server responses to avoid premature repairs and inflated retry delays.
- Prevent rapid coordinator reschedules near the end of a cloud backoff window when Home Assistant rounds its scheduling clock.
- Preserve the last accepted site energy total across restarts and missing cloud data. Hold lower cloud corrections until the total catches up, preventing recorder decrease warnings without hiding confirmed lifetime resets. Compare resets against the original export composition when clearing migration offsets, ignore nonfinite cloud or restored readings, and retain migration offsets after invalid totals so restarts preserve the raw baseline.
- Coalesce overlapping site-energy reads and discard acquisitions superseded by cache invalidation. Honor provider rate-limit deadlines for site energy, session history, weather, and firmware catalogs.
- Expire stale production, grid, and battery power readings independently of successful polling for other endpoint families, and restore battery-family availability after unchanged successful recovery. Reseed grid and battery power baselines when missing lifetime data returns to prevent short-window power spikes during reauthentication or reload.
- Calculate Consumption Power immediately from available production, grid, and battery power sensors, and recalculate whenever an input changes instead of waiting for a second consumption energy sample.
- Round Battery Overall Charge down to a whole percentage to align with Enphase reporting (for example, 20.5% becomes 20%).
- Restore per-device IQ Battery and enabled microinverter sensors after settings reloads, including when refreshed inventory matches the restored discovery cache. Remove individual microinverter Lifetime Energy and Power entities when their respective feature is off, and discover them again when enabled without affecting array, capacity, or connectivity sensors.
- Preserve microinverter telemetry rate-limit deadlines across settings reloads and Home Assistant restarts. Report telemetry status and the next retry time on Microinverter Connectivity Status independently of the individual sensor option, including before power sensors are discovered.
- Recover expired Enlighten HTML sessions through shared automatic authentication refresh and request Home Assistant reauthentication when installer-session recovery fails. Keep permission-denial errors distinct, accept valid settings pages, and prevent shared-session cookies from overriding current installer credentials.
- Keep enabled Grid Profile Control visible during session failures and show localized reauthentication guidance in Grid Profile and Export Limit flows instead of generic access or configuration errors. Session failures take precedence over mixed permission errors and stop pending-profile polling.
- Fix the Export Limit action menu failing to open, fetch installer forms with HTML request headers to avoid misleading not-found redirects, and parse radio groups using browser selection rules when multiple choices are marked checked.
- Resolve Export Limit settings for a single current gateway when replaced gateways remain in cloud history, recognize compatible disabled configurations with retained defaults, and reject incomplete or changed forms.
- Automatically preserve the gateway slew rate when Enphase returns a zero Export Limit form default, including enabling and disabling from the selector. Verify current gateway identity and unchanged settings, distinguish form conflicts from configuration changes, and remove the extra restore checkbox from confirmation.
- Freeze the displayed Export Limit slew rate for confirmation so edits to saved defaults cannot submit a different rate from the one reviewed. Refresh the displayed rate when gateway settings require reconfirmation, and show the actual pending setting or None independently of the last request status.
- Resolve IQ Gateway Connection Method from serial-matched site-today transport flags when dashboard device details do not expose it. Leave charger connectivity unavailable when its reported state is missing.
- Refresh device firmware and model metadata when cloud inventory changes without a topology change.
- Restore firmware catalog discovery from Enphase's new documentation widget and public search endpoint, retaining legacy HTML support and rejecting missing topics or incomplete required results.

### 🔧 Improvements
- Keep confirmed control values visible during writes and report progress through each device’s Update Status sensor. Apply confirmation tracking and conflict guards to charger settings and commands, battery profiles/settings/schedules, Storm Guard, grid controls, Export Limit, and tariffs. Bound extra confirmation polling to ten minutes, then use repair warnings and standard-interval checks where applicable; keep Stop available during a pending Start.
- Add bounded charger-status retries, visible endpoint retry times, localized outage repairs, and credential-free incident history that survives recovery and restart. Preserve shared rate-limit cooldowns and explicit Stop actions.
- Pace microinverter telemetry requests, fetch power first, update diagnostic parameters hourly, and stop remaining requests immediately after a rate-limit response.
- Start and stop Export Limit polling with the feature toggle, clear unsent pending requests, remove pending repairs on unload, and prevent automatic HTTP transport retries of writes after uncertain connection failures.
- Move device feature options into a top-level Features menu, with installer controls and individual Microinverter Power grouped under Advanced Features. Default individual microinverter Lifetime Energy and Power features to off while preserving saved user choices and independent array sensors.
- Align options-label capitalisation and clarify feature, polling, device, notification, authentication, and advanced-control descriptions and default states in every locale. Use translated Next buttons on intermediate Export Limit, Grid Mode, Grid Profile, and Envoy history migration forms.
- Add localized Export Limit menu descriptions and enablement guidance, align menu capitalisation, label selector states Enabled and Disabled, explain that saved defaults apply when selecting Enabled, and show Pending setting: None when no request is active.
- Rename Active System Events to System Events and retain sanitized Enphase fault descriptions. Align Enphase Cloud live power sensor names as Battery Power, Grid Power, Consumption Power, and Production Power in every locale.
- Rename System Profile Status to System Profile while preserving its entity identity. Show Battery Available Power and Battery Mode under Diagnostics on the IQ Battery device.
- Rename the charger Plugged In sensor to Vehicle Connection, align charger and gateway Connectivity and Last Reported names, and show Connection Method on both in every locale.
- Use friendly model names and full shared SKUs in brackets on IQ Battery, microinverter, and EV charger cards, summarize mixed models, omit SKU-only Hardware rows, and link device and cloud service cards to the Enlighten site. Remove the integration version from the Enphase Cloud Service info card and remove charger MAC addresses, including previously registered MAC connections.
- Cache shared device metadata to reduce repeated scans of large inventories while preserving user customizations and defensive copies. Reuse unchanged battery capability snapshots, exclude cache bookkeeping from entity update comparisons, and build immutable feature snapshots in one traversal.
- Share public firmware catalog downloads across entries using the same URL and include read-only session-history POST requests in the cloud request budget.
- Separate immutable endpoint policies from the coordinator, introduce typed current-power, runtime-health, and authentication boundaries, and extract pure battery grid-relay and session-pagination helpers. Expand behavioral, concurrency, and mixed-inventory performance regression coverage.
- Redact site identifiers and cloud exception text consistently in tariff failure logs, with regression coverage for tariff log redaction.

### 🔄 Other changes
- Updated the CI setup-uv action from `10.1.0` to `10.2.0`. (#888)
- Bumped the integration manifest version to `5.0.0`.

## v4.3.5 - 2026-09-25

### 🚧 Breaking changes
- Require Home Assistant 2026.9.0 or newer.

### ✨ New features
- Show the IQ Gateway connection method alongside its IP address in Gateway Status attributes.

### 🐛 Bug fixes
- Keep Current Power Consumption available between valid source updates without a
  15-minute expiry, preserving the original sample timestamp.

### 🔧 Improvements
- Explain unsupported config-entry schema versions in migration error logs.
- Strengthen device-registry compatibility regression coverage.

### 🔄 Other changes
- Bumped the integration manifest version to `4.3.5`.

## v4.3.4 - 2026-09-14

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Create EV charger Storm Guard switches when battery capabilities or write access
  arrive after charger discovery, without requiring a reload. (#869)

### 🔧 Improvements
- None

### 🔄 Other changes
- Updated the CI setup-uv action from `10.0.1` to `10.1.0`. (#871)
- Bumped the integration manifest version to `4.3.4`.

## v4.3.3 - 2026-09-12

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Recover Current Power Consumption on the first comparable sample after source
  gaps of up to 30 minutes, using the actual averaging interval while preserving
  the 15-minute expiry of each accepted reading. (#867)

### 🔧 Improvements
- Add site-energy fetch diagnostics for attempts, failures, cancellation, invalid
  payloads, and source timestamp progression to distinguish request failures from
  unchanged cloud data. Empty payloads count as failures and future timestamps
  cannot prevent normal source updates from being recognized. (#867)

### 🔄 Other changes
- Bumped the integration manifest version to `4.3.3`.

## v4.3.2 - 2026-09-11

### 🚧 Breaking changes
- None

### ✨ New features
- Added disabled-by-default diagnostic sensors for cumulative stored-credential
  login attempts, successes, and failures. Counters persist across integration
  reloads and Home Assistant restarts. Counter updates preserve cloud availability,
  telemetry freshness, and the existing polling schedule.

### 🐛 Bug fixes
- Retry JSON login-wall responses through the shared credential refresh so a
  concurrent successful token rollover does not create a false reauthentication
  repair. (#863)
- Preserve VPP HTTP status and Retry-After delays without exposing private request
  details, and clear cached events when the enrolled program changes.
- Keep bounded VPP event data during wholly malformed responses instead of
  reporting a successful empty schedule.
- Publish VPP calendar transitions, next-event changes, and one-hour cache expiry
  even when cloud polling stops or unchanged responses suppress notifications.
- Prevented optional VPP authorization failures from triggering stored-credential
  logins on every poll, avoiding unnecessary authentication traffic. (#859)
- Record authentication-block failures immediately so Cloud Error Code reports
  `auth_blocked` on the refresh that activates the block. (#859)

### 🔧 Improvements
- Simplified the README by removing detailed operational sections for data updates,
  recovery, action targets, and live-stream actions. (#858)

### 🔄 Other changes
- Preserved merge-base history in CI change detection so checks still work when
  the base branch advances or an older workflow run is retried. (#862)
- Documented EV battery preference API captures, capability and state fields,
  and the observed Storm Guard rejection; successful preference writes remain
  unverified and this release adds no controls for that endpoint. (#865)
- Bumped the integration manifest version to `4.3.2`.

## v4.3.1 - 2026-09-08

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Isolated optional VPP enrollment and event authorization failures to their
  endpoint families so a VPP-only 401 no longer triggers whole-integration
  reauthentication. Existing cooldowns and bounded cached data remain in use. (#855)
- Retained the last valid Current Power Consumption reading during invalid or
  discontinuous consumption samples, up to 15 minutes from its original source
  timestamp. Bad samples and restarts cannot extend that deadline, and rejected
  decreasing buckets no longer replace the valid calculation baseline.

### 🔧 Improvements
- Added consumption-power diagnostics containing the last rejected bucket,
  rejection reason, source and baseline timestamps, and retained-reading status.
  The latest rejection remains available after recovery.

### 🔄 Other changes
- Bumped the integration manifest version to `4.3.1`.

## v4.3.0 - 2026-09-05

### 🚧 Breaking changes
- Raised the minimum supported Home Assistant version from `2026.6.0` to
  `2026.8.0`. Upgrade Home Assistant before installing this release if you are
  running an older version. (#852)

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed automatic cloud reauthentication waiting on its own polling lock and
  retries reusing old credentials after a successful login.
- Fixed startup enrichment replacing newer charger state and topology reloads
  reusing coordinator/session objects already shut down by Home Assistant.
- Added explicit failed-setup rollback and kept service actions registered while
  entries are unloaded, with validation against loaded target entries.
- Corrected daily heat-pump energy reset metadata, nonfinite inverter lifetime
  readings, inverter snapshot invalidation, and power restoration with display-unit
  overrides.
- Preserved device inventory after incomplete pagination and normalized optional
  weather errors before logging.
- Expired stale instantaneous site, battery, and heat-pump measurements using
  family-specific timers while retaining historical energy totals.
- Preserved user option changes when internal configuration updates are queued.
- Fixed entity targets being rejected by charging, schedule, grid-profile, refresh,
  and authentication actions. Charger entity targets now resolve to their owning
  charger, and site actions resolve to the selected Enphase site. Area, floor, and
  label charging targets ignore unrelated devices while explicit invalid device
  targets remain rejected.
- Fixed the administrator-only Start/Stop Live Stream actions so Home Assistant
  entity, device, area, floor, and label targets, explicit site IDs, and config
  entry IDs pass service validation and resolve to the intended Enphase site.

### 🔧 Improvements
- Split sensor features, registry maintenance, and cloud request policies into
  focused modules; consolidated shared normalization and schedule helpers.
- Made feature runtime state ownership explicit and included semantic feature and
  health changes in coordinator publication, avoiding updates caused only by a new
  fetch timestamp.
- Reduced repeated snapshot copying and recorder storage of diagnostic details,
  with reproducible synthetic snapshot benchmarks and broader lifecycle,
  concurrency, inventory, and statistics regression coverage.
- Documented live-stream target selection and clarified the difference between
  Home Assistant device IDs and numeric Enphase site IDs.

### 🔄 Other changes
- Consolidated compatibility CI on Home Assistant `2026.8.0` and current stable,
  replacing the June dependency stack and redundant August patch-version lane.
- Removed pre-August device-registry and percentage-unit fallbacks, obsolete
  tests, and duplicate legacy test fixtures while preserving composite-device
  migration coverage.
- Pinned compatible Home Assistant development and test dependencies and prevented
  Dependabot from proposing incompatible updates to those stacks.
- Bumped the integration manifest version to `4.3.0`.

## v4.2.7 - 2026-09-02

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed cancellation of stale IQ Battery profile changes when Enphase reports
  that the request was already processed, while preserving sanitized HTTP error
  messages and continuing to raise unrelated conflicts. (#839)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `4.2.7`.

## v4.2.6 - 2026-08-30

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Updated device registry cleanup for Home Assistant 2026.9 compatibility by
  supporting iterable device collections. (#836)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `4.2.6`.

## v4.2.5 - 2026-08-28

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Corrected context-sensitive translations across all non-English catalogs,
  including disabled charger authentication, electrical grid and site terms,
  charging actions, Envoy branding, and tariff editing. (#831)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `4.2.5`.

## v4.2.4 - 2026-08-15

### 🚧 Breaking changes
- Restricted credential-backed charger, reauthentication, live-stream, battery
  schedule, tariff, and Grid Profile service actions to Home Assistant
  administrators.

### ✨ New features
- None

### 🐛 Bug fixes
- Redacted raw inverter and device identifiers, including identifier-keyed maps,
  from exported diagnostics.

### 🔧 Improvements
- Deferred setup-only imports to Home Assistant's executor to reduce event-loop
  blocking during integration and config-flow startup. (#828)

### 🔄 Other changes
- Bumped the integration manifest version to `4.2.4`.

## v4.2.3 - 2026-08-12

### 🚧 Breaking changes
- None

### ✨ New features
- Added a default-off Device Features option for installer-only Grid Profile
  controls. Disabled entries no longer probe Enphase Activation, while migration
  preserves the feature for entries with an existing Current Grid Profile entity.

### 🐛 Bug fixes
- Kept Service Status healthy when a transient Grid Mode status failure can reuse
  a fresh cached grid state; degradation now begins only after that data is stale.
- Kept optional inverter parameter telemetry rate limits from degrading the
  overall cloud service, and retained fresh cached readings until they expire.
- Prevented zero-only consumption payloads from resetting an established site
  lifetime total and corrupting Home Assistant long-term energy statistics. (#823)

### 🔧 Improvements
- Extended owner-access Grid Profile retry backoff from hourly polling to one
  hour, six hours, then daily when the optional feature is enabled.
- Added a bounded, redacted endpoint failure history to config-entry diagnostics
  so recovered optional-service failures retain their cause and retry timing.
- Reduced inverter parameter telemetry request pressure and replaced verbose HTTP
  429 entity details with a concise, URL-free rate-limit summary.

### 🔄 Other changes
- Bumped the integration manifest version to `4.2.3`.

## v4.2.2 - 2026-08-09

### 🚧 Breaking changes
- None

### ✨ New features
- Added a default-enabled Current Power Consumption sensor calculated from
  consecutive Enphase consumption-energy buckets. The five-minute average uses
  source timestamps and avoids negative values caused by combining independently
  updated production, grid, and battery sensors. (#821)

### 🐛 Bug fixes
- Retried owner-access Grid Profile discovery through Enlighten Settings after a
  preserved installer-access denial, and kept that non-degrading denial out of
  the Service Status failure details. (#819)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `4.2.2`.

## v4.2.1 - 2026-08-06

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Sent the exact first-party `powerMatch` BatteryConfig payload for PowerMatch
  changes across every authentication attempt, preventing Enphase from silently
  ignoring the previous merged `powerMatchControl` payload.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `4.2.1`.

## v4.2.0 - 2026-08-06

### 🚧 Breaking changes
- None

### ✨ New features
- Added default-off, read-only VPP/ELRP event monitoring for enrolled sites. The
  Enphase Cloud device gains a VPP Events calendar and five next-event sensors
  when enabled under Options > Devices > Device Features. (#813)

### 🐛 Bug fixes
- Displayed battery state value `7` as Error on per-battery status entities.
  (#815)
- Kept the current Grid Profile readable for owner accounts while treating the
  Activation UI's installer-only response as a read-only capability instead of
  a recurring endpoint failure, and followed the current cross-origin
  Activation launch-token format used by Enlighten Settings. (#816)
- Exposed the discharge-to-grid switch and configured window for IQ Battery sites
  that use the `dtgControl` window without per-day schedule rows. (#810)
- Included battery-to-grid and generator-to-grid energy in the Site Grid Export
  sensor so discharge-to-grid sites report their full export while preserving
  existing Energy Dashboard statistics continuity. (#809)

### 🔧 Improvements
- Scoped device-registry synchronization, cleanup, and service routing to the
  owning config entry for compatibility with Home Assistant 2026.8's per-entry
  device identifiers. (#806)
- Used Home Assistant's typed percentage unit on 2026.7 and newer while retaining
  compatibility with the minimum supported Home Assistant 2026.6 release. (#807)

### 🔄 Other changes
- Added a Home Assistant 2026.8 compatibility test lane. (#808)
- Bumped `actions/stale` from `10` to `11` in GitHub Actions. (#805)
- Bumped the integration manifest version to `4.2.0`.

## v4.1.1 - 2026-07-29

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Refreshed per-battery charge, status, health, and cycle-count entities after
  delayed battery warmup instead of retaining a cached unavailable snapshot.
- Published delayed per-microinverter telemetry capability changes and reduced
  paginated dashboard response sizes so power entities load and update reliably
  without accepting a truncated first page as complete telemetry or discarding
  completed device readings when another inverter is unresolved.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `4.1.1`.

## v4.1.0 - 2026-07-29

### 🚧 Breaking changes
- None

### ✨ New features
- Added capability-gated PowerMatch cloud control for supported IQ Battery sites.
  (#797)

### 🐛 Bug fixes
- Confirmed pending IQ Battery profile changes when either the configured profile
  or live hardware profile matches, preventing false long-running repair issues
  when Enlighten leaves the configured profile stale. (#800)
- Kept optional HEMS authentication diagnostics out of unrelated repair issues,
  preventing battery and other repairs from presenting irrelevant HEMS failures.
  (#801)
- Preserved ignored repair state when transient issues clear and recur. (#802)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped `actions/setup-python` from `6` to `7` in GitHub Actions. (#798)
- Bumped the integration manifest version to `4.1.0`.

## v4.0.2 - 2026-07-26

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Bootstrapped Grid Profile access with the short-lived Activation token embedded
  by the authenticated Enlighten Settings page, matching the working web UI
  bearer and Manager-cookie request shape. (#795)
- Stopped unavailable Grid Profile access from marking the overall Enphase site
  service as degraded; the optional endpoint health remains visible in diagnostics.
  (#795)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `4.0.2`.

## v4.0.1 - 2026-07-22

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Populated Grid Profile sensor metadata such as profile group, PEL support,
  277 V compatibility, and recommendation status from the cached Activation
  profile catalog. (#791)
- Stopped background Heat Pump HEMS inventory polling when the Heat Pump device
  group is explicitly disabled, and downgraded defensive HEMS auth messages to
  debug logging when no Heat Pump context exists. (#793)

### 🔧 Improvements
- Applied non-topology integration options without reloading the config entry, and
  preserved the live coordinator and last known entity state across the remaining
  device/topology reloads. This substantially reduces unavailable and unknown
  entity states after saving integration settings. (#792)

### 🔄 Other changes
- Bumped the integration manifest version to `4.0.1`.

## v4.0.0 - 2026-07-17

### 🚧 Breaking changes
- Replaced the optional Grid Control Status sensor and Request Grid Toggle OTP
  button with a guided workflow under Configure > Advanced > Grid Mode. Existing
  control entities and the retired enable option are removed automatically; the
  read-only Grid Mode sensor remains available. (#789)
- Changed `request_grid_toggle_otp` and `set_grid_mode` to admin-only actions that
  require an explicit Enphase config entry. Entity, device, and site ID routing is
  no longer accepted; the bundled Grid Mode OTP blueprints now use config-entry
  selection, and the script blueprint exposes separate OTP-request and mode-apply
  operations. (#789)

### ✨ New features
- None

### 🐛 Bug fixes
- None

### 🔧 Improvements
- Made Grid Mode eligibility checks on demand so the control endpoint is refreshed
  only while using the workflow or advanced actions. Successful changes are shown
  as accepted while the Grid Mode sensor continues observing the physical result.
  (#789)

### 🔄 Other changes
- Bumped the integration manifest version to `4.0.0`.

## v4.0.0b2 - 2026-07-15

### 🚧 Breaking changes
- None

### ✨ New features
- Added independent Device Features options to enable or disable all
  per-microinverter Lifetime Energy sensors and all installer-level Power sensors.
  Existing defaults are preserved: Lifetime Energy is enabled and Power is
  disabled until opted in. (#779)
- Added a site-level `System Event History` calendar on the Enphase Cloud device,
  backed by the localized homeowner event feed with bounded cursor pagination,
  short-lived range caching, and identifier-safe summaries. (#783)

### 🐛 Bug fixes
- Removed a previously created Enphase site weather entity automatically when
  Enable weather is turned off. (#778)
- Preserved IQ EV Charger entities and their last good state through isolated
  empty status responses, requiring repeated absence and inventory confirmation
  before removing the entities from Home Assistant. (#781)

### 🔧 Improvements
- Excluded explicitly informational rows from Active System Events while
  preserving its existing standing-alarm and high-impact Problem threshold. (#783)

### 🔄 Other changes
- Simplified repository documentation by consolidating operational guidance in the
  project wiki while retaining required device-trigger documentation. (#780)
- Aligned local contributor validation with CI by applying strict full-package
  mypy checks through the documented and pre-commit workflows. (#782)
- Refactored coordinator state ownership, API boundaries, sensor modules, runtime
  snapshots, and weather lifecycle handling without intended user-facing behavior
  changes. (#784)
- Bumped the integration manifest version to `4.0.0b2`.

## v4.0.0b1 - 2026-07-13

### 🚧 Breaking changes
- Changed degraded-service Repair notifications from implicit default-on to
  default-off for entries without a saved preference. Existing degraded-service
  Repair issues are cleared while this option is disabled; re-enable them under
  Options > Notifications. System-event Repair notifications are also default-off.
- Made manual Grid Mode controls explicitly opt-in under Options > Advanced > Grid
  Mode. Grid Control Status, Request Grid Toggle OTP, control-check polling, and
  the related service actions remain unavailable until enabled; the read-only Grid
  Mode sensor remains available.
- Removed the IQ Battery CFG, DTG, and RBD schedule sensors when Enable Battery
  Scheduler is disabled. Users who had disabled the scheduler but retained these
  sensors must re-enable it under Options > Devices > Device Features.
- Removed internal calculation and stable charger metadata attributes from the
  frequently updated IQ EV Charger Power and Last Reported sensors to reduce
  Recorder growth. Power restore baselines now use private Home Assistant
  restore data.
- Removed high-cardinality device metadata from IQ Battery charge and
  microinverter lifetime-energy state attributes. Use integration diagnostics
  for the complete device payload; the remaining operational attributes are
  excluded from recorder history.

### ✨ New features
- Added optional installer-level microinverter parameter telemetry with bulk device reads for power and available AC/DC voltage/current, frequency, temperature, signal, and firmware details. Empty authoritative reads clear old values, partial failures retain only bounded stale data, and the per-inverter entities are disabled by default.
- Added read-only System Dashboard event monitoring with a diagnostic active-event
  binary sensor and optional Repairs for active standing alarms. Repairs clear when
  Enphase returns a matching explicitly resolved event. The event entity is
  created only after the installer endpoint responds successfully, so owner-only
  accounts do not receive an unavailable installer-only entity.
- Added read-only IQ Gateway software-update progress monitoring to the existing
  advisory update entity, including Home Assistant in-progress/percentage state,
  timing, installed image version, and sanitized component transfer details.
- Added multi-gateway phase-map discovery so site controls prefer the primary or
  default IQ Gateway and Gateway Status reports phase/topology diagnostics only when
  authoritative phase-map data is available.
- Added opt-in Enphase site weather on the Enphase Cloud device. The weather entity
  is created only after the authenticated weather endpoint returns a valid current
  reading.
- Added installer-only, cloud-based Grid Profile Control with country-scoped region and profile selection, explicit apply confirmation, current profile monitoring, and follow-up cloud status refreshes.

### 🐛 Bug fixes
- Fixed the Authentication options menu and form so their localized headings,
  descriptions, and field copy render instead of blank rows or raw schema keys.
- Reconciled every locale with the complete canonical translation surface,
  localized previously English-only migration and authentication copy, corrected
  AC Battery status translations, and added permanent full-catalog coverage checks.
- Removed obsolete editable tariff entities as soon as refreshed tariff structure
  no longer contains them, published integration-initiated tariff writes
  immediately with bounded read-after-write retries, and reduced normal tariff
  refresh latency from 15 minutes to 5 minutes.
- Restored localized Devices and Device Features headings, field labels, and
  descriptions by providing both native section translations and step-level
  compatibility aliases for Home Assistant frontends that resolve nested option
  controls through the parent step.
- Cleared a System Event Repair immediately when the Events endpoint reports its
  matching event resolved, even if the Standing Alarms endpoint briefly retains a
  stale copy.
- Reported Charger Authentication as Off when Enphase returns a present
  authentication setting with null values, matching the Enphase app, and accept
  literal on/off values from compatible payload variants.
- Made the aggregate Microinverter Last Reported sensor choose the newest valid
  timestamp across the topology summary and every current microinverter, so stale
  summary data cannot override fresher per-device reports.
- Refreshed System Dashboard events during the non-blocking startup warmup and
  retained an existing Active System Events entity while that first reload fetch
  is pending, avoiding an additional coordinator poll delay and entity churn.
- Fixed Storm Alert opt-out returning HTTP 403 by routing the write through the
  BatteryConfig XSRF bootstrap and regional authentication fallback pipeline,
  including reuse of a matching browser-session cookie when available.
- Prevented partial microinverter parameter responses from incorrectly degrading
  Service Status while useful fresh telemetry remains available. Empty results now
  degrade immediately without usable cache, or after repeated full-batch failures.
- Prevented ordinary stateful System Dashboard event records from incorrectly
  setting Active System Events to Problem. Standing alarms and explicitly
  high-impact events now drive Problem and are the only records shown in its
  active-events attribute or included in its active and device-type counts, while
  Repairs and alarm severity come from the authoritative Standing Alarms endpoint.
- Prevented Home Assistant startup from waiting indefinitely on Enphase warmup
  and gateway firmware progress loops by registering long-running work as true
  background tasks.
- Kept IQ EV Charger `preferred_mode` stable in Manual mode by separating the
  numeric runtime mode from the scheduler preference and retaining fresh
  battery-profile preference data between profile refreshes. (#774)
- Serialized installer Grid Profile writes, expired unconfirmed pending state after
  the follow-up window, and moved steady metadata refreshes off the coordinator's
  critical path.
- Kept partial IQ Gateway firmware progress active when status text includes a
  percentage followed by “complete”.
- Paginated System Dashboard events so active high-impact events beyond the first
  200 rows are included in sensors and Repairs, exposed bounded-result truncation,
  and expired missing prior-day Repairs only after a complete six-hour grace period.
- Prevented multi-megawatt site power spikes during startup by reseeding derived
  power baselines when lifetime-flow sources change, normalizing live-power
  units, and requiring a newer comparable sample before publishing extreme
  readings.
- Fixed Enlighten authentication after Enphase retired the Entrez token mint by
  using the first-party session token endpoint and retaining rotated session
  cookies, and aligned BatteryConfig reads with the current cookie-session web
  request shape. (#758)
- Fixed Grid Mode so it reads the live-stream `meters.gridRelay` value and
  falls back to outage-context fields such as `show_grid_connect` only when the
  live relay state is unavailable.
- Fixed config-entry unload and entity removal leaving delayed backoff, schedule,
  battery-profile recovery, discovery persistence, or firmware refresh work running
  against retired integration objects, and await task cancellation before closing
  the API client.
- Tracked scheduled refresh, startup, weather discovery, switch failure recovery,
  reauthentication setup, and EVSE auto-resume work through unload, and bound
  cancellation waits so a stuck task cannot block config-entry shutdown.
- Shared firmware version history across config entries so concurrent delayed saves
  cannot overwrite another site's transitions.
- Fixed optional or concurrent cloud reads deadlocking credential refresh while
  the initiating request still held the shared Enlighten read limiter.
- Preserved pending discovery snapshots when a storage write is cancelled so a
  later refresh can retry persistence instead of losing the observed revision.

### 🔧 Improvements
- Added an explicit uppercase warning to Grid Profile Control that applying an
  incorrect profile may cause the system to malfunction.
- Moved degraded-service and system-event Repair controls into a dedicated
  Notifications options page.
- Removed redundant Devices and scheduler helper copy.
- Moved Pricing Edits and Weather from general Settings into the Devices page's
  Device Features section while preserving existing preferences and defaults.
- Prioritized Enphase Cloud power refreshes during startup and published their
  results immediately, with current-power and site-energy requests attempted in
  parallel under a 55-second deadline.
- Documented the Enphase University training and Enphase Support request process
  for users seeking Installer Toolkit (ITK) / Self Installer access, including
  regional caveats and a support-request template.
- Renamed the general Settings options page to Polling, restored scheduler helper
  descriptions, and moved the clearly labeled EV Charger nominal-voltage fallback
  into Devices > Device Features with an explanation of its power-estimation
  purpose.
- Added a default-off System Event Repair Notifications switch under Options >
  Notifications. Existing event Repairs are removed while disabled.
- Added a dedicated Devices page to integration Options for Gateway, Battery, EV
  Charger, Heat Pump, and Microinverter category selection, with a separate Device
  Features section for EV charger and battery schedulers, Pricing Edits, Weather,
  and the EV charger nominal-voltage fallback. Saving Polling options now preserves
  Devices, Notifications, Authentication, and Advanced choices.
- Moved Start reauthentication and Forget stored password to a dedicated,
  fully described Authentication page in integration Options.
- Moved Cloud Reachable from the standard Sensors section to Diagnostic without
  changing its entity identity or connectivity behavior.
- Showed IQ Battery CFG, DTG, and RBD schedule sensors only when Enable Battery
  Scheduler is selected, and removed existing schedule sensor registry entries when
  the option is turned off.
- Added a default-on Enable Pricing Edits checkbox under Options > Devices > Device
  Features. Disabling it removes editable tariff rate entities while keeping
  read-only pricing sensors and the Update Tariff action available.
- Moved safety-sensitive manual Grid Mode controls under an explicit Advanced
  integration option that defaults off. The read-only Grid Mode sensor and its
  telemetry remain available, while Grid Control Status, Request Grid Toggle OTP,
  control-check polling, and service actions require the user to opt in.
- Renamed per-microinverter Telemetry entities to Power and moved them from the
  Diagnostic category into the standard Sensors section without changing their
  registry identities.
- Added a bounded, identifier-free active-event summary to Active System Events and
  excluded the attribute from Recorder history to avoid database growth.
- Ran bulk microinverter parameter requests with a concurrency limit of two and
  an independent timeout per request, retained per-parameter cache freshness, and
  exposed sanitized endpoint failure reasons and retry times on Service Status.
- Isolated the startup Grid Profile probe behind the optional-read limiter and the
  same aggregate queue-and-request deadline used by steady metadata refreshes.
- Persisted hourly system-event Repair last-seen checkpoints so integration reloads
  cannot restart the missing-event grace period.
- Bound optional Enlighten request queueing and startup warmup stages, reserved
  cloud-read capacity for core status traffic, and retained the last current-power
  sample with retry backoff when that optional endpoint is unavailable.
- Shortened config-entry setup by limiting its blocking refresh to authoritative
  charger status, starting power acquisition under a separate 55-second budget,
  running translation/version priming concurrently, filtering warmup calls by
  enabled device features, and publishing each completed warmup stage immediately.
- Added setup, entity-forwarding, power-ready, and warmup timing milestones to
  diagnostics, and stopped running registry cleanup on ordinary telemetry updates.
- Added bounded live-debug timeouts, active/idle cache intervals, failure backoff,
  stale-state preservation, and cancellation-safe background refresh for gateway
  software-update monitoring.
- Documented the IQ EV Charger device automation triggers and the integration's
  use of standard Home Assistant conditions.
- Reused a Home Assistant-managed stateless HTTP session for cookie-authenticated
  BatteryConfig writes instead of creating a new connection pool per request.
- Added localized System Health labels for tariff status, degraded services,
  and firmware catalog diagnostics in every supported language.
- Reduced recorder and event-loop overhead on large sites by reconciling sensor
  registries only when topology or entity capabilities change, caching per-update
  battery and microinverter snapshots, and excluding diagnostic device metadata
  from recorder history. Detailed inverter and battery metadata remains available
  in integration diagnostics.
- Reduced refresh overhead by persisting compact discovery identity metadata only
  when its revision changes, and made cloud-call diagnostics operation-scoped so
  background work no longer inflates coordinator refresh counts.
- Added failed and cancelled refreshes plus request queue, network, and parsing
  timing totals to the rolling refresh performance diagnostics when available.
- Added five-minute cloud metadata refreshes for the current Grid Profile sensor and preserved the entity during transient Activation service outages.

### 🔄 Other changes
- Bumped the integration manifest version to `4.0.0b1`.

## v3.2.2 - 2026-07-09

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed IQ EV Charger amp number ranges staying on fallback bounds for up to 10 minutes when the first EVSE summary payload omitted current-limit details. (#742)
- Fixed Site Grid Import lifetime energy so sparse direct import buckets fall back to fuller component totals instead of leaving import totals stale. (#745, fixes #744)
- Fixed Grid Mode so it uses the gateway/battery grid-outage context endpoint instead of EV charger status data. (#746)

### 🔧 Improvements
- Exposed the IQ Gateway IP address on the Gateway Status entity attributes when available. (#743)

### 🔄 Other changes
- Bumped the integration manifest version to `3.2.2`.

## v3.2.1 - 2026-07-07

### 🚧 Breaking changes
- None

### ✨ New features
- Added an IQ EV Charger Default Charge Level number entity for chargers whose Enphase config endpoint exposes the `DefaultChargeLevel` setting. (#738)

### 🐛 Bug fixes
- Fixed IQ Gateway firmware catalog generation so US commercial-only release notes are not advertised to residential/regional gateway update entities. (#736)
- Fixed the Enphase Service Status badge so expected 4xx responses from ancillary Enphase probes no longer publish the service as down while Home Assistant reports the cloud service as OK. (#737)

### 🔧 Improvements
- Added a bounded installed firmware version history to firmware update entities, logged firmware version changes to Logbook, and reduced diagnostic-only firmware update attributes shown in Home Assistant. (#740)

### 🔄 Other changes
- Added regression coverage for reauth repair issue cleanup. (#734)
- Documented newly observed EVSE feature flags and the Default Charge Level charger-config endpoint behavior. (#738)
- Bumped the integration manifest version to `3.2.1`.

## v3.2.0 - 2026-07-02

### 🚧 Breaking changes
- None

### ✨ New features
- Removed retired Enphase serial-backed devices and entities from Home Assistant registries when authoritative cloud discovery no longer reports them, while preserving aggregate/site devices and non-authoritative discovery states. (#732)

### 🐛 Bug fixes
- Fixed Storm Guard entities becoming unavailable while Enphase reports the active storm state during a weather alert. (#731)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `3.2.0`.

## v3.1.9 - 2026-06-28

### 🚧 Breaking changes
- None

### ✨ New features
- Added semantic device classes to IQ EV Charger plugged-in and charging binary sensors so Home Assistant automation triggers and conditions can recognize their purpose. (#725)

### 🐛 Bug fixes
- None

### 🔧 Improvements
- Added Home Assistant service action icons for Enphase actions in automation and script editors. (#726)
- Moved service action display text fully into Home Assistant translations and localized missing advanced section labels for tariff and schedule service actions. (#727)

### 🔄 Other changes
- Bumped the integration manifest version to `3.1.9`.

## v3.1.8 - 2026-06-25

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed IQ EV Charger start charging controls so repeated start requests while already charging do not surface Enphase endpoint 404 errors in Home Assistant, while explicit amp updates still reach Enphase. (#720)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped GitHub Actions checkout from `6` to `7`. (#721)
- Raised the minimum supported Home Assistant version to `2026.6.0`. (#723)
- Bumped the integration manifest version to `3.1.8`.

## v3.1.6 - 2026-06-19

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed localized exception messages by removing the duplicate `exceptions.` translation key prefix, externalized remaining hardcoded user-facing strings, and synchronized French translations. (#714)
- Fixed Heat Pump power smoothing so offline/error HEMS states no longer carry forward stale running power estimates. (#716)
- Fixed IQ EV Charger start and stop charging requests so transient Enphase service errors are not masked by legacy endpoint fallbacks, preventing Home Assistant from reporting a successful stop while charging continues. (#718)
- Fixed duplicate reauthentication repair issues by relying on Home Assistant's native config-entry repair and clearing stale Enphase reauth repairs. (#718)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `3.1.6`.

## v3.1.5 - 2026-06-14

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed System Profile, Storm Guard, and IQ Battery control entities staying unavailable during startup while BatteryConfig permission details were still loading.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `3.1.5`.

## v3.1.4 - 2026-06-14

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed IQ Battery and Storm Guard entities disappearing during startup when early refreshes completed before BatteryConfig control capability details were fully populated.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `3.1.4`.

## v3.1.3 - 2026-06-14

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed Last Session energy normalization for IQ-EVSE chargers so small Wh payloads such as `140.038 Wh` are reported as `0.14 kWh` instead of `140.04 kWh`. (#709)
- Removed stale legacy Enphase site-only placeholder devices from the Home Assistant device registry during setup and registry sync, while preserving real or merged devices. (#710)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `3.1.3`.

## v3.1.2 - 2026-06-08

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed config-entry reload compatibility for Home Assistant 2026.6 by letting active update listeners handle reloads while preserving reload-helper behavior for unloaded or setup-failed entries. (#703)

### 🔧 Improvements
- Improved Home Assistant device firmware metadata so aggregate Battery, Microinverter, and Heat Pump devices can show firmware summaries in the Devices table when inventory data includes versions. (#706)

### 🔄 Other changes
- Updated the Codecov GitHub Action from v6 to v7. (#704)
- Bumped the integration manifest version to `3.1.2`.

## v3.1.1 - 2026-06-07

### 🚧 Breaking changes
- None

### ✨ New features
- Added long-term statistics metadata to IQ Battery and AC Battery charge sensors so Home Assistant's Energy Dashboard can select them as battery state-of-charge sensors, and classified battery available energy as stored energy. (#701)

### 🐛 Bug fixes
- Avoided startup session-history repair warnings before the first session-history cache entry is materialized, while preserving repair reporting for real unavailable cache entries. (#700)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `3.1.1`.

## v3.1.0 - 2026-06-04

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed IQ Battery system profile status so successful BatteryConfig profile writes are promoted from the authoritative profile endpoint, stale live/status payloads do not revert the selected profile, and unconfirmed writes remain pending until the cloud confirms or the pending repair timeout is reached. (#694)
- Suppressed false HEMS auth repair issues for sites without Heat Pump context while keeping optional HEMS polling backoff active. (#697, #698)

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `3.1.0`.

## v3.0.12 - 2026-05-30

### 🐛 Bug fixes
- Fixed IQ Battery system profile status so successful BatteryConfig profile writes are promoted from the authoritative profile endpoint, stale live/status payloads do not revert the selected profile, and unconfirmed writes remain pending until the cloud confirms or the pending repair timeout is reached. (#694)

### 🔄 Other changes
- Bumped the integration manifest version to `3.0.12`.

## v3.0.11 - 2026-05-23

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Smoothed running Heat Pump power over longer same-day energy windows to reduce short-window spikes from lumpy site-today energy updates, while keeping raw power diagnostics available. (#690)
- Fixed IQ Battery profile confirmation so pending reserve and profile subtype changes are only promoted after live or configured profile state confirms the target, and retried system profile writes without EVSE devices when needed. (#692)

### 🔧 Improvements
- Added rolling coordinator refresh telemetry to diagnostics, including total refresh duration, phase timings, cloud-call counts, polling state, stale payload use, manual endpoint bypass state, and p50/p95/max summaries. (#691)

### 🔄 Other changes
- Refactored EVSE power derivation, EVSE runtime writes, and sensor registry setup into focused helper modules while preserving existing behavior. (#688)
- Bumped the integration manifest version to `3.0.11`.

## v3.0.10 - 2026-05-17

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Reused the last successful EV charger status payload during transient network or DNS failures so charger entities can keep reporting recent state while diagnostics still track the outage. (#685)
- Derived Heat Pump power from the site-today heat-pump daily energy total instead of HEMS split energy, avoiding false `0 W` readings when the HEMS split remains flat. (#684)

### 🔧 Improvements
- Throttled tariff refreshes after a successful read to reduce repeated Enphase cloud requests during steady polling. (#686)

### 🔄 Other changes
- Updated the API reference to document site-today heat-pump power derivation.
- Bumped the integration manifest version to `3.0.10`.

## v3.0.9 - 2026-05-14

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Preserved authentication refresh rejection streaks when stored-credential refresh attempts are rejected, keeping repeated temporary blocks on the intended suspension path. (#679)
- Ensured site-only entries notify Home Assistant listeners after successful refreshes even when their coordinator payload remains empty, keeping site energy and battery/gateway entities from going stale. (#681)

### 🔧 Improvements
- Raised the minimum user-configurable polling cadence to 30 seconds for fast polling and 60 seconds for slow polling, and cached current-power samples for 60 seconds to reduce cloud request volume. (#676)
- Simplified heat-pump power derivation to use HEMS daily-consumption deltas instead of the separate HEMS power timeseries flow, reducing endpoint fan-out and diagnostics noise. (#679)

### 🔄 Other changes
- Added Home Assistant brand assets, including dark-theme icon and logo variants.
- Documented the observed cloud request budget, minimum refresh cadence guidance, and HEMS auth diagnostics in the API reference.
- Bumped the integration manifest version to `3.0.9`.

## v3.0.8 - 2026-05-10

### 🚧 Breaking changes
- None

### ✨ New features
- Added an options-flow toggle for degraded service repair issues so users can keep diagnostic sensor state without creating Repairs notifications for optional Enphase service degradation. (#674)

### 🐛 Bug fixes
- Treated temporary Enphase authentication blocks as retryable update failures with retry timing instead of reauth failures, allowing automatic polling to resume when the block expires. (#672)
- Checked active authentication blocks before site-only refreshes so site-only entries also pause until the configured retry window expires. (#672)

### 🔧 Improvements
- Scoped optional degraded-service repair issue IDs per config entry and cleared legacy unscoped issues after upgrade to avoid collisions in multi-entry installs. (#674)

### 🔄 Other changes
- Bumped the integration manifest version to `3.0.8`.

## v3.0.7 - 2026-05-09

### 🚧 Breaking changes
- None

### ✨ New features
- Added a `clear_hems_auth_backoff` service to clear the Heat Pump/HEMS-only auth backoff without performing password login.

### 🐛 Bug fixes
- Isolated Heat Pump/HEMS auth failures behind a HEMS-only circuit breaker so they no longer trigger global stored-password refresh attempts or stop wallbox/battery polling. (#528)

### 🔧 Improvements
- Added HEMS auth backoff diagnostics and a repair issue that explains how to pause or retry Heat Pump/HEMS polling. (#528)
- Reduced baseline Enphase cloud request volume by lengthening low-volatility HEMS inventory, heat-pump state, Storm Alert, device inventory, and inverter production refresh windows. (#667)
- Replaced the one-shot internal reload skip with counted reload suppression so token/cooldown persistence cannot recreate the coordinator during auth recovery.

### 🔄 Other changes
- Bumped the integration manifest version to `3.0.7`.

## v3.0.6 - 2026-05-08

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Attached the site service-status diagnostic sensor to the Enphase Cloud device instead of creating a separate Enphase Site device.

### 🔧 Improvements
- Added state-aware icons for the site service-status diagnostic sensor.

### 🔄 Other changes
- Bumped the integration manifest version to `3.0.6`.

## v3.0.5 - 2026-05-08

### 🚧 Breaking changes
- None

### ✨ New features
- Added a site-level diagnostic service-status sensor on the Enphase Site device that reports `OK`, `Degraded`, or `Unknown`, lists degraded Enphase service families, and exposes whether the service metrics snapshot is available.

### 🐛 Bug fixes
- Updated the GitHub service-status badge path to use a low-cache Shields endpoint backed by a purgeable jsDelivr URL so badge updates are not blocked by the raw GitHub SVG cache.
- Classified broad multi-service Enphase outages as `Down` while keeping explicitly non-impacting checks from forcing outage status unless they are part of a broad-outage endpoint family.
- Kept the site service-status sensor from reporting `OK` when metrics cannot be collected; it now reports `Unknown`.
- Attached the site service-status sensor to the Enphase Site device instead of the Enphase Cloud service device.

### 🔧 Improvements
- Made Home Assistant diagnostics downloads snapshot-only so optional Enphase endpoint prefetches no longer make diagnostics collection wait on degraded services.
- Included degraded endpoint families in site metrics and system health output.
- Cached one site service-status metrics snapshot per coordinator update so the sensor state and attributes are derived from the same data.

### 🔄 Other changes
- Bumped the integration manifest version to `3.0.5`.

## v3.0.4 - 2026-05-07

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Hardened HEMS authentication-refresh suppression so follow-up HEMS `401` responses after a successful stored-credential refresh do not trigger repeated password login attempts. (#659)

### 🔧 Improvements
- Added recent HEMS authentication refresh and suppression state to site diagnostics to make degraded Enphase HEMS responses easier to troubleshoot. (#659)
- Preferred coordinator-backed heat-pump topology data when available, with local topology fallback only when coordinator buckets are unavailable. (#659)
- Kept config-flow imports lightweight by lazy-loading service registration and recorder statistics helpers until setup, unload, or Envoy history migration needs them. (#660)

### 🔄 Other changes
- Bumped `actions/upload-artifact` from `6` to `7` in GitHub Actions. (#658)

## v3.0.3 - 2026-05-03

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Kept cleared Envoy history migration mappings skipped on the final confirmation step instead of restoring suggested entities.
- Persisted HEMS authentication refresh suppression across API client state resets and token persistence so repeated HEMS `401` responses do not restart stored-credential refresh attempts every few seconds.

### 🔧 Improvements
- Moved slower optional startup work out of the blocking first refresh path so Home Assistant can finish setting up the integration faster, with tariff and site-only state updates published after warmup.
- Improved refresh performance by reducing repeated helper work, preserving retry timing, coordinating concurrent refresh and session-history work, and suppressing unchanged discovery snapshot writes.
- Reduced discovery and write overhead by reusing charger serials from inventory when available, fetching tariff billing and configuration data concurrently, and trimming BatteryConfig payload copy churn.

### 🔄 Other changes
- Overhauled the wiki with clearer navigation, refreshed device and workflow pages, consistent tables and screenshot layouts, updated screenshots/banners, and improved technical/development references.

## v3.0.2 - 2026-05-02

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Refreshed Storm Guard state during startup so restored coordinator data does not leave stale storm-protection values until the next scheduled refresh.
- Suppressed transient Enphase scheduler `400` errors for IQ EV charger mode changes when read-back confirms the requested mode was applied.
- Fixed regional firmware selection so country-scoped firmware catalog entries are matched without stale global fallback prompts.
- Guarded HEMS authentication refresh loops so repeated recoverable failures do not trigger unnecessary retry churn or stale rejection handling.
- Kept cleared Envoy history migration mappings skipped on the final confirmation step instead of restoring suggested entities.

### 🔧 Improvements
- Optimized performance cache refreshes by caching unchanged inventory summaries and suppressing no-op session-history publishes.

### 🔄 Other changes
- Updated repository workflow guidance for agents.

## v3.0.1 - 2026-05-02

### 🚧 Breaking changes
- None

### ✨ New features
- Added read-only current export rate support for Enphase sites whose NEM/export buyback rates are only exposed by the dated tariff-rates endpoint.

### 🐛 Bug fixes
- Mapped IQ EV charger status `mode` values into the effective charge mode so manual override states no longer appear as green charging.
- Fixed last CFG schedule deletion so the integration sends the follow-up BatteryConfig disable write even when no replacement charge-from-grid schedule window remains.
- Resolved current tariff price selection when Enphase time-of-use payloads include an all-day fallback period alongside timed peak periods.

### 🔧 Improvements
- Tracked dated tariff-rate availability separately so unsupported regional endpoints back off without degrading the main tariff refresh.

## v3.0.0 - 2026-05-01

### 🚧 Breaking changes
- Raised the advertised minimum Home Assistant version from `2024.12.0` to `2026.3.0` and moved the development/test toolchain to Python `3.14`.

### ✨ New features
- Added read-only site tariff support, including next billing date sensors and Energy-dashboard-ready current import/export price sensors attached to the IQ Gateway device when available.
- Added editable tariff rate number entities for Enphase import and export tariff rates.
- Added the unified `update_tariff` service for updating billing-cycle details, individual tariff rate values, guided flat/TOU/tiered tariff structures, and full advanced tariff payloads in one call.
- Added localized service metadata, validation errors, icons, diagnostics, and README coverage for the tariff sensor and tariff editing surfaces.
- Added a manual `try_reauth_now` service that uses stored credentials to make one immediate reauthentication attempt when an Enphase auth block or expired session is recoverable.

### 🐛 Bug fixes
- Detected Enphase "too many active sessions" authentication failures explicitly, paused automatic login retries, and surfaced localized config-flow and repair messages that tell users to clear other Enphase sessions.
- Localized cloud diagnostic error states for rate limits, temporary authentication blocks, authentication failures, invalid payloads, service outages, DNS failures, and network errors; rate-limit repairs now include retry timing, de-duplicate repeated reports, and clear after a successful refresh.
- Treated Enphase active-session-limit failures consistently across login, automatic auth refresh, config flow, diagnostics, repairs, and services.
- Preserved stored-credential authentication rejection streaks when optional follow-up refresh work records a new rejection, so successful unrelated endpoint refreshes no longer clear HEMS or heat-pump auth rejection state before retry suspension can activate.
- Bounded the `Current Production Power` live-sample cache so stale values are not reused indefinitely when the latest-power endpoint stops returning valid samples after Home Assistant restarts or endpoint degradation.
- Smoothed idle heat-pump power over existing low-load energy samples so whole-Wh cloud readings no longer flicker between `0 W` and standby load, while exposing the raw short-window value in diagnostics.
- Filtered advisory IQ Gateway firmware catalog entries by country applicability so country-scoped Enphase release notes do not create invalid update prompts in unrelated regions.
- Crawled IQ Gateway communication release notes without the removed product-media facet so current regional Gateway firmware versions remain discoverable.
- Suppressed stale worldwide IQ Gateway firmware catalog fallbacks when newer country-scoped release notes show the public catalog no longer has a current global baseline.
- Improved firmware catalog routing and release metadata handling so advisory update entities keep the correct release URL, summary, latest-version state, skipped-version reconciliation, and previous-catalog fallback behavior.
- Reduced unnecessary EV charger post-status follow-up lookups, kept idle session-history catch-up off the main refresh path when cached data is still usable, and aligned HEMS preflight/device refresh cadence with fast polling to lower steady-state cloud overhead.
- Hardened setup, polling, and EV charger service inputs by bounding scan/runtime intervals, restricting OCPP trigger messages to supported values, requiring confirmation for advanced trigger messages, and keeping raw Enphase error bodies out of raised exceptions.
- Rejected unresolved EV charger and site service targets with clear validation errors instead of allowing ambiguous calls to fall through to the wrong coordinator.
- Reported the charger-specific minimum amp value during EV charger safe-limit charging instead of always showing `8 A`.
- Mapped IQ EV charger status `mode` values into the effective charge mode so manual override states no longer appear as green charging.
- Redacted Enphase site IDs from logs and diagnostics, expanding the existing redaction coverage across API, summary, session history, EVSE timeseries, coordinator diagnostics, and service messages.
- Made same-value IQ Battery reserve and shutdown-level number writes no-ops so unchanged settings do not trip the BatteryConfig write debounce or send unnecessary cloud writes.
- Fixed last CFG schedule deletion so the integration sends the follow-up BatteryConfig disable write even when no replacement charge-from-grid schedule window remains.
- Made same-value EV charger charge mode selections no-ops so the scheduler is not called when Home Assistant selects the already-active mode, avoiding Enphase `400` responses on unchanged selections.
- Kept tariff refresh data stale-but-available when Enphase tariff endpoints are degraded, and made empty/unconfigured tariff responses explicit in diagnostics instead of failing normal polling.
- Resolved current tariff price selection when Enphase time-of-use payloads include an all-day fallback period alongside timed peak periods.

### 🔧 Improvements
- Clarified Enphase authentication-block and active-session repair messages, including retry timing and guidance to clear other Enphase app/browser sessions.
- Disabled less-common diagnostic and inventory entities by default to reduce recorder churn on larger sites while keeping them available for troubleshooting.
- Parallelized setup discovery probes so slow optional inventory endpoints no longer block the device selection step serially.
- Added refresh performance diagnostics and regression tests for cloud-call volume, refresh-stage timing, fast-poll behavior, and post-status endpoint fan-out.
- Updated the refresh planner and runtime helpers to reduce redundant checks, run due EVSE enrichment work concurrently, and keep optional endpoint backoff/cooldown behavior visible in diagnostics.
- Expanded the API reference for tariff payloads, EV charger live-stream MQTT findings, OCPP trigger messages, and the current runtime endpoint surface.
- Added architecture and glossary documentation describing integration structure, runtime responsibilities, and Enphase terminology.
- Removed redundant defensive code and duplicated helper branches after coverage was in place, reducing internal maintenance surface.

### 🔄 Other changes
- Added Platinum quality-scale evidence validation, upstream brands validation, stricter runtime-data typing checks, import-time diagnostics, and CI coverage enforcement.
- Added `.strict-typing`, `py.typed`, a pinned full-package strict mypy gate, and a minimum Home Assistant `2026.3.0` CI job.
- Added the Docker `ha-dev` Python `3.14` environment and a pinned minimum-Home-Assistant dependency set for release validation.
- Added `scripts/importtime_profile.py` and expanded quality-scale validator coverage.
- Updated GitHub Actions to Python `3.14`, refreshed workflow trigger paths, and bumped `stefanbuck/github-issue-parser` from `3.2.3` to `3.2.5`.
- Expanded test coverage across tariff parsing/writes, services, firmware catalog generation, diagnostics redaction, refresh performance, active-session handling, OCPP validation, Python `3.14` task naming, and minimum Home Assistant compatibility.

## v2.9.2 - 2026-04-25

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Routed IQ EV Charger device services through the target device's owning site or config entry so multi-site installs do not send start, stop, trigger, or schedule-sync requests to the wrong site when another entry has no discovered serials yet.
- Kept the "Store password for automatic reauthentication" checkbox aligned with the existing entry setting during reconfigure and reauthentication flows instead of defaulting back to storing newly entered passwords.
- Treated scheduler login-wall responses as authentication failures so Enphase auth blocks are detected during schedule sync instead of being logged as ordinary schedule fetch errors.
- Rejected charger and site services with a clear validation error when no target or owning coordinator can be resolved.
- Cancelled pending EV charger amp-restart and live-stream stop tasks during config entry unload so stale tasks cannot call the cloud client after reload or removal.
- Fixed IQ Battery profile recovery for sites where BatteryConfig reports the requested profile while the live controller remains in the previous mode, and restored BatteryConfig write XSRF bootstrapping when `schedules/isValid` rejects the initial preflight with `403`.

### 🔧 Improvements
- Added refresh performance diagnostics, including per-stage timing and cloud-call counts for steady and fast polling.

### 🔄 Other changes
- Split large API, battery runtime, sensor, and coordinator helper logic into smaller typed modules with focused regression coverage.
- Bumped the integration manifest version to `2.9.2`.

## v2.9.1 - 2026-04-24

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Rejected advisory firmware update install requests with a clear Home Assistant error so IQ Gateway and IQ EV Charger firmware entities remain status-only.
- Aligned Charge from Grid battery schedule writes and toggles with the Enlighten web flow, including ITC disclaimer acceptance, CFG validation preflight handling, and lean CFG settings commits.
- Handled unavailable EV charger session-history cache states so failed or missing cache lookups retry on the normal session-history cadence instead of every fast coordinator poll, while preserving stale valid data when available.
- Seeded AC Battery status and last-reported data from the battery status endpoint when the dedicated AC Battery devices page does not return parsed rows.

### 🔧 Improvements
- Reduced coordinator refresh latency by dynamically planning only due follow-up endpoint families and by running post-status EVSE enrichment lookups concurrently.
- Improved refresh pipeline structure and grouped refresh execution so topology updates can be deferred until related refresh stages complete.
- Added session-history cache-state diagnostics to make valid, stale-reused, and unavailable cache entries visible in diagnostics.

### 🔄 Other changes
- Added codespell, quality-scale, and quality-scale evidence validation coverage to CI and pre-commit.
- Added the checked-in quality scale evidence file and expanded validator test coverage.
- Corrected the manifest integration type to `hub`.
- Updated contributor workflow guidance.
- Bumped the integration manifest version to `2.9.1`.

## v2.9.0 - 2026-04-23

### 🚧 Breaking changes
- None

### ✨ New features
- Added advisory firmware update entities for IQ Gateway and IQ EV Chargers, including region-specific release-note links and charger rollout gating from Enphase feature flags.

### 🐛 Bug fixes
- Fixed IQ Battery schedule create, save, and delete flows so CFG/DTG/RBD changes now send the follow-up `batterySettings` apply write Enphase requires before the schedule family leaves the cloud-side `pending` state.
- Enabled the "Store password for automatic reauthentication" checkbox by default when the Enphase sign-in form opens during initial setup, reconfigure, and reauthentication flows.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.9.0`.

## v2.8.6 - 2026-04-21

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Switched same-profile IQ Battery reserve changes to the BatteryConfig settings compatibility write path so reserve-only updates apply reliably on sites where the profile endpoint returns success without changing the effective reserve.
- Restored the normal battery write-access refresh, debounce checks, and settings-write lock for same-profile reserve-only updates so the new compatibility write path preserves the existing guard rails.
- Kept EV charger charging, app-auth, green-charging, and Storm Guard switch states sticky while Enphase writes settle so Home Assistant toggles no longer snap back briefly after a successful command.

### 🔧 Improvements
- Reduced EV charger refresh-path latency by fetching scheduler payloads concurrently across chargers during sync refreshes, and made session-history freshness adaptive so active/recently-ended sessions refresh sooner while idle chargers keep background refreshes off the main coordinator hot path.

### 🔄 Other changes
- Bumped the integration manifest version to `2.8.6`.

## v2.8.5 - 2026-04-19

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed `Battery settings update was rejected by Enphase (HTTP 403 Forbidden)` loops on EMEA sites where the legacy BatteryConfig bootstrap failed to acquire an XSRF token. The client now performs a GET against `siteSettings` and reads the `x-csrf-token` response header — matching the `battery-profile-ui.enphaseenergy.com` web UI — before falling back to the previous POST `schedules/isValid` shape.
- Fixed the standalone IQ Battery schedule validation service so it correctly interprets Enphase's raw `isValid` responses and reports validation failures consistently.
- Stopped battery schedule refreshes from overwriting control-derived enabled state with conflicting `/schedules` entry flags, and prevented disabled CFG/DTG/RBD families from selecting the wrong schedule record when Enphase echoes temporary schedule entries as `isEnabled: true`.
- Added local IQ Battery schedule overlap validation before schedule create/update writes so Home Assistant rejects conflicting windows consistently even when Enphase returns misleading cross-family `409` errors, and treated profile-cancel `409 ALREADY_PROCESSED` responses as benign no-op results.
- Localized the IQ Battery scheduler UI and runtime validation errors across all shipped locales, and tightened translation tests so untranslated user-facing error paths cannot regress silently.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.8.5`.

## v2.8.4 - 2026-04-18

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Restored the EV charger and IQ Battery scheduler editors for entries that had not explicitly chosen scheduler options yet by defaulting both `Enable EV Charger Scheduler` and `Enable Battery Scheduler` to on until those settings are set manually.

### 🔧 Improvements
- Reduced refresh-path overhead for EV charger lookups by capping concurrent per-serial scheduler/config/auth fetches and by refreshing session-history filter criteria once per site cache window instead of repeating that call for every charger.
- Removed duplicated diagnostic and schedule metadata from Enphase entities so Home Assistant exposes a smaller, less repetitive attribute surface across cloud, site energy, battery, AC battery, heat pump, and update entities.

### 🔄 Other changes
- Updated `AGENTS.md` contributor workflow guidance for the repository.
- Bumped the integration manifest version to `2.8.4`.

## v2.8.3 - 2026-04-18

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Redacted EV charger session auth identifiers and tokens from downloadable diagnostics and removed raw session/auth identifiers from the last-session sensor attributes so Home Assistant history no longer stores those values.
- Finalized IQ Battery schedule add/update/delete handling so rejected Enphase schedule writes now raise validation errors cleanly instead of failing as generic service errors.

### 🔧 Improvements
- Enforced minimum EV charger polling intervals in the options/runtime paths and added cooldown tracking for `summary_v2` and EVSE timeseries failures so transient cloud issues do not trigger overly aggressive retry loops.
- Aligned the IQ EV Charger scheduler editor with the IQ Battery scheduler pattern: the editor now keeps a stable schedule selection, supports explicit create mode, exposes dedicated refresh/save/delete buttons, and uses translated weekday/time labels across the helper entities.
- Finalized the IQ Battery scheduler editor flow with clearer schedule labels, improved default selection and create/edit state handling, and success notifications after save/delete actions.

### 🔄 Other changes
- Refactored redundant Enphase helper and runtime utility implementations to reduce duplicated logic across entity setup, cleanup, labels, firmware helpers, and related initialization paths.
- Updated internal API documentation and test coverage for the EV charger and battery scheduler/editor flows.

## v2.8.2 - 2026-04-17

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Hardened IQ Battery BatteryConfig writes for issue `#460` by using endpoint-specific request planning and a stateless raw-cookie browser compatibility path on affected sites: profile writes now retry without `devices` and then without `source`, battery-settings writes can retry without `source` on `supportsMqtt=true` sites and fall back to `acceptedItcDisclaimer: true`, and schedule create/update/delete writes now use the same cookie-backed compatibility flow instead of failing with `403`.
- Fixed IQ Battery schedule parity for DTG/RBD in Home Assistant: RBD on/off toggles no longer invent a schedule when Enphase reports `rbdControl.enabled` without any saved RBD schedule.
- Restored correct gating for the `Manage IQ Battery Schedules` option so the generic battery schedule editor is shown when that option is enabled, the duplicate dedicated CFG/DTG/RBD schedule time and limit editors are hidden in that mode, and the plain CFG/DTG/RBD control switches still remain available.
- Fixed Home Assistant battery schedule services so Enphase `schedules/isValid` preflight `403` responses are treated as optional compatibility failures instead of crashing `add_schedule` with an internal server error on affected sites.

### 🔧 Improvements
- Keep the IQ Battery shutdown-level control available when Enphase still returns explicit `veryLowSoc` values, even if `batteryLimitSupport=false` is present in site settings, so working production sites are not hidden by an over-strict capability flag.
- Rationalised the battery schedule editor by defaulting it to a valid schedule selection after refresh, auto-falling back to create mode only when no schedules exist, and replacing raw schedule IDs with translated, readable schedule labels in the selector.
- Updated the BatteryConfig API reference to document the verified profile, battery-settings, and schedule request/response shapes and the validated compatibility fallbacks.

### 🔄 Other changes
- Bumped the integration manifest version to `2.8.2`.

## v2.8.0 - 2026-04-17

### 🚧 Breaking changes
- None

### ✨ New features
- Added battery schedule parity tooling on supported battery sites: public `force_refresh`, `add_schedule`, `update_schedule`, `delete_schedule`, and `validate_schedule` services; schedule inventory summary sensors; and an on-device battery schedule editor with selection, weekday controls, and CRUD buttons.

### 🐛 Bug fixes
- Coalesced concurrent stored-credential reauthentication attempts into a single in-flight login and added a cooldown after rejected auth refreshes so one expired or blocked Enlighten session does not fan out into a login storm or hit the account’s active-session cap.
- Stabilized derived EV charger power around suspend and resume transitions by treating `SUSPENDED_EV` as non-charging for power purposes and reseeding the lifetime baseline when charging starts again, preventing stale non-zero readings after pauses and inflated first values after a resume.
- Fixed stuck `System Profile Status` updates by only clearing local battery-profile pending state after Enphase reports the change is no longer pending and the request has either settled locally or exceeded a post-write grace window.
- Reduced external battery profile refresh latency by aligning BatteryConfig profile/settings cache TTLs to the active poll cadence instead of holding stale data for a fixed five minutes.
- Fixed BatteryConfig bootstrap handling so failed `isValid` preflights keep the existing `BP-XSRF-Token` instead of poisoning subsequent battery settings/profile writes with a bad token.

### 🔧 Improvements
- Simplified the battery schedule editor UI by collapsing the duplicate edit/create entity sets into one shared form, hiding weekday toggles by default, and separating the integration options into `Enable EV Charger Scheduler` and `Enable Battery Scheduler`.

### 🔄 Other changes
- Bumped the integration manifest version to `2.8.0`.

## v2.8.1 - 2026-04-17

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed BatteryConfig bootstrap handling so failed `isValid` preflights keep the existing `BP-XSRF-Token` instead of poisoning subsequent battery writes with a bad token.
- Restored the profile-write compatibility fallback that retries `PUT /profile/<site>` without `devices` after a `403`, fixing reserve/profile changes on affected production sites while keeping the BatteryConfig bootstrap fix in place.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.8.1`.

## v2.7.14 - 2026-04-16

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed battery reserve/profile updates on affected production sites by routing writes directly through the validated API-level mixed-auth BatteryConfig flow instead of the older runtime-side `official_web_lean` and external-compatible fallback sequence that Enphase was still rejecting with `403`.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.14`.

## v2.7.13 - 2026-04-16

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Refined BatteryConfig-backed battery reserve/profile writes by using the validated mixed-auth browser flow for profile updates, retrying without `devices` on rejected payloads, and preferring fresh `BP-XSRF-Token` cookies over stale XSRF values on affected installs.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.13`.

## v2.7.12 - 2026-04-16

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Hardened BatteryConfig-backed battery reserve/profile writes by preserving the browser-style request path used by working sites and adding compatibility fallbacks for alternate auth and payload shapes observed on affected installs.
- Suspended automatic stored-credential reauthentication for 24 hours after repeated rejected refresh attempts so optional HEMS endpoint `401` loops stop re-triggering Enphase login attempts every few minutes and no longer escalate into broader temporary auth blocks.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.12`.

## v2.7.11 - 2026-04-14

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Decoupled the charge-from-grid main toggle from schedule state so supported battery sites can update CFG enablement even when Enphase has not exposed a dedicated schedule payload yet.
- Aligned BatteryConfig request handling and related API documentation with the current first-party Enphase web variants for issue `#460`, reducing drift from the browser client shape used by battery settings flows.
- Relaxed EV charger manual and scheduled start strictness for issue `#544` so `start_charging` still prefers amp-bearing payloads but now falls back to no-level variants when older IQ 40 backends reject `chargingLevel` as invalid.
- Fixed HEMS device lifetime sensors so zero-only primary EVSE, Heat Pump, and Water Heater placeholder buckets still trigger the dedicated HEMS fallback when needed, while zero-valued results copied from that fallback now report `0.0 kWh` instead of `Unavailable`.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped GitHub Actions dependencies by updating `actions/github-script` from v8 to v9 and `softprops/action-gh-release` from v2 to v3.
- Bumped the integration manifest version to `2.7.11`.

## v2.7.10 - 2026-04-12

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Restored the standard Enlighten browser-style `Accept`, `User-Agent`, and `X-Requested-With` headers on the external-compatible BatteryConfig retry path for issue `#460` so the fallback write flow no longer trips Enphase `406 Not Acceptable` checks while still suppressing the rejected auth headers.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.10`.

## v2.7.9 - 2026-04-12

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Trimmed the external-compatible BatteryConfig retry headers for issue `#460` so the fallback write path now omits extra browser defaults like `Accept`, `User-Agent`, and `X-Requested-With` while keeping the XSRF-only cookie retry path intact.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.9`.

## v2.7.8 - 2026-04-12

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Relaxed Envoy history migration validation so lower Enphase Energy totals now raise a detailed confirmation warning instead of blocking the flow, while preserving blocking checks for incompatible totals and unload failures.
- Fixed the external-compatible BatteryConfig retry path so suppressed `Authorization` and `X-CSRF-Token` headers are actually removed from the merged retry request for issue `#460`.
- Fixed heat-pump power reporting for issue `#443` by deriving the `heat_pump_power` sensor from the change in cumulative HEMS heat-pump energy over the reported sample window instead of exposing the cumulative energy bucket itself as watts.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.8`.

## v2.7.7 - 2026-04-11

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Detect Enphase browser login-wall HTML responses on JSON/text API endpoints, surface a dedicated temporary-auth-block repair issue, and persist a 24-hour auth cooldown after a rejected stored-credential refresh so blocked sessions fail fast instead of repeatedly hammering the cloud API.
- Improved BatteryConfig write compatibility for stubborn `403 Forbidden` sites by making schedule validation send `forceScheduleOpted` only for CFG, retrying rejected battery writes once with an external-client-style auth shape, and enriching DTG enable toggles to match the broader payload observed in a working third-party client.

### 🔧 Improvements
- Expanded `docs/api/api_spec.md` with the additional BatteryConfig observations from a working third-party integration so the repository now records the alternate JWT bootstrap, user/site discovery, CFG disclaimer, and DTG toggle request shapes relevant to issue `#460`.

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.7`.

## v2.7.6 - 2026-04-10

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed heat-pump daily energy semantics by sourcing the primary `heat_pump_daily_energy` sensor from `/pv/systems/<site>/today`, preserving HEMS split daily values independently for diagnostics, and keeping heat-pump entities available through short-lived inventory/runtime UID churn and stale-data windows.
- Added the `X-CSRF-Token` header alongside the existing XSRF token handling for BatteryConfig write requests so battery profile, settings, storm-guard, and schedule updates continue working when Enphase requires both CSRF header variants.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.6`.

## v2.7.5 - 2026-04-09

### 🚧 Breaking changes
- None

### ✨ New features
- Added beta selectable cloud support for Enphase AC Battery as a dedicated device type using `BatteryConfig.hasAcb`, including AC Battery discovery, sleep-mode controls, telemetry sensors, refreshed diagnostics, and documented AC Battery cloud endpoints.

### 🐛 Bug fixes
- Coalesced concurrent stored-credential reauthentication attempts into a single in-flight login and added a cooldown after rejected auth refreshes so one expired or blocked Enlighten session does not fan out into a login storm or hit the account’s active-session cap.
- Stabilized derived EV charger power around suspend and resume transitions by treating `SUSPENDED_EV` as non-charging for power purposes and reseeding the lifetime baseline when charging starts again, preventing stale non-zero readings after pauses and inflated first values after a resume.
- Fixed stuck `System Profile Status` updates by only clearing local battery-profile pending state after Enphase reports the change is no longer pending and the request has either settled locally or exceeded a post-write grace window.
- Refreshed microinverter lifetime energy sensors on the normal inverter polling cadence instead of holding the production totals until the next site-local day, while keeping the last known totals available during inverter production endpoint cooldowns and failures.
- Relaxed charge-from-grid schedule time visibility so supported battery sites can surface schedule window entities from the existing battery-settings window even before Enphase reports a dedicated CFG schedule ID.

### 🔧 Improvements
- Split the repository Docker workflows into a pinned `ha-dev` contributor container and a separate `ha-runtime` Home Assistant runtime container based on the official image, making local UI verification more reliable.
- Exposed battery schedule window and write-pending attributes on the related battery schedule switches, limits, and time entities to make delayed Enphase cloud updates easier to understand.
- Documented the newly observed mobile/web HAR endpoints in `docs/api/api_spec.md` and clarified in `README.md` that battery schedule start/end values are separate Home Assistant `time` entities.

### 🔄 Other changes
- Removed the redundant EV charger site/type device from the device registry and extracted shared runtime helpers to simplify coordinator internals without changing supported charger functionality.
- Bumped the integration manifest version to `2.7.5`.

## v2.7.4 - 2026-04-07

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Restored microinverter sensor availability after the `v2.7.3` Enlighten compatibility changes by separating inverter inventory refreshes from the broader topology endpoint cooldown, preventing successful topology polls from suppressing later inverter fetches and leaving microinverter entities unavailable.
- Prevented `Grid Control Status` from flapping between `Ready` and `Unknown` after transient `grid_control_check` failures by keeping the last confirmed state valid for the full endpoint cooldown window before the next retry.

### 🔧 Improvements
- None

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.4`.

## v2.7.3 - 2026-04-07

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Matched the documented Enlighten browser header profiles across implemented login, site, inverter, EV, and HEMS web endpoints so optional reads, EV controls, and initial authentication continue working when the cloud service enforces route-specific `Accept` and `Referer` handling more strictly, including a browser-form login fallback when `login.json` is rejected with `406 Not Acceptable`.
- Switched Enlighten web and auth traffic to a browser-style `User-Agent` after Enphase started rejecting Home Assistant-branded requests with `406 Not Acceptable`, restoring the affected battery, inverter, and grid-control reads in local verification.

### 🔧 Improvements
- Added a shared guardrail layer for read-only Enlighten endpoint families, including bounded concurrency, cooldown tracking, optional-endpoint suppression, manual-refresh bypass handling, and diagnostics-safe per-family health reporting.
- Reduced repeat traffic to optional/detail endpoints by caching successful battery-status, inverter inventory/status, and inverter production refreshes against their endpoint-family TTLs, keeping inverter production on a once-per-day cache by default and preventing repeated failed retries from hammering Enphase.
- Added regression coverage for the route-specific request headers, auth fallback, endpoint-family guardrails, and the new success-cache behavior used by login, site inventory/runtime, EV, battery, inverter, and HEMS web API methods.
- Suppressed noisy warning logs when the optional HEMS lifetime endpoint returns HTML instead of JSON and is already being treated as unavailable.

### 🔄 Other changes
- Bumped the integration manifest version to `2.7.3`.

## v2.7.1 - 2026-04-06

### 🚧 Breaking changes
- None

### ✨ New features
- Added an optional `Migrate Envoy history` assistant to the integration Options flow. It can take over selected Enphase Envoy energy entity IDs for compatible site energy sensors so Home Assistant Energy history can continue under this integration, with backup warnings, explicit confirmation, validation, Envoy-to-Enphase mapping suggestions, archived legacy Envoy energy entities, and automatic Envoy unload/reload so other Envoy entities remain available after migration.

### 🐛 Bug fixes
- Treated battery LED/status state `16` as `idle` so battery status sensors no longer report that upstream state as unknown.

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v2.7.0 - 2026-04-06

### 🚧 Breaking changes
- None

### ✨ New features
- Added support for managing DTG and RBD battery schedule toggles through the battery settings flows so affected sites can control those schedules more reliably from Home Assistant.

### 🐛 Bug fixes
- Improved heat-pump stale-data handling so older upstream samples are treated more safely and heat-pump entities stay more consistent when fresh telemetry is delayed.
- Fixed stale EV charge-mode select alias cleanup so outdated aliases do not linger after the current charge-mode entity mapping changes.
- Fixed EVSE suspended-charging power estimation so charger power reporting stays more accurate while a session is paused or otherwise suspended.

### 🔧 Improvements
- Continued the coordinator refresh-runner extraction work to simplify the refresh pipeline and reduce internal coordinator complexity without changing supported functionality.

### 🔄 Other changes
- Improved the GitHub issue-labeling automation workflow used for repository maintenance.
- Updated GitHub Actions dependencies by bumping `actions/checkout` from v4 to v6 and `actions/setup-python` from v5 to v6.

## v2.6.9 - 2026-04-04

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Clarified EV charger current-control applicability in Green and Smart modes so Home Assistant only exposes the related controls when Enphase can act on them immediately, and updated the translated user-facing messaging to explain those mode constraints more clearly.
- Added battery diagnostics availability details so diagnostics exports capture the parsed battery sensor availability state more completely when troubleshooting missing or intermittent battery entities.
- Preserve the last known EV lifetime energy baseline when the cloud summary payload temporarily omits `lifeTimeConsumption`, preventing EV charger power attributes from collapsing to null during active sessions.

### 🔧 Improvements
- None

### 🔄 Other changes
- Extracted the discovery snapshot manager into its own module to simplify internal coordinator and inventory state handling without changing supported functionality.

## v2.6.8 - 2026-04-03

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Aligned EVSE, site energy, heat-pump, inverter, and battery power/energy entities around stable sample timestamps, stopped synthesizing EVSE measurement time from poll time when the upstream sample time is missing, and moved EVSE power derivation onto refresh-time coordinator snapshots so power and energy readings stay internally consistent.
- Added targeted EVSE diagnostics for charger connector transitions, including charge-mode source, charge-current source, and recent transition snapshots to make Green-mode resume issues easier to capture from a single diagnostics export.

### 🔧 Improvements
- None

### 🔄 Other changes
- Removed coordinator facade shims and introduced the new inventory view plumbing to simplify internal entity wiring and coordinator state handling without changing supported functionality.
- Added GitHub issue triage workflows for automatic labeling, missing-diagnostics follow-up comments, and stale blocked issue handling.
- Updated `docs/api/api_spec.md` so the documented authentication requirements match the current implementation.

## v2.6.7 - 2026-04-02

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Preserved Green mode from the live EVSE schedule summary when Enphase temporarily omits the scheduler preference, keeping `preferred_mode` and the charge-mode select stable instead of dropping to `null`/`unknown`.
- Switched heat-pump power to use the HEMS `energy-consumption` device reading as the sole source, aligned its refresh cadence to the existing 300-second HEMS daily-consumption cache, and treated missing or null `details[]` values as `0 W`.
- Made BatteryConfig schedule XSRF preflight family-aware for create, update, and delete flows so DTG/RBD schedule writes do not validate against the CFG family first.
- Preserved explicitly disabled DTG/RBD schedule state during ordinary time/limit edits while still avoiding unnecessary `isEnabled` writes for other schedule edit flows.
- Safely prune stale managed button, number, select, switch, and time entities when they no longer belong to the active Enphase inventory so orphaned helpers do not linger after device changes.

### 🔧 Improvements
- Run the service-status workflow every 30 minutes instead of hourly so the published status badge and history update more quickly.

### 🔄 Other changes
- None

## v2.6.6 - 2026-03-31

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Kept `Self-Consumption` available in the system profile selector even on sites where Enphase reports `showChargeFromGrid: false`, fixing automations that switch away from `Full Backup`.

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v2.6.5 - 2026-03-31

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Restored the `e-auth-token` header on BatteryConfig requests when auth is derived from the manager bearer cookie, fixing battery settings and related BatteryConfig writes that could still be rejected with `403 Forbidden` after the XSRF refresh succeeded.

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v2.6.4 - 2026-03-30

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Soft-failed EV charger setup when Enphase returns an HTML interstitial from the EVSE status endpoints, allowing the integration to keep loading instead of getting stuck retrying on an invalid JSON payload.

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v2.6.3 - 2026-03-30

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Added debug logging around control-write failures so failed EVSE and battery write attempts capture more actionable response details without changing the existing exception flow.
- Cleaned up stale legacy entity migration handling so old migration maps no longer linger once the corresponding entity registry entries have been migrated or removed.

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v2.6.2 - 2026-03-29

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed battery reserve availability so non-EMEA sites can keep the reserve control when the dedicated reserve-visibility flag allows editing, while EMEA sites still fall back to `cfgControl.show`.
- Added BatteryConfig parsing and profile selection support for US NEM3 `AI Optimisation` sites that expose `showAiOptiSavingsMode` and the `ai_optimisation` profile key.
- Fixed BatteryConfig XSRF refresh handling so battery writes still succeed when Enphase returns the token via lowercase cookie names, response cookies, or the session cookie jar, without dropping the existing auth cookie state after the `isValid` preflight.
- Added DTG and RBD battery schedule support for affected sites, including separate control-state parsing and create-or-update handling so those schedule families work even when no existing schedule row is present.
- Fixed coordinator and runtime state mirroring regressions uncovered during the runtime-helper extraction, preserving summary caches, type-bucket state, and restored inverter discovery snapshots while moving shared helper logic out of the coordinator.
- Switched dynamic battery, grid mode, and charge mode labels to Home Assistant's translation system so localized labels resolve correctly instead of falling back to ad hoc title-casing or direct file reads.
- Fixed HEMS heat-pump daily energy totals so zero-consumption payloads with empty `details` arrays now keep the energy entities available at `0.0 kWh` instead of `Unavailable`.

### 🔧 Improvements
- Continued the runtime ownership cleanup by extracting shared runtime and system-dashboard helpers out of the coordinator, reducing coordinator complexity while keeping battery, inventory, and heat-pump refresh behavior aligned with the dedicated runtime modules.

### 🔄 Other changes
- Expanded the service-status synthetic checks to group results by service category and cover the broader set of safe EVSE, BatteryConfig, dashboard, HEMS, timeseries, and inventory endpoints used by the integration.
- Refreshed the API reference with new endpoint captures and updated observed request and response notes.
- Finished the runtime test ownership split so coordinator, runtime-helper, battery-settings, and inventory coverage now tracks the refactored module boundaries more cleanly.

## v2.6.1 - 2026-03-29

### 🚧 Breaking changes
- None

### ✨ New features
- Added HEMS-backed heat-pump daily energy entities, including `Heat Pump Daily Energy` plus optional diagnostic breakdown sensors for daily grid, solar, and battery energy.
- Added a dedicated `Heat Pump SG-Ready Gateway Status` entity for SG-Ready gateway devices discovered in the heat-pump inventory.

### 🐛 Bug fixes
- Preserved Green mode from the live EVSE schedule summary when Enphase temporarily omits the scheduler preference, keeping `preferred_mode` and the charge-mode select stable instead of dropping to `null` or `unknown`.
- Fixed IQ Battery charge-from-grid schedule helper availability so schedule controls stay editable when an existing schedule is present even if Enphase omits parts of the capability metadata.
- Hardened battery write gating so battery profile, reserve, shutdown-level, and charge-from-grid helpers only surface when the account has confirmed owner or installer write access.
- Improved battery settings parsing and reserve-limit handling so battery reserve writes respect Enphase-provided minimum and maximum bounds instead of assuming a fixed upper limit.
- Hardened EV charger auth/config requests and gateway inventory fallbacks so auth settings, config metadata, and connectivity details remain available across more Enphase payload and authorization variants.
- Improved HEMS heat-pump runtime and power parsing so alternate endpoint payload shapes keep runtime, SG-Ready, daily-energy, and power telemetry available instead of dropping state.

### 🔧 Improvements
- Expanded EV charger diagnostic attributes with preserved gateway connectivity details, phase-switch configuration, default charge level, and additional endpoint metadata surfaced from charger config payloads.
- Enriched heat-pump runtime and power diagnostics with endpoint timestamps, device identifiers, and daily-energy context to make diagnostics captures more actionable.

### 🔄 Other changes
- Expanded the API reference documentation for EVSE feature flags, the mobile constants endpoint, and the EV firmware-details endpoint with newer captures and observed payload notes.

## v2.6.0 - 2026-03-28

### 🚧 Breaking changes
- None

### ✨ New features
- Added AI Optimisation battery profile support, including runtime handling for the new battery profile mode.

### 🐛 Bug fixes
- Preserved Green mode when refreshing battery profile state from a fresh payload so existing battery operating mode is not lost during profile updates.
- Mapped IQ Battery LED runtime status `15` to `Idle` for battery status reporting.
- Hardened site power outlier handling so anomalous samples are filtered more safely during live power calculations.
- Stabilized heat-pump power diagnostics and standardized heat-pump runtime async boundaries so runtime refreshes keep telemetry and diagnostics consistent.

### 🔧 Improvements
- Reworked the coordinator refresh pipeline and continued the runtime ownership split by extracting battery, EVSE, heat-pump, and inventory runtime logic into dedicated helpers.
- Refactored coordinator state and diagnostics helpers and extracted remaining coordinator issue-management paths to reduce coordinator complexity and clarify runtime responsibilities.
- Redesigned runtime test ownership and expanded refactor coverage to support the runtime extraction work.

### 🔄 Other changes
- Documented the tariff API endpoint in `docs/api/`.
- Refreshed GitHub issue templates.

## v2.5.0 - 2026-03-24

### 🚧 Breaking changes
- Reworked the per-battery `Status` sensor to report IQ Battery LED runtime state (`Charging`, `Discharging`, `Idle`, or `Unknown`) instead of the prior diagnostic `status/statusText` health label. The raw numeric LED code is now exposed in the sensor `state` attribute, and the battery charge sensor no longer exposes `led_status`.
- Removed the legacy battery inventory count entity and battery-level `Battery Active Microinverters` diagnostic sensor.

### ✨ New features
- Added a diagnostic `Battery CFG Schedule Status` sensor to expose cloud/Envoy CFG schedule sync state (`None`, `Pending`, or `Active`).
- Added the `Update CFG Schedule` service to update the charge-from-grid schedule start time, end time, and charge limit in one atomic operation.

### 🐛 Bug fixes
- Further hardened lifetime-derived site power startup restoration so same-bucket, zeroed, or inconsistent restored history is discarded instead of being reused as live wattage after Home Assistant restart.
- Blocked charge-from-grid schedule time and limit writes while Enphase still reports the CFG schedule as pending Envoy sync, preventing conflicting updates.
- Switched existing CFG schedule edits from delete-and-recreate to in-place `PUT /schedules/{id}` updates, preserving the live schedule while changes are applied.
- Fixed HEMS heat-pump power and event endpoint fallbacks so alternate payload shapes and optional HTML responses no longer break runtime power selection or wipe event diagnostics.

### 🔧 Improvements
- None

### 🔄 Other changes
- Documented the observed IQ Battery LED/runtime state legend and additional API endpoint behavior in the API reference.

## v2.4.1 - 2026-03-22

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed lifetime-derived `Current Grid Power` and `Current Battery Power` startup restoration so stale zeroed restore state no longer produces impossible spike values after Home Assistant restart, including legacy restore entries that did not persist the previous calculation method.

### 🔧 Improvements
- Refactored shared power-sensor restore parsing so EV charger and site lifetime power sensors use the same safe numeric restore helpers for timestamps, power values, and reset markers.

### 🔄 Other changes
- None

## v2.4.0 - 2026-03-22

### 🚧 Breaking changes
- Replaced the legacy heat-pump `SG-Ready Gateway` entity with runtime-backed heat-pump runtime entities, including dedicated `Heat Pump Runtime Status`, `Heat Pump Connectivity Status`, `Heat Pump SG-Ready Mode`, and `Heat Pump Runtime Last Reported` sensors.

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed EV charger charge-mode state fallback so temporary scheduler payload gaps no longer drop the last known preferred mode or force misleading idle/immediate state transitions.
- Fixed the derived `Current Grid Power` sensor so tiny or skewed lifetime-energy timestamp gaps no longer create impossible import/export spikes. The interval floor now also applies when restoring the last live site-power samples after restart.
- Fixed heat-pump runtime, SG-Ready, and daily-consumption reporting to use the updated HEMS runtime and energy-consumption endpoints instead of inferring operating state from inventory health.
- Fixed the `Current Production Power` sensor so malformed live-power payloads no longer clear the entity immediately; the last good sample and attributes are now retained and restored while invalid payload shapes are logged for diagnostics.

### 🔧 Improvements
- Split heat-pump runtime status, connectivity status, SG-Ready mode, and component-status entities so the heat-pump layout aligns more closely with the other device families.

### 🔄 Other changes
- Documented HEMS heat-pump runtime states and SG-Ready mappings in the API reference notes.

## v2.3.5 - 2026-03-19

### 🚧 Breaking changes
- Replaced the split `Current Grid Import Power` and `Current Grid Export Power` entities with a single signed `Current Grid Power` sensor. Import is positive and export is negative.
- Renamed the live production-power entity key from `current_power_consumption` to `current_production_power` to align the entity surface with the observed `get_latest_power` endpoint semantics.

### ✨ New features
- Added restore support for the last two live lifetime-energy samples so lifetime-derived site power sensors can calculate immediately after restart when enough prior live data is available.

### 🐛 Bug fixes
- Fixed lifetime-derived site power sensors so they no longer expose stale or nonsensical startup wattage when only incomplete lifetime-energy history is available.
- Fixed heat-pump power selection so stable HEMS inventories continue ranking alternate device payloads when the previously selected source reports zero or empty samples, avoiding stale low-power picks on delayed backend updates.

### 🔧 Improvements
- Removed stale deprecated split grid-power entities during sensor sync and localized the new `Current Grid Power` label across all supported locales.
- Reduced the cached site lifetime-energy refresh interval from 15 minutes to 5 minutes so energy sensors and lifetime-derived power sensors update more closely to the underlying Enphase interval data.
- Renamed the mislabelled live production-power display name to `Current Production Power`.

### 🔄 Other changes
- None

## v2.3.4 - 2026-03-19

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed derived `Grid Import Power`, `Grid Export Power`, and `Battery Power` site sensors so they wait for the first real lifetime-energy sample before calculating current watts, preventing lifetime totals from being exposed as instantaneous power. Battery Power now also lives under the Enphase Cloud service with the other site aggregate power sensors.

### 🔧 Improvements
- Added regression coverage for the first-real-sample baseline behavior and cloud device association for derived site power sensors.

### 🔄 Other changes
- None

## v2.3.3 - 2026-03-19

### 🚧 Breaking changes
- None

### ✨ New features
- Added derived `Grid Import Power`, `Grid Export Power`, and signed `Battery Power` site sensors based on lifetime energy flows, complementing the existing site solar production power sensor for Home Assistant Energy Dashboard setups.

### 🐛 Bug fixes
- Inferred missing Heat Pump interval metadata and normalized float interval values so runtime telemetry remains available on sites that omit or vary interval metadata. (#389)

### 🔧 Improvements
- Localized the new derived site power sensors across all supported integration locales. (#390)
- Expanded regression coverage for derived site power sensors and Heat Pump interval metadata inference. (#389, #390)

### 🔄 Other changes
- Updated the README feature summary to call out the new derived site power sensors. (#390)

## v2.3.2 - 2026-03-18

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed Heat Pump runtime diagnostics and power sampling edge cases so telemetry stays more reliable across runtime refresh paths. (#385)
- Fixed site-energy import handling and sparse-import fallback behavior, including corrected site power labeling. (#386)

### 🔧 Improvements
- Expanded regression coverage for Heat Pump runtime diagnostics, power sampling, and site-energy import fallback behavior. (#385, #386)

### 🔄 Other changes
- Refreshed the README screenshot gallery with theme-aware light and dark images.
- Updated the API spec notes to match the site-energy import handling changes. (#386)

## v2.3.1 - 2026-03-14

### 🚧 Breaking changes
- None

### ✨ New features
- Added endpoint-level payload health diagnostics so malformed-payload state, stale-cache usage, and recovery details are captured consistently for coordinator, summary, session-history, and EVSE-timeseries refresh paths.

### 🐛 Bug fixes
- Refined heat-pump vitals power selection so HEMS-backed heat-pump telemetry chooses the intended power source more reliably. (#374)
- Fixed battery entity/control gating to rely on battery site-settings support flags instead of stale or incomplete runtime hints. (#375)
- Fixed HEMS heat-pump power refreshes to retry date windows more safely when Enphase rejects specific request dates. (#377)
- Fixed malformed JSON and invalid-shape handling across runtime refresh paths so valid cached charger/site data can be reused temporarily instead of immediately dropping entities unavailable or escalating a single bad endpoint into a full cloud-outage repair.
- Fixed EVSE status payload classification so non-object success payloads are treated as structured payload failures and flow through the same stale-if-error recovery path.

### 🔧 Improvements
- Improved payload troubleshooting by attaching structured, redacted payload-failure signatures to diagnostics and transition-based warning/recovery logs instead of repeatedly logging raw decode failures.
- Improved cloud/site diagnostic attributes to expose payload failure source, endpoint, and stale-data usage for easier field troubleshooting.
- Expanded regression coverage for payload resilience, recovery logging, stale-cache reuse, diagnostics redaction, and endpoint health tracking.
- Hardened HEMS/repository debug logging redaction so payload/debug summaries stay useful without leaking sensitive identifiers. (#379, #382)

### 🔄 Other changes
- Updated repository contribution workflow guidance for Docker formatting checks. (#378)

## v2.3.0 - 2026-03-13

### 🚧 Breaking changes
- None

### ✨ New features
- Added a HEMS support preflight check from the system dashboard summary endpoint so HEMS-backed discovery and heat-pump telemetry can be enabled or skipped earlier and more reliably on a per-site basis. (#365)

### 🐛 Bug fixes
- Fixed startup topology restore and deferred migration handling so restored discovery state, registry migrations, and background startup work no longer race during setup. (#357)
- Fixed HEMS refresh regressions by shortening support-preflight, HEMS inventory, and heat-pump power cache windows so stale or empty HEMS data is not held for several minutes. (#372)
- Fixed EVSE daily-energy timeseries refreshes to request the active local day explicitly via `start_date`, restoring charger energy updates after the topology refactor regression. (#372)

### 🔧 Improvements
- Improved topology performance by separating topology-only updates from state refreshes, caching inventory summary derivations, and avoiding unnecessary registry resyncs when device metadata is unchanged. (#366)
- Expanded regression coverage for startup restore/migrations, HEMS support preflight, topology performance paths, and the HEMS/EVSE regression fixes. (#357, #365, #366, #372)

### 🔄 Other changes
- Documented additional system dashboard endpoints, including summary, master-data, devices-table, devices-tree, status, show-livestream, and range-testing routes. (#358, #359, #360, #361, #362, #364)
- Updated repository maintenance files and GitHub Actions dependencies/configuration. (#368, #369, #370, #371)

## v2.2.3 - 2026-03-13

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed EVSE daily and lifetime timeseries requests to use the required `site_id` query parameter so charger energy fallback endpoints no longer fail with `400 BAD_REQUEST`.

### 🔧 Improvements
- Added regression coverage for the EVSE timeseries `site_id` request parameter handling.

### 🔄 Other changes
- Updated the API spec to document the EVSE timeseries `site_id` requirement and example requests.

## v2.2.2 - 2026-03-13

### 🚧 Breaking changes
- None

### ✨ New features
- Added a cloud current power consumption sensor for site-level live load visibility. (#348)
- Added EVSE timeseries energy fallback paths to preserve charger energy reporting when primary realtime/session sources are incomplete. (#347)

### 🐛 Bug fixes
- Fixed BatteryConfig writes and schedule CRUD flows for EMEA sites, including region-specific auth/header handling. (#340)
- Fixed fast-poll interval fallback handling so charger polling stays aligned with configured intervals. (#350)
- Treated optional system-dashboard and unsupported HEMS endpoints as soft failures instead of allowing them to cascade into misleading payload/auth errors. (#346)
- Hardened system-dashboard diagnostics parsing and fallback handling for Enphase dashboard routes that return unexpected HTML or partial data. (#352)
- Improved auth failure diagnostics by logging the exact request that received a `401` and the stored-credential reauth retry outcome.

### 🔧 Improvements
- Reused recent HEMS inventory payloads when refreshes temporarily fail and surfaced HEMS freshness/staleness details on Heat Pump entities and diagnostics.
- Expanded regression coverage for BatteryConfig EMEA writes, EVSE timeseries fallback behavior, fast-poll fallback handling, optional dashboard/HEMS failures, auth retry logging, and hardened dashboard parsing.

### 🔄 Other changes
- Documented the integration activation checklist and cleaned up API spec notes. (#349)
- Documented the filtered site-device inventory endpoint and refreshed related API docs. (#353)

## v2.2.1 - 2026-03-11

### 🚧 Breaking changes
- None

### ✨ New features
- Added dry-contact settings diagnostics and expanded dry-contact debug visibility. (#342)
- Added system dashboard device diagnostics sourced from Enphase's dashboard endpoints. (#344)

### 🐛 Bug fixes
- Fixed microinverter discovery and tightened site-energy entity gating so unsupported site-energy paths do not surface incorrectly. (#343)
- Fixed Home Assistant reauthentication flow compatibility for cores that expect the standard `reauth_confirm` step, preventing `Invalid flow specified` failures during reauth.
- Hardened unload/update-listener handling so disabled or failed entries do not trigger self-reloads and partial setup states no longer fall into `ConfigEntryState.FAILED_UNLOAD` when unloading.
- Treated optional HEMS HTML/non-JSON fallback pages as endpoint unavailability instead of payload failures to reduce noisy logs and avoid misleading optional-endpoint errors.

### 🔧 Improvements
- Added regression coverage for reauth compatibility, partial-unload handling, optional HEMS non-JSON responses, and related config-entry lifecycle paths.

### 🔄 Other changes
- None

## v2.2.0 - 2026-03-10

### 🚧 Breaking changes
- Raised the minimum supported Home Assistant version to `2024.12.0` to align the integration and development environment with Python 3.13.

### ✨ New features
- Added IQ EV charger firmware-details support, including per-charger firmware update entities.
- Added HEMS-first inventory sourcing for Heat Pump and IQ Energy Router discovery, including support for HEMS-only router entities.

### 🐛 Bug fixes
- Normalized dry-contact device mapping and migrated legacy standalone dry-contact registry entries back to the gateway device.
- Fixed heat-pump power timeseries filtering to prefer documented HEMS `device_uid` values while preserving fallback behavior when metadata is missing.
- Treated EVSE feature flags as advisory hints so runtime-supported charger controls remain available even when cloud feature-flag payloads are stale or misleading.
- Fixed battery reserve and charge-from-grid control availability on EMEA sites by preferring `cfgControl` visibility flags when they are present.

### 🔧 Improvements
- Modernized Python 3.13 compatibility paths by switching to stdlib timeout helpers, tightening runtime dataclasses/serialization, and removing obsolete compatibility branches.
- Expanded diagnostics and API documentation for charger firmware details, EVSE feature flags, HEMS inventory sourcing, and battery control support provenance.
- Added regression coverage for charger firmware updates, HEMS-first inventory, dry-contact normalization, cfgControl-based battery control availability, and Python 3.13 compatibility paths.

### 🔄 Other changes
- None

## v2.1.4 - 2026-03-08

### 🚧 Breaking changes
- None

### ✨ New features
- Added a dedicated `Heat Pump SG Ready Active` binary sensor and clearer SG Ready/contact-state reporting for heat pump sites.

### 🐛 Bug fixes
- Fixed heat pump SG Ready active-state handling when gateway payloads report mixed `Normal` and `Recommended` statuses.
- Pruned historical charger sensor registry entries during setup so legacy charger entities that are no longer created do not linger.
- Fixed EV power estimate clamping for three-phase chargers so power sensors are no longer capped at a single-phase ceiling.

### 🔧 Improvements
- Clarified system controller and dry-contact terminal diagnostic labels/descriptions for heat pump reporting.
- Added regression coverage for SG Ready reporting, stale charger-entity pruning, and phase-aware EV power clamp paths.

### 🔄 Other changes
- Added wiki-published 30-day service-status history with incident summaries, linked the README status badge to the history page, and tightened workflow failure handling for unexpected history fetch/show errors.

## v2.1.3 - 2026-03-05

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Handled malformed/non-JSON cloud payloads as a dedicated payload failure class to avoid unexpected coordinator crashes and preserve predictable backoff/error state.
- Sanitized payload failure reporting so diagnostics/state attributes now store bounded summaries instead of raw response body fragments.
- Fixed reauthentication flow compatibility for Home Assistant cores that invoke `async_step_reauth` without positional entry-data arguments.

### 🔧 Improvements
- Added regression coverage for payload failure classification/sanitization and reauth flow invocation compatibility.

### 🔄 Other changes
- None

## v2.1.2 - 2026-03-03

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Pruned coordinator/session-history runtime caches by active charger serial/day to prevent stale state from persisting across refreshes.
- Hardened unload cleanup so schedule-sync shutdown and runtime cache cleanup run after platform unload succeeds.
- Removed stale schedule-slot switch entities after repeated missing slot refreshes to prevent orphaned toggle entities.

### 🔧 Improvements
- Updated repository URLs after rename across docs, blueprints, manifest metadata, and firmware catalog fetch URLs.

### 🔄 Other changes
- Added regression coverage for runtime cache pruning, unload cleanup, session-history state pruning, and stale schedule-slot cleanup.

## v2.1.1 - 2026-03-02

### 🚧 Breaking changes
- None

### ✨ New features
- Added firmware catalog discovery and firmware update entities for IQ Gateway and Microinverter firmware tracking.
- Added region-specific firmware catalog routing so release metadata resolves correctly across locales/countries.
- Merged dry-contact details into the IQ Gateway diagnostics sensor payload.

### 🐛 Bug fixes
- Fixed Heat Pump power becoming unavailable when HEMS pointers do not align with site payload paths.
- Handled HEMS power `422 date-validation` responses gracefully to preserve sensor availability.
- Fixed Heat Pump sensor labels across all shipped locale files.

### 🔧 Improvements
- Avoid creating Heat Pump and Water Heater site lifetime-energy sensors when those channels are not available for the site.
- Disabled firmware version checks in the integration by default (firmware catalog/update code remains in place for re-enable later).

### 🔄 Other changes
- None

## v2.1.0 - 2026-03-01

### 🚧 Breaking changes
- None

### ✨ New features
- Added Heat Pump device support, including setup/reconfigure selection and dedicated device handling.
- Added IQ Gateway diagnostic sensors for IQ Energy Router monitoring.
- Added lifetime energy sensors for EVSE, Heat Pump, and Water Heater devices with HEMS data support.

### 🐛 Bug fixes
- Fixed Heat Pump reconfigure state handling and device linking behavior.
- Skipped retired IQ Energy Router inventory members when building gateway diagnostics.

### 🔧 Improvements
- Hardened lifetime-energy payload normalization and fallback handling for device lifetime sensors.

### 🔄 Other changes
- Documented IQ Energy Router and Heat Pump HEMS monitoring endpoints and aligned API reference docs.
- Added/expanded regression coverage for lifetime energy sensors, IQ Energy Router diagnostics, Heat Pump onboarding/reconfigure flows, and translation updates.

## v2.0.3 - 2026-02-24

### 🚧 Breaking changes
- None

### ✨ New features
- Added an IQ Gateway `Storm Alert Opt Out` button that bulk-opt-outs all active (non-opted-out) Storm Guard alerts with one request per alert and no-ops when no active alerts exist.

### 🐛 Bug fixes
- Fixed `System Profile Status` getting stuck on `Updating...` after cloud-side profile convergence by reducing stale cache effects during pending profile updates.
- Fixed pending profile resolution by clearing pending state from both storm-guard profile and battery settings payload convergence paths.
- Fixed pending profile matching for `select`-driven system-profile changes to clear once the effective profile matches, even when backend reserve/subtype echo differs.

### 🔧 Improvements
- Improved Storm Alert diagnostic sensor accuracy so `Active` reflects alerts that are not opted out, including robust handling of mixed/legacy alert payload shapes.
- Added pending-profile debug visibility with `pending_requires_exact_settings` on `system_profile_status` attributes.

### 🔄 Other changes
- Added regression coverage for pending-profile cache bypass and convergence clearing paths.

## v2.0.2 - 2026-02-23

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed a startup timeout path where Home Assistant bootstrap could wait on `ScheduleSync.async_start()`; schedule sync startup now runs via background-task APIs so integration setup no longer blocks bootstrap.

### 🔧 Improvements
- Added regression coverage for schedule sync startup task scheduling paths (`config_entry` background task, `hass` background task fallback, and legacy `hass.async_create_task` fallback).

### 🔄 Other changes
- None

## v2.0.1 - 2026-02-23

### 🚧 Breaking changes
- None

### ✨ New features
- Added locale/country-aware nominal-voltage fallback mapping for power-estimation defaults when API voltage is unavailable.

### 🐛 Bug fixes
- Use API `operatingVoltage` to populate `Nominal Voltage (V)` when available, keep it user-editable, and use the configured value in calculations.
- Removed the hardcoded `240V` nominal-voltage fallback.
- Set battery reserve and shutdown minimum from API `veryLowSocMin` (fallback `5%`).
- Fixed stale legacy cloud-error entity placement by migrating legacy cloud-error unique-id variants to the `Enphase Cloud` device.
- Prevent unsupported gateway meter diagnostics from remaining permanently `Unavailable` by pruning unsupported meter entities once inventory is known.

### 🔧 Improvements
- Expanded diagnostics redaction to include site/device identifiers (site IDs, serials, names, and network-identifying fields) in exports.
- Hardened cloud-entity migration logic to sweep and rehome older cloud-diagnostic entity variants.

### 🔄 Other changes
- Added/updated regression tests across voltage fallback, battery reserve/shutdown minimum handling, diagnostics redaction, cloud-entity migration, and gateway meter pruning.
- Maintained 100% coverage for touched integration modules.
- Changes based on feedback from discussion [#297](https://github.com/barneyonline/ha-enphase-ev-charger/discussions/297).

## v2.0.0 - 2026-02-22

### 🚧 Breaking changes
- v2.0 migrates from the legacy `Enphase Site` device anchor to type devices (`Gateway`, `Battery`, `System Controller`, `EV Chargers`, etc.), so existing device-targeted automations/services may need re-selection.
- Device selection moved from per-charger selection to category-based selection.

### ✨ New features
- Added site-level BatteryConfig controls:
  - System Profile controls
  - battery settings (battery mode, charge-from-grid toggles, schedule times, shutdown level)
- Added OTP-gated grid control workflow:
  - services: `request_grid_toggle_otp`, `set_grid_mode`
  - entities: `Request Grid Toggle OTP` button and `Grid Mode` sensor
  - updated OTP helper/script blueprint behavior
- Added type-based device inventory ingestion and type-device diagnostics.
- Added microinverter support:
  - `Microinverters` setup category
  - shared `Microinverters` device
  - per-inverter lifetime sensors
  - site-level microinverter diagnostic sensors
- Added battery telemetry expansion:
  - site-level battery telemetry sensors
  - per-battery status/health/cycle/last-reported diagnostics
  - backup history calendar
- Split cloud diagnostics to a dedicated `Enphase Cloud` device.
- Moved site energy flow sensors to the cloud device and default-enabled them (with migration support).

### 🐛 Bug fixes
- Hardened BatteryConfig/System Profile/Storm Guard writes with clearer, user-facing validation errors (including 401/403 handling).
- Fixed Home Assistant event-loop blocking warning by priming integration version metadata in executor context.
- Fixed duplicate/malformed device model and SKU presentation.
- Fixed microinverter lifetime energy unit display (`kWh`).
- Fixed battery last-reported behavior and recorder handling for noisy timestamp entities.
- Prevented auto-resume from issuing start requests when charger mode is `GREEN_CHARGING`.
- Fixed Safe Mode amps fallback so forced safe-limit behavior applies only while actively charging.

### 🔧 Improvements
- Standardized non-cloud device naming to `IQ <Device>` and stabilized type-device naming/identity behavior.
- Canonicalized gateway/controller/meter typing and migrated legacy site-anchored entities to gateway/type devices.
- Improved Gateway diagnostics with dedicated connectivity, meter, and system-controller entities.
- Improved diagnostics metadata/attribute structure across battery, gateway, cloud, and inverter paths.
- Renamed integration display name to **Enphase Energy** (domain remains `enphase_ev` for compatibility).
- Updated sensor/device placement and pending-state UX:
  - moved `system_profile_status` and `storm_alert` to IQ Gateway
  - moved charger `storm_guard_state` and `charger_authentication` into the Sensor section
  - `system_profile_status` now shows `Updating...` while pending
  - `storm_guard_state` now shows `Updating` while pending

## v2.0.0b6 – 2026-02-22

### 🚧 Breaking changes
- None

### ✨ New features
- Added the `Microinverters` category to initial setup selection so it appears consistently during onboarding (not only in options/reconfigure flows).

### 🐛 Bug fixes
- Fixed Home Assistant event-loop blocking warnings by priming integration version metadata from `manifest.json` in the executor.
- Fixed BatteryConfig control authentication/headers to align with API expectations across System Profile, Charge From Grid, and Storm Guard flows.
- Added explicit 401/403 handling for Storm Guard writes so websocket service calls return actionable validation errors instead of raw client exceptions.
- Fixed duplicate device model/SKU presentation across EV Charger, IQ Battery, and Microinverter devices.
- Fixed microinverter lifetime energy unit display to `kWh` (was incorrectly shown as `MWh`).
- Fixed battery last-reported behavior for site-level diagnostics wiring so update/availability behavior matches other last-reported entities.

### 🔧 Improvements
- Aligned config entry title updates to `Site: <site_id>` for clearer site identification in Home Assistant.
- Increased targeted regression coverage for BatteryConfig auth/error handling, Storm Guard gating, and device info normalization paths.

### 🔄 Other changes
- None

## v2.0.0b4 – 2026-02-22

### 🚧 Breaking changes
- Upgrading from v1.9.1 migrates away from the legacy Enphase Site device anchor to type devices (Gateway, Battery, EV Chargers, etc.). Device-targeted automations/scripts/services bound to the old site device may need re-selection after upgrade.
- Per-charger selection has been replaced by category-based device selection. In v2.0, enabling EV Chargers includes discovered chargers as a group, so setups that previously kept only a subset of chargers may need post-upgrade entity disablement/reconfiguration.

### ✨ New features
- None

### 🐛 Bug fixes
- None

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v2.0.0b4 – 2026-02-22

### 🚧 Breaking changes
- Upgrading from v1.9.1 migrates away from the legacy Enphase Site device anchor to type devices (Gateway, Battery, EV Chargers, etc.). Device-targeted automations/scripts/services bound to the old site device may need re-selection after upgrade.
- Per-charger selection has been replaced by category-based device selection. In v2.0, enabling EV Chargers includes discovered chargers as a group, so setups that previously kept only a subset of chargers may need post-upgrade entity disablement/reconfiguration.

### ✨ New features
- None

### 🐛 Bug fixes
- None

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v2.0.0b4 – 2026-02-22

### 🚧 Breaking changes
- Upgrading from v1.9.1 migrates away from the legacy Enphase Site device anchor to type devices (Gateway, Battery, EV Chargers, etc.). Device-targeted automations/scripts/services bound to the old site device may need re-selection after upgrade.
- Per-charger selection has been replaced by category-based device selection. In v2.0, enabling EV Chargers includes discovered chargers as a group, so setups that previously kept only a subset of chargers may need post-upgrade entity disablement/reconfiguration.

### ✨ New features
- None

### 🐛 Bug fixes
- None

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v2.0.0b5 – 2026-02-22

### 🚧 Breaking changes
- None

### ✨ New features
- Added the `Microinverters` category to initial setup selection so it appears consistently during onboarding (not only in options/reconfigure flows).

### 🐛 Bug fixes
- Fixed Home Assistant event-loop blocking warnings by priming integration version metadata from `manifest.json` in the executor.
- Fixed BatteryConfig control authentication/headers to align with API expectations across System Profile, Charge From Grid, and Storm Guard flows.
- Added explicit 401/403 handling for Storm Guard writes so websocket service calls return actionable validation errors instead of raw client exceptions.
- Fixed duplicate device model/SKU presentation across EV Charger, IQ Battery, and Microinverter devices.
- Fixed microinverter lifetime energy unit display to `kWh` (was incorrectly shown as `MWh`).
- Fixed battery last-reported behavior for site-level diagnostics wiring so update/availability behavior matches other last-reported entities.

### 🔧 Improvements
- Aligned config entry title updates to `Site: <site_id>` for clearer site identification in Home Assistant.
- Increased targeted regression coverage for BatteryConfig auth/error handling, Storm Guard gating, and device info normalization paths.

### 🔄 Other changes
- None

## v2.0.0b4 – 2026-02-22

### 🚧 Breaking changes
- Upgrading from v1.9.1 migrates away from the legacy Enphase Site device anchor to type devices (Gateway, Battery, EV Chargers, etc.). Device-targeted automations/scripts/services bound to the old site device may need re-selection after upgrade.
- Per-charger selection has been replaced by category-based device selection. In v2.0, enabling EV Chargers includes discovered chargers as a group, so setups that previously kept only a subset of chargers may need post-upgrade entity disablement/reconfiguration.

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed missing diagnostic sensor icons, including `Active Microinverters`, `Microinverter Connectivity Status`, `Battery System Profile Status`, and `Grid Control Status`.
- Aligned icon usage across shared/common sensors, including consistent icon treatment for `Last Reported` entities.
- Corrected EV charger model naming to remove malformed/duplicated text (for example `Q EV Charger ...` formatting issues).
- Normalized gateway and microinverter connectivity status values to capitalized display text.
- Fixed battery `Last Reported` behavior by removing the site-level aggregate sensor, retaining per-battery `Last Reported` sensors, and keeping unique-ID battery prefixes.
- Resolved `unknown` state behavior for affected current/last-reported timestamp sensors.
- Excluded all `Last Reported` sensors from recorder history.

### 🔧 Improvements
- Standardized device naming to `IQ <Device>` for all non-cloud devices (for example `IQ Battery`, `IQ EV Charger`, `IQ Microinverters`, `IQ Gateway`) and restored controller device naming to `Gateway`.
- Rounded kWh-based values to 2 decimal places.
- Unified device-info layout across devices to the clean multi-line format used by EV Charger device info.
- Expanded Enphase Cloud device metadata presentation (including service/integration version where available).
- Aligned energy sensor unit presentation to consistent kWh usage.

### 🔄 Other changes
- None

## v2.0.0b3 – 2026-02-21

### 🚧 Breaking changes
- None

### ✨ New features
- Reworked onboarding to a category-based `Select Devices` step that shows integration device groups (instead of charger-only selection), defaults discovered categories to enabled, keeps the shared scan interval control, and stores category selections for runtime entity gating ([#279](https://github.com/barneyonline/ha-enphase-ev-charger/pull/279)).
- Added category-based device toggles in Configure Options, preserved unknown stored type keys, and forced integration entry titles to numeric site IDs across setup/reconfigure/reauth paths ([#280](https://github.com/barneyonline/ha-enphase-ev-charger/pull/280)).
- Split out a dedicated `Enphase Cloud` device and moved cloud diagnostics to it; added a battery `Last Reported` type-level sensor with aggregate reporting attributes ([#283](https://github.com/barneyonline/ha-enphase-ev-charger/pull/283)).
- Moved site energy flow sensors to the cloud device and enabled them by default, with migration support for existing entities ([#286](https://github.com/barneyonline/ha-enphase-ev-charger/pull/286)).
- Switched the grid OTP helper blueprint to a Companion App actionable-notification reply flow and kept runtime OTP prompts in the script blueprint ([#287](https://github.com/barneyonline/ha-enphase-ev-charger/pull/287)).

### 🐛 Bug fixes
- Prevent auto-resume from issuing a start request when a charger is in `GREEN_CHARGING` mode after cloud reconnects or temporary outages ([#276](https://github.com/barneyonline/ha-enphase-ev-charger/pull/276), [issue #274](https://github.com/barneyonline/ha-enphase-ev-charger/issues/274)).
- Fixed `battery_available_energy` metadata by removing the invalid energy `state_class` assignment ([#277](https://github.com/barneyonline/ha-enphase-ev-charger/pull/277)).
- Fixed Safe Mode 8A fallback behavior so `Set Amps` is forced to the safe limit only while charging is actively true; idle states now use configured/fallback setpoints ([#284](https://github.com/barneyonline/ha-enphase-ev-charger/pull/284)).

### 🔧 Improvements
- Expanded service-status checks to cover newer BatteryConfig, diagnostics, and inverter endpoints and added optional locale-aware service-status execution support ([#277](https://github.com/barneyonline/ha-enphase-ev-charger/pull/277)).
- Refreshed type-device metadata generation (serial/model/hardware/software summaries), improved gateway/system-controller naming fallbacks, normalized EVSE model composition, and hardened stale metadata clearing rules ([#281](https://github.com/barneyonline/ha-enphase-ev-charger/pull/281)).
- Stabilized battery entity ordering migrations for charge-from-grid schedule controls, hardened battery health parsing/validation, and simplified battery/microinverter diagnostics attributes ([#282](https://github.com/barneyonline/ha-enphase-ev-charger/pull/282)).
- Refined EV charger status presentation by normalizing status labels and storm-guard naming/category behavior, with `status_raw` retained for migration/debug visibility ([#284](https://github.com/barneyonline/ha-enphase-ev-charger/pull/284)).
- Aligned microinverter diagnostics state evaluation, retired the legacy microinverter inventory sensor, and repurposed reporting-count behavior into user-facing active microinverter reporting ([#285](https://github.com/barneyonline/ha-enphase-ev-charger/pull/285)).

### 🔄 Other changes
- Updated translations (`strings.json` + all locale files) and expanded regression coverage across onboarding/options/device migration/diagnostics flows to preserve 100% coverage on touched modules ([#280](https://github.com/barneyonline/ha-enphase-ev-charger/pull/280), [#283](https://github.com/barneyonline/ha-enphase-ev-charger/pull/283), [#284](https://github.com/barneyonline/ha-enphase-ev-charger/pull/284), [#285](https://github.com/barneyonline/ha-enphase-ev-charger/pull/285)).

## v2.0.0b2 – 2026-02-17

### 🚧 Breaking changes
- None

### ✨ New features
- Added site-level battery telemetry sensors for available energy, available power, and inactive microinverter count on the `Battery` device.
- Added per-battery diagnostic sensors for status, health (SoH), cycle count, and last reported timestamp, with dynamic add/remove lifecycle sync.
- Added site-level microinverter diagnostic sensors (`Microinverter Connectivity Status`, `Microinverter Reporting Count`, and `Microinverter Last Reported`) on the shared `Microinverters` device.

### 🐛 Bug fixes
- Translate battery profile write failures (including HTTP 403/401 responses) into actionable validation errors and enforce read-only user write restrictions.
- Catch and translate System Profile selector write failures into user-facing Home Assistant errors so raw BatteryConfig HTTP exceptions no longer bubble through websocket service calls.
- Preserve the `System Controller` inventory entity during legacy cleanup by retiring only obsolete `meter`/`gateway` inventory unique IDs; avoid deleting the new `type_enpower_inventory` replacement on runtime registry sync.
- Handle system-profile write timeout errors with actionable Home Assistant messages instead of surfacing raw exceptions.
- Normalize battery storage `id` attributes to plain numeric strings without thousands separators.
- Prevent `battery_overall_status` from being misclassified as a per-battery sensor during registry sync, which could previously remove the entity after startup.
- Keep user-customized charge-from-grid schedule time entity IDs intact during migration; only rename known legacy defaults.

### 🔧 Improvements
- Remove the `Gateway Inventory` sensor and replace it with dedicated Gateway diagnostics (`Gateway Connectivity Status`, `Gateway Connected Devices`, and `Gateway Last Reported`) that prioritize actionable health and connectivity summaries.
- Add dedicated `Production Meter` and `Consumption Meter` diagnostic sensors on the shared `Gateway` device, keyed by meter `channel_type`, with meter status as state and full meter payload exposure in attributes.
- Add a dedicated `System Controller` diagnostic inventory sensor on the shared `Gateway` device (state = `statusText`) with flattened per-property attributes from the controller inventory payload.
- Move `grid_control_supported` and `grid_toggle_allowed` attribute display to the `Grid Mode` sensor and remove duplicate copies from `Grid Control Status`.
- Extend Gateway device diagnostics snapshots with normalized connectivity/status/model/firmware summaries and surfaced property-key coverage for easier gap analysis.
- Exclude volatile cloud/gateway timestamp/error-response attributes from recorder history to reduce noise (for example last success/failure/backoff metadata).
- Re-enable the new Gateway replacement diagnostics by default and localize their names via translation keys (`System Controller`, `Production Meter`, `Consumption Meter`, and gateway status sensors).
- Canonicalize meter and system-controller (`enpower`) type identifiers to the gateway (`envoy`) type so separate legacy type devices are no longer created.
- Migrate legacy `Enphase Site <site_id>` entities to the `Gateway` device and prune empty legacy site devices from the registry.
- Stabilize type-device names by removing dynamic count suffixes (for example `Microinverters (16)` -> `Microinverters`) and shift quantity detail to the device sub-name/model summary (for example `IQ7A x16`, `IQ Battery 5P x2`).
- Migrate charge-from-grid schedule time entities to deterministic `from`/`to` IDs and preserve start-then-end ordering under the schedule control.
- Promote primary battery status fields to first-class entities while keeping detailed/raw data in diagnostic attributes and diagnostics payloads.
- Localize newly added battery telemetry labels across all non-English locale files and add translation guard coverage to prevent English fallback regressions.
- Enriched microinverter type inventory and diagnostics with additional inverter API metadata: status-type counts, panel info, firmware and array summaries, latest-reported inverter details, and production-window dates.
- Filter retired microinverters from inverter inventory/status rollups so entity counts and status summaries reflect only active members.

### 🔄 Other changes
- Expanded battery controls/sensors/time-entity test coverage and maintained 100% coverage for touched integration modules.
- Added focused coordinator/sensor/diagnostics regression tests for the new microinverter alignment paths and translation keys.

## v2.0.0b1 – 2026-02-13

### 🚧 Breaking changes
- Replaced the legacy `Enphase Site <site_id>` device anchor with inventory type devices (`Gateway`, `Battery`, `System Controller`, `EV Chargers`, etc.); site-level entities/controls are now attached to type-specific devices and are skipped when that type is not present.

### ✨ New features
- Added site-level BatteryConfig profile controls.
- Added site-level Battery Settings controls (battery mode, charge-from-grid toggles, schedule start/end times, and battery shutdown level) and remapped them under inventory type devices.
- Exposed additional EV charger cloud metadata from the status/summary APIs across existing diagnostic entities (charge mode, last reported, storm alert, battery mode, and system profile status), including schedule context, firmware/network diagnostics, storm alert metadata, and battery site/profile capability flags.
- Added grid-control eligibility endpoint integration (`grid_control_check.json`) and a `Grid Control Status` diagnostic sensor that reports `ready`/`blocked`/`pending` with detailed guard-flag attributes on battery-capable sites.
- Added OTP-gated grid control services: `request_grid_toggle_otp` and `set_grid_mode` with single-site routing (`site_id`/device target), runtime `mode` + `otp` inputs, and explicit validation errors.
- Added a site-level `Request Grid Toggle OTP` button entity and a site-level `Grid Mode` sensor (`on_grid`/`off_grid`/`unknown`).
- Added a single runtime-mode script blueprint at `blueprints/script/enphase_ev/grid_mode_otp.yaml` for Home Assistant dashboards.
- Added `devices.json` inventory ingestion with canonical per-type buckets, frontend-style type naming (`<Label> (<count>)`), and retired-device filtering.
- Added read-only per-type inventory diagnostic sensors (state = active member count; attributes = normalized member details) plus type-device diagnostics snapshots.
- Added onboarding auto-discovery defaults that preselect discovered EV chargers and reconfigure controls that allow enabling/disabling charger devices.
- Added an `Inverters` integration option in setup/reconfigure that enables microinverter discovery for the selected site.
- Added a shared `Microinverters` device with one lifetime-energy sensor per inverter (MWh), including inverter metadata attributes and device-level model/status summaries.
- Added inverter endpoint integration (`inverters.json`, `inverter_status_x`, `inverter_data_x`) with ID-to-serial mapping, site-local date handling, and dynamic add/remove entity lifecycle updates.
- Added battery status endpoint integration (`/pv/settings/<site_id>/battery_status.json`) with per-battery charge sensors, aggregate battery charge/status sensors, dynamic add/remove lifecycle handling, and diagnostics payload capture under the shared `Battery` type device.
- Added a site-level `Backup History` calendar entity on the `Battery` type device, backed by `/app-api/<site_id>/battery_backup_history.json` with normalized outage intervals, coordinator caching, and diagnostics payload capture.

### 🐛 Bug fixes
- None

### 🔧 Improvements
- Improved Battery Settings write handling with optimistic updates, disclaimer auto-stamping when enabling charge-from-grid, and dedicated write lock/debounce safeguards.
- Moved safe-limit diagnostics to the Set Amps sensor (from Connector Status) and expanded Last Session attributes with session authentication metadata.
- Added EVSE lifetime energy flow parsing and exposed EVSE charging kWh as a site-energy sensor attribute.
- Remapped Gateway/Battery entities to their relevant type devices and re-parented per-serial EV charger devices via the `EV Chargers` type device when available.
- Moved `SystemProfileSelect`, `CancelPendingProfileChangeButton`, and `StormGuardSwitch` under the `Gateway` device while keeping battery-setting controls under `Battery`.
- Added runtime registry synchronization so type-device naming/parent relationships stay aligned with refreshed inventory data.
- Added hard grid-control guard enforcement (support + guard flags + OTP format + envoy serial checks), no-OTP persistence behavior, fast-poll refresh kick on successful toggle, and best-effort audit logging via `log_grid_change`.
- Documented the battery status endpoint and payload field reference in the API specification, including anonymized request/response examples and storage-level behavior notes.

### 🔄 Other changes
- Fixed full-suite `pytest tests/components/enphase_ev -q` recursion failures by resetting pytest-socket state during test setup.
- Expanded battery-settings and entity gating tests to keep changed integration modules at 100% coverage.
- Expanded coverage for inventory normalization, retired filtering, unknown type handling, type-device diagnostics, reconfigure empty-selection behavior, and service/device-action resolution with type identifiers.

## v1.9.0 – 2026-02-07

### 🚧 Breaking changes
- None

### ✨ New features
- Added Storm Guard support with a site-level Storm Guard switch, per-charger Storm Guard EV Charge switch, Storm Guard State sensor, and Storm Alert diagnostic sensor.

### 🐛 Bug fixes
- Refresh Storm Guard profile data before toggling settings so state changes use current EVSE preference values.

### 🔧 Improvements
- Normalize Storm Guard and storm alert metadata in coordinator payload handling for consistent sensor/switch availability.

### 🔄 Other changes
- Documented BatteryConfig Storm Guard profile and toggle endpoints in the API specification.

## v1.8.2 – 2026-01-31

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Prefer session history payload for last session metadata when idle so cost/duration/id fields populate correctly.

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v1.8.1 – 2026-01-30

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- None

### 🔧 Improvements
- Surface safe-limit state in connector diagnostics and reflect safe-mode amperage overrides in charging amp entities.
- Trigger a fast refresh and immediate state write when charging start fails (e.g., unplugged/not_ready) so HomeKit switches revert quickly.
- Swap site discovery to the Enlighten search API for both the integration and service-status report, with deduped site titles in the picker and updated API documentation.
- Drop the legacy single-charger status endpoint from the integration, service-status checks, and documentation.
- Align session history requests with the Enlighten web API (filter criteria call, username/requestid headers, updated payload shape, and timezone support).

### 🔄 Other changes
- None

## v1.8.0 – 2026-01-29

### 🚧 Breaking changes
- None

### ✨ New features
- Added the green charging “Use Battery for EV Charging” toggle so green-mode sessions can force battery supplementation when supported by the site summary.
- Introduced the charger authentication diagnostic sensor plus the “Auth via App” toggle so Home Assistant surfaces Enphase app/RFID requirements and lets users toggle app auth without leaving HA; start charging now logs a warning (instead of blocking) when authentication is required so the request completes once Enphase auth finishes.

### 🐛 Bug fixes
- None

### 🔧 Improvements
- Handle degraded Enlighten subservices gracefully, marking scheduler/session-history/site-energy/auth-settings availability and treating 550 session-history responses as degraded instead of erroring so sensors fall back to cache when the backend is partially offline.

## v1.7.2 – 2026-01-25

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Treat 204/205 API responses as empty JSON payloads to avoid parsing errors.
- Await the system health reachability check so connectivity status reports correctly.

### 🔧 Improvements
- Add system health labels for site summary and cache metrics across translations.

### 🔄 Other changes
- Fix the HACS integration name typo.

## v1.7.1 – 2026-01-02

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Refresh schedule helper default names when slot times change while preserving user edits.

### 🔧 Improvements
- Prefill the site selection in the config flow based on the current or first available site.

### 🔄 Other changes
- Simplified README documentation references to point to the Wiki.

## v1.7.0 – 2025-12-31

### 🚧 Breaking changes
- None

### ✨ New features
- Added schedule helper sync with scheduler-backed helpers, refresh service, and new options.
- Expanded localization support with new locale translations: bg, cs, da, el, en-AU, en-CA, en-IE, en-NZ, en-US, et, fi, hu, it, lt, lv, nb-NO, nl, pl, ro, sv-SE.

### 🐛 Bug fixes
- Preserve connector payload normalization so `dlb_active` reflects the status API when present.
- Last Session attributes now use session history metadata even when realtime session data is active.

### 🔧 Improvements
- Removed the `last_success_utc` attribute from cloud diagnostic sensors to keep metadata focused.
- Split energy aggregation/guard logic into a dedicated module to simplify coordinator responsibilities.
- Synced `strings.json` with locale translations for services, issues, device automation, and system health metadata.
- Removed the stale device automation action translation and rely on entity translations for site-level names.
- Added service section translations for advanced options and filled site ID service field labels.
- Replaced literal unit strings with Home Assistant unit constants for consistent unit handling.

### 🔄 Other changes
- Documented the `dlbActive` connector field in the cloud status API spec.

## v1.6.1 – 2025-12-27

### 🚧 Breaking changes
- Removed phase and DLB attributes from the Connectivity binary sensor and dropped the legacy `dlb_status` attribute.

### ✨ New features
- Added the Electrical Phase diagnostic sensor.
- Expanded Last Session sensor attributes with session history metadata (IDs, timing, cost, and profile details).

### 🐛 Bug fixes
- Fixed power reporting when a charger is suspended.

### 🔧 Improvements
- Status now reports the `offline_since` timestamp alongside existing diagnostics.
- Improved live stream polling lifecycle to better manage fast-refresh windows.

### 🔄 Other changes
- Updated README documentation and entity tables to reflect the latest sensor and attribute model.

## v1.6.0 – 2025-12-24

### 🚧 Breaking changes
- None

### ✨ New features
- Added Site Consumption lifetime energy sensor for total site usage alongside the existing site energy sensors (disabled by default).
- Validated manually entered site IDs during setup, blocking non-numeric values with a friendly error.
- Added MFA login support with an OTP verification step and resend flow in the config flow.

### 🐛 Bug fixes
- Allowed cookie-only authentication when the login response returns an empty JSON payload.
- Fixed grid import fallback for non-solar sites.
- Fixed MFA resend handling and reauthentication logging.

### 🔧 Improvements
- Added MFA translations and extended authentication/config-flow test coverage.

### 🔄 Other changes
- Documented pre-push coverage checks for touched modules in the developer guidelines.

## v1.5.2 – 2025-12-21

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Fixed site lifetime energy kWh conversion by treating lifetime buckets as Wh values (no interval scaling), preventing over/under-counted totals.
- Corrected site lifetime energy flow mappings for grid import/export and consumption to align with the Enlighten payload fields.
- Fixed site-only setup by making charger serials optional, skipping charger entity creation when enabled, and always registering site energy entities.

### 🔧 Improvements
- None

### 🔄 Other changes
- Expanded config flow and site energy regression coverage and added translations for the new site ID validation error.

## v1.5.1 – 2025-12-12

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Corrected site lifetime energy bucket scaling by applying the reported interval minutes, fixing over/under-counted totals in the Energy Dashboard.

### 🔧 Improvements
- Site energy diagnostics now record the payload interval and source unit (W vs Wh) to aid troubleshooting.

### 🔄 Other changes
- Expanded site energy regression coverage to lock in interval handling.

## v1.5.0 – 2025-12-12

### 🚧 Breaking changes
- None

### ✨ New features
- Site lifetime energy sensors (Grid Import/Export, Solar Production, Battery Charge/Discharge) for the Home Assistant Energy Dashboard; disabled by default and restored across restarts.
- Site-only setup path and option toggle to keep the integration running for sites without chargers while still exposing site data.

### 🐛 Bug fixes
- Grid import fallback now subtracts battery supply so self-consumption is no longer double-counted as grid usage.
- Site energy sensors remain available when only restored state is present, avoiding dropouts when the backend omits lifetime data temporarily.

### 🔧 Improvements
- Diagnostics include site energy cache details and options expose the site-only toggle for easier troubleshooting.

### 🔄 Other changes
- Documented the lifetime energy endpoint in the API spec and added translations for the new site energy sensors.

## v1.4.7 – 2025-11-27

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Align the Last Session energy sensor with the energy device class by reporting a total state class, eliminating Home Assistant warnings about incompatible state classes.

### 🔧 Improvements
- None

### 🔄 Other changes
- Removed the GitHub workflow that auto-posted an `@codex review` comment on pull requests.

## v1.4.6 – 2025-11-26

### 🚧 Breaking changes
- Removed separate Connection, Session Duration, Commissioned, and Charger Problem sensors in favor of consolidated attributes (see below).

### ✨ New features
- Last Session sensor replaces Energy Today, reporting the most recent session’s energy with duration, cost, range, and charge-level attributes without daily resets.

### 🐛 Bug fixes
- Last Session now prefers session history when real-time totals are zeroed or missing, preserves zero-energy sessions, and avoids wiping the most recent session when idle samples report zero energy.

### 🔧 Improvements
- Status sensor now exposes commissioned and charger problem flags as attributes.
- Connected binary sensor now carries connection interface, IP, phase mode, and DLB status as attributes.

### 🔄 Other changes
- Updated translations and docs to reflect the new sensor/attribute model and dockerized test guidance.

## v1.4.5 – 2025-11-24

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Start Charging button, switch, and service calls now honor the charger’s configured charge mode (Manual, Scheduled, or Green) so scheduler-driven or solar-only sessions are no longer forced into Manual mode when kicked off from Home Assistant.

### 🔧 Improvements
- The Enlighten start-charging API discovery now caches independent “include charging level” and “scheduler-driven” request variants, preventing repeated retries and making charge mode transitions faster and more reliable.

### 🔄 Other changes
- Expanded API, coordinator, button, and switch tests to capture the new charge-mode-aware behaviour and to keep coverage at 100%.

## v1.4.4 – 2025-11-17

### 🚧 Breaking changes
- None

### ✨ New features
- Added German, Spanish, and Brazilian Portuguese translations so the config flow, entities, and diagnostics match your Home Assistant language.

### 🐛 Bug fixes
- None

### 🔧 Improvements
- Changing the Charging Amps number while a charger is actively running now pauses, waits ~30 seconds, and restarts the session so the updated amp limit applies immediately without waiting for the next plug-in.
- System Health and diagnostics now expose the session history cache TTL, entry count, and in-progress enrichment tasks to simplify diagnosing high-frequency energy refreshes.

### 🔄 Other changes
- Refactored the coordinator into dedicated summary/session helper modules and expanded the coordinator, sensor, helper, and system health test suites to close the remaining Codecov coverage gaps.

## v1.4.3 – 2025-11-12

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Cloud Backoff Ends now exposes the backoff expiry as a timestamp entity and schedules a single refresh when the window finishes, eliminating the per-second state churn that crashed the UI when opening that sensor's history.
- Removed the stale `backoff_seconds` attribute from Cloud Backoff Ends since the timestamp entity already carries the necessary context and attributes no longer update each second.

### 🔧 Improvements
- Hold the coordinator in fast polling for a minute whenever a charger toggles between idle and charging so dashboards and automations pick up new states without waiting for the slow interval.

### 🔄 Other changes
- Split the start/stop API helpers and expand the coordinator/helper/unit test coverage to lock in the fast-poll and diagnostics behaviour.

## v1.4.2 – 2025-11-09

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Reset the Energy Today sensor cleanly at local midnight even when Enlighten omits session timestamps so stale totals no longer carry into the next day.
- Keep the Cloud Backoff Ends diagnostic sensor counting down once per second so the remaining duration no longer stalls at zero while a backoff is active.

### 🔧 Improvements
- Collect rich site diagnostics (last success and failure details, HTTP status codes, network/DNS counters, backoff windows, and phase timings) for repairs, System Health, and downloadable diagnostics to make outage triage easier.
- Consolidate charger metadata by exposing IP address, dynamic load balancing status, phase mode, and commissioning state on the Connection sensor and surfacing amp limits on the Set Amps sensor, trimming redundant diagnostic entities.
- Harden the Energy Today sensor by normalizing session metadata, persisting the latest session totals across restarts, and rescheduling session enrichment when Enlighten data drifts so dashboards stay accurate.
- Attach full site metrics to reauthentication repair issues and clear them automatically after a successful credential refresh so guidance stays actionable.

### 🔄 Other changes
- Expand the Home Assistant test suite with comprehensive API, coordinator, entity, and diagnostics coverage to guard the new behaviour.

## v1.4.1 – 2025-11-01

### 🚧 Breaking changes
- None

### ✨ New features
- None

### 🐛 Bug fixes
- Reset the Energy Today sensor at local midnight even when Enlighten only reports session totals, ensuring the Energy Dashboard continues to increment correctly across days.

### 🔧 Improvements
- Enrich cloud diagnostics by surfacing DNS failures and the remaining backoff window so you can tell when the next retry will occur.
- Streamline reconfigure and reauthentication flows by locking the existing site selection and providing a descriptive `wrong_account` message when the configured site differs from the newly selected one.

### 🔄 Other changes
- Auto-assign every new GitHub issue to `barneyonline` so triage stays consistent.

## v1.4.0 – 2025-10-26

### 🚧 Breaking changes
- None

### ✨ New features
- Enphase site diagnostics now surface a dedicated Cloud Error Code sensor with descriptive context and raw response metadata so outages are easier to triage from Home Assistant.
- Connector Status sensor now exposes the cloud-side status reason so automations can react to the underlying pause cause (for example, insufficient solar or load management).

### 🐛 Bug fixes
- Ensure the Energy Today sensor resets at the start of each local day even when using session totals.

### 🔧 Improvements
- Reclassify Enphase site diagnostics sensors and align their device classes so cloud reachability, latency, and error metadata land under the diagnostics category while remaining available through outages.
- Simplify Energy Today sensor attributes and localize the range added value using the user's preferred length unit.
- Remove the redundant Cloud Last Error sensor, standardize inactive cloud states to `none`, and emit ISO-formatted timestamps for Cloud Backoff Ends.
- Integrate Codecov coverage reporting into CI, guard uploads in reusable workflows, skip uploads on fork pull requests, and publish pytest results to Codecov analytics to keep telemetry reliable.
- Avoid concurrency deadlocks in the reusable workflow so coverage jobs cannot block other contributors.

### 🔄 Other changes
- Expand automated coverage across the integration, including API client, switch module, service helpers, and diagnostics regression tests.
- Harden GitHub Actions by granting minimally scoped permissions across workflows to address code scanning alerts.
- Refresh the issue templates to capture the context needed for troubleshooting.
- Document official Enphase API status/error codes, capture connector status behaviours, and tidy related README badges/workflows in the EV cloud API spec and docs.

## v1.3.1 – 2025-10-25

### 🚧 Breaking changes
- None

### ✨ New features
- Energy sensors: drive the Energy Today reading from the status API session energy (falling back to lifetime deltas) and expose plug timestamps, energy, range, cost, and charge level metadata via attributes.

### 🐛 Bug fixes
- Charging controls: persist the requested charging state, auto-resume sessions that fall into `SUSPENDED_EVSE` after reconnects, and restore charging automatically after Home Assistant restarts or cloud outages.

### 🔧 Improvements
- None

### 🔄 Other changes
- None

## v1.3.0
- Charger discovery: automatically register new Enlighten chargers at runtime so freshly installed hardware appears without reconfiguring the integration.
- Coordinator & diagnostics: streamline the first refresh, record backend phase timings, and surface additional error/backoff counters through diagnostics and System Health.
- Charging safeguards: block start requests while the EV is unplugged, raise translated validation errors, and keep switches/buttons in sync with charger reality.
- Testing & tooling: migrate the integration tests under `tests/components/enphase_ev`, refresh fixtures, and align the Docker dev image with Home Assistant’s test harness.

## v1.2.6
- Localisation: add full French translations for the integration strings.
- Docs: note supported languages and bump the integration manifest version.

## v1.2.5
- Coordinator: anchor HTTP and network backoff windows to the configured slow polling interval (and any dynamic interval overrides) so recovery pacing always respects user settings.
- Coordinator: surface the last successful sync, last failure metadata, and the current backoff end as tracked fields and keep site-level diagnostics entities available during cloud outages.
- Diagnostics: add dedicated site sensors for the last error code/message and the active backoff expiry timestamp, and expose the same metadata as attributes on the site cloud reachability binary sensor and existing site latency sensor.

## v1.2.4
- Coordinator: expand HTTP error handling to apply exponential backoff to every response while respecting `Retry-After`, improving stability during cloud outages and throttling.

## v1.2.3
- Charging controls: hold the requested charging state for up to 90 seconds after start/stop commands so the Home Assistant switch and buttons stay steady while the cloud catches up, clearing the hold as soon as the backend confirms the change.
- Coordinator: treat the newer `SUSPENDED_*` connector status variants as active sessions and share the temporary state expectation across all control entry points.
- Docs & tests: document the expanded connector status enums and add regression coverage for the expectation window.
- Tooling: publish a zipped copy of `custom_components/enphase_ev` as a release asset automatically when a GitHub release is created.

## v1.2.2
- Start/Stop: treat HTTP 400 “already in charging state” responses as a successful no-op so the charging switch remains on when a session is already running.
- Coordinator: mark chargers as active when the connector reports CHARGING/FINISHING/SUSPENDED to recover the correct state immediately after restarts.
- Docs: refresh the README with screenshots, consolidate documentation under `docs/`, remove the obsolete integration design drafts, and document the resilient switch behaviour.

## v1.2.1
- Control commands: include bearer authorization on all start/stop/trigger requests and log sanitized details when every variant fails with HTTP 400.
- Session history: throttle enrichment with a configurable interval, back off for 15 minutes after server errors, and surface a dedicated DNS resolution warning.
- Maintenance: wrap cookie-jar lookups with `yarl.URL` objects to silence the upcoming aiohttp `filter_cookies` deprecation.

## v1.2.0
- Session history: document the Enlighten session history endpoint, cache daily results, expose per-session energy/cost metadata via the Energy Today sensor, and trim cross-midnight sessions so only the in-day energy is counted.
- Lifetime energy & fast polling: ignore transient lifetime resets while keeping genuine ones, refresh cached session snapshots when data jumps, and align fast polling windows so dashboards stay stable during user actions.
- Charging services: clamp Start Charging requests to each charger's amp limits, reuse the last set amps when callers omit a value, and keep buttons/selectors in sync with the supported range.

## v1.1.0
- Authentication: auto-populate Enlighten site discovery headers (XSRF, cookies, bearer tokens) so account sites load reliably without manual header capture.
- Services: allow targeting Start/Stop Live Stream calls by site, wiring the service schema up with site-aware selectors.
- Coordinator: tolerate the new `charginglevel` payload casing and normalise operating voltage parsing so set amps and power math stay accurate.
- Bug fixes & performance: resolve the zero-amp charging state regression, keep live stream refreshes scoped to the requested site, and stabilise power calculations by smoothing voltage updates.
- Tooling & Docs: add a Docker-based dev environment, document its usage, and extend tests for the refreshed authentication flow.

## v1.0.0
- Coordinator & options: harden API retries with exponential backoff, raise Home Assistant Repairs issues when the cloud is unreachable or rate limited, and expose an adjustable API timeout in the options flow.
- Power sensor: derive each charger's max watt throughput from the reported amps/voltage so gauges and attributes scale to the installation.
- Lifetime energy: accept genuine API resets while rejecting noise, recording reset metadata without breaking Energy dashboard statistics.
- Docs: refresh the HACS installation steps to match the current installation flow.

## v0.8.7
- Manifest: opt into Home Assistant's `import_executor` so device automation imports no longer block the event loop.

## v0.8.6
- Device registry: drop the `default_model` field from charger entries to satisfy updated Home Assistant validation.

## v0.8.5
- Services: scope start/stop/trigger actions to Enphase chargers, allow multi-device calls, surface OCPP responses, and group optional inputs under advanced sections.
- UX: tighten the clear-reauth service with site-aware targeting and improved optional site selection.
- Docs: refresh the README services table for the revised experience.

## v0.8.4
- Sensors: rename Dynamic Load Balancing status, add enabled/disabled icons, and update translations.
- Cleanup: remove the deprecated `binary_sensor.iq_ev_charger_dlb_active` and its coordinator payload.
- Tests: extend regression coverage for the updated sensor states.
- Docs: mention the Dynamic Load Balancing sensor in the README entities table.

## v0.8.3
- Remove legacy manual header flow from config/reauth paths and translations
- Update documentation and tests for login-only setup
- Add standalone HACS validation workflow and HACS json

## v0.8.2
- Diagnostics: add Connection, IP Address, and Reporting Interval sensors with translation strings and icons sourced from the Enlighten summary metadata.
- Device info: surface the charger display name alongside the model (e.g., `IQ EV Charger (IQ-EVSE-EU-3032)`).
- Maintenance: remove redundant `custom_components/__init__.py`, bump manifest version to 0.8.2, and refresh README documentation.

## v0.8.1
- Sensors: derive IQ charger power from lifetime energy deltas with 5 minute smoothing, throughput capping, and legacy state restore support to eliminate transient spikes.
- Coordinator: drop estimated `power_w` fields so sensors own the calculation and keep cross-restart continuity.
- Tests: expand regression coverage for power smoothing scenarios and coordinator outputs.

## v0.8.0b3
- Options flow: avoid deprecated `config_entry` reassignment while remaining compatible with older Home Assistant releases, and guard non-awaitable reauth callbacks to prevent crashes.
- UX: replace placeholder abort strings (already configured, reconfiguration, re-authentication) with clear human-friendly text.

## v0.8.0b2
- Options flow: call Home Assistant's base initializer instead of reassigning `config_entry` to avoid the upcoming deprecation warning in 2025.12.
- Options flow: tolerate `async_start_reauth` returning `None` on older cores by only awaiting real awaitables, fixing the crash when users request reauthentication from the options dialog.

## v0.8.0b1
- Config Flow: add Enlighten email/password login with MFA prompts, site & charger selection, automatic token refresh, and a manual header fallback for advanced users.
- API & Coordinator: rewrite the client stack to handle the wider Enlighten variants, cache summary metadata, smooth rate limiting, and persist last set amps/session data after restarts.
- Diagnostics & Tests: expand diagnostics redaction and add extensive regression coverage for the new flow, API variations, and polling behavior.

## v0.8.0b2
- Options flow: call Home Assistant's base initializer instead of reassigning `config_entry` to avoid the upcoming deprecation warning in 2025.12.
- Options flow: tolerate `async_start_reauth` returning `None` on older cores by only awaiting real awaitables, fixing the crash when users request reauthentication from the options dialog.

## v0.7.9
- Sensors: IQ EV charger power sensor now derives wattage from lifetime energy deltas, smoothing the 5-minute samples, capping throughput at 19.2 kW, and preventing large transient spikes.

## v0.7.8
- Sensors: harden the lifetime energy meter so startup zeroes and small API dips no longer reset Energy statistics; added regression coverage.
- Coordinator: preserve `config_entry` on older Home Assistant cores and reapply fast polling changes via `async_set_update_interval` when available.
- Config Flow: backport `_get_reconfigure_entry` and `_abort_if_unique_id_mismatch` helpers for legacy cores while retaining reconfigure validation.
- Tests: silence the frame helper guard for unit tests that instantiate the coordinator outside Home Assistant.
- Config Flow: add Enlighten email/password login with site & charger selection, automatic token refresh, and manual header fallback.

## v0.7.5
- Devices: correct DeviceInfo usage (kwargs) and enrich with model/model_id/hw/sw when available.
- Backfill: update existing device registry entries on setup and link chargers under the site device via via_device_id; log only when changes are needed.
- Performance: throttle summary_v2 fetches to at most every 10 minutes after initial refresh.
- Consistency: use enum device classes (BinarySensorDeviceClass, SensorDeviceClass) instead of string literals.
- UX: mark Charging switch as the device’s main feature so it inherits the device name.
- Options: default "Fast while streaming" to True.
- Lint: satisfy ruff import order and long-line rules.

## v0.7.4
- sensor: harden lifetime energy sensor for Energy dashboard
  - Use RestoreSensor to restore native value on restart.
  - Add one-shot boot filter to ignore initial 0/None sample.
  - Clamp invalid/negative samples to last good value to prevent spikes.

## v0.7.2
- Sensors: replace old daily/session energy with a new Energy Today derived from the lifetime meter
  - Monotonic within a day; resets at local midnight; persists baseline across restarts.
  - Keeps state_class total for Energy dashboard compatibility.
- Power: simplify by deriving power from the rate of change of Energy Today
  - Average power between updates; persists sampling state across restarts.
- Coordinator: expose operating voltage where available; sensors show it in attributes.
- Tests: add coverage for new daily sensor and power restore behavior.

## v0.7.3
- Docs & Badges: add dynamic Shields.io badges; remove static version text.
- Devices: enrich DeviceInfo from summary_v2 (sw/hw versions, model name/id, part/kernel/bootloader where available).
- Config Flow: add reconfiguration flow (async_step_reconfigure) with validation and in-place update; README reconfigure section.
- Tests: add reconfigure flow tests (form, submit, wrong_account abort, cURL auto-fill).
- Quality Scale: mark docs for actions/supported devices/removal as done; bump manifest quality_scale to gold.
- CI: add auto-assign workflow to assign/request review for new PRs; add quality scale validator workflow.

## v0.6.5
- Quality: diagnostics, system health translations, icon mappings, and device triggers
  - Add `quality_scale.yaml` to track Integration Quality Scale rules.
  - Diagnostics: use `async_redact_data` with a shared `TO_REDACT`, enrich config-entry diagnostics, and add per-device diagnostics.
  - System Health: add translated labels for site/poll/latency/backoff.
  - Icons: move connector status, charge mode, and charging state icons into `icons.json` state mappings.
  - Device automations: add triggers for charging started/stopped, plugged/unplugged, and faulted.

## v0.6.4
- Icons: dynamic icons for connector status, charging state, and charge modes
  - Connector Status: CHARGING/PLUGGED/DISCONNECTED/FAULTED map to friendly icons.
  - Charging binary sensor: `mdi:flash` / `mdi:flash-off`.
  - Charge Mode: MANUAL/IMMEDIATE/SCHEDULED/GREEN/IDLE map to icons.

## v0.6.3
- Diagnostics: include options, poll interval, scheduler mode cache, and header names
  - Redact sensitive fields; export current options and header names only.

## v0.6.2
- Number/Sensor: default Set Amps to 32A when unknown on startup
  - Prevents 0 A after reinstall/restart until first user action.

## v0.6.1
- Number: initialize charging amps from current setpoint on startup
  - Seed `last_set_amps` from API `chargingLevel` on first refresh/restart.

## v0.6.0
- Session Duration: normalize timestamps (ms→s); fix end time after stop.
- Sensors: remove duplicate Current Amps; keep Set Amps; improved icons/labels.
- Device info: include serial; number now stores setpoint only.

## v0.5.0
- Phase Mode: icon + mapping (1→Single, 3→Three); show 0 decimals for amps.
- Power: detect more keys; estimate from amps×voltage when missing; option for nominal voltage.

## v0.4.0
- Add Charging Amps number; add Charging switch; tests and translations.

## v0.3.0
- Charging Level → Charging Amps (A); temporary fast polling after start/stop.
- Remove unreliable schedule/connector/session miles sensors.

## v0.2.6
- Start/Stop: treat unplugged/not-active as benign; prefer scheduler charge mode.

## v0.2.5
- API headers: merge per-call headers; prefer scheduler charge mode in selector.

## Tests coverage (meta)
- Add tests for buttons, fast window, and latency/connectivity sensors.
