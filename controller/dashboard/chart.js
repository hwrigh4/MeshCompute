// Keep real samples in this tab only. Never bridge gaps in telemetry.
const canvas = document.querySelector("canvas");
const ctx = canvas.getContext("2d");
let samples = [];
let range = 60000;
const series = [["cpu", "#4354e7"], ["ram", "#0cab96"]];
const clock = new Intl.DateTimeFormat(undefined, {
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const percent = value => value == null ? "—" : Math.round(value) + "%";

export function record(time, readings) {
  const count = readings.length;
  const point = {time};
  for (const [key] of series) {
    if (count) point[key] = readings.reduce((n, row) => n + row[key], 0) / count;
    document.querySelector("#" + key + "-usage").textContent = percent(point[key]);
  }
  samples = samples.filter(p => p.time > time - 900000 && p.time < time - 1000);
  samples.push(point);
  document.querySelector("#sample").textContent =
    `Average across ${count} reporting host${count === 1 ? "" : "s"} · Sampled every 5s in this tab`;
  draw();
}

export function clearChart() {
  samples = [];
  ctx.clearRect(0, 0, canvas.width, canvas.height);
}

function draw(pointer) {
  const {clientWidth: w, clientHeight: h} = canvas;
  if (!w || !samples.length) return;
  const scale = window.devicePixelRatio || 1;
  canvas.width = w * scale;
  canvas.height = h * scale;
  ctx.scale(scale, scale);
  const left = 42, right = w - 28, top = 9, base = h - 25;
  const end = samples.at(-1).time;
  const x = t => right - (end - t) / range * (right - left);
  const y = v => base - v / 100 * (base - top);
  const points = [], groups = [];
  let previous;
  for (const p of samples) {
    if (p.time < end - range || p.cpu == null) {
      previous = null;
      continue;
    }
    if (!previous || p.time - previous.time > 9000) groups.push([]);
    groups.at(-1).push(p);
    points.push(p);
    previous = p;
  }
  document.querySelector("#chart-note").hidden = points.length > 0;
  ctx.font = '11px -apple-system, "Segoe UI", sans-serif';
  ctx.textBaseline = "middle";
  ctx.fillStyle = "#71809a";
  ctx.strokeStyle = "#e9edf5";
  for (let n = 0; n <= 100; n += 25) {
    ctx.fillText(n + "%", 0, y(n));
    ctx.beginPath();
    ctx.moveTo(left, y(n));
    ctx.lineTo(right, y(n));
    ctx.stroke();
  }
  const ticks = Math.max(2, Math.min(6, Math.floor((right - left) / 90)));
  ctx.textAlign = "center";
  for (let i = 0; i <= ticks; i++) {
    const time = end - i * range / ticks;
    ctx.fillText(clock.format(time), x(time), h - 6);
  }
  if (!points.length) return;

  for (const [key, color] of series) {
    const gradient = ctx.createLinearGradient(0, top, 0, base);
    gradient.addColorStop(0, color + "3c");
    gradient.addColorStop(1, color + "04");
    ctx.strokeStyle = color;
    ctx.lineWidth = 2.3;
    ctx.lineJoin = "round";
    for (const group of groups) {
      ctx.beginPath();
      for (const p of group) ctx.lineTo(x(p.time), y(p[key]));
      ctx.stroke();
      const last = group.at(-1);
      ctx.lineTo(x(last.time), base);
      ctx.lineTo(x(group[0].time), base);
      ctx.fillStyle = gradient;
      ctx.fill();
      ctx.beginPath();
      ctx.arc(x(last.time), y(last[key]), 3.5, 0, 2 * Math.PI);
      ctx.fillStyle = color;
      ctx.fill();
    }
  }

  if (pointer == null) return;
  const distance = p => Math.abs(x(p.time) - pointer);
  const point = points.reduce((a, b) => distance(a) < distance(b) ? a : b);
  if (distance(point) > 45) return;
  const pos = x(point.time);
  const center = pos + (pos > w - 140 ? -69 : 69);
  ctx.fillStyle = "#202844";
  ctx.fillRect(pos, top, 1, base - top);
  ctx.beginPath();
  ctx.roundRect(center - 59, top, 118, 67, 8);
  ctx.fill();
  ctx.fillStyle = "white";
  ctx.fillText(clock.format(point.time), center, top + 15);
  ctx.fillText("CPU   " + percent(point.cpu), center, top + 34);
  ctx.fillText("Memory   " + percent(point.ram), center, top + 51);
}

new ResizeObserver(() => draw()).observe(canvas);
canvas.onpointermove = event => draw(event.offsetX);
canvas.onpointerleave = () => draw();
for (const button of document.querySelectorAll(".range button")) {
  button.onclick = () => {
    document.querySelector('.range [aria-pressed="true"]').setAttribute("aria-pressed", "false");
    button.setAttribute("aria-pressed", "true");
    range = Number(button.value) * 60000;
    draw();
  };
}
