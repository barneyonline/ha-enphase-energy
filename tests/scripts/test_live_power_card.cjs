const assert = require("node:assert/strict");
const { readFileSync, readdirSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const component = path.join(__dirname, "../../custom_components/enphase_ev");
const cardScript = readFileSync(path.join(component, "frontend/live-power-card.js"), "utf8");
const translationPath = path.join(component, "translations");
const fields = ["solar_w", "home_w", "grid_w", "battery_w", "battery_charge_pct"];
const stamp = "2026-12-04T00:00:00+00:00";

class TestElement {
  constructor() {
    this.nodes = new Map();
    this.attributes = new Map();
    this.dataset = {};
    this.textContent = "";
  }

  attachShadow() {
    this.shadowRoot = new TestElement();
    return this.shadowRoot;
  }

  querySelector(selector) {
    if (!this.nodes.has(selector)) {
      this.nodes.set(selector, new TestElement());
    }
    return this.nodes.get(selector);
  }

  setAttribute(name, value) {
    this.attributes.set(name, value);
  }

  addEventListener(name, handler) {
    this[name] = handler;
  }

  append(...nodes) {
    this.children.push(...nodes);
  }

  replaceChildren(...nodes) {
    this.children = nodes;
  }
}

function createCard() {
  const registry = new Map();
  const window = {};
  runInNewContext(cardScript, {
    HTMLElement: TestElement,
    customElements: {
      get: (name) => registry.get(name),
      define: (name, Card) => registry.set(name, Card),
    },
    document: { createElement: () => Object.assign(new TestElement(), { children: [] }) },
    window,
  });
  return new (registry.get(window.customCards[0].type))();
}

function catalogFor(language) {
  return JSON.parse(readFileSync(path.join(translationPath, `${language}.json`), "utf8"));
}

function makeHass(states, options = {}) {
  const language = options.language ?? "en";
  const catalog = catalogFor(language);
  const requests = [];
  return {
    language,
    locale: { language },
    states,
    requests,
    formatEntityState: (state, override) => override ?? state.state,
    localize: () => "",
    callService: options.callService,
    async loadBackendTranslation(category, integrations) {
      requests.push([category, ...integrations]);
      return (key, values = {}) => {
        const parts = key.split(".").slice(2);
        const text = parts.reduce((node, part) => node?.[part], catalog);
        return text?.replace(/\{(\w+)\}/g, (_match, name) => values[name]) ?? "";
      };
    },
  };
}

function reading(site, field, value, source, receivedAt = stamp) {
  const entity_id = `sensor.${site}_${field}`;
  return {
    entity_id,
    state: String(value),
    attributes: source === "polling" ? {} : {
      source,
      live_status_received_at_utc: receivedAt,
    },
  };
}

function siteStates(site, values, source = "polling", on = false) {
  const readings = fields.map((field, index) => reading(site, field, values[index], source));
  const entity_id = `switch.${site}`;
  return {
    ...Object.fromEntries(readings.map((state) => [state.entity_id, state])),
    [entity_id]: {
      entity_id,
      state: on ? "on" : "off",
      attributes: {
        power_entities: Object.fromEntries(fields.map((field, index) => [
          field, readings[index].entity_id,
        ])),
        source,
      },
    },
  };
}

function displayedValues(card) {
  return Array.from(card.readings, (node) => node.querySelector(".value").textContent);
}

async function render(card, hass) {
  card.hass = hass;
  await card.translationRequest;
}

test("retries translations after the Home Assistant connection recovers", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const hass = makeHass(siteStates("site", [1, 2, 3, 4, 5]));
  const failed = new Error("Connection interrupted");

  card.hass = { ...hass, loadBackendTranslation: async () => { throw failed; } };
  await assert.rejects(card.translationRequest, failed);
  assert.equal(card.button.disabled, true);

  card.hass = { ...hass, connection: { connected: false } };
  assert.deepEqual(hass.requests, []);
  await render(card, { ...hass, connection: { connected: true } });
  assert.equal(card.button.disabled, false);
  assert.equal(card.button.textContent, "Start Live Power");
});

test("only renders complete frames as the source changes", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const polled = siteStates("site", [1, 2, 3, 4, 5]);
  const live = siteStates("site", [10, 20, -30, -40, 50], "live_status", true);
  const sampled = siteStates("site", [100, 200, 300, 400, 60], "mqtt_sample");
  const hass = makeHass(polled, { language: "de" });
  await render(card, hass);
  assert.deepEqual(hass.requests, [["common", "enphase_ev"], ["entity", "enphase_ev"]]);
  assert.equal(card.heading.textContent, "Enphase Live-Leistung");
  assert.equal(card.status.textContent, "Regelmäßige Abfrage");
  assert.equal(
    card.readings[0].querySelector(".label").textContent,
    catalogFor("de").entity.sensor.current_production_power.name,
  );
  assert.deepEqual(displayedValues(card), ["1", "2", "3", "4", "5"]);

  const wrongStamp = reading("site", "grid_w", -30, "live_status", "2026-12-04T00:00:01+00:00");
  card.hass = { ...hass, states: { ...live, [wrongStamp.entity_id]: wrongStamp } };
  assert.deepEqual(displayedValues(card), ["1", "2", "3", "4", "5"]);
  assert.equal(card.card.dataset.source, "polling");
  card.hass = { ...hass, states: live };
  assert.deepEqual(displayedValues(card), ["10", "20", "-30", "-40", "50"]);
  assert.equal(card.card.dataset.source, "live_status");
  assert.equal(card.status.textContent, "In Echtzeit");
  assert.equal(card.readings[2].querySelector(".direction").textContent, "Speist ins Netz ein");
  assert.equal(card.readings[3].querySelector(".direction").textContent, "Lädt");
  assert.match(card.sampleTime.textContent, /^Aktualisiert um /);

  card.hass = { ...hass, states: { ...sampled, "sensor.site_home_w": live["sensor.site_home_w"] } };
  assert.equal(card.card.dataset.source, "live_status");
  assert.deepEqual(displayedValues(card), ["10", "20", "-30", "-40", "50"]);
  card.hass = { ...hass, states: sampled };
  assert.equal(card.status.textContent, "MQTT-Messwerte");
  assert.deepEqual(displayedValues(card), ["100", "200", "300", "400", "60"]);

  card.hass = { ...hass, states: { ...polled, "sensor.site_home_w": sampled["sensor.site_home_w"] } };
  assert.equal(card.card.dataset.source, "mqtt_sample");
  card.hass = { ...hass, states: polled };
  assert.equal(card.card.dataset.source, "polling");
  assert.equal(card.footer.hidden, true);
  assert.deepEqual(displayedValues(card), ["1", "2", "3", "4", "5"]);
});

test("charger power updates independently of the shared site frame", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const live = siteStates("site", [10, 20, -30, -40, 50], "live_status", true);
  const charger = "sensor.iq_ev_charger_power";
  const grid = "sensor.site_grid_mode";
  live["switch.site"].attributes.context_entities = { charger_power: [charger], grid_mode: grid };
  live[grid] = reading("site", "grid_mode", "On Grid", "live_status");
  const chargePower = (state, received) => ({
    entity_id: charger,
    state,
    attributes: {
      friendly_name: "IQ EV Charger Power",
      sampled_at_utc: received,
      unit_of_measurement: "W",
    },
  });
  const hass = makeHass({ ...live, [charger]: chargePower("7080.29", "2026-12-04T00:00:10Z") });
  await render(card, hass);
  assert.deepEqual(displayedValues(card), ["10", "20", "-30", "-40", "50"]);
  assert.equal(card.details.hidden, false);
  assert.equal(card.details.children[0].children[1].textContent, "On Grid");
  assert.equal(card.details.children[1].children[0].textContent, "IQ EV Charger Power");
  assert.equal(card.details.children[1].children[1].textContent, "7080.29");

  const nextStamp = "2026-12-04T00:00:20Z";
  const mixed = {
    ...live,
    "sensor.site_solar_w": reading("site", "solar_w", 11, "live_status", nextStamp),
    [grid]: reading("site", "grid_mode", "Off Grid", "live_status", nextStamp),
  };
  card.hass = { ...hass, states: { ...mixed, [charger]: chargePower("7057.18", nextStamp) } };
  assert.deepEqual(displayedValues(card), ["10", "20", "-30", "-40", "50"]);
  assert.equal(card.sampleTime.dateTime, stamp);
  assert.equal(card.details.children[0].children[1].textContent, "On Grid");
  assert.equal(card.details.children[1].children[1].textContent, "7057.18");
  card.hass = { ...hass, states: { ...mixed, [charger]: chargePower("unavailable", nextStamp) } };
  assert.equal(card.details.children.length, 1);
  assert.equal(card.details.children[0].children[1].textContent, "On Grid");
});

test("changing the selected site clears the previous site's readings while awaiting a frame", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.first" });
  const first = siteStates("first", [10, 20, 30, 40, 50], "live_status", true);
  const second = siteStates("second", [11, 21, 31, 41, 51], "mqtt_sample");
  const hass = makeHass({ ...first, ...second, "sensor.second_solar_w": undefined });
  await render(card, hass);
  assert.deepEqual(displayedValues(card), ["10", "20", "30", "40", "50"]);

  card.setConfig({ entity: "switch.second" });
  assert.deepEqual(displayedValues(card), ["—", "—", "—", "—", "—"]);
  assert.equal(card.status.textContent, "Connecting");
  assert.equal(card.footer.hidden, true);
  assert.equal(card.details.hidden, true);
  card.hass = { ...hass, states: { ...first, ...second } };
  assert.deepEqual(displayedValues(card), ["11", "21", "31", "41", "51"]);
});

test("Start and Stop target the selected switch and report localized service errors", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const polled = siteStates("site", [1, 2, 3, 4, 5]);
  const live = siteStates("site", [1, 2, 3, 4, 5], "live_status", true);
  live["switch.site"].attributes.session_ends_at = new Date(Date.now() + 90_000).toISOString();
  const calls = [];
  let rejectService;
  const hass = makeHass(polled, {
    language: "es",
    callService(domain, action, data) {
      calls.push([domain, action, data.entity_id]);
      if (action === "turn_off") {
        return new Promise((_resolve, reject) => { rejectService = reject; });
      }
    },
  });
  await render(card, hass);
  assert.equal(card.button.textContent, "Iniciar potencia en directo");
  await card.button.click();
  assert.deepEqual(calls, [["switch", "turn_on", "switch.site"]]);
  card.hass = { ...hass, states: live };
  assert.equal(card.button.textContent, "Detener potencia en directo");
  assert.equal(card.button.attributes.get("aria-pressed"), "true");
  assert.equal(card.countdown.hidden, false);
  assert.match(card.countdown.textContent, /^Quedan \d+:\d{2}$/);
  const stopping = card.button.click();
  assert.equal(card.button.disabled, true);
  rejectService(new Error("Offline"));
  await stopping;
  assert.deepEqual(calls.at(-1), ["switch", "turn_off", "switch.site"]);
  assert.equal(card.button.disabled, false);
  assert.equal(card.feedback.hidden, false);
  assert.equal(
    card.feedback.textContent,
    "Home Assistant no pudo cambiar la sesión de potencia en directo.",
  );
});

test("uses the localized switch name in the setup prompt and updates on a language change", async () => {
  const card = createCard();
  card.setConfig({});
  await render(card, makeHass({}, { language: "de" }));
  assert.equal(
    card.status.textContent,
    "Wähle in den Karteneinstellungen den Enphase-Schalter „Live-Leistung“.",
  );
  await render(card, makeHass({}, { language: "es" }));
  assert.equal(
    card.status.textContent,
    "Selecciona el interruptor «Potencia en directo» de Enphase en los ajustes de la tarjeta.",
  );
});

test("distinguishes an unavailable Live Power switch from an incorrect selection", async () => {
  const card = createCard();
  card.setConfig({ entity: "switch.site" });
  const polling = siteStates("site", [1, 2, 3, 4, 5]);
  const hass = {
    ...makeHass({
      ...polling,
      "switch.site": {
        entity_id: "switch.site",
        state: "unavailable",
        attributes: { friendly_name: "Renamed by the user" },
      },
      "switch.storm_guard": {
        entity_id: "switch.storm_guard",
        state: "unavailable",
        attributes: { friendly_name: "Storm Guard" },
      },
    }, { language: "de" }),
    entities: {
      "switch.site": { platform: "enphase_ev", translation_key: "live_power" },
      "switch.storm_guard": { platform: "enphase_ev", translation_key: "storm_guard" },
    },
  };
  await render(card, hass);
  assert.equal(card.status.textContent, "Live-Leistung nicht verfügbar");
  assert.equal(card.flow.hidden, true);
  assert.equal(card.button.disabled, true);

  card.hass = { ...hass, states: polling };
  assert.equal(card.status.textContent, "Regelmäßige Abfrage");
  assert.deepEqual(displayedValues(card), ["1", "2", "3", "4", "5"]);
  assert.equal(card.button.disabled, false);

  card.hass = hass;
  card.setConfig({ entity: "switch.storm_guard" });
  assert.match(card.status.textContent, /^Wähle in den Karteneinstellungen/);
  card.setConfig({ entity: "switch.missing" });
  assert.match(card.status.textContent, /^Wähle in den Karteneinstellungen/);
});

test("all locale catalogs mirror the card messages and preserve interpolation", () => {
  const english = catalogFor("en").common;
  const placeholders = (value) => value.match(/\{\w+\}/g) ?? [];
  for (const file of readdirSync(translationPath)) {
    const language = path.basename(file, ".json");
    const localized = catalogFor(language).common;
    assert.deepEqual(Object.keys(localized), Object.keys(english), language);
    for (const [key, message] of Object.entries(english)) {
      assert.ok(localized[key].trim(), `${language}: ${key}`);
      assert.deepEqual(placeholders(localized[key]), placeholders(message), `${language}: ${key}`);
      if (!language.startsWith("en")) {
        assert.notEqual(localized[key], message, `${language}: ${key}`);
      }
    }
  }
});
