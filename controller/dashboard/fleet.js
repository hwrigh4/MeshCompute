import {record} from "./chart.js";

export const $ = selector => document.querySelector(selector);
export const date = value => value ? new Date(value).toLocaleString() : "Never";
const format = new Intl.NumberFormat(undefined, {maximumFractionDigits: 3});
const number = n => format.format(n);
const percent = n => Math.round(n) + "%";
const stateName = state => state[0].toUpperCase() + state.slice(1).toLowerCase();

// Names, versions and architecture come from workers. Only insert them as text.
export function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

export function icon(id) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#" + id);
  svg.append(use);
  return svg;
}

function age(timestamp, now) {
  if (!timestamp) return "Never";
  const s = Math.max(0, Math.floor((now - Date.parse(timestamp)) / 1000));
  if (s < 5) return "Just now";
  if (s < 60) return s + "s ago";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h ago";
  return Math.floor(s / 86400) + "d ago";
}

function usage(device, now) {
  const {telemetry, resources, state, last_heartbeat} = device;
  if (!telemetry || !resources || ["OFFLINE", "REVOKED"].includes(state)
      || now - Date.parse(last_heartbeat) >= 15000) return null;
  return {
    cpu: telemetry.cpu_usage_percent,
    ram: Math.max(0, 100 * (1 - telemetry.memory_available_mb / resources.memory_physical_mb)),
  };
}

function engines(device) {
  const named = device.container_engines;
  if (!named) return device.executors.container ? "Container" : "—";
  return [named.podman && "Podman", named.docker && "Docker"].filter(Boolean).join(", ") || "—";
}

export function summarize(devices, now) {
  const healthy = devices.filter(d => d.state === "HEALTHY");
  const sum = key => healthy.reduce((n, d) => n + d.resources[key], 0);
  function amount(id, value, unit) {
    $(id).replaceChildren(number(value) + " ", el("small", unit));
  }
  amount("#health", healthy.length, "of " + devices.length);
  const counts = new Map();
  for (const d of devices) counts.set(d.state, (counts.get(d.state) || 0) + 1);
  $("#breakdown").replaceChildren(...Array.from(counts, ([state, n]) =>
    el("span", n + " " + stateName(state).toLowerCase(), state)));
  if (!devices.length) $("#breakdown").textContent = "No devices enrolled";
  const memory = sum("memory_contributed_mb");
  const cpu = sum("cpu_contributed");
  const divisor = memory >= 1024 ? 1024 : 1;
  amount("#cores", sum("cpu_allocatable"), `/ ${number(cpu)} vCPU`);
  amount("#memory", sum("memory_allocatable_mb") / divisor,
         `/ ${number(memory / divisor)} ${divisor === 1 ? "MiB" : "GiB"}`);
  $("#cpu-bar").value = cpu ? sum("cpu_allocatable") / cpu : 0;
  $("#ram-bar").value = memory ? sum("memory_allocatable_mb") / memory : 0;
  record(now, devices.map(d => usage(d, now)).filter(Boolean));
}

function badge(device) {
  return el("span", stateName(device.state), "badge " + device.state);
}

function meter(value, name) {
  if (value == null) return "—";
  const wrapper = el("div", null, "meter");
  const bar = el("progress");
  bar.setAttribute("aria-label", name);
  bar.max = 100;
  bar.value = value;
  wrapper.append(bar, percent(value));
  return wrapper;
}

function row(device, now) {
  const tr = el("tr");
  tr.dataset.device = device.id;
  function cell(content, label, className) {
    const td = el("td", null, className);
    if (label) td.dataset.label = label;
    td.append(content);
    tr.append(td);
    return td;
  }
  const button = el("button", null, "name");
  const symbol = el("span", null, "icon");
  symbol.append(icon("server"));
  const text = el("span");
  text.append(el("strong", device.name), el("small", device.cpu_architecture || device.id.slice(0, 8)));
  button.append(symbol, text);
  button.title = device.name + " · " + device.id;
  cell(button);
  cell(badge(device));
  const stats = usage(device, now);
  cell(meter(stats?.cpu, "CPU"), "CPU");
  cell(meter(stats?.ram, "Memory"), "Memory", "ram");
  cell(engines(device), "Engine");
  cell(age(device.last_heartbeat, now), "Seen").title = date(device.last_heartbeat);
  cell(icon("right"));
  return tr;
}

// Keep keyboard focus on the same action when a live list is refreshed.
function replaceList(container, rows) {
  const focused = container.contains(document.activeElement)
    ? document.activeElement.closest("[data-device], [data-id]")?.dataset : null;
  container.replaceChildren(...rows);
  if (focused) {
    const match = rows.find(node => focused.device ? node.dataset.device === focused.device
                                                  : node.dataset.id === focused.id);
    match?.querySelector("button")?.focus({preventScroll: true});
  }
}

export function inventory(devices, now, overview) {
  const query = $("#query").value.trim().toLowerCase();
  const state = $("#status").value.toUpperCase();
  const list = overview ? devices.slice(0, 5) : devices.filter(d =>
    (!state || d.state === state) && [d.name, d.id, d.cpu_architecture, engines(d)]
      .some(value => value?.toLowerCase().includes(query)));
  $("#count").textContent = overview ? devices.length : list.length;
  $("#no-devices").hidden = list.length > 0;
  $("#inventory .table").hidden = !list.length;
  $("#no-devices").textContent = devices.length ? "No devices match these filters."
    : "Enroll your first device to start monitoring resources.";
  replaceList($("#devices-list"), list.map(d => row(d, now)));
}

export function credentials(devices, grants) {
  function item(id, name, description, action) {
    const entry = el("div", null, "credential");
    entry.dataset.id = id;
    const info = el("div");
    info.append(el("strong", name), el("small", description));
    entry.append(info);
    if (action) entry.append(el("button", action, action === "Revoke" ? "danger" : ""));
    return entry;
  }
  const pending = grants.map(g => item(g.id, g.id, "Expires " + date(g.expires_at), "Cancel token"));
  const keys = devices.map(d => {
    const entry = item(d.id, d.name, d.id, d.revoked_at ? "" : "Revoke");
    if (d.revoked_at) entry.append(badge(d));
    return entry;
  });
  replaceList($("#grants"), pending.length ? pending : [el("div", "No pending enrollments", "empty")]);
  replaceList($("#keys"), keys.length ? keys : [el("div", "No enrolled devices", "empty")]);
}

export function details(device, now) {
  const data = el("dl");
  function pair(key, value) {
    const dd = el("dd");
    dd.append(value ?? "—");
    data.append(el("dt", key), dd);
  }
  pair("State", badge(device));
  pair("Worker ID", device.id);
  pair("Enrolled", date(device.enrolled_at));
  if (device.revoked_at) pair("Revoked", date(device.revoked_at));
  pair("Last heartbeat", date(device.last_heartbeat));
  pair("Agent version", device.agent_version);
  pair("Architecture", device.cpu_architecture);
  const profiles = device.execution_profiles;
  pair("Container engine", profiles?.engine || engines(device));
  if (profiles) {
    pair("Rootless", profiles.rootless == null ? "Unknown" : profiles.rootless ? "Yes" : "No");
    pair("Available profiles", profiles.supported.join(", ") || "None");
    pair("Enabled profiles", profiles.effective.join(", ") || "None");
    pair("gVisor", profiles.supported.includes("sandboxed") ? "Verified locally" : "Unavailable");
  } else {
    pair("Execution profiles", "No profile report");
  }
  const r = device.resources;
  if (r) {
    const stats = usage(device, now);
    pair("Host CPU use", stats ? percent(stats.cpu) : "No fresh reading");
    pair("Host memory use", stats ? percent(stats.ram) : "No fresh reading");
    pair("Physical capacity", `${r.cpu_physical} vCPU · ${number(r.memory_physical_mb)} MiB`);
    for (const key of ["contributed", "reserved", "allocatable"]) {
      pair(stateName(key), `${number(r["cpu_" + key])} vCPU · ${number(r["memory_" + key + "_mb"])} MiB`);
    }
  }
  const note = device.state === "HEALTHY" ? "Allocatable capacity is the unreserved contribution."
    : "Ineligible for new work. Last reported limits and outstanding reservations may still be shown.";
  return [data, el("p", note)];
}
