# -*- coding: utf-8 -*-
"""Avata360 Studio desktop GUI (PySide6)."""
from __future__ import annotations

import math
import os
import sys
import traceback

import cv2
import numpy as np
from PySide6.QtCore import Qt, QThread, QTimer, Signal, QSize
from PySide6.QtGui import QAction, QImage, QPainter, QPixmap, QColor, QIcon
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter,
    QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget, QCheckBox, QSlider,
    QInputDialog, QListWidget, QListWidgetItem, QDockWidget,
)

from . import __version__
from .library import PhotoItem, scan_pairs
from .project import AvataProject
from .utils import imwrite_unicode


# --------------------------------------------------------------------------- utils
def apply_exposure(rgb: np.ndarray, ev: float) -> np.ndarray:
    if abs(ev) < 1e-3:
        return rgb
    factor = 2.0 ** float(ev)
    out = rgb.astype(np.float32) * factor
    return np.clip(out, 0, 255).astype(np.uint8)


def auto_exposure(rgb: np.ndarray) -> float:
    """Return EV so that the 99.5th percentile maps to ~235."""
    if rgb is None or rgb.size == 0:
        return 0.0
    lum = rgb.astype(np.float32).mean(axis=2)
    p = float(np.percentile(lum, 99.5))
    if p < 1:
        return 0.0
    ev = math.log2(235.0 / p)
    return float(np.clip(ev, -1.0, 3.0))


def numpy_to_qimage(rgb: np.ndarray) -> QImage:
    if rgb.dtype != np.uint8:
        rgb = np.clip(rgb, 0, 255).astype(np.uint8)
    rgb = np.ascontiguousarray(rgb)
    h, w, c = rgb.shape
    qimg = QImage(rgb.data, w, h, w * 3, QImage.Format_RGB888)
    return qimg.copy()


# --------------------------------------------------------------------------- canvas
class ImageCanvas(QWidget):
    dragged = Signal(float, float, bool)   # dx, dy, shift
    wheeled = Signal(int)
    reset_requested = Signal()
    interaction_started = Signal()
    interaction_finished = Signal()
    clicked = Signal(float, float)

    def __init__(self, interactive: bool = True, parent=None):
        super().__init__(parent)
        self.interactive = interactive
        self._qimage: QImage | None = None
        self._pixmap: QPixmap | None = None
        self._last_pos = None
        self.setMinimumSize(320, 240)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setStyleSheet('background:#111;')
        self.setMouseTracking(True)

    def set_image(self, rgb: np.ndarray):
        self._qimage = numpy_to_qimage(rgb)
        self._pixmap = QPixmap.fromImage(self._qimage)
        self.update()

    def clear(self):
        self._qimage = None
        self._pixmap = None
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#111111'))
        if self._pixmap is None:
            p.setPen(QColor('#888888'))
            p.drawText(self.rect(), Qt.AlignCenter, '请打开 DJI Avata360 的 DOWN / UP 两张 DNG')
            return
        img_size = self._pixmap.size()
        avail = self.size()
        scale = min(avail.width() / img_size.width(), avail.height() / img_size.height())
        w = max(1, int(img_size.width() * scale))
        h = max(1, int(img_size.height() * scale))
        x = (avail.width() - w) // 2
        y = (avail.height() - h) // 2
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawPixmap(x, y, w, h, self._pixmap)
        if self.interactive:
            p.setPen(QColor(230, 230, 230, 180))
            p.drawText(8, self.height() - 8, '拖动 = 改变视角 · 滚轮 = 变焦 · Shift+拖动 = 旋转 · 双击 = 重置')

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        if self.interactive:
            self._last_pos = event.position()
            self.setCursor(Qt.ClosedHandCursor)
            self.interaction_started.emit()
        elif self._pixmap is not None:
            # non-interactive panorama: emit normalized coordinates inside image
            img_size = self._pixmap.size()
            avail = self.size()
            scale = min(avail.width() / img_size.width(), avail.height() / img_size.height())
            w = max(1, int(img_size.width() * scale))
            h = max(1, int(img_size.height() * scale))
            x0 = (avail.width() - w) // 2
            y0 = (avail.height() - h) // 2
            p = event.position()
            if x0 <= p.x() < x0 + w and y0 <= p.y() < y0 + h:
                self.clicked.emit((p.x() - x0) / w, (p.y() - y0) / h)

    def mouseReleaseEvent(self, event):
        if self._last_pos is not None:
            self.interaction_finished.emit()
        self._last_pos = None
        self.unsetCursor()

    def mouseMoveEvent(self, event):
        if not self.interactive or self._last_pos is None:
            return
        pos = event.position()
        dx = pos.x() - self._last_pos.x()
        dy = pos.y() - self._last_pos.y()
        self._last_pos = pos
        self.dragged.emit(dx, dy, bool(event.modifiers() & Qt.ShiftModifier))

    def wheelEvent(self, event):
        if self.interactive:
            self.wheeled.emit(event.angleDelta().y())

    def mouseDoubleClickEvent(self, event):
        if self.interactive:
            self.reset_requested.emit()


# --------------------------------------------------------------------------- workers
class LoadWorker(QThread):
    progress = Signal(str, float)
    done = Signal(object)
    error = Signal(str)

    def __init__(self, path: str):
        super().__init__()
        self.path = path

    def run(self):
        try:
            self.progress.emit('打开 DNG…', 0.02)
            project = AvataProject.open(self.path)
            self.progress.emit('读取标定…', 0.08)
            project.load_calibration()
            self.progress.emit('解码双镜头预览（首次约几秒）…', 0.15)
            project.load_display(lambda m, f: self.progress.emit(m, 0.15 + 0.55 * f))
            self.progress.emit('拼接全景预览…', 0.75)
            project.get_panorama(2048, lambda m, f: self.progress.emit(m, 0.75 + 0.22 * f))
            self.done.emit(project)
        except Exception as e:
            self.error.emit('%s\n%s' % (e, traceback.format_exc()))


class RenderWorker(QThread):
    done = Signal(object, object)   # image, coverage
    error = Signal(str)

    def __init__(self, project: AvataProject, params: dict):
        super().__init__()
        self.project = project
        self.params = params

    def run(self):
        try:
            img, cov = self.project.render_preview_crop(**self.params)
            self.done.emit(img, cov)
        except Exception as e:
            self.error.emit(str(e))


class CalibrateWorker(QThread):
    progress = Signal(str, float)
    done = Signal(object)
    error = Signal(str)

    def __init__(self, project: AvataProject):
        super().__init__()
        self.project = project

    def run(self):
        try:
            cal = self.project.calibrate(lambda m, f: self.progress.emit(m, f))
            self.project.load_display(lambda m, f: self.progress.emit(m, 0.6 + 0.2 * f))
            self.project.panorama = None
            self.project.get_panorama(2048, lambda m, f: self.progress.emit(m, 0.8 + 0.19 * f))
            self.done.emit(cal)
        except Exception as e:
            self.error.emit('%s\n%s' % (e, traceback.format_exc()))


class ExportWorker(QThread):
    progress = Signal(str, float)
    done = Signal(str)
    error = Signal(str)

    def __init__(self, project: AvataProject, kwargs: dict):
        super().__init__()
        self.project = project
        self.kwargs = kwargs

    def run(self):
        try:
            out = self.project.export_dng(progress=lambda m, f: self.progress.emit(m, f), **self.kwargs)
            self.done.emit(out)
        except Exception as e:
            self.error.emit('%s\n%s' % (e, traceback.format_exc()))


class PanoExportWorker(QThread):
    progress = Signal(str, float)
    done = Signal(str)
    error = Signal(str)

    def __init__(self, project: AvataProject, out_path: str, width: int):
        super().__init__()
        self.project = project
        self.out_path = out_path
        self.width = width

    def run(self):
        try:
            out = self.project.export_panorama_dng(self.out_path, self.width,
                                                   progress=lambda m, f: self.progress.emit(m, f))
            self.done.emit(out)
        except Exception as e:
            self.error.emit('%s\n%s' % (e, traceback.format_exc()))


# --------------------------------------------------------------------------- export dialog
class ExportDialog(QDialog):
    def __init__(self, parent, project: AvataProject, params: dict):
        super().__init__(parent)
        self.setWindowTitle('导出 RAW DNG（16-bit LinearRaw）')
        self.resize(560, 430)
        self.project = project
        self.params = params
        form = QFormLayout(self)

        path_row = QHBoxLayout()
        self.name_edit = QLineEdit(self.default_name())
        self.browse_btn = QPushButton('浏览…')
        self.browse_btn.clicked.connect(self.browse)
        path_row.addWidget(self.name_edit, 1)
        path_row.addWidget(self.browse_btn)
        form.addRow('输出位置 / 文件名', path_row)

        size_row = QHBoxLayout()
        self.width_spin = QSpinBox()
        self.width_spin.setRange(512, 15360)
        self.width_spin.setSingleStep(256)
        self.width_spin.setValue(int(params.get('width', 4096)))
        self.height_spin = QSpinBox()
        self.height_spin.setRange(256, 15360)
        self.height_spin.setSingleStep(256)
        self.height_spin.setValue(int(params.get('height', 2304)))
        self.lock_aspect = QCheckBox('锁定画幅比例')
        self.lock_aspect.setChecked(True)
        size_row.addWidget(self.width_spin)
        size_row.addWidget(QLabel('×'))
        size_row.addWidget(self.height_spin)
        size_row.addWidget(self.lock_aspect)
        form.addRow('输出尺寸（像素）', size_row)
        auto_row = QHBoxLayout()
        self.auto_size = QCheckBox('按 FOV 自动计算尺寸')
        self.auto_size.setChecked(True)
        self.pxdeg = QDoubleSpinBox()
        self.pxdeg.setRange(5.0, 100.0)
        self.pxdeg.setDecimals(1)
        self.pxdeg.setSingleStep(1.0)
        self.pxdeg.setValue(42.0)
        self.pxdeg.setSuffix(' px/°')
        auto_row.addWidget(self.auto_size)
        auto_row.addWidget(QLabel('每度像素'))
        auto_row.addWidget(self.pxdeg)
        form.addRow('', auto_row)
        self.auto_note = QLabel('参考：本机镜头中心约 42 px/°（默认，接近 1:1 采样）；16K 全景等效约 43 px/°，'
                                '8K 全景约 21 px/°。100° 想要 3000×2000（3:2）就把 px/° 设为 30。')
        self.auto_note.setWordWrap(True)
        self.auto_note.setStyleSheet('color:#666; font-size:11px;')
        form.addRow('', self.auto_note)
        self.size_hint = QLabel()
        self.size_hint.setStyleSheet('color:#666;')
        form.addRow('', self.size_hint)
        self.info = QLabel(self.summary_text())
        self.info.setWordWrap(True)
        form.addRow('当前裁切', self.info)
        self.preview_check = QCheckBox('嵌入 JPEG 预览图（仅供缩略图，不影响 RAW 数据）')
        self.preview_check.setChecked(True)
        form.addRow('', self.preview_check)
        self.bayer_check = QCheckBox('Bayer CFA DNG（兼容 LR AI 去杂色；非 LinearRaw）')
        self.bayer_check.setToolTip('勾选后把渲染结果重马赛克成 RGGB 单通道 CFA DNG。LR AI 去杂色可能识别；DxO 仍需相机/镜头支持。')
        form.addRow('', self.bayer_check)
        note = QLabel('导出为 16-bit 3 通道线性 RAW（PhotometricInterpretation=LinearRaw），'
                      '像素值直接来自原始 16-bit Bayer 数据的去马赛克与几何重采样，'
                      '不是 JPEG 回写，可在 Lightroom / Photoshop Camera Raw 中作为 RAW 调整。')
        note.setWordWrap(True)
        note.setStyleSheet('color:#666;')
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.width_spin.valueChanged.connect(self.on_width_changed)
        self.height_spin.valueChanged.connect(self.on_height_changed)
        self.auto_size.toggled.connect(self.on_auto_toggled)
        self.pxdeg.valueChanged.connect(self.recompute_auto)
        self.on_auto_toggled(True)

    def default_name(self):
        stem = self.project.name
        ext = '.dng'
        return os.path.join(os.path.dirname(self.project.down.path), stem + '_crop_DNG' + ext)

    def browse(self):
        path, _ = QFileDialog.getSaveFileName(self, '选择导出位置', self.name_edit.text(), 'DNG (*.dng)')
        if path:
            self.name_edit.setText(path)

    def summary_text(self):
        p = self.params
        return '视场角 %.1f° · yaw %.1f° · pitch %.1f° · roll %.1f°' % (
            p['hfov'], p['yaw'], p['pitch'], p['roll'])

    def on_auto_toggled(self, checked):
        self.auto_size.blockSignals(True)
        self.auto_size.setChecked(checked)
        self.auto_size.blockSignals(False)
        self.width_spin.setEnabled(not checked)
        self.height_spin.setEnabled(not checked)
        self.lock_aspect.setEnabled(not checked)
        if checked:
            self.recompute_auto()
        self.update_size_hint()

    def recompute_auto(self):
        if not self.auto_size.isChecked():
            return
        p = self.params
        w = max(512, min(15360, int(round(p['hfov'] * self.pxdeg.value()))))
        h = max(256, min(15360, int(round(w * p['height'] / float(p['width'])))))
        self.width_spin.blockSignals(True)
        self.height_spin.blockSignals(True)
        self.width_spin.setValue(w)
        self.height_spin.setValue(h)
        self.width_spin.blockSignals(False)
        self.height_spin.blockSignals(False)
        self.update_size_hint()

    def on_width_changed(self, w):
        if self.auto_size.isChecked():
            return
        if self.lock_aspect.isChecked():
            p = self.params
            self.height_spin.blockSignals(True)
            self.height_spin.setValue(int(round(w * p['height'] / float(p['width']))))
            self.height_spin.blockSignals(False)
        self.update_size_hint()

    def on_height_changed(self, h):
        if self.auto_size.isChecked():
            return
        if self.lock_aspect.isChecked():
            p = self.params
            self.width_spin.blockSignals(True)
            self.width_spin.setValue(int(round(h * p['width'] / float(p['height']))))
            self.width_spin.blockSignals(False)
        self.update_size_hint()

    def update_size_hint(self):
        w, h = self.width_spin.value(), self.height_spin.value()
        p = self.params
        pxdeg = w / max(p['hfov'], 0.1)
        self.size_hint.setText('约 %.1f px/°；输出 %d×%d = %.1f MP' % (
            pxdeg, w, h, w * h / 1e6))

    def values(self):
        p = dict(self.params)
        if self.auto_size.isChecked():
            self.recompute_auto()
        p['width'] = self.width_spin.value()
        p['height'] = self.height_spin.value()
        p['px_per_degree'] = self.pxdeg.value() if self.auto_size.isChecked() else None
        p['embed_preview'] = self.preview_check.isChecked() 
        p['bayer_compat'] = self.bayer_check.isChecked()
        return self.name_edit.text().strip(), p


class BatchExportDialog(QDialog):
    def __init__(self, parent, items):
        super().__init__(parent)
        self.setWindowTitle('批量导出裁切 DNG')
        self.resize(580, 330)
        self.items = [it for it in items if it.checked]
        form = QFormLayout(self)
        folder_row = QHBoxLayout()
        default_folder = os.path.join(os.path.dirname(self.items[0].down_path), 'Avata360_导出')
        self.folder_edit = QLineEdit(default_folder)
        browse = QPushButton('浏览…')
        browse.clicked.connect(self.browse)
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(browse)
        form.addRow('输出文件夹', folder_row)
        self.pxdeg = QDoubleSpinBox()
        self.pxdeg.setRange(5.0, 100.0)
        self.pxdeg.setDecimals(1)
        self.pxdeg.setValue(42.0)
        self.pxdeg.setSuffix(' px/°')
        form.addRow('每度像素（按 FOV 自动算尺寸）', self.pxdeg)
        self.preview_check = QCheckBox('嵌入 JPEG 预览图')
        self.preview_check.setChecked(True)
        form.addRow('', self.preview_check)
        self.bayer_check = QCheckBox('导出 Bayer CFA DNG（兼容 LR AI 去杂色）')
        form.addRow('', self.bayer_check)
        info = QLabel('将导出 %d 个勾选项目。每个项目使用它在胶片栏中保存的 FOV / yaw / pitch / roll / 画幅比例；'
                      '输出尺寸 = FOV × 每度像素，宽高比按各项目画幅比例。' % len(self.items))
        info.setWordWrap(True)
        form.addRow(info)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def browse(self):
        folder = QFileDialog.getExistingDirectory(self, '选择批量导出文件夹', self.folder_edit.text())
        if folder:
            self.folder_edit.setText(folder)

    def values(self):
        return (self.folder_edit.text().strip(), self.pxdeg.value(),
                self.preview_check.isChecked(), self.bayer_check.isChecked())


class BatchExportWorker(QThread):
    progress = Signal(str, float)
    done = Signal(list)
    error = Signal(str)

    def __init__(self, items, folder: str, pxdeg: float, embed_preview: bool, bayer_compat: bool = False):
        super().__init__()
        self.items = items
        self.folder = folder
        self.pxdeg = pxdeg
        self.embed_preview = embed_preview
        self.bayer_compat = bayer_compat

    def run(self):
        from .library import aspect_dims
        try:
            os.makedirs(self.folder, exist_ok=True)
            outputs = []
            total = len(self.items)
            for i, item in enumerate(self.items):
                self.progress.emit('(%d/%d) %s：准备…' % (i + 1, total, item.name), i / max(1, total))
                project = item.project or AvataProject.open(item.down_path)
                if project.calibration is None:
                    project.load_calibration()
                p = item.params
                project.calibration.level_pitch_deg = float(p.get('level_pitch', 0.0))
                project.calibration.level_roll_deg = float(p.get('level_roll', 0.0))
                aw, ah = aspect_dims(p)
                width = int(round(float(p.get('hfov', 90.0)) * self.pxdeg))
                width = max(512, min(15360, width))
                height = max(256, min(15360, int(round(width * ah / float(aw)))))
                out = os.path.join(self.folder, item.name + '_crop.dng')
                n = 1
                while os.path.exists(out):
                    n += 1
                    out = os.path.join(self.folder, '%s_crop_%d.dng' % (item.name, n))
                project.export_dng(out, width, height, p.get('hfov', 90), p.get('yaw', 110),
                                   p.get('pitch', -15), p.get('roll', 0), feather=p.get('feather', 3.0),
                                   embed_preview=self.embed_preview, bayer_compat=self.bayer_compat,
                                   progress=lambda m, f, i=i, item=item: self.progress.emit(
                                       '(%d/%d) %s：%s' % (i + 1, total, item.name, m),
                                       (i + f) / max(1, total)))
                item.project = project
                outputs.append(out)
            self.done.emit(outputs)
        except Exception as e:
            self.error.emit('%s\n%s' % (e, traceback.format_exc()))


# --------------------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    ASPECTS = [('16:9', 16, 9), ('3:2', 3, 2), ('4:3', 4, 3), ('1:1', 1, 1),
               ('2:1 全景', 2, 1), ('9:16 竖屏', 9, 16), ('自定义', 0, 0)]

    def __init__(self):
        super().__init__()
        self.setWindowTitle('Avata360 Studio - 大疆 Avata 360 双镜头 DNG 拼接与 RAW 裁切')
        self.resize(1500, 900)
        self.project: AvataProject | None = None
        self.items: list[PhotoItem] = []
        self.current_item: PhotoItem | None = None
        self.current_index = -1
        self._loading_key = None
        self._applying_params = False
        self.load_worker = None
        self.render_worker = None
        self.cal_worker = None
        self.export_worker = None
        self.batch_worker = None
        self.render_pending = False
        self._interacting = False
        self.auto_ev = 0.0
        self.params = dict(width=1400, height=788, hfov=90.0, yaw=110.0, pitch=-15.0,
                           roll=0.0, feather=3.0)
        self._build_ui()
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self.request_render)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        toolbar = self.addToolBar('主要')
        toolbar.setMovable(False)
        a_open = QAction('导入照片…（可多选）', self)
        a_open.setShortcut('Ctrl+O')
        a_open.triggered.connect(self.open_files)
        toolbar.addAction(a_open)
        a_folder = QAction('导入文件夹…', self)
        a_folder.triggered.connect(self.open_folder)
        toolbar.addAction(a_folder)
        self.a_duplicate = QAction('复制当前裁切', self)
        self.a_duplicate.triggered.connect(self.duplicate_current_crop)
        self.a_duplicate.setEnabled(False)
        toolbar.addAction(self.a_duplicate)
        self.a_batch = QAction('批量导出…', self)
        self.a_batch.triggered.connect(self.batch_export)
        self.a_batch.setEnabled(False)
        toolbar.addAction(self.a_batch)
        toolbar.addSeparator()
        self.a_export = QAction('导出当前 DNG…', self)
        self.a_export.setShortcut('Ctrl+E')
        self.a_export.triggered.connect(self.export_dng)
        self.a_export.setEnabled(False)
        toolbar.addAction(self.a_export)
        self.a_pano_export = QAction('导出全景 DNG…', self)
        self.a_pano_export.triggered.connect(self.export_panorama_dng)
        self.a_pano_export.setEnabled(False)
        toolbar.addAction(self.a_pano_export)
        self.a_jpg = QAction('导出当前视图 JPG…', self)
        self.a_jpg.triggered.connect(self.export_jpg)
        self.a_jpg.setEnabled(False)
        toolbar.addAction(self.a_jpg)
        toolbar.addSeparator()
        self.a_cal = QAction('自动标定（消除接缝）', self)
        self.a_cal.triggered.connect(self.auto_calibrate)
        self.a_cal.setEnabled(False)
        toolbar.addAction(self.a_cal)
        about = QAction('关于', self)
        about.triggered.connect(self.show_about)
        toolbar.addAction(about)

        splitter = QSplitter(Qt.Horizontal)

        # left: metadata
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(4, 4, 4, 4)
        self.meta_title = QLabel('元数据')
        self.meta_title.setStyleSheet('font-weight:bold; font-size:13px;')
        lv.addWidget(self.meta_title)
        self.meta_tree = QTreeWidget()
        self.meta_tree.setColumnCount(3)
        self.meta_tree.setHeaderLabels(['项目', 'DOWN', 'UP'])
        self.meta_tree.setAlternatingRowColors(True)
        self.meta_tree.setColumnWidth(0, 125)
        self.meta_tree.setColumnWidth(1, 190)
        self.meta_tree.setColumnWidth(2, 190)
        lv.addWidget(self.meta_tree)
        splitter.addWidget(left)
        splitter.setSizes([560, 940])

        # center: tabs
        center = QWidget()
        cv = QVBoxLayout(center)
        cv.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.crop_canvas = ImageCanvas(interactive=True)
        self.pano_canvas = ImageCanvas(interactive=False)
        self.pano_canvas.clicked.connect(self.on_pano_click)
        self.tabs.addTab(self.crop_canvas, '裁切预览')
        self.tabs.addTab(self.pano_canvas, '全景预览')
        self.tabs.currentChanged.connect(self.on_tab_changed)
        cv.addWidget(self.tabs)
        splitter.addWidget(center)
        splitter.setStretchFactor(1, 1)

        # right: controls
        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(6, 6, 6, 6)
        title = QLabel('裁切设置')
        title.setStyleSheet('font-weight:bold; font-size:13px;')
        rv.addWidget(title)

        form = QFormLayout()
        self.aspect_combo = QComboBox()
        for name, aw, ah in self.ASPECTS:
            self.aspect_combo.addItem(name)
        self.aspect_combo.currentIndexChanged.connect(self.on_aspect_changed)
        form.addRow('画幅比例', self.aspect_combo)
        self.custom_w = QSpinBox(); self.custom_w.setRange(16, 20000); self.custom_w.setValue(16)
        self.custom_h = QSpinBox(); self.custom_h.setRange(16, 20000); self.custom_h.setValue(9)
        ch = QHBoxLayout(); ch.addWidget(self.custom_w); ch.addWidget(QLabel('×')); ch.addWidget(self.custom_h)
        self.custom_row = QWidget(); self.custom_row.setLayout(ch)
        form.addRow('自定义画幅', self.custom_row)
        self.custom_row.setVisible(False)

        self.fov = self._slider_spin(20, 150, 90, 0.1, '°')
        form.addRow('水平视场角 FOV', self.fov[0])
        self.yaw = self._slider_spin(-180, 180, 110, 0.1, '°')
        form.addRow('旋转角 yaw', self.yaw[0])
        self.pitch = self._slider_spin(-90, 90, -15, 0.1, '°')
        form.addRow('俯仰角 pitch', self.pitch[0])
        self.roll = self._slider_spin(-180, 180, 0, 0.1, '°')
        form.addRow('横滚角 roll', self.roll[0])
        self.feather = self._slider_spin(0.5, 10, 3.0, 0.1, '°')
        form.addRow('接缝羽化', self.feather[0])
        self.ev = self._slider_spin(-3.0, 3.0, 0.0, 0.1, ' EV')
        form.addRow('预览曝光补偿', self.ev[0])
        rv.addLayout(form)
        rv.addSpacing(6)
        level_title = QLabel('全景水平校正')
        level_title.setStyleSheet('font-weight:bold;')
        rv.addWidget(level_title)
        level_form = QFormLayout()
        self.level_pitch = self._slider_spin(-30, 30, 0, 0.1, '°')
        level_form.addRow('校正 pitch', self.level_pitch[0])
        self.level_roll = self._slider_spin(-30, 30, 0, 0.1, '°')
        level_form.addRow('校正 roll', self.level_roll[0])
        rv.addLayout(level_form)
        level_note = QLabel('对整个全景世界坐标做 pitch/roll 旋转，0 表示不旋转；'
                            '只影响显示与裁切方向，不修改原始 RAW。')
        level_note.setWordWrap(True)
        level_note.setStyleSheet('color:#666; font-size:11px;')
        rv.addWidget(level_note)
        self.level_pitch[1].valueChanged.connect(self.on_level_changed)
        self.level_roll[1].valueChanged.connect(self.on_level_changed)

        row = QHBoxLayout()
        self.btn_reset = QPushButton('重置视角')
        self.btn_reset.clicked.connect(self.reset_view)
        row.addWidget(self.btn_reset)
        self.btn_level = QPushButton('重置水平校正')
        self.btn_level.setToolTip('把校正 pitch / roll 归零；不会自动检测地平线')
        self.btn_level.clicked.connect(self.zero_level)
        row.addWidget(self.btn_level)
        rv.addLayout(row)
        rv.addSpacing(8)
        self.crop_info = QLabel('—')
        self.crop_info.setWordWrap(True)
        self.crop_info.setStyleSheet('color:#555;')
        rv.addWidget(self.crop_info)
        self.cal_info = QLabel('未加载')
        self.cal_info.setWordWrap(True)
        self.cal_info.setStyleSheet('color:#555; font-size:11px;')
        rv.addWidget(self.cal_info)
        rv.addStretch(1)
        right_scroll.setWidget(right)
        splitter.addWidget(right_scroll)
        splitter.setSizes([560, 760, 300])
        self.setCentralWidget(splitter)

        # bottom filmstrip (Lightroom-like)
        self.film_dock = QDockWidget('照片胶片栏', self)
        self.film_dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
        film = QWidget()
        fl = QVBoxLayout(film)
        fl.setContentsMargins(4, 2, 4, 2)
        bar = QHBoxLayout()
        self.film_info = QLabel('未导入照片')
        self.film_info.setStyleSheet('color:#555;')
        bar.addWidget(self.film_info, 1)
        self.btn_select_all = QPushButton('全选')
        self.btn_select_all.clicked.connect(self.select_all_items)
        bar.addWidget(self.btn_select_all)
        self.btn_select_none = QPushButton('全不选')
        self.btn_select_none.clicked.connect(self.select_no_items)
        bar.addWidget(self.btn_select_none)
        fl.addLayout(bar)
        self.film_list = QListWidget()
        self.film_list.setViewMode(QListWidget.IconMode)
        self.film_list.setFlow(QListWidget.LeftToRight)
        self.film_list.setWrapping(False)
        self.film_list.setResizeMode(QListWidget.Adjust)
        self.film_list.setMovement(QListWidget.Static)
        self.film_list.setIconSize(QSize(160, 120))
        self.film_list.setGridSize(QSize(190, 160))
        self.film_list.setSpacing(4)
        self.film_list.setFixedHeight(172)
        self.film_list.currentRowChanged.connect(self.on_film_row_changed)
        self.film_list.itemChanged.connect(self.on_film_item_changed)
        fl.addWidget(self.film_list)
        self.film_dock.setWidget(film)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.film_dock)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        self.status_label = QLabel('就绪')
        self.statusBar().addWidget(self.status_label, 1)
        self.statusBar().addPermanentWidget(self.progress)

        # signals
        self.crop_canvas.dragged.connect(self.on_drag)
        self.crop_canvas.wheeled.connect(self.on_wheel)
        self.crop_canvas.reset_requested.connect(self.reset_view)
        self.crop_canvas.interaction_started.connect(self.on_interaction_started)
        self.crop_canvas.interaction_finished.connect(self.on_interaction_finished)

    def _slider_spin(self, lo, hi, val, step, suffix):
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        slider = QSlider(Qt.Horizontal)
        slider.setRange(int(lo / step), int(hi / step))
        slider.setValue(int(val / step))
        spin = QDoubleSpinBox()
        spin.setRange(lo, hi)
        spin.setDecimals(2 if step < 0.5 else 1)
        spin.setSingleStep(step)
        spin.setValue(val)
        spin.setSuffix(suffix)
        slider.valueChanged.connect(lambda v: spin.setValue(v * step))
        spin.valueChanged.connect(lambda v: slider.setValue(int(round(v / step))))
        spin.valueChanged.connect(self.schedule_render)
        lay.addWidget(slider, 1)
        lay.addWidget(spin)
        return w, spin

    def _set_sliders_enabled(self, enabled: bool):
        for name in ['fov', 'yaw', 'pitch', 'roll', 'feather', 'ev']:
            getattr(self, name)[0].setEnabled(enabled)

    # ------------------------------------------------------------------ open
    def open_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, '选择一张或多张 Avata360 DNG（自动配对 UP/DOWN）',
                                                os.path.expanduser('~'), 'DNG 文件 (*.dng *.DNG)')
        if paths:
            self.import_paths(paths)

    def open_folder(self):
        folder = QFileDialog.getExistingDirectory(self, '选择包含 Avata360 DNG 的文件夹', os.path.expanduser('~'))
        if folder:
            self.import_paths([folder])

    def open_path(self, path: str):
        self.import_paths([path])

    def import_paths(self, paths):
        if self.load_worker and self.load_worker.isRunning():
            QMessageBox.information(self, '请稍候', '正在加载上一组照片。')
            return
        self.status_label.setText('扫描 DNG 配对…')
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            new_items = scan_pairs(paths)
        finally:
            QApplication.restoreOverrideCursor()
        if not new_items:
            QMessageBox.warning(self, '没有找到照片', '没有找到可配对的 DNG（文件名需包含 UP / DOWN）。')
            return
        existing = {it.source_key for it in self.items}
        added = [it for it in new_items if it.source_key not in existing]
        self.items.extend(added)
        self.refresh_filmstrip()
        self.status_label.setText('已导入 %d 组照片（胶片栏共 %d 项）' % (len(added), len(self.items)))
        if self.current_index < 0 and self.items:
            self.film_list.setCurrentRow(0)
        elif added:
            self.film_list.setCurrentRow(len(self.items) - 1)

    def refresh_filmstrip(self):
        self.film_list.blockSignals(True)
        self.film_list.clear()
        for idx, item in enumerate(self.items):
            li = QListWidgetItem()
            li.setText(item.name)
            li.setData(Qt.UserRole, idx)
            li.setFlags(li.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable | Qt.ItemIsEnabled)
            li.setCheckState(Qt.Checked if item.checked else Qt.Unchecked)
            li.setToolTip('%s\n%s' % (item.name, item.down_path))
            pix = QPixmap()
            if item.thumb_jpeg:
                pix.loadFromData(item.thumb_jpeg)
            if pix.isNull():
                pix = QPixmap(160, 120)
                pix.fill(QColor('#333333'))
            li.setIcon(QIcon(pix.scaled(160, 120, Qt.KeepAspectRatio, Qt.SmoothTransformation)))
            self.film_list.addItem(li)
        self.film_list.blockSignals(False)
        checked = sum(1 for x in self.items if x.checked)
        self.film_info.setText('共 %d 项，勾选 %d 项' % (len(self.items), checked))
        self.a_batch.setEnabled(bool(self.items))
        if self.items and self.current_index >= 0 and self.current_index < len(self.items):
            self.film_list.setCurrentRow(self.current_index)

    def on_film_row_changed(self, row):
        if row < 0 or row >= len(self.items):
            return
        if row == self.current_index and self.current_item is not None:
            return
        self.save_current_params()
        self.current_index = row
        item = self.items[row]
        self.current_item = item
        self.a_duplicate.setEnabled(True)
        if item.project is not None:
            self.project = item.project
            self.apply_project(item.project, item)
        else:
            self.start_load_item(item)

    def start_load_item(self, item: PhotoItem):
        if self.load_worker and self.load_worker.isRunning():
            return
        self.project = None
        self.crop_canvas.clear()
        self.pano_canvas.clear()
        self.meta_tree.clear()
        self._loading_key = item.key
        self.film_list.setEnabled(False)
        for a in (self.a_export, self.a_pano_export, self.a_jpg, self.a_cal):
            a.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.status_label.setText('正在打开：%s' % item.name)
        self.load_worker = LoadWorker(item.down_path)
        self.load_worker.progress.connect(self.on_progress)
        self.load_worker.done.connect(self.on_loaded)
        self.load_worker.error.connect(self.on_error)
        self.load_worker.start()

    def on_film_item_changed(self, li: QListWidgetItem):
        idx = li.data(Qt.UserRole)
        if idx is None or idx < 0 or idx >= len(self.items):
            return
        self.items[idx].checked = (li.checkState() == Qt.Checked)
        checked = sum(1 for x in self.items if x.checked)
        self.film_info.setText('共 %d 项，勾选 %d 项' % (len(self.items), checked))

    def select_all_items(self):
        for li in range(self.film_list.count()):
            self.film_list.item(li).setCheckState(Qt.Checked)

    def select_no_items(self):
        for li in range(self.film_list.count()):
            self.film_list.item(li).setCheckState(Qt.Unchecked)

    def duplicate_current_crop(self):
        if self.current_item is None:
            return
        self.save_current_params()
        base = self.current_item
        # next variant number for this source photo
        n = 1
        base_name = base.name.split('_crop')[0]
        for it in self.items:
            if it.source_key == base.source_key:
                n += 1
        import copy
        item = PhotoItem(down_path=base.down_path, up_path=base.up_path,
                         name='%s_crop%d' % (base_name, n),
                         thumb_jpeg=base.thumb_jpeg,
                         params=copy.deepcopy(base.params),
                         project=base.project,
                         checked=True)
        self.items.append(item)
        self.refresh_filmstrip()
        self.film_list.setCurrentRow(len(self.items) - 1)
        self.status_label.setText('已复制当前裁切为：%s' % item.name)

    def on_progress(self, msg: str, frac: float):
        self.status_label.setText(msg)
        self.progress.setValue(int(frac * 100))

    def on_loaded(self, project: AvataProject):
        item = self.current_item
        if item is None or self._loading_key != item.key:
            return
        item.project = project
        self.apply_project(project, item)

    def apply_project(self, project: AvataProject, item: PhotoItem):
        self.project = project
        self.film_list.setEnabled(True)
        self.progress.setVisible(False)
        self.a_export.setEnabled(True)
        self.a_pano_export.setEnabled(True)
        self.a_jpg.setEnabled(True)
        self.a_cal.setEnabled(True)
        self.a_duplicate.setEnabled(True)
        self.build_metadata(project)
        # level correction belongs to this photo's saved composition
        p = item.params
        if project.calibration:
            project.calibration.level_pitch_deg = float(p.get('level_pitch', 0.0))
            project.calibration.level_roll_deg = float(p.get('level_roll', 0.0))
        project.panorama = None
        pano = project.get_panorama(2048)
        self.auto_ev = auto_exposure(pano)
        self.apply_item_params(item, self.auto_ev)
        self.pano_canvas.set_image(apply_exposure(pano, self.ev[1].value()))
        self.tabs.setTabText(1, '全景预览')
        self.cal_info.setText(self.cal_text(project.calibration))
        if project.calibration_warning:
            self.status_label.setText(project.calibration_warning)
        else:
            self.status_label.setText('已加载：%s' % item.name)
        self.schedule_render()

    def apply_item_params(self, item: PhotoItem, auto_ev: float):
        p = item.params
        self._applying_params = True
        try:
            spins = [self.fov[1], self.yaw[1], self.pitch[1], self.roll[1], self.feather[1],
                     self.ev[1], self.level_pitch[1], self.level_roll[1],
                     self.custom_w, self.custom_h]
            for w in spins:
                w.blockSignals(True)
            self.aspect_combo.blockSignals(True)
            idx = int(p.get('aspect_index', 0))
            self.aspect_combo.setCurrentIndex(max(0, min(idx, self.aspect_combo.count() - 1)))
            self.custom_w.setValue(int(p.get('custom_w', 16)))
            self.custom_h.setValue(int(p.get('custom_h', 9)))
            self.custom_row.setVisible(self.ASPECTS[self.aspect_combo.currentIndex()][1] == 0)
            self.fov[1].setValue(float(p.get('hfov', 90)))
            self.yaw[1].setValue(float(p.get('yaw', 110)))
            self.pitch[1].setValue(float(p.get('pitch', -15)))
            self.roll[1].setValue(float(p.get('roll', 0)))
            self.feather[1].setValue(float(p.get('feather', 3)))
            self.level_pitch[1].setValue(float(p.get('level_pitch', 0)))
            self.level_roll[1].setValue(float(p.get('level_roll', 0)))
            ev = p.get('ev')
            self.ev[1].setValue(float(ev) if ev is not None else float(auto_ev))
        finally:
            for w in [self.fov[1], self.yaw[1], self.pitch[1], self.roll[1], self.feather[1],
                      self.ev[1], self.level_pitch[1], self.level_roll[1],
                      self.custom_w, self.custom_h]:
                w.blockSignals(False)
            self.aspect_combo.blockSignals(False)
            self._applying_params = False

    def save_current_params(self):
        if self.current_item is None:
            return
        p = self.current_item.params
        p.update(
            hfov=self.fov[1].value(), yaw=self.yaw[1].value(),
            pitch=self.pitch[1].value(), roll=self.roll[1].value(),
            feather=self.feather[1].value(), ev=self.ev[1].value(),
            level_pitch=self.level_pitch[1].value(), level_roll=self.level_roll[1].value(),
            aspect_index=self.aspect_combo.currentIndex(),
            custom_w=self.custom_w.value(), custom_h=self.custom_h.value(),
        )

    def on_error(self, msg: str):
        self.film_list.setEnabled(True)
        self.progress.setVisible(False)
        self.status_label.setText('出错')
        QMessageBox.critical(self, '错误', msg)

    def build_metadata(self, project: AvataProject):
        self.meta_tree.clear()
        d_rows = project.down.summary_rows()
        u_rows = project.up.summary_rows()
        u_map = {(s, k): v for s, k, v in u_rows}
        d_map = {(s, k): v for s, k, v in d_rows}
        sections = []
        for s, k, v in d_rows + u_rows:
            if s not in sections:
                sections.append(s)
        for sec in sections:
            top = QTreeWidgetItem([sec, '', ''])
            f = top.font(0); f.setBold(True); top.setFont(0, f)
            self.meta_tree.addTopLevelItem(top)
            keys = []
            for s, k, v in d_rows + u_rows:
                if s == sec and k not in keys:
                    keys.append(k)
            for k in keys:
                dv = d_map.get((sec, k), '')
                uv = u_map.get((sec, k), '')
                child = QTreeWidgetItem([k, dv, uv])
                child.setToolTip(1, dv)
                child.setToolTip(2, uv)
                top.addChild(child)
            top.setExpanded(True)

    def cal_text(self, cal) -> str:
        if cal is None:
            return '标定：未加载'
        return ('标定：%s\n残差 p50 %.2f px / p90 %.2f px · 匹配 %d 点\n'
                'DOWN f=%.1f cx=%.1f cy=%.1f\nUP f=%.1f cx=%.1f cy=%.1f' % (
                    cal.source, cal.residual_px_p50, cal.residual_px_p90, cal.match_count,
                    cal.down.f, cal.down.cx, cal.down.cy, cal.up.f, cal.up.cx, cal.up.cy))

    # ------------------------------------------------------------------ controls
    def on_aspect_changed(self, idx):
        if self._applying_params:
            return
        self.custom_row.setVisible(self.ASPECTS[idx][1] == 0)
        self.schedule_render()

    def canvas_size(self):
        """Preview render size derived from current canvas and aspect."""
        aw, ah = self.ASPECTS[self.aspect_combo.currentIndex()][1:3]
        if aw == 0:
            aw, ah = self.custom_w.value(), self.custom_h.value()
        if aw <= 0 or ah <= 0:
            aw, ah = 16, 9
        max_w = max(640, min(2000, self.crop_canvas.width() - 8))
        max_h = max(360, min(1400, self.crop_canvas.height() - 8))
        scale = min(max_w / float(aw), max_h / float(ah))
        return max(16, int(aw * scale)), max(16, int(ah * scale)), aw, ah

    def current_params(self):
        w, h, aw, ah = self.canvas_size()
        return dict(width=w, height=h,
                    hfov=self.fov[1].value(), yaw=self.yaw[1].value(),
                    pitch=self.pitch[1].value(), roll=self.roll[1].value(),
                    feather=self.feather[1].value(),
                    bright=2.0 ** self.ev[1].value(),
                    fast=self._interacting)

    def schedule_render(self):
        if self._applying_params:
            return
        self.save_current_params()
        if self.project is not None:
            self._render_timer.start(120)

    def request_render(self):
        if self.project is None:
            return
        if self.render_worker and self.render_worker.isRunning():
            self.render_pending = True
            return
        params = self.current_params()
        self.render_worker = RenderWorker(self.project, params)
        self.render_worker.done.connect(self.on_render_done)
        self.render_worker.error.connect(self.on_error)
        self.render_worker.start()
        w, h, aw, ah = self.canvas_size()
        self.crop_info.setText('裁切：%.1f° FOV · yaw %.1f° · pitch %.1f° · roll %.1f° · 输出比例 %s' % (
            params['hfov'], params['yaw'], params['pitch'], params['roll'], self.aspect_combo.currentText()))

    def on_render_done(self, img, cov):
        self.crop_canvas.set_image(img)
        if self.render_pending:
            self.render_pending = False
            QTimer.singleShot(30, self.request_render)

    def on_interaction_started(self):
        self._interacting = True
        if self.project is not None:
            self.project.load_display()

    def on_interaction_finished(self):
        self._interacting = False
        self.schedule_render()

    def on_drag(self, dx, dy, shift):
        if self.project is None:
            return
        w, h, aw, ah = self.canvas_size()
        if shift:
            roll = self.roll[1].value() + dx * 0.15
            self.roll[1].setValue((roll + 180) % 360 - 180)
        else:
            scale = self.fov[1].value() / max(200.0, w)
            self.yaw[1].setValue((self.yaw[1].value() - dx * scale * 1.6 + 180) % 360 - 180)
            self.pitch[1].setValue(np.clip(self.pitch[1].value() + dy * scale * 1.6, -90, 90))
        self.schedule_render()

    def on_wheel(self, delta):
        step = 2.0 if delta > 0 else -2.0
        self.fov[1].setValue(float(np.clip(self.fov[1].value() - step, 20, 150)))
        self.schedule_render()

    def reset_view(self):
        self.yaw[1].setValue(110)
        self.pitch[1].setValue(-15)
        self.roll[1].setValue(0)
        self.fov[1].setValue(90)
        self.schedule_render()

    def on_level_changed(self):
        if self.project and self.project.calibration:
            self.project.calibration.level_pitch_deg = self.level_pitch[1].value()
            self.project.calibration.level_roll_deg = self.level_roll[1].value()
            self.project.panorama = None
            if self.tabs.currentIndex() == 1:
                self.refresh_panorama()
        self.schedule_render()

    def on_tab_changed(self, index):
        if index == 1 and self.project is not None:
            self.refresh_panorama()

    def on_pano_click(self, nx, ny):
        # convert normalized equirect coordinates to yaw / pitch
        yaw = (nx - 0.5) * 360.0
        pitch = (0.5 - ny) * 180.0
        self.yaw[1].setValue(((yaw + 180) % 360) - 180)
        self.pitch[1].setValue(max(-89.0, min(89.0, pitch)))
        self.tabs.setCurrentIndex(0)
        self.schedule_render()
        self.status_label.setText('已从全景定位：yaw %.1f° / pitch %.1f°' % (yaw, pitch))

    def refresh_panorama(self):
        if self.project is None:
            return
        self.status_label.setText('更新全景预览…')
        pano = self.project.get_panorama(2048)
        self.pano_canvas.set_image(apply_exposure(pano, self.ev[1].value()))
        self.status_label.setText('全景预览已更新')

    def zero_level(self):
        if self.project and self.project.calibration:
            self.level_pitch[1].setValue(0)
            self.level_roll[1].setValue(0)
            self.project.calibration.level_pitch_deg = 0
            self.project.calibration.level_roll_deg = 0
            self.project.panorama = None
            if self.tabs.currentIndex() == 1:
                self.refresh_panorama()
            self.schedule_render()

    # ------------------------------------------------------------------ actions
    def auto_calibrate(self):
        if not self.project:
            return
        if self.cal_worker and self.cal_worker.isRunning():
            return
        self.a_cal.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.cal_worker = CalibrateWorker(self.project)
        self.cal_worker.progress.connect(self.on_progress)
        self.cal_worker.done.connect(self.on_cal_done)
        self.cal_worker.error.connect(self.on_error)
        self.cal_worker.start()

    def on_cal_done(self, cal):
        self.a_cal.setEnabled(True)
        self.progress.setVisible(False)
        self.cal_info.setText(self.cal_text(cal))
        self.pano_canvas.set_image(apply_exposure(self.project.get_panorama(2048), self.ev[1].value()))
        self.status_label.setText('自动标定完成：残差 %.2f px（p50）' % cal.residual_px_p50)
        self.schedule_render()

    def export_dng(self):
        if not self.project:
            return
        self.save_current_params()
        py, ph, aw, ah = self.canvas_size()
        # recommended width keeps roughly the lens-native angular sampling
        # (≈42 px/degree at the optical centre); user can still override it.
        rec_w = int(np.clip(round(self.fov[1].value() * 42.0), 1024, 15360))
        base_params = dict(width=rec_w, height=int(round(rec_w * ah / aw)), hfov=self.fov[1].value(),
                           yaw=self.yaw[1].value(), pitch=self.pitch[1].value(),
                           roll=self.roll[1].value(), feather=self.feather[1].value())
        dlg = ExportDialog(self, self.project, base_params)
        if dlg.exec() != QDialog.Accepted:
            return
        out_path, params = dlg.values()
        self.a_export.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.export_worker = ExportWorker(self.project, dict(
            out_path=out_path, width=params['width'], height=params['height'],
            hfov=params['hfov'], yaw=params['yaw'], pitch=params['pitch'], roll=params['roll'],
            feather=params['feather'], embed_preview=params['embed_preview'],
            bayer_compat=params.get('bayer_compat', False)))
        self.export_worker.progress.connect(self.on_progress)
        self.export_worker.done.connect(self.on_export_done)
        self.export_worker.error.connect(self.on_error)
        self.export_worker.start()

    def on_export_done(self, path):
        self.a_export.setEnabled(True)
        self.a_pano_export.setEnabled(True)
        self.progress.setVisible(False)
        self.status_label.setText('导出完成：%s' % path)
        QMessageBox.information(self, '导出完成', '已写出 RAW DNG：\n%s\n\n可直接在 Lightroom / Photoshop 中打开。' % path)

    def batch_export(self):
        if not self.items:
            return
        self.save_current_params()
        checked = [it for it in self.items if it.checked]
        if not checked:
            QMessageBox.information(self, '批量导出', '请先在胶片栏勾选要导出的项目。')
            return
        dlg = BatchExportDialog(self, checked)
        if dlg.exec() != QDialog.Accepted:
            return
        folder, pxdeg, embed_preview, bayer_compat = dlg.values()
        self.a_batch.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.batch_worker = BatchExportWorker(checked, folder, pxdeg, embed_preview, bayer_compat)
        self.batch_worker.progress.connect(self.on_progress)
        self.batch_worker.done.connect(self.on_batch_done)
        self.batch_worker.error.connect(self.on_error)
        self.batch_worker.start()

    def on_batch_done(self, outputs):
        self.a_batch.setEnabled(True)
        self.progress.setVisible(False)
        self.status_label.setText('批量导出完成：%d 个文件' % len(outputs))
        QMessageBox.information(self, '批量导出完成',
                                '已导出 %d 个裁切 DNG：\n%s' % (len(outputs), '\n'.join(outputs[:12])))

    def export_panorama_dng(self):
        if not self.project:
            return
        width, ok = QInputDialog.getInt(self, '导出全景 DNG', '全景宽度（2:1，建议 7680）',
                                       7680, 2048, 15360, 512)
        if not ok:
            return
        default = os.path.join(os.path.dirname(self.project.down.path),
                               self.project.name + '_pano_%d.dng' % width)
        path, _ = QFileDialog.getSaveFileName(self, '导出全景 DNG', default, 'DNG (*.dng)')
        if not path:
            return
        self.a_pano_export.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.pano_export_worker = PanoExportWorker(self.project, path, width)
        self.pano_export_worker.progress.connect(self.on_progress)
        self.pano_export_worker.done.connect(self.on_export_done)
        self.pano_export_worker.error.connect(self.on_error)
        self.pano_export_worker.start()

    def export_jpg(self):
        if not self.project:
            return
        self.save_current_params()
        w, h, aw, ah = self.canvas_size()
        params = self.current_params()
        img, _ = self.project.render_preview_crop(params['width'], params['height'],
                                                  params['hfov'], params['yaw'], params['pitch'],
                                                  params['roll'], feather=params['feather'])
        img = apply_exposure(img, self.ev[1].value())
        path, _ = QFileDialog.getSaveFileName(self, '导出 JPG', os.path.join(os.path.dirname(self.project.down.path),
                                                                             self.project.name + '_preview.jpg'), 'JPEG (*.jpg)')
        if path:
            imwrite_unicode(path, cv2.cvtColor(img, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 95])
            self.status_label.setText('已导出 JPG：%s' % path)

    def show_about(self):
        QMessageBox.about(self, '关于 Avata360 Studio',
                          '<b>Avata360 Studio %s</b><br><br>'
                          '大疆 Avata 360 双镜头 DNG：自动对齐、全景拼接、去马赛克预览与 16-bit LinearRaw DNG 导出。<br><br>'
                          '导出不是 JPEG 回写：像素来自原始 16-bit Bayer 数据的去马赛克和几何重采样，'
                          '写入合法 LinearRaw DNG，可在 Lightroom / Photoshop 中作为 RAW 调整。' % __version__)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName('Avata360 Studio')
    win = MainWindow()
    win.showMaximized()
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        QTimer.singleShot(200, lambda: win.open_path(sys.argv[1]))
    sys.exit(app.exec())


if __name__ == '__main__':
    main()














