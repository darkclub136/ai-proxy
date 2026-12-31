"""The desktop app, driven through its real widgets without showing a window."""

import os
import socket

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
import pytest
from fastapi.responses import JSONResponse
from PySide6.QtWidgets import QApplication, QMessageBox

from bridge import config as bridge_config
from bridge import ui
from bridge.config import Config, load_config
from conftest import CLIENT_KEY, PROVIDER_KEY, wait_until


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def saved_keys(monkeypatch):
    keys = {}
    monkeypatch.setattr(bridge_config.keyring, "get_password", lambda _, name: keys.get(name))
    monkeypatch.setattr(bridge_config.keyring, "set_password", lambda _, name, value: keys.update({name: value}))
    monkeypatch.setattr(bridge_config.keyring, "delete_password", lambda _, name: keys.pop(name))
    return keys


@pytest.fixture
def window(app, upstream, saved_keys, tmp_path):
    saved_keys["provider:mock"] = PROVIDER_KEY
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    config = Config.model_validate({
        "port": port,
        "providers": {"mock": {"base_url": upstream.url, "max_retries": 0}},
        "models": {"public": {"provider": "mock", "model": "real", "input_price": 1, "output_price": 1}},
    })
    window = ui.MainWindow(tmp_path / "config.json", config, CLIENT_KEY)
    yield window
    window.close()


def until(condition):
    def check():
        QApplication.processEvents()
        return condition()
    wait_until(check)


def ask(window, key=CLIENT_KEY, model="public"):
    return httpx.post(f"{window.base_url}/chat/completions", headers={"authorization": f"Bearer {key}"},
                      json={"model": model, "messages": []})


def answer_with(monkeypatch, answer):
    monkeypatch.setattr(QMessageBox, "question", lambda *args: answer)


def test_start_serve_count_and_stop(window, upstream):
    upstream.script = [JSONResponse({"usage": {"prompt_tokens": 1000, "completion_tokens": 500}})]
    window.start_button.click()
    until(lambda: window.proxy._server.started)
    assert "Running" in window.status.text() and not window.start_button.isEnabled()

    assert ask(window).status_code == 200
    assert ask(window, key="wrong").status_code == 401
    until(lambda: window.log_table.rowCount() == 2)
    stats = {name: widget.text() for name, widget in window.stats.items()}
    assert (stats["Active provider"], stats["Requests"], stats["Successful"], stats["Errors"]) == ("mock", "2", "1", "1")
    logged = [window.log_table.item(1, column).text() for column in range(1, 8)]
    assert logged[:3] == ["mock", "public", "200"] and logged[4:] == ["1,000", "500", "$0.0015"]

    window.stop_button.click()
    until(lambda: "Stopped" in window.status.text())
    assert window.start_button.isEnabled()
    with pytest.raises(httpx.ConnectError):
        ask(window)


def test_changes_reach_the_running_proxy_and_the_file(window, upstream, saved_keys):
    upstream.script = [JSONResponse({})]
    window.start_proxy()
    until(lambda: window.proxy._server.started)

    dialog = ui.ModelDialog(window, window.config.models, window.config.providers)
    dialog.name.setText("second")
    dialog.model.setText("other")
    dialog.prices["input_price"].setText("0,5")
    dialog.accept()
    window.apply(models={**window.config.models, dialog.result_name: dialog.result_route})
    assert ask(window, model="second").status_code == 200
    assert upstream.requests[0][1]["model"] == "other"
    saved = load_config(window.path)
    assert saved == window.config and saved.models["second"].input_price == 0.5
    assert PROVIDER_KEY not in window.path.read_text()


def test_port_in_use_is_reported(window, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: shown.append(args[-1]))
    with socket.create_server(("127.0.0.1", 0)) as taken:
        window.config = window.config.model_copy(update={"port": taken.getsockname()[1]})
        window.start_proxy()
    assert "cannot be used" in shown[0] and "Stopped" in window.status.text()


def test_provider_dialog_presets_errors_and_key(window, saved_keys):
    dialog = ui.ProviderDialog(window, window.config.providers)
    dialog.preset.setCurrentText("anthropic")
    assert dialog.name.text() == "anthropic" and dialog.type.currentData() == "anthropic"
    assert not dialog.responses.isEnabled() and "temperature" in dialog.note.text()

    dialog.preset.setCurrentText("custom")
    dialog.name.setText("mock")
    dialog.accept()
    assert "already exists" in dialog.error.text()
    dialog.name.setText("mine")
    dialog.accept()
    assert "full address" in dialog.error.text() and not hasattr(dialog, "result_provider")
    assert "provider:mine" not in saved_keys

    dialog.preset.setCurrentText("opencode-go")
    dialog.headers.setPlainText("X-Title: a:b")
    dialog.key.setText(" sk-new ")
    dialog.accept()
    assert dialog.result() == dialog.DialogCode.Accepted
    assert dialog.result_provider.session_header == "x-opencode-session"
    assert dialog.result_provider.headers == {"X-Title": "a:b"}
    assert saved_keys["provider:opencode-go"] == "sk-new"


def test_removing_a_provider_asks_then_removes_its_models_and_key(window, monkeypatch, saved_keys):
    window.provider_table.selectRow(0)
    answer_with(monkeypatch, QMessageBox.StandardButton.No)
    window.remove_provider()
    assert "mock" in window.config.providers and "provider:mock" in saved_keys
    answer_with(monkeypatch, QMessageBox.StandardButton.Yes)
    window.remove_provider()
    assert load_config(window.path) == window.config
    assert not window.config.providers and not window.config.models and not saved_keys


@pytest.mark.parametrize("reply, expected", [
    (JSONResponse({"choices": []}), "mock works"),
    (JSONResponse({"error": {"message": "no credit"}}, 402), "mock failed (HTTP 402): no credit"),
])
def test_provider_test_works_while_the_proxy_is_stopped(window, upstream, reply, expected):
    upstream.script = [reply]
    window.test_button.click()
    until(window.test_button.isEnabled)
    assert expected in window.test_result.text()


def test_copied_configuration_and_new_client_key(window, monkeypatch, saved_keys):
    window.copy_configuration()
    text = QApplication.clipboard().text()
    assert f"Base URL: {window.base_url}\nAPI Key: {CLIENT_KEY}\nModel: public" in text
    answer_with(monkeypatch, QMessageBox.StandardButton.Yes)
    window.replace_client_key()
    assert window.key_edit.text() == window.client_key == saved_keys["client-key"] != CLIENT_KEY


def test_settings_keep_an_exact_size_set_by_hand(window):
    window.apply(max_request_bytes=1_234_567)
    window.max_size.setValue(1)
    window.save_settings()
    assert window.config.max_request_bytes == 1_234_567
    window.max_size.setValue(5)
    window.save_settings()
    assert load_config(window.path).max_request_bytes == 5_000_000


def fill_remote(window, host="https://AI.example.com/v1", team="https://my-team.cloudflareaccess.com", aud="abc123"):
    window.remote_host.setText(host)
    window.remote_team.setText(team)
    window.remote_aud.setText(aud)


def ask_remotely(window):
    return httpx.get(f"{window.base_url}/models",
                     headers={"authorization": f"Bearer {CLIENT_KEY}", "host": "ai.example.com", "cf-ray": "x"})


def test_remote_access_needs_a_yes_and_can_be_turned_off(window, monkeypatch):
    asked = []

    def answer(button):
        monkeypatch.setattr(QMessageBox, "question", lambda *args: asked.append(args[2]) or button)

    window.start_proxy()
    until(lambda: window.proxy._server.started)
    fill_remote(window, team="", aud="")
    answer(QMessageBox.StandardButton.No)
    window.remote_button.click()
    assert "WARNING" in asked[-1] and not window.remote_on
    assert ask_remotely(window).json()["error"]["code"] == "remote_access_off"

    answer(QMessageBox.StandardButton.Yes)
    window.remote_button.click()
    assert load_config(window.path).remote.enabled and "ON at https://ai.example.com/v1" in window.remote_line.text()
    assert not window.remote_team.isEnabled()
    assert ask_remotely(window).status_code == 200

    window.remote_button.click()
    assert not load_config(window.path).remote.enabled and window.remote_line.text().endswith("off")
    assert ask_remotely(window).status_code == 403

    fill_remote(window)
    window.remote_button.click()
    assert "WARNING" not in asked[-1] and len(asked) == 3
    assert window.config.remote.access_team == "my-team"
    assert ask_remotely(window).json()["error"]["code"] == "access_required"
    window.copy_remote_configuration()
    text = QApplication.clipboard().text()
    assert "Base URL: https://ai.example.com/v1\n" in text and "CF-Access-Client-Secret" in text


def test_incomplete_remote_settings_are_explained(window, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", lambda *args: pytest.fail("must not ask"))
    fill_remote(window, host="")
    window.remote_button.click()
    assert "public hostname" in window.tunnel_result.text()
    fill_remote(window, aud="")
    window.remote_button.click()
    assert "both the team name and the AUD tag" in window.tunnel_result.text()
    assert window.config.remote is None


def test_tunnel_check_shows_its_result(window, monkeypatch):
    seen = []

    async def check(hostname=""):
        seen.append(hostname)
        return "Tunnel: fine"

    monkeypatch.setattr(ui, "check_tunnel", check)
    fill_remote(window)
    window.tabs.setCurrentIndex(3)
    until(window.check_button.isEnabled)
    window.check_button.click()
    until(window.check_button.isEnabled)
    assert seen == ["", "ai.example.com"] and window.tunnel_result.text() == "Tunnel: fine"


def test_guide_opens_and_settings_folder_is_created(window, monkeypatch, tmp_path):
    shown = []
    monkeypatch.setattr(ui.QDialog, "exec", lambda dialog: shown.append(dialog.findChild(ui.QTextBrowser).toPlainText()))
    window.show_guide()
    assert "Create the tunnel" in shown[0]
    window.path = tmp_path / "new" / "folder" / "config.json"
    assert window.apply() and load_config(window.path) == window.config
