import {clearChart} from "./chart.js";
import {controlPanel} from "./controls.js";
import {$, credentials, date, details, el, icon, inventory, summarize} from "./fleet.js";

const dialog = $("dialog");
const interval = 5000;
let owner, devices, grants, sampleTime, poll, timer, expires, noticeTimer;
let creating = false, failures = 0, writing = false;
let inspected, issued;
let clockOffset = 0;
const now = () => Date.now() + clockOffset;

async function request(path, method = "GET", body, signal = AbortSignal.timeout(12000)) {
  const headers = {"X-MeshCompute-Dashboard": "1"};
  if (owner) headers["X-MeshCompute-Provider"] = owner.id;
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch("/v1/providers/" + path, {
    method, headers, body: JSON.stringify(body), signal,
    credentials: "same-origin", cache: "no-store", redirect: "error",
  });
  if (!response.ok) throw Object.assign(new Error("Request failed"), {status: response.status});
  const time = Date.parse(response.headers.get("Date"));
  if (Number.isFinite(time)) clockOffset = time - Date.now();
  return response.status === 204 ? null : response.json();
}

async function list(path, signal) {
  const items = new Map();
  for (let offset = 0; ; offset += 500) {
    const page = await request(`${path}?limit=500&offset=${offset}`, "GET", undefined, signal);
    for (const item of page) items.set(item.id, item);
    if (page.length < 500) return Array.from(items.values());
  }
}

function mode(register) {
  creating = register;
  const title = creating ? "Create account" : "Sign in";
  $("#login").reset();
  $("#auth-title").textContent = $("#submit span").textContent = title;
  $("#auth-lead").textContent = creating ? "Set up your MeshCompute provider account."
    : "Monitor your devices and manage access.";
  $("#mode").textContent = creating ? "Sign in" : "Create account";
  $(".switch span").textContent = creating ? "Already have an account?" : "New to MeshCompute?";
  $("#password").autocomplete = creating ? "new-password" : "current-password";
  $("#repeat").hidden = $("#password-hint").hidden = $("#name-hint").hidden = !creating;
  $("#confirmation").required = creating;
  $("#auth-error").textContent = "";
  reveal(false);
}

function reveal(show) {
  $("#password").type = show ? "text" : "password";
  $("#reveal").setAttribute("aria-pressed", String(show));
  $("#reveal").setAttribute("aria-label", show ? "Hide password" : "Show password");
}

function stopPolling() {
  clearTimeout(timer);
  poll?.abort();
  poll = null;
}

function signedOut(message = "") {
  stopPolling();
  closeDialog();
  owner = null;
  devices = grants = [];
  failures = 0;
  clearChart();
  $("#console").hidden = true;
  $("#welcome").hidden = false;
  for (const selector of ["#user", "#avatar", "#notice", "#outage", "#devices-list", "#keys", "#grants", "#count",
                           "#breakdown", "#sample", "#health", "#cores", "#memory", "#cpu-usage", "#ram-usage"]) {
    $(selector).replaceChildren();
  }
  $("#sync").title = $("#avatar").title = "";
  $("#cpu-bar").value = $("#ram-bar").value = 0;
  $("#query").value = $("#status").value = "";
  mode(false);
  $("#auth-error").textContent = message;
  document.title = "MeshCompute · Provider console";
}

async function identify() {
  owner = await request("browser-session");
  if (!owner) return signedOut();
  $("#login").reset();
  $("#welcome").hidden = true;
  $("#console").hidden = false;
  $("#user").textContent = $("#avatar").title = owner.username;
  $("#avatar").textContent = owner.username.slice(0, 2).toUpperCase();
  $("#sync").textContent = "Connecting";
  $("#sync").className = "";
  $("#inventory").hidden = $("#summary").hidden = $("#access").hidden = true;
  devices = grants = null;
  navigate();
  refresh();
}

$("#mode").onclick = () => mode(!creating);
$("#reveal").onclick = () => reveal($("#password").type === "password");
$("#username").oninput = () => $("#username").setCustomValidity("");
$("#username").oninvalid = () => {
  if ($("#username").validity.patternMismatch) $("#username").setCustomValidity($("#name-hint").textContent);
};
$("#login").onsubmit = async event => {
  event.preventDefault();
  const username = $("#username").value;
  const password = $("#password").value;
  const error = $("#auth-error");
  if (creating && password !== $("#confirmation").value) {
    error.textContent = "The passwords don’t match.";
    return;
  }
  if ([...password].length < 15 || [...password].length > 256) {
    error.textContent = "Passwords must contain 15–256 characters.";
    return;
  }
  error.textContent = "";
  $("#submit").disabled = $("#mode").disabled = true;
  let registered = false;
  try {
    if (creating) {
      await request("register", "POST", {username, password});
      registered = true;
    }
    await request("browser-session", "POST", {username, password});
    await identify();
  } catch (e) {
    if (registered) mode(false);
    error.textContent = registered ? "Account created. Sign in to continue."
      : e.status === 409 ? "That username is taken. Choose another or sign in."
      : e.status === 401 ? "Check your username and password."
      : e.status === 429 ? "Sign-in is busy. Try again in a moment."
      : e.status === 403 ? "Use HTTPS or open the controller on localhost."
      : "Could not confirm access. Check your connection and sign in again.";
  } finally {
    $("#password").value = $("#confirmation").value = "";
    reveal(false);
    $("#submit").disabled = $("#mode").disabled = false;
  }
};

$("#logout").onclick = async () => {
  stopPolling();
  $("#logout").disabled = true;
  try {
    await request("logout", "POST");
    signedOut();
  } catch (e) {
    if (e.status === 401) signedOut("The session ended or changed in another tab.");
    else {
      $("#sync").textContent = "Updates paused";
      $("#sync").className = "";
      $("#update").disabled = false;
      $("#outage").textContent = "Sign-out could not be confirmed. Retry when connected or clear this site’s cookies.";
    }
  } finally {
    $("#logout").disabled = false;
  }
};

function view() {
  return ({"#devices": "Devices", "#credentials": "Credentials"})[location.hash] || "Fleet overview";
}

function navigate() {
  if (!owner) return;
  if (!writing) closeDialog();
  const title = view();
  document.title = title + " · MeshCompute";
  $("#title").textContent = title;
  for (const a of document.querySelectorAll("nav a")) {
    if (a.hash === (title === "Fleet overview" ? "#overview" : location.hash)) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  render();
}

function render() {
  if (!devices) return;
  const overview = view() === "Fleet overview";
  const access = view() === "Credentials";
  $("#summary").hidden = !overview;
  $("#inventory").hidden = access;
  $("#access").hidden = !access;
  $("#all").hidden = !overview;
  $("#filters").hidden = overview;
  if (access) credentials(devices, grants);
  else inventory(devices, sampleTime, overview);
  if (inspected) showDevice(inspected);
  if (issued && !grants.some(g => g.id === issued)) {
    closeDialog();
    notice("The enrollment token was used, canceled or expired.");
  }
}

async function refresh() {
  if (!owner || poll || writing || document.hidden || $("#logout").disabled) return;
  clearTimeout(timer);
  const controller = new AbortController();
  poll = controller;
  const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
  $("#update").disabled = true;
  try {
    const fleet = await list("devices", signal);
    const pending = await list("enrollments", signal);
    if (controller.signal.aborted) return;
    devices = fleet;
    grants = pending;
    sampleTime = now();
    failures = 0;
    $("#sync").textContent = "Live · 5s";
    $("#sync").className = "live";
    $("#sync").title = "Updated " + date(sampleTime);
    $("#outage").textContent = "";
    render();
    summarize(devices, sampleTime);
  } catch (e) {
    if (controller.signal.aborted) return;
    if (e.status === 401) return signedOut("Your session ended or changed. Sign in again.");
    failures++;
    $("#sync").textContent = "Reconnecting";
    $("#sync").className = "";
    $("#outage").textContent = devices ? `Showing data from ${date(sampleTime)}. Retrying automatically.`
      : "Can’t load your devices. Retrying automatically.";
    if (inspected) showDevice(inspected);
  } finally {
    if (poll === controller) {
      poll = null;
      $("#update").disabled = false;
      timer = setTimeout(refresh, Math.min(60000, interval * 2 ** failures));
    }
  }
}

window.addEventListener("hashchange", navigate);
document.addEventListener("visibilitychange", () => document.hidden ? stopPolling() : refresh());
window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
$("#update").onclick = refresh;
$("#query").oninput = $("#status").onchange = render;

function notice(message) {
  clearTimeout(noticeTimer);
  $("#notice").textContent = message;
  noticeTimer = setTimeout(() => { $("#notice").textContent = ""; }, 5000);
}

function closeDialog() {
  clearTimeout(expires);
  inspected = issued = null;
  dialog.close();
  $("#content").replaceChildren();
  $("#dialog-title").textContent = $("#dialog-error").textContent = "";
  $(".buttons").replaceChildren();
}

function button(label, handler, style) {
  const action = el("button", label, style);
  action.onclick = handler;
  return action;
}

function openDialog(title, content, ...buttons) {
  $("#dialog-title").textContent = title;
  $("#content").replaceChildren(...content);
  $("#dialog-error").textContent = "";
  $(".buttons").replaceChildren(...buttons);
  if (!dialog.open) dialog.showModal();
}

$("#dismiss").onclick = closeDialog;
dialog.oncancel = event => {
  event.preventDefault();
  if (!writing) closeDialog();
};

function showDevice(id) {
  const device = devices.find(d => d.id === id);
  if (!device) return closeDialog();
  const focused = document.activeElement?.dataset.control;
  inspected = id;
  const data = el("div", null, "device-view");
  const info = el("section", null, "device-info");
  info.append(...details(device, sampleTime));
  data.append(controlPanel(device, now(), failures > 0, (action, fields) => {
    if (action === "resources") editLimits(device);
    else if (action === "stop-all") confirmStop(device);
    else sendControl(device, action, fields);
  }), info);
  if ($("#content .device-view")) {
    $("#content").replaceChildren(data);
    if (device.revoked_at) $(".buttons .danger")?.remove();
    if (focused) dialog.querySelector(`[data-control="${focused}"]`)?.focus({preventScroll: true});
    return;
  }
  const buttons = [button("Done", closeDialog)];
  if (!device.revoked_at) buttons.unshift(button("Revoke credential", () => confirmRevoke(id), "danger"));
  openDialog(device.name, [data], ...buttons);
}

function sendControl(device, action, limits = {}) {
  $("#dialog-error").textContent = "";
  change(`devices/${device.id}/controls`, "POST", result => {
    const current = devices.find(d => d.id === device.id);
    if (current) current.last_control = result;
    showDevice(device.id);
  }, {action, version: device.control.version, ...limits});
}

function confirmStop(device) {
  inspected = null;
  const warning = el("p");
  warning.append("Interrupt all MeshCompute work on ", el("strong", device.name), " and pause participation?");
  openDialog("Stop all work?", [
    warning, el("small", device.id),
    el("p", "Interrupted jobs may retry elsewhere. For immediate reclamation, run stop-all on the device."),
  ], button("Cancel", () => showDevice(device.id)), button("Stop all work", () => sendControl(device, "stop-all"), "danger"));
}

function editLimits(device) {
  // Keep the initial version for the full edit. A local change invalidates the form.
  inspected = null;
  const form = $("#limit-fields").content.firstElementChild.cloneNode(true);
  form.querySelector("strong").textContent = device.name;
  const cpu = form.querySelector("#cpu-limit");
  const memory = form.querySelector("#memory-limit");
  cpu.value = device.resources.cpu_contributed;
  cpu.max = device.control.cpu_limit;
  memory.value = device.resources.memory_contributed_mb;
  memory.max = device.control.memory_limit_mb;
  form.querySelector("#cpu-max").textContent = "Maximum " + cpu.max + " vCPU";
  form.querySelector("#memory-max").textContent = "Maximum " + memory.max + " MiB";
  form.onsubmit = event => {
    event.preventDefault();
    sendControl(device, "resources", {cpu: cpu.valueAsNumber, memory_mb: memory.valueAsNumber});
  };
  const save = button("Apply limits", null, "primary");
  save.setAttribute("form", form.id);
  openDialog("Edit contribution limits", [form], button("Cancel", () => showDevice(device.id)), save);
  cpu.focus();
}

// A write may commit even if its response is lost. Never replay it automatically.
async function change(path, method, complete, body) {
  if (writing) return;
  stopPolling();
  writing = true;
  const enabled = dialog.querySelectorAll("button:enabled");
  enabled.forEach(b => b.disabled = true);
  const account = owner;
  try {
    const result = await request(path, method, body);
    if (owner === account && dialog.open) complete(result);
  } catch (e) {
    if (owner !== account) return;
    if (e.status === 401) return signedOut("Your session ended or changed. Sign in again.");
    if (path.endsWith("/controls")) {
      showDevice(path.split("/")[1]);
      $("#dialog-error").textContent = e.status === 409
        ? "Request declined. Check the latest device state and local limits."
        : e.status === 422 ? "Check the CPU and memory limits."
        : "Request unconfirmed. Check the last request and device state before retrying.";
      $("#dialog-error").scrollIntoView({block: "nearest"});
      return;
    }
    if (path === "password") {
      $("#dialog-error").textContent = e.status === 403 ? "Check your current password."
        : e.status === 422 ? "Choose a different password of 15–256 characters."
        : e.status === 429 ? "Password verification is busy. Try again shortly."
        : "Could not confirm the change. Check your connection and try signing in with your new password.";
      $("#current").value = "";
      return;
    }
    closeDialog();
    notice(e.status === 404 ? "Already used, canceled or removed. Check the updated list."
      : "Could not confirm the change. Check Credentials before retrying.");
  } finally {
    writing = false;
    enabled.forEach(b => b.disabled = false);
    refresh();
  }
}

$("#password-change").onclick = () => {
  const form = $("#password-fields").content.firstElementChild.cloneNode(true);
  form.querySelector("[autocomplete=username]").value = owner.username;
  const save = button("Save password", null, "primary");
  save.setAttribute("form", form.id);
  form.onsubmit = event => {
    event.preventDefault();
    const password = $("#new").value;
    if (password !== $("#confirm").value) {
      $("#dialog-error").textContent = "The new passwords don’t match.";
      return;
    }
    change("password", "POST", () => {
      signedOut();
      notice("Password changed. Sign in again.");
    }, {current_password: $("#current").value, new_password: password});
  };
  openDialog("Change password", [form], button("Cancel", closeDialog), save);
  $("#current").focus();
};

function confirmRevoke(id) {
  const device = devices.find(d => d.id === id);
  inspected = null;
  const warning = el("p");
  warning.append("Permanently revoke access for ", el("strong", device.name), "?");
  openDialog("Revoke device credential?", [
    warning, el("small", id),
    el("p", "An offline worker may keep running until its lease expires. For planned retirement, run mesh-service stop-all on the device first."),
    el("p", "To contribute again, this device will need a new enrollment."),
  ], button("Keep credential", closeDialog), button("Revoke permanently", () =>
    change(`devices/${id}/revoke`, "POST", () => {
      closeDialog();
      notice("Device credential revoked.");
    }), "danger"));
}

function confirmCancel(id) {
  openDialog("Cancel enrollment token?", [
    el("p", "This token will no longer be accepted for enrollment or linking."), el("small", id),
  ], button("Keep token", closeDialog), button("Cancel token", () =>
    change("enrollments/" + id, "DELETE", () => {
      closeDialog();
      notice("Enrollment token canceled.");
    }), "danger"));
}

function showToken(grant) {
  issued = grant.id;
  const field = el("input");
  field.readOnly = true;
  field.value = grant.token;
  field.setAttribute("aria-label", "One-time enrollment token");
  const copy = button("Copy token", async () => {
    try {
      await navigator.clipboard.writeText(field.value);
      copy.textContent = "Copied";
    } catch {
      field.select();
      $("#dialog-error").textContent = "Copy the selected token manually.";
    }
  }, "primary");
  copy.prepend(icon("copy"));
  openDialog("One-time enrollment token", [
    el("p", "Copy this token now. You won’t be able to reveal it again."), field,
    el("p", "Paste it only at the launcher’s hidden prompt. Keep it out of commands, chat and logs."),
    el("small", "Expires " + date(grant.expires_at)), el("small", "Enrollment ID · " + grant.id),
  ], button("Done", closeDialog), copy);
  expires = setTimeout(() => {
    closeDialog();
    notice("Enrollment token expired.");
  }, Math.max(0, Date.parse(grant.expires_at) - now()));
}

$("#enroll").onclick = () => {
  const instructions = el("p");
  instructions.append("On the device, run ", el("code", "mesh-service install --enroll NAME"),
    " with your platform’s controller and runtime options. For an existing unowned worker, run ",
    el("code", "mesh-service link"), ".");
  const examples = el("a", "Installation examples for Linux, macOS and Windows", "link");
  examples.href = "https://github.com/hwrigh4/MeshCompute/blob/master/docs/installers.md#install-and-enroll";
  examples.target = "_blank";
  examples.rel = "noopener noreferrer";
  openDialog("Enroll a device", [
    el("p", "Create a single-use token to connect one device to this account. It expires in ten minutes."),
    instructions, el("small", "Controller · " + location.origin), examples,
  ], button("Cancel", closeDialog), button("Create token", () =>
    change("enrollments", "POST", showToken), "primary"));
};

$("#devices-list").onclick = event => {
  const row = event.target.closest("[data-device]");
  if (row) showDevice(row.dataset.device);
};
for (const [selector, handler] of [["#keys", confirmRevoke], ["#grants", confirmCancel]]) {
  $(selector).onclick = event => {
    const target = event.target.closest("button");
    if (target) handler(target.closest("[data-id]").dataset.id);
  };
}

if (location.protocol !== "https:" && !["localhost", "127.0.0.1", "[::1]"].includes(location.hostname)) {
  signedOut("Open this controller over HTTPS or on localhost to sign in.");
  $("#submit").disabled = $("#mode").disabled = true;
} else {
  identify().catch(e => signedOut(e.status === 401 ? "" : "Could not check your session. Try signing in."));
}
