import {date, el, icon} from "./fleet.js";

const labels = {pause: "Pause", resume: "Resume", drain: "Drain", resources: "Edit limits", "stop-all": "Stop all"};
const outcomes = {
  PENDING: "Waiting for worker",
  SENT: "Awaiting confirmation",
  APPLIED: "Applied",
  REJECTED: "Rejected. Check local settings.",
  FAILED: "Failed. Check the device locally.",
  EXPIRED: "Expired before delivery",
  UNCONFIRMED: "Unconfirmed. Check the device before retrying.",
};

export function controlPanel(device, now, disconnected, choose) {
  const {control, resources, state, last_control: last} = device;
  const busy = ["PENDING", "SENT"].includes(last?.status);
  const panel = el("section", null, "controls");
  panel.setAttribute("aria-label", "Remote controls");
  panel.append(el("h3", "Remote controls"));
  const unavailable = device.revoked_at ? "This credential has been revoked."
    : disconnected ? "Waiting for the controller to reconnect."
    : !device.last_heartbeat ? "Waiting for the first heartbeat."
    : now - Date.parse(device.last_heartbeat) >= 15000 || state === "OFFLINE"
      ? "Waiting for a fresh heartbeat. For immediate control, use the device."
    : !control ? "Start an updated continuous worker with HTTPS or a loopback controller to enable controls."
    : null;

  function action(name, style) {
    const button = el("button", labels[name], style);
    button.dataset.control = name;
    if (name !== "resources") button.prepend(icon(name));
    button.disabled = busy;
    button.onclick = () => choose(name);
    return button;
  }

  if (unavailable) {
    panel.append(el("p", unavailable));
  } else {
    const participation = el("div", null, "participation");
    if (control.local_hold) {
      participation.append(el("p", "Participation is locked locally. Resume on the device to allow remote changes."));
    } else if (["PAUSED", "DRAINING"].includes(state)) {
      participation.append(el("p", "Resume to accept new work within your limits."), action("resume", "primary"));
    } else {
      const buttons = el("div", null, "participation-actions");
      buttons.append(action("pause"), action("drain"));
      participation.append(el("p", "Pause new work or drain the device while the current job finishes."), buttons);
    }
    const limits = el("div", null, "contribution");
    limits.append(el("strong", "Contribution limits"), el("p",
      resources.cpu_contributed + " vCPU · " + resources.memory_contributed_mb.toLocaleString() + " MiB"),
      action("resources"));
    const stop = el("div", null, "reclaim");
    stop.append(el("strong", "Reclaim resources"), el("p", "Interrupt running work and pause this device."), action("stop-all", "danger"));
    panel.append(participation, limits, stop);
  }
  if (last) {
    const outcome = el("div", null, "outcome " + last.status);
    outcome.setAttribute("role", "status");
    outcome.append(el("strong", labels[last.action] + " · " + outcomes[last.status]),
      el("small", "Requested " + date(last.requested_at)));
    panel.append(outcome);
  }
  return panel;
}
