# Solfleet

Fleet permission for solar-surplus mining. Home Assistant decides when the house has power to spare. Each PC decides which miner fits its own hardware.

## Install

1. On the Solfleet repo, stage a self-contained add-on:

   ```
   solfleet flash stage-addon --out ./dist/solfleet-addon
   ```

2. Copy `dist/solfleet-addon` to the Home Assistant machine, into a local add-on folder named `solfleet` (the Samba `addons` share, or a local add-on repository).
3. In Home Assistant: Settings → Add-ons → Add-on store → ⋮ → Check for updates, then install **Solfleet**.
4. Set the solar, house, and battery entity ids. A signed grid-export sensor can be used instead of solar minus house: positive means the house is exporting.
5. Set a fleet token, or leave it blank and read the generated token from `/data/solfleet-token` in the add-on. Put that same token on every mining PC.
6. Set the Monero, Ravencoin, and Ergo wallet addresses, and the pool for each coin. These are the fleet standard. Temperature limits, reserved CPU cores, and the poll interval are here too.
7. Start the add-on and open the Solfleet panel. When a PC checks in, it is given the wallets that match the CPU and GPUs it reported, and the rest of the client setup. A CPU-only PC does not receive the GPU wallets. A GPU with no working runtime does not receive one either.
8. Wallet balances appear on the panel and as Home Assistant sensors: `sensor.solfleet_ravencoin_wallet`, `sensor.solfleet_ergo_wallet`, and `sensor.solfleet_monero_wallet`, plus `sensor.solfleet_<coin>_unpaid` for the pool. Ravencoin and Ergo are read from the chain. Monero's chain balance stays hidden; the unpaid sensor is the pool credit when the pool publishes it.

The add-on uses host networking so Wake-on-LAN broadcasts stay on the house LAN. The dashboard is also on port 8741 of the Home Assistant host.

`min_battery_soc` of `-1` disables the battery floor. `fleet_power_cap_watts` of `0` disables the cap. The cap is an availability budget, not a price.

Mining PCs are provisioned separately. See `FLASH_PLAN.md` from `solfleet flash plan`.
