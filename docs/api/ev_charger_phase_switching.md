# IQ EV Charger 2 phase switching

The [automatic phase switching setting][toggle] tells an eligible charger whether
it may change phases. To find out which phases actually carried current, compare
the charger's reported mode with per-phase measurements. The homeowner captures
establish no command for forcing single-phase charging.

## Reading the homeowner setting

The [portal captures in discussion #814][capture] establish the two writes and
their readback. Home Assistant requires three-phase commissioning
(`phaseCount: 3`), both `evse_phase_switching` and `phase_config_support`, and a
fresh, settled `phase_switch_config` value. The switch shows enabled for
`"auto"` and disabled for `"3"`. A status 2 response acknowledges the request.
**Update Status** tracks it until a fresh read returns the requested value,
status 1 and no pending `reqValue`, or the request fails or times out.

Earlier [owner reports][discussion] help explain why a setting might be missing.

- An IQ-EVSE-EU-3032 owner reported errors `iqevc_ms-10057` (HTTP 500) and
  `iqevc_ms-10051` (HTTP 400) when trying `"1"`. The readback stayed at `"3"`.
- Between firmware 26.5.1.12 and 26.22.1.9 the owner also removed a partner
  integration. Of the four reported flags, only `evse_phase_switching` changed
  from false to true. `phase_config_support` and `dynamic_load_supported` stayed
  true and `local_green_charging` stayed false. The reports cannot isolate the
  cause or establish a minimum firmware version.
- Dutch owners [found the setting][dutch-path] under **Menu → Settings → EV
  Charger → Advanced Settings**, [above maximum amperage][dutch-location],
  and [reported enabling it][dutch-enabled]. Other app versions may differ.

## Why the charger may change phases

In the Enphase App, open **Profile → Self-Consumption → EV charger**, choose
**Green Charging** and tap **Apply**. Home loads have priority. Check battery
use and additional schedules because either can supply power beyond the solar
surplus. The [app guide, pp. 4–6 and 10][app-guide] describes Manual Charging
as charging at the maximum configured current.

| Condition | Expected behavior and limits |
| --- | --- |
| Green Charging with surplus solar | At 6 A per phase, the [European installation brief, §6][thresholds] describes single-phase charging above 1.38 kW and below 4.2 kW, and three-phase charging above 4.2 kW. The [Australian brief, §6][au-brief] rounds the single-phase minimum to 1.4 kW. |
| Dynamic Load Balancing (DLB) | The phase with the least headroom limits three-phase charging. Below about 4.1 kW of available three-phase power, DLB can move charging to L1 even when solar surplus alone would suggest otherwise. See the [DLB brief, §1.1][dlb]. |

These nominal thresholds describe different inputs. The briefs do not specify
a dwell time, hysteresis, interruption length or restart delay. Home Assistant
leaves those decisions to the charger.

Check which meter supplies the surplus reading. For the integrated European
configuration, the [installation brief, §§3–4 and 7][commissioning] describes
an IQ Gateway Metered or IQ Combiner 3P EU with production and consumption
current transformers across all three phases, even when PV uses fewer phases.
Phase allocation and local imbalance limits matter. The [data sheet, p. 3][data-sheet]
limits Self-Consumption support to one IQ EV Charger 2. Enphase also
[announced compatible external meters][meters] in selected European markets.

## Verifying a physical transition

1. Record the charger model, firmware, country, app version, commissioning,
   meter, partner controls and whether the vehicle accepts three-phase AC.
2. During a Green Charging session, observe sustained surplus between the
   single-phase and three-phase thresholds, above the upper threshold and
   back below it. Record timestamped current on each phase at the charger
   or its circuit meter alongside grid import/export, PV, battery use,
   schedules and charger state. Look for pauses and changes in active phases.
3. Compare those timestamps with **Electrical Phase** (cloud summary
   `phaseMode`) and its `phase_switch_config`, `dlb_enabled` and `dlb_active`
   attributes. This helps distinguish a solar transition from a load limit.
   [Aggregate charger power](ev_charger_power_stream.md) cannot identify the
   active phases, and an estimate from lifetime energy can hide a short pause.

## Partner interfaces

The [partner integration white paper][partner-cloud] describes separate
interfaces. Their capabilities do not establish accepted homeowner PUT values.

| Interface | Phase control |
| --- | --- |
| Partner cloud | Authorized VPP partners can configure automatic switching ([§7.2][partner-cloud]). |
| Partner OCPP server | A custom `DataTransfer` message enables or disables automatic switching. The partner controls charging and this configuration excludes Enphase Green Charging ([§§8.3–8.5][partner-ocpp]). |
| Local energy management system | A partner can control the number of phases based on available power. Modbus/TCP requires partner onboarding and a pre-obtained Entrez token per connection. The paper supplies no phase register map or supported values ([§9][partner-local]). |

[toggle]: api_spec.md#automatic-phase-switching
[capture]: https://github.com/barneyonline/ha-energy-manager-for-enphase/discussions/814#discussioncomment-20478856
[data-sheet]: https://enphase.com/media/20630#page=3
[thresholds]: https://enphase.com/en-gb/download/iq-ev-charger-2-installation-configurations#page=9
[commissioning]: https://enphase.com/en-gb/download/iq-ev-charger-2-installation-configurations#page=5
[au-brief]: https://enphase.com/en-au/download/iq-ev-charger-2-installation-configurations-technical-brief#page=8
[app-guide]: https://enphase.com/media/25934#page=4
[meters]: https://newsroom.enphase.com/news-releases/news-release-details/enphase-energy-brings-smart-ev-charging-more-homes-across-europe
[dlb]: https://enphase.com/media/23317#page=3
[discussion]: https://github.com/barneyonline/ha-energy-manager-for-enphase/discussions/814
[dutch-path]: https://gathering.tweakers.net/forum/list_messages/2340116#r_85708474
[dutch-location]: https://gathering.tweakers.net/forum/list_messages/2340116#r_85708586
[dutch-enabled]: https://gathering.tweakers.net/forum/list_messages/2340116#r_85707716
[partner-cloud]: https://enphase.com/sites/default/files/2026-03/whp-00039-en-int-iqevc2-partner-integrations.pdf#page=11
[partner-ocpp]: https://enphase.com/sites/default/files/2026-03/whp-00039-en-int-iqevc2-partner-integrations.pdf#page=13
[partner-local]: https://enphase.com/sites/default/files/2026-03/whp-00039-en-int-iqevc2-partner-integrations.pdf#page=15
