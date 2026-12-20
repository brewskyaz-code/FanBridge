# FanBridge

Run your Windows **Fan Control** curves on Linux, from the same config file.

If you dual-boot, you set your fan curves once in [Fan Control](https://github.com/Rem0o/FanControl.Releases) on Windows and then lose them every time you boot Linux. FanBridge is a small Linux service that reads Fan Control's own `userConfig.json`, follows the same curves, and can save curve changes back into that file. Put the file on a drive both systems can see and you have one set of curves everywhere.

![The FanBridge web page showing fan speeds and editable curves](screenshot.png)

FanBridge is an unofficial community tool. It is not affiliated with or endorsed by Fan Control or its author. Fan Control's config format is not documented, so a Fan Control update could break FanBridge.

## Status

Early. It has been tested on **one PC**:

- ASUS ROG Strix X570-E (Nuvoton NCT6798D fan chip), Ryzen 9
- Two NVIDIA RTX 3060 cards on the NVIDIA driver
- Fan Control V289 on Windows 11
- Ubuntu 24.04 and a Debian 13 based system

Other motherboards, AMD and Intel GPUs, and laptops are untested. Reports are welcome.

## What it supports

| Fan Control feature | FanBridge |
|---|---|
| Flat curves | Yes |
| Graph (point) curves | Yes |
| Custom sensor: Max | Yes |
| Hysteresis, response time | Yes |
| Step up / step down | Yes |
| Minimum / maximum percent, offset | Yes |
| Start % / stop % | Yes |
| Manual control value | Yes |
| Other curve types (Linear, Target, Mix, Sync, Trigger, Auto) | No. Those fans are left to the motherboard and flagged. |
| Other custom sensor functions | Treated as Max, with a log warning |
| RPM calibration | No |

Fans that are switched off or hidden in Fan Control are left alone.

Hardware it can drive:

- **Motherboard fans** through the kernel's hwmon drivers (for example `nct6775`).
- **NVIDIA GPU fans** through the NVIDIA driver's management library (NVML). The open `nouveau` driver is not enough for these.
- **CPU temperature** through `k10temp` (AMD) or `coretemp` (Intel).

## The web page

`http://127.0.0.1:8203` shows a card for every fan, laid out like Fan Control's:

- an on/off switch (off hands the fan back to the motherboard)
- the curve it follows
- manual control with a speed slider, marked with a **MANUAL** label while it is on
- the fan's name, which you can click to rename
- the per-fan settings: step up, step down, start %, stop %, offset, minimum % and maximum %

Below the fans are the curves, with editable points.

Changes take effect on the fans right away, and a small note at the top right says they are not saved yet. From there:

- **Save** writes them into the main Fan Control file.
- **Save as…** writes a copy under a name you choose, in the same folder, and leaves the main file alone. Load that copy in Fan Control on Windows if you want to use it there.
- **Discard** goes back to what is in the main file.

## Safety

- If a temperature cannot be read, every fan that depends on it goes to 100%.
- When the service stops or crashes, fans are handed back to the motherboard and to the cards' own control.
- A fan Linux cannot control is left alone and shown as such.
- A fan in manual mode keeps its fixed speed whatever the temperature, the same as in Fan Control. The page marks it so it is not forgotten.
- Every save from the web page first copies the config into `config/backups/` with the date and time.
- The installer never starts controlling fans. You start the service yourself after checking what it found.

You are still responsible for your hardware. Check the tables the installer prints before you start the service, and watch temperatures the first time you put the PC under load.

## Install

You need Python 3 (standard library only), systemd, and root.

1. Put this folder on a drive both Windows and Linux can read and write, for example a shared NTFS partition. Mount it in Linux at a fixed path that is there at boot.
2. Create a `config` folder inside it and put Fan Control's `userConfig.json` there.
3. In Fan Control on Windows, use the three-dot menu, then **Load configuration**, and pick that file. Fan Control then loads and saves that copy.
4. On Linux:

   ```
   cd /path/to/FanBridge
   sudo bash install.sh
   ```

   The installer prints which fans and sensors it matched and what it would set each fan to. Nothing is controlled yet.
5. If the tables look right:

   ```
   sudo systemctl enable --now fanbridge
   ```

6. Open `http://127.0.0.1:8203` on that PC to see the fans and edit curves.

Run `install.sh` again to update.

## Commands

```
sudo python3 /opt/fanbridge/fanbridge.py status  --dir /path/to/FanBridge   # show temps and targets, change nothing
sudo python3 /opt/fanbridge/fanbridge.py detect  --dir /path/to/FanBridge   # rebuild the fan map
sudo python3 /opt/fanbridge/fanbridge.py test "Back Fan" --dir /path/to/FanBridge   # one fan to 100% for 8 seconds
sudo systemctl stop fanbridge       # stop and hand the fans back
sudo journalctl -u fanbridge -n 50  # the log
```

Stop the service before using `test`.

## How matching works

Fan Control names hardware the Windows way (`/lpc/nct6798d/control/1`, `NVApiWrapper/1-GA106-A/control/0`). `detect` matches those to Linux devices and writes the result to `/etc/fanbridge/map.json`. Each Linux install keeps its own map.

- Motherboard control *N* is matched to `pwm(N+1)` on the hwmon chip of the same name.
- NVIDIA cards are matched by chip family and, when two cards share a chip, by the brand in the fan's nickname.

If a match is wrong, edit `/etc/fanbridge/map.json` and add `"manual": true` to the entry you changed so `detect` never overwrites it. To make FanBridge leave a fan alone, set its entry to `{"type": "none", "manual": true}`.

## Known limits

- The web page only answers on the PC itself (`127.0.0.1` or `localhost`) and has no login.
- Fan Control reads the config when it starts, so a save from Linux shows up in Windows at its next start.
- On ASUS boards the `nct6775` driver may need to be loaded by hand. The installer tries this and sets it to load at boot.

## License

MIT. See [LICENSE](LICENSE).
