import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from plugins.platforms.telegram import pdf_xlsx_flow
from plugins.platforms.telegram.pdf_xlsx_flow import ConversionFailure, PdfXlsxFlow


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a" * 59 + ".xlsx", "a" * 59 + ".xlsx"),
        ("a" * 60 + ".xlsx", "a" * 59 + ".xlsx"),
        ("91 MAESTRO MASTERCARD JUNIO 2026-v04.xlsx", "91 MAESTRO MASTERCARD JUNIO 2026-v04.xlsx"),
    ],
)
def test_delivery_filename_uses_64_characters_for_the_complete_filename(tmp_path, name, expected):
    flow = PdfXlsxFlow(project_dir=tmp_path)

    actual = flow._delivery_filename(tmp_path / name)

    assert actual == expected
    assert len(actual) <= 64


@pytest.mark.parametrize("version", ["-v02", "-v04", "-v123"])
def test_delivery_filename_preserves_every_version_digit(tmp_path, version):
    flow = PdfXlsxFlow(project_dir=tmp_path)
    basename = "a" * 60
    name = f"{basename}{version}.xlsx"
    expected = f"{basename[:64 - len(version) - len('.xlsx')]}{version}.xlsx"

    actual = flow._delivery_filename(tmp_path / name)

    assert actual == expected
    assert len(actual) == 64


def test_delivery_filename_truncates_banco_ciudad_before_full_version(tmp_path):
    flow = PdfXlsxFlow(project_dir=tmp_path)
    name = "000000050000039703_01_ME_20250301114906_00000643 Febrero-v04.xlsx"
    stem_without_version = Path(name).stem.removesuffix("-v04")

    actual = flow._delivery_filename(tmp_path / name)

    assert actual == f"{stem_without_version[:55]}-v04.xlsx"
    assert len(actual) == 64


def test_delivery_filename_does_not_leave_separator_before_version_for_real_credicoop_name(tmp_path):
    flow = PdfXlsxFlow(project_dir=tmp_path)
    name = "Resumen_Cta_CC$_191_031_0497349_Del_2026_08_01_Al_2026_08_31-v02.xlsx"

    actual = flow._delivery_filename(tmp_path / name)

    assert actual.endswith("-v02.xlsx")
    assert not re.search(r"[_\-.]-v02\.xlsx$", actual)
    assert len(actual) <= 64


def test_invalid_file_is_rejected_before_single_pdf_executor(tmp_path):
    async def scenario():
        history = SimpleNamespace(instance_id="instance-1", reject=AsyncMock())
        flow = PdfXlsxFlow(project_dir=tmp_path, history=history)
        flow._convert = AsyncMock()
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()))
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=123,
            message_id=456,
            message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(
                file_name="no-es-pdf.txt",
                mime_type="text/plain",
                file_size=10,
            ),
        )

        await flow.callback(adapter, query, "px:start", 123, None, "99")
        assert await flow.document(adapter, message) is True

        flow._convert.assert_not_awaited()
        assert history.reject.await_args.kwargs["operation"] == "resumen_bancario_xlsx"
        assert history.reject.await_args.kwargs["reason_code"] == "archivo_invalido"

    asyncio.run(scenario())


def _router_process(result: dict, *, returncode: int = 0):
    return SimpleNamespace(
        returncode=returncode,
        communicate=AsyncMock(return_value=(json.dumps(result).encode(), b"")),
        kill=AsyncMock(),
        wait=AsyncMock(),
    )


def test_router_success_removes_only_staging_after_reception_is_preserved(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        staging = tmp_path / "pdf-xlsx-inputs" / "run-success"
        staging.mkdir(parents=True)
        flow.input_cache_dir = staging.parent
        source = staging / "documento.pdf"
        source.write_bytes(b"%PDF")
        output = tmp_path / "resultado.xlsx"
        output.write_bytes(b"xlsx")
        monkeypatch.setattr(flow, "_router_command", lambda *_: ["router"])
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_router_process({"status": "CONVERTED", "output_path": str(output), "reception_preserved": True})))

        await flow._convert_with_router(source, tmp_path, "run-success", None)

        assert not staging.exists()
        assert output.exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("status", ["BLOCKED", "ROUTE_NOT_CONNECTED"])
def test_router_business_block_keeps_staging_for_recovery(monkeypatch, tmp_path, status):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        staging = tmp_path / "pdf-xlsx-inputs" / f"run-{status}"
        staging.mkdir(parents=True)
        source = staging / "documento.pdf"
        source.write_bytes(b"%PDF")
        monkeypatch.setattr(flow, "_router_command", lambda *_: ["router"])
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_router_process({"status": status, "reason": "blocked"}, returncode=1)))

        with pytest.raises(ConversionFailure):
            await flow._convert_with_router(source, tmp_path, "run", None)

        assert source.exists()
        assert staging.exists()

    asyncio.run(scenario())


def test_router_failure_before_reception_preserved_keeps_staging(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        staging = tmp_path / "pdf-xlsx-inputs" / "run-technical"
        staging.mkdir(parents=True)
        source = staging / "documento.pdf"
        source.write_bytes(b"%PDF")
        monkeypatch.setattr(flow, "_router_command", lambda *_: ["router"])
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_router_process({"status": "TECHNICAL_ERROR", "reason": "reception_failed"}, returncode=1)))

        with pytest.raises(ConversionFailure):
            await flow._convert_with_router(source, tmp_path, "run", None)

        assert source.exists()
        assert staging.exists()

    asyncio.run(scenario())


def test_router_converted_without_reception_preserved_keeps_staging(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        staging = tmp_path / "pdf-xlsx-inputs" / "run-unpreserved"
        staging.mkdir(parents=True)
        source = staging / "documento.pdf"
        source.write_bytes(b"%PDF")
        output = tmp_path / "resultado.xlsx"
        output.write_bytes(b"xlsx")
        monkeypatch.setattr(flow, "_router_command", lambda *_: ["router"])
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_router_process({"status": "CONVERTED", "output_path": str(output)})))

        await flow._convert_with_router(source, tmp_path, "run-unpreserved", None)

        assert source.exists()
        assert staging.exists()

    asyncio.run(scenario())


def test_router_never_cleans_a_path_outside_its_staging_root(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        flow.input_cache_dir = tmp_path / "owned-staging"
        outside = tmp_path / "outside" / "run"
        outside.mkdir(parents=True)
        source = outside / "documento.pdf"
        source.write_bytes(b"%PDF")
        output = tmp_path / "resultado.xlsx"
        output.write_bytes(b"xlsx")
        monkeypatch.setattr(flow, "_router_command", lambda *_: ["router"])
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_router_process({"status": "CONVERTED", "output_path": str(output), "reception_preserved": True})))

        await flow._convert_with_router(source, tmp_path, "run", None)

        assert source.exists()
        assert outside.exists()

    asyncio.run(scenario())


def test_start_then_matching_pdf_starts_conversion_and_delivers_result(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()), send_document=AsyncMock())
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=123,
            message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="resumen.pdf", mime_type="application/pdf", file_size=10),
        )
        delivered = tmp_path / "resumen.xlsx"
        delivered.write_bytes(b"xlsx")
        monkeypatch.setattr(flow, "_convert", AsyncMock(return_value=(delivered, {"rows_ok": 6})))
        adapter.send_document.return_value = SimpleNamespace(success=True, message_id="77")

        assert await flow.callback(adapter, query, "px:start", 123, None, "99") is True
        assert await flow.document(adapter, message) is True

        query.answer.assert_awaited_once_with("Resumen bancario → Excel")
        assert (
            adapter._bot.send_message.await_args_list[0].kwargs["text"]
            == "Mandame el resumen bancario que querés convertir a Excel."
        )
        adapter.send_document.assert_awaited_once()
        assert adapter.send_document.await_args.kwargs["file_path"] == str(delivered)
        assert adapter.send_document.await_args.kwargs["file_name"] == "resumen.xlsx"
        assert "6 movimientos" in adapter.send_document.await_args.kwargs["caption"]

    asyncio.run(scenario())


def test_delivery_filename_mismatch_does_not_send_client_error(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        flow.router_project_dir = tmp_path
        history = {"id_corrida": 70, "id_item": 80}
        monkeypatch.setattr(flow, "_history_start", AsyncMock(return_value=history))
        monkeypatch.setattr(flow, "_history_attach", AsyncMock())
        finish = AsyncMock()
        monkeypatch.setattr(flow, "_history_finish", finish)
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()), send_document=AsyncMock())
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=123,
            message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="resumen.pdf", mime_type="application/pdf", file_size=10),
        )
        delivered = tmp_path / "resumen-v03.xlsx"
        delivered.write_bytes(b"xlsx")
        result = {
            "rows_ok": 6, "id_contribuyente": 4, "periodo": "2026-08",
            "output_relative_to_clientes": "legajo/output/resumen-v03.xlsx",
        }
        monkeypatch.setattr(flow, "_convert", AsyncMock(return_value=(delivered, result)))
        adapter.send_document.return_value = SimpleNamespace(success=True, message_id="77", delivered_filename="resumen_v.xlsx")

        await flow.callback(adapter, query, "px:start", 123, None, "99")
        assert await flow.document(adapter, message) is True

        texts = [call.kwargs["text"] for call in adapter._bot.send_message.await_args_list]
        assert "El archivo se entregó con un nombre distinto al generado." not in texts
        assert finish.await_args.kwargs["state"] == "completado"

    asyncio.run(scenario())


def test_long_delivery_filename_warns_before_send(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()), send_document=AsyncMock())
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=123,
            message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="resumen.pdf", mime_type="application/pdf", file_size=10),
        )
        name = "Resumen_Cta_CC$_191_006_0444811_Del_2025_01_01_Al_2025_01_31_2-v06.xlsx"
        delivered = tmp_path / name
        delivered.write_bytes(b"xlsx")
        monkeypatch.setattr(flow, "_convert", AsyncMock(return_value=(delivered, {"rows_ok": 6})))
        logger_error = MagicMock()
        monkeypatch.setattr(pdf_xlsx_flow.logger, "error", logger_error)
        truncated = Path(name).stem.removesuffix("-v06")[:55].rstrip(" _-.")
        remote_name = f"{truncated}-v06.xlsx"
        adapter.send_document.return_value = SimpleNamespace(success=True, message_id="77", delivered_filename=remote_name)

        await flow.callback(adapter, query, "px:start", 123, None, "99")
        assert await flow.document(adapter, message) is True

        texts = [call.kwargs["text"] for call in adapter._bot.send_message.await_args_list]
        assert "Aviso: por el límite de Telegram, el archivo se enviará con un nombre acortado a 64 caracteres." in texts
        assert adapter.send_document.await_args.kwargs["file_name"] == remote_name
        assert adapter.send_document.await_args.kwargs["file_path"] == str(delivered)
        assert delivered.name == name
        logger_error.assert_not_called()

    asyncio.run(scenario())


def test_router_failure_reason_normalizes_safe_snake_case_only():
    assert PdfXlsxFlow._router_failure_reason({"reason": "qpdf_check_failed"}, b"", 1) == "ROUTER_QPDF_CHECK_FAILED"
    assert PdfXlsxFlow._router_failure_reason({"reason": "QPDF_CHECK_FAILED"}, b"", 1) == "ROUTER_QPDF_CHECK_FAILED"
    for unsafe in ("qpdf check failed", "/tmp/private.pdf", "qpdf.check.failed"):
        assert PdfXlsxFlow._router_failure_reason({"reason": unsafe}, b"", 1) == "ROUTER_SUBPROCESS_EXIT_1"


def test_router_failure_reason_is_sanitized_from_stderr():
    assert PdfXlsxFlow._router_failure_reason({}, b"Traceback\nLayoutMismatch: headers absent\n", 1) == "ROUTER_LAYOUT_MISMATCH"


def test_pending_conversion_ignores_other_user_document(tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()))
        query = SimpleNamespace(answer=AsyncMock())
        await flow.callback(adapter, query, "px:start", 123, None, "99")
        message = SimpleNamespace(
            chat_id=123,
            message_thread_id=None,
            from_user=SimpleNamespace(id=100),
            document=SimpleNamespace(file_name="resumen.pdf", mime_type="application/pdf", file_size=10),
        )
        assert await flow.document(adapter, message) is False

    asyncio.run(scenario())


def test_converter_uses_the_project_venv_python(tmp_path):
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    assert PdfXlsxFlow(project_dir=tmp_path)._converter_python() == python


def test_router_command_uses_the_contabot_router_project(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTA_PDF_ROUTER_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    uv = tmp_path / "hermes-home" / "bin" / "uv"
    uv.parent.mkdir(parents=True)
    uv.touch()

    flow = PdfXlsxFlow(project_dir=tmp_path / "legacy-project")

    assert flow._router_command(tmp_path / "documento.pdf") == [
        str(uv), "run", "--with", "pdfplumber", "--with", "openpyxl", "python3",
        "skills/accounting/pdf-contable-router/scripts/router.py", "ingest",
        "--input", str(tmp_path / "documento.pdf"),
    ]
    # Ágora #115: el router recibe al solicitante para el catálogo de documentos.
    assert flow._router_command(tmp_path / "documento.pdf", "10")[-2:] == ["--telegram-user-id", "10"]


def test_failed_conversion_preserves_received_pdf_for_retry(monkeypatch, tmp_path):
    async def scenario():
        cache = tmp_path / "private-cache"
        monkeypatch.setenv("CONTA_PDF_XLSX_INPUT_CACHE_DIR", str(cache))
        flow = PdfXlsxFlow(project_dir=tmp_path / "missing-project")
        workdir = tmp_path / "work"
        workdir.mkdir()

        async def download_to_drive(custom_path):
            Path(custom_path).write_bytes(b"%PDF-original")

        document = SimpleNamespace(
            file_name="mi resumen.pdf",
            get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download_to_drive)),
        )

        with pytest.raises(RuntimeError, match="ENTORNO_DE_CONVERSION_NO_DISPONIBLE"):
            await flow._convert(document, workdir)

        retained = list(cache.rglob("*.pdf"))
        assert len(retained) == 1
        assert retained[0].read_bytes() == b"%PDF-original"
        assert retained[0].stat().st_mode & 0o777 == 0o600

    asyncio.run(scenario())


def test_authorized_callback_starts_visual_pdf_xlsx_flow():
    async def scenario():
        from plugins.platforms.telegram.adapter import TelegramAdapter

        flow = SimpleNamespace(callback=AsyncMock(return_value=True))
        adapter = object.__new__(TelegramAdapter)
        adapter._pdf_xlsx_flow = flow
        adapter._is_callback_user_authorized = lambda *args, **kwargs: True
        query = SimpleNamespace(
            data="px:start",
            from_user=SimpleNamespace(id=99, first_name="Test"),
            message=SimpleNamespace(chat_id=123, chat=SimpleNamespace(type="private"), message_thread_id=None),
            answer=AsyncMock(),
        )
        await adapter._handle_callback_query(SimpleNamespace(callback_query=query), SimpleNamespace())
        forwarded = flow.callback.await_args.args[1]
        flow.callback.assert_awaited_once_with(adapter, forwarded, "px:start", 123, None, "99")
        assert forwarded.message is query.message
        assert forwarded.from_user is query.from_user

    asyncio.run(scenario())


def test_document_timeout_is_configurable_and_not_fixed_at_sixty_seconds(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTA_PDF_XLSX_DOCUMENT_TIMEOUT_SECONDS", "900")

    flow = PdfXlsxFlow(project_dir=tmp_path)

    assert flow.document_timeout_seconds == 900


def test_backend_timeout_is_reported_as_technical_failure_not_format_rejection(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()), send_document=AsyncMock())
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=123,
            message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="resumen.pdf", mime_type="application/pdf", file_size=10),
        )
        monkeypatch.setattr(
            flow,
            "_convert",
            AsyncMock(side_effect=ConversionFailure("VISION_BACKEND_UNAVAILABLE", "PAGE_TIMEOUT", "run-test")),
        )

        await flow.callback(adapter, query, "px:start", 123, None, "99")
        assert await flow.document(adapter, message) is True

        texts = [call.kwargs["text"] for call in adapter._bot.send_message.await_args_list]
        assert texts[-1] == "El servicio de interpretación visual no respondió a tiempo. Volvé a intentar."
        assert all("formato" not in text.lower() for text in texts)

    asyncio.run(scenario())


def test_internal_review_state_is_not_exposed_to_user(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()), send_document=AsyncMock())
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=123,
            message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="resumen.pdf", mime_type="application/pdf", file_size=10),
        )
        delivered = tmp_path / "revision.xlsx"
        delivered.write_bytes(b"xlsx")
        monkeypatch.setattr(
            flow,
            "_convert",
            AsyncMock(return_value=(delivered, {"status": "REQUIERE_REVISION", "rows_ok": 4, "review_count": 2})),
        )
        adapter.send_document.return_value = SimpleNamespace(success=True, message_id="77")

        await flow.callback(adapter, query, "px:start", 123, None, "99")
        assert await flow.document(adapter, message) is True

        caption = adapter.send_document.await_args.kwargs["caption"]
        assert "REQUIERE_REVISION" not in caption
        assert "observaciones" not in caption
        assert caption == "Excel generado: 4 movimientos del mes."

    asyncio.run(scenario())


def test_router_business_states_do_not_expose_internal_codes():
    error = ConversionFailure("UNIDENTIFIED", "ROUTER_UNIDENTIFIED", "run")
    assert PdfXlsxFlow._failure_message(error) == "El documento no corresponde todavía a un emisor reconocido."


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("ROUTER_QPDF_CHECK_FAILED", "El PDF está dañado o protegido con contraseña y no se pudo leer. Descargalo de nuevo del banco y volvé a mandarlo."),
        ("ROUTER_INVALID_PDF", "El PDF está dañado o protegido con contraseña y no se pudo leer. Descargalo de nuevo del banco y volvé a mandarlo."),
        ("ROUTER_INVALID_PDF_SIGNATURE", "El PDF está dañado o protegido con contraseña y no se pudo leer. Descargalo de nuevo del banco y volvé a mandarlo."),
        ("ROUTER_CONTRIBUTOR_NOT_RESOLVED", "No pude identificar con certeza a qué contribuyente pertenece el resumen."),
        ("ROUTER_LAYOUT_NOT_SUPPORTED", "El formato de este documento todavía no está soportado."),
        ("ROUTER_DOCUMENT_TIMEOUT", "La conversión tardó más de lo esperado. Volvé a intentarlo."),
        ("ROUTER_UNKNOWN_INTERNAL_CODE", "No pude procesar el PDF. El diagnóstico quedó registrado para revisión."),
    ],
)
def test_router_failure_messages_are_readable_and_do_not_expose_internal_codes(reason, expected):
    message = PdfXlsxFlow._failure_message(ConversionFailure("BLOCKED", reason, "run"))

    assert message == expected
    assert not re.search(r"\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b", message)
    assert "router" not in message.lower()


@pytest.mark.parametrize("original_not_saved", [False, True])
def test_comafi_pending_notice_points_to_contributors_without_claiming_custody(original_not_saved):
    error = ConversionFailure("BLOCKED", "ROUTER_CONTRIBUTOR_COMAFI_PENDIENTE", "run",
                              original_not_saved=original_not_saved)
    message = PdfXlsxFlow._failure_message(error)

    assert "El PDF quedó pendiente de identificar." in message
    assert "Revisá en Contribuyentes" in message
    assert "administrador de tu estudio" in message
    assert "ROUTER_" not in message
    assert "Documentos" not in message
    assert ("quedó en la recepción para revisión" in message) is original_not_saved


def test_real_pipeline_stages_are_reported_to_telegram(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()), send_document=AsyncMock())
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=123,
            message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="resumen.pdf", mime_type="application/pdf", file_size=10),
        )
        delivered = tmp_path / "resultado.xlsx"
        delivered.write_bytes(b"xlsx")

        async def fake_convert(document, workdir, progress, **kwargs):
            await progress("rendering", 1, 2)
            await progress("interpreting", 1, 4)
            await progress("validating", 1, 1)
            return delivered, {"status": "VALIDADO", "rows_ok": 2, "review_count": 0}

        monkeypatch.setattr(flow, "_convert", fake_convert)
        adapter.send_document.return_value = SimpleNamespace(success=True, message_id="77")

        await flow.callback(adapter, query, "px:start", 123, None, "99")
        assert await flow.document(adapter, message) is True

        texts = [call.kwargs["text"] for call in adapter._bot.send_message.await_args_list]
        assert "Renderizando páginas…" in texts
        assert "Interpretando el contenido…" in texts
        assert "Validando los datos y generando el Excel…" in texts

    asyncio.run(scenario())


def test_router_conversion_is_recorded_before_delivery_and_closed_after_confirmation(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        flow.router_project_dir = tmp_path
        history = {"id_corrida": 7, "id_item": 8}
        start = AsyncMock(return_value=history)
        order = []
        attach = AsyncMock(side_effect=lambda *_args, **_kwargs: order.append("attach"))
        finish = AsyncMock(side_effect=lambda *_args, **_kwargs: order.append("finish"))
        monkeypatch.setattr(flow, "_history_start", start)
        monkeypatch.setattr(flow, "_history_attach", attach)
        monkeypatch.setattr(flow, "_history_finish", finish)
        output = tmp_path / "resultado.xlsx"
        output.write_bytes(b"xlsx")
        result = {
            "status": "CONVERTED", "rows_ok": 12, "id_contribuyente": 4,
            "periodo": "2026-08", "output_relative_to_clientes": "legajo/output/resultado.xlsx",
            "conversion_incomplete": False,
        }
        monkeypatch.setattr(flow, "_convert", AsyncMock(return_value=(output, result)))
        adapter = SimpleNamespace(
            _bot=SimpleNamespace(send_message=AsyncMock()),
            send_document=AsyncMock(return_value=SimpleNamespace(success=True, delivered_filename="resultado.xlsx")),
        )
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            message_id=44, chat_id=123, message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="resumen.pdf", mime_type="application/pdf", file_size=10),
        )
        await flow.callback(adapter, query, "px:start", 123, None, "99")
        assert await flow.document(adapter, message) is True
        start.assert_awaited_once_with(message, message.document)
        attach.assert_awaited_once_with(history, output, result)
        finish.assert_awaited_once()
        assert finish.await_args.kwargs["state"] == "completado"
        assert adapter.send_document.await_count == 1
        assert order == ["attach", "finish"]

    asyncio.run(scenario())


def test_history_failure_blocks_conversion_before_any_effect(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        flow.router_project_dir = tmp_path
        monkeypatch.setattr(flow, "_history_start", AsyncMock(side_effect=RuntimeError("db")))
        convert = AsyncMock()
        monkeypatch.setattr(flow, "_convert", convert)
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()), send_document=AsyncMock())
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            message_id=45, chat_id=123, message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="resumen.pdf", mime_type="application/pdf", file_size=10),
        )
        await flow.callback(adapter, query, "px:start", 123, None, "99")
        assert await flow.document(adapter, message) is True
        convert.assert_not_awaited()
        adapter.send_document.assert_not_awaited()
        assert adapter._bot.send_message.await_args_list[-1].kwargs["text"].startswith("No pude registrar")

    asyncio.run(scenario())


def test_conversion_failure_closes_run_as_failed(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        flow.router_project_dir = tmp_path
        history = {"id_corrida": 9, "id_item": 10}
        monkeypatch.setattr(flow, "_history_start", AsyncMock(return_value=history))
        finish = AsyncMock()
        monkeypatch.setattr(flow, "_history_finish", finish)
        monkeypatch.setattr(flow, "_convert", AsyncMock(side_effect=ConversionFailure("BLOCKED", "ROUTER_UNIDENTIFIED", "run")))
        adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()), send_document=AsyncMock())
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            message_id=46, chat_id=123, message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="desconocido.pdf", mime_type="application/pdf", file_size=10),
        )
        await flow.callback(adapter, query, "px:start", 123, None, "99")
        assert await flow.document(adapter, message) is True
        assert finish.await_args.kwargs["state"] == "fallido"
        assert finish.await_args.kwargs["reason_text"] == "El documento no corresponde todavía a un emisor reconocido."

    asyncio.run(scenario())



def test_multicount_pdf_delivers_each_excel_and_warns_about_balance(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        flow.router_project_dir = tmp_path
        monkeypatch.setattr(flow, "_history_start", AsyncMock(return_value={"id_corrida": 70, "id_item": 80}))
        attach = AsyncMock()
        finish = AsyncMock()
        monkeypatch.setattr(flow, "_history_attach", attach)
        monkeypatch.setattr(flow, "_history_finish", finish)
        first = tmp_path / "cuenta-ars.xlsx"
        second = tmp_path / "cuenta-usd.xlsx"
        first.write_bytes(b"ars")
        second.write_bytes(b"usd")
        outputs = [
            {"output_path": str(first), "output_relative_to_clientes": "legajo/cuenta-ars.xlsx",
             "id_contribuyente": 4, "periodo": "2026-08", "rows_ok": 2, "moneda": "ARS"},
            {"output_path": str(second), "output_relative_to_clientes": "legajo/cuenta-usd.xlsx",
             "id_contribuyente": 4, "periodo": "2026-08", "rows_ok": 0, "moneda": "USD", "conversion_incomplete": True},
        ]
        monkeypatch.setattr(flow, "_convert", AsyncMock(return_value=(first, {"status": "CONVERTED", "outputs": outputs})))
        cruce = MagicMock()
        cruce.register_offer.side_effect = lambda **kwargs: {"ruta": kwargs["ruta_relativa"]}
        adapter = SimpleNamespace(
            _bot=SimpleNamespace(send_message=AsyncMock()),
            send_document=AsyncMock(return_value=SimpleNamespace(success=True)),
            _cruce_iva_flow=cruce,
        )
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=123,
            message_thread_id=None,
            from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="multi.pdf", mime_type="application/pdf", file_size=10),
        )
        await flow.callback(adapter, query, "px:start", 123, None, "99")

        assert await flow.document(adapter, message) is True

        assert adapter.send_document.await_count == 2
        paths = [call.kwargs["file_path"] for call in adapter.send_document.await_args_list]
        assert paths == [str(first), str(second)]
        assert "no coincide con el saldo final" in adapter.send_document.await_args_list[1].kwargs["caption"]
        assert [call.args[1].name for call in attach.await_args_list] == [first.name, second.name]
        assert [call.args[2]["output_relative_to_clientes"] for call in attach.await_args_list] == [
            "legajo/cuenta-ars.xlsx", "legajo/cuenta-usd.xlsx",
        ]
        assert finish.await_args.kwargs["state"] == "incompleto"
        assert finish.await_args.kwargs["result"]["rows_ok"] == 2
        assert [call.kwargs["ruta_relativa"] for call in cruce.register_offer.call_args_list] == [
            "legajo/cuenta-ars.xlsx", "legajo/cuenta-usd.xlsx",
        ]
        texts = [call.kwargs["text"] for call in adapter._bot.send_message.await_args_list]
        assert "Se entregaron 2 Excel." in texts
        assert f"Cruce IVA para {first.name}:" in texts
        assert f"Cruce IVA para {second.name}:" in texts

    asyncio.run(scenario())


def test_multicount_partial_delivery_is_not_reported_as_total_failure(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        flow.router_project_dir = tmp_path
        monkeypatch.setattr(flow, "_history_start", AsyncMock(return_value={"id_corrida": 70, "id_item": 80}))
        monkeypatch.setattr(flow, "_history_attach", AsyncMock())
        finish = AsyncMock()
        monkeypatch.setattr(flow, "_history_finish", finish)
        first = tmp_path / "cuenta-ars.xlsx"
        second = tmp_path / "cuenta-usd.xlsx"
        first.write_bytes(b"ars")
        second.write_bytes(b"usd")
        outputs = [
            {"output_path": str(first), "output_relative_to_clientes": "legajo/cuenta-ars.xlsx",
             "id_contribuyente": 4, "periodo": "2026-08", "rows_ok": 12},
            {"output_path": str(second), "output_relative_to_clientes": "legajo/cuenta-usd.xlsx",
             "id_contribuyente": 4, "periodo": "2026-08", "rows_ok": 3},
        ]
        monkeypatch.setattr(flow, "_convert", AsyncMock(return_value=(first, {"status": "CONVERTED", "outputs": outputs})))
        cruce = MagicMock()
        cruce.register_offer.return_value = {"offer": True}
        adapter = SimpleNamespace(
            _bot=SimpleNamespace(send_message=AsyncMock()),
            send_document=AsyncMock(side_effect=[SimpleNamespace(success=True), SimpleNamespace(success=False)]),
            _cruce_iva_flow=cruce,
        )
        query = SimpleNamespace(answer=AsyncMock())
        message = SimpleNamespace(
            chat_id=123, message_thread_id=None, from_user=SimpleNamespace(id=99),
            document=SimpleNamespace(file_name="multi.pdf", mime_type="application/pdf", file_size=10),
        )
        await flow.callback(adapter, query, "px:start", 123, None, "99")

        assert await flow.document(adapter, message) is True

        assert adapter.send_document.await_count == 2
        assert finish.await_args.kwargs["state"] == "incompleto"
        assert finish.await_args.kwargs["reason_code"] == "entrega_parcial"
        assert "1 de 2 Excel" in finish.await_args.kwargs["reason_text"]
        result = finish.await_args.kwargs["result"]
        assert result["rows_ok"] == 12
        assert result["delivered_rows_ok"] == 12
        assert result["generated_rows_ok"] == 15
        assert result["delivered_file_count"] == 1
        assert result["generated_file_count"] == 2
        assert cruce.register_offer.call_count == 1
        assert cruce.register_offer.call_args.kwargs["ruta_relativa"] == "legajo/cuenta-ars.xlsx"
        texts = [call.kwargs["text"] for call in adapter._bot.send_message.await_args_list]
        assert "Se entregaron 1 de 2 Excel. Telegram no confirmó los pendientes; la entrega quedó parcial." in texts
        assert "Ocurrió un error técnico al convertir o entregar el Excel." not in texts

    asyncio.run(scenario())


def test_router_rejects_a_partial_output_without_raising_key_error(monkeypatch, tmp_path):
    async def scenario():
        flow = PdfXlsxFlow(project_dir=tmp_path)
        staging = tmp_path / "pdf-xlsx-inputs" / "run-partial"
        staging.mkdir(parents=True)
        source = staging / "documento.pdf"
        source.write_bytes(b"%PDF")
        output = tmp_path / "valida.xlsx"
        output.write_bytes(b"xlsx")
        result = {
            "status": "CONVERTED",
            "outputs": [
                {"status": "CONVERTED", "output_path": str(output)},
                {"status": "BLOCKED", "reason": "ACCOUNT_BLOCKED"},
            ],
            "reception_preserved": True,
        }
        monkeypatch.setattr(flow, "_router_command", lambda *_: ["router"])
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_router_process(result)))

        with pytest.raises(ConversionFailure) as error:
            await flow._convert_with_router(source, tmp_path, "run-partial", None)

        assert error.value.status == "BLOCKED"
        assert error.value.reason == "ROUTER_ACCOUNT_BLOCKED"
        assert source.exists()

    asyncio.run(scenario())
