from __future__ import annotations

import os
import pty
import re
import signal
import subprocess
import sys
import threading
from collections import deque

from solfleet.models import WorkloadChoice

POOL_RE = re.compile(r"^[A-Za-z0-9.\-]{1,253}:[0-9]{2,5}$")
WALLET_RE = re.compile(r"^[A-Za-z0-9]{20,128}$")
# A standard Zano address starts with Zx and is about 97 base58 characters.
ZANO_WALLET_RE = re.compile(r"^Zx[1-9A-HJ-NP-Za-km-z]{90,120}$")
WORKER_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
HASH_LINE = re.compile(r"speed\s+10s/60s/15m\s+([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
HASH_UNIT = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(kH/s|MH/s|GH/s|H/s)\s*$", re.IGNORECASE)
SRB_TOTAL = re.compile(
    r"Total:\s*([0-9]+(?:\.[0-9]+)?)\s*(kH/s|MH/s|GH/s|H/s)\b",
    re.IGNORECASE,
)
# SRBMiner 3.9.9 prints the live rate in a stats table, not on a Total: line.
# The console row looks like: "Hashrate                  12.34 MH/s".
SRB_TABLE = re.compile(
    r"(?:^|\]\s+)Hashrate\s+([0-9]+(?:\.[0-9]+)?)\s*(kH/s|MH/s|GH/s|H/s)\b",
    re.IGNORECASE,
)
MINER_LOG = re.compile(r"^\[\d{4}-\d{2}-\d{2} ")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# 2Miners shows the rig name only up to 32 characters.
RIG_ID_MAX = 32
# Keep the start of a miner run and the latest lines. Older middle lines are dropped.
LOG_HEAD_LINES = 40
LOG_TAIL_LINES = 80
LOG_LINE_CHARS = 220


class RecentLog:
    """A short miner log. The first lines and the latest lines are kept."""

    def __init__(self) -> None:
        self._head: list[str] = []
        self._tail: deque[str] = deque(maxlen=LOG_TAIL_LINES)
        self._count = 0

    def add(self, line: str) -> None:
        text = line.strip()[:LOG_LINE_CHARS]
        if not text:
            return
        self._count += 1
        if len(self._head) < LOG_HEAD_LINES:
            self._head.append(text)
        self._tail.append(text)

    def lines(self) -> list[str]:
        if self._count <= LOG_HEAD_LINES:
            return list(self._head)
        tail = list(self._tail)
        if self._count <= LOG_TAIL_LINES:
            return tail
        if self._count <= LOG_HEAD_LINES + LOG_TAIL_LINES:
            return self._head + tail[-(self._count - LOG_HEAD_LINES) :]
        return self._head + ["…"] + tail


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
        "--cpu-no-yield",
        "--randomx-1gb-pages",
        "--no-color",
        "--donate-level",
        "1",
    ]


SRB_ALGORITHMS = {"kawpow", "progpow_zano"}
# WildRig names ProgPowZ as progpowz. The catalog keeps SRBMiner's progpow_zano.
WILDRIG_ALGORITHMS = {"kawpow": "kawpow", "progpow_zano": "progpowz"}
WILDRIG_WINDOW = re.compile(
    r"^10s:\s+([0-9]+(?:\.[0-9]+)?)\s*(Kh/s|Mh/s|Gh/s|Th/s|H/s)\b",
    re.IGNORECASE,
)
WILDRIG_UNIT = {
    "h/s": "H/s",
    "kh/s": "kH/s",
    "mh/s": "MH/s",
    "gh/s": "GH/s",
    "th/s": "TH/s",
}


def build_srbminer(
    binary: str,
    *,
    pool: str,
    wallet: str,
    worker: str,
    devices: list[int],
    algorithm: str = "kawpow",
) -> list[str]:
    _require(POOL_RE, pool, "Pool")
    wallet_re = ZANO_WALLET_RE if algorithm == "progpow_zano" else WALLET_RE
    _require(wallet_re, wallet, "Wallet")
    _require(WORKER_RE, worker, "Worker name")
    if algorithm not in SRB_ALGORITHMS:
        raise LaunchError(f"SRBMiner cannot run {algorithm}.")
    worker = worker[:RIG_ID_MAX]
    if not devices:
        raise LaunchError("SRBMiner needs at least one GPU index.")
    return [
        binary,
        "--algorithm",
        algorithm,
        "--pool",
        pool,
        "--wallet",
        f"{wallet}.{worker}",
        "--password",
        "x",
        "--disable-cpu",
        "--gpu-id",
        ",".join(str(index) for index in devices),
        "--hashrate-report-interval",
        "10",
    ]


def build_wildrig(
    binary: str,
    *,
    pool: str,
    wallet: str,
    worker: str,
    devices: list[int],
    algorithm: str = "kawpow",
) -> list[str]:
    _require(POOL_RE, pool, "Pool")
    wallet_re = ZANO_WALLET_RE if algorithm == "progpow_zano" else WALLET_RE
    _require(wallet_re, wallet, "Wallet")
    _require(WORKER_RE, worker, "Worker name")
    wild_algo = WILDRIG_ALGORITHMS.get(algorithm)
    if wild_algo is None:
        raise LaunchError(f"WildRig cannot run {algorithm}.")
    if not devices:
        raise LaunchError("WildRig needs at least one GPU index.")
    worker = worker[:RIG_ID_MAX]
    # WildRig sends --worker as user@worker. LuckyPool rejects that Zano login.
    # The bare wallet is the user, and the machine name is the password.
    if algorithm == "progpow_zano":
        login = ["--user", wallet, "--pass", worker]
    else:
        login = ["--user", wallet, "--worker", worker, "--pass", "x"]
    return [
        binary,
        "--algo",
        wild_algo,
        "--url",
        f"stratum+tcp://{pool}",
        *login,
        "--gpu-list",
        ",".join(str(index) for index in devices),
        "--ui-plain",
        "--ui-no-color",
        "--ui-print-time",
        "10",
        "--no-watchdog",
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
    if choice.miner == "srbminer":
        return build_srbminer(
            binary,
            pool=pool,
            wallet=wallet,
            worker=worker,
            devices=choice.device_indices,
            algorithm=choice.algorithm,
        )
    if choice.miner == "wildrig":
        return build_wildrig(
            binary,
            pool=pool,
            wallet=wallet,
            worker=worker,
            devices=choice.device_indices,
            algorithm=choice.algorithm,
        )
    raise LaunchError(f"No launcher for miner {choice.miner}.")


def plain_line(line: str) -> str:
    return ANSI.sub("", line).strip()


def parse_hashrate(line: str) -> tuple[float, str] | None:
    line = plain_line(line)
    wildrig = WILDRIG_WINDOW.search(line)
    if wildrig:
        unit = WILDRIG_UNIT.get(wildrig.group(2).lower(), wildrig.group(2))
        return float(wildrig.group(1)), unit
    total = SRB_TOTAL.search(line)
    if total:
        return float(total.group(1)), total.group(2)
    table = SRB_TABLE.search(line)
    if table:
        return float(table.group(1)), table.group(2)
    match = HASH_LINE.search(line)
    if not match:
        return None
    unit_match = HASH_UNIT.search(line.strip())
    unit = unit_match.group(2) if unit_match else "H/s"
    return float(match.group(1)), unit


def waiting_detail(problem: str, last_line: str) -> str:
    if problem:
        return problem
    lowered = last_line.lower()
    if "share stats" in lowered:
        return "SRBMiner is running. The share-stats line is not a hashrate."
    if last_line and not MINER_LOG.match(last_line) and set(last_line) - {"-", " "}:
        return last_line
    return "Waiting for the miner to report a rate."


class ManagedMiner:
    def __init__(self, choice: WorkloadChoice, argv: list[str]):
        self.choice = choice
        self.argv = argv
        self.hashrate: float | None = None
        self.unit: str = choice.hashrate_unit
        self.hashrate_source = "estimate"
        self.crashed = False
        self.failure: str | None = None
        self._last_line = ""
        self._problem = ""
        self.log = RecentLog()
        self._master: int | None = None
        # SRBMiner writes nothing and exits when stdout is a pipe. A terminal keeps it mining.
        if choice.miner == "srbminer":
            master, slave = pty.openpty()
            self._master = master
            self.proc = subprocess.Popen(
                argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave)
        else:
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
        if self._master is not None:
            stream = os.fdopen(self._master, "r", buffering=1, errors="replace")
            self._master = None
        else:
            stream = self.proc.stdout
        if stream is None:
            return
        try:
            for line in stream:
                text = plain_line(line)
                if text:
                    self._last_line = text
                    self.log.add(text)
                    lowered = text.lower()
                    if any(word in lowered for word in ("error", "no gpu", "cannot", "failed", "unable")):
                        self._problem = text
                parsed = parse_hashrate(text)
                if parsed is None:
                    continue
                self.hashrate, self.unit = parsed
                self.hashrate_source = "miner"
        except OSError:
            pass
        code = self.proc.poll()
        if code is None:
            try:
                code = self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                code = self.proc.poll()
        if code not in (None, -signal.SIGTERM, -signal.SIGKILL):
            self.crashed = True
            self.failure = self._problem or self._last_line or f"{self.choice.coin_name} miner stopped."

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
        self._kept_logs: dict[str, dict] = {}

    def any_running(self) -> bool:
        return any(miner.running for miner in self.miners.values())

    def crashed(self) -> bool:
        return any(miner.crashed and not miner.running for miner in self.miners.values())

    def reconcile(self, choices: list[WorkloadChoice], argv_builder) -> str | None:
        wanted = {choice.workload_id: choice for choice in choices}
        error = None
        for workload_id in list(self.miners):
            miner = self.miners[workload_id]
            if workload_id not in wanted or not miner.running:
                if not miner.running and miner.failure:
                    error = miner.failure
                miner.stop()
                self._remember_log(miner)
                del self.miners[workload_id]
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
            self._remember_log(miner)
        self.miners.clear()

    def logs(self) -> list[dict]:
        rows = []
        live = set()
        for miner in self.miners.values():
            live.add(miner.choice.workload_id)
            row = self._log_row(miner)
            self._kept_logs[miner.choice.workload_id] = row
            if row["lines"]:
                rows.append(row)
        for workload_id, row in self._kept_logs.items():
            if workload_id not in live and row["lines"]:
                rows.append(row)
        return rows

    def _remember_log(self, miner: ManagedMiner) -> None:
        row = self._log_row(miner)
        if row["lines"]:
            self._kept_logs[miner.choice.workload_id] = row

    def _log_row(self, miner: ManagedMiner) -> dict:
        return {
            "id": miner.choice.workload_id,
            "coin": miner.choice.coin,
            "coin_name": miner.choice.coin_name,
            "lines": miner.log.lines(),
        }

    def snapshots(self) -> list[dict]:
        rows = []
        for miner in self.miners.values():
            choice = miner.choice
            rows.append(
                {
                    "id": choice.workload_id,
                    "coin": choice.coin,
                    "coin_name": choice.coin_name,
                    "algorithm": choice.algorithm,
                    "device": choice.device_class,
                    "label": choice.devices_label,
                    "hashrate": miner.hashrate,
                    "unit": miner.unit,
                    "source": "miner" if miner.hashrate is not None else "unreported",
                    "detail": None if miner.hashrate is not None else waiting_detail(
                        miner._problem, miner._last_line
                    ),
                    "pid": miner.pid,
                    "draw_watts": choice.estimated_draw_watts,
                }
            )
        return rows
