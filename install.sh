#!/bin/bash
# Run on the Pi: sudo bash install.sh   (from the folder holding these files)
set -e
apt-get install -y python3-venv python3-pil python3-spidev python3-gpiozero python3-lgpio python3-dbus-next python3-evdev python3-numpy alsa-utils espeak-ng librsvg2-bin bluez fonts-dejavu-core
mkdir -p /opt/edeck
cp -r edeck_server.py edeck_voice.py edeck_ai.py docs /opt/edeck/
[ -d /opt/edeck/venv ] || python3 -m venv --system-site-packages /opt/edeck/venv
/opt/edeck/venv/bin/pip install -q faster-whisper anthropic
# Short press of the Pi 5 power button = "listen" (holding it still forces power off)
mkdir -p /etc/systemd/logind.conf.d
printf '[Login]\nHandlePowerKey=ignore\n' > /etc/systemd/logind.conf.d/edeck.conf
systemctl kill -s HUP systemd-logind || true
rfkill unblock bluetooth || true
# BlueZ's MIDI plugin probes phones/laptops that connect and drops the link when pairing is refused
mkdir -p /etc/systemd/system/bluetooth.service.d
printf '[Service]\nExecStart=\nExecStart=/usr/libexec/bluetooth/bluetoothd -P midi\n' > /etc/systemd/system/bluetooth.service.d/edeck.conf
systemctl daemon-reload
systemctl restart bluetooth
systemctl enable --now bluetooth
cp edeck.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable edeck
systemctl restart edeck
echo "EDeck installed. Open http://$(hostname -I | awk '{print $1}')/ on your phone."
