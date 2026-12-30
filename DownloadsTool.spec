# -*- mode: python ; coding: utf-8 -*-
# 多线程下载工具 单文件 exe 打包规格（裁剪无用 Qt 组件以减小体积）
# 注意：DROP_PREFIXES 针对 PyQt5 5.15 的二进制命名；升级 PyQt5 大版本后
# 产物体积异常（暴涨或运行时缺 DLL）先核对此清单。
import os
import re

# 版本信息从 downloader.__version__ 单源生成到 build/version.txt，避免手工漏改 version.txt
with open('downloader/__init__.py', encoding='utf-8') as _f:
    _m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', _f.read())
APP_VERSION = _m.group(1) if _m else '0.0.0'
_vparts = [int(p) if p.isdigit() else 0 for p in APP_VERSION.split('.')]
while len(_vparts) < 4:
    _vparts.append(0)
_filevers = tuple(_vparts[:4])

with open('version.txt', encoding='utf-8') as _f:
    _vtpl = _f.read()
_vtpl = re.sub(r'filevers=\([^)]*\)', f'filevers={_filevers}', _vtpl)
_vtpl = re.sub(r'prodvers=\([^)]*\)', f'prodvers={_filevers}', _vtpl)
_vtpl = re.sub(r"(StringStruct\('FileVersion', ')[^']*(')", rf"\g<1>{APP_VERSION}\2", _vtpl)
_vtpl = re.sub(r"(StringStruct\('ProductVersion', ')[^']*(')", rf"\g<1>{APP_VERSION}\2", _vtpl)
os.makedirs('build', exist_ok=True)
BUILD_VERSION_TXT = os.path.join('build', 'version.txt')
with open(BUILD_VERSION_TXT, 'w', encoding='utf-8') as _f:
    _f.write(_vtpl)

# Qt Widgets 应用用不到的二进制（按文件名前缀裁剪）
DROP_PREFIXES = (
    'qt5qml', 'qt5quick', 'qt5quick3d', 'qt5websockets', 'qt5dbus',
    'qt5network', 'qt5svg', 'qt5printsupport', 'qt5pdf', 'qt5opengl',
    'qt5test', 'qt5xml', 'qt5charts', 'qt5datavisualization', 'qt5remoteobjects',
    'opengl32sw', 'd3dcompiler_47', 'libglesv2', 'libegl', 'vlc',
)

# 插件目录只保留 Windows 平台插件、原生样式插件与图标解码插件
# （qico 必须保留：应用图标用多尺寸 .ico，缺它 QIcon 读不了 ico，任务栏会退回默认图标）
KEEP_PLUGINS = (
    'platforms/qwindows',
    'styles/qwindowsvistastyle',
    'imageformats/qico',
)


def keep_binary(item):
    dest = item[0].replace('\\', '/').lower()
    base = os.path.basename(dest)
    if '/plugins/' in dest:
        rel = dest.split('/plugins/', 1)[1]
        return any(rel.startswith(k) for k in KEEP_PLUGINS)
    if base.endswith(('.dll', '.pyd')):
        stem = base[:-4].lower()
        if stem.startswith(DROP_PREFIXES):
            return False
        if stem.startswith('pyqt5.') and stem.split('.', 1)[1] in (
                'qtqml', 'qtquick', 'qtwebsockets', 'qtnetwork', 'qtsvg',
                'qttest', 'qtxml', 'qtxmlpatterns', 'qtremoteobjects'):
            return False
    return True


a = Analysis(
    ['app.py'],
    pathex=['.'],
    binaries=[],
    datas=[('assets/icon.png', 'assets'), ('assets/icon.ico', 'assets')],
    hiddenimports=[],
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        'tkinter', 'unittest', 'pydoc', 'xmlrpc',
        'PyQt5.QtNetwork', 'PyQt5.QtQml', 'PyQt5.QtQuick',
        'PyQt5.QtQuickWidgets', 'PyQt5.QtSvg', 'PyQt5.QtTest',
        'PyQt5.QtXml', 'PyQt5.QtXmlPatterns', 'PyQt5.QtRemoteObjects',
        'PyQt5.QtWebEngineWidgets', 'PyQt5.QtMultimedia',
    ],
    optimize=2,
)

a.binaries = [b for b in a.binaries if keep_binary(b)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name='多线程下载工具',
    debug=False,
    strip=False,
    upx=False,
    icon='assets/icon.ico',
    version=BUILD_VERSION_TXT,
    console=False,
)
