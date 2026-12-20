from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading

from solfleet.models import WorkloadChoice

POOL_RE = re.compile(r"^[A-Za-z0-9.\-]{1,253}:[0-9]{2,5}$")
WALLET_RE = re.compile(r"^[A-Za-z0-9]{20,128}$")
WORKER_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
HASH_LINE = re.compile(r"speed\s+10s/60s/15m\s+([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
HASH_UNIT = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(kH/s|MH/s|GH/s|H/s)\s*$", re.IGNORECASE)


class LaunchError(ValueError):
    pass


def _require(pattern: re.Pattern[str], value: str, label: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise LaunchError(f"{label} is missing or not in a safe form.")
    return value


def build_xmrig(
    binary: str,
    *,
    pool: str,
    wallet: str,
    threads: int,
    worker: str,
) -> list[str]:
    _require(POOL_RE, pool, "Pool")
    _require(WALLET_RE, wallet, "Wallet")
    _require(WORKER_RE, worker, "Worker name")
    if threads < 1 or threads > 256:
        raise LaunchError("Thread count is out of range.")
    return [
        binary,
        "-o",
        pool,
        "-u",
        wallet,
        "-p",
        worker,
        "-a",
        "rx/0",
        "--threads",
        str(threads),
        "--no-color",
        "--donate-level",
        "1",
    ]


def build_lolminer(
    binary: str,
    *,
    algo: str,
    pool: str,
    wallet: str,
    worker: str,
    devices: list[int],
) -> list[str]:
    _require(POOL_RE, pool, "Pool")
    _require(WALLET_RE, wallet, "Wallet")
    _require(WORKER_RE, worker, "Worker name")
    if algo not in {"ALEPH", "AUTOLYKOS2"}:
        raise LaunchError(f"Unsupported lolMiner algorithm {algo}.")
    if not devices:
        raise LaunchError("lolMiner needs at least one GPU index.")
    return [
        binary,
        "--algo",
        algo,
        "--pool",
        pool,
        "--user",
        f"{wallet}.{worker}",
        "--nocolor",
        "--devices",
        ",".join(str(index) for index in devices),
    ]


def build_srbminer(
    binary: str,
    *,
    pool: str,
    wallet: str,
    worker: str,
    devices: list[int],
) -> list[str]:
    _require(POOL_RE, pool, "Pool")
    _require(WALLET_RE, wallet, "Wallet")
    _require(WORKER_RE, worker, "Worker name")
    if not devices:
        raise LaunchError("SRBMiner needs at least one GPU index.")
    return [
        binary,
        "--algorithm",
        "kawpow",
        "--pool",
        pool,
        "--wallet",
        f"{wallet}.{worker}",
        "--password",
        "x",
        "--disable-cpu",
        "--gpu-id",
        ",".join(str(index) for index in devices),
    ]


def build_simulated(choice: WorkloadChoice) -> list[str]:
    return [
        sys.executable,
        "-m",
        "solfleet.sim_miner",
        "--workload",
        choice.workload_id,
        "--hashrate",
        f"{choice.hashrate:.4f}",
        "--unit",
        choice.hashrate_unit,
    ]


def argv_for(
    choice: WorkloadChoice,
    *,
    simulate: bool,
    binary: str,
    pool: str,
    wallet: str,
    worker: str,
) -> list[str]:
    if simulate:
        return build_simulated(choice)
    if choice.miner == "xmrig":
        return build_xmrig(
            binary,
            pool=pool,
            wallet=wallet,
            threads=choice.threads or 1,
            worker=worker,
        )
    if choice.miner == "lolminer":
        return build_lolminer(
            binary,
            algo=choice.lol_algo or "",
            pool=pool,
            wallet=wallet,
            worker=worker,
            devices=choice.device_indices,
        )
    if choice.miner == "srbminer":
        return build_srbminer(
            binary,
            pool=pool,
            wallet=wallet,
            worker=worker,
            devices=choice.device_indices,
        )
    raise LaunchError(f"No launcher for miner {choice.miner}.")


def parse_hashrate(line: str) -> tuple[float, str] | None:
    match = HASH_LINE.search(line)
    if not match:
        return None
    unit_match = HASH_UNIT.search(line.strip())
    unit = unit_match.group(2) if unit_match else "H/s"
    return float(match.group(1)), unit


class ManagedMiner:
    def __init__(self, choice: WorkloadChoice, argv: list[str]):
        self.choice = choice
        self.argv = argv
        self.hashrate: float | None = None
        self.unit: str = choice.hashrate_unit
        self.hashrate_source = "estimate"
        self.crashed = False
        self.proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
            bufsize=1,
        )
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    @property
    def pid(self) -> int | None:
        if self.proc.poll() is not None:
            return None
        return self.proc.pid

    def _read(self) -> None:
        stream = self.proc.stdout
        if stream is None:
            return
        for line in stream:
            parsed = parse_hashrate(line)
            if parsed is None:
                continue
            self.hashrate, self.unit = parsed
            self.hashrate_source = "miner"
        if self.proc.poll() not in (None, 0, -signal.SIGTERM, -signal.SIGKILL):
            self.crashed = True

    def stop(self, grace: float = 8) -> None:
        if self.proc.poll() is not None:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            self.proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait(timeout=5)


class MinerSupervisor:
    def __init__(self) -> None:
        self.miners: dict[str, ManagedMiner] = {}

    def any_running(self) -> bool:
        return any(miner.running for miner in self.miners.values())

    def crashed(self) -> bool:
        return any(miner.crashed and not miner.running for miner in self.miners.values())

    def reconcile(self, choices: list[WorkloadChoice], argv_builder) -> str | None:
        wanted = {choice.workload_id: choice for choice in choices}
        for workload_id in list(self.miners):
            if workload_id not in wanted or not self.miners[workload_id].running:
                self.miners[workload_id].stop()
                del self.miners[workload_id]
        error = None
        for workload_id, choice in wanted.items():
            current = self.miners.get(workload_id)
            if current is not None and current.running:
                continue
            try:
                argv = argv_builder(choice)
            except LaunchError as exc:
                error = str(exc)
                continue
            try:
                self.miners[workload_id] = ManagedMiner(choice, argv)
            except OSError as exc:
                error = f"Could not start {choice.miner}: {exc}"
        return error

    def stop_all(self) -> None:
        for miner in list(self.miners.values()):
            miner.stop()
        self.miners.clear()

    def snapshots(self) -> list[dict]:
        rows = []
        for miner in self.miners.values():
            choice = miner.choice
            hashrate = miner.hashrate if miner.hashrate is not None else choice.hashrate
            rows.append(
                {
                    "id": choice.workload_id,
                    "coin": choice.coin,
                    "coin_name": choice.coin_name,
                    "algorithm": choice.algorithm,
                    "device": choice.device_class,
                    "label": choice.devices_label,
                    "hashrate": hashrate,
                    "unit": miner.unit,
                    "source": miner.hashrate_source if miner.hashrate is not None else "estimate",
                    "pid": miner.pid,
                    "draw_watts": choice.estimated_draw_watts,
                }
            )
        return rows
