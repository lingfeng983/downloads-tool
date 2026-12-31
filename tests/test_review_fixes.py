"""全量评审（2026-12-30）缺陷修复的确定性回归测试。

覆盖：
- P0-1 并发同名不同源任务的原子路径预留
- P0-2 206 缺失/畸形 Content-Range、超长响应体的严格拒绝与精确完成判定
- P1-3 单分片 _fail 停止其余线程、保留分片并可 resume 续传
- P1-6 并发重下同一 URL 时按实例移除旧任务、不误杀他人新任务
- 合并原子改名（.merging）与取消竞态
- save_state 锁内快照与 reset_session 不混流
- apply_data_dir 迁移只复制不删源文件
- 更新脚本失败不丢新包 + 失败状态回执 + 安装器管理版走安装器
- UpdateWorker 强制 SHA256 与取消立即断流
- UI：更新弹窗 reject 不误弹警告、批量添加只清成功项、行操作后台化、数据目录切换隔离
- github_release 先传后换、404 语义、超时；日志落地与版本一致性
"""
import builtins
import ctypes
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QApplication, QMessageBox

from downloader import config
from downloader import manager as manager_mod
from downloader import update as up
from downloader.info import DownloadInfo, TaskStatus
from downloader.manager import DownloadManager
from downloader.task import DownloadTask
from downloader.util import SpeedLimiter, parts_dir, path_key, unique_path

DATA = os.urandom(4 * 1024 * 1024)
MD5 = hashlib.md5(DATA).hexdigest()


def _md5_file(path: str) -> str:
    return hashlib.md5(open(path, "rb").read()).hexdigest()


def _wait(task, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if task.info.status in (TaskStatus.COMPLETED, TaskStatus.ERROR):
            return task.info.status
        time.sleep(0.05)
    raise AssertionError(f"等待超时 status={task.info.status} err={task.error_msg}")


class SmartHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        n = len(DATA)
        if not self.path.startswith(("/no_cr", "/wrong_cr", "/extra", "/flaky")):
            n = 64 * 8192   # 与 GET 分支同名文件 payload 大小一致
        self.send_response(200)
        self.send_header("Content-Length", str(n))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_GET(self):
        # /no_cr /wrong_cr /extra /flaky 用于协议与失败测试；其余路径按不同内容服务同名文件
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        start = int(m.group(1)) if m else 0
        end = int(m.group(2)) if m and m.group(2) else len(DATA) - 1
        end = min(end, len(DATA) - 1)

        def send_data(data_bytes, code, cr=None, omit_cl=False):
            self.send_response(code)
            if cr is not None:
                self.send_header("Content-Range", cr)
            if not omit_cl:
                self.send_header("Content-Length", str(len(data_bytes)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            try:
                if self.path.startswith("/slow"):
                    for i in range(0, len(data_bytes), 32768):
                        self.wfile.write(data_bytes[i:i + 32768])
                        self.wfile.flush()
                        time.sleep(0.04)
                else:
                    self.wfile.write(data_bytes)
                    self.wfile.flush()
            except OSError:
                pass

        if self.path.startswith("/no_cr"):
            send_data(DATA[start:end + 1], 206, cr=None)
        elif self.path.startswith("/wrong_cr"):
            send_data(DATA[0:end + 1], 206,
                      cr=f"bytes 0-{end}/{len(DATA)}")
        elif self.path.startswith("/extra"):
            # 无 Content-Length + Connection: close 结束，且多给 5KB：必须因超出长度被拒
            self.protocol_version = "HTTP/1.0"
            self.close_connection = True
            body = DATA[start:end + 1] + b"X" * 5120
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
            self.send_header("Connection", "close")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except OSError:
                pass
        elif self.path.startswith("/flaky"):
            if getattr(self.server, "fail_first", True) and start == 0:
                time.sleep(0.45)   # 先让其它分片下载一部分，再制造 chunk 0 的 404
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                body = DATA[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    for i in range(0, len(body), 32768):
                        self.wfile.write(body[i:i + 32768])
                        self.wfile.flush()
                        time.sleep(0.02)
                except OSError:
                    pass
        else:
            # 不同路径前缀给不同字节内容，文件名却都叫 report.bin
            payload = hashlib.sha512(self.path.encode()).digest() * 8192  # 512KB 确定性内容
            if not m:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(payload)
            else:
                send_data(payload[start:end + 1], 206,
                          cr=f"bytes {start}-{min(end, len(payload) - 1)}/{len(payload)}")


class QuietHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass   # 测试中主动中止 socket 导致的对端 reset 属预期行为，不刷堆栈噪音


@pytest.fixture
def srv():
    server = QuietHTTPServer(("127.0.0.1", 0), SmartHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield server, server.server_address[1]
    server.shutdown()
    server.server_close()


# ============ P0-1：同名不同源并发原子预留 ============

def test_concurrent_same_filename_distinct_paths(srv, tmp_path):
    _, port = srv
    out = str(tmp_path / "dl")
    os.makedirs(out, exist_ok=True)
    mgr = DownloadManager()   # 不启动监控线程，纯测 add_download
    tasks, errors = [], []

    def add(path):
        try:
            tasks.append(mgr.add_download(f"http://127.0.0.1:{port}{path}/report.bin",
                                          out, thread_count=3))
        except Exception as e:
            errors.append(e)

    try:
        ts = [threading.Thread(target=add, args=(f"/src{i}",)) for i in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        assert not errors, errors
        assert len(tasks) == 4
        paths = [t.info.save_path for t in tasks]
        assert len({path_key(p) for p in paths}) == 4, paths
        for t in tasks:
            t._stop_threads(timeout=20)
            assert _wait(t) == TaskStatus.COMPLETED, t.error_msg
            from urllib.parse import urlparse
            expected_md5 = hashlib.md5(
                hashlib.sha512(urlparse(t.info.url).path.encode()).digest() * 8192).hexdigest()
            assert _md5_file(t.info.save_path) == expected_md5
        # 残留 .parts 目录（无成品文件）同样占位，不能被新任务复用
        only_parts = tmp_path / "only_parts"
        only_parts.mkdir()
        os.makedirs(parts_dir(str(only_parts / "report.bin")))
        assert unique_path(str(only_parts), "report.bin").endswith("report(1).bin")
    finally:
        for t in tasks:
            t.shutdown()
        mgr.shutdown()


# ============ P0-2：严格 206 / Content-Range / 字节数校验 ============

@pytest.mark.parametrize("path,expect_kw", [
    ("/no_cr", "Content-Range"),
    ("/wrong_cr", "Content-Range"),
    ("/extra", "长度"),
])
def test_strict_206_rejects_corrupt_responses(srv, tmp_path, path, expect_kw):
    _, port = srv
    out = str(tmp_path)
    save_path = os.path.join(out, "x.bin")
    pdir = parts_dir(save_path)
    os.makedirs(pdir)
    with open(os.path.join(pdir, "chunk_0.part"), "wb") as f:
        f.write(DATA[:100_000])   # 预置 10 万字节强制走续传

    info = DownloadInfo(f"http://127.0.0.1:{port}{path}", "x.bin", save_path,
                        len(DATA), 1, True)
    task = DownloadTask(info, SpeedLimiter(0))
    task.start()
    try:
        assert _wait(task, 10) == TaskStatus.ERROR, "坏 206 响应绝不能标为已完成"
        assert not os.path.exists(save_path), "校验失败不得生成最终成品文件"
        assert expect_kw in task.error_msg, task.error_msg
        assert os.path.getsize(os.path.join(pdir, "chunk_0.part")) <= len(DATA)
    finally:
        task.shutdown()


def test_chunk_is_done_exact_size(tmp_path):
    from downloader.task import Chunk
    d = str(tmp_path)
    p = os.path.join(d, "c.part")
    with open(p, "wb") as f:
        f.write(b"a" * 101)
    c = Chunk(0, 0, 99, p)   # length=100，磁盘 101 字节不是完成
    assert not c.is_done()


# ============ P1-3：_fail 停掉其余线程并支持断点续传 ============

def test_fail_stops_others_and_resume_preserves_progress(srv, tmp_path):
    server, port = srv
    server.fail_first = True
    out = str(tmp_path)
    save_path = os.path.join(out, "flaky.bin")
    info = DownloadInfo(f"http://127.0.0.1:{port}/flaky", "flaky.bin", save_path,
                        len(DATA), 4, True)
    task = DownloadTask(info, SpeedLimiter(0))
    task.start()
    try:
        assert _wait(task, 15) == TaskStatus.ERROR
        assert task._stop_threads(timeout=3), "失败后其余分片线程必须能退出"
        assert not task._live_threads()
        size1 = sum(c.done_bytes() for c in task._chunks)
        time.sleep(0.4)
        size2 = sum(c.done_bytes() for c in task._chunks)
        assert size2 == size1, f"ERROR 后仍在后台写盘：{size1} -> {size2}"
        assert 0 < size1 < len(DATA), size1
        assert os.path.isdir(parts_dir(save_path)), "失败不得删除分片目录"

        server.fail_first = False
        task.resume()   # ERROR 状态现在可以直接 resume
        assert _wait(task, 25) == TaskStatus.COMPLETED, task.error_msg
        assert _md5_file(save_path) == MD5
        assert not os.path.exists(parts_dir(save_path))
    finally:
        task.shutdown()


# ============ P1-6：并发重下同一 URL 不误杀新任务 ============

def test_concurrent_redownload_no_cross_kill(monkeypatch, tmp_path):
    old_info = DownloadInfo("http://example.com/r.bin", "r.bin",
                            os.path.join(tmp_path, "old.bin"), 100, 2, True)
    old_info.status = TaskStatus.ERROR

    class FakeTask:
        def __init__(self, info, limiter):
            self.info = info
            self.cancelled = False
            self.started = False
            self._on_done = None

        def start(self):
            self.info.status = TaskStatus.DOWNLOADING
            self.started = True

        def cancel(self):
            self.cancelled = True
            if self.info.status != TaskStatus.COMPLETED:
                self.info.status = TaskStatus.CANCELLED

    mgr = DownloadManager.__new__(DownloadManager)
    mgr._lock = threading.RLock()
    mgr._save_lock = threading.Lock()
    mgr._tasks = {old_info.url: FakeTask(old_info, None)}
    mgr._order = [old_info.url]
    mgr._reserved_paths = set()
    mgr._last_state_digest = None
    mgr.limiter = None
    mgr.save_dir = str(tmp_path)
    mgr.default_thread_count = 2
    mgr.save_state = lambda: None
    monkeypatch.setattr(manager_mod, "DownloadTask", FakeTask)

    barrier = threading.Barrier(2)
    cnt = [0]
    lk = threading.Lock()

    def fake_build(u, d, tc, reserve_path=None):
        with lk:
            cnt[0] += 1
            my = cnt[0]
        barrier.wait(5)
        if my == 2:
            time.sleep(0.2)   # B 更晚完成探测：B 应看到 A 的新任务并报重复，而不是取消 A
        target = reserve_path(d, "r.bin") if reserve_path else os.path.join(d, "r.bin")
        return DownloadInfo(u, os.path.basename(target), target, 100, 2, True)

    monkeypatch.setattr(manager_mod, "build_info", fake_build)
    results = {}

    def run(key):
        try:
            results[key] = mgr.add_download(old_info.url)
        except Exception as e:
            results[key] = e

    ta = threading.Thread(target=run, args=("A",))
    tb = threading.Thread(target=run, args=("B",))
    ta.start()
    tb.start()
    ta.join(10)
    tb.join(10)

    oks = [v for v in results.values() if isinstance(v, FakeTask)]
    errs = [v for v in results.values() if isinstance(v, Exception)]
    assert len(oks) == 1 and len(errs) == 1, results
    assert isinstance(errs[0], ValueError)
    final = mgr.get(old_info.url)
    assert final is oks[0] and not final.cancelled and final.started


# ============ 原子合并与取消竞态 ============

def _make_prebuilt_task(tmp_path, tag):
    pdir = os.path.join(str(tmp_path), tag + ".parts")
    os.makedirs(pdir, exist_ok=True)
    save_path = os.path.join(str(tmp_path), tag)
    total = 2 * 1024 * 1024
    ranges = [(0, 1048575), (1048576, total - 1)]
    chunks = []
    from downloader.task import Chunk
    for i, (s, e) in enumerate(ranges):
        p = os.path.join(pdir, f"chunk_{i}.part")
        with open(p, "wb") as f:
            f.write(b"\x00" * (e - s + 1))
        chunks.append(Chunk(i, s, e, p, written=e - s + 1))
    info = DownloadInfo("http://127.0.0.1:1/m", tag, save_path, total, 2, True)
    info.status = TaskStatus.DOWNLOADING
    t = DownloadTask(info, SpeedLimiter(0))
    t._chunks = chunks
    return t


def test_finalize_atomic_rename_and_cancel_guards(tmp_path, monkeypatch):
    t = _make_prebuilt_task(tmp_path, "ok.bin")
    real_replace = os.replace
    seen = []

    def spy_replace(src, dst):
        seen.append((src, dst))
        return real_replace(src, dst)

    monkeypatch.setattr("downloader.task.os.replace", spy_replace)
    t._finalize()
    assert t.info.status == TaskStatus.COMPLETED
    assert os.path.isfile(t.info.save_path)
    assert not os.path.exists(t.info.save_path + ".merging")
    assert not os.path.exists(t.info.parts_dir)
    assert any(src.endswith(".merging") and dst == t.info.save_path
               for src, dst in seen), seen

    # 取消后未开始合并：不生成最终文件、不覆盖 CANCELLED
    t2 = _make_prebuilt_task(tmp_path, "cancelled.bin")
    t2._cancelled.set()
    t2.info.status = TaskStatus.CANCELLED
    t2._finalize()
    assert not os.path.exists(t2.info.save_path)
    assert t2.info.status == TaskStatus.CANCELLED

    # 合并循环中途收到取消：清理 .merging，不置 COMPLETED/ERROR
    t3 = _make_prebuilt_task(tmp_path, "midcancel.bin")
    real_open = builtins.open

    class CancelOnRead:
        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            self._fh.__enter__()
            return self

        def __exit__(self, *a):
            return self._fh.__exit__(*a)

        def read(self, n):
            data = self._fh.read(n)
            t3._cancelled.set()   # 模拟第一块复制后用户点击取消
            return data

    def fake_open(file, mode="r", *a, **kw):
        f = real_open(file, mode, *a, **kw)
        if str(file).endswith(".part") and "rb" in mode:
            return CancelOnRead(f)
        return f

    monkeypatch.setattr(builtins, "open", fake_open)
    t3._finalize()
    assert not os.path.exists(t3.info.save_path)
    assert not os.path.exists(t3.info.save_path + ".merging")
    assert t3.info.status not in (TaskStatus.COMPLETED, TaskStatus.ERROR)


# ============ 持久化与配置迁移 ============

def test_save_state_atomic_lock_and_reset_session(tmp_path, monkeypatch):
    d1 = tmp_path / "cfg1"
    d1.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", str(d1))
    monkeypatch.setattr(config, "STATE_FILE", str(d1 / "tasks.json"))
    mgr = DownloadManager()
    info1 = DownloadInfo("http://example.com/a", "a", str(tmp_path / "a"), 10, 1, False)
    info1.status = TaskStatus.PAUSED

    class T:
        def __init__(self, info):
            self.info = info
            self.speed = 0

        def shutdown(self):
            pass

    mgr._tasks = {info1.url: T(info1)}
    mgr._order = [info1.url]

    threads = [threading.Thread(target=mgr.save_state) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    saved = json.loads((d1 / "tasks.json").read_text(encoding="utf-8"))
    assert [x["url"] for x in saved] == [info1.url]
    assert mgr._last_state_digest is not None

    # reset_session：新目录有自己的 tasks.json 时不混入旧内存任务
    d2 = tmp_path / "cfg2"
    d2.mkdir()
    info2 = dict(info1.to_dict(), url="http://example.com/b", file_name="b")
    (d2 / "tasks.json").write_text(json.dumps([info2]), encoding="utf-8")
    (d2 / "settings.json").write_text('{"save_dir": "' + str(tmp_path).replace("\\", "\\\\") + '"}',
                                       encoding="utf-8")
    monkeypatch.setattr(config, "DATA_DIR", str(d2))
    monkeypatch.setattr(config, "STATE_FILE", str(d2 / "tasks.json"))
    monkeypatch.setattr(config, "SETTINGS_FILE", str(d2 / "settings.json"))
    mgr.reset_session()
    try:
        assert [t.info.url for t in mgr.tasks()] == ["http://example.com/b"]
        mgr.save_state()
        on_disk = json.loads((d2 / "tasks.json").read_text(encoding="utf-8"))
        assert [x["url"] for x in on_disk] == ["http://example.com/b"]
    finally:
        mgr.shutdown()


def test_apply_data_dir_migration_never_deletes_source(tmp_path, monkeypatch):
    old_dir = tmp_path / "old_data"
    old_dir.mkdir()
    (old_dir / "tasks.json").write_text('[{"url": "http://real"}]', encoding="utf-8")
    (old_dir / "settings.json").write_text('{"thread_count": 4}', encoding="utf-8")
    fake_default = tmp_path / "fake_default"
    monkeypatch.setattr(config, "DATA_DIR", str(old_dir))
    monkeypatch.setattr(config, "STATE_FILE", str(old_dir / "tasks.json"))
    monkeypatch.setattr(config, "SETTINGS_FILE", str(old_dir / "settings.json"))
    monkeypatch.setattr(config, "DEFAULT_DATA_DIR", str(fake_default))
    monkeypatch.setattr(config, "POINTER_FILE", str(fake_default / "pointer.json"))

    # 默认 migrate=False：既不删源也不往新目录搬
    target1 = tmp_path / "t1"
    config.apply_data_dir(str(target1), remember=False)
    assert (old_dir / "tasks.json").is_file()
    assert not (target1 / "tasks.json").exists()

    # migrate=True：复制到新目录，源文件仍在（保留备份）
    monkeypatch.setattr(config, "DATA_DIR", str(old_dir))
    monkeypatch.setattr(config, "STATE_FILE", str(old_dir / "tasks.json"))
    target2 = tmp_path / "t2"
    config.apply_data_dir(str(target2), remember=True, migrate=True)
    assert (target2 / "tasks.json").is_file()
    assert (target2 / "settings.json").is_file()
    assert (old_dir / "tasks.json").read_text(encoding="utf-8") == '[{"url": "http://real"}]'
    assert (old_dir / "settings.json").is_file()
    assert (fake_default / "pointer.json").is_file()


# ============ 在线更新脚本与安装版逻辑 ============

@pytest.mark.skipif(sys.platform != "win32", reason="批处理替换脚本仅 Windows 运行")
def test_restart_script_failure_keeps_new_and_success_works(tmp_path):
    # 1) 目标被独占锁定导致覆盖失败：新包绝不丢失，状态文件写 FAIL
    d = tmp_path / "upd"
    d.mkdir()
    target = d / "app.exe"
    target.write_bytes(b"OLD_BYTES")
    new = d / "new_pkg.exe"
    new_bytes = b"NEW_PACKAGE_PAYLOAD_123456"
    new.write_bytes(new_bytes)
    status = d / "status.txt"

    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    h = k32.CreateFileW(str(target), 0xC0000000, 0, None, 3, 0x80, None)
    assert h and h != 0xFFFFFFFFFFFFFFFF, f"CreateFileW failed: {ctypes.get_last_error()}"
    try:
        script = up.write_restart_script(str(new), str(target), max_tries=2,
                                         status_file=str(status), restart=False)
        r = subprocess.run(["cmd.exe", "/c", script], timeout=30,
                           capture_output=True)
        assert r.returncode == 2, r.stderr
    finally:
        k32.CloseHandle(h)
    # 要么原新包还在，要么已写入并核对成功的 .new 存在 —— 总之新版内容绝不丢
    candidates = [p for p in (new, str(target) + ".new") if os.path.exists(p)]
    assert candidates, "覆盖失败时新版安装包被删掉了！"
    assert any(open(p, "rb").read() == new_bytes for p in candidates)
    assert target.read_bytes() == b"OLD_BYTES"
    assert status.read_text(encoding="gbk", errors="replace").startswith("FAIL")

    # 2) 正常目标：替换成功、删除新包、清理旧回执
    status.write_text("FAIL\nold\n", encoding="gbk")
    new.write_bytes(new_bytes)
    script = up.write_restart_script(str(new), str(target), max_tries=2,
                                     status_file=str(status), restart=False)
    r = subprocess.run(["cmd.exe", "/c", script], timeout=30, capture_output=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert target.read_bytes() == new_bytes
    assert not new.exists()
    assert not status.exists()


def test_is_installer_managed_and_apply_uses_installer(tmp_path, monkeypatch):
    appdir = tmp_path / "app"
    appdir.mkdir()
    exe = appdir / "多线程下载工具.exe"
    exe.write_bytes(b"exe")
    pkg = tmp_path / "setup.exe"
    pkg.write_bytes(b"setup")

    monkeypatch.setattr(up, "is_frozen_exe", lambda: True)
    # 非安装目录：无标记 -> False
    assert up.is_installer_managed(str(exe)) is False
    (appdir / up.INSTALLED_MARKER).write_text("[install]\nmanaged_by_installer=1\n",
                                             encoding="utf-8")
    assert up.is_installer_managed(str(exe)) is True

    calls = []
    monkeypatch.setattr(os, "startfile", lambda p, args="": calls.append((p, args)))
    monkeypatch.setattr(up.sys, "executable", str(exe))
    monkeypatch.setattr(up, "_run_detached", lambda cmd: calls.append(("bat", cmd)))
    ret = up.apply_update(str(pkg), {}, None)
    assert ret == "installer"
    assert calls == [(str(pkg), "/NORESTART /CLOSEAPPLICATIONS")]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 控制台窗口行为验证")
def test_run_detached_no_visible_ping_window_after_parent_exit(tmp_path):
    """父进程发起替换后立刻退出（模拟升级关窗），批处理经历多轮 ping 等待也不得弹窗。

    根因回归：DETACHED_PROCESS / CREATE_NO_WINDOW 下 cmd 没有控制台，ping.exe
    每次都会分配新的 Windows Terminal + 伪控制台窗口（这些窗口异步延迟变可见，
    即使用户看到升级时不断刷出「ping 127.0.0.1」窗口）。
    """
    import ctypes
    import time
    from ctypes import wintypes

    import downloader.update as up

    marker = tmp_path / "finished.txt"
    bat = tmp_path / "run_ping.bat"
    bat.write_text(
        "@echo off\r\n"
        "for %%i in (1 2 3) do (\r\n"
        "  ping -n 2 127.0.0.1 >nul 2>nul\r\n"
        ")\r\n"
        f'echo ok>"{marker}"\r\n',
        encoding="mbcs")

    user32 = ctypes.windll.user32
    user32.EnumWindows.argtypes = [
        ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM),
        wintypes.LPARAM]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetClassNameW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
    CONSOLE_CLASSES = ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS",
                       "PseudoConsoleWindow")

    def console_windows():
        out = {}
        cb_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def cb(hwnd, lp):
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            if cls.value in CONSOLE_CLASSES:
                out[int(hwnd)] = (cls.value, bool(user32.IsWindowVisible(hwnd)))
            return True

        user32.EnumWindows(cb_t(cb), 0)
        return out

    before = set(console_windows())
    root = os.path.dirname(os.path.dirname(os.path.abspath(up.__file__)))
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    launcher_exe = pyw if os.path.isfile(pyw) else sys.executable
    code = (
        "import os, sys; sys.path.insert(0, sys.argv[1]); "
        "from downloader.update import _run_detached; "
        "_run_detached(['cmd.exe', '/c', sys.argv[2]]); os._exit(0)"
    )
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    # 模拟打包 GUI 程序（自身无控制台）：launcher 以 DETACHED_PROCESS 启动并立即退出
    launcher = subprocess.Popen([launcher_exe, "-c", code, root, str(bat)],
                                env=env, creationflags=0x00000008 | 0x00000200)
    launcher.wait(timeout=15)

    new_wins = {}
    deadline = time.time() + 20
    while time.time() < deadline and not marker.exists():
        for h, info in console_windows().items():
            if h not in before:
                new_wins[h] = info
        time.sleep(0.03)
    # Windows Terminal 窗口异步初始化较晚，marker 完成后继续观察 2.5s 再统一判可见性
    settle_deadline = time.time() + 2.5
    while time.time() < settle_deadline:
        for h, info in console_windows().items():
            if h not in before:
                new_wins[h] = info
        time.sleep(0.05)
    current = console_windows()

    assert marker.exists(), "父进程退出后替换脚本未继续执行完成"
    unexpected = []
    for h, (cls, seen_visible) in new_wins.items():
        vis_now = current.get(h, (cls, False))[1]
        if cls != "ConsoleWindowClass" or seen_visible or vis_now:
            unexpected.append((cls, seen_visible or vis_now))
    assert not unexpected, f"升级脚本执行期间弹出了新的终端/可见控制台窗口: {unexpected}"


def test_select_update_package_modes(tmp_path, monkeypatch):
    info = {"download_url": "u_port", "file_name": "tool.exe", "sha256": "a" * 64,
            "installer_download_url": "u_inst", "installer_file_name": "setup.exe",
            "installer_sha256": "b" * 64}
    monkeypatch.setattr(up, "is_installer_managed", lambda: False)
    assert up.select_update_package(info) == ("u_port", "tool.exe", "a" * 64, False)
    monkeypatch.setattr(up, "is_installer_managed", lambda: True)
    assert up.select_update_package(info) == ("u_inst", "setup.exe", "b" * 64, True)


def test_fetch_update_includes_installer_fields(monkeypatch):
    rel = {"tag_name": "v9.9", "name": "v9.9", "body":
           "SHA256（免安装版）: " + "a" * 64 + "\nSHA256（安装包版）: " + "b" * 64,
           "assets": [
               {"name": "多线程下载工具.exe", "browser_download_url": "https://x/p.exe"},
               {"name": "多线程下载工具安装包.exe", "browser_download_url": "https://x/s.exe"},
           ]}
    monkeypatch.setattr(up, "_request_json", lambda url: [rel])
    r = up.fetch_update("3.3.3")
    assert r["ok"] and r["available"]
    assert r["sha256"] == "a" * 64 and r["installer_sha256"] == "b" * 64
    assert r["installer_download_url"] == "https://x/s.exe"


def test_update_worker_requires_sha256_and_fast_cancel(tmp_path, monkeypatch, qapp):
    app = qapp
    w = up.UpdateWorker("1.0")
    got = []
    w.download_failed.connect(lambda m: got.append(m))
    w.start_download("http://127.0.0.1:1/never.exe", "never.exe")   # 未给 sha256
    for _ in range(100):
        app.processEvents()
        if got:
            break
        threading.Event().wait(0.02)
    assert got and "SHA256" in got[0], got

    # 慢速流下载：cancel_download 应立即关闭响应，而不是卡在 read 直到超时
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer
    from wsgiref.simple_server import make_server as wmake

    class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    class QuietHandler(WSGIRequestHandler):
        def log_message(self, *a):
            pass

    def make_server(host, port, app):
        return wmake(host, port, app, server_class=ThreadingWSGIServer,
                     handler_class=QuietHandler)

    def slow_app(env, start):
        start("200 OK", [("Content-Length", str(20 * 1024 * 1024)),
                         ("Content-Type", "application/octet-stream")])
        def gen():
            for _ in range(2000):
                time.sleep(0.03)
                yield b"x" * 32768
        return gen()

    httpd = make_server("127.0.0.1", 0, slow_app)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        w2 = up.UpdateWorker("1.0")
        prog, fail = [], []
        w2.download_progress.connect(lambda d, t: prog.append(d))
        w2.download_failed.connect(lambda m: fail.append(m))
        w2.start_download(f"http://127.0.0.1:{httpd.server_port}/s.exe",
                          "s.exe", "0" * 64)
        end = time.time() + 5
        while time.time() < end and not prog:
            app.processEvents()
            threading.Event().wait(0.02)
        assert prog, "未等到下载进度"
        t0 = time.monotonic()
        w2.cancel_download()
        while time.monotonic() - t0 < 3 and not fail:
            app.processEvents()
            threading.Event().wait(0.02)
        dt = time.monotonic() - t0
        assert fail and "已取消下载" in fail[0], fail
        assert dt < 3.0, f"取消更新下载耗时 {dt:.2f}s"
        assert not os.path.exists(os.path.join(w2._download_dir(), "s.exe.part"))
    finally:
        httpd.shutdown()
        httpd.server_close()


# ============ UI 行为 ============

def test_update_dialog_reject_suppresses_cancel_warning(monkeypatch, qapp):
    app = qapp
    import downloader.ui as ui_mod

    class FakeWorker(QObject):
        download_progress = pyqtSignal(int, int)
        download_done = pyqtSignal(str)
        download_failed = pyqtSignal(str)

        def start_download(self, *a, **kw):
            pass

        def cancel_download(self):
            self.download_failed.emit("下载失败：已取消下载")

    warns = []
    monkeypatch.setattr(ui_mod, "UpdateWorker", lambda *a: FakeWorker())
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: warns.append(a)))
    dlg = ui_mod.UpdateDialog({"download_url": "http://x/a.exe", "local_version": "3.3.3"})
    dlg._start_download()
    dlg.reject()
    for _ in range(20):
        app.processEvents()
        time.sleep(0.01)
    assert dlg._cancelling is True
    assert warns == []

    # 进度条未知大小忙碌区间后拿到总大小能恢复正常区间
    dlg2 = ui_mod.UpdateDialog({"download_url": "u", "local_version": "3.3.3"})
    dlg2.bar.setVisible(True)
    dlg2._on_progress(1024, 0)
    assert dlg2.bar.maximum() == 0
    dlg2._on_progress(2048, 4096)
    assert dlg2.bar.maximum() == 1000 and dlg2.bar.value() == 500
    # 显式在主线程销毁无父对话框，避免信号循环引用导致 GC 稍后异步析构 Qt C++ 对象
    for d in (dlg, dlg2):
        d.close()
        d.deleteLater()
    app.processEvents()


def test_batch_finished_only_clears_succeeded_urls(monkeypatch, qapp):
    from downloader.ui import MainWindow
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: None))
    win = MainWindow()
    try:
        win.url_edit.setPlainText(
            "http://x/ok\nhttp://x/fail\nhttp://x/typed_during_probe")
        win._added_urls = {"http://x/ok"}
        win._on_batch_finished(1, "http://x/fail -> HTTP 404")
        left = win.url_edit.toPlainText()
        assert "http://x/ok" not in left
        assert "http://x/fail" in left
        assert "http://x/typed_during_probe" in left
    finally:
        win._quitting = True
        win.close()


def test_row_actions_async_and_error_buttons(monkeypatch, qapp):
    from downloader.ui import MainWindow
    win = MainWindow()
    called = []

    class FakeTask:
        def __init__(self):
            self.info = DownloadInfo("http://x/fake", "f", "f", 100, 1, True)
            self.info.status = TaskStatus.DOWNLOADING

        def pause(self):
            time.sleep(1.0)
            called.append("pause")
            self.info.status = TaskStatus.PAUSED

        def resume(self):
            called.append("resume")
            self.info.status = TaskStatus.DOWNLOADING

        def retry(self):
            called.append("retry")
            self.info.status = TaskStatus.DOWNLOADING

    ft = FakeTask()
    monkeypatch.setattr(win.mgr, "get", lambda url: ft)
    monkeypatch.setattr(win.mgr, "_call", lambda url, action: getattr(ft, action)())
    monkeypatch.setattr(win.mgr, "snapshots", lambda: [])
    try:
        t0 = time.monotonic()
        win._on_row_action("primary", ft.info.url)
        dt = time.monotonic() - t0
        assert dt < 0.3, f"pause 阻塞了主线程 {dt:.2f}s"
        assert ft.info.url in win._row_ops

        end = time.time() + 4
        while time.time() < end and ft.info.url in win._row_ops:
            QApplication.processEvents()
            time.sleep(0.03)
        assert ft.info.url not in win._row_ops and called == ["pause"]

        # ERROR 行：主按钮继续（resume），危险按钮从头重下（retry）
        ft.info.status = TaskStatus.ERROR
        win._on_row_action("primary", ft.info.url)
        end = time.time() + 3
        while time.time() < end and ft.info.url in win._row_ops:
            QApplication.processEvents()
            time.sleep(0.02)
        ft.info.status = TaskStatus.ERROR
        win._on_row_action("danger", ft.info.url)
        end = time.time() + 4
        while time.time() < end and ("resume" not in called or "retry" not in called):
            QApplication.processEvents()
            time.sleep(0.02)
        assert called == ["pause", "resume", "retry"], called

        # RowActions 文案
        from downloader.ui import RowActions
        ra = RowActions()
        ra.set_status(TaskStatus.ERROR)
        assert ra.primary.text() == "继续" and ra.danger.text() == "重下"
    finally:
        win._quitting = True
        win.close()


def test_switch_data_dir_no_mixing(tmp_path, monkeypatch, qapp):
    from downloader.ui import MainWindow
    win = MainWindow()
    try:
        info_a = DownloadInfo("http://x/old_task", "old", str(tmp_path / "old"), 100, 1, False)
        info_a.status = TaskStatus.PAUSED
        win.mgr._tasks[info_a.url] = type("T", (), {"info": info_a, "shutdown": lambda s: None})()
        win.mgr._order = [info_a.url]
        old_state_dir = config.DATA_DIR

        new_dir = tmp_path / "new_cfg"
        new_dir.mkdir()
        info_b = info_a.to_dict()
        info_b.update(url="http://x/new_task", file_name="new")
        (new_dir / "tasks.json").write_text(json.dumps([info_b]), encoding="utf-8")

        monkeypatch.setattr("PyQt5.QtWidgets.QFileDialog.getExistingDirectory",
                            lambda *a, **k: str(new_dir))
        monkeypatch.setattr(QMessageBox, "question",
                            staticmethod(lambda *a, **k: QMessageBox.Yes))
        monkeypatch.setattr(QMessageBox, "information",
                            staticmethod(lambda *a, **k: None))
        win._choose_data_dir()
        urls = [t.info.url for t in win.mgr.tasks()]
        assert urls == ["http://x/new_task"], urls
        win.mgr.save_state()
        saved = json.loads((new_dir / "tasks.json").read_text(encoding="utf-8"))
        assert [x["url"] for x in saved] == ["http://x/new_task"]
        old_saved = json.loads(open(os.path.join(old_state_dir, "tasks.json"),
                                    encoding="utf-8").read())
        assert any(x["url"] == "http://x/old_task" for x in old_saved)
    finally:
        win._quitting = True
        win.close()


# ============ 发布脚本与日志 ============

def test_github_release_404_only_and_upload_before_delete(tmp_path, monkeypatch):
    import github_release as gr

    def http_err(code):
        return urllib.error.HTTPError("https://api.github.com/x", code, "err", {}, None)

    monkeypatch.setattr(gr, "request", lambda *a, **k: (_ for _ in ()).throw(http_err(404)))
    assert gr.get_release("v1") is None
    monkeypatch.setattr(gr, "request", lambda *a, **k: (_ for _ in ()).throw(http_err(403)))
    with pytest.raises(urllib.error.HTTPError):
        gr.get_release("v1")

    # 顺序核验：上传 .uploading -> 删旧资产 -> PATCH 改名
    f_port = tmp_path / "多线程下载工具.exe"
    f_port.write_bytes(b"new-exe-bytes")
    monkeypatch.setattr(gr, "PORTABLE_EXE", str(f_port))
    monkeypatch.setattr(gr, "INSTALLER_EXE", str(tmp_path / "missing_inst.exe"))
    monkeypatch.setattr(gr, "token", lambda: "tok")
    events = []

    def fake_request(url, data=None, method=None, **kw):
        events.append((method or ("POST" if data else "GET"), url, kw))
        if url.endswith("/releases/tags/v9"):
            return {"id": 77}
        if url.endswith("/releases/77/assets") and method is None:
            return [{"name": "DownloadsTool-v9.exe", "id": 11, "size": 3}]
        if url.startswith("https://uploads.github.com"):
            upload_name = urllib.parse.unquote(url.split("name=", 1)[1])
            return 201, {}, json.dumps({"id": 22, "name": upload_name, "size": len(data)}).encode()
        if "/releases/assets/22" in url and method == "PATCH":
            return {"id": 22, "name": json.loads(data.decode())["name"], "size": 14}
        if method == "PATCH":
            return {}
        if method == "DELETE":
            return {}
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(gr, "request", fake_request)
    title = tmp_path / "title.txt"
    title.write_text("T", encoding="utf-8")
    body = tmp_path / "body.txt"
    body.write_text("B", encoding="utf-8")
    gr.create("v9", str(title), str(body))

    urls = [e[1] for e in events]
    upload_idx = next(i for i, u in enumerate(urls) if u.startswith("https://uploads.github.com"))
    del_idx = next(i for i, e in enumerate(events) if e[0] == "DELETE" and "/assets/11" in e[1])
    rename_idx = next(i for i, e in enumerate(events)
                      if e[0] == "PATCH" and "/releases/assets/22" in e[1])
    assert upload_idx < del_idx < rename_idx
    upload_kw = events[upload_idx][2]
    assert upload_kw.get("timeout") and upload_kw["timeout"] >= 60

    # 上传抛异常时不得删除线上旧资产
    events.clear()

    def failing_upload(url, data=None, method=None, **kw):
        if url.endswith("/releases/tags/v9"):
            return {"id": 77}
        if url.endswith("/releases/77/assets") and method is None:
            return [{"name": "DownloadsTool-v9.exe", "id": 11}]
        if url.startswith("https://uploads.github.com"):
            raise OSError("network cut")
        if method == "DELETE":
            events.append(("DELETE", url))
        return {}

    monkeypatch.setattr(gr, "request", failing_upload)
    with pytest.raises(OSError):
        gr.create("v9", str(title), str(body))
    assert not [e for e in events if e[0] == "DELETE"], "上传失败不应删除线上旧资产"


def test_gitee_release_null_body_and_create_flow(tmp_path, monkeypatch):
    import io
    import sys

    import release_publish as rp

    # 真实 Gitee 对不存在的发行版返回 HTTP 200 + "null"
    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(rp.urllib.request, "urlopen",
                        lambda req, timeout=None: FakeResp(b"null"))
    monkeypatch.setattr(rp, "token", lambda: "tok")
    assert rp.request("https://gitee.com/api/v5/x") is None
    assert rp.get_release("v3.3.4") is None

    monkeypatch.setattr(rp, "request", lambda *a, **k: {})
    assert rp.get_release("v3.3.4") is None
    monkeypatch.setattr(rp, "request", lambda *a, **k: [{"id": 1}])
    assert rp.get_release("v3.3.4") is None
    monkeypatch.setattr(rp, "request", lambda *a, **k: {"id": 88})
    assert rp.get_release("v3.3.4") == {"id": 88}

    # main 完整流程：get_release 返回 None -> POST 创建 -> 上传附件
    monkeypatch.setattr(rp, "request", lambda *a, **k: None)
    monkeypatch.setattr(rp, "get_release", lambda tag: None)
    port = tmp_path / "多线程下载工具.exe"
    port.write_bytes(b"exe-content")
    monkeypatch.setattr(rp, "PORTABLE_EXE", str(port))
    monkeypatch.setattr(rp, "INSTALLER_EXE", str(tmp_path / "无安装包.exe"))
    calls = []

    def fake_req(url, params=None, **kw):
        calls.append((url, params))
        return {"id": 99}

    monkeypatch.setattr(rp, "request", fake_req)
    uploaded = []
    monkeypatch.setattr(rp, "upload_attachment", lambda rid, e: uploaded.append((rid, e)))
    tfile = tmp_path / "t.txt"
    bfile = tmp_path / "b.txt"
    tfile.write_text("标题", encoding="utf-8")
    bfile.write_text("正文", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["release_publish.py", "v3.3.4", str(tfile), str(bfile)])
    rp.main()
    assert len(calls) == 1 and calls[0][1]["tag_name"] == "v3.3.4"
    assert "SHA256:" in calls[0][1]["body"]
    assert uploaded == [(99, str(port))]


def test_release_files_consistency_and_version_single_source():
    import downloader
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ver = downloader.__version__
    vt = open(os.path.join(root, "version.txt"), encoding="utf-8").read()
    assert f"FileVersion', '{ver}'" in vt
    iss = open(os.path.join(root, "installer", "DownloadsTool.iss"), encoding="utf-8").read()
    assert "installed.ini" in iss and "[UninstallDelete]" in iss
    sh = open(os.path.join(root, "release.sh"), encoding="utf-8").read()
    pyinstaller_cmd = next(l for l in sh.splitlines()
                           if "python -m PyInstaller" in l)
    assert "|| true" not in pyinstaller_cmd
    assert '"$TAG" = "v$ver"' in sh
    # spec 里的版本生成逻辑校验
    spec_src = open(os.path.join(root, "DownloadsTool.spec"), encoding="utf-8").read()
    assert "APP_VERSION" in spec_src and "BUILD_VERSION_TXT" in spec_src


def test_logging_setup_writes_rolling_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "_LOG_HANDLER", None)
    old_sys_hook = sys.excepthook
    old_th_hook = threading.excepthook
    try:
        h1 = config.setup_logging()
        h2 = config.setup_logging()
        assert h1 is h2, "重复 setup_logging 不应重复挂 Handler"
        logger = logging.getLogger("downloader")
        logger.warning("hello-review-log")
        h1.flush()
        log_path = tmp_path / "logs" / "app.log"
        assert log_path.is_file() and "hello-review-log" in log_path.read_text(encoding="utf-8")
    finally:
        sys.excepthook = old_sys_hook
        threading.excepthook = old_th_hook


def test_path_key_case_insensitive_on_windows():
    if sys.platform == "win32":
        assert path_key(r"c:\Temp\A.bin") == path_key(r"C:\temp\a.bin")
