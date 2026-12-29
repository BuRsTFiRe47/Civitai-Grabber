"""Main window: group list on the left, link table on the right (JDownloader-style)."""
from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QByteArray, QEvent, QMimeData, QModelIndex, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDockWidget,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QSplitter,
    QStackedWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from civitai_grabber.ui.theme import Combo as QComboBox
from civitai_grabber import APP_NAME
from civitai_grabber.core import power
from civitai_grabber.core.engine import Engine
from civitai_grabber.core.links import extract_links
from civitai_grabber.core.models import DOWNLOADING, ERROR, PAUSED, READY, RESOLVING
import logging
from civitai_grabber.i18n import set_language, t
from civitai_grabber.core.logsetup import BufferHandler
from civitai_grabber.ui import theme
from civitai_grabber.ui.log_panel import LogPanel
from civitai_grabber.ui.dialogs import (
    AssignGroupDialog,
    GroupDialog,
    PasteLinksDialog,
    PowerCountdownDialog,
    SettingsDialog,
    pick_folder,
)
from civitai_grabber.ui.table_model import (
    COL_PROGRESS,
    COLS,
    MIME,
    FilterProxy,
    IdRole,
    QueueView,
    ItemModel,
    ProgressDelegate,
    format_size,
)

log = logging.getLogger("civgrab.ui")
ALL = "__all__"
NONE = "__none__"


class GroupList(QListWidget):
    """Group list that accepts rows dragged from the link table."""

    itemsDropped = Signal(list, str)           # ids, group token
    groupMoved = Signal(str, object, bool)     # group id, target group id (None = end), insert after target

    GROUP_MIME = "application/x-civitai-grabber-group"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setDropIndicatorShown(True)

    def mimeTypes(self):
        return [self.GROUP_MIME, MIME]

    def mimeData(self, items):
        md = QMimeData()
        real = [i.data(Qt.UserRole) for i in items if i.data(Qt.UserRole) not in (ALL, NONE)]
        md.setData(self.GROUP_MIME, "\n".join(real).encode())
        return md

    def drop_slot(self, pos) -> tuple[Optional[str], bool]:
        """(target group id, after?) for a group dragged to viewport position `pos`; the two fixed rows count as 'top'."""
        it = self.itemAt(pos)
        if it is None:
            return None, False
        token = it.data(Qt.UserRole)
        if token in (ALL, NONE):
            first = next((self.item(r).data(Qt.UserRole) for r in range(self.count())
                          if self.item(r).data(Qt.UserRole) not in (ALL, NONE)), None)
            return first, False
        return token, pos.y() >= self.visualItemRect(it).center().y()

    def _target(self, event) -> Optional[QListWidgetItem]:
        it = self.itemAt(event.position().toPoint())
        return it if it is not None and it.data(Qt.UserRole) != ALL else None

    def dragEnterEvent(self, e):
        if e.mimeData().hasFormat(MIME) or e.mimeData().hasFormat(self.GROUP_MIME):
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        if e.mimeData().hasFormat(self.GROUP_MIME):
            e.acceptProposedAction()
            super().dragMoveEvent(e)
            e.acceptProposedAction()
        elif e.mimeData().hasFormat(MIME) and self._target(e) is not None:
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        if e.mimeData().hasFormat(self.GROUP_MIME):
            gid = bytes(e.mimeData().data(self.GROUP_MIME)).decode().split("\n")[0]
            target, after = self.drop_slot(e.position().toPoint())
            e.acceptProposedAction()
            if gid:
                self.groupMoved.emit(gid, target, after)
            return
        it = self._target(e)
        if it is None or not e.mimeData().hasFormat(MIME):
            e.ignore()
            return
        ids = bytes(e.mimeData().data(MIME)).decode().split("\n")
        self.itemsDropped.emit([i for i in ids if i], it.data(Qt.UserRole))
        e.acceptProposedAction()


class MainWindow(QMainWindow):
    def __init__(self, engine: Engine, log_buffer: Optional[BufferHandler] = None):
        super().__init__()
        self.engine = engine
        self._log_buffer = log_buffer
        self.setWindowIcon(theme.app_icon())
        self._quitting = False
        self._tray_told = False
        self.resize(1440, 780)
        self.setAcceptDrops(True)

        self.model = ItemModel(engine, self)
        self.proxy = FilterProxy(self)
        self.proxy.setSourceModel(self.model)

        self._build_actions()
        self._build_ui()
        self._apply_texts()
        self._setup_tray()

        engine.groupsChanged.connect(self._refresh_groups_soon)
        engine.message.connect(self._on_message)
        engine.powerModeChanged.connect(self._sync_power_combo)
        engine.allFinished.connect(self._on_all_finished)
        engine.itemChanged.connect(lambda _id: self._update_selection_actions())
        self.model.rowsInserted.connect(self._update_empty)
        self.model.rowsRemoved.connect(self._update_empty)

        self._groups_timer = QTimer(self, singleShot=True, interval=0)
        self._groups_timer.timeout.connect(self._refresh_groups)
        self._status_timer = QTimer(self, interval=1000)
        self._status_timer.timeout.connect(self._update_status)
        self._status_timer.start()

        self._refresh_groups()
        self._update_empty()
        self._update_status()

        self._clip = QGuiApplication.clipboard()
        self._clip.dataChanged.connect(self._on_clipboard)

        geo = engine.settings.geometry
        if geo:
            self.restoreGeometry(QByteArray.fromBase64(geo.encode()))

    # ------------------------------------------------------------------ build
    def _build_actions(self):
        mk = lambda: QAction(self)  # noqa: E731
        self.a_add, self.a_monitor = mk(), mk()
        self.a_monitor.setCheckable(True)
        self.a_monitor.setChecked(self.engine.settings.monitor_clipboard)
        self.a_monitor.toggled.connect(self._toggle_monitor)
        self.a_add.triggered.connect(self._add_dialog)
        self.a_start_sel, self.a_start_view, self.a_pause = mk(), mk(), mk()
        self.a_start_sel.triggered.connect(lambda: self._start(self._selected_ids()))
        self.a_start_view.triggered.connect(lambda: self._start(self._view_ids()))
        self.a_pause.triggered.connect(self._pause)
        self.a_up, self.a_down, self.a_top, self.a_bottom = mk(), mk(), mk(), mk()
        for a, how, key in ((self.a_up, "up", "Alt+Up"), (self.a_down, "down", "Alt+Down"),
                            (self.a_top, "top", "Ctrl+Alt+Up"), (self.a_bottom, "bottom", "Ctrl+Alt+Down")):
            a.setShortcut(QKeySequence(key))
            a.triggered.connect(lambda _=False, h=how: self._move(h))
            self.addAction(a)
        self.a_group, self.a_autogroup = mk(), mk()
        self.a_group.setShortcut(QKeySequence("Ctrl+G"))
        self.a_group.triggered.connect(self._group_selected)
        self.a_autogroup.triggered.connect(self._autogroup)
        self.a_remove, self.a_clear, self.a_settings = mk(), mk(), mk()
        self.a_log = mk()
        self.a_log.setCheckable(True)
        self.a_log.toggled.connect(lambda on: self.log_dock.setVisible(on))
        self.a_remove.setShortcut(QKeySequence.Delete)
        self.a_remove.triggered.connect(self._remove_selected)
        self.a_clear.triggered.connect(self.engine.clear_finished)
        self.a_settings.triggered.connect(self._open_settings)
        self.a_paste = mk()
        self.a_paste.setShortcut(QKeySequence.Paste)
        self.a_paste.triggered.connect(lambda: self._grab_text(self._clip.text(), notify=True))
        self.addAction(self.a_paste)
        self.addAction(self.a_remove)
        self.addAction(self.a_group)

    def _build_ui(self):
        tb = QToolBar()
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.addToolBar(tb)
        self.toolbar = tb
        for a in (self.a_add, self.a_monitor):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.a_start_sel, self.a_start_view, self.a_pause):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.a_up, self.a_down):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.a_group, self.a_autogroup):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.a_remove, self.a_clear):
            tb.addAction(a)
        tb.addSeparator()
        tb.addAction(self.a_log)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        spacer.setStyleSheet("background: transparent;")
        tb.addWidget(spacer)
        tb.addAction(self.a_settings)

        # left: groups
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(10, 10, 0, 10)
        self.lbl_groups = QLabel()
        self.lbl_groups.setProperty("muted", True)
        self.group_list = GroupList()
        self.group_list.currentItemChanged.connect(self._group_selected_in_list)
        self.group_list.itemsDropped.connect(self._on_drop)
        self.group_list.groupMoved.connect(lambda gid, tgt, after: self.engine.move_group(gid, tgt, after))
        self.group_list.itemDoubleClicked.connect(lambda *_: self._edit_group())
        self.group_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.group_list.customContextMenuRequested.connect(self._group_menu)
        gb = QHBoxLayout()
        self.b_new = QPushButton()
        self.b_edit = QPushButton()
        self.b_del = QPushButton()
        self.b_gup = QPushButton("▲")
        self.b_gdown = QPushButton("▼")
        self.b_gsort = QPushButton("A→Z")
        for b in (self.b_new, self.b_edit, self.b_del):
            b.setAutoDefault(False)
            gb.addWidget(b)
        gb2 = QHBoxLayout()
        for b in (self.b_gup, self.b_gdown, self.b_gsort):
            b.setAutoDefault(False)
            gb2.addWidget(b)
        self.b_gup.clicked.connect(lambda: self._shift_group("up"))
        self.b_gdown.clicked.connect(lambda: self._shift_group("down"))
        self.b_gsort.clicked.connect(self.engine.sort_groups)
        self.b_new.clicked.connect(self._new_group)
        self.b_edit.clicked.connect(self._edit_group)
        self.b_del.clicked.connect(self._delete_group)
        ll.addWidget(self.lbl_groups)
        ll.addWidget(self.group_list, 1)
        ll.addLayout(gb)
        ll.addLayout(gb2)
        left.setMinimumWidth(220)
        left.setMaximumWidth(380)

        # right: table (or empty hint)
        self.view = QueueView()
        self.view.setModel(self.proxy)
        self.view.setSortingEnabled(True)
        self.view.sortByColumn(-1, Qt.AscendingOrder)  # keep insertion order until a header is clicked
        self.view.setAlternatingRowColors(True)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.view.rowsReordered.connect(self._on_reorder_drop)
        self.view.setShowGrid(False)
        self.view.setWordWrap(False)
        self.view.setTextElideMode(Qt.ElideRight)
        self.view.verticalHeader().setVisible(False)
        self.view.verticalHeader().setDefaultSectionSize(34)
        self.view.setItemDelegateForColumn(COL_PROGRESS, ProgressDelegate(self.view))
        h = self.view.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.Interactive)
        h.setStretchLastSection(False)
        h.setMinimumSectionSize(60)
        h.setSectionResizeMode(COLS.index("name"), QHeaderView.Stretch)
        for name, w in (("pos", 48), ("version", 75), ("creator", 115), ("type", 90), ("base", 105), ("size", 90), ("group", 115),
                        ("status", 165), ("progress", 110), ("speed", 85)):
            self.view.setColumnWidth(COLS.index(name), w)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._table_menu)
        self.view.doubleClicked.connect(self._open_item)
        self.view.selectionModel().selectionChanged.connect(lambda *_: self._update_selection_actions())

        self.empty = QLabel()
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setProperty("muted", True)
        self.empty.setWordWrap(True)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.view)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 10, 10, 10)
        rl.addWidget(self.stack)

        split = QSplitter()
        split.addWidget(left)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        split.setSizes([240, 1200])
        split.setChildrenCollapsible(False)
        self.setCentralWidget(split)

        sb = self.statusBar()
        self.lbl_key = QLabel()
        self.lbl_counts = QLabel()
        self.lbl_speed = QLabel()
        self.lbl_power = QLabel()
        self.power_combo = QComboBox()
        self.power_combo.currentIndexChanged.connect(self._power_changed)
        self.lbl_speed_limit = QLabel()
        self.speed_combo = QComboBox()
        self.speed_combo.currentIndexChanged.connect(self._speed_changed)
        sb.addPermanentWidget(self.lbl_speed_limit)
        sb.addPermanentWidget(self.speed_combo)
        sb.addPermanentWidget(self.lbl_power)
        sb.addPermanentWidget(self.power_combo)
        sb.addPermanentWidget(self.lbl_key)
        sb.addPermanentWidget(self.lbl_counts)
        sb.addPermanentWidget(self.lbl_speed)

        # log dock (hidden until the Log button is pressed)
        self.log_panel = LogPanel(self._log_buffer, self.engine.storage.base / "logs")
        self.log_dock = QDockWidget(self)
        self.log_dock.setWidget(self.log_panel)
        self.log_dock.setFeatures(QDockWidget.DockWidgetClosable)
        self.log_dock.setAllowedAreas(Qt.BottomDockWidgetArea)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.log_dock)
        self.log_dock.resize(self.log_dock.width(), 240)
        self.log_dock.hide()
        self.log_dock.visibilityChanged.connect(self._sync_log_action)

    def _apply_texts(self):
        self.setWindowTitle(APP_NAME)
        self.a_add.setText(t("act.add"))
        self.a_add.setToolTip(t("tip.add"))
        self.a_monitor.setText(t("act.monitor"))
        self.a_monitor.setToolTip(t("tip.monitor"))
        self.a_start_sel.setText(t("act.start_sel"))
        self.a_start_sel.setToolTip(t("tip.start_sel"))
        self.a_start_view.setText(t("act.start_view"))
        self.a_start_view.setToolTip(t("tip.start_view"))
        self.a_pause.setText(t("act.pause"))
        self.a_group.setText(t("act.group"))
        self.a_group.setToolTip(t("tip.group"))
        self.a_autogroup.setText(t("act.autogroup"))
        self.a_autogroup.setToolTip(t("tip.autogroup"))
        self.a_remove.setText(t("act.remove"))
        self.a_clear.setText(t("act.clear"))
        self.a_settings.setText(t("act.settings"))
        self.a_up.setText(t("act.up"))
        self.a_up.setToolTip(t("tip.up"))
        self.a_down.setText(t("act.down"))
        self.a_down.setToolTip(t("tip.down"))
        self.a_top.setText(t("menu.top"))
        self.a_bottom.setText(t("menu.bottom"))
        self.lbl_speed_limit.setText(t("spd.label"))
        self.speed_combo.setToolTip(t("tip.speed"))
        self._fill_speed_combo()
        self.lbl_power.setText(t("pow.label"))
        self.power_combo.setToolTip(t("tip.power"))
        cur = self.engine.power_mode
        self.power_combo.blockSignals(True)
        self.power_combo.clear()
        for m in power.MODES:
            self.power_combo.addItem(t(f"pow.{m}"), m)
        self.power_combo.setCurrentIndex(power.MODES.index(cur))
        self.power_combo.blockSignals(False)
        self.a_log.setText(t("act.log"))
        self.a_log.setToolTip(t("tip.log"))
        self.log_dock.setWindowTitle(t("logui.title"))
        self.log_panel.retranslate()
        self.lbl_groups.setText(t("lbl.groups"))
        self.b_new.setText(t("btn.group_new"))
        self.b_gup.setToolTip(t("tip.group_up"))
        self.b_gdown.setToolTip(t("tip.group_down"))
        self.b_gsort.setToolTip(t("tip.group_sort"))
        self.b_edit.setText(t("btn.group_edit"))
        self.b_del.setText(t("btn.group_delete"))
        self.empty.setText(t("empty.hint"))
        self.model.retranslate()
        self._refresh_groups()
        self._update_status()
        self._update_selection_actions()

    # ------------------------------------------------------------------ selection helpers
    def _selected_ids(self) -> list[str]:
        rows = self.view.selectionModel().selectedRows()
        ids = [ix.data(IdRole) for ix in sorted(rows, key=lambda x: x.row())]
        return [i for i in ids if i]

    def _view_ids(self) -> list[str]:
        out = []
        for r in range(self.proxy.rowCount()):
            i = self.proxy.index(r, 0).data(IdRole)
            if i:
                out.append(i)
        return out

    def _update_selection_actions(self):
        n = len(self._selected_ids())
        for a in (self.a_start_sel, self.a_group, self.a_remove, self.a_up, self.a_down, self.a_top, self.a_bottom):
            a.setEnabled(n > 0)

    def _update_empty(self, *_):
        self.stack.setCurrentIndex(1 if self.model.rowCount() else 0)

    # ------------------------------------------------------------------ groups panel
    def _refresh_groups_soon(self):
        self._groups_timer.start()

    def _current_token(self) -> str:
        it = self.group_list.currentItem()
        return it.data(Qt.UserRole) if it else ALL

    def _refresh_groups(self):
        keep = self._current_token()
        counts: dict[str, int] = {}
        for it in self.engine.items.values():
            counts[it.group_id] = counts.get(it.group_id, 0) + 1
        self.group_list.blockSignals(True)
        self.group_list.clear()

        def add(text, token, tip=""):
            li = QListWidgetItem(text)
            li.setData(Qt.UserRole, token)
            if tip:
                li.setToolTip(tip)
            self.group_list.addItem(li)
            return li

        add(f"{t('grp.all')}   ({len(self.engine.items)})", ALL)
        add(f"{t('grp.none')}   ({counts.get('', 0)})", NONE)
        for g in self.engine.groups:
            add(f"{g.name}   ({counts.get(g.id, 0)})", g.id, g.folder or t("grp.no_folder"))
        target = 0
        for r in range(self.group_list.count()):
            if self.group_list.item(r).data(Qt.UserRole) == keep:
                target = r
        self.group_list.setCurrentRow(target)
        self.group_list.blockSignals(False)
        self._apply_filter()
        self._update_group_buttons()

    def _apply_filter(self):
        tok = self._current_token()
        self.proxy.set_group_filter(None if tok == ALL else ("" if tok == NONE else tok))

    def _group_selected_in_list(self, *_):
        self._apply_filter()
        self._update_group_buttons()

    def _update_group_buttons(self):
        real = self._current_token() not in (ALL, NONE)
        self.b_edit.setEnabled(real)
        ids = [g.id for g in self.engine.groups]
        cur = self._current_token()
        self.b_gup.setEnabled(real and cur in ids and ids.index(cur) > 0)
        self.b_gdown.setEnabled(real and cur in ids and ids.index(cur) < len(ids) - 1)
        self.b_gsort.setEnabled(len(ids) > 1)
        self.b_del.setEnabled(real)

    def _new_group(self):
        dlg = GroupDialog(self, base_folder=self.engine.suggest_base(), recents=self.engine.settings.recent_folders)
        if dlg.exec():
            name, folder = dlg.value()
            self.engine.add_group(name, folder)

    def _edit_group(self):
        gid = self._current_token()
        g = self.engine.group(gid)
        if not g:
            return
        dlg = GroupDialog(self, g, base_folder=self.engine.suggest_base(), recents=self.engine.settings.recent_folders)
        if dlg.exec():
            name, folder = dlg.value()
            self.engine.edit_group(gid, name, folder)

    def _delete_group(self):
        gid = self._current_token()
        g = self.engine.group(gid)
        if g and QMessageBox.question(self, APP_NAME, t("msg.confirm_group_delete", name=g.name)) == QMessageBox.Yes:
            self.engine.delete_group(gid)

    def _group_menu(self, pos):
        m = QMenu(self)
        m.addAction(t("btn.group_new"), self._new_group)
        if self._current_token() not in (ALL, NONE):
            m.addAction(t("btn.group_edit"), self._edit_group)
            m.addAction(t("menu.open_folder"), self._open_group_folder)
            m.addAction(t("act.start_view"), lambda: self._start(self._view_ids()))
            om = m.addMenu(t("menu.order"))
            for how, key in (("top", "menu.top"), ("up", "menu.up"), ("down", "menu.down"), ("bottom", "menu.bottom")):
                om.addAction(t(key), lambda h=how: self._shift_group(h))
            m.addAction(t("tip.group_sort"), self.engine.sort_groups)
            m.addSeparator()
            m.addAction(t("btn.group_delete"), self._delete_group)
        else:
            m.addAction(t("tip.group_sort"), self.engine.sort_groups)
        m.exec(self.group_list.mapToGlobal(pos))

    def _shift_group(self, how: str):
        cur = self._current_token()
        if cur not in (ALL, NONE):
            self.engine.shift_group(cur, how)

    def _open_group_folder(self):
        g = self.engine.group(self._current_token())
        if g and g.folder:
            self._open_path(Path(g.folder))

    def _on_drop(self, ids: list, token: str):
        self.engine.set_group(ids, "" if token == NONE else token)
        self.statusBar().showMessage(t("msg.moved", n=len(ids)), 4000)

    # ------------------------------------------------------------------ adding links
    def _toggle_monitor(self, on: bool):
        self.engine.set_settings(dataclasses.replace(self.engine.settings, monitor_clipboard=on))
        self.statusBar().showMessage(t("msg.monitor_on") if on else t("msg.monitor_off"), 3000)

    def _on_clipboard(self):
        if self.engine.settings.monitor_clipboard:
            QTimer.singleShot(60, lambda: self._grab_text(self._clip.text(), notify=True))

    def _grab_text(self, text: str, notify: bool = False) -> int:
        n = self.engine.add_links(extract_links(text))
        if n and notify:
            self.statusBar().showMessage(t("msg.added", n=n), 5000)
            if not self.isActiveWindow():
                QApplication.alert(self, 2500)
        return n

    def _add_dialog(self):
        pre = self._clip.text() if extract_links(self._clip.text()) else ""
        dlg = PasteLinksDialog(self, pre)
        if dlg.exec():
            n = self._grab_text(dlg.value())
            self.statusBar().showMessage(t("msg.added", n=n) if n else t("msg.nothing_added"), 5000)

    def dragEnterEvent(self, e):
        if e.mimeData().hasText() or e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        md = e.mimeData()
        text = md.text() or "\n".join(u.toString() for u in md.urls())
        if self._grab_text(text, notify=True):
            e.acceptProposedAction()

    # ------------------------------------------------------------------ start / pause / remove
    def _start(self, ids: list[str]):
        eng = self.engine
        ids = [i for i in ids if i in eng.items and eng.items[i].state in (READY, PAUSED, ERROR, RESOLVING)]
        if not ids:
            self.statusBar().showMessage(t("msg.nothing_to_start"), 4000)
            return
        missing = [i for i in ids if eng.folder_for(eng.items[i]) is None]
        if missing:
            folder = pick_folder(self, t("dlg.default_folder_title", n=len(missing)))
            if folder:
                eng.set_settings(dataclasses.replace(eng.settings, default_folder=folder))
            else:
                ids = [i for i in ids if i not in missing]
        eng.start(ids)
        if ids:
            self.statusBar().showMessage(t("msg.started", n=len(ids)), 4000)

    def _pause(self):
        ids = self._selected_ids() or self._view_ids()
        self.engine.pause(ids)

    def _remove_selected(self):
        ids = self._selected_ids()
        if not ids:
            return
        if len(ids) >= 5 and QMessageBox.question(self, APP_NAME, t("msg.confirm_remove", n=len(ids))) != QMessageBox.Yes:
            return
        self.engine.remove(ids)

    # ------------------------------------------------------------------ grouping actions
    def _group_selected(self):
        ids = self._selected_ids()
        if not ids:
            self.statusBar().showMessage(t("msg.select_first"), 4000)
            return
        dlg = AssignGroupDialog(self, self.engine.groups, len(ids), self.engine.suggest_base(), self.engine.settings.recent_folders)
        if not dlg.exec():
            return
        gid, name, folder = dlg.result_group()
        if gid is None:
            gid = self.engine.add_group(name, folder).id
        self.engine.set_group(ids, gid)
        self.statusBar().showMessage(t("msg.moved", n=len(ids)), 4000)

    def _autogroup(self):
        eng = self.engine
        ids = self._selected_ids() or [i for i, it in eng.items.items() if not it.group_id]
        if not ids:
            self.statusBar().showMessage(t("msg.nothing_to_group"), 4000)
            return
        base = eng.settings.base_folder
        if not base:
            base = pick_folder(self, t("dlg.base_folder_title"), eng.suggest_base(), *eng.settings.recent_folders)
            if not base:
                return
            eng.set_settings(dataclasses.replace(eng.settings, base_folder=base))
        eng.remember_location(base)
        unresolved = sum(1 for i in ids if not eng.items[i].creator)
        created, assigned = eng.auto_group_by_creator(ids, base)
        msg = t("msg.autogrouped", groups=created, n=assigned)
        if unresolved:
            msg += "  " + t("msg.unresolved_skipped", n=unresolved)
        self.statusBar().showMessage(msg, 7000)

    # ------------------------------------------------------------------ queue order
    def _on_reorder_drop(self, ids: list, target, after: bool):
        """Rows dropped inside the table: re-order. A sorted column would hide the result, so go back to queue order."""
        if self.view.horizontalHeader().sortIndicatorSection() >= 0:
            self.view.sortByColumn(-1, Qt.AscendingOrder)
        if self.engine.move_to(ids, target, after):
            sm = self.view.selectionModel()
            sm.clearSelection()
            for row in range(self.proxy.rowCount()):
                if self.proxy.index(row, 0).data(IdRole) in ids:
                    sm.select(self.proxy.index(row, 0), sm.SelectionFlag.Select | sm.SelectionFlag.Rows)

    def _move(self, how: str):
        ids = self._selected_ids()
        if not ids:
            return
        hdr = self.view.horizontalHeader()
        if hdr.sortIndicatorSection() >= 0:      # a column sort hides the real queue order
            self.view.sortByColumn(-1, Qt.AscendingOrder)
        if self.engine.move(ids, how, self._view_ids()):
            sm = self.view.selectionModel()
            sm.clearSelection()
            keep = set(ids)
            for r in range(self.proxy.rowCount()):
                ix = self.proxy.index(r, 0)
                if ix.data(IdRole) in keep:
                    sm.select(ix, sm.SelectionFlag.Select | sm.SelectionFlag.Rows)
            first = next((self.proxy.index(r, 0) for r in range(self.proxy.rowCount())
                          if self.proxy.index(r, 0).data(IdRole) in keep), None)
            if first is not None:
                self.view.scrollTo(first)

    # ------------------------------------------------------------------ speed limit
    SPEED_PRESETS_KBPS = (0, 512, 1024, 2048, 5120, 10240, 15360, 20480, 30720, 51200)

    def _fill_speed_combo(self):
        cur = int(self.engine.settings.speed_limit_kbps)
        presets = list(self.SPEED_PRESETS_KBPS)
        if cur not in presets:
            presets.append(cur)
            presets.sort()
        self.speed_combo.blockSignals(True)
        self.speed_combo.clear()
        for kb in presets:
            mb = f"{kb / 1024:g}"
            if kb == 0:
                label = t("spd.unlimited")
            elif kb in self.SPEED_PRESETS_KBPS:
                label = f"{mb} MB/s"
            else:
                label = t("spd.custom", v=mb)
            self.speed_combo.addItem(label, kb)
        self.speed_combo.addItem(t("spd.enter"), -1)   # opens a box to type any MB/s value
        self.speed_combo.setCurrentIndex(self.speed_combo.findData(cur))
        self.speed_combo.blockSignals(False)

    def _ask_speed(self):
        """Type a limit in MB/s (0 = unlimited). Returns KB/s or None when cancelled."""
        cur = self.engine.settings.speed_limit_kbps / 1024
        v, ok = QInputDialog.getDouble(self, t("spd.label"), t("spd.prompt"), cur, 0.0, 100000.0, 2)
        return int(round(v * 1024)) if ok else None

    def _speed_changed(self, idx: int):
        kb = self.speed_combo.itemData(idx)
        if kb == -1:
            kb = self._ask_speed()
            if kb is None:                       # cancelled: put the combo back
                self._fill_speed_combo()
                return
        if kb is None or kb == self.engine.settings.speed_limit_kbps:
            self._fill_speed_combo()
            return
        self.engine.set_settings(dataclasses.replace(self.engine.settings, speed_limit_kbps=int(kb)))
        self._fill_speed_combo()

    # ------------------------------------------------------------------ power
    def _power_changed(self, idx: int):
        mode = self.power_combo.itemData(idx) or power.NONE
        self.engine.set_power_mode(mode)
        if mode != power.NONE:
            self.statusBar().showMessage(t("log.power_armed", mode=t(f"pow.{mode}")), 6000)

    def _sync_power_combo(self, mode: str):
        self.power_combo.blockSignals(True)
        self.power_combo.setCurrentIndex(power.MODES.index(mode))
        self.power_combo.blockSignals(False)

    def _on_all_finished(self, mode: str):
        self.engine.save_now()
        dlg = PowerCountdownDialog(mode, 60, self)
        dlg.accepted.connect(lambda: self._run_power(mode))
        dlg.rejected.connect(lambda: log.info(t("log.power_cancel")))
        self._power_dialog = dlg
        dlg.open()
        QApplication.alert(self, 0)

    def _run_power(self, mode: str):
        self.engine.save_now()
        try:
            cmd = power.run(mode)
            log.info(t("log.power_run", cmd=" ".join(cmd)))
        except Exception as e:  # noqa: BLE001 - OSError, CalledProcessError, timeout
            err = getattr(e, "stderr", b"") or b""
            text = (err.decode("utf-8", "replace").strip() if isinstance(err, bytes) else str(err)) or str(e)
            log.error(t("log.power_fail", err=text))
            QMessageBox.warning(self, APP_NAME, t("pow.failed", err=text))

    # ------------------------------------------------------------------ log
    def _sync_log_action(self, visible: bool):
        self.a_log.blockSignals(True)
        self.a_log.setChecked(visible)
        self.a_log.blockSignals(False)

    def show_log_for(self, item_id: str):
        self.log_dock.show()
        self.log_panel.show_only(f"#{item_id[:6]}")

    # ------------------------------------------------------------------ context menu / open
    def _table_menu(self, pos):
        ids = self._selected_ids()
        if not ids:
            ix = self.view.indexAt(pos)
            if not ix.isValid():
                return
            self.view.selectRow(ix.row())
            ids = self._selected_ids()
        eng = self.engine
        m = QMenu(self)
        m.addAction(t("act.start_sel"), lambda: self._start(ids))
        m.addAction(t("act.pause"), lambda: eng.pause(ids))
        m.addSeparator()
        sub = m.addMenu(t("menu.move_to"))
        for g in eng.groups:
            sub.addAction(g.name, lambda gid=g.id: eng.set_group(ids, gid))
        if eng.groups:
            sub.addSeparator()
        sub.addAction(t("grp.none"), lambda: eng.set_group(ids, ""))
        sub.addAction(t("dlg.new_group_item"), self._group_selected)
        m.addAction(t("act.autogroup"), self._autogroup)
        om = m.addMenu(t("menu.order"))
        om.addAction(t("menu.top"), lambda: self._move("top"))
        om.addAction(t("menu.up"), lambda: self._move("up"))
        om.addAction(t("menu.down"), lambda: self._move("down"))
        om.addAction(t("menu.bottom"), lambda: self._move("bottom"))
        m.addSeparator()
        first = eng.items.get(ids[0])
        if first:
            m.addAction(t("menu.open_page"), lambda: QDesktopServices.openUrl(QUrl(eng.page_url(first))))
            m.addAction(t("menu.copy_link"), lambda: QGuiApplication.clipboard().setText("\n".join(
                eng.items[i].url for i in ids if i in eng.items)))
            m.addAction(t("menu.open_folder"), lambda: self._open_item_folder(first))
            m.addAction(t("menu.re_resolve"), lambda: eng.re_resolve(ids))
            m.addAction(t("menu.show_log"), lambda: self.show_log_for(first.id))
        m.addSeparator()
        m.addAction(t("act.remove"), self._remove_selected)
        m.exec(self.view.viewport().mapToGlobal(pos))

    def _open_path(self, p: Path):
        if p.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        else:
            self.statusBar().showMessage(t("msg.folder_missing", path=str(p)), 5000)

    def _open_item_folder(self, it):
        if it.dest_path:
            self._open_path(Path(it.dest_path).parent)
            return
        f = self.engine.folder_for(it)
        if f:
            self._open_path(f)

    def _open_item(self, proxy_index: QModelIndex):
        it = self.engine.items.get(proxy_index.data(IdRole))
        if it:
            self._open_item_folder(it)

    # ------------------------------------------------------------------ settings / status
    def _open_settings(self):
        old = self.engine.settings
        dlg = SettingsDialog(old, self, str(self.engine.storage.base))
        if not dlg.exec():
            return
        new = dlg.value()
        self.engine.set_settings(new)
        self.a_monitor.blockSignals(True)
        self.a_monitor.setChecked(new.monitor_clipboard)
        self.a_monitor.blockSignals(False)
        if new.theme != old.theme:
            theme.apply_theme(QApplication.instance(), new.theme)
        if new.language != old.language:
            set_language(new.language)
        self._apply_texts()
        self._apply_tray()

    def _on_message(self, code: str, detail: str):
        self.statusBar().showMessage(t(f"msg.{code}", detail=detail), 8000)

    def _update_status(self):
        c = self.engine.counts()
        self.lbl_counts.setText(t("status.counts", total=c["total"], active=c["downloading"],
                                  queued=c["queued"], done=c["done"], err=c["error"]))
        self.lbl_speed.setText(f"↓ {format_size(c['speed'])}/s" if c["speed"] > 0 else "")
        if self.engine.settings.api_key:
            self.lbl_key.setText("")
        else:
            self.lbl_key.setText(t("status.no_key"))
            self.lbl_key.setStyleSheet(f"color: {theme.colors()['warn']};")

    # ------------------------------------------------------------------ closing
    # ------------------------------------------------------------------ system tray
    def _setup_tray(self):
        self.tray = QSystemTrayIcon(theme.app_icon(), self)
        menu = QMenu(self)
        self.a_tray_show = menu.addAction("", self._tray_toggle)
        menu.addSeparator()
        self.a_tray_quit = menu.addAction("", self._quit_app)
        self.tray.setContextMenu(menu)
        self._tray_menu = menu
        self.tray.activated.connect(self._tray_activated)
        self._tray_timer = QTimer(self)
        self._tray_timer.setInterval(1000)
        self._tray_timer.timeout.connect(self._tray_tooltip)
        self._apply_tray()

    def tray_wanted(self) -> bool:
        s = self.engine.settings
        return bool(s.minimize_to_tray or s.close_to_tray)

    def tray_active(self) -> bool:
        return self.tray_wanted() and QSystemTrayIcon.isSystemTrayAvailable() and self.tray.isVisible()

    def _apply_tray(self):
        self.a_tray_show.setText(t("tray.show"))
        self.a_tray_quit.setText(t("tray.quit"))
        want = self.tray_wanted() and QSystemTrayIcon.isSystemTrayAvailable()
        self.tray.setVisible(want)
        if want:
            self._tray_timer.start()
            self._tray_tooltip()
        else:
            self._tray_timer.stop()
            if not self.isVisible():
                self.show_from_tray()  # never leave the window hidden without a tray icon

    def _tray_tooltip(self):
        active = [i for i in self.engine.items.values() if i.state == DOWNLOADING]
        if active:
            speed = format_size(sum(i.speed for i in active))
            self.tray.setToolTip(f"{APP_NAME} — {t('tray.active', n=len(active), speed=speed)}")
        else:
            self.tray.setToolTip(f"{APP_NAME} — {t('tray.idle')}")

    def show_from_tray(self):
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def _tray_toggle(self):
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.show_from_tray()

    def _tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._tray_toggle()

    def _hide_to_tray(self):
        self.hide()
        if not self._tray_told:
            self._tray_told = True
            self.tray.showMessage(APP_NAME, t("tray.hidden"), QSystemTrayIcon.Information, 4000)

    def _quit_app(self):
        self._quitting = True
        self.close()

    def changeEvent(self, e):
        super().changeEvent(e)
        if (e.type() == QEvent.WindowStateChange and self.isMinimized() and self.engine.settings.minimize_to_tray
                and self.tray_active()):
            QTimer.singleShot(0, self._hide_to_tray)

    def closeEvent(self, e):
        if not self._quitting and self.engine.settings.close_to_tray and self.tray_active():
            e.ignore()
            self._hide_to_tray()
            return
        self.tray.hide()
        s = dataclasses.replace(self.engine.settings, geometry=bytes(self.saveGeometry().toBase64()).decode())
        self.engine.set_settings(s)
        self.engine.shutdown()
        e.accept()
        QApplication.instance().quit()
