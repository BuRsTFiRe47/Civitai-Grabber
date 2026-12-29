"""Speed limit, drag & drop re-ordering, 'all versions of a model', Breeze theme."""
import pytest
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QDropEvent  # noqa: E402

from civitai_grabber.core.downloader import download  # noqa: E402
from civitai_grabber.core.links import ParsedLink, parse_link  # noqa: E402
from civitai_grabber.core.ratelimit import RateLimiter  # noqa: E402
from civitai_grabber.core.storage import Settings  # noqa: E402
from civitai_grabber.ui.table_model import COLS  # noqa: E402
from civitai_grabber.ui import theme  # noqa: E402
from civitai_grabber.ui.table_model import MIME, IdRole  # noqa: E402
from tests.test_core import sess  # noqa: E402
from tests.test_queue import add, bare_engine, env, plain_http, wait_state  # noqa: E402,F401,F811


# ------------------------------------------------------------------ speed limit
def test_rate_limiter_unlimited_does_not_wait():
    lim = RateLimiter(0)
    t0 = time.monotonic()
    for _ in range(50):
        lim.throttle(10_000_000)
    assert time.monotonic() - t0 < 0.2


def test_rate_limiter_paces_and_can_be_cancelled():
    lim = RateLimiter(400_000)
    t0 = time.monotonic()
    lim.throttle(400_000)
    lim.throttle(400_000)          # 800 kB at 400 kB/s -> ~2 s minus the small burst allowance
    assert 1.5 <= time.monotonic() - t0 <= 3.0
    ev = threading.Event()
    lim.set_rate(1000)
    threading.Timer(0.2, ev.set).start()
    t0 = time.monotonic()
    lim.throttle(1_000_000, ev)    # would take 1000 s
    assert time.monotonic() - t0 < 2


def test_rate_limiter_chunk_gets_small_for_low_limits():
    assert RateLimiter(0).chunk_size(262144) == 262144
    assert RateLimiter(80_000).chunk_size(262144) == 10_000
    assert RateLimiter(100).chunk_size(262144) == 2048


def test_download_respects_the_limit(server, tmp_path, payload):
    t0 = time.monotonic()
    p = download(sess(), f"http://{server}/file", tmp_path / "a", "free.safetensors", expected_size=len(payload))
    free = time.monotonic() - t0
    t0 = time.monotonic()
    p2 = download(sess(), f"http://{server}/file", tmp_path / "b", "slow.safetensors", expected_size=len(payload),
                  limiter=RateLimiter(150_000))
    slow = time.monotonic() - t0
    assert p.read_bytes() == p2.read_bytes() == payload
    assert slow >= 1.5 and slow > free * 3


def test_limit_applies_to_all_downloads_together_and_changes_live(env, qtbot, payload):
    engine, win, server, tmp = env
    engine.set_settings(Settings(**{**engine.settings.to_dict(), "speed_limit_kbps": 200}))
    assert engine.limiter.rate == 200 * 1024
    engine.set_settings(Settings(**{**engine.settings.to_dict(), "speed_limit_kbps": 0}))
    assert engine.limiter.rate == 0


def test_status_bar_speed_combo_sets_the_limit(env, qtbot):
    engine, win, server, tmp = env
    idx = win.speed_combo.findData(2048)
    win.speed_combo.setCurrentIndex(idx)
    assert engine.settings.speed_limit_kbps == 2048 and engine.limiter.rate == 2048 * 1024
    # a custom value from the settings dialog shows up in the combo
    engine.set_settings(Settings(**{**engine.settings.to_dict(), "speed_limit_kbps": 3072}))
    win._apply_texts()
    assert win.speed_combo.currentData() == 3072 and "özel" in win.speed_combo.currentText()


def test_settings_dialog_speed_roundtrip(env, qtbot):
    from civitai_grabber.ui.dialogs import SettingsDialog
    engine, win, server, tmp = env
    d = SettingsDialog(Settings(speed_limit_kbps=1536))
    qtbot.addWidget(d)
    assert d.speed.value() == 1.5
    d.speed.setValue(0.5)
    assert d.value().speed_limit_kbps == 512
    d.speed.setValue(0)
    assert d.value().speed_limit_kbps == 0 and d.speed.text() == "Sınırsız"


# ------------------------------------------------------------------ drag & drop order
def test_move_to_cases(qtbot, tmp_path):
    e = bare_engine(qtbot, tmp_path)           # a b c d e
    assert e.move_to(["d"], "b") and e.order == list("adbce")
    assert e.move_to(["a"], "c", after=True) and e.order == list("dbcae")
    assert e.move_to(["b", "e"], None) and e.order == list("dcabe")   # to the end, keeps relative order
    assert not e.move_to(["a"], "a") and not e.move_to(["a"], "zzz") and not e.move_to([], "a")
    before = list(e.order)
    assert not e.move_to(["d"], "c", after=False) or e.order != before   # d already sits right before c
    assert e.order.index("d") == e.order.index("c") - 1


def _drop(win, ids, row, lower_half=False):
    md = QMimeData()
    md.setData(MIME, "\n".join(ids).encode())
    v = win.view
    if row is None:
        pos = QPointF(10, v.viewport().height() - 2)
    else:
        rect = v.visualRect(win.proxy.index(row, 0))
        pos = QPointF(20, rect.bottom() - 3 if lower_half else rect.top() + 3)
    ev = QDropEvent(pos, Qt.MoveAction, md, Qt.LeftButton, Qt.NoModifier)
    v.dropEvent(ev)


def test_drag_drop_reorders_rows_in_the_table(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 101, 201, 301, 401)
    wait_state(qtbot, engine, "ready")
    ids = list(engine.order)
    _drop(win, [ids[3]], 0)                         # last row onto the top half of row 0
    assert engine.order == [ids[3], ids[0], ids[1], ids[2]]
    assert [win.proxy.index(r, 0).data(IdRole) for r in range(4)] == engine.order
    _drop(win, [ids[3]], 2, lower_half=True)        # below the third row
    assert engine.order == [ids[0], ids[1], ids[3], ids[2]]
    _drop(win, [ids[0], ids[1]], None)              # empty area -> end of the queue
    assert engine.order == [ids[3], ids[2], ids[0], ids[1]]
    sel = {ix.data(IdRole) for ix in win.view.selectionModel().selectedRows()}
    assert sel == {ids[0], ids[1]}


def test_drop_resets_column_sort_so_the_result_is_visible(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 101, 201)
    wait_state(qtbot, engine, "ready")
    win.view.sortByColumn(COLS.index("name"), Qt.DescendingOrder)
    ids = list(engine.order)
    _drop(win, [ids[1]], 0)
    assert win.view.horizontalHeader().sortIndicatorSection() == -1
    assert engine.order[0] == ids[1]


def test_table_drag_still_targets_groups(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 101)
    wait_state(qtbot, engine, "ready")
    md = win.model.mimeData([win.model.index(0, 0)])
    assert md.hasFormat(MIME)
    assert win.view.dragEnabled() and win.view.acceptDrops()


# ------------------------------------------------------------------ all versions of a model
def model_link(server, url):
    lk = parse_link(url)
    return ParsedLink(lk.url, server, lk.kind, lk.model_id, lk.version_id)


def test_model_link_without_version_adds_every_version(env, qtbot):
    engine, win, server, tmp = env
    g = engine.add_group("G", str(tmp / "g"))
    assert engine.add_links([model_link(server, "https://civitai.com/models/60/some-outfit")]) == 1
    qtbot.waitUntil(lambda: len(engine.order) == 2, timeout=10000)
    wait_state(qtbot, engine, "ready")
    items = [engine.items[i] for i in engine.order]
    assert [i.version_id for i in items] == [777, 776]           # newest first, side by side
    assert all(i.kind == "version" and "modelVersionId=" in i.url for i in items)
    assert win.model.rowCount() == 2
    # adding the same model link again does not duplicate anything
    assert engine.add_links([model_link(server, "https://civitai.com/models/60/some-outfit")]) == 1
    qtbot.waitUntil(lambda: len(engine.order) == 2, timeout=10000)
    qtbot.wait(300)
    assert len(engine.order) == 2 and g


def test_versions_inherit_group_and_autostart(env, qtbot):
    engine, win, server, tmp = env
    g = engine.add_group("G", str(tmp / "g"))
    engine.add_links([model_link(server, "https://civitai.com/models/61")])
    it = engine.items[engine.order[0]]
    engine.set_group([it.id], g.id)
    engine.start([it.id])                                         # pressed start while still resolving
    qtbot.waitUntil(lambda: len(engine.order) == 2, timeout=10000)
    assert {engine.items[i].group_id for i in engine.order} == {g.id}
    wait_state(qtbot, engine, "done", timeout=20000)


def test_link_with_version_id_adds_only_that_version(env, qtbot):
    engine, win, server, tmp = env
    engine.add_links([model_link(server, "https://civitai.com/models/60/x?modelVersionId=776")])
    wait_state(qtbot, engine, "ready")
    assert [engine.items[i].version_id for i in engine.order] == [776]


def test_setting_off_keeps_the_old_newest_version_behaviour(env, qtbot):
    engine, win, server, tmp = env
    engine.set_settings(Settings(**{**engine.settings.to_dict(), "all_versions": False}))
    engine.add_links([model_link(server, "https://civitai.com/models/62")])
    wait_state(qtbot, engine, "ready")
    assert [engine.items[i].version_id for i in engine.order] == [777]


def test_all_versions_setting_roundtrips_in_dialog(qtbot):
    from civitai_grabber.ui.dialogs import SettingsDialog
    d = SettingsDialog(Settings())
    qtbot.addWidget(d)
    assert d.allv.isChecked() and d.value().all_versions
    d.allv.setChecked(False)
    assert not d.value().all_versions


# ------------------------------------------------------------------ Breeze look
def test_breeze_palette_and_custom_widgets(qtbot):
    assert theme.colors("dark")["bg"] == "#181826" and theme.colors("dark")["accent"] == "#d94a4f"
    assert theme.colors("light")["bg"] == "#eff0f1"
    for name in ("dark", "light"):
        assert theme.build_qss(theme.colors(name)).count("{") == theme.build_qss(theme.colors(name)).count("}")
    c = theme.Check("x")
    qtbot.addWidget(c)
    c.show()
    c.setChecked(True)
    assert c.grab().width() > 0
    cb = theme.Combo()
    qtbot.addWidget(cb)
    cb.addItem("a")
    cb.show()
    assert cb.grab().width() > 0


# ------------------------------------------------------------------ folder picking shortcuts
def test_start_dir_uses_nearest_existing_parent(tmp_path):
    from pathlib import Path
    from civitai_grabber.ui.dialogs import start_dir
    (tmp_path / "models").mkdir()
    assert start_dir(str(tmp_path / "models" / "new_group" / "deeper")) == str(tmp_path / "models")
    assert start_dir("", str(tmp_path / "models")) == str(tmp_path / "models")
    assert start_dir("", "/definitely/not/here/xyz") == str(Path.home()) or Path(start_dir("/definitely/not/here/xyz")).is_dir()


def test_engine_remembers_where_groups_were_put(qtbot, tmp_path):
    e = bare_engine(qtbot, tmp_path, "a")
    assert e.suggest_base() == ""
    e.add_group("one", str(tmp_path / "D" / "Models" / "one"))
    assert e.suggest_base() == str(tmp_path / "D" / "Models")
    e.add_group("two", str(tmp_path / "E" / "Other" / "two"))
    assert e.settings.recent_folders == [str(tmp_path / "E" / "Other"), str(tmp_path / "D" / "Models")]
    e.add_group("three", str(tmp_path / "D" / "Models" / "three"))     # moves to the front, no duplicate
    assert e.settings.recent_folders[0] == str(tmp_path / "D" / "Models") and len(e.settings.recent_folders) == 2
    e.settings.base_folder = str(tmp_path / "base")
    assert e.suggest_base() == str(tmp_path / "base")                   # an explicit base folder wins
    for i in range(12):
        e.add_group("g", str(tmp_path / f"loc{i}" / "g"))
    assert len(e.settings.recent_folders) == 8
    # survives a restart
    from civitai_grabber.core.storage import Storage
    assert Storage(tmp_path / "cfg").load_settings().recent_folders == e.settings.recent_folders


def test_group_dialog_suggests_folder_from_last_location(qtbot, tmp_path):
    from civitai_grabber.ui.dialogs import GroupDialog
    base = str(tmp_path / "Models")
    d = GroupDialog(base_folder=base, recents=[base, str(tmp_path / "Old")])
    qtbot.addWidget(d)
    d.name.setText("affa1988")
    assert d.folder.edit.text() == str(tmp_path / "Models" / "affa1988")
    # a recent location from the drop-down re-bases the suggestion, also while typing
    d.folder.recentPicked.emit(str(tmp_path / "Old"))
    assert d.folder.edit.text() == str(tmp_path / "Old" / "affa1988")
    d.name.setText("kimi")
    assert d.folder.edit.text() == str(tmp_path / "Old" / "kimi")
    # a folder chosen by hand is never overwritten by later name edits
    d.folder.edit.setText(str(tmp_path / "Hand" / "x"))
    d.folder.userPicked.emit()
    d.name.setText("other")
    assert d.folder.edit.text() == str(tmp_path / "Hand" / "x")


def test_assign_dialog_has_recents_and_no_dropdown_without_them(qtbot, tmp_path):
    from civitai_grabber.ui.dialogs import AssignGroupDialog, GroupDialog
    d = AssignGroupDialog(None, [], 2, str(tmp_path / "M"), [str(tmp_path / "M")])
    qtbot.addWidget(d)
    assert d.folder.recent_btn is not None
    d.name.setText("abc")
    assert d.folder.edit.text() == str(tmp_path / "M" / "abc")
    d.folder.recentPicked.emit(str(tmp_path / "Z"))
    assert d.folder.edit.text() == str(tmp_path / "Z" / "abc")
    d2 = GroupDialog()
    qtbot.addWidget(d2)
    assert d2.folder.recent_btn is None


# ------------------------------------------------------------------ "skipped" status and Buzz / early access
def _group_all(engine, tmp):
    g = engine.add_group("G", str(tmp / "dl"))
    engine.set_group(engine.order, g.id)
    return g


def test_existing_file_is_reported_as_skipped_not_done(env, qtbot, payload):
    engine, win, server, tmp = env
    add(engine, server, 101)
    wait_state(qtbot, engine, "ready")
    _group_all(engine, tmp)
    it = engine.items[engine.order[0]]
    (tmp / "dl").mkdir()
    (tmp / "dl" / "cool_lora.safetensors").write_bytes(payload)
    engine.start([it.id])
    wait_state(qtbot, engine, "done")
    assert it.skipped
    assert win.model.status_text(it).startswith("Atlandı")
    assert "cool_lora.safetensors" in win.model.data(win.model.index(0, COLS.index("status")), Qt.ToolTipRole)
    # persisted
    engine.save_now()
    from civitai_grabber.core.storage import Storage
    _, items = Storage(tmp / "cfg").load_state()
    assert items[0].skipped
    # a real download afterwards is plain "Done"
    (tmp / "dl" / "cool_lora.safetensors").unlink()
    it.state = "ready"
    engine.start([it.id])
    wait_state(qtbot, engine, "done")
    assert not it.skipped and win.model.status_text(it) == "Bitti"


def test_early_access_flag_is_read_from_the_api(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 895, 896)
    wait_state(qtbot, engine, "ready")
    a, b = (engine.items[i] for i in engine.order)
    assert {a.version_id: a.early_access, b.version_id: b.early_access} == {895: "2099-12-31", 896: ""}
    ea = a if a.version_id == 895 else b
    assert "2099-12-31" in win.model.data(win.model.index(engine.order.index(ea.id), COLS.index("name")), Qt.ToolTipRole)


def test_refused_early_access_version_says_buzz_not_cloudflare(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 895)
    wait_state(qtbot, engine, "ready")
    _group_all(engine, tmp)
    it = engine.items[engine.order[0]]
    engine.start([it.id])
    wait_state(qtbot, engine, "error")
    assert it.error.startswith("buzz")
    status = win.model.status_text(it)
    assert "Buzz" in status and "Cloudflare" not in status
    tip = win.model.data(win.model.index(0, COLS.index("status")), Qt.ToolTipRole)
    assert "Cloudflare engeli DEĞİL" in tip and "2099-12-31" in tip
    assert engine._cooldown_until == 0 or engine._cooldown_until < __import__("time").monotonic()  # no Cloudflare back-off


def test_buzz_is_also_recognised_from_the_error_body(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 897)
    wait_state(qtbot, engine, "ready")
    _group_all(engine, tmp)
    it = engine.items[engine.order[0]]
    assert it.early_access == ""
    engine.start([it.id])
    wait_state(qtbot, engine, "error")
    assert it.error.startswith("buzz")


def test_ended_early_access_downloads_normally_and_other_errors_stay_what_they_were(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 896, 801)
    wait_state(qtbot, engine, "ready")
    _group_all(engine, tmp)
    ended = next(i for i in engine.items.values() if i.version_id == 896)
    other = next(i for i in engine.items.values() if i.version_id == 801)
    other.download_url = f"http://{server}/cf"
    engine.start(engine.order)
    qtbot.waitUntil(lambda: ended.state == "done" and other.state == "error", timeout=20000)
    assert other.error.startswith("cloudflare")          # a real Cloudflare block is still Cloudflare
    plain_login = next(i for i in engine.items.values() if i is other)
    plain_login.error = "login:html"
    assert "Giriş" in win.model.status_text(plain_login)  # without the early-access flag a login page is a login problem


def test_buzz_detection_helpers():
    from civitai_grabber.core.api import early_access_until, looks_like_buzz
    assert looks_like_buzz(b'{"message":"Buzz required"}', "application/json")
    assert not looks_like_buzz(b"<html>buzz balance</html>", "text/html")
    assert early_access_until({}) == ""
    assert early_access_until({"availability": "EarlyAccess"}) == "yes"
    assert early_access_until({"earlyAccessEndsAt": "2001-01-01T00:00:00Z"}) == ""
    assert early_access_until({"earlyAccessEndsAt": "2099-05-06T10:00:00Z"}) == "2099-05-06"


def test_base_model_column_is_shown(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 101)
    wait_state(qtbot, engine, "ready")
    col = COLS.index("base")
    assert win.model.headerData(col, Qt.Horizontal) == "Temel model"
    assert win.model.data(win.model.index(0, col)) == "SDXL 1.0"
    engine.items[engine.order[0]].base_model = ""
    assert win.model.data(win.model.index(0, col)) == "—"


def test_icon_is_visible_and_ico_ships(qtbot):
    from pathlib import Path
    from civitai_grabber.ui.theme import app_icon, icon_pixmap
    assert not app_icon().isNull() and 16 in [s.width() for s in app_icon().availableSizes()]
    img = icon_pixmap(64).toImage()
    assert img.pixelColor(10, 32).name() == "#d94a4f"          # coral tile, not dark-on-dark
    assert img.pixelColor(0, 0).alpha() == 0                    # transparent corners
    ico = Path(__file__).resolve().parent.parent / "assets" / "icon.ico"
    assert ico.is_file() and ico.read_bytes()[:4] == b"\x00\x00\x01\x00"
    wf = (ico.parent.parent / ".github" / "workflows" / "build.yml").read_text()
    assert "--icon assets/icon.ico" in wf


def test_cloudflare_backoff_is_short():
    from civitai_grabber.core.engine import Engine
    import inspect
    assert "cf_cooldown = 6.0" in inspect.getsource(Engine.__init__)


def test_windows_app_id_helper_is_harmless_elsewhere():
    from civitai_grabber.app import _set_windows_app_id
    _set_windows_app_id()


# ------------------------------------------------------------------ system tray
def test_tray_options_roundtrip_and_default_off(qtbot):
    from civitai_grabber.ui.dialogs import SettingsDialog
    d = SettingsDialog(Settings())
    qtbot.addWidget(d)
    assert not d.min_tray.isChecked() and not d.close_tray.isChecked()
    d.min_tray.setChecked(True)
    d.close_tray.setChecked(True)
    v = d.value()
    assert v.minimize_to_tray and v.close_to_tray


def test_close_hides_to_tray_and_quit_really_closes(env, qtbot, monkeypatch):
    from PySide6.QtWidgets import QSystemTrayIcon
    engine, win, server, tmp = env
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    monkeypatch.setattr(QSystemTrayIcon, "showMessage", lambda *a, **k: None)
    monkeypatch.setattr(QSystemTrayIcon, "setVisible", lambda self, v: setattr(self, "_vis", v))
    monkeypatch.setattr(QSystemTrayIcon, "isVisible", lambda self: getattr(self, "_vis", False))
    # off by default: no tray icon, closing closes
    win._apply_tray()
    assert not win.tray_active()
    engine.set_settings(Settings(**{**engine.settings.to_dict(), "close_to_tray": True}))
    win._apply_tray()
    assert win.tray_active()
    win.close()
    assert not win.isVisible() and not win._quitting                 # hidden, still alive
    win.show_from_tray()
    assert win.isVisible()
    # turning the option off while hidden brings the window back
    win.hide()
    engine.set_settings(Settings(**{**engine.settings.to_dict(), "close_to_tray": False, "minimize_to_tray": False}))
    win._apply_tray()
    assert win.isVisible()


def test_minimize_hides_to_tray_only_when_enabled(env, qtbot, monkeypatch):
    from PySide6.QtWidgets import QSystemTrayIcon
    engine, win, server, tmp = env
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    monkeypatch.setattr(QSystemTrayIcon, "showMessage", lambda *a, **k: None)
    monkeypatch.setattr(QSystemTrayIcon, "setVisible", lambda self, v: setattr(self, "_vis", v))
    monkeypatch.setattr(QSystemTrayIcon, "isVisible", lambda self: getattr(self, "_vis", False))
    engine.set_settings(Settings(**{**engine.settings.to_dict(), "minimize_to_tray": True}))
    win._apply_tray()
    win._hide_to_tray()
    assert not win.isVisible()
    win._tray_toggle()
    assert win.isVisible()
    win._tray_toggle()
    assert not win.isVisible()
    win.show_from_tray()
    # tooltip shows idle / active downloads
    win._tray_tooltip()
    assert "Boşta" in win.tray.toolTip()


def test_no_tray_available_means_normal_close(env, qtbot):
    engine, win, server, tmp = env
    engine.set_settings(Settings(**{**engine.settings.to_dict(), "close_to_tray": True}))
    win._apply_tray()
    from PySide6.QtWidgets import QSystemTrayIcon
    if not QSystemTrayIcon.isSystemTrayAvailable():
        assert not win.tray_active()   # e.g. some Linux desktops: closing must not trap the user


# ------------------------------------------------------------------ re-ordering groups
def _names(engine):
    return [g.name for g in engine.groups]


def _mk_groups(engine, tmp, *names):
    return [engine.add_group(n, str(tmp / n)) for n in names]


def test_engine_group_order_api(qtbot, tmp_path):
    e = bare_engine(qtbot, tmp_path, "a")
    a, b, c, d = _mk_groups(e, tmp_path, "a", "b", "c", "d")
    assert e.move_group(d.id, a.id) and _names(e) == list("dabc")
    assert e.move_group(d.id, b.id, after=True) and _names(e) == list("abdc")
    assert e.move_group(a.id, None) and _names(e) == list("bdca")
    assert not e.move_group(a.id, a.id) and not e.move_group("nope", None) and not e.move_group(a.id, "nope")
    assert not e.move_group(a.id, None)                                # already last
    assert e.shift_group(a.id, "up") and _names(e) == list("bdac")
    assert e.shift_group(a.id, "down") and _names(e) == list("bdca")
    assert e.shift_group(a.id, "top") and _names(e) == list("abdc")
    assert not e.shift_group(a.id, "top") and not e.shift_group(a.id, "up")
    assert e.shift_group(a.id, "bottom") and _names(e) == list("bdca")
    assert not e.shift_group(a.id, "down")


def test_sort_groups_a_to_z_is_natural_and_case_insensitive(qtbot, tmp_path):
    e = bare_engine(qtbot, tmp_path, "a")
    _mk_groups(e, tmp_path, "zeta", "Alpha", "pack 10", "pack 2", "beta")
    assert e.sort_groups()
    assert _names(e) == ["Alpha", "beta", "pack 2", "pack 10", "zeta"]
    assert not e.sort_groups()                                          # already sorted


def test_group_order_is_saved(env, qtbot):
    engine, win, server, tmp = env
    a, b, c = _mk_groups(engine, tmp, "a", "b", "c")
    engine.move_group(c.id, a.id)
    engine.save_now()
    from civitai_grabber.core.storage import Storage
    groups, _ = Storage(tmp / "cfg").load_state()
    assert [g.name for g in groups] == list("cab")


def _group_rows(win):
    return [win.group_list.item(r).data(Qt.UserRole) for r in range(win.group_list.count())]


def test_group_list_drag_drop_and_buttons(env, qtbot):
    from PySide6.QtCore import QMimeData, QPointF
    from PySide6.QtGui import QDropEvent
    from civitai_grabber.ui.main_window import ALL, NONE, GroupList
    engine, win, server, tmp = env
    a, b, c = _mk_groups(engine, tmp, "a", "b", "c")
    qtbot.waitUntil(lambda: win.group_list.count() == 5)
    assert _group_rows(win) == [ALL, NONE, a.id, b.id, c.id]
    gl = win.group_list
    # group rows can be dragged, the two fixed rows cannot
    assert gl.item(2).flags() & Qt.ItemIsDragEnabled or gl.dragEnabled()
    md = gl.mimeData([gl.item(4)])
    assert bytes(md.data(GroupList.GROUP_MIME)).decode() == c.id
    assert bytes(gl.mimeData([gl.item(0), gl.item(1)]).data(GroupList.GROUP_MIME)) == b""

    def drop(gid, row, lower=False):
        data = QMimeData()
        data.setData(GroupList.GROUP_MIME, gid.encode())
        rect = gl.visualItemRect(gl.item(row)) if row is not None else None
        pos = QPointF(20, (rect.bottom() - 3 if lower else rect.top() + 3)) if rect else QPointF(10, gl.viewport().height() - 2)
        gl.dropEvent(QDropEvent(pos, Qt.MoveAction, data, Qt.LeftButton, Qt.NoModifier))

    drop(c.id, 2)                                    # onto the top half of the first group
    assert _names(engine) == list("cab")
    qtbot.waitUntil(lambda: _group_rows(win)[2:] == [c.id, a.id, b.id])
    drop(c.id, 4, lower=True)                        # below the last one
    assert _names(engine) == list("abc")
    qtbot.waitUntil(lambda: _group_rows(win)[2:] == [a.id, b.id, c.id])
    drop(a.id, 0)                                    # dropped on the 'All' row -> becomes first group (no-op here)
    assert _names(engine) == list("abc")
    drop(c.id, 1)                                    # on 'Ungrouped' -> first group
    assert _names(engine) == list("cab")
    qtbot.waitUntil(lambda: _group_rows(win)[2:] == [c.id, a.id, b.id])
    drop(c.id, None)                                 # empty area -> end
    assert _names(engine) == list("abc")

    # buttons act on the selected group and keep it selected
    qtbot.waitUntil(lambda: _group_rows(win)[2:] == [a.id, b.id, c.id])
    gl.setCurrentRow(4)                              # c
    assert win.b_gup.isEnabled() and not win.b_gdown.isEnabled()
    win.b_gup.click()
    assert _names(engine) == list("acb")
    qtbot.waitUntil(lambda: win._current_token() == c.id and gl.currentRow() == 3)
    win.b_gsort.click()
    assert _names(engine) == list("abc")
    qtbot.waitUntil(lambda: win._current_token() == c.id)
    gl.setCurrentRow(0)
    assert not win.b_gup.isEnabled() and not win.b_gdown.isEnabled() and win.b_gsort.isEnabled()


def test_table_rows_still_drop_onto_groups_after_group_dragging_was_added(env, qtbot):
    from PySide6.QtCore import QMimeData, QPointF
    from PySide6.QtGui import QDropEvent
    engine, win, server, tmp = env
    add(engine, server, 101)
    wait_state(qtbot, engine, "ready")
    g, = _mk_groups(engine, tmp, "g")
    qtbot.waitUntil(lambda: win.group_list.count() == 3)
    data = QMimeData()
    data.setData(MIME, engine.order[0].encode())
    rect = win.group_list.visualItemRect(win.group_list.item(2))
    win.group_list.dropEvent(QDropEvent(QPointF(20, rect.center().y()), Qt.MoveAction, data, Qt.LeftButton, Qt.NoModifier))
    assert engine.items[engine.order[0]].group_id == g.id


def test_generation_only_without_files_gets_its_own_error(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 898)
    wait_state(qtbot, engine, "error")
    it = engine.items[engine.order[0]]
    assert it.error.startswith("genonly")
    from civitai_grabber.i18n import error_text
    assert "DEĞİL" in error_text(it.error, long=True) or "NOT" in error_text(it.error, long=True)


def test_generation_only_refused_download_is_not_reported_as_api_key(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 899)
    wait_state(qtbot, engine, "ready")
    _group_all(engine, tmp)
    it = engine.items[engine.order[0]]
    assert it.generation_only
    engine.start([it.id])
    wait_state(qtbot, engine, "error")
    assert it.error.startswith("genonly")
    assert "Cloudflare" not in win.model.status_text(it)


def test_generation_only_helper():
    from civitai_grabber.core.api import generation_only
    assert generation_only({"usageControl": "Generation"})
    assert generation_only({"usageControl": "InternalGeneration"})
    assert not generation_only({"usageControl": "Download"})
    assert not generation_only({})


def test_linux_packaging_files_and_workflow():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    sh = (root / "packaging/linux/install.sh").read_text()
    assert sh.startswith("#!/usr/bin/env bash") and "--uninstall" in sh
    desk = (root / "packaging/linux/civitai-grabber.desktop.in").read_text()
    assert "Exec=@EXEC@" in desk and "Icon=@ICON@" in desk and "StartupWMClass=civitai-grabber" in desk
    wf = (root / ".github/workflows/build.yml").read_text()
    for needle in ("build-linux", "CivitaiGrabber-linux-x86_64.tar.gz", "release:", "needs: [test, build-windows, build-linux]"):
        assert needle in wf
    yaml = pytest.importorskip("yaml")
    assert set(yaml.safe_load(wf)["jobs"]) == {"test", "build-windows", "build-linux", "release"}


def test_speed_combo_manual_entry(env, qtbot, monkeypatch):
    engine, win, server, tmp = env
    monkeypatch.setattr(win, "_ask_speed", lambda: 7680)    # user typed 7.5 MB/s
    win.speed_combo.setCurrentIndex(win.speed_combo.findData(-1))
    assert engine.settings.speed_limit_kbps == 7680
    assert win.speed_combo.currentData() == 7680 and win.speed_combo.findData(-1) >= 0
    monkeypatch.setattr(win, "_ask_speed", lambda: None)    # cancelled -> unchanged
    win.speed_combo.setCurrentIndex(win.speed_combo.findData(-1))
    assert engine.settings.speed_limit_kbps == 7680 and win.speed_combo.currentData() == 7680
    for mb in (5, 10, 15, 20):
        assert win.speed_combo.findData(mb * 1024) >= 0


def test_queue_position_column_restores_download_order(env, qtbot):
    engine, win, server, tmp = env
    add(engine, server, 101, 201, 301)
    wait_state(qtbot, engine, "ready")
    pos, name = COLS.index("pos"), COLS.index("name")
    assert COLS[0] == "pos" and win.model.headerData(pos, Qt.Horizontal) == "#"
    assert [win.proxy.index(r, pos).data() for r in range(3)] == [1, 2, 3]
    win.view.sortByColumn(name, Qt.DescendingOrder)           # scramble the view by name...
    win.view.sortByColumn(pos, Qt.AscendingOrder)             # ...and click "#" to get the queue back
    assert [win.proxy.index(r, 0).data(IdRole) for r in range(3)] == engine.order
    assert [win.proxy.index(r, pos).data() for r in range(3)] == [1, 2, 3]
    ids = list(engine.order)
    engine.remove([ids[0]])
    assert [win.model.data(win.model.index(r, pos)) for r in range(2)] == [1, 2]
