# Solfleet

Home Assistant decides when the house has surplus power. Each mining PC stays idle until this add-on grants a lease.

## Install from GitHub

1. Settings → Add-ons → Add-on store → ⋮ → Repositories.
2. Add `https://github.com/jonathon-m/solarfleet`.
3. Install **Solfleet**.

The repository is private. Home Assistant can clone it with a fine-grained personal access token that can read only this repository (Contents: Read-only). Add:

`https://YOUR_GITHUB_USERNAME:YOUR_TOKEN@github.com/jonathon-m/solarfleet.git`

That token is stored by Home Assistant. Use a token for this repository, not a classic token that can see an organisation. If a later refresh cannot authenticate, create a new token and add the repository again. Making the repository public lets you use the plain URL instead. The repository does not contain the fleet token or the wallet addresses.

## Options

Set the solar, house, and battery entity ids. A signed grid-export sensor can replace solar minus house: positive means the house is exporting.

Set a fleet token, or leave it blank. A blank token is written to `/data/solfleet-token` on first start. Put that same token on every mining PC. The panel's flash plan does this for you.

Set the Monero, Ravencoin, and Ergo wallet addresses, and the pool for each coin. A discovered PC receives the wallets its CPU or GPUs can use, plus the temperature, core, and poll settings. A CPU-only PC does not receive the GPU wallets. A GPU with no working runtime does not receive one either.

`min_battery_soc` of `-1` disables the battery floor. `fleet_power_cap_watts` of `0` disables the cap. The cap is an availability budget, not a price.

## Panel

Open the Solfleet panel. Home Assistant has already signed you in, so the panel does not ask for the fleet token. The token is still required on each mining PC. **Remove** takes a machine off the list. It stays off until you register it or flash it again. Wallet balances are on the panel and as `sensor.solfleet_ravencoin_wallet`, `sensor.solfleet_ergo_wallet`, and `sensor.solfleet_monero_wallet`, plus `sensor.solfleet_<coin>_unpaid`. Ravencoin and Ergo are read from the chain. Monero's chain balance stays hidden. The address itself is not sent to Home Assistant.

**Flash a PC** asks for the machine name. Boot the Ubuntu Server ISO and, at the GRUB menu, add the line the panel shows. The installer downloads its configuration from this add-on. On the next boot the PC downloads the controller. Nothing has to be copied onto the USB. The address in that line is a secret. The private SSH key is still in the downloaded zip as `id_ed25519`, for you, and is not sent to the installer. The autoinstall seed erases the target disk. A PC that already has Ubuntu can run `payload/provision.sh` from that zip instead. The PC reports its MAC on the first check-in, and Wake-on-LAN uses that address afterwards.

Solar, house, and grid sensors may report kilowatts. Solfleet reads the entity's unit and converts kilowatts to watts before comparing them with the thresholds. A sensor with no unit is treated as watts. Battery state of charge stays a percentage.

Host networking is on so Wake-on-LAN broadcasts stay on the house LAN. Keep the mining PCs on that LAN. If an old router is reused as a switch, disable its DHCP server and connect the upstream network to a LAN port.
