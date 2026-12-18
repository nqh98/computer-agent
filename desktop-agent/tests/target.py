#!/usr/bin/env python3
"""Test target for the desktop-agent e2e test: a fullscreen magenta window on one monitor that
logs every click, scroll, key and text change it receives, as JSON lines.

    target.py LOG_FILE [CONNECTOR]

It closes by itself after two minutes, in case the test dies.
"""
import json
import sys
import time

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

LOG, CONNECTOR = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else '')
CSS = """
window.e2e { background: #ff00ff; }
window.e2e entry { font-size: 22px; min-height: 44px; background: white; color: black; }
window.e2e label { color: white; font-size: 18px; }
"""


def log(kind, **fields):
    with open(LOG, 'a', encoding='utf-8') as file:
        file.write(json.dumps({'t': time.time(), 'kind': kind, **fields}, ensure_ascii=False) + '\n')


def on_activate(app):
    provider = Gtk.CssProvider()
    provider.load_from_string(CSS)
    Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                              Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    window = Gtk.ApplicationWindow(application=app, title='desktop-agent e2e')
    window.add_css_class('e2e')
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=60, margin_start=60)
    box.set_halign(Gtk.Align.START)
    box.set_valign(Gtk.Align.START)
    box.append(Gtk.Label(label='desktop-agent e2e test: input here is synthetic. Closes by itself.'))
    entry = Gtk.Entry(width_chars=40)
    entry.connect('changed', lambda e: log('text', text=e.get_text()))
    box.append(entry)
    window.set_child(box)

    clicks = Gtk.GestureClick(button=0)
    clicks.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    clicks.connect('pressed', lambda g, n, x, y: log('press', button=g.get_current_button(), n=n, x=x, y=y))
    window.add_controller(clicks)

    clicks.connect('released', lambda g, n, x, y: log('release', button=g.get_current_button(), n=n, x=x, y=y))

    # PyGObject cannot hand over raw GdkEvents (EventControllerLegacy gives None): use the
    # specific controllers.
    scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
    scroll.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    scroll.connect('scroll', lambda c, dx, dy: log('scroll', dx=dx, dy=dy, unit=c.get_unit().value_nick) or False)
    window.add_controller(scroll)

    keys = Gtk.EventControllerKey()
    keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    keys.connect('key-pressed', lambda c, keyval, code, state: log('key', name=Gdk.keyval_name(keyval),
                                                                   state=int(state)) or False)
    window.add_controller(keys)

    drag = Gtk.GestureDrag()
    drag.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    drag.connect('drag-begin', lambda g, x, y: log('drag-begin', x=x, y=y))

    def on_drag_end(gesture, dx, dy):
        _ok, x, y = gesture.get_start_point()
        log('drag-end', x=x + dx, y=y + dy)

    def on_drag_update(gesture, dx, dy):
        _ok, x, y = gesture.get_start_point()
        log('drag-move', x=x + dx, y=y + dy)

    drag.connect('drag-update', on_drag_update)
    drag.connect('drag-end', on_drag_end)
    window.add_controller(drag)

    def report_layout():
        ok, bounds = entry.compute_bounds(window)
        if not ok or window.get_width() == 0:
            return True
        log('layout', entry=[bounds.get_x(), bounds.get_y(), bounds.get_width(), bounds.get_height()],
            window=[window.get_width(), window.get_height()], connector=CONNECTOR)
        return False

    monitors = Gdk.Display.get_default().get_monitors()
    target = next((monitors.get_item(i) for i in range(monitors.get_n_items())
                   if monitors.get_item(i).get_connector() == CONNECTOR), None)
    if target:
        window.fullscreen_on_monitor(target)
    else:
        window.fullscreen()
    window.present()
    GLib.timeout_add(700, report_layout)
    GLib.timeout_add_seconds(120, app.quit)


# NON_UNIQUE: a window left over from an earlier run must not take this run over.
app = Gtk.Application(application_id='io.github.nqh98.DesktopAgentE2E', flags=Gio.ApplicationFlags.NON_UNIQUE)
app.connect('activate', on_activate)
app.run([])
