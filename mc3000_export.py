"""
MC3000 Export

Writing recorded slot histories to CSV files, session folders with
metadata.json, and zip archives - plus the export bar (mode selector,
compression toggle, dialogs and background worker) used by the graphs
panel.
"""

import csv
import json
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import (
    Any, Callable, Dict, Iterable, Optional,
    Protocol, Sequence, Tuple
)

import numpy as np
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout,
    QMessageBox, QPushButton, QWidget,
)

from mc3000_protocol import (
    STATUS_CODES, ERROR_CODES, BATTERY_TYPES,
    OPERATION_MODES_BY_BATTERY, CYCLE_MODES
)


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


class HistorySource(Protocol):
    """Anything with get_arrays()/__len__() - the live history or a snapshot."""

    def get_arrays(self) -> Dict[str, np.ndarray]: ...

    def __len__(self) -> int: ...


class HistorySnapshot:
    """Frozen copy of one slot's history.

    The live history is mutated on the GUI thread while the charger is
    polling; a snapshot is taken on the GUI thread and handed to the export
    worker, which can then write files without racing the poll updates.
    Duck-types SlotDataHistory (get_arrays/len), so the export writers
    accept both.
    """

    def __init__(self, history: HistorySource):
        arrays = history.get_arrays()
        self._arrays = {k: v.copy() for k, v in arrays.items()}
        self._n = len(history)

    def get_arrays(self) -> Dict[str, np.ndarray]:
        return self._arrays

    def __len__(self) -> int:
        return self._n


class ExportWorker(QThread):
    """Runs an export function in a background thread.

    The function is fully prepared (paths, snapshots, session info) on the
    GUI thread and only does file I/O here. Emits done(result) or
    failed(message).
    """

    done = Signal(object)
    failed = Signal(str)

    def __init__(self, func: Callable[[], Any],
                 parent: Optional[QWidget] = None):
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


def default_export_name(slot_number: Optional[int] = None,
                        battery_name: Optional[str] = None) -> str:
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


def _slot_timestamps(history: HistorySource) -> Tuple[str, str]:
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


def _zip_entries(zip_path: str,
                 entries: Iterable[Tuple[Path, str]]) -> None:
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


class ExportBar(QWidget):
    """Export controls for the graphs panel: the mode selector, the
    compression toggle and the Export button, plus the dialogs and the
    background worker that write the files.

    The histories list and the session_info provider are injected; the
    bar never touches the plots themselves.
    """

    def __init__(self, histories: Sequence[HistorySource],
                 session_info_provider: Optional[Callable[[], Dict]] = None,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.histories = histories
        self.session_info_provider = session_info_provider
        # Background export worker (kept as attribute while it runs)
        self._export_worker: Optional[ExportWorker] = None
        self._export_title = ""
        self._export_describe: Optional[Callable[[Any], str]] = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 0, 0, 0)
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Session CSV+JSON")
        self.mode_combo.addItem("Single CSV")
        layout.addWidget(self.mode_combo)
        self.compress_check = QCheckBox("Compress")
        self.compress_check.setChecked(True)  # default of the session mode
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        layout.addWidget(self.compress_check)
        self.export_btn = QPushButton("Export...")
        self.export_btn.clicked.connect(self._on_export_clicked)
        layout.addWidget(self.export_btn)

    def _on_export_clicked(self) -> None:
        if self.mode_combo.currentIndex() == 0:
            self._export_session_dialog()
        else:
            self._export_single_dialog()

    def _on_mode_changed(self, index: int) -> None:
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

    def _start_export(self, title: str, func: Callable[[], Any],
                      describe: Callable[[Any], str]) -> None:
        """Run func in a background thread; describe(result) builds the
        success message on the GUI thread."""
        if self._export_worker is not None:
            return  # an export is already running
        self._export_title = title
        self._export_describe = describe
        self.export_btn.setEnabled(False)
        self.mode_combo.setEnabled(False)
        worker = ExportWorker(func)
        worker.done.connect(self._on_export_done)
        worker.failed.connect(self._on_export_failed)
        self._export_worker = worker
        worker.start()

    def _on_export_done(self, result: Any) -> None:
        worker, self._export_worker = self._export_worker, None
        if worker is None:
            return
        worker.wait(5000)
        worker.deleteLater()
        self.export_btn.setEnabled(True)
        self.mode_combo.setEnabled(True)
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
        self.mode_combo.setEnabled(True)
        title, self._export_title = self._export_title, ""
        QMessageBox.critical(self, title, f"Could not write export:\n{message}")

    def _describe_session_export(self, metadata: Dict, path: str) -> str:
        text = f"Exported {len(metadata['slots'])} slot file(s) and metadata.json to\n{path}"
        no_settings = [k for k, v in metadata["slots"].items() if v["settings"] is None]
        if no_settings:
            text += (f"\n\nNo stored settings for slot(s) {', '.join(no_settings)} "
                     "(metadata contains null there).")
        return text
