# Running the QNX 8.0 QEMU target under WSL2 (Ubuntu 24.04)

`mkqnximage --type=qemu` is supported on an Ubuntu host. Under WSL2 it works with three adjustments.

1. **KVM:** WSL2 on Windows 11 exposes `/dev/kvm`; install QEMU with `apt install qemu-system-x86 qemu-utils bridge-utils net-tools dnsmasq-base`.
2. **Bridge network:** mkqnximage expects a bridge `br0` (172.31.1.1/24), a setuid `qemu-bridge-helper` and a DHCP server. QNX's own `net.sh` starts dnsmasq with DNS enabled, which clashes with WSL's DNS on 10.255.255.254. `capture/qemu-net-up.sh` (run as root) sets up the same network with dnsmasq for DHCP only (`--port=0`). Run it again after every WSL restart.
3. **Keep QEMU running:** start the image detached, for example
   `setsid -f bash -c 'source ~/qnx800/qnxsdp-env.sh; cd qemu; exec mkqnximage --run=-h'`,
   and keep one WSL session open (WSL stops the VM when no session is left).

Tips:
- Do not use `QNX_TARGET` as a variable name in your own scripts: the SDP environment already uses it.
- When starting servers on the target over ssh, use `nohup ... >/dev/null 2>&1 &` and `</dev/null`, or the ssh session will not close.
- From Windows, call scripts with `wsl -d Ubuntu-24.04 -e bash -c '...'`; `wsl -- bash -lc` lets the login shell expand variables first.
