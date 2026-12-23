"""Read wallet balances for the coins configured in the app.

Ravencoin and Ethereum Classic publish an address balance. Monero does not: only the
pool's unpaid amount can be shown, and it is labeled as unpaid, not as the wallet.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import httpx

from solfleet.config import iso, utcnow
from solfleet.provisioning import COIN_NAMES, COINS, DEFAULT_POOLS, usable_pools, usable_wallets

logger = logging.getLogger("solfleet.balances")

_B58 = "1-9A-HJ-NP-Za-km-z"
ADDRESS_RE = {
    "XMR": re.compile(rf"^[48][{_B58}]{{94}}$|^4[{_B58}]{{105}}$"),
    "RVN": re.compile(rf"^R[{_B58}]{{25,40}}$"),
    "ETC": re.compile(r"^0x[0-9a-fA-F]{40}$"),
}
# 2Miners base units: RVN 10^8, ETC Shannon 10^9. C3Pool uses 10^12 atomic units.
POOL_SCALE = {"XMR": 10**12, "RVN": 10**8, "ETC": 10**9}
UNITS = {"XMR": "XMR", "RVN": "RVN", "ETC": "ETC"}
# Default pool payouts. A miner can raise these on the pool's own settings page.
PAYOUT_AT = {
    ("RVN", "2miners.com"): 10.0,
    ("ETC", "2miners.com"): 0.1,
    ("XMR", "c3pool.com"): 0.005,
    ("XMR", "c3pool.org"): 0.005,
}
ETC_RPC = "https://etc.etcdesktop.com"


def looks_like_address(coin: str, address: str) -> bool:
    pattern = ADDRESS_RE.get(coin)
    return bool(pattern and pattern.fullmatch(address))


def http_post_json(url: str, payload: dict, timeout: float = 4.0) -> tuple[int, object]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "solfleet",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1_000_000)
            return response.status, _decode(raw)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(100_000)
        except Exception:
            raw = b""
        return exc.code, _decode(raw)


def http_get_json(url: str, timeout: float = 4.0) -> tuple[int, object]:
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "solfleet"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1_000_000)
            return response.status, _decode(raw)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(100_000)
        except Exception:
            raw = b""
        return exc.code, _decode(raw)


def collect_balances(settings, fetch=http_get_json, post=http_post_json) -> list[dict]:
    wallets = usable_wallets(getattr(settings, "wallets", {}) or {})
    pools = usable_pools(getattr(settings, "pools", {}) or {})
    rows = []
    for coin in COINS:
        address = wallets.get(coin, "")
        pool = pools.get(coin) or DEFAULT_POOLS.get(coin, "")
        rows.append(_one(coin, address, pool, fetch, post))
    return rows


class NotChecked(Exception):
    """Raised by the placeholder fetcher before the first lookup."""


def publish_home_assistant(settings, rows: list[dict], post=None) -> None:
    """Push numeric states Home Assistant can graph. Addresses are not included."""
    base = (getattr(settings, "ha_base_url", None) or "").rstrip("/")
    token = getattr(settings, "ha_token", None)
    if not base or not token:
        return
    sender = post or _ha_post
    for row in rows:
        coin = row["coin"].lower()
        _put(sender, base, token, f"sensor.solfleet_{coin}_wallet", _wallet_state(row), {
            "friendly_name": f"Solfleet {row['coin_name']} wallet",
            "icon": "mdi:wallet",
            "unit_of_measurement": row["unit"],
            "status": row["wallet_status"],
            "detail": row["wallet_detail"],
        })
        _put(sender, base, token, f"sensor.solfleet_{coin}_unpaid", _pool_state(row), {
            "friendly_name": f"Solfleet {row['coin_name']} unpaid",
            "icon": "mdi:pickaxe",
            "unit_of_measurement": row["unit"],
            "status": row["pool_status"],
            "detail": row["pool_detail"],
        })


class BalanceCache:
    def __init__(self, fetch=http_get_json, interval: float = 120.0):
        self.fetch = fetch
        self.interval = interval
        self.rows: list[dict] = []
        self._mono = 0.0
        self._busy = False
        self._lock = threading.Lock()

    def refresh(self, settings, *, force: bool = False, publish=None) -> None:
        import time

        with self._lock:
            if self._busy:
                return
            if not force and self.rows and time.monotonic() - self._mono < self.interval:
                return
            self._busy = True
        try:
            rows = collect_balances(settings, self.fetch)
            checked = iso(utcnow())
            for row in rows:
                row["checked_at"] = checked
        except Exception:
            logger.warning("balance lookup failed", exc_info=True)
            rows = None
        with self._lock:
            self._busy = False
            if rows is not None:
                self.rows = rows
                self._mono = time.monotonic()
        if rows is not None and publish is not None:
            try:
                publish(settings, rows)
            except Exception:
                logger.warning("could not publish wallet balances to Home Assistant", exc_info=True)

    def snapshot(self, settings) -> list[dict]:
        if self.rows:
            return [dict(row) for row in self.rows]
        return collect_balances(settings, fetch=_not_checked)


def _not_checked(_url: str):
    raise NotChecked()


def _one(coin: str, address: str, pool: str, fetch, post=http_post_json) -> dict:
    unit = UNITS[coin]
    row = {
        "coin": coin,
        "coin_name": COIN_NAMES[coin],
        "unit": unit,
        "wallet_status": "unset",
        "wallet_amount": None,
        "wallet_detail": "No wallet saved in the app.",
        "pool_status": "unset",
        "pool_amount": None,
        "pool_detail": "No pool configured.",
        "pool_page": None,
        "payout_at": None,
        "checked_at": None,
    }
    if not address:
        row["pool_detail"] = "No wallet saved in the app."
        return row
    if not looks_like_address(coin, address):
        row["wallet_status"] = "invalid"
        name = COIN_NAMES[coin]
        article = "an" if name[:1].lower() in "aeiou" else "a"
        row["wallet_detail"] = f"The saved address is not {article} {name} address."
        row["pool_status"] = "invalid"
        row["pool_detail"] = row["wallet_detail"]
        return row
    if coin == "XMR":
        row["wallet_status"] = "private"
        row["wallet_detail"] = "Monero does not publish a balance for an address."
    else:
        _fill_chain(row, coin, address, fetch, post)
    if pool:
        row["payout_at"] = payout_target(coin, pool)
        row["pool_page"] = pool_page(pool, address)
        _fill_pool(row, coin, address, pool, fetch)
    else:
        row["pool_status"] = "unset"
        row["pool_detail"] = "No pool configured."
    return row


def pool_page(pool: str, address: str) -> str | None:
    host = pool.rsplit(":", 1)[0].lower()
    if host.endswith("2miners.com"):
        return f"https://{host}/account/{quote(address, safe='')}"
    return None


def payout_target(coin: str, pool: str) -> float | None:
    host = pool.rsplit(":", 1)[0].lower()
    for (coin_key, suffix), amount in PAYOUT_AT.items():
        if coin == coin_key and host.endswith(suffix):
            return amount
    return None


def _fill_chain(row: dict, coin: str, address: str, fetch, post=http_post_json) -> None:
    quoted = quote(address, safe="")
    if coin == "ETC":
        _fill_etc_chain(row, address, post)
        return
    if coin != "RVN":
        row["wallet_status"] = "unavailable"
        row["wallet_detail"] = "This coin does not publish a chain balance."
        return
    url = f"https://api.ravencoinexplorer.com/api/v1/address/{quoted}?utxo_limit=0"
    try:
        status, body = fetch(url)
    except NotChecked:
        row["wallet_status"] = "pending"
        row["wallet_detail"] = "Checking the explorer."
        return
    except Exception:
        row["wallet_status"] = "unavailable"
        row["wallet_detail"] = "The explorer did not answer."
        return
    if status == 404:
        row["wallet_status"] = "ok"
        row["wallet_amount"] = 0.0
        row["wallet_detail"] = "No coins have been seen at this address."
        return
    if status != 200 or not isinstance(body, dict):
        row["wallet_status"] = "unavailable"
        row["wallet_detail"] = "The explorer did not return a balance."
        return
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    amount = _number(data.get("balance_rvn") if isinstance(data, dict) else None)
    if amount is None:
        row["wallet_status"] = "unavailable"
        row["wallet_detail"] = "The explorer did not return a balance."
        return
    row["wallet_status"] = "ok"
    row["wallet_amount"] = amount
    row["wallet_detail"] = "On the Ravencoin chain."


def _fill_etc_chain(row: dict, address: str, post) -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_getBalance",
        "params": [address, "latest"],
    }
    try:
        status, body = post(ETC_RPC, payload)
    except NotChecked:
        row["wallet_status"] = "pending"
        row["wallet_detail"] = "Checking the explorer."
        return
    except Exception:
        row["wallet_status"] = "unavailable"
        row["wallet_detail"] = "The explorer did not answer."
        return
    if status != 200 or not isinstance(body, dict):
        row["wallet_status"] = "unavailable"
        row["wallet_detail"] = "The explorer did not return a balance."
        return
    raw = body.get("result")
    if not isinstance(raw, str) or not raw.startswith("0x"):
        row["wallet_status"] = "unavailable"
        row["wallet_detail"] = "The explorer did not return a balance."
        return
    try:
        wei = int(raw, 16)
    except ValueError:
        row["wallet_status"] = "unavailable"
        row["wallet_detail"] = "The explorer did not return a balance."
        return
    row["wallet_status"] = "ok"
    row["wallet_amount"] = wei / 10**18
    row["wallet_detail"] = "On the Ethereum Classic chain."


def _fill_pool(row: dict, coin: str, address: str, pool: str, fetch) -> None:
    host = pool.rsplit(":", 1)[0].lower()
    quoted = quote(address, safe="")
    if host.endswith("supportxmr.com"):
        url = f"https://supportxmr.com/api/miner/{quoted}/stats"
        scale = 10**12
        field = "amtDue"
        nested = False
    elif host.endswith("moneroocean.stream"):
        url = f"https://api.moneroocean.stream/miner/{quoted}/stats"
        scale = 10**12
        field = "amtDue"
        nested = False
    elif host.endswith("c3pool.com") or host.endswith("c3pool.org"):
        url = f"https://api.c3pool.com/miner/{quoted}/stats"
        scale = 10**12
        field = "amtDue"
        nested = False
    elif host.endswith("herominers.com"):
        url = f"https://{host}/api/stats_address?address={quoted}"
        scale = POOL_SCALE[coin]
        field = "balance"
        nested = True
    elif host.endswith("2miners.com"):
        url = f"https://{host}/api/accounts/{quoted}/stats"
        scale = POOL_SCALE[coin]
        field = "balance"
        nested = True
    else:
        row["pool_status"] = "unsupported"
        row["pool_detail"] = "This pool does not publish a public balance."
        return
    try:
        status, body = fetch(url)
    except NotChecked:
        row["pool_status"] = "pending"
        row["pool_detail"] = "Checking the pool."
        return
    except Exception:
        row["pool_status"] = "unavailable"
        row["pool_detail"] = "The pool did not answer."
        return
    if status == 404:
        if host.endswith("2miners.com"):
            row["pool_status"] = "unseen"
            row["pool_amount"] = None
            row["pool_detail"] = "2Miners has not seen a share from this address."
            return
        row["pool_status"] = "ok"
        row["pool_amount"] = 0.0
        row["pool_detail"] = f"Nothing unpaid at {host} yet."
        return
    if status != 200 or not isinstance(body, dict):
        row["pool_status"] = "unavailable"
        row["pool_detail"] = "The pool did not return a balance."
        return
    source = body.get("stats") if nested else body
    if not isinstance(source, dict):
        row["pool_status"] = "unavailable"
        row["pool_detail"] = "The pool did not return a balance."
        return
    amount = _number(source.get(field), scale=scale)
    if amount is None:
        row["pool_status"] = "unavailable"
        row["pool_detail"] = "The pool did not return a balance."
        return
    row["pool_status"] = "ok"
    row["pool_amount"] = amount
    row["pool_detail"] = f"Unpaid at {host}."


def _number(value: object, scale: int | None = None) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if scale:
        number /= Decimal(scale)
    return float(number)


def _decode(raw: bytes) -> object:
    if not raw:
        return None
    try:
        return json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _wallet_state(row: dict) -> str:
    if row["wallet_status"] == "ok" and row["wallet_amount"] is not None:
        return _state_number(row["wallet_amount"])
    return "unavailable"


def _pool_state(row: dict) -> str:
    if row["pool_status"] == "ok" and row["pool_amount"] is not None:
        return _state_number(row["pool_amount"])
    return "unavailable"


def _state_number(amount: float) -> str:
    text = f"{amount:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def _ha_post(url: str, token: str, body: dict) -> None:
    httpx.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        json=body,
        timeout=4,
    )


def _put(sender, base: str, token: str, entity: str, state: str, attributes: dict) -> None:
    sender(f"{base}/api/states/{entity}", token, {"state": state, "attributes": attributes})
