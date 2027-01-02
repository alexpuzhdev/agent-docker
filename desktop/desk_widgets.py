"""GTK presentation primitives for the conversation and its optional panes."""

from functools import lru_cache
import os

from widgets import Gdk, GdkPixbuf, GLib, Gtk, HERE, Pango, box, button, label, put, scrolled, style


# Small monochrome line drawings. No icon font or optional icon pack required.
PATHS = {
    "sidebar": "M5 4H19Q21 4 21 6V18Q21 20 19 20H5Q3 20 3 18V6Q3 4 5 4Z M9 4V20",
    "inspector": "M5 4H19Q21 4 21 6V18Q21 20 19 20H5Q3 20 3 18V6Q3 4 5 4Z M15 4V20",
    "new": "M13 5H5Q3 5 3 7V19Q3 21 5 21H17Q19 21 19 19V11 M10 11L18.5 2.5L21.5 5.5L13 14L9 15Z",
    "search": "M18 10.6A7.4 7.4 0 1 1 3.2 10.6A7.4 7.4 0 1 1 18 10.6Z M16 16L21 21",
    "folder": "M5 5H10L12.5 8H19Q21 8 21 10V17.5Q21 19.5 19 19.5H5Q3 19.5 3 17.5V7Q3 5 5 5Z",
    "branch": "M6 17V7 M6 17C6 10 18 15 18 7 M8.5 5A2.5 2.5 0 1 1 3.5 5A2.5 2.5 0 1 1 8.5 5Z "
              "M8.5 19A2.5 2.5 0 1 1 3.5 19A2.5 2.5 0 1 1 8.5 19Z "
              "M20.5 5A2.5 2.5 0 1 1 15.5 5A2.5 2.5 0 1 1 20.5 5Z",
    "file": "M6 3H14L19 8V21H5V3Z M14 3V9H19 M9 13H15M9 17H13",
    "terminal": "M5 4H19Q21 4 21 6V18Q21 20 19 20H5Q3 20 3 18V6Q3 4 5 4Z M7 9L10 12L7 15M13 15H17",
    "code": "M7 7L2 12L7 17 M17 7L22 12L17 17 M14 4L10 20",
    "changes": "M5 7H15 M10 2V12 M9 18H20",
    "tasks": "M3 7L5 9L9 4 M12 7H21 M3 17L5 19L9 14 M12 17H21",
    "bot": "M4 5Q12 1 20 5Q23 10 20 16Q16 19 10 18L4 21V16Q1 11 4 5Z M8 10V12 M12 8V14 M16 10V12",
    "context": "M20.5 12A8.5 8.5 0 1 1 12 3.5V12Z M15 3A8 8 0 0 1 21 9H15Z",
    "plus": "M5 12H19 M12 5V19",
    "down": "M6 9L12 15L18 9",
    "right": "M9 6L15 12L9 18",
    "close": "M6 6L18 18 M18 6L6 18",
    "send": "M12 20V4 M5 11L12 4L19 11",
    "stop": "M6 6H18V18H6Z",
    "save": "M6 3H18V21L12 17L6 21Z",
    "back": "M20 12H4 M11 5L4 12L11 19",
    "refresh": "M20 9A8.5 8.5 0 1 0 20 15M20 4V9H15",
    "key": "M2 5H22V19H2Z M6 9H6.1 M10 9H10.1 M14 9H14.1 M18 9H18.1 M7 12H7.1 M12 12H12.1 M17 12H17.1 M8 15H16",
    "sun": "M16 12A4 4 0 1 1 8 12A4 4 0 0 1 16 12Z M12 2V4M12 20V22M2 12H4M20 12H22 "
           "M5 5L6.4 6.4M17.6 17.6L19 19M5 19L6.4 17.6M17.6 6.4L19 5",
    "moon": "M20.5 14A9 9 0 0 1 10 3.5A9 9 0 1 0 20.5 14Z",
    "dot": "M17 12A5 5 0 1 1 7 12A5 5 0 1 1 17 12Z",
    "ring": "M19 12A7 7 0 1 1 5 12A7 7 0 1 1 19 12Z",
    "waiting": "M20 12A8 8 0 1 1 4 12A8 8 0 1 1 20 12Z M12 7V12L15 14",
    "running": "M17 18A8 8 0 1 1 19 8 M20 12V12.5",
    "check": "M4 12L9 17L20 6",
    "warn": "M12 4L22 20H2Z M12 10V13 M12 16V16.3",
    "copy": "M8 8H20V21H8Z M15 5V3H3V16H5",
}


@lru_cache(maxsize=256)
def _drawing(name, size, color):
    fill = color if name in ("dot", "stop") else "none"
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 24 24">'
           f'<path fill="{fill}" stroke="{color}" stroke-width="1.75" stroke-linejoin="round" '
           f'stroke-linecap="round" d="{PATHS[name]}"/></svg>')
    loader = GdkPixbuf.PixbufLoader.new_with_type("svg")
    loader.write(svg.encode())
    loader.close()
    return loader.get_pixbuf()


def icon(name, size=16, css="glyph"):
    item = style(Gtk.Image(), css)

    def update(widget, *_args):
        rgba = widget.get_style_context().get_color(widget.get_state_flags())
        tint = "#" + "".join(f"{round(v * 255):02x}" for v in (rgba.red, rgba.green, rgba.blue))
        if tint != widget.tint:
            widget.tint = tint
            widget.set_from_pixbuf(_drawing(name, size, tint))

    item.tint = ""
    item.connect("style-updated", update)
    item.connect("state-flags-changed", update)
    update(item)
    return item


def clear(parent):
    for child in parent.get_children():
        child.destroy()


def compact(text, css="body"):
    item = label(text, css)
    item.set_max_width_chars(1)
    item.set_ellipsize(Pango.EllipsizeMode.END)
    item.set_tooltip_text(text)
    return item


def action(name, fn, css="ghost", hint=None, symbol=None, *, modal=False, size=16,
           icon_only=False):
    def invoke():
        if not modal:
            return fn()

        def show():
            if item.get_mapped() and item.get_sensitive():
                fn()
            return False
        GLib.idle_add(show)

    item = button("" if icon_only else name, invoke, css, hint or (name if icon_only else None))
    if symbol:
        image = icon(symbol, size)
        if not icon_only:
            image.set_margin_end(4)
        item.set_image(image)
        item.set_always_show_image(True)
    if icon_only:
        item.get_accessible().set_name(name)
    return item


def tool(name, fn, glyph, hint=None, css="tool", size=17, *, modal=False):
    return action(name, fn, css, hint, glyph, icon_only=True, size=size, modal=modal)


def selectable(text, css="body"):
    item = label(text, css, wrap=True)
    item.set_selectable(True)
    return item


def line(parent, title, value, css="body"):
    row = put(parent, box(10, row=True))
    put(row, label(title, "muted"))
    end = put(row, compact(value, css), True)
    end.set_xalign(1)
    return end


def painted(widget, css, active):
    context = widget.get_style_context()
    (context.add_class if active else context.remove_class)(css)


class Column(Gtk.Bin):
    """Keep a readable measure without imposing that width on the parent pane."""

    def __init__(self, child, limit=752, *, right=False):
        super().__init__()
        self.limit = limit
        self.right = right
        self.set_has_window(False)
        self.add(child)

    def do_get_preferred_width(self):
        return 1, self.limit

    def _width(self, width):
        if not self.right:
            return min(width, self.limit)
        child = self.get_child()
        if not child:
            return 1
        return max(1, min(int(width * .84), self.limit, child.get_preferred_width().natural_width))

    def do_get_preferred_height_for_width(self, width):
        child = self.get_child()
        if not child:
            return 0, 0
        return child.get_preferred_height_for_width(self._width(width))

    def do_size_allocate(self, area):
        self.set_allocation(area)
        child = self.get_child()
        if child is not None and child.get_visible():
            width = self._width(area.width)
            dest = Gdk.Rectangle()
            dest.x = area.x + (area.width - width) // (1 if self.right else 2)
            dest.y, dest.width, dest.height = area.y, width, area.height
            child.size_allocate(dest)


def dialog(parent, title, accept, explanation, preview=None):
    dlg = Gtk.Dialog(title=title, transient_for=parent, modal=True, destroy_with_parent=True)
    style(dlg, "desk")
    dlg.set_default_size(628, -1)
    cancel = dlg.add_button("Отмена", Gtk.ResponseType.CANCEL)
    style(dlg.add_button(accept, Gtk.ResponseType.OK), "primary")
    body = box(12, pad=20)
    dlg.get_content_area().add(body)
    put(body, label(title, "title", wrap=True))
    put(body, label(explanation, wrap=True))
    if preview is not None:
        text = selectable(preview, "identity")
        text.set_valign(Gtk.Align.START)
        put(body, scrolled(text, 150), True)
    dlg.show_all()
    cancel.grab_focus()
    ok = dlg.run() == Gtk.ResponseType.OK
    dlg.destroy()
    return ok


PALETTE = {
    "bg": ("#ffffff", "#1c1c20"), "rail": ("#f6f6f7", "#17171a"),
    "surface": ("#f4f4f6", "#2a2a30"), "hover": ("#ececef", "#323238"),
    "stroke": ("#e4e4e9", "#36363d"), "line": ("#d4d4db", "#494952"),
    "fg": ("#202025", "#f1f1f3"), "sub": ("#55565e", "#c4c4ce"),
    "hint": ("#696a75", "#a7a7b3"), "muted": ("#9697a1", "#828290"),
    "brand": ("#6048bc", "#b6a7ff"), "chosen": ("#e7e6eb", "#303036"),
    "accent": ("#f0edfc", "#332d4a"), "plus": ("#18734c", "#7bd6a2"),
    "minus": ("#bb3745", "#ff929d"), "gold": ("#96620f", "#efbd73"),
    "blue": ("#346cbe", "#86bbff"), "input": ("#ffffff", "#242429"),
    "added": ("#e0f5e9", "#18372b"), "removed": ("#fde6e9", "#49262e"),
}
_provider = None
_dark = False


def tint(key):
    return PALETTE[key][_dark]


def theme(dark=None):
    global _provider, _dark
    if dark is None:
        if _provider:
            return _dark
        settings = Gtk.Settings.get_default()
        dark = (settings.get_property("gtk-application-prefer-dark-theme") or
                "dark" in (os.getenv("GTK_THEME") or settings.get_property("gtk-theme-name") or "").lower())
    _dark = bool(dark)
    colors = "".join(f"@define-color atr_{name} {tint(name)};\n" for name in PALETTE)
    if not _provider:
        _provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), _provider,
                                                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
    _provider.load_from_data((colors + (HERE / "desk.css").read_text(encoding="utf-8")).encode())
    return _dark
