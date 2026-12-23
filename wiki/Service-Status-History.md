# Service Status History

- Current status: **Fully Operational**
- Last updated: `2026-12-23 09:34 UTC`
- Failed checks in latest run: `12`
- Latest failed checks: evse_management, arrays, export_limit, activation, tariff, bootstrap, events, alarms, grid_outage, topology, weather, vpp
- Retained samples: `83`
- Incident windows in last 30 days: `7`

This page is generated from synthetic checks scheduled every 30 minutes against Enphase cloud endpoints. It may miss incidents that begin and recover between checks.

## Incident Timeline

```mermaid
gantt
    title Enphase Service Status Incident Timeline (Last 30 Days)
    dateFormat  YYYY-MM-DDTHH:mm:ss
    axisFormat  %b %d
    Window start :vert, window-start, 2026-11-23T09:34:59, 0ms
    Window end :vert, window-end, 2026-12-23T09:34:59, 0ms
    section Down
    Down 1 (2026-12-16 1839 UTC) :crit, down-1, 2026-12-16T18:39:12, 60m
    Down 2 (2026-12-22 0247 UTC) :crit, down-2, 2026-12-22T02:47:48, 60m
    Down 3 (2026-12-22 2217 UTC) :crit, down-3, 2026-12-22T22:17:23, 60m
    section Degraded
    Degraded 1 (2026-12-14 2307 UTC) :active, degraded-1, 2026-12-14T23:07:45, 60m
    Degraded 2 (2026-12-17 0212 UTC) :active, degraded-2, 2026-12-17T02:12:35, 60m
    Degraded 3 (2026-12-17 1358 UTC) :active, degraded-3, 2026-12-17T13:58:20, 60m
    Degraded 4 (2026-12-20 0531 UTC) :active, degraded-4, 2026-12-20T05:31:43, 60m
```

## Incident Summary

| Status | Started (UTC) | Ended (UTC) | Duration | Failed checks |
| --- | --- | --- | --- | --- |
| Degraded | 2026-12-14 23:07 UTC | Unknown after last seen 2026-12-14 23:07 UTC | Observed 0m | battery_config, battery_runtime, session_history |
| Down | 2026-12-16 18:39 UTC | Unknown after last seen 2026-12-16 18:39 UTC | Observed 0m | battery_config, battery_runtime, discovery, evse_control, evse_management, evse_runtime, evse_scheduler, microinverters, session_history, system_dashboard, system_dashboard_details |
| Degraded | 2026-12-17 02:12 UTC | Unknown after last seen 2026-12-17 02:14 UTC | Observed 1m | activation, alarms, arrays, bootstrap, events, evse_control, export_limit, grid_outage, microinverters, session_history, tariff, topology, vpp, weather |
| Degraded | 2026-12-17 13:58 UTC | Unknown after last seen 2026-12-17 13:58 UTC | Observed 0m | activation, alarms, arrays, battery_runtime, bootstrap, events, grid_outage, microinverters, session_history, tariff, vpp, weather |
| Degraded | 2026-12-20 05:31 UTC | Unknown after last seen 2026-12-20 05:31 UTC | Observed 0m | activation, alarms, arrays, auth, bootstrap, events, export_limit, tariff, vpp, weather |
| Down | 2026-12-22 02:47 UTC | Unknown after last seen 2026-12-22 02:47 UTC | Observed 0m | activation, alarms, arrays, bootstrap, events, evse_runtime, export_limit, grid_outage, microinverters, system_dashboard, tariff, topology, vpp, weather |
| Down | 2026-12-22 22:17 UTC | Unknown after last seen 2026-12-22 22:17 UTC | Observed 0m | auth |

## Service availability

Successes divided by measured samples. Skipped, inaccessible, unsupported and throttled probes are excluded. Older samples without service data are omitted.

Service | Availability | Samples | Incidents | Last failure (UTC)
---|---:|---:|---:|---
activation | 0.00% | 30 | 29 | 2026-12-23 09:34 UTC
alarms | 60.00% | 30 | 11 | 2026-12-23 09:34 UTC
arrays | 60.00% | 30 | 11 | 2026-12-23 09:34 UTC
auth | 93.55% | 31 | 2 | 2026-12-22 22:17 UTC
battery_config | 100.00% | 30 | 0 | —
battery_runtime | 93.33% | 30 | 2 | 2026-12-18 07:51 UTC
bootstrap | 73.33% | 30 | 7 | 2026-12-23 09:34 UTC
discovery | 100.00% | 30 | 0 | —
events | 66.67% | 30 | 10 | 2026-12-23 09:34 UTC
evse_control | 0.00% | 1 | 1 | 2026-12-17 02:12 UTC
evse_management | 96.67% | 30 | 1 | 2026-12-23 09:34 UTC
evse_runtime | 96.67% | 30 | 1 | 2026-12-22 02:47 UTC
evse_timeseries | 100.00% | 30 | 0 | —
export_limit | 83.33% | 30 | 4 | 2026-12-23 09:34 UTC
grid_outage | 70.00% | 30 | 8 | 2026-12-23 09:34 UTC
inventory | 100.00% | 30 | 0 | —
microinverters | 86.67% | 30 | 4 | 2026-12-22 02:47 UTC
session_history | 93.33% | 30 | 2 | 2026-12-17 13:58 UTC
site_energy | 100.00% | 30 | 0 | —
site_live | 100.00% | 30 | 0 | —
system_dashboard | 96.67% | 30 | 1 | 2026-12-22 02:47 UTC
system_dashboard_details | 100.00% | 30 | 0 | —
system_dashboard_tree | 100.00% | 30 | 0 | —
tariff | 66.67% | 30 | 9 | 2026-12-23 09:34 UTC
topology | 73.33% | 30 | 7 | 2026-12-23 09:34 UTC
vpp | 0.00% | 13 | 12 | 2026-12-23 09:34 UTC
weather | 60.00% | 30 | 11 | 2026-12-23 09:34 UTC

### Recent service incidents

Up to 30 most recent incidents. A missing recovery time means recovery was not observed.

Service | First failure (UTC) | Last failure (UTC) | Recovery (UTC)
---|---|---|---
weather | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
vpp | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
topology | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
tariff | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
grid_outage | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
export_limit | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
evse_management | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
events | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
bootstrap | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
arrays | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
alarms | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
activation | 2026-12-23 09:34 UTC | 2026-12-23 09:34 UTC | —
vpp | 2026-12-23 02:43 UTC | 2026-12-23 02:43 UTC | —
tariff | 2026-12-23 02:43 UTC | 2026-12-23 02:43 UTC | —
activation | 2026-12-23 02:43 UTC | 2026-12-23 02:43 UTC | —
auth | 2026-12-22 22:17 UTC | 2026-12-22 22:17 UTC | —
activation | 2026-12-22 17:23 UTC | 2026-12-22 17:23 UTC | —
weather | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
vpp | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
topology | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
tariff | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
grid_outage | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
events | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
bootstrap | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
arrays | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
alarms | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
activation | 2026-12-22 09:50 UTC | 2026-12-22 09:50 UTC | —
weather | 2026-12-22 02:47 UTC | 2026-12-22 02:47 UTC | —
vpp | 2026-12-22 02:47 UTC | 2026-12-22 02:47 UTC | —
topology | 2026-12-22 02:47 UTC | 2026-12-22 02:47 UTC | —

## Latest endpoint coverage

Broad means the service contributes to the three-group outage threshold. Direct checks can change the badge alone.

Service | Probe | Badge impact | Result
---|---|---|---
auth | auth_login | Direct | OK (200)
auth | auth_token | Direct | OK (200)
discovery | site_discovery_1 | Direct | OK (200)
discovery | charger_summary_v2 | Direct | OK (200)
evse_runtime | charger_status | Direct | OK (200)
evse_scheduler | scheduler_charge_mode | Direct | unsupported or missing (400)
evse_scheduler | scheduler_green_settings | Direct | unsupported or missing (400)
evse_scheduler | scheduler_schedules | Direct | unsupported or missing (400)
session_history | session_history_criteria | Direct | OK (200)
session_history | session_history | Direct | unsupported or missing (404)
site_energy | site_energy | Direct | OK (200)
site_live | site_latest_power | Broad | OK (200)
site_live | site_show_livestream | Broad | OK (200)
evse_timeseries | evse_timeseries_daily_energy | Broad | OK (200)
evse_timeseries | evse_timeseries_lifetime_energy | Broad | OK (200)
evse_management | evse_fw_details | Broad | OK (200)
evse_management | evse_feature_flags | Broad | Failed (500)
battery_config | battery_site_settings | Broad | OK (200)
battery_config | battery_profile | Broad | OK (200)
battery_config | battery_settings | Broad | OK (200)
battery_config | battery_storm_guard_alert | Broad | OK (200)
battery_config | battery_schedules | Broad | OK (200)
battery_config | battery_schedule_validation | Broad | unavailable to account (403)
inventory | devices_inventory | Broad | OK (200)
system_dashboard | system_dashboard_summary | Broad | OK (200)
system_dashboard_tree | devices_tree_modern | Broad | OK (200)
system_dashboard_tree | devices_tree_legacy | Broad | Failed (406)
system_dashboard_details | devices_details_modern | Broad | OK (200)
system_dashboard_details | devices_details_legacy | Broad | invalid response (200)
battery_runtime | grid_control_check | Broad | OK (200)
battery_runtime | battery_backup_history | Broad | OK (200)
battery_runtime | battery_status | Broad | OK (200)
battery_runtime | dry_contacts | Broad | OK (200)
microinverters | inverters_inventory | Broad | OK (200)
microinverters | inverter_status | Broad | OK (200)
microinverters | inverter_production | Broad | OK (200)
evse_control | auth_settings | Direct | unsupported or missing (404)
arrays | panel_ratings | Informational | OK (200)
export_limit | export_settings | Informational | Failed (406)
export_limit | export_summary | Informational | OK (200)
activation | activation_devices | Informational | Failed (503)
tariff | tariff_billing | Informational | Failed (406)
tariff | tariff_current | Informational | Failed (406)
tariff | tariff_rates | Informational | Failed (406)
bootstrap | site_bootstrap | Informational | Failed (406)
events | dashboard_events | Informational | Failed (406)
alarms | standing_alarms | Informational | Failed (406)
grid_outage | grid_outage | Informational | Failed (406)
grid_profiles | grid_profiles | Informational | skipped (—)
arrays | array_inventory | Informational | Failed (406)
topology | phase_map | Informational | Failed (406)
live_auth | livestream_authorizer | Informational | skipped (—)
weather | weather | Informational | Failed (406)
vpp | vpp_lookup | Informational | Failed (406)
vpp | vpp_details | Informational | skipped (—)
vpp | vpp_events | Informational | skipped (—)

## Raw Artifacts

- [Current status.json](https://raw.githubusercontent.com/barneyonline/ha-enphase-energy/service-status/status.json)
- [30-day history.json](https://raw.githubusercontent.com/barneyonline/ha-enphase-energy/service-status/history.json)
- [30-day incidents.json](https://raw.githubusercontent.com/barneyonline/ha-enphase-energy/service-status/incidents.json)

