"""Telegram router intake closes before a migration and resumes without dropping updates."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.control_socket import router_pdf_ingress, router_pdf_ingress_verb
from plugins.platforms.telegram.adapter import TelegramAdapter


def _adapter(updater):
    adapter = object.__new__(TelegramAdapter)
    adapter._app = SimpleNamespace(updater=updater)
    adapter._webhook_mode = False
    adapter._polling_teardown_started = False
    adapter._polling_progress_accepting = True
    adapter._polling_generation = 7
    adapter._polling_error_callback_ref = object()
    adapter._inflight_update_ids = {}
    adapter._batch_pdf_xlsx_flow = SimpleNamespace(requests={}, operations={}, processes={})
    adapter._pdf_xlsx_flow = SimpleNamespace(requests={})
    adapter._cancel_task_attr = AsyncMock()
    adapter._start_polling_once = AsyncMock()
    adapter._router_pdf_paused = False
    return adapter


def test_restart_after_pause_does_not_redeliver_processed_updates():
    async def scenario():
        cleanup = object()
        server = SimpleNamespace(confirmed_offset=10, updates=[10, 11])
        updater = SimpleNamespace(running=True, _Updater__polling_cleanup_cb=cleanup)
        adapter = _adapter(updater)
        adapter._inflight_update_ids["update"] = object()

        async def stop_and_drain():
            adapter._inflight_update_ids.clear()
            updater.running = False

        updater.stop = AsyncMock(side_effect=stop_and_drain)

        async def start(app, *, drop_pending_updates, error_callback):
            assert drop_pending_updates is False
            updater.running = True

        adapter._start_polling_once = AsyncMock(side_effect=start)
        paused = await adapter.pause_router_pdf_ingress()
        assert paused["paused"] is True
        assert paused["polling"] is False
        assert paused["inflight_updates"] == 0
        assert updater._Updater__polling_cleanup_cb is cleanup

        # A fresh adapter starts after the offset confirmed by the normal read-receipt:
        # processed update 10 is not redelivered; update 11, not yet fetched, arrives.
        fresh_updates = [update for update in server.updates if update > server.confirmed_offset]
        assert fresh_updates == [11]

        resumed = await adapter.resume_router_pdf_ingress()
        assert resumed["paused"] is False
        assert resumed["polling"] is True
        assert updater._Updater__polling_cleanup_cb is cleanup
        adapter._start_polling_once.assert_awaited_once()

    asyncio.run(scenario())


def test_pending_batch_request_fails_closed_and_can_resume():
    async def scenario():
        updater = SimpleNamespace(running=True, stop=AsyncMock())
        adapter = _adapter(updater)
        adapter._batch_pdf_xlsx_flow.requests["batch"] = object()
        adapter._start_polling_once = AsyncMock(side_effect=lambda *args, **kwargs: setattr(updater, "running", True))

        with pytest.raises(RuntimeError, match="router_pdf_pending_work"):
            await adapter.pause_router_pdf_ingress()
        assert adapter.router_pdf_ingress_status()["paused"] is False
        assert adapter._start_polling_once.await_count == 1

        await adapter.resume_router_pdf_ingress()
        assert adapter.router_pdf_ingress_status()["paused"] is False

    asyncio.run(scenario())


def test_inflight_update_timeout_does_not_accredit_quiescence():
    async def scenario():
        updater = SimpleNamespace(running=True)
        adapter = _adapter(updater)

        async def stop():
            updater.running = False

        updater.stop = AsyncMock(side_effect=stop)
        adapter._inflight_update_ids["update"] = object()

        with pytest.raises(RuntimeError, match="router_pdf_pending_work"):
            await adapter.pause_router_pdf_ingress(timeout=0)
        assert adapter.router_pdf_ingress_status()["paused"] is False
        assert adapter.router_pdf_ingress_status()["inflight_updates"] == 1
        assert adapter._start_polling_once.await_count == 1

    asyncio.run(scenario())


def test_control_verb_runs_adapter_action_on_gateway_loop():
    async def scenario():
        adapter = _adapter(SimpleNamespace(running=False))
        handler = router_pdf_ingress_verb(SimpleNamespace(adapters={"telegram": adapter}), asyncio.get_running_loop())
        result = await asyncio.to_thread(handler, {"action": "status"})
        assert result["action"] == "status"
        assert result["paused"] is False
        assert result["polling"] is False

    asyncio.run(scenario())


def test_client_sends_router_action(monkeypatch, tmp_path):
    observed = {}
    monkeypatch.setattr(
        "gateway.control_socket.query_gateway_control",
        lambda home, verb, *, params, timeout: observed.update(
            home=home, verb=verb, params=params, timeout=timeout
        ) or {"action": "pause", "paused": True},
    )
    result = router_pdf_ingress(tmp_path, "pause", timeout=9)
    assert observed == {"home": tmp_path, "verb": "router-pdf-ingress", "params": {"action": "pause"}, "timeout": 9}
    assert result["paused"] is True
