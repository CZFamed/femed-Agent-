"""一键启动素材库控制台（面向非技术同事）。

双击仓库根目录的「一键启动_素材库控制台.bat」即会调用本模块：自动定位素材目录、
挑选空闲端口、打开浏览器，并用中文提示当前状态与容量预警。
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pulse import __version__ as PULSE_VERSION
from pulse.console.media_console import MediaConsoleApp, create_server
from pulse.services.media.config import BRAND_NAME

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
LAUNCHER_BAT_NAME = "一键启动_素材库控制台.bat"
SHORTCUT_NAME = "Pulse素材库"
RAG_RELATIVE = Path("RAG知识库") / "图片描述"
MEDIA_RELATIVE = Path("..") / "菲美得产品图片"
LEDGER_RELATIVE = Path(".pulse") / "media_ledger.sqlite3"
RULE = "=" * 62


def project_root() -> Path:
    """仓库根目录（``pulse/console/launcher.py`` 上溯三级）。"""
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class ConsolePaths:
    """启动所需的三个路径。"""

    rag_root: Path
    media_root: Path
    ledger_path: Path
    root: Path | None = None
    missing: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return not self.missing


def resolve_paths(
    root: str | Path | None = None,
    *,
    rag_root: str | Path | None = None,
    media_root: str | Path | None = None,
    ledger_path: str | Path | None = None,
) -> ConsolePaths:
    """解析素材目录；返回缺失项用于中文提示。"""
    base = Path(root) if root else project_root()
    rag = Path(rag_root) if rag_root else base / RAG_RELATIVE
    media = Path(media_root) if media_root else base / MEDIA_RELATIVE
    ledger = Path(ledger_path) if ledger_path else base / LEDGER_RELATIVE
    missing = tuple(
        label
        for label, path in (("RAG 图片描述库（RAG知识库/图片描述）", rag), ("实拍素材目录（../菲美得产品图片）", media))
        if not path.is_dir()
    )
    return ConsolePaths(
        rag_root=rag, media_root=media, ledger_path=ledger, root=base, missing=missing
    )


def pick_port(preferred: int = DEFAULT_PORT, host: str = DEFAULT_HOST) -> int:
    """优先用 preferred；**确实被人占着**时由系统分配一个空闲端口。

    ⚠ 不能只靠 bind 试探：Windows 上先启动的服务带 ``SO_REUSEADDR``，
    第二个进程照样能 bind 成功——2026-09-15 就是这么出现"两个控制台同时监听
    8765"的，页面命中哪个全看运气，于是"代码改了但页面还是旧的"。
    所以先 connect 一次：连得上就说明真有人占着，直接换端口。
    """
    if not _has_listener(host, preferred):
        with socket.socket() as probe:
            try:
                probe.bind((host, preferred))
                return int(probe.getsockname()[1])
            except OSError:
                pass
    with socket.socket() as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


BROWSER_EXES = frozenset({"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "opera.exe"})

# 完整性级别（TokenIntegrityLevel 里 SID 的最后一段）：低 / 中 / 高
INTEGRITY_LOW = 0x1000
INTEGRITY_MEDIUM = 0x2000
INTEGRITY_HIGH = 0x3000


def _token_apis():
    """加载并声明 token 相关 Win32 API。

    必须声明 argtypes/restype：x64 上句柄是 64 位，ctypes 缺省按 32 位 int
    转换，句柄值一大就会被截断（GetCurrentProcess 返回的伪句柄 -1 直接报
    OverflowError）。
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(ctypes.c_uint32)
    return kernel32, advapi32, ctypes, wintypes


def _token_integrity(kernel32, advapi32, ctypes, wintypes, handle) -> int | None:
    """读进程 token 的完整性级别；读不到（权限不够）返回 None。"""
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):
        return None
    try:
        buffer = (ctypes.c_ubyte * 256)()
        returned = wintypes.DWORD()
        if not advapi32.GetTokenInformation(
            token, 25, buffer, 256, ctypes.byref(returned)
        ):
            return None
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        if not sid:
            return None
        count = int(advapi32.GetSidSubAuthorityCount(sid)[0])
        if count <= 0:
            return None
        return int(advapi32.GetSidSubAuthority(sid, count - 1)[0])
    finally:
        kernel32.CloseHandle(token)


def _integrity_level() -> int | None:
    """当前进程的完整性级别（非 Windows / 读不到返回 None）。"""
    if sys.platform != "win32":
        return None
    try:
        kernel32, advapi32, ctypes, wintypes = _token_apis()
        return _token_integrity(
            kernel32, advapi32, ctypes, wintypes, kernel32.GetCurrentProcess()
        )
    except Exception:  # pragma: no cover - 老系统 / 受限环境
        return None


def _browser_pids() -> list[tuple[int, str]]:
    """用 ``tasklist`` 找出所有浏览器进程：``[(进程号, 映像名)]``。

    不用 ``psapi.EnumProcesses``：进程如果被塞进受限的 job（控制台在有些环境里
    就是这样跑的），它只能看到系统里一小部分进程，会漏掉真正在跑的浏览器主进程。
    """
    try:
        completed = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - 环境异常
        return []
    pids: list[tuple[int, str]] = []
    for row in csv.reader((completed.stdout or "").splitlines()):
        if len(row) < 2:
            continue
        name = row[0].strip().lower()
        if name not in BROWSER_EXES:
            continue
        try:
            pids.append((int(row[1].strip()), name))
        except ValueError:
            continue
    return pids


def _browser_processes() -> list[tuple[str, int]]:
    """正在运行的浏览器：``[(exe 路径, 完整性级别)]``，按 exe 路径去重。

    同一个浏览器有几十个子进程（主进程高权限、渲染进程低权限，有的 token 还
    读不到），取其中**能读到的最高的级别**——它决定了已有实例实际能按哪个权限
    去接管新请求。

    非 Windows / 枚举失败返回空列表。
    """
    if sys.platform != "win32":
        return []
    pids = _browser_pids()
    if not pids:
        return []
    try:
        kernel32, advapi32, ctypes, wintypes = _token_apis()
    except Exception:  # pragma: no cover - 不应该发生
        return []
    levels: dict[str, list[int]] = {}
    for pid, name in pids:
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            levels.setdefault(name, [])
            continue
        try:
            buffer = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buffer))
            if not kernel32.QueryFullProcessImageNameW(
                handle, 0, buffer, ctypes.byref(size)
            ):
                levels.setdefault(name, [])
                continue
            exe = buffer.value
            if Path(exe).name.lower() not in BROWSER_EXES:
                continue
            level = _token_integrity(kernel32, advapi32, ctypes, wintypes, handle)
            bucket = levels.setdefault(exe, [])
            if level is not None:
                bucket.append(level)
        finally:
            kernel32.CloseHandle(handle)
    result: list[tuple[str, int]] = []
    for exe, values in sorted(levels.items()):
        result.append((exe, max(values) if values else -1))
    return result


CONSOLE_WINDOW_MARK = "Pulse 素材库控制台"
#: 多标签页窗口的标题特征
BROWSER_WINDOW_MARKS = ("和另外", " - 用户配置")
#: 单标签页 / 单窗口时，标题以浏览器名结尾
BROWSER_TITLE_MARKS = (
    " - Microsoft Edge",
    " - Google Chrome",
    " - Brave",
    " - Mozilla Firefox",
    " - Opera",
    " - Chromium",
)


def _visible_window_titles() -> list[tuple[int, str]]:
    """列出所有可见顶层窗口：``[(句柄, 标题)]``。"""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        windows: list[tuple[int, str]] = []

        def visit(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            buffer = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buffer, 512)
            if buffer.value:
                windows.append((int(hwnd), buffer.value))
            return True

        user32.EnumWindows(callback_type(visit), 0)
        return windows
    except Exception:  # pragma: no cover - 老系统 / 受限环境
        return []


def _focus_window(handle: int) -> bool:
    """把窗口恢复并切到前台；成功返回 True。

    Windows 会拒绝"非前台进程"抢前台：``SetForegroundWindow`` 此时返回 0。
    以前这里不看返回值、永远 `return True`，窗口实际没动，用户却看到"已切到前台"。
    现在用 ``GetForegroundWindow`` 复核，失败再退回 ``BringWindowToTop``。
    """
    if not handle:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.ShowWindow(handle, 9)  # SW_RESTORE：从最小化恢复
        if user32.SetForegroundWindow(handle):
            return True
        user32.BringWindowToTop(handle)
        return int(user32.GetForegroundWindow() or 0) == int(handle)
    except Exception:  # pragma: no cover - 老系统 / 受限环境
        return False


def _console_window_handle() -> int | None:
    """找已经在浏览器里打开的控制台页面（按窗口标题识别）。"""
    for handle, title in _visible_window_titles():
        if CONSOLE_WINDOW_MARK in title:
            return handle
    return None


def _browser_window_handle() -> int | None:
    """主浏览器窗口：标题形如「… 和另外 12 个页面 - 用户配置 1 - Microsoft Edge」。

    不能只认 Edge/Firefox：Chrome、Brave、Opera 的窗口标题同样带
    "和另外 N 个页面" / " - 用户配置"，以前把它们的窗口直接过滤掉，
    结果"切到浏览器前台"对 Chrome/Brave 永远失败。
    """
    for handle, title in _visible_window_titles():
        if any(mark in title for mark in BROWSER_WINDOW_MARKS):
            return handle
        if any(mark in title for mark in BROWSER_TITLE_MARKS):
            return handle
    return None


def _focus_console_window() -> bool:
    """把已经打开的控制台标签页切到前台；成功返回 True。"""
    return _focus_window(_console_window_handle())


def _focus_browser_window() -> bool:
    """把浏览器主窗口切到前台（不保证停在哪一个标签页）；成功返回 True。"""
    return _focus_window(_browser_window_handle())

def _ancestor_levels(limit: int = 4) -> list[str]:
    """向上列出父进程链（进程号、影像名、完整性级别），排查权限问题用。"""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        kernel32, advapi32, _, _ = _token_apis()
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]

        class BasicInformation(ctypes.Structure):
            _fields_ = [
                ("Reserved1", ctypes.c_void_p),
                ("PebBaseAddress", ctypes.c_void_p),
                ("Reserved2", ctypes.c_void_p * 2),
                ("UniqueProcessId", ctypes.c_void_p),
                ("InheritedFromUniqueProcessId", ctypes.c_void_p),
            ]

        rows: list[str] = []
        pid = int(ctypes.windll.kernel32.GetCurrentProcessId())
        for _ in range(limit):
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                rows.append(f"{pid}:open-failed")
                break
            parent = 0
            try:
                info = BasicInformation()
                status = ntdll.NtQueryInformationProcess(
                    handle, 0, ctypes.byref(info), ctypes.sizeof(info), None
                )
                level = _token_integrity(kernel32, advapi32, ctypes, wintypes, handle)
                buffer = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(len(buffer))
                ok = kernel32.QueryFullProcessImageNameW(
                    handle, 0, buffer, ctypes.byref(size)
                )
                name = Path(buffer.value).name if ok else "?"
                rows.append(f"{pid}:{name}:{hex(level) if level else '?'}")
                if status != 0:
                    break
                parent = int(info.InheritedFromUniqueProcessId or 0)
            finally:
                kernel32.CloseHandle(handle)
            if parent <= 0 or parent == pid:
                break
            pid = parent
        return rows
    except Exception:  # pragma: no cover - 老系统 / 受限环境
        return []


def _log_line(message: str) -> None:
    """把启动器的关键判断追加到本地日志，方便排查「双击没反应/弹权限提示」。

    优先写仓库里的 ``.pulse/launcher.log``（和台账同目录，便于随产品一起查看），
    写不了再退到用户的 LOCALAPPDATA。两处都失败就静默跳过——日志永远不该影响启动。
    """
    row = "%s %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message)
    candidates = [project_root() / ".pulse" / "launcher.log"]
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP")
    if base:
        candidates.append(Path(base) / "PulseConsole" / "launcher.log")
    for path in candidates:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(row)
            return
        except OSError:  # pragma: no cover - 日志目录不可写
            continue


def _shell_open_elevated(exe: str, url: str) -> bool:
    """用管理员权限的 ShellExecute 打开页面，返回是否已发起。

    只在「已有浏览器实例的权限比启动器高、或读不到它权限」时使用：提权到同一
    级别后再把页面交给它，避免 Edge 弹出「现有实例正在以提升的权限运行」。
    """
    if sys.platform != "win32":  # pragma: no cover - 非 Windows
        return False
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = wintypes.HINSTANCE
    result = shell32.ShellExecuteW(None, "runas", exe, url, None, 1)
    return int(result) > 32


def _open_browser(
    url: str,
    *,
    spawn=subprocess.Popen,
    shell_open=None,
    elevated_open=None,
    integrity=_integrity_level,
    running=_browser_processes,
) -> bool:
    """打开浏览器，返回是否已发起打开动作。

    优先挑**和当前进程同一完整性级别**、已经在运行的浏览器，直接用它的 exe
    打开地址：同权限的进程会并进已有的浏览器实例，不会出现权限冲突提示；
    没有把握时才交给系统默认打开方式（ShellExecute 会另起一个浏览器进程）。

    2026-11-14 踩过：桌面整体在管理员权限下运行，Edge 也是管理员实例；启动器
    用 ``webbrowser.open`` 打开地址时，系统另起了一个普通权限的 Edge 去接管，
    Edge 于是弹「现有实例正在以提升的权限运行，是否用普通权限重启现有实例？」。
    """
    my_level = integrity()
    try:
        browsers = running()
    except Exception:  # pragma: no cover - 枚举失败不影响打开页面
        browsers = []
    _log_line(
        "open url=%s pid=%s level=%s browsers=%s"
        % (
            url,
            os.getpid(),
            hex(my_level) if my_level is not None else None,
            [(Path(exe).name, level) for exe, level in browsers],
        )
    )
    if my_level is not None:
        for exe, level in browsers:
            if level <= 0 or level != my_level:
                continue
            try:
                spawn([exe, url])
                print(f"  已在运行中的浏览器里打开页面：{Path(exe).name}")
                _log_line(f"spawn same-level ok: {exe}")
                return True
            except OSError:
                _log_line(f"spawn failed: {exe}")
                continue
    if my_level is not None:
        for exe, level in browsers:
            if 0 < level <= my_level:
                continue
            opener = elevated_open or _shell_open_elevated
            try:
                opened = bool(opener(exe, url))
            except Exception:  # pragma: no cover - 提权被拒绝
                opened = False
            if opened:
                print(f"  已用与浏览器一致的权限打开页面：{Path(exe).name}")
                _log_line(f"elevated ok: {exe} (target level {level})")
                return True
            _log_line(f"elevated failed: {exe} (target level {level})")
            break
    if browsers:
        print(
            "  检测到浏览器正在运行，但权限和启动器不一致；如果弹出权限提示，"
            "请先完全退出浏览器（关掉所有窗口）再双击启动器。"
        )
        _log_line("fallback shell open after mismatch")
    try:
        if shell_open is not None:
            shell_open(url)
        else:
            import webbrowser

            webbrowser.open(url)
        _log_line("fallback shell open ok")
        return True
    except Exception:  # pragma: no cover - 浏览器不可用不影响服务
        print("浏览器未自动打开，请手动复制上面的地址到浏览器。")
        _log_line("fallback shell open failed")
        return False


def _show_console(url: str, *, console_running: bool) -> None:
    """打开控制台页面：能复用已开的窗口就复用，权限不一致时不启动浏览器。

    启动器现在以高权限运行（见 bat 里的完整性标签修复），所以「在已开着的浏览器里
    新开一个标签页」是安全的：同权限的 Edge/Chrome 会直接并入已有窗口，不会弹
    「现有实例正在以提升的权限运行」。只有权限确实对不上时才退回只打印地址。
    """
    if console_running:
        if _focus_console_window():
            print("  控制台页面已经在浏览器里打开，已帮你切到前台。")
            _log_line("focused existing console window")
            return
        my_level = _integrity_level()
        browsers = _browser_processes()
        same_level = [
            exe
            for exe, level in browsers
            if my_level is not None and level > 0 and level == my_level
        ]
        if same_level or not browsers:
            _open_browser(url)
            _log_line("opened console url in running browser")
            return
        if _focus_browser_window():
            print("  已把浏览器切到前台，请手动打开控制台页面：")
            print(f"    {url}")
            _log_line("focused browser window; opening skipped due to privilege mismatch")
            return
        print("  控制台已经在运行，这次没有启动浏览器。请手动打开：")
        print(f"    {url}")
        _log_line("console running; browser not launched")
        return

    my_level = _integrity_level()
    if my_level == INTEGRITY_LOW:
        print("  控制台已启动。启动器当前是低权限运行（工作区文件带的低完整性标签），")
        print("  为了避免弹权限提示，这次不自动打开浏览器。请手动打开：")
        print(f"    {url}")
        _log_line("launcher is low integrity; browser not launched")
        return
    browsers = _browser_processes()
    same_level = [
        exe
        for exe, level in browsers
        if my_level is not None and level > 0 and level == my_level
    ]
    if same_level or not browsers:
        _open_browser(url)
        return
    print("  控制台已启动。检测到浏览器已在运行但权限和启动器不一致，")
    print("  这次没有自动打开浏览器（否则会弹权限提示）。请手动打开：")
    print(f"    {url}")
    _log_line("console started; browser privilege differs; not launching")
def _has_listener(host: str, port: int, *, timeout: float = 0.4) -> bool:
    """该端口上是否已经有人在监听（connect 成功即视为占用）。"""
    if port <= 0:
        return False
    with socket.socket() as probe:
        probe.settimeout(timeout)
        try:
            probe.connect((host, port))
        except OSError:
            return False
    return True


def probe_running_console(
    host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *, timeout: float = 1.5
) -> str | None:
    """看这个端口上是不是已经跑着我们自己的控制台；是就返回它的版本号。

    返回 ``None`` 表示端口上没有人，或者占着它的是别的程序（不能乱认）。
    老版本控制台的 ``/api/state`` 里没有 ``version`` 字段，会返回空字符串——
    这正好用来提示"旧窗口还开着"。
    """
    if port <= 0:
        return None
    try:
        with urllib.request.urlopen(
            f"{build_url(host, port)}api/state", timeout=timeout
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (
        urllib.error.URLError,
        OSError,
        ValueError,
        TimeoutError,
        http.client.HTTPException,
    ):
        return None
    if not isinstance(payload, dict) or "capacity" not in payload or "brand" not in payload:
        return None
    return str(payload.get("version") or "")


def plan_start(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    current_version: str = PULSE_VERSION,
    probe=probe_running_console,
) -> tuple[bool, int, str]:
    """决定"复用已有控制台"还是"另起一个"。

    返回 ``(reuse, port, message)``：

    - 端口空着 → ``(False, port, "")``，照常启动；
    - 端口上已经是**同一版**控制台 → ``(True, port, 提示)``：只打开浏览器，
      不再起第二个进程（双击两次不会留下两个旧进程）；
    - 端口上是**旧版**控制台 → ``(False, 0, 提示)``：在新端口启动最新版，
      并明确告诉用户把旧窗口关掉。
    """
    running = probe(host, port)
    if running is None:
        return False, port, ""
    if running == current_version:
        return (
            True,
            port,
            f"素材库控制台已经在运行（端口 {port}，版本 {running}）：已直接打开页面，"
            "不用再开第二个窗口。",
        )
    shown = running or "未知（老版本没有版本号）"
    return (
        False,
        0,
        f"检测到旧版本控制台还开着（版本 {shown}，现在这版是 {current_version}）："
        "本次会在**新端口**启动最新版。请把旧的黑窗口关掉，避免两个窗口同时开着。",
    )


def _host_for_url(host: str) -> str:
    """URL 里的主机写法：IPv6 字面量必须加方括号。

    ``--host ::1`` 直接拼会得到 ``http://::1:8765/``——这不是合法 URL，
    浏览器与 urllib 都会拒绝。
    """
    text = str(host or "").strip()
    if ":" in text and not text.startswith("["):
        return f"[{text}]"
    return text


def build_url(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> str:
    return f"http://{_host_for_url(host)}:{port}/"


def build_app(paths: ConsolePaths) -> MediaConsoleApp:
    return MediaConsoleApp(
        rag_root=paths.rag_root,
        media_root=paths.media_root,
        ledger_path=paths.ledger_path,
        env_root=paths.root,
    )


def _open_server(app: MediaConsoleApp, host: str, port: int):
    """创建服务；端口被抢时自动换空闲端口，保证老板双击一定能起来。

    ``ThreadingHTTPServer`` 默认开启 ``allow_reuse_address``，Windows 上两个进程
    可以同时 bind 8765（请求命中哪个全看运气）。所以在 bind 前先用 ``pick_port``
    做一次 connect 探测——它连不上才 bind，把"另一个进程刚起来"的竞态也挡掉。
    """
    if port > 0:
        port = pick_port(port, host)
    try:
        return create_server(app, host=host, port=port)
    except OSError:
        return create_server(app, host=host, port=0)


def _host_looks_valid(host: str, port: int) -> bool:
    """粗校验 ``--host``：能解析成可用地址才算数。

    非法主机名以前会一路走到 ``create_server`` 才抛 ValueError，堆栈直接糊在
    黑窗口里；提前校验后给中文提示并返回 2。
    """
    try:
        socket.getaddrinfo(str(host or ""), int(port), type=socket.SOCK_STREAM)
    except (OSError, ValueError, UnicodeError):
        return False
    return True


def _ps_literal(value: object) -> str:
    """把任意值包成 PowerShell **单引号**字符串字面量。

    单引号字符串里唯一需要处理的就是单引号本身（写成两个）。不这样转义，
    路径里带一个 ``'``（如 ``D:\\O'Brien\\...``）就能截断字面量、把后半段当命令执行。
    """
    text = str(value)
    return "'" + text.replace("'", "''") + "'"


def shortcut_powershell_command(*, target: str | Path, name: str = SHORTCUT_NAME) -> str:
    """生成"创建桌面快捷方式"的 PowerShell 命令（纯 ASCII 也可安全传递中文）。"""
    bat = Path(target)
    return (
        "$s=New-Object -ComObject WScript.Shell;"
        "$p=Join-Path ([Environment]::GetFolderPath('Desktop')) "
        f"{_ps_literal(name + '.lnk')};"
        "$l=$s.CreateShortcut($p);"
        f"$l.TargetPath={_ps_literal(bat)};"
        f"$l.WorkingDirectory={_ps_literal(bat.parent)};"
        "$l.IconLocation='%SystemRoot%\\system32\\shell32.dll,21';"
        "$l.Save();"
        "Write-Output $p"
    )


def create_desktop_shortcut(
    target: str | Path | None = None,
    *,
    name: str = SHORTCUT_NAME,
    runner=subprocess.run,
) -> str:
    """在桌面创建启动快捷方式，返回 .lnk 路径（失败返回空字符串）。"""
    bat = Path(target) if target else project_root() / LAUNCHER_BAT_NAME
    command = shortcut_powershell_command(target=bat, name=name)
    completed = runner(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            command,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return (getattr(completed, "stdout", "") or "").strip()


def make_shortcut() -> int:
    """CLI 入口：创建桌面快捷方式并给出中文提示。"""
    bat = project_root() / LAUNCHER_BAT_NAME
    print(RULE)
    print("  创建「Pulse素材库」桌面图标")
    print(RULE)
    if not bat.is_file():
        print("创建失败：没有找到启动文件。")
        print(f"  期望位置：{bat}")
        return 2
    try:
        link = create_desktop_shortcut(bat)
    except OSError as exc:  # pragma: no cover - 环境异常
        print(f"创建失败：{exc}")
        return 1
    if link:
        print("创建成功，桌面图标位置：")
        print(f"  {link}")
        print("以后直接双击桌面上的「Pulse素材库」即可打开素材库。")
        return 0
    print("创建失败：系统未返回图标路径，请改用「一键启动_素材库控制台.bat」。")
    return 1


def check_vision(root: str | Path | None = None) -> int:
    """自检视觉模型：接口地址 / 密钥 / 模型是否能识图。"""
    from pulse.services.media.describe import probe_vision, vision_config_from_env

    base = Path(root) if root else project_root()
    config = vision_config_from_env(base)
    print(RULE)
    print("  视觉模型自检")
    print(RULE)
    print(f"  接口地址：{config.endpoint}")
    print(f"  模型：{config.model}")
    # 会话头是 OpenCode Go 的硬要求（缺了返回 400）；换到别的 OpenAI 兼容服务时
    # 它只是被忽略的多余头部，别让提示看起来像"所有供应商都需要它"
    if "opencode.ai" in config.base_url:
        print(f"  会话标识：{config.session}（OpenCode Go 必需，缺了会返回 400）")
    else:
        print(f"  会话标识：{config.session}（非 OpenCode 端点会忽略该头部）")
    key_state = f"已配置（{len(config.api_key)} 位）" if config.enabled else "未配置"
    print(f"  API Key：{key_state}")
    result = probe_vision(config)
    if result.get("ok"):
        print("  结果：可用")
        print(f"  示例描述：{result.get('summary', '')}")
        for warning in result.get("warnings") or []:
            print(f"  提示：{warning}")
        print("  可以正常使用：回到控制台上传图片即可自动生成描述。")
        return 0
    print(f"  结果：不可用（阶段：{result.get('stage')}）")
    print(f"  原因：{result.get('message')}")
    if result.get("hint"):
        print(f"  建议：{result['hint']}")
    if result.get("stage") == "config":
        print("  请在 .env 的 PULSE_VISION_API_KEY 后面填入 Key（等号后不要留空格）。")
    elif result.get("stage") == "model":
        print("  请把 .env 里的 PULSE_VISION_MODEL 改成推荐模型。")
    else:
        print("  请核对 .env 里的四项配置：")
        print("    PULSE_VISION_BASE_URL / PULSE_VISION_API_KEY")
        print("    PULSE_VISION_MODEL / PULSE_VISION_API_STYLE")
    return 1


def run(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
    root: str | Path | None = None,
) -> int:
    """启动控制台；返回进程退出码（0 正常，2 目录缺失）。"""
    paths = resolve_paths(root)
    print(RULE)
    print("  Pulse 素材库控制台")
    print(f"  品牌：{BRAND_NAME}")
    print(f"  版本：{PULSE_VERSION}")
    print(RULE)
    _log_line(
        "start version=%s pid=%s cwd=%s argv=%s ancestors=%s"
        % (
            PULSE_VERSION,
            os.getpid(),
            Path.cwd(),
            sys.argv[1:],
            _ancestor_levels(),
        )
    )
    if not paths.ready:
        print("启动失败：没有找到下面这些文件夹——")
        for item in paths.missing:
            print(f"  · {item}")
        print("请确认拷贝的是完整文件夹（应包含 RAG知识库 及其上一层的 菲美得产品图片）。")
        return 2
    if not _host_looks_valid(host, port):
        print(f"启动失败：--host {host!r} 不是可用的本机地址（常见写法：127.0.0.1 或 ::1）。")
        _log_line(f"invalid host={host!r}")
        return 2

    reuse, start_port, message = plan_start(host, port)
    if message:
        print(message)
    if reuse:
        url = build_url(host, start_port)
        print(f"  访问地址：{url}")
        print(RULE)
        if open_browser:
            _show_console(url, console_running=True)
        return 0

    app = build_app(paths)
    server = _open_server(app, host, start_port)
    actual_port = int(server.server_address[1])
    url = build_url(host, actual_port)
    capacity = app.state()["capacity"]
    print("启动成功。")
    print(f"  访问地址：{url}")
    print(f"  可召回图片：{capacity['available']} 张（预警阈值 {capacity['threshold']} 张）")
    print(
        "  入库许可：必须先完成视觉识别"
        if app.require_vision
        else "  入库许可：已关闭（应急模式，未经识别的图也能入库）"
    )
    if capacity["alert"] == "red":
        print("  注意：可用图片已低于阈值，页面顶部会显示红色预警，请尽快补拍素材。")
    print("  浏览器会自动打开；用完后关闭本窗口即可退出。")
    print(RULE)

    if open_browser:
        _show_console(url, console_running=False)
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - 手工关闭窗口
        print("\n已退出素材库控制台。")
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - 手工入口
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    parser = argparse.ArgumentParser(description="Pulse 素材库控制台一键启动")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--root", default=None, help="仓库根目录（默认自动定位）")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--create-shortcut", action="store_true", help="只创建桌面快捷方式")
    parser.add_argument("--check-vision", action="store_true", help="自检视觉模型配置")
    args = parser.parse_args(argv)
    if args.create_shortcut:
        return make_shortcut()
    if args.check_vision:
        return check_vision(args.root)
    return run(
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
        root=args.root,
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
