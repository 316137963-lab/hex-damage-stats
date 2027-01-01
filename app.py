from __future__ import annotations

import csv
import json
import os
import queue
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

from damage_data import (
    GROUP_NAMES, LcuClient, MatchData, Player, apply_multiplier,
    fetch_live, find_lockfile_near, group_bonuses,
    ordered_groups, parse_damage, parse_multiplier, parse_paste,
)
from multiplier_dialog import MultiplierSettingsDialog
from multiplier_settings import MultiplierSettings, lookup_multiplier


BG, PANEL, CARD = "#0b1220", "#111d2e", "#17263b"
TEXT, MUTED, BLUE = "#f4f8ff", "#a6b8cf", "#82caff"
COLORS = ("#5bf0c2", "#ffd178", "#c0a5ff")
CARD_BACKGROUNDS = ("#102d2a", "#302a1d", "#25233c")
COL_WIDTHS = (210, 85, 130, 90, 78, 175, 100, 50)
COL_WEIGHTS = (4, 1, 2, 1, 1, 3, 1, 0)
BOMB_GAP = 50_000
UI_FONT, NUMBER_FONT = "Microsoft YaHei UI", "Segoe UI"
BASE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
BUNDLE = Path(getattr(sys, "_MEIPASS", BASE))


def resource_path(name):
    """优先取程序同目录的资源，打包模式下回退到内置资源目录。"""
    for folder in (BASE, BUNDLE):
        candidate = folder / name
        if candidate.exists():
            return candidate
    return None


@dataclass
class PlayerRow:
    key: str
    name: tk.StringVar
    champion: tk.StringVar
    damage: tk.StringVar
    multiplier: tk.StringVar
    bonus: tk.StringVar
    counted: tk.StringVar
    group: tk.StringVar
    frame: ttk.Frame
    damage_entry: ttk.Entry
    multiplier_entry: ttk.Entry
    preset: str
    slot: int | None = None
    counted_label: ttk.Label | None = None
    bonus_label: ttk.Label | None = None
    counted_font: tkfont.Font | None = None


class CheckMark(tk.Frame):
    """自绘复选框：选中显示 ✔（替代 clam 主题默认绘制的 ✖）。"""

    def __init__(self, parent, text, variable, command=None, bg=BG, fg=TEXT, accent=BLUE):
        super().__init__(parent, bg=bg, cursor="hand2")
        self.variable = variable
        self.command = command
        self.accent = accent
        self.box = tk.Canvas(self, width=18, height=18, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self.box.pack(side=tk.LEFT)
        self.label = tk.Label(self, text=text, bg=bg, fg=fg, font=(UI_FONT, 10), cursor="hand2", padx=6)
        self.label.pack(side=tk.LEFT)
        for widget in (self, self.box, self.label):
            widget.bind("<Button-1>", self._toggle)
        self.variable.trace_add("write", lambda *_: self._redraw())
        self._redraw()

    def _toggle(self, _event=None):
        self.variable.set(not self.variable.get())
        if self.command:
            self.command()

    def _redraw(self):
        try:
            if not self.box.winfo_exists():
                return
            self.box.delete("all")
            checked = bool(self.variable.get())
            self.box.create_rectangle(1, 1, 17, 17, outline=self.accent if checked else "#4a5d78",
                                      width=1, fill="#0e1929")
            if checked:
                self.box.create_text(9, 8, text="✔", fill=self.accent, font=("Segoe UI Symbol", 9, "bold"))
        except tk.TclError:
            pass


class DamageGroupingApp:
    def __init__(self, root, settings_path=None):
        self.root = root
        root.title("海克斯大乱斗 · 三组伤害统计")
        icon_path = resource_path("红包.ico")
        if icon_path:
            try:
                root.iconbitmap(str(icon_path))
            except tk.TclError:
                pass
        icon_png = resource_path("红包.png")
        if icon_png:
            try:
                self._icon_photo = tk.PhotoImage(file=str(icon_png))
                root.iconphoto(True, self._icon_photo)
            except tk.TclError:
                pass
        root.geometry("1280x900")
        root.minsize(1120, 740)
        root.configure(bg=BG)
        self.rows = []
        self.match_id = ""
        self.source = "手动录入"
        self.lockfile = None
        self.busy = False
        self.version = 0
        self.replacing = False
        self.events = queue.Queue()
        self.auto_events = queue.Queue()
        self.chat_events = queue.Queue()
        self.auto_busy = False
        self.auto_client = None
        self.auto_last_phase = None
        self.auto_damage_pending = False
        self.auto_damage_succeeded = False
        self.auto_game_id = ""
        self.auto_chat_sent_for = None
        self.chat_retry_key = None
        self.chat_retry_count = 0
        self.chat_busy = False
        self.draft_generation = 0
        self.draft_records = []
        self.draft_match_id = ""
        self.draft_detected_at = None
        self.display_draft_generation = None
        if settings_path is not None:
            settings_file = Path(settings_path)
        elif getattr(sys, "frozen", False):
            settings_file = Path(os.environ.get("LOCALAPPDATA") or BASE) / "HaikesiDamageStats" / "倍率设置.json"
            try:
                settings_file.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        else:
            settings_file = BASE / "倍率设置.json"
        if not settings_file.exists() and getattr(sys, "frozen", False):
            bundled = BUNDLE / "倍率设置.json"
            if bundled.exists() and bundled != settings_file:
                try:
                    settings_file.write_bytes(bundled.read_bytes())
                except OSError:
                    pass
        self.settings = MultiplierSettings(settings_file)
        self.settings_load_error = ""
        try:
            self.settings.load()
        except (OSError, ValueError) as exc:
            self.settings_load_error = str(exc)
        self.settings_dialog = None
        self.action_buttons = []
        self.build_styles()
        self.build_ui()
        for group in ordered_groups():
            self.add_row(group=GROUP_NAMES[group])
        self.status.set("选英雄时按位置自动分组；打完自动读取本局伤害，确认齐全后发到结算聊天。")
        if self.settings_load_error:
            self.status.set("倍率设置读取失败，暂用默认倍率。请点“倍率设置”检查后保存：" + self.settings_load_error)
        root.after(100, self.poll_events)
        root.after(300, self.poll_champ_select)

    def build_styles(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=(UI_FONT, 10))
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Card.TFrame", background=CARD)
        style.configure("Row.TFrame", background="#162438")
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("Muted.TLabel", background=BG, foreground=MUTED)
        style.configure("TButton", padding=(12, 8), background="#22344c", foreground=TEXT, borderwidth=0)
        style.map("TButton", background=[("active", "#304a68"), ("disabled", "#172333")],
                  foreground=[("disabled", "#64768d")])
        style.configure("Accent.TButton", background=BLUE, foreground=BG, font=(UI_FONT, 10, "bold"))
        style.map("Accent.TButton", background=[("active", "#a1d1ff")])
        style.configure("Send.TButton", background=COLORS[0], foreground=BG,
                        font=(UI_FONT, 11, "bold"), padding=(20, 10))
        style.map("Send.TButton", background=[("active", "#92ffda"), ("disabled", "#245648")],
                  foreground=[("disabled", "#99c4b6")])
        style.configure("Quiet.TButton", padding=(9, 6), font=(UI_FONT, 9))
        style.configure("TCheckbutton", background=BG, foreground=TEXT, padding=4)
        style.map("TCheckbutton", background=[("active", BG)])
        style.configure("TEntry", fieldbackground=BG, foreground=TEXT, insertcolor=TEXT, padding=7)
        style.configure("Invalid.TEntry", fieldbackground="#602e3b", foreground="#ffffff")
        style.configure("Damage.TEntry", fieldbackground="#0e1929", font=(NUMBER_FONT, 14, "bold"), padding=(8, 10))
        style.configure("Invalid.Damage.TEntry", fieldbackground="#602e3b", foreground="#ffffff")
        style.configure("Row.TEntry", fieldbackground="#0e1929", padding=(7, 10))
        style.configure("TScrollbar", background="#34465e", troughcolor=PANEL, borderwidth=0, arrowsize=12)
        style.configure("TCombobox", fieldbackground=BG, foreground=TEXT, padding=7, arrowcolor=TEXT)
        style.map("TCombobox", fieldbackground=[("readonly", BG)], foreground=[("readonly", TEXT)])
        self.root.option_add("*TCombobox*Listbox.background", BG)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)

    def button(self, parent, text, command, accent=False, style=None):
        button = ttk.Button(parent, text=text, command=command, style=style or ("Accent.TButton" if accent else "TButton"))
        button.pack(side=tk.LEFT, padx=(0, 8))
        self.action_buttons.append(button)
        return button

    def build_ui(self):
        outer = ttk.Frame(self.root, padding=20)
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(4, weight=1)
        title = ttk.Frame(outer)
        title.grid(row=0, column=0, sticky="ew", pady=(0, 16))
        ttk.Label(title, text="海克斯大乱斗", font=(UI_FONT, 22, "bold")).pack(side=tk.LEFT)
        ttk.Label(title, text="三组伤害看板", style="Muted.TLabel", font=(UI_FONT, 11)).pack(side=tk.LEFT, padx=18)
        self.settings_button = ttk.Button(title, text="倍率设置", command=self.open_multiplier_settings, width=10)
        self.settings_button.pack(side=tk.RIGHT)
        cards = ttk.Frame(outer)
        cards.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        self.total = tk.StringVar(value="待录入")
        self.coverage = tk.StringVar()
        self.group_totals = [tk.StringVar() for _ in GROUP_NAMES]
        self.group_shares = [tk.StringVar() for _ in GROUP_NAMES]
        self.metric_labels = []
        self.metric_fonts = []
        self.group_labels = []
        self.group_rows = []
        self.group_rank_labels = []
        self.group_title_labels = []
        self.metric_progress = [tk.DoubleVar(value=0) for _ in range(4)]
        style = ttk.Style()

        # 左侧：全队合计卡片
        cards.columnconfigure(0, weight=0, minsize=300)
        cards.columnconfigure(1, weight=1)
        total_card = tk.Frame(cards, bg=CARD, height=244, width=300)
        total_card.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        total_card.pack_propagate(False)
        tk.Frame(total_card, bg=BLUE, height=3).pack(fill=tk.X)
        inner = tk.Frame(total_card, bg=CARD)
        inner.pack(fill=tk.BOTH, expand=True, padx=16, pady=(10, 8))
        ttk.Label(inner, text="全队计入伤害", background=CARD, foreground=BLUE, font=(UI_FONT, 11, "bold")).pack(anchor="w")
        total_font = tkfont.Font(root=self.root, family=NUMBER_FONT, size=34, weight="bold")
        total_number = ttk.Label(inner, textvariable=self.total, background=CARD, foreground=BLUE, font=total_font, anchor="w")
        total_number.pack(fill=tk.X, pady=(8, 2))
        self.metric_labels.append(total_number)
        self.metric_fonts.append(total_font)
        total_number.bind("<Configure>", lambda _, n=total_number, v=self.total, f=total_font: self.fit_metric(n, v, f))
        self.total.trace_add("write", lambda *_, n=total_number, v=self.total, f=total_font: self.fit_metric(n, v, f))
        style.configure("Metric0.Horizontal.TProgressbar", background=BLUE, troughcolor=BG, borderwidth=0, thickness=4)
        ttk.Progressbar(inner, variable=self.metric_progress[0], maximum=100,
                        style="Metric0.Horizontal.TProgressbar").pack(fill=tk.X, pady=(8, 10))
        ttk.Label(inner, textvariable=self.coverage, background=CARD, foreground=MUTED, font=(UI_FONT, 9)).pack(anchor="w")

        # 右侧：三组按伤害由高到低纵向排列
        board = ttk.Frame(cards)
        board.grid(row=0, column=1, sticky="nsew")
        board.columnconfigure(0, weight=1)
        for index in range(len(GROUP_NAMES)):
            color = COLORS[index]
            background = CARD_BACKGROUNDS[index]
            board.rowconfigure(index, weight=1, uniform="rankrows")
            row = tk.Frame(board, bg=background, height=76)
            row.grid(row=index, column=0, sticky="ew", pady=(0, 6) if index < len(GROUP_NAMES) - 1 else 0)
            row.grid_propagate(False)
            row.columnconfigure(2, weight=1)
            tk.Frame(row, bg=color, width=4).grid(row=0, column=0, rowspan=3, sticky="ns")
            rank_label = tk.Label(row, text="—", bg=background, fg=color, font=(UI_FONT, 11, "bold"),
                                  width=7, anchor="w")
            rank_label.grid(row=0, column=1, rowspan=2, sticky="w", padx=(12, 4))
            title_label = tk.Label(row, text=GROUP_NAMES[index], bg=background, fg=color,
                                   font=(UI_FONT, 12, "bold"))
            title_label.grid(row=0, column=2, sticky="w", pady=(7, 0))
            tk.Label(row, textvariable=self.group_shares[index], bg=background, fg=MUTED,
                     font=(UI_FONT, 9)).grid(row=1, column=2, sticky="w")
            number_font = tkfont.Font(root=self.root, family=NUMBER_FONT, size=26, weight="bold")
            number = tk.Label(row, textvariable=self.group_totals[index], bg=background, fg=color,
                              font=number_font, anchor="e")
            number.grid(row=0, column=3, rowspan=2, sticky="e", padx=(8, 14))
            self.metric_labels.append(number)
            self.metric_fonts.append(number_font)
            number.bind("<Configure>", lambda _, n=number, v=self.group_totals[index], f=number_font: self.fit_metric(n, v, f, 26))
            self.group_totals[index].trace_add(
                "write", lambda *_, n=number, v=self.group_totals[index], f=number_font: self.fit_metric(n, v, f, 26))
            progress_style = f"Metric{index + 1}.Horizontal.TProgressbar"
            style.configure(progress_style, background=color, troughcolor=BG, borderwidth=0, thickness=4)
            ttk.Progressbar(row, variable=self.metric_progress[index + 1], maximum=100,
                            style=progress_style).grid(row=2, column=1, columnspan=3, sticky="ew",
                                                       padx=(12, 14), pady=(0, 8))
            self.group_rows.append(row)
            self.group_rank_labels.append(rank_label)
            self.group_title_labels.append(title_label)

        actions = ttk.Frame(outer)
        actions.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        self.button(actions, "读取最近一局伤害", self.detect_recent, True)
        self.button(actions, "读取选人 / 对局名单", self.detect_live)
        self.button(actions, "按位置分 3 组", self.group_by_position)
        utilities = ttk.Frame(actions)
        utilities.pack(side=tk.RIGHT)
        self.button(utilities, "选择游戏目录", self.choose_directory, style="Quiet.TButton")
        self.button(utilities, "粘贴伤害", self.open_paste, style="Quiet.TButton")
        self.button(utilities, "演示数据", self.load_demo, style="Quiet.TButton")
        watcher = ttk.Frame(outer)
        watcher.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        watcher.columnconfigure(2, weight=1)
        self.auto_enabled = tk.BooleanVar(value=True)
        CheckMark(watcher, "选英雄时自动分组", self.auto_enabled, command=self.toggle_auto).grid(row=0, column=0, sticky="w")
        self.auto_chat_enabled = tk.BooleanVar(value=True)
        CheckMark(watcher, "伤害确认后自动发结算聊天", self.auto_chat_enabled).grid(row=0, column=1, sticky="w", padx=(12, 16))
        self.auto_status = tk.StringVar(value="自动分组：正在连接客户端…")
        auto_label = ttk.Label(watcher, textvariable=self.auto_status, style="Muted.TLabel", wraplength=490, font=(UI_FONT, 9), anchor="e")
        auto_label.grid(row=0, column=2, sticky="ew")
        watcher.bind("<Configure>", lambda event: auto_label.configure(wraplength=max(260, event.width - 550)))

        panel = ttk.Frame(outer, style="Panel.TFrame", padding=(14, 12))
        panel.grid(row=4, column=0, sticky="nsew")
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(2, weight=1)
        toolbar = ttk.Frame(panel, style="Panel.TFrame")
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        ttk.Label(toolbar, text="队员伤害", background=PANEL, font=(UI_FONT, 12, "bold")).pack(side=tk.LEFT)
        ttk.Label(toolbar, text="按选人位置：1 + 2  /  3  /  4 + 5", background=PANEL, foreground=MUTED, font=(UI_FONT, 9)).pack(side=tk.LEFT, padx=16)
        add = ttk.Button(toolbar, text="+ 添加队员", command=self.add_row)
        add.pack(side=tk.RIGHT)
        self.action_buttons.append(add)
        header = ttk.Frame(panel, style="Panel.TFrame")
        header.grid(row=1, column=0, sticky="ew", padx=(0, 12))
        for i, (label, width) in enumerate(zip(("队员（选人顺序）", "英雄", "原始伤害", "基础倍率", "单人加成", "计入伤害", "分组", ""), COL_WIDTHS)):
            header.columnconfigure(i, weight=COL_WEIGHTS[i], minsize=width)
            ttk.Label(header, text=label, background=PANEL, foreground=BLUE if i == 5 else MUTED,
                      font=(UI_FONT, 10, "bold") if i == 5 else (UI_FONT, 9)).grid(row=0, column=i, sticky="e" if i in (2, 5) else "w", padx=8 if i == 5 else 3, pady=(0, 8))

        scroll = ttk.Frame(panel, style="Panel.TFrame")
        scroll.grid(row=2, column=0, sticky="nsew")
        self.canvas = tk.Canvas(scroll, bg=PANEL, highlightthickness=0, height=300)
        bar = ttk.Scrollbar(scroll, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=bar.set)
        bar.pack(side=tk.RIGHT, fill=tk.Y)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.rows_frame = ttk.Frame(self.canvas, style="Panel.TFrame")
        window = self.canvas.create_window((0, 0), window=self.rows_frame, anchor="nw")
        self.rows_frame.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(window, width=event.width))
        self.canvas.bind("<Enter>", lambda _: self.canvas.bind_all("<MouseWheel>", self.scroll_rows))
        self.canvas.bind("<Leave>", lambda _: self.canvas.unbind_all("<MouseWheel>"))

        footer = ttk.Frame(outer)
        footer.grid(row=6, column=0, sticky="ew", pady=(10, 0))
        self.send_button = self.button(footer, "发送伤害统计", self.send_damage_stats, style="Send.TButton")
        self.button(footer, "导出 CSV", self.export_csv)
        self.button(footer, "保存 JSON", self.export_json)
        self.button(footer, "清空", self.clear_rows)
        ttk.Label(footer, text="基础倍率可编辑；空白伤害 = 待获取。", style="Muted.TLabel").pack(side=tk.RIGHT)
        information = ttk.Frame(outer)
        information.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        information.columnconfigure(0, weight=1)
        self.status = tk.StringVar()
        status_label = ttk.Label(information, textvariable=self.status, wraplength=1200, style="Muted.TLabel", font=(UI_FONT, 9))
        status_label.grid(row=0, column=0, sticky="ew")
        self.source_text = tk.StringVar(value="来源：手动录入    |    口径：对英雄伤害")
        source_label = ttk.Label(information, textvariable=self.source_text, foreground=MUTED, wraplength=1200, font=(UI_FONT, 9))
        source_label.grid(row=1, column=0, sticky="ew", pady=(3, 0))
        information.bind("<Configure>", lambda event: [label.configure(wraplength=event.width) for label in (status_label, source_label)])
        self.chat_status = tk.StringVar(value="点击“发送伤害统计”，将当前表格的统计发到结算聊天。")
        chat_label = ttk.Label(outer, textvariable=self.chat_status, foreground=BLUE, wraplength=1200, font=(UI_FONT, 9))
        chat_label.grid(row=7, column=0, sticky="ew", pady=(7, 0))
        outer.bind("<Configure>", lambda event: chat_label.configure(wraplength=max(600, event.width - 40)))
        ttk.Label(outer, text="计入伤害 = 原始伤害 × 基础倍率 × 单人加成    ·    单人组自动 ×2    ·    基础倍率可在右上角设置",
                  style="Muted.TLabel", font=(UI_FONT, 9)).grid(row=8, column=0, sticky="w", pady=(6, 0))
        rank_row = tk.Frame(outer, bg=BG)
        rank_row.grid(row=9, column=0, sticky="w", pady=(4, 0))
        self.bomb_label = tk.Label(rank_row, text="💣", bg=BG, fg="#ff6b6b", font=("Segoe UI Emoji", 12))
        self.rank_text = tk.StringVar(value="")
        self.rank_label = tk.Label(rank_row, textvariable=self.rank_text, bg=BG, fg=COLORS[0],
                                   font=(UI_FONT, 10, "bold"))
        self.rank_label.pack(side=tk.LEFT)

    def fit_metric(self, label, value, number_font, max_size=36):
        available = label.winfo_width() - 4
        if available < 40:
            return
        text = value.get()
        for size in range(max_size, 11, -1):
            number_font.configure(size=size)
            if number_font.measure(text) <= available:
                break

    def scroll_rows(self, event):
        self.canvas.yview_scroll(-int(event.delta / 120), "units")

    def base_multiplier(self, name):
        return lookup_multiplier(name, self.settings.rules)

    def open_multiplier_settings(self):
        if self.settings_dialog is not None and self.settings_dialog.winfo_exists():
            self.settings_dialog.lift()
            self.settings_dialog.focus_set()
            return
        current_players = [(row.name.get(), row.multiplier.get()) for row in self.active_rows()]
        self.settings_dialog = MultiplierSettingsDialog(
            self.root, self.settings.rules, current_players, self.save_multiplier_settings,
        )
        if self.settings_load_error:
            self.settings_dialog.error.set("已有配置未能读取，以下是默认值。请检查后再保存：" + self.settings_load_error)

    def save_multiplier_settings(self, rules):
        self.settings.save(rules)
        self.settings_load_error = ""
        was_replacing = self.replacing
        self.replacing = True
        try:
            for record in self.draft_records:
                record["multiplier"] = self.base_multiplier(record["name"])
            for row in self.rows:
                row.preset = self.base_multiplier(row.name.get())
                row.multiplier.set(row.preset)
        finally:
            self.replacing = was_replacing
        self.edited()
        self.status.set(f"已保存 {len(self.settings.rules)} 位队员的基础倍率，当前伤害统计已更新。")

    def add_row(self, name="", champion="", damage="", group=GROUP_NAMES[0], key="", multiplier=None, slot=None):
        frame = ttk.Frame(self.rows_frame, style="Row.TFrame", padding=(0, 5))
        frame.pack(fill=tk.X, pady=(0, 5))
        name_var = tk.StringVar(value=name)
        champion_var = tk.StringVar(value=champion)
        damage_var = tk.StringVar(value=damage)
        preset = self.base_multiplier(name)
        multiplier_var = tk.StringVar(value=preset if multiplier is None else multiplier)
        bonus_var = tk.StringVar(value="—")
        counted_var = tk.StringVar(value="—")
        group_var = tk.StringVar(value=group)
        entries = [ttk.Entry(frame, textvariable=name_var, width=1, style="Row.TEntry"),
                   ttk.Entry(frame, textvariable=champion_var, width=1, style="Row.TEntry"),
                   ttk.Entry(frame, textvariable=damage_var, width=1, style="Damage.TEntry"),
                   ttk.Entry(frame, textvariable=multiplier_var, justify=tk.CENTER, width=1, style="Row.TEntry")]
        entries[2].configure(justify=tk.RIGHT)
        bonus_label = ttk.Label(frame, textvariable=bonus_var, background="#162438", foreground=MUTED, anchor="center", font=(NUMBER_FONT, 12, "bold"))
        counted_font = tkfont.Font(root=self.root, family=NUMBER_FONT, size=20, weight="bold")
        counted_label = ttk.Label(frame, textvariable=counted_var, background="#162438", foreground=TEXT, anchor="e", font=counted_font)
        counted_label.bind("<Configure>", lambda _: self.fit_metric(counted_label, counted_var, counted_font, 20))
        counted_var.trace_add("write", lambda *_: self.fit_metric(counted_label, counted_var, counted_font, 20))
        combo = ttk.Combobox(frame, textvariable=group_var, values=GROUP_NAMES, state="readonly", width=9)
        row = PlayerRow(key, name_var, champion_var, damage_var, multiplier_var, bonus_var, counted_var, group_var,
                        frame, entries[2], entries[3], preset, slot, counted_label, bonus_label, counted_font)
        remove = ttk.Button(frame, text="移除", command=lambda: self.remove_row(row), style="Quiet.TButton", width=4, padding=(3, 6))
        widgets = [*entries, bonus_label, counted_label, combo, remove]
        for i, widget in enumerate(widgets):
            frame.columnconfigure(i, weight=COL_WEIGHTS[i], minsize=COL_WIDTHS[i])
            widget.grid(row=0, column=i, sticky="ew", padx=8 if i == 5 else 3)
        name_var.trace_add("write", lambda *_: self.name_changed(row))
        for variable in (champion_var, damage_var, multiplier_var, group_var):
            variable.trace_add("write", self.edited)
        self.rows.append(row)
        self.edited()
        return row

    def name_changed(self, row):
        preset = self.base_multiplier(row.name.get())
        old_preset, row.preset = row.preset, preset
        if not self.replacing and row.multiplier.get() == old_preset:
            row.multiplier.set(preset)
        self.edited()

    def edited(self, *_):
        self.version += 1
        if not self.replacing:
            if self.source not in ("手动录入", "演示数据") and "手动编辑" not in self.source_text.get():
                self.source_text.set(self.source_text.get() + " · 含手动编辑")
            self.recalculate()

    def remove_row(self, row):
        row.frame.destroy()
        self.rows.remove(row)
        self.edited()

    def clear_rows(self):
        self.remember_draft_edits()
        self.display_draft_generation = None
        self.replacing = True
        for row in self.rows:
            row.frame.destroy()
        self.rows.clear()
        self.replacing = False
        self.match_id, self.source = "", "手动录入"
        self.source_text.set("来源：手动录入    |    口径：对英雄伤害")
        self.status.set("已清空。添加队员或检测游戏数据后开始统计。")
        self.edited()

    def active_rows(self):
        return [row for row in self.rows if row.name.get().strip() or row.damage.get().strip()]

    def row_bonuses(self):
        rows = self.active_rows()
        return {id(row): bonus for row, bonus in zip(rows, group_bonuses([row.group.get() for row in rows]))}

    def recalculate(self):
        totals = [0] * len(GROUP_NAMES)
        filled = [0] * len(GROUP_NAMES)
        counts = [0] * len(GROUP_NAMES)
        bonuses = self.row_bonuses()
        invalid = 0
        for row in self.rows:
            if id(row) not in bonuses:
                row.bonus.set("—")
                row.counted.set("—")
                row.damage_entry.configure(style="Damage.TEntry")
                row.multiplier_entry.configure(style="Row.TEntry")
                row.counted_label.configure(foreground=MUTED)
                continue
            group = GROUP_NAMES.index(row.group.get())
            counts[group] += 1
            bonus = bonuses[id(row)]
            row.bonus.set(f"×{bonus}")
            row.bonus_label.configure(foreground=COLORS[1] if bonus == 2 else MUTED)
            try:
                amount = parse_damage(row.damage.get())
                row.damage_entry.configure(style="Damage.TEntry")
            except ValueError:
                amount = None
                invalid += 1
                row.damage_entry.configure(style="Invalid.Damage.TEntry")
            try:
                multiplier = parse_multiplier(row.multiplier.get())
                row.multiplier_entry.configure(style="Row.TEntry")
            except ValueError:
                multiplier = None
                invalid += 1
                row.multiplier_entry.configure(style="Invalid.TEntry")
            counted = apply_multiplier(amount, multiplier * bonus) if multiplier is not None else None
            row.counted.set(f"{counted:,}" if counted is not None else ("倍率有误" if amount is not None else "—"))
            row.counted_label.configure(foreground=COLORS[group] if counted is not None else MUTED)
            if counted is not None:
                totals[group] += counted
                filled[group] += 1
        known, count, total = sum(filled), len(bonuses), sum(totals)
        self.total.set(f"{total:,}" if known else "待录入")
        suffix = f" · {invalid} 项格式错误" if invalid else (" · 数据未齐" if known < count else "")
        self.coverage.set(f"已填 {known}/{count} 人" + suffix)
        self.metric_progress[0].set(100 * known / count if count else 0)
        for i in range(len(GROUP_NAMES)):
            self.group_totals[i].set(f"{totals[i]:,}" if filled[i] else ("—" if not counts[i] else "待录入"))
            share = f"{totals[i] / total:.1%}" if total else "—"
            self.group_shares[i].set(f"{counts[i]} 人 · 已填 {filled[i]}/{counts[i]} · 占已填 {share}")
            self.metric_progress[i + 1].set(100 * totals[i] / total if total else 0)
        self.update_ranking(totals, count > 0 and known == count and invalid == 0)
        self.remember_draft_edits()

    def group_titles(self):
        """三组的显示名：该组队员所选英雄名（+ 连接），没有英雄时回退为第 N 组。"""
        rows = self.active_rows()
        titles = []
        for group in GROUP_NAMES:
            champions = []
            for row in rows:
                if row.group.get() == group:
                    champion = row.champion.get().strip()
                    if champion and champion not in champions:
                        champions.append(champion)
            titles.append(" + ".join(champions) if champions else group)
        return titles

    def update_ranking(self, totals, complete):
        titles = self.group_titles()
        for index, title in enumerate(titles):
            self.group_title_labels[index].configure(text=title)
        order = sorted(range(len(GROUP_NAMES)), key=lambda i: (-totals[i], i))
        for position, index in enumerate(order, 1):
            self.group_rows[index].grid_configure(row=position - 1)
            self.group_rank_labels[index].configure(text=f"第 {position} 名" if complete else "—")
        if not complete:
            self.rank_text.set("")
            self.bomb_label.pack_forget()
            return
        ranking = "   ".join(f"{position}. {titles[i]} {totals[i]:,}" for position, i in enumerate(order, 1))
        top, bottom = order[0], order[-1]
        gap = totals[top] - totals[bottom]
        if gap >= BOMB_GAP:
            self.rank_text.set(
                f"伤害排名：{ranking}    第 1 名 {titles[top]} 领先倒数第一 {titles[bottom]} "
                f"{gap:,}（相差 ≥ {BOMB_GAP:,}）"
            )
            self.rank_label.configure(fg="#ff6b6b")
            self.bomb_label.pack(side=tk.LEFT, before=self.rank_label, padx=(0, 6))
        else:
            self.rank_text.set(f"伤害排名：{ranking}")
            self.rank_label.configure(fg=COLORS[0])
            self.bomb_label.pack_forget()

    def group_by_position(self):
        try:
            rows = self.active_rows()
            if not rows and len(self.rows) == 5:
                rows = self.rows
            groups = ordered_groups(len(rows))
        except ValueError as exc:
            messagebox.showinfo("暂不能分组", str(exc), parent=self.root)
            return
        self.replacing = True
        for row, group in zip(rows, groups):
            row.group.set(GROUP_NAMES[group])
        self.replacing = False
        self.recalculate()
        self.status.set("已按名单顺序分组：第 1、2 位一组，第 3 位单独一组，第 4、5 位一组；单人组自动 ×2。")

    def load_demo(self):
        self.clear_rows()
        self.replacing = True
        for name, champion, damage, group in [
            ("蓝莓汽水", "泽丽", "18,560", 0),
            ("不吃香菜", "阿狸", "14,230", 0),
            ("夜行灯", "锤石", "8,940", 1),
            ("晴天雨", "蒙多", "6,780", 2),
            ("木木的朋友", "卡莎", "21,340", 2),
        ]:
            self.add_row(name, champion, damage, GROUP_NAMES[group])
        self.replacing = False
        self.source = "演示数据"
        self.source_text.set("来源：演示数据（非真实对局）    |    口径：对英雄伤害")
        self.status.set("演示：第 1 组 32,790；第 2 组 17,880（单人 ×2）；第 3 组 28,120。")
        self.recalculate()

    def open_paste(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("粘贴队员伤害")
        dialog.geometry("560x420")
        dialog.configure(bg=BG)
        dialog.transient(self.root)
        ttk.Label(dialog, text="每行：队员名字 + 伤害。按完整名字匹配，未匹配会新增。", wraplength=520).pack(padx=16, pady=(16, 8), anchor="w")
        ttk.Label(dialog, text="例如：蓝莓汽水 18,560\n不吃香菜, 1.2万\nPlayer Name#1234 12.3k", style="Muted.TLabel").pack(padx=16, anchor="w")
        text = tk.Text(dialog, bg=BG, fg=TEXT, insertbackground=TEXT, relief=tk.FLAT, padx=8, pady=8)
        text.pack(fill=tk.BOTH, expand=True, padx=16, pady=12)
        # Do not read the clipboard automatically; users paste the text they choose.
        buttons = ttk.Frame(dialog, padding=16)
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="填入表格", command=lambda: self.import_text(text.get("1.0", tk.END), dialog)).pack(side=tk.RIGHT)
        text.focus_set()

    def import_text(self, raw, dialog=None):
        parsed, invalid = parse_paste(raw)
        if invalid or not parsed:
            detail = "、".join(map(str, invalid[:12]))
            messagebox.showinfo("请检查粘贴格式", f"第 {detail} 行无法识别，尚未修改表格。" if invalid else "请先粘贴队员名字和伤害。", parent=dialog or self.root)
            return False
        # Ambiguous names must not overwrite another player's damage.
        names = [row.name.get().strip() for row in self.rows if row.name.get().strip()]
        duplicate = next((name for name, _ in parsed if names.count(name) > 1), None)
        if duplicate:
            messagebox.showinfo("队员重名", f"表格中有多个“{duplicate}”，请补充区分信息后重试。", parent=dialog or self.root)
            return False
        existing = {row.name.get().strip(): row for row in self.rows if row.name.get().strip()}
        for name, damage in parsed:
            row = existing.get(name)
            if row is None:
                row = next((row for row in self.rows if not row.name.get().strip() and not row.damage.get().strip()), None)
                if row is None:
                    row = self.add_row()
                row.name.set(name)
                existing[name] = row
            row.damage.set(str(damage))
        self.source_text.set(f"来源：{self.source} + 粘贴/手动编辑    |    口径：对英雄伤害")
        self.status.set(f"已填入 {len(parsed)} 行伤害，分组保持原选择。")
        if dialog:
            dialog.destroy()
        return True

    def toggle_auto(self):
        if self.auto_enabled.get():
            self.auto_last_phase = None
        self.auto_status.set("自动分组：等待选英雄界面…" if self.auto_enabled.get() else "自动分组已关闭")

    def poll_champ_select(self):
        if not self.auto_enabled.get() or self.busy:
            self.root.after(2000, self.poll_champ_select)
            return
        if self.auto_busy:
            return
        self.auto_busy = True
        lockfile = self.lockfile
        expected_game_id = self.auto_game_id
        has_draft = bool(self.draft_records)
        should_monitor_damage = self.auto_damage_pending

        def run():
            try:
                if self.auto_client is None:
                    self.auto_client = LcuClient.connect(lockfile)
                phase = self.auto_client.get("/lol-gameflow/v1/gameflow-phase")
                game_id = expected_game_id
                if phase in ("GameStart", "InProgress", "WaitingForStats", "PreEndOfGame", "EndOfGame"):
                    try:
                        session = self.auto_client.get("/lol-gameflow/v1/session")
                        game_data = session.get("gameData", {}) if isinstance(session, dict) else {}
                        candidate = str(game_data.get("gameId") or "") if isinstance(game_data, dict) else ""
                        if candidate.isdecimal() and int(candidate) > 0:
                            game_id = candidate
                    except (RuntimeError, AttributeError, TypeError):
                        pass
                if phase == "ChampSelect":
                    data = self.auto_client.champ_select()
                elif phase in ("WaitingForStats", "PreEndOfGame", "EndOfGame") and should_monitor_damage and (has_draft or game_id):
                    data = self.auto_client.recent_damage()
                else:
                    data = None
                self.auto_events.put((phase, data, None, game_id))
            except Exception as exc:
                self.auto_client = None
                self.auto_events.put((None, None, str(exc), expected_game_id))

        threading.Thread(target=run, daemon=True).start()

    def handle_auto_result(self, phase, data, error, game_id=""):
        if not self.auto_enabled.get():
            return
        if game_id:
            self.auto_game_id = game_id
            if self.draft_records and phase in ("GameStart", "InProgress", "WaitingForStats", "PreEndOfGame", "EndOfGame"):
                self.draft_match_id = game_id
                if self.display_draft_generation == self.draft_generation:
                    self.match_id = game_id
            if phase in ("GameStart", "InProgress"):
                self.auto_damage_pending = True
                self.auto_damage_succeeded = False
            elif phase in ("WaitingForStats", "PreEndOfGame", "EndOfGame") and not self.auto_damage_succeeded:
                self.auto_damage_pending = True
        if error:
            label = "结算伤害暂不可读" if self.auto_damage_pending else "自动分组暂不可用"
            self.auto_status.set(label + "：" + error + "（将自动重试）")
            return
        if self.busy:
            return
        if phase == "ChampSelect" and data is not None:
            self.apply_selection(data, force_new=self.auto_last_phase != "ChampSelect")
            self.auto_status.set("已自动分组：第 1、2 位 / 第 3 位 / 第 4、5 位")
        elif phase in ("WaitingForStats", "PreEndOfGame", "EndOfGame") and self.auto_damage_pending:
            if data is None:
                message = "等待结算伤害同步…"
            elif self.auto_game_id and data.match_id != self.auto_game_id:
                message = "结算记录尚未更新到本局；继续重试，避免显示旧对局伤害"
            elif self.draft_matches(data) is None:
                if self.draft_records or not self.auto_game_id:
                    message = "已等待结算数据，但还未确认是本局；继续重试，避免显示旧对局伤害"
                else:
                    self.apply_match(data)
                    message = self.finish_auto_damage(data, "已自动读取当前对局伤害；未记录选人顺序，请核对分组")
            else:
                self.apply_match(data)
                message = self.finish_auto_damage(data, "已自动读取本局伤害")
            self.auto_status.set(message)
        else:
            labels = {
                "None": "等待客户端登录", "Lobby": "等待进入选英雄界面",
                "Matchmaking": "正在匹配，等待选英雄", "ReadyCheck": "等待接受对局",
                "GameStart": "对局即将开始，已保留分组",
                "InProgress": "对局进行中，已保留分组" if self.draft_records else "对局进行中；下一次选英雄时自动分组",
                "WaitingForStats": "等待结算伤害同步；分组已保留",
                "PreEndOfGame": "等待结算伤害同步；分组已保留",
                "EndOfGame": ("结算完成，正在读取本局伤害" if self.auto_damage_pending else
                                 "已结算；本局伤害已读取" if self.auto_damage_succeeded else
                                 "已结算；未记录本局名单，可点读取最近一局伤害"),
            }
            self.auto_status.set("自动分组：" + labels.get(phase, "等待进入选英雄界面"))
        self.auto_last_phase = phase

    def finish_auto_damage(self, data, prefix):
        if all(player.damage is not None for player in data.players):
            self.auto_damage_pending = False
            self.auto_damage_succeeded = True
            self.start_auto_chat(data.match_id)
            if self.auto_chat_enabled.get():
                return prefix + "；正在发结算聊天"
            return prefix
        self.auto_damage_pending = True
        self.auto_damage_succeeded = False
        return "本局伤害部分同步，已先显示；等待完整数据后再发聊天"

    @staticmethod
    def player_aliases(key, name):
        aliases = set()
        if key:
            aliases.add(("key", str(key).strip().casefold()))
        text = str(name or "").strip().casefold()
        if text:
            aliases.add(("name", text))
        return aliases

    def remember_draft_edits(self):
        if self.display_draft_generation is None or self.display_draft_generation != self.draft_generation:
            return
        by_slot = {record["slot"]: record for record in self.draft_records}
        for row in self.rows:
            record = by_slot.get(row.slot)
            if record is not None:
                record["group"] = row.group.get()
                record["multiplier"] = row.multiplier.get()
                record["champion"] = row.champion.get()

    def apply_selection(self, data, force_new=False):
        if len(data.players) != 5:
            raise ValueError("等待选英雄名单中的 5 位队员到齐")
        slots = [player.slot if player.slot is not None else index for index, player in enumerate(data.players)]
        if len(set(slots)) != 5:
            raise ValueError("选英雄名单位置重复，等待客户端更新")
        new_draft = force_new or not self.draft_records or (
            bool(data.match_id and self.draft_match_id) and data.match_id != self.draft_match_id
        ) or set(slots) != {record["slot"] for record in self.draft_records}
        if new_draft:
            self.clear_rows()
            self.draft_generation += 1
            self.draft_match_id = data.match_id
            self.auto_game_id = data.match_id
            self.draft_detected_at = datetime.now(timezone.utc).timestamp()
            self.draft_records = []
            for player, slot, group in zip(data.players, slots, ordered_groups()):
                self.draft_records.append({
                    "slot": slot, "key": player.key, "name": player.name,
                    "group": GROUP_NAMES[group], "multiplier": self.base_multiplier(player.name),
                    "champion": player.champion,
                    "aliases": self.player_aliases(player.key, player.name),
                })
            self.replacing = True
            for player, record in zip(data.players, self.draft_records):
                self.add_row(player.name, player.champion, "", record["group"], player.key,
                             record["multiplier"], record["slot"])
            self.replacing = False
            self.match_id, self.source = data.match_id, data.source
            self.source_text.set("来源：" + data.source + "    |    已按选人位置分成 2 / 1 / 2 人")
            self.display_draft_generation = self.draft_generation
            self.auto_damage_pending = True
            self.auto_damage_succeeded = False
            self.auto_chat_sent_for = None
            self.status.set("已自动分组：第 1、2 位一组，第 3 位单独一组，第 4、5 位一组。单人组自动 ×2；可手动调整。")
        else:
            self.remember_draft_edits()
            self.auto_damage_pending = True
            by_slot = {record["slot"]: record for record in self.draft_records}
            displayed = self.display_draft_generation == self.draft_generation
            rows_by_slot = {row.slot: row for row in self.rows} if displayed else {}
            self.replacing = True
            for player, slot in zip(data.players, slots):
                record = by_slot[slot]
                if record["multiplier"] == self.base_multiplier(record["name"]):
                    record["multiplier"] = self.base_multiplier(player.name)
                record["key"], record["name"] = player.key, player.name
                record["champion"] = player.champion
                record["aliases"].update(self.player_aliases(player.key, player.name))
                row = rows_by_slot.get(slot)
                if row is not None:
                    row.key = player.key
                    for variable, value in ((row.name, player.name), (row.champion, player.champion),
                                            (row.multiplier, record["multiplier"])):
                        if variable.get() != value:
                            variable.set(value)
            self.replacing = False
            if data.match_id:
                self.draft_match_id = data.match_id
                if displayed:
                    self.match_id = data.match_id
        self.recalculate()

    def draft_matches(self, data):
        if len(data.players) != 5 or len(self.draft_records) != 5:
            return None
        if data.match_id and self.draft_match_id and data.match_id != self.draft_match_id:
            return None
        if data.match_id and not self.draft_match_id:
            # A historical match with the same five friends must not inherit a new draft's groups.
            try:
                started = float(data.started)
                started = started / 1000 if started > 10**11 else started
            except (TypeError, ValueError):
                try:
                    started = datetime.fromisoformat(data.started.replace("Z", "+00:00")).timestamp()
                except (AttributeError, TypeError, ValueError, OverflowError):
                    return None
            if started < self.draft_detected_at - 120:
                return None
        matched = [None] * len(data.players)
        used = set()
        for index, player in enumerate(data.players):
            aliases = self.player_aliases(player.key, player.name)
            candidates = [record for record in self.draft_records
                          if id(record) not in used and aliases & record["aliases"]]
            if len(candidates) > 1:
                return None
            if len(candidates) == 1:
                matched[index] = candidates[0]
                used.add(id(candidates[0]))
        for index, player in enumerate(data.players):
            if matched[index] is not None:
                continue
            # 选英雄时身份被隐藏（key 为 champ-slot-N / 占位名）时，用英雄名兜底对齐。
            champion = str(player.champion or "").strip().casefold()
            if not champion or champion.startswith("待选英雄") or champion.startswith("英雄 id"):
                return None
            candidates = [record for record in self.draft_records
                          if id(record) not in used
                          and str(record.get("champion") or "").strip().casefold() == champion]
            if len(candidates) != 1:
                return None
            matched[index] = candidates[0]
            used.add(id(candidates[0]))
        return matched

    def match_previous_rows(self, players):
        """把结算名单对齐到当前表格行：优先账号/名字，其次英雄；不能全部对齐时返回 None。"""
        rows = self.active_rows()
        if len(rows) != len(players):
            return None
        matched = [None] * len(players)
        used = set()
        row_aliases = [self.player_aliases(row.key, row.name.get()) for row in rows]
        for index, player in enumerate(players):
            aliases = self.player_aliases(player.key, player.name)
            candidates = [i for i, aliases_of_row in enumerate(row_aliases)
                          if i not in used and aliases & aliases_of_row]
            if len(candidates) > 1:
                return None
            if len(candidates) == 1:
                matched[index] = rows[candidates[0]]
                used.add(candidates[0])
        for index, player in enumerate(players):
            if matched[index] is not None:
                continue
            champion = str(player.champion or "").strip().casefold()
            if not champion or champion.startswith("待选英雄"):
                return None
            candidates = [i for i in range(len(rows))
                          if i not in used
                          and str(rows[i].champion.get() or "").strip().casefold() == champion]
            if len(candidates) != 1:
                return None
            matched[index] = rows[candidates[0]]
            used.add(candidates[0])
        return matched

    def choose_directory(self):
        directory = filedialog.askdirectory(title="选择英雄联盟或 WeGame 游戏目录", parent=self.root)
        if not directory:
            return
        candidate = find_lockfile_near(directory)
        if not candidate:
            messagebox.showinfo("未找到客户端连接文件", "所选目录及 LeagueClient 子目录中均没有有效位置。请确认已打开英雄联盟，再选择游戏安装目录；如果使用 WeGame，请优先点“读取最近一局伤害”，工具会直接检查运行中的客户端。", parent=self.root)
            return
        self.lockfile = candidate
        self.auto_client = None
        self.status.set("已选择客户端目录。点击“读取最近一局伤害”获取结算数据。")

    def start_fetch(self, worker, label):
        if self.busy:
            return
        self.busy = True
        version = self.version
        for button in self.action_buttons:
            button.configure(state="disabled")
        self.status.set(label)
        def run():
            try:
                self.events.put((version, worker(), None))
            except Exception as exc:
                self.events.put((version, None, str(exc)))
        threading.Thread(target=run, daemon=True).start()

    def auto_chat_message(self):
        data = self.snapshot()
        if not data["complete"]:
            return ""
        totals = data["group_totals"]
        order = sorted(GROUP_NAMES, key=lambda group: (-totals[group], GROUP_NAMES.index(group)))

        def display_name(group):
            champions = []
            for player in data["players"]:
                if player["group"] == group:
                    champion = (player.get("champion") or "").strip()
                    if champion and champion not in champions:
                        champions.append(champion)
            return " + ".join(champions) if champions else group

        names = {group: display_name(group) for group in GROUP_NAMES}
        lines = ["【海克斯大乱斗三组伤害排名】"]
        for position, group in enumerate(order, 1):
            members = [player for player in data["players"] if player["group"] == group]
            detail = "、".join(f"{player['name']} {player['adjusted_damage']:,}" for player in members)
            lines.append(f"{position}. {names[group]}: {totals[group]:,}（{detail}）")
        gap = totals[order[0]] - totals[order[-1]]
        if gap >= BOMB_GAP:
            lines.append(f"💣 第一名 {names[order[0]]} 与倒数第一 {names[order[-1]]} 相差 {gap:,}（≥ {BOMB_GAP:,}）")
        return "\n".join(lines)

    def send_damage_stats(self):
        if self.chat_busy:
            self.chat_status.set("正在发送，请稍候…")
            return
        if self.busy:
            self.chat_status.set("正在读取数据，请等读取完成后再发送。")
            return
        try:
            message = self.auto_chat_message()
            if not message:
                raise ValueError("还有队员的伤害未填写，请先读取或填齐伤害。")
        except ValueError as exc:
            self.chat_status.set("暂不能发送：" + str(exc))
            messagebox.showinfo("暂不能发送统计", str(exc), parent=self.root)
            return
        self.begin_chat_send(self.match_id, message, manual=True)

    def start_auto_chat(self, match_id="", expected_key=None):
        if not self.auto_chat_enabled.get() or self.chat_busy:
            return
        if match_id and self.match_id and match_id != self.match_id:
            return
        key = match_id or f"draft-{self.draft_generation}"
        if expected_key is not None and expected_key != key:
            return
        if self.auto_chat_sent_for == key:
            return
        try:
            message = self.auto_chat_message()
        except ValueError:
            return
        if not message:
            return
        self.begin_chat_send(match_id, message)

    def begin_chat_send(self, match_id, message, manual=False):
        key = match_id or f"draft-{self.draft_generation}"
        self.chat_busy = True
        self.send_button.configure(state="disabled", text="正在发送…")
        self.chat_status.set("正在向英雄联盟结算聊天发送当前伤害统计…")
        lockfile = self.lockfile
        def run():
            try:
                client = LcuClient.connect(lockfile)
                sent = client.send_postgame_message(message)
                self.chat_events.put((key, match_id, sent, None, manual))
            except Exception as exc:
                self.chat_events.put((key, match_id, False, str(exc), manual))
        threading.Thread(target=run, daemon=True).start()

    def handle_chat_result(self, key, match_id, sent, error, manual=False):
        self.chat_busy = False
        self.send_button.configure(state="disabled" if self.busy else "normal", text="发送伤害统计")
        if sent:
            self.auto_chat_sent_for = key
            self.chat_retry_key = None
            self.chat_retry_count = 0
            self.chat_status.set("伤害统计已发送到英雄联盟结算聊天。")
        elif error:
            # A POST may have reached the server even if the response failed; do not risk duplicates.
            self.auto_chat_sent_for = key
            self.chat_status.set("发送未确认：" + error + "。请查看聊天框，未收到时可再次点“发送伤害统计”。")
        elif manual:
            self.chat_status.set("未找到结算聊天。请回到本局结算页面并打开聊天，再点“发送伤害统计”。")
        else:
            if self.chat_retry_key != key:
                self.chat_retry_key, self.chat_retry_count = key, 0
            self.chat_retry_count += 1
            if self.chat_retry_count <= 10:
                self.chat_status.set("结算聊天暂未出现，稍后自动重试发送。")
                self.root.after(3000, lambda: self.start_auto_chat(match_id, key))
            else:
                self.chat_status.set("没有找到结算聊天；打开结算聊天后，可点“发送伤害统计”。")

    def poll_events(self):
        try:
            version, data, error = self.events.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            for button in self.action_buttons:
                button.configure(state="normal")
            if self.chat_busy:
                self.send_button.configure(state="disabled")
            if error:
                self.status.set("读取未成功，原表格已保留。")
                messagebox.showinfo("暂未获取数据", error, parent=self.root)
            elif version != self.version:
                self.status.set("读取期间表格有修改，已保留你的修改。请再次点击读取。")
            else:
                self.apply_match(data)
        try:
            phase, data, error, game_id = self.auto_events.get_nowait()
        except queue.Empty:
            pass
        else:
            self.auto_busy = False
            try:
                self.handle_auto_result(phase, data, error, game_id)
            except (ValueError, KeyError, TypeError) as exc:
                self.auto_status.set("自动分组：" + str(exc) + "（将自动重试）")
            waiting_for_postgame = phase in ("WaitingForStats", "PreEndOfGame", "EndOfGame") and self.auto_damage_pending
            self.root.after(5000 if error or waiting_for_postgame else 2000, self.poll_champ_select)
        try:
            key, match_id, sent, error, manual = self.chat_events.get_nowait()
        except queue.Empty:
            pass
        else:
            self.handle_chat_result(key, match_id, sent, error, manual)
        self.root.after(100, self.poll_events)

    def detect_live(self):
        lockfile = self.lockfile
        def worker():
            try:
                client = LcuClient.connect(lockfile)
                if client.get("/lol-gameflow/v1/gameflow-phase") == "ChampSelect":
                    return client.champ_select()
            except RuntimeError:
                pass
            return fetch_live()
        self.start_fetch(worker, "正在读取选英雄或当前对局名单…")

    def detect_recent(self):
        lockfile = self.lockfile
        self.start_fetch(lambda: LcuClient.connect(lockfile).recent_damage(), "正在读取客户端最近一局的结算伤害…")

    def apply_match(self, data: MatchData):
        if data.phase == "ChampSelect":
            self.apply_selection(data, force_new=self.auto_last_phase != "ChampSelect")
            self.auto_last_phase = "ChampSelect"
            return
        self.remember_draft_edits()
        same_match = bool(data.match_id) and data.match_id == self.match_id
        matched = self.draft_matches(data)
        preserve_live = False
        if not data.match_id and matched is None:
            current_keys = {row.key for row in self.rows if row.key}
            preserve_live = bool(current_keys) and current_keys == {player.key for player in data.players}
        players = list(data.players)
        groups = {}
        multipliers = {}
        damages = {}
        previous_slots = {}
        preserved = False
        by_key = {}
        if matched is not None:
            by_key = {player.key: record for player, record in zip(players, matched)}
            old_presets = {}
            for player, record in zip(players, matched):
                old_name = record["name"]
                old_preset, new_preset = self.base_multiplier(old_name), self.base_multiplier(player.name)
                old_presets[player.key] = (old_preset, new_preset, old_name == player.name)
                if record["multiplier"] == old_preset:
                    record["multiplier"] = new_preset
                record["key"], record["name"] = player.key, player.name
                record["champion"] = player.champion
                record["aliases"].update(self.player_aliases(player.key, player.name))
            if self.display_draft_generation == self.draft_generation:
                rows_by_slot = {row.slot: row for row in self.rows}
                for player in players:
                    record = by_key[player.key]
                    row = rows_by_slot.get(record["slot"])
                    if row is not None:
                        groups[player.key] = row.group.get()
                        row_multiplier = row.multiplier.get()
                        old_preset, new_preset, same_name = old_presets[player.key]
                        if not same_name and row_multiplier == old_preset:
                            row_multiplier = new_preset
                        multipliers[player.key] = row_multiplier
                        damages[player.key] = row.damage.get()
                        previous_slots[player.key] = row.slot
            players.sort(key=lambda player: by_key[player.key]["slot"])
        elif same_match or preserve_live:
            aligned = self.match_previous_rows(players)
            if aligned is not None:
                for player, row in zip(players, aligned):
                    groups[player.key] = row.group.get()
                    multipliers[player.key] = row.multiplier.get()
                    damages[player.key] = row.damage.get()
                    if row.slot is not None:
                        previous_slots[player.key] = row.slot
                preserved = True
        default_groups = ordered_groups() if len(players) == 5 else [0] * len(players)
        self.clear_rows()
        self.replacing = True
        for index, player in enumerate(players):
            record = by_key.get(player.key, {})
            group = groups.get(player.key, record.get("group", GROUP_NAMES[default_groups[index]]))
            multiplier = multipliers.get(player.key, record.get("multiplier", self.base_multiplier(player.name)))
            damage = damages.get(player.key, "") if player.damage is None else str(player.damage)
            slot = record.get("slot", previous_slots.get(player.key))
            self.add_row(player.name, player.champion, damage, group, player.key, multiplier, slot)
        self.replacing = False
        if matched is not None:
            self.display_draft_generation = self.draft_generation
        self.match_id, self.source = data.match_id, data.source
        detail = ""
        if data.match_id:
            detail = f"    |    对局 {data.match_id} · 模式 ID {data.queue_id or '?'}"
            if data.started:
                try:
                    stamp = float(data.started)
                    started = datetime.fromtimestamp(stamp / 1000 if stamp > 10**11 else stamp).strftime("%m-%d %H:%M")
                except (ValueError, OverflowError, OSError):
                    try:
                        started = datetime.fromisoformat(data.started.replace("Z", "+00:00")).astimezone().strftime("%m-%d %H:%M")
                    except ValueError:
                        started = data.started
                detail += " · " + started
        self.source_text.set("来源：" + data.source + detail)
        if matched is not None:
            grouping = "已保留选英雄时的分组和基础倍率。"
        elif preserved:
            grouping = "已保留当前分组和基础倍率。"
        elif same_match or preserve_live:
            grouping = "未能把结算名单与当前表格完全对应，已按结算名单顺序重新分组；请核对位置。"
        else:
            grouping = ("已按当前名单顺序分组；未匹配到选人记录，请核对位置。" if len(players) == 5
                        else "请手动确认分组。")
        self.status.set(f"已读取己方 {len(data.players)} 人（含本人）。" + grouping + "单人组自动 ×2。")
        self.recalculate()

    def snapshot(self):
        players = []
        totals = {group: 0 for group in GROUP_NAMES}
        counts = {group: 0 for group in GROUP_NAMES}
        bonuses = self.row_bonuses()
        for index, row in enumerate(self.rows, 1):
            if id(row) not in bonuses:
                continue
            try:
                damage = parse_damage(row.damage.get())
            except ValueError as exc:
                raise ValueError(f"第 {index} 行伤害格式错误：{exc}") from None
            try:
                multiplier = parse_multiplier(row.multiplier.get())
            except ValueError as exc:
                raise ValueError(f"第 {index} 行倍率格式错误：{exc}") from None
            name = row.name.get().strip()
            if not name and damage is None:
                continue
            if not name:
                raise ValueError(f"第 {index} 行缺少队员名字")
            group = row.group.get()
            bonus = bonuses[id(row)]
            effective = multiplier * bonus
            counted = apply_multiplier(damage, effective)
            players.append({"name": name, "champion": row.champion.get(), "damage": damage,
                            "multiplier": format(multiplier, "f"), "solo_multiplier": bonus,
                            "effective_multiplier": format(effective, "f"), "adjusted_damage": counted, "group": group})
            if damage is not None:
                totals[group] += counted
                counts[group] += 1
        if not players:
            raise ValueError("请先填写或检测队员数据")
        return {
            "source": self.source_text.get(), "match_id": self.match_id,
            "metric": "totalDamageDealtToChampions", "adjustment": "rounded(raw_damage * multiplier * solo_multiplier)",
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "players": players, "group_totals": totals, "group_known_counts": counts,
            "total": sum(totals.values()), "complete": all(p["damage"] is not None for p in players),
        }

    def export(self, kind):
        try:
            data = self.snapshot()
        except ValueError as exc:
            messagebox.showinfo("暂不能导出", str(exc), parent=self.root)
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="保存伤害统计", defaultextension="." + kind,
                                          initialfile="伤害统计." + kind, filetypes=[(kind.upper() + " 文件", "*." + kind)])
        if not path:
            return
        try:
            if kind == "json":
                Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(["队员", "英雄", "原始对英雄伤害", "基础倍率", "单人加成", "总倍率", "计入伤害", "分组"])
                    for player in data["players"]:
                        # Neutralize spreadsheet formulas in user-supplied text cells.
                        def safe_text(value):
                            return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
                        writer.writerow([safe_text(player["name"]), safe_text(player["champion"]),
                                         "" if player["damage"] is None else player["damage"], player["multiplier"],
                                         player["solo_multiplier"], player["effective_multiplier"],
                                         "" if player["adjusted_damage"] is None else player["adjusted_damage"], player["group"]])
                    writer.writerow([])
                    writer.writerow(["组别", "已填计入伤害合计", "已填人数"])
                    for group in GROUP_NAMES:
                        writer.writerow([group, data["group_totals"][group], data["group_known_counts"][group]])
                    writer.writerow(["全队已填计入伤害", data["total"]])
                    writer.writerow(["是否填齐", "是" if data["complete"] else "否（空白为待获取）"])
                    writer.writerow(["来源", data["source"]])
                    writer.writerow(["对局 ID", data["match_id"]])
            self.status.set("已保存：" + Path(path).name)
        except OSError as exc:
            messagebox.showerror("保存失败", f"请检查保存位置或文件是否被占用。\n{exc}", parent=self.root)

    def export_csv(self):
        self.export("csv")

    def export_json(self):
        self.export("json")


def set_windows_app_id():
    """让任务栏把本程序当作独立应用，使用自己的图标而不是 python 图标。"""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("haikesi.damage.stats")
        except Exception:
            pass


def main():
    set_windows_app_id()
    root = tk.Tk()
    DamageGroupingApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
