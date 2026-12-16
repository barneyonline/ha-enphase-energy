# Service Status History

- Current status: **Down**
- Last updated: `2026-12-16 18:39 UTC`
- Failed checks in latest run: `11`
- Latest failed checks: discovery, evse_runtime, evse_scheduler, session_history, evse_management, battery_config, system_dashboard, system_dashboard_details, battery_runtime, microinverters, evse_control
- Retained hourly samples: `73`
- Incident windows in last 30 days: `2`

This page is generated from hourly synthetic checks against Enphase cloud endpoints. It may miss incidents that begin and recover between checks.

## Incident Timeline

```mermaid
gantt
    title Enphase Service Status Incident Timeline (Last 30 Days)
    dateFormat  YYYY-MM-DDTHH:mm:ss
    axisFormat  %b %d
    Window start :vert, window-start, 2026-11-16T18:39:12, 0ms
    Window end :vert, window-end, 2026-12-16T18:39:12, 0ms
    section Down
    Down 1 (2026-12-16 1839 UTC) :crit, down-1, 2026-12-16T18:39:12, 60m
    section Degraded
    Degraded 1 (2026-12-14 2307 UTC) :active, degraded-1, 2026-12-14T23:07:45, 60m
```

## Incident Summary

| Status | Started (UTC) | Ended (UTC) | Duration | Failed checks |
| --- | --- | --- | --- | --- |
| Degraded | 2026-12-14 23:07 UTC | Unknown after last seen 2026-12-14 23:07 UTC | Observed 0m | battery_config, battery_runtime, session_history |
| Down | 2026-12-16 18:39 UTC | Ongoing (last seen 2026-12-16 18:39 UTC) | Observed at latest check | battery_config, battery_runtime, discovery, evse_control, evse_management, evse_runtime, evse_scheduler, microinverters, session_history, system_dashboard, system_dashboard_details |

## Raw Artifacts

- [Current status.json](https://raw.githubusercontent.com/barneyonline/ha-enphase-energy/service-status/status.json)
- [30-day history.json](https://raw.githubusercontent.com/barneyonline/ha-enphase-energy/service-status/history.json)
- [30-day incidents.json](https://raw.githubusercontent.com/barneyonline/ha-enphase-energy/service-status/incidents.json)

