<img src="images/banners/energy-manager/service-status-history.png" alt="Service status history" width="100%">

- Current status: **Fully Operational**
- Last updated: `2026-12-26 08:58 UTC`
- Failed checks in latest run: `1`
- Latest failed checks: activation
- Retained samples: `87`
- Incident windows in last 30 days: `8`

This page is generated from synthetic checks scheduled every 30 minutes against Enphase cloud endpoints. It may miss incidents that begin and recover between checks.

## Incident Timeline

```mermaid
gantt
    title Enphase Service Status Incident Timeline (Last 30 Days)
    dateFormat  YYYY-MM-DDTHH:mm:ss
    axisFormat  %b %d
    Window start :vert, window-start, 2026-11-26T08:58:04, 0ms
    Window end :vert, window-end, 2026-12-26T08:58:04, 0ms
    section Down
    Down 1 (2026-12-16 1839 UTC) :crit, down-1, 2026-12-16T18:39:12, 60m
    Down 2 (2026-12-22 0247 UTC) :crit, down-2, 2026-12-22T02:47:48, 60m
    Down 3 (2026-12-22 2217 UTC) :crit, down-3, 2026-12-22T22:17:23, 60m
    section Degraded
    Degraded 1 (2026-12-14 2307 UTC) :active, degraded-1, 2026-12-14T23:07:45, 60m
    Degraded 2 (2026-12-17 0212 UTC) :active, degraded-2, 2026-12-17T02:12:35, 60m
    Degraded 3 (2026-12-17 1358 UTC) :active, degraded-3, 2026-12-17T13:58:20, 60m
    Degraded 4 (2026-12-20 0531 UTC) :active, degraded-4, 2026-12-20T05:31:43, 60m
    Degraded 5 (2026-12-24 2206 UTC) :active, degraded-5, 2026-12-24T22:06:01, 60m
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
| Degraded | 2026-12-24 22:06 UTC | Unknown after last seen 2026-12-24 22:06 UTC | Observed 0m | activation, alarms, arrays, evse_control, topology, vpp, weather |

## Service availability

Successes divided by measured samples. Skipped, inaccessible, unsupported and throttled probes are excluded. Older samples without service data are omitted.

Service | Availability | Samples | Incidents | Last failure (UTC)
---|---:|---:|---:|---
activation | 0.00% | 42 | 41 | 2026-12-26 08:58 UTC
alarms | 64.29% | 42 | 14 | 2026-12-26 02:30 UTC
arrays | 57.14% | 42 | 17 | 2026-12-26 02:30 UTC
auth | 95.35% | 43 | 2 | 2026-12-22 22:17 UTC
battery_config | 100.00% | 42 | 0 | —
battery_runtime | 92.86% | 42 | 3 | 2026-12-25 17:03 UTC
bootstrap | 73.81% | 42 | 10 | 2026-12-26 02:30 UTC
discovery | 100.00% | 42 | 0 | —
events | 66.67% | 42 | 14 | 2026-12-26 02:30 UTC
evse_control | 0.00% | 2 | 2 | 2026-12-24 22:06 UTC
evse_management | 97.62% | 42 | 1 | 2026-12-23 09:34 UTC
evse_runtime | 97.62% | 42 | 1 | 2026-12-22 02:47 UTC
evse_timeseries | 100.00% | 42 | 0 | —
export_limit | 85.71% | 42 | 5 | 2026-12-25 17:03 UTC
grid_outage | 71.43% | 42 | 11 | 2026-12-26 02:30 UTC
inventory | 100.00% | 42 | 0 | —
microinverters | 88.10% | 42 | 5 | 2026-12-25 17:03 UTC
session_history | 95.24% | 42 | 2 | 2026-12-17 13:58 UTC
site_energy | 100.00% | 42 | 0 | —
site_live | 100.00% | 42 | 0 | —
system_dashboard | 97.62% | 42 | 1 | 2026-12-22 02:47 UTC
system_dashboard_details | 100.00% | 42 | 0 | —
system_dashboard_tree | 100.00% | 42 | 0 | —
tariff | 73.81% | 42 | 10 | 2026-12-25 17:03 UTC
topology | 71.43% | 42 | 11 | 2026-12-25 22:02 UTC
vpp | 0.00% | 17 | 16 | 2026-12-25 17:03 UTC
weather | 61.90% | 42 | 15 | 2026-12-26 02:30 UTC

### Recent service incidents

Up to 30 most recent incidents. A missing recovery time means recovery was not observed.

Service | First failure (UTC) | Last failure (UTC) | Recovery (UTC)
---|---|---|---
activation | 2026-12-26 08:58 UTC | 2026-12-26 08:58 UTC | —
weather | 2026-12-26 02:30 UTC | 2026-12-26 02:30 UTC | —
grid_outage | 2026-12-26 02:30 UTC | 2026-12-26 02:30 UTC | —
events | 2026-12-26 02:30 UTC | 2026-12-26 02:30 UTC | —
bootstrap | 2026-12-26 02:30 UTC | 2026-12-26 02:30 UTC | —
arrays | 2026-12-26 02:30 UTC | 2026-12-26 02:30 UTC | —
alarms | 2026-12-26 02:30 UTC | 2026-12-26 02:30 UTC | —
activation | 2026-12-26 02:30 UTC | 2026-12-26 02:30 UTC | —
weather | 2026-12-25 22:02 UTC | 2026-12-25 22:02 UTC | —
topology | 2026-12-25 22:02 UTC | 2026-12-25 22:02 UTC | —
events | 2026-12-25 22:02 UTC | 2026-12-25 22:02 UTC | —
arrays | 2026-12-25 22:02 UTC | 2026-12-25 22:02 UTC | —
activation | 2026-12-25 22:02 UTC | 2026-12-25 22:02 UTC | —
weather | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
vpp | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
topology | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
tariff | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
microinverters | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
grid_outage | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
export_limit | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
events | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
bootstrap | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
battery_runtime | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
arrays | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
alarms | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
activation | 2026-12-25 17:03 UTC | 2026-12-25 17:03 UTC | —
vpp | 2026-12-25 09:54 UTC | 2026-12-25 09:54 UTC | —
arrays | 2026-12-25 09:54 UTC | 2026-12-25 09:54 UTC | —
activation | 2026-12-25 09:54 UTC | 2026-12-25 09:54 UTC | —
bootstrap | 2026-12-25 02:42 UTC | 2026-12-25 02:42 UTC | —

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
evse_management | evse_feature_flags | Broad | OK (200)
battery_config | battery_site_settings | Broad | OK (200)
battery_config | battery_profile | Broad | OK (200)
battery_config | battery_settings | Broad | OK (200)
battery_config | battery_storm_guard_alert | Broad | OK (200)
battery_config | battery_schedules | Broad | OK (200)
battery_config | battery_schedule_validation | Broad | unavailable to account (403)
inventory | devices_inventory | Broad | OK (200)
system_dashboard | system_dashboard_summary | Broad | OK (200)
system_dashboard_tree | devices_tree_modern | Broad | OK (200)
system_dashboard_tree | devices_tree_legacy | Broad | invalid response (200)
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
export_limit | export_settings | Informational | unsupported or missing (404)
export_limit | export_summary | Informational | OK (200)
activation | activation_devices | Informational | Failed (503)
tariff | tariff_billing | Informational | OK (200)
tariff | tariff_current | Informational | OK (200)
tariff | tariff_rates | Informational | OK (200)
bootstrap | site_bootstrap | Informational | OK (200)
events | dashboard_events | Informational | OK (200)
alarms | standing_alarms | Informational | OK (200)
grid_outage | grid_outage | Informational | OK (200)
grid_profiles | grid_profiles | Informational | skipped (—)
arrays | array_inventory | Informational | OK (200)
topology | phase_map | Informational | OK (200)
live_auth | livestream_authorizer | Informational | skipped (—)
weather | weather | Informational | OK (200)
vpp | vpp_lookup | Informational | unavailable to account (401)
vpp | vpp_details | Informational | skipped (—)
vpp | vpp_events | Informational | skipped (—)

## Raw Artifacts

- [Current status.json](https://raw.githubusercontent.com/barneyonline/ha-energy-manager-for-enphase/service-status/status.json)
- [30-day history.json](https://raw.githubusercontent.com/barneyonline/ha-energy-manager-for-enphase/service-status/history.json)
- [30-day incidents.json](https://raw.githubusercontent.com/barneyonline/ha-energy-manager-for-enphase/service-status/incidents.json)

