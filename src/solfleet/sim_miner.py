"""Stand-in miner. It prints a hashrate line and never contacts a pool."""

from __future__ import annotations

import argparse
import signal
import time


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="solfleet.sim_miner")
    parser.add_argument("--workload", required=True)
    parser.add_argument("--hashrate", type=float, required=True)
    parser.add_argument("--unit", default="H/s")
    args = parser.parse_args(argv)
    stopped = False

    def _stop(_signum, _frame) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    while not stopped:
        value = args.hashrate
        print(
            f"miner speed 10s/60s/15m {value:.2f} {value:.2f} {value:.2f} {args.unit}",
            flush=True,
        )
        for _ in range(20):
            if stopped:
                break
            time.sleep(0.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
