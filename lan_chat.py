import asyncio
import base64
import json
import queue
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
import ipaddress
import shutil

try:
    import mss
    from PIL import Image
except Exception:
    mss = None
    Image = None

from PyQt6.QtCore import Qt, pyqtSignal, QObject, QTimer, QUrl, QPoint, QByteArray
from PyQt6.QtGui import QFont, QKeySequence, QPixmap, QWheelEvent, QMouseEvent
from PyQt6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QTextBrowser, QListWidget, QInputDialog, QMessageBox,
    QFileDialog, QDialog, QScrollArea, QFrame, QSizePolicy
)

DEFAULT_SERVER_URL = "ws://127.0.0.1:8000"
MAX_INLINE_FILE_MB = 25

# Старые LAN-порты оставлены только для локальной демонстрации экрана.
SCREEN_PORT = 45456

APP_DIR = Path.home() / "AppData" / "Local" / "LANChat"
HISTORY_FILE = APP_DIR / "history.json"
SETTINGS_FILE = APP_DIR / "settings.json"
IMAGES_DIR = APP_DIR / "images"
FILES_DIR = APP_DIR / "files"

SUPPORTED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}


def get_network_targets():
    targets = {"255.255.255.255"}

    try:
        output = subprocess.check_output(
            "ipconfig",
            shell=True,
            encoding="cp866",
            errors="ignore"
        )

        ips = re.findall(r"(\d{1,3}(?:\.\d{1,3}){3})", output)
        possible_ips = []

        for ip in ips:
            parts = [int(x) for x in ip.split(".")]
            if any(p > 255 for p in parts):
                continue

            if ip.startswith("192.168.") or ip.startswith("10.") or ip.startswith("172.") or ip.startswith("26."):
                possible_ips.append(ip)

        for ip in possible_ips:
            try:
                net24 = ipaddress.ip_network(f"{ip}/24", strict=False)
                targets.add(str(net24.broadcast_address))

                if ip.startswith("26."):
                    targets.add("26.255.255.255")
                if ip.startswith("10."):
                    targets.add("10.255.255.255")
                if ip.startswith("172."):
                    first, second, *_ = [int(x) for x in ip.split(".")]
                    if 16 <= second <= 31:
                        targets.add(f"{first}.{second}.255.255")
            except Exception:
                pass

    except Exception:
        pass

    return sorted(targets)


def escape_html(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def file_uri(path: str) -> str:
    return QUrl.fromLocalFile(str(Path(path).absolute())).toString()


class PasteLineEdit(QLineEdit):
    image_pasted = pyqtSignal()

    def keyPressEvent(self, event):
        try:
            if event.matches(QKeySequence.StandardKey.Paste):
                clipboard = QApplication.clipboard()
                mime = clipboard.mimeData()

                if mime.hasImage() or mime.hasUrls():
                    self.image_pasted.emit()
                    return
        except Exception:
            # Главное — не ронять программу при обычном вводе.
            pass

        super().keyPressEvent(event)


class ZoomableImageLabel(QLabel):
    def __init__(self, image_path: str, parent=None):
        super().__init__(parent)
        self.original_pixmap = QPixmap(image_path)
        self.scale_factor = 1.0
        self.fit_mode = True
        self.drag_start = None
        self.scroll_area = None

        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(200, 200)
        self.setMouseTracking(True)

        if self.original_pixmap.isNull():
            self.setText("Не удалось открыть изображение")

    def set_scroll_area(self, scroll_area):
        self.scroll_area = scroll_area

    def fit_to_window(self):
        if self.original_pixmap.isNull() or not self.scroll_area:
            return

        viewport = self.scroll_area.viewport().size()
        if viewport.width() <= 0 or viewport.height() <= 0:
            return

        w_ratio = viewport.width() / self.original_pixmap.width()
        h_ratio = viewport.height() / self.original_pixmap.height()

        self.scale_factor = min(w_ratio, h_ratio, 1.0)
        self.fit_mode = True
        self.update_pixmap()

    def set_100(self):
        self.scale_factor = 1.0
        self.fit_mode = False
        self.update_pixmap()

    def zoom_in(self):
        self.set_zoom(self.scale_factor * 1.2)

    def zoom_out(self):
        self.set_zoom(self.scale_factor / 1.2)

    def set_zoom(self, value: float):
        self.scale_factor = max(0.05, min(value, 8.0))
        self.fit_mode = False
        self.update_pixmap()

    def update_pixmap(self):
        if self.original_pixmap.isNull():
            return

        new_width = max(1, int(self.original_pixmap.width() * self.scale_factor))
        new_height = max(1, int(self.original_pixmap.height() * self.scale_factor))

        scaled = self.original_pixmap.scaled(
            new_width,
            new_height,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation
        )

        self.setPixmap(scaled)
        self.resize(scaled.size())

    def wheelEvent(self, event: QWheelEvent):
        if event.angleDelta().y() > 0:
            self.zoom_in()
        else:
            self.zoom_out()

        event.accept()

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_start = event.globalPosition().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        if self.drag_start and self.scroll_area:
            current = event.globalPosition().toPoint()
            delta = current - self.drag_start
            self.drag_start = current

            h = self.scroll_area.horizontalScrollBar()
            v = self.scroll_area.verticalScrollBar()

            h.setValue(h.value() - delta.x())
            v.setValue(v.value() - delta.y())
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent):
        self.drag_start = None
        self.setCursor(Qt.CursorShape.ArrowCursor)
        event.accept()


class ImagePreviewDialog(QDialog):
    def __init__(self, image_path: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Просмотр изображения")
        self.resize(980, 720)
        self.setMinimumSize(520, 380)

        self.setStyleSheet("""
            QDialog {
                background-color: #080b12;
                color: #edf1f7;
                font-family: Segoe UI;
            }
            QLabel {
                background-color: #080b12;
                color: #edf1f7;
            }
            QScrollArea {
                background-color: #080b12;
                border: 1px solid #1a2132;
                border-radius: 16px;
            }
            QPushButton {
                background-color: #151c2d;
                border: 1px solid #242d42;
                border-radius: 12px;
                padding: 9px 14px;
                color: #eaf0ff;
                font-weight: 700;
            }
            QPushButton:hover {
                background-color: #1b2438;
                border: 1px solid #34425f;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        top = QHBoxLayout()
        title = QLabel("Просмотр изображения")
        title.setStyleSheet("font-size: 16px; font-weight: 800;")

        hint = QLabel("Колесо мыши — зум · ЛКМ — двигать")
        hint.setStyleSheet("color:#7f899c; font-size: 11px;")

        top.addWidget(title)
        top.addStretch(1)
        top.addWidget(hint)
        layout.addLayout(top)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.image_label = ZoomableImageLabel(image_path)
        self.image_label.set_scroll_area(self.scroll)

        self.scroll.setWidget(self.image_label)
        layout.addWidget(self.scroll, 1)

        controls = QHBoxLayout()

        fit_btn = QPushButton("По размеру")
        fit_btn.clicked.connect(self.image_label.fit_to_window)

        real_btn = QPushButton("100%")
        real_btn.clicked.connect(self.image_label.set_100)

        minus_btn = QPushButton("−")
        minus_btn.clicked.connect(self.image_label.zoom_out)

        plus_btn = QPushButton("+")
        plus_btn.clicked.connect(self.image_label.zoom_in)

        close_btn = QPushButton("Закрыть")
        close_btn.clicked.connect(self.close)

        controls.addWidget(fit_btn)
        controls.addWidget(real_btn)
        controls.addWidget(minus_btn)
        controls.addWidget(plus_btn)
        controls.addStretch(1)
        controls.addWidget(close_btn)

        layout.addLayout(controls)

        QTimer.singleShot(50, self.image_label.fit_to_window)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self.image_label, "fit_mode", False):
            QTimer.singleShot(20, self.image_label.fit_to_window)


class NetworkSignals(QObject):
    message_received = pyqtSignal(dict)
    image_received = pyqtSignal(dict)
    file_received = pyqtSignal(dict)
    user_seen = pyqtSignal(str, str, str)
    user_left = pyqtSignal(str, str)
    screen_started = pyqtSignal(str, str, str)
    screen_stopped = pyqtSignal(str, str)


class OnlineNetwork:
    def __init__(self, nickname: str, server_url: str, signals: NetworkSignals):
        self.nickname = nickname
        self.server_url = server_url.strip() or DEFAULT_SERVER_URL
        self.signals = signals
        self.client_id = str(uuid.uuid4())
        self.running = True
        self.connected = False
        self.outgoing = queue.Queue()
        self.known_peers = set()
        self.targets = [self.server_url]
        self.seen_packet_ids = set()
        self.websocket = None

        try:
            import websockets  # noqa: F401
        except Exception:
            raise RuntimeError("Не установлен пакет websockets. Выполните: pip install -r requirements.txt")

        threading.Thread(target=self.thread_main, daemon=True).start()

    def thread_main(self):
        try:
            asyncio.run(self.connection_loop())
        except Exception:
            pass

    async def connection_loop(self):
        import websockets
        while self.running:
            try:
                async with websockets.connect(self.server_url, ping_interval=20, ping_timeout=20, max_size=MAX_INLINE_FILE_MB * 1024 * 1024 * 2) as ws:
                    self.websocket = ws
                    self.connected = True
                    await self.send_packet_async({"type": "hello", "time": time.time()})
                    receiver = asyncio.create_task(self.receive_loop(ws))
                    sender = asyncio.create_task(self.sender_loop(ws))
                    done, pending = await asyncio.wait([receiver, sender], return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
            except Exception:
                self.connected = False
                if self.running:
                    time.sleep(3)
            finally:
                self.websocket = None
                self.connected = False

    def remember_packet(self, packet_id: str):
        if not packet_id:
            return
        self.seen_packet_ids.add(packet_id)
        if len(self.seen_packet_ids) > 3000:
            self.seen_packet_ids = set(list(self.seen_packet_ids)[-1000:])

    def prepare_packet(self, packet: dict):
        packet["packet_id"] = packet.get("packet_id") or str(uuid.uuid4())
        packet["client_id"] = self.client_id
        packet["nickname"] = self.nickname
        return packet

    async def send_packet_async(self, packet: dict):
        packet = self.prepare_packet(packet)
        self.remember_packet(packet["packet_id"])
        await self.websocket.send(json.dumps(packet, ensure_ascii=False))

    async def sender_loop(self, ws):
        while self.running:
            packet = await asyncio.to_thread(self.outgoing.get)
            if packet is None:
                break
            try:
                packet = self.prepare_packet(packet)
                self.remember_packet(packet["packet_id"])
                await ws.send(json.dumps(packet, ensure_ascii=False))
            except Exception:
                break

    async def receive_loop(self, ws):
        async for raw in ws:
            try:
                self.handle_packet(json.loads(raw))
            except Exception:
                pass

    def handle_packet(self, packet: dict):
        if packet.get("client_id") == self.client_id:
            return
        packet_id = packet.get("packet_id")
        if packet_id and packet_id in self.seen_packet_ids:
            return
        self.remember_packet(packet_id)
        packet_type = packet.get("type")
        sender_id = packet.get("client_id")
        nickname = packet.get("nickname", "Unknown")
        sender_ip = packet.get("sender_ip", "server")
        if sender_id:
            self.known_peers.add(sender_id)
        if packet_type == "message":
            packet["sender_ip"] = sender_ip
            self.signals.message_received.emit(packet)
        elif packet_type in ("hello", "hello_back", "user_online"):
            self.signals.user_seen.emit(sender_id, nickname, sender_ip)
        elif packet_type in ("goodbye", "user_offline"):
            self.signals.user_left.emit(sender_id, nickname)
            self.known_peers.discard(sender_id)
        elif packet_type == "image":
            self.receive_inline_image(packet)
        elif packet_type == "file":
            self.receive_inline_file(packet)
        elif packet_type == "screen_start":
            self.signals.screen_started.emit(sender_id, nickname, sender_ip)
        elif packet_type == "screen_stop":
            self.signals.screen_stopped.emit(sender_id, nickname)

    def queue_packet(self, packet: dict):
        if self.running:
            self.outgoing.put(packet)

    def announce(self):
        self.queue_packet({"type": "hello", "time": time.time()})

    def connect_to_ip(self, server_url: str):
        self.server_url = server_url.strip() or self.server_url
        self.targets = [self.server_url]
        self.queue_packet(None)
        self.known_peers.clear()
        # sender_loop получит None, текущее соединение закроется,
        # затем connection_loop переподключится уже к новому адресу.

    def goodbye(self):
        self.queue_packet({"type": "goodbye", "time": time.time()})

    def announce_screen_start(self):
        self.queue_packet({"type": "screen_start", "time": time.time(), "screen_port": SCREEN_PORT})

    def announce_screen_stop(self):
        self.queue_packet({"type": "screen_stop", "time": time.time()})

    def send_message(self, text: str):
        self.queue_packet({"type": "message", "text": text, "timestamp": datetime.now().strftime("%H:%M")})

    def safe_filename(self, name: str):
        name = name.replace("\\", "_").replace("/", "_").replace(":", "_")
        name = name.replace("*", "_").replace("?", "_").replace('"', "_")
        name = name.replace("<", "_").replace(">", "_").replace("|", "_")
        return name[:180] or "file"

    def receive_inline_image(self, packet: dict):
        try:
            image_data = base64.b64decode(packet.get("data", ""))
            IMAGES_DIR.mkdir(parents=True, exist_ok=True)
            original_name = packet.get("filename", "image.png")
            ext = Path(original_name).suffix.lower() or ".png"
            if ext not in SUPPORTED_IMAGE_EXTENSIONS:
                ext = ".png"
            path = IMAGES_DIR / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
            path.write_bytes(image_data)
            self.signals.image_received.emit({"nickname": packet.get("nickname", "Unknown"), "timestamp": packet.get("timestamp", datetime.now().strftime("%H:%M")), "path": str(path), "sender_ip": packet.get("sender_ip", "server")})
        except Exception:
            pass

    def receive_inline_file(self, packet: dict):
        try:
            file_data = base64.b64decode(packet.get("data", ""))
            FILES_DIR.mkdir(parents=True, exist_ok=True)
            original_name = self.safe_filename(packet.get("filename", "file"))
            path = FILES_DIR / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}_{original_name}"
            path.write_bytes(file_data)
            self.signals.file_received.emit({"nickname": packet.get("nickname", "Unknown"), "timestamp": packet.get("timestamp", datetime.now().strftime("%H:%M")), "path": str(path), "filename": original_name, "size": len(file_data), "sender_ip": packet.get("sender_ip", "server")})
        except Exception:
            pass

    def send_image(self, image_path: str):
        try:
            image_bytes = Path(image_path).read_bytes()
            if len(image_bytes) > MAX_INLINE_FILE_MB * 1024 * 1024:
                return 0
            self.queue_packet({"type": "image", "image_id": str(uuid.uuid4()), "timestamp": datetime.now().strftime("%H:%M"), "filename": Path(image_path).name, "data": base64.b64encode(image_bytes).decode("ascii")})
            return 1 if self.connected else 0
        except Exception:
            return 0

    def send_file(self, file_path: str):
        try:
            file_bytes = Path(file_path).read_bytes()
            if len(file_bytes) > MAX_INLINE_FILE_MB * 1024 * 1024:
                return 0
            self.queue_packet({"type": "file", "file_id": str(uuid.uuid4()), "timestamp": datetime.now().strftime("%H:%M"), "filename": Path(file_path).name, "size": len(file_bytes), "data": base64.b64encode(file_bytes).decode("ascii")})
            return 1 if self.connected else 0
        except Exception:
            return 0

    def close(self):
        self.running = False
        try:
            self.outgoing.put(None)
        except Exception:
            pass


class ToastNotification(QWidget):
    def __init__(self, title: str, text: str, parent=None):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.Tool |
            Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(320, 92)

        self.setStyleSheet("""
            QWidget#ToastBox {
                background-color: #101624;
                border: 1px solid #26314a;
                border-radius: 18px;
            }
            QLabel#ToastTitle {
                color: #ffffff;
                font-size: 13px;
                font-weight: 800;
            }
            QLabel#ToastText {
                color: #aeb8cc;
                font-size: 12px;
            }
        """)

        box = QFrame(self)
        box.setObjectName("ToastBox")
        box.setGeometry(0, 0, 320, 92)

        layout = QVBoxLayout(box)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(4)

        title_label = QLabel(title)
        title_label.setObjectName("ToastTitle")

        text_label = QLabel(text)
        text_label.setObjectName("ToastText")
        text_label.setWordWrap(True)

        layout.addWidget(title_label)
        layout.addWidget(text_label)

        screen = QApplication.primaryScreen().availableGeometry()
        x = screen.right() - self.width() - 18
        y = screen.bottom() - self.height() - 18
        self.move(x, y)

        QTimer.singleShot(4200, self.close)

class ScreenShareServer:
    def __init__(self):
        self.running = False
        self.server_socket = None
        self.thread = None

    def start(self):
        if self.running:
            return True, None

        if mss is None or Image is None:
            return False, "Для демонстрации экрана нужны библиотеки mss и Pillow. Установи: pip install mss Pillow"

        self.running = True
        self.thread = threading.Thread(target=self.server_loop, daemon=True)
        self.thread.start()
        return True, None

    def stop(self):
        self.running = False
        try:
            if self.server_socket:
                self.server_socket.close()
        except Exception:
            pass

    def server_loop(self):
        self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        try:
            self.server_socket.bind(("", SCREEN_PORT))
            self.server_socket.listen(10)
        except Exception:
            self.running = False
            return

        while self.running:
            try:
                conn, addr = self.server_socket.accept()
                threading.Thread(target=self.client_loop, args=(conn,), daemon=True).start()
            except Exception:
                pass

    def client_loop(self, conn):
        try:
            with mss.mss() as sct:
                monitor = sct.monitors[1]
                fps_delay = 1 / 7

                while self.running:
                    shot = sct.grab(monitor)
                    img = Image.frombytes("RGB", shot.size, shot.rgb)

                    # Ограничиваем размер, чтобы не перегружать LAN/Radmin.
                    img.thumbnail((1280, 720))

                    import io
                    buffer = io.BytesIO()
                    img.save(buffer, format="JPEG", quality=48, optimize=True)
                    frame = buffer.getvalue()

                    conn.sendall(len(frame).to_bytes(8, "big"))
                    conn.sendall(frame)

                    time.sleep(fps_delay)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass


class ScreenViewerSignals(QObject):
    frame_received = pyqtSignal(bytes)
    disconnected = pyqtSignal()


class ScreenViewerWindow(QWidget):
    def __init__(self, nickname: str, ip: str, parent=None):
        super().__init__(parent)
        self.nickname = nickname
        self.ip = ip
        self.running = True
        self.signals = ScreenViewerSignals()
        self.signals.frame_received.connect(self.show_frame)
        self.signals.disconnected.connect(self.on_disconnected)

        self.setWindowTitle(f"Демонстрация — {nickname}")
        self.resize(960, 600)
        self.setMinimumSize(520, 340)
        self.setStyleSheet("""
            QWidget {
                background-color: #080b12;
                color: #edf1f7;
                font-family: Segoe UI;
            }
            QLabel#Title {
                font-size: 16px;
                font-weight: 800;
            }
            QLabel#Status {
                color: #7f899c;
                font-size: 12px;
            }
            QLabel#Screen {
                background-color: #0d111c;
                border: 1px solid #1a2132;
                border-radius: 16px;
            }
            QPushButton {
                background-color: #151c2d;
                border: 1px solid #242d42;
                border-radius: 12px;
                padding: 9px 14px;
                color: #eaf0ff;
                font-weight: 700;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        top = QHBoxLayout()
        title = QLabel(f"Экран: {nickname}")
        title.setObjectName("Title")
        self.status = QLabel(f"Подключение к {ip}:{SCREEN_PORT}...")
        self.status.setObjectName("Status")

        close_btn = QPushButton("Закрыть")
        close_btn.clicked.connect(self.close)

        top.addWidget(title)
        top.addStretch(1)
        top.addWidget(self.status)
        top.addWidget(close_btn)
        layout.addLayout(top)

        self.screen_label = QLabel("Ожидание изображения...")
        self.screen_label.setObjectName("Screen")
        self.screen_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.screen_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout.addWidget(self.screen_label, 1)

        threading.Thread(target=self.receive_loop, daemon=True).start()

    def receive_loop(self):
        try:
            conn = socket.create_connection((self.ip, SCREEN_PORT), timeout=5)
            self.status.setText("Подключено")

            while self.running:
                length_raw = self.recv_exact(conn, 8)
                if not length_raw:
                    break

                length = int.from_bytes(length_raw, "big")
                if length <= 0 or length > 10_000_000:
                    break

                frame = self.recv_exact(conn, length)
                if not frame:
                    break

                self.signals.frame_received.emit(frame)

        except Exception:
            pass
        finally:
            self.signals.disconnected.emit()

    def recv_exact(self, conn, n):
        data = b""
        while len(data) < n and self.running:
            chunk = conn.recv(n - len(data))
            if not chunk:
                return None
            data += chunk
        return data

    def show_frame(self, frame: bytes):
        pixmap = QPixmap()
        pixmap.loadFromData(QByteArray(frame), "JPG")

        if pixmap.isNull():
            return

        scaled = pixmap.scaled(
            self.screen_label.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation
        )
        self.screen_label.setPixmap(scaled)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.screen_label.pixmap():
            pixmap = self.screen_label.pixmap()
            scaled = pixmap.scaled(
                self.screen_label.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation
            )
            self.screen_label.setPixmap(scaled)

    def on_disconnected(self):
        if self.running:
            self.status.setText("Трансляция завершена или недоступна")

    def closeEvent(self, event):
        self.running = False
        event.accept()


class UserRow(QWidget):
    watch_requested = pyqtSignal(str)

    def __init__(self, client_id: str, nickname: str, own=False):
        super().__init__()
        self.client_id = client_id
        self.nickname = nickname
        self.ip = ""
        self.online = True
        self.streaming = False
        self.own = own

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(6)

        self.name_label = QLabel()
        self.name_label.setStyleSheet("color:#edf1f7; font-weight:700;")

        self.watch_btn = QPushButton("Смотреть")
        self.watch_btn.setStyleSheet("""
            QPushButton {
                background-color:#243154;
                border:1px solid #34446f;
                border-radius:10px;
                padding:5px 8px;
                font-size:11px;
            }
            QPushButton:hover {
                background-color:#304170;
            }
        """)
        self.watch_btn.clicked.connect(lambda: self.watch_requested.emit(self.client_id))
        self.watch_btn.hide()

        layout.addWidget(self.name_label, 1)
        layout.addWidget(self.watch_btn)

        self.update_state(nickname=nickname, online=True, streaming=False)

    def update_state(self, nickname=None, ip=None, online=None, streaming=None):
        if nickname is not None:
            self.nickname = nickname
        if ip is not None:
            self.ip = ip
        if online is not None:
            self.online = online
        if streaming is not None:
            self.streaming = streaming

        dot = "🟢" if self.online else "🔴"
        screen = " 📺" if self.streaming else ""
        suffix = " (вы)" if self.own else ""
        self.name_label.setText(f"{dot} {self.nickname}{screen}{suffix}")

        if self.streaming and self.online and not self.own:
            self.watch_btn.show()
        else:
            self.watch_btn.hide()



class ChatWindow(QWidget):
    def __init__(self, nickname: str, server_url: str):
        super().__init__()
        self.nickname = nickname
        self.users = {}
        self.user_items = {}
        self.history = []
        self.image_links = {}
        self.file_links = {}
        self.active_toasts = []
        self.user_rows = {}
        self.screen_server = ScreenShareServer()
        self.viewer_windows = []
        self.is_streaming = False
        self.notifications_enabled = self.load_notification_setting()
        self.tray_icon = None

        self.setAcceptDrops(True)

        self.signals = NetworkSignals()
        self.signals.message_received.connect(self.on_message_received)
        self.signals.image_received.connect(self.on_image_received)
        self.signals.file_received.connect(self.on_file_received)
        self.signals.user_seen.connect(self.on_user_seen)
        self.signals.user_left.connect(self.on_user_left)
        self.signals.screen_started.connect(self.on_screen_started)
        self.signals.screen_stopped.connect(self.on_screen_stopped)

        try:
            self.network = OnlineNetwork(nickname, server_url, self.signals)
        except RuntimeError as e:
            QMessageBox.critical(self, "Ошибка запуска", str(e))
            sys.exit(1)

        self.setup_ui()
        self.load_history()
        self.network.announce()

        self.announce_timer = QTimer(self)
        self.announce_timer.timeout.connect(self.network.announce)
        self.announce_timer.start(5000)

        self.offline_timer = QTimer(self)
        self.offline_timer.timeout.connect(self.check_offline_users)
        self.offline_timer.start(4000)

    def setup_ui(self):
        self.setWindowTitle("Online Chat")
        self.resize(880, 570)
        self.setMinimumSize(740, 470)

        self.setStyleSheet("""
            QWidget {
                background-color: #080b12;
                color: #edf1f7;
                font-family: Segoe UI;
                font-size: 13px;
            }

            QLabel#Title {
                font-size: 20px;
                font-weight: 800;
                color: #ffffff;
            }

            QLabel#Subtitle {
                color: #7f899c;
                font-size: 11px;
            }

            QLabel#SectionTitle {
                color: #aeb8cc;
                font-size: 11px;
                font-weight: 700;
                letter-spacing: 1px;
            }

            QTextBrowser {
                background-color: #0d111c;
                border: 1px solid #1a2132;
                border-radius: 18px;
                padding: 14px;
                color: #edf1f7;
                selection-background-color: #526dff;
            }

            QListWidget {
                background-color: #0d111c;
                border: 1px solid #1a2132;
                border-radius: 18px;
                padding: 8px;
                outline: none;
            }

            QListWidget::item {
                padding: 8px 6px;
                border-radius: 10px;
            }

            QLineEdit {
                background-color: #0d111c;
                border: 1px solid #20283b;
                border-radius: 16px;
                padding: 11px 13px;
                color: #ffffff;
                font-size: 13px;
            }

            QLineEdit:focus {
                border: 1px solid #5f7cff;
                background-color: #101624;
            }

            QPushButton {
                background-color: #151c2d;
                border: 1px solid #242d42;
                border-radius: 15px;
                padding: 10px 14px;
                color: #eaf0ff;
                font-weight: 700;
                font-size: 12px;
            }

            QPushButton:hover {
                background-color: #1b2438;
                border: 1px solid #34425f;
            }

            QPushButton#PrimaryButton {
                background-color: #5f7cff;
                border: 1px solid #6f89ff;
                color: white;
            }

            QPushButton#PrimaryButton:hover {
                background-color: #718bff;
            }

            QPushButton#GhostButton {
                background-color: transparent;
                border: 1px solid #1e2638;
                color: #9aa7bd;
            }

            QPushButton#GhostButton:hover {
                background-color: #111827;
                color: #ffffff;
            }

            QPushButton#DangerButton {
                background-color: transparent;
                border: 1px solid #32202a;
                color: #ff9ca8;
            }

            QPushButton#DangerButton:hover {
                background-color: #1e1017;
                border: 1px solid #553040;
            }
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(1)

        title = QLabel("Online Chat")
        title.setObjectName("Title")

        subtitle = QLabel(f"{self.nickname} · онлайн-чат · сервер {self.network.server_url}")
        subtitle.setObjectName("Subtitle")

        title_box.addWidget(title)
        title_box.addWidget(subtitle)

        self.clear_btn = QPushButton("Очистить")
        self.clear_btn.setObjectName("DangerButton")
        self.clear_btn.clicked.connect(self.clear_chat)

        top.addLayout(title_box, 1)
        top.addWidget(self.clear_btn)
        root.addLayout(top)

        body = QHBoxLayout()
        body.setSpacing(10)

        left = QVBoxLayout()
        left.setSpacing(10)

        self.chat = QTextBrowser()
        self.chat.setOpenExternalLinks(False)
        self.chat.setOpenLinks(False)
        self.chat.anchorClicked.connect(self.open_chat_link)
        self.chat.setPlaceholderText("Перетащи изображение сюда, вставь через Ctrl+V или напиши сообщение.")
        left.addWidget(self.chat, 1)

        input_row = QHBoxLayout()
        input_row.setSpacing(8)

        self.input = PasteLineEdit()
        self.input.setPlaceholderText("Сообщение или Ctrl+V для картинки…")
        self.input.returnPressed.connect(self.send_current_message)
        self.input.image_pasted.connect(self.handle_paste_image)

        self.file_btn = QPushButton("Фото")
        self.file_btn.setObjectName("GhostButton")
        self.file_btn.clicked.connect(self.choose_image)

        self.any_file_btn = QPushButton("Файл")
        self.any_file_btn.setObjectName("GhostButton")
        self.any_file_btn.clicked.connect(self.choose_any_file)

        self.send_btn = QPushButton("Отправить")
        self.send_btn.setObjectName("PrimaryButton")
        self.send_btn.clicked.connect(self.send_current_message)

        input_row.addWidget(self.input, 1)
        input_row.addWidget(self.file_btn)
        input_row.addWidget(self.any_file_btn)
        input_row.addWidget(self.send_btn)

        left.addLayout(input_row)
        body.addLayout(left, 3)

        side = QVBoxLayout()
        side.setSpacing(8)

        online_label = QLabel("ОНЛАЙН")
        online_label.setObjectName("SectionTitle")

        self.online_box = QVBoxLayout()
        self.online_box.setSpacing(4)

        self.online_frame = QFrame()
        self.online_frame.setStyleSheet("""
            QFrame {
                background-color: #0d111c;
                border: 1px solid #1a2132;
                border-radius: 18px;
            }
        """)
        self.online_frame.setLayout(self.online_box)

        self.add_or_update_user_row("self", self.nickname, "", True, False, own=True)

        connect_label = QLabel("ПОДКЛЮЧЕНИЕ")
        connect_label.setObjectName("SectionTitle")

        self.ip_input = QLineEdit()
        self.ip_input.setPlaceholderText("ws://127.0.0.1:8000 или wss://домен")

        self.connect_btn = QPushButton("Сменить сервер")
        self.connect_btn.setObjectName("PrimaryButton")
        self.connect_btn.clicked.connect(self.connect_ip)

        self.scan_btn = QPushButton("Обновить")
        self.scan_btn.setObjectName("GhostButton")
        self.scan_btn.clicked.connect(self.rescan)

        side.addWidget(online_label)
        side.addWidget(self.online_frame, 1)

        self.notify_btn = QPushButton("Уведомления: Вкл" if self.notifications_enabled else "Уведомления: Выкл")
        self.notify_btn.setObjectName("GhostButton")
        self.notify_btn.clicked.connect(self.toggle_notifications)
        side.addWidget(self.notify_btn)

        self.stream_btn = QPushButton("Демонстрация")
        self.stream_btn.setObjectName("GhostButton")
        self.stream_btn.clicked.connect(self.toggle_screen_share)
        side.addWidget(self.stream_btn)

        side.addWidget(connect_label)
        side.addWidget(self.ip_input)
        side.addWidget(self.connect_btn)
        side.addWidget(self.scan_btn)

        body.addLayout(side, 1)
        root.addLayout(body, 1)

        self.net_label = QLabel(f"Сервер: {self.network.server_url}")
        self.net_label.setObjectName("Subtitle")
        self.net_label.setWordWrap(True)
        root.addWidget(self.net_label)

    def dragEnterEvent(self, event):
        try:
            if event.mimeData().hasUrls():
                for url in event.mimeData().urls():
                    path = Path(url.toLocalFile())
                    if path.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS:
                        event.acceptProposedAction()
                        return
        except Exception:
            pass
        event.ignore()

    def dropEvent(self, event):
        try:
            if not event.mimeData().hasUrls():
                return

            for url in event.mimeData().urls():
                path = Path(url.toLocalFile())
                if path.exists() and path.is_file():
                    if path.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS:
                        self.send_image_file(str(path))
                    else:
                        self.send_any_file(str(path))
                    return

            QMessageBox.information(self, "Файл не найден", "Не удалось определить файл для отправки.")
        except Exception as e:
            QMessageBox.warning(self, "Ошибка", f"Не удалось отправить файл: {e}")

    def handle_paste_image(self):
        try:
            clipboard = QApplication.clipboard()
            mime = clipboard.mimeData()

            # Файл картинки, скопированный с рабочего стола/из проводника.
            if mime.hasUrls():
                for url in mime.urls():
                    path = Path(url.toLocalFile())
                    if path.exists() and path.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS:
                        self.send_image_file(str(path))
                        return

            # Само изображение, скопированное из браузера/редактора/скриншота.
            image = clipboard.image()
            if image and not image.isNull():
                IMAGES_DIR.mkdir(parents=True, exist_ok=True)
                filename = f"clipboard_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.png"
                path = IMAGES_DIR / filename

                max_width = 1600
                if image.width() > max_width:
                    image = image.scaledToWidth(max_width, Qt.TransformationMode.SmoothTransformation)

                image.save(str(path), "PNG")
                self.send_image_file(str(path))
                return

            QMessageBox.information(self, "Нет изображения", "В буфере обмена нет изображения или файла-картинки.")
        except Exception as e:
            QMessageBox.warning(self, "Ошибка вставки", f"Не удалось вставить изображение: {e}")

    def choose_image(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Выбрать изображение",
            str(Path.home()),
            "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif)"
        )

        if file_path:
            self.send_image_file(file_path)

    def choose_any_file(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Выбрать файл",
            str(Path.home()),
            "Все файлы (*.*)"
        )

        if file_path:
            self.send_any_file(file_path)

    def format_size(self, size: int):
        try:
            size = int(size)
            units = ["Б", "КБ", "МБ", "ГБ"]
            value = float(size)
            for unit in units:
                if value < 1024 or unit == units[-1]:
                    if unit == "Б":
                        return f"{int(value)} {unit}"
                    return f"{value:.1f} {unit}"
                value /= 1024
        except Exception:
            return ""

    def send_any_file(self, file_path: str):
        try:
            path = Path(file_path)

            if not path.exists() or not path.is_file():
                QMessageBox.warning(self, "Ошибка", "Выбранный файл не найден.")
                return

            FILES_DIR.mkdir(parents=True, exist_ok=True)
            safe_name = path.name.replace("\\", "_").replace("/", "_")
            local_copy = FILES_DIR / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}_{safe_name}"

            try:
                if path.resolve() != local_copy.resolve():
                    shutil.copy2(path, local_copy)
            except Exception:
                local_copy = path

            timestamp = datetime.now().strftime("%H:%M")
            sent_count = self.network.send_file(str(path))
            size = path.stat().st_size

            self.add_file_line(self.nickname, str(local_copy), path.name, size, timestamp, own=True)
            self.save_history_item({
                "type": "file",
                "nickname": self.nickname,
                "path": str(local_copy),
                "filename": path.name,
                "size": size,
                "timestamp": timestamp
            })

            if sent_count == 0:
                self.chat.append('<div style="color:#ffb86b;">Файл сохранён локально, но не отправился. Возможно, TCP-порт заблокирован firewall.</div>')
        except Exception as e:
            QMessageBox.warning(self, "Ошибка файла", f"Не удалось отправить файл: {e}")

    def send_image_file(self, image_path: str):
        try:
            path = Path(image_path)

            if not path.exists() or path.suffix.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
                QMessageBox.warning(self, "Ошибка", "Выбранный файл не является поддерживаемым изображением.")
                return

            IMAGES_DIR.mkdir(parents=True, exist_ok=True)
            local_copy = IMAGES_DIR / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{path.suffix.lower()}"

            try:
                if path.resolve() != local_copy.resolve():
                    shutil.copy2(path, local_copy)
            except Exception:
                local_copy = path

            timestamp = datetime.now().strftime("%H:%M")
            sent_count = self.network.send_image(str(path))

            self.add_image_line(self.nickname, str(local_copy), timestamp, own=True)
            self.save_history_item({
                "type": "image",
                "nickname": self.nickname,
                "path": str(local_copy),
                "timestamp": timestamp
            })

            if sent_count == 0:
                self.chat.append('<div style="color:#ffb86b;">Картинка сохранена локально, но не отправилась. Возможно, TCP-порт заблокирован firewall.</div>')
        except Exception as e:
            QMessageBox.warning(self, "Ошибка изображения", f"Не удалось отправить изображение: {e}")

    def open_chat_link(self, url: QUrl):
        try:
            link = url.toString()

            if link.startswith("image://"):
                image_id = link.replace("image://", "")
                path = self.image_links.get(image_id)
                if path and Path(path).exists():
                    dialog = ImagePreviewDialog(path, self)
                    dialog.exec()
                else:
                    QMessageBox.warning(self, "Файл не найден", "Изображение больше не найдено на этом компьютере.")
                return

            if link.startswith("filedownload://"):
                file_id = link.replace("filedownload://", "")
                info = self.file_links.get(file_id)

                if not info:
                    QMessageBox.warning(self, "Файл не найден", "Файл больше не найден в истории этого компьютера.")
                    return

                src = Path(info.get("path", ""))
                if not src.exists():
                    QMessageBox.warning(self, "Файл не найден", "Файл больше не найден на этом компьютере.")
                    return

                suggested = info.get("filename") or src.name
                save_path, _ = QFileDialog.getSaveFileName(self, "Сохранить файл", str(Path.home() / "Downloads" / suggested), "Все файлы (*.*)")

                if save_path:
                    shutil.copy2(src, save_path)
                    QMessageBox.information(self, "Готово", "Файл сохранён.")
                return

        except Exception as e:
            QMessageBox.warning(self, "Ошибка", f"Не удалось открыть элемент: {e}")

    def clear_chat(self):
        confirm = QMessageBox.question(
            self,
            "Очистить чат?",
            "Очистить историю чата только на этом компьютере? Список пользователей не изменится.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )

        if confirm != QMessageBox.StandardButton.Yes:
            return

        # Очищаем только сообщения и локальные ссылки на вложения.
        # Онлайн-список, self.users и self.user_rows не трогаем, иначе появляются дубли.
        self.history = []
        self.image_links = {}
        self.file_links = {}
        self.chat.clear()
        self.chat.append('<div style="color:#8a96ad;">Чат очищен локально</div>')

        try:
            HISTORY_FILE.write_text("[]", encoding="utf-8")
        except Exception:
            pass

    def rescan(self):
        self.network.announce()
        self.net_label.setText(f"Сервер: {self.network.server_url}")
        self.chat.append('<div style="color:#8a96ad;">Отправлен hello-пакет на сервер...</div>')

    def connect_ip(self):
        server_url = self.ip_input.text().strip()
        if not server_url:
            return
        if not (server_url.startswith("ws://") or server_url.startswith("wss://")):
            QMessageBox.warning(self, "Неверный адрес", "Адрес сервера должен начинаться с ws:// или wss://")
            return
        self.network.connect_to_ip(server_url)
        self.net_label.setText(f"Сервер: {self.network.server_url}")
        self.chat.append(f'<div style="color:#8a96ad;">Переключаюсь на сервер {escape_html(server_url)}...</div>')


    def add_chat_line(self, nickname: str, text: str, timestamp: str = None, own=False):
        timestamp = timestamp or datetime.now().strftime("%H:%M")
        safe_name = escape_html(nickname)
        safe_text = escape_html(text)

        msg_color = "#9fb6ff" if own else "#edf1f7"
        name_color = "#7b93ff" if own else "#78e0b5"

        html = f"""
        <div style="margin:0 0 10px 0;">
            <span style="color:{name_color}; font-weight:800;">{safe_name}</span>
            <span style="color:#657086; font-size:11px;"> {timestamp}</span><br>
            <span style="color:{msg_color}; line-height:1.35;">{safe_text}</span>
        </div>
        """
        self.chat.append(html)

    def add_image_line(self, nickname: str, image_path: str, timestamp: str = None, own=False):
        timestamp = timestamp or datetime.now().strftime("%H:%M")
        safe_name = escape_html(nickname)
        image_id = uuid.uuid4().hex
        self.image_links[image_id] = image_path

        name_color = "#7b93ff" if own else "#78e0b5"
        uri = file_uri(image_path)

        html = f"""
        <div style="margin:0 0 12px 0;">
            <span style="color:{name_color}; font-weight:800;">{safe_name}</span>
            <span style="color:#657086; font-size:11px;"> {timestamp}</span><br>
            <a href="image://{image_id}">
                <img src="{uri}" width="300" style="border-radius:14px; margin-top:7px;">
            </a>
            <div style="color:#657086; font-size:11px; margin-top:3px;">Нажми на изображение, чтобы увеличить</div>
        </div>
        """
        self.chat.append(html)

    def add_file_line(self, nickname: str, file_path: str, filename: str, size: int = 0, timestamp: str = None, own=False):
        timestamp = timestamp or datetime.now().strftime("%H:%M")
        safe_name = escape_html(nickname)
        safe_filename = escape_html(filename or Path(file_path).name)
        file_id = uuid.uuid4().hex

        self.file_links[file_id] = {
            "path": file_path,
            "filename": filename or Path(file_path).name,
            "size": size
        }

        name_color = "#7b93ff" if own else "#78e0b5"
        size_text = self.format_size(size)

        html = f"""
        <div style="margin:0 0 12px 0;">
            <span style="color:{name_color}; font-weight:800;">{safe_name}</span>
            <span style="color:#657086; font-size:11px;"> {timestamp}</span><br>
            <div style="background:#101624; border:1px solid #26314a; border-radius:14px; padding:10px; margin-top:6px;">
                <span style="font-weight:800; color:#edf1f7;">📎 {safe_filename}</span><br>
                <span style="color:#7f899c; font-size:11px;">{size_text}</span><br>
                <a href="filedownload://{file_id}" style="color:#8fa2ff; text-decoration:none;">Скачать</a>
            </div>
        </div>
        """
        self.chat.append(html)

    def send_current_message(self):
        try:
            text = self.input.text().strip()
            if not text:
                return

            self.input.clear()
            timestamp = datetime.now().strftime("%H:%M")

            self.network.send_message(text)
            self.add_chat_line(self.nickname, text, timestamp, own=True)
            self.save_history_item({"type": "text", "nickname": self.nickname, "text": text, "timestamp": timestamp})
        except Exception as e:
            QMessageBox.warning(self, "Ошибка отправки", f"Не удалось отправить сообщение: {e}")

    def on_message_received(self, packet: dict):
        nickname = packet.get("nickname", "Unknown")
        text = packet.get("text", "")
        timestamp = packet.get("timestamp", datetime.now().strftime("%H:%M"))

        self.add_chat_line(nickname, text, timestamp)
        self.save_history_item({"type": "text", "nickname": nickname, "text": text, "timestamp": timestamp})
        preview = text if len(text) <= 90 else text[:87] + "..."
        self.show_notification(f"Новое сообщение от {nickname}", preview)

    def on_image_received(self, packet: dict):
        nickname = packet.get("nickname", "Unknown")
        path = packet.get("path", "")
        timestamp = packet.get("timestamp", datetime.now().strftime("%H:%M"))

        self.add_image_line(nickname, path, timestamp)
        self.save_history_item({"type": "image", "nickname": nickname, "path": path, "timestamp": timestamp})
        self.show_notification(f"Новое изображение от {nickname}", "Пользователь отправил изображение")

    def add_or_update_user_row(self, client_id: str, nickname: str, ip: str = "", online=True, streaming=False, own=False):
        row = self.user_rows.get(client_id)

        # Важно: после очистки чата нельзя пересоздавать список пользователей.
        # Но если виджет был удалён Qt-ом по другой причине, аккуратно создаём его заново.
        try:
            row_alive = row is not None and row.parent() is not None
        except RuntimeError:
            row_alive = False

        if not row_alive:
            row = UserRow(client_id, nickname, own=own)
            row.watch_requested.connect(self.open_screen_viewer)
            self.user_rows[client_id] = row
            self.online_box.addWidget(row)

        row.update_state(nickname=nickname, ip=ip, online=online, streaming=streaming)
        return row

    def on_file_received(self, packet: dict):
        nickname = packet.get("nickname", "Unknown")
        path = packet.get("path", "")
        filename = packet.get("filename", Path(path).name)
        size = packet.get("size", 0)
        timestamp = packet.get("timestamp", datetime.now().strftime("%H:%M"))

        self.add_file_line(nickname, path, filename, size, timestamp)
        self.save_history_item({
            "type": "file",
            "nickname": nickname,
            "path": path,
            "filename": filename,
            "size": size,
            "timestamp": timestamp
        })
        self.show_notification(f"Новый файл от {nickname}", filename)

    def on_user_seen(self, client_id: str, nickname: str, sender_ip: str):
        if not client_id:
            return

        now = time.time()

        if client_id not in self.users:
            self.users[client_id] = {
                "nickname": nickname,
                "ip": sender_ip,
                "online": True,
                "last_seen": now,
                "streaming": False
            }

            self.add_or_update_user_row(client_id, nickname, sender_ip, True, False)
            self.chat.append(f'<div style="color:#8a96ad; margin:8px 0;">{escape_html(nickname)} появился в сети ({sender_ip})</div>')
            return

        user = self.users[client_id]
        was_online = user.get("online", False)

        user["nickname"] = nickname
        user["ip"] = sender_ip
        user["online"] = True
        user["last_seen"] = now

        self.add_or_update_user_row(client_id, nickname, sender_ip, True, user.get("streaming", False))

        if not was_online:
            self.chat.append(f'<div style="color:#8a96ad; margin:8px 0;">{escape_html(nickname)} снова в сети ({sender_ip})</div>')

    def remove_user_from_list(self, client_id: str):
        user = self.users.pop(client_id, None)

        row = self.user_rows.pop(client_id, None)
        if row:
            try:
                row.setParent(None)
                row.deleteLater()
            except Exception:
                pass

        return user

    def on_user_left(self, client_id: str, nickname: str):
        if not client_id:
            return

        user = self.remove_user_from_list(client_id)
        shown_name = user.get("nickname", nickname) if user else nickname
        self.chat.append(f'<div style="color:#b55a5a; margin:8px 0;">{escape_html(shown_name)} вышел из сети</div>')

    def mark_user_offline(self, client_id: str, reason: str = "не отвечает"):
        user = self.remove_user_from_list(client_id)
        if not user:
            return

        nickname = user.get("nickname", "Unknown")
        self.chat.append(f'<div style="color:#b55a5a; margin:8px 0;">{escape_html(nickname)} {reason}</div>')

    def check_offline_users(self):
        now = time.time()
        for client_id, user in list(self.users.items()):
            if user.get("online", False) and now - user.get("last_seen", 0) > 16:
                self.mark_user_offline(client_id, reason="не отвечает")

    def load_notification_setting(self):
        try:
            if SETTINGS_FILE.exists():
                data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                return bool(data.get("notifications_enabled", False))
        except Exception:
            pass
        return False

    def save_notification_setting(self):
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            data = {"notifications_enabled": self.notifications_enabled}
            SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def toggle_notifications(self):
        self.notifications_enabled = not self.notifications_enabled
        self.save_notification_setting()
        self.notify_btn.setText("Уведомления: Вкл" if self.notifications_enabled else "Уведомления: Выкл")

        if self.notifications_enabled:
            self.show_notification("LAN Chat", "Уведомления включены")
        else:
            self.chat.append('<div style="color:#8a96ad;">Уведомления выключены</div>')

    def show_notification(self, title: str, text: str):
        if not self.notifications_enabled:
            return

        try:
            toast = ToastNotification(title, text, self)
            self.active_toasts.append(toast)

            # Если несколько уведомлений подряд — поднимаем новые выше.
            screen = QApplication.primaryScreen().availableGeometry()
            visible = [t for t in self.active_toasts if t.isVisible()]
            offset = len(visible) * 102
            toast.move(screen.right() - toast.width() - 18, screen.bottom() - toast.height() - 18 - offset)

            toast.destroyed.connect(lambda: self.cleanup_toasts())
            toast.show()
        except Exception:
            pass

    def cleanup_toasts(self):
        self.active_toasts = [t for t in self.active_toasts if t and t.isVisible()]

    def toggle_screen_share(self):
        if self.is_streaming:
            self.stop_screen_share()
        else:
            self.start_screen_share()

    def start_screen_share(self):
        ok, error = self.screen_server.start()
        if not ok:
            QMessageBox.warning(self, "Демонстрация недоступна", error or "Не удалось запустить демонстрацию.")
            return

        self.is_streaming = True
        self.stream_btn.setText("Остановить")
        self.add_or_update_user_row("self", self.nickname, "", True, True, own=True)
        self.network.announce_screen_start()
        self.chat.append('<div style="color:#8a96ad;">Вы начали демонстрацию экрана</div>')

    def stop_screen_share(self):
        self.screen_server.stop()
        self.is_streaming = False
        self.notifications_enabled = self.load_notification_setting()
        self.tray_icon = None
        self.stream_btn.setText("Демонстрация")
        self.add_or_update_user_row("self", self.nickname, "", True, False, own=True)
        self.network.announce_screen_stop()
        self.chat.append('<div style="color:#8a96ad;">Вы остановили демонстрацию экрана</div>')

    def on_screen_started(self, client_id: str, nickname: str, sender_ip: str):
        if not client_id:
            return

        user = self.users.get(client_id)
        if not user:
            self.users[client_id] = {
                "nickname": nickname,
                "ip": sender_ip,
                "online": True,
                "last_seen": time.time(),
                "streaming": True
            }
        else:
            user["nickname"] = nickname
            user["ip"] = sender_ip
            user["online"] = True
            user["last_seen"] = time.time()
            user["streaming"] = True

        self.add_or_update_user_row(client_id, nickname, sender_ip, True, True)
        self.chat.append(f'<div style="color:#8a96ad;">{escape_html(nickname)} начал демонстрацию экрана</div>')
        self.show_notification("Демонстрация экрана", f"{nickname} начал демонстрацию")

    def on_screen_stopped(self, client_id: str, nickname: str):
        user = self.users.get(client_id)
        if user:
            user["streaming"] = False
            self.add_or_update_user_row(client_id, user.get("nickname", nickname), user.get("ip", ""), user.get("online", True), False)

        self.chat.append(f'<div style="color:#8a96ad;">{escape_html(nickname)} остановил демонстрацию экрана</div>')

    def open_screen_viewer(self, client_id: str):
        user = self.users.get(client_id)
        if not user:
            return

        ip = user.get("ip")
        nickname = user.get("nickname", "Unknown")

        if not ip:
            QMessageBox.warning(self, "Нет IP", "Не удалось определить IP пользователя.")
            return

        viewer = ScreenViewerWindow(nickname, ip, self)
        self.viewer_windows.append(viewer)
        viewer.show()

    def load_history(self):
        APP_DIR.mkdir(parents=True, exist_ok=True)

        if not HISTORY_FILE.exists():
            return

        try:
            self.history = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            for item in self.history[-80:]:
                if item.get("type") == "image" and item.get("path"):
                    if Path(item["path"]).exists():
                        self.add_image_line(item.get("nickname", "Unknown"), item.get("path"), item.get("timestamp", ""), own=item.get("nickname") == self.nickname)
                elif item.get("type") == "file" and item.get("path"):
                    if Path(item["path"]).exists():
                        self.add_file_line(
                            item.get("nickname", "Unknown"),
                            item.get("path"),
                            item.get("filename", Path(item.get("path")).name),
                            item.get("size", 0),
                            item.get("timestamp", ""),
                            own=item.get("nickname") == self.nickname
                        )
                else:
                    self.add_chat_line(item.get("nickname", "Unknown"), item.get("text", ""), item.get("timestamp", ""), own=item.get("nickname") == self.nickname)
        except Exception:
            self.history = []

    def save_history_item(self, item: dict):
        item["date"] = datetime.now().strftime("%Y-%m-%d")
        self.history.append(item)

        APP_DIR.mkdir(parents=True, exist_ok=True)
        HISTORY_FILE.write_text(json.dumps(self.history[-1000:], ensure_ascii=False, indent=2), encoding="utf-8")

    def closeEvent(self, event):
        try:
            if self.is_streaming:
                self.screen_server.stop()
                self.network.announce_screen_stop()

            self.network.goodbye()
            time.sleep(0.08)

        except Exception:
            pass

        self.network.close()
        event.accept()


def ask_nickname():
    nickname, ok = QInputDialog.getText(None, "Online Chat", "Введите ваше имя в чате:")

    if not ok or not nickname.strip():
        nickname = f"User-{os.getpid()}"

    return nickname.strip()


def load_saved_server_url():
    try:
        if SETTINGS_FILE.exists():
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            return data.get("server_url", DEFAULT_SERVER_URL)
    except Exception:
        pass
    return DEFAULT_SERVER_URL


def save_server_url(server_url: str):
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        data = {}
        if SETTINGS_FILE.exists():
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        data["server_url"] = server_url
        SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def ask_server_url():
    default = load_saved_server_url()
    server_url, ok = QInputDialog.getText(None, "Online Chat", "Адрес WebSocket-сервера:", text=default)
    if not ok or not server_url.strip():
        server_url = default
    server_url = server_url.strip()
    save_server_url(server_url)
    return server_url


def main():
    app = QApplication(sys.argv)
    app.setFont(QFont("Segoe UI", 10))

    nickname = ask_nickname()
    server_url = ask_server_url()
    window = ChatWindow(nickname, server_url)
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()