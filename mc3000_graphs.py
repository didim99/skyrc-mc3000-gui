"""
MC3000 Real-time Graphs

Real-time plotting widgets for monitoring battery charging data.
Uses pyqtgraph for fast, interactive plots.

The history of a slot covers the whole run of a program (up to 48 h at
1 Hz by default) and is shared between the "All Slots" view and the
per-slot tabs. It can be exported as CSV.
"""

import csv
import tempfile
import zipfile
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, List, Sequence, Union

from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QTabWidget,
    QComboBox,
    QLabel,
    QCheckBox,
    QPushButton,
    QFileDialog,
    QMessageBox,
)
from PySide6.QtCore import Qt, QThread, QTimer, Signal

import numpy as np
import pyqtgraph as pg

from mc3000_protocol import (
    SlotData, STATUS_CODES, ERROR_CODES, BATTERY_TYPES,
    OPERATION_MODES_BY_BATTERY, CYCLE_MODES,
)
from mc3000_stats import format_hms, default_export_name

# Configure pyqtgraph
pg.setConfigOptions(antialias=True, background='w', foreground='k')

# Colors for each slot
SLOT_COLORS = [
    (31, 119, 180),   # Blue
    (255, 127, 14),   # Orange
    (44, 160, 44),    # Green
    (214, 39, 40),    # Red
]

# Legends for the coded values in metadata.json: the "status" column of
# the CSV files and the slot settings (keys are decimal, matching the
# stored values; >= 128 are error codes). operation_mode is keyed by the
# battery type code, so readers resolve it directly from battery_type.
VALUE_MAPS = {
    "status": {str(code): name
               for code, name in {**STATUS_CODES, **ERROR_CODES}.items()},
    "battery_type": {str(k): v for k, v in BATTERY_TYPES.items()},
    "operation_mode": {str(bt): {str(m): n for m, n in modes.items()}
                       for bt, modes in OPERATION_MODES_BY_BATTERY.items()},
    "cycle_mode": {str(k): v for k, v in CYCLE_MODES.items()},
}

# Statuses that mean "a program is running" (charging, discharging, resting)
ACTIVE_STATUSES = (1, 2, 3)
STATUS_FINISHED = 4

# 48 hours at one sample per second
DEFAULT_MAX_POINTS = 48 * 3600

# key, label, unit, color, default visible in slot view
METRICS = [
    ('voltage', 'Voltage', 'V', (31, 119, 180), True),
    ('current', 'Current', 'A', (255, 127, 14), True),
    ('capacity', 'Capacity', 'mAh', (44, 160, 44), True),
    ('energy', 'Energy', 'Wh', (23, 190, 207), False),
    ('power', 'Power', 'W', (140, 86, 75), False),
    ('temperature', 'Batt Temp', '°C', (214, 39, 40), False),
    ('internal_temp', 'Int Temp', '°C', (148, 103, 189), False),
    ('resistance', 'Resistance', 'mΩ', (127, 127, 127), False),
]
METRIC_KEYS = [m[0] for m in METRICS]

CSV_COLUMNS = [
    ('slot', 'slot'),
    ('timestamp', 'timestamp'),
    ('elapsed_s', 'time'),
    ('work_time_s', 'work_time'),
    ('status', 'status'),
    ('voltage_v', 'voltage'),
    ('current_a', 'current'),
    ('capacity_mah', 'capacity'),
    ('energy_wh', 'energy'),
    ('power_w', 'power'),
    ('battery_temp_c', 'temperature'),
    ('charger_temp_c', 'internal_temp'),
    ('resistance_mohm', 'resistance'),
    ('avg_voltage_v', 'avg_voltage'),
]


class TimeAxisItem(pg.AxisItem):
    """X axis showing elapsed seconds as H:MM:SS."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Values are always seconds - no "(x0.001)" / "ks" scaling
        self.enableAutoSIPrefix(False)

    def tickStrings(self, values, scale, spacing):
        return [format_hms(v) for v in values]


class SlotDataHistory:
    """Stores the history of one slot in growable numpy arrays."""

    FIELDS = ['time', 'wall', 'work_time', 'status'] + METRIC_KEYS + ['avg_voltage']

    def __init__(self, max_points: int = DEFAULT_MAX_POINTS):
        self.max_points = max_points
        self._capacity = 0
        self._n = 0
        self._data: Dict[str, np.ndarray] = {}
        self.start_time: Optional[float] = None
        self._last_status: Optional[int] = None
        self._alloc(1024)

    def _alloc(self, capacity: int) -> None:
        new = {k: np.full(capacity, np.nan) for k in self.FIELDS}
        for k, arr in self._data.items():
            new[k][:self._n] = arr[:self._n]
        self._data = new
        self._capacity = capacity

    def _append(self, values: Dict[str, float]) -> None:
        if self._n >= self.max_points:
            # Drop the oldest 10 % to keep memory bounded
            drop = max(1, self.max_points // 10)
            for arr in self._data.values():
                arr[:self._n - drop] = arr[drop:self._n]
            self._n -= drop
        if self._n >= self._capacity:
            self._alloc(min(self._capacity * 2, self.max_points))
        for k in self.FIELDS:
            self._data[k][self._n] = values.get(k, np.nan)
        self._n += 1

    def add_data(self, data: SlotData) -> bool:
        """
        Add a data point.

        Rules:
        - nothing is recorded in standby / empty slot
        - a new start (inactive -> active) begins a fresh history
        - while finished or stopped by an error, only the first sample is kept

        Returns:
            True if a point was added (or the history was reset)
        """
        status = data.status
        prev = self._last_status
        self._last_status = status

        active = status in ACTIVE_STATUSES
        if active and prev is not None and prev not in ACTIVE_STATUSES and self._n > 0:
            self.clear()
            self._last_status = status

        if status == 0:
            return False
        # Finished or error (e.g. "Time Cut"): keep only the first sample
        if not active and prev == status and self._n > 0:
            return False
        if not active and status != STATUS_FINISHED and not data.is_error:
            return False

        now = time.time()
        if self.start_time is None:
            self.start_time = now

        def opt(v, scale=1.0):
            return np.nan if v is None else v / scale

        self._append({
            'time': now - self.start_time,
            'wall': now,
            'work_time': data.work_time_seconds,
            'status': status,
            'voltage': data.voltage_v,
            'current': data.current_a,
            'capacity': data.capacity_mah,
            'energy': opt(data.energy_mwh, 1000.0),
            'power': data.power_w,
            'temperature': data.temperature_c,
            'internal_temp': data.internal_temp_c,
            'resistance': np.nan if not data.internal_resistance_mohm
            else data.internal_resistance_mohm,
            'avg_voltage': opt(data.average_voltage_mv, 1000.0),
        })
        return True

    def clear(self) -> None:
        """Clear all stored data."""
        self._n = 0
        self._data = {}
        self._alloc(1024)
        self.start_time = None
        self._last_status = None

    def get_arrays(self) -> Dict[str, np.ndarray]:
        """Get data as numpy arrays (views, do not modify)."""
        return {k: arr[:self._n] for k, arr in self._data.items()}

    def __len__(self) -> int:
        return self._n


class HistorySnapshot:
    """Frozen copy of one slot's history.

    The live history is mutated on the GUI thread while the charger is
    polling; a snapshot is taken on the GUI thread and handed to the export
    worker, which can then write files without racing the poll updates.
    Duck-types SlotDataHistory (get_arrays/len), so the export writers
    accept both.
    """

    def __init__(self, history: SlotDataHistory):
        arrays = history.get_arrays()
        self._arrays = {k: v.copy() for k, v in arrays.items()}
        self._n = len(history)

    def get_arrays(self) -> Dict[str, np.ndarray]:
        return self._arrays

    def __len__(self) -> int:
        return self._n


# Both the live history and a frozen snapshot can be exported
HistorySource = Union[SlotDataHistory, HistorySnapshot]


class ExportWorker(QThread):
    """Runs an export function in a background thread.

    The function is fully prepared (paths, snapshots, session info) on the
    GUI thread and only does file I/O here. Emits done(result) or
    failed(message).
    """

    done = Signal(object)
    failed = Signal(str)

    def __init__(self, func, parent=None):
        super().__init__(parent)
        self.func = func
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.func()
            self.done.emit(self.result)
        except Exception as e:
            self.error = e
            self.failed.emit(str(e))


def _make_curve(plot_widget: pg.PlotWidget, name: str, color) -> pg.PlotDataItem:
    curve = plot_widget.plot([], [], name=name, pen=pg.mkPen(color=color, width=2))
    # Long runs (many hours) stay fast with peak downsampling
    curve.setDownsampling(auto=True, method='peak')
    curve.setClipToView(True)
    return curve


def _new_plot_widget() -> pg.PlotWidget:
    pw = pg.PlotWidget(axisItems={'bottom': TimeAxisItem(orientation='bottom')})
    pw.showGrid(x=True, y=True, alpha=0.3)
    pw.setLabel('bottom', 'Time (h:mm:ss)')
    # Units are in the axis label already - no "(x0.001)" scaling
    pw.getAxis('left').enableAutoSIPrefix(False)
    pw.addLegend(offset=(10, 10))
    return pw


class SlotGraphWidget(QWidget):
    """Graph widget for a single slot with selectable metrics."""

    def __init__(self, slot_number: int, history: SlotDataHistory,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.slot_number = slot_number
        self.history = history
        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)

        controls_layout = QHBoxLayout()
        controls_layout.addWidget(QLabel("Show:"))
        self.metric_checkboxes: Dict[str, QCheckBox] = {}
        for key, name, unit, color, default in METRICS:
            cb = QCheckBox(name)
            cb.setChecked(default)
            cb.setStyleSheet(f"color: rgb({color[0]}, {color[1]}, {color[2]})")
            cb.stateChanged.connect(self.refresh)
            controls_layout.addWidget(cb)
            self.metric_checkboxes[key] = cb
        controls_layout.addStretch()

        self.clear_btn = QPushButton("Clear")
        self.clear_btn.setFixedWidth(60)
        controls_layout.addWidget(self.clear_btn)
        layout.addLayout(controls_layout)

        self.plot_widget = _new_plot_widget()
        self.curves: Dict[str, pg.PlotDataItem] = {}
        for key, name, unit, color, default in METRICS:
            curve = _make_curve(self.plot_widget, f'{name} ({unit})', color)
            curve.hide()
            self.curves[key] = curve
        layout.addWidget(self.plot_widget)

    def refresh(self) -> None:
        """Redraw from the shared history."""
        arrays = self.history.get_arrays()
        t = arrays['time']
        for key in METRIC_KEYS:
            curve = self.curves[key]
            if self.metric_checkboxes[key].isChecked() and len(t) > 0:
                y = arrays[key]
                if key == 'current':
                    y = np.abs(y)
                curve.setData(t, y, connect='finite')
                curve.show()
            else:
                curve.setData([], [])
                curve.hide()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()


class MultiSlotGraphWidget(QWidget):
    """Combined graph showing one metric for all slots."""

    def __init__(self, histories: List[SlotDataHistory], parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.histories = histories
        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        controls_layout = QHBoxLayout()
        controls_layout.addWidget(QLabel("Show:"))
        self.metric_combo = QComboBox()
        self.metric_combo.addItems([f"{name} ({unit})" for _, name, unit, _, _ in METRICS])
        self.metric_combo.currentIndexChanged.connect(self.refresh)
        controls_layout.addWidget(self.metric_combo)
        controls_layout.addSpacing(20)

        self.slot_checkboxes: List[QCheckBox] = []
        for i in range(4):
            cb = QCheckBox(f"Slot {i + 1}")
            cb.setChecked(True)
            cb.stateChanged.connect(self.refresh)
            color = SLOT_COLORS[i]
            cb.setStyleSheet(f"color: rgb({color[0]}, {color[1]}, {color[2]})")
            controls_layout.addWidget(cb)
            self.slot_checkboxes.append(cb)
        controls_layout.addStretch()

        self.clear_btn = QPushButton("Clear All")
        controls_layout.addWidget(self.clear_btn)
        layout.addLayout(controls_layout)

        self.plot_widget = _new_plot_widget()
        self.curves: List[pg.PlotDataItem] = [
            _make_curve(self.plot_widget, f'Slot {i + 1}', SLOT_COLORS[i]) for i in range(4)
        ]
        layout.addWidget(self.plot_widget)

    def refresh(self) -> None:
        idx = self.metric_combo.currentIndex()
        key, name, unit, _, _ = METRICS[idx]
        self.plot_widget.setLabel('left', f"{name} ({unit})")
        for history, curve, cb in zip(self.histories, self.curves, self.slot_checkboxes):
            if cb.isChecked() and len(history) > 0:
                arrays = history.get_arrays()
                y = arrays[key]
                if key == 'current':
                    y = np.abs(y)
                curve.setData(arrays['time'], y, connect='finite')
                curve.show()
            else:
                curve.setData([], [])
                curve.hide()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()


class GraphTabWidget(QTabWidget):
    """Tabbed widget containing the combined view and one tab per slot."""

    def __init__(self, parent: Optional[QWidget] = None, max_points: int = DEFAULT_MAX_POINTS,
                 session_info_provider=None):
        super().__init__(parent)
        self.histories: List[SlotDataHistory] = [SlotDataHistory(max_points) for _ in range(4)]
        # Callable returning a session_info dict for write_session_export()
        self.session_info_provider = session_info_provider
        # Background export worker (kept as attribute while it runs)
        self._export_worker: Optional[ExportWorker] = None
        self._export_title = ""
        self._export_describe = None

        self.multi_graph = MultiSlotGraphWidget(self.histories)
        self.multi_graph.clear_btn.clicked.connect(self.clear_all_data)
        self.addTab(self.multi_graph, "All Slots")

        self.slot_graphs: List[SlotGraphWidget] = []
        for i in range(4):
            graph = SlotGraphWidget(i, self.histories[i])
            graph.clear_btn.clicked.connect(lambda _=False, s=i: self.clear_slot(s))
            self.slot_graphs.append(graph)
            self.addTab(graph, f"Slot {i + 1}")

        corner = QWidget()
        corner_layout = QHBoxLayout(corner)
        corner_layout.setContentsMargins(6, 0, 0, 0)
        self.export_mode_combo = QComboBox()
        self.export_mode_combo.addItem("Session CSV+JSON")
        self.export_mode_combo.addItem("Single CSV")
        corner_layout.addWidget(self.export_mode_combo)
        self.compress_check = QCheckBox("Compress")
        self.compress_check.setChecked(True)  # default of the session mode
        self.export_mode_combo.currentIndexChanged.connect(
            self._on_export_mode_changed)
        corner_layout.addWidget(self.compress_check)
        self.export_btn = QPushButton("Export...")
        self.export_btn.clicked.connect(self._on_export_clicked)
        corner_layout.addWidget(self.export_btn)
        self.setCornerWidget(corner, Qt.TopRightCorner)

        # "Total elapsed" label, centered in the free header space between
        # the tabs and the export controls (overlay child of this widget)
        self.elapsed_label = QLabel("Total elapsed: 0:00:00", self)
        self.elapsed_label.hide()
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._update_elapsed_label)
        self._elapsed_timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elapsed_label()

    def _update_elapsed_label(self):
        """Elapsed time since the first recorded sample of any slot."""
        starts = [h.start_time for h in self.histories
                  if h.start_time is not None]
        if not starts:
            self.elapsed_label.hide()
            return
        elapsed = time.time() - min(starts)
        self.elapsed_label.setText(f"Total elapsed: {format_hms(elapsed)}")
        self.elapsed_label.adjustSize()
        bar = self.tabBar()
        corner = self.cornerWidget(Qt.TopRightCorner)
        x0 = bar.x() + bar.width() + 8
        x1 = (corner.x() - 8) if corner is not None else self.width() - 8
        if x1 - x0 < self.elapsed_label.width():
            self.elapsed_label.hide()
            return
        self.elapsed_label.move(
            (x0 + x1 - self.elapsed_label.width()) // 2,
            bar.y() + (bar.height() - self.elapsed_label.height()) // 2)
        self.elapsed_label.show()
        self.elapsed_label.raise_()

    def apply_theme(self, dark: bool) -> None:
        """Switch all plots between light and dark colours."""
        bg, fg = ((30, 30, 30), (220, 220, 220)) if dark else ('w', 'k')
        widgets = [self.multi_graph.plot_widget] + [g.plot_widget for g in self.slot_graphs]
        for pw in widgets:
            pw.setBackground(bg)
            for name in ('left', 'bottom'):
                axis = pw.getAxis(name)
                axis.setPen(fg)
                axis.setTextPen(fg)
            legend = pw.getPlotItem().legend
            if legend is not None:
                legend.setLabelTextColor(fg)
                for _sample, label in legend.items:  # existing entries
                    label.setText(label.text, color=fg)

    def _refresh_visible(self, slot: Optional[int] = None) -> None:
        current = self.currentWidget()
        if current is self.multi_graph:
            self.multi_graph.refresh()
        elif slot is None or current is self.slot_graphs[slot]:
            if hasattr(current, 'refresh'):
                current.refresh()

    def update_data(self, slot: int, data: Optional[SlotData]) -> None:
        """Record a sample and redraw the visible graph if needed."""
        if data is None or not 0 <= slot < 4:
            return
        if self.histories[slot].add_data(data) and self.isVisible():
            self._refresh_visible(slot)
        self._update_elapsed_label()

    def clear_slot(self, slot: int) -> None:
        self.histories[slot].clear()
        self._refresh_visible()

    def clear_all_data(self) -> None:
        for h in self.histories:
            h.clear()
        self._refresh_visible()
        self._update_elapsed_label()

    # --- CSV export (widget API) ------------------------------------

    def export_csv(self, path: str) -> int:
        """Write all slot histories to one CSV file. Returns row count."""
        return write_csv_file(path, self.histories)

    def _on_export_clicked(self) -> None:
        if self.export_mode_combo.currentIndex() == 0:
            self._export_session_dialog()
        else:
            self._export_single_dialog()

    def _on_export_mode_changed(self, index: int) -> None:
        """Each mode has its own Compress default."""
        self.compress_check.setChecked(index == 0)

    def _guard_has_data(self) -> bool:
        if not any(len(h) for h in self.histories):
            QMessageBox.information(self, "Export", "No data recorded yet.")
            return False
        return True

    def _export_single_dialog(self) -> None:
        if not self._guard_has_data():
            return
        snapshots = [HistorySnapshot(h) for h in self.histories]
        if self.compress_check.isChecked():
            default = default_export_name() + ".zip"
            path, _ = QFileDialog.getSaveFileName(self, "Export CSV", default,
                                                  "ZIP archive (*.zip)")
            if not path:
                return
            if not path.lower().endswith('.zip'):
                path += '.zip'
            self._start_export(
                "Export CSV",
                lambda: write_csv_zip(path, snapshots),
                lambda rows: f"{rows} rows written to\n{path}")
        else:
            default = default_export_name() + ".csv"
            path, _ = QFileDialog.getSaveFileName(self, "Export CSV", default,
                                                  "CSV files (*.csv)")
            if not path:
                return
            self._start_export(
                "Export CSV",
                lambda: write_csv_file(path, snapshots),
                lambda rows: f"{rows} rows written to\n{path}")

    def _export_session_dialog(self) -> None:
        if not self._guard_has_data():
            return
        # The provider may read GUI state - resolve it here, not in the worker
        info = self.session_info_provider() if self.session_info_provider else {}
        snapshots = [HistorySnapshot(h) for h in self.histories]
        if self.compress_check.isChecked():
            default = default_export_name() + ".zip"
            path, _ = QFileDialog.getSaveFileName(self, "Export Session", default,
                                                  "ZIP archive (*.zip)")
            if not path:
                return
            if not path.lower().endswith('.zip'):
                path += '.zip'
            self._start_export(
                "Export Session",
                lambda: write_session_zip(path, snapshots, info),
                lambda metadata: self._describe_session_export(metadata, path))
        else:
            default = default_export_name()
            path, _ = QFileDialog.getSaveFileName(self, "Export Session", default)
            if not path:
                return
            self._start_export(
                "Export Session",
                lambda: write_session_export(path, snapshots, info),
                lambda metadata: self._describe_session_export(metadata, path))

    def _start_export(self, title: str, func, describe) -> None:
        """Run func in a background thread; describe(result) builds the
        success message on the GUI thread."""
        if self._export_worker is not None:
            return  # an export is already running
        self._export_title = title
        self._export_describe = describe
        self.export_btn.setEnabled(False)
        self.export_mode_combo.setEnabled(False)
        worker = ExportWorker(func)
        worker.done.connect(self._on_export_done)
        worker.failed.connect(self._on_export_failed)
        self._export_worker = worker
        worker.start()

    def _on_export_done(self, result) -> None:
        worker, self._export_worker = self._export_worker, None
        if worker is None:
            return
        worker.wait(5000)
        worker.deleteLater()
        self.export_btn.setEnabled(True)
        self.export_mode_combo.setEnabled(True)
        describe, self._export_describe = self._export_describe, None
        title, self._export_title = self._export_title, ""
        if describe is None:
            return
        QMessageBox.information(self, title, describe(result))

    def _on_export_failed(self, message: str) -> None:
        worker, self._export_worker = self._export_worker, None
        if worker is None:
            return
        worker.wait(5000)
        worker.deleteLater()
        self.export_btn.setEnabled(True)
        self.export_mode_combo.setEnabled(True)
        title, self._export_title = self._export_title, ""
        QMessageBox.critical(self, title, f"Could not write export:\n{message}")

    def _describe_session_export(self, metadata: Dict, path: str) -> str:
        text = f"Exported {len(metadata['slots'])} slot file(s) and metadata.json to\n{path}"
        no_settings = [k for k, v in metadata["slots"].items() if v["settings"] is None]
        if no_settings:
            text += (f"\n\nNo stored settings for slot(s) {', '.join(no_settings)} "
                     "(metadata contains null there).")
        return text


def _write_history_csv(writer, slot: int, history: HistorySource) -> int:
    """Write the data rows of one slot's history. Returns the row count."""
    arrays = history.get_arrays()
    rows = 0
    for i in range(len(history)):
        row: list = []
        for col, key in CSV_COLUMNS:
            if key == 'slot':
                row.append(slot + 1)
            elif key == 'timestamp':
                row.append(datetime.fromtimestamp(arrays['wall'][i])
                           .isoformat(timespec='seconds'))
            else:
                v = arrays[key][i]
                if np.isnan(v):
                    row.append('')
                elif key in ('time', 'work_time', 'status', 'capacity', 'resistance'):
                    row.append(int(v))
                else:
                    row.append(f"{v:.4f}")
        writer.writerow(row)
        rows += 1
    return rows


def write_csv_file(path: str, histories: Sequence[HistorySource]) -> int:
    """Write all slot histories to one CSV file. Returns row count."""
    rows = 0
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow([c for c, _ in CSV_COLUMNS])
        for slot, history in enumerate(histories):
            rows += _write_history_csv(writer, slot, history)
    return rows


def _slot_timestamps(history: HistorySource) -> tuple:
    """First and last sample timestamp of a non-empty history (ISO strings)."""
    arrays = history.get_arrays()
    n = len(history)
    first = datetime.fromtimestamp(arrays['wall'][0]).isoformat(timespec='seconds')
    last = datetime.fromtimestamp(arrays['wall'][n - 1]).isoformat(timespec='seconds')
    return first, last


def write_session_export(dir_path: str, histories: Sequence[HistorySource],
                         session_info: Optional[Dict] = None) -> Dict:
    """Export a session into a folder: one CSV per used slot plus metadata.json.

    session_info may provide extra context:
      "settings":      List[Optional[SlotSettings]] per slot (len 4)
      "profile_names": List[Optional[str]] per slot (len 4)
      "battery_names": List[str] per slot (len 4, empty string = none)
      "device":        Optional[dict] with device/transport information
    Returns the metadata dict that was written.
    """
    from mc3000_backup import slot_settings_to_dict

    session_info = session_info or {}
    directory = Path(dir_path)
    if directory.exists() and any(directory.iterdir()):
        raise FileExistsError(f"Folder is not empty: {directory}")
    directory.mkdir(parents=True, exist_ok=True)

    settings = session_info.get("settings") or [None] * 4
    profile_names = session_info.get("profile_names") or [None] * 4
    battery_names = session_info.get("battery_names") or [None] * 4

    slots_meta: Dict[str, Dict] = {}
    started: Optional[str] = None
    for slot, history in enumerate(histories):
        if not len(history):
            continue
        slot_file = f"slot-{slot + 1}.csv"
        rows = 0
        with open(directory / slot_file, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow([c for c, _ in CSV_COLUMNS])
            rows = _write_history_csv(writer, slot, history)
        first, last = _slot_timestamps(history)
        if started is None or first < started:
            started = first
        slot_settings = settings[slot] if slot < len(settings) else None
        slots_meta[str(slot + 1)] = {
            "file": slot_file,
            "rows": rows,
            "first_timestamp": first,
            "last_timestamp": last,
            "profile_name": profile_names[slot] if slot < len(profile_names) else None,
            "battery_name": (battery_names[slot] or None)
            if slot < len(battery_names) else None,
            "settings": slot_settings_to_dict(slot_settings)
            if slot_settings is not None else None
        }

    metadata = {
        "format_version": 1,
        "started_at": started,
        "exported_at": datetime.now().isoformat(timespec='seconds'),
        "device": session_info.get("device"),
        # Legends for all coded values (CSV status column + slot settings)
        "value_maps": VALUE_MAPS,
        "slots": slots_meta
    }
    with open(directory / "metadata.json", 'w', encoding='utf-8') as f:
        json.dump(metadata, f, indent=2, ensure_ascii=False)
        f.write('\n')
    return metadata


def _zip_entries(zip_path: str, entries) -> None:
    """Write (absolute path, archive name) pairs into a zip archive."""
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for path, arcname in entries:
            zf.write(str(path), arcname)


def _zip_stem(zip_path: str) -> str:
    """Base name for the content of an archive (never empty)."""
    stem = Path(zip_path).stem
    return stem or "mc3000_export"


def write_csv_zip(zip_path: str, histories: Sequence[HistorySource]) -> int:
    """Write all slot histories as one CSV compressed into a zip archive.

    The archive contains a single CSV file named after the archive. Returns
    the row count; the uncompressed file only exists in a temporary folder.
    """
    stem = _zip_stem(zip_path)
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = Path(tmp) / f"{stem}.csv"
        rows = write_csv_file(str(csv_path), histories)
        _zip_entries(zip_path, [(csv_path, csv_path.name)])
    return rows


def write_session_zip(zip_path: str, histories: Sequence[HistorySource],
                      session_info: Optional[Dict] = None) -> Dict:
    """Export a session and compress it into a zip archive.

    The archive contains one folder at its root (named after the archive)
    holding the per-slot CSV files and metadata.json. Returns the metadata.
    """
    stem = _zip_stem(zip_path)
    with tempfile.TemporaryDirectory() as tmp:
        session_dir = Path(tmp) / stem
        metadata = write_session_export(str(session_dir), histories,
                                        session_info)
        entries = [(path, f"{stem}/{path.name}")
                   for path in sorted(session_dir.iterdir())]
        _zip_entries(zip_path, entries)
    return metadata