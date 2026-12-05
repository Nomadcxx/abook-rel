"""abook.link styling for the desktop uploader.

Colours are the forum's dark tokens (alpha/extensions/abook-theme/less/tokens.less)
and the controls follow its buttons and form fields: a 6 px radius, a filled
amber primary, quiet bordered secondaries and a cyan focus ring. Tk 8.6 images
carry no alpha channel, so the rounded shapes are rasterised here with their
anti-aliased edges blended into the surface each one sits on.
"""

from __future__ import annotations

import math
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from tkinter import ttk

C = {
    "paper": "#11171d", "masthead": "#141c24", "paper2": "#182028", "paper3": "#202b36",
    "ink": "#eef3f7", "ink2": "#c8d3dc", "muted": "#98a9b7", "rule": "#2a3642",
    "link": "#70c9ed", "signal": "#e6b45a", "signal_hover": "#f0c574", "on_signal": "#11171d",
    "good": "#52c986", "error": "#f0746c",
}
BODY = ("Public Sans", "Inter", "Segoe UI", "Noto Sans", "DejaVu Sans")
DISPLAY = ("Instrument Sans",) + BODY
WORDMARK = ("Literata", "Georgia", "Noto Serif", "DejaVu Serif")
ASSETS = Path(__file__).with_name("assets")


def _rgb(colour: str) -> tuple[int, ...]:
    return tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))


def _box(x, y, left, top, right, bottom, radius):
    """Signed distance from (x, y) to a rounded rectangle; negative inside."""
    qx = abs(x - (left + right) / 2) - (right - left) / 2 + radius
    qy = abs(y - (top + bottom) / 2) - (bottom - top) / 2 + radius
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - radius


def _segment(x, y, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(x - ax - t * dx, y - ay - t * dy)


def _render(width: int, height: int, background: str, layers) -> tk.PhotoImage:
    """Paint (colour, distance) layers in order, each covering where its distance is below zero."""
    layers = [(_rgb(colour), distance) for colour, distance in layers]
    rows = []
    for j in range(height):
        row = []
        for i in range(width):
            pixel = _rgb(background)
            for colour, distance in layers:
                cover = min(1.0, max(0.0, 0.5 - distance(i + 0.5, j + 0.5)))
                if cover:
                    pixel = tuple(c * cover + p * (1 - cover) for c, p in zip(colour, pixel))
            row.append("#%02x%02x%02x" % tuple(round(v) for v in pixel))
        rows.append("{" + " ".join(row) + "}")
    image = tk.PhotoImage(width=width, height=height)
    image.put(" ".join(rows))
    return image


class Theme:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96)
        self.images: list[tk.PhotoImage] = []  # Tk drops images Python no longer references
        self.style = ttk.Style(root)
        self.style.theme_use("clam")
        self._fonts()
        self._options()
        self._buttons()
        self._fields()
        self._radios()
        self._lists()
        self._labels()
        self.steps = self._step_icons()
        logo = ASSETS / "logo-mark.png"
        if logo.exists():
            root.iconphoto(True, self._keep(tk.PhotoImage(file=str(logo))))
        self.logo = self._keep(tk.PhotoImage(file=str(ASSETS / "logo-42.png"))) if (ASSETS / "logo-42.png").exists() else None

    def px(self, n: float) -> int:
        return max(1, round(n * self.scale))

    def _keep(self, image: tk.PhotoImage) -> tk.PhotoImage:
        self.images.append(image)
        return image

    def rule(self, parent: tk.Misc, colour: str = "rule", **options) -> tk.Frame:
        """A 1 px line; give it a width or let the grid stretch it."""
        return tk.Frame(parent, **{"height": 1, "width": 1, "background": C[colour], "highlightthickness": 0, "borderwidth": 0, **options})

    # fonts and the option database (classic Tk widgets, dialogs and menus)

    def _fonts(self):
        families = set(tkfont.families(self.root))
        default = tkfont.nametofont("TkDefaultFont").actual("family")
        pick = lambda names: next((n for n in names if n in families), default)
        body, display, wordmark = pick(BODY), pick(DISPLAY), pick(WORDMARK)
        size = lambda n: -self.px(n)  # negative sizes are pixels
        self.fonts = {
            "body": tkfont.Font(self.root, family=body, size=size(14)),
            "strong": tkfont.Font(self.root, family=body, size=size(14), weight="bold"),
            "small": tkfont.Font(self.root, family=body, size=size(13)),
            "head": tkfont.Font(self.root, family=body, size=size(12), weight="bold"),
            "title": tkfont.Font(self.root, family=display, size=size(24), weight="bold"),
            "wordmark": tkfont.Font(self.root, family=wordmark, size=size(21), weight="bold"),
        }
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
            tkfont.nametofont(name).configure(family=body, size=size(14))

    def _options(self):
        add = self.root.option_add
        for pattern, value in (
            ("*Background", C["paper"]), ("*Foreground", C["ink2"]), ("*selectBackground", C["paper3"]),
            ("*selectForeground", C["ink"]), ("*insertBackground", C["ink"]), ("*highlightColor", C["link"]),
            ("*highlightBackground", C["rule"]), ("*activeBackground", C["paper3"]), ("*activeForeground", C["ink"]),
            ("*Menu.background", C["masthead"]), ("*Menu.relief", "flat"), ("*Menu.borderWidth", 0),
            ("*TCombobox*Listbox.background", C["paper2"]), ("*TCombobox*Listbox.foreground", C["ink"]),
            ("*TCombobox*Listbox.selectBackground", C["paper3"]), ("*TCombobox*Listbox.borderWidth", 0),
            ("*TButton.cursor", "hand2"), ("*TRadiobutton.cursor", "hand2"), ("*TCombobox.cursor", "hand2"),
        ):
            add(pattern, value)
        self.root.configure(background=C["paper"])
        self.style.configure(".", background=C["paper"], foreground=C["ink2"], bordercolor=C["rule"],
                             troughcolor=C["paper"], focuscolor=C["link"], font="TkDefaultFont",
                             selectbackground=C["paper3"], selectforeground=C["ink"], insertcolor=C["ink"])

    # controls

    def _control(self, background, fill, border, ring=False, margin=0, radius=6):
        """A 9-slice rounded box; the margin leaves room for the 2 px focus ring and its 2 px gap."""
        m, r, line = self.px(margin), self.px(radius), self.px(1)
        size = 2 * (m + r) + 4
        outer = lambda x, y: _box(x, y, 0, 0, size, size, r + m)
        body = lambda x, y: _box(x, y, m, m, size - m, size - m, r)
        layers = [(C["link"], outer), (background, lambda x, y: outer(x, y) + self.px(2))] if ring else []
        layers += [(border, body), (fill, lambda x, y: body(x, y) + line)]
        return self._keep(_render(size, size, background, layers)), m + r + 1

    def _button(self, name, background, normal, hover, disabled, padding):
        """normal, hover, disabled are (fill, border) pairs; focus adds the ring to normal or hover."""
        images = {}
        for state, (fill, border), ring in (("normal", normal, False), ("hover", hover, False), ("disabled", disabled, False),
                                            ("focus", normal, True), ("focus hover", hover, True)):
            images[state], edge = self._control(C[background], C[fill], C[border], ring, margin=4)
        pad = (self.px(4 + padding[0]), self.px(4 + padding[1]))
        self.style.element_create(f"Abook.{name}.border", "image", images["normal"],
                                  ("disabled", images["disabled"]), ("pressed focus", images["focus hover"]),
                                  ("active focus", images["focus hover"]), ("selected focus", images["focus hover"]),
                                  ("focus", images["focus"]), ("pressed", images["hover"]), ("active", images["hover"]),
                                  ("selected", images["hover"]), border=edge, padding=pad, sticky="nsew")
        style = name if name == "TButton" else f"{name}.TButton"
        self.style.layout(style, [(f"Abook.{name}.border", {"sticky": "nsew", "children": [
            ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]})])
        self.style.configure(style, padding=0, anchor="center")
        # The site's only motion: a 1 px press.
        self.style.map(style, padding=[("pressed", (0, 1, 0, 0))])
        return style

    def _buttons(self):
        # Secondary is the default, so dialog buttons match too.
        self._button("TButton", "paper", ("paper2", "rule"), ("paper3", "muted"), ("paper2", "rule"), (14, 7))
        self.style.configure("TButton", foreground=C["ink"])
        self.style.map("TButton", foreground=[("disabled", C["muted"])])
        self._button("Primary", "paper", ("signal", "signal"), ("signal_hover", "signal_hover"), ("paper2", "rule"), (16, 7))
        self.style.configure("Primary.TButton", foreground=C["on_signal"], font=self.fonts["strong"])
        self.style.map("Primary.TButton", foreground=[("disabled", C["muted"])])
        self._button("Nav", "masthead", ("masthead", "masthead"), ("paper2", "paper2"), ("masthead", "masthead"), (10, 5))
        self.style.configure("Nav.TButton", foreground=C["ink2"], width=0)
        self.style.map("Nav.TButton", foreground=[("selected", C["ink"]), ("active", C["ink"])])

    def _fields(self):
        states = {}
        for state, border in (("normal", "rule"), ("hover", "muted"), ("focus", "link"), ("invalid", "error")):
            states[state], edge = self._control(C["paper"], C["paper"], C[border])
        states["disabled"], edge = self._control(C["paper"], C["paper2"], C["rule"])
        specs = [("disabled", states["disabled"]), ("invalid", states["invalid"]), ("focus", states["focus"]),
                 ("pressed", states["focus"]), ("active", states["hover"]), ("hover", states["hover"])]
        pad = (self.px(10), self.px(7))
        for name in ("Abook.Entry.field", "Abook.Combobox.field"):
            self.style.element_create(name, "image", states["normal"], *specs, border=edge, padding=pad, sticky="nsew")
        self.style.layout("TEntry", [("Abook.Entry.field", {"sticky": "nsew", "children": [
            ("Entry.padding", {"sticky": "nsew", "children": [("Entry.textarea", {"sticky": "nsew"})]})]})])
        self.style.configure("TEntry", padding=0, foreground=C["ink"])
        self.style.map("TEntry", foreground=[("disabled", C["muted"])])

        w, h = self.px(16), self.px(16)
        stroke = self.px(1.6) / 2
        chevron = lambda x, y: min(_segment(x, y, w * .25, h * .4, w * .5, h * .65), _segment(x, y, w * .5, h * .65, w * .75, h * .4)) - stroke
        arrow = self._keep(_render(w, h, C["paper"], [(C["muted"], chevron)]))
        arrow_hot = self._keep(_render(w, h, C["paper"], [(C["ink"], chevron)]))
        self.style.element_create("Abook.Combobox.arrow", "image", arrow, ("focus", arrow_hot), ("active", arrow_hot),
                                  padding=(self.px(6), 0, 0, 0), sticky="")
        self.style.layout("TCombobox", [("Abook.Combobox.field", {"sticky": "nsew", "children": [
            ("Abook.Combobox.arrow", {"side": "right", "sticky": "ns"}),
            ("Combobox.padding", {"sticky": "nsew", "children": [("Combobox.textarea", {"sticky": "nsew"})]})]})])
        self.style.configure("TCombobox", padding=0, foreground=C["ink"], arrowsize=self.px(16))
        # A read-only box should not look like selected text when it has focus.
        self.style.map("TCombobox", foreground=[("disabled", C["muted"])], fieldbackground=[("readonly", C["paper"])],
                       selectbackground=[("readonly", C["paper"])], selectforeground=[("readonly", C["ink"])])

    def _radios(self):
        size, gap = self.px(22), self.px(8)
        c, radius, line = size / 2, self.px(7.5), self.px(1.5)
        circle = lambda r: (lambda x, y: math.hypot(x - c, y - c) - r)
        images = {}
        for state, border, dot, ring in (("normal", "muted", False, False), ("hover", "ink2", False, False),
                                         ("selected", "link", True, False), ("focus", "muted", False, True),
                                         ("selected focus", "link", True, True)):
            layers = [(C["link"], circle(c - 0.5)), (C["paper"], circle(c - 0.5 - self.px(2)))] if ring else []
            layers += [(C[border], circle(radius)), (C["paper"], circle(radius - line))]
            if dot:
                layers.append((C["link"], circle(self.px(3.5))))
            images[state] = self._keep(_render(size + gap, size, C["paper"], layers))
        self.style.element_create("Abook.Radio.indicator", "image", images["normal"],
                                  ("selected focus", images["selected focus"]), ("selected", images["selected"]),
                                  ("focus", images["focus"]), ("active", images["hover"]), sticky="")
        self.style.layout("TRadiobutton", [("Radiobutton.padding", {"sticky": "nsew", "children": [
            ("Abook.Radio.indicator", {"side": "left", "sticky": ""}),
            ("Radiobutton.label", {"side": "left", "sticky": "nsew"})]})])
        self.style.configure("TRadiobutton", padding=(0, self.px(3)), foreground=C["ink2"])
        self.style.map("TRadiobutton", foreground=[("disabled", C["muted"]), ("selected", C["ink"]), ("active", C["ink"])],
                       background=[("active", C["paper"])])

    def _lists(self):
        self.style.configure("Treeview", background=C["paper"], fieldbackground=C["paper"], foreground=C["ink2"],
                             bordercolor=C["rule"], lightcolor=C["rule"], darkcolor=C["rule"], borderwidth=1,
                             rowheight=self.px(30))
        self.style.map("Treeview", background=[("selected", C["paper3"])], foreground=[("selected", C["ink"])])
        self.style.configure("Treeview.Heading", background=C["masthead"], foreground=C["muted"], font=self.fonts["head"],
                             relief="flat", borderwidth=0, padding=(self.px(8), self.px(6)),
                             bordercolor=C["rule"], lightcolor=C["masthead"], darkcolor=C["rule"])
        self.style.map("Treeview.Heading", background=[("active", C["paper2"])], foreground=[("active", C["ink"])])
        self.style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nsew"})]})])
        self.style.configure("Vertical.TScrollbar", troughcolor=C["paper"], background=C["paper3"], bordercolor=C["paper"],
                             lightcolor=C["paper3"], darkcolor=C["paper3"], gripcount=0, arrowsize=self.px(10), relief="flat")
        self.style.map("Vertical.TScrollbar", background=[("active", C["rule"])], lightcolor=[("active", C["rule"])],
                       darkcolor=[("active", C["rule"])])

    def text(self, widget: tk.Text, field: bool = False) -> None:
        """A read-only log panel, or with field=True an input styled like the entries."""
        widget.configure(relief="flat", borderwidth=0, highlightthickness=1, highlightbackground=C["rule"], highlightcolor=C["link"])
        if field:
            widget.configure(background=C["paper"], foreground=C["ink"], padx=self.px(10), pady=self.px(7), font=self.fonts["body"])
        else:
            widget.configure(background=C["paper2"], foreground=C["ink2"], padx=self.px(12), pady=self.px(10),
                             font=self.fonts["small"], spacing1=self.px(2))

    def _labels(self):
        configure = self.style.configure
        configure("TFrame", background=C["paper"])
        configure("Masthead.TFrame", background=C["masthead"])
        configure("Panel.TFrame", background=C["paper2"])
        configure("TLabel", background=C["paper"], foreground=C["ink2"])
        configure("Muted.TLabel", foreground=C["muted"], font=self.fonts["small"])
        configure("Title.TLabel", foreground=C["ink"], font=self.fonts["title"])
        configure("Head.TLabel", foreground=C["muted"], font=self.fonts["head"])
        configure("Strong.TLabel", foreground=C["ink"], font=self.fonts["strong"])
        configure("Panel.TLabel", background=C["paper2"], foreground=C["ink"])
        configure("Brand.TLabel", background=C["masthead"])
        configure("Tagline.TLabel", background=C["masthead"], foreground=C["muted"], font=self.fonts["head"])
        configure("Status.TLabel", background=C["masthead"], foreground=C["ink2"], font=self.fonts["small"])
        configure("Mark.TLabel", background=C["masthead"], font=self.fonts["strong"])
        configure("Step.TLabel", foreground=C["muted"])
        configure("StepDone.TLabel", foreground=C["ink2"])
        configure("StepNow.TLabel", foreground=C["ink"], font=self.fonts["strong"])

    def _step_icons(self) -> dict[str, tk.PhotoImage]:
        size = self.px(22)
        c = size / 2
        k = size / 22  # icon geometry is drawn on a 22 px grid
        disc = lambda r: (lambda x, y: math.hypot(x - c, y - c) - r * k)
        ring = lambda r, w: (lambda x, y: abs(math.hypot(x - c, y - c) - r * k) - w * k / 2)
        line = lambda pts, w: (lambda x, y: min(_segment(x, y, *(v * k for v in a), *(v * k for v in b))
                                                for a, b in zip(pts, pts[1:])) - w * k / 2)
        icons = {
            "done": [(C["good"], disc(10)), (C["on_signal"], line([(6.5, 11.5), (9.6, 14.5), (15.5, 8)], 2))],
            "now": [(C["signal"], ring(9.2, 2)), (C["signal"], disc(4.2))],
            "attention": [(C["error"], disc(10)), (C["on_signal"], line([(11, 6), (11, 12.2)], 2.4)),
                          (C["on_signal"], lambda x, y: math.hypot(x - 11 * k, y - 15.6 * k) - 1.4 * k)],
            "todo": [(C["muted"], ring(9.2, 1.5))],
        }
        # The extra width is the gap before the step name.
        return {name: self._keep(_render(size + self.px(8), size, C["paper"], layers)) for name, layers in icons.items()}
