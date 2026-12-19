import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from plugins.platforms.telegram.batch_pdf_xlsx_flow import BatchPdfXlsxFlow


def test_start_requests_supported_archive_and_inspection_offers_process_cancel(monkeypatch, tmp_path):
    async def scenario():
        import plugins.platforms.telegram.batch_pdf_xlsx_flow as module
        monkeypatch.setattr(module, "InlineKeyboardButton", lambda text, callback_data: {"text": text, "callback_data": callback_data})
        monkeypatch.setattr(module, "InlineKeyboardMarkup", lambda rows: rows)
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        flow.input_cache = tmp_path / "cache"
        flow.batch_root = tmp_path / "batches"
        query = SimpleNamespace(answer=AsyncMock())
        prompt = SimpleNamespace(edit_text=AsyncMock())
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock(side_effect=[None, prompt])))
        telegram_file = SimpleNamespace(download_to_drive=AsyncMock(side_effect=lambda custom_path: Path(custom_path).write_bytes(b"7Z")))
        document = SimpleNamespace(file_name="lote.7z", file_size=100, get_file=AsyncMock(return_value=telegram_file))
        message = SimpleNamespace(chat_id=20, message_thread_id=None, from_user=SimpleNamespace(id=10), document=document)
        result = {"batch_id": "abc", "digest": "d" * 64, "groups": [{
            "contributor_name": "Empresa", "entity_name": "Banco", "pdf_count": 12,
            "currency": "ARS", "periods": ["2025/06", "2025/07", "2025/08", "2025/09", "2025/10", "2025/11", "2025/12", "2026/01", "2026/02", "2026/03", "2026/04", "2026/05"],
            "period_start": "2025/06", "period_end": "2026/05", "distinct_period_count": 12,
            "is_contiguous": True, "is_twelve_month_period": True,
            "missing_periods": [], "repeated_periods": [],
        }], "pdf_count": 12, "problems": [], "status": "AWAITING_CONFIRMATION", "warnings": []}
        monkeypatch.setattr(flow, "_run", AsyncMock(return_value=result))
        monkeypatch.setattr(flow, "_command", lambda *args: list(args))
        preserved = flow.batch_root / "abc" / "original.7z"
        preserved.parent.mkdir(parents=True)
        preserved.write_bytes(b"7Z")

        assert await flow.callback(adapter, query, "bx:start", 20, None, "10")
        assert await flow.document(adapter, message)

        query.answer.assert_awaited_once_with("Lote de resúmenes bancarios → Excel")
        request_text = adapter._bot.send_message.await_args_list[0].kwargs["text"]
        assert "ZIP, RAR o 7Z" in request_text
        prompt.edit_text.assert_awaited_once()
        markup = prompt.edit_text.await_args.kwargs["reply_markup"]
        assert [[button["text"] for button in row] for row in markup] == [
            ["✅  Procesar lote"],
            ["✕  Cancelar" + "\u2800" * 3],
        ]
        callbacks = [button["callback_data"] for row in markup for button in row]
        assert callbacks == ["bx:p:abc", "bx:c:abc"]
        text = prompt.edit_text.await_args.args[0]
        assert "se generará 1 XLSX" in text
        assert "12 PDFs, ARS" in text
        assert "2025/06 a 2026/05" in text
        assert "12 meses consecutivos" in text
        assert not any(flow.input_cache.glob("*"))

    asyncio.run(scenario())


def test_pending_batch_rejects_pdf_with_real_reason_before_executor(tmp_path):
    async def scenario():
        history = SimpleNamespace(reject=AsyncMock())
        flow = BatchPdfXlsxFlow(project_dir=tmp_path, history=history)
        flow._run = AsyncMock()
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()))
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=20,
            message_id=21,
            message_thread_id=None,
            from_user=SimpleNamespace(id=10),
            document=SimpleNamespace(file_name="extracto.pdf", file_size=100),
        )

        await flow.callback(adapter, query, "bx:start", 20, None, "10")
        assert await flow.document(adapter, message) is True

        flow._run.assert_not_awaited()
        assert history.reject.await_args.kwargs["operation"] == "lote_resumen_bancario_xlsx"
        assert history.reject.await_args.kwargs["reason_code"] == "lote_pendiente"
        assert "pedido de lote pendiente" in history.reject.await_args.kwargs["reason_text"]

    asyncio.run(scenario())


def test_blocked_inspection_lists_problem_and_preserved_archive(monkeypatch, tmp_path):
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        flow.input_cache = tmp_path / "cache"
        prompt = SimpleNamespace(edit_text=AsyncMock())
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock(side_effect=[None, prompt])))
        query = SimpleNamespace(answer=AsyncMock())
        telegram_file = SimpleNamespace(download_to_drive=AsyncMock(side_effect=lambda custom_path: Path(custom_path).write_bytes(b"ZIP")))
        message = SimpleNamespace(chat_id=20, message_thread_id=None, from_user=SimpleNamespace(id=10), document=SimpleNamespace(file_name="lote.zip", file_size=100, get_file=AsyncMock(return_value=telegram_file)))
        monkeypatch.setattr(flow, "_run", AsyncMock(return_value={"status": "BLOCKED", "problems": [{"member_name": "enero.pdf", "reason": "contribuyente_no_identificado"}]}))
        monkeypatch.setattr(flow, "_command", lambda *args: list(args))
        await flow.callback(adapter, query, "bx:start", 20, None, "10")
        await flow.document(adapter, message)
        text = prompt.edit_text.await_args.args[0]
        assert "enero.pdf" in text
        assert "original quedó conservado" in text

    asyncio.run(scenario())


def test_preview_reports_missing_and_repeated_periods(monkeypatch, tmp_path):
    async def scenario():
        import plugins.platforms.telegram.batch_pdf_xlsx_flow as module
        monkeypatch.setattr(module, "InlineKeyboardButton", lambda text, callback_data: {"text": text, "callback_data": callback_data})
        monkeypatch.setattr(module, "InlineKeyboardMarkup", lambda rows: rows)
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        flow.input_cache = tmp_path / "cache"
        flow.batch_root = tmp_path / "batches"
        prompt = SimpleNamespace(edit_text=AsyncMock())
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock(side_effect=[None, prompt])))
        query = SimpleNamespace(answer=AsyncMock())
        telegram_file = SimpleNamespace(download_to_drive=AsyncMock(side_effect=lambda custom_path: Path(custom_path).write_bytes(b"ZIP")))
        message = SimpleNamespace(chat_id=20, message_thread_id=None, from_user=SimpleNamespace(id=10), document=SimpleNamespace(file_name="lote.zip", file_size=100, get_file=AsyncMock(return_value=telegram_file)))
        result = {"batch_id": "abc", "digest": "d" * 64, "groups": [{
            "contributor_name": "Empresa", "entity_name": "Banco", "pdf_count": 3,
            "currency": "ARS", "periods": ["2025/11", "2026/01"],
            "period_start": "2025/11", "period_end": "2026/01", "distinct_period_count": 2,
            "is_contiguous": False, "is_twelve_month_period": False,
            "missing_periods": ["2025/12"], "repeated_periods": ["2026/01"],
        }], "pdf_count": 3, "problems": [], "status": "AWAITING_CONFIRMATION", "warnings": []}
        monkeypatch.setattr(flow, "_run", AsyncMock(return_value=result))
        monkeypatch.setattr(flow, "_command", lambda *args: list(args))

        await flow.callback(adapter, query, "bx:start", 20, None, "10")
        await flow.document(adapter, message)

        text = prompt.edit_text.await_args.args[0]
        assert "faltan los períodos 2025/12" in text
        assert "más de un PDF para 2026/01" in text

    asyncio.run(scenario())


def test_process_delivers_each_group_and_marks_it(monkeypatch, tmp_path):
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        output = tmp_path / "grupo.xlsx"
        output.write_bytes(b"xlsx")
        query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock())
        adapter = SimpleNamespace(send_document=AsyncMock(return_value=SimpleNamespace(success=True)))
        flow._status = AsyncMock(return_value={"digest": "a" * 64})
        flow._command = lambda *args: list(args)
        flow._run = AsyncMock(side_effect=[{"status": "COMPLETED", "outputs": [{"path": str(output), "sha256": "b" * 64, "document_count": 2, "row_count": 9, "delivered": False}]}, {"status": "OK"}])

        assert await flow.callback(adapter, query, "bx:p:batch-1", 20, None, "10")

        adapter.send_document.assert_awaited_once()
        assert flow._run.await_count == 2
        assert "Se entregaron 1" in query.edit_message_text.await_args.args[0]

    asyncio.run(scenario())


def test_process_warns_about_unbalanced_output_in_caption_and_final_message(tmp_path):
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        output = tmp_path / "grupo.xlsx"
        output.write_bytes(b"xlsx")
        query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock())
        adapter = SimpleNamespace(send_document=AsyncMock(return_value=SimpleNamespace(success=True)))
        flow._status = AsyncMock(return_value={"digest": "a" * 64})
        flow._command = lambda *args: list(args)
        flow._run = AsyncMock(side_effect=[
            {"status": "COMPLETED", "outputs": [{
                "path": str(output), "sha256": "b" * 64, "document_count": 1, "row_count": 4,
                "delivered": False, "conversion_incomplete": True,
            }]},
            {"status": "OK"},
        ])

        assert await flow.callback(adapter, query, "bx:p:batch-1", 20, None, "10")

        assert "no coincide con el saldo final" in adapter.send_document.await_args.kwargs["caption"]
        assert "Atención: el saldo inicial más los movimientos no coincide con el saldo final" in query.edit_message_text.await_args.args[0]

    asyncio.run(scenario())


def test_real_subprocess_timeout_reaps_parent_and_releases_slot(tmp_path):
    import sys
    import pytest
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        flow.timeout_seconds = .15
        with pytest.raises(TimeoutError):
            await flow._run("key", [sys.executable, "-c", "import time; time.sleep(30)"])
        assert not flow.processes
        # El segundo proceso prueba que el slot quedó libre, no velocidad de arranque.
        flow.timeout_seconds = 5
        result = await flow._run("key", [sys.executable, "-c", 'print("{\\"status\\":\\"OK\\"}")'])
        assert result == {"status": "OK"}
    asyncio.run(scenario())


def test_real_process_reports_progress_preserves_json_and_cancels(tmp_path):
    import sys
    import pytest
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        progress = AsyncMock()
        result = await flow._run("key", [sys.executable, "-c",
            'import sys; print("progress=inspecting:10/50", file=sys.stderr, flush=True); print("{\\"status\\":\\"OK\\"}")'], progress)
        assert result == {"status": "OK"}
        progress.assert_awaited_once_with("inspecting:10/50")
        task = asyncio.create_task(flow._run("key", [sys.executable, "-c", "import time; time.sleep(30)"]))
        for _ in range(100):
            if "key" in flow.processes:
                break
            await asyncio.sleep(.01)
        proc = flow.processes["key"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert proc.returncode is not None
        assert not flow.processes
    asyncio.run(scenario())


def test_duplicate_click_and_stale_cancel_do_not_start_or_stop_work(tmp_path):
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        key = flow._key(20, None, "10")
        flow.operations[key] = asyncio.current_task()
        flow.active_ids[key] = "current"
        flow._run = AsyncMock()
        query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock())
        assert await flow.callback(None, query, "bx:p:current", 20, None, "10")
        assert await flow.callback(None, query, "bx:c:stale", 20, None, "10")
        flow._run.assert_not_awaited()
        assert key in flow.operations
    asyncio.run(scenario())


def test_processing_progress_keeps_cancel_and_error_keeps_retry(tmp_path):
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        flow._status = AsyncMock(return_value={"digest": "a"*64})
        flow._command = lambda *args: list(args)
        async def run(key, command, progress):
            await progress("processing:2/50")
            await progress("waiting:30")
            return {"status": "FAILED", "reason": "test"}
        flow._run = run
        query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock())
        assert await flow.callback(None, query, "bx:p:batch", 20, None, "10")
        for call in query.edit_message_text.await_args_list:
            assert call.kwargs.get("reply_markup") is not None
        assert not flow.operations
    asyncio.run(scenario())


def test_processing_progress_counts_parts_not_source_pdfs(tmp_path):
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        flow._status = AsyncMock(return_value={"digest": "a" * 64})
        flow._command = lambda *args: list(args)

        async def run(key, command, progress):
            await progress("processing:3/3")
            await progress("rendering:1/3")
            return {"status": "FAILED", "reason": "test"}

        flow._run = run
        query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock())

        assert await flow.callback(None, query, "bx:p:batch", 20, None, "10")

        messages = [call.args[0] for call in query.edit_message_text.await_args_list]
        assert "Procesando partes 3 de 3…" in messages
        assert "Preparando XLSX 1 de 3…" in messages
        assert "Procesando PDF 3 de 3…" not in messages

    asyncio.run(scenario())


def test_inspection_failure_keeps_uploaded_archive(monkeypatch, tmp_path):
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        flow.input_cache = tmp_path / "cache"
        prompt = SimpleNamespace(edit_text=AsyncMock())
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock(side_effect=[None, prompt])))
        query = SimpleNamespace(answer=AsyncMock())
        telegram_file = SimpleNamespace(download_to_drive=AsyncMock(side_effect=lambda custom_path: Path(custom_path).write_bytes(b"ZIP")))
        message = SimpleNamespace(chat_id=20, message_thread_id=None, from_user=SimpleNamespace(id=10),
            document=SimpleNamespace(file_name="lote.zip", file_size=100, get_file=AsyncMock(return_value=telegram_file)))
        flow._run = AsyncMock(side_effect=TimeoutError())
        flow._command = lambda *args: list(args)
        await flow.callback(adapter, query, "bx:start", 20, None, "10")
        await flow.document(adapter, message)
        kept = list(flow.input_cache.glob("*/lote.zip"))
        assert len(kept) == 1 and kept[0].read_bytes() == b"ZIP"
        assert not flow.operations
    asyncio.run(scenario())


def test_real_cancellation_terminates_descendant(tmp_path):
    import sys
    import os
    import pytest
    async def scenario():
        flow = BatchPdfXlsxFlow(project_dir=tmp_path)
        code = ("import subprocess,sys,signal,time; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                "signal.signal(signal.SIGTERM,lambda *args:(p.wait(),sys.exit(0))); "
                "time.sleep(60)")
        task = asyncio.create_task(flow._run("child-test", [sys.executable, "-c", code]))
        child_pid = None
        for _ in range(200):
            proc = flow.processes.get("child-test")
            if proc:
                children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children").read_text().split()
                if children:
                    child_pid = int(children[0])
                    await asyncio.sleep(.05)
                    break
            await asyncio.sleep(.01)
        assert child_pid
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
        assert not flow.processes
    asyncio.run(scenario())


def test_history_registers_consolidated_once_per_run_and_closes_each_pdf(tmp_path):
    """Ágora #148: antes el consolidado quedaba registrado una vez por ítem (doce veces en la corrida 20462)."""
    from plugins.platforms.telegram.bot_run_history import RunHandle

    async def scenario():
        history = SimpleNamespace(attach_run=AsyncMock(), finish_item=AsyncMock())
        flow = BatchPdfXlsxFlow(project_dir=tmp_path, history=history)
        flow.clients_root = tmp_path
        output = tmp_path / "estudios" / "1" / "20111111112" / "2026" / "05" / "bancos" / "consolidado.xlsx"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"xlsx")
        run = RunHandle(40, 1, 1, None)
        documents = [
            {"member_name": f"{name}.pdf", "id_contribuyente": 3, "entity_code": "bco", "currency": "ARS",
             "account_key": "cuenta-1", "period": "2026/05", "rows_ok": 4}
            for name in ("uno", "dos", "tres")
        ]
        items = {f"{name}.pdf": {"id_item": index, "estado": "en_curso"} for index, name in enumerate(("uno", "dos", "tres"), start=1)}
        result = {"path": str(output), "ruta": "estudios/1/20111111112/2026/05/bancos/consolidado.xlsx",
                  "id_contribuyente": 3, "entity_code": "bco", "currency": "ARS",
                  "account_alias": "cuenta-" + __import__("hashlib").sha256(b"cuenta-1").hexdigest()[:8], "row_count": 12}

        await flow._history_finish_output(run, items, {"documents": documents}, result, already_delivered=False)

        history.attach_run.assert_awaited_once()
        assert history.attach_run.await_args.kwargs["output_relative"] == result["ruta"]
        assert history.attach_run.await_args.kwargs["libro"] == "consolidado"
        assert history.finish_item.await_count == 3
        assert all("output" not in call.kwargs for call in history.finish_item.await_args_list)
        assert [item["estado"] for item in items.values()] == ["completado"] * 3

    asyncio.run(scenario())



def test_history_marks_unbalanced_consolidated_as_incomplete(tmp_path):
    from plugins.platforms.telegram.bot_run_history import RunHandle

    async def scenario():
        history = SimpleNamespace(attach_run=AsyncMock(), finish_item=AsyncMock())
        flow = BatchPdfXlsxFlow(project_dir=tmp_path, history=history)
        flow.clients_root = tmp_path
        output = tmp_path / "consolidado.xlsx"
        output.write_bytes(b"xlsx")
        run = RunHandle(40, 1, 1, None)
        documents = [{"member_name": "uno.pdf", "id_contribuyente": 3, "entity_code": "bco", "currency": "ARS",
                      "account_key": "cuenta-1", "period": "2026/05", "rows_ok": 4}]
        items = {"uno.pdf": {"id_item": 1, "estado": "en_curso"}}
        result = {"path": str(output), "ruta": "estudios/1/ejemplo/consolidado.xlsx",
                  "id_contribuyente": 3, "entity_code": "bco", "currency": "ARS",
                  "account_alias": "cuenta-" + __import__("hashlib").sha256(b"cuenta-1").hexdigest()[:8],
                  "row_count": 4, "conversion_incomplete": True}

        await flow._history_finish_output(run, items, {"documents": documents}, result, already_delivered=False)

        finish = history.finish_item.await_args
        assert finish.kwargs["state"] == "incompleto"
        assert finish.kwargs["reason_code"] == "saldos_no_cierran"
        assert items["uno.pdf"]["estado"] == "incompleto"

    asyncio.run(scenario())


def test_first_process_uses_post_status_counts_and_closes_each_pdf(tmp_path):
    from plugins.platforms.telegram.bot_run_history import RunHandle

    async def scenario():
        run = RunHandle(40, 1, 1, None)
        items = [{"id_item": 1, "referencia": "a.pdf", "estado": "en_curso"},
                 {"id_item": 2, "referencia": "b.pdf", "estado": "en_curso"}]
        history = SimpleNamespace(
            start_batch=AsyncMock(return_value=run), prepare_items=AsyncMock(return_value=items),
            attach_run=AsyncMock(), finish_item=AsyncMock(), close=AsyncMock(),
        )
        flow = BatchPdfXlsxFlow(project_dir=tmp_path, history=history)
        flow.clients_root = tmp_path
        first = tmp_path / "cuenta-1.xlsx"
        second = tmp_path / "cuenta-2.xlsx"
        first.write_bytes(b"ars-1")
        second.write_bytes(b"ars-2")
        documents = [
            {"member_name": "a.pdf", "document_part": "bbva:cuenta-1", "sha256": "sha-a",
             "id_contribuyente": 3, "entity_code": "banco_bbva", "currency": "ARS",
             "account_key": "cuenta:1", "period": "2024/04"},
            {"member_name": "a.pdf", "document_part": "bbva:cuenta-2", "sha256": "sha-a",
             "id_contribuyente": 3, "entity_code": "banco_bbva", "currency": "ARS",
             "account_key": "cuenta:2", "period": "2024/04"},
            {"member_name": "b.pdf", "document_part": "bbva:cuenta-1", "sha256": "sha-b",
             "id_contribuyente": 3, "entity_code": "banco_bbva", "currency": "ARS",
             "account_key": "cuenta:1", "period": "2024/04"},
        ]
        outputs = [
            {"path": str(first), "ruta": "estudios/1/ejemplo/cuenta-1.xlsx", "sha256": "c" * 64,
             "id_contribuyente": 3, "entity_code": "banco_bbva", "currency": "ARS", "row_count": 9,
             "document_count": 2, "account_alias": "cuenta-" + __import__("hashlib").sha256(b"cuenta:1").hexdigest()[:8]},
            {"path": str(second), "ruta": "estudios/1/ejemplo/cuenta-2.xlsx", "sha256": "d" * 64,
             "id_contribuyente": 3, "entity_code": "banco_bbva", "currency": "ARS", "row_count": 3,
             "document_count": 1, "account_alias": "cuenta-" + __import__("hashlib").sha256(b"cuenta:2").hexdigest()[:8],
             "conversion_incomplete": True},
        ]
        initial_status = {"digest": "a" * 64, "documents": documents, "processed_documents": {}}
        processed_status = dict(initial_status, processed_documents={
            "sha-a#bbva:cuenta-1": {"rows_ok": 4},
            "sha-a#bbva:cuenta-2": {"rows_ok": 3},
            "sha-b#bbva:cuenta-1": {"rows_ok": 5},
        })
        flow._status = AsyncMock(side_effect=[initial_status, processed_status])
        flow._command = lambda *args: list(args)
        flow._run = AsyncMock(side_effect=[{"status": "COMPLETED", "outputs": outputs}, {"status": "OK"}, {"status": "OK"}])
        query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock())
        adapter = SimpleNamespace(send_document=AsyncMock(return_value=SimpleNamespace(success=True)))

        assert await flow.callback(adapter, query, "bx:p:batch-1", 20, None, "10")

        assert flow._status.await_count == 2
        assert adapter.send_document.await_count == 2
        assert history.attach_run.await_count == 2
        assert history.finish_item.await_count == 2
        finishes = {call.args[1]: call.kwargs for call in history.finish_item.await_args_list}
        assert finishes[2]["delivered_count"] == 5
        assert finishes[2]["state"] == "completado"
        assert finishes[1]["delivered_count"] == 7
        assert finishes[1]["state"] == "incompleto"
        assert items[0]["estado"] == "incompleto"
        assert items[1]["estado"] == "completado"
        history.close.assert_awaited_once()
        assert "Atención: el saldo inicial" in query.edit_message_text.await_args.args[0]

    asyncio.run(scenario())


def test_output_matching_uses_group_account_key_from_cbu_binding(tmp_path):
    flow = BatchPdfXlsxFlow(project_dir=tmp_path)
    account_key = "0270000000000000000000"
    document = {"id_contribuyente": 3, "entity_code": "banco_bbva", "currency": "ARS",
                "account_key": "unknown:sha256", "group_account_key": account_key}
    output = {"id_contribuyente": 3, "entity_code": "banco_bbva", "currency": "ARS",
              "account_alias": "cuenta-" + __import__("hashlib").sha256(account_key.encode()).hexdigest()[:8]}

    assert flow._output_matches_document(output, document)
