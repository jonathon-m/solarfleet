# Solfleet

Solfleet runs a small fleet of Ubuntu mining PCs on electricity the house is not using. Home Assistant, or the orchestrator in front of it, decides when surplus power is available. Each PC detects its own CPU and GPUs and starts a compatible miner. A PC that boots with no lease stays idle.

Electricity price is not an input. The controller never subtracts a power cost, and it will not refuse a workload because it uses more watts. A fleet cap, when you set one, is only a budget of watts the surplus can cover.

## Run the dashboard

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/solfleet serve --config config/orchestrator.dev.yaml --host 127.0.0.1 --port 8741
```

Open `http://127.0.0.1:8741`. The dev config includes a local token (`solfleet-dev`) and three projected machines so the selector is visible before any hardware is plugged in. Sunny, cloudy, night, and low-battery scenarios exercise the start delay, stop delay, and battery floor. Wake-on-LAN packets are recorded and not broadcast (`wol_dry_run`).

In another shell, a live controller can report in. It uses a simulated miner and does not contact a pool:

```bash
.venv/bin/solfleet client --config config/bench.yaml
```

`config/orchestrator.example.yaml` is the shape to run for real: demo mode off, no embedded token, sensors from Home Assistant.

## Parts

| Piece | Command | Where it runs |
| --- | --- | --- |
| Flash plan and provisioner | `solfleet flash plan` | Your laptop, then the new PC |
| Mining controller | `solfleet client` | Each Ubuntu miner, via systemd |
| Orchestrator | `solfleet serve`, or the Home Assistant add-on | The machine that can see the solar sensors |

### Flash a PC

```bash
solfleet flash plan \
  --machine-id rig-shed \
  --orchestrator-url http://192.168.1.10:8741 \
  --ssh-key ~/.ssh/id_ed25519.pub \
  --token "$SOLFLEET_TOKEN" \
  --out ./build/rig-shed
```

Read `build/rig-shed/FLASH_PLAN.md` before booting anything. The autoinstall seed erases the target disk. The path that keeps an existing Ubuntu install is `sudo bash payload/provision.sh`.

That script creates an unprivileged `ssmf` user, installs the controller, enables Wake-on-LAN across reboots, and starts the systemd service. The service comes up idle. The only root command `ssmf` may run is `/usr/local/sbin/solfleet-shutdown`.

Miner binaries are not downloaded for you. Install [XMRig](https://github.com/xmrig/xmrig) at `/usr/local/bin/xmrig` for CPU RandomX, and [lolMiner](https://github.com/Lolliedieb/lolMiner-releases) at `/usr/local/bin/lolMiner` for NVIDIA and AMD GPUs. NVIDIA also needs a driver that makes `nvidia-smi` work. AMD needs a stack that makes `rocm-smi` succeed. A GPU with no runtime is reported and left idle.

The fleet token belongs in `/etc/solfleet/secrets/client.yaml`, mode `0600`. Do not commit that file. Wallets are not copied onto the PC by hand. After the controller checks in, the app sends the addresses and pools that match the hardware it reported, and the shared temperature, core, and poll settings.

Check a machine without starting a miner:

```bash
solfleet doctor --config /etc/solfleet/machine.yaml
```

### Home Assistant add-on

```bash
solfleet flash stage-addon --out ./dist/solfleet-addon
```

Copy `dist/solfleet-addon` to the Home Assistant host as a local add-on named `solfleet`. Install it from the add-on store. Set the sensor entity ids, the Monero, Ravencoin, and Ergo wallets, and the same fleet token the PCs use. Leave the token blank to have one written to `/data/solfleet-token` on first start. A discovered PC receives only the wallets its CPU or GPUs can use, plus the pools and client options saved in the app.

The panel reads balances for those wallets. Ravencoin and Ergo come from the public chain. Monero does not publish a balance for an address, so that card says the wallet is hidden and, when the pool is SupportXMR, MoneroOcean, or 2Miners, shows the unpaid pool amount separately. The same figures are published to Home Assistant as `sensor.solfleet_ravencoin_wallet`, `sensor.solfleet_ergo_wallet`, `sensor.solfleet_monero_wallet`, and a matching `_unpaid` sensor for each coin. The address itself is not sent.

Host networking is on so Wake-on-LAN broadcasts stay on the house LAN. The panel is served on port 8741. Point `solar_sensor` and `house_sensor` at watt entities, or set `grid_export_sensor` to a signed export entity (positive means the house is exporting). `min_battery_soc: -1` ignores the battery. `fleet_power_cap_watts: 0` disables the cap.

Put the mining PCs on the same LAN as Home Assistant. If an old router is reused as a switch, disable its DHCP server and connect the upstream network to a LAN port.

## Permission

The controller polls `GET /api/v1/permission/{machine_id}` with the fleet token. Mining starts only when `allowed` is boolean `true`, the machine id matches, and `lease_expires_at` is a future timestamp. A missing body, a string `"true"`, a lease for another machine, an expired lease, or a failed request all stop the miners. The dev lease is 45 seconds. The example config uses 60.

Revoking permission stops the miner. If `shutdown_when_revoked` is on, the orchestrator asks for a shutdown only after the idle delay, and the client powers off only once the miner has exited. The dev bench refuses remote shutdown so this computer cannot be switched off by the dashboard.

## Workload choice

On each permitted poll the PC inventories CPU, memory, NVIDIA (`nvidia-smi`), and AMD (`lspci` plus `rocm-smi`). It ranks installed miners by estimated hashrate times a reward rate from `src/solfleet/data/catalog.json`. That file is an illustrative table dated 2026-12-01, not a live pool quote. Replace it when you have figures you trust. There is no field for electricity price, and the score function does not accept one.

CPU and GPU can run together when both add reward and fit the machine's watt budget. The budget is the machine's `nominal_watts` from the orchestrator. It drops workloads that do not fit. It does not penalise a workload for using more of the budget.

With the shipped table, a Ryzen 5 5600 mines Monero RandomX, an RTX 4070 prefers Ravencoin KawPow, and an RX 6600 prefers Ergo Autolykos2. Those picks move if you edit the reward rates.

Temperature limits default to 90°C on the CPU and 83°C on a GPU. Crossing a limit pauses that device until it falls back under the limit by the resume margin. A missing sensor does not invent a temperature and does not block mining.

## Tests

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
```
