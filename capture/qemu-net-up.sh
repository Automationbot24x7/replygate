#!/bin/bash
# Bring up the host network QNX's mkqnximage expects for QEMU (bridge br0 + DHCP), WSL-safe.
# QNX's own net.sh starts dnsmasq with DNS on, which clashes with WSL's DNS on 10.255.255.254,
# so we run dnsmasq for DHCP only (--port=0). Safe to run again after every WSL restart.
set -e
H=/usr/lib/qemu/qemu-bridge-helper
[ -u "$H" ] || { chown 0 "$H"; chmod u+s "$H"; }
mkdir -p /etc/qemu
grep -qs '^allow br0' /etc/qemu/bridge.conf || echo "allow br0" >> /etc/qemu/bridge.conf
brctl show | grep -q '^br0' || brctl addbr br0
ifconfig br0 172.31.1.1/24 up
if ! pgrep -f 'dnsmasq.*interface=br0' >/dev/null; then
  dnsmasq --port=0 --interface=br0 --bind-interfaces --except-interface=lo \
          --dhcp-range=172.31.1.2,172.31.1.254 --dhcp-leasefile=/var/lib/misc/dnsmasq-br0.leases
fi
echo "br0 up: $(ip -4 -o addr show br0 | awk '{print $4}'); dhcp: $(pgrep -f 'dnsmasq.*interface=br0' >/dev/null && echo running)"
