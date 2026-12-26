# Directional battery power source validation

The four opt-in site-level power sensors share the IQ Battery device with
the directional energy sensors introduced in [#1029].
Each reports a nonnegative source-window average in watts. The Energy
Dashboard assumes omitted directions are zero, so configure all four together.
These are the Home Assistant 2026.12 power inputs.

| Sensor | Enphase `lifetime_energy` counter | Home Assistant `power_config` key |
| --- | --- | --- |
| Grid to Battery Power | `grid_battery` | `stat_rate_from_grid` |
| Solar to Battery Power | `solar_battery` | `stat_rate_from_solar` |
| Battery to Home Power | `battery_home` | `stat_rate_to_home` |
| Battery to Grid Power | `battery_grid` | `stat_rate_to_grid` |

The calculator uses raw Wh from an accepted daily response and elapsed time
between Enphase report timestamps. For example, 50 Wh over 300 seconds is
600 W. Reports under five minutes accumulate toward the minimum window.
Daily bucket width describes the aggregation period and can contain several
closer report timestamps for the current partial day. A valid interval with
unchanged counters can report 0 W. After the integration publishes a reading,
missing channels or an invalid interval make the group unavailable.

Enphase sometimes corrects the split between two directions. For example,
if grid charging falls by 1 Wh and solar charging rises by 51 Wh while the
charge meter advances by 50 Wh, only 50 Wh counts as new solar charging.
Over five minutes this gives 600 W from solar and 0 W from the grid.
The same rule applies to discharge. Each corrected pair must match the
direct change to within 0.000000001 Wh. Neither direct total may fall and
at least one must advance. The integration checks corrections between
short reports as well as across the calculation window. A verified short
transfer updates the dropout protection immediately. On restart, a window
with a partial correction starts again from a fresh baseline.

Other corrections restart the calculation. During a plausible revision,
the last measured readings keep their original timestamps and expiry.
Power updates after a full, reconciled window following the new baseline. The
counters for one or both directions and their direct aggregate can fall during
a cloud dropout, sometimes over successive reports. The group waits for both
directions and the direct aggregate in the affected pair to recover to their
pre-drop levels or for the site to enter a new day. It then seeds again. The
integration saves raw counters for restart protection separately from the
cumulative energy baseline. A revision to a closed day needs a second
advancing report with the same revised history before power can reseed,
including on reload. Power validation expects a fixed lifetime start date
and site timezone during each run. If either changes, a reload lets the new
history seed from a report newer than the saved source timestamp. A new
window is visible after its restart checkpoint has been saved. The
cumulative energy history retains its own persisted baseline. The group
stops reporting after 30 minutes without a fresh accepted window.
**Use 15-minute Power Average** applies the same rolling,
elapsed-time-weighted averaging used by Battery Power. Cloud updates can arrive
late, and the five-minute refresh cadence adds up to roughly another poll
interval under normal conditions. The source delay itself remains unmeasured.

## Historical gaps and diagnostics

A missing or inconsistent closed day lets energy continue from verified
daily counters. The saved baseline excludes later repairs to older days.
Without a baseline, tracking begins with today's readings.
When the current day is missing or inconsistent,
the four directional energy sensors hold their last verified totals with
`using_stale: true` or show Unknown if no verified total exists. Check
`last_verified_utc` for the original report time and `directional_battery_issue`
for the reason, affected field and day when available. New totals are
published only after validation. Days before battery reporting began can be empty. Power
can resume from a fresh window on the current local day. Both ends of the
window must have complete, reconciled counters. A changed historical record
still needs confirmation before a new window begins.

In downloaded diagnostics, `site_energy.meta.directional_power_last_revision`
records the latest decrease between comparable same-day reports with
advancing timestamps accepted for power validation since setup. A trusted
restart checkpoint can supply the previous counters. A repeated timestamp
with changed counters instead produces `same_clock_revision`.
`reported_at_utc` identifies the Enphase report and `decreases_wh` lists
the affected counters and the amount each fell. The `action` is
`net_reallocation` when the calculation removes a transfer or `reset_window`
when it must restart. A net reallocation still needs to pass the usual
window and plausibility checks. This record can coexist with a historical
gap and remains visible after recovery.

For the latest fetch, first check
`site_energy.fetch.directional_battery_issue` for a rejected fetch. A rejected
fetch preserves metadata from the last accepted report. For that report,
check `site_energy.meta.directional_battery_issue`. For example,
`pair_mismatch` with `field` set to `charge` means the two charging sources
did not agree with the direct charge counter on the indicated local `day`.
A current-day error takes priority over an older gap. A lifetime mismatch
has no single day. A `window_mismatch` means the changes in the counters
disagree even though the individual reports passed validation.
`same_clock_revision` means the counters changed without a new timestamp.
After restart, `checkpoint_replay` identifies a report matching the saved
power window. `awaiting_new_report` means the saved timestamp has not
advanced and the checkpoint lacks a complete power baseline for comparison.
`awaiting_history_confirmation` means the integration needs another advancing
report to confirm a change to a closed day. While confirmation is pending,
`site_energy.meta.directional_battery_confirmation_pending` is true even
when a more specific historical error is displayed. Repeated polls at the
rejected power timestamp retain the reason. The issue clears when a
newer accepted report has no detected data issue or pending confirmation.
A missing or unreadable saved energy baseline can produce
`energy_history_unavailable` even while verified power readings continue.
The issue contains no raw readings or device identifiers.
`awaiting_counter_recovery` names the charging or discharging pair that
must recover after a drop. A prior verified power reading for the same
source can establish battery support after restart when all earlier active
days fail reconciliation. It never supplies energy or watts for a new
measurement. A site without verified activity cannot qualify from zeros alone.

## Evidence available

- [#1029] summarizes two successive sanitized `lifetime_energy` responses from
  one site. Lifetime charge and discharge reconciled within 0.05% and 0.11%,
  respectively. The original capture analysis verified 1,572 date-aligned
  positions per counter across each response. All changes were confined to
  the current partial-day bucket. The two report times were 10:04:14 and
  10:09:17 AEDT on 28 November 2026, 303 seconds apart.
- The full JSON files were unavailable in this checkout. The recorded
  partial-day values below are replayed in the tests. Charge and discharge
  each had a 0 Wh window residual (0 W). Grid-to-battery averaged 35.6 W.
  The three other directions stayed unchanged. The absolute discharge
  totals differed by 1 Wh in both snapshots. This is one observed window
  from one site, with no active solar charging or discharge.
- Replaying the documented excerpts yielded one lifetime cursor with zero
  numeric battery observations. The separate current-day response reconciled
  71 + 0 = 71 Wh of charge and 2,139 + 18 = 2,157 Wh of discharge. Its three
  visible numeric quarter-hour buckets were all zero. The single report
  cursor was 24 slots and 802 seconds after the supplied start. The current-day
  response is a separate endpoint with no successive cursor in the excerpt.
- Constructed test replays cover a partial day, subminimum intervals, duplicate
  and regressed timestamps, delayed reports, rollover, and batched counters.
  A test window with 100 Wh directional charge and 50 Wh direct charge produces
  a 600 W disagreement over 300 s and is discarded. A coordinated batch of
  150 Wh over 900 s produces 600 W and can pass reconciliation even if its
  component energy was posted late. That fixture demonstrates why agreement
  alone cannot establish when the battery flow occurred.

| Wh counter | 10:04:14 AEDT | 10:09:17 AEDT | 303 s delta |
| --- | ---: | ---: | ---: |
| `grid_battery` | 199 | 202 | 3 |
| `solar_battery` | 320 | 320 | 0 |
| Direct `charge` | 519 | 522 | 3 |
| `battery_home` | 3,375 | 3,375 | 0 |
| `battery_grid` | 0 | 0 | 0 |
| Direct `discharge` | 3,376 | 3,376 | 0 |

The implementation checks both directional pairs for every candidate window.
When both sides have activity it uses the lifetime validator's rounding and
attribution allowance, the larger of 1 Wh or 5% of the direct delta. A 1 Wh
residual is 12 W over five minutes, even though its contribution to a lifetime
total is negligible. The calculator accepts an unchanged directional pair
only when its direct counter also has zero raw change. The final readings round
to the nearest watt, so movement below half a watt can display as 0 W.
These checks have fixture coverage. The available
recordings do not establish a real-world window error bound. On sites with a
known IQ Battery, the sensors are registered when directional power is enabled.
After startup or re-enabling, the last accepted group is visible until a new
window is verified or the original 30-minute source deadline expires. If there
is no fresh saved reading, the sensors show **Unknown** while waiting for an
accepted window. A checkpoint failure makes them unavailable.
After upgrading from a version that saved only source counters, the first
verified window supplies the readings for future restarts.

## Captures needed to validate accuracy

Collect timestamped, sanitized `lifetime_energy` responses at the existing
polling cadence over active charge, active discharge, and idle periods. Include
observed nonzero grid-to-battery, solar-to-battery,
battery-to-home, and battery-to-grid events, and retain repeated polls through
partial days, site-local midnight, and delayed or backfilled updates. Preserve
the arrays or a contiguous range with its matching start date, the site
timezone, the interval, `update_pending`, `last_report_date`, and each local
receipt time. Keep direct `charge` and `discharge` beside all four raw
directional arrays. A same-period gateway power recording or independently
timestamped battery flow data can identify synchronized backfill. A second
site's captures can show whether the timing behavior generalizes.

For each 5–30 minute source window, record the elapsed time, each raw delta,
the charge and discharge residuals in Wh and W, receipt lag, and any missing
or stalled channel. Identify delayed updates, changes to closed buckets, and
windows where all counters pause or catch up together. Repeat for explicitly
reported quarter-hour lifetime data before supporting that payload shape.

[#1029]: https://github.com/barneyonline/ha-energy-manager-for-enphase/pull/1029
