#!/bin/sh
# A few seconds of ordinary QNX 8.0 activity using only stock components:
# filesystem + disk driver (devb-eide), pipes (pipe), networking (io-sock), process launch (procnto), logging (slogger2).
find /usr/lib -name '*.so*' > /tmp/wl-find.txt 2>/dev/null
ls -lR /usr/bin > /dev/null 2>&1
cat /etc/passwd /etc/group | sort | uniq -c > /tmp/wl-sort.txt
ping -c 3 -i 0.2 172.31.1.1 > /tmp/wl-ping.txt 2>&1
slog2info > /tmp/wl-slog.txt 2>&1
pidin -f anN > /tmp/wl-pidin.txt 2>&1
dd if=/dev/zero of=/tmp/wl-dd.bin bs=64k count=64 2>/dev/null; sync; rm -f /tmp/wl-dd.bin
