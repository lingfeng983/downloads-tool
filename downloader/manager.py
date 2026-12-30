"""下载管理器：任务注册表、速度监控、任务列表持久化"""
import hashlib
import json
import logging
import os
import threading

from . import config
from .info import DownloadInfo, TaskStatus
from .probe import build_info
from .task import DownloadTask
from .util import SpeedLimiter, path_key, unique_path

logger = logging.getLogger("downloader")

ACTIVE_STATUSES = (TaskStatus.DOWNLOADING, TaskStatus.WAITING)


def _silent_remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


class DownloadManager:
    _instance = None
    _instance_lock = threading.Lock()

    def __init__(self):
        self.settings = config.load_settings()
        self._lock = threading.RLock()
        self._save_lock = threading.Lock()   # 串行化 save_state，避免多线程写同一个 .tmp
        self._last_state_digest = None       # 上次落盘内容的摘要，用于跳过无变化的重写
        self._tasks: dict[str, DownloadTask] = {}
        self._order: list[str] = []
        self._reserved_paths: set[str] = set()   # 正在探测中已预留的路径（归一化键）
        self.limiter = SpeedLimiter(self.settings.get("speed_limit", 0) or 0)
        self.save_dir = self.settings.get("save_dir") or config.DEFAULT_SETTINGS["save_dir"]
        self.default_thread_count = self.settings.get("thread_count", 8)
        self._stop = threading.Event()
        self._monitor = threading.Thread(target=self._monitor_loop, daemon=True,
                                         name="dl-monitor")
        self._on_task_done = None   # 注入通知回调（UI 层）

    @classmethod
    def instance(cls) -> "DownloadManager":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    # ---------- 任务操作 ----------

    def add_download(self, url: str, save_dir: str | None = None,
                     thread_count: int | None = None) -> DownloadTask:
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("请输入有效的 HTTP/HTTPS 链接")
        with self._lock:
            old = self._tasks.get(url)
            if old is not None and old.info.status in (
                    TaskStatus.DOWNLOADING, TaskStatus.PAUSED, TaskStatus.WAITING):
                raise ValueError("该URL已在下载列表中")

        # 在 self._lock 内同时检查磁盘成品/.parts、_tasks 占用与正在探测的预留集合，
        # 并立刻把选中路径放进 _reserved_paths —— 两个并发同名任务不会拿到同一 save_path。
        # old 的路径也算占用，保证新旧任务路径绝不重叠，旧任务清理不会误删新任务分片。
        reserved_key = ""
        save_dir_abs = os.path.abspath(save_dir or self.save_dir)

        def reserve(save_dir_arg: str, filename: str) -> str:
            nonlocal reserved_key
            d = os.path.abspath(save_dir_arg)
            with self._lock:
                def is_taken(p: str) -> bool:
                    k = path_key(p)
                    if k in self._reserved_paths:
                        return True
                    return any(path_key(t.info.save_path) == k
                               for t in self._tasks.values())
                target = unique_path(d, filename, is_taken=is_taken)
                reserved_key = path_key(target)
                self._reserved_paths.add(reserved_key)
                return target

        task = None
        try:
            info = build_info(url, save_dir_abs,
                              thread_count or self.default_thread_count,
                              reserve_path=reserve)
            task = DownloadTask(info, self.limiter)
            task._on_done = self._done_callback
            with self._lock:
                # 锁内按对象身份移除旧任务：若探测期间别的线程已替换/新增了该 URL，
                # 绝不误杀那个新任务。
                cur = self._tasks.get(url)
                if cur is not None and (
                        cur is not old
                        or cur.info.status in (TaskStatus.DOWNLOADING,
                                              TaskStatus.PAUSED, TaskStatus.WAITING)):
                    raise ValueError("该URL已在下载列表中")
                if old is not None and self._tasks.get(url) is old:
                    self._tasks.pop(url, None)
                    if url in self._order:
                        self._order.remove(url)
                self._tasks[url] = task
                if url not in self._order:
                    self._order.append(url)
        finally:
            with self._lock:
                if reserved_key:
                    self._reserved_paths.discard(reserved_key)
        # 锁外清理旧任务（join 线程），再启动新任务；两者路径互不相同
        if old is not None:
            old.cancel()
        logger.info("创建下载任务: %s 大小=%s 线程=%s 断点续传=%s",
                    task.info.file_name, task.info.total_size,
                    task.info.thread_count, task.info.support_range)
        task.start()
        self.save_state()
        return task

    def get(self, url: str) -> DownloadTask | None:
        with self._lock:
            return self._tasks.get(url)

    def tasks(self) -> list[DownloadTask]:
        with self._lock:
            return [self._tasks[u] for u in self._order]

    def snapshots(self) -> list[dict]:
        return [t.snapshot() for t in self.tasks()]

    def pause(self, url): self._call(url, "pause")
    def resume(self, url): self._call(url, "resume")
    def retry(self, url): self._call(url, "retry")

    def _call(self, url, action):
        task = self.get(url)
        if task:
            getattr(task, action)()
            self.save_state()

    def cancel(self, url):
        """取消并从列表移除，清理临时分片"""
        with self._lock:
            task = self._tasks.pop(url, None)
            if url in self._order:
                self._order.remove(url)
        if task:
            task.cancel()
            self.save_state()

    def total_speed(self) -> float:
        return sum(t.speed for t in self.tasks()
                   if t.info.status == TaskStatus.DOWNLOADING)

    def set_speed_limit(self, bytes_per_sec: float):
        self.limiter.set_rate(bytes_per_sec)

    def update_settings(self, **kwargs):
        """持久化用户设置（保存目录/线程数/限速/完成后打开目录）"""
        self.settings.update(kwargs)
        config.save_settings(self.settings)

    def reload_settings(self):
        """从当前数据目录重读设置（切换数据目录后调用，避免旧目录快照
        覆盖新目录的 settings.json）"""
        self.settings = config.load_settings()
        self.save_dir = self.settings.get("save_dir") or config.DEFAULT_SETTINGS["save_dir"]
        self.default_thread_count = self.settings.get("thread_count", 8)
        self.limiter.set_rate(self.settings.get("speed_limit", 0) or 0)
        with self._save_lock:
            self._last_state_digest = None
        return self.settings

    def reset_session(self):
        """清空当前内存任务列表与停止标记并重启监控线程（用于切换数据目录后）。

        调用前应已执行 shutdown() 把旧任务保存到旧目录；本方法只重置内存状态并
        从新数据目录重新加载，避免新旧目录任务混流写到同一个 tasks.json。
        """
        self._stop.set()
        mon = self._monitor
        if mon.is_alive() and mon is not threading.current_thread():
            mon.join(timeout=3.0)
        with self._lock:
            self._tasks = {}
            self._order = []
            self._reserved_paths = set()
        with self._save_lock:
            self._last_state_digest = None
        self.reload_settings()
        self._stop = threading.Event()
        self._monitor = threading.Thread(target=self._monitor_loop, daemon=True,
                                         name="dl-monitor")
        self._monitor.start()
        self.load_state()

    def set_on_task_done(self, cb):
        self._on_task_done = cb

    def _done_callback(self, path: str):
        self.save_state()
        if self._on_task_done:
            try:
                self._on_task_done(path)
            except Exception:
                logger.exception("完成任务回调失败")

    # ---------- 监控线程 ----------

    def start_monitor(self):
        if self._monitor.is_alive():
            return
        # shutdown 后线程对象不能再 start()，重建线程并复位停止标记以支持复用
        self._stop.clear()
        self._monitor = threading.Thread(target=self._monitor_loop, daemon=True,
                                         name="dl-monitor")
        self._monitor.start()

    def _monitor_loop(self):
        while not self._stop.wait(1.0):
            for t in self.tasks():
                try:
                    t.tick_speed()
                except Exception:
                    # 单任务异常不能带崩监控线程：否则速度刷新与每秒持久化全部停摆
                    logger.exception("监控任务速度失败: %s", t.url)
            self.save_state()

    def shutdown(self):
        self._stop.set()
        with self._lock:
            tasks = list(self._tasks.values())
        for t in tasks:
            t.shutdown()
            if t.info.status in ACTIVE_STATUSES:
                t.info.status = TaskStatus.PAUSED
        self.save_state()
        if self._monitor.is_alive() and self._monitor is not threading.current_thread():
            self._monitor.join(timeout=3.0)

    # ---------- 持久化 ----------

    def save_state(self):
        """原子写任务列表：快照、摘要比较、落盘与摘要更新全部在 _save_lock 内完成。

        此前快照在 _save_lock 外生成，线程 A 拿旧快照后可能被线程 B 抢先落盘新快照，
        随后 A 又把旧快照覆盖回去（状态回退）。锁内快照保证后拿到的写者一定是最新状态。
        临时文件名带线程 id，避免与其它写者撞同一 .tmp。
        """
        try:
            with self._save_lock:
                with self._lock:
                    data = [t.info.to_dict() for t in self.tasks()]
                payload = json.dumps(data, ensure_ascii=False, indent=1)
                digest = hashlib.md5(payload.encode("utf-8")).hexdigest()
                if digest == self._last_state_digest:
                    return   # 内容无变化，跳过落盘
                state_file = config.STATE_FILE
                os.makedirs(os.path.dirname(state_file) or ".", exist_ok=True)
                tmp = f"{state_file}.{os.getpid()}.{threading.get_ident()}.tmp"
                try:
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(payload)
                    os.replace(tmp, state_file)
                except OSError:
                    _silent_remove(tmp)
                    raise
                self._last_state_digest = digest
        except OSError as e:
            logger.warning("保存任务列表失败: %s", e)

    def load_state(self):
        with self._save_lock:
            self._last_state_digest = None
        state_file = config.STATE_FILE
        if not os.path.isfile(state_file):
            return
        try:
            with open(state_file, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("读取任务列表失败: %s", e)
            return
        restored = skipped = 0
        for d in data:
            if not isinstance(d, dict):
                skipped += 1
                continue
            try:
                info = DownloadInfo.from_dict(d)
            except (KeyError, ValueError, TypeError) as e:
                # 静默跳过会让用户看到"任务凭空消失"，必须留下日志线索
                skipped += 1
                logger.warning("任务列表中存在无法解析的条目，已跳过: %s (%s)",
                               (d or {}).get("url", "<无 url>"), e)
                continue
            if info.status in ACTIVE_STATUSES:
                info.status = TaskStatus.PAUSED   # 重启后不自动续传，等待用户继续
            task = DownloadTask(info, self.limiter)
            task._on_done = self._done_callback
            if info.status == TaskStatus.COMPLETED and not os.path.exists(info.save_path):
                info.status = TaskStatus.CANCELLED
            # 预载磁盘分片：恢复的任务在用户点继续前进度条/线程柱状图即可用，
            # downloaded() 与 thread_speeds() 数据源统一（P1-1）
            task.preload_chunks()
            with self._lock:
                if info.url in self._tasks:
                    continue
                self._tasks[info.url] = task
                self._order.append(info.url)
            restored += 1
        logger.info("已恢复 %s 个历史任务（跳过 %s 个无法解析的条目）", restored, skipped)
        if skipped:
            logger.warning("有 %s 个任务未能恢复，可在 %s 中查看原始数据",
                           skipped, state_file)
