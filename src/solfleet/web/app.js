const boot = window.SOLFLEET_BOOT || {};
const tokenKey = "solfleet-token";
if (boot.demoToken) sessionStorage.setItem(tokenKey, boot.demoToken);

const $ = (id) => document.getElementById(id);
let thresholdsReady = false;
let setupReady = false;
let lastNotice = "";
const earnSamples = [];
const EARN_SAMPLES = 10;
const RUN_HOURS = 8;

function token() {
  return sessionStorage.getItem(tokenKey) || "";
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
  if (response.status === 401 && !retry && token()) {
    sessionStorage.removeItem(tokenKey);
    return api(path, body, true);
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

function workloadList(items, empty, live) {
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
    right.textContent = item.source === "miner" && item.hashrate != null
      ? rate(item.hashrate, item.unit)
      : live ? (item.detail || "No rate yet") : "";
    const device = document.createElement("small");
    device.textContent = item.device || "";
    left.append(document.createElement("br"), device);
    li.append(left, right);
    list.append(li);
  }
  return list;
}

const HASH_SCALE = { "H/s": 1, "kH/s": 1e3, "MH/s": 1e6, "GH/s": 1e9 };

function hashesPerSecond(value, unit) {
  const scale = HASH_SCALE[unit];
  if (scale == null || value == null || Number.isNaN(Number(value))) return null;
  return Number(value) * scale;
}

function catalogHashes(unit) {
  return HASH_SCALE[unit] || null;
}

function renderEarn(machines, catalog) {
  const rewards = new Map();
  for (const row of (catalog && catalog.rewards) || []) {
    rewards.set(row.coin, row);
  }
  const totals = new Map();
  for (const machine of machines) {
    if (machine.presence !== "mining") continue;
    for (const item of machine.workloads || []) {
      if (item.source !== "miner" || item.hashrate == null) continue;
      const hashes = hashesPerSecond(item.hashrate, item.unit);
      if (hashes == null) continue;
      totals.set(item.coin, (totals.get(item.coin) || 0) + hashes);
    }
  }
  if (!totals.size) {
    earnSamples.length = 0;
  } else {
    earnSamples.push(totals);
    while (earnSamples.length > EARN_SAMPLES) earnSamples.shift();
  }

  const coins = new Set();
  for (const sample of earnSamples) {
    for (const coin of sample.keys()) coins.add(coin);
  }

  let usd = 0;
  let priced = false;
  for (const coin of coins) {
    const reward = rewards.get(coin);
    const unitHashes = reward ? catalogHashes(reward.hashrate_unit) : null;
    if (!reward || !unitHashes || !earnSamples.length) continue;
    let sum = 0;
    for (const sample of earnSamples) sum += sample.get(coin) || 0;
    const average = sum / earnSamples.length;
    if (average <= 0) continue;
    usd += (average / unitHashes) * Number(reward.usd_per_unit_per_day) * (RUN_HOURS / 24);
    priced = true;
  }
  $("earn").textContent = priced ? "$" + usd.toFixed(2) + "/day" : "—";
  $("earn-note").textContent = priced
    ? "8 hours a day, from the last 10 reported hashrates"
    : "A dollar estimate appears after a miner reports a rate.";
}

function renderHashrates(machines) {
  const root = $("hashrates");
  root.replaceChildren();
  const totals = new Map();
  let mining = false;
  let waiting = false;
  for (const machine of machines) {
    if (machine.presence !== "mining") continue;
    mining = true;
    for (const item of machine.workloads || []) {
      if (item.source !== "miner" || item.hashrate == null || Number.isNaN(item.hashrate)) {
        waiting = true;
        continue;
      }
      const key = (item.coin || "") + "\n" + (item.unit || "");
      const current = totals.get(key) || {
        coin: item.coin_name || item.coin || "Unknown",
        algorithm: item.algorithm || "",
        unit: item.unit || "",
        hashrate: 0,
        machines: 0,
      };
      current.hashrate += Number(item.hashrate);
      current.machines += 1;
      totals.set(key, current);
    }
  }
  const rows = [...totals.values()];
  if (!rows.length) {
    $("hashrate-note").textContent = mining
      ? "The miner has not reported a rate."
      : "Nothing is mining.";
    const empty = document.createElement("p");
    empty.className = "hardware";
    empty.textContent = mining
      ? "A rate appears here only after the miner reports it."
      : "Hashrate appears here while a machine is mining.";
    root.append(empty);
    return;
  }
  $("hashrate-note").textContent = waiting
    ? "Reported by the miners. A machine with no rate yet is left out."
    : "Reported by the miners";
  for (const row of rows) {
    const card = document.createElement("article");
    card.className = "bay mining";
    const title = document.createElement("h3");
    title.textContent = row.coin;
    const figure = document.createElement("p");
    figure.className = "hashrate-figure";
    figure.textContent = rate(row.hashrate, row.unit);
    const detail = document.createElement("p");
    detail.className = "hardware";
    const count = row.machines === 1 ? "1 machine" : row.machines + " machines";
    detail.textContent = [row.algorithm, count].filter(Boolean).join(" · ");
    card.append(title, figure, detail);
    root.append(card);
  }
}

function amountText(value, unit) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  const digits = unit === "XMR" ? 6 : 2;
  return Number(value).toLocaleString("en-AU", { maximumFractionDigits: digits }) + " " + unit;
}

function renderPool(rows) {
  const root = $("pool-progress");
  root.replaceChildren();
  if (!rows.length) {
    const empty = document.createElement("p");
    empty.className = "hardware";
    empty.textContent = "Pool balances appear after a wallet is saved.";
    root.append(empty);
    return;
  }
  for (const row of rows) {
    const item = document.createElement("article");
    item.className = "pool-row";
    const top = document.createElement("div");
    top.className = "pool-top";
    const name = document.createElement("span");
    name.textContent = row.coin_name || row.coin;
    const figure = document.createElement("span");
    figure.className = "pool-figure";
    const unpaid = row.pool_status === "ok" ? row.pool_amount : null;
    const target = row.payout_at;
    if (unpaid != null && target) {
      figure.textContent = amountText(unpaid, row.unit) + " of " + amountText(target, row.unit);
    } else if (unpaid != null) {
      figure.textContent = amountText(unpaid, row.unit) + " unpaid";
    } else {
      figure.textContent = row.pool_detail || "Checking the pool.";
    }
    top.append(name, figure);
    item.append(top);
    if (unpaid != null && target) {
      const bar = document.createElement("div");
      bar.className = "pool-bar";
      bar.setAttribute("role", "progressbar");
      bar.setAttribute("aria-label", (row.coin_name || row.coin) + " payout progress");
      const share = Math.max(0, Math.min(100, (Number(unpaid) / Number(target)) * 100));
      bar.setAttribute("aria-valuemin", "0");
      bar.setAttribute("aria-valuemax", "100");
      bar.setAttribute("aria-valuenow", String(Math.round(share)));
      const fill = document.createElement("span");
      fill.style.width = share + "%";
      bar.append(fill);
      item.append(bar);
    }
    const meta = document.createElement("p");
    meta.className = "pool-meta";
    const bits = [];
    if (unpaid != null && target && Number(unpaid) >= Number(target)) bits.push("Payout due");
    if (row.wallet_status === "ok" && row.wallet_amount != null) {
      bits.push("Wallet " + amountText(row.wallet_amount, row.unit));
    } else if (row.wallet_status === "private") {
      bits.push("Wallet balance stays private");
    }
    meta.textContent = bits.join(" · ");
    if (meta.textContent) item.append(meta);
    if (row.pool_page) {
      const link = document.createElement("a");
      link.className = "pool-link";
      link.href = row.pool_page;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = row.coin === "ZANO" ? "Open the LuckyPool account" : "Open the 2Miners account";
      item.append(link);
    }
    root.append(item);
  }
}

function installMessages(installs) {
  const labels = {
    runtime: ["Installing the GPU runtime.", "The GPU runtime install failed."],
    miners: ["Installing the miner programs.", "The miner program install failed."],
    update: ["Updating the controller.", "The controller update failed."],
  };
  const lines = [];
  for (const [name, pair] of Object.entries(labels)) {
    const state = installs && installs[name];
    if (state === "running") lines.push({ running: true, text: pair[0] });
    if (state === "failed") lines.push({ running: false, text: pair[1] });
  }
  return lines;
}

function logLines(row) {
  return (row.lines || []).join("\n");
}

function logCopyText(panel) {
  const blocks = [];
  for (const pre of panel.querySelectorAll("pre")) {
    const title = pre.previousElementSibling;
    const name = title && title.classList.contains("miner-log-title") ? title.textContent : "Miner";
    blocks.push(name + "\n" + pre.textContent);
  }
  return blocks.join("\n\n");
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.left = "-9999px";
  document.body.append(area);
  area.select();
  document.execCommand("copy");
  area.remove();
}

function syncMinerLog(panel, logs) {
  const pres = [...panel.querySelectorAll("pre")];
  if (pres.length !== logs.length) return false;
  logs.forEach((row, index) => {
    const pre = pres[index];
    const title = pre.previousElementSibling;
    if (title && title.classList.contains("miner-log-title")) {
      title.textContent = row.coin_name || row.coin || "Miner";
    }
    const next = logLines(row);
    if (pre.textContent !== next) pre.textContent = next;
  });
  return true;
}

function renderMachine(machine, openLogs) {
  const card = document.createElement("article");
  card.className = "bay " + machine.presence;
  const top = document.createElement("div");
  top.className = "bay-top";
  const title = document.createElement("div");
  const name = document.createElement("h3");
  name.textContent = machine.name;
  title.append(name);
  const presence = document.createElement("p");
  presence.className = "presence";
  const lamp = document.createElement("span");
  lamp.className = "lamp";
  const label = document.createElement("span");
  const badges = [machine.presence];
  if (machine.projected) badges.push("projected");
  if (machine.simulated) badges.push("simulated");
  if (machine.link === "wifi") badges.push("wifi");
  if (machine.shutdown_requested) badges.push("shutdown");
  if (machine.reboot_requested) badges.push("reboot");
  const installLines = installMessages(machine.installs);
  if (installLines.some((line) => line.running)) badges.push("installing");
  label.textContent = badges.join(" · ");
  presence.append(lamp, label);
  top.append(title, presence);
  card.append(top);

  for (const line of installLines) {
    const install = document.createElement("p");
    install.className = line.running ? "install-line" : "error-line";
    install.textContent = line.text;
    card.append(install);
  }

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
    machine.presence === "offline" ? "Nothing reported yet." : "Idle.",
    running.length > 0
  );

  const meta = document.createElement("p");
  meta.className = "meta";
  const temps = machine.temps || {};
  const gpu = (temps.gpus || []).map((value) => Math.round(value) + "°C").join(", ");
  meta.textContent = [
    temps.cpu_c != null ? "CPU " + Math.round(temps.cpu_c) + "°C" : null,
    gpu ? "GPU " + gpu : null,
    machine.nominal_watts ? Math.round(machine.nominal_watts) + " W budget" : null,
    age(machine.last_seen_age_seconds),
  ].filter(Boolean).join("  ·  ");

  card.append(hardware, summary);
  if (machine.presence !== "mining" && ready.length) {
    const would = document.createElement("p");
    would.className = "hardware";
    would.textContent = machine.presence === "offline"
      ? "Would run after it wakes, if mining is permitted"
      : "Would run when mining is permitted";
    card.append(would);
  }
  card.append(loads, meta);
  const logs = machine.miner_logs || [];
  if (logs.length) {
    const panel = document.createElement("details");
    panel.className = "miner-log";
    panel.dataset.id = machine.machine_id;
    const summaryNode = document.createElement("summary");
    summaryNode.textContent = "Miner log";
    panel.append(summaryNode);
    const note = document.createElement("p");
    note.className = "hardware";
    note.textContent = "The start of the current run and the latest lines. Older lines in the middle are dropped.";
    const copy = document.createElement("button");
    copy.type = "button";
    copy.dataset.copyLogs = "true";
    copy.textContent = "Copy logs";
    panel.append(note, copy);
    for (const row of logs) {
      const title = document.createElement("p");
      title.className = "miner-log-title";
      title.textContent = row.coin_name || row.coin || "Miner";
      const pre = document.createElement("pre");
      pre.textContent = logLines(row);
      panel.append(title, pre);
    }
    const saved = openLogs && openLogs.get(machine.machine_id);
    if (saved) {
      panel.open = true;
      const restore = () => {
        const pres = panel.querySelectorAll("pre");
        saved.forEach((top, index) => {
          if (pres[index]) pres[index].scrollTop = top;
        });
      };
      restore();
      requestAnimationFrame(restore);
    }
    card.append(panel);
  }
  if (machine.error) {
    const error = document.createElement("p");
    error.className = "error-line";
    error.textContent = machine.error;
    card.append(error);
  }
  const mode = document.createElement("p");
  mode.className = "hardware";
  mode.textContent = machine.override === "allow"
    ? "Forced on. The mining sensor is ignored for this machine."
    : machine.override === "deny"
      ? "Held. This machine will not mine."
      : "Following the mining sensor.";
  card.append(mode);

  const online = machine.presence !== "offline";
  const fold = document.createElement("details");
  fold.className = "card-actions";
  fold.dataset.id = machine.machine_id;
  const foldLabel = document.createElement("summary");
  foldLabel.textContent = "Controls";
  fold.append(foldLabel);
  const actions = document.createElement("div");
  actions.className = "actions";
  const groups = [
    ["mode", "Mining mode", [
      ["follow", "Follow sensor"],
      ["allow", "Force on"],
      ["deny", "Hold"],
    ]],
    ["power", "Power", [
      ["wake", "Wake"],
      ["reboot", "Reboot"],
      ["shutdown", "Shut down"],
    ]],
    ["manage", "Machine", [
      ["update", "Update"],
      ["remove", "Remove"],
    ]],
  ];
  for (const [kind, label, buttons] of groups) {
    const group = document.createElement("div");
    group.className = "action-group " + kind;
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", label);
    for (const [action, text] of buttons) {
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.action = action;
      button.dataset.id = machine.machine_id;
      button.textContent = text;
      if (action === "follow" || action === "allow" || action === "deny") {
        const current = action === "deny" ? "deny" : action;
        const pressed = machine.override === current;
        button.setAttribute("aria-pressed", String(pressed));
        button.disabled = pressed;
        button.title = pressed ? "Already set." : "";
      }
      if (action === "wake") {
        if (!machine.mac) {
          button.disabled = true;
          button.title = "No MAC address, so this machine cannot be woken.";
        } else if (online) {
          button.disabled = true;
          button.title = "Already online.";
        } else {
          button.title = "Send Wake-on-LAN packets for up to 3 minutes.";
        }
      }
      if (action === "reboot") {
        if (machine.projected) {
          button.disabled = true;
          button.title = "A projected machine cannot reboot.";
        } else if (!online) {
          button.disabled = true;
          button.title = "Already off.";
        } else if (machine.reboot_requested) {
          button.disabled = true;
          button.title = "Reboot already requested.";
        } else {
          button.title = "Restart this PC. Mining resumes after it checks in.";
        }
      }
      if (action === "shutdown") {
        if (!online) {
          button.disabled = true;
          button.title = "Already off.";
        } else if (machine.shutdown_requested) {
          button.disabled = true;
          button.title = "Shutdown already requested.";
        } else {
          button.title = "Hold this machine and power it off.";
        }
      }
      if (action === "update") {
        if (!machine.update_available) {
          button.hidden = true;
        } else if (machine.update_requested) {
          button.disabled = true;
          button.setAttribute("aria-pressed", "true");
          button.title = "Updating the controller.";
        } else {
          button.title = "Install the current controller without restarting this PC.";
        }
      }
      if (action === "remove") {
        button.className = "danger";
        button.title = "Remove this machine from the list.";
      }
      group.append(button);
    }
    if (kind === "manage" && !machine.update_available) {
      group.classList.add("remove-only");
    }
    actions.append(group);
  }
  fold.append(actions);
  card.append(fold);
  return card;
}

function render(data) {
  const readings = data.readings;
  const policy = data.policy;
  const thresholds = data.controls.thresholds;

  const status = $("mine-status");
  const pill = $("pill");
  if (policy.allowed) {
    status.className = "mine-status on";
    pill.textContent = "Mining permitted";
  } else if (readings.mining_allowed === false) {
    status.className = "mine-status off";
    pill.textContent = "Mining off";
  } else {
    status.className = "mine-status wait";
    pill.textContent = "Sensor unavailable";
  }
  status.title = policy.reason || "";
  orchestratorUrl = data.orchestrator_url || "";
  showFlashAddresses();

  const banner = $("banner");
  if (data.controls.demo) {
    banner.hidden = false;
    banner.textContent = "Shed, Garage, and Loft are projections from the selector. A controller on this computer can report in as Bench.";
  } else {
    banner.hidden = true;
  }

  document.querySelector(".controls").hidden = !data.controls.manual_flag;
  document.querySelectorAll("#demo-flag button").forEach((button) => {
    const on = button.dataset.allowed === "true";
    button.setAttribute("aria-pressed", String(readings.mining_allowed === on));
  });

  renderHashrates(data.machines || []);
  renderEarn(data.machines || [], data.catalog || {});
  renderPool(data.balances || []);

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
  const pageY = window.scrollY;
  const openLogs = new Map();
  const keptLogs = new Map();
  const openControls = new Set();
  for (const fold of bay.querySelectorAll("details.card-actions")) {
    if (fold.open) openControls.add(fold.dataset.id);
  }
  for (const panel of bay.querySelectorAll("details.miner-log")) {
    if (!panel.open) continue;
    openLogs.set(panel.dataset.id, [...panel.querySelectorAll("pre")].map((pre) => pre.scrollTop));
    keptLogs.set(panel.dataset.id, panel);
    panel.remove();
  }
  bay.replaceChildren();
  if (!data.machines.length) {
    const empty = document.createElement("p");
    empty.className = "hardware";
    empty.textContent = "No miners have reported in.";
    bay.append(empty);
  } else {
    for (const machine of data.machines) {
      const card = renderMachine(machine, openLogs);
      const kept = keptLogs.get(machine.machine_id);
      const fresh = card.querySelector("details.miner-log");
      if (kept && fresh && syncMinerLog(kept, machine.miner_logs || [])) {
        fresh.replaceWith(kept);
        kept.open = true;
        const saved = openLogs.get(machine.machine_id) || [];
        const restore = () => {
          const pres = kept.querySelectorAll("pre");
          saved.forEach((top, index) => {
            if (pres[index]) pres[index].scrollTop = top;
          });
        };
        restore();
        requestAnimationFrame(restore);
      }
      const controls = card.querySelector("details.card-actions");
      if (controls && openControls.has(machine.machine_id)) controls.open = true;
      bay.append(card);
    }
  }
  window.scrollTo(0, pageY);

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
    form.pool_zano.value = setup.pools.ZANO || "";
    form.reserve_cores.value = setup.reserve_cores;
    form.client_poll_seconds.value = setup.client_poll_seconds;
    form.cpu_enabled.checked = setup.cpu_enabled;
    form.gpu_enabled.checked = setup.gpu_enabled;
    form.allow_concurrent_cpu_gpu.checked = setup.allow_concurrent_cpu_gpu;
    const names = { XMR: "Monero", RVN: "Ravencoin", ZANO: "Zano" };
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
      else input.value = value == null ? 0 : value;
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

$("demo-flag").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-allowed]");
  if (!button) return;
  try {
    await api("api/demo-permission", { allowed: button.dataset.allowed === "true" });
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
  if (form.wallet_zano.value.trim()) wallets.ZANO = form.wallet_zano.value.trim();
  const body = {
    wallets,
    pools: {
      XMR: form.pool_xmr.value.trim(),
      RVN: form.pool_rvn.value.trim(),
      ZANO: form.pool_zano.value.trim(),
    },
    reserve_cores: Number(form.reserve_cores.value),
    client_poll_seconds: Number(form.client_poll_seconds.value),
    cpu_enabled: form.cpu_enabled.checked,
    gpu_enabled: form.gpu_enabled.checked,
    allow_concurrent_cpu_gpu: form.allow_concurrent_cpu_gpu.checked,
  };
  try {
    await api("api/client-setup", body);
    form.wallet_xmr.value = "";
    form.wallet_rvn.value = "";
    form.wallet_zano.value = "";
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
    idle_before_shutdown_seconds: Number(form.idle_before_shutdown_seconds.value),
    wake_after_seconds: Number(form.wake_after_seconds.value),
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
  const copy = event.target.closest("button[data-copy-logs]");
  if (copy) {
    const panel = copy.closest("details.miner-log");
    if (!panel) return;
    try {
      await copyText(logCopyText(panel));
      copy.textContent = "Copied";
      window.setTimeout(() => {
        if (copy.isConnected) copy.textContent = "Copy logs";
      }, 1500);
    } catch (error) {
      setNotice(error.message || "Could not copy the miner log.");
    }
    return;
  }
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  const id = button.dataset.id;
  const action = button.dataset.action;
  try {
    if (action === "remove") {
      const name = button.closest(".bay")?.querySelector("h3")?.textContent || id;
      if (!window.confirm("Remove " + name + " from the fleet?")) return;
      await api("api/machines/" + id + "/remove", {});
    } else if (action === "wake") await api("api/machines/" + id + "/wake", {});
    else if (action === "reboot") {
      const name = button.closest(".bay")?.querySelector("h3")?.textContent || id;
      if (!window.confirm("Reboot " + name + "?")) return;
      await api("api/machines/" + id + "/reboot", {});
    }
    else if (action === "shutdown") await api("api/machines/" + id + "/shutdown", {});
    else if (action === "update") await api("api/machines/" + id + "/update", {});
    else await api("api/machines/" + id + "/override", { mode: action });
    await refresh();
  } catch (error) {
    setNotice(error.message);
  }
});

const flashForm = $("flash-plan");
const machineIdPattern = /^[a-z0-9][a-z0-9-]{0,40}$/;
let orchestratorUrl = "";
let preparedId = "";
let prepareSeq = 0;
let publishingId = "";

function flashAddresses(machineId) {
  const base = orchestratorUrl.replace(/\/$/, "");
  return {
    desktop: base + "/install/" + machineId + "/autoinstall.yaml",
    kernel: "autoinstall ds=nocloud-net\\;s=" + base + "/install/" + machineId + "/",
  };
}

function showFlashAddresses() {
  const machineId = flashForm.machine_id.value.trim();
  const kernel = $("flash-kernel");
  const desktop = $("flash-desktop");
  if (preparedId !== machineId || !machineIdPattern.test(machineId) || !orchestratorUrl) {
    desktop.hidden = true;
    kernel.hidden = true;
    if (publishingId && publishingId === machineId) return;
    if (!machineId) $("flash-note").textContent = "";
    else if (machineIdPattern.test(machineId)) $("flash-note").textContent = "Publish writes the installer files for this name.";
    else $("flash-note").textContent = "";
    return;
  }
  const urls = flashAddresses(machineId);
  desktop.hidden = false;
  desktop.textContent = urls.desktop;
  kernel.hidden = false;
  kernel.textContent = urls.kernel;
  $("flash-note").textContent = "Ubuntu Desktop: choose Automated installation and enter the first address. Ubuntu Server: at the GRUB menu, press e and add the second line to the linux line. The PC appears in the machine list when it first checks in.";
}

async function prepareFlash(machineId) {
  const seq = ++prepareSeq;
  publishingId = machineId;
  try {
    await api("api/flash-prepare", { machine_id: machineId });
    if (seq !== prepareSeq) return;
    preparedId = machineId;
    publishingId = "";
    showFlashAddresses();
  } catch (error) {
    if (seq !== prepareSeq) return;
    preparedId = "";
    publishingId = "";
    showFlashAddresses();
    setNotice(error.message);
  }
}

flashForm.machine_id.addEventListener("input", () => {
  const machineId = flashForm.machine_id.value.trim();
  if (preparedId !== machineId) preparedId = "";
  showFlashAddresses();
});

flashForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const machineId = flashForm.machine_id.value.trim();
  if (!machineIdPattern.test(machineId)) {
    setNotice("Machine id must be a short lowercase name.");
    return;
  }
  $("flash-note").textContent = "Publishing the installer files for this name.";
  await prepareFlash(machineId);
});

$("flash-download").addEventListener("click", async () => {
  const machineId = flashForm.machine_id.value.trim();
  if (!machineIdPattern.test(machineId)) {
    setNotice("Machine id must be a short lowercase name.");
    return;
  }
  const headers = { "Content-Type": "application/json" };
  if (token()) headers.Authorization = "Bearer " + token();
  try {
    const response = await fetch("api/flash-plan", {
      method: "POST",
      headers,
      body: JSON.stringify({ machine_id: machineId }),
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.detail || "Could not download the SSH key.");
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
    preparedId = machineId;
    showFlashAddresses();
  } catch (error) {
    setNotice(error.message);
  }
});

refresh();
setInterval(refresh, 2000);
setInterval(() => { $("clock").textContent = sydney(); }, 1000);
