"""Windows desktop app."""

import asyncio
import re
import socket
import subprocess
import threading
from pathlib import Path

import httpx
import uvicorn
from keyring.errors import KeyringError
from pydantic import ValidationError
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit,
    QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget, QTextBrowser, QVBoxLayout,
    QWidget,
)

from .config import (
    APP_FOLDER, CLIENT_KEY, PRESETS, Config, Provider, Remote, Route, delete_secret, get_secret, load_config,
    load_provider_keys, new_client_key, provider_key_name, save_config, set_secret,
)
from .remote import check_tunnel, get_cloudflared, wait_for_name
from .server import Record, create_app

MAX_LOG_ROWS = 500
GUIDE = Path(__file__).parent.parent / "docs" / "cloudflare-tunnel.md"  # build.cmd packs it in the .exe
API_TYPES = {"openai": "OpenAI-compatible", "anthropic": "Anthropic (Claude)"}

STYLE = """
QWidget { font-size: 10pt; }
QTabWidget::pane { border: 0; }
QTabBar::tab { padding: 8px 16px; border: 0; border-bottom: 2px solid transparent; }
QTabBar::tab:selected { border-bottom-color: palette(highlight); font-weight: 600; }
QTabBar::tab:focus { background: palette(midlight); }
QPushButton { padding: 6px 14px; border: 1px solid palette(mid); border-radius: 6px; background: palette(button); }
QPushButton:hover, QPushButton:focus { border-color: palette(highlight); }
QPushButton:disabled { color: palette(placeholder-text); }
QPushButton#primary:enabled { background: palette(highlight); color: palette(highlighted-text); }
QPushButton#primary:focus { border-color: palette(text); }
QFrame#card { background: palette(base); border: 1px solid palette(midlight); border-radius: 8px; }
QLabel#big { font-size: 16pt; font-weight: 600; }
QLabel#heading { font-weight: 600; }
QLabel#error { font-weight: 600; }
QHeaderView::section { padding: 4px 8px; }
QTableView::item { padding: 4px 8px; }
QTableView::item:selected { background: palette(highlight); color: palette(highlighted-text); }
"""


def readable(error: Exception) -> str:
    if isinstance(error, ValidationError):
        return "\n".join(
            f"{' '.join(map(str, e['loc'])).replace('_', ' ')}: {e['msg'].removeprefix('Value error, ')}".lstrip(": ")
            for e in error.errors()
        )
    return str(error)


def label(text="", name="", wrap=False) -> QLabel:
    widget = QLabel(text, objectName=name)
    widget.setWordWrap(wrap)
    return widget


def button(text: str, on_click, name="") -> QPushButton:
    widget = QPushButton(text, objectName=name)
    widget.clicked.connect(lambda: on_click())
    return widget


def row(*widgets) -> QHBoxLayout:
    layout = QHBoxLayout()
    for widget in widgets:
        layout.addWidget(widget) if widget else layout.addStretch()
    return layout


class ProxyServer(QObject):
    """Runs the proxy in a background thread. Signals arrive in the UI thread."""

    stopped = Signal()
    request_done = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.app = self._server = self._thread = None
        self.running = False

    def start(self, config: Config, client_key: str, provider_keys: dict[str, str]):
        # Bound here, so that a port in use raises OSError instead of ending the thread.
        sock = socket.create_server(("127.0.0.1", config.port))
        self.app = create_app(config, client_key, provider_keys, self.request_done.emit)
        # log_config=None: uvicorn's default needs a console, which a windowed program lacks.
        self._server = uvicorn.Server(
            uvicorn.Config(self.app, log_config=None, access_log=False, timeout_graceful_shutdown=3)
        )
        self._thread = threading.Thread(target=self._run, args=(self._server, sock), daemon=True)
        self.running = True
        self._thread.start()

    def _run(self, server: uvicorn.Server, sock: socket.socket):
        try:
            server.run(sockets=[sock])
        finally:
            sock.close()
            self.running = False  # before the signal: the thread itself is still alive when it arrives
            self.stopped.emit()

    def stop(self, wait: float = 0):
        if self.running:
            self._server.should_exit = True
            self._thread.join(wait)


class FreeTunnel(QObject):
    """Runs cloudflared for a temporary trycloudflare.com address. Signals arrive in the UI thread."""

    opened = Signal(str)  # the hostname
    closed = Signal(str)  # what went wrong, or nothing

    def __init__(self, parent=None):
        super().__init__(parent)
        self.running = self.stopping = False
        self._process = None
        self._lock = threading.Lock()

    def start(self, port: int):
        self.running, self.stopping = True, False
        threading.Thread(target=self._run, args=(port,), daemon=True).start()

    def _run(self, port: int):
        problem = ""
        try:
            program = get_cloudflared(APP_FOLDER, lambda: self.stopping)
            with self._lock:  # so that stop() cannot fall between the check and the start
                if self.stopping:
                    return
                self._process = subprocess.Popen(
                    [program, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
                )
            problem = self._follow(self._process)
        except InterruptedError:
            pass
        except httpx.HTTPError as exc:
            problem = f"cloudflared could not be downloaded ({type(exc).__name__})."
        except (OSError, ValueError) as exc:
            problem = str(exc)
        finally:
            self.running = False
            self.closed.emit("" if self.stopping else problem)

    def _follow(self, process: subprocess.Popen) -> str:
        host, connected, problem = "", False, "cloudflared stopped."
        with process:
            for line in process.stderr:  # until cloudflared ends
                if not host and (match := re.search(r"https://((?!api\.)[a-z0-9-]+\.trycloudflare\.com)", line)):
                    host = match[1]
                if host and not connected and "Registered tunnel connection" in line:
                    connected = True
                    threading.Thread(target=self._announce, args=(process, host), daemon=True).start()
                if " ERR " in line:
                    problem = f"cloudflared stopped: {line.split(' ERR ', 1)[1].strip()[:200]}"
        return problem

    def _announce(self, process: subprocess.Popen, host: str):
        def ended() -> bool:
            return process.poll() is not None

        wait_for_name(host, ended)
        if not ended():
            self.opened.emit(host)

    def stop(self):
        with self._lock:
            self.stopping = True
            if self._process:
                self._process.terminate()


async def try_model(config: Config, client_key: str, provider_keys: dict[str, str], model: str) -> str:
    """Send one tiny real request through the whole bridge, without needing it to run."""
    name = config.models[model].provider
    quick = config.providers[name].model_copy(update={"timeout_seconds": 60, "max_retries": 0})
    app = create_app(config.model_copy(update={"providers": {name: quick}}), client_key, provider_keys)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://127.0.0.1", timeout=None,
            headers={"authorization": f"Bearer {client_key}"},
        ) as client:
            response = await client.post("/v1/chat/completions", json={
                "model": model, "messages": [{"role": "user", "content": "Reply with the single word OK."}],
            })
    if response.is_success:
        return f"{name} works: '{model}' answered."
    error = response.json().get("error")
    message = error.get("message") if isinstance(error, dict) else error
    return f"{name} failed (HTTP {response.status_code}): {message or 'no details given'}"


class FormDialog(QDialog):
    """A form with inline errors. Subclasses fill `form` and implement `save`, which may raise ValueError."""

    def __init__(self, parent, title: str):
        super().__init__(parent, windowTitle=title)
        self.setMinimumWidth(520)
        self.form = QFormLayout()
        self.error = label(name="error", wrap=True)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(self.form)
        layout.addWidget(self.error)
        layout.addWidget(buttons)

    def accept(self):
        try:
            self.save()
        except (ValueError, KeyringError) as exc:  # ValueError includes pydantic's ValidationError
            self.error.setText(f"⚠ {readable(exc)}")
        else:
            super().accept()

    def save(self):
        raise NotImplementedError


def checked_name(text: str, taken) -> str:
    name = text.strip()
    if not name:
        raise ValueError("Enter a name.")
    if name in taken:
        raise ValueError(f"'{name}' already exists.")
    return name


class ProviderDialog(FormDialog):
    def __init__(self, parent, taken, name: str = "", provider: Provider | None = None, has_key=False):
        super().__init__(parent, "Edit provider" if provider else "Add provider")
        self.taken, self.editing = taken, provider is not None
        self.session_header = None

        self.preset = QComboBox()
        self.name = QLineEdit(readOnly=self.editing)
        self.type = QComboBox()
        for value, text in API_TYPES.items():
            self.type.addItem(text, value)
        self.base_url = QLineEdit()
        self.key = QLineEdit(echoMode=QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("Stored. Leave empty to keep it." if has_key else "Stored in Windows Credential Manager")
        self.responses = QCheckBox("Provider supports /v1/responses")
        self.headers = QPlainTextEdit(placeholderText="Optional, one per line. Not for secrets.\nX-Title: My App")
        self.headers.setFixedHeight(70)
        self.headers.setTabChangesFocus(True)
        self.timeout = QSpinBox(minimum=1, maximum=3600, suffix=" s")
        self.retries = QSpinBox(minimum=0, maximum=5)
        self.note = label(wrap=True)

        self.type.currentIndexChanged.connect(self.type_changed)
        if not self.editing:
            self.preset.addItems(PRESETS)
            self.preset.currentTextChanged.connect(self.use_preset)
            self.form.addRow("&Provider", self.preset)
        for text, widget in (
            ("&Name", self.name), ("API &format", self.type), ("Base &URL", self.base_url), ("API &key", self.key),
            ("", self.responses), ("&Headers", self.headers), ("&Timeout", self.timeout), ("&Retries", self.retries),
            ("", self.note),
        ):
            self.form.addRow(text, widget)

        if self.editing:
            self.name.setText(name)
            self.show_settings(provider)
        else:
            self.use_preset(self.preset.currentText())

    def use_preset(self, preset: str):
        settings, note = PRESETS[preset]
        self.name.setText("" if preset == "custom" else preset)
        self.show_settings(Provider.model_construct(**settings))  # not validated: "custom" has no address yet
        self.note.setText(note)

    def show_settings(self, provider: Provider):
        self.type.setCurrentIndex(self.type.findData(provider.type))
        self.base_url.setText(provider.base_url)
        self.responses.setChecked(provider.responses_api)
        self.headers.setPlainText("\n".join(f"{k}: {v}" for k, v in provider.headers.items()))
        self.timeout.setValue(round(provider.timeout_seconds))
        self.retries.setValue(provider.max_retries)
        self.session_header = provider.session_header

    def type_changed(self):
        openai = self.type.currentData() == "openai"
        self.responses.setEnabled(openai)
        if not openai:
            self.responses.setChecked(False)

    def save(self):
        headers = {}
        for line in filter(str.strip, self.headers.toPlainText().splitlines()):
            name, colon, value = line.partition(":")
            if not colon:
                raise ValueError(f"Header '{line.strip()}' needs the form Name: value")
            headers[name.strip()] = value.strip()
        self.result_name = self.name.text() if self.editing else checked_name(self.name.text(), self.taken)
        self.result_provider = Provider(
            type=self.type.currentData(), base_url=self.base_url.text().strip(), headers=headers,
            responses_api=self.responses.isChecked(), session_header=self.session_header,
            timeout_seconds=self.timeout.value(), max_retries=self.retries.value(),
        )
        if self.key.text().strip():
            set_secret(provider_key_name(self.result_name), self.key.text())


class ModelDialog(FormDialog):
    def __init__(self, parent, taken, providers, name: str = "", route: Route | None = None):
        super().__init__(parent, "Edit model" if route else "Add model")
        self.taken = set(taken) - {name}
        self.name = QLineEdit(name, placeholderText="The name your AI client uses")
        self.provider = QComboBox()
        self.provider.addItems(providers)
        self.model = QLineEdit(route.model if route else "", placeholderText="The provider's own model ID")
        self.prices = {}
        self.form.addRow("&Name", self.name)
        self.form.addRow("&Provider", self.provider)
        self.form.addRow("Provider &model", self.model)
        for field, text in (
            ("input_price", "&Input price"), ("cached_input_price", "&Cached input price"), ("output_price", "&Output price"),
        ):
            value = getattr(route, field) if route else None
            self.prices[field] = QLineEdit(
                "" if value is None else str(value), placeholderText="Optional, USD per million tokens"
            )
            self.form.addRow(text, self.prices[field])
        if route:
            self.provider.setCurrentText(route.provider)

    def save(self):
        self.result_name = checked_name(self.name.text(), self.taken)
        if not self.model.text().strip():
            raise ValueError("Enter the provider's model ID.")
        prices = {field: edit.text().strip().replace(",", ".") or None for field, edit in self.prices.items()}
        self.result_route = Route(provider=self.provider.currentText(), model=self.model.text().strip(), **prices)


class Table(QTableWidget):
    def __init__(self, columns: list[str], stretch: int):
        super().__init__(0, len(columns))
        self.setHorizontalHeaderLabels(columns)
        self.verticalHeader().hide()
        self.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(stretch, QHeaderView.ResizeMode.Stretch)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setTabKeyNavigation(False)
        self.setShowGrid(False)

    def insert(self, position: int, values):
        self.insertRow(position)
        for column, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            self.setItem(position, column, item)

    def fill(self, rows):
        self.setRowCount(0)
        for position, values in enumerate(rows):
            self.insert(position, values)

    def selected_name(self) -> str | None:
        return self.item(self.currentRow(), 0).text() if self.currentRow() >= 0 else None


class MainWindow(QMainWindow):
    test_done = Signal(str)
    tunnel_checked = Signal(str)

    def __init__(self, path: Path, config: Config, client_key: str):
        super().__init__(windowTitle="AI API Bridge")
        self.path, self.config, self.client_key = path, config, client_key
        self.keys = load_provider_keys(config)
        self.total = self.errors = self.timed = 0
        self.total_ms = 0.0
        self.proxy = ProxyServer(self)
        self.proxy.stopped.connect(self.show_status)
        self.proxy.request_done.connect(self.add_record)
        self.tunnel, self.tunnel_host, self.tunnel_problem = FreeTunnel(self), "", ""
        self.tunnel.opened.connect(self.tunnel_opened)
        self.tunnel.closed.connect(self.tunnel_closed)
        self.proxy.stopped.connect(self.close_tunnel)
        self.test_done.connect(self.show_test_result)
        self.tunnel_checked.connect(self.show_tunnel_result)

        tabs = QTabWidget(documentMode=True)
        for title, page in (
            ("Dashboard", self.dashboard()), ("Providers", self.providers_page()), ("Models", self.models_page()),
            ("Connections", self.connections_page()), ("Logs", self.logs_page()), ("Settings", self.settings_page()),
        ):
            page.layout().setContentsMargins(16, 16, 16, 8)
            page.layout().setSpacing(12)
            tabs.addTab(page, title)
        self.tabs = tabs
        tabs.currentChanged.connect(self.tab_opened)
        self.setCentralWidget(tabs)
        self.resize(900, 640)
        self.refresh()
        self.show_status()

    # --- pages -----------------------------------------------------------------------------

    @staticmethod
    def page(*items) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        for item in items:
            if item is None:
                layout.addStretch()
            elif isinstance(item, QWidget):
                layout.addWidget(item)
            else:
                layout.addLayout(item)
        return widget

    def dashboard(self) -> QWidget:
        self.status, self.endpoint, self.remote_line = label(name="big"), label(), label()
        for text in (self.endpoint, self.remote_line):
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.remote_line.setWordWrap(True)
        self.auto_tunnel = QCheckBox("Start Proxy also opens a &free tunnel, so that other computers can connect")
        self.auto_tunnel.clicked.connect(self.auto_tunnel_clicked)
        self.dashboard_copy = button("Copy &Remote Configuration", self.copy_remote_configuration)
        self.start_button = button("&Start Proxy", self.start_all, "primary")
        self.stop_button = button("S&top Proxy", self.stop_proxy)
        card = QFrame(objectName="card")
        card_layout = QHBoxLayout(card)
        texts = QVBoxLayout()
        texts.addWidget(self.status)
        texts.addWidget(self.endpoint)
        texts.addWidget(self.remote_line)
        card_layout.addLayout(texts, 1)
        card_layout.addWidget(self.start_button)
        card_layout.addWidget(self.stop_button)

        self.stats = {}
        grid = QGridLayout()
        for column, name in enumerate(("Active provider", "Requests", "Successful", "Errors", "Average latency")):
            self.stats[name] = label(name="big")
            stat = QFrame(objectName="card")
            stat_layout = QVBoxLayout(stat)
            stat_layout.addWidget(label(name))
            stat_layout.addWidget(self.stats[name])
            grid.addWidget(stat, 0, column)
            grid.setColumnStretch(column, 1)

        self.test_model = QComboBox(minimumWidth=220, accessibleName="Model to test")
        self.test_button = button("Test &Provider", self.test_provider)
        self.test_result = label("Sends one very short request, which the provider may bill.", wrap=True)
        return self.page(
            card, self.auto_tunnel, grid,
            row(button("Copy API &URL", lambda: self.copy(self.base_url, "API URL copied.")),
                button("Copy &Client Configuration", self.copy_configuration), self.dashboard_copy, None),
            row(self.test_model, self.test_button, None), self.test_result, None,
        )

    def providers_page(self) -> QWidget:
        self.provider_table = Table(["Name", "API format", "Base URL", "API key", "/v1/responses"], stretch=2)
        self.provider_table.doubleClicked.connect(lambda: self.edit_provider())
        return self.page(self.provider_table, row(
            button("&Add", self.add_provider, "primary"), button("&Edit", self.edit_provider),
            button("&Remove", self.remove_provider), None,
        ))

    def models_page(self) -> QWidget:
        self.model_table = Table(["Name", "Provider", "Provider model", "Input / cached / output price"], stretch=2)
        self.model_table.doubleClicked.connect(lambda: self.edit_model())
        return self.page(
            label("AI clients use the name on the left. Change the provider behind it at any time; "
                  "the client needs no change.", wrap=True),
            self.model_table,
            row(button("&Add", self.add_model, "primary"), button("&Edit", self.edit_model),
                button("&Remove", self.remove_model), None),
        )

    def connections_page(self) -> QWidget:
        self.url_edit = QLineEdit(readOnly=True)
        self.key_edit = QLineEdit(readOnly=True, echoMode=QLineEdit.EchoMode.Password)
        show = QCheckBox("Show key")
        show.toggled.connect(lambda on: self.key_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password))
        form = QFormLayout()
        form.addRow("&Base URL", self.url_edit)
        form.addRow("Client &key", self.key_edit)
        form.addRow("", show)
        return self.page(
            label("Roo Code: choose the provider 'OpenAI Compatible', then enter these values "
                  "and a name from the Models tab.", wrap=True),
            form,
            row(button("&Copy Client Configuration", self.copy_configuration, "primary"),
                button("&New client key", self.replace_client_key), None),
            self.remote_card(),
            None,
        )

    def remote_card(self) -> QWidget:
        self.remote_state = label(name="heading")
        self.remote_host = QLineEdit(placeholderText="ai.your-domain.com, from your own Cloudflare Tunnel")
        self.remote_team = QLineEdit(placeholderText="your-team, from your-team.cloudflareaccess.com")
        self.remote_aud = QLineEdit(placeholderText="Application Audience (AUD) tag of your Access application")
        self.tunnel_button = button("", self.toggle_tunnel, "primary")
        self.remote_button = button("", self.toggle_remote)
        self.remote_copy = button("Copy &Remote Configuration", self.copy_remote_configuration)
        self.check_button = button("Check &Tunnel", self.check_public_address)
        self.tunnel_result = label(wrap=True)
        form = QFormLayout()
        form.addRow("Public &hostname", self.remote_host)
        form.addRow("Access t&eam", self.remote_team)
        form.addRow("Access &AUD tag", self.remote_aud)
        card = QFrame(objectName="card")
        layout = QVBoxLayout(card)
        layout.addWidget(self.remote_state)
        layout.addWidget(label("Lets AI clients on other computers use the bridge through a Cloudflare Tunnel. The free "
                               "tunnel needs no account; its address changes each time you open it.", wrap=True))
        layout.addLayout(row(self.tunnel_button, self.remote_copy, self.check_button, None))
        layout.addWidget(self.tunnel_result)
        layout.addWidget(label("Or use your own tunnel, with a fixed address on your domain:", wrap=True))
        layout.addLayout(form)
        layout.addLayout(row(self.remote_button, button("Setup &Guide", self.show_guide), None))
        if remote := self.config.remote:
            self.remote_host.setText(remote.hostname)
            self.remote_team.setText(remote.access_team)
            self.remote_aud.setText(remote.access_aud)
        return card

    def logs_page(self) -> QWidget:
        self.log_table = Table(
            ["Time", "Provider", "Model", "Status", "Latency", "Tokens in", "Tokens out", "Est. cost", "Note"], stretch=8
        )
        return self.page(self.log_table, row(
            label(f"Last {MAX_LOG_ROWS} requests, kept until you close the app. Prompts and keys are never recorded."),
            None, button("&Clear", lambda: self.log_table.setRowCount(0)),
        ))

    def settings_page(self) -> QWidget:
        self.port = QSpinBox(minimum=1, maximum=65535, value=self.config.port)
        self.max_size = QSpinBox(minimum=1, maximum=1000, suffix=" MB")
        self.max_size.setValue(max(1, round(self.config.max_request_bytes / 1e6)))
        self.rate = QSpinBox(minimum=1, maximum=100_000, value=self.config.requests_per_minute, suffix=" per minute")
        for spin in (self.port, self.max_size, self.rate):
            spin.setMaximumWidth(160)
        form = QFormLayout()
        form.addRow("&Port", self.port)
        form.addRow("&Largest request", self.max_size)
        form.addRow("&Most requests", self.rate)
        form.addRow("Settings file", label(str(self.path.resolve()), wrap=True))
        return self.page(form, row(button("&Save", self.save_settings, "primary"), None), None)

    # --- state -----------------------------------------------------------------------------

    @property
    def base_url(self) -> str:
        running = self.proxy.app.state.port if self.proxy.running else self.config.port
        return f"http://127.0.0.1:{running}/v1"

    def apply(self, **changes) -> bool:
        """Save new settings and hand them to the running proxy. Requests in progress are not disturbed."""
        config = Config.model_validate({**dict(self.config), **changes})
        try:
            save_config(self.path, config)
        except OSError as exc:
            QMessageBox.critical(self, "Settings not saved", str(exc))
            return False
        self.config, self.keys = config, load_provider_keys(config)
        self.hand_over()
        self.refresh()
        return True

    @property
    def live_config(self) -> Config:
        """The saved settings, plus the free tunnel while it is open. That is never saved, so it cannot outlive the app."""
        if not self.tunnel_host:
            return self.config
        return self.config.model_copy(update={"remote": Remote(enabled=True, hostname=self.tunnel_host)})

    def hand_over(self):
        if self.proxy.running:
            self.proxy.app.state.config = self.live_config
            self.proxy.app.state.provider_keys = self.keys

    def refresh(self):
        self.provider_table.fill(
            (name, API_TYPES[p.type], p.base_url, "Stored" if name in self.keys else "Missing",
             "Supported" if p.responses_api else "Not supported")
            for name, p in self.config.providers.items()
        )
        self.model_table.fill(
            (name, r.provider, r.model, " / ".join(
                "–" if price is None else f"${price:g}" for price in (r.input_price, r.cached_input_price, r.output_price)))
            for name, r in self.config.models.items()
        )
        chosen = self.test_model.currentText()
        self.test_model.clear()
        self.test_model.addItems(self.config.models)
        self.test_model.setCurrentText(chosen)
        self.test_button.setEnabled(bool(self.config.models))
        self.key_edit.setText(self.client_key)
        self.show_stats()
        self.show_remote()

    @property
    def remote_on(self) -> bool:
        return self.config.remote is not None and self.config.remote.enabled

    def show_remote(self):
        on, remote = self.remote_on, self.live_config.remote
        guard = "Cloudflare Access and the client key" if remote and remote.access_team else "the client key only"
        text = "off"
        if on or self.tunnel_host:
            text = f"ON at https://{remote.hostname}/v1, protected by {guard}"
        elif self.tunnel.running:
            text = "closing the free tunnel…" if self.tunnel.stopping else "opening a free tunnel, up to half a minute…"
        elif self.tunnel_problem:
            text = f"off. ⚠ {self.tunnel_problem}"
        self.auto_tunnel.setChecked(bool(self.config.free_tunnel) and not on)
        self.auto_tunnel.setEnabled(not on)  # an own tunnel is on instead
        self.tunnel_button.setText("Close &Free Tunnel" if self.tunnel.running else "Open &Free Tunnel…")
        self.tunnel_button.setEnabled(not on and not (self.tunnel.running and self.tunnel.stopping))
        self.remote_button.setEnabled(not self.tunnel.running)  # one at a time: they are protected differently
        self.remote_line.setText(f"Remote access: {text}")
        self.remote_state.setText(f"Remote access: {text}")
        self.remote_button.setText("Turn &Off Remote Access" if on else "Turn &On Remote Access…")
        for copy in (self.remote_copy, self.dashboard_copy):
            copy.setEnabled(on or bool(self.tunnel_host))
        for edit in (self.remote_host, self.remote_team, self.remote_aud):
            edit.setEnabled(not on and not self.tunnel.running)  # changing the protection means turning it on, and confirming, again

    def show_status(self):
        running = self.proxy.running
        self.status.setText("● Running" if running else "○ Stopped")
        self.endpoint.setText(self.base_url)
        self.url_edit.setText(self.base_url)
        self.start_button.setEnabled(not running and not self.tunnel.running)  # a closing tunnel cannot be reopened yet
        self.stop_button.setEnabled(running)

    def show_stats(self, provider: str | None = None):
        values = {
            "Requests": str(self.total), "Successful": str(self.total - self.errors), "Errors": str(self.errors),
            "Average latency": f"{self.total_ms / self.timed / 1000:.1f} s" if self.timed else "–",
        }
        if provider or not self.stats["Active provider"].text():
            values["Active provider"] = provider or "–"
        for name, value in values.items():
            self.stats[name].setText(value)

    def add_record(self, record: Record):
        self.total += 1
        self.errors += record.status >= 400 and record.status != 499  # 499: the client cancelled
        if record.provider:
            self.timed += 1
            self.total_ms += record.ms
        self.show_stats(record.provider)
        usage = record.usage
        self.log_table.insert(0, (
            record.time.strftime("%Y-%m-%d %H:%M:%S"), record.provider or "–", record.model or "–", str(record.status),
            f"{record.ms / 1000:.2f} s" if record.provider else "–",
            f"{usage.tokens_in:,}" if usage else "–", f"{usage.tokens_out:,}" if usage else "–",
            f"${record.cost:.4f}" if record.cost is not None else "–", record.note,
        ))
        self.log_table.setRowCount(min(self.log_table.rowCount(), MAX_LOG_ROWS))

    # --- actions ---------------------------------------------------------------------------

    def start_all(self):
        if self.config.free_tunnel is None and not self.remote_on:
            self.apply(free_tunnel=self.confirm_tunnel("Answer No to use the bridge on this computer only. The app "
                                                       "remembers your answer; the Dashboard has a box to change it."))
        self.start_proxy()
        if self.proxy.running and self.config.free_tunnel and not self.remote_on:
            self.open_tunnel()

    def auto_tunnel_clicked(self, on: bool):
        self.apply(free_tunnel=on and self.confirm_tunnel("From now on, Start Proxy opens it each time."))
        if self.config.free_tunnel and self.proxy.running and not self.tunnel.running:
            self.open_tunnel()

    def start_proxy(self):
        try:
            self.proxy.start(self.live_config, self.client_key, self.keys)
        except OSError as exc:
            QMessageBox.critical(self, "Proxy not started", f"Port {self.config.port} cannot be used. Another program "
                                 f"may be using it; choose a different port in Settings.\n\n{exc}")
            return
        self.proxy.app.state.port = self.config.port
        self.show_status()

    def stop_proxy(self):
        self.stop_button.setEnabled(False)
        self.status.setText("Stopping…")
        self.proxy.stop()

    def toggle_tunnel(self):
        if self.tunnel.running:
            self.close_tunnel()
            return
        if not self.config.free_tunnel and not self.confirm_tunnel():
            return
        if not self.proxy.running:
            self.start_proxy()
        if self.proxy.running:
            self.open_tunnel()

    def confirm_tunnel(self, note: str = "") -> bool:
        return self.confirm(
            "Open a free tunnel",
            "Let other computers use the bridge, through a temporary public address?\n\n"
            "WARNING: the client key is its only protection. Anyone who gets it can use your providers at your cost.\n\n"
            "The app runs cloudflared, Cloudflare's own program, and downloads it the first time (54 MB). Cloudflare "
            "offers these tunnels for testing, without any guarantee, under https://www.cloudflare.com/website-terms/\n\n"
            f"The address works until you close the tunnel, stop the proxy or close the app. {note}",
        )

    def open_tunnel(self):
        self.tunnel_problem = ""
        self.tunnel_result.setText("Takes up to half a minute. The first time, cloudflared is downloaded too.")
        self.tunnel.start(self.proxy.app.state.port)
        self.show_remote()

    def close_tunnel(self):
        if self.tunnel.running:
            self.tunnel_host = ""  # first refuse, then disconnect
            self.hand_over()
            self.tunnel.stop()
            self.show_remote()

    def tunnel_opened(self, hostname: str):
        if self.tunnel.stopping or not self.tunnel.running:
            return
        self.tunnel_host = hostname
        self.hand_over()
        self.tunnel_result.setText("The tunnel is open. Copy Remote Configuration gives you the values for the other computer.")
        self.show_remote()

    def tunnel_closed(self, problem: str):
        self.tunnel_host, self.tunnel_problem = "", problem
        self.hand_over()
        self.tunnel_result.setText(f"⚠ {problem}" if problem else "The free tunnel is closed.")
        self.show_remote()
        self.show_status()

    def closeEvent(self, event):
        self.close_tunnel()
        self.proxy.stop(wait=5)
        event.accept()

    def test_provider(self):
        model = self.test_model.currentText()
        self.test_button.setEnabled(False)
        self.test_result.setText(f"Testing '{model}'…")
        self.in_background(try_model(self.config, self.client_key, self.keys, model), self.test_done)

    @staticmethod
    def in_background(coroutine, done: Signal):
        def work():
            try:
                result = asyncio.run(coroutine)
            except Exception as exc:  # the button must come back whatever went wrong
                result = f"The test failed ({type(exc).__name__})."
            done.emit(result)

        threading.Thread(target=work, daemon=True).start()

    def tab_opened(self, index: int):
        if self.tabs.tabText(index) == "Connections" and self.check_button.isEnabled() and not self.tunnel.running:
            self.start_tunnel_check()  # looks at this computer only

    def start_tunnel_check(self, hostname: str = ""):
        self.check_button.setEnabled(False)
        self.tunnel_result.setText("Checking…")
        self.in_background(check_tunnel(hostname), self.tunnel_checked)

    def check_public_address(self):
        if remote := self.live_config.remote if self.tunnel_host else self.entered_remote():
            self.start_tunnel_check(remote.hostname)

    def show_tunnel_result(self, text: str):
        self.tunnel_result.setText(text)
        self.check_button.setEnabled(True)

    def entered_remote(self) -> Remote | None:
        """The settings in the form, forgiving pasted addresses."""
        def bare(edit: QLineEdit) -> str:
            return edit.text().strip().lower().removeprefix("https://").split("/")[0]

        try:
            return Remote(hostname=bare(self.remote_host), access_aud=self.remote_aud.text().strip(),
                          access_team=bare(self.remote_team).removesuffix(".cloudflareaccess.com"))
        except ValidationError as exc:
            for error in exc.errors():
                if error["loc"] == ("hostname",):
                    self.tunnel_result.setText("⚠ Enter the public hostname of your tunnel, such as ai.your-domain.com.")
                    return None
            self.tunnel_result.setText(f"⚠ {readable(exc)}")
            return None

    def show_guide(self):
        dialog = QDialog(self, windowTitle="Remote access with Cloudflare Tunnel")
        text = QTextBrowser(openExternalLinks=True)
        text.setMarkdown(GUIDE.read_text(encoding="utf-8"))
        QVBoxLayout(dialog).addWidget(text)
        dialog.resize(760, 640)
        dialog.exec()

    def toggle_remote(self):
        if self.remote_on:
            self.apply(remote=self.config.remote.model_copy(update={"enabled": False}))
            return
        if (remote := self.entered_remote()) is None:
            return
        if remote.access_team:
            guard = "Each request must pass Cloudflare Access and carry the client key."
        else:
            guard = ("WARNING: Cloudflare Access is not set up here. The client key is then the only protection: "
                     "anyone who gets it can use your providers at your cost.")
        if self.confirm("Turn on remote access",
                        f"Accept requests from the internet through https://{remote.hostname}?\n\n{guard}\n\n"
                        "It stays on, also after a restart of the app, until you turn it off."):
            self.apply(remote=remote.model_copy(update={"enabled": True}))

    def show_test_result(self, text: str):
        self.test_result.setText(text)
        self.test_button.setEnabled(bool(self.config.models))

    def copy(self, text: str, message: str):
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage(message, 5000)

    def copy_configuration(self):
        model = self.test_model.currentText() or "<add a model first>"
        self.copy(
            f"Provider: OpenAI Compatible\nBase URL: {self.base_url}\nAPI Key: {self.client_key}\nModel: {model}\n",
            "Client configuration copied. It contains your client key.",
        )

    def copy_remote_configuration(self):
        remote, model = self.live_config.remote, self.test_model.currentText() or "<add a model first>"
        text = (f"Provider: OpenAI Compatible\nBase URL: https://{remote.hostname}/v1\n"
                f"API Key: {self.client_key}\nModel: {model}\n")
        if remote.access_team:
            text += ("Custom header CF-Access-Client-Id: <Client ID of your Access service token>\n"
                     "Custom header CF-Access-Client-Secret: <Client Secret of your Access service token>\n")
        self.copy(text, "Remote configuration copied. It contains your client key.")

    def confirm(self, title: str, question: str) -> bool:
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        return QMessageBox.question(self, title, question, yes | no, no) == yes

    def replace_client_key(self):
        if self.confirm("New client key", "Replace the client key? Every AI client must then be given the new one."):
            self.client_key = new_client_key()
            if self.proxy.running:
                self.proxy.app.state.client_key = self.client_key
            self.refresh()

    def save_settings(self):
        port_changed = self.port.value() != self.config.port
        size = self.config.max_request_bytes
        if self.max_size.value() != max(1, round(size / 1e6)):  # keep an exact value set by hand in the file
            size = self.max_size.value() * 1_000_000
        if self.apply(port=self.port.value(), max_request_bytes=size, requests_per_minute=self.rate.value()):
            self.show_status()
            waits = port_changed and self.proxy.running
            self.statusBar().showMessage(
                "Saved. Stop and start the proxy to use the new port." if waits else "Saved.", 8000)

    def add_provider(self):
        dialog = ProviderDialog(self, self.config.providers)
        if dialog.exec():
            self.apply(providers={**self.config.providers, dialog.result_name: dialog.result_provider})

    def edit_provider(self):
        if name := self.provider_table.selected_name():
            dialog = ProviderDialog(self, (), name, self.config.providers[name], name in self.keys)
            if dialog.exec():
                self.apply(providers={**self.config.providers, name: dialog.result_provider})

    def remove_provider(self):
        if not (name := self.provider_table.selected_name()):
            return
        used = [model for model, route in self.config.models.items() if route.provider == name]
        models = f"\n\nThese models use it and will be removed too: {', '.join(used)}" if used else ""
        if self.confirm("Remove provider", f"Remove '{name}' and its stored API key?{models}"):
            if self.apply(
                providers={k: v for k, v in self.config.providers.items() if k != name},
                models={k: v for k, v in self.config.models.items() if k not in used},
            ):
                delete_secret(provider_key_name(name))

    def add_model(self):
        if not self.config.providers:
            QMessageBox.information(self, "Add model", "Add a provider first.")
            return
        dialog = ModelDialog(self, self.config.models, self.config.providers)
        if dialog.exec():
            self.apply(models={**self.config.models, dialog.result_name: dialog.result_route})

    def edit_model(self):
        if name := self.model_table.selected_name():
            dialog = ModelDialog(self, self.config.models, self.config.providers, name, self.config.models[name])
            if dialog.exec():
                self.apply(models={
                    (dialog.result_name if k == name else k): (dialog.result_route if k == name else v)
                    for k, v in self.config.models.items()
                })

    def remove_model(self):
        if (name := self.model_table.selected_name()) and self.confirm("Remove model", f"Remove '{name}'?"):
            self.apply(models={k: v for k, v in self.config.models.items() if k != name})


def run(path: Path) -> int:
    app = QApplication([])
    app.setStyle("Fusion")  # follows the Windows light or dark setting
    app.setStyleSheet(STYLE)
    try:
        config = load_config(path) if path.exists() else Config(providers={}, models={})
        window = MainWindow(path, config, get_secret(CLIENT_KEY) or new_client_key())
    except (ValueError, OSError, KeyringError) as exc:
        QMessageBox.critical(None, "AI API Bridge", f"Could not load {path}:\n\n{readable(exc)}")
        return 1
    window.show()
    return app.exec()
