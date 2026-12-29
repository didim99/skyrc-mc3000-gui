"""
MC3000 Per-slot Cycle Statistics

Derives per-phase statistics (one continuous charging or discharging run)
from a slot's recorded history and shows them in a table dialog.

The computation is pure (no Qt): it accepts anything duck-typing
SlotDataHistory (get_arrays()/__len__()), i.e. the live history or a
HistorySnapshot.
"""

from dataclasses import dataclass
from typing import List, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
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
                i_start=float(current[start]),
                i_end=float(current[end]),
                capacity_mah=capacity_acc,
                energy_wh=energy_acc,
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
    UNITS_HINT = (
        "Time h:mm:ss \u00b7 V in V \u00b7 I in A (signed) "
        "\u00b7 Cap in mAh \u00b7 Energy in Wh"
    )
    EMPTY_HINT = "No data recorded yet."

    def __init__(self, slot_number: int, history, parent=None):
        super().__init__(parent)
        self.slot_number = slot_number
        self._history = history
        self.setWindowTitle(f"Slot {slot_number + 1} - Cycle Statistics")
        self.setMinimumSize(1024, 360)
        self._setup_ui()
        self._refresh()

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table, 1)

        self.hint_label = QLabel(self.UNITS_HINT)
        self.hint_label.setStyleSheet("color: gray;")
        layout.addWidget(self.hint_label)

        buttons = QHBoxLayout()
        buttons.addStretch()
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
        for row, phase in enumerate(phases):
            values = [
                ("Chg" if phase.kind == "chg" else "Dchg", Qt.AlignCenter),
                (format_hms(phase.duration_s), Qt.AlignCenter),
                (f"{phase.v_start:.3f}", Qt.AlignRight),
                (f"{phase.v_end:.3f}", Qt.AlignRight),
                (f"{phase.i_start:.3f}", Qt.AlignRight),
                (f"{phase.i_end:.3f}", Qt.AlignRight),
                (f"{int(round(phase.capacity_mah))}", Qt.AlignRight),
                (f"{phase.energy_wh:.3f}", Qt.AlignRight),
            ]
            for col, (text, alignment) in enumerate(values):
                item = QTableWidgetItem(text)
                item.setTextAlignment(int(alignment) | int(Qt.AlignVCenter))
                self.table.setItem(row, col, item)
        self.hint_label.setText(self.UNITS_HINT if phases else self.EMPTY_HINT)
