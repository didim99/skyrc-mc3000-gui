import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

pytest.importorskip("pyqtgraph")

from PySide6.QtWidgets import QApplication

from mc3000_protocol import SlotData
from mc3000_graphs import SlotDataHistory
from mc3000_export import default_export_name
from mc3000_stats import (
    compute_phase_stats, format_hms,
    CycleStatsDialog
)


def make(status, cap=0, v_mv=4000, i_ma=500, e_mwh=1500, wt_s=10):
    return SlotData(
        slot_number=0,
        battery_type=0,
        battery_type_name="LiIon",
        operation_mode=1,
        operation_mode_name="x",
        work_time_seconds=wt_s,
        status=status,
        status_name="x",
        voltage_mv=v_mv,
        current_ma=i_ma,
        capacity_mah=cap,
        temperature_c=25.0,
        internal_temp_c=30.0,
        is_error=False,
        error_code=None,
        internal_resistance_mohm=12,
        energy_mwh=e_mwh,
        power_mw=4000,
        average_voltage_mv=3900,
    )


class FakeClock:
    """time.time() stand-in advancing one second per call."""

    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        self.t += 1.0
        return self.t


def filled(monkeypatch, samples):
    """Build a history from (status, cap, v_mv, i_ma, e_mwh) tuples."""
    monkeypatch.setattr("time.time", FakeClock())
    h = SlotDataHistory()
    for args in samples:
        h.add_data(make(*args))
    return h


SEQUENCE = [
    # one charging phase
    (1, 0, 4000, 500, 1500, 0),
    (1, 5, 4050, 500, 1600, 5),
    (1, 10, 4100, 480, 1700, 10),
    # resting in between (excluded from rows, closes the phase)
    (3, 10, 4100, 0, 1700, 15),
    (3, 10, 4100, 0, 1700, 20),
    # one discharging phase (counter reset, negative current)
    (2, 0, 4100, -1200, 1750, 30),
    (2, 7, 4000, -1100, 1800, 35),
    (2, 15, 3900, -1000, 1850, 40),
    # another charging phase
    (1, 0, 3900, 400, 1900, 50),
    (1, 3, 3950, 380, 1950, 55),
]


def test_phase_segmentation(monkeypatch):
    h = filled(monkeypatch, SEQUENCE)
    phases = compute_phase_stats(h)
    assert [p.kind for p in phases] == ["chg", "dchg", "chg"]
    # Rest excluded; durations from the wall clock (1 s per sample)
    assert [p.duration_s for p in phases] == [2.0, 2.0, 1.0]
    # Start/end values from the first/last sample of each phase
    assert phases[0].v_start == pytest.approx(4.0)
    assert phases[0].v_end == pytest.approx(4.1)
    assert phases[0].i_start == pytest.approx(0.5)
    assert phases[0].i_end == pytest.approx(0.48)
    assert phases[1].i_start == pytest.approx(-1.2)
    assert phases[1].i_end == pytest.approx(-1.0)
    assert phases[2].v_start == pytest.approx(3.9)


def test_capacity_across_counter_reset(monkeypatch):
    h = filled(monkeypatch, SEQUENCE)
    phases = compute_phase_stats(h)
    # The device resets the counter at each phase start; the accumulated
    # value per phase is the sum of positive deltas inside the run
    assert [p.capacity_mah for p in phases] == [10.0, 15.0, 3.0]
    assert [p.energy_wh for p in phases] == [
        pytest.approx(0.2),
        pytest.approx(0.1),
        pytest.approx(0.05),
    ]


def test_history_starting_mid_phase(monkeypatch):
    # Counter already at 50 when recording starts: only the deltas count
    h = filled(
        monkeypatch,
        [(1, 50, 4000, 500, 1500), (1, 52, 4050, 500, 1600), (1, 55, 4100, 500, 1650)],
    )
    phases = compute_phase_stats(h)
    assert len(phases) == 1
    assert phases[0].capacity_mah == 5.0
    assert phases[0].energy_wh == pytest.approx(0.15)


def test_energy_nan_then_value(monkeypatch):
    # NaN samples contribute nothing; when the device starts reporting
    # energy mid-phase, its first value counts (it is since phase start)
    h = filled(
        monkeypatch,
        [(1, 0, 4000, 500, None), (1, 5, 4050, 500, None), (1, 10, 4100, 500, 1550)],
    )
    phases = compute_phase_stats(h)
    assert phases[0].capacity_mah == 10.0
    assert phases[0].energy_wh == pytest.approx(1.55)


def test_finished_and_standby_close_a_phase(monkeypatch):
    h = filled(
        monkeypatch,
        [(1, 0, 4000, 500, 1500), (1, 5, 4050, 500, 1550), (4, 5, 4100, 0, 1550)],
    )
    phases = compute_phase_stats(h)
    assert len(phases) == 1
    assert phases[0].i_end == pytest.approx(0.5)  # not the finished sample
    assert phases[0].v_end == pytest.approx(4.05)


def test_same_status_is_one_phase(monkeypatch):
    h = filled(monkeypatch, [(1, i, 4000 + i, 500, 1500) for i in range(5)])
    phases = compute_phase_stats(h)
    assert len(phases) == 1


def test_empty_history():
    assert compute_phase_stats(SlotDataHistory()) == []


def test_format_hms():
    assert format_hms(0) == "0:00:00"
    assert format_hms(59.9) == "0:01:00"  # rounded to whole seconds
    assert format_hms(61) == "0:01:01"
    assert format_hms(3661) == "1:01:01"
    assert format_hms(-5) == "-0:00:05"


def _app():
    return QApplication.instance() or QApplication([])


def test_dialog_table_content(monkeypatch):
    _app()
    h = filled(monkeypatch, SEQUENCE)
    dialog = CycleStatsDialog(0, h)
    assert dialog.windowTitle() == "Slot 1 - Cycle Statistics"
    # Plain labels in the model; the subscript look is painted only
    assert [
        dialog.table.horizontalHeaderItem(i).text()
        for i in range(dialog.table.columnCount())
    ] == ["Type", "Time", "V start", "V end", "I start", "I end", "Cap", "Energy"]
    assert dialog.table.rowCount() == 3
    assert dialog.table.item(0, 0).text() == "Chg"
    assert dialog.table.item(1, 0).text() == "Dchg"
    # Default "From charger": the device's last values and work-time deltas
    assert dialog.mode_combo.currentText() == "From charger"
    assert dialog.table.item(0, 1).text() == "0:00:10"  # last work time
    assert dialog.table.item(1, 1).text() == "0:00:40"  # resets per phase
    assert dialog.table.item(2, 1).text() == "0:00:55"
    assert dialog.table.item(0, 2).text() == "4.000"
    assert dialog.table.item(0, 5).text() == "0.480"
    assert dialog.table.item(1, 4).text() == "-1.200"
    assert dialog.table.item(1, 6).text() == "15"
    assert dialog.table.item(1, 7).text() == "1.850"
    assert dialog.hint_label.text() == CycleStatsDialog.UNITS_HINT
    # Row tints: green for charge, red for discharge (light theme offscreen)
    assert (
        dialog.table.item(0, 0).background().color()
        == CycleStatsDialog.TINTS["light"]["chg"]
    )
    assert (
        dialog.table.item(1, 0).background().color()
        == CycleStatsDialog.TINTS["light"]["dchg"]
    )
    # "Calculated" mode: the old delta-based values
    dialog.mode_combo.setCurrentIndex(1)
    assert dialog.table.item(0, 1).text() == "0:00:02"
    assert dialog.table.item(1, 6).text() == "15"
    assert dialog.table.item(1, 7).text() == "0.100"
    assert dialog.table.item(2, 7).text() == "0.050"


def test_dialog_refresh_picks_up_new_samples(monkeypatch):
    _app()
    clock = FakeClock()
    monkeypatch.setattr("time.time", clock)
    h = SlotDataHistory()
    for args in SEQUENCE[:3]:
        h.add_data(make(*args))
    dialog = CycleStatsDialog(0, h)
    assert dialog.table.rowCount() == 1
    # Charging continues and a rest closes the phase later on
    for args in SEQUENCE[3:]:
        h.add_data(make(*args))
    dialog.refresh_btn.click()
    assert dialog.table.rowCount() == 3
    assert dialog.table.item(2, 6).text() == "3"


def test_dialog_empty_state():
    _app()
    dialog = CycleStatsDialog(2, SlotDataHistory())
    assert dialog.table.rowCount() == 0
    assert dialog.hint_label.text() == CycleStatsDialog.EMPTY_HINT


def test_slot_widget_stats_signal():
    _app()
    from mc3000_gui import SlotWidget

    widget = SlotWidget(2)
    captured = []
    widget.stats_requested.connect(captured.append)
    widget.stats_btn.click()
    assert captured == [2]


def test_dialog_reopen_refreshes(monkeypatch):
    _app()
    clock = FakeClock()
    monkeypatch.setattr("time.time", clock)
    h = SlotDataHistory()
    for args in SEQUENCE[:3]:
        h.add_data(make(*args))
    dialog = CycleStatsDialog(0, h)
    dialog.hide()
    # Charging continues while the dialog is closed
    for args in SEQUENCE[3:]:
        h.add_data(make(*args))
    dialog.show()
    assert dialog.table.rowCount() == 3  # no manual Refresh needed
    assert dialog.table.item(2, 6).text() == "3"


def test_dialog_battery_name_in_title(monkeypatch):
    _app()
    h = filled(monkeypatch, SEQUENCE[:3])
    dialog = CycleStatsDialog(0, h, battery_name="  Eneloop XX  ")
    assert dialog.windowTitle() == "Slot 1 - Cycle Statistics - Eneloop XX"
    dialog.set_battery_name("LiIon 21700")
    assert dialog.windowTitle() == "Slot 1 - Cycle Statistics - LiIon 21700"
    dialog.set_battery_name("   ")
    assert dialog.windowTitle() == "Slot 1 - Cycle Statistics"


def test_slot_widget_battery_name():
    _app()
    from mc3000_gui import SlotWidget

    widget = SlotWidget(1)
    assert widget.battery_name() == ""
    assert widget.battery_name_edit.placeholderText() == "Battery name"
    widget.battery_name_edit.setText("  Eneloop AA  ")
    assert widget.battery_name() == "Eneloop AA"


def test_start_current_after_soft_start(monkeypatch):
    # The charger ramps the current from ~0 to its plateau; "I start" is the
    # value at the end of that ramp, not the first (near-zero) sample
    h = filled(
        monkeypatch,
        [
            (1, 0, 4000, 0, 1500, 0),
            (1, 5, 4050, 200, 1600, 1),
            (1, 10, 4100, 500, 1700, 2),
            (1, 15, 4150, 500, 1750, 3),
        ],
    )
    phases = compute_phase_stats(h)
    assert phases[0].i_start == pytest.approx(0.5)


def test_start_current_negative_ramp(monkeypatch):
    h = filled(
        monkeypatch,
        [
            (2, 0, 4100, 0, 1500, 0),
            (2, 5, 4050, -300, 1600, 1),
            (2, 10, 4000, -1200, 1700, 2),
            (2, 15, 3950, -1200, 1750, 3),
        ],
    )
    phases = compute_phase_stats(h)
    assert phases[0].i_start == pytest.approx(-1.2)


def test_start_current_zero_phase(monkeypatch):
    h = filled(monkeypatch, [(1, 0, 4000, 0, 1500, 0), (1, 5, 4050, 0, 1550, 1)])
    phases = compute_phase_stats(h)
    assert phases[0].i_start == pytest.approx(0.0)


def test_default_export_name():
    base = default_export_name()
    assert base.startswith("mc3000_")
    assert "_" not in base[7:8]
    assert default_export_name(1, "Eneloop XX").startswith(base)
    assert default_export_name(1, "Eneloop XX") != base  # slot suffix added
    name = default_export_name(0, "")
    assert name.startswith(base + "_1")  # no trailing separator
    name = default_export_name(2, "Bad/Name:2")
    assert "Bad" in name and "/" not in name and ":" not in name


def test_dialog_csv_text(monkeypatch):
    _app()
    h = filled(monkeypatch, SEQUENCE)
    dialog = CycleStatsDialog(0, h)
    text = dialog._csv_text()
    lines = text.strip().splitlines()
    assert (
        lines[0]
        == "cycle,type,time_s,v_start_v,v_end_v,i_start_a,i_end_a,capacity_mah,energy_wh"
    )
    assert len(lines) == 4
    assert lines[1].startswith("1,chg,10,")
    assert lines[2].startswith("2,dchg,40,")
    assert lines[3].startswith("3,chg,55,")
    dialog.mode_combo.setCurrentIndex(1)
    lines = dialog._csv_text().strip().splitlines()
    assert lines[1].startswith("1,chg,2,")
    # both buttons exist
    assert dialog.copy_csv_btn.text() == "Copy CSV"
    assert dialog.save_csv_btn.text() == "Save CSV..."


def test_dialog_csv_text_empty():
    _app()
    dialog = CycleStatsDialog(0, SlotDataHistory())
    assert dialog._csv_text().strip().splitlines() == [
        "cycle,type,time_s,v_start_v,v_end_v,i_start_a,i_end_a,capacity_mah,energy_wh"
    ]
