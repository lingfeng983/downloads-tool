# 多线程下载工具（Python 重写版）

对原 Java/JavaFX 版的重写与优化，界面使用 PyQt5，下载引擎为纯 Python 多线程实现。

## 运行

```bash
pip install -r requirements.txt
python -m downloader
```

`requirements.txt` 固定了已验证的运行库版本（`requests` / `urllib3` / `PyQt5`）；
打包与测试请安装 `pip install -r requirements-dev.txt`（额外含 PyInstaller、pytest）。

## 配置文件保存位置（可自定义）

任务列表（`tasks.json`）与用户设置（`settings.json`）的存放目录解析优先级：

1. 命令行参数：`python -m downloader --data-dir D:\MyToolData`
2. 环境变量：`DOWNLOADS_TOOL_DATA=D:\MyToolData`
3. UI 内设置：菜单「设置 → 配置文件保存位置…」，选一次即记住（写指针文件）
4. 默认：`~/.downloads_tool`

通过 3（界面菜单切换）或 `apply_data_dir(..., migrate=True)` 换目录时，会把旧目录的
`tasks.json`/`settings.json` **复制**到新目录（原目录文件保留作备份，不会删除）；
界面切换会先暂停并保存旧会话任务，再干净地加载新目录任务，不会把两份列表混在一起写盘。
下载保存目录、线程数、限速、完成后是否打开文件夹等设置也会持久化，重启自动恢复。

运行日志保存在 `<数据目录>/logs/app.log`（滚动写入，单文件 2MB、保留 3 个备份），
界面菜单「打开配置文件夹」可直接进入该目录排查问题。

## 打包为单个 exe

```bash
pip install -r requirements-dev.txt
python -m PyInstaller --noconfirm --clean DownloadsTool.spec
```

产物为 `dist/多线程下载工具.exe`（约 24MB，单文件、免控制台、内置图标、文件属性为中文）。
`DownloadsTool.spec` 会裁剪 QML/Quick/软件 OpenGL 渲染等 Qt Widgets 用不到的组件（42MB → 24MB）。
exe 同样支持自定义数据目录：`多线程下载工具.exe --data-dir D:\MyToolData`。

### 安装包版（可选）

本机装有 Inno Setup（ISCC.exe）时可额外构建安装包版：安装到 Program Files、
带开始菜单/桌面快捷方式与卸载器，中文安装向导。

```bash
ISCC //DAppVersion=$(python -c "import downloader;print(downloader.__version__)") installer/DownloadsTool.iss
# 产物: dist/多线程下载工具安装包.exe
```

`release.sh` 检测到 ISCC 会自动构建并把安装包一并上传到发行版；未装则跳过、只发免安装版。
在线更新按当前副本的安装方式自动选择产物：

- **安装器管理的安装版**（安装目录含 `installed.ini` 标记或注册表卸载项匹配）：下载 **Inno 安装包**并调起安装器走 UAC 提权覆盖安装，不会用普通权限把 `Program Files` 里的程序替换成“便携单文件”。
- **免安装便携版**：下载免安装 exe，退出后由替换脚本覆盖并重启。脚本**只有确认覆盖成功且文件大小一致后才删除新版包**；若目录不可写导致超时失败，会保留新版包（及 `.new` 兜底）、写更新结果文件并自动重启旧版，下次启动弹窗告知原因与新版位置。
- 两种产物均强制要求发行版正文带对应 **SHA256** 并校验通过才允许替换；发行版缺失校验值时拒绝静默替换并提示手动下载。

预编译的 exe 不在仓库源码中，发布在 [GitHub Releases](https://github.com/lingfeng983/downloads-tool/releases)（[Gitee 镜像](https://gitee.com/lingfeng983/downloads-tool/releases)），直接下载安装即可。

一键出包并发布到 GitHub + Gitee 双发行版（Git Bash 中运行）：

```bash
# 版本唯一来源是 downloader/__init__.py 的 __version__（发新版先改它并同步 version.txt）
./release.sh                    # tag 自动取 v<__version__>
./release.sh v3.3.5 标题        # 显式指定 tag 时也必须等于 v<__version__>，否则拒绝发版
```

脚本依次完成：打包 exe → （检测到 Inno Setup 时）构建安装包 → 推送 tag → 创建/更新发行版 → 上传 exe 附件（免安装版 + 安装包，同名旧附件自动替换，可重复执行）→ GitHub 同步发布。需先配置令牌：GitHub 走 Windows 凭证管理器的 `git:https://github.com` 条目（git push 用同一凭证）；Gitee 个人访问令牌（勾选 projects 权限）经环境变量 `GITEE_TOKEN` 或仓库根目录 `.gitee_token` 文件（已 gitignore）。中文标题/正文经 UTF-8 文件直传 API 绕开控制台 GBK 转码乱码；GitHub 资产名仅限 ASCII，自动转写为 `DownloadsTool-<tag>.exe` / `DownloadsTool-Setup-<tag>.exe`。应用内在线更新只认 GitHub 发行版。

最终用户使用手册见 [使用说明.md](使用说明.md)。

## 与原 Java 版对应的功能

- 多线程分片下载（Range 请求），自动探测服务器是否支持断点续传，不支持则回退单线程（服务器忽略 Range 时运行中即时降级）
- 暂停 / 继续 / 重试 / 取消 / 移除（移除连带清理临时分片目录），速度统计（每秒刷新）
- 多行链接批量添加，多任务并发且可单独暂停/继续
- 从 `Content-Disposition` / URL 提取文件名，表格化任务列表，500ms 定时刷新

## 相对 Java 版的优化

| 优化点 | 说明 |
|---|---|
| 分片独立文件 + 合并 | 每个分片写入 `*.part` 文件，进度即文件大小：无需原版跨线程共享 `RandomAccessFile` 的锁竞争，也无需额外进度文件；完成后按序合并 |
| 断线自动重试 | 分片失败按指数退避自动重试（最多 5 次），服务器忽略 Range 时自动重写该分片，不再直接置错 |
| 任务持久化 | 任务列表保存在 `~/.downloads_tool/tasks.json`，重启应用后恢复列表与进度（继续即从磁盘断点续传） |
| 全局限速 | 滑动窗口限速器，所有任务/线程共享带宽上限 |
| 完成通知 | 系统托盘气泡通知；可选"完成后自动打开所在文件夹"（走 ShellExecute，比拉起 explorer.exe 快得多） |
| 快速失败 | 添加时探测 404/磁盘空间不足立即报错，不产生坏任务；文件名自动清洗 Windows 非法字符 |
| 重名保护 | 原子预留输出路径：同时检查成品、`.parts`/`.merging` 目录与管理器内在途任务，并发同名不同源任务也绝不共用路径 |
| 暂停不卡界面 | 暂停/取消时主动关闭在途 socket 打断阻塞读；UI 行操作放后台线程执行，连接阶段卡住也不冻结界面 |
| 健壮续传 | 分片带写锁、停止线程保留引用防双写；严格校验 206 `Content-Range` 与响应字节数；失败立即停止其余线程并保留分片可「继续」 |
| 原子合并 | 先合并到 `.merging` 临时文件再原子改名，循环检查取消标志，取消不会留下标为「已完成」的半成品 |
| 在线更新 | 启动/每天自动访问 GitHub 发行版 API 比对版本号；SHA256 强制校验，便携版失败不丢包，安装版走安装器（版本号以 `downloader/__init__.py` 的 `__version__` 为准） |

### 安全与隐私提示

- 请优先使用 **https://** 链接：http:// 下载内容（包括可执行文件）可能被链路中间人篡改；普通下载暂未强制自定义哈希校验。
- 下载链接中的鉴权参数（如 `?token=...`）会明文保存在 `<数据目录>/tasks.json` 并显示在任务悬停提示中；请勿把任务列表文件公开分享。换数据目录时原目录文件保留作备份，不再需要时请自行清理旧副本。

## 目录结构

```
app.py            PyInstaller 打包入口
downloader/
  __init__.py     __version__（版本号唯一来源）
  __main__.py     入口（python -m downloader，单实例守卫 + 日志初始化）
  config.py       数据目录解析、settings.json、滚动文件日志（logs/app.log）
  manager.py      DownloadManager 单例：任务注册、路径预留、速度监控、持久化
  task.py         DownloadTask：分片线程、严格 206 校验、重试、暂停/继续、原子合并
  probe.py        HTTP 探测：大小 / Range 支持 / 文件名
  info.py         TaskStatus 枚举 + DownloadInfo 实体
  update.py       在线更新：版本比较、SHA256 校验、安装版/便携版更新落地
  util.py         格式化、重名路径分配、SpeedLimiter 限速器
  ui.py           PyQt5 主窗口
  worker.py       后台添加任务（探测不阻塞 UI）
tests/
  conftest.py         测试会话/用例级数据目录隔离与单例清理（绝不触碰真实 ~/.downloads_tool）
  test_core.py        本地 Range 服务器端到端测试（多线程/续传/限速/单线程）
  test_regression.py  回归测试：小文件多线程、暂停及时性、线程泄漏、文件名清洗
  test_update.py      在线更新与发布脚本单元测试
  test_ui.py          离屏 UI 冒烟测试
  test_thread_speed.py 分片测速测试
```

## 测试

推荐统一用 pytest 运行（`conftest.py` 会自动把所有配置/状态文件与单例重定向到临时目录）：

```bash
python -m pytest tests -q
```

直接执行单个脚本（如 `python tests/test_core.py`）也会转交 pytest 运行同一文件，同样走隔离 fixture。
