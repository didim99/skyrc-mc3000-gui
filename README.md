# SKYRC MC3000 Battery Charger GUI

[![PyPI version](https://badge.fury.io/py/skyrc-mc3000-gui.svg)](https://pypi.org/project/skyrc-mc3000-gui/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Cross-platform Python GUI for monitoring and controlling the SKYRC MC3000 battery charger.

## What's new in 1.10.0

- **Session export**: "Export..." offers a session folder - one CSV per
  recorded slot plus a `metadata.json` with the per-slot charger settings,
  profile and battery names, a legend for every coded value, and device
  info - next to the classic single-file CSV.
- **ZIP compression**: a "Compress" checkbox next to the export mode packs
  the single CSV or the whole session folder (as one root directory) into
  a zip archive; the uncompressed files are removed afterwards.
- **Background export**: writing (and compressing) large exports no longer
  freezes the window.
- **Slot settings on connect**: the settings of all four slots are read in
  the background right after connecting, so a session export always has
  them.
- **Cycle statistics**: a "Stats" button on every slot card opens a table
  with one row per continuous charging/discharging phase (time, start/end
  voltage and current, accumulated capacity and energy) - with the values
  either as reported by the charger or calculated, and charge/discharge
  rows tinted green/red. The table can be copied or saved as CSV (with a
  cycle index column), and "I start" is the current measured after the
  charger's soft-start ramp instead of the first near-zero sample.
- **Total elapsed** time of the current record - from the first to the
  last recorded sample, frozen while no data is recorded - shown in the
  graphs header.
- **Battery names**: a text field per slot feeds the session metadata and
  the statistics dialog title.

## What's new in 1.9

- **Internal resistance, energy, average voltage** per slot (USB `0x55`
  bytes 16-17 / 20-21 / 25-26, verified against the SkyRC app), also in the
  graphs and the CSV export.
- **No more freezing**: USB polling runs in a background thread, all USB
  access is serialised, and every answer is checked (command echo + slot).
- **SkyRC app hint**: while the app shows live data via Bluetooth the
  charger stops answering USB - the GUI keeps the last values greyed out
  and says so instead of hanging.
- **Full-run graphs** (up to 48 h, peak downsampling, h:mm:ss axis, restart
  on a new program) and **CSV export** of all slots.
- **Start preview**: "Start" shows what each slot will do and resets
  finished slots automatically (stop, then start).
- **Configure dialog**: unread slots are flagged, restart voltage "OFF" is
  shown, device values are no longer clamped by the spin box ranges,
  settings not used by the selected chemistry/mode are greyed out.
- **Profiles**: "Idle" programs (keep a slot from charging), NiMH AA and
  Li-Ion 21700 capacity tests (Cycle D>C); the old "Capacity Test (D>C)"
  used Refresh mode, which ignores the cycle mode.
- **Theme selector**: Auto (follows the OS), Light, Dark.
- Window title shows the installed version; tests in `tests/`;
  protocol notes in [docs/USB_REALTIME.md](docs/USB_REALTIME.md).

## Features

- Real-time monitoring of all 4 charging slots
- Voltage, current, capacity, temperature, resistance, power, energy display
- Slot configuration with battery type selection
- Profile management (save/load charging profiles)
- Charging graphs with history
- Backup and restore slot configurations
- Color-coded status indicators
- Cross-platform (Windows, macOS, Linux)

## Screenshots

![Charging Mode](screenshots/charger1.png)
*Real-time monitoring with voltage graphs during charging*

![Refresh Mode](screenshots/charger2.png)
*Discharge curves during refresh/analyze mode*

## Installation

### From PyPI

```bash
pip install skyrc-mc3000-gui
```

### From Source

```bash
git clone https://github.com/nuclearcat/SkyRCMC3000-GUI.git
cd SkyRCMC3000-GUI
pip install .
```

### Linux Dependencies

On Linux, you also need libhidapi:
```bash
# Debian/Ubuntu
sudo apt install libhidapi-hidraw0

# Fedora
sudo dnf install hidapi

# Arch
sudo pacman -S hidapi
```

## Usage

### Run the GUI

```bash
mc3000-gui
```

Or run directly from source:
```bash
python main.py
```

### Export Recorded Data

The graphs panel has an "Export..." button with two modes:

- **Session CSV+JSON** (default): creates a folder (default name
  `mc3000_YYYY-MM-DD_HHMM`) with one CSV file per recorded slot
  (`slot-1.csv` ... `slot-4.csv`, same format as the single CSV) and a
  `metadata.json` holding the charger settings of every recorded slot
  (as last read from the device), the profile name each slot was configured
  from, the battery name entered in the slot card, the session
  start/export timestamps, device and firmware info, and the per-slot file
  names and row counts. Slots whose settings were never
  read get `null` there. One `value_maps` legend explains every coded
  value: the `status` column of the CSV files (charging, discharging,
  ... and error codes from 128 up) and the slot settings codes.
  The settings of all four slots are read automatically in the background
  right after connecting, so an export has them even if the Configure
  dialog was never opened; unread slots (e.g. while the SkyRC app is
  showing live data) keep `null` and are reported in the status bar.
  Coded settings values are explained by the `value_maps` legend
  (battery type, operation mode keyed by battery type code, cycle mode).
- **Single CSV**: the previous behavior - one file with all slots.

Between the mode selector and the button, a "Compress" checkbox (on by
default in session mode, off for the single CSV) packs the result into a
zip archive instead: the single CSV as one file, the session as one root
folder holding the CSVs and metadata.json.

The file writing runs in a background thread, so exporting a long session
(up to 48 h per slot) does not freeze the window.

### Cycle Statistics

Every slot card has a "Stats" button (top right, under the slot title).
It opens a table with one row per continuous charging or discharging phase
of the current program run: phase time, start and end voltage, start and
end current (discharge shown negative), and the capacity and energy
accumulated in that phase. The dialog shows a snapshot - press Refresh to
recompute after charging continued.

### Command-line Tools

```bash
# Backup/restore tool
mc3000-backup --help
```

## Linux USB Access

To access the MC3000 without root, create `/etc/udev/rules.d/99-mc3000.rules`:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="0000", ATTR{idProduct}=="0001", MODE="0666"
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0000", ATTRS{idProduct}=="0001", MODE="0666"
```

Then reload:
```bash
sudo udevadm control --reload-rules
sudo udevadm trigger
```

## Documentation

- [Protocol Documentation](docs/protocol.rst) - MC3000 USB HID protocol details
- [Protocol Notes](docs/protocol_notes.md) - Additional protocol observations

## Example Code

### Reading Slot Data

```python
from mc3000_usb import MC3000USB
from mc3000_protocol import parse_slot_data

# Connect to charger
usb = MC3000USB()
usb.connect()

# Get real-time data for slot 0
data = usb.get_slot_data(0)
if data:
    print(f"Voltage: {data.voltage_v:.3f} V")
    print(f"Current: {data.current_ma} mA")
    print(f"Capacity: {data.capacity_mah} mAh")
    print(f"Temperature: {data.temperature_c:.1f} C")

usb.disconnect()
```

### Reading Slot Configuration

```python
from mc3000_usb import MC3000USB

usb = MC3000USB()
usb.connect()

# Get settings for slot 0
settings = usb.get_slot_settings(0)
if settings:
    print(f"Battery Type: {settings.battery_type}")
    print(f"Capacity: {settings.capacity_mah} mAh")
    print(f"Charge Current: {settings.charge_current_ma} mA")

usb.disconnect()
```

### Using Profiles

```python
from mc3000_profiles import ProfileManager

pm = ProfileManager()

# List available profiles
for name in pm.list_profiles():
    print(f"Profile: {name}")

# Get a profile
profile = pm.get_profile("NiMH AA 2000mAh")
```

## Development

### Install Development Dependencies

```bash
pip install -e ".[dev]"
```

### Run Tests

```bash
pytest
```

## Known Limitations

- **No per-slot start**: the USB start command starts every idle slot with a
  cell. Use the built-in "Idle" profiles for slots that should stay idle.
  Finished slots are reset automatically by "Start" (stop, then start).
- **SkyRC app live view blocks USB**: while the app shows live data via
  Bluetooth, the charger does not answer USB. The GUI shows a hint and keeps
  the last values.
- **Disch. End Current** always reads 500 mA - the byte layout of this
  setting is not confirmed yet; set it in the app if it matters.
- See [USB realtime data](docs/USB_REALTIME.md) for the verified 0x55 layout.
- See [Protocol Notes](docs/protocol_notes.md) for more details.

## Firmware Updates (Linux)

The official SKYRC firmware update tool (`MC3000_Firmware_Update__V1.25.exe`) is a Windows application. However, Linux users have reported success running it under Wine with .NET Framework 4.5.2 installed:

```bash
winetricks dotnet452
wine MC3000_Firmware_Update__V1.25.exe
```

**Warning:** Firmware updates carry inherent risk. Proceed at your own discretion. Results may vary depending on your Wine configuration and system setup.

## License

MIT License - see [LICENSE](LICENSE) for details.

## Links

- [GitHub Repository](https://github.com/nuclearcat/SkyRCMC3000-GUI)
- [PyPI Package](https://pypi.org/project/skyrc-mc3000-gui/)
- [Issue Tracker](https://github.com/nuclearcat/SkyRCMC3000-GUI/issues)

## Acknowledgments

Protocol implementation based on [GNU DataExplorer](https://www.nongnu.org/dataexplorer/) by Winfried Bruegmann.
