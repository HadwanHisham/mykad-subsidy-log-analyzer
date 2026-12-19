#!/usr/bin/env python3
"""
MyKad Subsidy Log Analyzer  -  desktop app (drag & drop)

Double-click this file (keep analyzer.py in the same folder), then drag an OPT log file onto the window.
Pick a transaction in the list to see why it did or did not get the subsidy, with the log line numbers as evidence.
IC and card numbers are masked as soon as a file is read.

Drag & drop needs one small add-on:   pip install tkinterdnd2
(without it the app still works - use the Open button.)
"""
import queue
import sys
import threading
import traceback
from pathlib import Path
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyzer as al  # the analyzer engine (same folder)

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAVE_DND = True
except Exception:  # add-on not installed -> Open button only
    HAVE_DND = False

APP_NAME = "MyKad Subsidy Log Analyzer"  # <- change the program name here
APP_TAGLINE = "See why a MyKad subsidy transaction did or did not go through, with the log lines that prove it"
DEMO_LOG = Path(__file__).resolve().parent / "data" / "logs" / "opt_site_demo.log"
LOG_TYPES = (".log", ".txt", ".out", ".csv")

# ---- palette: neutral greys, one accent, one colour per result ---------------------------------
BG, SURFACE, BORDER, BORDER_HOVER = "#F6F6F7", "#FFFFFF", "#E4E4E7", "#C9C9CF"
TEXT, MUTED, FAINT = "#18181B", "#71717A", "#A1A1AA"
ACCENT, ACCENT_DARK, ACCENT_SOFT = "#2563EB", "#1D4ED8", "#EEF3FE"
CODE_BG, CODE_FG = "#F4F4F5", "#3F3F46"

# result -> (colour, soft background, label)
STYLE = {
    "OK":         ("#16A34A", "#ECFDF3", "Subsidy applied"),
    "NO SUBSIDY": ("#DC2626", "#FEF2F2", "Fuelled without subsidy"),
    "CANCELLED":  ("#D97706", "#FFF7E8", "Cancelled"),
    "CHECK":      ("#71717A", "#F4F4F5", "Unclear"),
    "NO MYKAD":   ("#0891B2", "#ECFEFF", "No MyKad needed"),
}
PROBLEMS = {"NO SUBSIDY", "CANCELLED", "CHECK"}


# ---- small drawing helpers ---------------------------------------------------------------------
def blend(c1, c2, t):
    """Mix two #rrggbb colours: t=1 gives c1, t=0 gives c2."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x * t + y * (1 - t)):02x}" for x, y in zip(a, b))


def dot_image(color, size, bg=SURFACE):
    """A smooth filled circle (anti-aliased by 4x4 sampling); pixels outside it stay transparent."""
    img = tk.PhotoImage(width=size, height=size)
    r, c = size / 2, size / 2
    for y in range(size):
        for x in range(size):
            hits = sum((x + (i + .5) / 4 - c) ** 2 + (y + (j + .5) / 4 - c) ** 2 <= r * r
                       for i in range(4) for j in range(4))
            if hits:
                img.put(blend(color, bg, hits / 16), (x, y))
    return img


def round_rect(cv, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, **kw)


class FlatButton(tk.Label):
    """A flat button: primary (filled accent), ghost (white with a hairline border) or link (text only)."""

    def __init__(self, parent, text, command, kind="ghost", font=None, padx=14, pady=6):
        pbg = parent.cget("bg")
        self.colors = {"primary": (ACCENT, "white", ACCENT_DARK, "white"),
                       "ghost": (SURFACE, TEXT, "#F4F4F5", TEXT),
                       "link": (pbg, ACCENT, pbg, ACCENT_DARK)}[kind]
        super().__init__(parent, text=text, bg=self.colors[0], fg=self.colors[1], font=font,
                         padx=padx, pady=pady, cursor="hand2")
        if kind == "ghost":
            self.configure(highlightthickness=1, highlightbackground=BORDER, highlightcolor=BORDER)
        self.command = command
        self.bind("<Enter>", lambda e: self.configure(bg=self.colors[2], fg=self.colors[3]))
        self.bind("<Leave>", lambda e: self.configure(bg=self.colors[0], fg=self.colors[1]))
        self.bind("<Button-1>", lambda e: self.command())


class HintEntry(tk.Entry):
    """An entry that shows a grey hint (e.g. hh:mm) while it is empty."""

    def __init__(self, parent, hint, font, width):
        super().__init__(parent, width=width, font=font, relief="flat", bg=SURFACE, fg=FAINT,
                         highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
                         insertbackground=TEXT, justify="center")
        self.hint, self.empty = hint, True
        self.insert(0, hint)
        self.bind("<FocusIn>", self._in)
        self.bind("<FocusOut>", self._out)

    def _in(self, _e):
        if self.empty:
            self.delete(0, "end")
            self.configure(fg=TEXT)
            self.empty = False

    def _out(self, _e):
        if not self.get().strip():
            self.clear()

    def clear(self):
        self.delete(0, "end")
        self.insert(0, self.hint)
        self.configure(fg=FAINT)
        self.empty = True

    def value(self):
        return None if self.empty else (self.get().strip() or None)


# ---- the app -----------------------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.files = {}      # key (full path) -> dict(name, lines, entries, vts, masked)
        self._keys = []
        self.cur = None      # key of the file on screen
        self.txs = []        # [(lane, sale)] numbered 1..n
        self.filter = None   # None = all, "PROBLEMS", or one result key
        self._pills = []
        self.scale = root.winfo_fpixels("1i") / 96.0

        root.title(APP_NAME)
        root.configure(bg=BG)
        w = min(self.S(1320), root.winfo_screenwidth() - self.S(40))
        h = min(self.S(840), root.winfo_screenheight() - self.S(90))
        root.geometry(f"{w}x{h}")
        root.minsize(self.S(980), self.S(620))
        self._fonts()
        self._styles()
        self.dots = {k: dot_image(v[0], self.S(9)) for k, v in STYLE.items()}
        self.dots["safe"] = dot_image("#16A34A", self.S(7), BG)
        self._icon = dot_image(ACCENT, 32, BG)
        root.iconphoto(True, self._icon)
        self._build()
        root.bind("<Control-o>", lambda e: self.browse())
        if HAVE_DND:
            root.drop_target_register(DND_FILES)
            root.dnd_bind("<<Drop>>", self.on_drop)
            root.dnd_bind("<<DropEnter>>", lambda e: self._drop_hover(True))
            root.dnd_bind("<<DropLeave>>", lambda e: self._drop_hover(False))
        self.root.after(100, self._poll)

    def S(self, v):
        """Pixels scaled for the screen (so spacing looks the same on high-DPI screens)."""
        return int(round(v * self.scale))

    # ------------------------------------------------------------------ look
    def _fonts(self):
        fams = set(tkfont.families())
        ui = next((f for f in ("Segoe UI", "Inter", "Helvetica", "DejaVu Sans") if f in fams), "TkDefaultFont")
        semi = next((f for f in ("Segoe UI Semibold",) if f in fams), None)
        mono = next((f for f in ("Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Courier New") if f in fams), "TkFixedFont")
        sb = lambda size: (semi, size) if semi else (ui, size, "bold")
        self.f = dict(body=(ui, 10), small=(ui, 9), ital=(ui, 9, "italic"), label=sb(9), semib=sb(10),
                      h2=sb(13), title=sb(16), big=sb(20), mono=(mono, 9), mono_b=(mono, 9, "bold"), icon=(ui, 20))

    def _styles(self):
        f, S = self.f, self.S
        st = ttk.Style()
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=TEXT, font=f["body"], bordercolor=BORDER, focuscolor=BG)
        # list
        st.configure("Clean.Treeview", background=SURFACE, fieldbackground=SURFACE, foreground=TEXT, font=f["body"],
                     rowheight=S(36), borderwidth=0, relief="flat", indent=0)
        st.map("Clean.Treeview", background=[("selected", ACCENT_SOFT)], foreground=[("selected", TEXT)])
        st.layout("Clean.Treeview", [("Clean.Treeview.treearea", {"sticky": "nswe"})])
        st.layout("Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
            ("Treeitem.image", {"side": "left", "sticky": ""}), ("Treeitem.text", {"side": "left", "sticky": ""})]})])
        st.configure("Clean.Treeview.Heading", background=SURFACE, foreground=FAINT, font=f["label"], relief="flat",
                     borderwidth=0, bordercolor=SURFACE, lightcolor=SURFACE, darkcolor=SURFACE, padding=(S(10), S(10)))
        st.map("Clean.Treeview.Heading", background=[("active", SURFACE)], foreground=[("active", MUTED)])
        # thin scrollbar with no arrows
        st.layout("Thin.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        st.configure("Thin.Vertical.TScrollbar", troughcolor=SURFACE, background="#DCDCE0", bordercolor=SURFACE,
                     lightcolor="#DCDCE0", darkcolor="#DCDCE0", arrowsize=S(7), width=S(7), gripcount=0)
        st.map("Thin.Vertical.TScrollbar", background=[("active", FAINT)])
        # drop-downs
        st.configure("TCombobox", fieldbackground=SURFACE, background=SURFACE, foreground=TEXT, bordercolor=BORDER,
                     lightcolor=SURFACE, darkcolor=SURFACE, arrowcolor=MUTED, arrowsize=S(11), padding=(S(8), S(4)))
        st.map("TCombobox", fieldbackground=[("readonly", SURFACE)], background=[("readonly", SURFACE), ("active", SURFACE)],
               foreground=[("readonly", TEXT)], selectbackground=[("readonly", SURFACE)],
               selectforeground=[("readonly", TEXT)], bordercolor=[("focus", ACCENT), ("hover", BORDER_HOVER)],
               lightcolor=[("focus", SURFACE)], darkcolor=[("focus", SURFACE)], arrowcolor=[("hover", TEXT)])
        r = self.root
        r.option_add("*TCombobox*Listbox.font", f["body"])
        r.option_add("*TCombobox*Listbox.background", SURFACE)
        r.option_add("*TCombobox*Listbox.selectBackground", ACCENT_SOFT)
        r.option_add("*TCombobox*Listbox.selectForeground", TEXT)
        r.option_add("*TCombobox*Listbox.relief", "flat")
        # split between list and details
        st.configure("TPanedwindow", background=BG)
        st.configure("Sash", sashthickness=S(16), gripcount=0, background=BG, lightcolor=BG, darkcolor=BG, bordercolor=BG)

    def card(self, parent):
        return tk.Frame(parent, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER, highlightcolor=BORDER)

    # ------------------------------------------------------------------ layout
    def _build(self):
        r, f, S = self.root, self.f, self.S
        pad = S(28)

        # status bar (packed first so it always stays at the bottom)
        bar = tk.Frame(r, bg=BG)
        bar.pack(side="bottom", fill="x", padx=pad, pady=(S(2), S(10)))
        self.status = tk.Label(bar, text="Ready", bg=BG, fg=MUTED, font=f["small"], anchor="w")
        self.status.pack(side="left")
        self.privacy = tk.Label(bar, text="", bg=BG, fg=MUTED, font=f["small"], compound="left", padx=0)
        self.privacy.pack(side="right")

        # header
        head = tk.Frame(r, bg=BG)
        head.pack(fill="x", padx=pad, pady=(S(22), S(16)))
        left = tk.Frame(head, bg=BG)
        left.pack(side="left")
        tk.Label(left, text=APP_NAME, bg=BG, fg=TEXT, font=f["title"]).pack(anchor="w")
        tk.Label(left, text=APP_TAGLINE, bg=BG, fg=MUTED, font=f["body"]).pack(anchor="w")
        FlatButton(head, "Open log file", self.browse, "primary", f["semib"], S(16), S(7)).pack(side="right")

        # empty state: big drop zone
        self.empty = tk.Canvas(r, bg=BG, highlightthickness=0, cursor="hand2")
        self.empty.bind("<Configure>", lambda e: self._draw_drop())
        self.empty.bind("<Button-1>", lambda e: self.browse())
        self._drop_on = False
        self.empty.pack(fill="both", expand=True, padx=pad, pady=(0, S(12)))

        # toolbar: filters on the left, All / Problems on the right
        self.toolbar = tb = tk.Frame(r, bg=BG)
        self.file_lab = tk.Label(tb, text="File", bg=BG, fg=MUTED, font=f["small"])
        self.file_var = tk.StringVar()
        self.file_box = ttk.Combobox(tb, textvariable=self.file_var, state="readonly", width=26, font=f["body"])
        self.file_box.bind("<<ComboboxSelected>>", lambda e: self.switch_file())
        self.pump_lab = tk.Label(tb, text="Pump", bg=BG, fg=MUTED, font=f["small"])
        self.pump_lab.pack(side="left", padx=(0, S(8)))
        self.pump_var = tk.StringVar(value="All pumps")
        self.pump_box = ttk.Combobox(tb, textvariable=self.pump_var, state="readonly", width=11, font=f["body"],
                                     values=["All pumps"])
        self.pump_box.pack(side="left", padx=(0, S(22)))
        self.pump_box.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        tk.Label(tb, text="Time", bg=BG, fg=MUTED, font=f["small"]).pack(side="left", padx=(0, S(8)))
        self.t_from = HintEntry(tb, "hh:mm", f["body"], 7)
        self.t_from.pack(side="left", ipady=S(5))
        tk.Label(tb, text="to", bg=BG, fg=FAINT, font=f["small"]).pack(side="left", padx=S(8))
        self.t_to = HintEntry(tb, "hh:mm", f["body"], 7)
        self.t_to.pack(side="left", ipady=S(5))
        for e in (self.t_from, self.t_to):
            e.bind("<Return>", lambda ev: self.refresh())
        FlatButton(tb, "Apply", self.refresh, "ghost", f["body"], S(12), S(4)).pack(side="left", padx=(S(10), 0))
        FlatButton(tb, "Clear filters", self.reset_filters, "link", f["body"], S(10), S(4)).pack(side="left", padx=(S(4), 0))
        seg = tk.Frame(tb, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        seg.pack(side="right")
        self.seg = {}
        for key, text in ((None, "All"), ("PROBLEMS", "Problems")):
            lab = tk.Label(seg, text=text, font=f["semib"], padx=S(14), pady=S(4), cursor="hand2", bg=SURFACE, fg=MUTED)
            lab.pack(side="left")
            lab.bind("<Button-1>", lambda e, k=key: self.set_filter(k))
            self.seg[key] = lab

        # result cards (click one to show only that result)
        self.stats = tk.Frame(r, bg=BG)
        self.cards = {}
        for i, (k, (color, _soft, label)) in enumerate(STYLE.items()):
            self.stats.grid_columnconfigure(i, weight=1, uniform="card")
            c = tk.Frame(self.stats, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER, cursor="hand2")
            c.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else S(6), 0 if i == len(STYLE) - 1 else S(6)))
            top = tk.Label(c, text="  " + label, image=self.dots[k], compound="left", bg=SURFACE, fg=MUTED,
                           font=f["small"], anchor="w")
            top.pack(fill="x", padx=S(16), pady=(S(12), 0))
            row = tk.Frame(c, bg=SURFACE)
            row.pack(fill="x", padx=S(16), pady=(S(2), S(12)))
            num = tk.Label(row, text="0", bg=SURFACE, fg=TEXT, font=f["big"])
            num.pack(side="left")
            pct = tk.Label(row, text="", bg=SURFACE, fg=FAINT, font=f["small"])
            pct.pack(side="left", padx=(S(8), 0), pady=(S(8), 0))
            for w in (c, top, row, num, pct):
                w.bind("<Button-1>", lambda e, key=k: self.set_filter(None if self.filter == key else key))
                w.bind("<Enter>", lambda e, key=k: self._card_hover(key, True))
                w.bind("<Leave>", lambda e, key=k: self._card_hover(key, False))
            self.cards[k] = dict(frame=c, num=num, pct=pct)

        # list and details side by side
        self.main = ttk.PanedWindow(r, orient="horizontal")
        lc = self.card(self.main)
        lh = tk.Frame(lc, bg=SURFACE)
        lh.pack(fill="x", padx=S(18), pady=(S(14), S(6)))
        tk.Label(lh, text="Transactions", bg=SURFACE, fg=TEXT, font=f["semib"]).pack(side="left")
        self.count_lab = tk.Label(lh, text="", bg=SURFACE, fg=FAINT, font=f["small"])
        self.count_lab.pack(side="right")
        tk.Frame(lc, bg=BORDER, height=1).pack(fill="x")
        tf = tk.Frame(lc, bg=SURFACE)
        tf.pack(fill="both", expand=True, padx=(S(6), S(4)), pady=(0, S(6)))
        cols = ("result", "time", "pump", "what")
        self.tree = ttk.Treeview(tf, columns=cols, show="tree headings", selectmode="browse", style="Clean.Treeview")
        self.tree.heading("#0", text="#", anchor="w")
        self.tree.column("#0", width=S(64), minwidth=S(56), stretch=False, anchor="w")
        for c, t, w, a, stretch in (("result", "RESULT", 165, "w", False), ("time", "TIME", 118, "w", False),
                                    ("pump", "PUMP", 52, "center", False), ("what", "WHAT HAPPENED", 300, "w", True)):
            self.tree.heading(c, text=t, anchor=a)
            self.tree.column(c, width=S(w), minwidth=S(40), anchor=a, stretch=stretch)
        self.tree.heading("#0", text="#")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview, style="Thin.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y", pady=S(4))
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.main.add(lc, weight=3)

        dc = self.card(self.main)
        dh = tk.Frame(dc, bg=SURFACE)
        dh.pack(fill="x", padx=S(18), pady=(S(10), S(6)))
        tk.Label(dh, text="Details", bg=SURFACE, fg=TEXT, font=f["semib"]).pack(side="left", pady=S(4))
        FlatButton(dh, "Copy", self.copy_detail, "ghost", f["small"], S(10), S(2)).pack(side="right")
        tk.Frame(dc, bg=BORDER, height=1).pack(fill="x")
        xf = tk.Frame(dc, bg=SURFACE)
        xf.pack(fill="both", expand=True, pady=(0, S(6)))
        self.detail = tk.Text(xf, wrap="word", font=f["body"], bg=SURFACE, fg=TEXT, relief="flat", bd=0,
                              highlightthickness=0, padx=S(24), pady=S(18), cursor="arrow", width=10,
                              selectbackground=ACCENT_SOFT, selectforeground=TEXT, insertwidth=0, state="disabled")
        sb2 = ttk.Scrollbar(xf, orient="vertical", command=self.detail.yview, style="Thin.Vertical.TScrollbar")
        self.detail.configure(yscrollcommand=sb2.set)
        self.detail.pack(side="left", fill="both", expand=True)
        sb2.pack(side="right", fill="y", padx=(0, S(4)), pady=S(4))
        self._tags()
        self.main.add(dc, weight=2)
        self._update_filter_look()

    def _tags(self):
        t, f, S = self.detail, self.f, self.S
        t.tag_configure("eyebrow", font=f["small"], foreground=FAINT)
        t.tag_configure("pillrow", spacing1=S(10), spacing3=S(2))
        t.tag_configure("title", font=f["h2"], foreground=TEXT, spacing1=S(6))
        t.tag_configure("summary", font=f["body"], foreground=TEXT, spacing1=S(4))
        t.tag_configure("meta", font=f["small"], foreground=MUTED, spacing1=S(8))
        t.tag_configure("section", font=f["label"], foreground=FAINT, spacing1=S(24), spacing3=S(2))
        t.tag_configure("reason", font=f["semib"], foreground=TEXT, spacing1=S(12), lmargin1=0, lmargin2=S(22))
        t.tag_configure("num", font=f["label"], foreground=FAINT)
        t.tag_configure("ev", lmargin1=S(22), lmargin2=S(22), spacing1=S(8))
        t.tag_configure("lineno", font=f["mono_b"], foreground=ACCENT)
        t.tag_configure("time", font=f["mono"], foreground=FAINT)
        t.tag_configure("mean", font=f["ital"], foreground=MUTED)
        t.tag_configure("code", font=f["mono"], foreground=CODE_FG, background=CODE_BG, lmargin1=S(22),
                        lmargin2=S(22), rmargin=S(4), spacing1=S(3), spacing3=S(3))
        t.tag_configure("flow", font=f["body"], foreground=TEXT, spacing1=S(5), lmargin1=0, lmargin2=S(190),
                        tabs=(S(80), S(190)))
        t.tag_configure("more", font=f["small"], foreground=FAINT, lmargin1=S(22), spacing1=S(4))
        t.tag_configure("note", font=f["small"], foreground=FAINT, spacing1=S(24))
        t.tag_configure("empty_title", font=f["h2"], foreground=TEXT, justify="center", spacing1=S(90))
        t.tag_configure("empty", font=f["body"], foreground=MUTED, justify="center", spacing1=S(6))
        for tag in ("num", "lineno", "time", "mean"):  # these sit inside other lines: keep them on top
            t.tag_raise(tag)

    # ------------------------------------------------------------------ empty state
    def _draw_drop(self):
        cv, f, S = self.empty, self.f, self.S
        cv.delete("all")
        w, h = cv.winfo_width(), cv.winfo_height()
        if w < 50 or h < 50:
            return
        on = self._drop_on
        round_rect(cv, S(2), S(2), w - S(2), h - S(2), S(18), fill=ACCENT_SOFT if on else SURFACE,
                   outline=ACCENT if on else "#B4B4BC", dash=(6, 4), width=max(1, S(1.5)))
        cx, cy = w / 2, h / 2 - S(30)
        cv.create_oval(cx - S(30), cy - S(84), cx + S(30), cy - S(24), fill=ACCENT_SOFT if not on else SURFACE, outline="")
        cv.create_text(cx, cy - S(55), text="\u2193", font=f["icon"], fill=ACCENT)
        cv.create_text(cx, cy, text="Drop an OPT log file here" if HAVE_DND else "Open an OPT log file",
                       font=f["h2"], fill=TEXT)
        sub = ("or choose one from your computer" if HAVE_DND else
               "Drag and drop needs one add-on:  pip install tkinterdnd2")
        cv.create_text(cx, cy + S(28), text=sub, font=f["body"], fill=MUTED)
        btns = tk.Frame(cv, bg=SURFACE if not on else ACCENT_SOFT)
        FlatButton(btns, "Browse files", self.browse, "primary", f["semib"], S(16), S(7)).pack(side="left")
        if DEMO_LOG.exists():
            FlatButton(btns, "Open demo log", lambda: self.add_files([DEMO_LOG]), "ghost", f["semib"],
                       S(16), S(6)).pack(side="left", padx=(S(10), 0))
        cv.create_window(cx, cy + S(80), window=btns)
        cv.create_text(cx, h - S(34), text="IC and card numbers are masked as soon as a file is read. Nothing leaves this computer.",
                       font=f["small"], fill=FAINT)

    def _drop_hover(self, on):
        if self.empty.winfo_ismapped():
            self._drop_on = on
            self._draw_drop()
        else:
            self.status.configure(text="Release to open the file" if on else self._status_text())

    def _show_loaded(self):
        if self.empty.winfo_ismapped():
            S = self.S
            self.empty.pack_forget()
            self.toolbar.pack(fill="x", padx=S(28), pady=(0, S(14)))
            self.stats.pack(fill="x", padx=S(28), pady=(0, S(14)))
            self.main.pack(fill="both", expand=True, padx=S(28), pady=(0, S(6)))
            self.main.update_idletasks()
            self.main.sashpos(0, int(self.main.winfo_width() * 0.56))  # list 56%, details 44%

    # ------------------------------------------------------------------ files
    def browse(self):
        paths = filedialog.askopenfilenames(title="Choose log file(s)",
                                            filetypes=[("Log files", "*.log *.txt *.out"), ("All files", "*.*")])
        if paths:
            self.add_files(paths)

    def on_drop(self, event):
        self._drop_hover(False)
        self.add_files(self.root.tk.splitlist(event.data))
        return event.action

    def add_files(self, paths):
        todo = []
        for p in paths:
            p = Path(p)
            if p.is_dir():
                todo += sorted(x for x in p.iterdir() if x.suffix.lower() in LOG_TYPES)
            elif p.is_file():
                todo.append(p)
        if not todo:
            messagebox.showinfo(APP_NAME, "No log file found in what was dropped.")
            return
        for p in todo:
            self.load_file(p)

    def load_file(self, path):
        key = str(path.resolve())
        if key in self.files:
            self.cur = key
            self.sync_file_box()
            self.refresh()
            return
        self._busy(f"Reading {path.name} ...")

        def work():
            lines, masked = al.load_lines(path)   # IC and card numbers are masked here, before anything else
            entries = al.parse(lines)
            vts = sorted({e.vt for e in entries if e.vt is not None})
            return dict(name=path.name, lines=lines, entries=entries, vts=vts, masked=masked)

        def done(res):
            self.files[key] = res
            self.cur = key
            self._show_loaded()
            self.sync_file_box()
            self.reset_filters(refresh=False)
            self.refresh()

        self._run(work, done)

    def sync_file_box(self):
        seen = {}
        for f in self.files.values():
            seen[f["name"]] = seen.get(f["name"], 0) + 1
        names = [f["name"] if seen[f["name"]] == 1 else f"{f['name']}  ({Path(k).parent.name})"
                 for k, f in self.files.items()]
        self._keys = list(self.files)
        self.file_box.configure(values=names)
        if self.cur in self._keys:
            self.file_box.current(self._keys.index(self.cur))
        if len(self.files) > 1 and not self.file_box.winfo_ismapped():  # file picker only when there is a choice
            self.file_lab.pack(side="left", padx=(0, self.S(8)), before=self.pump_lab)
            self.file_box.pack(side="left", padx=(0, self.S(22)), before=self.pump_lab)

    def switch_file(self):
        i = self.file_box.current()
        if 0 <= i < len(self._keys):
            self.cur = self._keys[i]
            self.reset_filters(refresh=False)
            self.refresh()

    # ------------------------------------------------------------------ analysis
    def reset_filters(self, refresh=True):
        f = self.files.get(self.cur)
        self._pumps = {"All pumps": None}
        for v in (f["vts"] if f else []):
            if v - al.LANE_OFFSET > 0:
                self._pumps[f"Pump {v - al.LANE_OFFSET}"] = v
        self.pump_box.configure(values=list(self._pumps))
        self.pump_var.set("All pumps")
        self.t_from.clear()
        self.t_to.clear()
        self.filter = None
        self._update_filter_look()
        if refresh:
            self.refresh()

    def refresh(self):
        f = self.files.get(self.cur)
        if not f:
            return
        only_vt = self._pumps.get(self.pump_var.get())
        t_from, t_to = self.t_from.value(), self.t_to.value()
        self._busy(f"Analyzing {f['name']} ...")

        def work():
            try:
                entries = al.filter_window(f["entries"], t_from, t_to)
            except SystemExit as ex:  # bad time typed
                raise ValueError(str(ex))
            _ev, _fi, sales = al.analyze(entries, only_vt, False)
            return sorted(sales, key=lambda t: (t[1]["start"], t[0]))

        def done(txs):
            self.txs = txs
            cnt = {k: 0 for k in STYLE}
            for _vt, s in txs:
                cnt[al.status(s)] += 1
            for k, c in self.cards.items():
                c["num"].configure(text=f"{cnt[k]:,}")
                c["pct"].configure(text=f"{cnt[k] / len(txs):.0%}" if txs else "")
            self.fill_tree()
            self.status.configure(text=self._status_text())
            m = f["masked"]
            self.privacy.configure(text=f"   {m['IC']:,} IC and {m['card']:,} card numbers masked", image=self.dots["safe"])
            bad = sum(cnt[k] for k in PROBLEMS)
            if txs:
                self._placeholder("Select a transaction",
                                  f"{bad} of {len(txs)} transactions did not get the subsidy.\n"
                                  "Pick one on the left to see why, with the log lines that prove it.")
            else:
                self._placeholder("No MyKad transactions found",
                                  "Nothing in this file or time window went through the MyKad step.\n"
                                  "Check the pump and time filters, or that this is the right log.")

        self._run(work, done)

    def _status_text(self):
        f = self.files.get(self.cur)
        if not f:
            return "Ready"
        return f"{f['name']}   \u00b7   {len(f['lines']):,} lines   \u00b7   {len(self.txs)} MyKad transactions"

    def set_filter(self, key):
        self.filter = key
        self._update_filter_look()
        self.fill_tree()

    def _wanted(self, st):
        if self.filter is None:
            return True
        if self.filter == "PROBLEMS":
            return st in PROBLEMS
        return st == self.filter

    def _update_filter_look(self):
        for key, lab in self.seg.items():
            on = self.filter == key
            lab.configure(bg=ACCENT_SOFT if on else SURFACE, fg=ACCENT if on else MUTED)
        for k, c in self.cards.items():
            c["frame"].configure(highlightbackground=STYLE[k][0] if self.filter == k else BORDER,
                                 highlightthickness=2 if self.filter == k else 1)

    def _card_hover(self, key, on):
        if self.filter != key:
            self.cards[key]["frame"].configure(highlightbackground=BORDER_HOVER if on else BORDER)

    def fill_tree(self):
        self.tree.delete(*self.tree.get_children())
        shown = 0
        for n, (vt, s) in enumerate(self.txs, 1):
            st = al.status(s)
            if not self._wanted(st):
                continue
            shown += 1
            self.tree.insert("", "end", iid=str(n), text=f"  {n}", image=self.dots[st],
                             values=(STYLE[st][2], f"{s['start']:%d %b  %H:%M:%S}", vt - al.LANE_OFFSET, self._what(s, st)))
        self.count_lab.configure(text=f"{shown:,} of {len(self.txs):,}" if shown != len(self.txs) else f"{shown:,}")

    @staticmethod
    def _what(s, st):
        """Short 'what happened' for the list; the Result column already says the outcome."""
        bad, good = al.read_split(s)
        if st == "NO MYKAD":
            return "Card does not need MyKad (fleet card)"
        if st == "OK":
            return "MyKad read OK" + (f" on try {len(bad) + 1}" if bad else "") + "  \u00b7  subsidy settled"
        lead = ("No MyKad read" if not s["reads"] else
                f"MyKad read failed \u00d7{len(bad)}" if not good else "MyKad read OK")
        how, desc = al.end_cause(s)
        if st == "CHECK":
            tail = "log ends before the sale finishes"
        elif how == "key":
            tail = f"{desc} pressed"
        elif how == "timeout":
            tail = "prompt timed out"
        else:
            tail = "subsidy order failed" if st == "NO SUBSIDY" else "cancelled"
        return f"{lead}  \u00b7  {tail}"

    # ------------------------------------------------------------------ details
    def on_select(self, _e=None):
        sel = self.tree.selection()
        if sel:
            self.render_detail(int(sel[0]))

    def render_detail(self, n):
        f = self.files[self.cur]
        vt, s = self.txs[n - 1]
        st = al.status(s)
        label = STYLE[st][2]
        headline, why = al.explain(s)
        summary = headline.split(" - ", 1)[-1]
        end_line = s["end_line"] or s["ev"][-1]["line"]
        meta = [f"Pump {vt - al.LANE_OFFSET}  (lane {vt})", f"{s['start']:%d %b %Y, %H:%M:%S}"]
        if s["end"]:
            meta.append(f"{(s['end'] - s['start']).total_seconds():.1f} s")
        if s["amount"]:
            meta.append(f"pre-auth {s['amount']}")
        meta.append(f"log lines {s['start_line']}\u2013{end_line}")

        out = [(f"TRANSACTION #{n}\n", "eyebrow"), ("PILL", st), ("\n", "pillrow"), (label + "\n", "title")]
        if summary.lower() != label.lower():
            out.append((summary[0].upper() + summary[1:] + "\n", "summary"))
        out += [("   \u00b7   ".join(meta) + "\n", "meta"), ("WHY\n", "section")]
        for i, (text, items) in enumerate(why, 1):
            out += [(f"{i}    ", ("reason", "num")), (text + "\n", "reason")]
            for it in items[:al.MAX_EVIDENCE]:
                out += [(f"line {it['line']}", ("ev", "lineno")), (f"   {al.fmt_ts(it['ts'])}", ("ev", "time"))]
                if it.get("mean"):
                    out.append((f"   \u2192 {it['mean']}", ("ev", "mean")))
                out += [("\n", "ev"), (al.raw_line(f["lines"], it["line"]) + "\n", "code")]
            if len(items) > al.MAX_EVIDENCE:
                out.append((f"+ {len(items) - al.MAX_EVIDENCE} more in Every step below\n", "more"))
        out.append(("EVERY STEP\n", "section"))
        for it in s["ev"]:
            out += [(f"line {it['line']}", ("flow", "lineno")), (f"\t{al.fmt_ts(it['ts'])}", ("flow", "time")),
                    (f"\t{it['text']}\n", "flow")]
        out.append((f"To read the raw lines, open {f['name']} in a text editor at line {s['start_line']} "
                    "(Notepad++: Ctrl+G). This shows the log evidence, not who is at fault.\n", "note"))
        self._set_detail(out)

    def _pill(self, st):
        color, soft, label = STYLE[st]
        text = label.upper()
        fnt = tkfont.Font(font=self.f["label"])
        S = self.S
        w, h = fnt.measure(text) + S(36), fnt.metrics("linespace") + S(10)
        cv = tk.Canvas(self.detail, width=w, height=h, bg=SURFACE, highlightthickness=0, bd=0)
        round_rect(cv, 0, 0, w, h, h / 2, fill=soft, outline="")
        cv.create_oval(S(12), h / 2 - S(3), S(18), h / 2 + S(3), fill=color, outline="")
        cv.create_text(S(24), h / 2, text=text, font=self.f["label"], fill=color, anchor="w")
        self._pills.append(cv)
        return cv

    def _placeholder(self, title, text):
        self._set_detail([(title + "\n", "empty_title"), (text + "\n", "empty")])

    def _set_detail(self, parts):
        t = self.detail
        t.configure(state="normal")
        t.delete("1.0", "end")
        for cv in self._pills:
            cv.destroy()
        self._pills = []
        for text, tag in parts:
            if text == "PILL":
                t.window_create("end", window=self._pill(tag))
            else:
                t.insert("end", text, tag)
        t.configure(state="disabled")
        t.yview_moveto(0)

    def copy_detail(self):
        txt = self.detail.get("1.0", "end").strip()
        sel = self.tree.selection()
        if sel:  # the result pill is a drawing, so add its text back in
            txt = f"Result: {STYLE[al.status(self.txs[int(sel[0]) - 1][1])][2]}\n" + txt
        self.root.clipboard_clear()
        self.root.clipboard_append(txt)
        self.status.configure(text="Details copied to clipboard")
        self.root.after(2500, lambda: self.status.configure(text=self._status_text()))

    # ------------------------------------------------------------------ background work
    def _busy(self, msg):
        self.status.configure(text=msg)
        self.root.configure(cursor="watch")

    def _run(self, work, done):
        def runner():
            try:
                self.q.put(("ok", done, work()))
            except Exception as ex:  # shown to the user by _poll
                self.q.put(("err", None, (ex, traceback.format_exc())))
        threading.Thread(target=runner, daemon=True).start()

    def _poll(self):
        try:
            while True:
                kind, done, res = self.q.get_nowait()
                self.root.configure(cursor="")
                if kind == "ok":
                    done(res)
                else:
                    ex, tb = res
                    self.status.configure(text=self._status_text())
                    messagebox.showerror(APP_NAME, f"Something went wrong:\n\n{ex}")
                    if sys.stderr:
                        print(tb, file=sys.stderr)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)


def main():
    try:  # sharp text on high-DPI Windows screens
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = TkinterDnD.Tk() if HAVE_DND else tk.Tk()
    app = App(root)
    for p in sys.argv[1:]:  # also works: drop a file onto the .pyw icon, or pass it on the command line
        app.add_files([p])
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        try:
            messagebox.showerror(APP_NAME, traceback.format_exc())
        except Exception:
            raise
