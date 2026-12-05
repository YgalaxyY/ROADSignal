#!/usr/bin/env bash
set -euo pipefail

version='@ROADSIGNAL_VERSION@'
bundle=$(realpath -- "$0")
payload() {
    local offset
    offset=$(awk '/^__ROADSIGNAL_PAYLOAD__$/ {print NR+1; exit}' "$bundle")
    test -n "$offset"
    tail -n "+$offset" -- "$bundle"
}

case "${1:-}" in
    --list) payload | tar -tzf -; exit ;;
    --help) printf 'ROADSignal %s\nUsage: sudo bash %s [--start]\n       bash %s --list\n' "$version" "$0" "$0"; exit ;;
    ''|--start) test "$#" -le 1 ;;
    *) printf 'Use --help for supported options.\n' >&2; exit 2 ;;
esac

if [[ $EUID -ne 0 ]]; then
    printf 'Run the installer with sudo.\n' >&2
    exit 2
fi
. /etc/os-release
if [[ $ID != ubuntu || $VERSION_ID != 24.04 || $(uname -m) != x86_64 || ! -d /run/systemd/system ]]; then
    printf 'This installer targets Ubuntu 24.04 x86_64 with systemd.\n' >&2
    exit 2
fi
active_state=$(systemctl is-active roadsignal.service || true)
if [[ -z $active_state ]]; then
    printf 'Could not read the systemd service state.\n' >&2
    exit 2
fi
case "$active_state" in
    active|activating|deactivating|reloading)
        printf 'Stop roadsignal.service before installing an update.\n' >&2
        exit 2 ;;
esac

root=/opt/roadsignal
release="$root/releases/$version"
config=/etc/roadsignal/roadsignal.env
install -d -m 0755 "$root/releases" "$root/browsers" "$release"
if [[ ! -f "$release/.installed" ]]; then
    payload | tar -xzf - --no-same-owner --no-same-permissions -C "$release"
    apt-get update
    apt-get install -y python3-venv libgl1 libglib2.0-0t64 ca-certificates
    python3 -m venv "$release/.venv"
    "$release/.venv/bin/python" -m pip install -r "$release/requirements.txt"
    PLAYWRIGHT_BROWSERS_PATH="$root/browsers" PLAYWRIGHT_SKIP_BROWSER_GC=1 \
        "$release/.venv/bin/python" -m playwright install --with-deps chromium
    touch "$release/.installed"
fi

if ! id -u roadsignal >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/lib/roadsignal --shell /usr/sbin/nologin roadsignal
fi
install -d -o roadsignal -g roadsignal -m 0700 /var/lib/roadsignal
install -d -m 0700 /etc/roadsignal
if [[ ! -e $config ]]; then
    install -m 0600 "$release/deploy/roadsignal.env.example" "$config"
fi
ln -sfnT "$release" "$root/current"
install -m 0644 "$release/deploy/roadsignal.service" /etc/systemd/system/roadsignal.service
systemd-analyze verify /etc/systemd/system/roadsignal.service
systemctl daemon-reload
if [[ ${1:-} == --start ]]; then
    systemctl start roadsignal
    systemctl enable roadsignal
else
    printf 'Installed %s. Configure %s and run: sudo systemctl enable --now roadsignal\n' "$version" "$config"
fi
exit
__ROADSIGNAL_PAYLOAD__
