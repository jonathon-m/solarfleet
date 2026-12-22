# Solfleet

Home Assistant decides when mining is allowed. Each mining PC stays idle until this add-on grants a lease.

## Install from GitHub

1. Settings → Add-ons → Add-on store → ⋮ → Repositories.
2. Add `https://github.com/jonathon-m/solarfleet`.
3. Install **Solfleet**.

The repository is private. Home Assistant can clone it with a fine-grained personal access token that can read only this repository (Contents: Read-only). Add:

`https://YOUR_GITHUB_USERNAME:YOUR_TOKEN@github.com/jonathon-m/solarfleet.git`

That token is stored by Home Assistant. Use a token for this repository, not a classic token that can see an organisation. If a later refresh cannot authenticate, create a new token and add the repository again. Making the repository public lets you use the plain URL instead. The repository does not contain the fleet token or the wallet addresses.

## Options

Set `mining_allowed_sensor` to one Home Assistant entity. Mining is permitted only when that entity is `on`, `true`, `yes`, or `1`. `off`, `false`, a missing entity, or any other value keeps mining off. Each machine starts at 7:30 AM Sydney time, then again every hour at half past through 11:30 AM. If mining is not allowed, it waits 15 minutes and powers off. Before it powers off, it sets the RTC alarm for the next start. If mining is allowed, it stays on and mines until mining is no longer allowed, then waits 15 minutes and powers off. Wi-Fi and Ethernet machines follow the same rule. The board has to honor an RTC alarm. That firmware option is often called Resume by Alarm or RTC Alarm Power On. Solfleet does not read solar, house, battery, grid, or a watt cap.

Set a fleet token, or leave it blank. A blank token is written to `/data/solfleet-token` on first start. Put that same token on every mining PC. The panel's flash plan does this for you.

Set the Monero and Ravencoin wallet addresses, and the pool for each coin. The Monero default is `mine.c3pool.com:13333`. C3Pool pays a wallet at 0.005 XMR unless that threshold is lowered on c3pool.com, and the lowest it allows is 0.001 XMR. A discovered PC receives the wallets its CPU or GPUs can use, plus the temperature, core, and poll settings. A CPU-only PC does not receive the Ravencoin wallet. A GPU with no working runtime does not receive one either. A card needs 6144 MiB to mine Ravencoin.

## Panel

Open the Solfleet panel. Home Assistant has already signed you in, so the panel does not ask for the fleet token. The token is still required on each mining PC. **Remove** takes a machine off the list. It stays off until it is prepared again and then checks in. The panel shows a hashrate only after the miner reports it. A catalog estimate is not shown as a live rate. SRBMiner 3.9.9 reports that rate on the Hashrate row of its stats table. A Share stats line of 0.00% / 0.00% means the pool has not accepted a share yet. It is not a hashrate. The panel also shows the unpaid pool balance toward the payout. If 2Miners has not seen a share from the saved Ravencoin address, the panel says so. The account page is `https://rvn.2miners.com/account/` plus that address, and it opens only after the pool has seen a share. Ravencoin at 2Miners pays at 10 RVN. Monero at C3Pool pays at 0.005 XMR. The same figures are published to Home Assistant as `sensor.solfleet_rvn_unpaid`, `sensor.solfleet_xmr_unpaid`, and `sensor.solfleet_rvn_wallet`. Ravencoin is read from the chain. Monero's chain balance stays hidden. The address itself is not sent to Home Assistant.

**Flash a PC** asks for the machine name. The install addresses appear as soon as the name is valid. On Ubuntu Desktop, choose Automated installation and enter the autoinstall address. That address returns the YAML file the desktop installer downloads. On Ubuntu Server, boot the ISO and, at the GRUB menu, add the line the panel shows. The installer downloads its configuration from this add-on. On the next boot the PC downloads the controller and joins the machine list when it first checks in. Naming the PC does not add it to the list. Download the archive only if you want the SSH private key, `id_ed25519`. The console login is `solfleet`, and the password is `solfleet`. Ubuntu reserves the name `admin`, so the installer will not create that user. The autoinstall seed erases the target disk. On boot the PC installs the GPU runtime itself and reboots if the driver needs it. A GTX 10-series card is given the proprietary 580 driver. A PC installed before this change needs that install once more, because the old controller cannot add the runtime installer by itself. After that, later add-on updates are pulled on boot. A PC that already has Ubuntu can run `payload/provision.sh` from that zip instead. The PC reports its MAC on the first check-in. It starts itself from the RTC alarm at 7:30 AM Sydney time and every hour at half past through 11:30 AM.

Keep Home Assistant and the mining PCs on the same LAN so each PC can check in. In the PC firmware, RTC alarm wake must be on. That option is often called Resume by Alarm or RTC Alarm Power On. If an old router is reused as a switch, disable its DHCP server and connect the upstream network to a LAN port.
