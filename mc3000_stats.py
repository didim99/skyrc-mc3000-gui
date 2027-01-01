"""
MC3000 Per-slot Cycle Statistics

Derives per-phase statistics (one continuous charging or discharging run)
from a slot's recorded history and shows them in a table dialog.

The computation is pure (no Qt): it accepts anything duck-typing
SlotDataHistory (get_arrays()/__len__()), i.e. the live history or a
HistorySnapshot.
"""

from dataclasses import dataclass
from datetime import datetime
from io import StringIO
import csv
from typing import List, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QLabel,
)

from mc3000_protocol import SlotData  # noqa: F401  (type reference in docstrings)

# Status codes that make up a phase (see mc3000_protocol.STATUS_CODES)
STATUS_CHARGING = 1
STATUS_DISCHARGING = 2

# A phase starts with a soft-start ramp: the current climbs from ~0 to its
# plateau over a few seconds. "I start" is the current at the end of that
# ramp - the first sample reaching this fraction of the phase's peak.
SOFT_START_FRACTION = 0.95


@dataclass
class PhaseStats:
    """Statistics of one continuous charging or discharging run."""

    kind: str  # "chg" | "dchg"
    duration_s: float  # wall clock seconds from first to last sample
    v_start: float  # V
    v_end: float
    i_start: float  # A, signed (discharge is negative)
    i_end: float
    capacity_mah: float
    energy_wh: float
    # Values as last read from the charger within the phase (the device
    # resets its capacity/energy/work-time counters at every phase start)
    capacity_last_mah: float
    energy_last_wh: float
    work_time_s: float


def compute_phase_stats(history) -> List[PhaseStats]:
    """Compute one PhaseStats per continuous charging/discharging run.

    The charger resets its cumulative capacity/energy counter when a new
    phase starts, and the history may also begin mid-phase (application
    restarted during a run). Per-phase values are therefore accumulated from
    positive counter deltas inside the run, which is robust to both cases.
    Resting, standby, finished and error samples close a phase.
    """
    arrays = history.get_arrays()
    n = len(history)
    status = arrays["status"]
    voltage = arrays["voltage"]
    current = arrays["current"]
    capacity = arrays["capacity"]
    energy = arrays["energy"]
    wall = arrays["wall"]
    work_time = arrays["work_time"]

    phases: List[PhaseStats] = []
    run_type = None  # current run status (1 or 2) or None
    start = 0
    capacity_acc = 0.0
    energy_acc = 0.0

    def close(end: int) -> None:
        nonlocal run_type, capacity_acc, energy_acc
        phases.append(
            PhaseStats(
                kind="chg" if run_type == STATUS_CHARGING else "dchg",
                duration_s=float(wall[end] - wall[start]),
                v_start=float(voltage[start]),
                v_end=float(voltage[end]),
                i_start=_estimated_start_current(current, start, end),
                i_end=float(current[end]),
                capacity_mah=capacity_acc,
                energy_wh=energy_acc,
                capacity_last_mah=float(capacity[end]),
                energy_last_wh=_num(energy[end]),
                work_time_s=float(work_time[end]),
            )
        )
        run_type = None
        capacity_acc = 0.0
        energy_acc = 0.0

    for i in range(n):
        st = int(status[i])
        if st in (STATUS_CHARGING, STATUS_DISCHARGING):
            if run_type != st:
                if run_type is not None:
                    close(i - 1)
                run_type = st
                start = i
                capacity_acc = 0.0
                energy_acc = 0.0
            else:
                capacity_acc += max(0.0, float(capacity[i]) - float(capacity[i - 1]))
                energy_acc += max(0.0, _num(energy[i]) - _num(energy[i - 1]))
        elif run_type is not None:
            # Rest, standby, finished or error: the phase ended at i - 1
            close(i - 1)
    if run_type is not None:
        close(n - 1)
    return phases


def _num(value) -> float:
    """NaN-safe float (energy is NaN until the device reports it)."""
    v = float(value)
    return v if v == v else 0.0


def _estimated_start_current(current, start: int, end: int) -> float:
    """Current after the soft-start ramp (the first sample that reaches
    SOFT_START_FRACTION of the phase's peak)."""
    peak = max((abs(float(current[i])) for i in range(start, end + 1)), default=0.0)
    if peak <= 0.0:
        return float(current[start])
    threshold = SOFT_START_FRACTION * peak
    for i in range(start, end + 1):
        if abs(float(current[i])) >= threshold:
            return float(current[i])
    return float(current[start])


def default_export_name(slot_number=None, battery_name=None) -> str:
    """Default export file base name, shared by every export dialog.

    Global exports use the plain stamp; per-slot exports append the slot
    number and the (sanitized) battery name: mc3000_2027-01-01_1547_2_Cell.
    """
    base = f"mc3000_{datetime.now():%Y-%m-%d_%H%M}"
    if slot_number is not None:
        base += f"_{slot_number + 1}"
        name = (battery_name or "").strip()
        name = "".join(c if c not in '\\/:*?"<>|' else "_" for c in name)
        if name:
            base += f"_{name}"
    return base


def format_hms(seconds: float) -> str:
    """Format seconds as h:mm:ss (rounded to whole seconds)."""
    v = int(round(seconds))
    sign = "-" if v < 0 else ""
    v = abs(v)
    h, rem = divmod(v, 3600)
    m, s = divmod(rem, 60)
    return f"{sign}{h}:{m:02d}:{s:02d}"


class CycleStatsDialog(QDialog):
    """Per-slot cycle statistics: one row per charging/discharging phase.

    Shows a snapshot of the slot's recorded history; the Refresh button
    recomputes it. Non-modal - call show(), not exec().
    """

    COLUMNS = ["Type", "Time", "V start", "V end", "I start", "I end", "Cap", "Energy"]
    MODE_CHARGER = 0
    MODE_CALCULATED = 1
    UNITS_HINT = (
        "Time h:mm:ss \u00b7 V in V \u00b7 I in A (signed) "
        "\u00b7 Cap in mAh \u00b7 Energy in Wh"
    )
    EMPTY_HINT = "No data recorded yet."

    # Row background tints per phase type (light and dark themes)
    TINTS = {
        "light": {"chg": QColor(221, 245, 222), "dchg": QColor(250, 222, 222)},
        "dark": {"chg": QColor(42, 75, 42), "dchg": QColor(84, 46, 46)},
    }

    def __init__(self, slot_number: int, history, battery_name=None, parent=None):
        super().__init__(parent)
        self.slot_number = slot_number
        self._history = history
        self._battery_name = (battery_name or "").strip()
        self._update_title()
        self.setMinimumSize(860, 360)
        self._setup_ui()
        self._refresh()

    def _update_title(self):
        title = f"Slot {self.slot_number + 1} - Cycle Statistics"
        if self._battery_name:
            title += f" - {self._battery_name}"
        self.setWindowTitle(title)

    def set_battery_name(self, battery_name):
        """Update the battery name shown in the title."""
        self._battery_name = (battery_name or "").strip()
        self._update_title()

    def showEvent(self, event):
        """Refresh on (re)open so the dialog never shows stale rows."""
        super().showEvent(event)
        self._refresh()

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        layout.addWidget(self.table, 1)

        self.hint_label = QLabel(self.UNITS_HINT)
        self.hint_label.setStyleSheet("color: gray;")
        layout.addWidget(self.hint_label)

        buttons = QHBoxLayout()
        buttons.addWidget(QLabel("Cumulative values"))
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("From charger")
        self.mode_combo.addItem("Calculated")
        self.mode_combo.setCurrentIndex(self.MODE_CHARGER)
        self.mode_combo.currentIndexChanged.connect(self._refresh)
        buttons.addWidget(self.mode_combo)
        buttons.addStretch()
        self.copy_csv_btn = QPushButton("Copy CSV")
        self.copy_csv_btn.clicked.connect(self._copy_csv)
        buttons.addWidget(self.copy_csv_btn)
        self.save_csv_btn = QPushButton("Save CSV...")
        self.save_csv_btn.clicked.connect(self._save_csv)
        buttons.addWidget(self.save_csv_btn)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self._refresh)
        buttons.addWidget(self.refresh_btn)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        buttons.addWidget(close_btn)
        layout.addLayout(buttons)

    def _refresh(self):
        """Recompute the phase statistics from the history and refill."""
        phases = compute_phase_stats(self._history)
        self.table.setRowCount(len(phases))
        from_charger = self.mode_combo.currentIndex() == self.MODE_CHARGER
        dark = self.palette().color(QPalette.Window).lightness() < 128
        tints = self.TINTS["dark" if dark else "light"]
        for row, phase in enumerate(phases):
            if from_charger:
                capacity = phase.capacity_last_mah
                energy = phase.energy_last_wh
                time_s = phase.work_time_s
            else:
                capacity = phase.capacity_mah
                energy = phase.energy_wh
                time_s = phase.duration_s
            values = [
                ("Chg" if phase.kind == "chg" else "Dchg", Qt.AlignCenter),
                (format_hms(time_s), Qt.AlignCenter),
                (f"{phase.v_start:.3f}", Qt.AlignRight),
                (f"{phase.v_end:.3f}", Qt.AlignRight),
                (f"{phase.i_start:.3f}", Qt.AlignRight),
                (f"{phase.i_end:.3f}", Qt.AlignRight),
                (f"{int(round(capacity))}", Qt.AlignRight),
                (f"{energy:.3f}", Qt.AlignRight),
            ]
            for col, (text, alignment) in enumerate(values):
                item = QTableWidgetItem(text)
                item.setTextAlignment(int(alignment) | int(Qt.AlignVCenter))
                item.setBackground(QBrush(tints[phase.kind]))
                self.table.setItem(row, col, item)
        self.hint_label.setText(self.UNITS_HINT if phases else self.EMPTY_HINT)

    def _csv_text(self) -> str:
        """The table as CSV text (with a cycle index column), matching the
        currently selected cumulative-values mode."""
        phases = compute_phase_stats(self._history)
        from_charger = self.mode_combo.currentIndex() == self.MODE_CHARGER
        buf = StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "cycle",
                "type",
                "time_s",
                "v_start_v",
                "v_end_v",
                "i_start_a",
                "i_end_a",
                "capacity_mah",
                "energy_wh",
            ]
        )
        for cycle, phase in enumerate(phases):
            if from_charger:
                time_s = phase.work_time_s
                capacity = phase.capacity_last_mah
                energy = phase.energy_last_wh
            else:
                time_s = phase.duration_s
                capacity = phase.capacity_mah
                energy = phase.energy_wh
            writer.writerow(
                [
                    cycle + 1,
                    phase.kind,
                    f"{time_s:.0f}",
                    f"{phase.v_start:.3f}",
                    f"{phase.v_end:.3f}",
                    f"{phase.i_start:.3f}",
                    f"{phase.i_end:.3f}",
                    f"{int(round(capacity))}",
                    f"{energy:.3f}",
                ]
            )
        return buf.getvalue()

    def _copy_csv(self):
        """Copy the statistics table as CSV text to the clipboard."""
        from PySide6.QtWidgets import QApplication

        QApplication.clipboard().setText(self._csv_text())

    def _save_csv(self):
        """Save the statistics table as a CSV file."""
        default = default_export_name(self.slot_number, self._battery_name) + ".csv"
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Statistics CSV", default, "CSV files (*.csv)"
        )
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8") as f:
                f.write(self._csv_text())
        except OSError as e:
            QMessageBox.critical(
                self, "Save Statistics CSV", f"Could not write file:\n{e}"
            )
