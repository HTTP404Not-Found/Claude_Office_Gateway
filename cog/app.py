"""Claude Office Gateway — macOS 圖形介面（tkinter / Aqua）。

頁面：
  1. 總覽          目前服務、模型、連線與 Gateway 狀態
  2. API 設定      新增／編輯／測試／刪除連線設定（金鑰存 Keychain）
  3. 連線與操作    從對話分析得出的核心工作流程（逐步引導 + 自我檢測）
  4. 診斷與日誌    請求狀態、耗時、錯誤；複製去識別化診斷
  5. 一般設定      Gateway 與應用設定、資料匯出／匯入、解除安裝
"""
from __future__ import annotations

import logging
import os
import platform
import queue
import subprocess
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Dict, List, Optional, Tuple

from .certs import install_trust, remove_trust, verify_trust
from .keychain import delete_secret, get_secret, set_secret
from .models import (
    API_FORMAT_ANTHROPIC,
    API_FORMAT_LABELS,
    API_FORMAT_OPENAI,
    BIND_LAN,
    BIND_LOOPBACK,
    SUPPORTED_API_FORMATS,
    TRUST_SYSTEM,
    TRUST_USER,
    UPSTREAM_DIRECT,
    UPSTREAM_LOCAL_PROXY,
    AppSettings,
    EndpointProfile,
)
from .portability import (
    check_runtime,
    ensure_install_record,
    export_settings,
    import_settings,
    machine_fingerprint,
    machine_info,
    read_install_record,
    runtime_warnings,
    uninstall,
)
from .service import GatewayService
from .tester import TestResult, test_gateway, test_upstream

log = logging.getLogger(__name__)

APP_TITLE = "Claude Office Gateway"
ORIGIN = "https://pivot.claude.ai"

COLORS = {
    "bg": "#f4f5f7",
    "card": "#ffffff",
    "border": "#dfe3e8",
    "text": "#1f2933",
    "muted": "#6b7684",
    "accent": "#0f766e",
    "accent_soft": "#e6f4f1",
    "ok": "#1a7f37",
    "warn": "#b45309",
    "error": "#b42318",
}


def _style_text(widget: tk.Text) -> tk.Text:
    """替 tk.Text 設定淺色背景與深色文字。

    macOS 上 Tk 的 Text 元件會沿用系統預設（黑色背景），
    在本 App 的淺色卡片上會變成看不見的一整塊黑。
    """
    widget.configure(
        background=COLORS["card"],
        foreground=COLORS["text"],
        insertbackground=COLORS["text"],
        selectbackground=COLORS["accent_soft"],
        selectforeground=COLORS["text"],
        highlightthickness=1,
        highlightbackground=COLORS["border"],
        relief="solid",
        borderwidth=0,
        padx=6,
        pady=4,
    )
    return widget


def _configure_styles(root: tk.Tk) -> ttk.Style:
    style = ttk.Style(root)
    themes = style.theme_names()
    # macOS 的 aqua 主題會忽略 ttk.Frame 的 background 設定，改用 clam 才能自訂配色。
    for candidate in ("clam", "aqua"):
        if candidate in themes:
            style.theme_use(candidate)
            break
    try:
        root.configure(background=COLORS["bg"])
    except tk.TclError:
        pass
    style.configure("App.TFrame", background=COLORS["bg"])
    style.configure("Card.TFrame", background=COLORS["card"], relief="solid", borderwidth=1)
    # 卡片內層容器不畫框線，否則會出現多餘的方框。
    style.configure("Plain.TFrame", background=COLORS["card"])
    style.configure("Title.TLabel", font=("PingFang TC", 20, "bold"), background=COLORS["bg"],
                    foreground=COLORS["text"])
    style.configure("Subtitle.TLabel", font=("PingFang TC", 12), background=COLORS["bg"],
                    foreground=COLORS["muted"])
    style.configure("CardTitle.TLabel", font=("PingFang TC", 13, "bold"),
                    background=COLORS["card"], foreground=COLORS["text"])
    style.configure("CardBody.TLabel", font=("PingFang TC", 11), background=COLORS["card"],
                    foreground=COLORS["text"])
    style.configure("Muted.TLabel", font=("PingFang TC", 10), background=COLORS["card"],
                    foreground=COLORS["muted"])
    style.configure("Status.TLabel", font=("PingFang TC", 11, "bold"), background=COLORS["card"])
    style.configure("Side.TLabel", background="#12241f", foreground="#e8f5f1")
    style.configure("SideAccent.TLabel", background="#12241f", foreground="#7fd1c1")
    style.configure("SideDim.TLabel", background="#12241f", foreground="#5c7d75")
    style.configure("Nav.TButton", font=("PingFang TC", 12), padding=(14, 10), anchor="w",
                    background="#12241f", foreground="#c8dcd6", borderwidth=0,
                    relief="flat", focuscolor="#12241f")
    # map 中要用空字串代表預設狀態，否則 clam 主題會讓未選中的項目變成深色字而看不見。
    style.map("Nav.TButton",
              background=[("", "#12241f"), ("active", "#1d3a33"), ("pressed", "#1d3a33")],
              foreground=[("", "#c8dcd6"), ("active", "#ffffff"), ("pressed", "#ffffff")])
    style.configure("NavActive.TButton", font=("PingFang TC", 12, "bold"), padding=(14, 10),
                    anchor="w", background="#1d3a33", foreground="#ffffff",
                    borderwidth=0, relief="flat", focuscolor="#1d3a33")
    style.map("NavActive.TButton",
              background=[("", "#1d3a33"), ("active", "#26514a"), ("pressed", "#26514a")],
              foreground=[("", "#ffffff"), ("active", "#ffffff"), ("pressed", "#ffffff")])
    style.configure("Hint.TLabel", font=("PingFang TC", 10), background=COLORS["bg"],
                    foreground=COLORS["muted"], wraplength=900, justify="left")
    style.configure("TButton", font=("PingFang TC", 11), padding=(10, 5))
    style.configure("TLabel", background=COLORS["card"], foreground=COLORS["text"])
    style.configure("TEntry", fieldbackground="#ffffff")
    style.configure("Treeview", font=("PingFang TC", 11), rowheight=24)
    style.configure("Treeview.Heading", font=("PingFang TC", 11, "bold"))
    return style


class AppController:
    """把背景工作（測試、啟停 Gateway）與 UI 執行緒隔離。"""

    def __init__(self, service: GatewayService) -> None:
        self.service = service
        self._results: "queue.Queue" = queue.Queue()

    def submit(self, work: Callable[[], object],
               on_success: Callable[[object], None],
               on_error: Optional[Callable[[Exception], None]] = None,
               on_done: Optional[Callable[[], None]] = None) -> None:
        def runner() -> None:
            try:
                value = work()
            except Exception as exc:  # noqa: BLE001
                self._results.put(("error", (on_error, exc)))
            else:
                self._results.put(("ok", (on_success, value)))
            finally:
                if on_done is not None:
                    self._results.put(("done", (on_done, None)))

        threading.Thread(target=runner, daemon=True, name="cog-task").start()

    def pump(self) -> None:
        while True:
            try:
                kind, (callback, payload) = self._results.get_nowait()
            except queue.Empty:
                return
            if callback is None:
                continue
            try:
                callback(payload)
            except Exception:  # noqa: BLE001
                log.exception("UI 回呼發生例外")


class Page(ttk.Frame):
    """所有頁面的基底：標題 + 內容區。"""

    title_text = ""
    subtitle_text = ""

    def __init__(self, master: tk.Misc, app: "MainWindow") -> None:
        super().__init__(master, style="App.TFrame", padding=(22, 18, 22, 14))
        self.app = app
        self.controller = app.controller
        header = ttk.Frame(self, style="App.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text=self.title_text, style="Title.TLabel").pack(anchor="w")
        if self.subtitle_text:
            ttk.Label(header, text=self.subtitle_text, style="Subtitle.TLabel").pack(anchor="w", pady=(2, 10))

        # 內容可能比視窗高（設定頁），因此放入可捲動區域；
        # 各頁面把元件 pack 到 self.body。
        self.canvas = tk.Canvas(self, background=COLORS["bg"], highlightthickness=0, bd=0)
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.vbar.pack(side="right", fill="y")
        self.body = ttk.Frame(self.canvas, style="App.TFrame")
        self._canvas_window = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", self._on_body_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)

    def _on_body_configure(self, _event=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._canvas_window, width=event.width)

    def handle_mousewheel(self, event) -> None:
        """只有游標在本頁內容上、且該元件本身不會捲動時，才捲動頁面。"""
        widget = getattr(event, "widget", None)
        while widget is not None and widget is not self:
            widget = getattr(widget, "master", None)
        if widget is not self:
            return
        target = getattr(event, "widget", None)
        if isinstance(target, (tk.Text, ttk.Treeview)):
            return
        delta = 0
        if getattr(event, "delta", 0):
            delta = -1 if event.delta > 0 else 1
        elif getattr(event, "num", None) == 4:
            delta = -1
        elif getattr(event, "num", None) == 5:
            delta = 1
        if delta:
            self.canvas.yview_scroll(delta * 3, "units")

    def on_show(self) -> None:
        """頁面被切換到前景時呼叫。"""
        return

    def _layout_panes(self) -> None:
        """切換頁面後調整分割視窗比例（預設不做事）。"""
        return

    def reload(self) -> None:
        """從服務層重新載入資料（設定被外部改動時呼叫）。"""
        return

    def refresh(self) -> None:
        """每秒更新狀態。"""
        return


class Card(ttk.Frame):
    """帶標題的卡片容器。"""

    def __init__(self, master: tk.Misc, title: str = "", padding: int = 14) -> None:
        super().__init__(master, style="Card.TFrame", padding=padding)
        self.columnconfigure(0, weight=1)
        if title:
            ttk.Label(self, text=title, style="CardTitle.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
            self.body_row = 1
        else:
            self.body_row = 0

    def body(self) -> ttk.Frame:
        """取得卡片內容區（同一張卡片只會建立一次）。"""
        if getattr(self, "_inner", None) is None:
            holder = ttk.Frame(self, style="Plain.TFrame")
            holder.grid(row=self.body_row, column=0, sticky="nsew")
            self.rowconfigure(self.body_row, weight=1)
            self.columnconfigure(0, weight=1)
            self._inner = holder
        self.body_row += 1
        return self._inner


def kv_row(parent: ttk.Frame, row: int, label: str, value: str = "", mono: bool = False) -> ttk.Label:
    ttk.Label(parent, text=label, style="Muted.TLabel").grid(row=row, column=0, sticky="w", pady=2)
    font = ("Menlo", 11) if mono else ("PingFang TC", 11)
    lbl = ttk.Label(parent, text=value, style="CardBody.TLabel", font=font)
    lbl.grid(row=row, column=1, sticky="w", pady=2)
    return lbl


def status_text(ok: Optional[bool], ok_text: str, bad_text: str) -> Tuple[str, str]:
    if ok is None:
        return "○ 未知", COLORS["muted"]
    return ("● " + ok_text if ok else "● " + bad_text), (COLORS["ok"] if ok else COLORS["error"])


class OverviewPage(Page):
    title_text = "總覽"
    subtitle_text = "目前服務、模型、連線狀態與 Gateway 狀態"

    def __init__(self, master: tk.Misc, app: "MainWindow") -> None:
        super().__init__(master, app)

        warnings = runtime_warnings()
        if warnings:
            warn_card = Card(self.body, "環境提醒")
            warn_card.pack(fill="x", pady=(0, 12))
            wbody = warn_card.body()
            for text in warnings:
                ttk.Label(wbody, text="• " + text, style="CardBody.TLabel",
                          foreground=COLORS["warn"], wraplength=820, justify="left").pack(
                              anchor="w", pady=(0, 4))

        self.status_card = Card(self.body, "目前狀態")
        self.status_card.pack(fill="x", pady=(0, 12))
        body = self.status_card.body()
        body.columnconfigure(1, weight=1)
        self.lbl_profile = kv_row(body, 0, "使用中的 API 設定", "（尚未設定）")
        self.lbl_base_url = kv_row(body, 1, "Base URL", "—", mono=True)
        self.lbl_model = kv_row(body, 2, "上游模型", "—")
        self.lbl_gateway = kv_row(body, 3, "Gateway 狀態", "未啟動")
        self.lbl_url = kv_row(body, 4, "Gateway URL", "—", mono=True)
        self.lbl_trust = kv_row(body, 5, "憑證信任", "—")

        controls = ttk.Frame(self.status_card, style="Plain.TFrame")
        controls.grid(row=self.status_card.body_row, column=0, sticky="w", pady=(10, 0))
        ttk.Button(controls, text="啟動 Gateway", command=self._start).pack(side="left", padx=(0, 8))
        ttk.Button(controls, text="停止", command=self._stop).pack(side="left", padx=(0, 8))
        ttk.Button(controls, text="重新啟動", command=self._restart).pack(side="left", padx=(0, 8))
        ttk.Button(controls, text="複製連線資訊", command=self._copy_all).pack(side="left")

        self.lbl_message = ttk.Label(self.status_card, text="", style="Muted.TLabel",
                                      foreground=COLORS["muted"], wraplength=820, justify="left")
        self.lbl_message.grid(row=self.status_card.body_row + 1, column=0, sticky="w", pady=(8, 0))

        conn_card = Card(self.body, "要在 Office 外掛中填寫的連線資訊")
        conn_card.pack(fill="x", pady=(0, 12))
        cbody = conn_card.body()
        cbody.columnconfigure(1, weight=1)

        ttk.Label(cbody, text="Gateway URL", style="Muted.TLabel").grid(row=0, column=0, sticky="w", pady=3)
        self.entry_url = ttk.Entry(cbody, font=("Menlo", 11))
        self.entry_url.grid(row=0, column=1, sticky="ew", padx=8, pady=3)
        ttk.Button(cbody, text="複製", command=lambda: self._copy(self.entry_url.get())).grid(
            row=0, column=2, pady=3)

        ttk.Label(cbody, text="Gateway Token", style="Muted.TLabel").grid(row=1, column=0, sticky="w", pady=3)
        self.entry_token = ttk.Entry(cbody, show="•", font=("Menlo", 11))
        self.entry_token.grid(row=1, column=1, sticky="ew", padx=8, pady=3)
        ttk.Button(cbody, text="顯示", command=self._toggle_token).grid(row=1, column=2, padx=(0, 6), pady=3)
        ttk.Button(cbody, text="複製", command=lambda: self._copy(self.entry_token.get())).grid(
            row=1, column=3, pady=3)

        ttk.Label(cbody, text="（外掛端請選「Cloud provider or gateway → Gateway」。"
                              "Token 是本 App 發給外掛的憑證，不是 MiniMax 的原始金鑰。）",
                  style="Muted.TLabel", wraplength=820, justify="left").grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))

        env_card = Card(self.body, "環境資訊")
        env_card.pack(fill="x")
        ebody = env_card.body()
        ebody.columnconfigure(1, weight=1)
        info = machine_info()
        kv_row(ebody, 0, "主機名稱", f"{info.hostname}（{info.machine}）")
        kv_row(ebody, 1, "macOS", f"{info.release}")
        kv_row(ebody, 2, "Python", info.python)
        kv_row(ebody, 3, "區網 IP", "、".join(info.lan_ips) if info.lan_ips else "（未偵測到）")
        kv_row(ebody, 4, "本機識別碼", machine_fingerprint(), mono=True)
        record = read_install_record()
        kv_row(ebody, 5, "首次啟用", record.get("first_seen", "—"))
        if record.get("had_reset"):
            ttk.Label(ebody, text="• 偵測到資料夾曾從其他電腦複製過來，憑證已依本機 IP 重新產生。",
                      style="CardBody.TLabel", foreground=COLORS["warn"],
                      wraplength=820, justify="left").grid(row=6, column=0, columnspan=2,
                                                           sticky="w", pady=(6, 0))

        ttk.Label(self.body, text="提醒：Office 外掛跑在 https://pivot.claude.ai 的沙箱 WebView，"
                              "會封鎖 loopback 與 HTTP。若連線失敗，請把監聽模式改為「區域網路」，"
                              "並確認憑證已安裝信任。",
                  style="Hint.TLabel").pack(fill="x", pady=(12, 0))

    # --- 動作 -------------------------------------------------------------
    def _start(self) -> None:
        self.lbl_message.configure(text="正在啟動…")
        self.controller.submit(self.app.service.start,
                               lambda res: self._on_started(res),
                               lambda exc: self._on_error(exc))

    def _on_started(self, res) -> None:
        ok, message = res
        self.lbl_message.configure(text=message,
                                   foreground=COLORS["ok"] if ok else COLORS["error"])
        self.refresh()

    def _on_error(self, exc: Exception) -> None:
        self.lbl_message.configure(text=f"啟動失敗：{exc}", foreground=COLORS["error"])

    def _stop(self) -> None:
        ok, message = self.app.service.stop()
        self.lbl_message.configure(text=message, foreground=COLORS["muted"])
        self.refresh()

    def _restart(self) -> None:
        self.lbl_message.configure(text="正在重新啟動…")
        self.controller.submit(self.app.service.restart,
                               lambda res: self._on_started(res),
                               lambda exc: self._on_error(exc))

    def _toggle_token(self) -> None:
        current = self.entry_token.cget("show")
        self.entry_token.configure(show="" if current else "•")

    def _copy(self, text: str) -> None:
        self.app.copy_to_clipboard(text)

    def _copy_all(self) -> None:
        text = (f"Gateway URL: {self.entry_url.get()}\n"
                f"Gateway Token: {self.entry_token.get()}")
        self.app.copy_to_clipboard(text)
        self.lbl_message.configure(text="已複製連線資訊到剪貼簿。", foreground=COLORS["ok"])

    # --- 更新 -------------------------------------------------------------
    def refresh(self) -> None:
        service = self.app.service
        profile = service.active_profile()
        if profile is None:
            self.lbl_profile.configure(text="（尚未設定）")
            self.lbl_base_url.configure(text="—")
            self.lbl_model.configure(text="—")
        else:
            self.lbl_profile.configure(text=f"{profile.display_name}（{profile.provider or '未填供應商'}）")
            self.lbl_base_url.configure(text=profile.base_url or "—")
            self.lbl_model.configure(text=profile.model_id or "—")

        running = service.is_running()
        self.lbl_gateway.configure(
            text=("● 執行中（" + service.runtime_info().started_at + "）") if running else "○ 未啟動",
            foreground=COLORS["ok"] if running else COLORS["muted"])

        url = service.gateway_url()
        self.lbl_url.configure(text=url)
        if not self.entry_url.get():
            self.entry_url.insert(0, url)

        token = service.current_token()
        if token and not self.entry_token.get():
            self.entry_token.insert(0, token)
        elif token and self.entry_token.get() != token:
            self.entry_token.delete(0, "end")
            self.entry_token.insert(0, token)

        trusted, message = service.certificate_status()
        self.lbl_trust.configure(text=message,
                                 foreground=COLORS["ok"] if trusted else COLORS["warn"])


class ProfilesPage(Page):
    title_text = "API 設定"
    subtitle_text = "新增、編輯、測試與刪除連線設定（API Key 存放於 macOS Keychain）"

    def __init__(self, master: tk.Misc, app: "MainWindow") -> None:
        super().__init__(master, app)
        self.current: Optional[EndpointProfile] = None
        self._key_original = ""

        toolbar = ttk.Frame(self.body, style="App.TFrame")
        toolbar.pack(fill="x", pady=(0, 10))
        ttk.Button(toolbar, text="新增設定", command=self._new).pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="儲存", command=self._save).pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="刪除", command=self._delete).pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="設為使用中", command=self._set_active).pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="測試連線", command=self._test).pack(side="left")
        self.lbl_hint = ttk.Label(toolbar, text="", style="Hint.TLabel", foreground=COLORS["muted"])
        self.lbl_hint.pack(side="left", padx=(12, 0))

        panes = ttk.PanedWindow(self.body, orient="horizontal")
        panes.pack(fill="both", expand=True)
        self.panes = panes

        left = ttk.Frame(panes, style="App.TFrame")
        panes.add(left, weight=1)
        self.tree = ttk.Treeview(left, columns=("name", "provider", "format", "model"),
                                 show="headings", height=14, selectmode="browse")
        self.tree.heading("name", text="名稱")
        self.tree.heading("provider", text="供應商")
        self.tree.heading("format", text="格式")
        self.tree.heading("model", text="模型")
        self.tree.column("name", width=100)
        self.tree.column("provider", width=80)
        self.tree.column("format", width=60)
        self.tree.column("model", width=110)
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        right = ttk.Frame(panes, style="App.TFrame", padding=(16, 0, 0, 0))
        panes.add(right, weight=2)
        form = ttk.Frame(right, style="App.TFrame")
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        def add_row(index: int, label: str, widget: tk.Widget) -> None:
            ttk.Label(form, text=label, style="Hint.TLabel").grid(row=index, column=0, sticky="w",
                                                                   pady=4, padx=(0, 10))
            widget.grid(row=index, column=1, sticky="ew", pady=4)

        self.var_name = tk.StringVar()
        self.var_provider = tk.StringVar()
        self.var_base_url = tk.StringVar()
        self.var_model = tk.StringVar()
        self.var_timeout = tk.StringVar(value="120")
        self.var_format = tk.StringVar(value=API_FORMAT_ANTHROPIC)
        self.var_notes = tk.StringVar()

        add_row(0, "設定名稱", ttk.Entry(form, textvariable=self.var_name, width=18))
        add_row(1, "Provider", ttk.Entry(form, textvariable=self.var_provider, width=18))
        self.combo_format = ttk.Combobox(form, textvariable=self.var_format, state="readonly",
                                         values=[API_FORMAT_LABELS[f] for f in SUPPORTED_API_FORMATS])
        add_row(2, "API 相容格式", self.combo_format)

        url_row = ttk.Frame(form, style="App.TFrame")
        url_row.columnconfigure(0, weight=1)
        self.entry_base_url = ttk.Entry(url_row, textvariable=self.var_base_url, width=18, font=("Menlo", 11))
        self.entry_base_url.grid(row=0, column=0, sticky="ew")
        ttk.Button(url_row, text="清空", width=6,
                   command=lambda: self.var_base_url.set("")).grid(row=0, column=1, padx=(6, 0))
        add_row(3, "Base URL", url_row)

        key_row = ttk.Frame(form, style="App.TFrame")
        key_row.columnconfigure(0, weight=1)
        self.entry_key = ttk.Entry(key_row, show="•", width=18, font=("Menlo", 11))
        self.entry_key.grid(row=0, column=0, sticky="ew")
        ttk.Button(key_row, text="顯示", width=6, command=self._toggle_key).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(key_row, text="清除", width=6, command=self._clear_key).grid(row=0, column=2, padx=(6, 0))
        add_row(4, "API Key", key_row)

        add_row(5, "Model ID", ttk.Entry(form, textvariable=self.var_model, width=18, font=("Menlo", 11)))
        add_row(6, "逾時（秒）", ttk.Entry(form, textvariable=self.var_timeout, width=10))

        extra_frame = ttk.Frame(right, style="App.TFrame")
        extra_frame.pack(fill="both", expand=True, pady=(12, 0))
        ttk.Label(extra_frame, text="額外標頭（每行一組，名稱: 值）", style="Hint.TLabel").pack(anchor="w")
        self.text_headers = _style_text(
            tk.Text(extra_frame, height=4, width=46, font=("Menlo", 10), wrap="none"))
        self.text_headers.pack(fill="x", pady=(4, 8))
        ttk.Label(extra_frame, text="備註", style="Hint.TLabel").pack(anchor="w")
        self.text_notes = _style_text(
            tk.Text(extra_frame, height=3, width=46, font=("PingFang TC", 10), wrap="word"))
        self.text_notes.pack(fill="x", pady=(4, 8))

        result_frame = ttk.Frame(right, style="App.TFrame")
        result_frame.pack(fill="both", expand=True)
        ttk.Label(result_frame, text="測試結果", style="Hint.TLabel").pack(anchor="w")
        self.text_result = _style_text(
            tk.Text(result_frame, height=8, width=46, font=("PingFang TC", 10),
                    wrap="word", state="disabled"))
        self.text_result.pack(fill="both", expand=True, pady=(4, 0))
        self.text_result.tag_configure("ok", foreground=COLORS["ok"])
        self.text_result.tag_configure("fail", foreground=COLORS["error"])
        self.text_result.tag_configure("hint", foreground=COLORS["muted"])

        self._reload_list(select_first=True)

    # --- 清單 -------------------------------------------------------------
    def _reload_list(self, select_first: bool = False) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        active_id = self.app.service.settings.active_profile_id
        first = None
        for profile in self.app.service.profiles():
            label = profile.display_name + ("（使用中）" if profile.id == active_id else "")
            self.tree.insert("", "end", iid=profile.id, values=(
                label, profile.provider or "—",
                profile.api_format, profile.model_id or "—",
            ))
            if first is None:
                first = profile.id
        if select_first and first:
            self.tree.selection_set(first)
            self._load_profile(first)

    def _on_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if selection:
            self._load_profile(selection[0])

    def _load_profile(self, profile_id: str) -> None:
        profile = self.app.service.profile_store.get(profile_id)
        if profile is None:
            return
        self.current = profile
        self.var_name.set(profile.name)
        self.var_provider.set(profile.provider)
        self.var_base_url.set(profile.base_url)
        self.var_model.set(profile.model_id)
        self.var_timeout.set(str(int(profile.timeout)))
        self.var_format.set(API_FORMAT_LABELS.get(profile.api_format, API_FORMAT_LABELS[API_FORMAT_ANTHROPIC]))
        self.var_notes.set(profile.notes)
        self.text_headers.delete("1.0", "end")
        for name, value in (profile.extra_headers or {}).items():
            self.text_headers.insert("end", f"{name}: {value}\n")
        self.text_notes.delete("1.0", "end")
        self.text_notes.insert("1.0", profile.notes or "")
        self._key_original = self.app.service.api_key_for(profile)
        self.entry_key.delete(0, "end")
        if self._key_original:
            self.entry_key.insert(0, self._key_original)
        self._sync_format()

    def _format_value(self) -> str:
        label = self.var_format.get()
        for key, text in API_FORMAT_LABELS.items():
            if text == label:
                return key
        return API_FORMAT_ANTHROPIC

    def _sync_format(self) -> None:
        pass

    # --- 動作 -------------------------------------------------------------
    def _new(self) -> None:
        profile = EndpointProfile(name="新設定", provider="", base_url="", model_id="")
        saved = self.app.service.profile_store.save(profile)
        self._reload_list()
        self.tree.selection_set(saved.id)
        self._load_profile(saved.id)
        self.lbl_hint.configure(text="已建立新設定，請填寫後按「儲存」。")

    def _collect(self) -> EndpointProfile:
        base = self.current or EndpointProfile(name="新設定")
        headers: Dict[str, str] = {}
        for line in self.text_headers.get("1.0", "end").splitlines():
            line = line.strip()
            if not line or ":" not in line:
                continue
            name, _, value = line.partition(":")
            name, value = name.strip(), value.strip()
            if name:
                headers[name] = value
        try:
            timeout = float(self.var_timeout.get() or 120)
        except ValueError:
            timeout = 120.0
        return EndpointProfile(
            id=base.id,
            name=self.var_name.get().strip() or "未命名設定",
            provider=self.var_provider.get().strip(),
            api_format=self._format_value(),
            base_url=self.var_base_url.get().strip().rstrip("/"),
            model_id=self.var_model.get().strip(),
            timeout=timeout,
            key_account=base.key_account,
            extra_headers=headers,
            notes=self.text_notes.get("1.0", "end").strip(),
            created_at=base.created_at,
        )

    def _save(self) -> None:
        try:
            profile = self._collect()
        except ValueError as exc:
            self.lbl_hint.configure(text=f"設定無效：{exc}", foreground=COLORS["error"])
            return
        key_value = self.entry_key.get()
        if key_value != self._key_original:
            try:
                if key_value:
                    set_secret(profile.key_account, key_value)
                else:
                    delete_secret(profile.key_account)
            except Exception as exc:
                self.lbl_hint.configure(text=f"金鑰寫入 Keychain 失敗：{exc}", foreground=COLORS["error"])
                return
        try:
            self.app.service.profile_store.save(profile)
        except Exception as exc:
            self.lbl_hint.configure(text=f"儲存失敗：{exc}", foreground=COLORS["error"])
            return
        self._key_original = key_value
        self.current = profile
        self._reload_list()
        self.tree.selection_set(profile.id)
        self.lbl_hint.configure(text=f"已儲存「{profile.display_name}」。", foreground=COLORS["ok"])
        self._apply_to_running_gateway()

    def _delete(self) -> None:
        if self.current is None:
            self.lbl_hint.configure(text="請先在左側選取要刪除的設定。", foreground=COLORS["warn"])
            return
        if not messagebox.askyesno("確認刪除",
                                    f"確定要刪除設定「{self.current.display_name}」嗎？\n"
                                    "對應的 API Key 也會一併從 Keychain 移除。"):
            return
        self.app.service.profile_store.delete(self.current.id)
        self.current = None
        self._reload_list()
        self.lbl_hint.configure(text="已刪除設定。", foreground=COLORS["ok"])

    def _set_active(self) -> None:
        if self.current is None:
            self.lbl_hint.configure(text="請先選取一組設定。", foreground=COLORS["warn"])
            return
        settings = self.app.service.settings
        settings.active_profile_id = self.current.id
        self.app.service.save_settings(settings)
        self._reload_list()
        self.lbl_hint.configure(text=f"「{self.current.display_name}」已設為使用中的預設服務。",
                                foreground=COLORS["ok"])
        self._apply_to_running_gateway()

    def _apply_to_running_gateway(self) -> None:
        """設定改了就讓執行中的 Gateway 立刻套用。

        沒有這一段，使用者改了模型或 Base URL，Gateway 還是照舊的上游在跑，
        症狀是「設定改了卻沒反應」：上游收到舊的模型名，直接回 400。
        """
        if not self.app.service.is_running():
            return
        self.controller.submit(self.app.service.apply_upstream_change,
                               self._on_gateway_applied, self._on_gateway_error)

    def _on_gateway_applied(self, res) -> None:
        ok, message = res
        self.lbl_hint.configure(text=message, foreground=COLORS["ok"] if ok else COLORS["error"])

    def _on_gateway_error(self, exc: Exception) -> None:
        self.lbl_hint.configure(text=f"Gateway 重新啟動失敗：{exc}", foreground=COLORS["error"])

    def _toggle_key(self) -> None:
        self.entry_key.configure(show="" if self.entry_key.cget("show") else "•")

    def _clear_key(self) -> None:
        if self.current is None:
            self.lbl_hint.configure(text="請先選取一組設定。", foreground=COLORS["warn"])
            return
        if not messagebox.askyesno("確認清除金鑰",
                                    "確定要從 Keychain 移除這組設定的 API Key 嗎？"):
            return
        try:
            delete_secret(self.current.key_account)
        except Exception as exc:
            self.lbl_hint.configure(text=f"清除失敗：{exc}", foreground=COLORS["error"])
            return
        self._key_original = ""
        self.entry_key.delete(0, "end")
        self.lbl_hint.configure(text="已從 Keychain 移除 API Key。", foreground=COLORS["ok"])

    def _test(self) -> None:
        try:
            profile = self._collect()
        except ValueError as exc:
            self.lbl_hint.configure(text=f"設定無效：{exc}", foreground=COLORS["error"])
            return
        key_value = self.entry_key.get() or self.app.service.api_key_for(profile)
        self._append_result("—", "正在測試…", "")
        self.controller.submit(
            lambda: test_upstream(profile, key_value, timeout=profile.timeout),
            self._show_results,
            lambda exc: self._append_result("測試失敗", str(exc), ""),
        )

    def _append_result(self, name: str, detail: str, hint: str, ok: Optional[bool] = None) -> None:
        self.text_result.configure(state="normal")
        tag = "hint" if ok is None else ("ok" if ok else "fail")
        self.text_result.insert("end", f"【{name}】{detail}\n", tag)
        if hint:
            self.text_result.insert("end", f"    修正建議：{hint}\n", "hint")
        self.text_result.insert("end", "\n")
        self.text_result.see("end")
        self.text_result.configure(state="disabled")

    def _show_results(self, results: List[TestResult]) -> None:
        self.text_result.configure(state="normal")
        self.text_result.delete("1.0", "end")
        for result in results:
            tag = "ok" if result.ok else "fail"
            self.text_result.insert("end", f"【{result.name}】{result.status_text}"
                                        f"（{result.elapsed_ms} ms）\n", tag)
            self.text_result.insert("end", f"    {result.detail}\n", "hint")
            if result.hint:
                self.text_result.insert("end", f"    修正建議：{result.hint}\n", "hint")
            self.text_result.insert("end", "\n")
        self.text_result.configure(state="disabled")

    def on_show(self) -> None:
        self._layout_panes()
        self._reload_list()

    def reload(self) -> None:
        self._reload_list()

    def _layout_panes(self) -> None:
        """左側清單固定寬度，右側表單吃掉剩下的空間。"""
        panes = getattr(self, "panes", None)
        if panes is None:
            return
        try:
            total = panes.winfo_width()
            if total <= 1:
                total = self.winfo_width()
            width = max(240, min(380, int(total * 0.34)))
            panes.sashpos(0, width)
        except Exception:
            # 視窗尚未完成配置時 Tk 會丟出 TclError，忽略即可。
            pass


class WorkflowPage(Page):
    """核心工作流程：從設定 API 到 Office 外掛可用。"""

    title_text = "連線與操作"
    subtitle_text = "依序完成下列步驟，Office 外掛就能連上你的 API"

    def __init__(self, master: tk.Misc, app: "MainWindow") -> None:
        super().__init__(master, app)

        self.step1 = self._step_card(0, "步驟 1　確認 API 設定", "選一組設定並測試上游連線")
        self.lbl_s1 = ttk.Label(self.step1.inner, text="", style="Status.TLabel")
        self.lbl_s1.pack(anchor="w", pady=(4, 0))
        body1 = ttk.Frame(self.step1.inner, style="Plain.TFrame")
        body1.pack(fill="x", pady=(6, 0))
        self.lbl_s1_detail = ttk.Label(body1, text="", style="Muted.TLabel", wraplength=820, justify="left")
        self.lbl_s1_detail.pack(anchor="w")
        row1 = ttk.Frame(body1, style="Plain.TFrame")
        row1.pack(fill="x", pady=(8, 0))
        ttk.Button(row1, text="測試上游連線", command=self._test_upstream).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="前往 API 設定", command=lambda: self.app.show_page("api")).pack(side="left")

        self.step2 = self._step_card(1, "步驟 2　確認 HTTPS 憑證", "自簽憑證需被 macOS 信任，WebView 才會接受")
        self.lbl_s2 = ttk.Label(self.step2.inner, text="", style="Status.TLabel")
        self.lbl_s2.pack(anchor="w", pady=(4, 0))
        body2 = ttk.Frame(self.step2.inner, style="Plain.TFrame")
        body2.pack(fill="x", pady=(6, 0))
        self.lbl_s2_detail = ttk.Label(body2, text="", style="Muted.TLabel", wraplength=820, justify="left")
        self.lbl_s2_detail.pack(anchor="w")
        row2 = ttk.Frame(body2, style="Plain.TFrame")
        row2.pack(fill="x", pady=(8, 0))
        ttk.Button(row2, text="產生／更新憑證", command=self._make_cert).pack(side="left", padx=(0, 6))
        ttk.Button(row2, text="安裝信任（系統金鑰鏈）", command=self._trust_system).pack(side="left", padx=(0, 6))
        ttk.Button(row2, text="安裝信任（使用者金鑰鏈）", command=self._trust_user).pack(side="left", padx=(0, 6))
        ttk.Button(row2, text="驗證信任狀態", command=self._verify_trust).pack(side="left", padx=(0, 6))
        ttk.Button(row2, text="移除信任", command=self._remove_trust).pack(side="left")

        self.step3 = self._step_card(2, "步驟 3　啟動 Gateway", "啟動本機 Gateway，開始對外提供服務")
        self.lbl_s3 = ttk.Label(self.step3.inner, text="", style="Status.TLabel")
        self.lbl_s3.pack(anchor="w", pady=(4, 0))
        body3 = ttk.Frame(self.step3.inner, style="Plain.TFrame")
        body3.pack(fill="x", pady=(6, 0))
        self.lbl_s3_detail = ttk.Label(body3, text="", style="Muted.TLabel", wraplength=820, justify="left")
        self.lbl_s3_detail.pack(anchor="w")
        row3 = ttk.Frame(body3, style="Plain.TFrame")
        row3.pack(fill="x", pady=(8, 0))
        ttk.Button(row3, text="啟動", command=self._start).pack(side="left", padx=(0, 6))
        ttk.Button(row3, text="停止", command=self._stop).pack(side="left", padx=(0, 6))
        ttk.Button(row3, text="重新啟動", command=self._restart).pack(side="left", padx=(0, 6))
        ttk.Button(row3, text="前往一般設定", command=lambda: self.app.show_page("settings")).pack(side="left")

        self.step4 = self._step_card(3, "步驟 4　在 Office 外掛填寫連線資訊", "外掛端選「Cloud provider or gateway → Gateway」")
        body4 = ttk.Frame(self.step4.inner, style="Plain.TFrame")
        body4.pack(fill="x", pady=(6, 0))
        body4.columnconfigure(1, weight=1)
        ttk.Label(body4, text="Gateway URL", style="Muted.TLabel").grid(row=0, column=0, sticky="w", pady=3)
        self.entry_wf_url = ttk.Entry(body4, font=("Menlo", 11))
        self.entry_wf_url.grid(row=0, column=1, sticky="ew", padx=8, pady=3)
        ttk.Button(body4, text="複製", width=6,
                   command=lambda: self.app.copy_to_clipboard(self.entry_wf_url.get())).grid(row=0, column=2)
        ttk.Label(body4, text="Gateway Token", style="Muted.TLabel").grid(row=1, column=0, sticky="w", pady=3)
        self.entry_wf_token = ttk.Entry(body4, show="•", font=("Menlo", 11))
        self.entry_wf_token.grid(row=1, column=1, sticky="ew", padx=8, pady=3)
        ttk.Button(body4, text="顯示", width=6, command=self._toggle_wf_token).grid(row=1, column=2, padx=(0, 6))
        ttk.Button(body4, text="複製", width=6,
                   command=lambda: self.app.copy_to_clipboard(self.entry_wf_token.get())).grid(row=1, column=3)
        ttk.Label(body4, text="填完後按「Connect」。若出現「Load failed」，請回到步驟 2 確認憑證信任，"
                               "並確認監聽模式是「區域網路」。", style="Muted.TLabel",
                  wraplength=820, justify="left").grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))

        self.step5 = self._step_card(4, "步驟 5　自我檢測", "模擬 Office 外掛的行為，確認整條鏈路可用")
        body5 = ttk.Frame(self.step5.inner, style="Plain.TFrame")
        body5.pack(fill="x", pady=(6, 0))
        ttk.Button(body5, text="執行完整檢測", command=self._self_test).pack(side="left", padx=(0, 6))
        ttk.Button(body5, text="查看日誌", command=lambda: self.app.show_page("diagnostics")).pack(side="left")
        self.text_wf_result = _style_text(
            tk.Text(body5, height=10, font=("PingFang TC", 10), wrap="word", state="disabled"))
        self.text_wf_result.pack(fill="both", expand=True, pady=(8, 0))
        self.text_wf_result.tag_configure("ok", foreground=COLORS["ok"])
        self.text_wf_result.tag_configure("fail", foreground=COLORS["error"])
        self.text_wf_result.tag_configure("hint", foreground=COLORS["muted"])

    def _step_card(self, index: int, title: str, subtitle: str) -> Card:
        card = Card(self.body, title)
        card.pack(fill="x", pady=(0, 10))
        inner = card.body()
        ttk.Label(inner, text=subtitle, style="Muted.TLabel").pack(anchor="w", pady=(0, 4))
        card.inner = inner
        return card

    # --- 步驟動作 ---------------------------------------------------------
    def _test_upstream(self) -> None:
        service = self.app.service
        profile = service.active_profile()
        if profile is None:
            self._wf_result([TestResult("上游測試", False, "尚未建立任何 API 設定。",
                                         "請先到「API 設定」頁新增。")])
            return
        key = service.api_key_for(profile)
        self._wf_result([TestResult("上游測試", False, "測試中…", "")])
        self.controller.submit(lambda: test_upstream(profile, key, timeout=profile.timeout),
                               self._wf_result)

    def _make_cert(self) -> None:
        self.controller.submit(
            lambda: self.app.service.ensure_certificate(regenerate=True),
            lambda res: self._after_cert(
                "已重新產生憑證（SAN 已涵蓋目前區網 IP）。\n"
                "注意：先前的信任設定是綁在舊憑證上的，必須重新安裝一次信任，"
                "否則 Office 外plug 會出現「Connection error」。", res[1]),
            lambda exc: self._after_cert(f"產生憑證失敗：{exc}", False),
        )

    def _after_cert(self, message: str, regenerated: bool) -> None:
        self.lbl_s2_detail.configure(text=message)
        self.refresh()

    def _trust_system(self) -> None:
        cert = self.app.service.ensure_certificate()[0].cert_path
        if not messagebox.askyesno(
                "安裝憑證信任（系統金鑰鏈）",
                "將會在「系統金鑰鏈」加入一張由本 App 產生的自簽根憑證，"
                "讓 Office 的 WebView 信任本機 Gateway 的 HTTPS 連線。\n\n"
                "下一步會跳 macOS 的管理員密碼視窗。此舉會修改系統信任設定，"
                "之後可在本頁按「移除信任」還原。\n\n要繼續嗎？"):
            return
        self.controller.submit(lambda: install_trust(cert, TRUST_SYSTEM),
                               lambda res: self._after_trust(res))

    def _trust_user(self) -> None:
        cert = self.app.service.ensure_certificate()[0].cert_path
        if not messagebox.askyesno(
                "安裝憑證信任（使用者金鑰鏈）",
                "將在使用者金鑰鏈加入這張自簽憑證。\n\n"
                "注意：macOS 可能仍要求你按一次授權確認；"
                "且沙箱化的 Office WebView 未必採信任使用者金鑰鏈的設定，"
                "建議優先使用「系統金鑰鏈」。\n\n要繼續嗎？"):
            return
        self.controller.submit(lambda: install_trust(cert, TRUST_USER),
                               lambda res: self._after_trust(res))

    def _after_trust(self, res) -> None:
        ok, message = res
        self.lbl_s2_detail.configure(text=message, foreground=COLORS["ok"] if ok else COLORS["error"])
        self.refresh()

    def _verify_trust(self) -> None:
        trusted, message = self.app.service.certificate_status()
        self.lbl_s2_detail.configure(text=message, foreground=COLORS["ok"] if trusted else COLORS["warn"])
        self.refresh()

    def _remove_trust(self) -> None:
        from .paths import certs_dir
        cert = str(certs_dir() / "gateway-cert.pem")
        if not messagebox.askyesno("移除憑證信任",
                                    "將從系統與使用者金鑰鏈移除這張憑證的信任設定（可還原）。\n\n要繼續嗎？"):
            return
        messages = []
        for scope in (TRUST_SYSTEM, TRUST_USER):
            ok, message = remove_trust(cert, scope)
            messages.append(("✓ " if ok else "✗ ") + message)
        self.lbl_s2_detail.configure(text="\n".join(messages))
        self.refresh()

    def _start(self) -> None:
        self.controller.submit(self.app.service.start, self._after_gateway,
                               lambda exc: self._after_gateway((False, str(exc))))

    def _stop(self) -> None:
        ok, message = self.app.service.stop()
        self.lbl_s3_detail.configure(text=message)
        self.refresh()

    def _restart(self) -> None:
        self.controller.submit(self.app.service.restart, self._after_gateway,
                               lambda exc: self._after_gateway((False, str(exc))))

    def _after_gateway(self, res) -> None:
        ok, message = res
        self.lbl_s3_detail.configure(text=message, foreground=COLORS["ok"] if ok else COLORS["error"])
        self.refresh()

    def _toggle_wf_token(self) -> None:
        self.entry_wf_token.configure(show="" if self.entry_wf_token.cget("show") else "•")

    def _self_test(self) -> None:
        service = self.app.service
        if not service.is_running():
            self._wf_result([TestResult("自我檢測", False, "Gateway 尚未啟動，請先完成步驟 3。",
                                         "請按「啟動」後再執行檢測。")])
            return
        url = service.gateway_url()
        token = service.current_token()
        cert = None
        if service.settings.use_tls:
            from .paths import certs_dir
            cert = str(certs_dir() / "gateway-cert.pem")
        self._wf_result([TestResult("自我檢測", False, "檢測中…", "")])
        self.controller.submit(lambda: test_gateway(url, token, ca_file=cert), self._wf_result)

    def _wf_result(self, results: List[TestResult]) -> None:
        self.text_wf_result.configure(state="normal")
        self.text_wf_result.delete("1.0", "end")
        for result in results:
            tag = "ok" if result.ok else "fail"
            self.text_wf_result.insert("end", f"【{result.name}】{result.status_text}"
                                              f"（{result.elapsed_ms} ms）\n", tag)
            self.text_wf_result.insert("end", f"    {result.detail}\n", "hint")
            if result.hint:
                self.text_wf_result.insert("end", f"    修正建議：{result.hint}\n", "hint")
            self.text_wf_result.insert("end", "\n")
        self.text_wf_result.configure(state="disabled")

    # --- 更新 -------------------------------------------------------------
    def refresh(self) -> None:
        service = self.app.service
        profile = service.active_profile()
        if profile is None:
            self.lbl_s1.configure(text="○ 未設定", foreground=COLORS["error"])
            self.lbl_s1_detail.configure(text="尚未建立任何 API 設定。")
        else:
            has_key = bool(service.api_key_for(profile))
            ready = bool(profile.base_url) and has_key
            self.lbl_s1.configure(text="● 已就緒" if ready else "○ 未完成",
                                  foreground=COLORS["ok"] if ready else COLORS["warn"])
            detail = f"{profile.display_name}　Base URL：{profile.base_url or '（未填）'}　模型：{profile.model_id or '（未填）'}"
            if not has_key:
                detail += "　→ 尚未設定 API Key"
            self.lbl_s1_detail.configure(text=detail)

        trusted, message = service.certificate_status()
        self.lbl_s2.configure(text="● 已受信任" if trusted else "○ 未受信任",
                              foreground=COLORS["ok"] if trusted else COLORS["warn"])
        if not self.lbl_s2_detail.cget("text"):
            self.lbl_s2_detail.configure(text=message)

        running = service.is_running()
        self.lbl_s3.configure(text="● 執行中" if running else "○ 未啟動",
                              foreground=COLORS["ok"] if running else COLORS["muted"])
        url = service.gateway_url()
        if self.entry_wf_url.get() != url:
            self.entry_wf_url.delete(0, "end")
            self.entry_wf_url.insert(0, url)
        token = service.current_token()
        if self.entry_wf_token.get() != token:
            self.entry_wf_token.delete(0, "end")
            if token:
                self.entry_wf_token.insert(0, token)

    def on_show(self) -> None:
        self._layout_panes()
        self.refresh()


class DiagnosticsPage(Page):
    title_text = "診斷與日誌"
    subtitle_text = "Gateway 收到的每一筆請求：狀態、耗時、來源與錯誤"

    COLUMNS = ("time", "method", "path", "status", "duration", "ip", "stream", "note")

    def __init__(self, master: tk.Misc, app: "MainWindow") -> None:
        super().__init__(master, app)
        toolbar = ttk.Frame(self.body, style="App.TFrame")
        toolbar.pack(fill="x", pady=(0, 10))
        ttk.Button(toolbar, text="重新整理", command=self.refresh).pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="清除日誌", command=self._clear).pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="複製去識別化診斷", command=self._copy_diagnostics).pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="匯出診斷檔", command=self._export).pack(side="left")

        self.lbl_summary = ttk.Label(self.body, text="", style="Hint.TLabel")
        self.lbl_summary.pack(fill="x", pady=(0, 8))

        frame = ttk.Frame(self.body, style="App.TFrame")
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(frame, columns=self.COLUMNS, show="headings", height=16)
        for column, title, width in (
            ("time", "時間", 80), ("method", "方法", 60), ("path", "路徑", 170),
            ("status", "狀態", 60), ("duration", "耗時", 70), ("ip", "來源", 110),
            ("stream", "串流", 50), ("note", "備註", 200),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, anchor="w")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        ttk.Label(self.body, text="日誌不會記錄完整金鑰或請求內容；匯出的診斷資訊已遮蔽機密。",
                  style="Hint.TLabel").pack(fill="x", pady=(10, 0))

    def refresh(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        entries = self.app.service.log_store.all()
        for entry in entries:
            self.tree.insert("", "end", values=(
                entry.time_text, entry.method, entry.path, entry.status,
                f"{entry.duration_ms} ms", entry.client_ip,
                "是" if entry.streaming else "否",
                (entry.error or entry.note or "")[:160],
            ))
        errors = sum(1 for e in entries if e.status >= 400)
        self.lbl_summary.configure(
            text=f"共 {len(entries)} 筆請求，其中 {errors} 筆為錯誤回應。")

    def _clear(self) -> None:
        self.app.service.log_store.clear()
        self.refresh()
        self.lbl_summary.configure(text="日誌已清除。")

    def _diagnostics_text(self) -> str:
        service = self.app.service
        settings = service.settings
        profile = service.active_profile()
        runtime = service.runtime_info()
        extra = {
            "Gateway 狀態": "執行中" if runtime.running else "未啟動",
            "Gateway URL": service.gateway_url(),
            "監聽位址": settings.bind_address,
            "連接埠": settings.port,
            "TLS": "啟用" if settings.use_tls else "停用",
            "允許的來源": "、".join(settings.allowed_origins),
            "使用中的設定": profile.display_name if profile else "（無）",
            "Base URL": profile.base_url if profile else "（無）",
            "上游模型": profile.model_id if profile else "（無）",
            "模型對照": "；".join(f"{k}→{v}" for k, v in service.effective_aliases(profile).items()),
        }
        return service.log_store.export_text(extra)

    def _copy_diagnostics(self) -> None:
        self.app.copy_to_clipboard(self._diagnostics_text())
        self.lbl_summary.configure(text="已複製去識別化診斷資訊到剪貼簿。")

    def _export(self) -> None:
        path = filedialog.asksaveasfilename(
            title="匯出診斷資訊", defaultextension=".txt",
            filetypes=[("文字檔", "*.txt"), ("所有檔案", "*")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self._diagnostics_text())
        except OSError as exc:
            messagebox.showerror("匯出失敗", str(exc))
            return
        self.lbl_summary.configure(text=f"已匯出至 {path}")


class SettingsPage(Page):
    title_text = "一般設定"
    subtitle_text = "Gateway、模型對照與資料管理"

    def __init__(self, master: tk.Misc, app: "MainWindow") -> None:
        super().__init__(master, app)
        service = self.app.service
        settings = service.settings

        grid = Card(self.body, "Gateway 設定")
        grid.pack(fill="x", pady=(0, 10))
        gb = grid.body()
        gb.columnconfigure(1, weight=1)

        self.var_port = tk.StringVar(value=str(settings.port))
        self.var_tls = tk.BooleanVar(value=settings.use_tls)
        self.var_bind = tk.StringVar(value=settings.bind_mode)
        self.var_origins = tk.StringVar(value=", ".join(settings.allowed_origins))
        self.var_allowlist = tk.StringVar(value=", ".join(settings.ip_allowlist))
        self.var_timeout = tk.StringVar(value=str(int(settings.request_timeout)))
        self.var_verify = tk.BooleanVar(value=settings.verify_upstream_tls)
        self.var_mode = tk.StringVar(value=settings.upstream_mode)
        self.var_proxy = tk.StringVar(value=settings.local_proxy_base_url)
        self.var_maxlog = tk.StringVar(value=str(settings.max_log_entries))
        self.var_autostart = tk.BooleanVar(value=settings.auto_start_gateway)

        def row(index: int, label: str, widget: tk.Widget) -> None:
            ttk.Label(gb, text=label, style="Muted.TLabel").grid(row=index, column=0, sticky="w", pady=4, padx=(0, 10))
            widget.grid(row=index, column=1, sticky="w", pady=4)

        row(0, "連接埠", ttk.Entry(gb, textvariable=self.var_port, width=10))
        ttk.Checkbutton(gb, text="啟用 HTTPS（Office 外掛必要）", variable=self.var_tls).grid(
            row=1, column=1, sticky="w", pady=4)
        bind_box = ttk.Combobox(gb, textvariable=self.var_bind, state="readonly", width=22,
                                values=[BIND_LOOPBACK, BIND_LAN])
        row(2, "監聽模式", bind_box)
        ttk.Label(gb, text="loopback = 僅本機；lan = 0.0.0.0（Office WebView 可能封鎖 loopback）",
                  style="Muted.TLabel").grid(row=3, column=1, sticky="w", pady=2)
        row(4, "允許的來源 Origin", ttk.Entry(gb, textvariable=self.var_origins, width=52))
        ttk.Label(gb, text="多個以逗號分隔。Office 外掛固定使用 https://pivot.claude.ai。",
                  style="Muted.TLabel").grid(row=5, column=1, sticky="w", pady=2)
        row(6, "允許連入的 IP", ttk.Entry(gb, textvariable=self.var_allowlist, width=52))
        ttk.Label(gb, text="留空代表不限制（同網段都可連入，但仍必須提供 Gateway Token）；"
                            "填入 IP 可再收窄，例如 192.168.0.54。",
                  style="Muted.TLabel").grid(row=7, column=1, sticky="w", pady=2)
        ttk.Label(gb, text="注意：區域網路模式會監聽 0.0.0.0，僅適合在家中／辦公室等受信任網路使用。",
                  style="Muted.TLabel", foreground=COLORS["warn"]).grid(row=8, column=1, sticky="w", pady=2)
        ttk.Checkbutton(gb, text="開啟 App 時自動啟動 Gateway", variable=self.var_autostart).grid(
            row=9, column=1, sticky="w", pady=4)
        ttk.Label(gb, text="Office 外plug 需要 Gateway 一直開著，開啟 App 時就自動啟動可避免外plug 連線失敗。",
                  style="Muted.TLabel").grid(row=10, column=1, sticky="w", pady=2)

        up = Card(self.body, "上游與逾時")
        up.pack(fill="x", pady=(0, 10))
        ub = up.body()
        ub.columnconfigure(1, weight=1)
        mode_box = ttk.Combobox(ub, textvariable=self.var_mode, state="readonly", width=22,
                                values=[UPSTREAM_DIRECT, UPSTREAM_LOCAL_PROXY])
        row_u = lambda i, label, widget: (ttk.Label(ub, text=label, style="Muted.TLabel").grid(
            row=i, column=0, sticky="w", pady=4, padx=(0, 10)), widget.grid(row=i, column=1, sticky="w", pady=4))
        row_u(0, "上游模式", mode_box)
        ttk.Label(ub, text="direct = 直接連 API 設定中的 Base URL；local_proxy = 接到本機代理（例如 CC Switch）",
                  style="Muted.TLabel").grid(row=1, column=0, columnspan=2, sticky="w", pady=2)
        row_u(2, "本機代理網址", ttk.Entry(ub, textvariable=self.var_proxy, width=44))
        row_u(3, "請求逾時（秒）", ttk.Entry(ub, textvariable=self.var_timeout, width=10))
        ttk.Checkbutton(ub, text="驗證上游 TLS 憑證", variable=self.var_verify).grid(
            row=4, column=1, sticky="w", pady=4)

        log_card = Card(self.body, "日誌")
        log_card.pack(fill="x", pady=(0, 10))
        lb = log_card.body()
        ttk.Label(lb, text="最多保留筆數", style="Muted.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 10))
        ttk.Entry(lb, textvariable=self.var_maxlog, width=10).grid(row=0, column=1, sticky="w")

        alias_card = Card(self.body, "模型名稱對照（外掛送出的名稱 → 上游實際模型）")
        alias_card.pack(fill="x", pady=(0, 10))
        ab = alias_card.body()
        self.alias_tree = ttk.Treeview(ab, columns=("alias", "target"), show="headings", height=5)
        self.alias_tree.heading("alias", text="外掛端模型名稱")
        self.alias_tree.heading("target", text="上游實際模型")
        self.alias_tree.column("alias", width=300)
        self.alias_tree.column("target", width=300)
        self.alias_tree.pack(fill="x")
        arow = ttk.Frame(ab, style="Plain.TFrame")
        arow.pack(fill="x", pady=(8, 0))
        ttk.Button(arow, text="新增", command=self._add_alias).pack(side="left", padx=(0, 6))
        ttk.Button(arow, text="修改", command=self._edit_alias).pack(side="left", padx=(0, 6))
        ttk.Button(arow, text="移除", command=self._remove_alias).pack(side="left")
        ttk.Label(arow, text="留空「上游實際模型」時會自動使用 API 設定中的 Model ID。",
                  style="Muted.TLabel").pack(side="left", padx=(12, 0))

        data_card = Card(self.body, "資料管理與重裝")
        data_card.pack(fill="x", pady=(0, 10))
        db = data_card.body()
        ttk.Label(db, text="在另一台 Mac 上重新安裝：先匯出設定（不含金鑰），到新機匯入後重新輸入各組 API Key，"
                            "憑證會依新機的 IP 自動重新產生。", style="Muted.TLabel",
                  wraplength=860, justify="left").pack(anchor="w", pady=(0, 8))
        drow = ttk.Frame(db, style="Plain.TFrame")
        drow.pack(fill="x")
        ttk.Button(drow, text="匯出設定（給另一台 Mac 用）", command=self._export).pack(side="left", padx=(0, 6))
        ttk.Button(drow, text="從其他 Mac 搬移設定", command=self._migrate).pack(side="left", padx=(0, 6))
        ttk.Button(drow, text="重新產生憑證", command=self._regen_cert).pack(side="left", padx=(0, 6))
        ttk.Button(drow, text="解除安裝（清除金鑰鏈、信任與資料）", command=self._uninstall).pack(side="left")

        env_card = Card(self.body, "執行環境")
        env_card.pack(fill="x")
        eb = env_card.body()
        ok, message = check_runtime()
        ttk.Label(eb, text=message, style="CardBody.TLabel",
                  foreground=COLORS["ok"] if ok else COLORS["error"]).pack(anchor="w")
        info = machine_info()
        ttk.Label(eb, text=f"主機：{info.hostname}　架構：{info.machine}　Python：{info.python}",
                  style="Muted.TLabel").pack(anchor="w")
        ttk.Label(eb, text=f"本機識別碼：{machine_fingerprint()}　"
                           f"（換機器時設定檔會帶著這個識別碼，用來判斷是否來自其他電腦）",
                  style="Muted.TLabel", wraplength=860, justify="left").pack(anchor="w")

        ttk.Button(self.body, text="儲存設定", command=self._save).pack(anchor="e", pady=(12, 0))
        self.lbl_message = ttk.Label(self.body, text="", style="Hint.TLabel")
        self.lbl_message.pack(anchor="e")

        self._reload_aliases()

    # --- 模型對照 ---------------------------------------------------------
    def _reload_aliases(self) -> None:
        for item in self.alias_tree.get_children():
            self.alias_tree.delete(item)
        for alias, target in self.app.service.settings.model_aliases.items():
            self.alias_tree.insert("", "end", values=(alias, target or "（沿用 API 設定的 Model ID）"))

    def _alias_dialog(self, alias: str = "", target: str = "") -> Optional[tuple]:
        dialog = tk.Toplevel(self)
        dialog.title("模型對照")
        dialog.transient(self)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="外掛端模型名稱", style="Hint.TLabel").grid(row=0, column=0, sticky="w")
        entry_alias = ttk.Entry(frame, width=34)
        entry_alias.insert(0, alias)
        entry_alias.grid(row=1, column=0, sticky="w", pady=(2, 10))
        ttk.Label(frame, text="上游實際模型（可留空）", style="Hint.TLabel").grid(row=2, column=0, sticky="w")
        entry_target = ttk.Entry(frame, width=34)
        entry_target.insert(0, target)
        entry_target.grid(row=3, column=0, sticky="w", pady=(2, 12))
        result: List[tuple] = []

        def ok() -> None:
            result.append((entry_alias.get().strip(), entry_target.get().strip()))
            dialog.destroy()

        ttk.Button(frame, text="確定", command=ok).grid(row=4, column=0, sticky="e", padx=(0, 6))
        ttk.Button(frame, text="取消", command=dialog.destroy).grid(row=4, column=0, sticky="e")
        entry_alias.focus_set()
        self.wait_window(dialog)
        return result[0] if result else None

    def _add_alias(self) -> None:
        pair = self._alias_dialog()
        if not pair or not pair[0]:
            return
        aliases = dict(self.app.service.settings.model_aliases)
        aliases[pair[0]] = pair[1]
        self.app.service.settings.model_aliases = aliases
        self._reload_aliases()

    def _edit_alias(self) -> None:
        selection = self.alias_tree.selection()
        if not selection:
            return
        values = self.alias_tree.item(selection[0], "values")
        pair = self._alias_dialog(values[0], "" if "（沿用" in values[1] else values[1])
        if not pair:
            return
        aliases = dict(self.app.service.settings.model_aliases)
        aliases.pop(values[0], None)
        if pair[0]:
            aliases[pair[0]] = pair[1]
        self.app.service.settings.model_aliases = aliases
        self._reload_aliases()

    def _remove_alias(self) -> None:
        selection = self.alias_tree.selection()
        if not selection:
            return
        aliases = dict(self.app.service.settings.model_aliases)
        aliases.pop(self.alias_tree.item(selection[0], "values")[0], None)
        self.app.service.settings.model_aliases = aliases
        self._reload_aliases()

    # --- 資料管理 ---------------------------------------------------------
    def _export(self) -> None:
        path = filedialog.asksaveasfilename(
            title="匯出設定", defaultextension=".json",
            filetypes=[("JSON", "*.json"), ("所有檔案", "*")])
        if not path:
            return
        try:
            service = self.app.service
            export_settings(path, {"profiles": [p.to_dict() for p in service.profiles()]},
                            service.settings.to_dict())
        except OSError as exc:
            messagebox.showerror("匯出失敗", str(exc))
            return
        self.lbl_message.configure(text=f"已匯出至 {path}（不含任何 API Key）")

    def _migrate(self) -> None:
        """從另一台 Mac 搬移設定：先預覽，再套用。"""
        path = filedialog.askopenfilename(
            title="選擇從另一台 Mac 匯出的設定檔",
            filetypes=[("JSON", "*.json"), ("所有檔案", "*")])
        if not path:
            return
        service = self.app.service
        try:
            plan = service.plan_migration(path)
        except (ValueError, OSError) as exc:
            messagebox.showerror("無法讀取設定檔", str(exc))
            return

        # 搬移前先講清楚會發生什麼事，避免使用者誤以為金鑰也會跟著搬過來。
        lines = []
        if plan.get("foreign_machine"):
            lines.append(f"來源機器：{plan.get('source_machine', '未知')}")
            lines.append(f"本機　　：{plan.get('current_machine', '未知')}")
        else:
            lines.append(f"來源機器：{plan.get('source_machine', '未知')}（與本機相同）")
        lines.append(f"API 設定：{plan.get('profile_count', 0)} 組"
                     f"（新增 {len(plan.get('new_profiles') or [])} 組）")
        lines.append("")
        lines.append("搬移後會：")
        lines.append("　• 套用 API 設定與一般設定（連接埠、監聽模式、模型對照等）")
        lines.append("　• 依本機區網 IP 重新產生 HTTPS 憑證")
        lines.append("　• 需要你重新輸入各組 API Key —— 金鑰存在 Keychain，不會跨機器搬運")
        lines.append("")
        lines.append("要繼續嗎？")

        if not messagebox.askyesno("從其他 Mac 搬移設定", "\n".join(lines)):
            return

        try:
            report = service.apply_migration(path)
        except Exception as exc:
            messagebox.showerror("搬移失敗", str(exc))
            return

        self._reload_from_service()
        self.app.refresh_all()

        result = [f"已匯入 {report.get('imported_profiles', 0)} 組 API 設定。"]
        if report.get("certificate_note"):
            result.append(report["certificate_note"])
        names = report.get("needs_key_profiles") or []
        if names:
            result.append("")
            result.append("請到「API 設定」頁重新輸入金鑰：")
            result.extend(f"　• {name}" for name in names)
        messagebox.showinfo("搬移完成", "\n".join(result))
        self.lbl_message.configure(text=f"已從其他 Mac 搬移 {report.get('imported_profiles', 0)} 組設定，"
                                       "請重新輸入各組 API Key。")

    def _reload_from_service(self) -> None:
        """把服務層的最新設定同步回畫面上的欄位。"""
        settings = self.app.service.settings
        self.var_port.set(str(settings.port))
        self.var_tls.set(settings.use_tls)
        self.var_bind.set(settings.bind_mode)
        self.var_origins.set(", ".join(settings.allowed_origins))
        self.var_allowlist.set(", ".join(settings.ip_allowlist))
        self.var_timeout.set(str(int(settings.request_timeout)))
        self.var_verify.set(settings.verify_upstream_tls)
        self.var_mode.set(settings.upstream_mode)
        self.var_proxy.set(settings.local_proxy_base_url)
        self.var_maxlog.set(str(settings.max_log_entries))
        self._reload_aliases()

    def _regen_cert(self) -> None:
        if not messagebox.askyesno("重新產生憑證",
                                   "將重新產生自簽憑證（含目前區網 IP）。\n"
                                   "若先前已安裝信任，新憑證需要重新安裝一次信任。\n\n要繼續嗎？"):
            return
        self.controller.submit(lambda: self.app.service.ensure_certificate(regenerate=True),
                               lambda res: self.lbl_message.configure(
                                   text="憑證已重新產生。先前安裝的信任設定是綁在舊憑證上的，"
                                        "請再執行一次「安裝信任」，否則 Office 外plug 會出現「Connection error」。"))

    def _uninstall(self) -> None:
        if not messagebox.askyesno(
                "解除安裝",
                "將會執行以下動作（無法復原，請先確認已匯出設定）：\n\n"
                "1. 移除 Keychain 中本 App 的所有金鑰與 token\n"
                "2. 移除憑證的信任設定\n"
                "3. 刪除本機資料夾（設定、日誌、憑證）\n\n"
                "確定要繼續嗎？"):
            return
        report = uninstall(remove_app_data=True, remove_trust_settings=True)
        self.lbl_message.configure(text="解除安裝完成：" + "；".join(f"{k}：{v}" for k, v in report.items()))
        messagebox.showinfo("解除安裝完成", "\n".join(f"{k}：{v}" for k, v in report.items()))

    def _save(self) -> None:
        settings = self.app.service.settings
        try:
            settings.port = int(self.var_port.get())
        except ValueError:
            self.lbl_message.configure(text="連接埠必須是整數。")
            return
        settings.use_tls = bool(self.var_tls.get())
        settings.bind_mode = self.var_bind.get()
        origins = [item.strip() for item in self.var_origins.get().split(",") if item.strip()]
        settings.allowed_origins = origins or [ORIGIN]
        settings.ip_allowlist = [item.strip() for item in self.var_allowlist.get().split(",") if item.strip()]
        settings.upstream_mode = self.var_mode.get()
        settings.local_proxy_base_url = self.var_proxy.get().strip()
        try:
            settings.request_timeout = float(self.var_timeout.get())
        except ValueError:
            settings.request_timeout = 120.0
        settings.verify_upstream_tls = bool(self.var_verify.get())
        settings.auto_start_gateway = bool(self.var_autostart.get())
        try:
            settings.max_log_entries = int(self.var_maxlog.get())
        except ValueError:
            settings.max_log_entries = 500
        self.app.service.save_settings(settings)
        self.lbl_message.configure(text="設定已儲存。若 Gateway 正在執行，請重新啟動以套用。")

    def reload(self) -> None:
        self._reload_from_service()

    def on_show(self) -> None:
        self._reload_from_service()


class MainWindow(tk.Tk):
    """主視窗：側邊導覽 + 內容區 + 狀態列。"""

    NAV = [
        ("overview", "總覽"),
        ("api", "API 設定"),
        ("workflow", "連線與操作"),
        ("diagnostics", "診斷與日誌"),
        ("settings", "一般設定"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1140x780")
        self.minsize(1020, 700)
        _configure_styles(self)
        self.service = GatewayService()
        self.controller = AppController(self.service)
        self._nav_buttons: Dict[str, ttk.Button] = {}
        self._pages: Dict[str, Page] = {}
        self._current = ""

        container = ttk.Frame(self, style="App.TFrame")
        container.pack(fill="both", expand=True)

        sidebar = tk.Frame(container, bg="#12241f", width=212)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        ttk.Label(sidebar, text="Claude Office", style="Side.TLabel",
                  font=("PingFang TC", 15, "bold")).pack(anchor="w", padx=18, pady=(20, 0))
        ttk.Label(sidebar, text="Gateway", style="SideAccent.TLabel",
                  font=("PingFang TC", 15, "bold")).pack(anchor="w", padx=18)
        ttk.Label(sidebar, text="v1.0.0", style="SideDim.TLabel").pack(anchor="w", padx=18, pady=(2, 18))
        for key, label in self.NAV:
            button = ttk.Button(sidebar, text=label, command=lambda k=key: self.show_page(k),
                                style="Nav.TButton" if key != "overview" else "NavActive.TButton")
            button.pack(fill="x", padx=8, pady=1)
            self._nav_buttons[key] = button
        tk.Frame(sidebar, bg="#12241f").pack(fill="both", expand=True)
        self.lbl_side = ttk.Label(sidebar, text="", style="SideAccent.TLabel",
                                  font=("PingFang TC", 9), anchor="w", justify="left", wraplength=180)
        self.lbl_side.pack(anchor="w", padx=18, pady=(0, 18))

        content = ttk.Frame(container, style="App.TFrame")
        content.pack(side="left", fill="both", expand=True)
        self.content = content

        self.status_var = tk.StringVar(value="就緒")
        status_bar = tk.Label(self, textvariable=self.status_var, anchor="w", padx=14, pady=4,
                              bg="#e8eaed", fg="#3b4750", font=("PingFang TC", 10))
        status_bar.pack(fill="x", side="bottom")

        self.bind_all("<MouseWheel>", self._on_mousewheel)
        self.show_page("overview")
        self.after(800, self._tick)
        self.after(600, self._auto_start_gateway)

    def _auto_start_gateway(self) -> None:
        """依設定在啟動時自動開啟 Gateway。"""
        ok, message = self.service.auto_start_gateway()
        if not ok:
            return
        self.status_var.set(message)
        self.refresh_all()

    def refresh_all(self) -> None:
        """所有頁面重新載入資料（設定搬移／外部變更後呼叫）。"""
        for page in self._pages.values():
            try:
                page.reload()
                page.refresh()
            except Exception:
                log.exception("頁面更新失敗")

    def _on_mousewheel(self, event) -> None:
        page = self._pages.get(self._current)
        if page is not None:
            page.handle_mousewheel(event)

    # --- 頁面切換 ---------------------------------------------------------
    def show_page(self, key: str) -> None:
        if key not in self._pages:
            page_class = {
                "overview": OverviewPage,
                "api": ProfilesPage,
                "workflow": WorkflowPage,
                "diagnostics": DiagnosticsPage,
                "settings": SettingsPage,
            }[key]
            page = page_class(self.content, self)
            self._pages[key] = page
        for existing in self._pages.values():
            existing.pack_forget()
        page = self._pages[key]
        page.pack(fill="both", expand=True)
        self._current = key
        for nav_key, button in self._nav_buttons.items():
            button.configure(style="NavActive.TButton" if nav_key == key else "Nav.TButton")
        page.on_show()

    # --- 工具 -------------------------------------------------------------
    def copy_to_clipboard(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)
        self.status_var.set("已複製到剪貼簿。")

    def _tick(self) -> None:
        self.controller.pump()
        page = self._pages.get(self._current)
        if page is not None:
            try:
                page.refresh()
            except Exception:
                log.exception("頁面更新失敗")
        running = self.service.is_running()
        self.lbl_side.configure(text="● Gateway 執行中" if running else "○ Gateway 未啟動")
        self.after(1000, self._tick)

    def _on_close(self) -> None:
        self.service.shutdown()
        self.destroy()


def main() -> int:
    from .paths import ensure_dirs, logs_dir
    ensure_dirs()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(str(logs_dir() / "app.log"), encoding="utf-8")],
    )
    try:
        ensure_install_record()
    except Exception:
        log.exception("寫入安裝紀錄失敗")
    ok, message = check_runtime()
    if not ok:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("無法啟動", message)
        root.destroy()
        return 1
    window = MainWindow()
    window.mainloop()
    return 0
