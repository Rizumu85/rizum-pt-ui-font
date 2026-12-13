"""Rizum Painter UI Font Helper.

This plugin is intentionally separate from the PT-to-PS bridge. It only
experiments with Painter's Qt UI font settings in the current session.
"""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN_ROOT = Path(__file__).resolve().parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from font_catalog import FontCatalog, QtFontDatabaseAdapter
from font_session import FontSession, FontState, QSettingsFontSettings, QtFontApplier
from font_watch import LiveFontWatch
from ui_kit_loader import load_exit_guard as _load_exit_guard
from ui_kit_loader import load_localization as _load_localization
from ui_kit_loader import load_ui_kit as _load_bundled_ui_kit
from ui_kit_loader import load_window_input as _load_window_input

try:
    # Imported once: an import statement run for each widget goes through
    # shiboken's own import hook every time.
    import shiboken6 as _shiboken
except Exception:
    _shiboken = None

_PANEL = None
_DOCK = None
_EXIT_GUARD = None
_GUI_READY_CONNECTED = False
# (event type, callback) for each Painter event the live font watch follows.
_PAINTER_EVENTS = []
# Painter's main window, kept while the plugin runs and let go when it
# closes: a widget found through a wrapper is only good while that wrapper
# lives (the UI kit's docs/integration.md, "Painter's Widgets And Painter's
# Exit").
_MAIN_WINDOW = None
_LAYERS_DOCK = "LayersStackView"
_STARTUP_SURFACE_READY = False
_STARTUP_SURFACE_PREPARING = False
_STARTUP_VISIBILITY_SETTLING = False
_STARTUP_PANEL_VISIBLE = True
_STARTUP_FIRST_RUN = False
_GUI_READY_PROPERTY = "rizumUiFontGuiReady"
_PANEL_VISIBLE_SETTING = "panel_visible"
PLUGIN_VERSION = "0.6.12"
_MIN_DOCK_WIDTH = 250
_DEFAULT_DOCK_WIDTH = _MIN_DOCK_WIDTH
_DEFAULT_DOCK_HEIGHT = 184
_RESET_BUTTON_WIDTH = 68
_SAVE_BUTTON_WIDTH = 72
_HINT_ROW_MIN_WIDTH = 88
_HINT_ROW_MAX_WIDTH = 150
_localization = _load_localization(_PLUGIN_ROOT)
_exit_guard = _load_exit_guard(_PLUGIN_ROOT)
_window_input = _load_window_input(_PLUGIN_ROOT)
_DEFAULT_LANGUAGE = _localization.DEFAULT_LANGUAGE
_I18N_DIR = _PLUGIN_ROOT / "i18n"
_FALLBACK_TEXT = {
    "panel_title": "UI Font",
    "size": "Size",
    "font": "Font",
    "system_default": "System Default",
    "open_fonts_folder": "Open fonts folder",
    "refresh_font_list": "Refresh font list",
    "refresh": "Refresh",
    "no_hinting": "No hinting",
    "reset": "Reset",
    "save": "Save",
    "saved": "Saved",
    "undo": "Undo changes",
    "loaded": "Rizum Painter UI Font plugin loaded",
    "unloaded": "Rizum Painter UI Font plugin unloaded",
}


_TEXT = _localization.load_catalogs(_I18N_DIR, _FALLBACK_TEXT)


def _resolve_language(*candidates):
    return _localization.resolve_language(_TEXT, *candidates)


_read_painter_language = _localization.read_painter_language
_read_system_language = _localization.read_system_language


def _setting_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return bool(default)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _log_warning(message):
    try:
        import substance_painter as sp

        sp.logging.warning(message)
    except Exception:
        print(f"[rizum-pt-ui-font] {message}", file=sys.stderr)


def _load_ui_kit():
    """Return the compact UI kit used by the panel, or None for plain Qt."""
    try:
        return _load_bundled_ui_kit(_PLUGIN_ROOT)
    except Exception as error:
        _log_warning(f"UI kit not usable, showing the plain panel: {error}")
        return None


class UiScalePanel:
    def __init__(self):
        from PySide6 import QtCore, QtGui, QtWidgets

        self.QtCore = QtCore
        self.QtGui = QtGui
        self.QtWidgets = QtWidgets
        self.ui = _load_ui_kit()
        self.store = QtCore.QSettings("Rizum", "PainterUiFont")
        # Painter's Language preference starts as "Default (System
        # Language)", which names no language and makes Painter follow the
        # system locale; a fresh install is in that state.
        self.language = _resolve_language(
            _read_painter_language(),
            _read_system_language(),
        )
        self.original_font = QtWidgets.QApplication.font()
        self.settings = QSettingsFontSettings(self.store)
        self.font_dir = _PLUGIN_ROOT / "fonts"
        self.font_catalog = FontCatalog(self.font_dir, QtFontDatabaseAdapter(QtGui))
        self._saved_state = self._load_saved_state()
        self.session = FontSession(
            self.settings,
            QtFontApplier(
                QtGui,
                QtWidgets,
                self.original_font,
                _set_widget_font,
                self._refresh_own_panel_font,
            ),
        )
        # Painter builds panels after startup and after a project opens; the
        # watch puts each widget onto the live size as it is shown.
        self.watch = LiveFontWatch(
            self.session.applier, self._is_host_widget, _window_input.WindowInputWatch
        )
        # The plugin's deferred work waits in timers under this object, so
        # close() can stop it: a QTimer.singleShot call cannot be cancelled
        # and ran after the plugin had closed.
        self._timers = QtCore.QObject()
        self._settle_timer = QtCore.QTimer(self._timers)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.setInterval(0)
        self._settle_timer.timeout.connect(self.session.applier.settle_pending)
        self.session.applier.request_settle = self._settle_timer.start
        self.session.applier.state_applied = self._watch_for
        self.session.applier.apply_starting = self.watch.pause
        self._watch_for(self.session.applier._applied_state)
        self._base_panel_stylesheet = ""
        self._styled_rows = {}

        self.widget = QtWidgets.QWidget()
        self.widget.setWindowTitle(self._tr("panel_title"))
        if self.ui is not None:
            self._build_prettier_layout()
        else:
            self._build_fallback_layout()

        self._populate_fonts()
        self._refresh_compact_metrics()
        self._seed_session()
        self._connect_live_sync()

    def _build_prettier_layout(self):
        QtCore = self.QtCore
        QtWidgets = self.QtWidgets

        self.ui.apply_theme(self.widget, mode="overlay")
        self.ui.apply_compact_dock_surface(self.widget)
        # Painter restores docks by objectName; each plugin must own a stable identity.
        self.widget.setObjectName("RizumUiFontDockSurface")
        layout = self.ui.make_compact_dock_layout(self.widget)

        card = self.ui.make_compact_dock_card()
        card_layout = card.layout()
        self._card_layout = card_layout
        card_layout.setContentsMargins(0, 0, 0, 8)
        layout.addWidget(card)

        main = QtWidgets.QWidget()
        main.setObjectName("RizumTransparent")
        main_layout = QtWidgets.QVBoxLayout(main)
        self._main_layout = main_layout
        main_layout.setContentsMargins(12, 12, 12, 6)
        main_layout.setSpacing(10)
        label_width = self._label_width()

        self.scale = self.ui.make_spin_input(self._saved_state.scale)
        self._styled_rows["size"] = self.ui.make_field_row(
            self._tr("size"),
            self.scale,
            label_width=label_width,
            gap=8,
            width=self._scale_control_width(),
        )
        main_layout.addWidget(self._styled_rows["size"])

        self.font_combo = self.ui.make_combo_input()
        if hasattr(self.font_combo, "setFitToContents"):
            self.font_combo.setFitToContents(False)
        self.font_combo.setMinimumWidth(54)
        self._styled_rows["font"] = self.ui.make_field_row(
            self._tr("font"),
            self.font_combo,
            label_width=label_width,
            gap=8,
        )
        main_layout.addWidget(self._styled_rows["font"])

        tool_row = QtWidgets.QHBoxLayout()
        self.tool_row = tool_row
        # Right margin aligns hint checkbox with the combo input's right edge
        # (combo has a fixed width + stretch in its field row, so its right
        # edge doesn't reach the panel edge; match that offset here).
        tool_row.setContentsMargins(label_width + 8, -6, 0, 2)
        tool_row.setSpacing(0)

        icon_group = QtWidgets.QHBoxLayout()
        self._icon_group = icon_group
        icon_group.setContentsMargins(0, 0, 0, 0)
        icon_group.setSpacing(4)
        self.browse_btn = self.ui.make_icon_button("folder.svg", self._tr("open_fonts_folder"))
        self._install_compact_tooltip(self.browse_btn, self._tr("open_fonts_folder"))
        self.browse_btn.setProperty("accent", True)
        self.browse_btn.clicked.connect(self._open_fonts_dir)
        self.refresh_btn = self.ui.make_icon_button("refresh.svg", self._tr("refresh_font_list"))
        self._install_compact_tooltip(self.refresh_btn, self._tr("refresh_font_list"))
        self.refresh_btn.setProperty("accent", True)
        self.refresh_btn.clicked.connect(lambda *_: self._populate_fonts(refresh=True))
        icon_group.addWidget(self.browse_btn)
        icon_group.addWidget(self.refresh_btn)
        tool_row.addLayout(icon_group)
        tool_row.addStretch(1)

        self.hinting_cb = self.ui.make_mock_checkbox()
        self.hinting_cb.setChecked(self._saved_state.hinting)
        self.hint_widget = self.ui.make_inline_checkbox_row(
            self._tr("no_hinting"),
            self.hinting_cb,
            minimum=_HINT_ROW_MIN_WIDTH,
            maximum=_HINT_ROW_MAX_WIDTH,
        )
        tool_row.addWidget(self.hint_widget)
        main_layout.addLayout(tool_row)

        card_layout.addWidget(main)
        card_layout.addStretch(1)

        footer = QtWidgets.QWidget()
        footer.setObjectName("RizumTransparent")
        self._footer = footer
        footer.setFixedHeight(48)
        footer_outer = QtWidgets.QVBoxLayout(footer)
        footer_outer.setContentsMargins(0, 0, 0, 0)
        footer_outer.setSpacing(0)
        footer_row = QtWidgets.QWidget()
        footer_row.setObjectName("RizumTransparent")
        footer_layout = QtWidgets.QHBoxLayout(footer_row)
        self._footer_layout = footer_layout
        footer_layout.setContentsMargins(10, 0, 10, 0)
        footer_layout.setSpacing(8)
        footer_layout.addStretch(1)
        self.undo_btn = self.ui.make_icon_button("undo.svg", self._tr("undo"))
        self._install_compact_tooltip(self.undo_btn, self._tr("undo"))
        self.undo_btn.setProperty("accent", True)
        self.undo_btn.clicked.connect(self._undo_live)
        footer_layout.addWidget(self.undo_btn)
        self.reset_btn = self.ui.SecondaryActionButton(self._tr("reset"))
        self.reset_btn.clicked.connect(self.reset)
        self.save_btn = self.ui.AnimatedSaveButton(self._tr("save"))
        self.save_btn.clicked.connect(self.save)
        footer_layout.addWidget(self.reset_btn)
        footer_layout.addWidget(self.save_btn)
        footer_outer.addWidget(footer_row, 1)
        card_layout.addWidget(footer)
        self._refresh_compact_metrics()
        self.widget.setMinimumWidth(max(_MIN_DOCK_WIDTH, self.widget.minimumSizeHint().width()))
        self.widget.setMinimumHeight(self.widget.minimumSizeHint().height())
        self._base_panel_stylesheet = self.widget.styleSheet()

    def _install_compact_tooltip(self, widget, text):
        """Force the compact tooltip seam, even if a button set a native tooltip."""
        try:
            widget.setToolTip("")
        except Exception:
            pass
        try:
            installer = getattr(self.ui, "install_compact_tooltip", None)
            if installer is not None:
                installer(widget, text)
        except Exception:
            pass

    def _build_fallback_layout(self):
        QtWidgets = self.QtWidgets

        layout = QtWidgets.QVBoxLayout(self.widget)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)

        size_row = QtWidgets.QHBoxLayout()
        size_row.setSpacing(6)
        size_label = QtWidgets.QLabel(self._tr("size"))
        size_label.setFixedWidth(self._label_width())
        size_row.addWidget(size_label)
        self.scale = QtWidgets.QDoubleSpinBox()
        self.scale.setRange(0.75, 2.0)
        self.scale.setSingleStep(0.05)
        self.scale.setDecimals(2)
        self.scale.setMaximumWidth(80)
        self.scale.setValue(self._saved_state.scale)
        size_row.addWidget(self.scale)
        size_row.addStretch(1)
        layout.addLayout(size_row)

        font_row = QtWidgets.QHBoxLayout()
        font_row.setSpacing(6)
        font_label = QtWidgets.QLabel(self._tr("font"))
        font_label.setFixedWidth(self._label_width())
        font_row.addWidget(font_label)
        self.font_combo = QtWidgets.QComboBox()
        self.font_combo.setMaximumWidth(160)
        font_row.addWidget(self.font_combo)
        font_row.addStretch(1)
        layout.addLayout(font_row)

        actions_row = QtWidgets.QHBoxLayout()
        actions_row.setSpacing(2)
        spacer = QtWidgets.QWidget()
        spacer.setFixedWidth(self._label_width() + 6)
        actions_row.addWidget(spacer)
        self.browse_btn = _fallback_icon_button(
            self.QtCore,
            self.QtGui,
            QtWidgets,
            "folder.svg",
            "..",
            self._tr("open_fonts_folder"),
        )
        self.browse_btn.setToolTip(self._tr("open_fonts_folder"))
        self.browse_btn.clicked.connect(self._open_fonts_dir)
        actions_row.addWidget(self.browse_btn)
        self.refresh_btn = _fallback_icon_button(
            self.QtCore,
            self.QtGui,
            QtWidgets,
            "refresh.svg",
            self._tr("refresh"),
            self._tr("refresh_font_list"),
        )
        self.refresh_btn.setToolTip(self._tr("refresh_font_list"))
        self.refresh_btn.clicked.connect(lambda *_: self._populate_fonts(refresh=True))
        actions_row.addWidget(self.refresh_btn)
        actions_row.addStretch(1)
        layout.addLayout(actions_row)

        self.hinting_cb = QtWidgets.QCheckBox(self._tr("no_hinting"))
        self.hinting_cb.setChecked(self._saved_state.hinting)
        layout.addWidget(self.hinting_cb)

        layout.addStretch(1)

        btn_row = QtWidgets.QHBoxLayout()
        btn_row.addStretch(1)
        self._save_feedback = QtWidgets.QLabel("")
        self._save_feedback.setStyleSheet("color: #37c98b; background: transparent; border: 0;")
        self._save_feedback.setAlignment(self.QtCore.Qt.AlignmentFlag.AlignRight | self.QtCore.Qt.AlignmentFlag.AlignVCenter)
        self._save_feedback.hide()
        btn_row.addWidget(self._save_feedback)
        self.undo_btn = _fallback_icon_button(
            self.QtCore,
            self.QtGui,
            QtWidgets,
            "undo.svg",
            "undo",
            self._tr("undo"),
        )
        self.undo_btn.setToolTip(self._tr("undo"))
        self.undo_btn.clicked.connect(self._undo_live)
        btn_row.addWidget(self.undo_btn)
        self.reset_btn = QtWidgets.QPushButton(self._tr("reset"))
        self.reset_btn.clicked.connect(self.reset)
        btn_row.addWidget(self.reset_btn)
        self.save_btn = QtWidgets.QPushButton(self._tr("save"))
        self.save_btn.clicked.connect(self.save)
        btn_row.addWidget(self.save_btn)
        layout.addLayout(btn_row)

    def _populate_fonts(self, refresh=False):
        family = self.font_combo.currentData() if refresh else self._saved_state.family
        self.font_combo.blockSignals(True)
        try:
            self.font_combo.clear()
            for option in self.font_catalog.options(self._tr("system_default"), refresh=refresh):
                self.font_combo.addItem(option.label, option.family or None)

            if family:
                idx = self.font_combo.findData(family)
                if idx >= 0:
                    self.font_combo.setCurrentIndex(idx)
        finally:
            self.font_combo.blockSignals(False)

    def _open_fonts_dir(self):
        try:
            self.font_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            _log_warning(f"Cannot open {self.font_dir}: {error}")
            return
        url = self.QtCore.QUrl.fromLocalFile(str(self.font_dir))
        self.QtGui.QDesktopServices.openUrl(url)

    # --- live preview + history ------------------------------------------------

    def _current_state(self):
        try:
            scale = float(self.scale.value())
        except Exception:
            scale = 1.0
        try:
            family = self.font_combo.currentData() or ""
        except Exception:
            family = ""
        try:
            hinting = self.hinting_cb.isChecked()
        except Exception:
            hinting = True
        return FontState(scale=scale, family=family, hinting=hinting)

    def _seed_session(self):
        self.session.seed(self._current_state())
        self._update_undo_enabled()

    def _update_undo_enabled(self):
        if hasattr(self, "undo_btn"):
            try:
                self.undo_btn.setEnabled(self.session.can_undo)
            except Exception:
                pass
        if hasattr(self, "save_btn") and hasattr(self.save_btn, "setDirty"):
            try:
                self.save_btn.setDirty(
                    self._current_state() != self._saved_state,
                    animate=self.widget.isVisible(),
                )
            except Exception:
                pass

    def _set_controls(self, state, block=True):
        state = FontState.from_value(state)
        widgets = [self.scale, self.font_combo, self.hinting_cb]
        if block:
            for widget in widgets:
                try:
                    widget.blockSignals(True)
                except Exception:
                    pass
        try:
            self.scale.setValue(state.scale)
        except Exception:
            pass
        try:
            family = state.family
            idx = self.font_combo.findData(family) if family else 0
            if idx < 0:
                idx = 0
            self.font_combo.setCurrentIndex(idx)
        except Exception:
            pass
        try:
            self.hinting_cb.setChecked(state.hinting)
        except Exception:
            pass
        if block:
            for widget in widgets:
                try:
                    widget.blockSignals(False)
                except Exception:
                    pass

    def _connect_live_sync(self):
        # Every control previews live. The plain QCheckBox has a toggled
        # signal; the kit's mock checkbox has none, so its clicks are wrapped.
        try:
            self.scale.valueChanged.connect(self._apply_font)
        except Exception:
            pass
        try:
            self.font_combo.currentIndexChanged.connect(self._apply_font)
        except Exception:
            pass
        try:
            self.hinting_cb.toggled.connect(self._apply_font)
        except Exception:
            self._connect_mock_hinting_sync()

    def _connect_mock_hinting_sync(self):
        def wrap_press(widget):
            original_press = widget.mousePressEvent

            def press(event):
                original_press(event)
                self._apply_font()

            widget.mousePressEvent = press

        for widget in (self.hinting_cb, self.hint_widget):
            try:
                wrap_press(widget)
            except Exception:
                pass

    def _apply_font(self):
        """Apply the current control values to the live UI without persisting."""
        self.session.preview(self._current_state())
        self._update_undo_enabled()

    def _undo_live(self):
        """Revert the UI to the previous live-preview state (not saved state)."""
        state = self.session.undo(before_apply=self._set_controls)
        if state is None:
            return
        self._update_undo_enabled()

    def _load_saved_state(self):
        """Load the persisted state, ignoring a font that is no longer bundled.

        The stored family is kept on disk so it comes back once the font file
        is restored, but the live session treats it as the system default so
        the panel does not open dirty or apply a font Qt cannot find.
        """
        state = self.settings.load()
        if state.family and not self.font_catalog.contains_family(state.family):
            _log_warning(
                f"Saved UI font '{state.family}' was not found in {self.font_dir}; "
                "using the system default until it is added back."
            )
            state = FontState(scale=state.scale, family="", hinting=state.hinting)
        return state

    def _revert_to_saved(self):
        """Discard unsaved live preview, restore to last saved state."""
        self._saved_state = self._load_saved_state()
        self._set_controls(self._saved_state)
        self.session.revert_to(self._current_state())
        self._update_undo_enabled()

    def save(self):
        """Persist the current live state to QSettings."""
        self._saved_state = self.session.save(self._current_state())
        self._show_save_feedback()
        self._update_undo_enabled()

    def _show_save_feedback(self):
        """Show the shared in-button confirmation or the fallback label."""
        if hasattr(self.save_btn, "showSavedFeedback"):
            self.save_btn.showSavedFeedback()
            return
        label = getattr(self, "_save_feedback", None)
        if label is None:
            return
        QtCore = self.QtCore
        label.setText(self._tr("saved"))
        # Use QGraphicsOpacityEffect for child widget fade (windowOpacity
        # only works on top-level windows).
        try:
            effect = self.QtWidgets.QGraphicsOpacityEffect(label)
            effect.setOpacity(1.0)
            label.setGraphicsEffect(effect)
        except Exception:
            effect = None
        label.show()
        if effect is not None:
            try:
                old_anim = getattr(self, "_save_feedback_anim", None)
                if old_anim is not None:
                    old_anim.stop()
            except Exception:
                pass
            anim = QtCore.QPropertyAnimation(effect, b"opacity", label)
            anim.setDuration(600)
            anim.setStartValue(1.0)
            anim.setEndValue(0.0)
            anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
            anim.finished.connect(label.hide)
            self._save_feedback_anim = anim
            self.later(800, anim.start)
        else:
            self.later(1400, label.hide)

    def reset(self):
        self.session.revert_to(FontState(), before_apply=self._set_controls)
        self._update_undo_enabled()

    def owns_widget(self, widget):
        """True for the panel's own content, which styles itself."""
        try:
            return widget is self.widget or self.widget.isAncestorOf(widget)
        except Exception:
            return False

    def later(self, delay, callback):
        """Run ``callback`` after ``delay`` ms, unless the panel closes first."""
        timer = self.QtCore.QTimer(self._timers)
        timer.setSingleShot(True)
        timer.timeout.connect(callback)
        timer.timeout.connect(timer.deleteLater)
        timer.start(delay)

    def _is_host_widget(self, obj):
        """True for a widget of Painter's: not this panel, not a sibling's."""
        if not obj.isWidgetType() or self.owns_widget(obj):
            return False
        return not _is_sibling_plugin_widget(obj)

    def _watch_for(self, state):
        # Only a size needs the watch. A new widget inherits the family and
        # the hinting from its parent or the application, and Painter's
        # style sheet gives it Painter's size, which at scale 1.0 is the
        # live size (menus and parameter panels included).
        if state.scale == 1.0 or self.QtWidgets.QApplication.instance() is None:
            self.watch.stop()
        else:
            self.watch.start()

    def close(self):
        self.watch.stop()
        for timer in self._timers.findChildren(self.QtCore.QTimer):
            timer.stop()
        self.session.applier.forget_pending()
        self.session.restore_original()
        self._styled_rows.clear()

    def is_first_run(self):
        """True until the panel's visibility has been recorded once."""
        return not self.store.contains(_PANEL_VISIBLE_SETTING)

    def panel_should_start_visible(self):
        return _setting_bool(
            self.store.value(_PANEL_VISIBLE_SETTING, True),
            True,
        )

    def save_panel_visibility(self, visible):
        self.store.setValue(_PANEL_VISIBLE_SETTING, bool(visible))
        self.store.sync()

    def apply_saved_if_needed(self):
        if not self._saved_state.is_default():
            self._apply_font()

    def _tr(self, key):
        return _TEXT.get(self.language, _TEXT[_DEFAULT_LANGUAGE]).get(
            key, _TEXT[_DEFAULT_LANGUAGE][key]
        )

    def _font_scale(self):
        try:
            return max(0.75, float(self.scale.value()))
        except Exception:
            return 1.0

    def _label_width(self):
        if self.ui is not None:
            scale = self._font_scale()
            return self.ui.compact_label_width(
                [self._tr("size"), self._tr("font")],
                widget=self.widget,
                minimum=max(21, int(round(28 * scale))),
                maximum=max(42, int(round(56 * scale))),
                padding=max(5, int(round(6 * scale))),
            )
        scale = self._font_scale()
        base = 44 if self.language in {"ja", "es"} else 28
        return int(round(base * scale))

    def _scale_control_width(self):
        if self.ui is None:
            return 66
        scale = self._font_scale()
        # Match prettierui preview's original formula (padding=78, min=120,
        # max=150) but scale all three with the font so proportions stay
        # consistent. This keeps the stepper hover margins identical to the
        # preview at scale 1.0 and scaled proportionally otherwise.
        return self.ui.compact_text_width(
            "2.00",
            widget=self.scale,
            minimum=int(round(120 * scale)),
            maximum=int(round(150 * scale)),
            padding=int(round(78 * scale)),
        )

    def _apply_compact_heights(self, scale):
        """Scale row heights and layout spacing with the font so the panel
        keeps the same proportions as the default-size layout, just larger.
        Base values mirror the original fixed constants (row 32, footer 48,
        main spacing 10, margins 12/12/12/6, etc.)."""
        row_h = max(24, int(round(32 * scale)))
        footer_h = max(36, int(round(48 * scale)))
        try:
            if hasattr(self, "_main_layout"):
                self._main_layout.setContentsMargins(
                    int(round(12 * scale)),
                    int(round(12 * scale)),
                    int(round(12 * scale)),
                    int(round(6 * scale)),
                )
                self._main_layout.setSpacing(int(round(10 * scale)))
        except Exception:
            pass
        try:
            if hasattr(self, "_card_layout"):
                self._card_layout.setContentsMargins(0, 0, 0, int(round(8 * scale)))
        except Exception:
            pass
        for key in ("size", "font"):
            row = self._styled_rows.get(key)
            if row is None:
                continue
            try:
                row.setFixedHeight(row_h)
            except Exception:
                pass
            control = getattr(row, "_rizum_control", None)
            if control is not None:
                try:
                    if hasattr(control, "setCompactHeight"):
                        control.setCompactHeight(row_h)
                    else:
                        control.setFixedHeight(row_h)
                except Exception:
                    pass
        try:
            if hasattr(self, "_footer"):
                self._footer.setFixedHeight(footer_h)
        except Exception:
            pass
        tool_icon_size = max(17, int(round(22 * scale)))
        tool_icon_px = max(12, int(round(16 * scale)))
        for attr in ("browse_btn", "refresh_btn"):
            btn = getattr(self, attr, None)
            if btn is None:
                continue
            try:
                btn.setFixedSize(tool_icon_size, tool_icon_size)
            except Exception:
                pass
            try:
                btn.setPaintedIconSize(tool_icon_px)
            except Exception:
                pass
            try:
                if hasattr(btn, "setCompactTooltipScale"):
                    btn.setCompactTooltipScale(scale)
            except Exception:
                pass
        undo_size = max(24, int(round(32 * scale)))
        undo_icon_px = max(13, int(round(17 * scale)))
        try:
            self.undo_btn.setFixedSize(undo_size, undo_size)
            self.undo_btn.setPaintedIconSize(undo_icon_px)
            if hasattr(self.undo_btn, "setCompactTooltipScale"):
                self.undo_btn.setCompactTooltipScale(scale)
        except Exception:
            pass
        # Mock checkbox glyph scales with the font (default 14px).
        checkbox_px = max(11, int(round(14 * scale)))
        try:
            if hasattr(self, "hinting_cb") and hasattr(self.hinting_cb, "setSize"):
                self.hinting_cb.setSize(checkbox_px)
        except Exception:
            pass

    def _refresh_compact_metrics(self):
        if self.ui is None:
            return

        scale = self._font_scale()
        self._apply_compact_heights(scale)
        field_gap = max(6, int(round(8 * scale)))
        label_width = self._label_width()
        if hasattr(self, "tool_row"):
            self.tool_row.setContentsMargins(
                label_width + field_gap,
                int(round(-6 * scale)),
                0,
                max(2, int(round(2 * scale))),
            )
        for row in self._styled_rows.values():
            row.layout().setSpacing(field_gap)
        if hasattr(self, "_icon_group"):
            self._icon_group.setSpacing(max(3, int(round(4 * scale))))
        if "size" in self._styled_rows:
            self.ui.update_compact_field_row(
                self._styled_rows["size"],
                label_width=label_width,
                control_width=self._scale_control_width(),
            )
        if "font" in self._styled_rows:
            self.ui.update_compact_field_row(
                self._styled_rows["font"],
                label_width=label_width,
            )
            self.font_combo.setMinimumWidth(max(41, int(round(54 * scale))))
        if hasattr(self, "hint_widget"):
            self.ui.update_inline_checkbox_row(
                self.hint_widget,
                self._tr("no_hinting"),
                minimum=max(66, int(round(_HINT_ROW_MIN_WIDTH * scale))),
                maximum=max(113, int(round(_HINT_ROW_MAX_WIDTH * scale))),
                scale=scale,
            )
        if hasattr(self, "_footer_layout"):
            footer_margin = max(8, int(round(10 * scale)))
            self._footer_layout.setContentsMargins(
                footer_margin, 0, footer_margin, 0
            )
            self._footer_layout.setSpacing(max(6, int(round(8 * scale))))
        footer_btn_h = max(20, int(round(26 * scale)))
        if hasattr(self, "reset_btn"):
            self.reset_btn.setCompactHeight(footer_btn_h)
            self.reset_btn.setFixedWidth(
                self.ui.compact_footer_button_width(
                    self.reset_btn,
                    minimum=max(51, int(round(_RESET_BUTTON_WIDTH * scale))),
                    maximum=max(89, int(round(118 * scale))),
                )
            )
        if hasattr(self, "save_btn"):
            self.save_btn.setCompactHeight(footer_btn_h)
            self.save_btn.setFixedWidth(
                self.ui.compact_footer_button_width(
                    self.save_btn,
                    minimum=max(54, int(round(_SAVE_BUTTON_WIDTH * scale))),
                    maximum=max(84, int(round(112 * scale))),
                )
            )

        self.widget.setMinimumWidth(0)
        self.widget.setMinimumHeight(0)
        try:
            self.widget.updateGeometry()
            for layout in (
                self._main_layout,
                self._card_layout,
                self.widget.layout(),
            ):
                layout.invalidate()
                layout.activate()
        except Exception:
            pass
        hint_w = self.widget.minimumSizeHint().width()
        hint_h = self.widget.minimumSizeHint().height()
        min_width = max(_MIN_DOCK_WIDTH, hint_w)
        min_height = max(_DEFAULT_DOCK_HEIGHT, hint_h)
        self.widget.setMinimumWidth(min_width)
        self.widget.setMinimumHeight(min_height)
        try:
            if _DOCK is not None:
                _DOCK.setMinimumWidth(min_width)
                _DOCK.setMinimumHeight(min_height)
                if hasattr(_DOCK, "isFloating") and _DOCK.isFloating():
                    # Resize floating dock to fit content — grows when the
                    # font scales up, shrinks back when it scales down.
                    _DOCK.resize(min_width, min_height)
                    self.widget.resize(min_width, min_height)
        except Exception:
            pass

    def _refresh_own_panel_font(self, font):
        # Only the panel content; the dock and its title bar follow Painter's
        # own title font like every other dock.
        _refresh_widget_tree_font(self.widget, font)
        if self.ui is not None:
            self.widget.setStyleSheet(
                self._base_panel_stylesheet + "\n" + _build_panel_font_override(font)
            )
            self._refresh_compact_metrics()

def start_plugin():
    import substance_painter as sp

    global _DOCK, _PANEL, _STARTUP_SURFACE_READY, _STARTUP_SURFACE_PREPARING
    global _STARTUP_VISIBILITY_SETTLING, _STARTUP_PANEL_VISIBLE, _STARTUP_FIRST_RUN
    global _EXIT_GUARD, _MAIN_WINDOW
    _STARTUP_SURFACE_READY = False
    _STARTUP_SURFACE_PREPARING = False
    _EXIT_GUARD = _exit_guard.install()
    _MAIN_WINDOW = sp.ui.get_main_window()
    _PANEL = UiScalePanel()
    _STARTUP_FIRST_RUN = _PANEL.is_first_run()
    _STARTUP_PANEL_VISIBLE = _STARTUP_FIRST_RUN or _PANEL.panel_should_start_visible()
    _STARTUP_VISIBILITY_SETTLING = not _STARTUP_PANEL_VISIBLE
    _PANEL.widget.setUpdatesEnabled(False)
    _DOCK = sp.ui.add_dock_widget(_PANEL.widget)
    _DOCK.setObjectName("RizumUiFontDock")
    _DOCK.hide()
    _DOCK.setWindowTitle(_PANEL._tr("panel_title"))
    _connect_painter_events()
    _connect_floating_resize()
    _connect_dock_visibility()
    if _gui_ready_marked() or _host_window_visible():
        # Enabled from the Python menu: Painter is already up, so show the
        # panel now instead of waiting for the fallback timer.
        _finalize_startup_surface()
    else:
        _connect_gui_ready_refresh()
        # Handles enabling the plugin after Painter's one-shot GUI-ready event
        # has already fired. During cold startup the event wins this race.
        _PANEL.later(5000, _finalize_startup_surface)
    if _STARTUP_VISIBILITY_SETTLING:
        for delay in (0, 1000, 4000, 8000):
            _PANEL.later(
                delay,
                lambda final=delay == 8000: _enforce_startup_hidden(final),
            )

    sp.logging.info(_PANEL._tr("loaded"))


def close_plugin():
    import substance_painter as sp

    global _DOCK, _PANEL, _STARTUP_SURFACE_READY, _STARTUP_SURFACE_PREPARING
    global _STARTUP_VISIBILITY_SETTLING, _STARTUP_FIRST_RUN
    global _EXIT_GUARD, _MAIN_WINDOW
    _exit_guard.remove(_EXIT_GUARD)
    _EXIT_GUARD = None
    language = _PANEL.language if _PANEL is not None else _DEFAULT_LANGUAGE
    _STARTUP_SURFACE_READY = False
    _STARTUP_SURFACE_PREPARING = False
    _STARTUP_VISIBILITY_SETTLING = False
    _STARTUP_FIRST_RUN = False
    _disconnect_gui_ready_refresh()
    _disconnect_painter_events()
    if _is_qt_object_alive(_DOCK):
        _DOCK.topLevelChanged.disconnect(_on_dock_floating_changed)
        _DOCK.visibilityChanged.disconnect(_on_dock_visibility_changed)
        _DOCK.toggleViewAction().toggled.disconnect(_on_dock_toggle_requested)
    if _PANEL is not None:
        _PANEL.close()
        _PANEL = None
    if _DOCK is not None:
        sp.ui.delete_ui_element(_DOCK)
        _DOCK = None
    _MAIN_WINDOW = None
    sp.logging.info(_TEXT.get(language, _TEXT[_DEFAULT_LANGUAGE])["unloaded"])
def _connect_floating_resize():
    try:
        _DOCK.topLevelChanged.connect(_on_dock_floating_changed)
    except Exception:
        pass


def _on_dock_floating_changed(floating):
    if floating:
        _resize_floating_dock()


def _connect_dock_visibility():
    """Revert unsaved live preview when the panel is closed (hidden)."""
    try:
        _DOCK.visibilityChanged.connect(_on_dock_visibility_changed)
        _DOCK.toggleViewAction().toggled.connect(_on_dock_toggle_requested)
    except Exception:
        pass


def _connect_painter_events():
    """Tell the live font watch when Painter builds widgets without any input.

    A project that loads, a bake and an export keep Painter busy and end in
    new panels long after the click that started them; Painter rebuilds the
    Assets path bar while it reads its shelves; a script or another plugin
    changes the layer stack with no click at all.
    """
    import substance_painter as sp

    for kind, callback in (
        (sp.event.BusyStatusChanged, _on_painter_busy),
        (sp.event.ShelfCrawlingStarted, _on_shelf_crawling),
        (sp.event.ShelfCrawlingEnded, _on_shelf_crawling),
        (sp.event.ProjectEditionEntered, _on_painter_changed),
        (sp.event.ProjectEditionLeft, _on_painter_changed),
        (sp.event.LayerStacksModelDataChanged, _on_layer_stack_changed),
    ):
        sp.event.DISPATCHER.connect_strong(kind, callback)
        _PAINTER_EVENTS.append((kind, callback))
    # Painter is reading its shelves when it starts the plugins.
    _on_shelf_crawling(None)


def _disconnect_painter_events():
    import substance_painter as sp

    while _PAINTER_EVENTS:
        sp.event.DISPATCHER.disconnect(*_PAINTER_EVENTS.pop())


def _on_painter_busy(event):
    if _PANEL is not None:
        _PANEL.watch.hold("busy", event.busy)


def _on_shelf_crawling(_event):
    # Asked of the shelves instead of counted from the events: one that was
    # missed would leave the watch awake for good.
    import substance_painter as sp

    if _PANEL is not None:
        _PANEL.watch.hold(
            "shelves", any(shelf.is_crawling() for shelf in sp.resource.Shelves.all())
        )


def _on_painter_changed(_event):
    if _PANEL is not None:
        _PANEL.watch.wake()


def _on_layer_stack_changed(_event):
    """Painter changed its layers, perhaps with no input before it.

    A click on Painter's own buttons wakes the watch before the layer's row
    is built. A script or another plugin adds a layer with no click, and the
    row is already built and shown when Painter sends this (measured
    2026-11-14: such a row stayed at Painter's size). So when the watch was
    resting, the Layers panel is gone through once.
    """
    if _PANEL is None:
        return
    if _PANEL.watch.resting:
        _apply_to_layers_panel()
    _PANEL.watch.wake()


def _apply_to_layers_panel():
    from PySide6 import QtWidgets

    # By its name: the search must return nothing but Painter's own dock.
    dock = _MAIN_WINDOW.findChild(QtWidgets.QDockWidget, _LAYERS_DOCK)
    content = dock.widget() if dock is not None else None
    if content is None:
        return
    applier = _PANEL.session.applier
    applier.apply_to_widget(content)
    for widget in content.findChildren(QtWidgets.QWidget):
        applier.apply_to_widget(widget)


def _connect_gui_ready_refresh():
    """Reapply saved metrics after Painter finishes constructing its GUI."""
    import substance_painter as sp

    global _GUI_READY_CONNECTED
    if _GUI_READY_CONNECTED:
        return
    sp.event.DISPATCHER.connect_strong(
        sp.event.GraphicalUserInterfaceStarted,
        _on_gui_ready,
    )
    _GUI_READY_CONNECTED = True


def _disconnect_gui_ready_refresh():
    import substance_painter as sp

    global _GUI_READY_CONNECTED
    if not _GUI_READY_CONNECTED:
        return
    try:
        sp.event.DISPATCHER.disconnect(
            sp.event.GraphicalUserInterfaceStarted,
            _on_gui_ready,
        )
    except (KeyError, RuntimeError, ValueError):
        pass
    _GUI_READY_CONNECTED = False


def _on_gui_ready(_event):
    _mark_gui_ready()
    if _PANEL is None or not _is_qt_object_alive(_PANEL.widget):
        _disconnect_gui_ready_refresh()
        return
    # Run after the remaining GUI-started callbacks so Painter's final host
    # font and stylesheet cannot overwrite the restored component metrics.
    _PANEL.later(0, _finalize_startup_surface)
    _disconnect_gui_ready_refresh()


def _host_window_visible():
    try:
        import substance_painter as sp

        window = sp.ui.get_main_window()
        return window is not None and bool(window.isVisible())
    except Exception:
        return False


def _gui_ready_marked():
    if _PANEL is None:
        return False
    try:
        app = _PANEL.QtWidgets.QApplication.instance()
        return app is not None and bool(app.property(_GUI_READY_PROPERTY))
    except Exception:
        return False


def _mark_gui_ready():
    if _PANEL is None:
        return
    try:
        app = _PANEL.QtWidgets.QApplication.instance()
        if app is not None:
            app.setProperty(_GUI_READY_PROPERTY, True)
    except Exception:
        pass


def _finalize_startup_surface():
    """Lay out the floating dock off-screen before its first visible frame."""
    global _STARTUP_SURFACE_READY, _STARTUP_SURFACE_PREPARING
    if _STARTUP_SURFACE_READY or _STARTUP_SURFACE_PREPARING:
        return
    if _PANEL is None or _DOCK is None or not _is_qt_object_alive(_PANEL.widget):
        return

    _STARTUP_SURFACE_PREPARING = True
    try:
        _mark_gui_ready()
        _apply_saved_layout()
        if not _STARTUP_PANEL_VISIBLE:
            _PANEL.widget.setUpdatesEnabled(True)
            _STARTUP_SURFACE_READY = True
            _STARTUP_SURFACE_PREPARING = False
            _disconnect_gui_ready_refresh()
            return
        _DOCK.setWindowOpacity(0.0)
        _DOCK.show()
        _sync_startup_layout()
        _PANEL.later(0, _stabilize_startup_surface)
    except Exception:
        _STARTUP_SURFACE_PREPARING = False
        _PANEL.widget.setUpdatesEnabled(True)
        _DOCK.setWindowOpacity(1.0)
        raise


def _stabilize_startup_surface():
    if not _startup_surface_is_alive():
        return
    _sync_startup_layout()
    # QDockWidget restores floating geometry asynchronously after show().
    # Keep the transparent window alive through that host-side resize pass.
    _PANEL.later(300, _prepare_startup_reveal)


def _prepare_startup_reveal():
    if not _startup_surface_is_alive():
        return
    _sync_startup_layout()
    _PANEL.widget.setUpdatesEnabled(True)
    _PANEL.widget.repaint()
    _DOCK.update()
    # Give the hidden top-level backing store time to paint the children.
    # Revealing on the next event-loop turn can expose one blank dock frame.
    _PANEL.later(100, _commit_startup_reveal)


def _commit_startup_reveal():
    global _STARTUP_SURFACE_READY, _STARTUP_SURFACE_PREPARING
    if not _startup_surface_is_alive():
        return
    _DOCK.setWindowOpacity(1.0)
    _STARTUP_SURFACE_READY = True
    _STARTUP_SURFACE_PREPARING = False
    _disconnect_gui_ready_refresh()
    if _STARTUP_FIRST_RUN:
        _reveal_first_run_dock()


def _reveal_first_run_dock():
    """Bring the panel forward the first time the plugin is enabled.

    Painter may tab the new dock behind another one; on first run the user
    would see no change at all. Later runs follow the saved visibility.
    """
    global _STARTUP_FIRST_RUN
    _STARTUP_FIRST_RUN = False
    try:
        _DOCK.raise_()
        _DOCK.activateWindow()
    except Exception:
        pass
    if _PANEL is not None and _is_qt_object_alive(_PANEL.widget):
        _PANEL.save_panel_visibility(True)


def _startup_surface_is_alive():
    return (
        _STARTUP_SURFACE_PREPARING
        and _PANEL is not None
        and _DOCK is not None
        and _is_qt_object_alive(_PANEL.widget)
    )


def _enforce_startup_hidden(final=False):
    global _STARTUP_VISIBILITY_SETTLING
    if not _STARTUP_VISIBILITY_SETTLING:
        return
    if _PANEL is None or _DOCK is None or not _is_qt_object_alive(_PANEL.widget):
        _STARTUP_VISIBILITY_SETTLING = False
        return
    _DOCK.hide()
    _PANEL.widget.setUpdatesEnabled(True)
    if final:
        _STARTUP_VISIBILITY_SETTLING = False


def _apply_saved_layout():
    if _PANEL is None or not _is_qt_object_alive(_PANEL.widget):
        return
    _PANEL.apply_saved_if_needed()
    _sync_startup_layout()


def _sync_startup_layout():
    """Re-measure the dock after its saved font and floating state settle."""
    if _PANEL is None or not _is_qt_object_alive(_PANEL.widget):
        return
    _PANEL._refresh_compact_metrics()
    _resize_floating_dock()


def _on_dock_visibility_changed(visible):
    if _PANEL is None or not _is_qt_object_alive(_PANEL.widget):
        return

    # QDockWidget also emits visibilityChanged(False) when the dock is
    # tabbed behind another dock or the main window is minimized. Only an
    # explicit hide (close button, View menu, toggle action) marks the dock
    # hidden, and only that should discard the unsaved preview.
    if visible:
        closed = False
    else:
        try:
            closed = bool(_DOCK.isHidden())
        except Exception:
            closed = True
        if not closed:
            return

    if (
        _STARTUP_SURFACE_READY
        and not _STARTUP_SURFACE_PREPARING
        and not _STARTUP_VISIBILITY_SETTLING
    ):
        _PANEL.save_panel_visibility(visible)

    if closed:
        _PANEL._revert_to_saved()

def _on_dock_toggle_requested(visible):
    if (
        not _STARTUP_SURFACE_READY
        or _STARTUP_SURFACE_PREPARING
        or _STARTUP_VISIBILITY_SETTLING
    ):
        return
    if _PANEL is not None and _is_qt_object_alive(_PANEL.widget):
        _PANEL.save_panel_visibility(visible)


def _effective_dock_width():
    if _PANEL is not None and _is_qt_object_alive(_PANEL.widget):
        try:
            return max(_DEFAULT_DOCK_WIDTH, _PANEL.widget.minimumWidth())
        except Exception:
            pass
    return _DEFAULT_DOCK_WIDTH


def _effective_dock_height():
    if _PANEL is not None and _is_qt_object_alive(_PANEL.widget):
        try:
            return max(_DEFAULT_DOCK_HEIGHT, _PANEL.widget.minimumHeight())
        except Exception:
            pass
    return _DEFAULT_DOCK_HEIGHT


def _resize_floating_dock():
    if not _is_qt_object_alive(_DOCK):
        return
    try:
        if hasattr(_DOCK, "isFloating") and not _DOCK.isFloating():
            return
    except Exception:
        pass
    width = _effective_dock_width()
    height = _effective_dock_height()
    try:
        _DOCK.resize(width, height)
    except Exception:
        pass
    try:
        if _PANEL is not None and _is_qt_object_alive(_PANEL.widget):
            _PANEL.widget.resize(width, height)
    except Exception:
        pass
    try:
        if _PANEL is not None:
            _PANEL.later(0, _resize_floating_dock_later)
    except Exception:
        pass


def _resize_floating_dock_later():
    if not _is_qt_object_alive(_DOCK):
        return
    try:
        _DOCK.resize(_effective_dock_width(), _effective_dock_height())
    except Exception:
        pass


def _is_sibling_plugin_widget(widget):
    """True inside another Rizum plugin's panel or dialog.

    Those scale themselves from rizumUiFontScale, so a second pass here
    would compound it. Every Rizum root is named "Rizum..."; the dock a
    panel sits in is skipped so its Painter-drawn title bar still follows
    the host font.
    """
    dock_type = _dock_widget_type()
    node = widget
    for _ in range(16):
        if node is None:
            return False
        try:
            if not isinstance(node, dock_type) and node.objectName().startswith("Rizum"):
                return True
            node = node.parent()
        except Exception:
            return False
    return False


_DOCK_WIDGET_TYPE = None


def _dock_widget_type():
    global _DOCK_WIDGET_TYPE
    if _DOCK_WIDGET_TYPE is None:
        from PySide6 import QtWidgets

        _DOCK_WIDGET_TYPE = QtWidgets.QDockWidget
    return _DOCK_WIDGET_TYPE


def _set_widget_font(widget, font):
    """Give a widget its font and have it laid out and painted again."""
    if not _is_qt_object_alive(widget):
        return
    try:
        widget.setFont(font)
        widget.updateGeometry()
        widget.update()
    except Exception:
        pass


def _refresh_widget_tree_font(root, font):
    """Force the plugin's own panel widgets onto the preview font."""
    if not _is_qt_object_alive(root):
        return
    _set_widget_font(root, font)
    try:
        from PySide6 import QtWidgets

        children = root.findChildren(QtWidgets.QWidget)
    except Exception:
        children = []
    for child in children:
        _set_widget_font(child, font)


def _is_qt_object_alive(obj):
    if obj is None:
        return False
    try:
        return _shiboken.isValid(obj)
    except Exception:
        try:
            obj.objectName()
        except RuntimeError:
            return False
        except Exception:
            return False
        return True


def _build_panel_font_override(font):
    family = font.family().replace('"', '\\"')
    point_size = font.pointSizeF()
    if point_size <= 0:
        point_size = float(font.pointSize())
    if point_size <= 0:
        point_size = 11.0
    label_size = point_size
    hint_size = max(7.0, point_size * 11.0 / 13.0)
    button_size = max(7.0, point_size * 12.0 / 13.0)
    return f"""
QWidget#RizumSurface,
QWidget#RizumSurface *,
QWidget#RizumUiFontDockSurface,
QWidget#RizumUiFontDockSurface *,
QMenu#RizumPopupMenu {{
    font-family: "{family}", Arial, sans-serif;
}}

QLabel#RizumFieldLabel,
QLabel#RizumMockText {{
    font-family: "{family}", Arial, sans-serif;
    font-size: {label_size:.2f}pt;
}}

QLabel#RizumHintLabel,
QMenu#RizumPopupMenu,
QPushButton[variant="dialog-secondary"],
QPushButton[variant="dialog-primary"] {{
    font-family: "{family}", Arial, sans-serif;
}}

QLabel#RizumHintLabel {{
    font-size: {hint_size:.2f}pt;
}}

QPushButton[variant="dialog-secondary"],
QPushButton[variant="dialog-primary"] {{
    font-size: {button_size:.2f}pt;
}}
"""


def _fallback_icon_button(QtCore, QtGui, QtWidgets, icon_name, text, tooltip):
    button = QtWidgets.QPushButton()
    icon_path = Path(__file__).resolve().parent / "icons" / icon_name
    if icon_path.exists():
        button.setIcon(QtGui.QIcon(str(icon_path)))
        button.setIconSize(QtCore.QSize(14, 14))
        button.setFixedSize(26, 26)
    else:
        button.setText(text)
        button.setFixedSize(64 if len(text) > 2 else 24, 20)
    button.setToolTip(tooltip)
    return button
