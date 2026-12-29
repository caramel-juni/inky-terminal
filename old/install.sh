#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
[[ $(id -un) == juni && $HOME == /home/juni ]] || { echo "Run as juni without sudo"; exit 1; }
test -r "$HOME/e-Paper/RaspberryPi_JetsonNano/python/lib/waveshare_epd/epd7in5_V2.py" || { echo "Missing Waveshare V2 driver"; exit 1; }
for group in input spi gpio; do getent group "$group" >/dev/null || { echo "Missing group $group"; exit 1; }; done
sudo apt-get install -y python3-evdev python3-pil fonts-dejavu-core
/usr/bin/python3 -c 'import evdev, PIL, spidev'
/usr/bin/python3 -m py_compile inky_terminal_service.py inky-ssh.py
mkdir -p "$HOME/inky"
for file in inky_terminal_service.py inky-ssh.py; do
    if ! [[ "$file" -ef "$HOME/inky/$file" ]]; then
        install -b -m 755 "$file" "$HOME/inky/"
    fi
done
sudo install -b -m 644 inky-terminal.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable inky-terminal.service
sudo systemctl restart inky-terminal.service
sudo systemctl --no-pager status inky-terminal.service
