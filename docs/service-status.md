# Reading the Enphase service monitor

The [workflow](../.github/workflows/service-status.yml) requests a check every
30 minutes. GitHub can delay runs. The monitor uses one account and site, so
results can differ across regions, permissions and equipment. It reads cloud
data without changing device settings. The charger configuration request also
asks for `DefaultChargeLevel`. The livestream probe requests authorisation only.

## Badge and history

The [history page](https://github.com/barneyonline/ha-energy-manager-for-enphase/wiki/Service-Status-History)
lists each probe in the latest run and its effect on the badge.

| Impact | Interpretation |
| --- | --- |
| Direct | A failed main check or failure of all direct groups means Down. Other direct failures mean Degraded. |
| Broad | Three failed groups eligible for the broad outage threshold mean Degraded. Direct groups can also count towards this threshold. |
| Informational | These results appear in service history without changing the badge. |

The new informational checks cover the following services. For the dated
buyback probe, the monitor uses the UTC calendar date as a sample tariff day.
It checks availability only and does not report the current local price.

| Service | Reads | Prerequisite |
| --- | --- | --- |
| Export limit and activation | Site device settings, export summary, activation device list | Account access |
| Tariffs | Billing, current tariff, dated buyback rates | Account access |
| Site | Bootstrap, first page of events and standing alarms, weather | Site ID |
| Grid | Outage state and filtered grid profiles | Profiles require country and state |
| Solar | Array inventory, panel ratings and phase map | Accessible array or gateway data |
| Live power | Livestream authorisation | Gateway serial |
| Virtual power plant | Enrolment lookup, details and events | Valid enrolment and program identifiers for follow-up requests |

A missing charger serial degrades the monitor and skips serial-dependent
requests. Other checks continue. Some optional APIs reject unavailable
features or accounts with 4xx responses. The table distinguishes these from
measured failures, including malformed JSON, error envelopes and unexpected
response types. The monitor checks the top-level JSON type and selected
fields such as power samples, energy arrays and charger lists. It does not
validate every nested field or establish that the values are current.

Availability is the percentage of measured group samples that succeeded.
Skipped or inaccessible probes and rate limits contribute no measurement.
A group with other measured probes uses those results. Historical samples
from before group recording began are excluded. The page shows up to 30
recent service incidents. A gap longer than 90 minutes separates incidents
without assuming recovery. Short outages between runs may go undetected.

## Workflow configuration

Use GitHub Actions secrets with the same names as the environment variables.
The monitor needs `ENPHASE_EMAIL` and `ENPHASE_PASSWORD`. An empty login response requires an authenticated session cookie. An OTP nonce stops the run for MFA. After login the monitor requests
`GET /users/self/token` and reads the updated session cookies. A 401 or 403
stops the run. Other token failures allow cookie-based discovery to continue.
The monitor reuses the panel settings page to obtain the Activation launch URL and token. Only the Activation requests use those credentials.

Existing optional settings are `ENPHASE_SITE_ID`, `ENPHASE_SERIAL` (charger) and `ENPHASE_LOCALE`.
Set `ENPHASE_GATEWAY_SERIAL` for livestream authorisation and both
`ENPHASE_GRID_COUNTRY` and `ENPHASE_GRID_STATE` for the regional grid catalogue.
Missing values leave the corresponding checks skipped.

HTTP 429 starts a per-probe cooldown. The monitor accepts seconds or an HTTP
date in Retry-After and defaults to 30 minutes. The next run loads deadlines
from the previous history.json. Throttling of a direct check can degrade the
badge. If login fails or no site ID can be resolved, the monitor reports Down.
A configured site ID lets other probes run even when search fails. An empty
site list provides no measurement. A failed search still affects the badge.
The workflow allows 15 minutes for sequential network timeouts and publishing.
