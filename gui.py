import json
import os
import queue
import subprocess
import sys
import threading

import tkinter as tk
from tkinter import messagebox, ttk

# 系统托盘依赖(可选):没装时,点关闭按钮会直接退出程序
try:
    import pystray
    from PIL import Image, ImageDraw
except Exception:
    pystray = None

IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

# 打包成 exe 后,程序目录就是 exe 所在目录;直接运行脚本时就是脚本所在目录
APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
MAIN_SCRIPT = os.path.join(APP_DIR, "main.py")
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
CACHE_DIR = os.path.join(APP_DIR, "cache")
CERT_DIR = os.path.join(os.path.expanduser("~"), ".mitmproxy")

DEFAULT_SETTINGS = {"port": "8888", "upstream": "", "disable_http2": False}
MAX_LOG_LINES = 2000


def find_mitmdump():
    """mitmdump.exe 随程序一起分发,放在程序同一目录下"""
    path = os.path.join(APP_DIR, "mitmdump.exe")
    return path if os.path.exists(path) else None


def build_command(exe, port, upstream, disable_http2):
    cmd = [exe, "-s", MAIN_SCRIPT, "-p", str(port),
           # 屏蔽逐条请求的日志,只保留缓存日志(main.py 打印)和警告/错误
           "--set", "flow_detail=0", "--set", "termlog_verbosity=warn"]
    if upstream:
        cmd += ["--mode", f"upstream:{upstream}"]
    if disable_http2:
        cmd += ["--set", "http2=false"]
    return cmd


def _run_quiet(args):
    return subprocess.run(args, capture_output=True, text=True, errors="replace",
                          creationflags=CREATE_NO_WINDOW)


def kill_tree(pid):
    """结束进程及其子进程。mitmdump.exe 是 PyInstaller 单文件程序,会再拉起一个子进程,
    只结束父进程会留下仍占着端口的孤儿进程,所以必须连子进程一起结束。"""
    if IS_WINDOWS:
        _run_quiet(["taskkill", "/PID", str(pid), "/T", "/F"])
    else:
        import signal
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def listening_pids(port):
    """返回正在监听该端口的进程 PID 列表(仅 Windows)"""
    if not IS_WINDOWS:
        return []
    out = _run_quiet(["netstat", "-ano", "-p", "TCP"]).stdout
    pids = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(f":{port}"):
            pids.append(parts[4])
    return sorted(set(pids))


def process_name(pid):
    out = _run_quiet(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"]).stdout.strip()
    return out.split(",")[0].strip('"').lower() if out else ""


def free_port(port):
    """端口被残留的 mitmdump 占用时先结束它;被其他程序占用则报错,不会误杀别的软件"""
    for pid in listening_pids(port):
        name = process_name(pid)
        if name.startswith("mitm"):
            kill_tree(pid)
        else:
            raise RuntimeError(f"端口 {port} 已被其他程序占用({name or '未知进程'},PID {pid}),请换一个端口。")


class NoiseFilter:
    """过滤 Windows 上 asyncio 的无害噪音:对方(浏览器或服务器)突然断开连接时,
    asyncio 清理连接会抛出 ConnectionResetError [WinError 10054],mitmdump 把它打印成一段
    "Unhandled error in task" 回溯。这段回溯只出现在 asyncio 内部,不影响功能,只会刷屏。

    mitmdump 的输出是逐行到达的,所以遇到回溯的开头就先缓存起来,读完整段再判断:
    只有同时包含 ConnectionResetError 和 proactor_events 的才丢弃,其他回溯原样显示。"""

    HEADER = "Unhandled error in task"
    MAX_BUFFER = 40  # 防止异常情况下一直缓存不放

    def __init__(self):
        self.buf = None

    def feed(self, line):
        """传入一行输出,返回此刻应该显示的行(可能为空)"""
        if self.buf is None:
            if self.HEADER in line:
                self.buf = [line]
                return []
            return [line]

        self.buf.append(line)
        # 回溯的结束行是顶格的 "异常类型: 说明";"Traceback ..." 开头和缩进的行都属于回溯正文
        ended = bool(line) and not line[0].isspace() and not line.startswith("Traceback")
        if not ended and len(self.buf) < self.MAX_BUFFER:
            return []

        block, self.buf = self.buf, None
        text = "\n".join(block)
        if "ConnectionResetError" in text and "proactor_events" in text:
            return []
        return block

    def flush(self):
        """进程结束时,把还没判断完的缓存行原样放出来"""
        block, self.buf = self.buf or [], None
        return block


class ProxyRunner:
    """负责启动/停止 mitmdump 子进程,并把它的输出逐行回调出来(回调在后台线程里执行)"""

    def __init__(self, on_line, on_exit):
        self.on_line = on_line
        self.on_exit = on_exit
        self.proc = None

    @property
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, port, upstream="", disable_http2=False):
        if self.running:
            return
        exe = find_mitmdump()
        if not exe:
            raise RuntimeError("找不到 mitmdump.exe。请把它放在本程序同一目录下。")
        if not os.path.exists(MAIN_SCRIPT):
            raise RuntimeError(f"找不到 main.py:{MAIN_SCRIPT}")
        free_port(port)

        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        kwargs = {"creationflags": CREATE_NO_WINDOW} if IS_WINDOWS else {"start_new_session": True}
        self.proc = subprocess.Popen(
            build_command(exe, port, upstream, disable_http2),
            cwd=APP_DIR, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kwargs)
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()

    def _pump(self, proc):
        noise = NoiseFilter()
        for raw in proc.stdout:
            for line in noise.feed(raw.decode("utf-8", errors="replace").rstrip()):
                self.on_line(line)
        for line in noise.flush():
            self.on_line(line)
        self.on_exit(proc.wait())

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            kill_tree(self.proc.pid)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def load_settings():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            return {**DEFAULT_SETTINGS, **json.load(f)}
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(settings):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def open_folder(path):
    os.makedirs(path, exist_ok=True)
    if IS_WINDOWS:
        os.startfile(path)
    else:
        subprocess.Popen(["xdg-open", path])


def make_icon(running):
    """生成托盘图标:运行中为绿色,已停止为灰色"""
    color = (46, 160, 67, 255) if running else (140, 140, 140, 255)
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=color)
    draw.ellipse((20, 20, 44, 44), outline=(255, 255, 255, 255), width=6)
    return img


_mutex_handle = None


def already_running():
    """用 Windows 命名互斥量保证只开一个实例(最小化到托盘后,很容易忘记已经开着)"""
    global _mutex_handle
    if not IS_WINDOWS:
        return False
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _mutex_handle = kernel32.CreateMutexW(None, False, "Local\\gbf-local-cache-gui")
    return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


class App:
    def __init__(self, root):
        self.root = root
        root.title("GBF 本地缓存代理")
        root.geometry("640x480")
        root.minsize(520, 360)

        self.lines = queue.Queue()
        self.runner = ProxyRunner(on_line=self.lines.put, on_exit=lambda code: self.lines.put(("EXIT", code)))
        settings = load_settings()
        self.port = tk.StringVar(value=settings["port"])
        self.upstream = tk.StringVar(value=settings["upstream"])
        self.disable_http2 = tk.BooleanVar(value=settings["disable_http2"])

        self.tray = None
        self.tray_hint_shown = False
        self._build_ui()
        self._setup_tray()
        self._set_running(False)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._poll)

    def _build_ui(self):
        frm = ttk.Frame(self.root, padding=10)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)
        frm.rowconfigure(5, weight=1)

        ttk.Label(frm, text="端口").grid(row=0, column=0, sticky="w", pady=2)
        self.port_entry = ttk.Entry(frm, textvariable=self.port, width=10)
        self.port_entry.grid(row=0, column=1, sticky="w", pady=2)

        ttk.Label(frm, text="上游代理").grid(row=1, column=0, sticky="w", pady=2)
        self.upstream_entry = ttk.Entry(frm, textvariable=self.upstream)
        self.upstream_entry.grid(row=1, column=1, sticky="ew", pady=2)
        ttk.Label(frm, text="可选,例如 http://127.0.0.1:7890(Clash 系统代理模式时填写)",
                  foreground="gray").grid(row=2, column=1, sticky="w")

        self.http2_check = ttk.Checkbutton(frm, text="禁用 HTTP/2(经常出现 502 时勾选)", variable=self.disable_http2)
        self.http2_check.grid(row=3, column=0, columnspan=2, sticky="w", pady=2)

        bar = ttk.Frame(frm)
        bar.grid(row=4, column=0, columnspan=2, sticky="ew", pady=6)
        self.start_btn = ttk.Button(bar, text="启动", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="停止", command=self.stop)
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(bar, text="打开缓存目录", command=lambda: open_folder(CACHE_DIR)).pack(side="left")
        ttk.Button(bar, text="打开证书目录", command=lambda: open_folder(CERT_DIR)).pack(side="left", padx=6)
        self.status = ttk.Label(bar, text="")
        self.status.pack(side="right")

        box = ttk.Frame(frm)
        box.grid(row=5, column=0, columnspan=2, sticky="nsew")
        self.log = tk.Text(box, height=10, wrap="none", state="disabled")
        scroll = ttk.Scrollbar(box, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

    def _set_running(self, running):
        self.start_btn.state(["disabled"] if running else ["!disabled"])
        self.stop_btn.state(["!disabled"] if running else ["disabled"])
        for w in (self.port_entry, self.upstream_entry, self.http2_check):
            w.state(["disabled"] if running else ["!disabled"])
        self.status.configure(text="运行中" if running else "已停止",
                              foreground="#1a7f37" if running else "gray")
        if self.tray is not None:
            self.tray.icon = make_icon(running)
            self.tray.title = f"GBF 本地缓存代理 - {'运行中' if running else '已停止'}"

    def _append(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > MAX_LOG_LINES:
            self.log.delete("1.0", f"{MAX_LOG_LINES // 4}.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def start(self):
        port = self.port.get().strip()
        if not port.isdigit() or not (1 <= int(port) <= 65535):
            messagebox.showerror("端口无效", "请输入 1–65535 之间的端口号。")
            return
        try:
            self.runner.start(port, self.upstream.get().strip(), self.disable_http2.get())
        except Exception as e:
            messagebox.showerror("启动失败", str(e))
            return
        save_settings({"port": port, "upstream": self.upstream.get().strip(),
                       "disable_http2": self.disable_http2.get()})
        self._append(f"代理已启动,端口 {port}")
        self._set_running(True)

    def stop(self):
        self.runner.stop()
        self._set_running(False)
        self._append("代理已停止")

    def _poll(self):
        try:
            while True:
                item = self.lines.get_nowait()
                if isinstance(item, tuple) and item[0] == "TRAY":
                    # 托盘菜单的回调运行在托盘线程里,统一转到主线程处理
                    if item[1] == "show":
                        self.show_window()
                    elif item[1] == "quit":
                        self.quit_app()
                        return
                elif isinstance(item, tuple) and item[0] == "EXIT":
                    if self.runner.running is False and self.status.cget("text") == "运行中":
                        self._append(f"代理意外退出(退出码 {item[1]}),请查看上方日志。")
                        self._set_running(False)
                else:
                    self._append(item)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _setup_tray(self):
        if pystray is None:
            return
        menu = pystray.Menu(
            pystray.MenuItem("显示窗口", lambda icon, item: self.lines.put(("TRAY", "show")), default=True),
            pystray.MenuItem("退出程序", lambda icon, item: self.lines.put(("TRAY", "quit"))),
        )
        self.tray = pystray.Icon("gbf-local-cache", make_icon(False), "GBF 本地缓存代理", menu)
        self.tray.run_detached()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def on_close(self):
        """点右上角 X:有托盘就缩到托盘继续运行,没有托盘依赖则直接退出"""
        if self.tray is None:
            self.quit_app()
            return
        self.root.withdraw()
        if not self.tray_hint_shown:
            self.tray_hint_shown = True
            try:
                self.tray.notify("程序仍在后台运行,右键托盘图标可退出。", "GBF 本地缓存代理")
            except Exception:
                pass

    def quit_app(self):
        self.runner.stop()
        if self.tray is not None:
            self.tray.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    if already_running():
        root.withdraw()
        messagebox.showinfo("GBF 本地缓存代理", "程序已经在运行,请到右下角托盘区找到图标。")
        return
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
