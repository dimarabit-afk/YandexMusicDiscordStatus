from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from html import escape
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from pypresence import Presence
from pypresence.exceptions import PyPresenceException
from pypresence.types import ActivityType
from PySide6.QtCore import QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)
from winrt.windows.foundation import EventRegistrationToken
from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSession,
    GlobalSystemMediaTransportControlsSessionManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus,
    MediaPropertiesChangedEventArgs,
)
from yandex_music import Client
from yandex_music.exceptions import YandexMusicError, YnisonError
from yandex_music.ynison import YnisonClient, utils

YANDEX_VERIFICATION_URL = "https://ya.ru/device"
DISCORD_APPLICATION_ID = "1579166597006893318"
YANDEX_COVER_SIZE = "1000x1000"
YANDEX_MUSIC_APP_ID = "ru.yandex.desktop.music"
AUTOSTART_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "YandexMusicDiscord"


def app_resource_path(name: str) -> Path:
    bundle_path = getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)
    return Path(bundle_path) / name


def normalize_cover_url(url: str | None) -> str | None:
    if not url:
        return None
    normalized = url.replace("%%", YANDEX_COVER_SIZE)
    if normalized.startswith("//"):
        normalized = f"https:{normalized}"
    elif normalized.startswith(("avatars.", "music-avatars.")):
        normalized = f"https://{normalized}"

    parsed = urlsplit(normalized)
    hostname = parsed.hostname or ""
    if hostname == "yandex.net" or hostname.endswith(".yandex.net"):
        parent, separator, size = parsed.path.rpartition("/")
        width, size_separator, height = size.partition("x")
        if separator and size_separator and width.isdecimal() and height.isdecimal():
            normalized = urlunsplit(
                parsed._replace(path=f"{parent}/{YANDEX_COVER_SIZE}")
            )
    return normalized


def autostart_command() -> str:
    arguments = [sys.executable]
    if not getattr(sys, "frozen", False):
        arguments.append(str(Path(__file__).resolve()))
    arguments.append("--autostart")
    return subprocess.list2cmdline(arguments)


def is_autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False

    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, AUTOSTART_REGISTRY_KEY, 0, winreg.KEY_READ
        ) as key:
            winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
    except FileNotFoundError:
        return False
    return True


def set_autostart_enabled(enabled: bool) -> None:
    if sys.platform != "win32":
        raise OSError("Автозапуск поддерживается только в Windows.")

    import winreg

    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        AUTOSTART_REGISTRY_KEY,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        if enabled:
            winreg.SetValueEx(
                key,
                AUTOSTART_VALUE_NAME,
                0,
                winreg.REG_SZ,
                autostart_command(),
            )
        else:
            try:
                winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
            except FileNotFoundError:
                pass


@dataclass(frozen=True)
class Playback:
    track_id: str
    title: str
    artist: str
    cover_url: str | None
    artist_error: str | None
    progress_ms: int
    duration_ms: int
    paused: bool
    ynison_paused: bool | None
    ynison_progress_ms: int | None
    ynison_duration_ms: int | None
    status_version_ms: int | None
    state_timestamp_ms: int | None
    active_device_title: str | None
    active_device_can_play: bool | None
    windows_media_playing: bool | None
    windows_media_title: str | None
    windows_media_artist: str | None

    @property
    def diagnostics(self) -> str:
        ynison_paused = (
            "unknown" if self.ynison_paused is None else str(self.ynison_paused)
        )
        media_playing = (
            "unknown"
            if self.windows_media_playing is None
            else str(self.windows_media_playing)
        )
        return (
            f"Трек: {self.title} — {self.artist}\n"
            f"Ynison: paused={ynison_paused}; progress_ms={self.ynison_progress_ms}; "
            f"duration_ms={self.ynison_duration_ms}; "
            f"status_version_ms={self.status_version_ms}; "
            f"state_timestamp_ms={self.state_timestamp_ms}; "
            f"active_device={self.active_device_title or 'не указано'!r}; "
            f"active_device_can_be_player={self.active_device_can_play}\n"
            f"Windows Media Session: title={self.windows_media_title!r}; "
            f"artist={self.windows_media_artist!r}; playing={media_playing}; "
            f"progress_ms={self.progress_ms}; duration_ms={self.duration_ms}"
        )


class YandexWorker(QThread):
    auth_code = Signal(str, str)
    authenticated = Signal()
    playback_changed = Signal(object)
    error_occurred = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._stop_requested = threading.Event()
        self._client: YnisonClient | None = None
        self._api: Client | None = None
        self._last_track_id: str | None = None
        self._last_artist = ""
        self._last_cover_url: str | None = None
        self._last_artist_error: str | None = None
        self._playback_lock = threading.Lock()
        self._api_lock = threading.Lock()
        self._latest_ynison_playback: Playback | None = None
        self._latest_playback: Playback | None = None
        self._windows_media_playing: bool | None = None
        self._windows_media_progress_ms: int | None = None
        self._windows_media_duration_ms: int | None = None
        self._windows_media_title: str | None = None
        self._windows_media_artist: str | None = None
        self._windows_media_cover_url: str | None = None
        self._windows_cover_cache: dict[tuple[str, str], str] = {}
        self._windows_cover_retry_after: dict[tuple[str, str], float] = {}
        self._has_emitted_playback = False

    def stop(self) -> None:
        self._stop_requested.set()
        client = self._client
        if client is not None:
            client.disconnect()

    def _on_state(self, _state: object) -> None:
        if self._client is None:
            return

        playable = self._client.current_playable
        if playable is None:
            self._last_track_id = None
            with self._playback_lock:
                self._latest_ynison_playback = None
            self._emit_current_playback()
            return

        track_id = playable.playable_id.split(":", 1)[0]
        if track_id != self._last_track_id:
            self._last_track_id = track_id
            (
                self._last_artist,
                self._last_cover_url,
                self._last_artist_error,
            ) = self._load_track_metadata(track_id)

        cover_url = (
            normalize_cover_url(playable.cover_url_optional) or self._last_cover_url
        )
        status = self._client.state.player_state.status
        active_device = self._client.active_device
        active_device_title = (
            active_device.info.title if active_device is not None else None
        )
        active_device_can_play = (
            active_device.capabilities.can_be_player
            if active_device is not None
            else None
        )
        status_version_ms = (
            status.version.timestamp_ms if status.version is not None else 0
        )
        ynison_progress_ms = utils.get_current_progress_ms(status)
        playback = Playback(
            track_id=track_id,
            title=playable.title,
            artist=self._last_artist,
            cover_url=cover_url,
            artist_error=self._last_artist_error,
            progress_ms=ynison_progress_ms,
            duration_ms=status.duration_ms,
            paused=status.paused,
            ynison_paused=status.paused,
            ynison_progress_ms=ynison_progress_ms,
            ynison_duration_ms=status.duration_ms,
            status_version_ms=status_version_ms,
            state_timestamp_ms=self._client.state.timestamp_ms,
            active_device_title=active_device_title,
            active_device_can_play=active_device_can_play,
            windows_media_playing=None,
            windows_media_title=None,
            windows_media_artist=None,
        )
        with self._playback_lock:
            self._latest_ynison_playback = playback
        self._emit_current_playback()

    def _apply_windows_media_state(
        self,
        playing: bool | None,
        progress_ms: int | None = None,
        duration_ms: int | None = None,
        title: str | None = None,
        artist: str | None = None,
    ) -> None:
        cover_url = None
        if title:
            with self._playback_lock:
                yandex_playback = self._latest_ynison_playback
            if (
                yandex_playback is None
                or not self._matches_yandex_track(yandex_playback, title, artist)
                or not yandex_playback.cover_url
            ):
                cover_url = self._load_windows_track_cover(title, artist)
        with self._playback_lock:
            self._windows_media_playing = playing
            self._windows_media_progress_ms = progress_ms
            self._windows_media_duration_ms = duration_ms
            self._windows_media_title = title
            self._windows_media_artist = artist
            self._windows_media_cover_url = cover_url
        self._emit_current_playback()

    @staticmethod
    def _normalize_track_text(value: str) -> str:
        return " ".join(value.casefold().split())

    def _load_windows_track_cover(self, title: str, artist: str | None) -> str | None:
        if self._api is None:
            return None

        normalized_title = self._normalize_track_text(title)
        normalized_artist = self._normalize_track_text(artist or "")
        cache_key = (normalized_title, normalized_artist)
        with self._api_lock:
            cached_cover = self._windows_cover_cache.get(cache_key)
            if cached_cover is not None:
                return cached_cover
            if time.monotonic() < self._windows_cover_retry_after.get(cache_key, 0):
                return None

            query = " ".join(part for part in (title, artist or "") if part)
            cover_url = None
            try:
                search = self._api.search(query, type_="track", nocorrect=True)
            except (YandexMusicError, requests.RequestException) as error:
                self.error_occurred.emit(f"Не удалось найти обложку трека: {error}")
                self._windows_cover_retry_after[cache_key] = time.monotonic() + 30
                return None

            tracks = search.tracks.results if search and search.tracks else []
            requested_artists = {
                self._normalize_track_text(name)
                for name in (artist or "").split(",")
                if name.strip()
            }
            for track in tracks:
                if self._normalize_track_text(track.title) != normalized_title:
                    continue
                track_artists = {
                    self._normalize_track_text(item.name)
                    for item in (track.artists or [])
                    if item.name
                }
                if requested_artists and track_artists != requested_artists:
                    continue
                if track.cover_uri:
                    cover_url = normalize_cover_url(
                        track.get_cover_url(YANDEX_COVER_SIZE)
                    )
                    if cover_url:
                        break

            if cover_url:
                self._windows_cover_cache[cache_key] = cover_url
                self._windows_cover_retry_after.pop(cache_key, None)
            else:
                self._windows_cover_retry_after[cache_key] = time.monotonic() + 300
            return cover_url

    @staticmethod
    def _windows_track_id(title: str, artist: str | None) -> str:
        return f"windows:{title.casefold().strip()}|{(artist or '').casefold().strip()}"

    @staticmethod
    def _matches_yandex_track(
        playback: Playback,
        title: str | None,
        artist: str | None,
    ) -> bool:
        if not title or YandexWorker._normalize_track_text(
            title
        ) != YandexWorker._normalize_track_text(playback.title):
            return False
        return (
            not artist
            or not playback.artist
            or YandexWorker._normalize_track_text(artist)
            == YandexWorker._normalize_track_text(playback.artist)
        )

    def _emit_current_playback(self) -> None:
        with self._playback_lock:
            yandex_playback = self._latest_ynison_playback
            media_playing = self._windows_media_playing
            media_progress_ms = self._windows_media_progress_ms
            media_duration_ms = self._windows_media_duration_ms
            media_title = self._windows_media_title
            media_artist = self._windows_media_artist
            media_cover_url = self._windows_media_cover_url

            if yandex_playback is None and not media_title:
                playback = None
            elif yandex_playback is None and media_title is not None:
                playback = Playback(
                    track_id=self._windows_track_id(media_title, media_artist),
                    title=media_title,
                    artist=media_artist or "",
                    cover_url=media_cover_url,
                    artist_error=None,
                    progress_ms=media_progress_ms or 0,
                    duration_ms=media_duration_ms or 0,
                    paused=True if media_playing is None else not media_playing,
                    ynison_paused=None,
                    ynison_progress_ms=None,
                    ynison_duration_ms=None,
                    status_version_ms=None,
                    state_timestamp_ms=None,
                    active_device_title=None,
                    active_device_can_play=None,
                    windows_media_playing=media_playing,
                    windows_media_title=media_title,
                    windows_media_artist=media_artist,
                )
            else:
                matches_yandex = self._matches_yandex_track(
                    yandex_playback,
                    media_title,
                    media_artist,
                )
                playback = replace(
                    yandex_playback,
                    track_id=(
                        yandex_playback.track_id
                        if matches_yandex or not media_title
                        else self._windows_track_id(media_title, media_artist)
                    ),
                    title=media_title or yandex_playback.title,
                    artist=media_artist or yandex_playback.artist,
                    cover_url=(
                        yandex_playback.cover_url or media_cover_url
                        if matches_yandex or not media_title
                        else media_cover_url
                    ),
                    progress_ms=(
                        media_progress_ms
                        if media_progress_ms is not None
                        else yandex_playback.ynison_progress_ms or 0
                    ),
                    duration_ms=(
                        media_duration_ms
                        if media_duration_ms is not None and media_duration_ms > 0
                        else yandex_playback.ynison_duration_ms or 0
                    ),
                    paused=(
                        (
                            True
                            if yandex_playback.ynison_paused is None
                            else yandex_playback.ynison_paused
                        )
                        if media_playing is None
                        else not media_playing
                    ),
                    windows_media_playing=media_playing,
                    windows_media_title=media_title,
                    windows_media_artist=media_artist,
                )
            if self._has_emitted_playback and playback == self._latest_playback:
                return
            self._has_emitted_playback = True
            self._latest_playback = playback
        self.playback_changed.emit(playback)

    async def _poll_windows_media(self) -> None:
        manager = await GlobalSystemMediaTransportControlsSessionManager.request_async()
        loop = asyncio.get_running_loop()
        media_properties_changed = asyncio.Event()
        current_session: GlobalSystemMediaTransportControlsSession | None = None
        media_properties_token: EventRegistrationToken | None = None
        title: str | None = None
        artist: str | None = None

        def on_media_properties_changed(
            _sender: GlobalSystemMediaTransportControlsSession,
            _args: MediaPropertiesChangedEventArgs,
        ) -> None:
            loop.call_soon_threadsafe(media_properties_changed.set)

        try:
            while not self._stop_requested.is_set():
                yandex_session = next(
                    (
                        session
                        for session in manager.get_sessions()
                        if session.source_app_user_model_id.casefold()
                        == YANDEX_MUSIC_APP_ID
                    ),
                    None,
                )
                if yandex_session != current_session:
                    if (
                        current_session is not None
                        and media_properties_token is not None
                    ):
                        current_session.remove_media_properties_changed(
                            media_properties_token
                        )
                    current_session = yandex_session
                    media_properties_token = None
                    title = None
                    artist = None
                    media_properties_changed.clear()
                    if current_session is not None:
                        media_properties_token = (
                            current_session.add_media_properties_changed(
                                on_media_properties_changed
                            )
                        )
                        media_properties_changed.set()

                if current_session is None:
                    self._apply_windows_media_state(None)
                else:
                    if media_properties_changed.is_set():
                        media_properties_changed.clear()
                        properties = (
                            await current_session.try_get_media_properties_async()
                        )
                        title = (
                            properties.title.strip() or None
                            if properties is not None
                            else None
                        )
                        artist = (
                            properties.artist.strip() or None
                            if properties is not None
                            else None
                        )

                    media_playing = (
                        current_session.get_playback_info().playback_status
                        == GlobalSystemMediaTransportControlsSessionPlaybackStatus.PLAYING
                    )
                    timeline = current_session.get_timeline_properties()
                    progress_ms = max(
                        0,
                        int(
                            (timeline.position - timeline.start_time).total_seconds()
                            * 1000
                        ),
                    )
                    duration_ms = max(
                        0,
                        int(
                            (timeline.end_time - timeline.start_time).total_seconds()
                            * 1000
                        ),
                    )
                    if duration_ms > 0:
                        progress_ms = min(progress_ms, duration_ms)
                    self._apply_windows_media_state(
                        media_playing,
                        progress_ms,
                        duration_ms,
                        title,
                        artist,
                    )
                await asyncio.sleep(1)
        finally:
            if current_session is not None and media_properties_token is not None:
                current_session.remove_media_properties_changed(media_properties_token)

    def _run_windows_media_monitor(self) -> None:
        try:
            asyncio.run(self._poll_windows_media())
        except (OSError, RuntimeError) as error:
            if not self._stop_requested.is_set():
                self._apply_windows_media_state(None)
                self.error_occurred.emit(
                    f"Не удалось определить состояние плеера Windows: {error}"
                )

    def _load_track_metadata(self, track_id: str) -> tuple[str, str | None, str | None]:
        if self._api is None:
            return "", None, None
        try:
            with self._api_lock:
                tracks = self._api.tracks([track_id])
        except (YandexMusicError, requests.RequestException) as error:
            return "", None, str(error)
        if not tracks:
            return "", None, None
        track = tracks[0]
        artists = ", ".join(
            artist.name for artist in (track.artists or []) if artist.name
        )
        cover_url = normalize_cover_url(
            track.get_cover_url(YANDEX_COVER_SIZE) if track.cover_uri else None
        )
        return artists, cover_url, None

    def run(self) -> None:
        media_monitor: threading.Thread | None = None
        try:
            auth = Client().device_auth(
                on_code=lambda code: self.auth_code.emit(
                    code.verification_url or YANDEX_VERIFICATION_URL,
                    code.user_code,
                ),
                should_cancel=self._stop_requested.is_set,
            )
            if self._stop_requested.is_set():
                return

            token = auth.access_token
            self.authenticated.emit()
            self._api = Client(token).init()
            self._client = YnisonClient(token, device_title="Discord Rich Presence")
            self._client.on_state(self._on_state)
            self._client.on_error(
                lambda error: self.error_occurred.emit(
                    f"Связь с Яндекс Музыкой: {error}"
                )
            )
            if self._stop_requested.is_set():
                return
            media_monitor = threading.Thread(
                target=self._run_windows_media_monitor,
                name="yandex-windows-media-monitor",
                daemon=True,
            )
            media_monitor.start()
            self._client.connect()
        except (
            YandexMusicError,
            YnisonError,
            requests.RequestException,
            OSError,
        ) as error:
            if not self._stop_requested.is_set():
                self.error_occurred.emit(str(error))
        finally:
            self._stop_requested.set()
            if media_monitor is not None:
                media_monitor.join(timeout=2)
            self._client = None
            self._api = None


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Yandex Music в Discord")
        self.setMinimumWidth(440)

        self.worker: YandexWorker | None = None
        self.rpc: Presence | None = None
        self.playback: Playback | None = None
        self._playback_received_at = 0.0
        self._last_activity_key: tuple[str, bool, str | None] | None = None
        self._stopping = False
        self._has_error = False
        self._exit_requested = False

        self.status_label = QLabel(
            "Нажмите «Запустить» для подключения к Яндекс Музыке."
        )
        self.copy_diagnostics_button = QPushButton("Скопировать диагностику Ynison")
        self.copy_diagnostics_button.clicked.connect(self.copy_diagnostics)
        self.copy_diagnostics_button.hide()
        self.auth_label = QLabel()
        self.auth_label.setWordWrap(True)
        self.auth_label.hide()
        self.auth_code_label = QLabel("Код для входа в Яндекс:")
        self.auth_code_label.hide()
        self.auth_code_input = QLineEdit()
        self.auth_code_input.setReadOnly(True)
        self.auth_code_input.setFixedWidth(120)
        self.copy_code_button = QPushButton("Скопировать код")
        self.copy_code_button.clicked.connect(self.copy_auth_code)
        auth_code_layout = QHBoxLayout()
        auth_code_layout.addWidget(self.auth_code_input)
        auth_code_layout.addWidget(self.copy_code_button)
        self.auth_code_widget = QWidget()
        self.auth_code_widget.setLayout(auth_code_layout)
        self.auth_code_widget.hide()

        self.start_button = QPushButton("Запустить")
        self.stop_button = QPushButton("Остановить")
        self.stop_button.setEnabled(False)
        self.start_button.clicked.connect(self.start)
        self.stop_button.clicked.connect(self.stop)

        self.autostart_checkbox = QCheckBox("Запускать вместе с Windows")
        try:
            self._autostart_enabled = is_autostart_enabled()
        except OSError as error:
            self._autostart_enabled = False
            QTimer.singleShot(
                0,
                lambda error=error: QMessageBox.warning(
                    self,
                    "Автозапуск",
                    f"Не удалось проверить настройку автозапуска: {error}",
                ),
            )
        self.autostart_checkbox.setChecked(self._autostart_enabled)
        self.autostart_checkbox.toggled.connect(self.on_autostart_toggled)

        buttons = QHBoxLayout()
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)

        layout = QVBoxLayout()
        layout.addWidget(self.status_label)
        layout.addWidget(self.copy_diagnostics_button)
        layout.addWidget(self.auth_label)
        layout.addWidget(self.auth_code_label)
        layout.addWidget(self.auth_code_widget)
        layout.addLayout(buttons)
        layout.addWidget(self.autostart_checkbox)
        layout.addWidget(
            QLabel(
                "Discord Rich Presence будет показывать название, исполнителя и обложку трека."
            )
        )

        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self._tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        self.tray_icon = QSystemTrayIcon(
            QIcon(str(app_resource_path("app-icon.png"))), self
        )
        self.tray_icon.setToolTip("Yandex Music в Discord")
        self.tray_menu = QMenu(self)
        self.show_window_action = QAction("Открыть окно", self)
        self.show_window_action.triggered.connect(self.show_window)
        self.tray_connection_action = QAction("Запустить", self)
        self.tray_connection_action.triggered.connect(self.toggle_tray_connection)
        self.exit_action = QAction("Выход", self)
        self.exit_action.triggered.connect(self.exit_application)
        self.tray_menu.addAction(self.show_window_action)
        self.tray_menu.addAction(self.tray_connection_action)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction(self.exit_action)
        self.tray_icon.setContextMenu(self.tray_menu)
        self.tray_icon.activated.connect(self.on_tray_activated)
        if self._tray_available:
            self.tray_icon.show()
        self.update_tray_action()

        self.presence_timer = QTimer(self)
        self.presence_timer.setInterval(15_000)
        self.presence_timer.timeout.connect(self.update_presence)

    def on_autostart_toggled(self, enabled: bool) -> None:
        previous_value = self._autostart_enabled
        try:
            set_autostart_enabled(enabled)
        except OSError as error:
            self.autostart_checkbox.blockSignals(True)
            self.autostart_checkbox.setChecked(previous_value)
            self.autostart_checkbox.blockSignals(False)
            QMessageBox.critical(
                self,
                "Автозапуск",
                f"Не удалось изменить настройку автозапуска: {error}",
            )
            return
        self._autostart_enabled = enabled

    def show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_window()

    def toggle_tray_connection(self, _checked: bool = False) -> None:
        if self.stop_button.isEnabled():
            self.stop()
        else:
            self.show_window()
            self.start()

    def update_tray_action(self) -> None:
        self.tray_connection_action.setText(
            "Остановить" if self.stop_button.isEnabled() else "Запустить"
        )

    def exit_application(self, _checked: bool = False) -> None:
        self._exit_requested = True
        self.close()

    def start(self) -> None:
        try:
            self.rpc = Presence(DISCORD_APPLICATION_ID)
            self.rpc.connect()
        except (PyPresenceException, OSError) as error:
            self.rpc = None
            QMessageBox.critical(
                self,
                "Discord не подключён",
                f"Не удалось подключиться к Discord Rich Presence: {error}\n\n"
                "Убедитесь, что приложение Discord запущено.",
            )
            return

        self._stopping = False
        self._has_error = False
        self._last_activity_key = None
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.update_tray_action()
        self.auth_label.clear()
        self.auth_label.hide()
        self.auth_code_input.clear()
        self.auth_code_label.hide()
        self.auth_code_widget.hide()
        self.copy_code_button.setText("Скопировать код")
        self.status_label.setText("Подготовка входа в Яндекс…")

        self.worker = YandexWorker()
        self.worker.auth_code.connect(self.on_auth_code)
        self.worker.authenticated.connect(self.on_authenticated)
        self.worker.playback_changed.connect(self.on_playback_changed)
        self.worker.error_occurred.connect(self.on_error)
        self.worker.finished.connect(self.on_worker_finished)
        self.worker.start()

    def on_auth_code(self, verification_url: str, user_code: str) -> None:
        safe_url = escape(verification_url, quote=True)
        self.status_label.setText("Подтвердите вход в Яндекс в открывшемся браузере.")
        self.auth_label.setText(
            "Если браузер не открылся, перейдите по ссылке: "
            f'<a href="{safe_url}">{safe_url}</a>'
        )
        self.auth_code_input.setText(user_code)
        self.auth_code_label.show()
        self.auth_code_widget.show()
        self.auth_label.setOpenExternalLinks(True)
        self.auth_label.show()
        QDesktopServices.openUrl(QUrl(verification_url))

    def copy_auth_code(self) -> None:
        code = self.auth_code_input.text()
        if not code:
            return
        QApplication.clipboard().setText(code)
        self.copy_code_button.setText("Скопировано")

    def on_authenticated(self) -> None:
        self.status_label.setText("Вход выполнен. Подключение к Яндекс Музыке…")
        self.auth_label.hide()
        self.auth_code_label.hide()
        self.auth_code_widget.hide()

    def on_playback_changed(self, playback: Playback | None) -> None:
        self.playback = playback
        self._playback_received_at = time.monotonic()
        if playback is None:
            self._last_activity_key = None
            self.status_label.setText("Ожидание воспроизведения в Яндекс Музыке…")
            self.copy_diagnostics_button.hide()
            self.clear_presence()
            return

        track_text = playback.title + (
            f" — {playback.artist}" if playback.artist else ""
        )
        pause_source = (
            "Windows Media Session"
            if playback.windows_media_playing is not None
            else "Ynison"
        )
        self.status_label.setText(
            f"На паузе (по данным {pause_source}): {track_text}"
            if playback.paused
            else f"Сейчас играет: {track_text}"
        )
        self.copy_diagnostics_button.setVisible(playback.paused)
        self.copy_diagnostics_button.setText("Скопировать диагностику Ynison")
        if playback.artist_error:
            self.on_error(f"Не удалось загрузить исполнителя: {playback.artist_error}")
        activity_key = (playback.track_id, playback.paused, playback.cover_url)
        if playback.paused:
            if self._last_activity_key is None or not self._last_activity_key[1]:
                self.clear_presence()
            self._last_activity_key = activity_key
            return

        if activity_key != self._last_activity_key:
            self.update_presence()
        if not self.presence_timer.isActive():
            self.presence_timer.start()

    def copy_diagnostics(self) -> None:
        if self.playback is None:
            return
        QApplication.clipboard().setText(self.playback.diagnostics)
        self.copy_diagnostics_button.setText("Диагностика скопирована")

    def update_presence(self) -> None:
        if self.rpc is None or self.playback is None:
            return

        playback = self.playback
        if playback.paused:
            self.clear_presence()
            return

        elapsed_ms = playback.progress_ms
        if not playback.paused:
            elapsed_ms += int((time.monotonic() - self._playback_received_at) * 1000)
        if playback.duration_ms > 0:
            elapsed_ms = min(elapsed_ms, playback.duration_ms)

        details = playback.title[:128]
        state = playback.artist[:128] if playback.artist else "Яндекс Музыка"
        timestamps: dict[str, int | None] = {"start": None, "end": None}
        if not playback.paused and playback.duration_ms > 0:
            now = int(time.time())
            timestamps = {
                "start": now - elapsed_ms // 1000,
                "end": now + max(0, playback.duration_ms - elapsed_ms) // 1000,
            }

        try:
            self.rpc.update(
                activity_type=ActivityType.LISTENING,
                details=details,
                state=state,
                large_image=playback.cover_url,
                large_text="Яндекс Музыка",
                **timestamps,
            )
            self._last_activity_key = (
                playback.track_id,
                playback.paused,
                playback.cover_url,
            )
        except (PyPresenceException, OSError) as error:
            self.on_error(f"Не удалось обновить статус Discord: {error}")

    def on_error(self, message: str) -> None:
        self._has_error = True
        self.status_label.setText(f"Ошибка: {message}")

    def clear_presence(self) -> None:
        self.presence_timer.stop()
        if self.rpc is not None:
            try:
                self.rpc.clear()
            except (PyPresenceException, OSError) as error:
                self.status_label.setText(
                    f"Не удалось очистить статус Discord: {error}"
                )

    def stop(self) -> None:
        self._stopping = True
        self.presence_timer.stop()
        if self.worker is not None and self.worker.isRunning():
            self.status_label.setText("Отключение…")
            self.worker.stop()

    def on_worker_finished(self) -> None:
        self.clear_presence()
        if self.rpc is not None:
            try:
                self.rpc.close()
            except (PyPresenceException, OSError) as error:
                self.status_label.setText(
                    f"Не удалось отключить Discord Rich Presence: {error}"
                )
        self.rpc = None
        self.playback = None
        self.copy_diagnostics_button.hide()
        self.worker = None
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.update_tray_action()
        self.auth_label.hide()
        self.auth_code_label.hide()
        self.auth_code_widget.hide()
        if self._stopping and not self._has_error:
            self.status_label.setText("Остановлено.")
        elif not self._has_error:
            self.status_label.setText("Соединение завершено.")

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._tray_available and not self._exit_requested:
            self.hide()
            event.ignore()
            return

        if self.worker is not None and self.worker.isRunning():
            self.stop()
            if not self.worker.wait(5000):
                QMessageBox.warning(
                    self,
                    "Подождите",
                    "Соединение ещё закрывается. Нажмите «Остановить» и попробуйте закрыть окно снова.",
                )
                event.ignore()
                return
        self.clear_presence()
        if self.rpc is not None:
            try:
                self.rpc.close()
            except (PyPresenceException, OSError) as error:
                QMessageBox.warning(
                    self,
                    "Ошибка Discord",
                    f"Не удалось закрыть соединение Rich Presence: {error}",
                )
        event.accept()
        QApplication.quit()


def main() -> int:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app_icon = QIcon(str(app_resource_path("app-icon.png")))
    app.setWindowIcon(app_icon)
    window = MainWindow()
    window.setWindowIcon(app_icon)
    window.show()
    if "--smoke-test" in sys.argv:
        window.exit_application()
        return 0
    if "--autostart" in sys.argv:
        QTimer.singleShot(0, window.start)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
