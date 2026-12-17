"""macOS menu bar icon with state indicators."""

import logging
from enum import Enum, auto
from pathlib import Path

import AppKit
import Foundation
import objc

logger = logging.getLogger(__name__)


class State(Enum):
    IDLE = auto()
    CONNECTING = auto()
    LISTENING = auto()
    TRANSCRIBING = auto()


def _rgb(r, g, b):
    return AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
        r / 255, g / 255, b / 255, 1.0
    )


_ICON_SVG = str(Path(__file__).parent / "static" / "icon.svg")

_STATE_LABELS = {
    State.IDLE: "Idle",
    State.CONNECTING: "Connecting mic…",
    State.LISTENING: "Listening…",
    State.TRANSCRIBING: "Transcribing…",
}

_BARS = " ▁▂▃▄▅▆▇"
_SPINNER = "◐◓◑◒"


def _load_parrot_icon(color=None, size=18.0):
    """Load the parrot SVG icon, optionally tinted."""
    base = AppKit.NSImage.alloc().initWithContentsOfFile_(_ICON_SVG)
    if base is None:
        return None

    target = AppKit.NSMakeSize(size, size)
    result = AppKit.NSImage.alloc().initWithSize_(target)
    result.lockFocus()

    src = base.size()
    base.drawInRect_fromRect_operation_fraction_(
        AppKit.NSMakeRect(0, 0, size, size),
        AppKit.NSMakeRect(0, 0, src.width, src.height),
        AppKit.NSCompositeSourceOver,
        1.0,
    )
    if color is not None:
        color.set()
        AppKit.NSRectFillUsingOperation(
            AppKit.NSMakeRect(0, 0, size, size),
            AppKit.NSCompositeSourceAtop,
        )

    result.unlockFocus()
    result.setTemplate_(color is None)
    return result


def _tinted_sf_symbol(name, color, size=16.0):
    """Load an SF Symbol tinted to the given color."""
    base = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
        name, None
    )
    if base is None:
        return None

    cfg = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(
        size, AppKit.NSFontWeightRegular
    )
    sized = base.imageWithSymbolConfiguration_(cfg) or base

    sz = sized.size()
    result = AppKit.NSImage.alloc().initWithSize_(sz)
    result.lockFocus()
    color.set()
    rect = AppKit.NSMakeRect(0, 0, sz.width, sz.height)
    sized.drawInRect_fromRect_operation_fraction_(
        rect, rect, AppKit.NSCompositeSourceOver, 1.0
    )
    AppKit.NSRectFillUsingOperation(rect, AppKit.NSCompositeSourceAtop)
    result.unlockFocus()
    result.setTemplate_(False)
    return result


class MenuBar(AppKit.NSObject):
    """Manages a menu bar status item that reflects recording state."""

    def init(self):
        self = objc.super(MenuBar, self).init()  # noqa: PLW0642 - PyObjC init idiom
        if self is None:
            return None
        self._on_quit = None
        self._level_callback = None
        self._mic_ready_callback = None
        self._on_select_mic = None
        self._list_mics = None
        self._level_timer = None
        self._spinner_idx = 0
        self._state = State.IDLE
        self._status_item = None
        self._menu = None
        self._mic_submenu = None
        self._periodic_callbacks: list = []
        return self

    @objc.python_method
    def set_on_quit(self, cb):
        self._on_quit = cb

    @objc.python_method
    def set_level_callback(self, cb):
        self._level_callback = cb

    @objc.python_method
    def set_mic_ready_callback(self, cb):
        self._mic_ready_callback = cb

    @objc.python_method
    def set_mic_callbacks(self, list_mics, on_select):
        """Set callbacks for mic device menu: list_mics() -> list[dict], on_select(device_id)."""
        self._list_mics = list_mics
        self._on_select_mic = on_select

    @objc.python_method
    def add_periodic_callback(self, cb):
        """Register a callback to run on every periodic timer tick."""
        self._periodic_callbacks.append(cb)

    @objc.python_method
    def setup(self):
        """Create the status item. Must be called on the main thread."""
        status_bar = AppKit.NSStatusBar.systemStatusBar()
        self._status_item = status_bar.statusItemWithLength_(
            AppKit.NSVariableStatusItemLength
        )

        self._menu = AppKit.NSMenu.alloc().init()

        state_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Idle", None, ""
        )
        state_item.setEnabled_(False)
        state_item.setTag_(100)
        self._menu.addItem_(state_item)

        self._menu.addItem_(AppKit.NSMenuItem.separatorItem())

        copy_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Copy last transcription", "copyLast:", "c"
        )
        copy_item.setTarget_(self)
        self._menu.addItem_(copy_item)

        dashboard_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Dashboard…", "openDashboard:", "d"
        )
        dashboard_item.setTarget_(self)
        self._menu.addItem_(dashboard_item)

        settings_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Settings…", "openSettings:", ","
        )
        settings_item.setTarget_(self)
        self._menu.addItem_(settings_item)

        # Microphone submenu
        mic_menu_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Microphone", None, ""
        )
        self._mic_submenu = AppKit.NSMenu.alloc().init()
        mic_menu_item.setSubmenu_(self._mic_submenu)
        self._menu.addItem_(mic_menu_item)

        self._menu.addItem_(AppKit.NSMenuItem.separatorItem())

        # Rebuild mic list when menu opens
        self._menu.setDelegate_(self)

        quit_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Quit wordbird", "quit:", "q"
        )
        quit_item.setTarget_(self)
        self._menu.addItem_(quit_item)

        self._status_item.setMenu_(self._menu)
        self._apply_state(State.IDLE)

    @objc.python_method
    def set_state(self, state: State):
        """Update the menu bar icon. Safe to call from any thread."""
        self._state = state
        self.performSelectorOnMainThread_withObject_waitUntilDone_(
            "applyState:", Foundation.NSNumber.numberWithInt_(state.value), False
        )

    def applyState_(self, state_number):
        state = State(state_number.intValue())
        self._apply_state(state)

    @objc.python_method
    def _apply_state(self, state: State):
        button = self._status_item.button()

        icons = {
            State.IDLE: lambda: _load_parrot_icon(),
            State.CONNECTING: lambda: _load_parrot_icon(color=_rgb(255, 204, 0)),
            State.LISTENING: lambda: _load_parrot_icon(color=_rgb(255, 56, 60)),
            State.TRANSCRIBING: lambda: _tinted_sf_symbol(
                "sparkles", _rgb(255, 204, 0)
            ),
        }
        image = icons.get(state, lambda: None)()
        button.setImage_(image)

        if state in (State.LISTENING, State.CONNECTING):
            self._spinner_idx = 0
            self._start_level_timer()
        else:
            self._stop_level_timer()
            button.setTitle_("")

        state_item = self._menu.itemWithTag_(100)
        if state_item is not None:
            state_item.setTitle_(_STATE_LABELS[state])

    @objc.python_method
    def _start_level_timer(self):
        if self._level_timer is not None:
            return
        self._level_timer = Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.1, self, "updateLevel:", None, True
        )

    @objc.python_method
    def _stop_level_timer(self):
        if self._level_timer is not None:
            self._level_timer.invalidate()
            self._level_timer = None

    def updateLevel_(self, timer):
        if self._state not in (State.LISTENING, State.CONNECTING):
            return

        button = self._status_item.button()
        mic_ready = self._mic_ready_callback() if self._mic_ready_callback else True

        if not mic_ready:
            image = _load_parrot_icon(color=_rgb(255, 204, 0))
            if image:
                button.setImage_(image)
            char = _SPINNER[self._spinner_idx % len(_SPINNER)]
            self._spinner_idx += 1
            color = _rgb(255, 204, 0)
        else:
            if self._state != State.LISTENING:
                self._apply_state(State.LISTENING)
            image = _load_parrot_icon(color=_rgb(255, 56, 60))
            if image:
                button.setImage_(image)
            level = self._level_callback() if self._level_callback else 0
            idx = min(int(level * (len(_BARS) - 1)), len(_BARS) - 1)
            char = _BARS[idx]
            color = _rgb(255, 56, 60)

        attr_str = AppKit.NSAttributedString.alloc().initWithString_attributes_(
            f" {char}",
            {
                AppKit.NSFontAttributeName: AppKit.NSFont.monospacedSystemFontOfSize_weight_(
                    12, AppKit.NSFontWeightRegular
                ),
                AppKit.NSForegroundColorAttributeName: color,
            },
        )
        button.setAttributedTitle_(attr_str)

    def periodicTick_(self, timer):
        """Generic periodic timer callback — runs all registered callbacks."""
        for cb in self._periodic_callbacks:
            cb()

    def menuNeedsUpdate_(self, menu):
        """NSMenuDelegate: rebuild the mic submenu when the menu opens."""
        if self._mic_submenu is None or self._list_mics is None:
            return
        self._mic_submenu.removeAllItems()
        try:
            devices, selected_id = self._list_mics()
        except Exception:
            logger.debug("Failed to list microphones", exc_info=True)
            devices, selected_id = [], None

        if not devices:
            item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "No input devices", None, ""
            )
            item.setEnabled_(False)
            self._mic_submenu.addItem_(item)
            return

        # "System Default" option — star indicates it adapts to OS settings
        default_name = next((d["name"] for d in devices if d["is_default"]), "unknown")
        default_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            f"System Default ({default_name}) ★", "selectMic:", ""
        )
        default_item.setTarget_(self)
        default_item.setTag_(-1)
        if selected_id is None:
            default_item.setState_(AppKit.NSOnState)
        self._mic_submenu.addItem_(default_item)
        self._mic_submenu.addItem_(AppKit.NSMenuItem.separatorItem())

        for dev in devices:
            item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                dev["name"], "selectMic:", ""
            )
            item.setTarget_(self)
            item.setTag_(dev["id"])
            if selected_id == dev["id"]:
                item.setState_(AppKit.NSOnState)
            self._mic_submenu.addItem_(item)

    def selectMic_(self, sender):
        """Handle mic selection from submenu — persist to config."""
        device_id = sender.tag()
        if device_id == -1:
            device_id = None
        if self._on_select_mic:
            self._on_select_mic(device_id)

        # Persist: store device name (not ID, since IDs change)
        import sounddevice as sd
        import tomli_w

        from wordbird.config import CONFIG_PATH, load_config

        try:
            cfg = load_config()
            if device_id is not None:
                cfg["mic_device"] = sd.query_devices(device_id)["name"]
            else:
                cfg.pop("mic_device", None)
            with CONFIG_PATH.open("wb") as f:
                tomli_w.dump(cfg, f)
        except (OSError, ValueError, sd.PortAudioError) as e:
            print(f"   ⚠️  Failed to save microphone choice: {e}")

    def copyLast_(self, sender):
        from wordbird.server.history import recent

        rows = recent(limit=1)
        if rows:
            text = rows[0].get("fixed_text") or rows[0].get("raw_text", "")
            pb = AppKit.NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(text, AppKit.NSPasteboardTypeString)

    def openDashboard_(self, sender):
        from wordbird.server.server import open_dashboard

        open_dashboard()

    def openSettings_(self, sender):
        from wordbird.server.server import open_dashboard

        open_dashboard(hash="settings")

    def quit_(self, sender):
        if self._on_quit:
            self._on_quit()
        AppKit.NSApplication.sharedApplication().terminate_(None)
