import asyncio
import threading

import httpx
import pytest
import yaml

import container_server
from config_store import ConfigStore
from container_config import ConfigurationError, ContainerSettings
from runtime import Runtime
from test_portable_send_api import _send_config


class Harness:
    """Run the runtime on its own loop, as uvicorn does, and call it from other threads."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        self.inbox, self.started = asyncio.Queue(), threading.Event()

        async def send(message):
            self.started.set()

        self.inbox.put_nowait({"type": "lifespan.startup"})
        self.life = asyncio.run_coroutine_threadsafe(
            self.runtime({"type": "lifespan"}, self.inbox.get, send), self.loop)
        assert self.started.wait(10)
        return self

    def __exit__(self, *args):
        self.loop.call_soon_threadsafe(self.inbox.put_nowait, {"type": "lifespan.shutdown"})
        self.life.result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()

    def request(self, method, path, **kwargs):
        async def run():
            transport = httpx.ASGITransport(app=self.runtime)
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run_coroutine_threadsafe(run(), self.loop)


@pytest.fixture
def store(tmp_path, monkeypatch):
    path, _ = _send_config(tmp_path)
    monkeypatch.setenv("MAIL_SENDER_SEND_DB", str(tmp_path / "db" / "audit.sqlite"))
    store = ConfigStore(path, tmp_path / "console")
    store.prepare()
    return store


def _names(harness, token="direct-token-0123456789-abcdefgh"):
    response = harness.request("POST", "/mcp", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-03-26",
    }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).result(10)
    if response.status_code != 200:
        return response.status_code
    return {tool["name"] for tool in response.json()["result"]["tools"]}


def _with(settings, **changes):
    return ContainerSettings.model_validate({**settings.model_dump(), **changes})


def test_new_settings_apply_without_a_restart(store):
    with Harness(Runtime(store, container_server.build_app)) as harness:
        assert "prepare_email" in _names(harness)
        settings = _with(store.load(), mode="drafts")
        harness.runtime.apply(settings, lambda: store.save(settings))
        assert "prepare_email" not in _names(harness)
        assert store.active == store.managed and store.load().mode == "drafts"


def test_failed_change_keeps_the_running_settings(store):
    with Harness(Runtime(store, container_server.build_app)) as harness:
        broken = store.load().model_dump()
        broken["imap"]["password_file"] = "/does/not/exist"
        committed = []
        with pytest.raises(ConfigurationError):
            harness.runtime.apply(ContainerSettings.model_validate(broken), lambda: committed.append(1))

        def cannot_save():
            raise OSError("disk full")

        with pytest.raises(OSError):
            harness.runtime.apply(_with(store.load(), mode="drafts"), cannot_save)
        assert committed == [] and store.active == store.mounted
        assert "prepare_email" in _names(harness)


def test_running_request_finishes_with_the_replaced_settings(store):
    release, entered = threading.Event(), threading.Event()

    def build(settings):
        app = container_server.build_app(settings)

        async def slow(_request):
            from starlette.responses import PlainTextResponse
            entered.set()
            await asyncio.to_thread(release.wait, 10)
            return PlainTextResponse(settings.mode)

        app.add_route("/slow", slow)
        return app

    with Harness(Runtime(store, build)) as harness:
        running = harness.request("GET", "/slow")
        assert entered.wait(10)
        harness.runtime.apply(_with(store.load(), mode="drafts"), lambda: None)
        assert harness.request("GET", "/healthz").result(10).json()["mode"] == "drafts"
        release.set()
        assert running.result(10).text == "send"


def test_broken_settings_leave_the_process_running_for_repair(store):
    good = store.mounted.read_text()
    store.mounted.write_text("version: 7\n")
    with Harness(Runtime(store, container_server.build_app)) as harness:
        assert _names(harness) == 503
        assert harness.request("GET", "/healthz").result(10).json() == {"status": "configuration_error"}
        assert harness.runtime.error
        settings = ContainerSettings.model_validate(yaml.safe_load(good))
        harness.runtime.apply(settings, lambda: store.save(settings))
        assert "prepare_email" in _names(harness) and harness.runtime.error is None


def test_store_keeps_secrets_private_and_removes_only_unused_ones(store):
    used, unused = store.add_file("imap-password", b"one"), store.add_file("imap-password", b"two")
    raw = store.load().model_dump()
    raw["imap"]["password_file"] = used
    store.save(ContainerSettings.model_validate(raw))
    store.remove_unused_files()
    assert [str(path) for path in store.files.iterdir()] == [used] and unused
    assert store.managed.stat().st_mode & 0o777 == 0o600
    assert store.files.stat().st_mode & 0o777 == 0o700
    store.reset()
    assert store.active == store.mounted
