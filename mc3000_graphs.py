"""
MC3000 Real-time Graphs

Real-time plotting widgets for monitoring battery charging data.
Uses pyqtgraph for fast, interactive plots.

The history of a slot covers the whole run of a program (up to 48 h at
1 Hz by default) and is shared between the "All Slots" view and the
per-slot tabs. It can be exported as CSV.
"""

import time
from typing import Optional, Dict, List

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTabWidget,
    QLabel, QPushButton, QComboBox, QCheckBox
)
from PySide6.QtCore import Qt

import numpy as np
import pyqtgraph as pg

from mc3000_protocol import (
    SlotData, STATUS_CHARGING, STATUS_DISCHARGING,
    STATUS_RESTING, STATUS_FINISHED
)
from mc3000_export import ExportBar, write_csv_file
from mc3000_stats import format_hms

# Configure pyqtgraph
pg.setConfigOptions(antialias=True, background='w', foreground='k')

# Colors for each slot
SLOT_COLORS = [
    (31, 119, 180),   # Blue
    (255, 127, 14),   # Orange
    (44, 160, 44),    # Green
    (214, 39, 40),    # Red
]

ACTIVE_STATUSES = (STATUS_CHARGING, STATUS_DISCHARGING, STATUS_RESTING)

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

        self.multi_graph = MultiSlotGraphWidget(self.histories)
        self.multi_graph.clear_btn.clicked.connect(self.clear_all_data)
        self.addTab(self.multi_graph, "All Slots")

        self.slot_graphs: List[SlotGraphWidget] = []
        for i in range(4):
            graph = SlotGraphWidget(i, self.histories[i])
            graph.clear_btn.clicked.connect(lambda _=False, s=i: self.clear_slot(s))
            self.slot_graphs.append(graph)
            self.addTab(graph, f"Slot {i + 1}")

        self.export_bar = ExportBar(self.histories, session_info_provider)
        self.setCornerWidget(self.export_bar, Qt.TopRightCorner)

        # "Total elapsed" label, centered in the free header space between
        # the tabs and the export controls (overlay child of this widget)
        self.elapsed_label = QLabel("Total elapsed: 0:00:00", self)
        self.elapsed_label.hide()
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elapsed_label()

    def _update_elapsed_label(self):
        """Total time of the current record: from the first to the last
        recorded sample - it only grows while data is being recorded."""
        active = [h for h in self.histories if len(h)]
        if not active:
            self.elapsed_label.hide()
            return
        start = min(h.start_time for h in active)
        last = max(h.get_arrays()['wall'][-1] for h in active)
        elapsed = last - start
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
