"""
RMIS Update Mirror — локальный кеширующий прокси-сервер обновлений РМИС.

Программа разворачивается внутри здания медучреждения и подменяет собой
областной сервер обновлений РМИС для рабочих станций врачей. Ночью, когда
сеть свободна, программа заранее скачивает свежее обновление с областного
сервера, а утром — когда врачи включают компьютеры и запускают обновление
РМИС — быстро раздаёт его из локального кеша, не нагружая канал в область.

Возможности:
  * Прозрачное проксирование запросов /checkupdates и /getupdatefrom.
  * Кеширование скачанных обновлений на диск (папка updates_cache).
  * Фоновая догрузка новых версий по расписанию.
  * Графический интерфейс: статус областного сервера, актуальная версия,
    живой лог запросов с IP-адресами рабочих станций.

Автор: Илья Мохов, Городская больница №2 г. Ульяновск, отдел АСУ.
Лицензия: MIT (см. файл LICENSE).
"""

import io
import json
import logging
import os
import queue
import re
import socket
import sys
import threading
import time
import tkinter as tk
import webbrowser
import zipfile
from datetime import datetime
from logging.handlers import RotatingFileHandler
from tkinter import filedialog, messagebox, scrolledtext

import requests
from flask import Flask, Response, request, send_file

APP_NAME = "RMIS Update Mirror"
APP_VERSION = "2.0"
APP_AUTHOR = "Илья Мохов, Городская больница №2 г. Ульяновск, отдел АСУ"

# XML-ответ областного сервера на запрос /checkupdates.
XML_BOOLEAN = '<boolean xmlns="http://schemas.microsoft.com/2003/10/Serialization/">{value}</boolean>'

# Шаблон файла настроек обновлений РМИС (Vitacard). Подставляется адрес этого ПК.
RMIS_CONFIG_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <appSettings>
    <add key="UpdateMutexName" value="B0587FAE-7CBE-40c6-8514-8CC9AEC2AD37"/>
    <add key="AppFolder" value=".."/>
    <add key="AppExecutable" value="AKUZ.UserArm.exe"/>
    <add key="TempFolder" value="Temp"/>
    <!-- <add key="ServerUri" value="tcp://192.168.100.3:32768/AKUZUpdate.rem"/> -->
    <add key="DefaultCulture" value="ru-RU"/>
    <!--Адрес сервера обновлений, для работы по http-->
    <add key="ServerAddress" value="http://{ip}:{port}"/>
  </appSettings>
</configuration>
"""

# Имя файла настроек обновлений по умолчанию.
RMIS_CONFIG_FILENAME = "AKUZ.UpdateUtility.exe.config"


# --------------------------------------------------------------------------- #
#   Пути и конфигурация
# --------------------------------------------------------------------------- #

def get_application_path() -> str:
    """Каталог, рядом с которым лежат данные (работает и для .py, и для .exe)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(name: str) -> str:
    """Путь к упакованному ресурсу (в frozen-режиме — во временной папке PyInstaller)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def get_primary_ip() -> str | None:
    """Адрес интерфейса, через который есть маршрут к областному серверу.

    Именно в этой подсети работают рабочие станции врачей, поэтому такой адрес —
    самый правильный. UDP-сокет ничего не отправляет, только выбирает исходящий IP.
    """
    host = MAIN_SERVER_URL.split("//", 1)[-1].split(":", 1)[0].split("/", 1)[0]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((host or "8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith("127."):
            return ip
    except socket.error:
        pass
    return None


def get_local_ips() -> list[str]:
    """Список IPv4-адресов этого ПК в локальной сети (без loopback)."""
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except socket.error:
        pass
    primary = get_primary_ip()
    if primary:
        ips.add(primary)
    return sorted(ip for ip in ips if not ip.startswith("127."))


def _ip_rank(ip: str) -> int:
    """Приоритет адреса (чем меньше — тем лучше). 192.168.* важнее 10.62.*."""
    if ip.startswith("192.168.56."):
        return 90  # виртуальный адаптер VirtualBox — в самый конец
    if ip.startswith("192.168."):
        return 0
    if ip.startswith("10.62."):
        return 1
    if ip.startswith("10."):
        return 2
    if ip.startswith("172."):
        return 3
    return 4


def pick_best_ip(ips: list[str]) -> str:
    """Выбирает адрес для рабочих станций.

    Приоритет: 192.168.* → 10.62.* → 10.* → 172.* → прочие. Виртуальные адаптеры
    (VirtualBox 192.168.56.*) отодвигаются в конец. Среди адресов одного ранга
    предпочитается интерфейс с маршрутом к областному серверу.
    """
    primary = get_primary_ip()
    candidates = [ip for ip in {*ips, primary} if ip and not ip.startswith("127.")]
    if not candidates:
        return "127.0.0.1"
    # Сортируем: сначала по рангу, затем маршрутный адрес вперёд, затем по значению.
    candidates.sort(key=lambda ip: (_ip_rank(ip), 0 if ip == primary else 1, ip))
    return candidates[0]


def find_vitacard_update_dir() -> str | None:
    """Пытается найти папку …\\Vitacard\\Update для подсказки при сохранении конфига."""
    roots = [
        os.environ.get("SystemDrive", "C:") + os.sep,
        "D:" + os.sep,
        os.path.join(os.path.expanduser("~"), "Desktop"),
        os.path.expanduser("~"),
    ]
    for root in roots:
        candidate = os.path.join(root, "Vitacard", "Update")
        if os.path.isdir(candidate):
            return candidate
    return None


BASE_DIR = get_application_path()

STORAGE_DIR = os.path.join(BASE_DIR, "updates_cache")
STATE_FILE = os.path.join(BASE_DIR, "mirror_state.txt")
LOG_FILE = os.path.join(BASE_DIR, "access.log")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")

# Значения по умолчанию. При первом запуске записываются в config.json,
# чтобы администратор мог поменять адрес сервера/порт без правки кода.
DEFAULT_CONFIG = {
    "main_server_url": "http://192.168.100.3:32768",
    "local_port": 32768,
    "poll_interval_sec": 1800,        # как часто фоновый воркер тянет обновление (30 мин)
    "health_check_interval_sec": 60,  # как часто проверяем, жив ли областной сервер
    "default_start_version": "4.489.5",
    "appname": "AKUZ",
    "blocked_versions": ["0.0", "0.0.0.0"],
    "upstream_timeout_sec": 10,
    "download_timeout_sec": 600,
}


def load_config() -> dict:
    """Читает config.json, дополняя недостающие ключи значениями по умолчанию."""
    config = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                user_config = json.load(f)
            if isinstance(user_config, dict):
                config.update({k: v for k, v in user_config.items() if k in DEFAULT_CONFIG})
        except (OSError, ValueError) as exc:
            print(f"[!] Не удалось прочитать config.json ({exc}), использую значения по умолчанию.")
    else:
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=4)
        except OSError as exc:
            print(f"[!] Не удалось создать config.json: {exc}")
    return config


CONFIG = load_config()

MAIN_SERVER_URL = CONFIG["main_server_url"].rstrip("/")
LOCAL_PORT = int(CONFIG["local_port"])
POLL_INTERVAL = int(CONFIG["poll_interval_sec"])
HEALTH_CHECK_INTERVAL = int(CONFIG["health_check_interval_sec"])
DEFAULT_START_VERSION = CONFIG["default_start_version"]
APPNAME = CONFIG["appname"]
BLOCKED_VERSIONS = set(CONFIG["blocked_versions"])
UPSTREAM_TIMEOUT = int(CONFIG["upstream_timeout_sec"])
DOWNLOAD_TIMEOUT = int(CONFIG["download_timeout_sec"])

os.makedirs(STORAGE_DIR, exist_ok=True)


# --------------------------------------------------------------------------- #
#   Общее состояние (потокобезопасно) — читается из GUI, пишется из воркеров
# --------------------------------------------------------------------------- #

class AppState:
    """Разделяемое между потоками состояние приложения."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.upstream_online: bool | None = None   # None — ещё не проверяли
        self.last_upstream_check: datetime | None = None
        self.latest_version: str = DEFAULT_START_VERSION
        self.requests_total = 0
        self.cache_hits = 0
        self.downloads = 0
        self.last_client_ip: str | None = None

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "upstream_online": self.upstream_online,
                "last_upstream_check": self.last_upstream_check,
                "latest_version": self.latest_version,
                "requests_total": self.requests_total,
                "cache_hits": self.cache_hits,
                "downloads": self.downloads,
                "last_client_ip": self.last_client_ip,
            }

    def set_upstream(self, online: bool) -> None:
        with self._lock:
            self.upstream_online = online
            self.last_upstream_check = datetime.now()

    def set_latest_version(self, version: str) -> None:
        with self._lock:
            self.latest_version = version

    def note_request(self, client_ip: str) -> None:
        with self._lock:
            self.requests_total += 1
            self.last_client_ip = client_ip

    def note_cache_hit(self) -> None:
        with self._lock:
            self.cache_hits += 1

    def note_download(self) -> None:
        with self._lock:
            self.downloads += 1


STATE = AppState()


# --------------------------------------------------------------------------- #
#   Логирование: файл (с ротацией) + очередь для GUI
# --------------------------------------------------------------------------- #

# Очередь, куда попадают строки лога для отображения в окне программы.
GUI_LOG_QUEUE: "queue.Queue[tuple[str, str]]" = queue.Queue(maxsize=2000)


class GuiLogHandler(logging.Handler):
    """Складывает записи лога в очередь для чтения графическим интерфейсом."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            GUI_LOG_QUEUE.put_nowait((record.levelname, self.format(record)))
        except queue.Full:
            pass  # если GUI не успевает — молча отбрасываем, чтобы не блокировать сервер


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("rmis_mirror")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    fmt_file = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    fmt_gui = logging.Formatter("%(asctime)s  %(message)s", datefmt="%H:%M:%S")

    file_handler = RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt_file)
    logger.addHandler(file_handler)

    gui_handler = GuiLogHandler()
    gui_handler.setFormatter(fmt_gui)
    logger.addHandler(gui_handler)

    # При запуске как обычный скрипт дублируем лог в консоль.
    if not getattr(sys, "frozen", False):
        console = logging.StreamHandler()
        console.setFormatter(fmt_gui)
        logger.addHandler(console)

    # Заглушаем стандартный шумный лог werkzeug — свой ведём сами.
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    return logger


LOG = setup_logging()


# --------------------------------------------------------------------------- #
#   Работа с состоянием версии и кешем на диске
# --------------------------------------------------------------------------- #

def get_last_known_version() -> str:
    """Последняя версия, до которой у нас есть цепочка обновлений."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                val = f.read().strip()
            if val and val != "0.0.0.0":
                return val
        except OSError:
            pass
    return DEFAULT_START_VERSION


def set_last_known_version(version: str) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            f.write(version)
        STATE.set_latest_version(version)
    except OSError as exc:
        LOG.error(f"Не удалось сохранить версию в {STATE_FILE}: {exc}")


def find_cached_file(from_version: str) -> tuple[str | None, str | None]:
    """Ищет в кеше файл обновления, начинающегося с указанной версии."""
    prefix = f"update_from_{from_version}_to_"
    if os.path.isdir(STORAGE_DIR):
        for filename in os.listdir(STORAGE_DIR):
            if filename.startswith(prefix) and filename.endswith(".zip"):
                return os.path.join(STORAGE_DIR, filename), filename
    return None, None


def extract_target_version_from_zip(zip_bytes: bytes) -> str | None:
    """Достаёт целевую версию из имён файлов внутри архива (папка вида '4.435.15/...').

    Возвращает None, если архив битый; 'unknown', если версию определить не удалось.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
            if z.testzip() is not None:  # проверка контрольных сумм
                return None
            for name in z.namelist():
                match = re.match(r"^([\d.]+)/", name)
                if match:
                    return match.group(1)
            return "unknown"
    except (zipfile.BadZipFile, OSError):
        return None


def download_update_from_upstream(from_version: str) -> tuple[str | None, str | None]:
    """Скачивает обновление с областного сервера для указанной базовой версии.

    Возвращает (путь_к_файлу, целевая_версия) или (None, None) при неудаче.
    """
    params = {"version": from_version, "appname": APPNAME}

    # 1. Проверяем наличие обновления.
    try:
        r_check = requests.get(
            f"{MAIN_SERVER_URL}/checkupdates", params=params, timeout=UPSTREAM_TIMEOUT
        )
        STATE.set_upstream(True)
    except requests.exceptions.RequestException:
        STATE.set_upstream(False)
        LOG.warning("Областной сервер не отвечает на запрос проверки обновлений.")
        return None, None

    if "true" not in r_check.text.lower():
        return None, None  # обновлений нет — это норма, лог не засоряем

    LOG.info(f"Найдено обновление для версии {from_version}, начинаю скачивание…")

    # 2. Скачиваем архив потоком.
    try:
        with requests.get(
            f"{MAIN_SERVER_URL}/getupdatefrom",
            params=params,
            stream=True,
            timeout=DOWNLOAD_TIMEOUT,
        ) as r_dl:
            if r_dl.status_code != 200:
                LOG.error(f"Ошибка скачивания: HTTP {r_dl.status_code}")
                return None, None

            total_size = int(r_dl.headers.get("content-length", 0))
            if total_size:
                LOG.info(f"Размер обновления: {total_size / 1024 / 1024:.1f} МБ. Скачиваю…")

            buffer = io.BytesIO()
            for chunk in r_dl.iter_content(chunk_size=8192):
                buffer.write(chunk)
            content = buffer.getvalue()
    except requests.exceptions.RequestException as exc:
        STATE.set_upstream(False)
        LOG.error(f"Сбой при скачивании обновления: {exc}")
        return None, None

    # 3. Проверяем и сохраняем.
    if len(content) < 100:
        LOG.error(f"Получен пустой/слишком маленький файл ({len(content)} байт).")
        return None, None

    new_version = extract_target_version_from_zip(content)
    if new_version is None:
        LOG.error("Скачанный архив повреждён (не прошёл проверку CRC).")
        return None, None

    filename = f"update_from_{from_version}_to_{new_version}.zip"
    filepath = os.path.join(STORAGE_DIR, filename)
    try:
        with open(filepath, "wb") as f:
            f.write(content)
    except OSError as exc:
        LOG.error(f"Не удалось сохранить обновление на диск: {exc}")
        return None, None

    STATE.note_download()
    LOG.info(f"Обновление сохранено в кеш: {filename}")
    return filepath, new_version


# --------------------------------------------------------------------------- #
#   Фоновые потоки
# --------------------------------------------------------------------------- #

def background_worker() -> None:
    """Периодически догружает свежие обновления, строя цепочку версий."""
    LOG.info("Фоновый загрузчик обновлений запущен.")
    while True:
        current_version = get_last_known_version()
        filepath, new_version = download_update_from_upstream(current_version)

        if filepath and new_version and new_version != "unknown":
            if new_version != current_version:
                LOG.info(f"Актуальная версия в кеше: {current_version} → {new_version}")
                set_last_known_version(new_version)
                # Сразу пробуем следующее звено цепочки, не ждём интервал.
                time.sleep(1)
                continue

        time.sleep(POLL_INTERVAL)


def health_check_worker() -> None:
    """Часто и дёшево проверяет доступность областного сервера для индикатора в GUI."""
    while True:
        params = {"version": get_last_known_version(), "appname": APPNAME}
        try:
            requests.get(
                f"{MAIN_SERVER_URL}/checkupdates", params=params, timeout=UPSTREAM_TIMEOUT
            )
            STATE.set_upstream(True)
        except requests.exceptions.RequestException:
            STATE.set_upstream(False)
        time.sleep(HEALTH_CHECK_INTERVAL)


# --------------------------------------------------------------------------- #
#   Flask-приложение
# --------------------------------------------------------------------------- #

app = Flask(__name__)


def xml_boolean(value: bool) -> Response:
    text = "true" if value else "false"
    return Response(XML_BOOLEAN.format(value=text), mimetype="application/xml")


@app.before_request
def log_request_info():
    STATE.note_request(request.remote_addr)
    LOG.info(f"Запрос от {request.remote_addr}: {request.method} {request.full_path}")


@app.route("/checkupdates", methods=["GET"])
def check_updates():
    client_ver = request.args.get("version")
    if not client_ver:
        return "No version specified", 400

    # Блокируем заведомо «глючные» версии, которые зацикливают клиента.
    if client_ver in BLOCKED_VERSIONS:
        LOG.warning(f"Версия {client_ver} заблокирована — отвечаю, что обновлений нет.")
        return xml_boolean(False)

    cached_path, cached_name = find_cached_file(client_ver)
    if cached_path:
        LOG.info(f"Кеш: для версии {client_ver} есть обновление ({cached_name}).")
        STATE.note_cache_hit()
        return xml_boolean(True)

    # Если клиент уже на самой свежей версии — не тревожим область.
    if client_ver == get_last_known_version():
        return xml_boolean(False)

    # Нет в кеше — спрашиваем у областного сервера.
    try:
        r = requests.get(
            f"{MAIN_SERVER_URL}/checkupdates", params=request.args, timeout=UPSTREAM_TIMEOUT
        )
        STATE.set_upstream(True)
        has_update = "true" in r.text.lower()
        return xml_boolean(has_update)
    except requests.exceptions.RequestException:
        STATE.set_upstream(False)
        LOG.warning("Областной сервер недоступен при проверке обновлений.")
        return xml_boolean(False)


@app.route("/getupdatefrom", methods=["GET"])
def get_update_from():
    client_ver = request.args.get("version")
    if not client_ver:
        return "No version specified", 400

    if client_ver in BLOCKED_VERSIONS:
        return "Updates disabled for this version", 403

    cached_path, cached_name = find_cached_file(client_ver)
    if cached_path:
        LOG.info(f"Отдаю из кеша: {cached_name}")
        STATE.note_cache_hit()
        return send_file(cached_path, mimetype="application/zip", download_name="update.zip")

    # В кеше нет — качаем с области и раздаём (и заодно кешируем).
    LOG.info(f"В кеше нет обновления для {client_ver}, тяну с областного сервера…")
    filepath, _ = download_update_from_upstream(client_ver)
    if filepath and os.path.exists(filepath):
        return send_file(filepath, mimetype="application/zip", download_name="update.zip")

    return "Error upstream", 502


def run_flask() -> None:
    """Запуск Flask-сервера (вызывается в отдельном потоке)."""
    app.run(host="0.0.0.0", port=LOCAL_PORT, threaded=True, debug=False, use_reloader=False)


# --------------------------------------------------------------------------- #
#   Графический интерфейс (Tkinter)
# --------------------------------------------------------------------------- #

class MirrorGUI:
    """Окно программы: статусы сервера/версии и живой лог запросов."""

    COLOR_BG = "#1e1e2e"
    COLOR_PANEL = "#2a2a3c"
    COLOR_TEXT = "#e0e0e0"
    COLOR_MUTED = "#9090a0"
    COLOR_OK = "#4caf50"
    COLOR_WARN = "#ff9800"
    COLOR_ERR = "#f44336"
    COLOR_ACCENT = "#64b5f6"

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title(f"{APP_NAME} v{APP_VERSION}")
        root.geometry("800x600")
        root.minsize(680, 500)
        root.configure(bg=self.COLOR_BG)

        # Иконка окна (заголовок и панель задач).
        try:
            root.iconbitmap(resource_path("icon.ico"))
        except tk.TclError:
            pass  # если иконки нет — не критично

        # Определяем адрес этого ПК для настройки рабочих станций.
        self.local_ip = pick_best_ip(get_local_ips())
        self.server_url = f"http://{self.local_ip}:{LOCAL_PORT}"

        # Футер закрепляется снизу ДО журнала, чтобы журнал растягивался в
        # середине и не выдавливал кнопки/подпись за нижнюю границу окна.
        self._build_header()
        self._build_status_panel()
        self._build_address_panel()
        self._build_footer()
        self._build_log_panel()

        # Периодическое обновление интерфейса.
        self.root.after(200, self._drain_log_queue)
        self.root.after(1000, self._refresh_status)

    # ---- построение виджетов ------------------------------------------------

    def _build_header(self) -> None:
        header = tk.Frame(self.root, bg=self.COLOR_BG)
        header.pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(
            header, text=APP_NAME, font=("Segoe UI Semibold", 16),
            fg=self.COLOR_TEXT, bg=self.COLOR_BG,
        ).pack(anchor="w")
        tk.Label(
            header, text=f"Кеширующий прокси обновлений РМИС · порт {LOCAL_PORT}",
            font=("Segoe UI", 9), fg=self.COLOR_MUTED, bg=self.COLOR_BG,
        ).pack(anchor="w")

    def _build_status_panel(self) -> None:
        panel = tk.Frame(self.root, bg=self.COLOR_PANEL)
        panel.pack(fill="x", padx=16, pady=6)

        grid = tk.Frame(panel, bg=self.COLOR_PANEL)
        grid.pack(fill="x", padx=14, pady=12)
        for col in range(4):
            grid.columnconfigure(col, weight=1, uniform="status")

        self.lbl_upstream = self._status_cell(grid, 0, "Областной сервер", "проверка…", self.COLOR_MUTED)
        self.lbl_version = self._status_cell(grid, 1, "Актуальная версия", DEFAULT_START_VERSION, self.COLOR_ACCENT)
        self.lbl_requests = self._status_cell(grid, 2, "Запросов обработано", "0", self.COLOR_TEXT)
        self.lbl_cache = self._status_cell(grid, 3, "Кеш · загрузки", "0 · 0", self.COLOR_TEXT)

    def _status_cell(self, parent, col, title, value, value_color):
        cell = tk.Frame(parent, bg=self.COLOR_PANEL)
        cell.grid(row=0, column=col, sticky="nsew", padx=6)
        tk.Label(
            cell, text=title.upper(), font=("Segoe UI", 8),
            fg=self.COLOR_MUTED, bg=self.COLOR_PANEL,
        ).pack(anchor="w")
        value_lbl = tk.Label(
            cell, text=value, font=("Segoe UI Semibold", 13),
            fg=value_color, bg=self.COLOR_PANEL,
        )
        value_lbl.pack(anchor="w", pady=(2, 0))
        return value_lbl

    def _build_address_panel(self) -> None:
        """Панель с адресом этого ПК и кнопкой генерации файла настроек РМИС."""
        panel = tk.Frame(self.root, bg=self.COLOR_PANEL,
                         highlightbackground=self.COLOR_ACCENT, highlightthickness=1)
        panel.pack(fill="x", padx=16, pady=6)
        inner = tk.Frame(panel, bg=self.COLOR_PANEL)
        inner.pack(fill="x", padx=14, pady=10)

        left = tk.Frame(inner, bg=self.COLOR_PANEL)
        left.pack(side="left", fill="x", expand=True)
        tk.Label(
            left, text="АДРЕС ЭТОГО ПК — ВПИШИТЕ В НАСТРОЙКИ ОБНОВЛЕНИЯ РМИС",
            font=("Segoe UI", 8), fg=self.COLOR_MUTED, bg=self.COLOR_PANEL,
        ).pack(anchor="w")
        ip_color = self.COLOR_ACCENT if not self.local_ip.startswith("127.") else self.COLOR_WARN
        self.lbl_address = tk.Label(
            left, text=self.server_url, font=("Consolas", 15, "bold"),
            fg=ip_color, bg=self.COLOR_PANEL,
        )
        self.lbl_address.pack(anchor="w", pady=(2, 0))
        if self.local_ip.startswith("127."):
            tk.Label(
                left, text="⚠ Сетевой адрес не найден — проверьте подключение к локальной сети.",
                font=("Segoe UI", 8), fg=self.COLOR_WARN, bg=self.COLOR_PANEL,
            ).pack(anchor="w")

        buttons = tk.Frame(inner, bg=self.COLOR_PANEL)
        buttons.pack(side="right")
        tk.Button(
            buttons, text="Копировать адрес", command=self._copy_address,
            font=("Segoe UI", 9), bg=self.COLOR_BG, fg=self.COLOR_TEXT,
            activebackground=self.COLOR_ACCENT, relief="flat", padx=10, pady=5,
            cursor="hand2", borderwidth=0,
        ).pack(side="left")
        tk.Button(
            buttons, text="Сгенерировать файл настроек РМИС", command=self._generate_config,
            font=("Segoe UI Semibold", 9), bg=self.COLOR_ACCENT, fg="#0d1b2a",
            activebackground=self.COLOR_OK, relief="flat", padx=12, pady=5,
            cursor="hand2", borderwidth=0,
        ).pack(side="left", padx=(8, 0))

    def _build_log_panel(self) -> None:
        wrapper = tk.Frame(self.root, bg=self.COLOR_BG)
        wrapper.pack(fill="both", expand=True, padx=16, pady=6)
        tk.Label(
            wrapper, text="ЖУРНАЛ ЗАПРОСОВ", font=("Segoe UI", 8),
            fg=self.COLOR_MUTED, bg=self.COLOR_BG,
        ).pack(anchor="w", pady=(0, 4))

        self.log_widget = scrolledtext.ScrolledText(
            wrapper, wrap="word", font=("Consolas", 9),
            bg="#15151f", fg=self.COLOR_TEXT, insertbackground=self.COLOR_TEXT,
            relief="flat", borderwidth=0, state="disabled",
        )
        self.log_widget.pack(fill="both", expand=True)
        self.log_widget.tag_config("INFO", foreground=self.COLOR_TEXT)
        self.log_widget.tag_config("WARNING", foreground=self.COLOR_WARN)
        self.log_widget.tag_config("ERROR", foreground=self.COLOR_ERR)

    def _build_footer(self) -> None:
        # side="bottom" резервирует место у нижней кромки окна.
        footer = tk.Frame(self.root, bg=self.COLOR_BG)
        footer.pack(side="bottom", fill="x", padx=16, pady=(6, 12))

        tk.Button(
            footer, text="Открыть папку кеша", command=self._open_cache_folder,
            font=("Segoe UI", 9), bg=self.COLOR_PANEL, fg=self.COLOR_TEXT,
            activebackground=self.COLOR_ACCENT, relief="flat", padx=10, pady=4,
            cursor="hand2", borderwidth=0,
        ).pack(side="left")
        tk.Button(
            footer, text="Очистить журнал", command=self._clear_log,
            font=("Segoe UI", 9), bg=self.COLOR_PANEL, fg=self.COLOR_TEXT,
            activebackground=self.COLOR_ACCENT, relief="flat", padx=10, pady=4,
            cursor="hand2", borderwidth=0,
        ).pack(side="left", padx=(8, 0))

        # Подпись автора отдельной строкой снизу — на узком окне не наедет на кнопки.
        tk.Label(
            footer, text=f"Автор: {APP_AUTHOR}", font=("Segoe UI", 8),
            fg=self.COLOR_MUTED, bg=self.COLOR_BG, anchor="e",
        ).pack(side="right", fill="x", expand=True)

    # ---- периодические обновления ------------------------------------------

    def _drain_log_queue(self) -> None:
        appended = False
        for _ in range(200):  # не более 200 строк за тик, чтобы GUI не подвисал
            try:
                level, message = GUI_LOG_QUEUE.get_nowait()
            except queue.Empty:
                break
            self._append_log(level, message)
            appended = True
        if appended:
            self.log_widget.see("end")
        self.root.after(200, self._drain_log_queue)

    def _append_log(self, level: str, message: str) -> None:
        self.log_widget.configure(state="normal")
        tag = level if level in ("INFO", "WARNING", "ERROR") else "INFO"
        self.log_widget.insert("end", message + "\n", tag)
        # Ограничиваем историю в окне ~2000 строками.
        line_count = int(self.log_widget.index("end-1c").split(".")[0])
        if line_count > 2000:
            self.log_widget.delete("1.0", f"{line_count - 2000}.0")
        self.log_widget.configure(state="disabled")

    def _refresh_status(self) -> None:
        snap = STATE.snapshot()

        online = snap["upstream_online"]
        if online is None:
            self.lbl_upstream.config(text="● проверка…", fg=self.COLOR_MUTED)
        elif online:
            when = snap["last_upstream_check"]
            suffix = f" ({when:%H:%M:%S})" if when else ""
            self.lbl_upstream.config(text=f"● в сети{suffix}", fg=self.COLOR_OK)
        else:
            self.lbl_upstream.config(text="● недоступен", fg=self.COLOR_ERR)

        self.lbl_version.config(text=snap["latest_version"])
        self.lbl_requests.config(text=str(snap["requests_total"]))
        self.lbl_cache.config(text=f"{snap['cache_hits']} · {snap['downloads']}")

        self.root.after(1000, self._refresh_status)

    # ---- действия кнопок ----------------------------------------------------

    def _open_cache_folder(self) -> None:
        try:
            webbrowser.open(STORAGE_DIR)
        except OSError:
            pass

    def _clear_log(self) -> None:
        self.log_widget.configure(state="normal")
        self.log_widget.delete("1.0", "end")
        self.log_widget.configure(state="disabled")

    def _copy_address(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self.server_url)
        LOG.info(f"Адрес {self.server_url} скопирован в буфер обмена.")

    def _generate_config(self) -> None:
        """Создаёт файл настроек обновлений РМИС с адресом этого ПК."""
        if self.local_ip.startswith("127."):
            messagebox.showwarning(
                APP_NAME,
                "Не удалось определить сетевой адрес этого ПК.\n"
                "Подключите компьютер к локальной сети здания и повторите."
            )
            return

        xml = RMIS_CONFIG_TEMPLATE.format(ip=self.local_ip, port=LOCAL_PORT)
        path = filedialog.asksaveasfilename(
            title="Сохранить файл настроек обновлений РМИС",
            initialdir=find_vitacard_update_dir() or BASE_DIR,
            initialfile=RMIS_CONFIG_FILENAME,
            defaultextension=".config",
            filetypes=[("Файл настроек", "*.config"), ("XML", "*.xml"), ("Все файлы", "*.*")],
        )
        if not path:
            return

        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(xml)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Не удалось сохранить файл:\n{exc}")
            return

        LOG.info(f"Создан файл настроек РМИС: {path} (адрес {self.server_url})")
        messagebox.showinfo(
            APP_NAME,
            "Файл настроек обновлений РМИС создан:\n"
            f"{path}\n\n"
            "Что делать дальше:\n"
            "1. Скопируйте этот файл на рабочую станцию врача в папку «Update»,\n"
            "   которая находится внутри папки «Vitacard» (…\\Vitacard\\Update\\).\n"
            "2. Если файл настроек там уже есть — замените его этим.\n"
            "3. Запустите обновление РМИС: теперь оно будет брать обновления\n"
            "   с этого сервера-зеркала.\n\n"
            f"Адрес сервера обновлений: {self.server_url}"
        )


# --------------------------------------------------------------------------- #
#   Точка входа
# --------------------------------------------------------------------------- #

def start_background_threads() -> None:
    threading.Thread(target=run_flask, daemon=True, name="flask").start()
    threading.Thread(target=background_worker, daemon=True, name="downloader").start()
    threading.Thread(target=health_check_worker, daemon=True, name="healthcheck").start()


def main() -> None:
    STATE.set_latest_version(get_last_known_version())
    LOG.info(f"{APP_NAME} v{APP_VERSION} запускается на порту {LOCAL_PORT}…")
    local_ip = pick_best_ip(get_local_ips())
    LOG.info(f"Адрес для рабочих станций: http://{local_ip}:{LOCAL_PORT}")
    start_background_threads()

    root = tk.Tk()
    MirrorGUI(root)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
