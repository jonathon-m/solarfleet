# Solfleet

Solfleet runs a small fleet of Ubuntu mining PCs when a Home Assistant sensor says mining is allowed. Each PC detects its own CPU and GPUs and starts a compatible miner. A PC that boots with no lease stays idle.

Electricity price is not an input. The controller never subtracts a power cost, and it will not refuse a workload because it uses more watts. The only permission input is the `mining_allowed` sensor.

## Run the dashboard

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/solfleet serve --config config/orchestrator.dev.yaml --host 127.0.0.1 --port 8741
```

Open `http://127.0.0.1:8741`. The dev config includes a local token (`solfleet-dev`) and three projected machines so the selector is visible before any hardware is plugged in. The demo starts with mining allowed. Wake-on-LAN packets are recorded and not broadcast (`wol_dry_run`). A wake attempt resends every 30 seconds and stops after 3 minutes if the machine stays offline.

In another shell, a live controller can report in. It uses a simulated miner and does not contact a pool:

```bash
.venv/bin/solfleet client --config config/bench.yaml
```

`config/orchestrator.example.yaml` is the shape to run for real: demo mode off, no embedded token, sensors from Home Assistant.

## Parts

| Piece | Command | Where it runs |
| --- | --- | --- |
| Flash plan and provisioner | Solfleet panel, or `solfleet flash plan` | Home Assistant, then the new PC |
| Mining controller | `solfleet client` | Each Ubuntu miner, via systemd |
| Orchestrator | `solfleet serve`, or the Home Assistant add-on | The machine that can read the mining sensor |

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

That script creates an unprivileged `ssmf` user, installs the controller, downloads XMRig 6.27.0, SRBMiner-MULTI 3.9.9, and WildRig Multi 0.52.3 after checking their checksums, enables Wake-on-LAN across reboots, and starts the systemd service. The service comes up idle. A later boot installs a miner only when its file is missing or does not match the pin. `ssmf` may run `/usr/local/sbin/solfleet-shutdown`, `/usr/local/sbin/solfleet-reboot`, `/usr/local/sbin/solfleet-randomx-recover`, and `/usr/local/sbin/solfleet-client-update` as root.

Monero uses RandomX on the CPU. The installer reserves huge pages, loads the MSR driver, and gives the miner service permission to lock memory and write those registers. XMRig stays unprivileged. Thread count is the smaller of the reserved-core count and one thread per 2 MB of L3 cache. A CPU with at least two cores still uses two threads when that cache would otherwise allow only one, which is the case for a 3 MB laptop chip such as the i5-6300U. On a laptop, the installer and later controller updates ignore the lid switch, so closing the lid does not suspend the PC. 1 GB huge pages are added to the kernel command line and take effect on the next boot. A reflash does that reboot as part of the install. If XMRig reports that the 1 GB pages failed, the PC adds them to the kernel command line and reboots once. A stamp on disk stops a second reboot, so a machine that still cannot allocate those pages keeps mining with 2 MB pages. The miner log should then show huge pages in use and the MSR tweak applied. Each machine card has Reboot, which restarts the PC and lets mining resume after it checks in.

The published builds are x86_64. On boot the PC installs the GPU runtime itself: the NVIDIA compute driver when an NVIDIA card is present, and the AMD OpenCL runtime when an AMD card is present. A GTX 750, GTX 900, GTX 10-series, or Titan V gets the proprietary 580 driver, which is the last branch those cards can use. A Radeon R9 285, R9 380, or other card older than Polaris gets the 20.45 ORCA runtime, which WildRig reports as driver 3188. A Polaris card gets the 23.20 legacy runtime. The current ROCm runtime does not drive those cards. It reboots if the new driver needs that. A GPU that still has no runtime after that attempt is reported and left idle.

The fleet token belongs in `/etc/solfleet/secrets/client.yaml`, mode `0600`. Do not commit that file. Wallets are not copied onto the PC by hand. After the controller checks in, the app sends the addresses and pools that match the hardware it reported, and the shared core and poll settings.

Check a machine without starting a miner:

```bash
solfleet doctor --config /etc/solfleet/machine.yaml
```

### Home Assistant add-on

Add this repository in the add-on store: Settings → Add-ons → Add-on store → ⋮ → Repositories → `https://github.com/jonathon-m/solarfleet`. Install **Solfleet** from that list. Set `mining_allowed_sensor`, the Monero, Ravencoin, and Zano wallets, and the fleet token. Leave the token blank to have one written to `/data/solfleet-token` on first start. A discovered PC receives only the wallets its CPU or GPUs can use, plus the pools and client options saved in the app.

The repository is private. A fine-grained personal access token with Contents: Read-only on this repository only is enough. Add `https://YOUR_GITHUB_USERNAME:YOUR_TOKEN@github.com/jonathon-m/solarfleet.git`. Home Assistant stores that token. A classic token with organisation access is broader than this needs. If the repository is made public, the plain URL is enough. Wallet addresses and the fleet token are not in the repository.

Open the Solfleet panel and use **Flash a PC**. Enter the machine name. The install addresses appear without a download. On Ubuntu Desktop, choose Automated installation and enter the autoinstall address. On Ubuntu Server, boot the ISO and add the GRUB line. The installer downloads the configuration from the add-on, and the PC joins the machine list when it first checks in. The console login is `solfleet`, and the password is `solfleet`. Download the archive only if you want the SSH key. The same plan can still be written from a shell with `solfleet flash plan`.

`solfleet flash stage-addon --out ./dist/solfleet-addon` remains a way to copy a local add-on folder when the store cannot reach GitHub.

The panel shows a hashrate only after the miner reports it. Zano rates are shown in kH/s, so a WildRig rate reported in TH/s and an SRBMiner rate reported in MH/s are added together. A catalog estimate is not shown. Under that, Pool shows the unpaid balance and progress toward the pool payout: 10 RVN at 2Miners, 1 ZANO at LuckyPool for a new address, 0.005 XMR at C3Pool. If the pool has not seen a share, the panel says so and links to the pool account page. That page opens only after the pool has seen a share. A Ravencoin wallet balance is shown once coins have been paid. Monero and Zano do not publish a wallet balance. The same figures stay in Home Assistant as `sensor.solfleet_rvn_unpaid`, `sensor.solfleet_zano_unpaid`, `sensor.solfleet_xmr_unpaid`, and `sensor.solfleet_rvn_wallet`. The address itself is not sent.

Host networking is on so Wake-on-LAN broadcasts stay on the house LAN. The panel is served on port 8741. Point `mining_allowed_sensor` at one entity. Mining is permitted only when that entity is `on`, `true`, `yes`, or `1`. Any other state, including a missing sensor, keeps mining off.

Put the mining PCs on the same LAN as Home Assistant. If an old router is reused as a switch, disable its DHCP server and connect the upstream network to a LAN port.

## Permission

The controller polls `GET /api/v1/permission/{machine_id}` with the fleet token. Mining starts only when `allowed` is boolean `true`, the machine id matches, and `lease_expires_at` is a future timestamp. A missing body, a string `"true"`, a lease for another machine, an expired lease, or a failed request all stop the miners. The dev lease is 45 seconds. The example config uses 60.

Revoking permission stops the miner. After the idle delay the orchestrator asks a wired machine to shut down, and the client powers off only once the miner has exited. Before power-off, the PC sets an RTC alarm so it wakes on the schedule in `wake_after_seconds`. A machine on Wi-Fi stays idle. The panel shows whether each machine is on wired or wifi. Wake-on-LAN is only offered for a wired machine. Wi-Fi network and password are saved in Client setup and sent to each PC on the next check-in. A PC uses that network when no Ethernet cable is up. When mining is allowed again, Wake-on-LAN also sends an Ethernet magic frame from each wired port on the orchestrator, aimed at the mining PC's wired MAC. The dev bench refuses remote shutdown so this computer cannot be switched off by the dashboard.

## Workload choice

On each permitted poll the PC inventories CPU, memory, NVIDIA (`nvidia-smi`), and AMD (`lspci` plus `rocm-smi`). It ranks installed miners by estimated hashrate times a reward rate from `src/solfleet/data/catalog.json`. That file is an illustrative table dated 2026-12-24, not a live pool quote. Replace it when you have figures you trust. There is no field for electricity price, and the score function does not accept one. A GPU mines Ravencoin only when it reports at least 8000 MiB. A card from 2048 MiB up to that floor mines Zano, because the KawPow DAG no longer fits a card under 8000 MiB. A card SRBMiner lists, such as an RX 6600 or a GTX 1060, stays on SRBMiner. A Radeon card SRBMiner does not list, such as an R9 285 or R9 380, uses WildRig Multi 0.52.3 for Zano. WildRig Multi 0.52.3 was tried first. Kernel 1 and kernel 2 on that card both reported tens of thousands of MH/s and the pool accepted no shares, while WildRig reported OpenCL driver 3380. That number is the PAL driver. The later legacy packages, including 22.40, are that same PAL driver. That card was given the 21.20 ORCA runtime, which WildRig reports as driver 3224. On that runtime, kernel 1 compiled and built the DAG, then stayed at n/a MH/s and about 55 W with no accepted shares. Kernel 2 sometimes hashed, then the miner aborted with free(): invalid size or stopped hashing. The 20.45 ORCA runtime loaded as driver 3188. Kernel 2 compiled and built the DAG, then the miner aborted with double free or corruption. WildRig NG kernel 3 ignored every share on the 21.20 and 20.45 runtimes. The 19.50 runtime did not start. The card is now given the 20.45 ORCA runtime again, and Zano starts WildRig Multi 0.52.3 on kernel 2. Kernel 2 is the kernel WildRig uses by default on cards older than Vega. If the miner aborts with free(): invalid size or double free or corruption, the card says the miner stopped and does not start it again until mining stops. The earlier WildRig NG run used the PAL driver and submitted no shares. WildRig NG 1.0.16 on the 21.20 ORCA runtime hashed at about 5.55 MH/s, and every share failed host verification with a mix hash mismatch. Automatic clocks left the same card at 150 MHz memory and 15 W, and the GPU then stuck. WildRig Multi 0.52.3 kernel 2 then aborted with double free or corruption after the DAG, including with the DAG kept in one piece. This controller starts WildRig NG 1.0.16 again, raises that card to its highest stock clocks, and sets Zano intensity to 20. WildRig logs into the Zano pool with the wallet as the user and the machine name as the password. A WildRig Zano rate in TH/s is not counted, and the rate stays off the panel until the pool accepts a share. SRBMiner is started on a terminal, because it writes nothing and exits when its output is a pipe. Version 3.9.9 prints the live rate on the Hashrate row of its stats table. The Share stats line is the accepted and rejected share percentage, and it is not shown as the rate. If the miner stops, the machine card shows the last line it printed. The card also has a Miner log with the start of the current run and the latest lines. Copy logs copies every miner on that card, and each miner log has its own Copy button. Older lines in the middle are dropped, and the log is not kept after the controller restarts. When a PC reports an older controller, its card shows Update. A PC that already reports the current controller is not left in the updating state, and a reboot finishes the boot update as soon as that controller is already installed. Each machine card shows the controller version that PC reported. The boot update does not hold the GPU runtime install behind itself, because that wait can leave the update running after a reboot. The PC installs the current controller on the next check-in and does not need a restart. A controller older than 0.2.32 cannot take that request, so that PC still needs one restart.

CPU and GPU can run together when both add reward and fit the machine's watt budget. The budget is the machine's `nominal_watts` from the orchestrator. It drops workloads that do not fit. It does not penalise a workload for using more of the budget.

With the shipped table, a Ryzen 5 5600 mines Monero RandomX, an RTX 4070 or an RX 6600 mines Ravencoin KawPow, a GTX 1060 6GB mines Zano ProgPoWZ on SRBMiner, and a Radeon R9 380 mines Zano ProgPoWZ on WildRig. A card under 2048 MiB leaves the GPU idle. Those picks move if you edit the reward rates.

The cards still show CPU and GPU temperatures. Solfleet does not pause mining for temperature. The PC's own thermal control handles that.

## Tests

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
```
