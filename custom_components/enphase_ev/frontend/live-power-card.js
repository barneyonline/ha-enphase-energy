const CARD_TYPE = "enphase-live-power";
const CARD_NAME = "Enphase Live Power";
const DOMAIN = "enphase_ev";
const READINGS = {
  solar_w: ["current_production_power", "mdi:solar-power"],
  home_w: ["site_consumption_power", "mdi:home-lightning-bolt-outline"],
  grid_w: ["site_grid_power", "mdi:transmission-tower"],
  battery_w: ["site_battery_power", "mdi:battery-charging"],
  battery_charge_pct: ["battery_overall_charge", "mdi:battery"],
};
const READING_KEYS = Object.keys(READINGS);
const FRAME_TIMESTAMP = "live_status_received_at_utc";
const BATTERY_CHARGE_INDEX = READING_KEYS.indexOf("battery_charge_pct");

function entityNameKey(platform, entity) {
  return `component.${DOMAIN}.entity.${platform}.${entity}.name`;
}

function isLivePowerSwitch(state) {
  return state?.entity_id.startsWith("switch.") && state.attributes.power_entities != null;
}

function contextState(hass, entityId) {
  const state = hass.states[entityId];
  return state && !["unknown", "unavailable"].includes(state.state) ? state : undefined;
}

function makeReading(key) {
  const [, icon] = READINGS[key];
  return `<div class="reading ${key}" data-key="${key}">
    <ha-icon icon="${icon}" aria-hidden="true"></ha-icon>
    <span class="label"></span>
    <strong class="value">—</strong>
    <span class="direction"></span>
  </div>`;
}

const CARD_CONTENT = `
  <style>
    :host { display: block; }
    ha-card {
      display: block;
      padding: 18px;
      color: var(--primary-text-color);
      container-type: inline-size;
    }
    header, .actions, .status, footer {
      display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
    }
    header { justify-content: space-between; }
    h2 { margin: 0; font-size: 22px; font-weight: 600; }
    .status { margin-top: 4px; color: var(--secondary-text-color); }
    .status::before {
      content: ""; width: 7px; height: 7px; border-radius: 50%;
      background: var(--secondary-text-color);
    }
    ha-card[data-source="live_status"] .status::before { background: var(--success-color); }
    button {
      font: inherit; font-weight: 600; color: var(--text-primary-color, white);
      background: var(--primary-color); border: 0; padding: 0 14px;
      min-height: 44px; border-radius: 8px; cursor: pointer;
    }
    button[aria-pressed="true"] {
      background: transparent; color: var(--primary-text-color);
      border: 1px solid var(--divider-color);
    }
    button:disabled { opacity: .55; cursor: default; }
    [hidden] { display: none !important; }
    .countdown, .value { font-variant-numeric: tabular-nums; }
    .countdown { color: var(--secondary-text-color); }
    .flow {
      display: grid; align-items: start; margin: 20px 0;
      grid-template-columns: minmax(0, 1fr) 6% minmax(0, 1.2fr) 6% minmax(0, 1fr);
      grid-template-rows: auto 22px auto;
    }
    .reading {
      min-width: 0; padding: 10px 6px; text-align: center;
      border: 1px solid var(--divider-color); border-radius: 12px;
      display: grid; justify-items: center; gap: 4px;
      overflow-wrap: anywhere;
    }
    .reading ha-icon { color: var(--primary-color); }
    .solar_w { grid-area: 1 / 3; }
    .solar_w ha-icon { color: var(--energy-solar-color, var(--warning-color)); }
    .home_w { grid-area: 3 / 3; background: var(--secondary-background-color); }
    .grid_w { grid-area: 3 / 1; }
    .battery { grid-area: 3 / 5; }
    .battery_charge_pct { margin-top: 6px; }
    .battery_charge_pct ha-icon { display: none; }
    .label, .direction { font-size: 12px; color: var(--secondary-text-color); }
    .direction:empty { display: none; }
    .value { font-size: 20px; line-height: 1.15; }
    .home_w .value { font-size: 23px; }
    .wire { align-self: start; margin-top: 48px; border-top: 1px solid var(--divider-color); position: relative; }
    .wire::after {
      content: ""; position: absolute; top: -3px; left: 50%;
      width: 5px; height: 5px; transform: rotate(-45deg);
      border: solid var(--secondary-text-color); border-width: 0 1px 1px 0;
    }
    .wire[data-direction="left"]::after { transform: rotate(135deg); }
    .wire[data-direction="idle"]::after { content: none; }
    .solar-wire {
      grid-area: 2 / 3; height: 100%; justify-self: center; margin-top: 0;
      border-top: 0; border-left: 1px solid var(--divider-color);
    }
    .solar-wire::after { top: auto; bottom: 5px; left: -3px; transform: rotate(45deg); }
    .grid-wire { grid-area: 3 / 2; }
    .battery-wire { grid-area: 3 / 4; }
    .details {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
      margin: 0 0 16px; gap: 8px;
    }
    .details div {
      min-width: 0; padding: 8px 10px; border: 1px solid var(--divider-color);
      border-radius: 8px; overflow-wrap: anywhere;
    }
    .details dt { font-size: 12px; color: var(--secondary-text-color); }
    .details dd { margin: 2px 0 0; font-weight: 600; }
    footer { color: var(--secondary-text-color); padding-top: 10px; border-top: 1px solid var(--divider-color); }
    .feedback { margin: 8px 0 0; }
    @container (max-width: 430px) {
      .flow { grid-template-columns: repeat(2, minmax(0, 1fr)); grid-template-rows: auto; gap: 8px; }
      .home_w { grid-area: 1 / 1 / 2 / 3; }
      .solar_w { grid-area: 2 / 1; }
      .grid_w { grid-area: 2 / 2; }
      .battery { display: contents; }
      .battery_w { grid-area: 3 / 1; }
      .battery_charge_pct { grid-area: 3 / 2; margin-top: 0; }
      .battery_charge_pct ha-icon { display: block; }
      .wire { display: none; }
    }
  </style>
  <ha-card>
    <header>
      <div><h2>${CARD_NAME}</h2><div class="status" role="status"></div></div>
      <div class="actions">
        <span class="countdown" role="timer" hidden></span>
        <button type="button" aria-pressed="false" disabled></button>
      </div>
    </header>
    <p class="feedback" role="alert" hidden></p>
    <div class="flow">
      ${makeReading("solar_w")}
      <span class="wire solar-wire" aria-hidden="true"></span>
      ${makeReading("grid_w")}
      <span class="wire grid-wire" aria-hidden="true"></span>
      ${makeReading("home_w")}
      <span class="wire battery-wire" aria-hidden="true"></span>
      <div class="battery">${makeReading("battery_w")}${makeReading("battery_charge_pct")}</div>
    </div>
    <dl class="details" hidden></dl>
    <footer hidden><time></time></footer>
  </ha-card>
`;

class EnphaseLivePowerCard extends HTMLElement {
  static getConfigForm() {
    return {
      schema: [{
        name: "entity",
        required: true,
        selector: { entity: { filter: [{ domain: "switch", integration: DOMAIN }] } },
      }],
      computeLabel: (_schema, localize) =>
        localize?.(entityNameKey("switch", "live_power")) || undefined,
    };
  }

  static getStubConfig(hass) {
    const candidates = Object.values(hass.states).filter(isLivePowerSwitch);
    return candidates.length === 1 ? { entity: candidates[0].entity_id } : {};
  }

  constructor() {
    super();
    this.attachShadow({ mode: "open" }).innerHTML = CARD_CONTENT;
    const root = this.shadowRoot;
    this.card = root.querySelector("ha-card");
    this.heading = root.querySelector("h2");
    this.status = root.querySelector(".status");
    this.countdown = root.querySelector(".countdown");
    this.button = root.querySelector("button");
    this.feedback = root.querySelector(".feedback");
    this.flow = root.querySelector(".flow");
    this.details = root.querySelector(".details");
    this.footer = root.querySelector("footer");
    this.sampleTime = this.footer.querySelector("time");
    this.gridWire = root.querySelector(".grid-wire");
    this.batteryWire = root.querySelector(".battery-wire");
    this.readings = READING_KEYS.map((key) => root.querySelector(`[data-key="${key}"]`));
    this.button.addEventListener("click", () => this.toggleLivePower());
  }

  connectedCallback() {
    this.timer = window.setInterval(() => this.renderCountdown(), 1000);
  }

  disconnectedCallback() {
    window.clearInterval(this.timer);
  }

  setConfig(config) {
    if (config.entity !== this.config?.entity) {
      this.clearReadings();
      this.pending = undefined;
      this.toggleError = false;
    }
    this.config = config;
    this.render();
  }

  set hass(hass) {
    this.homeAssistant = hass;
    const language = hass.language ?? hass.locale?.language;
    if (language !== this.translationLanguage) {
      this.translationLanguage = language;
      this.commonLocalize = undefined;
      this.entityLocalize = undefined;
      this.translationRequest = undefined;
    }
    if (!this.translationRequest && hass.connection?.connected !== false) {
      const request = Promise.all([
        hass.loadBackendTranslation("common", [DOMAIN]),
        hass.loadBackendTranslation("entity", [DOMAIN]),
      ]);
      this.translationRequest = request;
      request.then(([commonLocalize, entityLocalize]) => {
        if (request !== this.translationRequest) return;
        this.commonLocalize = commonLocalize;
        this.entityLocalize = entityLocalize;
        this.render();
      }).catch(() => {
        if (request !== this.translationRequest) return;
        // Retry on a later Home Assistant update if the connection was interrupted.
        this.translationRequest = undefined;
        this.render();
      });
    }
    this.render();
  }

  text(key, values) {
    const path = `component.${DOMAIN}.common.live_power_card_${key}`;
    return this.commonLocalize?.(path, values) ||
      this.homeAssistant.localize(path, values);
  }

  entityName(platform, entity) {
    const path = entityNameKey(platform, entity);
    return this.entityLocalize?.(path) || this.homeAssistant.localize(path);
  }

  clearReadings() {
    this.displaySource = undefined;
    this.siteDetails = [];
    this.details.hidden = true;
    this.footer.hidden = true;
    this.gridWire.dataset.direction = "idle";
    this.batteryWire.dataset.direction = "idle";
    for (const reading of this.readings) {
      reading.querySelector(".value").textContent = "—";
      reading.querySelector(".direction").textContent = "";
    }
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  getCardSize() {
    return 7;
  }

  render() {
    const hass = this.homeAssistant;
    if (!hass || !this.config) return;
    const switchName = this.entityName("switch", "live_power");
    this.heading.textContent = switchName ? `Enphase ${switchName}` : CARD_NAME;
    const entityId = this.config.entity;
    const state = hass.states[entityId];
    const valid = isLivePowerSwitch(state);
    const unavailable = ["unavailable", "unknown"].includes(state?.state);
    const on = valid && state.state === "on";
    const action = this.text(on ? "stop" : "start");
    this.button.disabled = !valid || unavailable || Boolean(this.pending) || !action;
    this.button.setAttribute("aria-pressed", String(on));
    this.button.textContent = action;
    this.feedback.hidden = !this.toggleError;
    this.feedback.textContent = this.toggleError ? this.text("toggle_failed") : "";
    this.endsAt = on ? Date.parse(state.attributes.session_ends_at) : NaN;
    this.renderCountdown();
    this.flow.hidden = !valid;
    if (!valid) {
      this.clearReadings();
      // Home Assistant omits the switch's reading attributes when unavailable.
      const entry = hass.entities?.[entityId];
      if (unavailable && entityId.startsWith("switch.") &&
          entry?.platform === DOMAIN && entry.translation_key === "live_power") {
        this.renderStatus("unavailable");
        return;
      }
      if (switchName) this.renderStatus("select_switch", { switch_name: switchName });
      return;
    }

    for (const [index, key] of READING_KEYS.entries()) {
      this.readings[index].querySelector(".label").textContent =
        this.entityName("sensor", READINGS[key][0]);
    }
    const source = state.attributes.source ?? "polling";
    const states = READING_KEYS.map((key) => hass.states[state.attributes.power_entities[key]]);
    const timestamps = states.map((reading) =>
      ["live_status", "mqtt_sample"].includes(reading?.attributes.source)
        ? reading.attributes[FRAME_TIMESTAMP]
        : undefined
    );
    const synchronized = source === "polling"
      ? !timestamps.some(Boolean)
      : states.every((reading, index) => reading?.attributes.source === source &&
        timestamps[index] && timestamps[index] === timestamps[0]);
    if (synchronized) this.displaySource = source;
    const connecting = !this.displaySource || (on && this.displaySource !== "live_status");
    this.renderStatus(unavailable ? "unavailable" : connecting ? "connecting" : this.displaySource);
    if (synchronized) this.renderSiteReadings(hass, state, states, timestamps[0]);
    this.renderDetails(hass, state);
  }

  renderSiteReadings(hass, state, states, stamp) {
    for (const [index, reading] of states.entries()) {
      const node = this.readings[index];
      node.querySelector(".value").textContent =
        reading ? hass.formatEntityState(reading) : "—";
      const direction = node.querySelector(".direction");
      const value = reading == null ? NaN : Number(reading.state);
      if (READING_KEYS[index] === "grid_w") {
        direction.textContent = value > 0 ? this.text("importing")
          : value < 0 ? this.text("exporting") : "";
        this.gridWire.dataset.direction = value > 0 ? "right" : value < 0 ? "left" : "idle";
      }
      if (READING_KEYS[index] === "battery_w") {
        direction.textContent = value > 0 ? this.text("discharging")
          : value < 0 ? this.text("charging") : "";
        this.batteryWire.dataset.direction = value > 0 ? "left" : value < 0 ? "right" : "idle";
      }
    }
    this.siteDetails = this.getSiteDetails(hass, state, states[BATTERY_CHARGE_INDEX], stamp);
    const frameDate = stamp ? new Date(stamp) : null;
    this.footer.hidden = !frameDate || !Number.isFinite(frameDate.getTime());
    if (!this.footer.hidden) {
      this.sampleTime.dateTime = stamp;
      const time = frameDate.toLocaleTimeString(hass.locale?.language, {
        hour: "numeric", minute: "2-digit", second: "2-digit",
      });
      this.sampleTime.textContent = this.text("updated_at", { time });
    }
  }

  renderStatus(status, values) {
    this.card.dataset.source = this.displaySource ?? "polling";
    const message = this.text(status, values);
    if (this.status.textContent !== message) this.status.textContent = message;
  }

  getSiteDetails(hass, state, batteryCharge, stamp) {
    const entities = state.attributes.context_entities ?? {};
    const profile = contextState(hass, entities.system_profile);
    const grid = contextState(hass, entities.grid_mode);
    const details = [];

    if (grid && (!grid.attributes[FRAME_TIMESTAMP] || grid.attributes[FRAME_TIMESTAMP] === stamp)) {
      details.push([
        this.entityName("sensor", "grid_mode"),
        hass.formatEntityState(grid),
      ]);
    }
    if (profile) {
      details.push([
        this.entityName("sensor", "system_profile_status"),
        hass.formatEntityState(profile),
      ]);
    }

    const powerMatch = stamp && batteryCharge?.attributes.power_match;
    if (powerMatch) {
      const enabled = powerMatch.enabled ? "on" : "off";
      details.push([
        this.entityName("switch", "power_match"),
        hass.formatEntityState(state, enabled),
      ]);
      const number = new Intl.NumberFormat(hass.locale?.language);
      details.push([
        this.entityName("sensor", "microinverter_reporting_count"),
        `${number.format(powerMatch.active_microinverters)} / ${number.format(powerMatch.total_microinverters)}`,
      ]);
    }

    for (const entityId of entities.charger_plugs ?? []) {
      const plug = contextState(hass, entityId);
      if (plug) {
        details.push([
          plug.attributes.friendly_name ||
            this.entityName("binary_sensor", "plugged_in"),
          hass.formatEntityState(plug),
        ]);
      }
    }
    return details;
  }

  renderDetails(hass, state) {
    const details = [...this.siteDetails];
    for (const entityId of state.attributes.context_entities?.charger_power ?? []) {
      const power = contextState(hass, entityId);
      if (power) {
        details.push([
          power.attributes.friendly_name || this.entityName("sensor", "power"),
          hass.formatEntityState(power),
        ]);
      }
    }

    this.details.hidden = details.length === 0;
    const rendered = JSON.stringify(details);
    if (this.renderedDetails === rendered) return;
    this.renderedDetails = rendered;
    this.details.replaceChildren(...details.map(([label, value]) => {
      const item = document.createElement("div");
      const term = document.createElement("dt");
      const description = document.createElement("dd");
      term.textContent = label;
      description.textContent = value;
      item.append(term, description);
      return item;
    }));
  }

  renderCountdown() {
    const seconds = Math.ceil((this.endsAt - Date.now()) / 1000);
    this.countdown.hidden = !Number.isFinite(seconds) || seconds <= 0;
    if (!this.countdown.hidden) {
      const remainder = String(seconds % 60).padStart(2, "0");
      this.countdown.textContent = this.text("time_left", {
        duration: `${Math.floor(seconds / 60)}:${remainder}`,
      });
    }
  }

  async toggleLivePower() {
    const hass = this.homeAssistant;
    const entity = this.config?.entity;
    const state = hass?.states[entity];
    if (!isLivePowerSwitch(state) || this.button.disabled) return;
    const request = {};
    this.pending = request;
    this.toggleError = false;
    this.render();
    try {
      await hass.callService("switch", state.state === "on" ? "turn_off" : "turn_on", {
        entity_id: entity,
      });
    } catch {
      if (this.pending === request) this.toggleError = true;
    } finally {
      if (this.pending === request) {
        this.pending = undefined;
        this.render();
      }
    }
  }
}

if (!customElements.get(CARD_TYPE)) {
  customElements.define(CARD_TYPE, EnphaseLivePowerCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: CARD_TYPE,
    name: CARD_NAME,
  });
}
