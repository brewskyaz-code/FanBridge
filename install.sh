#!/bin/bash
# FanBridge installer for Ubuntu.  Run:  sudo bash install.sh
# It installs the program and the service but does NOT start controlling
# fans. You start it yourself after checking the table it prints.
set -e
if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo:  sudo bash install.sh"; exit 1; fi
DIR="$(cd "$(dirname "$0")" && pwd)"
echo "FanBridge folder: $DIR"
if [ ! -f "$DIR/config/userConfig.json" ]; then
  echo "Missing $DIR/config/userConfig.json (the Fan Control config). Stopping."; exit 1
fi

HAD_OLD=no
[ -f /opt/fanbridge/fanbridge.py ] && HAD_OLD=yes

echo "Step 1 of 4: copying the program to /opt/fanbridge ..."
mkdir -p /opt/fanbridge /etc/fanbridge
# The fan map is kept per operating system in /etc/fanbridge. Version 1.0.0
# kept it on the shared drive; move it over if this system made that one.
if [ ! -f /etc/fanbridge/map.json ] && [ "$HAD_OLD" = yes ] && [ -f "$DIR/map.json" ]; then
  cp "$DIR/map.json" /etc/fanbridge/map.json
  mv "$DIR/map.json" "$DIR/map.moved-to-etc.json"
  echo "  moved this system's fan map to /etc/fanbridge/map.json"
fi
cp "$DIR/fanbridge.py" /opt/fanbridge/fanbridge.py

echo "Step 2 of 4: loading the motherboard fan driver (nct6775) ..."
if modprobe nct6775 2>/dev/null; then
  echo nct6775 > /etc/modules-load.d/fanbridge.conf
  echo "  loaded, and set to load at every boot."
else
  echo "  COULD NOT LOAD nct6775. Motherboard fans will show as NOT FOUND below."
fi

echo "Step 3 of 4: creating the service (not started yet) ..."
cat > /etc/systemd/system/fanbridge.service <<EOF
[Unit]
Description=FanBridge - Fan Control curves on Linux
RequiresMountsFor=$DIR
After=multi-user.target

[Service]
ExecStart=/usr/bin/python3 /opt/fanbridge/fanbridge.py run --dir "$DIR"
ExecStopPost=/usr/bin/python3 /opt/fanbridge/fanbridge.py restore --dir "$DIR"
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload

echo "Step 4 of 4: looking for your fans and sensors ..."
python3 /opt/fanbridge/fanbridge.py detect --dir "$DIR"
python3 /opt/fanbridge/fanbridge.py status --dir "$DIR"

if systemctl is-active --quiet fanbridge; then
  systemctl restart fanbridge
  echo "UPDATED. FanBridge was running, so it has been restarted on the new version."
else
  echo "INSTALLED. Nothing is controlling fans yet."
  echo "Check the tables above. When you are happy, start it with:"
  echo "    sudo systemctl enable --now fanbridge"
fi
echo "Web page:  http://127.0.0.1:8203  (in a browser on this PC)"
