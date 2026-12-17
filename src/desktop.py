"""QQ 消息台桌面壳：PySide6 QWebEngine + 进程内路由，不监听任何端口。

WebEngine 通过自定义 scheme qqmon://app/ 加载前端静态页；所有 /api 请求由
LocalSchemeHandler 在进程内交给 panel.local_request()，工作线程执行，结果经队列
回主线程回复给 WebEngine（流式对话 SSE 用自定义 QIODevice 分块回写）。

用法：.venv\\Scripts\\pythonw.exe -u src\\desktop.py   （或双击 QQ消息台.bat）
"""

import os
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WORK = os.path.join(ROOT, "work")
WEB = os.path.join(HERE, "webui")
SCHEME = b"qqmon"
ORIGIN = "qqmon://app"
LOG_PATH = os.path.join(WORK, "desktop.log")

sys.path.insert(0, HERE)

_log_file = None


def _open_log():
    """pythonw 下没有控制台（stdout/stderr 为 None），把输出落到 work/desktop.log。"""
    global _log_file
    if sys.stdout is not None and sys.stderr is not None:
        return None
    os.makedirs(WORK, exist_ok=True)
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > (2 << 20):
            os.replace(LOG_PATH, LOG_PATH + ".old")
    except OSError:
        pass
    _log_file = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = _log_file
    return _log_file


def _say(*args):
    print(f"[{time.strftime('%H:%M:%S')}]", *args, flush=True)


_open_log()

try:
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QLockFile, QStandardPaths, Qt, QTimer, QUrl
    from PySide6.QtGui import QDesktopServices, QIcon, QKeySequence, QShortcut
    from PySide6.QtWebEngineCore import (QWebEngineDownloadRequest, QWebEnginePage, QWebEngineProfile,
                                         QWebEngineUrlRequestJob, QWebEngineUrlScheme, QWebEngineUrlSchemeHandler)
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QInputDialog, QLabel, QLineEdit,
                                   QMainWindow, QMessageBox, QVBoxLayout)
except ImportError as exc:
    print("无法加载 PySide6（桌面壳依赖）：", exc, flush=True)
    print(r"请执行：.venv\Scripts\python.exe -m pip install PySide6", flush=True)
    raise

import panel  # noqa: E402  (panel 不依赖 Qt，放在 PySide6 之后导入便于报错)


def register_scheme():
    if getattr(register_scheme, "done", False):
        return
    scheme = QWebEngineUrlScheme(SCHEME)
    scheme.setSyntax(QWebEngineUrlScheme.Syntax.Host)
    scheme.setFlags(QWebEngineUrlScheme.Flag.SecureScheme
                    | QWebEngineUrlScheme.Flag.LocalScheme
                    | QWebEngineUrlScheme.Flag.LocalAccessAllowed
                    | QWebEngineUrlScheme.Flag.CorsEnabled
                    | QWebEngineUrlScheme.Flag.FetchApiAllowed)
    QWebEngineUrlScheme.registerScheme(scheme)
    register_scheme.done = True


class _StreamDevice(QIODevice):
    """顺序只读设备：SSE 分块从工作线程经队列递到主线程，再喂进这里由 WebEngine 读走。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._buf = bytearray()
        self._done = False
        self._flow_tries = 0
        self.alive = True

    def isSequential(self):
        return True

    def bytesAvailable(self):
        return len(self._buf) + super().bytesAvailable()

    def atEnd(self):
        return self._done and not self._buf

    def readData(self, maxlen):
        n = min(int(maxlen), len(self._buf))
        if n <= 0:
            return b""
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    def writeData(self, data):
        return 0

    def feed(self, data):
        if not self.alive or not data:
            return
        self._buf.extend(data)
        try:
            self.readyRead.emit()
        except RuntimeError:
            self.alive = False

    def finish(self):
        self._done = True
        self._flow()

    def _flow(self):
        # 流式设备读空后要 close() 页面才会收到 EOF；且必须在定时器上下文里关
        # （实测在 readData 里直接 close 页面收不到）。缓冲没被读走就稍后再看。
        if not self.alive or not self._done:
            return
        if self._buf:
            self._flow_tries += 1
            try:
                self.readyRead.emit()
            except RuntimeError:
                self.alive = False
                return
            if self._flow_tries < 200:
                QTimer.singleShot(10, self._flow)
                return
        try:
            self.readyRead.emit()
            self.close()
        except RuntimeError:
            pass
        self.alive = False


class LocalSchemeHandler(QWebEngineUrlSchemeHandler):
    """把 qqmon:// 请求转为 panel.local_request() 调用。

    requestStarted 跑在主线程，必须先返回；实际路由在工作线程执行（慢查询/远端模型
    调用不能卡 UI），结果放到队列由 20ms 的 QTimer 回主线程 reply 给 WebEngine。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        # SimpleQueue：C 实现自管锁，避免 Queue 的 Condition 互斥锁在工作线程/UI 线程之间卡死
        self._events = queue.SimpleQueue()
        self._pending = {}       # token -> 尚未 reply 的 job
        self._streams = {}       # token -> _StreamDevice（SSE 进行中）
        self._cancelled = {}     # token -> {"cancelled": bool}
        self._seq = 0
        self._closing = False
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="qqmon-http")
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._pump)
        self._timer.start(20)

    def close(self):
        # 退出时页面可能还有在途请求，先标记关闭再停线程池，requestStarted 直接失败掉即可
        self._closing = True
        self._timer.stop()
        self._pool.shutdown(wait=False)

    def _next_token(self):
        self._seq += 1
        return self._seq

    def requestStarted(self, job):
        if self._closing:
            try:
                job.fail(QWebEngineUrlRequestJob.Error.RequestFailed)
            except RuntimeError:
                pass
            return
        try:
            url = job.requestUrl()
            encoded = bytes(url.toEncoded()).decode("ascii", "replace")
            rest = encoded.split("://", 1)[-1]
            slash = rest.find("/")
            path = rest[slash:] if slash >= 0 else "/"
            method = bytes(job.requestMethod()).decode("ascii", "replace").upper()
            body = b""
            dev = job.requestBody()
            if dev is not None:
                dev.open(QIODevice.OpenModeFlag.ReadOnly)
                body = bytes(dev.readAll())
        except Exception as exc:
            _say("读取请求失败:", exc)
            try:
                job.fail(QWebEngineUrlRequestJob.Error.RequestFailed)
            except RuntimeError:
                pass
            return
        token = self._next_token()
        if method == "POST" and urlparse(path).path == "/api/agent":
            self._start_stream(job, token, path, body)
            return
        self._pending[token] = job
        job.destroyed.connect(lambda *_: self._pending.pop(token, None))
        try:
            self._pool.submit(self._work, token, method, path, body)
        except RuntimeError:
            self._pending.pop(token, None)
            try:
                job.fail(QWebEngineUrlRequestJob.Error.RequestFailed)
            except RuntimeError:
                pass

    def _work(self, token, method, path, body):
        try:
            status, headers, data = panel.local_request(method, path, body)
            self._events.put(("done", token, status, headers, data))
        except Exception as exc:
            _say("路由异常:", path, type(exc).__name__, exc)
            self._events.put(("fail", token))

    def _start_stream(self, job, token, path, body):
        device = _StreamDevice(job)
        device.open(QIODevice.OpenModeFlag.ReadOnly)
        state = {"cancelled": False}
        self._streams[token] = device
        self._cancelled[token] = state

        def on_destroyed(*_):
            state["cancelled"] = True
            device.alive = False
            self._streams.pop(token, None)
            self._cancelled.pop(token, None)

        job.destroyed.connect(on_destroyed)
        try:
            job.reply(b"text/event-stream; charset=utf-8", device)
        except RuntimeError as exc:
            _say("SSE reply 失败:", exc)
            on_destroyed()
            return
        threading.Thread(target=self._stream_work, args=(token, path, body, state), daemon=True).start()

    def _stream_work(self, token, path, body, state):
        def on_chunk(data):
            self._events.put(("chunk", token, data))

        try:
            panel.local_request("POST", path, body, on_chunk=on_chunk,
                                cancelled=lambda: state["cancelled"])
        finally:
            self._events.put(("end", token))

    def _pump(self):
        while True:
            try:
                ev = self._events.get_nowait()
            except queue.Empty:
                return
            kind, token = ev[0], ev[1]
            try:
                if kind == "chunk":
                    dev = self._streams.get(token)
                    if dev is not None:
                        dev.feed(ev[2])
                elif kind == "end":
                    dev = self._streams.pop(token, None)
                    self._cancelled.pop(token, None)
                    if dev is not None:
                        dev.finish()
                elif kind == "done":
                    job = self._pending.pop(token, None)
                    if job is not None:
                        self._respond(job, ev[2], ev[3], ev[4])
                elif kind == "fail":
                    job = self._pending.pop(token, None)
                    if job is not None:
                        job.fail(QWebEngineUrlRequestJob.Error.RequestFailed)
            except RuntimeError:
                pass  # job/device 已被 WebEngine 销毁

    @staticmethod
    def _respond(job, status, headers, data):
        ctype = headers.get("Content-Type") or "application/octet-stream"
        # 自定义 scheme 的 reply 没有状态码可设（页面总看到 200）；非 JSON 的错误按网络错误失败
        if status >= 400 and not ctype.startswith("application/json"):
            job.fail(QWebEngineUrlRequestJob.Error.UrlNotFound)
            return
        extra = {}
        for key in ("Cache-Control", "Content-Disposition", "X-Content-Type-Options", "Accept-Ranges"):
            value = headers.get(key)
            if value:
                extra[QByteArray(key.encode("latin-1"))] = QByteArray(value.encode("utf-8"))
        if extra:
            try:
                job.setAdditionalResponseHeaders(extra)
            except Exception:
                pass
        buf = QBuffer(job)
        buf.setData(QByteArray(data))
        buf.open(QIODevice.OpenModeFlag.ReadOnly)
        job.reply(ctype.encode("utf-8"), buf)


class AppPage(QWebEnginePage):
    """页面级钩子：原生的 alert/confirm/prompt 对话框 + 外链交给系统浏览器。"""

    def __init__(self, profile, host, parent=None):
        super().__init__(profile, parent)
        self._host = host
        self.featurePermissionRequested.connect(self._on_feature_permission)

    def _on_feature_permission(self, origin, feature):
        # 只有自家页面（qqmon://app）的通知权限会被批准，其余一律拒绝
        allowed = feature == QWebEnginePage.Feature.Notifications and origin.scheme() == "qqmon"
        self.setFeaturePermission(
            origin, feature,
            QWebEnginePage.PermissionPolicy.PermissionGrantedByUser if allowed
            else QWebEnginePage.PermissionPolicy.PermissionDeniedByUser)

    def javaScriptAlert(self, securityOrigin, msg):
        QMessageBox.information(self._host, "QQ 消息台", str(msg))

    def javaScriptConfirm(self, securityOrigin, msg):
        btn = QMessageBox.question(self._host, "QQ 消息台", str(msg),
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No)
        return btn == QMessageBox.StandardButton.Yes

    def javaScriptPrompt(self, securityOrigin, msg, defaultValue):
        text, ok = QInputDialog.getText(self._host, "QQ 消息台", str(msg),
                                        QLineEdit.EchoMode.Normal, str(defaultValue))
        return bool(ok), text

    def acceptNavigationRequest(self, url, navType, isMainFrame):
        if url.scheme() == "qqmon":
            if isMainFrame:
                self._host.on_internal_navigation()
            return True
        if url.scheme() in ("http", "https", "mailto"):
            QDesktopServices.openUrl(url)
        return False


class AppView(QWebEngineView):
    def __init__(self, profile, parent=None):
        super().__init__(parent)
        self._profile = profile

    def createWindow(self, wtype):
        win = AppWindow(self._profile, parent=self.window(), popup=True)
        return win.view


class AppWindow(QMainWindow):
    def __init__(self, profile, parent=None, popup=False):
        super().__init__(parent)
        self.setWindowTitle("QQ 消息台")
        icon_path = os.path.join(WEB, "app-icon.png")
        if os.path.isfile(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        self._popup = popup
        self.view = AppView(profile, self)
        self.page = AppPage(profile, self, self.view)
        self.view.setPage(self.page)
        self.setCentralWidget(self.view)
        self.resize(1100 if popup else 1440, 780 if popup else 940)
        QShortcut(QKeySequence(QKeySequence.StandardKey.Refresh), self, activated=self.view.reload)
        if popup:
            self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

    def on_internal_navigation(self):
        if self._popup and not self.isVisible():
            self.show()
            self.raise_()
            self.activateWindow()

    def open_main(self):
        self.show()
        self.view.load(QUrl(ORIGIN + "/"))


class NotificationPopup(QFrame):
    """右下角通知小窗：显示网页 new Notification() 的内容，点一下叫出主窗口。"""

    def __init__(self, notification, on_click, parent=None):
        super().__init__(parent, Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self._on_click = on_click
        self.setStyleSheet(
            "QFrame { background: #ffffff; border: 1px solid #c9ced6; border-radius: 10px; }"
            "QLabel { background: transparent; color: #1b1f24; border: none; }")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 12)
        lay.setSpacing(4)
        title = QLabel(notification.title() or "QQ 消息台")
        f = title.font()
        f.setBold(True)
        title.setFont(f)
        body = QLabel(notification.message())
        body.setWordWrap(True)
        body.setMaximumWidth(320)
        lay.addWidget(title)
        lay.addWidget(body)
        self.adjustSize()

    def place(self):
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        self.move(area.right() - self.width() - 16, area.bottom() - self.height() - 16)

    def mousePressEvent(self, event):
        self._on_click()
        super().mousePressEvent(event)


class Notifier:
    """通知展示器：每条通知弹一个原生小窗，12 秒自动消失，点击打开主窗口。"""

    def __init__(self, host):
        self._host = host
        self._popups = {}   # id(notification) -> NotificationPopup

    def show(self, notification):
        def on_click():
            notification.click()
            self._host.show()
            self._host.raise_()
            self._host.activateWindow()

        popup = NotificationPopup(notification, on_click)
        self._popups[id(notification)] = popup
        notification.closed.connect(lambda *_: self._drop(notification))
        popup.place()
        popup.show()
        notification.show()
        QTimer.singleShot(12000, lambda: self._timeout(notification))

    def _timeout(self, notification):
        popup = self._popups.pop(id(notification), None)
        if popup is None:
            return
        try:
            notification.close()
        except RuntimeError:
            pass
        popup.hide()
        popup.deleteLater()

    def _drop(self, notification):
        popup = self._popups.pop(id(notification), None)
        if popup is not None:
            popup.hide()
            popup.deleteLater()


def save_download(parent, download):
    """下载前弹出原生「另存为」；取消即放弃本次下载。"""
    suggested = download.suggestedFileName() or "download.bin"
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    if not base or not os.path.isdir(base):
        base = os.path.expanduser("~")
    path, _sel = QFileDialog.getSaveFileName(parent, "保存文件", os.path.join(base, suggested))
    if not path:
        download.cancel()
        return
    folder, fname = os.path.split(path)
    download.setDownloadDirectory(folder)
    download.setDownloadFileName(fname)
    download.accept()


def build_profile(app):
    storage = os.path.join(WORK, "webengine", "storage")
    cache = os.path.join(WORK, "webengine", "cache")
    os.makedirs(storage, exist_ok=True)
    os.makedirs(cache, exist_ok=True)
    profile = QWebEngineProfile("qqmon-desktop", app)
    profile.setPersistentStoragePath(storage)
    profile.setCachePath(cache)
    handler = LocalSchemeHandler(profile)
    profile.installUrlSchemeHandler(SCHEME, handler)
    return profile, handler


def main(argv=None):
    _open_log()
    os.makedirs(WORK, exist_ok=True)
    lock = QLockFile(os.path.join(WORK, "desktop.lock"))
    lock.setStaleLockTime(30000)
    register_scheme()
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("qqmon.desktop")
        except Exception:
            pass
    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("QQ消息台")
    app.setOrganizationName("qqmon")
    if not lock.tryLock(100):
        QMessageBox.information(None, "QQ 消息台", "QQ 消息台已经在运行了，请查看任务栏窗口。")
        return 1
    profile, handler = build_profile(app)
    win = AppWindow(profile)
    notifier = Notifier(win)
    profile.setNotificationPresenter(notifier.show)
    profile.downloadRequested.connect(lambda d: save_download(win, d))
    win.open_main()
    _say(f"桌面壳已启动 pid={os.getpid()}，工作库 {panel.DB}")
    code = app.exec()
    handler.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
