"""feeder_gui.py - Photon 飞达管理助手（GUI）

功能：
  - 串口连接：USB-RS485 直连，或经主板 M485 桥接
  - 扫描总线：0xC3 找未编址飞达 + 逐地址 0x01 找已编址飞达
  - 修改槽位：0xC2 按 UUID 写入新地址，不影响其它飞达
  - 闪灯定位：0xC1 让选中的飞达闪灯，方便对照实物

打包 EXE：pyinstaller --noconfirm --clean "Photon飞达管理助手.spec"
（spec 已通过 hiddenimports 带入 host/tools/make_image.py）
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import photon_protocol as pp
import updater
from feeder_cli import (M485Transport, SerialTransport, do_upgrade,
                        load_upgrade_image)

# 飞达助手版本：每次更新递增，显示在窗口标题和工具栏
APP_VERSION = "1.6.5"
# GitHub 访问方式的界面文案 ↔ updater 模式
PROXY_LABELS = {
    "direct": "直连",
    "mirror": "镜像加速",
}
LABEL_TO_MODE = {v: k for k, v in PROXY_LABELS.items()}
# 镜像源：两个 jsDelivr 节点 + 自定义 gh-proxy 前缀
MIRROR_LABELS = {
    "cdn.jsdelivr.net": "cdn.jsdelivr.net",
    "fastly.jsdelivr.net": "fastly.jsdelivr.net",
    "custom": "自定义（gh-proxy 前缀）",
}
LABEL_TO_SOURCE = {v: k for k, v in MIRROR_LABELS.items()}
# 舵机额定寿命（次）：飞达以舵机为唯一主要磨损件，用其寿命估算飞达寿命
SERVO_LIFE_CYCLES = {
    "SG90（塑料齿）": 50000,
    "MG90S（金属齿）": 100000,
}


def uuid_text(u: bytes) -> str:
    return "-".join(f"{b:02X}" for b in u)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Photon 飞达管理助手 v{APP_VERSION}")
        self.geometry("900x680")
        self.minsize(820, 600)

        self.t = None                 # 传输层（SerialTransport / M485Transport）
        self.feeders: dict[bytes, dict] = {}
        self.busy = False
        self.net_busy = False         # 联网检查/下载更新时置位（与串口 busy 独立）
        self.update_dlg = None
        self._release = None          # 最近一次获取到的 Release JSON
        self.q: queue.Queue = queue.Queue()

        updater.load_config()         # 读取上次的 GitHub 代理/镜像设置
        self._build()
        self.refresh_ports()
        self._fit_window()            # 按内容撑开高度，避免底部状态栏被裁掉
        self.after(100, self._poll)
        self.after(1200, self._auto_check)      # 启动后自动检查更新
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------------- 界面 ----------------
    def _build(self):
        top = ttk.LabelFrame(self, text="连接")
        top.pack(fill="x", padx=8, pady=6)

        ttk.Label(top, text="串口").grid(row=0, column=0, padx=4, pady=6)
        self.port_var = tk.StringVar(value="COM9")
        self.port_cb = ttk.Combobox(top, textvariable=self.port_var, width=10)
        self.port_cb.grid(row=0, column=1, padx=4)
        ttk.Button(top, text="刷新", command=self.refresh_ports).grid(row=0, column=2, padx=4)

        self.rated_life = SERVO_LIFE_CYCLES["SG90（塑料齿）"]
        self.feeders: dict[bytes, dict] = {}
        self.m485_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text="M485 桥接（主板串口）", variable=self.m485_var).grid(
            row=0, column=3, padx=8)

        self.conn_btn = ttk.Button(top, text="打开", command=self.toggle_conn)
        self.conn_btn.grid(row=0, column=4, padx=8)
        self.conn_lbl = ttk.Label(top, text="未连接", foreground="gray")
        self.conn_lbl.grid(row=0, column=5, padx=8)

        mid = ttk.LabelFrame(self, text="飞达列表")
        mid.pack(fill="both", expand=True, padx=8, pady=4)

        bar = ttk.Frame(mid)
        bar.pack(fill="x", pady=4)
        self.scan_btn = ttk.Button(bar, text="扫描飞达", command=self.scan)
        self.scan_btn.pack(side="left", padx=4)
        ttk.Label(bar, text="地址扫描上限").pack(side="left", padx=(16, 2))
        self.range_var = tk.StringVar(value="20")
        ttk.Spinbox(bar, from_=1, to=254, textvariable=self.range_var, width=5).pack(side="left")
        self.id_btn = ttk.Button(bar, text="闪灯定位", command=self.identify)
        self.id_btn.pack(side="left", padx=16)
        self.cnt_btn = ttk.Button(bar, text="读取计数", command=self.refresh_counts)
        self.cnt_btn.pack(side="left", padx=4)
        self.rst_btn = ttk.Button(bar, text="重置计数", command=self.reset_counts)
        self.rst_btn.pack(side="left", padx=4)

        ttk.Label(bar, text="舵机型号").pack(side="right", padx=(6, 2))
        self.servo_var = tk.StringVar(value="SG90（塑料齿）")
        ttk.Combobox(bar, textvariable=self.servo_var, state="readonly", width=14,
                     values=list(SERVO_LIFE_CYCLES)).pack(side="right")
        self.servo_var.trace_add("write", lambda *_: self._on_servo_change())
        ttk.Label(bar, text=f"v{APP_VERSION}", foreground="gray").pack(
            side="right", padx=6)

        cols = ("slot", "uuid", "ver", "count", "life", "trim", "state")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", height=12,
                                 selectmode="extended")
        self.tree.heading("slot", text="槽位")
        self.tree.heading("uuid", text="UUID（Hardware ID）")
        self.tree.heading("ver", text="固件版本")
        self.tree.heading("count", text="送料次数")
        self.tree.heading("life", text="预计剩余（按舵机）")
        self.tree.heading("trim", text="2mm半行程")
        self.tree.heading("state", text="状态")
        self.tree.column("slot", width=60, anchor="center")
        self.tree.column("uuid", width=270, anchor="center")
        self.tree.column("ver", width=80, anchor="center")
        self.tree.column("count", width=90, anchor="center")
        self.tree.column("life", width=150, anchor="center")
        self.tree.column("trim", width=80, anchor="center")
        self.tree.column("state", width=80, anchor="center")
        self.tree.pack(fill="both", expand=True, padx=4, pady=4)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Double-1>", lambda e: self.identify())

        edit = ttk.LabelFrame(self, text="修改槽位（先选中一行）")
        edit.pack(fill="x", padx=8, pady=4)
        ttk.Label(edit, text="新槽位").pack(side="left", padx=6, pady=6)
        self.slot_var = tk.StringVar(value="1")
        ttk.Spinbox(edit, from_=1, to=254, textvariable=self.slot_var, width=6).pack(side="left")
        self.prog_btn = ttk.Button(edit, text="写入槽位", command=self.program)
        self.prog_btn.pack(side="left", padx=12)
        ttk.Label(edit, text="写入后请在 OpenPnP 中同步修改槽位与 Hardware ID",
                  foreground="gray").pack(side="left", padx=12)

        trim = ttk.LabelFrame(self, text="2mm 半行程角度（4mm 为一个完整行程，用于抵消机械间隙）")
        trim.pack(fill="x", padx=8, pady=4)
        ttk.Label(trim, text="角度(°)").pack(side="left", padx=6, pady=6)
        self.trim_var = tk.StringVar(value=str(pp.SPAN_DEG_DEFAULT))
        ttk.Spinbox(trim, from_=pp.SPAN_DEG_MIN, to=pp.SPAN_DEG_MAX, increment=1,
                    textvariable=self.trim_var, width=6).pack(side="left")
        ttk.Button(trim, text="读取", command=self.read_trim).pack(side="left", padx=(12, 4))
        ttk.Button(trim, text="写入选中", command=self.write_trim).pack(side="left", padx=4)
        ttk.Button(trim, text="恢复默认", command=self.reset_trim).pack(side="left", padx=4)
        ttk.Label(trim, text="默认 95°（含 5° 间隙补偿）；第一颗偏少加大、偏多减小（1° 步进）",
                  foreground="gray").pack(side="left", padx=12)

        up = ttk.LabelFrame(self, text="在线升级（可 Ctrl/Shift 多选批量）")
        up.pack(fill="x", padx=8, pady=4)
        ttk.Label(up, text="镜像").pack(side="left", padx=6, pady=6)
        self.img_var = tk.StringVar(value=self._default_image())
        ttk.Entry(up, textvariable=self.img_var, width=52).pack(side="left")
        ttk.Button(up, text="浏览...", command=self.browse_image).pack(side="left", padx=6)
        self.up_btn = ttk.Button(up, text="批量在线升级", command=self.batch_upgrade)
        self.up_btn.pack(side="left", padx=12)
        ttk.Button(up, text="检查更新", command=self.check_updates).pack(side="left", padx=4)
        ttk.Label(up, text="支持未编址（UUID 定向）",
                  foreground="gray").pack(side="left", padx=6)

        self.log = tk.Text(self, height=9, state="disabled", font=("Consolas", 9))
        self.log.pack(fill="x", padx=8, pady=(2, 2))
        self.status = ttk.Label(self, text="就绪", anchor="w")
        self.status.pack(fill="x", padx=8, pady=(0, 4))

    # ---------------- 工具 ----------------
    def _fit_window(self):
        """按内容实际请求的尺寸定初始窗口大小。

        控件较多，固定 900x680 在 125%/150% 缩放下装不下：pack 顺序靠后的
        日志与状态栏会被裁掉（状态栏只剩 1px 高，等于看不见）。这里改用
        「控件请求尺寸」作初始高度；屏幕装不下时先压缩日志行数（最少 3 行），
        并把最小高度锁在同一尺寸，保证任何缩放比例下状态栏都完整可见。
        """
        self.update_idletasks()
        max_h = self.winfo_screenheight() - 80      # 给标题栏/任务栏留余量
        h = self.winfo_reqheight()
        while h > max_h and int(self.log["height"]) > 3:
            self.log.configure(height=int(self.log["height"]) - 1)
            self.update_idletasks()
            h = self.winfo_reqheight()
        w = min(max(900, self.winfo_reqwidth()), self.winfo_screenwidth() - 40)
        h = min(max(680, h), max_h)
        self.geometry(f"{w}x{h}")
        self.minsize(820, h)

    @staticmethod
    def _default_image() -> str:
        """默认镜像路径：兼容源码运行、dist 内 EXE、以及 EXE 被单独拷走三种情况。"""
        candidates: list[str] = []
        if getattr(sys, "frozen", False):
            base = os.path.dirname(os.path.abspath(sys.executable))
            candidates.append(os.path.join(base, "feeder_image.hex"))
            candidates.append(os.path.join(base, "..", "firmware", "build", "feeder_image.hex"))
        candidates.append(os.path.join("firmware", "build", "feeder_image.hex"))
        for c in candidates:
            if os.path.isfile(c):
                return os.path.abspath(c)
        return candidates[-1]

    def log_msg(self, msg: str):
        self.log.configure(state="normal")
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_busy(self, busy: bool, text: str = ""):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.scan_btn, self.prog_btn, self.id_btn, self.up_btn, self.conn_btn):
            b.configure(state=state)
        self.status.configure(text=text or ("就绪" if not busy else "处理中..."))

    def refresh_ports(self):
        try:
            from serial.tools import list_ports
            ports = sorted(p.device for p in list_ports.comports())
        except Exception:
            ports = []
        self.port_cb.configure(values=ports)
        if ports and self.port_var.get() not in ports:
            self.port_var.set(ports[0])

    def toggle_conn(self):
        if self.t is not None:
            try:
                self.t.close()
            except Exception:
                pass
            self.t = None
            self.conn_btn.configure(text="打开")
            self.conn_lbl.configure(text="未连接", foreground="gray")
            self.log_msg("串口已关闭")
            return
        port = self.port_var.get().strip()
        known = list(self.port_cb.cget("values"))
        if known and port not in known:
            messagebox.showerror("打开失败",
                                 f"串口 {port} 不存在。\n\n"
                                 "请检查 USB 线/驱动，或点“刷新”重新枚举串口。")
            return
        try:
            if self.m485_var.get():
                self.t = M485Transport(port)
            else:
                self.t = SerialTransport(port)
        except SystemExit as exc:
            messagebox.showerror("打开失败", str(exc))
            return
        self.conn_btn.configure(text="关闭")
        self.conn_lbl.configure(text=f"已连接 {port}", foreground="green")
        self.log_msg(f"已打开 {port}（{'M485 桥接' if self.m485_var.get() else 'RS485 直连'}）")

    def selected_uuid(self) -> bytes | None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选中一台飞达")
            return None
        return bytes.fromhex(sel[0].replace("-", ""))

    def on_select(self, _event=None):
        sel = self.tree.selection()
        if sel:
            self.slot_var.set(self.tree.item(sel[0], "values")[0])

    def on_close(self, force: bool = False):
        """关闭窗口。升级/写操作进行中默认拦截：
        do_upgrade 第一步已擦除启动信息，中途退出会让飞达停在 ISP 模式。"""
        if self.busy and not force:
            if not messagebox.askyesno(
                    "任务进行中",
                    "串口任务尚未完成。\n\n"
                    "若正在在线升级，中途退出会让飞达停在 ISP 模式，"
                    "需要接线重新烧录才能恢复。\n\n确定要退出吗？"):
                return
        if self.t is not None:
            try:
                self.t.close()
            except Exception:
                pass
        self.destroy()

    # ---------------- 后台任务 ----------------
    def _run(self, fn, *args):
        if self.busy:
            return
        if self.t is None:
            messagebox.showinfo("提示", "请先打开串口")
            return
        self.set_busy(True)
        threading.Thread(target=self._worker, args=(fn, args), daemon=True).start()

    def _worker(self, fn, args):
        try:
            fn(*args)
        except Exception as exc:                       # 串口异常等统一进日志
            self.q.put(("log", f"出错：{exc}"))
        finally:
            self.q.put(("busy", False))

    def _poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                try:
                    self._dispatch(kind, data)
                except Exception as exc:      # 单个消息处理失败不能拖垮轮询链
                    self.log_msg(f"界面刷新出错（{kind}）：{exc}")
        except queue.Empty:
            pass
        finally:
            # 必须无条件重新挂载，否则 busy=False 的消息永不消费、按钮永久禁用
            self.after(100, self._poll)

    def _dispatch(self, kind: str, data):
        if kind == "log":
            self.log_msg(data)
        elif kind == "busy":
            self.set_busy(data)
        elif kind == "progress":
            self.status.configure(text=data)
        elif kind == "scan_done":
            self._fill_tree(data)
        elif kind == "trim_value":
            self.trim_var.set(str(data))
        elif kind == "update_info":
            self._on_update_info(data)
        elif kind == "update_error":
            self._on_update_error(data)
        elif kind == "fw_downloaded":
            self._on_fw_downloaded(data)
        elif kind == "app_downloaded":
            self._on_app_downloaded(data)
        elif kind == "speed_result":
            self._on_speed_result(data)
        elif kind == "net_done":
            self.net_busy = False
            self.status.configure(text="处理中..." if self.busy else "就绪")

    # ---------------- 在线检查更新（GitHub Releases） ----------------
    def _dlg_state(self, text: str):
        if self.update_dlg is not None and self.update_dlg.winfo_exists():
            self.update_dlg.set_state(text)
        self.log_msg(text)

    def _net_run(self, fn, *args):
        """联网任务：不占用串口 busy，只防并发。"""
        if self.net_busy:
            return
        self.net_busy = True
        self.status.configure(text="联网操作中...")
        threading.Thread(target=self._net_worker, args=(fn, args), daemon=True).start()

    def _net_worker(self, fn, args):
        try:
            fn(*args)
        except Exception as exc:
            self.q.put(("update_error", str(exc)))
        finally:
            self.q.put(("net_done", None))

    def check_updates(self):
        if self.net_busy:
            return
        if self.update_dlg is None or not self.update_dlg.winfo_exists():
            self.update_dlg = UpdateDialog(self)
        self.update_dlg.set_state("正在连接 GitHub 检查更新...")
        self._net_run(self._check_worker)

    def _auto_check(self):
        """启动后自动检查更新：有新版才弹窗，无更新或断网都静默。"""
        if self.net_busy:
            return
        self._net_run(self._check_worker)

    def _check_worker(self):
        rel, source = updater.get_release_with_fallback()
        app_ver = rel.get("_manifest", {}).get("app_version")
        if not app_ver:
            try:
                app_ver = updater.get_app_manifest(rel).get("app_version")
            except Exception:
                pass                   # 老 Release 没有 manifest，只显示固件信息
        self.q.put(("update_info", {
            "release": rel,
            "source": source,
            "fw": updater.fw_version_of(rel),
            "app": app_ver,
            "app_newer": updater.is_newer(app_ver or "", APP_VERSION),
            "fw_newer": updater.is_newer(updater.fw_version_of(rel) or "",
                                         updater.BUNDLED_FW_VERSION),
        }))

    def _on_update_info(self, info: dict):
        self._release = info["release"]
        dlg = self.update_dlg
        if dlg is None or not dlg.winfo_exists():
            # 自动检查：只有确实存在更新时才弹出窗口，否则只在日志留一行
            if not (info.get("app_newer") or info.get("fw_newer")):
                self.log_msg(f"已是最新版本：助手 v{APP_VERSION}，固件 {info['fw']}")
                return
            self.update_dlg = UpdateDialog(self)
            dlg = self.update_dlg
            dlg.lift()
            dlg.focus_force()
        dlg.set_info(info)
        self.log_msg(f"最新固件 {info['fw']}，最新助手 {info['app'] or '未知'}，"
                     f"当前助手 v{APP_VERSION}（来源：{info.get('source', '?')}）")

    def _on_update_error(self, msg: str):
        if self.update_dlg is None or not self.update_dlg.winfo_exists():
            self.log_msg(f"检查更新失败：{msg}（可稍后用“检查更新”手动重试）")
            return
        self._dlg_state(f"更新操作失败：{msg}\n"
                        "连不上 GitHub 时可在下方切换「直连 / 镜像加速」，或先做延迟检测")

    def speed_test(self):
        """并行检测直连与各镜像的延迟，结果在更新窗口显示并预填最快项。"""
        if self.net_busy:
            return
        self._dlg_state("正在检测各线路延迟...")
        if self.update_dlg is not None and self.update_dlg.winfo_exists():
            self.update_dlg.set_speed("检测中（每条线路最长 6 秒）...")
        self._net_run(self._speed_worker)

    def _speed_worker(self):
        import concurrent.futures
        custom = self._custom_mirror()
        targets = [
            ("直连", "direct", "cdn.jsdelivr.net"),
            ("cdn.jsdelivr", "mirror", "cdn.jsdelivr.net"),
            ("fastly.jsdelivr", "mirror", "fastly.jsdelivr.net"),
            ("自定义镜像", "mirror", "custom"),
        ]
        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                pool.submit(updater.measure_latency, mode, source, custom):
                    (label, mode, source)
                for label, mode, source in targets
            }
            for fut in concurrent.futures.as_completed(futures):
                label, mode, source = futures[fut]
                try:
                    ms = fut.result()
                except Exception:
                    ms = None
                results.append({"label": label, "mode": mode,
                                "source": source, "ms": ms})
        self.q.put(("speed_result", results))

    def _custom_mirror(self) -> str:
        if self.update_dlg is not None and self.update_dlg.winfo_exists():
            addr = self.update_dlg.addr_var.get().strip()
            if addr:
                return addr
        return updater.get_config()["custom"]

    def _on_speed_result(self, results: list[dict]):
        parts = [f"{r['label']}：{str(r['ms']) + ' ms' if r['ms'] is not None else '超时/失败'}"
                 for r in results]
        text = "　".join(parts)
        usable = [r for r in results if r["ms"] is not None]
        best = min(usable, key=lambda r: r["ms"]) if usable else None
        if best:
            text += f"\n最快：{best['label']}（{best['ms']} ms），已填入上方选项，点「应用并重试」生效"
            if self.update_dlg is not None and self.update_dlg.winfo_exists():
                dlg = self.update_dlg
                dlg.mode_var.set(PROXY_LABELS[best["mode"]])
                dlg.src_var.set(MIRROR_LABELS[best["source"]])
                dlg._on_mode()
        else:
            text += "\n所有线路均失败：请检查网络，或改用自定义镜像前缀"
        if self.update_dlg is not None and self.update_dlg.winfo_exists():
            self.update_dlg.set_speed(text)
        self.log_msg("延迟检测：" + "；".join(parts))

    def download_remote_firmware(self, upgrade_after: bool):
        if self.net_busy or not self._release:
            return
        if upgrade_after:
            if self.t is None:
                messagebox.showinfo("提示", "请先打开串口")
                return
            if not self.tree.selection():
                messagebox.showinfo("提示", "请先在列表中选中要升级的飞达")
                return
        self._dlg_state("正在下载最新固件...")
        self._net_run(self._dl_fw_worker, upgrade_after)

    def _dl_fw_worker(self, upgrade_after: bool):
        path, ver = updater.download_firmware(self._release)
        self.q.put(("fw_downloaded", (path, ver, upgrade_after)))

    def _on_fw_downloaded(self, data):
        path, ver, upgrade_after = data
        self.img_var.set(path)
        self._dlg_state(f"固件 {ver} 已下载并校验：{path}")
        if upgrade_after:
            self.batch_upgrade()       # 走原有升级流程（含确认框）

    def update_app(self):
        if self.net_busy or not self._release:
            return
        if not getattr(sys, "frozen", False):
            messagebox.showinfo("提示", "源码运行不支持自更新，请用 git pull 更新")
            return
        self._dlg_state("正在下载新版助手...")
        self._net_run(self._dl_app_worker)

    def _dl_app_worker(self):
        path = updater.download_app(self._release)
        self.q.put(("app_downloaded", path))

    def _on_app_downloaded(self, path: str):
        if not messagebox.askyesno("更新助手", "新版助手已下载，现在替换并重启？\n"
                                            "（当前串口连接会关闭）"):
            self._dlg_state(f"已下载，稍后可再次点击更新：{path}")
            return
        try:
            updater.apply_app_update(path)
        except Exception as exc:
            messagebox.showerror("更新失败", str(exc))
            return
        self.log_msg("正在替换并重启助手...")
        self.on_close(force=True)

    # ---------------- 扫描 ----------------
    def scan(self):
        try:
            max_addr = max(1, min(254, int(self.range_var.get())))
        except ValueError:
            messagebox.showinfo("提示", "地址扫描上限必须是数字")
            return
        self._run(self._scan_worker, max_addr)

    def _scan_worker(self, max_addr: int):
        found: dict[bytes, dict] = {}
        pid = 0x40
        self.q.put(("progress", "扫描未编址飞达（0xC3）..."))
        for _ in range(3):
            for p in self.t.transact(pp.uninitialized_feeders_respond(pid), timeout=0.15):
                if len(p.payload) >= 13:
                    found[p.payload[1:13]] = {"addr": p.frm, "state": "未编址"}
            pid = (pid + 1) & 0xFF
        for addr in range(1, max_addr + 1):
            self.q.put(("progress", f"扫描地址 {addr}/{max_addr} ..."))
            for p in self.t.transact(pp.get_feeder_id(addr, pid), timeout=0.12):
                if len(p.payload) >= 13:
                    found[p.payload[1:13]] = {"addr": p.frm, "state": "已编址"}
            pid = (pid + 1) & 0xFF

        # 读取每台的固件版本（0x34）：已编址用定向，未编址用广播 + UUID
        self.q.put(("progress", "读取飞达固件版本 ..."))
        for u, info in found.items():
            if info["state"] == "未编址":
                pkt = pp.get_fw_version(pp.BROADCAST, pid, u)
            else:
                pkt = pp.get_fw_version(info["addr"], pid)
            pid = (pid + 1) & 0xFF
            r = self.t.transact(pkt, timeout=0.12)
            if r and len(r[0].payload) >= 3 and r[0].payload[0] == pp.STATUS_OK:
                info["ver"] = f"{r[0].payload[1]}.{r[0].payload[2]}"
            else:
                info["ver"] = "—"          # 旧固件不支持 0x34

        # 读取已编址飞达的送料计数（VENDOR 0x02）；未编址无法访问 VENDOR
        self.q.put(("progress", "读取送料计数 ..."))
        for _u, info in found.items():
            info["count"] = None
            if info["state"] != "已编址":
                continue
            r = self.t.transact(pp.vendor_read_counters(info["addr"], pid), timeout=0.12)
            pid = (pid + 1) & 0xFF
            if r and len(r[0].payload) >= 1 + pp.VENDOR_OPTIONS_LEN \
                    and r[0].payload[0] == pp.STATUS_OK:
                b = r[0].payload
                info["count"] = b[4] | (b[5] << 8) | (b[6] << 16) | (b[7] << 24)

        self.q.put(("log", f"扫描完成：发现 {len(found)} 台飞达"))
        self.q.put(("scan_done", found))

    def life_text(self, count) -> str:
        if count is None:
            return "—"
        remain = max(0, self.rated_life - int(count))
        used = min(100.0, count * 100.0 / self.rated_life)
        return f"剩 {remain:,} 次（{used:.0f}%）"

    def _on_servo_change(self):
        self.rated_life = SERVO_LIFE_CYCLES.get(self.servo_var.get(), 50000)
        if self.feeders:
            self._fill_tree(self.feeders)

    def _fill_tree(self, found: dict[bytes, dict]):
        self.feeders = found
        self.tree.delete(*self.tree.get_children())
        for u, info in sorted(found.items(), key=lambda kv: kv[1]["addr"]):
            count = info.get("count")
            self.tree.insert("", "end", iid=uuid_text(u),
                             values=(info["addr"], uuid_text(u),
                                     info.get("ver", "—"),
                                     "—" if count is None else count,
                                     self.life_text(count),
                                     "—" if info.get("trim") is None
                                     else f"{pp.span_us_to_deg(info['trim'])}°",
                                     info["state"]))

    # ---------------- 送料计数 ----------------
    def refresh_counts(self):
        if not self.feeders:
            messagebox.showinfo("提示", "请先扫描飞达")
            return
        self._run(self._counts_worker, list(self.feeders))

    def _counts_worker(self, uuids: list[bytes]):
        pid = 0x60
        for u in uuids:
            info = self.feeders.get(u)
            if not info or info.get("state") != "已编址":
                continue
            r = self.t.transact(pp.vendor_read_counters(info["addr"], pid), timeout=0.2)
            pid = (pid + 1) & 0xFF
            if r and len(r[0].payload) >= 1 + pp.VENDOR_OPTIONS_LEN \
                    and r[0].payload[0] == pp.STATUS_OK:
                b = r[0].payload
                info["count"] = b[4] | (b[5] << 8) | (b[6] << 16) | (b[7] << 24)
            else:
                info["count"] = None
        self.q.put(("log", "送料计数已刷新"))
        self.q.put(("scan_done", self.feeders))

    def reset_counts(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选中飞达（可 Ctrl/Shift 多选）")
            return
        uuids = [bytes.fromhex(s.replace("-", "")) for s in sel]
        if not messagebox.askyesno("确认", f"将 {len(uuids)} 台飞达的送料计数清零？\n"
                                   "该操作不可撤销。"):
            return
        self._run(self._reset_worker, uuids)

    def _reset_worker(self, uuids: list[bytes]):
        pid = 0x70
        ok = 0
        for u in uuids:
            info = self.feeders.get(u)
            if not info or info.get("state") != "已编址":
                self.q.put(("log", f"跳过未编址飞达 {uuid_text(u)}"))
                continue
            r = self.t.transact(pp.vendor_reset_counters(info["addr"], pid), timeout=0.2)
            pid = (pid + 1) & 0xFF
            if r and len(r[0].payload) >= 1 + pp.VENDOR_OPTIONS_LEN \
                    and r[0].payload[2] == 0:
                info["count"] = 0
                ok += 1
            else:
                self.q.put(("log", f"清零失败：{uuid_text(u)}"))
        self.q.put(("log", f"计数清零完成：{ok}/{len(uuids)} 台"))
        self.q.put(("scan_done", self.feeders))

    # ---------------- 2mm 送料校正 ----------------
    def _trim_targets(self) -> list[bytes] | None:
        sel = self.tree.selection()
        if sel:
            return [bytes.fromhex(s.replace("-", "")) for s in sel]
        if not self.feeders:
            messagebox.showinfo("提示", "请先扫描飞达")
            return None
        return list(self.feeders)

    def read_trim(self):
        targets = self._trim_targets()
        if targets:
            self._run(self._trim_read_worker, targets)

    def _trim_read_worker(self, uuids: list[bytes]):
        pid = 0x90
        last = None
        for u in uuids:
            info = self.feeders.get(u)
            if not info or info.get("state") != "已编址":
                continue
            r = self.t.transact(pp.vendor_get_feed_trim(info["addr"], pid), timeout=0.2)
            pid = (pid + 1) & 0xFF
            ok = (r and len(r[0].payload) >= 1 + pp.VENDOR_OPTIONS_LEN
                  and r[0].payload[0] == pp.STATUS_OK)
            if ok:
                b = r[0].payload
                info["trim"] = (b[2] << 8) | b[3]
                last = info["trim"]
                self.q.put(("log", f"{uuid_text(u)}：2mm 半行程 "
                                   f"{pp.span_us_to_deg(info['trim'])}°（{info['trim']} µs）"))
            else:
                info["trim"] = None
                self.q.put(("log", f"读取校正失败：{uuid_text(u)}"))
        if last is not None:
            self.q.put(("trim_value", pp.span_us_to_deg(last)))
        self.q.put(("scan_done", self.feeders))

    def write_trim(self):
        targets = self._trim_targets()
        if not targets:
            return
        try:
            value = int(self.trim_var.get())
        except ValueError:
            messagebox.showinfo("提示", "角度必须是整数（72~108）")
            return
        if not pp.SPAN_DEG_MIN <= value <= pp.SPAN_DEG_MAX:
            messagebox.showinfo("提示", f"角度范围 {pp.SPAN_DEG_MIN}~{pp.SPAN_DEG_MAX}°")
            return
        if not messagebox.askyesno("确认", f"将 {len(targets)} 台飞达的 2mm 半行程写入 {value}°？\n"
                                   "写入后立即生效并掉电保存。"):
            return
        self._run(self._trim_write_worker, targets, value)

    def reset_trim(self):
        targets = self._trim_targets()
        if not targets:
            return
        if not messagebox.askyesno("确认", f"将 {len(targets)} 台飞达的 2mm 半行程恢复默认（95°）？"):
            return
        self._run(self._trim_write_worker, targets, 0)

    def _trim_write_worker(self, uuids: list[bytes], deg: int):
        pid = 0xA0
        ok = 0
        cur = None
        span = 0 if deg == 0 else pp.deg_to_span_us(deg)
        label = "默认 90°" if deg == 0 else f"{deg}°"
        for u in uuids:
            info = self.feeders.get(u)
            if not info or info.get("state") != "已编址":
                self.q.put(("log", f"跳过未编址飞达 {uuid_text(u)}"))
                continue
            r = self.t.transact(pp.vendor_set_feed_trim(info["addr"], span, pid))
            pid = (pid + 1) & 0xFF
            if r and len(r[0].payload) >= 1 + pp.VENDOR_OPTIONS_LEN:
                code = r[0].payload[2]
                if code == 0x00:
                    cur = (r[0].payload[3] << 8) | r[0].payload[4]
                    info["trim"] = cur
                    ok += 1
                elif code == 0x01:
                    self.q.put(("log", "参数越界（72~108°）"))
                else:
                    self.q.put(("log", f"存储失败：{uuid_text(u)}（0x{code:02X}）"))
            else:
                self.q.put(("log", f"无应答：{uuid_text(u)}"))
        self.q.put(("log", f"2mm 半行程写入完成：{ok}/{len(uuids)} 台（{label}）"))
        if cur is not None:
            self.q.put(("trim_value", pp.span_us_to_deg(cur)))
        self.q.put(("scan_done", self.feeders))

    # ---------------- 写槽位 / 定位 ----------------
    def program(self):
        u = self.selected_uuid()
        if u is None:
            return
        try:
            new_addr = int(self.slot_var.get())
        except ValueError:
            messagebox.showinfo("提示", "槽位必须是数字")
            return
        if not 1 <= new_addr <= 254:
            messagebox.showinfo("提示", "槽位范围 1~254")
            return
        used = {info["addr"]: other for other, info in self.feeders.items() if other != u}
        if new_addr in used:
            if not messagebox.askyesno("槽位冲突",
                    f"槽位 {new_addr} 已被 {uuid_text(used[new_addr])} 占用，仍要写入吗？\n"
                    "两台同地址会导致总线冲突！"):
                return
        if not messagebox.askyesno("确认", f"将 {uuid_text(u)}\n写入槽位 {new_addr}？"):
            return
        self._run(self._program_worker, u, new_addr)

    def _program_worker(self, u: bytes, new_addr: int):
        r = self.t.transact(pp.program_feeder_floor(u, new_addr, 0x50))
        if r and r[0].payload and r[0].payload[0] == pp.STATUS_OK:
            self.q.put(("log", f"写入成功：{uuid_text(u)} → 槽位 {new_addr}"))
            self.q.put(("progress", "写入成功，正在重新扫描..."))
            self._scan_worker(max(20, new_addr))
        else:
            self.q.put(("log", "写入失败：无应答或状态错误"))

    def identify(self):
        u = self.selected_uuid()
        if u is not None:
            self._run(self._identify_worker, u)

    def _identify_worker(self, u: bytes):
        r = self.t.transact(pp.identify_feeder(u, 0x51))
        self.q.put(("log", f"闪灯定位：{uuid_text(u)} "
                           f"{'已应答，飞达应闪灯 3 下' if r else '无应答'}"))

    # ---------------- 批量在线升级 ----------------
    def browse_image(self):
        path = filedialog.askopenfilename(
            title="选择合并镜像",
            filetypes=[("Intel HEX", "*.hex"), ("所有文件", "*.*")])
        if path:
            self.img_var.set(path)

    def batch_upgrade(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选择要升级的飞达（可 Ctrl/Shift 多选）")
            return

        targets: list[tuple[int, bytes | None, str]] = []
        skipped = 0
        for iid in sel:
            u = bytes.fromhex(iid.replace("-", ""))
            info = self.feeders.get(u)
            if not info:
                continue
            addr = info["addr"]
            if info.get("state") == "未编址":
                # 未编址：广播 + UUID，只有 UUID 匹配的那台进 ISP
                targets.append((pp.BROADCAST, u, f"UUID {uuid_text(u)}"))
            elif 1 <= addr <= 0xFE:
                targets.append((addr, u, f"槽位 0x{addr:02X}"))
            else:
                skipped += 1
        if not targets:
            messagebox.showinfo("提示", "选中的飞达没有可用地址或 UUID")
            return

        path = self.img_var.get().strip()
        if not os.path.isfile(path):
            messagebox.showinfo("提示", "请选择有效的 feeder_image.hex")
            return
        try:
            length, crc, entry, data = load_upgrade_image(path)
        except (ValueError, SystemExit) as exc:
            messagebox.showerror("镜像无效", str(exc))
            return

        labels = "\n".join(t[2] for t in targets)
        msg = (f"将在线升级 {len(targets)} 台飞达：\n{labels}\n\n"
               f"镜像长度 {length} 字节，CRC32=0x{crc:08X}\n"
               "升级期间不要断电。继续？")
        if skipped:
            msg += f"\n\n跳过 {skipped} 台无法识别的条目"
        if not messagebox.askyesno("确认批量升级", msg):
            return
        self._run(self._batch_upgrade_worker, targets, length, crc, entry, data)

    def _batch_upgrade_worker(self, targets, length: int, crc: int,
                              entry: bytes, data: bytes):
        ok_list: list[str] = []
        fail_list: list[str] = []
        total = len(targets)
        for i, (addr, u, label) in enumerate(targets, 1):
            self.q.put(("log", f"===== ({i}/{total}) {label} ====="))
            try:
                ok = do_upgrade(
                    self.t, addr, length, crc, entry, data, uuid=u,
                    log=lambda m: self.q.put(("log", m)),
                    progress=lambda a, off, tot, lb=label: self.q.put(
                        ("progress", f"{lb}：{off}/{tot} ({off * 100 // tot}%)")))
            except Exception as exc:                   # 单台串口异常：继续下一台
                self.q.put(("log", f"{label} 升级异常：{exc}"))
                ok = False
            (ok_list if ok else fail_list).append(label)
        self.q.put(("log", f"批量升级完成：成功 {len(ok_list)} 台，失败 {len(fail_list)} 台"))
        if fail_list:
            self.q.put(("log", "失败：" + "；".join(fail_list)))
            self.q.put(("progress", "批量升级结束（有失败）"))
        else:
            self.q.put(("progress", "批量升级全部成功"))


class UpdateDialog(tk.Toplevel):
    """检查更新结果与操作入口（固件下载/升级 + 助手自更新）。"""

    def __init__(self, app: "App"):
        super().__init__(app)
        self.app = app
        self.title("检查更新")
        self.resizable(False, False)
        self.transient(app)

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)

        ttk.Label(body, text=f"当前助手版本：v{APP_VERSION}",
                  font=("", 10, "bold")).grid(row=0, column=0, sticky="w", pady=2)
        self.fw_lbl = ttk.Label(body, text="最新固件：检查中...")
        self.fw_lbl.grid(row=1, column=0, sticky="w", pady=2)
        self.app_lbl = ttk.Label(body, text="最新助手：检查中...")
        self.app_lbl.grid(row=2, column=0, sticky="w", pady=2)

        self.state = ttk.Label(body, text="", foreground="gray", wraplength=420,
                               justify="left")
        self.state.grid(row=3, column=0, sticky="w", pady=(6, 8))

        btns = ttk.Frame(body)
        btns.grid(row=4, column=0, sticky="w")
        self.fw_btn = ttk.Button(btns, text="下载固件", state="disabled",
                                 command=lambda: app.download_remote_firmware(False))
        self.fw_btn.grid(row=0, column=0, padx=(0, 6), pady=4)
        self.upgrade_btn = ttk.Button(btns, text="下载并升级选中飞达", state="disabled",
                                      command=lambda: app.download_remote_firmware(True))
        self.upgrade_btn.grid(row=0, column=1, padx=6, pady=4)
        self.app_btn = ttk.Button(btns, text="更新助手并重启", state="disabled",
                                  command=app.update_app)
        self.app_btn.grid(row=0, column=2, padx=6, pady=4)

        btns2 = ttk.Frame(body)
        btns2.grid(row=5, column=0, sticky="w")
        ttk.Button(btns2, text="打开 Release 页面",
                   command=lambda: os.startfile(updater.RELEASES_PAGE)).pack(
            side="left", pady=4)
        ttk.Button(btns2, text="关闭", command=self.destroy).pack(side="left", padx=8)

        net = ttk.LabelFrame(body, text="GitHub 访问方式（连不上时切换后点“应用并重试”）")
        net.grid(row=6, column=0, sticky="ew", pady=(8, 4))

        row1 = ttk.Frame(net)
        row1.pack(fill="x", padx=6, pady=(6, 2))
        self.mode_var = tk.StringVar()
        self.mode_cb = ttk.Combobox(row1, textvariable=self.mode_var, state="readonly",
                                    width=9, values=list(PROXY_LABELS.values()))
        self.mode_cb.pack(side="left", padx=(0, 4))
        self.src_var = tk.StringVar()
        self.src_cb = ttk.Combobox(row1, textvariable=self.src_var, state="readonly",
                                   width=22, values=list(MIRROR_LABELS.values()))
        self.src_cb.pack(side="left", padx=4)
        self.addr_var = tk.StringVar()
        self.addr_ent = ttk.Entry(row1, textvariable=self.addr_var, width=24)
        self.addr_ent.pack(side="left", padx=4)

        row2 = ttk.Frame(net)
        row2.pack(fill="x", padx=6, pady=2)
        ttk.Button(row2, text="应用并重试", command=self.apply_proxy).pack(side="left")
        ttk.Button(row2, text="延迟检测", command=app.speed_test).pack(side="left", padx=6)
        self.speed_lbl = ttk.Label(net, text="延迟检测：比较直连与各镜像的连通速度",
                                   foreground="gray", wraplength=440, justify="left")
        self.speed_lbl.pack(fill="x", padx=6, pady=(0, 6))

        self.mode_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_mode())
        self.src_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_mode())

        cfg = updater.get_config()
        self.mode_var.set(PROXY_LABELS.get(cfg["mode"], PROXY_LABELS["direct"]))
        self.src_var.set(MIRROR_LABELS.get(cfg["source"], MIRROR_LABELS["cdn.jsdelivr.net"]))
        self.addr_var.set(cfg["custom"])
        self._on_mode()

        ttk.Label(body, text=f"数据源：github.com/{updater.REPO}（公开仓 Release）",
                  foreground="gray").grid(row=7, column=0, sticky="w", pady=(6, 0))

    def _on_mode(self):
        """直连时禁用镜像选项；只有自定义镜像源需要填地址。"""
        mode = LABEL_TO_MODE.get(self.mode_var.get(), "direct")
        source = LABEL_TO_SOURCE.get(self.src_var.get(), "cdn.jsdelivr.net")
        is_mirror = mode == "mirror"
        self.src_cb.configure(state="readonly" if is_mirror else "disabled")
        if is_mirror and source == "custom":
            self.addr_ent.configure(state="normal")
            if not self.addr_var.get().strip():
                self.addr_var.set(updater.DEFAULT_CUSTOM_MIRROR)
        else:
            self.addr_ent.configure(state="disabled")

    def apply_proxy(self):
        mode = LABEL_TO_MODE.get(self.mode_var.get(), "direct")
        source = LABEL_TO_SOURCE.get(self.src_var.get(), "cdn.jsdelivr.net")
        addr = self.addr_var.get().strip()
        if mode == "mirror" and source == "custom" and not addr:
            messagebox.showinfo("提示", "请先填写镜像前缀，如 https://gh-proxy.com/", parent=self)
            return
        updater.configure(mode, source, addr)
        updater.save_config()
        desc = PROXY_LABELS[mode]
        if mode == "mirror":
            desc += f"（{addr if source == 'custom' else source}）"
        self.app.log_msg(f"GitHub 访问方式：{desc}")
        self.app.check_updates()

    def set_speed(self, text: str):
        if self.winfo_exists():
            self.speed_lbl.configure(text=text)

    def set_state(self, text: str):
        if self.winfo_exists():
            self.state.configure(text=text)

    def set_info(self, info: dict):
        fw_mark = "，有新版本" if info.get("fw_newer") else ""
        self.fw_lbl.configure(text=f"最新固件：{info['fw']}{fw_mark}"
                                   f"（{info['release'].get('tag_name', '')}）")
        app_ver = info["app"]
        if app_ver:
            mark = "，有新版本可用" if info["app_newer"] else "，已是最新"
            self.app_lbl.configure(text=f"最新助手：v{app_ver}{mark}")
        else:
            self.app_lbl.configure(text="最新助手：该 Release 未提供助手程序")
        self.fw_btn.configure(state="normal")
        self.upgrade_btn.configure(state="normal")
        self.app_btn.configure(state="normal" if info["app_newer"] else "disabled")
        self.set_state(f"检查完成（来源：{info.get('source', 'GitHub API')}）")


def main():
    App().mainloop()


if __name__ == "__main__":
    main()
