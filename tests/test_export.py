import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import csv

import pytest

pytest.importorskip("pyqtgraph")

from mc3000_protocol import (
    SlotData, SlotSettings, STATUS_CODES, ERROR_CODES,
    BATTERY_TYPES, OPERATION_MODES_BY_BATTERY, CYCLE_MODES
)
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from mc3000_config import read_slot_settings_all
from mc3000_gui import SlotSettingsWorker
from mc3000_export import (
    HistorySnapshot, ExportWorker, default_export_name,
    write_csv_file, write_csv_zip,
    write_session_export, write_session_zip,
)
from mc3000_graphs import SlotDataHistory, GraphTabWidget
from mc3000_backup import slot_settings_to_dict


class FakeUSB:
    """Stand-in for MC3000USB.get_slot_settings()."""

    def __init__(self, fail_slots=()):
        self.fail_slots = set(fail_slots)
        self.calls = []

    def get_slot_settings(self, slot, tries=2):
        self.calls.append((slot, tries))
        if slot in self.fail_slots:
            raise RuntimeError("charger silent")
        return make_settings(slot)


def make(status, cap=100, ir=12, t=10):
    return SlotData(
        slot_number=0,
        battery_type=0,
        battery_type_name="LiIon",
        operation_mode=1,
        operation_mode_name="Refresh",
        work_time_seconds=t,
        status=status,
        status_name="x",
        voltage_mv=4000,
        current_ma=1000,
        capacity_mah=cap,
        temperature_c=25.0,
        internal_temp_c=30.0,
        is_error=False,
        error_code=None,
        internal_resistance_mohm=ir,
        energy_mwh=1500,
        power_mw=4000,
        average_voltage_mv=3900,
    )


def make_settings(slot_number):
    """A SlotSettings instance with every field slot_settings_to_dict uses."""
    return SlotSettings(
        slot_number=slot_number,
        is_busy=False,
        battery_type=0,
        operation_mode=1,
        capacity_mah=2000,
        charge_current_ma=500,
        discharge_current_ma=300,
        discharge_cut_voltage_mv=1000,
        charge_end_voltage_mv=4200,
        charge_end_current_ma=100,
        discharge_reduce_current_ma=100,
        num_cycles=1,
        charge_resting_min=10,
        cycle_mode=0,
        peak_sense_mv=5,
        trickle_current_ma=50,
        restart_voltage_mv=0,
        cut_temperature_c=45,
        cut_time_min=0,
    )


def filled_history(n, status=1):
    h = SlotDataHistory()
    for i in range(n):
        h.add_data(make(status, cap=100 + i, t=i))
    return h


def test_single_csv_format(tmp_path):
    histories = [
        filled_history(3),
        filled_history(0),
        filled_history(2),
        filled_history(0),
    ]
    path = tmp_path / "out.csv"
    rows = write_csv_file(str(path), histories)
    assert rows == 5
    lines = path.read_text().strip().splitlines()
    assert (
        lines[0] == "slot,timestamp,elapsed_s,work_time_s,status,voltage_v,"
        "current_a,capacity_mah,energy_wh,power_w,battery_temp_c,"
        "charger_temp_c,resistance_mohm,avg_voltage_v"
    )
    assert len(lines) == 6  # header + 5 rows
    assert lines[1].startswith("1,")
    assert lines[4].startswith("3,")


def test_session_export(tmp_path):
    histories = [
        filled_history(3),
        filled_history(0),
        filled_history(2),
        filled_history(0),
    ]
    settings = [make_settings(0), None, None, None]
    profiles = [None, None, "LiIon 21700 Test", None]
    info = {
        "settings": settings,
        "profile_names": profiles,
        "battery_names": ["Eneloop AA", "", "LiIon 21700", ""],
        "device": {"transport": "usb", "firmware_version": "1.27"},
    }
    out = tmp_path / "session"
    metadata = write_session_export(str(out), histories, info)

    # Only non-empty slots get a CSV file
    assert sorted(p.name for p in out.iterdir()) == [
        "metadata.json",
        "slot-1.csv",
        "slot-3.csv",
    ]

    # slots is an object keyed by slot number, only used slots
    assert set(metadata["slots"].keys()) == {"1", "3"}
    assert metadata["format_version"] == 1
    assert metadata["device"] == {"transport": "usb", "firmware_version": "1.27"}
    assert metadata["exported_at"]

    # All legends live under one top-level key; status covers the CSV column
    expected = {
        str(code): name for code, name in {**STATUS_CODES, **ERROR_CODES}.items()
    }
    value_maps = metadata["value_maps"]
    assert value_maps["status"] == expected
    assert value_maps["status"]["0"] == "Standby"
    assert value_maps["status"]["135"] == "Time Cut"
    # Coded settings values
    assert value_maps["battery_type"] == {str(k): v for k, v in BATTERY_TYPES.items()}
    assert value_maps["battery_type"]["3"] == "NiMH"
    # operation_mode is keyed by the battery type code: a reader resolves it
    # directly from settings.battery_type without extra knowledge
    assert value_maps["operation_mode"] == {
        str(bt): {str(m): n for m, n in modes.items()}
        for bt, modes in OPERATION_MODES_BY_BATTERY.items()
    }
    assert set(value_maps["operation_mode"].keys()) == {str(k) for k in BATTERY_TYPES}
    # Mode codes differ per battery type (2: Storage / Break-in / Discharge)
    assert value_maps["operation_mode"]["0"]["2"] == "Storage"  # LiIon (Li)
    assert value_maps["operation_mode"]["3"]["2"] == "Break-in"  # NiMH (Ni)
    assert value_maps["operation_mode"]["5"]["2"] == "Discharge"  # NiZn (Zn)
    assert value_maps["operation_mode"]["7"]["3"] == "Cycle"  # RAM (Zn)
    assert value_maps["cycle_mode"] == {str(k): v for k, v in CYCLE_MODES.items()}
    assert value_maps["cycle_mode"]["1"] == "C>D>C"

    # started_at is the earliest first_timestamp
    assert metadata["started_at"] == min(
        v["first_timestamp"] for v in metadata["slots"].values()
    )

    # Per-slot metadata: rows, profile name, settings
    slot1 = metadata["slots"]["1"]
    assert slot1["file"] == "slot-1.csv"
    assert slot1["rows"] == 3
    assert slot1["settings"] == slot_settings_to_dict(settings[0])
    assert slot1["profile_name"] is None
    assert slot1["battery_name"] == "Eneloop AA"
    slot3 = metadata["slots"]["3"]
    assert slot3["rows"] == 2
    assert slot3["settings"] is None
    assert slot3["profile_name"] == "LiIon 21700 Test"
    assert slot3["battery_name"] == "LiIon 21700"  # slot 3 -> index 2

    # Row counts match the written CSV files (header + rows)
    with open(out / "slot-1.csv", newline="") as f:
        assert len(list(csv.reader(f))) == 4
    with open(out / "slot-3.csv", newline="") as f:
        assert len(list(csv.reader(f))) == 3

    # Same column format as the single CSV export
    header = (out / "slot-1.csv").read_text().splitlines()[0]
    single = tmp_path / "single.csv"
    write_csv_file(str(single), histories)
    assert header == single.read_text().splitlines()[0]


def test_session_export_battery_name_empty_is_null(tmp_path):
    histories = [
        filled_history(1),
        filled_history(0),
        filled_history(0),
        filled_history(0),
    ]
    out = tmp_path / "session"
    metadata = write_session_export(
        str(out), histories, {"battery_names": ["", "B", "C", "D"]}
    )
    assert metadata["slots"]["1"]["battery_name"] is None


def test_session_export_without_info(tmp_path):
    histories = [
        filled_history(1),
        filled_history(0),
        filled_history(0),
        filled_history(0),
    ]
    out = tmp_path / "session"
    metadata = write_session_export(str(out), histories)
    slot1 = metadata["slots"]["1"]
    assert slot1["settings"] is None
    assert slot1["profile_name"] is None
    assert slot1["battery_name"] is None
    assert metadata["device"] is None
    assert metadata["started_at"] is not None


def test_session_export_refuses_non_empty_dir(tmp_path):
    out = tmp_path / "session"
    out.mkdir()
    (out / "junk.txt").write_text("x")
    histories = [
        filled_history(1),
        filled_history(0),
        filled_history(0),
        filled_history(0),
    ]
    with pytest.raises(FileExistsError):
        write_session_export(str(out), histories)
    # Nothing was written into the occupied folder
    assert [p.name for p in out.iterdir()] == ["junk.txt"]


def test_session_export_metadata_is_valid_json(tmp_path):
    histories = [
        filled_history(2),
        filled_history(0),
        filled_history(0),
        filled_history(0),
    ]
    out = tmp_path / "session"
    write_session_export(str(out), histories)
    with open(out / "metadata.json") as f:
        data = json.load(f)
    assert data["slots"]["1"]["file"] == "slot-1.csv"


def test_history_snapshot_is_frozen(tmp_path):
    h = filled_history(2)
    snap = HistorySnapshot(h)
    # Further samples must not change the snapshot
    h.add_data(make(1, cap=999, t=99))
    h.add_data(make(1, cap=998, t=100))
    assert len(snap) == 2
    assert snap.get_arrays()["capacity"].tolist() == [100, 101]
    # The writers accept snapshots like live histories (duck typing)
    rows = write_csv_file(str(tmp_path / "snap.csv"), [snap])
    assert rows == 2


def test_export_worker_writes_in_background(tmp_path):
    app = QApplication.instance() or QApplication([])
    delivered = []
    worker = ExportWorker(
        lambda: write_csv_file(str(tmp_path / "bg.csv"), [filled_history(3)])
    )
    worker.done.connect(lambda result: delivered.append(result))
    worker.start()
    assert worker.wait(5000)
    for _ in range(50):
        app.processEvents()
    assert worker.result == 3
    assert worker.error is None
    assert delivered == [3]


def test_export_worker_reports_failure():
    app = QApplication.instance() or QApplication([])
    errors = []

    def boom():
        raise FileExistsError("folder not empty")

    worker = ExportWorker(boom)
    worker.failed.connect(lambda message: errors.append(message))
    worker.start()
    assert worker.wait(5000)
    for _ in range(50):
        app.processEvents()
    assert worker.result is None
    assert "folder not empty" in worker.error.args[0]
    assert errors == ["folder not empty"]


def test_widget_export_runs_async_and_reenables(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication([])
    boxes = []
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda *a, **k: boxes.append(a))
    )
    monkeypatch.setattr(
        QMessageBox, "critical", staticmethod(lambda *a, **k: boxes.append(a))
    )
    widget = GraphTabWidget()
    for i in range(2):
        widget.update_data(0, make(1, t=i))
    out = tmp_path / "session"
    widget.export_bar._start_export(
        "Export Session",
        lambda: write_session_export(str(out), widget.histories),
        lambda metadata: f"done {len(metadata['slots'])}",
    )
    assert not widget.export_bar.export_btn.isEnabled()
    for _ in range(200):
        if widget.export_bar.export_btn.isEnabled():
            break
        app.processEvents()
    assert widget.export_bar.export_btn.isEnabled()
    assert widget.export_bar.mode_combo.isEnabled()
    assert boxes and "done 1" in boxes[0][2]
    assert (out / "metadata.json").exists()


def test_read_slot_settings_all():
    usb = FakeUSB()
    result = read_slot_settings_all(usb)
    assert len(result) == 4
    assert all(s is not None for s in result)
    assert [s.slot_number for s in result] == [0, 1, 2, 3]
    # No failures so far: every slot gets the full retry count
    assert [t for _, t in usb.calls] == [2, 2, 2, 2]


def test_read_slot_settings_all_gives_up_quickly():
    usb = FakeUSB(fail_slots={1, 2})
    result = read_slot_settings_all(usb)
    assert result[0] is not None and result[1] is None
    assert result[2] is None and result[3] is not None
    # After the first silent slot the remaining slots get a single try
    assert [t for _, t in usb.calls] == [2, 2, 1, 1]


def test_settings_worker_reads_in_background():
    app = QApplication.instance() or QApplication([])
    received = []
    worker = SlotSettingsWorker(FakeUSB(fail_slots={2}))
    worker.settings_ready.connect(lambda settings: received.append(settings))
    worker.start()
    assert worker.wait(5000)
    for _ in range(50):
        app.processEvents()
    assert len(received) == 1
    result = received[0]
    assert [s is not None for s in result] == [True, True, False, True]


def test_write_csv_zip(tmp_path):
    import zipfile

    histories = [
        filled_history(3),
        filled_history(0),
        filled_history(2),
        filled_history(0),
    ]
    zip_path = tmp_path / "export.zip"
    rows = write_csv_zip(str(zip_path), histories)
    assert rows == 5
    plain = tmp_path / "plain.csv"
    write_csv_file(str(plain), histories)
    with zipfile.ZipFile(zip_path) as zf:
        assert zf.namelist() == ["export.csv"]
        # Raw bytes: the CSV uses \r\n line endings (csv module default)
        assert zf.read("export.csv") == plain.read_bytes()


def test_write_session_zip_has_one_root_dir(tmp_path):
    import zipfile

    histories = [
        filled_history(3),
        filled_history(0),
        filled_history(2),
        filled_history(0),
    ]
    info = {
        "settings": [make_settings(0), None, None, None],
        "battery_names": ["Cell A", "", "", ""],
    }
    zip_path = tmp_path / "session.zip"
    metadata = write_session_zip(str(zip_path), histories, info)
    # The archive contains one directory at its root, no loose files
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        assert all(n.startswith("session/") for n in names)
        assert "session/metadata.json" in names
        assert "session/slot-1.csv" in names
        assert "session/slot-3.csv" in names
        assert set(metadata["slots"].keys()) == {"1", "3"}
        meta = json.loads(zf.read("session/metadata.json").decode("utf-8"))
    assert meta["slots"]["1"]["battery_name"] == "Cell A"


def test_compress_checkbox_follows_mode():
    app = QApplication.instance() or QApplication([])
    widget = GraphTabWidget()
    assert widget.export_bar.compress_check.isChecked()  # session default
    widget.export_bar.mode_combo.setCurrentIndex(1)
    assert not widget.export_bar.compress_check.isChecked()  # single CSV default
    widget.export_bar.compress_check.setChecked(True)  # user override stays until switch
    widget.export_bar.mode_combo.setCurrentIndex(0)
    assert widget.export_bar.compress_check.isChecked()


class FakeClock:
    """time.time() stand-in advancing one second per call."""

    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        self.t += 1.0
        return self.t


def test_total_elapsed_label(monkeypatch):
    app = QApplication.instance() or QApplication([])
    clock = FakeClock()
    monkeypatch.setattr("time.time", clock)
    widget = GraphTabWidget()
    widget.resize(900, 300)
    widget.show()
    widget._update_elapsed_label()
    assert not widget.elapsed_label.isVisible()  # nothing recorded yet
    for i in range(3):
        widget.update_data(0, make(1, cap=i, t=i))
    widget._update_elapsed_label()
    assert widget.elapsed_label.isVisible()
    # 3 samples one second apart: record time, not wall-clock time
    assert widget.elapsed_label.text() == "Total elapsed: 0:00:02"
    # Recording stops: the clock moves on, the record time must not
    monkeypatch.setattr("time.time", lambda: 2000.0)
    widget._update_elapsed_label()
    assert widget.elapsed_label.text() == "Total elapsed: 0:00:02"
    # A new sample (wall time 2000) grows the record time again
    widget.update_data(0, make(1, cap=9, t=9))
    assert widget.elapsed_label.text() == "Total elapsed: 0:16:39"


def test_total_elapsed_label_positioned_between_tabs_and_controls():
    app = QApplication.instance() or QApplication([])
    widget = GraphTabWidget()
    widget.resize(900, 300)
    widget.show()
    app.processEvents()
    for i in range(2):
        widget.update_data(1, make(1, cap=i, t=i))
    widget._update_elapsed_label()
    bar = widget.tabBar()
    corner = widget.cornerWidget(Qt.TopRightCorner)
    label = widget.elapsed_label
    assert label.isVisible()
    assert label.x() > bar.x() + bar.width()
    assert label.x() + label.width() < corner.x()
    # vertically within the tab bar band
    assert label.y() + label.height() <= bar.y() + bar.height() + 2
