#!/bin/bash
# Runs inside the integration container.
set -euo pipefail

step() { echo "== $*"; }
fail() { echo "FAIL: $*" >&2; journalctl -u 'nmdog@*' --no-pager | tail -40 >&2; exit 1; }

wait_for() {
    local secs=$1; shift
    local end=$((SECONDS + secs))
    until "$@"; do
        (( SECONDS < end )) || fail "timed out waiting for: $*"
        sleep 0.5
    done
}

is_up() { nmcli -t -f NAME,STATE connection show --active 2>/dev/null | grep -qx "$1:activated"; }
is_down() { ! is_up "$1"; }

tar -C /opt/root -cf - . | tar -C / -xf - --no-same-owner --no-overwrite-dir
systemctl daemon-reload
systemctl start systemd-udevd
udevadm trigger --subsystem-match=net
udevadm settle
systemctl restart NetworkManager
wait_for 20 bash -c "nmcli -t general >/dev/null 2>&1 && nmcli -t connection show >/dev/null 2>&1"
sleep 2

ip netns add peer
ip link add v0 type veth peer name v1
ip link set v1 netns peer
ip -n peer link set lo up
ip -n peer addr add 10.9.0.1/24 dev v1
ip -n peer link set v1 up
nmcli connection add type ethernet ifname v0 con-name t0 connection.autoconnect no \
    ipv4.method manual ipv4.addresses 10.9.0.2/24 ipv4.gateway 10.9.0.1 ipv6.method disabled
nmcli connection up t0

mkdir -p /srv
snap="/srv/my net.json"
nmdog save -o "$snap"
grep -q '"t0"' "$snap" || fail "snapshot lacks t0"
grep -q eth0 "$snap" && fail "snapshot includes external eth0"

step "load"
nmcli connection down t0
nmdog load < "$snap"
is_up t0 || fail "load did not restore t0"

step "install and up"
echo 'NMDOG_OPTS="--interval 30s --debounce 1s --max-tries 3 --cooldown 5s"' > /etc/nmdog/my_net.conf
nmdog install "$snap"
[ -f /etc/nmdog/my_net.env ] || fail "no env file"
nmdog up
wait_for 10 systemctl is-active nmdog@my_net.service
sleep 2
nmdog status || fail "status should be healthy"

step "event-driven recovery"
nmcli connection down t0
wait_for 15 is_up t0

step "pause and resume"
nmdog pause 1h "$snap" -r test
sleep 2
nmcli connection down t0
sleep 5
is_down t0 || fail "paused watcher restored t0"
{ nmdog status || true; } | grep -q paused || fail "status lacks pause"
nmdog resume "$snap"
wait_for 15 is_up t0

step "networking disabled"
nmcli networking off
wait_for 20 is_up t0

step "NetworkManager stopped"
systemctl stop NetworkManager
wait_for 30 systemctl is-active NetworkManager
wait_for 30 is_up t0

step "health check"
nmdog save -o "$snap" --check gateway
sleep 1
ip -n peer addr del 10.9.0.1/24 dev v1
wait_for 60 bash -c "journalctl -u nmdog@my_net --no-pager | grep -q 'health check gateway failed'"
wait_for 20 bash -c "journalctl -u nmdog@my_net --no-pager | grep -A2 'health check gateway failed' | grep -q 'recovering t0'"
ip -n peer addr add 10.9.0.1/24 dev v1
wait_for 60 bash -c "journalctl -u nmdog@my_net --no-pager | tail -5 | grep -q 'back online'"

step "down and remove"
nmdog down
systemctl is-active -q nmdog@my_net.service && fail "still active"
nmdog remove
[ ! -e /etc/nmdog/my_net.env ] || fail "env file left behind"
[ -f "$snap" ] || fail "snapshot removed"
echo "PASS"
