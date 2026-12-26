# Architecture

This document is a contributor map for the Energy Manager for Enphase integration. It explains where behavior lives and how the main pieces interact. For domain terms, see the [glossary](glossary.md).

## Runtime Shape

The device dashboard can omit microinverters. The separate inverter refresh
owns their inventory and can remove them when it confirms an empty list.
Charger Authentication tracks failed reads per charger. During a transient
failure its sensor can display the last settings with `readback_stale` for
up to ten minutes from acquisition. The App Authentication switch requires
a known setting from the last five minutes. The integration checks it again
before dispatch and blocks changes until a failed read recovers. Pending app
settings cannot confirm a write or renew a cached reading. A non-null
`reqValue` counts as applied only when it matches `value` and `status` is 1.
Authentication is enabled if any supported method is enabled. It is disabled only when all
supported methods are confirmed off and unknown when evidence is incomplete.

EVSE feature discovery reads the Enphase site country from site settings,
including on standalone chargers. If the country is unavailable, discovery
can proceed without it. A change in country invalidates cached flags and
retry deadlines so the next refresh can discover country-specific controls.

Home Assistant 2026.12.0 and Python 3.14 are the minimum supported versions.
Service routing expands Home Assistant targets and exclusions before resolving
devices, sites, or tariff entities. A site or config-entry ID supplied alongside
exclusions narrows the surviving sites. Device lookups use the entry-scoped
registry API directly. Migrated composite device IDs resolve through their
current split devices.

Entry-specific Repairs carry `config_entry_id`. Diagnostic issue
IDs are entry-scoped. Migrating a legacy diagnostic preserves its dismissal only
when its saved site matches the entry. System-event reconciliation uses
`async_refresh_issues` around the checked alarm set, preserving checkpointed
issues, incomplete snapshots and the missing-alarm grace period. It runs after
a successful fetch. Entry removal cleans up scoped legacy issues and unscoped
diagnostics with matching site context.
Unload preserves battery-profile disagreements
and unconfirmed export requests; fresh agreement, confirmed readback or disabling
the feature clears them. An authoritative empty battery inventory also clears a
battery disagreement. An active Storm Alert clears a visible battery-profile
warning and preserves any existing dismissal. Missing observations after reload
cannot resolve a battery-profile repair, and old recovery-flow identities cannot
authorize writes.
Opening or continuing a retained repair with unavailable observations aborts the
flow without clearing the issue or its ignore state. Completion requires a checked
condition to have cleared the notice.

Site sensors opt into the entity-ID rename hook, including derived classes with
their own add/remove hooks. Freshness, tariff and retry timers, restored power
history and source listeners stay attached to the same object. Callbacks use its
current entity ID. Actual removal still cancels timers and subscriptions. Other
entity families retain Core's compatibility lifecycle where they have not opted
in. See the upstream [Repairs contract](https://contributors.home-assistant.io/blog/2026/10/28/issue-registry-refresh/)
and [entity lifecycle contract](https://contributors.home-assistant.io/blog/2026/10/12/new-entity-lifecycle-hooks/).

Each Home Assistant config entry owns one `EnphaseCoordinator`. The coordinator is the integration boundary for entities: platforms read normalized state from the coordinator and call coordinator/service helpers for writes. Entities should not call the cloud client directly unless a local helper already establishes that pattern.

```mermaid
flowchart TD
    A["Config flow"] --> B["Config entry data/options"]
    B --> C["async_setup_entry"]
    C --> D["EnphaseCoordinator"]
    D --> E["EnphaseEVClient"]
    D --> F["Runtime managers"]
    D --> G["InventoryView"]
    D --> H["Entity platforms"]
    H --> W["Weather child coordinator"]
    W --> E
    E --> I["Enphase cloud endpoints"]
    F --> D
    G --> H
    H --> J["Home Assistant entities"]
    D --> K["Diagnostics and repairs"]
```

## Setup And Authentication

`config_flow.py` handles user login, MFA, site selection, device-category selection, reconfigure, and reauth entry updates. `options_flow.py` owns options forms; `config_flow_support.py` and `config_selection.py` share discovery and selection policy. It stores the tokens and cookies needed for refreshes in the config entry. The password is stored only when the user opts into remembered credentials so the integration can attempt automatic token refresh.

`__init__.py` handles config entry setup and unload. It creates the coordinator
and invokes its public bootstrap API. Coordinator-owned `_async_setup` restores
compact discovery state and starts an independent power-acquisition task before
the authoritative status refresh. Config-entry setup blocks on that refresh before
forwarding platforms, with degraded setup permitted for charger-status HTTP 5xx
failures as described under [charger-status recovery](#charger-status-recovery).
Translation and integration-version priming run concurrently with that work.
After platform forwarding, charger summary and timeseries can run alongside
power acquisition and battery discovery. Current power and site energy run
concurrently within the same startup deadline and publish as their reads finish.
Startup charger Summary, charger timeseries, and battery settings and status can
use the request slot reserved from optional reads. The overall cloud request
limit still applies.
Device inventory reconciles in dependency order. Battery charge, Charger Status,
Electrical Phase, and Storm Guard publish when their respective reads arrive.
Charger settings publish after each feature read for each charger, and heat-pump
state publishes when its warmup changes the integration state.
Startup history follows entity-facing warmup, and poll history runs after the
poll's topology batch publishes. After a degraded cold start, the first
authoritative charger status publishes before optional poll work. Accepted
Summary readings for retained chargers stay available while enrichment resumes.
Battery status and completed discovery can publish during an overlapping poll.
Warmup republishes charger history only when its entity-facing state changes.

Config-entry update handling distinguishes live-applicable options from topology
changes. Polling, timeout, history, voltage, scheduler, pricing, and notification
options are applied to the existing coordinator and published without unloading
entities. Topology changes and manual reload can transfer detached discovery
metadata and charger data after a clean unload of the same site and credentials.
Only the Core task that held the setup lock during unload can consume the
handoff. Setup rechecks the site and credentials after startup imports, then
applies new options and selections to a fresh coordinator and private sessions.
If applying the handoff fails, setup releases that coordinator and runs the
normal first refresh with a fresh runtime. Firmware checks run in the background
when cached entities are forwarded.
Cached charger telemetry, including Last Reported timestamps, keeps the expiry
of its own source. Charger Status can remain available from Summary while core
status attributes expire. Charger timeseries and secondary settings can resume
when a delayed core refresh first confirms chargers. Later reads reacquire
connectivity details and session history. Charger controls wait for live
status for the target charger and any required feature readback. While charger
amp support is unknown, a start request can use the charger's own current limit.
Requests for a specific amperage wait for live amp capability. The first
authoritative core refresh runs in the background after Home Assistant marks the
new entry loaded. Cold setup requires
the first refresh except for isolated charger-status server failures.
Topology comparison tracks discoverable battery identities, roster confirmation,
and inverter inventory readiness. A cached reload can recreate known battery
entities while waiting for live status.
A partial battery status response can publish site-reported charge and add
sensors for batteries it observes. Omitted batteries retain identity metadata.
Storage entities can be pruned after the
included and excluded counts confirm a complete roster, or when inventory,
site settings, or the entry selection rules out the battery device type.
Site-only startup reads lifetime energy in the background when directional power
is enabled. The four directional Battery Power sensors register as soon as IQ
Battery support and the local checkpoint are ready. They can show Unknown while
the first cloud reading is pending.

When the configured charger selection is unchanged, reload handoff preserves the
previous discovered serial list (including an empty list) and drops telemetry for
retired chargers. Historical config-entry serials cannot recreate devices while
fresh inventory is pending; explicit selection changes still apply immediately.
The default-off VPP Events device feature is one of those topology options. Its
reload clears the VPP cache before optional warmup so disabling the feature cannot
publish preserved event state or make requests to the VPP service.
Export Limit controls are a default-off topology option. Toggling them reloads
the entry to start or stop the dedicated PEL runtime and reconcile its entities.
The runtime persists pending intent, never form tokens, and resumes readback
after reload. It polls at the configured fast interval for ten minutes after a
write, then at the standard interval; an unconfirmed-request repair survives
reload and is cleared on matching readback, disabling the feature or entry removal.
Reads use direct settings matched to the active gateway. If the dashboard
inventory returns HTTP 5xx without a retry deadline, Export Limit alone
can use the Activation v4 status GET. It requires a single normal gateway
with a positive numeric ID and matching serial in the gateway list and
provisioning record. Direct settings must match that ID and site. Activation
v5 settings must match that serial. The final check before submission
compares both the ID and serial with the preflight lookup, even if the
provider changes. Denials, throttling, or ambiguous inventory do not
trigger this fallback. When Activation starts a session for Export Limit,
temporary network and server errors keep their retry information and
allow the same bounded stale display as other temporary read failures.

On a settings
404 without a retry deadline, the integration reads Activation v5 site
configuration using a separate OAuth token. It requires one matching
gateway serial across the configuration and current inventory. Only
`pel_settings_config.data` supplies the export target. A zero slew rate
can support display but cannot confirm a positive pending rate. Changes
then require an explicit positive rate or a saved default. With a saved
default, `slew_rate` exposes the effective rate for control clients while
`reported_slew_rate` retains the API zero for active limits. The compact
disabled response contains only `enable: false`, so the reported rate
is null when using the override while disabled. The attributes identify the
saved source and mark the rate unverified. A target-only request using
that default can settle on fresh, matching gateway identity and target
feedback while the default is unchanged. Retries retain that distinction.
Explicit rate changes and requests originating on the legacy path still
require a matching reported rate. Preparation and submission check the
actual editable Enlighten form. Enphase decides permission on submission
when the form and gateway checks pass. A definitive submission denial blocks
further writes with the same credentials across config-entry reloads in the running
Home Assistant instance. A successful form read can clear a form-only denial.
The portal PEL summary runs in the background as a diagnostic. Failed background settings reads use
bounded backoff and honor longer provider Retry-After deadlines. A dispatched
write with a provider retry deadline saves the deadline with the unconfirmed
intent when delivery is uncertain. A rejected initial write saves the deadline after
clearing the intent. Both defer readback until that deadline, including after reload. The
pending observation deadline still updates the repair during backoff. A provider
retry deadline from an explicit check or post-write readback also delays the
next background request. The runtime stores the read deadline even when
no command is pending and the display has expired. It also saves the
deadline with any unresolved request to protect against early retries. A manual
refresh can still confirm the request during a read cooldown.
A throttled first Grid Profile probe can retry after
cooldown.
Export Limit settings and intent changes notify the associated entities.
A transient background failure or deferred readback can retain a verified
reading for up to ten minutes from acquisition. The sensor sets
`readback_stale` and clears `gateway_identity_verified` during that interval.
A separate private, entry-scoped display cache stores the verified settings,
site, verification time and a digest of the active gateway serial. Reloading
restores only the remaining grace period. If the inventory request fails,
direct settings must still match the cached gateway ID and site, or site
configuration must match the cached serial digest. A mismatch clears the
display. The dropdown is unavailable while stale. A retained reading cannot
confirm a request or replace write preflight. Background reads retry after
roughly one, two, four and then five minutes, honoring longer Retry-After
deadlines. IQ Gateway Update Status reports the failed stage and HTTP
status, exception type or identity mismatch reason in
`updates.export_limit.read_error` and the UTC
retry deadline in `next_retry_at` when scheduled. A provider cooldown
restored after a restart reports `retry_after` until a fresh check can run.
Update Status also reports the failing stage and retry time when Enphase
throttles the form request or submission.
Authentication failures and ambiguous gateway identity invalidate the reading.
A background HTTP 404 from the settings service uses the same ten-minute
expiry. A 404 during gateway identification or an explicit refresh clears
the reading immediately. The optional `coordinator.export_limit.read_error`
diagnostic records only the stage and HTTP status. It clears on recovery.
The Export Limit sensor, dropdown and IQ Gateway Update Status publish each
successful readback timestamp, even when the limit stays the same. Recorder
excludes the top-level timestamp on the sensor and dropdown. The status
sensor includes it under `updates.export_limit`.
The Export Limit select shows the requested option during preparation and while
the request is pending. It returns to gateway readback after rejection or when the
request becomes unconfirmed. A durable unresolved request still blocks ordinary writes.

The admin actions `set_export_limit` and `disable_export_limit` accept an optional
`retry_pending_at` matching the sensor’s exact UTC `pending_requested_at`. Under
the entry lock the runtime checks the ten-minute observation window, cooldown,
action and watts. It reads fresh settings and the active gateway. A late match
confirms the original without another submission. Otherwise the gateway and
effective slew must match the pending request. For a target-only request
with a zero site configuration rate, the unchanged saved default can satisfy
this check. Only retries that continue to use the saved default for a target-only
request can confirm without a reported rate.
Normal form and submission checks still apply. The runtime saves `retry_of`
with the new pending timestamp before sending. Each reservation invalidates
the previous timestamp and starts
a new ten-minute wait, including across reloads and restarts. A longer provider
cooldown takes precedence. A failed or rejected retry keeps the request open
because an earlier attempt could still apply. The original repair and its
dismissal survive until confirmation. The sensor's `retry_used` flag indicates
a retry was reserved. Further retries require the latest timestamp.

The Export Limit dropdown captures the current pending timestamp for a direct
Home Assistant user selection (a user ID and no parent context). This also applies
to a direct user call to `select.select_option`. The runtime checks that timestamp
and the dropdown defaults against the pending request under the entry lock before
showing the requested option. A busy entry rejects a pending retry. The same
gateway, cooldown and late-confirmation checks apply as for the admin actions.
Polls, selections without a direct user context and Planner calls without a
timestamp never initiate a retry.

The guided Export Limit menu uses one Enable Export Limit action for both zero
and nonzero limits: 0 W requests no grid export, and a positive value sets the
maximum permitted export power. Both proceed through the same confirmation step.
The menu shows the pending request’s wattage or Disabled while a request remains,
and None when it has been cleared, regardless of the last request status.
All Export Limit writes automatically reconcile an installer form's zero slew-rate
default when every other form setting matches fresh gateway readback and the
requested rate preserves the gateway's positive slew rate. Before submitting,
the shared runtime resolves the current gateway identity, verifies the snapshot
is unchanged, and fetches and validates a fresh form token. This applies when
enabling, changing, or disabling a limit through the selector, guided flow, or
service. The guided flow still requires confirmation of the requested change;
no separate restore checkbox is needed. The displayed requested slew rate is
frozen for that confirmation, even if saved defaults change while the dialog is
open. A changed gateway snapshot resets that rate for the next review. Dynamic
mode, nonpositive gateway rates, nonzero form disagreements, and changed or
ambiguous gateway identity remain
blocked. Actual readback changes request reconfirmation; installer-form conflicts
report that Enphase's form disagrees with the gateway settings.
Options forms that navigate to another input or confirmation step set
`last_step=False` to show Home Assistant’s translated Next button. Forms that
save options or apply gateway changes retain Submit.
The options menu separates device category selection (Devices) from feature
configuration (Features). Features contains Device Features and Advanced Features;
the latter groups installer Grid Profile controls, Export Limit controls, and
Microinverter Power.
Authentication shows Forget Password when credentials or the remember-password
preference are stored. Grid Mode shows the one-time code field once the change
is confirmed. Envoy History Migration shows the archived-entity option once
the user confirms the reassignment.
Export Limit Defaults hides the manual Slew Rate while Restore Slew Rate is
checked. Restoration ignores any manual value, reads fresh gateway
settings, and clears the saved override; saving defaults never writes the gateway.
Installer Grid Profile controls are also a default-off topology option. Disabled
entries skip both the startup Activation probe and steady metadata refreshes;
config-entry migration enables the option only when an existing Current Grid
Profile entity demonstrates prior use.
When enabled, the Grid Profile Control menu remains visible during discovery
failures. The current reference and catalog APIs supply region and discovery data.
During an Activation device-status server failure or an initial Activation
metadata server failure, the Current Grid Profile sensor can display a fresh
classic Settings label matched to its gateway. Activation
device status still supplies profile IDs and confirms pending changes. This
fallback preserves the Activation failure and retry deadline. The entry's
discovery snapshot stores the HTTP status, consecutive failure count and UTC
deadline separately for Activation Grid Profile status, record and catalogue
429 and 5xx responses. A record outage leaves device status available. Startup restores
the remaining wait using the monotonic clock. A 5xx allows a fresh Settings
lookup for display. A 429 skips that lookup too. The next eligible metadata
poll retries Activation, and success clears the saved failure. For a confirmed
change, the existing write endpoint decides access when legacy installer status
is inconclusive. Apply requires a verified active gateway and explicit ensemble
metadata. If the legacy record is unavailable, expired dashboard inventory and
phase-map preferences cannot establish the write target. The newer OAuth status
route lacks a verified per-gateway pending marker.
Grid Profile PUTs never follow redirects or replay. After a successful PUT, the
request stays pending until a fresh Activation device-status record contains the
same gateway serial and exact selected profile ID, with an explicit null
requested profile ID. Ambiguous rows and conflicting inventory cannot settle a
request. A dispatched PUT with a missing or unrecognized response or an HTTP 5xx
stays pending for exact readback. Config-entry reloads carry the pending intent within the running
Home Assistant instance. After fast polling expires, routine refreshes prioritize
device status while the request remains pending. Cancellation after HTTP 403
headers retains the provider retry deadline and clears the rejected intent. A local
cooldown for a failing Activation record leaves a healthy device-status read
available. Both legacy reads wait while a write is in flight and during a
positive provider retry deadline, including during a manual refresh. An
acknowledgement carrying this deadline keeps the change pending and defers the
first readback.
Catalog and reference availability failures and throttling confined to Settings leave
device-status refresh and pending readback available. Legacy reads can use stored
credentials during a Settings outage.
An acknowledged HTTP response can establish pending state even when its JSON
body cannot be read. A recognized login page still requires reauthentication.
Rejected
Settings-page sessions first use shared, bounded authentication recovery.
Exhausted recovery produces `session_expired` and starts Home Assistant reauth
without failing unrelated endpoint families; permission denial does not start reauth.
Expected HTML pages require actual login controls for login-wall detection, rather
than branding or consent scripts shared by valid pages. Installer bootstrap and
array panel-rating reads use the private cookie-header session so shared-session
cookies cannot override the current saved credentials.

`registry_migrations.py` owns versioned migrations and `registry_sync.py` owns
ongoing reconciliation. Startup migrations run once per migration version.
Metadata listeners compare compact charger and cached type-device signatures
independently of topology so firmware and model changes update device records.
Charger entity `device_info` falls back to `IQ EV Charger` when both name and
model are missing. Registry sync uses `Charger {serial}` for unnamed chargers
so multiple devices remain distinguishable.
Managed charger entities and their empty devices can retire as soon as the
charger roster is authoritative after reload. Other families wait for their own
inventory confirmation. A failed charger cleanup retries on a subsequent
coordinator publication with renewed ownership and membership checks.

## Endpoint retry persistence

For each endpoint family with a backoff schedule, the entry discovery snapshot
stores the UTC retry deadline, failure count, support state and HTTP status
(429 or 5xx) or a transport marker for timeouts and client connection errors.
Setup converts unexpired deadlines to monotonic waits and keeps the failure
count so another failure advances the schedule. Manual refresh can bypass
the endpoint wait for ordinary polling. Grid Profile catalogue and write
readback requests retain their separate admission rules, including provider
retry deadlines. A successful read clears the saved retry. Authentication failures,
permission denials and successful response cache lifetimes are excluded.
Older Grid Profile retry snapshots remain readable.

IQ Gateway Connectivity uses the optional `site_today` family for the site-wide
Data Update Pending attribute. Forcing device inventory refreshes the roster
but keeps this separate ten-minute cache. Heat pump daily energy reads can
refresh the flag sooner. During cold discovery, inventory waits for HEMS to
identify a heat pump before requesting the same data. Dashboard diagnostics
can explicitly refresh the flag and transport details. All three paths honor
the shared failure cooldown, including after a reload. Only dashboard reads
replace the gateway transport flags.

## Coordinator And Refresh Flow

The EV charger's persistent Default Charge Level comes from charger configuration
readback. Summary `chargeLevelDetails.defaultChargeLevel` is only a fallback when
that field is absent; its older values and `disabled` label cannot overwrite
configuration readback, including an explicit unset value. Startup summary
enrichment follows the same precedence. While a default-current write awaits
numeric readback, the number retains its last confirmed value and reports the
pending command separately. Non-finite current values are treated as unset and
cannot block a new current write. An acknowledgement alone does not confirm the write.
Failed or cancelled commands accept subsequent unset readback. Fresh startup
summary values can replace older summary fallbacks when config readback is absent.
The Current Amps sensor shows Unknown in Green and Smart modes because Enphase
manages the current. In Manual and Scheduled modes it shows the session setpoint,
which can differ from the persistent default. If the setpoint is missing, the
sensor uses the saved setting or the coordinator’s start-current fallback.
An active safe limit during charging takes precedence in those modes. The
sensor does not measure the current drawn by the vehicle.

For chargers with configuration-confirmed Default Charge Level support and an
explicit false `evse_charge_level_gen1` flag, Manual mode uses the native
persistent current setting. Charging Current retains its entity ID, but mirrors
Default Charge Level and writes the same configuration without restarting the
charging session. An implicit start omits `chargingLevel`; an explicit start
service argument still requests the supplied current. The runtime keeps an
accepted connector and explicit limit together, separate from the transport
cache, and reuses both when automatically resuming the same intent. A
superseded Start invalidates recovery before the next command acquires the
lock, even if that command subsequently fails. A successful Stop, observed disconnect,
charger removal or runtime unload clears it. A new accepted connector-only
Manual start records the absence of an override explicitly. Native automatic
recovery is skipped when the original start intent is unknown, including after
reload, rather than potentially increasing an explicit limit. A disconnect
requires fresh, explicit plug-state evidence after a known connection; missing
telemetry or a synthetic disconnected flag from normalization cannot clear it.
Timestamped plug reports must be newer than both the accepted Start and the
last accepted sample. Chargers without timestamps can still report explicit
disconnects until timestamped evidence is available.
An invalid explicit limit is not silently dropped or increased on resume.
The Current Amps sensor prefers the active session current, then the explicit
session limit, then the confirmed default. Native Manual power estimation uses
the new refresh row and applies the default ceiling only for a known implicit
start. After a reload or external start, a missing session current leaves the
hardware limit as the ceiling. A cumulative energy window retains its highest observed
native current ceiling until the meter baseline advances, so decreasing the
current does not truncate energy measured before the change. Missing
configuration falls back to hardware throughput
limits instead of a stale transport cache. Neither path treats the synthetic
last-set value as the native default. Active safe limits still take
precedence for the Current Amps sensor. Scheduled, Green and Smart modes and chargers without the required
capability evidence keep the existing behavior. If native support was discovered
in this runtime and configuration becomes unavailable, the Manual control must
not silently fall back to a restart. An unknown charge mode also blocks
implicit starts and legacy current writes or queued restarts on known native
chargers. An explicitly true Gen1 flag invalidates cached native detection.
Each Stop request in a legacy current restart rechecks eligibility at dispatch,
including retries after waiting for the charger lock. If eligibility changes,
the entire restart is cancelled. This guard does not apply to an explicit Stop.
Once Stop succeeds, the restart uses the current captured when the adjustment
was queued. Each Start attempt rechecks mode and current limits, including
after the refresh and restart delay. A newly discovered native Manual charger
can resume at the requested current, but cannot substitute its saved default.
The slider rechecks Manual mode and support at dispatch. If a refresh
changes a temporary adjustment into a native or unknown-mode operation,
the adjustment fails and the user can retry. Direct Default Charge Level
writes remain independent of the slider's Manual mode requirement.
Automations that relied on a temporary
start-current override should use the explicit start service argument instead.


`coordinator.py` owns polling cadence, auth refresh coordination, endpoint health, backoff state, runtime managers, and normalized integration state. `refresh_plan.py` defines which endpoint families are refreshed in each phase. `refresh_runner.py` executes those plans and isolates optional endpoint failures so one unhealthy Enphase service does not fail the whole coordinator refresh.

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant Coord as EnphaseCoordinator
    participant Runner as RefreshRunner
    participant Client as EnphaseEVClient
    participant Runtime as Runtime managers

    HA->>Coord: async_refresh
    Coord->>Runner: run refresh plan
    Runner->>Client: fetch endpoint families
    Client-->>Runner: raw payloads or typed errors
    Runner->>Runtime: update family state
    Runtime-->>Coord: normalized snapshots
    Coord-->>HA: coordinator data update
```

The coordinator distinguishes core failures from optional endpoint failures:

- Auth failures can trigger Home Assistant reauth or an auth-block repair issue.
- Rate limits and cloud outages enter bounded backoff and expose diagnostic sensors.
  The main refresh samples a delay up to five minutes for HTTP, network and
  invalid payload failures. At saturation the default range is 270–300 seconds.
  A longer slow polling interval or provider Retry-After takes precedence.
  Charger status 5xx responses retain their separate recovery policy.
  The active backoff guard requests at least one second before a coordinator retry
  to avoid immediate rescheduling from Home Assistant clock rounding. The separate
  expiry timer still clears backoff state and requests recovery at the deadline.
- If charger status has no reusable cache, transport failures before response
  headers use Home Assistant's info-level `UpdateFailedUnreachable`.
  TLS validation failures, local queue timeouts, and failures after headers arrive
  retain their existing error handling.
- Optional endpoint failures mark that family stale, preserve recent useful data where safe, and report repairs when needed.

EVSE schedule reads use a separate in-memory cooldown per charger. After a
failure, automatic reads resume on the first poll after 5, 10, 20, then 30
minutes. A successful read resets the delay. Explicit refreshes and write
verification can bypass the local delay but respect provider Retry-After and
the shared scheduler outage guard. A provider deadline applies to the charger
that received it. A shared outage also pauses other chargers until the shared
guard expires. Active deadlines survive entry reloads.
Schedule sync diagnostics use local `[schedule_charger_N]` aliases and include failure
counts and remaining seconds under `read_cooldowns`. A blocked post-write read waits
for both provider and shared scheduler deadlines. A replacement that requires a
preparation read stops if that read is blocked or fails.

`endpoint_policies.py` defines immutable cache and cooldown policies separately
from the coordinator. Each config entry receives its own policy mapping and
health state. Feature runtimes can use the public `endpoint_family_should_run`,
`note_endpoint_family_success`, and `note_endpoint_family_failure` services;
`CurrentPowerHost` is the narrow typed contract used by the current-power runtime.
Private coordinator entry points with current callers remain available; unused
forwarding methods have been removed.

`cloud_incident.py` tracks each entry independently. Three concurrently failing
service groups trigger an outage. Related endpoints such as battery settings
and battery status count once. Recovery starts when fewer than three groups
are failing and ends on a subsequent poll once all affected groups recover.
The incident clock starts on observation and resets on reload. Individual
endpoint cooldowns still survive reloads.

During an incident the normal follow-up plan admits two repeatedly failing families
per poll, oldest first. Healthy reads and explicit refreshes retain their
normal paths. For new transport failures, HTTP 429 and HTTP 5xx errors the shared
endpoint policy caps the local delay at 15 minutes before applying provider
deadlines. The event read budget is eight seconds per refresh task.

Service Status uses a 30-minute measurement age threshold. The inventory runtime
caches device reports for 10 minutes. The shared inventory topology policy
enforces failure cooldowns and leaves successful read caching to the runtime.
A successful read with an unchanged gateway report still ages from the original
report time. The gateway phase map retains its separate six-hour cache.

Solar checks start
after 30 minutes above the horizon. A working MQTT power feed makes the idle
cloud power fallback irrelevant to that check. Only verified cumulative energy
is retained on expired reports. Inverter power expires at the earlier of the
provider sample and local receipt deadlines. A failed settings read blocks
battery writes that depend on it. Schedule failures independently block
schedule edits. Recovery requires a successful read of the affected data.

`runtime_health.py` defines narrow typed endpoint-health and HEMS authentication
contracts used by battery, inventory, and heat-pump runtimes. The shared adapters
contain legacy private-method fallback; feature code uses public host services.
`battery_grid_helpers.py` owns pure grid-relay payload traversal and normalization,
with compatibility methods retained on the battery runtime.

Clearing the shared HEMS authentication pause also releases inventory and
heat-pump runtime delays inherited from that pause. This applies to the manual
Clear HEMS Auth Backoff action, natural expiry, successful HEMS reads, and
credential replacement. Runtimes retain cached payloads and unrelated endpoint
cooldowns; entities recover only after successful readback. Clearing backoff
does not obtain missing credentials. Use the integration options' Authentication
menu to start reauthentication when the stored credentials are incomplete.

HEMS inventory, heat-pump state and energy split reads prefer the entry's
manager bearer when it has a future expiry. If its expiry is unknown or past, these reads can
use a distinct stored access token with matching account claims and a future
expiry. A manager bearer rejected with HTTP 401 permits one such retry unless
Enphase supplied `Retry-After` or the credentials changed. The retry never
uses the shared cookie jar to select a bearer or initiates a password login.
If the retry also fails with 401, the coordinator counts one failure.
Enlighten event history and absent energy split responses cannot establish
HEMS recovery. The `hems_credential_selection` diagnostic describes the last
selection using source, account match, expiry categories and retry status.

An entry's public `runtime_active` boundary prevents retired coordinators from
publishing updates, refreshing, or retaining new background tasks. Entry unload
waits for platform shutdown and runtime teardown even if its caller is cancelled,
so Home Assistant can finish the config entry state transition. Tariff follow-up
stages check retirement around external awaits. An acknowledged cloud write
keeps its result without starting additional work on the retired entry.
Refresh plans check retirement before invoking each scheduled callback and skip
its late error handling. Device inventory also guards both the gateway phase-map
and the inventory request at the transport and result boundaries. Retired inventory batches discard pending topology notifications
as they unwind.

Authentication refresh uses its own lock and one shared, cancellation-shielded
login task, so a 401 during a poll cannot reacquire the poll lock. JSON and HTML login-wall
responses use the same shared refresh, including reuse of a recent success, and
retry once before surfacing an authentication failure. Both paths preserve
endpoint policies that disable stored-credential refresh. Failed login-wall
refreshes retain the typed login-wall error so BatteryConfig can try alternate
credentials and the refresh runner can apply rejected-login cooldowns. Each retry
builds authentication headers from current credentials. Entry retirement cancels
the shared login and discards its late result before any auth state or Repairs
update. A waiting manual reauthentication call returns failure without setting
a retry cooldown when retirement cancels its login. Startup enrichment
merges its changes into current charger data after awaits, preserving intervening
commands, polls, and removals. Warmup compares each stage result with the last
snapshot delivered to entity listeners before notifying them. Its working charger copies share
nested values and replace fields. Unchanged charger snapshots reuse their
immutable history, even when another field changes. Readiness and entity-visible
freshness transitions still publish when charger values stay the same.

Cloud request metrics are scoped to logical operations. Core refresh, startup
warmup, inverter polling, session-history enrichment and schedule sync use separate scopes, so
the coordinator's rolling performance history reports only work performed for
that refresh. Failed and cancelled refresh attempts are retained in the same
bounded history. Request-layer queue, network, and parsing totals are included
when the HTTP boundary supplies them.

Startup diagnostics expose setup import, platform forwarding, activity setup, and
cached-reload teardown times alongside the core, power, and warmup milestones.
Deferred charger warmup reports its own stage and cloud request timings.
Entity readiness tracks first state writes, usable states, and accepted live
publication for site consumption power, battery charge, and charger status and
power. Diagnostics count representatives that wrote a state during observation
and report milestone counts and elapsed-time ranges by family. The observer is
bounded and removes each state
subscription after that entity's first usable live write. Once warmup finishes
and the watched entities are ready, the observer releases its registry
subscription. Cached values can make an entity usable before the first live
measurement.

### EV charger gateway connectivity diagnostic

`SummaryStore.gateway_connectivity` projects the currently cached summary into an
identifier-free observation via `evse_gateway_connectivity.py`. It never fetches
or falls back to persisted coordinator metadata. Missing/duplicate charger rows,
failed/stale summary responses and conflicting flags cannot report connectivity.
`binary_sensor_gateway.py` exposes a connectivity diagnostic with unknown state
when evidence is unavailable. The sensor uses the existing summary polling and
exposes the cloud receipt, charger report, and connection event as attributes.

## Cloud Client

`api.py` is the stable public compatibility facade for the HTTP boundary. It
retains `EnphaseEVClient` and the existing authentication/error imports used by
the integration. Cohesive implementations live under `api_client/`:

- `transport.py` owns injected-`ClientSession` authentication requests and response handling.
- `auth.py` owns login, MFA, cookie, and XSRF request shaping.
- `site_surface.py` owns site telemetry and VPP behavior.
- `header_surface.py` and `request_surface.py` own per-attempt headers, authenticated retries, timeouts, and response decoding.
- `battery_surface.py` owns BatteryConfig settings and schedules.
- `evse_surface.py` owns charger controls, livestream, and EVSE scheduler requests.
- `dashboard_surface.py` owns dashboard, tariff, inventory, and history requests.
- `activation_surface.py` owns installer grid-profile requests.
- `mqtt.py`, `errors.py`, and `common.py` hold MQTT parsing, sanitized error metadata, and shared guards.

The facade remains intentionally thin for migrated slices. New cloud behavior
should be added to a cohesive internal surface rather than growing `api.py`.
Transport modules accept the injected `ClientSession`; surface functions use the
client facade through typed boundaries and do not create or own sessions. This keeps the boundary suitable for eventual
extraction into an independent async client library without adding a runtime
dependency today.

Several Enphase surfaces behave like browser-backed applications rather than stable public APIs:

- Enlighten pages and XHR endpoints need browser-like headers and cookies.
- BatteryConfig has multiple auth/header/XSRF shapes depending on site, region, and firmware.
- Scheduler and EVSE control endpoints can accept writes before read endpoints reflect the new state.
- Some optional endpoints return HTML, login pages, or non-JSON success responses.

Keep new endpoint handling inside `api_client/` or narrow parser modules so
coordinator and entity code remain normalized. Preserve compatibility exports
from `api.py` when moving existing behavior.

The shared Enlighten read budget includes the session history, Export Limit
settings, and Grid Profile catalog POST requests, and the cross-origin Activation
reference request. Optional enrichment and background Export Limit reads reserve
core read capacity. Endpoint-family cooldowns use `cloud_retry.py` to interpret
numeric and HTTP-date Retry-After headers.

### Weather child coordinator

Weather is the deliberate exception to the one-main-coordinator polling model.
It is optional, discovered independently, and uses a 15-minute cadence that
should not affect core integration availability. The weather platform therefore
owns an `EnphaseWeatherCoordinator` child. The config entry's typed runtime data
tracks both the child and its discovery task, unload explicitly cancels/releases
them, and config-entry diagnostics report discovery and update health. Entities
must not create additional independent coordinators without documenting the
lifecycle and diagnostics ownership here.

Weather discovery and ordinary polling share the same monotonic provider retry
deadline. A stopped child cannot fetch or publish a response completing after
retirement.

## Runtime Managers

Runtime managers keep endpoint-family behavior out of the main coordinator:

- `export_limit_runtime.py` exposes guarded apply for Energy Planner recovery.
  It compares the prepared gateway snapshot under the write lock. Every Export
  Limit write checks that the entry is active after connection acquisition and
  before header serialization. Guarded callers also recheck their authority at
  that boundary. The runtime saves intent before connecting and clears it only
  after storage acknowledges confirmation or rejection.
  The intent store acknowledges atomic writes, including during Core shutdown.
  A failed cleanup keeps the pending record blocked until a later refresh can
  clear it durably. Reload drains active Export Limit transactions before
  another runtime opens the same intent file.
  Overlapping runtimes share a per-entry lock and retry failed rejection cleanup.
  Definitive rejection statuses and login redirects are handled from response
  headers, so a stalled body cannot hide the rejection.
  The feedback sensor and installer snapshot expose the same opaque
  `gateway_identity`. Automatic controllers can pass it as `expected_gateway`
  to the set and disable services. Every read of installer settings checks
  the active gateway inventory, including polls, installer preparation and
  single-row responses. The runtime exposes `verifies_export_limit_gateway`.
  Its sensor reports `gateway_identity_verified` when settings match the
  active gateway. Other responses leave the last successful readback and
  pending intent unchanged. Identity-bound writes recheck active inventory
  after form retrieval and intent persistence. The provider's write targets the
  site, so a gateway replacement after the final client check can still race
  the write.
  Planner's operator Resume can call `async_retire_replaced_intent` on the
  loaded runtime. Under the same lock, Enphase re-reads settings and inventory,
  checks the expected replacement and the original intent's gateway when
  supplied, and clears only an expired intent belonging to a different gateway.
  It publishes the outcome as unconfirmed and issues no write. The identity-bound
  set and disable services report `export_limit_pending`, `export_limit_mismatch`
  and `export_limit_changed` only before sending a write.

- `battery_runtime.py` handles BatteryConfig controls, profile state, schedules, pending writes, and battery diagnostics payloads.
  Each accepted profile or reserve write invalidates profile, settings, and live
  status reads already in flight. Their responses cannot confirm the new request
  or overwrite newer readback, including after pending intent has cleared. Reads
  started after acceptance retain the normal configured/live profile precedence;
  this does not resolve disagreement between Enphase's backend data sources.
  `battery_profile_mismatch.py` retains actual profile/status observations apart
  from locally confirmed intent. Repeated recent disagreement for ten minutes
  creates an entry-scoped Repair. Pending writes, unknown/conflicting modes,
  stale sources, accepted writes and runtime retirement invalidate the recovery
  context. Checks refresh both sources before deciding whether disagreement
  has resolved; explicit retry freezes the displayed profile, reserve and subtype,
  rechecks sources and alerts, and validates the
  context again after permission I/O and acquiring the profile write lock.
  Every storage record must supply a mode for recovery, and retries cannot
  overlap pending Storm Alert commands. Opt-in rejects an in-flight profile write.
  The monitor adds no polling or automatic writes. Guided recovery pauses
  while BatteryConfig reports a system task. Existing issues retain their
  dismissal until fresh evidence resolves the disagreement.
  An active Storm Alert resets the ten-minute observation window and clears a
  visible mismatch Repair because Storm Guard can temporarily override the
  profile. A previously dismissed Repair retains its dismissal.
  A separate, informational Storm Guard Repair uses the existing polls. It
  requires 30 minutes of fresh reads showing a current opted-out advisory
  with no active alerts, a busy Full Backup profile with empty request records,
  and Self-Consumption on all reported batteries. All three reads and each
  battery's last report must be at most ten minutes old. Empty alerts, expired
  advisories, missing timestamps, unavailable sources and queued work break the
  observation window. A reload restarts the dwell. A previously raised warning
  clears after fresh responses agree on the profile and BatteryConfig explicitly
  reports that the system task has ended. Replayed or conflicting telemetry for
  a known battery cannot confirm recovery.
  **Check again** in Repairs reads the profile and live battery status once
  outside their cache TTLs. It shares endpoint ordering with normal polling and
  respects active cooldowns. Authentication recovery stays with normal polling.
  Inconclusive or failed checks keep the warning,
  including when a Battery Settings read is still in flight. The check applies
  a reported idle task state and refreshes the Profile write context together
  after the paired reads agree and the Profile response is still current.
  A System Profile mode change on an MQTT-capable site opens the BatteryConfig
  response stream briefly before submitting the ordinary Profile write. The
  ticket read respects auth and cooldown guards, and a failed subscription
  setup backs off. A matching message from after dispatch can trigger one
  guarded Profile read after the first post-write Profile response still reports
  the previous mode. A matching Profile read confirms the request even if the
  stream is unavailable or cached live status still shows the old mode. Fresh
  live status can still confirm an unambiguous mode when it covers a fleet
  verified by consistent site counts. Device report timestamps identify older
  reports that cannot confirm the request or replace its result.
  System Profile, Battery Reserve and Savings settings use the confirmed
  configured mode while live status repeats the previous mode or is ambiguous.
  A later Profile read can supersede it. AI-managed controls retain their live
  context.
- `evse_runtime.py` handles charger commands, fast polling, streaming, charge-mode cache, auth settings, and EVSE control side effects.
  On supported three-phase chargers, the first normal refresh after five minutes
  requests `phase_switch_config` independently of the hourly default charge level.
  The last applied phase reading remains usable for up to one hour between
  polls or during transport failures. Missing and unsettled responses clear
  the reading immediately and start another five-minute interval. Pending local
  commands bypass the cache for their own key while respecting charger backoff.
  Scheduler preference reads retain each charger's visible Smart/Green choices
  separately from its enabled mode. Charge Mode selects use those choices during
  Manual/Scheduled intervals, preserving the distinct scheduler write values.
  An explicit mode field in status can substitute for a preference read. Schedule
  window status and type alone leave the normal scheduler refresh eligible.
  Missing/malformed solar metadata retains prior choices. A newer explicit
  charger solar preference invalidates contradictory cached visible choices and
  takes precedence over the weaker single-charger battery-profile fallback.
  Synthesized preferences keep their source tags; only genuine charger evidence
  can invalidate advertised choices. Numeric effective solar status does not
  establish whether the scheduler uses Smart or Green. Profile/cache hints seed
  unknown context but cannot replace an already learned charger choice.
  Profile-only seeds retain their weaker provenance so newer profile hints can
  update them. Reused stale status cannot invalidate newer scheduler choices;
  malformed entries in an otherwise valid response retain their prior choices.
  Scheduler choices retain their acquisition time: an older normalized snapshot
  published during command confirmation cannot invalidate a newer response.
  Coordinator equality compares the effective choices with the same authority
  rule used by Charge Mode, so newer evidence can publish a choice change.
  Choice values participate in semantic snapshot equality, so a scheduler-only
  visibility change updates the registered select even if its mode is unchanged.
  If choice metadata is unavailable, the select retains the solar mode observed
  for that charger during its lifetime; a site-wide battery profile alone cannot
  establish another charger's Smart support.
  Charge Mode selections retain the confirmed cache and publish requested intent
  independently. Pending requests bypass lookup caches, including when status
  embeds a mode. Only matching fresh scheduler feedback confirms a change;
  scheduler backoff still applies. Failed or cancelled submissions do not replace
  confirmed device values. Internal Start/Stop mode enforcement uses the same
  guarded confirmation path and cannot overwrite another pending mode request.
  The next write can use a newer explicit preference from charger status
  after a scheduler read. The effective charging mode and schedule activity
  do not replace that preference. Charger preferences use the device's sample
  time when available, so a repeated sample cannot undo a new confirmation.
  Conflicting status without newer evidence is verified through the scheduler
  after its existing lookup cache expires. Automatic resume bypasses the cache
  and requires a fresh Manual Charging readback before dispatch. A newer
  charger-status response invalidates an automatic start that is still pending.
  The System Profile and Charge Mode selects display the requested option while
  their own control updates are pending. Their read-only sensors continue to
  show confirmed values. A failed, cancelled, or unconfirmed update returns
  the select to the confirmed value.
- Writable Enphase switches display their own pending boolean request. Shared
  Storm Guard EV charging and site battery-to-EV settings use site ownership
  across chargers. Legacy Green Charging settings remain per charger. The
  switch display never supplies readback evidence for telemetry or companion
  settings. Failed, cancelled and timed-out requests release the display
  override. Local schedule drafts, Live Power and AI-managed values bypass it.
- `control_updates.py` tracks command progress separately from entity state and
  availability. `control_values.py` defines readback contracts. Runtime command
  decorators cover entity actions and services at the same boundary; related
  battery profile, settings, storm, and schedule payloads share conflict groups.
  Inherited command context is restricted to the executing task so concurrent
  calls cannot bypass these guards. Runtime retirement clears progress and its
  timers before awaited cleanup; inactive-runtime calls preserve the underlying
  command's lifecycle behavior without starting new tracking.
  Fresh reads capture request identities before
  I/O so an older read cannot confirm a newer request. Charging acknowledgements
  invalidate earlier reads, including reads collected while a command waits for
  its lock. Accepted battery settings writes also invalidate earlier observations
  so an old schedule acknowledgement cannot confirm a new family toggle.
  Battery feedback includes only fields returned by that endpoint;
  telemetry cannot confirm reserve/subtype values and settings cannot confirm
  schedule limits. Schedule CRUD confirmation requires explicit family inventory
  and gateway acknowledgement; enable intent uses fresh family settings because
  entry enable flags can differ from the active family control. Grid eligibility
  checks do not confirm relay state. Batch schedule deletion services guard the
  complete delete-and-commit operation and require acknowledgement from every
  affected family. Schedule update services also track the family settings
  commit, so commit failures report Failed and release the conflict guard while
  edits to inactive entries preserve the selected family's settings.
  Companion values remain protected after the
  primary control confirms, until their own fresh fields arrive.
  Explicit empty schedule inventories can acknowledge disabled families. Grid
  Profile confirmation requires a profile ID returned for the requested gateway;
  missing fields and other gateways cannot confirm cached profile state.
  Schedule comparison normalizes equivalent time, weekday, ID, and scalar
  representations without inventing missing readback fields. Follow-up profile
  edits use the confirmed profile and companion values shown by the controls.
  Battery reserve writes equal to the confirmed displayed value are no-ops.
  On configured AI Optimisation, an explicit boolean reserve capability can
  permit reserve edits while Profile reports that restricted discharge is locked.
  That exception requires recent Site Settings, Profile, Settings, and explicit
  idle-task evidence. It sends only the reserve on the existing Battery Settings
  endpoint. Dispatch checks the configured mode, subtype, lock, task state,
  access, and bounds again after authentication, including compatibility attempts.
  Confirmation of the locked AI Optimisation edit requires the same Profile
  response to identify the configured profile and subtype and report the
  requested reserve.
  The polling path requires the requested reserve in a Profile response started
  after the write. The profile and subtype sent in the accepted request
  take precedence over the configuration observed at dispatch. If a Savings
  subtype is unknown, a matching Profile response must supply it. Eligible
  Settings subtype feedback can retire an expired Profile subtype observation.
  Confirmation uses the current Profile limits, then known valid limits from
  the same Profile, then eligible Settings limits for that profile or the site.
  Settings supplies the limits for new writes. The locked AI Optimisation
  exception also applies the configured Profile limits when available.
  Missing, invalid, or unrelated values keep the last numeric reading visible
  and leave the ten-minute Repair eligible to open.
  For an MQTT-capable site with an unlocked reserve, the runtime opens Enphase's
  BatteryConfig response stream and submits a lean Profile PUT. A response must
  match the subscription topic, configured profile, requested reserve, and write
  time. A success response resolves the request status while the displayed
  reserve continues to follow polling. A matching MQTT failure opens the recovery
  Repair immediately and keeps the request available for an explicit check or cancel.
  The Repair remains until an exact Profile read confirms the reserve or the
  request is canceled. The reserve number reports “Enphase reported success”
  after a matching acknowledgement. A submitted write releases the battery
  write locks while awaiting feedback. The existing readback lifecycle takes
  over if the stream drops or the shorter of its advertised duration and the
  local ten-minute recovery window expires. A fresh, matching Profile read
  already received during that interval can complete the fallback before a
  Repair opens. Losing the HTTP response does not trigger a second PUT.
  Locked AI Optimisation reserve edits and sites without MQTT keep using the
  guarded Battery Settings write and its existing readback lifecycle.
  Repeating a different pending reserve target reaches the runtime conflict
  guard; after the tracker timeout, retries retain normal write safeguards.
  The reserve number identifies its source as `battery_config` and exposes
  `pending`, `backend_pending`, `requested_reserve_percentage`, and
  `control_update_status`. The owning profile transaction also supplies status
  when it holds the reserve as a related control. Backend pending state remains
  visible when there is no local transaction, including after a fresh setup.
  Local confirmation preserves the last backend pending flag until a later read
  replaces it; matching configured readback does not erase cloud pending state.
  These values describe cloud configuration and command progress; neither a
  successful fetch nor an idle tracker verifies the gateway's enforced reserve.
  Charger configuration must return the requested setting's value; malformed
  payloads and unrelated keys cannot confirm a cached setting. Alert opt-out
  confirmation requires explicit fresh alert state. Opt-in additionally confirms
  the targeted advisory IDs, skipping expired or unknown-expiry advisories, and
  shares a conflict group with opt-out. Each advisory's expiry is checked again
  before submission; advisories that expire during the batch are removed from
  its confirmation targets.
  Endpoint success counters and EVSE cache generations
  distinguish successful reads from cached responses,
  failures, and write echoes. Diagnostic Update Status sensors report Pending,
  Unconfirmed, Failed, or Idle
  per owning device, with requested and confirmed values in their `updates`
  attributes. Pending includes submission and its fast confirmation window.
  For commands tracked by `ControlUpdates`, a failure expires ten minutes
  after the command fails. The request returns to Idle and retains its
  requested and confirmed values. Expiry never retries or confirms a command.
  Gateway Update Status also stops showing Export Limit rejections after
  ten minutes. The provider result and retry deadline remain unchanged.
  Other requests, including unconfirmed changes, keep their own status.
  An unconfirmed Grid Profile update still needs exact readback before another
  write. Gateway controls include System Profile, Storm Guard, tariffs,
  Grid Mode, installer Grid Profile, and Export Limit; battery
  reserve/settings/schedules belong to the battery system. The inventory model
  groups system controllers with gateways, so they share that device’s sensor.
  Each charger reports its own controls and two shared settings where supported,
  Storm Guard EV charging and the site battery-to-EV preference. Setup removes the
  retired central Control Update Status entity and prunes charger diagnostics
  with the other charger entities. Charger diagnostics retain local progress
  through telemetry refresh failures after a successful read. Tariff progress
  follows the tariff number entities onto the cloud device while selected
  gateway metadata is absent; discovery moves it back to the gateway and removes
  the cloud-only diagnostic.
  For controls that use the generic timeout, extra polling ends after ten minutes
  and a new explicit request can retire older unresolved progress in its conflict
  group. Export Limit contributes its durable pending and repair status. Installer
  Grid Profile retains its accepted intent and blocks another apply until matching
  cloud readback. Writes are never replayed automatically. Local draft entities
  retain immediate draft state.
  Start, Stop, and automatic resume share a per-charger command lock. Explicit
  intent is recorded before waiting, so a newer Stop follows an already-issued
  Start and obsolete retries or state updates cannot override it. A newer command
  cancels any queued amp-change restart; the restart verifies ownership before
  its delayed Start and bypasses stale charging telemetry after its own Stop.
- `cloud_metadata.py` reads optional bootstrap and site-summary metadata during warmup and normal follow-up refreshes. It retains only timezone, site country/currency, and complete boolean access flags in `InventoryState`, so metadata changes participate in snapshot equality. Reads cannot trigger reauthentication, retry after 15 minutes on incomplete responses, and refresh after six hours on success. Account identities are compared only to determine ownership and are not retained.
- Scheduled MQTT relay samples can satisfy routine Grid Mode reads. After a
  dedicated read fails, the coordinator retries it when the endpoint cooldown
  expires. Only a successful dedicated read clears that failure.
- `inventory_runtime.py` handles topology, type buckets, HEMS inventory, and system-dashboard payloads.
  Routine site-only and charger polls launch one entry-owned inverter task
  because a catalogue refresh can discover diagnostics during the poll. It keeps
  power and diagnostics under the same lock and rate limit. Intervening polls
  coalesce into a new read only if it is still due after the batch. Listeners receive
  the completed snapshot with the latest charger data. Discovery and forced
  refreshes still wait for the inverter update. For routine polls, `inverters_s`
  measures task scheduling only. The background task logs its own elapsed time.
  Its inverter refresh uses `array_capacity.py` for optional six-hour nameplate
  metadata reads. Only normalized per-array capacities enter `InventoryState`;
  Settings HTML and credentials are never retained by this helper.
- `heatpump_runtime.py` handles HEMS heat-pump runtime state, daily consumption, and diagnostics snapshots.
- `current_power_runtime.py`, `evse_feature_flags_runtime.py`, and `auth_refresh_runtime.py` handle smaller endpoint families.
- `system_events.py` independently manages active System Dashboard events and the
  bounded, on-demand homeowner event-history cache used by the Cloud calendar.
- `vpp_runtime.py` owns the opt-in VPP/ELRP enrollment state, singular enrolled
  program lookup, normalized event cache, one-hour stale-data policy, and
  identifier-free diagnostics. Enrollment is refreshed every six hours and may
  reuse a confirmed program for seven days; event data is refreshed every five
  minutes. Its immutable snapshot participates in aggregate snapshot equality so
  VPP-only changes notify entity listeners.
  VPP enrollment and event authorization failures, including repeated HTTP 401s,
  never trigger stored-credential login and enter only that endpoint family's
  cooldown. They preserve bounded cached data and do not independently trigger
  config-entry reauthentication; core authentication failures still can.
  VPP alone prefers a live Enlighten manager token when its decoded account
  identity matches the consistent stored credential context. The shared HA jar
  is never treated as account-specific: mismatched, unknown or conflicting
  identities cannot authorize adoption of a jar token. Known-expired JWTs are
  skipped before the stored-manager/access fallback; opaque or unknown-expiry
  stored tokens remain compatible. Requests still use raw Authorization without
  cookies or a Bearer prefix. VPP selection is independent of scheduler, control
  and HEMS reads and neither updates persisted credentials nor logs tokens.
  After an explicit credential change, a different manager token already present
  in the jar cannot override the updated credentials. A later eligible jar token
  can be adopted without another credential update or changing the shared jar.
  `vpp_session.py` additionally permits one session-only `/users/self/token`
  request when an enabled poll is eligible and no usable VPP token remains.
  It seeds a private jar solely from the entry cookie snapshot, never the shared
  HA jar, and follows no redirects. All available stored account claims must
  agree; a returned token must match that account and have a future JWT expiry.
  Decoded identity is only a consistency guard, not signature verification.
  Missing or ambiguous identity/session state fails closed. Token and post-mint
  cookies are persisted together through the internal entry-update path without
  clearing core/HEMS auth blocks. Credential replacement during I/O discards the
  returned credentials. An entry-owned lock and persisted fifteen-minute cooldown
  bound attempts across concurrent polls and reloads; longer Retry-After values apply.
  Retry-After is persisted when headers arrive, including on redirects and auth
  failures, and survives credential replacement or a failed/cancelled body read.
  This extends only the current entry's cooldown without restoring stale auth
  state, shortening a newer deadline, or updating a removed/replaced entry.
  Retired runtimes cannot start renewal or adopt late credentials/suspension
  state, even before an in-flight refresh finishes cancelling. A received
  Retry-After can still extend the registered entry's cooldown across reloads;
  checking HA's current entry registry prevents late writes after removal.
  Invalid sessions, login walls and identity rejection suspend renewal until
  explicit credential replacement. Failed renewal skips unauthenticated Grid
  Services calls. No password login, MFA, or 401-driven renewal is introduced.
  This targets the expired-credential stuck state and cannot resolve every VPP
  authorization failure. On a Grid Services HTTP 401, each read can additionally
  retry once using a distinct existing token with a future JWT expiry and an
  unambiguous account identity matching the rejected token and all stored tokens.
  Opaque/unknown-expiry alternatives, conflicting identity claims and retained
  shared-jar tokens cannot authorize this retry. A Retry-After header suppresses
  the retry, even if malformed; a valid delay survives optional-family conversion.
  The retry does not mint tokens, log in, modify credentials or change global
  authentication policy. Non-401 failures and a second rejection are not retried.
  Sanitized HTTP failures retain their status and Retry-After delay. Program
  changes invalidate event data from the previous program while respecting active
  event-family cooldowns. Nonempty event lists with no valid rows are failures;
  valid empty lists clear the event cache.
  `vpp_entity.py` schedules event boundaries and cache expiry for the calendar and
  next-event sensors independently of polling. Timers recheck freshness after
  unchanged successful responses and are cancelled when entities are removed.

These managers should own cache lifetimes, stale data decisions, and endpoint-specific parsing for their family. The coordinator should expose their normalized state through properties and helper methods.

New manager state is published through immutable snapshots rather than projected
private coordinator fields. The aggregate integration snapshot determines update
equality while preserving the historical dictionary-shaped `coordinator.data`
interface. Charger acquisition timestamps do not define equality. Auth, EVSE
controls, endpoint health, battery, heat-pump, inventory, site energy, tariffs,
and system events do participate,
so device-family-only changes still publish. `feature_snapshot.py` freezes these
legacy family states, detaches nested dataclass content, compares values, and reuses unchanged immutable
mappings. Cache deadlines and diagnostic-only payloads are excluded; schedule
inventory remains included because editor entities read it.

Stored-credential login counters publish auth snapshots and notify entities without
marking cloud telemetry successful or resetting the coordinator's polling schedule.

Summary availability, stale-cache use, cache presence and each charger's parsed
gateway-connectivity observation also participate in publication equality. This
publishes source failures, ambiguous duplicate rows and recoveries even when
normalized charger values are identical. A new summary receipt also publishes
its timestamp. Cache hits preserve that timestamp, and retry counts and error
text are excluded from equality.

Auth and EVSE state live with their runtimes. Battery, heat-pump, and inventory
runtimes receive their state explicitly; compatibility coordinator projections
remain for existing consumers. Migrate those consumers incrementally instead of
introducing additional dynamic fields. See [ADR 0001](adr/0001-runtime-state-ownership.md) for dependency,
ownership, and incremental migration rules.

## Inventory And Entity Gating

`inventory_runtime.py` builds type buckets from cloud inventory. `inventory_view.py` is the read-facing layer used by entity platforms to decide whether a type should exist or be available. `device_types.py` normalizes Enphase product labels into canonical type keys.

Entity platforms under `sensor.py`, `binary_sensor.py`, `button.py`, `number.py`, `select.py`, `switch.py`, `time.py`, `calendar.py`, and `update.py` create Home Assistant entities from coordinator state. `sensor.py` remains the sensor platform and discovery entry point; cohesive battery and heat-pump entity models live in `sensor_battery.py` and `sensor_heatpump.py`, with gateway, inverter, site-energy, and tariff models in `sensor_gateway.py`, `sensor_inverter.py`, `sensor_site_energy.py`, and `sensor_tariff.py`. Shared presentation and normalization boundaries live in `sensor_base.py`, `sensor_common.py`, and `sensor_snapshot_helpers.py`. New device families should follow that split instead of adding payload interpretation to the platform entry point. Platform setup usually follows this pattern:

1. Add site-level entities that are supported by selected inventory types and permissions.
2. Add charger or device entities for discovered serials/type members.
3. Wait for authoritative inventory for that device family before pruning managed entity registry entries.
4. Use optimistic coordinator caches only when Enphase writes are known to settle asynchronously.

IQ Energy Router pruning requires an explicit gateway roster from HEMS or the legacy
Dashboard inventory. Authentication backoff and incomplete router records preserve
existing registry entries.

Per-charger Storm Guard switches track discovery independently from charging
switches, so delayed battery capabilities or write access can create them on a
later coordinator update. Existing registry entries are retained while write access
is unknown; availability still requires confirmed access.

Instantaneous site telemetry has bounded freshness: after a core outage, the
last successful sample has a 30-minute grace period. Battery and heat-pump
measurements with an established family success expire after 30 minutes without
that family succeeding, even when core polling still works. Entity-owned timers
publish expiry without waiting for another coordinator callback and are cancelled
on recovery/removal. Current-power and VPP managers retain their separate
source-specific policies. Cumulative energy totals remain available as historical
measurements. Daily heat-pump totals expose a source-day `last_reset` so recorder
handles midnight and within-day corrections correctly.

Site lifetime energy sensors preserve their last accepted total as the restore
baseline. The manager guards decreases during polling; the entity also holds
lower cloud corrections against that baseline after a restart. Solar
production, consumption, import, export, charge and discharge can continue
below that baseline when additive daily channels cover the report date in Home
Assistant local time. The sensor saves a raw reset reference, the current
day's credited energy and the published total in Wh. The normal lifetime guard
still accepts higher totals. If the daily report is missing, pending or
repeated, the sensor reserves any increase already published against the next
comparable reading. On an advancing report it takes the larger of the guarded
total and the previous published total plus plausible new daily energy.

Only increases present in both the lifetime and daily counters qualify for the
adjustment. A daily increase in the same report as a lifetime decrease could
be a transfer between days. That report establishes a new comparison point.
The adjustment never backfills that ambiguous interval. At midnight it
considers the previous day's final reading before crediting the new day. A
shortfall against yesterday's observed peak could have moved into today, so it
reserves that shortfall for one day. The shortfall estimate expires at the
next midnight. Same-day readings consume a reservation only as the daily
counter catches up. When a reservation crosses midnight, the remaining amount
is reserved against today. Revisions to yesterday cannot consume it. When
yesterday is missing, the sensor keeps its previous peak until a comparable
reading arrives. After a gap of multiple days it seeds a new comparison.
Suspected resets cannot replace the saved baseline.

The adjustment stays on the entity so power calculations retain their original
inputs. Once daily accounting is active, the entity processes reports after
restore and on coordinator updates. Reading the value leaves credit unchanged. A change of source fields or start date seeds a new comparison.
For a restored total without a daily checkpoint, the sensor checks Recorder
once on its executor. The query starts five minutes before local midnight,
includes the starting state and attribute-only changes, and continues through
restore. The closing state and all later records must match the restored kWh
total and reset marker. Only the first complete report for that local day
can use this evidence, and only while the published total still matches.
It seeds today's counter without reserving the historical deficit. Otherwise
the sensor reserves the deficit against the first day's energy. Existing
checkpoints, including midnight redistribution and pending credit, take
precedence. No Recorder data is rewritten.

Diagnostics combine the current unguarded source total with the entity's
saved credit on demand. The manager keeps both the source reference and the
reader outside publication snapshots. Missing or rejected daily samples
leave the remaining credit unknown, even when a source gap is available.

Missing or nonfinite flow data retains the latest accepted finite value, and
nonfinite restore data cannot establish a baseline. A new confirmed reset
marker or a drop satisfying the manager's lifetime-reset thresholds starts a
new baseline, including resets while Home Assistant was offline. Reset
detection during polling uses the manager's last accepted total. After restart
the entity compares against the last raw daily report. When a higher lifetime
total was accepted without a comparable daily report, it reconstructs that
reference from the rounded display value plus the export migration offset.
These references can differ after a sequence of large corrections. Neither
uses the daily adjustment as a reset reference. Reset handling is independent
of migration-offset clearing and entity attribute reads. Invalid flow metadata
cannot clear migration offsets and lose that baseline across another restart.
Repeated equal totals remain valid `total_increasing` states.

Directional battery energy uses the four reported lifetime Wh arrays as one
set. Positive directional readings require corroborating charge or discharge
in the same bucket. The integration saves the covered range, closed-bucket
sums, raw totals, and any held published totals before publishing the group.
Advancing, consistent Enphase reports can revise previously counted energy.
Each direction holds its published total until the corrected raw totals catch
up. Recorder counts energy above the last published charge or discharge pair
total, using Enphase's directional sums at whole-Wh precision. Reattributing
energy within a pair adds no new energy. When a closed day is missing or fails reconciliation, energy switches
to daily tracking. It adds today's verified counters to the saved closed
baseline, or starts with today on first use. At rollover it uses the final
reading for the previous day when available and otherwise carries forward
the last accepted totals. The checkpoint retains this mode across restarts
so historical repairs cannot create a spike. Incomplete current readings
do not advance any of the four totals. The entities hold the last verified kWh
values with `using_stale` and retain `last_verified_utc` when known. On startup
the validated site checkpoint can supply totals even if Home Assistant has
no restored value. A first-use marker distinguishes new sensors waiting in
Unknown from existing sensors with a missing baseline. The first verified
report replaces this marker before publishing totals.
After an upgrade from a checkpoint that lacks bucket coverage, a report that
omits old days and changes their recorded totals requires a complete report
before the integration can verify the change.
The site-scoped baseline survives removal and re-addition because Recorder
also retains its statistics.
The Device Features option controls whether the platform adds the sensors.
Home Assistant retains the registry entries and their original enablement settings.

Directional battery power shares the lifetime read and validates it against an
in-memory source history. The calculator checks all four source-precision
partial-day counters against the direct charge and discharge deltas for the
same report window. When one direction decreases and its partner rises,
the calculator removes the transfer if the pair's net change matches the
direct meter delta to floating-point precision. Neither direct meter may
decrease and at least one must advance. The rolling average accumulates
verified increments so a transfer cannot inflate a later estimate.
Other revisions restart the window. During a plausible correction the
group keeps its last verified readings until their original expiry.
The power baseline is independent of the saved cumulative energy baseline.
Missing, stale, or inconsistent current-day counters break the group's
calculation history. Unreported days before battery activity
are allowed when no prior checkpoint requires them. Power can still use verified current-day counters when
the daily arrays remain aligned. The validator retains the closed days,
including gaps, when comparing revisions. It excludes partial lifetime
sums from power plausibility checks after a daily reconciliation failure.
Corrections to closed history need confirmation at an advancing report
timestamp before power can seed again. Same-clock revisions break the window.
Each charge and discharge pair tracks its last independently reconciled,
plausible report and its timestamp. If a direction and its direct aggregate
fall below that report, the group waits for a reconciled recovery to its
pre-drop levels before reseeding. An implausible advance or an unmatched
increase keeps the original time allowance while the pair waits for a
reconciled, plausible report. This check uses the same five-minute minimum
window as the estimator. A fresh report with unusable counters can preserve
that time allowance through a reload without contributing any raw counters
or watts.
Site-local day rollover seeds a new power baseline even if the closing bucket
was revised. The group's qualification and both power readings participate in
coordinator snapshot equality. Each entity uses the group's source timestamp
for freshness. Reloads use saved raw counters and a checksum of closed history
to detect a dropout or revision. The group publishes after storage acknowledges
the raw counter checkpoint and the refresh is still current. The integration
saves the display readings after publication so an interrupted refresh cannot
replace them. The opt-in directional power
setting registers the sensors on the known IQ Battery device. Startup can
discover the IQ Battery and load the sensor platform while the background power
task reads lifetime energy. The group shows
its last fresh interval or rolling average from the checkpoint, with
`using_cached: true`, until a new
[verified short-window reading](api/directional_battery_power.md) is ready.
The original source timestamp still bounds expiry. A matching trusted raw
checkpoint can seed the next window. With no eligible reading, the group shows
**Unknown** while waiting for its first verified reading. A raw checkpoint read
or save failure makes the group unavailable. A display write failure leaves the
last saved group available for restart. The integration saves an initial
waiting checkpoint before registering the sensors.
This allows recovery after a restart or entity removal before the cloud supplies
a baseline. If storage is temporarily unavailable, new entities appear when the
integration can acknowledge the initial checkpoint. Later checkpoints protect
the verified source history.

Current Grid Power and Current Battery Power reseed their cumulative-energy
baselines when missing source channels return, including during reload or reauth.
Synthetic zero placeholders never authorize a delta from zero to a lifetime total.

Current Grid Power and Current Battery Power expire when their contributing
source samples reach a 30-minute freshness window, even if core polling remains
healthy. Battery and heat-pump family recovery is published when freshness is
restored, including when the measurement itself has not changed. This restores
availability and expiry timers without publishing every identical successful poll.

The Polling option `use_15_minute_power_average` defaults to false. Disabled
entries retain the existing Production/Grid/Battery delta and Consumption Power
calculations. When enabled, `power_average.EnergyPowerAverage` retains bounded,
accepted cumulative-energy observations for a rolling 900-second average. It
interpolates only the left edge between already observed cursors, weights actual
elapsed time, and uses the shorter available window during startup. Repeated
source clocks do not add observations; corrections are included at the next
advancing clock. Gaps over 30 minutes, changed clock provenance, resets, missing
channels and rejected/reseeded calculations clear averaging continuity. Newly
discovered contributing flows also reseed the smoothed baseline, so their entire
lifetime totals cannot be mistaken for an increment in an existing window.
Accepted reset/source-reseed observations and confirmed extreme readings seed
the next window; rejected observations do not. Reseed and confirmed-extreme
checkpoints with fully identified live flows omit the predecessor that cannot
be restored as watts, so restore validation retains the accepted baseline for
the next interval. Synthetic or unidentified flows still undergo the original
conservative restore validation. A validated saved rolling point also establishes
the live counter baseline, so the first report after restart passes the normal
per-flow reset and outlier checks before averaging. The domain helper owns
continuity and signed energy accumulation. Enabled entities advance it during
coordinator/source updates and startup, while properties only present their
stored result. This is a delayed estimate, not instantaneous telemetry or a
completed-bucket guarantee.

Enabled Consumption Power balances published Production, Grid and Battery Power
only when their calculation end times and actual window lengths match. Otherwise
it retains the last valid balance with its original expiry or uses its separately
averaged consumption-energy fallback. The expiry timer selects a still-fresh
fallback when the retained balance expires, even when a subsequent rejected
sample left the accepted fallback cached. A reseed preserves the accepted
fallback's calculation method while those watts remain eligible. An advancing
rejected interval cannot validate fallback watts loaded privately at restart.
Independently accepted
restore history remains eligible until its original deadline. Calculation and
freshness clocks remain separate. The four directional battery power estimates
also use this option. Changing the option reloads the integration.
Aggregate site power tags its private restore data with the averaging mode.
When the mode matches, restore retains the bounded averaging buffer and its
original expiry. Directional estimates build a fresh averaging window on
reload.
For aggregate site power, averaging validates its final watts independently of
the consecutive interval calculation, including consumption-energy fallback.
An extreme average requires a comparable, independently measured increment
in the next interval.
That interval starts a new rolling window, so a single suspect increment cannot
confirm itself or affect later averages. Duplicate reports preserve quarantine
and the last accepted average and its freshness. Restored buffers reject invalid clock types, overflowing numbers, and unsafe averages.
Saving the default-off value on older entries does not trigger a reload.
Untagged legacy power restore data belongs to the original calculation mode:
it remains usable with smoothing disabled and is discarded when smoothing is
enabled, including the Consumption Power restore history.

Production Power uses the same lifetime-energy delta calculation as Grid Power
and Battery Power. Its `solar_production` flow is the guarded sum of the
`production` Wh buckets from `/pv/systems/<site_id>/lifetime_energy`, already used
by Site Solar Production. It reports average watts over the source-report window,
respecting any reported minimum interval; it is not instantaneous local-gateway
telemetry. The first valid energy observation seeds a baseline, and the next
source timestamp permits a power calculation. Same-timestamp energy corrections
are included in the next calculation rather than divided by a zero time window.
Lifetime-energy responses with regressed or excessively future-dated source
timestamps are recorded in fetch diagnostics. Their counters and reset markers
cannot replace the published flows or change the guard used by later reports.
An uninitialized placeholder is not an energy baseline: the first valid source
report may seed from an earlier clock than that placeholder's receipt or metadata.
If a newer accepted reading survives without its calculation baseline, older
live reports cannot replace it or seed a calculation behind its source timestamp.
Resets, missing channels, source changes, outliers, freshness and bounded restart
history follow the shared Grid/Battery implementation. All three use a 30-minute
source freshness limit; unchanged source timestamps, including overnight zeros,
do not extend it. This differs from the former latest-power idle exception.

In both polling modes, flat grid counters indicate pending import when
simultaneous consumption or battery charging exceeds solar generation and
battery discharge beyond meter rounding. Grid Power then shows Unknown with
`method: import_pending`. Consumption Power also suppresses zero estimates
during this wait. The next verified import increment spans the observed delay.
Consumption Power uses the resulting grid average in its power balance.
Sites with batteries need both battery counters.
Sites with a known generator keep the ordinary window because generator
output to local loads is missing from this balance.
Consecutive reports can span more than 30 minutes, but a gap of 30 minutes
between reports, a change in export or a meter reset breaks continuity.
The demand counters and their source identifiers are saved with the grid
baseline across restarts. Missing, stale, reset or replaced demand meters
cancel the extended window even on the report where import resumes.
If local generation or discharge also arrives late, this estimate can
understate a new load because the readings cannot identify which meter lagged.
For the optional 15-minute average, the integration distributes the confirmed
increment uniformly across the delay, subject to the meter’s minimum interval,
before calculating the rolling window.
Each subsequent window includes only its share of that increment, even if
the delay began more than 15 minutes ago. Published history stays unchanged.

Cloud energy corrections and batched delivery can be misaligned with the report
clock, producing short-window spikes or under-reading even when daily energy
totals agree. Sharing the calculation does not establish instantaneous accuracy.

The Production Power entity retains its identity, translation and cloud device.
Upgrade restoration discards old `get_latest_power` measurements instead of
presenting them as energy-derived averages. Accepted energy-derived history
retains its original expiry across restarts while new inputs warm up. Consumption
Power's existing balance uses the published derived production estimate.

The `current_power_runtime` still acquires `get_latest_power` for normalized
endpoint diagnostics; it is not a Production Power fallback. Its raw sample
validation and receipt metadata are independent of the derived sensor. Samples
more than 60 seconds ahead of receipt are rejected before extreme-power
confirmation; failed, malformed or rejected acquisitions cannot renew diagnostic
receipt time. Diagnostics and sanitized measurement logs expose `future_timestamp`.
Successful diagnostic reads are cached for five minutes. Overlapping reads
share an acquisition. Shutdown blocks queued requests and discards late
responses and errors before they can update samples or endpoint health.
With **Enable MQTT Readings** on, a usable MQTT frame defers this separate
diagnostic request until the integration returns to cloud readings. Diagnostic
samples keep their endpoint cache and health checks and stay outside coordinator
snapshot equality.

The site-only MQTT reader shares a bounded connection across scheduled ticks
when the authorizer lifetime covers another interval. It consumes packets
between ticks without decoding meter data or advancing sensor freshness.
The next pending sample accepts one complete frame. Site discovery determines
the required meter groups. Production is mandatory, battery sites require all
groups, and absent channels on battery-free sites remain unset. The optional
gateway mode and generator relay use the same frame lifetime and never feed
control confirmation.

Scheduled MQTT reads honor Retry-After and use a two-minute cooldown on a
headerless HTTP 429. A rate-limited broker handshake ends that acquisition
without a second socket. Already published readings retain their normal expiry.
Charger activation and meter requests have an independent cooldown so site
samples can continue. After two combined attempts produce no reading while the
site-only fallback succeeds, scheduled samples use the site-only route for
five minutes. The next combined attempt can resume charger readings, and a
change in gateway or active charger set clears the failure evidence.
Each scheduled sample decodes one valid reading per topic while waiting for
the remaining topics. Live Power continues decoding subsequent readings.

The per-inverter Lifetime Energy and Power feature switches independently gate
entity creation. Switching a feature off removes its registered entities, including
previously disabled entries, without waiting for cloud inventory. Switching it on
allows discovery again. Total capacity and connectivity sensors are unaffected.

`sensor_inverter_array.py` discovers per-array production sensors from authoritative
inverter inventory on coordinator updates, including array-name changes with
unchanged serials. The inventory runtime reuses one array membership index across
discovery and entity reads and rebuilds it when array assignments change.
Trimmed array names determine collision-resistant site-scoped
entity identities; unnamed members are excluded. Array energy is independent of
individual energy sensor enablement. Array power is also created independently
of the individual microinverter power option and remains registered when that
option is disabled. Removed or renamed arrays remain unavailable
instead of losing their registry history. A total requires valid values from every
member; an entity-owned timer expires power at the oldest member's telemetry
deadline, bounded by the provider measurement timestamp when present as well as
the successful fetch time. Refetching an old measurement does not renew it.
Individual and array power sensors compare the underlying receipt and provider
deadlines when scheduling expiry so small clock-conversion differences do not
replace an existing timer.
Lifetime sums use `total`, rather than `total_increasing`, because an
inventory change can lower the sum without representing a meter reset.

Inverter discovery uses `inverter_inventory.py` for bounded pagination with an
explicit completeness result. Partial, repeated, or malformed inventory cannot
authorize pruning previously known devices.

VPP/ELRP is a Cloud-device feature, not a separate device family. `calendar.py`
and `sensor_vpp.py` dynamically publish six read-only entities only after a valid
events response, or immediately from their registry records during a reload. A
confirmed unenrolled response removes them; ambiguous enrollment keeps registered
entities unavailable and never selects an eligible program speculatively.

`discovery_snapshot.py` persists stable discovery metadata and the endpoint family
retry records described above. Deadline changes trigger immediate saves. Cleanup
flushes outstanding retry changes after cancelling background work. The manager
observes a lightweight discovery revision on refresh completion. Unchanged telemetry does
not deep-copy or JSON-serialize inverter and battery snapshots. Delayed writes
coalesce revisions and reuse the already captured compact payload.

`InventoryView.type_device_info` caches compact shared metadata by inventory
revision and bucket identity, returning detached copies. Inventory summary
rebuilds explicitly invalidate it even when membership is stable, so model,
firmware, and preferred-gateway changes remain visible. Repeated per-device
registration does not copy and rescan the entire type bucket.

Feature publication uses explicit dataclass field metadata to exclude clocks,
locks, and raw diagnostic payloads. Dataclass capabilities are normalized
consistently with mappings, allowing unchanged immutable family snapshots to be
reused. Changed families normalize dataclasses and freeze containers in one
traversal without constructing an intermediate mutable inventory copy.
Acquisition deadlines cannot create entity updates by themselves.

## Diagnostics, Redaction, And Repairs

`diagnostics.py` builds Home Assistant config-entry and device diagnostics. `coordinator_diagnostics.py` builds coordinator health snapshots and manages repair issues. `log_redaction.py` and `runtime_helpers.redact_battery_payload` are the shared redaction helpers.

Optional Enphase service degradation still updates diagnostics and service-status entities when degraded service repair issues are disabled in the integration options; only the Home Assistant Repairs notifications are suppressed and cleared.

Diagnostics may include raw or near-raw Enphase payloads after redaction. Any new diagnostics payload should be reviewed for:

- Tokens, cookies, credentials, emails, user IDs, and auth headers.
- Site IDs, serials, device UIDs, MAC addresses, IP addresses, hostnames, URLs, and modem/SIM identifiers.
- Nested payloads where future fields may add identifiers.

Downloaded diagnostics redact UUID fields in charger profiles and other nested
payloads. Scheduler-mode maps use unique per-export `[charger_N]` keys, preserving
every mode without exposing serials or merging entries. Cached schedule serials
become redaction markers while retaining list length. These transformations run
at the diagnostic export boundary and leave runtime caches and source payloads
unchanged.

VPP diagnostics deliberately expose only enrollment/availability state, aggregate
event counts, last-success and cached-data flags, and truncation. Site, enrollment,
program, event, gateway, and request identifiers are never included.

VPP diagnostics under `coordinator.vpp.session_renewal` include the last renewal
attempt's UTC time, HTTP status, fixed outcome/reason codes, the latest preflight
skip reason, the next allowed attempt time, and suspension state/reason. Attempt
details belong to the current runtime and reset on reload; the persisted cooldown
and allowlisted suspension reason survive reloads. Suspension state and reason
apply only while their credential binding matches the current entry/client
snapshot; credential replacement immediately releases them in diagnostics without
writing state or changing the persisted retry deadline. Successful renewal and later
usable-token preflights retain the previous attempt outcome. No credentials,
account identifiers, raw response bodies or exception messages are exported.

`coordinator.vpp_credential_selection` captures the last VPP header selection in
process memory, including failed requests. Downloading diagnostics does not select
credentials, read the cookie jar, or make requests. Later credential updates do
not rewrite this snapshot; the next VPP request replaces it. A bounded alternate
credential retry sets `fallback_attempted` and records the retry's selected source.
Before a request, the source is `not_attempted`. Source categories are `live_manager`,
`stored_manager`, `stored_access`, and `none` when no candidate is eligible.
Each candidate has an `eligible` boolean and an expiry category: `absent`,
`expired`, `not_expired`, `unknown`, or `not_evaluated`. Unknown expiry preserves
opaque-token compatibility; it does not establish server acceptance. Live-manager
expiry remains `not_evaluated` when the existing policy skips reading the jar.
`account_match` is `match`, `mismatch`, `unknown`, `conflicting_context`, or
`not_evaluated`; it describes decoded-claim comparison, not verified identity.
`retained_candidate_excluded` is true when an evaluated jar candidate matches
the token already excluded by an explicit credential update. The export permits
only these fixed categories and booleans. It contains no tokens, hashes, decoded
identities, account identifiers, cookies, or exact expiry times. This evidence does
not identify the cause of a Grid Services HTTP 401 or change login/refresh policy.

When in doubt, redact broadly and expose counts, status summaries, field names, or shape summaries instead of raw values.

Domain actions are registered once during integration setup and remain registered
after unloading the last entry. `service_routing.py` requires loaded runtime data
for actions and resolves targets without falling back from an invalid explicit
entry to another site. Platform setup uses a separate runtime accessor.

## Schedule Editing And Sync

EVSE schedules use Home Assistant schedule helpers through `schedule_sync.py`. The sync layer mirrors Enphase scheduler slots into helper entities and pushes helper changes back to Enphase. It keeps server timestamps as optimistic concurrency metadata and refreshes shortly after writes because scheduler reads can lag writes.

Schedule sync applies accepted reads and revokes failed chargers' edit authority
before notifying the editor once per batch. If the batch confirms pending
controls, the coordinator publishes those changes together. The editor
receives that publication while schedule-only listeners receive a direct
notification. Cached reloads use one timer for the earliest remaining expiry.

Schedule write helpers return an explicit success result, including existing-slot
updates, toggles, collection replacements, and deletion. Save and Delete buttons
surface rejection with the same translated error instead of treating a swallowed
transport failure as a successful action. Lifecycle checks prevent writes that
finish after shutdown from publishing stale state or restarting refresh timers.
All schedule mutations use the same authentication-failure handling.

For slot saves and collection replacements, Enphase can recalculate
`reminderTimeUtc` and clear `sourceType`. The integration preserves both fields
in writes, cached readbacks and Update Status details but excludes them from
the comparison used for confirmation. Requested
reminder settings (`remindFlag` and `remindTime`) still have to match, along
with the slot ID, schedule type, times, days, current and enabled state.

Schedule startup and shutdown serialize on a lifecycle lock. Legacy helper
cleanup awaits each storage-collection deletion, which also awaits its entity
listeners. It must not drain all Home Assistant tasks while holding that lock:
a config-entry update listener can be waiting for schedule shutdown during reload.

Writes are serialized per charger, including collection preparation and the
read-modify-write enabled-state map. Reads capture the mutation revision before
requesting data. An accepted write invalidates older slot data. Read errors
still update retry deadlines and revoke cached edit authority. A lifecycle
change discards the entire result. Different chargers can operate concurrently. Scheduler responses
must contain an explicit slot list; malformed envelopes cannot authorize an
empty cache or remove known helper schedules.

Tariff writes are serialized per config-entry runtime across read, modification,
write, and immediate reconciliation. Recently acknowledged changes are retained
for at most 60 seconds per accepted transition while cloud reads lag. The ordered
history distinguishes intermediate readback of the integration's own writes from
external edits, and incomplete responses cannot erase pending acknowledgements.
Stable item identifiers allow independent period edits to be merged; external
conflicting values and structural changes remain authoritative. Failed writes do
not become acknowledged state or extend its deadline. If a tariff write succeeds
but the following billing update fails, bounded best-effort notification and
reconciliation still run while the original error is preserved. Diagnostics expose
partial completion without including tariff payloads. Readback continues to
determine visible tariff values, and failure logs use shared redaction helpers.
Cancelled writes perform bounded follow-up inline without creating new delayed
reconciliation tasks. Without cloud version tokens, an external edit matching a
recent acknowledged value cannot be distinguished from lagging readback; each
transition's 60-second expiry bounds that ambiguity.

Battery schedule editing is separate and lives in `battery_schedule_editor.py`. It normalizes BatteryConfig schedule families (`cfg`, `dtg`, `rbd`) into one editor model while preserving schedule type, days, limits, and fallback state from coordinator scalar fields.

`schedule.py` normalizes EVSE slot payloads before scheduler writes. Preserve unknown or scheduler-owned fields unless there is a specific reason to drop them; Enphase PATCH endpoints often expect more than the fields directly edited by the UI.

## Adding New Behavior

Use this starting-point map:

- New cloud endpoint: implement it in the relevant `api_client/` surface and add a thin `api.py` facade method when needed; keep payload normalization in a parser/helper.
- New endpoint family state: add or extend a runtime manager, then expose normalized coordinator properties.
- New entity: add the entity in the relevant platform and gate it through `InventoryView` or existing coordinator capability flags.
- New diagnostic payload: add redaction first, then add summaries or payload copies.
- New user-facing string: update `strings.json`, every locale file under `translations/`, and translation tests when applicable.
- New control action: route through coordinator/runtime helpers, translate validation failures, and update optimistic caches only when the Enphase read-after-write behavior requires it.

## Testing Pointers

Keep tests close to the changed behavior under `tests/components/enphase_ev/`.

- Coordinator refresh and endpoint health: `test_coordinator_*.py`, `test_rate_limit_and_switch_kick.py`, `test_latency_and_connectivity.py`.
- API client and parsers: `test_api_*.py`, `test_session_history_parsers.py`, `test_evse_timeseries.py`, `test_site_energy.py`.
- Entity setup and cleanup: `test_entity_*.py`, `test_device_info.py`, `test_inventory_runtime.py`.
- Battery controls and schedules: `test_battery_*.py`, `test_battery_schedule_editor_parity.py`.
- EVSE controls and schedules: `test_evse_*.py`, `test_select_charge_mode.py`, `test_schedule_sync.py`.
- Diagnostics and redaction: `test_diagnostics*.py`, `test_log_redaction.py`, `test_payload_debug.py`.
- Framework lifecycle and queued entry changes: `test_entry_lifecycle.py`, `test_reload_snapshot.py`, `test_init_module.py`.
- Concurrent authentication and publication: `test_transport_publication_contracts.py`, `test_feature_snapshot.py`, `test_evse_state.py`.
- Recorder statistics, serialization, and actual stale entity states: `test_entity_architecture.py`.

Use the pinned Docker commands from `CONTRIBUTING.md` for validation.

`test_transport_history_reliability.py` exercises acquisition ordering,
cancellation, invalidation, incomplete pagination, and provider cooldowns.
`test_inventory_view_contracts.py` bounds shared metadata work for a mixed
500-inverter/20-battery inventory and verifies snapshot reuse and cache isolation.
Run `PYTHONPATH=. python scripts/benchmark_snapshots.py --iterations 100` in
`ha-dev` for observational charger and mixed-inventory snapshot timings and
allocation measurements. These exclude network latency and recorder load;
regressions assert bounded work and reuse rather than machine-specific timings.

`session_history_pages.py` owns envelope validation, stable-identity deduplication,
repeated-page detection, and completeness within the five-page budget. A valid
empty result remains authoritative. Invalid or incomplete fetches reuse valid
cached history; diagnostics expose only counts and categorical outcomes.
Session history shares in-flight pagination for the same charger and local date.
Different dates can load independently, and background publication checks the
date selected by the charger's current state.
The site-wide filter criteria lock also protects publishing Retry-After. Session
reads recheck eligibility after transport queueing, and blocked callers can reuse
stale results during cooldown. A sent read's HTTP 429 still applies to the active
site after inventory prunes its charger. Retired acquisitions cannot update
charger caches or publish their results.

System Events builds one serial redactor per payload, one issue-registry snapshot
per alarm reconciliation, and at most 20 projected rows per sensor display read.
Calendar queries can reuse a fresh, complete containing range in the same locale.
Reads follow the provider's cursors to exhaustion or the existing safety bounds
because older pages can contain events that overlap the requested interval.
A different range with missing or incomplete coverage starts a fresh provider
scan. Concurrent queries can share a same-locale scan they were already waiting
for. The background availability probe skips an active or queued scan so normal
coordinator refreshes do not wait on calendar pagination. A scan stopped at a safety bound reports incomplete coverage. If a later
page fails, validated matches can serve only the exact range through its
cooldown.

`FirmwareCatalogManager` is shared by catalog URL within a Home Assistant instance.
Concurrent refreshes share one acquisition and consumers receive detached data,
so entries cannot modify one another's public catalog cache. Authentication and
site telemetry are never part of this shared cache.
The separate IQ Gateway firmware progress reader honors provider Retry-After
deadlines, including during a forced refresh. Normal polling waits for the
later of that deadline and the local failure cooldown.

The catalog generator currently discovers an authoritative IQ Gateway software
source. Enphase's global documentation product facets do not expose an IQ EV Charger
software source. This known optional absence is recorded in catalog crawl metadata
and logged at informational level when a readable previous catalog confirms that
neither an EV source nor a device was published. Unavailable or malformed history
retains a warning because prior publication cannot be ruled out.
Previously published devices remain cached when their source disappears, with a
warning; unexpected product gaps and regional bootstrap or crawl failures also
retain warnings. Do not infer charger firmware from gateway releases or invent
a product identifier to fill the gap.

### Consumption Power Recovery

`EnphaseSiteConsumptionPowerSensor` derives average watts from compatible
consumption buckets over at most 30 minutes. The averaging window and reading
freshness are separate: a recovered average can span a 20-minute source gap,
but its latest source timestamp must still be less than 30 minutes old for the
entity to be available. Repeated or rejected payloads never extend that expiry.
Larger gaps reseed the baseline; decreasing buckets, incompatible rollovers,
changed intervals, and invalid timestamps remain guarded. The actual averaging
window is exposed in `last_window_seconds` and consumption-power diagnostics.
When consumption is calculated from published production, grid and battery watts,
the oldest contributing sample bounds its 30-minute expiry. Production uses the
same source-based freshness rule as Grid and Battery, including overnight. Missing
inputs retain the last valid calculation only until its original expiry; fresh
consumption buckets can supply the existing fallback.
Production, Grid and Battery Power expose `freshness_reference_utc` separately from their
calculation timestamp, so consumption also respects the oldest contributing flow
when import/export or charge/discharge clocks differ. Stale numeric candidates
cannot overwrite a still-valid retained balance or its original deadline.
Rejected extreme/outlier calculations and cumulative-source reseeds preserve
the accepted watts' `freshness_reference_utc`, even when the new payload clock
advances. That bound survives restoration of a validated two-sample history.
Coordinator outage deadlines apply separately to entity availability; they never
replace the accepted source clock or the clock saved for restoration. Recovering
core polling can therefore restore availability while the same source reading
is still fresh, without renewing its original expiry. Out-of-range restored
timestamps discard the restored history instead of failing entity setup.
Normal coordinator publication can recover an expired reading as soon as a new
valid delta is calculated. The same publication path processes recovery after an
initial rejected or reseeded calculation, even before any accepted power clock
exists. Availability cannot prevent the next valid sample from being evaluated.
Recovery evaluation first validates the current source freshness deadline. Stale
or future-dated responses cannot change cumulative baselines or the accepted
clock, so the next valid reading uses the previous valid calculation window.
Consumption marks retained source watts as
`using_cached`, and ignores numeric `seeded`/`no_live_data` placeholders.

Consumption Power listens to its three registered source entities and follows
registry changes. It combines coordinator and source events in one evaluation
after the source states have settled. An unchanged expiry deadline keeps its
existing timer.

Consumption diagnostics separate the current `power_balance_blocker` (source
key and categorical reason) from `last_rejection`, which is historical rejection
evidence for the consumption-bucket fallback. A healthy power balance can coexist
with an older `missing_consumption` rejection. `power_balance_source_freshness`
records the effective clock used for each input to the last accepted balance;
`power_balance_source_timestamps` retains the reported calculation clocks.
These clocks can differ when contributing sensors retain an accepted reading.

Consumption Power persists its last valid power balance in Home Assistant's
restore data, separately from the consumption-bucket delta baseline. During
startup, a restored balance can bridge missing source entities only for the
remaining part of its original 30-minute freshness window. It exposes the original
`sampled_at_utc` and `using_cached: true`; fresh published inputs take priority.
Repeated restarts never renew the stored timestamp. Older display states can
also restore a numeric balance when their units and every required contributing
source clock are valid. Missing, future, expired, malformed or extreme restored
readings remain unavailable. Display restoration does not authorize a new delta
calculation from the restored watts or bypass bucket-baseline validation.

Directional battery energy and power use one scan of each daily report to
normalize buckets and reconcile charge and discharge pairs. Each keeps its own
coverage and continuity checks. Energy retains its Recorder rounding rules and
power retains its independent recovery checkpoint.

### Power Sensor Restart Continuity

Production, Grid, Battery, and Consumption Power retain the last two distinct
accepted readings in versioned private Home Assistant restore data. Each reading
stores native watts, its source timestamp, its effective freshness reference,
and calculation metadata.
Repeated unchanged observations, rejected candidates, and restarts do not renew
the accepted clocks. Overnight near-zero energy-derived production follows the
same source timestamp expiry as Grid and Battery Power.

Restoration finishes before entity freshness evaluation and first publication.
Supported entities reuse persisted discovery metadata. A valid live reading takes
priority; otherwise the newest eligible saved reading is published with
`using_cached: true`, including while cloud inputs or dependent entities warm up.
A corrupt newest record can fall back to the older valid record. Readings expire
at their original 30-minute deadline through entity timers without another poll.
This continuity starts once integration setup permits entity creation; it does
not bypass authentication, setup failures, or coordinator health checks.

Production, Grid and Battery persist both cumulative samples, source signatures,
and interval metadata privately, independently of display-state attributes. Their accepted
watts are separate from mutable calculation baselines, so missing startup data
and synthetic zero placeholders cannot erase the accepted history. Restored
watts never become cumulative-energy samples. Source changes, resets, partial
channels, and invalid deltas retain the existing baseline-validation safeguards.
Consumption can bridge startup with either a saved balance or a saved accepted
bucket-derived reading while its calculation baseline awaits live validation.
The oldest contributing source still bounds balance freshness. Production exposes
its effective `freshness_reference_utc` separately from calculation time so a
restored source cannot extend a dependent balance's deadline. Accepted cached
watts retain their calculation metadata while a new cumulative baseline seeds;
Consumption diagnostics describe the same reading as the displayed state.
Malformed extra-data envelopes are ignored so live acquisition can recover.
Existing restore formats remain readable conservatively; new records use watts regardless of a
user's selected display unit. HA manages persistence for ordinary restarts and
reloads; this does not guarantee the latest sample survives an abrupt power loss.

`EnergyManager.site_energy_fetch_diagnostics` exposes detached, process-local
attempt and cumulative failure counts, attempt/completion/success timestamps,
and categorical outcomes. The last failure timestamp and category survive
subsequent successes so intermittent failures can be correlated with outages.
Skipped TTL/backoff calls do not count as attempts;
cancellation propagates and is recorded without counting as a request failure.
Successful responses record source progression against a high-water mark,
including consecutive unchanged responses. Regressions and missing timestamps
do not move the watermark backwards. Timestamps more than 60 seconds ahead of
the current clock are recorded as `future` and cannot advance the watermark.
Responses with no usable energy flows are recorded as invalid payloads, leaving
the last successful cache and source-progress timestamps intact. These fetch diagnostics remain available
before any successful payload, independently of the existing service/backoff
policy. They contain no raw payloads or exception messages.

Site-energy acquisition is serialized within its manager. Queued callers share
a completed fetch in the current cache generation. Skipped polls leave queued
forced reads eligible to run. Cancellation releases waiters and preserves a
pending reset confirmation in the active generation. Entry retirement prevents
queued reads and further enrichment. Warmup and polling exit before syncing site
energy discovery or Repairs for a retired entry. Charger status and secondary
EVSE warmup reads are guarded before transport dispatch. Warmup also checks
retirement between the charge mode, green battery, auth, and charger
configuration lookups. A late status response cannot update status, auth
Repairs, or retry backoff. The primary and HEMS lifetime paths discard superseded
results before changing energy data, shared HEMS capability, or the manager's
fallback cooldown and auth state. Guarded reads check validity before HTTP
dispatch, including redirects and retries, before accepting response cookies,
and before reauthentication. The guarded read session shares Home Assistant's
connector and cookie jar and checks validity again after acquiring a
connection. Pending guarded requests unwind before session detachment, even if
the unload caller is cancelled. An in-flight HEMS
lifetime response from replaced credentials leaves primary flows eligible for
publication and cannot change the fallback state for the new credentials.
Sequential forced reads accept same-clock corrections. Regressed and excessively
future-dated reports leave the last accepted flows and their source metadata
intact. Ordinary refresh throttling applies to every completed response,
including one with no usable flows.
A supplied malformed primary timestamp is recorded as an invalid payload
before optional enrichment or counter aggregation. An absent timestamp remains
supported. The accepted cache retains its original age. Optional HEMS lifetime
data has its own source watermark and can supply metadata only to the device flows it
fills. Malformed, future-dated, and regressed HEMS timestamps leave primary
flows eligible for publication. A HEMS response advances its watermark only
when it fills a device channel with usable buckets.

Site-energy and EVSE timeseries transport/general fetch failures use independent
transient streaks with local delays of 60, 120, 240 and 480 seconds plus up to
ten percent positive jitter. From the fifth failure onward, each retry uses
a fresh random delay between 810 and 900 seconds.
For lifetime energy, latest power, battery status and settings, battery schedules,
tariffs, site inventory and inverter reads (including dashboard inventory and
parameter telemetry), a first connection error or timeout caps the local delay
at 30 seconds. When a dated
export rate fails, the main tariff cache expires by the dated retry deadline.
The next eligible poll retries the read. HTTP errors and repeated failures retain their
usual backoff, and longer provider Retry-After deadlines still apply.
Cloud Reachable can be on while individual reads are pending. The retry does
not extend the source timestamps used for power freshness. Valid acquisitions
reset those streaks; cancellation is not a failure. Recognized service outages
retain their existing cooldowns. Forced reads bypass the ordinary refresh
interval while respecting active failure or provider deadlines. Accepted
payloads and source clocks are retained during errors.
The HEMS lifetime fallback uses the longer of its one-hour local cooldown, a
numeric or HTTP-date Retry-After (including wrapped HTTP errors), and any existing
later deadline. Its authentication circuit remains independent.

EVSE timeseries registers acquisition ownership for both endpoint families
before awaiting either. Lifetime callers share one acquisition; daily callers
share by requested calendar date. Locks and completion revisions distinguish
overlapping forced reads from later sequential requests. Acquisition records
are removed when their last caller finishes; no background tasks are created.
Summary reads use the same completion/invalidation distinction around their
existing lock. Cancelled owners release waiters, and invalidation rejects late
successes and failures before cache or health state changes.

Daily EVSE timeseries retains only the three newest requested date keys. Older
requests cannot displace newer dates. Authoritative serial pruning removes
retired charger records from daily and lifetime payloads, and runtime retirement
invalidates outstanding reads before clearing caches. These policies are local
runtime state and introduce no persisted settings or migrations.

Within one lifetime-energy response, grid and battery fallback calculations
reuse the totals and usable counts for site channels. When HEMS fills a device
channel, aggregation reuses its separately computed total and count.

### Microinverter Telemetry Rate Limits

`inverter_telemetry_cooldown.py` persists the telemetry endpoint's HTTP 429 retry
deadline as UTC, scoped to the config entry. The optional telemetry refresh
restores it before making requests and rebuilds a process-local monotonic
deadline. Reloads and restarts therefore cannot reset an active retry window.
A manual retry that receives no new 429 clears this separate deadline so a
restart cannot reinstate it. Expired records are ignored. No account credentials
or telemetry are stored.
The existing Microinverter Connectivity Status sensor exposes power telemetry
status and the next retry timestamp, including before any power entities exist.

### Charger-Status Recovery

`EvseStatusHealth` isolates HTTP 5xx responses from the EV charger status endpoint.
The site refresh pipeline continues during its cooldown, including on cold setup,
while entities that depend on charger status remain unavailable. Cached charger
payloads preserve device metadata without confirming pending commands. Serial
selection and charger caches are preserved until authoritative inventory returns.
Tracked charger writes reject unavailable status. An explicit Stop action
remains available during normal polling outages and requires fresh readback for
confirmation. After a cached reload, Stop also needs an unexpired status
observation for the target charger. Every cached charger write checks the
per-charger deadline again before dispatch. Amperage bounds and scheduler settings retain their
own confirmation deadlines. A failed schedule read leaves the slots visible and
withdraws write access until the next valid read.
Status-dependent availability and charger writes resume after fresh status has
been normalized and awaited recovery work finishes. During a cached reload,
Charger Status, Electrical Phase and Charger Power can publish independently
verified values until their original source deadline, even when the core
status request fails.

During an outage, the coordinator continues polling Summary with the idle
cache lifetime and independent retry backoff. Only a single non-retired record
for a tracked serial can supply fallback readings. The summary receipt deadline
bounds historical readings. Health, phase and connectivity also expire ten
minutes after the charger report. These observations cannot confirm commands,
supply charging or plug state, or establish a meter reset.

Charger status retries use local delays of 60, 120, 240 and 480 seconds plus
up to 25 percent positive jitter. From the fifth failure onward, each retry uses
a fresh random delay between 480 and 600 seconds. A longer provider
`Retry-After` takes precedence.
An independent entry-owned timer requests recovery without pausing sibling polls;
unload cancels it. HTTP 429 retains the existing shared rate-limit cooldown, and
HTTP 5xx does not trigger reauthentication.
An HTTP server response resets preceding network and malformed-payload failure
streaks so a later failure of another kind starts at its normal retry delay.

Cloud Backoff Ends shows the charger-status deadline when no shared cooldown is
active. Its charger-status attributes are hidden while a shared cooldown takes
precedence. Service Status identifies `charger_status` degradation, and cloud
diagnostic attributes expose its HTTP status, next retry, and last successful
status read.
Optional degraded-service repairs refresh their retry timestamp on each failure.
Cloud reachability advances only when a sibling endpoint actually succeeds;
source freshness guards continue to expire stale battery and power readings.

A config-entry storage record retains the latest 16 server failures through
recovery and restarts. It contains timestamps, HTTP status codes, a fixed allowlist
of backend error codes, and UUID request IDs. It excludes credentials, raw URLs,
response bodies, telemetry, and exception messages. Restore validates these fields,
honors an outstanding retry deadline and resumes the retry stage from the
unresolved outage count. Cached reloads carry the latest incident or recovery
and bounded failure history directly, so an older storage record cannot
override them. Neither path restores authoritative charger status.
Disabling charger polling retains the history but clears its active timer and
repair so site-only entries do not report an obsolete charger outage. Re-enabling
polling resumes any remaining provider delay.
Config-entry diagnostics can read the history even while setup is retrying.

## Battery and event polling

Idle battery settings, Storm Guard profile, grid outage context and battery
status use five-minute intervals. Battery schedules and dashboard system
events (including standing alarms) use fifteen minutes plus up to ninety
seconds of random delay. External changes can take that long plus the next
coordinator poll to appear. The locked AI reserve exception retains the
shorter settings and profile cadence required for editing. Without a
confirmed grid relay state, outage context retains its one-minute cadence.
Schedule edits revalidate snapshots aged at least one minute before merging
fields. Savings After Peak changes check the profile and reserve again when the
profile sample is at least a minute old. A failed or blocked preflight stops the edit.

The coordinator uses the pending control's source mapping to admit confirmation
reads and preserve unrelated cache deadlines. Grid outage reads recheck the
cache under a lock. Two overlapping HTTP 429 cooldowns on one coordinator
defer ordinary reads for these families and storm alerts until fewer than two
remain. Confirmation reads can still run against healthy sources. Explicit
forced reads have separate admission. This heuristic does not assume an
account-wide Enphase quota.

The site metric `http_attempts_last_hour` counts attempts through the client's
JSON and text request paths, including retries. It retains up to 65,536
timestamps per client, resets on client replacement and excludes MQTT traffic.
Endpoint family counts measure logical refresh outcomes and may include
multiple HTTP calls per outcome.
