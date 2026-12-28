#!/bin/bash
# Install the Solfleet controller onto an Ubuntu Server machine that is
# already installed. This does not decide that electricity is available.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run this provisioner as root." >&2
  exit 1
fi

ROOT=$(cd "$(dirname "$0")" && pwd)
APP="${ROOT}/app"
if [[ ! -f "${APP}/pyproject.toml" ]]; then
  echo "Missing ${APP}. Generate a payload with: solfleet flash plan" >&2
  exit 1
fi

if ! id ssmf >/dev/null 2>&1; then
  useradd --system --create-home --home-dir /var/lib/solfleet --shell /usr/sbin/nologin ssmf
fi
usermod -aG render,video ssmf || true

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 python3-venv python3-pip ethtool pciutils curl ca-certificates openssh-server wpasupplicant

install -d -m 0755 /opt/solfleet-src /opt/solfleet
cp -a "${APP}/." /opt/solfleet-src/
python3 -m venv /opt/solfleet/venv
/opt/solfleet/venv/bin/pip install --upgrade pip
/opt/solfleet/venv/bin/pip install /opt/solfleet-src
if [[ ! -x /opt/solfleet/venv/bin/solfleet ]]; then
  echo "pip install did not create /opt/solfleet/venv/bin/solfleet." >&2
  exit 1
fi

install -d -m 0750 -o root -g ssmf /etc/solfleet
install -d -m 0700 -o ssmf -g ssmf /etc/solfleet/secrets
if [[ ! -f /etc/solfleet/machine.yaml ]]; then
  install -m 0640 -o root -g ssmf "${ROOT}/machine.yaml" /etc/solfleet/machine.yaml
fi
if [[ ! -f /etc/solfleet/secrets/client.yaml ]]; then
  install -m 0600 -o ssmf -g ssmf "${ROOT}/secrets.yaml" /etc/solfleet/secrets/client.yaml
fi

install -m 0755 "${ROOT}/solfleet-wol" /usr/local/sbin/solfleet-wol
install -m 0755 "${ROOT}/solfleet-shutdown" /usr/local/sbin/solfleet-shutdown
install -m 0755 "${ROOT}/solfleet-reboot" /usr/local/sbin/solfleet-reboot
install -m 0755 "${ROOT}/solfleet-randomx-recover" /usr/local/sbin/solfleet-randomx-recover
install -m 0755 "${ROOT}/solfleet-install-miners" /usr/local/sbin/solfleet-install-miners
install -m 0755 "${ROOT}/solfleet-install-runtime" /usr/local/sbin/solfleet-install-runtime
install -m 0755 "${ROOT}/solfleet-client-update" /usr/local/sbin/solfleet-client-update
install -m 0755 "${ROOT}/solfleet-tune-randomx" /usr/local/sbin/solfleet-tune-randomx
install -m 0755 "${ROOT}/solfleet-ignore-lid" /usr/local/sbin/solfleet-ignore-lid
install -m 0755 "${ROOT}/solfleet-wifi" /usr/local/sbin/solfleet-wifi
install -m 0755 "${ROOT}/solfleet-gpu-clocks" /usr/local/sbin/solfleet-gpu-clocks
install -m 0440 "${ROOT}/sudoers" /etc/sudoers.d/solfleet
install -m 0644 "${ROOT}/solfleet-miner.service" /etc/systemd/system/solfleet-miner.service
install -m 0644 "${ROOT}/solfleet-miners.service" /etc/systemd/system/solfleet-miners.service
install -m 0644 "${ROOT}/solfleet-runtime.service" /etc/systemd/system/solfleet-runtime.service
install -m 0644 "${ROOT}/solfleet-update.service" /etc/systemd/system/solfleet-update.service
install -m 0644 "${ROOT}/solfleet-wol.service" /etc/systemd/system/solfleet-wol.service
install -m 0644 "${ROOT}/70-wol.rules" /etc/udev/rules.d/70-solfleet-wol.rules
install -m 0644 "${ROOT}/20-solfleet-msr.rules" /etc/udev/rules.d/20-solfleet-msr.rules
install -d -m 0755 /usr/lib/systemd/system-shutdown
install -m 0755 "${ROOT}/solfleet-wol-shutdown" /usr/lib/systemd/system-shutdown/solfleet-wol

systemctl daemon-reload
udevadm control --reload-rules || true
systemctl enable solfleet-wol.service
systemctl restart solfleet-wol.service || true
systemctl enable solfleet-update.service
systemctl enable solfleet-runtime.service
systemctl enable solfleet-miners.service
systemctl enable solfleet-miner.service
/usr/local/sbin/solfleet-install-miners || true
/usr/local/sbin/solfleet-tune-randomx || true
/usr/local/sbin/solfleet-ignore-lid || true
systemctl restart solfleet-miner.service
/usr/local/sbin/solfleet-install-runtime || true

echo
echo "Solfleet controller is installed and will start on every boot."
echo "It stays idle until the orchestrator grants a lease. Check:"
echo "  systemctl status solfleet-miner.service"
echo "  /opt/solfleet/venv/bin/solfleet doctor --config /etc/solfleet/machine.yaml"
