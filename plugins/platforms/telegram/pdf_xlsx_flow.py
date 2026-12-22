"""Flujo Telegram autorizado para convertir un PDF recibido a XLSX."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from plugins.platforms.telegram.bot_run_history import BotRunHistory, RunHandle
from plugins.platforms.telegram.documentos_contabot import CODIGO_CUOTA, mensaje_si_cuota

logger = logging.getLogger(__name__)
_DEFAULT_PROJECT_DIR = Path("/home/pancho/hermes-workspace/conversion-documentos-contables-xlsx")
_DEFAULT_ROUTER_PROJECT_DIR = Path("/home/pancho/hermes-workspace/Contabot")
_MAX_PDF_BYTES = 5_000_000
# Un pedido del menú de bancos («mandame el PDF») que no se completa vence solo.
# Sin vencimiento, un pedido olvidado de una opción se quedaba con los archivos
# que el usuario mandaba después para otra (caso real del 22/09/2026).
PENDING_REQUEST_TTL_SECONDS = 15 * 60


@dataclass(frozen=True)
class PdfXlsxRequest:
    user_id: str
    created_at: float = field(default_factory=lambda: time.monotonic())


def pending_request(requests: dict, key: str, *, flow: str):
    """El pedido pendiente de `key`, o None si no hay o ya venció (y lo descarta)."""
    request = requests.get(key)
    if request is None:
        return None
    if time.monotonic() - request.created_at > PENDING_REQUEST_TTL_SECONDS:
        requests.pop(key, None)
        logger.info("[%s] stage=request status=EXPIRED user=%s", flow, request.user_id)
        return None
    return request


class ConversionFailure(RuntimeError):
    """Falla saneada del subprocess de conversión."""

    def __init__(self, status: str, reason: str, run_id: str, cuota: str | None = None,
                 original_not_saved: bool = False) -> None:
        super().__init__(f"{status}: {reason}")
        self.status = status
        self.reason = reason
        self.run_id = run_id
        # Mensaje de ContaBot cuando el estudio no tiene espacio (Ágora #115).
        self.cuota = cuota or mensaje_si_cuota(status) or mensaje_si_cuota(reason)
        # El original sin contribuyente no pudo quedar en Documentos: se avisa.
        self.original_not_saved = original_not_saved


ORIGINAL_NOT_SAVED_TEXT = (
    "El PDF original no se pudo guardar en Documentos porque no se identificó "
    "el estudio de quien lo envió; quedó sólo en la recepción para revisión."
)


def original_not_saved(result: Any) -> bool:
    """True si el router informa que un original no quedó guardado (Ágora #115)."""
    if not isinstance(result, dict):
        return False
    for value in (result.get("original"), result.get("archive")):
        if isinstance(value, dict) and value.get("saved") is False:
            return True
    return False


class PdfXlsxFlow:
    """One pending PDF→XLSX conversion per authorized Telegram sender."""

    def __init__(self, project_dir: Path = _DEFAULT_PROJECT_DIR,
                 *, history: BotRunHistory | None = None) -> None:
        self.project_dir = Path(project_dir)
        router_project_dir = os.getenv("CONTA_PDF_ROUTER_PROJECT_DIR")
        self.router_project_dir = (
            Path(router_project_dir)
            if router_project_dir
            else _DEFAULT_ROUTER_PROJECT_DIR if self.project_dir == _DEFAULT_PROJECT_DIR else None
        )
        self.requests: dict[str, PdfXlsxRequest] = {}
        self.input_cache_dir = Path(os.getenv(
            "CONTA_PDF_XLSX_INPUT_CACHE_DIR",
            "/home/pancho/.hermes/cache/pdf-xlsx-inputs",
        ))
        self.document_timeout_seconds = self._positive_float(
            os.getenv("CONTA_PDF_XLSX_DOCUMENT_TIMEOUT_SECONDS"), 3600.0
        )
        self.history = history or (
            BotRunHistory(self.router_project_dir) if self.router_project_dir is not None else None
        )
        self.instance_id = self.history.instance_id if self.history is not None else str(uuid.uuid4())

    @staticmethod
    def _positive_float(value: str | None, default: float) -> float:
        try:
            parsed = float(value) if value is not None else default
        except (TypeError, ValueError):
            return default
        return parsed if parsed > 0 else default

    @staticmethod
    def _delivery_filename(output: Path) -> str:
        if len(output.name) <= 64:
            return output.name
        stem, extension = output.stem, output.suffix
        versioned = re.fullmatch(r"(?P<base>.*)(?P<version>-v\d+)", stem)
        if versioned:
            version = versioned.group("version")
            budget = 64 - len(version) - len(extension)
            base = versioned.group("base")[:budget].rstrip(" _-.")
            return f"{base or 'documento'}{version}{extension}"
        return f"{stem[:64 - len(extension)]}{extension}"

    @staticmethod
    def _key(chat_id: Any, thread_id: Any, user_id: Any) -> str:
        return f"{chat_id}:{thread_id or ''}:{user_id}"

    @staticmethod
    async def _send(adapter, chat_id, text: str, thread_id=None, reply_markup=None) -> None:
        kwargs = {"chat_id": chat_id, "text": text}
        if thread_id is not None:
            kwargs["message_thread_id"] = thread_id
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        await adapter._bot.send_message(**kwargs)

    def cancel_pending(self, chat_id, thread_id, user_id) -> bool:
        """Descarta el pedido pendiente: el usuario eligió otra opción del menú."""
        request = self.requests.pop(self._key(chat_id, thread_id, user_id), None)
        if request is not None:
            logger.info("[PDF-XLSX] stage=request status=CANCELLED_BY_OTHER_OPTION user=%s", request.user_id)
        return request is not None

    async def _reject(self, message, *, code: str, text: str) -> None:
        if self.history is None:
            return
        try:
            document = getattr(message, "document", None)
            await self.history.reject(
                telegram_id=int(message.from_user.id), operation="resumen_bancario_xlsx",
                key_material=f"document:{message.chat_id}:{getattr(message, 'message_id', 0)}:{code}",
                reference=str(getattr(document, "file_name", "archivo") or "archivo"),
                reason_code=code, reason_text=text,
            )
        except Exception:
            logger.exception("[PDF-XLSX] terminal rejection could not be persisted")

    async def callback(self, adapter, query, data: str, chat_id, thread_id, user_id) -> bool:
        if data != "px:start":
            return False
        self.requests[self._key(chat_id, thread_id, user_id)] = PdfXlsxRequest(user_id=str(user_id))
        await query.answer("Resumen bancario → Excel")
        await self._send(
            adapter,
            chat_id,
            "Mandame el resumen bancario que querés convertir a Excel.",
            thread_id,
        )
        return True

    async def document(self, adapter, message) -> bool:
        chat_id = message.chat_id
        thread_id = getattr(message, "message_thread_id", None)
        user_id = str(getattr(message.from_user, "id", ""))
        key = self._key(chat_id, thread_id, user_id)
        if pending_request(self.requests, key, flow="PDF-XLSX") is None:
            return False
        document = getattr(message, "document", None)
        name = str(getattr(document, "file_name", "") or "").lower()
        mime_type = str(getattr(document, "mime_type", "") or "").lower()
        size = int(getattr(document, "file_size", 0) or 0)
        if not document or not (name.endswith(".pdf") or mime_type == "application/pdf"):
            logger.info("[PDF-XLSX] stage=document status=REJECTED reason=not_pdf user=%s", user_id)
            await self._send(adapter, chat_id, "Esperaba un archivo PDF. Mandá el PDF para convertirlo a Excel.", thread_id)
            await self._reject(message, code="archivo_invalido", text="El archivo recibido no es un PDF.")
            return True
        if size <= 0 or size > _MAX_PDF_BYTES:
            logger.info("[PDF-XLSX] stage=document status=REJECTED reason=size bytes=%s user=%s", size, user_id)
            await self._send(adapter, chat_id, "El PDF supera el límite de 5 MB o Telegram no informó su tamaño.", thread_id)
            await self._reject(message, code="tamano_invalido", text="El PDF está vacío, supera 5 MB o no informa su tamaño.")
            return True

        self.requests.pop(key, None)
        history: dict[str, int] | None = None
        if self.router_project_dir is not None:
            try:
                history = await self._history_start(message, document)
            except Exception as exc:
                logger.error(
                    "[PDF-XLSX] stage=history_start status=ERROR error=%s",
                    type(exc).__name__,
                )
                await self._send(
                    adapter,
                    chat_id,
                    "No pude registrar la operación. No se inició la conversión; requiere mantenimiento local.",
                    thread_id,
                )
                return True
        reported_stages: set[str] = set()

        async def report_progress(stage: str, current: int, total: int) -> None:
            if stage in reported_stages or stage == "completed":
                return
            reported_stages.add(stage)
            messages = {
                "rendering": "Renderizando páginas…",
                "interpreting": "Interpretando el contenido…",
                "validating": "Validando los datos y generando el Excel…",
            }
            if stage in messages:
                await self._send(adapter, chat_id, messages[stage], thread_id)

        output: Path | None = None
        result: dict[str, Any] | None = None
        try:
            with tempfile.TemporaryDirectory(prefix="contabot-pdf-xlsx-") as work:
                output, result = await self._convert(document, Path(work), report_progress,
                                                     telegram_user_id=user_id)
                raw_outputs = result.get("outputs") if isinstance(result.get("outputs"), list) else []
                deliveries = [(output, result)] if not raw_outputs else [
                    (Path(str(raw["output_path"])), raw) for raw in raw_outputs
                ]
                delivered_outputs = []
                partial_delivery = False
                for output, raw in deliveries:
                    if history is not None:
                        await self._history_attach(history, output, raw)
                    delivery_name = self._delivery_filename(output)
                    if delivery_name != output.name:
                        await self._send(
                            adapter,
                            chat_id,
                            "Aviso: por el límite de Telegram, el archivo se enviará con un nombre acortado a 64 caracteres.",
                            thread_id,
                        )
                    caption = self._success_caption(raw)
                    delivery = await adapter.send_document(
                        chat_id=str(chat_id),
                        file_path=str(output),
                        file_name=delivery_name,
                        caption=caption,
                        metadata={"thread_id": thread_id} if thread_id is not None else None,
                    )
                    if not delivery.success:
                        if not delivered_outputs:
                            raise RuntimeError("Telegram no confirmó la entrega del Excel")
                        partial_delivery = True
                        break
                    delivered_outputs.append((output, raw))
                    delivered_filename = getattr(delivery, "delivered_filename", None)
                    if delivered_filename is not None and delivered_filename != delivery_name:
                        logger.warning(
                            "[PDF-XLSX] stage=delivery status=DELIVERY_FILENAME_MISMATCH expected=%r delivered=%r",
                            delivery_name,
                            delivered_filename,
                        )
                incomplete = any(raw.get("conversion_incomplete") is True for _, raw in deliveries)
                final_result = dict(result)
                first = deliveries[0][1]
                generated_rows = sum(int(raw.get("rows_ok") or 0) for _, raw in deliveries)
                delivered_rows = sum(int(raw.get("rows_ok") or 0) for _, raw in delivered_outputs)
                final_result.update({
                    "id_contribuyente": first.get("id_contribuyente"),
                    "periodo": first.get("periodo"),
                    "rows_ok": delivered_rows,
                    "generated_rows_ok": generated_rows,
                    "delivered_rows_ok": delivered_rows,
                    "generated_file_count": len(deliveries),
                    "delivered_file_count": len(delivered_outputs),
                    "conversion_incomplete": incomplete,
                })
                if history is not None:
                    await self._history_finish(
                        history,
                        state="incompleto" if incomplete or partial_delivery else "completado",
                        reason_code=("entrega_parcial" if partial_delivery else
                                     "saldos_no_cierran" if incomplete else "conversion_completada"),
                        reason_text=(
                            f"Se entregaron {len(delivered_outputs)} de {len(deliveries)} Excel; Telegram no confirmó el resto."
                            if partial_delivery else
                            "La planilla fue generada, pero la cadena de saldos no cierra."
                            if incomplete else "La conversión y la entrega finalizaron correctamente."
                        ),
                        result=final_result,
                        converted=True,
                    )
        except asyncio.CancelledError:
            if history is not None:
                try:
                    await asyncio.shield(self._history_finish(
                        history,
                        state="cancelado",
                        reason_code="cancelado_por_usuario",
                        reason_text="La operación fue cancelada antes de finalizar.",
                        result=result,
                        converted=False,
                    ))
                except Exception:
                    logger.exception("[PDF-XLSX] stage=history_cancel status=ERROR")
            raise
        except ConversionFailure as exc:
            logger.warning(
                "[PDF-XLSX] run_id=%s stage=convert status=%s reason=%s",
                exc.run_id,
                exc.status,
                exc.reason,
            )
            if history is not None:
                await self._history_finish(
                    history,
                    state="fallido",
                    reason_code=CODIGO_CUOTA if exc.cuota else self._history_reason_code(exc.reason),
                    reason_text=self._failure_message(exc),
                    result=result,
                    converted=False,
                )
            await self._send(adapter, chat_id, self._failure_message(exc), thread_id)
            return True
        except Exception as exc:
            logger.exception("[PDF-XLSX] stage=delivery status=ERROR_TECNICO error=%s", type(exc).__name__)
            try:
                if history is not None:
                    await self._history_finish(
                    history,
                    state="incompleto" if output is not None else "fallido",
                    reason_code="entrega_no_confirmada" if output is not None else "error_tecnico",
                    reason_text=(
                        "El Excel fue generado, pero Telegram no confirmó su entrega."
                        if output is not None else "La conversión terminó por un error técnico."
                    ),
                    result=result,
                    converted=output is not None,
                )
            except Exception:
                logger.exception("[PDF-XLSX] stage=history_finish status=ERROR")
            await self._send(adapter, chat_id, "Ocurrió un error técnico al convertir o entregar el Excel.", thread_id)
            return True
        if partial_delivery:
            await self._send(
                adapter, chat_id,
                f"Se entregaron {len(delivered_outputs)} de {len(deliveries)} Excel. "
                "Telegram no confirmó los pendientes; la entrega quedó parcial.",
                thread_id,
            )
        else:
            await self._send(
                adapter, chat_id, "Excel enviado." if len(deliveries) == 1 else f"Se entregaron {len(deliveries)} Excel.",
                thread_id,
                self._cruce_offer(adapter, chat_id, thread_id, user_id, final_result) if len(deliveries) == 1 else None,
            )
        if len(deliveries) > 1:
            for delivered_output, raw in delivered_outputs:
                offer = self._cruce_offer(adapter, chat_id, thread_id, user_id, raw)
                if offer is not None:
                    await self._send(adapter, chat_id, f"Cruce IVA para {delivered_output.name}:", thread_id, offer)
        return True

    @staticmethod
    def _cruce_offer(adapter, chat_id, thread_id, user_id, result: dict[str, Any] | None):
        """Botón «Cruzar con Libros IVA» para la planilla entregada (Ágora #122).

        El router informa el contribuyente que resolvió y la salida relativa a
        ~/clientes/, la misma ruta que registra en router_pdf.tbl_archivos_generados.
        Sin esos datos (p. ej. conversión sin router) no se ofrece nada.
        """
        cruce = getattr(adapter, "_cruce_iva_flow", None)
        if cruce is None or not isinstance(result, dict):
            return None
        try:
            return cruce.register_offer(
                user_id=user_id, chat_id=chat_id, thread_id=thread_id,
                contributor_id=result.get("id_contribuyente"),
                ruta_relativa=result.get("output_relative_to_clientes"),
            )
        except Exception as exc:
            logger.warning("[PDF-XLSX] stage=cruce_offer status=SKIPPED error=%s", type(exc).__name__)
            return None

    async def _history_start(self, message, document) -> dict[str, int]:
        if self.history is None:
            raise RuntimeError("HISTORY_RUNTIME_UNAVAILABLE")
        message_id = getattr(message, "message_id", None)
        telegram_id = getattr(message.from_user, "id", None)
        if not isinstance(message_id, int) or not isinstance(telegram_id, int):
            raise RuntimeError("HISTORY_IDENTITY_UNAVAILABLE")
        handle = await self.history.start(
            telegram_id=telegram_id,
            operation="resumen_bancario_xlsx",
            key_material=f"telegram:{message.chat_id}:{message_id}",
            reference=Path(str(getattr(document, "file_name", "documento.pdf"))).name,
            lease_seconds=int(self.document_timeout_seconds) + 120,
        )
        return {"id_corrida": handle.run_id, "id_item": handle.item_id}

    async def _history_attach(self, history: dict[str, int], output: Path, result: dict[str, Any]) -> None:
        contributor = result.get("id_contribuyente")
        relative = result.get("output_relative_to_clientes")
        if not isinstance(contributor, int) or not isinstance(relative, str):
            raise RuntimeError("HISTORY_RESULT_IDENTITY_INVALID")
        if self.history is None:
            raise RuntimeError("HISTORY_RUNTIME_UNAVAILABLE")
        handle = RunHandle(history["id_corrida"], history["id_item"])
        await self.history.attach(
            handle, handle.item_id, contributor_id=contributor,
            output=output, output_relative=relative,
        )

    async def _history_finish(
        self,
        history: dict[str, int],
        *,
        state: str,
        reason_code: str,
        reason_text: str,
        result: dict[str, Any] | None,
        converted: bool,
    ) -> None:
        if self.history is None:
            raise RuntimeError("HISTORY_RUNTIME_UNAVAILABLE")
        handle = RunHandle(history["id_corrida"], history["id_item"])
        kwargs: dict[str, Any] = {
            "state": state,
            "reason_code": reason_code,
            "reason_text": reason_text,
            "effects": [
                {"codigo": "convertir", "realizado": converted},
                {"codigo": "presentar", "realizado": False, "detalle": "Esta operación no presenta declaraciones."},
                {"codigo": "pagar", "realizado": False, "detalle": "Esta operación no realiza pagos."},
            ],
        }
        if result is not None:
            if isinstance(result.get("id_contribuyente"), int):
                kwargs["contributor_id"] = result["id_contribuyente"]
            if isinstance(result.get("periodo"), str) and result["periodo"]:
                kwargs["period"] = result["periodo"]
            if isinstance(result.get("rows_ok"), int):
                kwargs["delivered_count"] = result["rows_ok"]
        await self.history.finish_single(handle, **kwargs)

    @staticmethod
    def _history_reason_code(reason: str) -> str:
        normalized = re.sub(r"[^a-z0-9]+", "_", reason.lower()).strip("_")
        return normalized[:80] if len(normalized) >= 3 else "error_conversion"

    async def _convert(
        self,
        document,
        workdir: Path,
        progress: Callable[[str, int, int], Awaitable[None]] | None = None,
        *,
        telegram_user_id: str | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        run_id = uuid.uuid4().hex
        source_dir = self.input_cache_dir / run_id
        source_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
        source_dir.chmod(0o700)
        original = Path(str(getattr(document, "file_name", "") or "documento.pdf")).name
        source_name = original if original.lower().endswith(".pdf") else f"{original}.pdf"
        source = source_dir / source_name
        output = workdir / self._xlsx_name(document)
        telegram_file = await document.get_file()
        await telegram_file.download_to_drive(custom_path=source)
        source.chmod(0o600)
        if self.router_project_dir is not None and self.router_project_dir.is_dir():
            return await self._convert_with_router(source, workdir, run_id, progress,
                                                   telegram_user_id=telegram_user_id)
        proc = await asyncio.create_subprocess_exec(
            str(self._converter_python()), "-m", "conversion_documentos.convertir_documento",
            "--input", str(source), "--output", str(output),
            cwd=str(self.project_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            raw, stderr = await asyncio.wait_for(
                self._communicate_with_progress(proc, progress),
                timeout=self.document_timeout_seconds,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise ConversionFailure("VISION_BACKEND_UNAVAILABLE", "DOCUMENT_TIMEOUT", run_id) from None
        result = self._read_result(raw)
        if proc.returncode != 0 or not result.get("ok") or not output.is_file():
            status = str(result.get("status") or "ERROR_TECNICO")
            reason = str(result.get("reason") or f"SUBPROCESS_EXIT_{proc.returncode}")
            logger.warning(
                "[PDF-XLSX] run_id=%s stage=subprocess status=%s reason=%s stderr_present=%s",
                run_id,
                status,
                reason,
                bool(stderr.strip()),
            )
            raise ConversionFailure(status, reason, run_id, mensaje_si_cuota(result))
        return output, result

    def _router_command(self, source: Path, telegram_user_id: str | None = None) -> list[str]:
        hermes_home = Path(os.getenv("HERMES_HOME", str(Path.home() / ".hermes")))
        uv = hermes_home / "bin" / "uv"
        if not uv.is_file():
            raise RuntimeError("ROUTER_RUNTIME_UNAVAILABLE")
        return [
            str(uv), "run", "--with", "pdfplumber", "--with", "openpyxl", "python3",
            "skills/accounting/pdf-contable-router/scripts/router.py", "ingest",
            "--input", str(source),
            # Estudio y usuario del solicitante para el catálogo de documentos (Ágora #115).
            *(["--telegram-user-id", str(telegram_user_id)] if telegram_user_id else []),
        ]

    def _cleanup_preserved_staging(self, source: Path) -> None:
        staging = source.parent
        root = self.input_cache_dir
        if (
            root.is_symlink()
            or staging.is_symlink()
            or not root.is_dir()
            or not staging.is_dir()
            or staging.parent != root
            or source.parent != staging
        ):
            logger.error("[PDF-XLSX] stage=staging_cleanup status=CONTAINMENT_REJECTED")
            return
        shutil.rmtree(staging)

    async def _convert_with_router(
        self,
        source: Path,
        workdir: Path,
        run_id: str,
        progress: Callable[[str, int, int], Awaitable[None]] | None,
        *,
        telegram_user_id: str | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        if progress is not None:
            await progress("interpreting", 1, 1)
        proc = await asyncio.create_subprocess_exec(
            *self._router_command(source, telegram_user_id),
            cwd=str(self.router_project_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            raw, stderr = await asyncio.wait_for(proc.communicate(), timeout=self.document_timeout_seconds)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise ConversionFailure("ERROR_TECNICO", "DOCUMENT_TIMEOUT", run_id) from None
        result = self._read_result(raw)
        raw_outputs = result.get("outputs") if isinstance(result.get("outputs"), list) else []
        output = workdir / "missing.xlsx"
        failure_result = result
        if raw_outputs:
            missing_output = any(
                not isinstance(raw, dict)
                or raw.get("status", "CONVERTED") != "CONVERTED"
                or not isinstance(raw.get("output_path"), str)
                or not Path(raw["output_path"]).is_file()
                for raw in raw_outputs
            )
            first = raw_outputs[0]
            if isinstance(first, dict) and isinstance(first.get("output_path"), str):
                output = Path(first["output_path"])
            if missing_output:
                failed = next(
                    (raw for raw in raw_outputs if isinstance(raw, dict) and raw.get("status", "CONVERTED") != "CONVERTED"),
                    None,
                )
                failure_result = dict(result, **failed) if failed is not None else dict(result, reason="OUTPUT_CONTRACT_INVALID")
        else:
            output_value = result.get("output_path")
            output = Path(output_value) if isinstance(output_value, str) else output
            missing_output = not output.is_file()
        if proc.returncode != 0 or result.get("status") != "CONVERTED" or missing_output:
            status = str(failure_result.get("status") or "ERROR_TECNICO")
            reason = self._router_failure_reason(failure_result, stderr, proc.returncode)
            logger.warning(
                "[PDF-XLSX] run_id=%s stage=router status=%s reason=%s stderr_present=%s",
                run_id, status, reason, bool(stderr.strip()),
            )
            raise ConversionFailure(status, reason, run_id, mensaje_si_cuota(result),
                                    original_not_saved(result))
        if progress is not None:
            await progress("validating", 1, 1)
        if result.get("reception_preserved") is True:
            self._cleanup_preserved_staging(source)
        return output, result

    async def _communicate_with_progress(
        self,
        proc,
        progress: Callable[[str, int, int], Awaitable[None]] | None,
    ) -> tuple[bytes, bytes]:
        async def read_stdout() -> bytes:
            chunks: list[bytes] = []
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                chunks.append(line)
                if progress is None:
                    continue
                try:
                    event = json.loads(line.decode("utf-8"))
                    if event.get("event") == "progress":
                        await progress(
                            str(event["stage"]),
                            int(event.get("current") or 0),
                            int(event.get("total") or 0),
                        )
                except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue
                except Exception as exc:
                    logger.warning(
                        "[PDF-XLSX] stage=progress status=TELEGRAM_PROGRESS_FAILED error=%s",
                        type(exc).__name__,
                    )
            return b"".join(chunks)

        stdout_task = asyncio.create_task(read_stdout())
        stderr_task = asyncio.create_task(proc.stderr.read())
        try:
            await proc.wait()
            return await stdout_task, await stderr_task
        except BaseException:
            stdout_task.cancel()
            stderr_task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            raise

    @staticmethod
    def _router_failure_reason(result: dict[str, Any], stderr: bytes, returncode: int | None) -> str:
        reported = result.get("reason")
        if isinstance(reported, str) and (
            re.fullmatch(r"[a-z][a-z0-9_]{2,80}", reported)
            or re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", reported)
        ):
            return f"ROUTER_{reported.upper()}"
        text = stderr.decode("utf-8", errors="replace")
        matches = re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Mismatch|Blocked))\b", text)
        if matches:
            normalized = re.sub(r"(?<!^)(?=[A-Z])", "_", matches[-1]).upper()
            return f"ROUTER_{normalized}"
        return f"ROUTER_SUBPROCESS_EXIT_{returncode}"

    @staticmethod
    def _success_caption(result: dict[str, Any]) -> str:
        if result.get("conversion_incomplete") is True:
            return "Excel generado con advertencia: el saldo inicial más los movimientos no coincide con el saldo final."
        rows = int(result.get("rows_ok") or 0)
        if rows == 0:
            return "Excel generado. No se detectaron movimientos del mes."
        return f"Excel generado: {rows} movimientos del mes."

    @staticmethod
    def _xlsx_name(document: Any) -> str:
        original = Path(str(getattr(document, "file_name", "") or "documento.pdf")).name
        stem = Path(original).stem.strip() or "documento"
        return f"{stem}.xlsx"

    @staticmethod
    def _failure_message(error: ConversionFailure) -> str:
        if getattr(error, "cuota", None):
            return error.cuota
        text = PdfXlsxFlow._business_failure_message(error)
        if getattr(error, "original_not_saved", False):
            if error.reason == "ROUTER_CONTRIBUTOR_COMAFI_PENDIENTE":
                return text + " El original quedó en la recepción para revisión."
            text += " " + ORIGINAL_NOT_SAVED_TEXT
        return text

    @staticmethod
    def _business_failure_message(error: ConversionFailure) -> str:
        business_messages = {
            "ROUTER_UNIDENTIFIED": "El documento no corresponde todavía a un emisor reconocido.",
            "ROUTER_IDENTIFIED_NO_ROUTE": "El formato de este documento todavía no está soportado.",
            "ROUTER_LAYOUT_NOT_SUPPORTED": "El formato de este documento todavía no está soportado.",
            "ROUTER_ROUTE_NOT_CONNECTED": "El formato fue reconocido y quedó preservado; su procesamiento aún no está habilitado.",
            "ROUTER_AMBIGUOUS": "El emisor o formato del documento requiere revisión.",
            "ROUTER_CONTRIBUTOR_NOT_RESOLVED": "No pude identificar con certeza a qué contribuyente pertenece el resumen.",
            "ROUTER_CONTRIBUTOR_COMAFI_PENDIENTE": (
                "El PDF quedó pendiente de identificar. "
                "Revisá en Contribuyentes que el titular esté dado de alta y habilitado para tu cartera. "
                "Si no administrás la cartera, pedile al administrador de tu estudio que lo revise."
            ),
            "ROUTER_BBVA_CIERRE_NO_VERIFICADO": "No pudimos verificar el saldo de cierre de una cuenta. El PDF quedó conservado para revisión.",
            "ROUTER_RESERVA_BANCARIA_OCUPADA": "No se pudo guardar el resultado por una contención temporal. El original sigue guardado. No hace falta enviarlo otra vez.",
            "ROUTER_QPDF_CHECK_FAILED": "El PDF está dañado o protegido con contraseña y no se pudo leer. Descargalo de nuevo del banco y volvé a mandarlo.",
            "ROUTER_INVALID_PDF": "El PDF está dañado o protegido con contraseña y no se pudo leer. Descargalo de nuevo del banco y volvé a mandarlo.",
            "ROUTER_DOCUMENT_TIMEOUT": "La conversión tardó más de lo esperado. Volvé a intentarlo.",
            "ROUTER_PAGE_TIMEOUT": "La conversión tardó más de lo esperado. Volvé a intentarlo.",
            "ROUTER_TIMEOUT": "La conversión tardó más de lo esperado. Volvé a intentarlo.",
            "ROUTER_SUBPROCESS_TIMEOUT": "La conversión tardó más de lo esperado. Volvé a intentarlo.",
            "ROUTER_LAYOUT_MISMATCH": "El formato del resumen cambió y necesita revisión antes de convertirlo.",
            "ROUTER_EXTRACTION_FAILURE": "No pude leer todos los movimientos del resumen. El documento quedó preservado para revisión.",
        }
        if error.reason in business_messages:
            return business_messages[error.reason]
        if error.reason.startswith("ROUTER_INVALID_PDF"):
            return "El PDF está dañado o protegido con contraseña y no se pudo leer. Descargalo de nuevo del banco y volvé a mandarlo."
        if error.reason.startswith("ROUTER_"):
            return "No pude procesar el PDF. El diagnóstico quedó registrado para revisión."
        if error.status == "PDF_CIFRADO":
            return "El PDF está cifrado. Enviá una copia sin contraseña."
        if error.status == "VISION_BACKEND_UNAVAILABLE" and error.reason in {
            "PAGE_TIMEOUT", "DOCUMENT_TIMEOUT", "TimeoutError"
        }:
            return "El servicio de interpretación visual no respondió a tiempo. Volvé a intentar."
        if error.status == "VISION_BACKEND_UNAVAILABLE":
            return "El servicio de interpretación visual no está disponible en este momento."
        if error.status == "NO_TABULAR_DATA":
            return "El PDF no contiene tablas que se puedan convertir."
        return "Ocurrió un error técnico durante la conversión del PDF."

    def _converter_python(self) -> Path:
        python = self.project_dir / ".venv" / "bin" / "python"
        if not python.is_file():
            raise RuntimeError("ENTORNO_DE_CONVERSION_NO_DISPONIBLE")
        return python

    @staticmethod
    def _read_result(raw: bytes) -> dict[str, Any]:
        for line in reversed(raw.decode("utf-8", errors="replace").splitlines()):
            try:
                result = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(result, dict):
                return result
        return {}
