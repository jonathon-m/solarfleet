"""Which GPU miner can drive a card.

SRBMiner-MULTI 3.9.9 lists Pascal and newer NVIDIA cards, and AMD cards from
the RX 470 upward, plus Vega, RDNA, and BC-250. GCN 2 and GCN 3 Radeon cards
are outside that list. Those GCN 2 and GCN 3 cards are left idle: no miner
produced valid Zano hashes on the R9 380.
"""

from __future__ import annotations

import re

from solfleet.models import GpuInfo

# Cards SRBMiner dropped. WildRig still runs KawPow and ProgPowZ on GCN 2 and GCN 3.
WILDRIG_AMD = re.compile(
    r"\b(?:"
    r"tonga|hawaii|fiji|bonaire|grenada|"
    r"gfx80[23]|"
    r"r9\s*285|r9\s*380|r9\s*290x?|r9\s*390x?|r9\s*295x?2?|"
    r"r9\s*fury|r9\s*nano|"
    r"r7\s*260x?|r7\s*360"
    r")\b",
    re.IGNORECASE,
)


def srbminer_supports(gpu: GpuInfo) -> bool:
    """False only for a card SRBMiner no longer lists."""
    if gpu.vendor == "amd" and WILDRIG_AMD.search(gpu.model):
        return False
    return gpu.vendor in {"nvidia", "amd"}


def wildrig_card(gpu: GpuInfo) -> bool:
    """True for a GCN card SRBMiner does not list."""
    return gpu.vendor == "amd" and WILDRIG_AMD.search(gpu.model) is not None


def wildrig_supports(gpu: GpuInfo) -> bool:
    """These cards stay idle. No tried miner produced valid Zano hashes."""
    return False
