"""一键启动器测试：路径解析、端口挑选、地址构造、缺失目录提示。"""

from __future__ import annotations

import http.server
import os
import socket
import threading

import pulse
from pulse.console import launcher
from pulse.console.launcher import (
    ConsolePaths,
    build_app,
    build_url,
    create_desktop_shortcut,
    plan_start,
    pick_port,
    probe_running_console,
    resolve_paths,
    run,
    shortcut_powershell_command,
)
from pulse.console.media_console import create_server
from pulse.services.media.config import BRAND_NAME


def _prepare_root(tmp_path):
    """复刻真实布局：仓库根在 <tmp>/agent，实拍素材在它的上一层。"""
    root = tmp_path / "agent"
    (root / "RAG知识库" / "图片描述").mkdir(parents=True)
    (tmp_path / "菲美得产品图片").mkdir(parents=True)
    return root


def test_resolve_paths_ready_when_folders_exist(tmp_path) -> None:
    root = _prepare_root(tmp_path)
    paths = resolve_paths(root)
    assert isinstance(paths, ConsolePaths)
    assert paths.ready is True
    assert paths.missing == ()
    assert paths.rag_root == root / "RAG知识库" / "图片描述"
    assert paths.ledger_path == root / ".pulse" / "media_ledger.sqlite3"


def test_resolve_paths_reports_missing_folders(tmp_path) -> None:
    (tmp_path / "agent").mkdir()
    paths = resolve_paths(tmp_path / "agent")
    assert paths.ready is False
    assert len(paths.missing) == 2
    assert any("RAG" in item for item in paths.missing)
    assert any("菲美得产品图片" in item for item in paths.missing)


def test_resolve_paths_accepts_overrides(tmp_path) -> None:
    root = _prepare_root(tmp_path)
    custom = tmp_path / "其他素材"
    custom.mkdir()
    paths = resolve_paths(
        root, rag_root=custom, media_root=custom, ledger_path=tmp_path / "led.db"
    )
    assert paths.ready is True
    assert paths.rag_root == custom
    assert paths.ledger_path == tmp_path / "led.db"


def test_pick_port_prefers_free_port() -> None:
    assert pick_port(0) > 0


def test_pick_port_falls_back_when_occupied() -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        occupied = busy.getsockname()[1]
        chosen = pick_port(occupied)
        assert chosen != occupied
        assert chosen > 0


def test_pick_port_survives_so_reuseaddr_hijack() -> None:
    """Windows 上带 SO_REUSEADDR 的监听端口，别人 bind 也能成功。

    2026-09-15 的真实事故：两个控制台同时"监听"了 8765，页面命中哪个全看运气，
    于是"代码改了、页面还是旧的"。端口探测必须用 connect 判活，不能只看 bind。
    """
    with socket.socket() as busy:
        busy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        occupied = busy.getsockname()[1]
        # 先证明"bind 试探"确实会被 Windows 放行（否则这个测试就没意义）
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", occupied))
        assert pick_port(occupied) != occupied


def _serve_app(root):
    app = build_app(resolve_paths(root))
    server = create_server(app, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_probe_running_console_reads_version(tmp_path) -> None:
    """端口上跑着我们自己的控制台时，探针要能读出它的版本号。"""
    root = _prepare_root(tmp_path)
    server, thread = _serve_app(root)
    try:
        port = int(server.server_address[1])
        assert probe_running_console("127.0.0.1", port) == pulse.__version__
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_probe_running_console_ignores_foreign_service(tmp_path) -> None:
    """端口被别的程序占着时不能乱认（返回 None）。"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: D102 - 测试用最简实现
            body = b"<html>not our console</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # noqa: D102 - 静音
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = int(server.server_address[1])
        assert probe_running_console("127.0.0.1", port) is None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_plan_start_reuses_same_version_and_warns_on_old(tmp_path) -> None:
    """同一版 → 复用（只开浏览器）；旧版 → 在新端口启动并提示关旧窗口。"""
    free_port = 65001
    assert plan_start("127.0.0.1", free_port, probe=lambda host, port: None) == (
        False,
        free_port,
        "",
    )

    reuse, port, message = plan_start(
        "127.0.0.1", 8765, probe=lambda host, port: pulse.__version__
    )
    assert reuse is True and port == 8765
    assert "已经在运行" in message

    reuse, port, message = plan_start("127.0.0.1", 8765, probe=lambda host, port: "1.15.0")
    assert reuse is False and port == 0, "旧版还开着时要换端口，不能盖在它上面"
    assert "旧版本控制台" in message and "1.15.0" in message

    # 老版本连 version 字段都没有：也要能识别成"旧版"
    reuse, port, message = plan_start("127.0.0.1", 8765, probe=lambda host, port: "")
    assert reuse is False and port == 0
    assert "未知" in message


def test_build_url() -> None:
    assert build_url("127.0.0.1", 8765) == "http://127.0.0.1:8765/"


def test_build_app_uses_brand_pool(tmp_path) -> None:
    root = _prepare_root(tmp_path)
    app = build_app(resolve_paths(root))
    assert app.config.brand == BRAND_NAME == "沧州菲美得"
    assert app.state()["capacity"]["threshold"] == 112


def test_run_returns_2_without_starting_server_when_folders_missing(tmp_path, capsys) -> None:
    code = run(root=tmp_path, open_browser=False)
    assert code == 2
    printed = capsys.readouterr().out
    assert "启动失败" in printed
    assert "RAG" in printed


def test_shortcut_command_contains_target_and_name(tmp_path) -> None:
    bat = tmp_path / "一键启动_素材库控制台.bat"
    command = shortcut_powershell_command(target=bat, name="Pulse素材库")
    assert "WScript.Shell" in command
    assert str(bat) in command
    assert "Pulse素材库.lnk" in command
    assert "GetFolderPath('Desktop')" in command


def test_shortcut_command_escapes_single_quotes(tmp_path) -> None:
    """路径里带单引号不能让 PowerShell 字面量被截断（否则后半段成了命令）。"""
    bat = tmp_path / "O'Brien" / "一键启动_素材库控制台.bat"
    command = shortcut_powershell_command(target=bat, name="Pulse素材库")
    assert "O''Brien" in command
    assert "'O'Brien" not in command
    # 名字同样要转义
    tricky = shortcut_powershell_command(target=bat, name="老板's 控制台")
    assert "老板''s 控制台.lnk" in tricky


def test_create_desktop_shortcut_uses_runner(tmp_path) -> None:
    calls: list[list[str]] = []
    options: list[dict] = []

    class FakeCompleted:
        stdout = "C:/Users/boss/Desktop/Pulse素材库.lnk\n"

    def fake_run(args, **kwargs):
        calls.append(args)
        options.append(kwargs)
        return FakeCompleted()

    link = create_desktop_shortcut(tmp_path / "一键启动_素材库控制台.bat", runner=fake_run)
    assert link == "C:/Users/boss/Desktop/Pulse素材库.lnk"
    assert calls and calls[0][0] == "powershell"
    # 中文环境下面板输出必须按 UTF-8 解码，否则 GBK 解码会直接抛异常
    assert options[0].get("encoding") == "utf-8"
    assert options[0].get("errors") == "replace"


URL = "http://127.0.0.1:8765/"
EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe"


def test_open_browser_reuses_instance_with_same_integrity() -> None:
    """同一完整性级别的浏览器已在跑：直接用它打开地址，不交给 ShellExecute。

    2026-11-14 的事故：桌面整体在管理员权限下运行，Edge 也是管理员实例；
    ShellExecute 却另起了一个普通权限的 Edge 去接管，于是弹「现有实例正在以
    提升的权限运行，是否用普通权限重启现有实例？」。
    """
    spawned: list[list[str]] = []
    fallback: list[str] = []

    def spawn(argv):
        spawned.append(list(argv))

    ok = launcher._open_browser(
        URL,
        spawn=spawn,
        shell_open=fallback.append,
        integrity=lambda: launcher.INTEGRITY_HIGH,
        running=lambda: [(EDGE, launcher.INTEGRITY_HIGH)],
    )
    assert ok is True
    assert spawned == [[EDGE, URL]]
    assert fallback == [], "同一权限能直连时不该再走系统默认打开方式"


def test_open_browser_falls_back_when_integrity_differs() -> None:
    """启动器权限比已有浏览器低：先试着提权打开，提不了才交给系统。"""
    spawned: list[list[str]] = []
    fallback: list[str] = []
    elevated: list[tuple[str, str]] = []

    def elevate(exe: str, url: str) -> bool:
        elevated.append((exe, url))
        return False

    ok = launcher._open_browser(
        URL,
        spawn=spawned.append,
        shell_open=fallback.append,
        elevated_open=elevate,
        integrity=lambda: launcher.INTEGRITY_MEDIUM,
        running=lambda: [(EDGE, launcher.INTEGRITY_HIGH)],
    )
    assert ok is True
    assert spawned == []
    assert elevated == [(EDGE, URL)], "权限不一致时应先尝试用更高权限打开"
    assert fallback == [URL], "提权失败只能交给系统（它会另起同权限实例去接管）"


def test_open_browser_elevates_when_existing_browser_is_higher() -> None:
    """已有 Edge 是管理员实例、启动器是普通权限：提权后直接交给它，不走系统默认。"""
    spawned: list[list[str]] = []
    fallback: list[str] = []
    elevated: list[tuple[str, str]] = []

    def elevate(exe: str, url: str) -> bool:
        elevated.append((exe, url))
        return True

    ok = launcher._open_browser(
        URL,
        spawn=spawned.append,
        shell_open=fallback.append,
        elevated_open=elevate,
        integrity=lambda: launcher.INTEGRITY_MEDIUM,
        running=lambda: [(EDGE, launcher.INTEGRITY_HIGH)],
    )
    assert ok is True
    assert spawned == [], "提权后由 ShellExecute 拉起，不再自己 spawn"
    assert elevated == [(EDGE, URL)]
    assert fallback == []


def test_open_browser_falls_back_when_browser_privilege_unknown() -> None:
    """浏览器有进程的 token 读不到：先试提权，提不了就交给系统。"""
    spawned: list[list[str]] = []
    fallback: list[str] = []
    elevated: list[str] = []

    def elevate(exe: str, _url: str) -> bool:
        elevated.append(exe)
        return False

    ok = launcher._open_browser(
        URL,
        spawn=spawned.append,
        shell_open=fallback.append,
        elevated_open=elevate,
        integrity=lambda: launcher.INTEGRITY_LOW,
        running=lambda: [(EDGE, -1)],
    )
    assert ok is True
    assert spawned == []
    assert elevated == [EDGE]
    assert fallback == [URL]


def test_open_browser_falls_back_when_own_privilege_unknown() -> None:
    spawned: list[list[str]] = []
    fallback: list[str] = []

    ok = launcher._open_browser(
        URL,
        spawn=spawned.append,
        shell_open=fallback.append,
        integrity=lambda: None,
        running=lambda: [(EDGE, launcher.INTEGRITY_LOW)],
    )
    assert ok is True
    assert spawned == []
    assert fallback == [URL]


def test_open_browser_falls_back_without_running_browser() -> None:
    fallback: list[str] = []
    ok = launcher._open_browser(
        URL,
        spawn=lambda argv: None,
        shell_open=fallback.append,
        integrity=lambda: launcher.INTEGRITY_HIGH,
        running=lambda: [],
    )
    assert ok is True
    assert fallback == [URL]


def test_open_browser_tries_next_browser_when_spawn_fails() -> None:
    spawned: list[list[str]] = []
    second = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"

    def spawn(argv):
        spawned.append(list(argv))
        if len(spawned) == 1:
            raise OSError("浏览器刚被卸载")

    ok = launcher._open_browser(
        URL,
        spawn=spawn,
        shell_open=lambda _url: None,
        integrity=lambda: launcher.INTEGRITY_HIGH,
        running=lambda: [
            (EDGE, launcher.INTEGRITY_HIGH),
            (second, launcher.INTEGRITY_HIGH),
        ],
    )
    assert ok is True
    assert spawned == [[EDGE, URL], [second, URL]]


def test_open_browser_falls_back_when_every_spawn_fails() -> None:
    fallback: list[str] = []

    def spawn(argv):
        raise OSError("浏览器目录被锁")

    ok = launcher._open_browser(
        URL,
        spawn=spawn,
        shell_open=fallback.append,
        integrity=lambda: launcher.INTEGRITY_HIGH,
        running=lambda: [(EDGE, launcher.INTEGRITY_HIGH)],
    )
    assert ok is True
    assert fallback == [URL]


def test_browser_processes_entries_are_well_formed() -> None:
    entries = launcher._browser_processes()
    assert isinstance(entries, list)
    for exe, level in entries:
        assert isinstance(exe, str) and exe.lower().endswith(".exe")
        assert isinstance(level, int)


def test_integrity_level_reads_current_process() -> None:
    level = launcher._integrity_level()
    assert isinstance(level, int)
    assert level > 0


def test_focus_console_window_returns_bool() -> None:
    assert isinstance(launcher._focus_console_window(), bool)


def test_show_console_focuses_existing_window_before_launching(monkeypatch, capsys) -> None:
    opened: list[str] = []

    monkeypatch.setattr(launcher, "_focus_console_window", lambda: True)
    monkeypatch.setattr(launcher, "_open_browser", opened.append)
    monkeypatch.setattr(launcher, "_log_line", lambda _message: None)
    launcher._show_console(URL, console_running=True)
    assert opened == []
    assert "切到前台" in capsys.readouterr().out


def test_show_console_opens_url_in_running_browser_when_console_tab_not_visible(
    monkeypatch, capsys
) -> None:
    opened: list[str] = []

    monkeypatch.setattr(launcher, "_focus_console_window", lambda: False)
    monkeypatch.setattr(launcher, "_open_browser", opened.append)
    monkeypatch.setattr(launcher, "_log_line", lambda _message: None)
    monkeypatch.setattr(launcher, "_integrity_level", lambda: 0x3000)
    monkeypatch.setattr(launcher, "_browser_processes", lambda: [(EDGE, 0x3000)])
    launcher._show_console(URL, console_running=True)
    assert opened == [URL]


def test_show_console_focuses_browser_when_privilege_mismatch(
    monkeypatch, capsys
) -> None:
    opened: list[str] = []

    monkeypatch.setattr(launcher, "_focus_console_window", lambda: False)
    monkeypatch.setattr(launcher, "_focus_browser_window", lambda: True)
    monkeypatch.setattr(launcher, "_open_browser", opened.append)
    monkeypatch.setattr(launcher, "_log_line", lambda _message: None)
    monkeypatch.setattr(launcher, "_integrity_level", lambda: 0x2000)
    monkeypatch.setattr(launcher, "_browser_processes", lambda: [(EDGE, 0x3000)])
    launcher._show_console(URL, console_running=True)
    assert opened == []
    out = capsys.readouterr().out
    assert "浏览器切到前台" in out
    assert URL in out


def test_show_console_prints_url_when_running_and_no_window(
    monkeypatch, capsys
) -> None:
    opened: list[str] = []

    monkeypatch.setattr(launcher, "_focus_console_window", lambda: False)
    monkeypatch.setattr(launcher, "_focus_browser_window", lambda: False)
    monkeypatch.setattr(launcher, "_open_browser", opened.append)
    monkeypatch.setattr(launcher, "_log_line", lambda _message: None)
    monkeypatch.setattr(launcher, "_integrity_level", lambda: 0x2000)
    monkeypatch.setattr(launcher, "_browser_processes", lambda: [(EDGE, 0x3000)])
    launcher._show_console(URL, console_running=True)
    assert opened == []
    assert URL in capsys.readouterr().out

def test_show_console_skips_launch_when_launcher_is_low(monkeypatch, capsys) -> None:
    opened: list[str] = []

    monkeypatch.setattr(launcher, "_open_browser", opened.append)
    monkeypatch.setattr(launcher, "_log_line", lambda _message: None)
    monkeypatch.setattr(launcher, "_integrity_level", lambda: launcher.INTEGRITY_LOW)
    monkeypatch.setattr(launcher, "_browser_processes", list)
    launcher._show_console(URL, console_running=False)
    assert opened == []
    out = capsys.readouterr().out
    assert "低权限" in out
    assert URL in out

def test_show_console_launches_when_no_console_and_no_browser(
    monkeypatch
) -> None:
    opened: list[str] = []

    monkeypatch.setattr(launcher, "_open_browser", opened.append)
    monkeypatch.setattr(launcher, "_log_line", lambda _message: None)
    monkeypatch.setattr(launcher, "_integrity_level", lambda: 0x2000)
    monkeypatch.setattr(launcher, "_browser_processes", list)
    launcher._show_console(URL, console_running=False)
    assert opened == [URL]


def test_show_console_skips_launch_when_browser_privilege_differs(
    monkeypatch, capsys
) -> None:
    opened: list[str] = []

    monkeypatch.setattr(launcher, "_open_browser", opened.append)
    monkeypatch.setattr(launcher, "_log_line", lambda _message: None)
    monkeypatch.setattr(launcher, "_integrity_level", lambda: 0x1000)
    monkeypatch.setattr(
        launcher, "_browser_processes", lambda: [(EDGE, 0x3000)]
    )
    launcher._show_console(URL, console_running=False)
    assert opened == []
    assert URL in capsys.readouterr().out


def test_show_console_launches_when_browser_privilege_matches(
    monkeypatch
) -> None:
    opened: list[str] = []

    monkeypatch.setattr(launcher, "_open_browser", opened.append)
    monkeypatch.setattr(launcher, "_log_line", lambda _message: None)
    monkeypatch.setattr(launcher, "_integrity_level", lambda: 0x3000)
    monkeypatch.setattr(
        launcher, "_browser_processes", lambda: [(EDGE, 0x3000)]
    )
    launcher._show_console(URL, console_running=False)
    assert opened == [URL]

def test_ancestor_levels_lists_current_process() -> None:
    rows = launcher._ancestor_levels()
    assert isinstance(rows, list)
    assert rows
    assert rows[0].startswith(f"{os.getpid()}:")


# ---------- P3：IPv6 / 浏览器窗口 / 起服务顺序 / 非法 host ----------


def test_build_url_brackets_ipv6_host() -> None:
    assert build_url("::1", 8765) == "http://[::1]:8765/"
    assert build_url("127.0.0.1", 8765) == "http://127.0.0.1:8765/"


def test_focus_window_rejects_empty_handle() -> None:
    assert launcher._focus_window(0) is False


def test_browser_window_handle_recognizes_single_tab_chrome(monkeypatch) -> None:
    monkeypatch.setattr(
        launcher,
        "_visible_window_titles",
        lambda: [(101, "Pulse 素材库控制台 - Google Chrome")],
    )
    assert launcher._browser_window_handle() == 101


def test_browser_window_handle_recognizes_single_tab_brave(monkeypatch) -> None:
    monkeypatch.setattr(
        launcher,
        "_visible_window_titles",
        lambda: [(303, "Pulse 素材库控制台 - Brave")],
    )
    assert launcher._browser_window_handle() == 303


def test_browser_window_handle_ignores_non_browser_windows(monkeypatch) -> None:
    monkeypatch.setattr(
        launcher,
        "_visible_window_titles",
        lambda: [(1, "记事本"), (2, "cmd.exe")],
    )
    assert launcher._browser_window_handle() is None


def test_open_server_picks_free_port_before_binding(monkeypatch) -> None:
    picked: list[tuple[int, str]] = []
    calls: list[tuple[str, int]] = []

    def fake_pick(port: int, host: str) -> int:
        picked.append((port, host))
        return 54321

    def fake_create(app, *, host: str, port: int):
        calls.append((host, port))
        return "server"

    monkeypatch.setattr(launcher, "pick_port", fake_pick)
    monkeypatch.setattr(launcher, "create_server", fake_create)

    assert launcher._open_server(object(), "127.0.0.1", 8765) == "server"
    assert picked == [(8765, "127.0.0.1")]
    assert calls == [("127.0.0.1", 54321)]


def test_open_server_lets_the_system_choose_when_port_is_zero(monkeypatch) -> None:
    def fake_pick(port: int, host: str) -> int:  # pragma: no cover - 不该被调用
        raise AssertionError("port=0 时不应先探测端口")

    calls: list[int] = []

    def fake_create(app, *, host: str, port: int):
        calls.append(port)
        return "s"

    monkeypatch.setattr(launcher, "pick_port", fake_pick)
    monkeypatch.setattr(launcher, "create_server", fake_create)

    assert launcher._open_server(object(), "127.0.0.1", 0) == "s"
    assert calls == [0]


def test_run_rejects_unresolvable_host(tmp_path, capsys) -> None:
    root = _prepare_root(tmp_path)
    code = run(host="bad host!", port=8765, open_browser=False, root=root)
    assert code == 2
    assert "不是可用的本机地址" in capsys.readouterr().out


def test_probe_running_console_survives_a_broken_status_line() -> None:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def serve() -> None:
            conn, _ = server.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 NOPE\r\n\r\n")

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        assert probe_running_console("127.0.0.1", port, timeout=2) is None
        worker.join(timeout=2)

