const boot = window.SOLFLEET_BOOT || {};
const tokenKey = "solfleet-token";
if (boot.demoToken) sessionStorage.setItem(tokenKey, boot.demoToken);

const $ = (id) => document.getElementById(id);
let thresholdsReady = false;
let setupReady = false;
let lastNotice = "";

function token() {
  return sessionStorage.getItem(tokenKey) || "";
}

function coins(amount, unit) {
  if (amount == null || Number.isNaN(amount)) return "—";
  const abs = Math.abs(amount);
  const digits = abs === 0 ? 0 : abs >= 100 ? 2 : abs >= 1 ? 4 : 6;
  const text = amount.toLocaleString("en-AU", { minimumFractionDigits: 0, maximumFractionDigits: digits });
  return text + " " + unit;
}

function watts(value) {
  if (value == null || Number.isNaN(value)) return "—";
  const sign = value < 0 ? "−" : "";
  const abs = Math.abs(value);
  if (abs >= 1000) return sign + (abs / 1000).toFixed(2) + " kW";
  return sign + Math.round(abs) + " W";
}

function rate(value, unit) {
  if (value == null) return "—";
  if (unit === "H/s" && value >= 1000) return (value / 1000).toFixed(2) + " kH/s";
  if (value >= 100) return value.toFixed(0) + " " + unit;
  if (value >= 10) return value.toFixed(1) + " " + unit;
  return value.toFixed(2) + " " + unit;
}

function sydney(iso) {
  const date = iso ? new Date(iso) : new Date();
  return new Intl.DateTimeFormat("en-AU", {
    timeZone: "Australia/Sydney",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function age(seconds) {
  if (seconds == null) return "not seen";
  if (seconds < 5) return "just now";
  if (seconds < 90) return Math.round(seconds) + "s ago";
  return Math.round(seconds / 60) + " min ago";
}

async function api(path, body, retry) {
  const headers = { "Content-Type": "application/json" };
  if (token()) headers.Authorization = "Bearer " + token();
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (response.status === 401 && !retry) {
    const entered = window.prompt("Fleet token");
    if (entered) {
      sessionStorage.setItem(tokenKey, entered.trim());
      return api(path, body, true);
    }
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(payload.detail || "Request failed");
  }
  return payload;
}

function setNotice(text) {
  const node = $("notice");
  if (!text) {
    node.hidden = true;
    return;
  }
  if (text === lastNotice) return;
  lastNotice = text;
  node.hidden = false;
  node.textContent = text;
}

function drawChart(samples, start, stop) {
  const canvas = $("chart");
  const dpr = window.devicePixelRatio || 1;
  const width = canvas.clientWidth || 640;
  const height = canvas.clientHeight || 140;
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  const pen = canvas.getContext("2d");
  pen.setTransform(dpr, 0, 0, dpr, 0, 0);
  pen.clearRect(0, 0, width, height);
  const values = samples.map((sample) => sample.surplus).filter((value) => value != null);
  if (!values.length) return;
  const marks = values.concat([start || 0, stop || 0, 0]);
  let min = Math.min(...marks);
  let max = Math.max(...marks);
  if (min === max) max = min + 1;
  const pad = 8;
  const x = (index) => pad + (index / Math.max(1, samples.length - 1)) * (width - pad * 2);
  const y = (value) => height - pad - ((value - min) / (max - min)) * (height - pad * 2);
  const line = (value, color) => {
    pen.strokeStyle = color;
    pen.lineWidth = 1;
    pen.beginPath();
    pen.moveTo(pad, y(value));
    pen.lineTo(width - pad, y(value));
    pen.stroke();
  };
  line(0, "rgba(244,239,230,0.18)");
  if (start != null) line(start, "rgba(198,224,138,0.7)");
  if (stop != null) line(stop, "rgba(227,139,115,0.7)");
  pen.beginPath();
  samples.forEach((sample, index) => {
    const value = sample.surplus == null ? 0 : sample.surplus;
    if (index === 0) pen.moveTo(x(index), y(value));
    else pen.lineTo(x(index), y(value));
  });
  pen.strokeStyle = "#f0a202";
  pen.lineWidth = 2;
  pen.stroke();
}

function renderMix(readings) {
  const mix = $("mix");
  mix.replaceChildren();
  for (const [label, value, kind] of [
    ["Generation", readings.solar_watts, "w"],
    ["House", readings.house_watts, "w"],
    ["Battery", readings.battery_soc, "pct"],
  ]) {
    const wrap = document.createElement("div");
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.textContent = kind === "pct" ? (value == null ? "—" : Math.round(value) + "%") : watts(value);
    wrap.append(dt, dd);
    mix.append(wrap);
  }
}

function workloadList(items, empty) {
  const list = document.createElement("ul");
  list.className = "loads";
  if (!items.length) {
    const li = document.createElement("li");
    li.textContent = empty;
    list.append(li);
    return list;
  }
  for (const item of items) {
    const li = document.createElement("li");
    const left = document.createElement("span");
    left.textContent = item.coin + " · " + item.algorithm;
    const right = document.createElement("span");
    right.textContent = rate(item.hashrate, item.unit);
    const device = document.createElement("small");
    device.textContent = item.device || "";
    left.append(document.createElement("br"), device);
    li.append(left, right);
    list.append(li);
  }
  return list;
}

function renderBalances(rows, serverTime) {
  const root = $("balances");
  root.replaceChildren();
  const checked = rows.find((row) => row.checked_at);
  $("balance-note").textContent = checked
    ? "Checked " + sydney(checked.checked_at)
    : "Not checked yet";
  for (const row of rows) {
    const card = document.createElement("article");
    card.className = "bay";
    const title = document.createElement("h3");
    title.textContent = row.coin_name;
    const figure = document.createElement("p");
    figure.className = "balance-figure";
    if (row.wallet_status === "ok") figure.textContent = coins(row.wallet_amount, row.unit);
    else if (row.wallet_status === "private") figure.textContent = "Hidden";
    else figure.textContent = "—";
    const wallet = document.createElement("p");
    wallet.className = "hardware";
    wallet.textContent = row.wallet_detail || "";
    const pool = document.createElement("p");
    pool.className = "hardware";
    if (row.pool_status === "ok") {
      pool.textContent = "Unpaid at the pool: " + coins(row.pool_amount, row.unit);
    } else if (row.pool_detail && row.pool_detail !== row.wallet_detail) {
      pool.textContent = row.pool_detail;
    }
    card.append(title, figure, wallet);
    if (pool.textContent) card.append(pool);
    root.append(card);
  }
  if (serverTime && !checked) $("balance-note").textContent = "Not checked yet";
}

function renderMachine(machine) {
  const card = document.createElement("article");
  card.className = "bay " + machine.presence;
  const top = document.createElement("div");
  top.className = "bay-top";
  const title = document.createElement("div");
  const name = document.createElement("h3");
  name.textContent = machine.name;
  const id = document.createElement("p");
  id.className = "hardware";
  id.textContent = machine.machine_id;
  title.append(name, id);
  const presence = document.createElement("p");
  presence.className = "presence";
  const lamp = document.createElement("span");
  lamp.className = "lamp";
  const label = document.createElement("span");
  const badges = [machine.presence];
  if (machine.projected) badges.push("projected");
  if (machine.simulated) badges.push("simulated");
  if (machine.shutdown_requested) badges.push("shutdown");
  label.textContent = badges.join(" · ");
  presence.append(lamp, label);
  top.append(title, presence);

  const hardware = document.createElement("p");
  hardware.className = "hardware";
  hardware.textContent = machine.hardware_summary;

  const summary = document.createElement("p");
  summary.className = "summary";
  summary.textContent = machine.selection_summary;

  const running = machine.presence === "mining" ? machine.workloads : [];
  const ready = machine.presence === "mining" ? [] : (machine.planned_workloads || []);
  const loads = workloadList(
    running.length ? running : ready,
    machine.presence === "offline" ? "Nothing reported yet." : "Idle."
  );

  const meta = document.createElement("p");
  meta.className = "meta";
  const temps = machine.temps || {};
  const gpu = (temps.gpus || []).map((value) => Math.round(value) + "°C").join(", ");
  meta.textContent = [
    temps.cpu_c != null ? "CPU " + Math.round(temps.cpu_c) + "°C" : null,
    gpu ? "GPU " + gpu : null,
    machine.nominal_watts ? Math.round(machine.nominal_watts) + " W reserved" : null,
    age(machine.last_seen_age_seconds),
  ].filter(Boolean).join("  ·  ");

  card.append(top, hardware, summary);
  if (machine.setup && machine.setup.summary) {
    const setup = document.createElement("p");
    setup.className = "hardware";
    setup.textContent = machine.setup.summary;
    card.append(setup);
  }
  if (machine.presence !== "mining" && ready.length) {
    const would = document.createElement("p");
    would.className = "hardware";
    would.textContent = machine.presence === "offline"
      ? "Would run after it wakes, if mining is permitted"
      : "Would run when mining is permitted";
    card.append(would);
  }
  card.append(loads, meta);
  if (machine.error) {
    const error = document.createElement("p");
    error.className = "error-line";
    error.textContent = machine.error;
    card.append(error);
  }
  if (machine.selection_notes && machine.selection_notes.length) {
    const details = document.createElement("details");
    details.className = "notes";
    const summaryNode = document.createElement("summary");
    summaryNode.textContent = "Why this workload";
    details.append(summaryNode);
    for (const note of machine.selection_notes.slice(0, 8)) {
      const line = document.createElement("p");
      line.textContent = note;
      details.append(line);
    }
    card.append(details);
  }

  const actions = document.createElement("div");
  actions.className = "actions";
  for (const [action, text] of [
    ["follow", "Follow surplus"],
    ["allow", "Force on"],
    ["deny", "Hold"],
    ["wake", "Wake"],
    ["shutdown", "Shut down"],
  ]) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.action = action;
    button.dataset.id = machine.machine_id;
    button.textContent = text;
    if ((action === "wake" && !machine.mac) || (action === "follow" && machine.override === "follow" && !machine.shutdown_requested)) {
      if (action === "wake" && !machine.mac) button.disabled = true;
    }
    actions.append(button);
  }
  card.append(actions);
  return card;
}

function render(data) {
  const readings = data.readings;
  const policy = data.policy;
  $("source").textContent = readings.source + (readings.scenario && readings.scenario !== "sensors" ? " · " + readings.scenario : "");
  $("surplus-figure").textContent = watts(readings.surplus_watts);
  const surplus = readings.surplus_watts;
  $("surplus-caption").textContent = surplus == null
    ? "No surplus reading"
    : surplus >= 0 ? "Leaving the house" : "Drawing from the grid";
  renderMix(readings);
  const thresholds = data.controls.thresholds;
  drawChart(data.samples || [], thresholds.start_surplus_watts, thresholds.stop_surplus_watts);

  const hold = $("hold");
  if (policy.arming && policy.hold_required > 0) {
    hold.hidden = false;
    const pct = Math.max(0, Math.min(100, (policy.hold_elapsed / policy.hold_required) * 100));
    $("hold-fill").style.width = pct + "%";
    $("hold-label").textContent = (policy.arming === "start" ? "Arming start" : "Arming stop");
  } else {
    hold.hidden = true;
  }

  const pill = $("pill");
  pill.className = "pill " + (policy.arming ? "wait" : policy.allowed ? "on" : "off");
  pill.textContent = policy.arming ? "Holding" : policy.allowed ? "Permitted" : "Off";
  $("reason").textContent = policy.reason;
  const cap = data.fleet.cap_watts;
  $("fleet-power").textContent = cap
    ? "Reserved " + watts(data.fleet.reserved_watts) + " of " + watts(cap)
    : "Reserved " + watts(data.fleet.reserved_watts) + ". No fleet cap.";
  $("catalog-note").textContent = "Reward table " + data.catalog.as_of + ". " + data.catalog.note;

  const banner = $("banner");
  if (data.controls.demo) {
    banner.hidden = false;
    banner.textContent = "Shed, Garage, and Loft are projections from the selector. A controller on this computer can report in as Bench.";
  } else {
    banner.hidden = true;
  }

  document.querySelector(".controls").hidden = !data.controls.scenarios;
  document.querySelectorAll("#scenarios button").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.scenario === readings.scenario));
  });
  $("manual").hidden = readings.scenario !== "manual";

  renderBalances(data.balances || [], data.server_time);

  const counts = { mining: 0, idle: 0, offline: 0, error: 0, paused: 0 };
  for (const machine of data.machines) counts[machine.presence] = (counts[machine.presence] || 0) + 1;
  $("counts").textContent = [
    counts.mining ? counts.mining + " mining" : null,
    counts.idle ? counts.idle + " idle" : null,
    counts.paused ? counts.paused + " paused" : null,
    counts.offline ? counts.offline + " offline" : null,
    counts.error ? counts.error + " error" : null,
  ].filter(Boolean).join(" · ") || "No machines yet";

  const bay = $("machines");
  bay.replaceChildren();
  if (!data.machines.length) {
    const empty = document.createElement("p");
    empty.className = "hardware";
    empty.textContent = "No miners have reported in. Provision a PC, or register one here.";
    bay.append(empty);
  } else {
    for (const machine of data.machines) bay.append(renderMachine(machine));
  }

  const events = $("events");
  events.replaceChildren();
  for (const event of data.events || []) {
    const li = document.createElement("li");
    const time = document.createElement("time");
    time.textContent = sydney(event.t);
    time.dateTime = event.t;
    const text = document.createElement("span");
    text.textContent = event.message;
    li.append(time, text);
    events.append(li);
  }

  const setup = data.client_setup;
  if (!setupReady && setup) {
    const form = $("client-setup");
    form.pool_xmr.value = setup.pools.XMR || "";
    form.pool_rvn.value = setup.pools.RVN || "";
    form.pool_erg.value = setup.pools.ERG || "";
    form.reserve_cores.value = setup.reserve_cores;
    form.cpu_temp_c.value = setup.cpu_temp_c;
    form.gpu_temp_c.value = setup.gpu_temp_c;
    form.resume_margin_c.value = setup.resume_margin_c;
    form.client_poll_seconds.value = setup.client_poll_seconds;
    form.cpu_enabled.checked = setup.cpu_enabled;
    form.gpu_enabled.checked = setup.gpu_enabled;
    form.allow_concurrent_cpu_gpu.checked = setup.allow_concurrent_cpu_gpu;
    const names = { XMR: "Monero", RVN: "Ravencoin", ERG: "Ergo" };
    const set = Object.entries(setup.wallets_set || []).filter(([, on]) => on).map(([coin]) => names[coin] || coin);
    $("wallet-state").textContent = set.length ? "Saved in the app: " + set.join(", ") + "." : "No wallets saved yet.";
    setupReady = true;
  }

  if (!thresholdsReady && thresholds) {
    const form = $("policy");
    for (const [name, value] of Object.entries(thresholds)) {
      const input = form.elements[name];
      if (!input) continue;
      if (input.type === "checkbox") input.checked = Boolean(value);
      else input.value = value == null ? (name === "min_battery_soc" ? -1 : 0) : value;
    }
    thresholdsReady = true;
  }
  $("clock").textContent = sydney();
  setNotice("");
}

async function refresh() {
  try {
    const data = await api("api/overview");
    render(data);
  } catch (error) {
    setNotice(error.message || "The orchestrator is not responding.");
  }
}

$("scenarios").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-scenario]");
  if (!button) return;
  const name = button.dataset.scenario;
  try {
    if (name === "manual") {
      await api("api/scenario", {
        name,
        solar_watts: Number($("solar-w").value),
        house_watts: Number($("house-w").value),
        battery_soc: Number($("battery").value),
      });
    } else {
      await api("api/scenario", { name });
    }
    await refresh();
  } catch (error) {
    setNotice(error.message);
  }
});

$("manual").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("api/scenario", {
      name: "manual",
      solar_watts: Number($("solar-w").value),
      house_watts: Number($("house-w").value),
      battery_soc: Number($("battery").value),
    });
    await refresh();
  } catch (error) {
    setNotice(error.message);
  }
});

$("client-setup").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const wallets = {};
  if (form.wallet_xmr.value.trim()) wallets.XMR = form.wallet_xmr.value.trim();
  if (form.wallet_rvn.value.trim()) wallets.RVN = form.wallet_rvn.value.trim();
  if (form.wallet_erg.value.trim()) wallets.ERG = form.wallet_erg.value.trim();
  const body = {
    wallets,
    pools: {
      XMR: form.pool_xmr.value.trim(),
      RVN: form.pool_rvn.value.trim(),
      ERG: form.pool_erg.value.trim(),
    },
    reserve_cores: Number(form.reserve_cores.value),
    cpu_temp_c: Number(form.cpu_temp_c.value),
    gpu_temp_c: Number(form.gpu_temp_c.value),
    resume_margin_c: Number(form.resume_margin_c.value),
    client_poll_seconds: Number(form.client_poll_seconds.value),
    cpu_enabled: form.cpu_enabled.checked,
    gpu_enabled: form.gpu_enabled.checked,
    allow_concurrent_cpu_gpu: form.allow_concurrent_cpu_gpu.checked,
  };
  try {
    await api("api/client-setup", body);
    form.wallet_xmr.value = "";
    form.wallet_rvn.value = "";
    form.wallet_erg.value = "";
    setupReady = false;
    await refresh();
  } catch (error) {
    setNotice(error.message);
  }
});

$("policy").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const body = {
    start_surplus_watts: Number(form.start_surplus_watts.value),
    stop_surplus_watts: Number(form.stop_surplus_watts.value),
    start_delay_seconds: Number(form.start_delay_seconds.value),
    stop_delay_seconds: Number(form.stop_delay_seconds.value),
    min_battery_soc: Number(form.min_battery_soc.value),
    fleet_power_cap_watts: Number(form.fleet_power_cap_watts.value),
    shutdown_when_revoked: form.shutdown_when_revoked.checked,
    idle_before_shutdown_seconds: Number(form.idle_before_shutdown_seconds.value),
  };
  try {
    await api("api/policy", body);
    thresholdsReady = false;
    await refresh();
  } catch (error) {
    setNotice(error.message);
  }
});

$("machines").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  const id = button.dataset.id;
  const action = button.dataset.action;
  try {
    if (action === "wake") await api("api/machines/" + id + "/wake", {});
    else if (action === "shutdown") await api("api/machines/" + id + "/shutdown", {});
    else await api("api/machines/" + id + "/override", { mode: action });
    await refresh();
  } catch (error) {
    setNotice(error.message);
  }
});

const flashForm = $("flash-plan");
const savedUrl = sessionStorage.getItem("solfleet-orchestrator-url");
if (savedUrl) flashForm.orchestrator_url.value = savedUrl;
else if (location.port === "8741") flashForm.orchestrator_url.value = location.origin;

flashForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const body = {
    machine_id: form.machine_id.value.trim(),
    hostname: form.hostname.value.trim(),
    orchestrator_url: form.orchestrator_url.value.trim(),
    admin_user: form.admin_user.value.trim() || "admin",
    nominal_watts: Number(form.nominal_watts.value),
    priority: Number(form.priority.value),
    mac: form.mac.value.trim(),
    ssh_public_key: form.ssh_public_key.value.trim(),
  };
  const headers = { "Content-Type": "application/json" };
  if (token()) headers.Authorization = "Bearer " + token();
  try {
    let response = await fetch("api/flash-plan", { method: "POST", headers, body: JSON.stringify(body) });
    if (response.status === 401) {
      const entered = window.prompt("Fleet token");
      if (!entered) throw new Error("Token refused.");
      sessionStorage.setItem(tokenKey, entered.trim());
      headers.Authorization = "Bearer " + entered.trim();
      response = await fetch("api/flash-plan", { method: "POST", headers, body: JSON.stringify(body) });
    }
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.detail || "Could not build the flash plan.");
    }
    const blob = await response.blob();
    const disposition = response.headers.get("Content-Disposition") || "";
    const match = disposition.match(/filename="([^"]+)"/);
    const link = document.createElement("a");
    const objectUrl = URL.createObjectURL(blob);
    link.href = objectUrl;
    link.download = match ? match[1] : "solfleet-flash.zip";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 2000);
    sessionStorage.setItem("solfleet-orchestrator-url", body.orchestrator_url);
    $("flash-note").textContent = "The archive is downloading. Read FLASH_PLAN.md before you boot anything. The console password is in initial-admin-password.txt.";
    await refresh();
  } catch (error) {
    setNotice(error.message);
  }
});

$("add-machine").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  try {
    await api("api/machines", {
      machine_id: form.machine_id.value.trim(),
      name: form.name.value.trim() || form.machine_id.value.trim(),
      mac: form.mac.value.trim() || null,
      nominal_watts: Number(form.nominal_watts.value),
      priority: Number(form.priority.value),
      wake_on_permit: true,
    });
    form.reset();
    await refresh();
  } catch (error) {
    setNotice(error.message);
  }
});

refresh();
setInterval(refresh, 2000);
setInterval(() => { $("clock").textContent = sydney(); }, 1000);
