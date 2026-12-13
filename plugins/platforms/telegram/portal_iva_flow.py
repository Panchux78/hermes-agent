"""Flujo Telegram para descargar CSV de Ventas y Compras desde Portal IVA."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TimedOut

from hermes_constants import get_hermes_home

from plugins.platforms.telegram.accesos_texto import como_comprobar
from plugins.platforms.telegram.menu_buttons import menu_label
from plugins.platforms.telegram.bot_run_history import BotRunHistory, RunHandle
from plugins.platforms.telegram.documentos_contabot import CODIGO_CUOTA, archivo_guardado, mensaje_si_cuota
from plugins.platforms.telegram.contributor_selector import (
    begin_contributor_offer,
    BATCH_PROMPT, PICK_AT_LEAST_ONE, add_contributor, consume_selection_command, include_unavailable, selection_actions, selection_command,
    CONTRIBUTOR_PROMPT,
    ContributorOffer,
)
from plugins.platforms.telegram.fiscal_scope import (
    ACCOUNT_NOT_LINKED_MESSAGE,
    AccountNotLinked,
    aviso_del_ejecutor,
    FiscalScope,
    InvalidCuit,
)
from plugins.platforms.telegram.fiscal_credentials import (
    lookup_connection,
    sanitized_psql_failure,
    verification_connection,
    require_delivery_scope,
)

try:
    import fcntl
except ImportError:  # Windows gateway: keep Telegram importable, hide this Linux-only feature.
    fcntl = None

logger = logging.getLogger(__name__)
_CLIENTES_ROOT = Path(os.environ.get("CONTABOT_CLIENTES_ROOT", Path.home() / "clientes"))
_EXECUTOR = Path(os.environ.get(
    "CONTABOT_PORTAL_IVA_EXECUTOR", Path.home() / "procedimientos/portal-iva/portal_iva.py"
))
_BATCH_EXECUTOR_RAW = os.environ.get("CONTABOT_PORTAL_IVA_BATCH_EXECUTOR")
_BATCH_EXECUTOR = Path(_BATCH_EXECUTOR_RAW) if _BATCH_EXECUTOR_RAW else None
_UV = get_hermes_home() / "bin/uv"
from plugins.platforms.telegram.period_input import SPECS, parse_period, propose_period, route_period_callback, sender

_STATE_ROOT = Path(os.environ.get(
    "CONTABOT_STATE_ROOT", Path.home() / ".local/state/contabot"
))
_LOCK_ROOT = _STATE_ROOT / "portal-iva/telegram-locks"
_CAPTCHA_ROOT = _STATE_ROOT / "portal-iva/runs"
_BATCH_RESULT_ROOT = _STATE_ROOT / "portal-iva/telegram-results"
_RUN_TIMEOUT_SECONDS = 1800
# #144: un caso sin motivo informado no es una respuesta de ARCA.
_SIN_MOTIVO = "Caso sin resultado informado."
# Fallos del lote que no son errores internos de ContaBot: tienen su propio texto.
_FALLOS_NO_INTERNOS = {"PORTAL_IVA_BATCH_QUOTA", "PORTAL_IVA_STATE_INVALID", "PORTAL_IVA_SELECTION_STALE",
                       "PORTAL_IVA_DATABASE_PERMISSIONS", "PORTAL_IVA_DATABASE_UNAVAILABLE"}
_ERROR_INTERNO_AVISADO = "Error interno de ContaBot; ya fue avisado."
_ERROR_INTERNO_SIN_AVISO = "Error interno de ContaBot; no se pudo avisar al equipo técnico."
_PIPE_STREAM_LIMIT = 256 * 1024
_LIBROS = ('ventas', 'compras', 'importaciones_bienes')
_LIBRO_UI = {'ventas': 'Ventas', 'compras': 'Compras', 'importaciones_bienes': 'Importaciones de bienes'}
_PIPE_CAPTURE_LIMIT = 4 * 1024 * 1024
_TELEGRAM_ZIP_LIMIT = 45_000_000
_TELEGRAM_FILE_LIMIT = 50_000_000
_ZIP_PACK_BUDGET = 44_000_000
_CAPTCHA_TIMEOUT_SECONDS = 300
_CAPTCHA_SOLUTION = re.compile(r"[A-Za-z0-9]{4,20}")
_UNVERIFIED_KEY_HELP = (
    "Sólo podés elegir responsables inscriptos con condición vigente consultada "
    "en ARCA y clave verificada."
)
_IVA_INELIGIBLE = {
    "diferencia_iva": "La condición IVA del estudio difiere de la informada por ARCA. Revisá ambas en la ficha fiscal del panel antes de pedir los Libros IVA.",
    "monotributo": "ARCA lo registra como responsable monotributista. No se puede iniciar Libro IVA para este contribuyente.",
    "revisar": "La condición frente al IVA quedó para revisar. Actualizala y confirmala antes de pedir los Libros IVA.",
    "sin_verificar": "ARCA no pudo verificar la condición frente al IVA. Consultala nuevamente antes de pedir los Libros IVA.",
    "sin_consultar": "Todavía no se consultó la condición frente al IVA en ARCA. Hacé esa consulta primero.",
    "consulta_vencida": "La consulta de la condición IVA tiene más de 30 días. Actualizala en ARCA antes de pedir los Libros IVA.",
    "clave_sin_verificar": "La clave ARCA no está comprobada o la representación no es única. " + como_comprobar("ARCA"),
    "varias_claves": ("Tiene más de una clave ARCA verificada de representantes y ninguna propia, y ContaBot no elige entre "
                      "ellas. Revisá Accesos en la ficha del panel."),
    "no_autorizado": "No se puede consultar ese contribuyente con tu acceso actual.",
}


@dataclass
class FlowState:
    user_id: str
    nonce: str
    stage: str
    operation: str = "generar"
    contributor_id: int | None = None
    slug: str | None = None
    cuit: str | None = None
    nombre: str | None = None
    period: str | None = None
    configuracion_version: int | None = None
    progress_message: Any = None
    progress_label: str = "Generando CSV de período nuevo…"
    cancelled: bool = False
    captcha_nonce: str | None = None
    captcha_response: asyncio.Future | None = None
    created_at: float = field(default_factory=time.monotonic)
    candidates: dict[int, dict[str, Any]] = field(default_factory=dict)
    scope_item: dict[str, Any] | None = None
    selected_clients: list[dict[str, Any]] = field(default_factory=list)
    excluded_clients: dict[int, str] = field(default_factory=dict)
    period_from: str | None = None
    period_to: str | None = None
    batch_months: int = 0
    batch_files: dict[int, dict[tuple[str, str], str]] = field(default_factory=dict)
    ddjj_periods: list[str] = field(default_factory=list)
    mr_impuesto: str | None = None
    mr_tipo: str | None = None
    mr_desde: str | None = None
    mr_hasta: str | None = None
    mc_sentido: str | None = None
    mc_desde: str | None = None
    mc_hasta: str | None = None


class PortalIvaFlow:
    """Privileged Telegram flow; credentials are read only by portal_iva.py."""

    def __init__(self, *, executor: Path = _EXECUTOR, batch_executor: Path | None = _BATCH_EXECUTOR,
                 uv: Path = _UV,
                 clients_root: Path = _CLIENTES_ROOT, captcha_root: Path = _CAPTCHA_ROOT,
                 batch_result_root: Path = _BATCH_RESULT_ROOT,
                 query_connection=None, write_connection=None, runtime_python: Path | None = None,
                 history: BotRunHistory | None = None) -> None:
        # CCMA/SCT reuse only identity lookup, with their restricted connection.
        # Defaults preserve the existing Portal IVA executor and DB connection.
        self.query_connection = query_connection or lookup_connection
        self.write_connection = write_connection or verification_connection
        self.runtime_python = runtime_python
        self.executor = Path(executor)
        self.batch_executor = Path(batch_executor) if batch_executor is not None else self.executor.with_name("portal_iva_lote.py")
        self.uv = Path(uv)
        self.clients_root = Path(clients_root)
        self.captcha_root = Path(captcha_root)
        self.batch_result_root = Path(batch_result_root)
        self.states: dict[str, FlowState] = {}
        self.processes: dict[str, asyncio.subprocess.Process] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.execution_locks: dict[str, str] = {}
        self.execution_lock_fds: dict[str, int] = {}
        self.history = history

    def available(self) -> bool:
        return fcntl is not None and self.executor.is_file() and self.uv.is_file() and self.clients_root.is_dir()

    @staticmethod
    def _key(chat_id: Any, thread_id: Any, user_id: Any) -> str:
        return f"{chat_id}:{thread_id or ''}:{user_id}"

    @staticmethod
    def _visible_cuit(cuit: str) -> str:
        return f"{cuit[:2]}-******-{cuit[-1:]}" if re.fullmatch(r"\d{11}", cuit or "") else "CUIT oculto"

    @staticmethod
    def _progress_text(stage: str) -> str | None:
        if stage.startswith('ddjj:'):
            from plugins.platforms.telegram.portal_iva_ddjj_flow import progress
            return progress(stage)
        if stage.startswith('mr:'):
            from plugins.platforms.telegram.mis_retenciones_flow import progress
            return progress(stage)
        if stage.startswith('mc:'):
            from plugins.platforms.telegram.mis_comprobantes_flow import progress
            return progress(stage)
        return {
            "generar": "Generando CSV de período nuevo…",
            "buscar_presentado": "Buscando presentación…",
            "descargar_ventas": "Descargando Libro IVA Ventas…",
            "descargar_compras": "Descargando Libro IVA Compras…",
            "validar_archivos": "Validando archivos…",
        }.get(stage)

    @staticmethod
    def _sql_scalar(value: str) -> str:
        return base64.b64encode(value.encode("utf-8")).decode("ascii")

    @staticmethod
    async def _send(adapter, chat_id: Any, text: str, thread_id: Any = None, reply_markup: Any = None):
        kwargs: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if thread_id is not None:
            kwargs["message_thread_id"] = thread_id
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        return await adapter._bot.send_message(**kwargs)

    async def _reject(self, *, user_id: Any, operation: str, key_material: str,
                      code: str, text: str, contributor_id: int | None = None) -> None:
        if self.history is None:
            return
        operation_code = (
            "arca_f931_excel" if operation == "f931" else
            "portal_iva_ddjj_iva_excel" if operation == "ddjj-iva" else
            "arca_mis_retenciones" if operation == "mis-retenciones" else
            "arca_mis_comprobantes" if operation == "mis-comprobantes" else
            "portal_iva_generar_csv" if operation == "generar"
            else "portal_iva_lote_presentados" if operation == "descargar-lote"
            else "portal_iva_descargar_presentados"
        )
        try:
            await self.history.reject(
                telegram_id=int(user_id), operation=operation_code,
                key_material=key_material, reference="Portal IVA",
                reason_code=code, reason_text=text, contributor_id=contributor_id,
            )
        except Exception:
            logger.exception("[PORTAL-IVA] terminal rejection could not be persisted")

    @staticmethod
    def _run_query(sql: str, connection) -> list[dict[str, Any]]:
        command, environment = connection()
        from plugins.platforms.telegram.execution_origin import environment as origin_environment
        environment = origin_environment(environment)
        run = subprocess.run(
            [*command, "-At", "-v", "VERBOSITY=sqlstate", "-c", sql], env=environment,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, check=False,
        )
        if run.returncode:
            sqlstate, first_line = sanitized_psql_failure(run.stderr)
            logger.error(
                "[PORTAL-IVA] database query failed returncode=%s sqlstate=%s first_line=%s",
                run.returncode, sqlstate, first_line,
            )
            code = (
                "PORTAL_IVA_DATABASE_PERMISSIONS"
                if sqlstate == "42501"
                else "PORTAL_IVA_DATABASE_UNAVAILABLE"
            )
            raise RuntimeError(code)
        return [json.loads(line) for line in run.stdout.splitlines() if line.strip()]

    def _query(self, sql: str) -> list[dict[str, Any]]:
        return self._run_query(sql, self.query_connection)

    def _write_query(self, sql: str) -> list[dict[str, Any]]:
        return self._run_query(sql, self.write_connection)

    def _scope(self, operation: str | None = None) -> FiscalScope:
        # Mis Comprobantes (#158) usa la misma elegibilidad que Mis Retenciones: acceso ARCA, sin exigir RI.
        # DDJJ de IVA (#177, turno 1900) elige la clave con la regla general de ContaBot, como el panel.
        return FiscalScope(self._query, "ARCA", "mis_retenciones" if operation in ("mis-retenciones", "mis-comprobantes")
                           else "ddjj" if operation == "ddjj-iva" else "f931" if operation == "f931" else "portal_iva")

    @staticmethod
    def _alcance(state: Any) -> tuple[str, ...]:
        """Sólo Mis Retenciones y Mis Comprobantes piden su propio alcance; los flujos de Libros IVA no cambian."""
        operation = getattr(state, "operation", None)
        return (operation,) if operation in ("mis-retenciones", "mis-comprobantes", "ddjj-iva", "f931") else ()

    def _search(self, term: str, telegram_id: Any, operation: str | None = None) -> list[dict[str, Any]]:
        scope = self._scope(operation)
        eligible = scope.search(telegram_id, term)
        complete = scope.visible(telegram_id, term)
        return include_unavailable(eligible, complete)

    def _by_id(self, item_id: int, telegram_id: Any, operation: str | None = None) -> list[dict[str, Any]]:
        return self._scope(operation).by_id(telegram_id, item_id)

    def _iva_reason(self, item_id: int, telegram_id: Any, operation: str | None = None) -> str:
        actor = FiscalScope._telegram_id(telegram_id)
        function = "fn_ddjj_iva_motivo_telegram" if operation == "ddjj-iva" else "fn_portal_iva_lote_motivo_telegram"
        rows = self._query(
            f"SELECT json_build_object('reason',console.{function}("
            f"{actor},{int(item_id)}))::text;"
        )
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise RuntimeError("PORTAL_IVA_IVA_STATUS_UNAVAILABLE")
        reason = rows[0].get("reason")
        return reason if reason in _IVA_INELIGIBLE or reason == "habilitado" else "no_autorizado"

    async def _ineligible_text(self, item_id: int, telegram_id: Any, operation: str | None = None) -> str:
        if operation in ("mis-retenciones", "mis-comprobantes"):
            # Para Mis Retenciones y Mis Comprobantes no cuenta la condición frente al IVA: sólo el acceso a ARCA.
            return "No tiene un acceso ARCA comprobado y único para consultar. " + como_comprobar("ARCA")
        try:
            # Sólo DDJJ de IVA pide su propio motivo; los flujos de Libros IVA llaman igual que antes.
            extra = (operation,) if operation == "ddjj-iva" else ()
            reason = await asyncio.to_thread(self._iva_reason, item_id, telegram_id, *extra)
        except Exception:
            return "No pude verificar la condición IVA en la base. No inicié la consulta."
        return _IVA_INELIGIBLE.get(reason, "El contribuyente no está habilitado para Libros IVA.")

    def _destinatarios_tecnicos(self) -> list[int]:
        """Telegram de los administradores globales activos (#144), vía la base."""
        rows = self._query("SELECT to_json(unnest(console.fn_telegram_avisos_tecnicos()))::text;")
        return [int(row) for row in rows if isinstance(row, int) or (isinstance(row, str) and row.isdigit())]

    async def _avisar_error_interno(self, adapter, exc: BaseException, referencia: str) -> bool:
        """Aviso inmediato al equipo técnico. True sólo si al menos un envío salió."""
        try:
            destinatarios = await asyncio.to_thread(self._destinatarios_tecnicos)
        except Exception:
            logger.exception("[PORTAL-IVA] no se pudieron obtener los destinatarios técnicos")
            return False
        texto = (f"ContaBot · error interno en Lote de Libros IVA presentados (Telegram).\n{referencia}\n"
                 f"Excepción: {type(exc).__name__}: {str(exc)[:200]}\n"
                 "Detalle en el journal del gateway. La contadora recibió "
                 f"«{_ERROR_INTERNO_AVISADO}».")
        enviados = 0
        for chat_id in destinatarios:
            try:
                await self._send(adapter, chat_id, texto)
                enviados += 1
            except Exception:
                logger.exception("[PORTAL-IVA] aviso técnico no entregado")
        return enviados > 0

    def _register_terminal_batch(self, run_id: int, clients: list[dict[str, Any]],
                                 periods: list[str], state: str, reason: str,
                                 text: str | None = None) -> None:
        if state not in {"fallido", "cancelado"} or not clients or not periods:
            raise RuntimeError("PORTAL_IVA_TERMINAL_BATCH_INVALID")
        # #144: el código y el texto públicos viajan a la base; sin ellos la
        # función SQL asumía el comodín de ARCA para cualquier lote fallido.
        payload = {"casos": [
            {"id_contribuyente": int(client["id"]), "periodo": period, "ok": False,
             "estado": state, "motivo": reason, "motivo_codigo": reason,
             "motivo_texto": text or ("El lote fue cancelado." if state == "cancelado" else "El lote no pudo completarse.")}
            for client in clients for period in periods
        ]}
        encoded = self._sql_scalar(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        rows = self._write_query(
            "SELECT console.fn_portal_iva_lote_registrar_telegram("
            f"{int(run_id)},'{periods[0]}-01'::date,'{periods[-1]}-01'::date,"
            f"convert_from(decode('{encoded}','base64'),'UTF8')::jsonb)::text;"
        )
        if len(rows) != 1 or not isinstance(rows[0], int):
            raise RuntimeError("PORTAL_IVA_TERMINAL_BATCH_NOT_RECORDED")

    @staticmethod
    def _cancel_keyboard(nonce: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[InlineKeyboardButton(menu_label("✕", "Cancelar"), callback_data=f"pi:cancel:{nonce}")]])

    @staticmethod
    def _candidate_keyboard(candidates: list[dict[str, Any]], nonce: str) -> InlineKeyboardMarkup:
        return ContributorOffer.from_rows(candidates).keyboard(
            callback_prefix="pi",
            nonce=nonce,
            cancel_text=menu_label("✕", "Cancelar"),
            button_factory=InlineKeyboardButton,
            markup_factory=InlineKeyboardMarkup,
        )

    async def start(self, adapter, query, chat_id: Any, thread_id: Any, user_id: str, operation: str) -> None:
        if operation not in {"generar", "descargar-presentados", "descargar-lote", "ddjj-iva", "f931", "mis-retenciones", "mis-comprobantes"}:
            await query.answer("Operación Portal IVA inválida.")
            return
        if operation == "f931" and str(chat_id) != str(user_id):
            await query.answer("Esta consulta se realiza por privado.")
            return
        key = self._key(chat_id, thread_id, user_id)
        if key in self.tasks:
            await query.answer("Ya hay una descarga Portal IVA en curso.")
            await self._reject(user_id=user_id, operation=operation, key_material=f"active:{key}:{getattr(getattr(query, 'message', None), 'message_id', 0)}", code="consulta_en_curso", text="Ya había una operación Portal IVA en ejecución para este usuario.")
            return
        try:
            await asyncio.to_thread(self._scope().require_actor, user_id)
            await asyncio.to_thread(self._scope().require_permission, user_id, "operaciones.ejecutar")
        except AccountNotLinked:
            await query.answer("Cuenta no vinculada")
            await self._send(adapter, chat_id, ACCOUNT_NOT_LINKED_MESSAGE, thread_id)
            return
        except PermissionError:
            await query.answer("No tenés permiso para ejecutar operaciones fiscales.")
            return
        except Exception as exc:
            code = self._safe_error_code(exc)
            logger.error("[PORTAL-IVA] start failed code=%s", code)
            try:
                await query.answer("Portal IVA no pudo iniciarse.")
            except Exception:
                logger.info("[PORTAL-IVA] callback answer failed after start error")
            text = (
                "Portal IVA no pudo iniciarse porque no se pudo acceder a la "
                "configuración fiscal local. No se consultó ARCA; requiere mantenimiento local."
            )
            try:
                await self._send(adapter, chat_id, text, thread_id)
            except Exception:
                logger.info("[PORTAL-IVA] user notification failed after start error")
            await self._reject(
                user_id=user_id, operation=operation,
                key_material=(
                    f"start:{getattr(getattr(query, 'message', None), 'message_id', 0)}:{operation}"
                ),
                code="base_fiscal_no_disponible", text=text,
            )
            return
        if operation == "mis-retenciones" and not self.executor.with_name('mis_retenciones.py').is_file():
            await query.answer("Mis Retenciones requiere mantenimiento local.")
            text = "Mis Retenciones no pudo iniciarse porque falta su ejecutor local. No se consultó ARCA."
            await self._send(adapter, chat_id, text, thread_id)
            await self._reject(user_id=user_id, operation=operation,
                key_material=f"runtime:{getattr(getattr(query, 'message', None), 'message_id', 0)}:{operation}",
                code="ejecutor_no_disponible", text=text)
            return
        if operation == "mis-comprobantes" and not self.executor.with_name('mis_comprobantes.py').is_file():
            await query.answer("Mis Comprobantes requiere mantenimiento local.")
            text = "Mis Comprobantes no pudo iniciarse porque falta su ejecutor local. No se consultó ARCA."
            await self._send(adapter, chat_id, text, thread_id)
            await self._reject(user_id=user_id, operation=operation,
                key_material=f"runtime:{getattr(getattr(query, 'message', None), 'message_id', 0)}:{operation}",
                code="ejecutor_no_disponible", text=text)
            return
        if (operation == "descargar-lote" and not self.batch_executor.is_file()) or (operation == "ddjj-iva" and not self.executor.with_name('portal_iva_ddjj.py').is_file()):
            await query.answer("Esta operación Portal IVA requiere mantenimiento local." if operation == 'ddjj-iva' else "El lote de Portal IVA requiere mantenimiento local.")
            text = (
                ("DDJJ de IVA no pudo iniciarse porque falta su ejecutor local. " if operation == 'ddjj-iva' else "El lote de Libros IVA no pudo iniciarse porque falta su ejecutor local. ") +
                "No se consultó ARCA y no se creó ningún borrador."
            )
            await self._send(adapter, chat_id, text, thread_id)
            await self._reject(
                user_id=user_id, operation=operation,
                key_material=(
                    f"runtime:{getattr(getattr(query, 'message', None), 'message_id', 0)}:{operation}"
                ),
                code="ejecutor_lote_no_disponible", text=text,
            )
            return
        self.states[key] = FlowState(
            user_id=user_id, nonce=uuid.uuid4().hex[:10], stage="client", operation=operation,
            progress_label=("Generando CSV de período nuevo…" if operation == "generar" else "Buscando presentación…"),
            created_at=time.monotonic(),
        )
        try:
            await query.answer({"mis-retenciones": "Mis Retenciones", "mis-comprobantes": "Mis Comprobantes", "f931": "DDJJ F.931 a Excel"}.get(operation, "Portal IVA"))
        except TimedOut:
            # El acuse del botón no es el inicio fiscal. Mandar la pregunta una sola vez.
            logger.warning("[PORTAL-IVA] callback ack timed out stage=contributor_prompt operation=%s", operation)
        prompt = BATCH_PROMPT if operation in {"descargar-lote", "f931"} else CONTRIBUTOR_PROMPT
        if operation == "descargar-lote":
            prompt += "\n\n" + _UNVERIFIED_KEY_HELP
        await self._send(
            adapter, chat_id, prompt, thread_id,
            self._cancel_keyboard(self.states[key].nonce),
        )

    async def callback(self, adapter, query, data: str, chat_id: Any, thread_id: Any, user_id: str) -> bool:
        key = self._key(chat_id, thread_id, user_id)
        if await route_period_callback(self.states, key, query, data, 'pi'):
            return True
        operation = {"pi:generar": "generar", "pi:descargar": "descargar-presentados", "pi:lote": "descargar-lote", "pi:ddjj": "ddjj-iva", "pi:f931": "f931", "pi:mr": "mis-retenciones", "pi:mc": "mis-comprobantes"}.get(data)
        if operation:
            await self.start(adapter, query, chat_id, thread_id, user_id, operation)
            return True
        if data.startswith("pi:mcs:"):
            from plugins.platforms.telegram.mis_comprobantes_flow import callback as mis_comprobantes_callback
            return await mis_comprobantes_callback(self, adapter, query, data, chat_id, thread_id, key)
        if data.startswith(("pi:mri:", "pi:mrt:")):
            from plugins.platforms.telegram.mis_retenciones_flow import callback as mis_retenciones_callback
            return await mis_retenciones_callback(self, adapter, query, data, chat_id, thread_id, key)
        if data == "pi:start":
            await query.answer("Elegí una operación desde Portal IVA.")
            return True
        cola_cancelar = re.fullmatch(r"pi:cola:(ddjj_iva|mis_retenciones|mis_comprobantes|arca_cuenta|libros_iva):([1-9][0-9]{0,17})", data)
        if cola_cancelar:
            from plugins.platforms.telegram.consultas_arca_cola import cancelar
            return await cancelar(self, query, chat_id, user_id, int(cola_cancelar.group(2)), cola_cancelar.group(1))
        done = re.fullmatch(r"pi:lc:([0-9a-f]{10})", data)
        if done:
            state = self.states.get(key)
            if (not state or state.nonce != done.group(1) or state.stage not in {"client", "batch_clients"}
                    or state.operation not in {"descargar-lote", "f931"} or time.monotonic() - state.created_at > 600):
                await query.answer("Esa selección ya no está vigente.")
                return True
            await query.answer()
            if (self.states.get(key) is state and state.nonce == done.group(1)
                    and state.stage in {"client", "batch_clients"}):
                await self._finish_clients(state, sender(adapter, chat_id, thread_id))
            return True
        cancel = re.fullmatch(r"pi:cancel:([0-9a-f]{10})", data)
        if cancel:
            state = self.states.get(key)
            if not state or state.nonce != cancel.group(1):
                await query.answer("Esta ejecución ya no está activa.")
                return True
            if state.stage == "delivering":
                await query.answer("Los CSV ya están en entrega; no se pueden cancelar.")
                return True
            await query.answer("Cancelando Portal IVA…")
            state.cancelled = True
            if state.captcha_response is not None and not state.captcha_response.done():
                state.captcha_response.set_result(None)
            proc = self.processes.get(key)
            if proc is not None and proc.returncode is None:
                await self._terminate_process(proc)
            text = ("Consulta cancelada." if state.operation == "f931" else
                    "Portal IVA cancelado. Si el procedimiento ya inició una escritura externa, el borrador puede haber quedado modificado; la evidencia quedó preservada.")
            if state.progress_message is None:
                self.states.pop(key, None)
                await query.edit_message_text(text, reply_markup=None)
            else:
                await self._edit_progress(state, text)
            return True
        select = re.fullmatch(r"pi:select:([0-9a-f]{10}):(\d+)", data)
        if not select:
            return False
        state = self.states.get(key)
        if state and state.stage != "running" and time.monotonic() - state.created_at > 600:
            self.states.pop(key, None)
            await self._reject(user_id=user_id, operation=state.operation, key_material=f"expired:{state.nonce}", code="seleccion_vencida", text="La selección del contribuyente venció antes de iniciar la operación.", contributor_id=state.contributor_id)
            await query.answer("Esta solicitud venció. Iniciá Portal IVA nuevamente.")
            return True
        if not state or state.nonce != select.group(1) or state.stage not in {"client", "batch_clients"}:
            await query.answer("Esta selección venció. Iniciá Portal IVA nuevamente.")
            return True
        try:
            selected_id = int(select.group(2))
            if selected_id not in state.candidates:
                await query.answer("La opción ya no está disponible.")
                await self._reject(user_id=user_id, operation=state.operation, key_material=f"stale:{state.nonce}:{selected_id}", code="contribuyente_no_disponible", text="El contribuyente elegido ya no estaba autorizado.")
                return True
            found = await asyncio.to_thread(self._by_id, selected_id, state.user_id, *self._alcance(state))
            found = [item for item in found if item.get("access_id")]
        except Exception:
            await query.answer("No pude validar la opción en la base. Probá nuevamente.")
            await self._reject(user_id=user_id, operation=state.operation, key_material=f"database:{state.nonce}:{select.group(2)}", code="base_no_disponible", text="La base canónica no permitió validar el contribuyente antes de ejecutar.")
            return True
        if not found:
            reason = await self._ineligible_text(selected_id, state.user_id, *self._alcance(state))
            await query.answer("No se puede iniciar la consulta.")
            await self._send(adapter, chat_id, reason, thread_id)
            await self._reject(user_id=user_id, operation=state.operation, key_material=f"revalidate:{state.nonce}:{selected_id}", code="contribuyente_no_autorizado", text=reason)
            return True
        await query.answer("Contribuyente seleccionado")
        if (self.states.get(key) is state and state.nonce == select.group(1)
                and state.stage in {"client", "batch_clients"}):
            begin_contributor_offer(state)
            await self._select(adapter, chat_id, thread_id, state, found[0])
        return True

    async def _captcha_text(self, adapter, message, state, chat_id, thread_id):
        solution = (message.text or "").strip()
        if not _CAPTCHA_SOLUTION.fullmatch(solution):
            await self._send(adapter, chat_id,
                "La solución debe tener entre 4 y 20 letras o números. Mirá la imagen y respondé sólo con esos caracteres.", thread_id)
            return True
        pending = state.captcha_response
        if pending is None or pending.done():
            await self._send(adapter, chat_id, "Ese captcha ya no está activo.", thread_id)
            return True
        state.progress_label = "Validando captcha…"
        await self._edit_progress(state, state.progress_label, keyboard=self._cancel_keyboard(state.nonce))
        pending.set_result(solution)
        return True

    async def text(self, adapter, message) -> bool:
        chat_id, user_id = message.chat_id, str(message.from_user.id)
        thread_id = getattr(message, "message_thread_id", None)
        key = self._key(chat_id, thread_id, user_id)
        state = self.states.get(key)
        if not state:
            return False
        if state.stage not in {"running", "captcha", "delivering"} and time.monotonic() - state.created_at > 600:
            self.states.pop(key, None)
            await self._reject(user_id=user_id, operation=state.operation, key_material=f"expired:{state.nonce}", code="solicitud_vencida", text="La solicitud venció antes de iniciar la operación.", contributor_id=state.contributor_id)
            await self._send(adapter, chat_id, "La solicitud venció. Iniciá Portal IVA nuevamente.", thread_id)
            return True
        if state.stage == "captcha":
            return await self._captcha_text(adapter, message, state, chat_id, thread_id)
        if state.stage in {"running", "delivering"}:
            await self._send(adapter, chat_id, "Portal IVA ya está en ejecución para esta solicitud.", thread_id)
            return True
        if state.stage == "f931_period":
            from plugins.platforms.telegram.f931_flow import receive_period
            return await receive_period(self, adapter, message, state, key)
        if state.stage == "batch_period":
            await propose_period(state, 'descargar-lote', message.text, prefix='pi',
                send=sender(adapter, chat_id, thread_id),
                submit=lambda selection: self._submit_batch_period(adapter, message, state, key, selection))
            return True
        if state.stage == 'ddjj_period':
            from plugins.platforms.telegram.portal_iva_ddjj_flow import receive_period
            return await receive_period(self, adapter, message, state, key)
        if state.stage == 'mc_period':
            from plugins.platforms.telegram.mis_comprobantes_flow import receive_period as mis_comprobantes_period
            return await mis_comprobantes_period(self, adapter, message, state, key)
        if state.stage == 'mr_period':
            from plugins.platforms.telegram.mis_retenciones_flow import receive_period as mis_retenciones_period
            return await mis_retenciones_period(self, adapter, message, state, key)
        if state.stage == "period":
            await propose_period(state, state.operation, message.text, prefix='pi',
                send=sender(adapter, chat_id, thread_id),
                submit=lambda selection: self._submit_single_period(adapter, message, state, key, selection))
            return True
        batch = state.operation in {"descargar-lote", "f931"}
        if await consume_selection_command(self.states, key, message.text,
                                           sender(adapter, chat_id, thread_id), batch=batch):
            return True
        if batch and selection_command(message.text) == "listo":
            await self._finish_clients(state, sender(adapter, chat_id, thread_id))
            return True
        nonce = begin_contributor_offer(state)
        try:
            raw_candidates = await asyncio.to_thread(self._search, message.text or "", state.user_id, *self._alcance(state))
            candidates = [item for item in raw_candidates if item.get("access_id")]
        except InvalidCuit:
            await self._send(adapter, chat_id, "El CUIT ingresado no es válido.", thread_id)
            return True
        except Exception:
            await self._send(adapter, chat_id, "No pude consultar la base canónica. Probá nuevamente.", thread_id)
            return True
        term = message.text or ""
        rows = include_unavailable(candidates, raw_candidates)
        for row in rows:
            if row.get('elegible') is False:
                reason = await self._ineligible_text(int(row['id']), state.user_id, *self._alcance(state))
                row['motivo'] = reason
                if state.operation == "descargar-lote" and len(rows) == 1:
                    state.excluded_clients[int(row['id'])] = f"{row['nombre']}: {reason}"
        if self.states.get(key) is not state or state.nonce != nonce:
            return True
        offer = ContributorOffer.from_rows(rows)
        state.candidates = offer.candidates
        if offer.single is not None:
            await self._select(adapter, chat_id, thread_id, state, offer.single)
        else:
            await self._send(adapter, chat_id, offer.message, thread_id,
                             offer.keyboard(callback_prefix="pi", nonce=state.nonce,
                                            cancel_text=menu_label("✕", "Cancelar"),
                                            selected_count=len(state.selected_clients),
                                            button_factory=InlineKeyboardButton, markup_factory=InlineKeyboardMarkup))
            if not offer.candidates and len(re.sub(r"\D", "", term)) == 11:
                await self._reject(user_id=user_id, operation=state.operation, key_material=f"unauthorized:{state.nonce}", code="contribuyente_no_autorizado", text="El CUIT solicitado no tenía acceso y representación ARCA autorizados.")
        return True

    async def _finish_clients(self, state, send):
        if not state.selected_clients:
            await send(PICK_AT_LEAST_ONE)
            return
        state.stage = "f931_period" if state.operation == "f931" else "batch_period"
        state.candidates = {}
        await send("Contribuyentes incluidos: " + ", ".join(item['nombre'] for item in state.selected_clients)
                   + self._excluded_summary(state) + "\n" + SPECS[state.operation].prompt)

    async def _submit_batch_period(self, adapter, message, state, key, selection):
        chat_id, thread_id = message.chat_id, getattr(message, "message_thread_id", None)
        state.period_from, state.period_to = selection.months[0], selection.months[-1]
        for client in state.selected_clients:
            try:
                checked = await asyncio.to_thread(self._by_id, int(client["id"]), state.user_id)
            except Exception:
                self.states.pop(key, None)
                await self._send(adapter, chat_id, "No inicié el lote: no pude verificar la condición IVA en la base. Probá más tarde.", thread_id)
                return True
            if len(checked) != 1 or not checked[0].get("access_id"):
                reason = await self._ineligible_text(int(client["id"]), state.user_id)
                self.states.pop(key, None)
                await self._send(adapter, chat_id, f"No inicié el lote. No incluido: {client['nombre']}: {reason}", thread_id)
                return True
        if self.states.get(key) is not state:
            return True
        from plugins.platforms.telegram.consultas_arca_cola import encolar_libros
        self.states.pop(key,None)
        return await encolar_libros(self,adapter,chat_id,state,[c['id'] for c in state.selected_clients],
                                    state.period_from,state.period_to)


    async def _submit_single_period(self, adapter, message, state, key, selection):
        chat_id, thread_id = message.chat_id, getattr(message, "message_thread_id", None)
        period = selection.months[0]
        if key in self.tasks:
            await self._send(adapter, chat_id, "Ya hay una descarga Portal IVA en curso.", thread_id)
            return True
        try:
            checked = await asyncio.to_thread(self._by_id, int(state.contributor_id), state.user_id)
        except Exception:
            self.states.pop(key, None)
            await self._send(adapter, chat_id, "No inicié la consulta: no pude verificar la condición IVA en la base. Probá más tarde.", thread_id)
            return True
        if len(checked) != 1 or not checked[0].get("access_id"):
            reason = await self._ineligible_text(int(state.contributor_id), state.user_id)
            self.states.pop(key, None)
            await self._send(adapter, chat_id, f"No inicié la consulta: {reason}", thread_id)
            return True
        if self.states.get(key) is not state:
            return True
        if state.operation=='generar':
            from plugins.platforms.telegram.iva_configuracion import consulta,resumen,version
            try:
                rows=await asyncio.to_thread(self._write_query,consulta(int(state.user_id),[int(state.contributor_id)],period))
                if len(rows)!=1 or not isinstance(rows[0],list) or len(rows[0])!=1:raise ValueError('preflight_no_verificado')
                config=rows[0][0]['configuracion']
                await self._send(adapter,chat_id,resumen(config),thread_id)
                if config['faltantes']:
                    await self._reject(user_id=state.user_id,operation=state.operation,
                        key_material='iva-config:'+state.nonce,code='configuracion_iva_incompleta',
                        text=resumen(config),contributor_id=state.contributor_id)
                    self.states.pop(key,None)
                    return True
                state.configuracion_version=version(config)
            except Exception:
                await self._reject(user_id=state.user_id,operation=state.operation,
                    key_material='iva-config:'+state.nonce,code='configuracion_iva_no_verificada',
                    text='No se pudo comprobar la configuración de IVA. No se inició ARCA.',
                    contributor_id=state.contributor_id)
                self.states.pop(key,None)
                await self._send(adapter,chat_id,'No se pudo comprobar la configuración de IVA. No se inició ARCA.',thread_id)
                return True
            preparar = adapter._provinciales_iibb_flows['pp']
            self.states.pop(key,None)
            return await preparar.encolar_uno(adapter,chat_id,state.user_id,state.nonce,checked[0],
                f'{period[5:]}/{period[:4]}',sender(adapter,chat_id,thread_id),thread_id)
        from plugins.platforms.telegram.consultas_arca_cola import encolar_libros
        self.states.pop(key,None)
        return await encolar_libros(self,adapter,chat_id,state,[state.contributor_id],period,period)


    async def _select(self, adapter, chat_id: Any, thread_id: Any, state: FlowState, item: dict[str, Any]) -> None:
        if state.operation in ("descargar-lote", "f931"):
            if state.operation == "descargar-lote" and state.selected_clients and int(state.selected_clients[0]["study_id"]) != int(item["study_id"]):
                await self._send(
                    adapter, chat_id,
                    "Un lote sólo puede contener contribuyentes del mismo estudio. "
                    "Terminá este lote o cancelalo para iniciar otro.",
                    thread_id,
                )
                return
            feedback = add_contributor(state.selected_clients, item)
            state.excluded_clients.pop(int(item['id']), None)
            state.stage = "batch_clients"
            await self._send(adapter, chat_id, f"{feedback}\n{BATCH_PROMPT}", thread_id,
                             InlineKeyboardMarkup(selection_actions("pi", state.nonce, len(state.selected_clients),
                                                                    button_factory=InlineKeyboardButton)))
            return
        state.contributor_id = int(item["id"])
        state.slug = str(item["slug"])
        state.cuit = str(item["cuit"])
        state.nombre = str(item["nombre"])
        state.scope_item = dict(item)
        state.stage = "period"
        if state.operation == 'mis-comprobantes':
            from plugins.platforms.telegram.mis_comprobantes_flow import after_contributor as mis_comprobantes_after
            await mis_comprobantes_after(self, adapter, chat_id, thread_id, state)
            return
        if state.operation == 'mis-retenciones':
            from plugins.platforms.telegram.mis_retenciones_flow import after_contributor
            await after_contributor(self, adapter, chat_id, thread_id, state)
            return
        prompt = SPECS[state.operation].prompt
        if state.operation == 'ddjj-iva':
            from plugins.platforms.telegram.portal_iva_ddjj_flow import PROMPT
            state.stage = 'ddjj_period'
            prompt = f'Contribuyente: {state.nombre}.\n{PROMPT}'
        if state.operation == "descargar-presentados":
            prompt = f"Contribuyente: {state.nombre}.\n{prompt}"
        await self._send(adapter, chat_id, prompt, thread_id)

    @staticmethod
    def _excluded_summary(state: FlowState) -> str:
        return ("\nNo incluidos:\n" + "\n".join(state.excluded_clients.values())
                if state.excluded_clients else "")

    def _command(self, slug: str, period: str, operation: str) -> list[str]:
        if not self.available():
            raise RuntimeError("PORTAL_IVA_RUNTIME_UNAVAILABLE")
        if operation not in {"generar", "descargar-presentados"}:
            raise RuntimeError("PORTAL_IVA_OPERATION_INVALID")
        # --no-project: el gateway corre con cwd en una release de root que
        # tiene pyproject.toml; sin esto uv intenta crear .venv ahí y sale
        # antes de ejecutar el procedimiento (09/10/2026).
        return [
            # openpyxl: lo usan los pasos posteriores a los libros (corrida 59061, 20/11/2026).
            str(self.uv), "run", "--no-project", "--with", "selenium", "--with", "openpyxl", "xvfb-run", "-a",
            "python3", str(self.executor), "--cliente", slug, "--periodo", period,
            "--operacion", operation, "--captcha-stdin",
        ]

    def _batch_command(self, state: FlowState, history_run_id: int | None,
                       result_file: Path) -> list[str]:
        if not self.batch_executor.is_file() or not state.period_from or not state.period_to:
            raise RuntimeError("PORTAL_IVA_BATCH_RUNTIME_UNAVAILABLE")
        command = [str(self.uv), "run", "--no-project", "--with", "selenium", "--with", "openpyxl", "xvfb-run", "-a",
                   "python3", str(self.batch_executor)]
        periods = self._period_range(state.period_from, state.period_to)
        for client in state.selected_clients:
            if not client.get("access_id") or not client.get("representative_id"):
                raise RuntimeError("PORTAL_IVA_BATCH_BINDING_UNAVAILABLE")
            for period in periods:
                command += ["--caso", (
                    f"{client['slug']}:{period}:{int(client['access_id'])}:"
                    f"{int(client['representative_id'])}"
                )]
        command += ["--captcha-stdin", "--result-file", str(result_file)]
        if history_run_id is not None:
            command += ["--history-run-id", str(history_run_id)]
        return command

    def _new_batch_result_target(self) -> tuple[Path, Path]:
        root = self.batch_result_root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = root.lstat()
        if (root.is_symlink() or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise RuntimeError("PORTAL_IVA_RESULT_ROOT_INVALID")
        directory = Path(tempfile.mkdtemp(prefix="run-", dir=root))
        directory.chmod(0o700)
        return directory, directory / "result.json"

    @staticmethod
    def _read_batch_result(path: Path) -> dict[str, Any]:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_size > 4 * 1024 * 1024):
                raise RuntimeError("PORTAL_IVA_RESULT_FILE_INVALID")
            chunks: list[bytes] = []
            remaining = info.st_size + 1
            while remaining:
                chunk = os.read(descriptor, min(remaining, 64 * 1024))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
        finally:
            os.close(descriptor)
        return PortalIvaFlow._parse_result(raw)

    def _acquire_execution_lock(self, key: str) -> None:
        if fcntl is None:
            raise RuntimeError("PORTAL_IVA_RUNTIME_UNAVAILABLE")
        _LOCK_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(_LOCK_ROOT, 0o700)
        path = _LOCK_ROOT / f"{hashlib.sha256(key.encode()).hexdigest()}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise RuntimeError("PORTAL_IVA_EXECUTION_ALREADY_RUNNING") from exc
        self.execution_lock_fds[key] = fd

    def _release_execution_lock(self, key: str) -> None:
        fd = self.execution_lock_fds.pop(key, None)
        if fd is not None and fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            await proc.wait()

    async def _edit_progress(self, state: FlowState, text: str, *, keyboard: Any = None) -> None:
        message = state.progress_message
        if message is None:
            return
        try:
            await message.edit_text(text, reply_markup=keyboard)
        except Exception:
            logger.warning("[PORTAL-IVA] progress edit failed")

    async def _ticker(self, state: FlowState, started: float) -> None:
        while not state.cancelled:
            await asyncio.sleep(10)
            if state.cancelled:
                return
            elapsed = int(time.monotonic() - started)
            await self._edit_progress(state, f"{state.progress_label} {elapsed} s", keyboard=self._cancel_keyboard(state.nonce))
    async def _batch_progress_event(self, state: FlowState, kind: str, payload: dict[str, Any]) -> None:
        try:
            contributor_id = int(payload["id_contribuyente"])
            period = str(payload["periodo"])
        except (KeyError, TypeError, ValueError):
            return
        client = next((item for item in state.selected_clients if int(item["id"]) == contributor_id), None)
        if client is None or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
            return
        if state.period_from and period < state.period_from:
            return
        if state.period_to and period > state.period_to:
            return
        files = state.batch_files.setdefault(contributor_id, {})
        if kind == "file":
            book, status = payload.get("tipo"), payload.get("estado")
            if book not in _LIBROS or status not in {"descargado", "sin_libro", "sin_solapa", "error", "no_consultada"}:
                return
            key = (period, book)
            if key in files:
                return
            files[key] = status
        elif kind != "case_start":
            return
        downloaded = sum(value == "descargado" for value in files.values())
        total = state.batch_months * len(_LIBROS) - sum(value in {"sin_libro", "sin_solapa"} for value in files.values())
        no_books = sorted({period for (period, _), status in files.items() if status == "sin_libro"})
        errors = sorted((period, book) for (period, book), status in files.items() if status == "error")

        def compact_periods(periods: list[str]) -> str:
            by_year: dict[str, list[str]] = {}
            for item in periods:
                by_year.setdefault(item[:4], []).append(item[5:])
            groups = []
            for year, months in by_year.items():
                if len(months) == 1:
                    groups.append(f"{months[0]}/{year}")
                else:
                    groups.append(f"{', '.join(months[:-1])} y {months[-1]}/{year}")
            return "; ".join(groups)

        notes = []
        if len(no_books) == 1:
            notes.append(f"{compact_periods(no_books)} sin libro presentado")
        elif no_books:
            notes.append(f"sin libro presentado: {compact_periods(no_books)}")
        for book in _LIBROS:
            periods = [item for item, item_book in errors if item_book == book]
            if len(periods) == 1:
                notes.append(f"{_LIBRO_UI[book]} {compact_periods(periods)}: error")
            elif periods:
                notes.append(f"error en {_LIBRO_UI[book]}: {compact_periods(periods)}")
        detail = f" ({'; '.join(notes)})" if notes else ""
        display_name = " ".join(str(client.get("nombre") or client["slug"]).split())
        state.progress_label = (
            f"Se descargaron {downloaded}/{total} archivos de {display_name}{detail}"
        )
        await self._edit_progress(state, state.progress_label, keyboard=self._cancel_keyboard(state.nonce))

    @staticmethod
    def _parse_result(raw: bytes) -> dict[str, Any]:
        try:
            lines = [line for line in raw.decode("utf-8", errors="strict").splitlines() if line.strip()]
        except UnicodeDecodeError as exc:
            raise RuntimeError("PORTAL_IVA_STDOUT_INVALID") from exc
        if len(lines) != 1:
            raise RuntimeError("PORTAL_IVA_STDOUT_INVALID")
        try:
            result = json.loads(lines[0])
        except json.JSONDecodeError as exc:
            raise RuntimeError("PORTAL_IVA_STDOUT_INVALID") from exc
        if not isinstance(result, dict):
            raise RuntimeError("PORTAL_IVA_STDOUT_INVALID")
        return result

    def _validated_captcha_path(self, raw_path: str, nonce: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{16}", nonce):
            raise RuntimeError("PORTAL_IVA_CAPTCHA_REQUEST_INVALID")
        candidate = Path(raw_path)
        if not candidate.is_absolute() or candidate.name != f"captcha-{nonce}.png":
            raise RuntimeError("PORTAL_IVA_CAPTCHA_REQUEST_INVALID")
        try:
            root = self.captcha_root.resolve(strict=True)
            relative = candidate.relative_to(root)
            cursor = root
            for part in relative.parts[:-1]:
                cursor = cursor / part
                if cursor.is_symlink():
                    raise RuntimeError("PORTAL_IVA_CAPTCHA_PATH_INVALID")
            if candidate.is_symlink():
                raise RuntimeError("PORTAL_IVA_CAPTCHA_PATH_INVALID")
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(root):
                raise RuntimeError("PORTAL_IVA_CAPTCHA_PATH_INVALID")
            metadata = resolved.stat()
        except (OSError, ValueError) as exc:
            raise RuntimeError("PORTAL_IVA_CAPTCHA_PATH_INVALID") from exc
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077 or not 0 < metadata.st_size <= 1_000_000):
            raise RuntimeError("PORTAL_IVA_CAPTCHA_PATH_INVALID")
        return resolved

    async def _answer_captcha(self, adapter, proc, state: FlowState, chat_id: Any,
                              thread_id: Any, payload: bytes) -> None:
        if state.captcha_response is not None:
            raise RuntimeError("PORTAL_IVA_CAPTCHA_REQUEST_DUPLICATE")
        try:
            request = json.loads(payload.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("PORTAL_IVA_CAPTCHA_REQUEST_INVALID") from exc
        if not isinstance(request, dict) or set(request) != {"nonce", "path"}:
            raise RuntimeError("PORTAL_IVA_CAPTCHA_REQUEST_INVALID")
        nonce, raw_path = request.get("nonce"), request.get("path")
        if not isinstance(nonce, str) or not isinstance(raw_path, str):
            raise RuntimeError("PORTAL_IVA_CAPTCHA_REQUEST_INVALID")
        captcha_path = self._validated_captcha_path(raw_path, nonce)
        if proc.stdin is None:
            raise RuntimeError("PORTAL_IVA_CAPTCHA_STDIN_UNAVAILABLE")
        state.stage = "captcha"
        state.captcha_nonce = nonce
        state.captcha_response = asyncio.get_running_loop().create_future()
        state.progress_label = "Esperando la solución del captcha…"
        try:
            descriptor = os.open(captcha_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as image:
                kwargs: dict[str, Any] = {
                    "chat_id": chat_id,
                    "photo": image,
                    "caption": "ARCA solicita un captcha. Respondé sólo con los caracteres de la imagen.",
                    "reply_markup": self._cancel_keyboard(state.nonce),
                }
                if thread_id is not None:
                    kwargs["message_thread_id"] = thread_id
                await adapter._bot.send_photo(**kwargs)
            # #177 (turno 1906): el ejecutor puede terminar mientras espera la respuesta (por ejemplo, su corte
            # por tiempo llega durante el ingreso a ARCA y entrega el Excel con lo ya leído). Se espera lo
            # primero que ocurra: la respuesta o el fin del proceso. Si el proceso terminó, el captcha queda sin
            # efecto y se sigue leyendo su salida; el resultado decide si hubo Excel o error.
            waiter = getattr(proc, "wait", None)
            exit_wait = asyncio.ensure_future(waiter()) if inspect.iscoroutinefunction(waiter) else None
            try:
                pending = {state.captcha_response} | ({exit_wait} if exit_wait is not None else set())
                done, _ = await asyncio.wait(pending, timeout=_CAPTCHA_TIMEOUT_SECONDS,
                                             return_when=asyncio.FIRST_COMPLETED)
            finally:
                if exit_wait is not None and not exit_wait.done():
                    exit_wait.cancel()
            if exit_wait is not None and exit_wait in done:
                state.stage = "running"
                state.progress_label = "La consulta terminó antes de que se respondiera el captcha; registrando el resultado…"
                await self._edit_progress(state, state.progress_label, keyboard=self._cancel_keyboard(state.nonce))
                return
            if state.captcha_response not in done:
                raise TimeoutError()
            solution = state.captcha_response.result()
            if state.cancelled or solution is None:
                raise RuntimeError("PORTAL_IVA_CANCELLED")
            answer = json.dumps({"nonce": nonce, "solution": solution}, separators=(",", ":")) + "\n"
            proc.stdin.write(answer.encode("utf-8"))
            await proc.stdin.drain()
            state.stage = "running"
            state.progress_label = "Ingresando a ARCA…"
            await self._edit_progress(state, state.progress_label, keyboard=self._cancel_keyboard(state.nonce))
        except TimeoutError as exc:
            raise RuntimeError("PORTAL_IVA_CAPTCHA_TIMEOUT") from exc
        finally:
            state.captcha_nonce = None
            state.captcha_response = None

    async def _communicate_with_progress(self, proc, state: FlowState, *, adapter=None,
                                         chat_id: Any = None, thread_id: Any = None,
                                         batch_event=None) -> tuple[bytes, bytes]:
        """Separate structured progress from the final JSON on either pipe.

        xvfb-run merges the wrapped command's stderr into stdout, so the
        executor's progress channel can arrive through either stream.
        """
        if not getattr(proc, "stdout", None) or not getattr(proc, "stderr", None):
            return await proc.communicate()

        async def consume(stream) -> bytes:
            captured = bytearray()
            pending = bytearray()
            discarding = False

            async def handle_line(line: bytes) -> None:
                captcha_marker = b"PORTAL_IVA_CAPTCHA:"
                if line.startswith(captcha_marker):
                    if adapter is None:
                        raise RuntimeError("PORTAL_IVA_CAPTCHA_CHANNEL_UNAVAILABLE")
                    await self._answer_captcha(
                        adapter, proc, state, chat_id, thread_id,
                        line[len(captcha_marker):].strip(),
                    )
                    return
                marker = b"PORTAL_IVA_PROGRESS:"
                if line.startswith(marker):
                    stage = line[len(marker):].decode("ascii", errors="ignore").strip()
                    text = self._progress_text(stage)
                    if text and not (batch_event is not None and any(state.batch_files.values())):
                        state.progress_label = text
                        await self._edit_progress(state, text, keyboard=self._cancel_keyboard(state.nonce))
                    return
                if batch_event is not None:
                    for prefix, kind in ((b"PORTAL_IVA_CASE_START:", "case_start"),
                                         (b"PORTAL_IVA_FILE:", "file")):
                        if line.startswith(prefix):
                            if len(line) <= 65536:
                                try:
                                    payload = json.loads(line[len(prefix):])
                                except (UnicodeDecodeError, json.JSONDecodeError):
                                    return
                                if isinstance(payload, dict):
                                    await batch_event(kind, payload)
                            return
                    if line.startswith((b"PORTAL_IVA_GROUP:", b"PORTAL_IVA_CASE:")):
                        return
                if len(captured) + len(line) <= _PIPE_CAPTURE_LIMIT:
                    captured.extend(line)

            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    if pending and not discarding:
                        await handle_line(bytes(pending))
                    return bytes(captured)
                offset = 0
                while offset < len(chunk):
                    end = chunk.find(b"\n", offset)
                    if discarding:
                        if end < 0:
                            break
                        discarding = False
                        offset = end + 1
                        continue
                    if end < 0:
                        pending.extend(chunk[offset:])
                        if len(pending) > _PIPE_CAPTURE_LIMIT:
                            pending.clear()
                            discarding = True
                        break
                    pending.extend(chunk[offset:end + 1])
                    if len(pending) <= _PIPE_CAPTURE_LIMIT:
                        await handle_line(bytes(pending))
                    pending.clear()
                    offset = end + 1

        stdout_task = asyncio.create_task(consume(proc.stdout))
        stderr_task = asyncio.create_task(consume(proc.stderr))
        wait_task = asyncio.create_task(proc.wait())
        try:
            stdout, stderr, _ = await asyncio.gather(stdout_task, stderr_task, wait_task)
            return stdout, stderr
        except BaseException:
            if getattr(proc, "returncode", None) is None:
                await self._terminate_process(proc)
            for task in (stdout_task, stderr_task, wait_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stdout_task, stderr_task, wait_task, return_exceptions=True)
            raise

    def _saved(self, path: Any, ruta: Any, sha256: Any = None) -> Path:
        """Archivo guardado por ContaBot en Documentos (Ágora #115), verificado."""
        try:
            return archivo_guardado(path, self.clients_root, ruta, sha256)
        except ValueError as exc:
            code = "PORTAL_IVA_DELIVERY_HASH_INVALID" if str(exc) == "documento_hash_invalido" \
                else "PORTAL_IVA_DELIVERY_PATH_INVALID"
            raise RuntimeError(code) from exc

    def _deliverables(self, slug: str, cuit: str, period: str, result: dict[str, Any],
                      operation: str = 'descargar-presentados') -> list[tuple[Path, int, str]]:
        """CSV oficiales: tres fuentes presentadas o dos del flujo de generación.

        La ruta la decide el módulo de documentos: se usan ``entregable_path`` y
        ``entregable_ruta_clientes``; nunca se reconstruye la carpeta.
        """
        if not slug or not cuit or not period:
            raise RuntimeError("PORTAL_IVA_STATE_INVALID")
        files = result.get("archivos")
        if not isinstance(files, list):
            raise RuntimeError("PORTAL_IVA_OUTPUT_INCOMPLETE")
        output: list[tuple[Path, int, str]] = []
        if operation == 'generar' and len(files) == 1 and isinstance(files[0], dict) and files[0].get('libro') == 'respaldo':
            # #192 (22/11/2026): los libros de Preparar son archivos de trabajo del Borrador IVA e IIBB,
            # conservados en un único ZIP de respaldo. Se registran en el historial, no se entregan.
            item = files[0]
            name = str(item.get('respaldo_name', ''))
            if not name or Path(name).name != name or Path(name).suffix.lower() != '.zip':
                raise RuntimeError('PORTAL_IVA_DELIVERY_PATH_INVALID')
            path = self._saved(item.get('respaldo_path'), item.get('respaldo_ruta_clientes'), item.get('respaldo_sha256'))
            filas = item.get('filas') if isinstance(item.get('filas'), dict) else {}
            return [(path, int(filas.get('ventas') or 0), 'ventas'), (path, int(filas.get('compras') or 0), 'compras')]
        expected = set(_LIBROS if operation == 'descargar-presentados' else ('ventas', 'compras'))
        if (operation == 'descargar-presentados' and result.get('importaciones_bienes_estado') == 'sin_solapa'
                and result.get('importaciones_ausencia_verificada') is True):
            expected = {'ventas', 'compras'}
        for item in files:
            if not isinstance(item, dict) or str(item.get("libro", "")) not in expected:
                raise RuntimeError("PORTAL_IVA_OUTPUT_INCOMPLETE")
            if item.get('libro') == 'importaciones_bienes' and item.get('estado') not in {'valida_sin_filas', 'valida_con_filas'}:
                raise RuntimeError('PORTAL_IVA_OUTPUT_INCOMPLETE')
            name = str(item.get("entregable_name", ""))
            if not name or Path(name).name != name or Path(name).suffix.lower() != ".csv":
                raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
            path = self._saved(item.get("entregable_path"), item.get("entregable_ruta_clientes"),
                               item.get("entregable_sha256"))
            if path.name != name:
                raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
            output.append((path, int(item.get("filas", 0) or 0), str(item["libro"])))
        if {label for _, _, label in output} != expected or len(output) != len(expected):
            raise RuntimeError("PORTAL_IVA_OUTPUT_INCOMPLETE")
        return sorted(output, key=lambda item: _LIBROS.index(item[2]))

    def _f2083_deliverable(self, record: Any) -> tuple[Path, int, str] | None:
        """F.2083 guardado (registro con estado, ruta, ruta_clientes, sha256), si existe."""
        if not isinstance(record, dict) or record.get("estado") != "disponible":
            return None
        path = self._saved(record.get("ruta"), record.get("ruta_clientes"), record.get("sha256"))
        if path.suffix.lower() != ".pdf":
            raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
        return path, 0, "F.2083"

    def _saved_before_failure(self, result: dict[str, Any] | None) -> list[str]:
        """Nombres de lo que quedó guardado en Documentos antes de un fallo."""
        names: list[str] = []
        for item in (result or {}).get("archivos_guardados") or []:
            if not isinstance(item, dict):
                continue
            for prefix in ("entregable", "zip"):
                try:
                    path = archivo_guardado(item.get(f"{prefix}_path"), self.clients_root,
                                            item.get(f"{prefix}_ruta_clientes"))
                except ValueError:
                    continue
                names.append(path.name)
        return names

    @staticmethod
    def _stage_delivery_files(deliverables: list[tuple[Path, int, str]]) -> tuple[Path, list[tuple[Path, int, str]]]:
        """Copy validated files through no-follow descriptors before Telegram opens them."""
        staging = Path(tempfile.mkdtemp(prefix="portal-iva-telegram-"))
        os.chmod(staging, 0o700)
        copied: list[tuple[Path, int, str]] = []
        try:
            for source, rows, label in deliverables:
                directory_fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    file_fd = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
                finally:
                    os.close(directory_fd)
                try:
                    if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                        raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
                    destination = staging / source.name
                    with os.fdopen(file_fd, "rb") as src, destination.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                    destination.chmod(0o600)
                    copied.append((destination, rows, label))
                except Exception:
                    try:
                        os.close(file_fd)
                    except OSError:
                        pass
                    raise
            return staging, copied
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    @staticmethod
    def _safe_error_code(exc: Exception) -> str:
        code = str(exc)
        if re.fullmatch(r"PORTAL_IVA_[A-Z0-9_]+", code):
            return code
        return type(exc).__name__

    @staticmethod
    def _completion_message(deliverables: list[tuple[Path, int, str]]) -> str:
        lines = ["Portal IVA completado."]
        for _, rows, label in deliverables:
            title = _LIBRO_UI.get(label, label)
            if label == "F.2083":
                lines.append("F.2083: archivo enviado.")
            elif label == 'importaciones_bienes':
                lines.append(f'{title}: {rows} despachos; archivo enviado.' if rows
                             else f'{title}: sin despachos para el período; archivo enviado.')
            elif rows == 0:
                lines.append(f"{title}: sin comprobantes para el período.")
            elif rows == 1:
                lines.append(f"{title}: 1 comprobante; archivo enviado.")
            else:
                lines.append(f"{title}: {rows} comprobantes; archivo enviado.")
        return "\n".join(lines)

    @staticmethod
    def _error_message(result: dict[str, Any] | None, fallback: str, operation: str) -> str:
        cuota = mensaje_si_cuota(result)
        if cuota:
            # Sin espacio en Documentos: el mensaje de ContaBot, tal cual (Ágora #115).
            return cuota
        prefix = "Generar CSV de período nuevo" if operation == "generar" else "Descargar CSV presentados"
        reason = str((result or {}).get("motivo", ""))
        if reason.startswith(('DATOS_INICIALES_FICHA_INCOMPLETA','DATOS_INICIALES_CONFIGURACION_')):
            return f'{prefix}: la preparación se detuvo. Completá o revisá Ficha › Impuestos › IVA; los cambios ya realizados, si los hubo, constan en la corrida.'
        if reason=='DATOS_INICIALES_BORRADOR_DIFIERE_FICHA':
            return f'{prefix}: los Datos Iniciales del borrador no coinciden con la ficha. No se modificó el borrador; revisá Ficha › Impuestos › IVA y ARCA.'
        if reason.startswith(('IMPORTACIONES_BIENES_', 'COMPRAS_IMPO_BIENES_', 'TOTAL_FILAS_NO_COINCIDE_IMPORTACIONES_BIENES')):
            return f'{prefix}: no se pudieron obtener las Importaciones de bienes. Los archivos ya obtenidos quedaron guardados. Reintentá este período.'
        if reason.startswith("CREDENCIAL_") or "CREDENTIAL" in reason:
            return f"{prefix}: ARCA rechazó la credencial."
        if reason == "CAPTCHA_REINTENTOS_AGOTADOS":
            return f"{prefix}: ARCA rechazó tres respuestas de captcha."
        if reason in {"PORTAL_IVA_CAPTCHA_TIMEOUT", "CAPTCHA_RESPUESTA_AUSENTE"}:
            return f"{prefix}: venció el tiempo para responder el captcha."
        missing_presented = re.fullmatch(r"PERIODO_NO_PRESENTADO_(\d{4})-(0[1-9]|1[0-2])", reason)
        if missing_presented and operation == "descargar-presentados":
            year, month = missing_presented.groups()
            return (
                f"{prefix}: el período {month}/{year} no figura como presentado en ARCA. "
                "Si todavía no fue presentado, usá “Generar CSV de período nuevo”."
            )
        own_relation = re.fullmatch(r"TITULAR_ES_EL_REPRESENTADO_(\d{11})", reason)
        if own_relation:
            return (
                f"{prefix}: el contribuyente elegido es el titular de la clave de ARCA, "
                "así que no hay representación que usar. Portal IVA no deja representarse "
                "a uno mismo, y la portada avisa que ese CUIT no tiene activa la "
                "caracterización de IVA. Elegí un contribuyente representado por ese titular."
            )
        not_listed = re.fullmatch(r"REPRESENTADO_NO_LISTADO_(\d{11})", reason)
        if not_listed:
            return (
                f"{prefix}: ARCA no lista a ese contribuyente entre los representados "
                "por el titular de la clave. Revisá la representación en ARCA."
            )
        unavailable = re.fullmatch(
            r"PERIODO_NO_DISPONIBLE_(\d{4})-(0[1-9]|1[0-2])_OFRECE_((?:\d{6})(?:_\d{6})*)", reason)
        if unavailable:
            year, month, offered = unavailable.groups()
            periods = ", ".join(
                f"{value[4:]}/{value[:4]}" for value in offered.split("_"))
            return (
                f"{prefix}: el período {month}/{year} no está disponible. "
                f"ARCA ofrece {periods} para declaración nueva."
            )
        if reason.startswith(("PERIODO_NO_DISPONIBLE", "PERIODO_NO_PRESENTADO")):
            return f"{prefix}: el período no está disponible para esta operación."
        if reason:
            return f"{prefix} no se completó. La evidencia quedó preservada para revisión."
        return fallback

    @staticmethod
    def _period_range(start: str, end: str) -> list[str]:
        year, month = map(int, start.split("-")); stop = tuple(map(int, end.split("-")))
        result = []
        while (year, month) <= stop:
            result.append(f"{year:04d}-{month:02d}")
            month += 1
            if month == 13: year, month = year + 1, 1
        return result

    def _batch_deliverables(self, result: dict[str, Any]) -> list[tuple[Path, int, str]]:
        """Todo lo que el lote guardó en Documentos, también de casos fallidos (Ágora #115)."""
        output: list[tuple[Path, int, str]] = []
        for case in result.get("casos", []):
            if not isinstance(case, dict):
                continue
            # Un caso fallido conserva en ``archivos``/``f2083`` lo que ya quedó guardado.
            for record in case.get("archivos") or []:
                if not isinstance(record, dict):
                    continue
                path = self._saved(record.get("entregable_path"), record.get("entregable_ruta_clientes"),
                                   record.get("entregable_sha256"))
                output.append((path, int(record.get("filas", 0) or 0),
                               f"{case['cliente']} · {case['periodo']} · {record['libro']}"))
            f2083 = self._f2083_deliverable(case.get("f2083"))
            if f2083 is not None:
                output.append((f2083[0], 0, f"{case['cliente']} · {case['periodo']} · F.2083"))
        for workbook in result.get("xlsx", []):
            path = self._saved(workbook.get("ruta"), workbook.get("ruta_clientes"), workbook.get("sha256"))
            if path.suffix.lower() != ".xlsx":
                raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
            output.append((path, 0, f"{workbook['cliente']} · consolidado"))
        return output

    @staticmethod
    def _importaciones_summary(result: dict[str, Any]) -> list[str]:
        lines = []
        absent_lines = []
        for case in result.get('casos', []):
            if (case.get('importaciones_bienes_estado') == 'sin_solapa'
                    and case.get('importaciones_ausencia_verificada') is True and case.get('ok', True)):
                period = str(case.get('periodo', ''))
                if re.fullmatch(r'\d{4}-\d{2}', period):
                    period = f'{period[5:]}/{period[:4]}'
                absent_lines.append(f"• {case.get('cliente')} · {period} · ARCA no ofrece la solapa Impor. de Bienes para esta presentación: no hay importaciones que bajar.")
                continue
            if case.get('importaciones_bienes_estado') not in {'valida_sin_filas', 'valida_con_filas'}:
                continue
            record = next((r for r in case.get('archivos', []) if r.get('libro') == 'importaciones_bienes'), None)
            if record is None or not isinstance(record.get('filas'), int):
                continue
            count = record['filas']
            text = f'{count} despachos' if count else 'sin despachos para el período'
            period = str(case.get('periodo', ''))
            if re.fullmatch(r'\d{4}-\d{2}', period):
                period = f'{period[5:]}/{period[:4]}'
            lines.append(f"• {case.get('cliente')} · {period} · Importaciones de bienes: {text}.")
        lines = absent_lines + lines
        return lines[:8] + ([f'Los otros {len(lines) - 8} períodos están detallados en el consolidado.'] if len(lines) > 8 else [])

    @staticmethod
    def _batch_xlsx_errors(result: dict[str, Any]) -> list[str]:
        """Consolidados que no se pudieron guardar: se informan, nunca se descartan."""
        lines = []
        for error in result.get("xlsx_errores") or []:
            if not isinstance(error, dict):
                continue
            text = mensaje_si_cuota(error) or str(error.get("motivo_texto") or "no se pudo guardar")
            action = f" {error['accion_sugerida']}" if error.get("accion_sugerida") else ""
            lines.append(f"• {error.get('cliente', 'contribuyente')} · consolidado: {text}{action}")
        return lines

    def _archive_member(self, source: Path, label: str) -> tuple[str, str, str]:
        """(cliente, AAAA/MM, nombre dentro del ZIP) de un documento guardado.

        Estructura nueva: estudios/<e>/<cuit>/<AAAA>/<MM|anual>/<sección>/<archivo>;
        el cliente sale del rótulo («<slug> · …»), validado como slug.
        """
        relative = source.relative_to(self.clients_root)
        client = label.split(" · ", 1)[0]
        if (len(relative.parts) < 7 or relative.parts[0] != "estudios"
                or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", client)):
            raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
        return client, "/".join(relative.parts[3:5]), "/".join((client, *relative.parts[3:]))

    def _stage_batch_archive(self, deliverables: list[tuple[Path, int, str]],
                             name: str = "libros-iva-lote.zip",
                             evidence: list[tuple[Path, str]] | None = None) -> tuple[Path, Path]:
        """Send one ZIP while leaving each validated original in Documentos."""
        if Path(name).name != name or not name.endswith(".zip"):
            raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
        staging = Path(tempfile.mkdtemp(prefix="portal-iva-telegram-"))
        archive = staging / name
        seen: set[str] = set()
        try:
            descriptor = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "wb") as target, zipfile.ZipFile(
                target, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
            ) as package:
                def add_file(source: Path, archive_name: str) -> None:
                    if archive_name in seen:
                        raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
                    seen.add(archive_name)
                    source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(source_fd, "rb") as original:
                        if not stat.S_ISREG(os.fstat(original.fileno()).st_mode):
                            raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
                        with package.open(archive_name, "w") as member:
                            shutil.copyfileobj(original, member)

                for source, _, label in deliverables:
                    # Se revalida al empaquetar: dentro de estudios/, regular y sin enlaces.
                    source = self._saved(None, source.relative_to(self.clients_root).as_posix())
                    _, _, archive_name = self._archive_member(source, label)
                    add_file(source, archive_name)
                evidence_root = self.captcha_root.resolve(strict=True) if evidence else None
                for source, evidence_name in evidence or []:
                    if Path(evidence_name).name != evidence_name or not re.fullmatch(
                        r"captura-arca-[a-z0-9-]+-\d{4}-(0[1-9]|1[0-2])\.png", evidence_name
                    ) or source.is_symlink() or not source.resolve(strict=True).is_relative_to(evidence_root):
                        raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
                    add_file(source, f"evidencia/{evidence_name}")
            return staging, archive
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def _stage_batch_archives(self, deliverables: list[tuple[Path, int, str]],
                              name: str, evidence: list[tuple[Path, str]]) -> tuple[list[tuple[Path, Path]], list[str]]:
        """Pack by client, then period; never hand Telegram a ZIP over 45 MB."""
        if Path(name).name != name or not name.endswith(".zip"):
            raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
        groups: dict[tuple[str, str], list[tuple[str, Any]]] = {}
        skipped: list[str] = []
        for record in deliverables:
            source = record[0]
            client, period, _ = self._archive_member(source, record[2])
            if source.stat().st_size > _TELEGRAM_FILE_LIMIT:
                skipped.append(f"{client}: {source.name}")
                continue
            groups.setdefault((client, period), []).append(("file", record))
        for record in evidence:
            source, evidence_name = record
            match = re.fullmatch(r"captura-arca-([a-z0-9-]+)-(\d{4})-(\d{2})\.png", evidence_name)
            if not match:
                raise RuntimeError("PORTAL_IVA_DELIVERY_PATH_INVALID")
            if source.stat().st_size > _TELEGRAM_FILE_LIMIT:
                skipped.append(f"{match.group(1)}: {evidence_name}")
                continue
            groups.setdefault((match.group(1), f"{match.group(2)}/{match.group(3)}"), []).append(("evidence", record))

        batches: list[list[tuple[str, Any]]] = []
        current: list[tuple[str, Any]] = []
        current_size = 0
        current_client = None
        for (client, _period), records in sorted(groups.items()):
            group_size = sum(item[0].stat().st_size for _, item in records)
            if current and (client != current_client or current_size + group_size > _ZIP_PACK_BUDGET):
                batches.append(current)
                current, current_size = [], 0
            for record in records:
                size = record[1][0].stat().st_size
                if current and current_size + size > _ZIP_PACK_BUDGET:
                    batches.append(current)
                    current, current_size = [], 0
                current.append(record)
                current_size += size
                current_client = client
        if current:
            batches.append(current)

        archives: list[tuple[Path, Path]] = []
        def stage(records: list[tuple[str, Any]]) -> None:
            files = [item for kind, item in records if kind == "file"]
            captures = [item for kind, item in records if kind == "evidence"]
            staging, archive = self._stage_batch_archive(files, name, captures)
            if archive.stat().st_size <= _TELEGRAM_ZIP_LIMIT:
                archives.append((staging, archive))
                return
            shutil.rmtree(staging)
            if len(records) == 1:
                skipped.append(f"{records[0][1][0].name}")
                return
            midpoint = len(records) // 2
            stage(records[:midpoint])
            stage(records[midpoint:])
        try:
            for batch in batches:
                stage(batch)
            if len(archives) > 1:
                count = len(archives)
                renamed = []
                for number, (staging, archive) in enumerate(archives, 1):
                    target = staging / f"{name[:-4]}-parte-{number}-de-{count}.zip"
                    archive.rename(target)
                    renamed.append((staging, target))
                archives = renamed
            return archives, skipped
        except Exception:
            for staging, _ in archives:
                shutil.rmtree(staging, ignore_errors=True)
            raise

    def _batch_evidence(self, result: dict[str, Any]) -> list[tuple[Path, str]]:
        root = self.captcha_root.resolve(strict=True)
        output: list[tuple[Path, str]] = []
        for case in result.get("casos", []):
            if case.get("motivo_codigo") != "respuesta_arca_inesperada":
                continue
            path = Path(str(case.get("evidencia_captura", "")))
            try:
                resolved = path.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if path.is_symlink() or not resolved.is_relative_to(root) or resolved.suffix.lower() != ".png":
                continue
            if not resolved.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
                continue
            output.append((resolved, f"captura-arca-{case.get('cliente')}-{case.get('periodo')}.png"))
        return output

    async def _run_batch(self, adapter, chat_id: Any, thread_id: Any, key: str, state: FlowState) -> None:
        proc = None; staging = None; history_run = None; result_dir = None
        archive_staging: list[Path] = []
        skipped_delivery: list[str] = []
        result: dict[str, Any] | None = None
        database_authoritative = False
        history_items: dict[tuple[int, str], int] = {}
        history_finished: set[int] = set()
        verified_clients: list[dict[str, Any]] = []
        periods: list[str] = []

        async def finish_remaining(item_state: str, code: str, text: str) -> None:
            if self.history is None or history_run is None:
                return
            for item in history_items.values():
                if item in history_finished:
                    continue
                await self.history.finish_item(
                    history_run, item, state=item_state, reason_code=code,
                    reason_text=text, effects=[], delivered_count=0,
                )
                history_finished.add(item)
            await self.history.close(history_run)
        try:
            # El permiso se vuelve a comprobar justo antes de ejecutar: entre
            # la apertura del flujo y la confirmación del rango pudo retirarse.
            await asyncio.to_thread(
                self._scope().require_permission,
                state.user_id,
                "operaciones.ejecutar",
            )
            if not state.selected_clients or not state.period_from or not state.period_to:
                raise RuntimeError("PORTAL_IVA_STATE_INVALID")
            for selected in state.selected_clients:
                rows = await asyncio.to_thread(self._by_id, int(selected["id"]), state.user_id)
                if (len(rows) != 1 or not rows[0].get("access_id")
                        or rows[0].get("relation_revision") != selected.get("relation_revision")):
                    raise RuntimeError("PORTAL_IVA_SELECTION_STALE")
                verified_clients.append(rows[0])
            if len({int(client["study_id"]) for client in verified_clients}) != 1:
                raise RuntimeError("PORTAL_IVA_SELECTION_STALE")
            # El comando usa exclusivamente el binding revalidado en este instante,
            # no la selección conservada desde mensajes anteriores.
            state.selected_clients = verified_clients
            periods = self._period_range(state.period_from, state.period_to)
            state.batch_months = len(periods)
            state.progress_label = "Conectando con ARCA para consultar los Libros IVA…"
            await self._edit_progress(state, state.progress_label, keyboard=self._cancel_keyboard(state.nonce))
            if self.history is not None:
                history_run = await self.history.start(
                    telegram_id=int(state.user_id), operation="portal_iva_lote_presentados",
                    key_material=f"portal-iva-lote:{chat_id}:{thread_id or ''}:{state.nonce}",
                    reference=f"{len(verified_clients)} contribuyentes · {state.period_from} a {state.period_to}",
                    lease_seconds=_RUN_TIMEOUT_SECONDS + 120,
                )
                refs = [f"{client['slug']} · {period}" for client in verified_clients for period in periods]
                items = await self.history.prepare_items(history_run, refs)
                pairs = [(client, period) for client in verified_clients for period in periods]
                history_items = {(int(client["id"]), period): int(item["id_item"])
                                 for (client, period), item in zip(pairs, items, strict=True)}
            result_dir, result_file = self._new_batch_result_target()
            proc = await asyncio.create_subprocess_exec(*self._batch_command(
                state, history_run.run_id if history_run else None, result_file), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True, limit=_PIPE_STREAM_LIMIT)
            self.processes[key] = proc
            async def on_batch_event(kind, payload):
                await self._batch_progress_event(state, kind, payload)
            await asyncio.wait_for(self._communicate_with_progress(
                proc, state, adapter=adapter, chat_id=chat_id, thread_id=thread_id,
                batch_event=on_batch_event), timeout=_RUN_TIMEOUT_SECONDS)
            result = self._read_batch_result(result_file)
            database_authoritative = (
                type(result.get("id_lote")) is int and result["id_lote"] > 0
            )
            # #144: un lote con todos los casos fallidos vuelve con ok=False y
            # etapa='fallido' pero con el motivo de cada caso: se informa como
            # fallido, sin archivos. Sólo un ejecutor que no terminó es un error.
            batch_failed = (result.get("etapa") == "fallido"
                            and isinstance(result.get("casos"), list) and bool(result["casos"]))
            if proc.returncode or not (result.get("ok") or batch_failed):
                raise RuntimeError("PORTAL_IVA_BATCH_QUOTA" if mensaje_si_cuota(result) else "PORTAL_IVA_BATCH_FAILED")
            source = [] if batch_failed else self._batch_deliverables(result)
            evidence = [] if batch_failed else self._batch_evidence(result)
            if source or evidence:
                state.stage = "delivering"
                if len(source) + len(evidence) > 2:
                    archive_name = f"libros-iva-{state.period_from.replace('-', '')}-a-{state.period_to.replace('-', '')}.zip"
                    archives, skipped_delivery = self._stage_batch_archives(source, archive_name, evidence)
                    archive_staging.extend(folder for folder, _ in archives)
                    await self._edit_progress(state, f"Lote completado. Enviando {len(archives)} ZIP(s)…")
                    for part_number, (_, archive) in enumerate(archives, 1):
                        caption = (f"{len(source) + len(evidence) - len(skipped_delivery)} archivos del lote en un ZIP. "
                                   if len(archives) == 1 else
                                   f"Resultados del lote, parte {part_number} de {len(archives)}. ")
                        delivery = await adapter.send_document(
                            chat_id=str(chat_id), file_path=str(archive), file_name=archive.name,
                            caption=caption + "Los archivos también quedaron sueltos en Documentos.",
                            metadata={"thread_id": thread_id} if thread_id is not None else None)
                        if not delivery.success:
                            raise RuntimeError("PORTAL_IVA_DELIVERY_FAILED")
                else:
                    if source:
                        sendable = []
                        for record in source:
                            if record[0].stat().st_size > _TELEGRAM_FILE_LIMIT:
                                skipped_delivery.append(f"{record[2]}: {record[0].name}")
                            else:
                                sendable.append(record)
                        if sendable:
                            staging, deliverables = self._stage_delivery_files(sendable)
                        else:
                            deliverables = []
                        await self._edit_progress(state, "Lote completado. Entregando resultados…")
                        for path, rows, label in deliverables:
                            delivery = await adapter.send_document(chat_id=str(chat_id), file_path=str(path), file_name=path.name,
                                caption=label + (f" · {rows} fila(s)" if rows else ""),
                                metadata={"thread_id": thread_id} if thread_id is not None else None)
                            if not delivery.success:
                                raise RuntimeError("PORTAL_IVA_DELIVERY_FAILED")
                    for path, name in evidence:
                        if path.stat().st_size > _TELEGRAM_FILE_LIMIT:
                            skipped_delivery.append(name)
                            continue
                        delivery = await adapter.send_document(
                            chat_id=str(chat_id), file_path=str(path), file_name=name,
                            caption="ARCA respondió algo que no esperábamos. Captura para revisión.",
                            metadata={"thread_id": thread_id} if thread_id is not None else None)
                        if not delivery.success:
                            raise RuntimeError("PORTAL_IVA_EVIDENCE_DELIVERY_FAILED")
            if self.history is not None and history_run is not None and not database_authoritative:
                for case in result.get("casos", []):
                    item = history_items[(int(case["id_contribuyente"]), str(case["periodo"]))]
                    success = bool(case.get("ok"))
                    case_state = "completado" if success else ("rechazado" if case.get("estado") == "no_presentado" else "fallido")
                    await self.history.finish_item(history_run, item,
                        state=case_state, reason_code="ok" if success else (CODIGO_CUOTA if mensaje_si_cuota(case) else self._history_reason_code(case.get("motivo_codigo") or case.get("motivo"))),
                        reason_text="Libros IVA descargados." if success else str(case.get("motivo_texto") or _SIN_MOTIVO)[:500],
                        effects=[{"tipo": "consulta_read_only", "realizado": True}],
                        contributor_id=int(case["id_contribuyente"]), period=str(case["periodo"]),
                        delivered_count=sum(int(x.get("filas", 0)) for x in case.get("archivos", [])))
                    history_finished.add(item)
                await self.history.close(history_run)
            summary = result.get("resumen", {})
            pending = [case for case in result.get("casos", []) if not case.get("ok")]
            detail = "\n".join(
                f"• {case.get('cliente')} · {case.get('periodo')}: {mensaje_si_cuota(case) or case.get('motivo_texto') or _SIN_MOTIVO}"
                + (f" {case.get('accion_sugerida')}" if case.get("accion_sugerida") else "")
                for case in pending[:8]
            )
            xlsx_errors = self._batch_xlsx_errors(result)
            detail = '\n'.join(filter(None, (detail, *self._importaciones_summary(result))))
            if xlsx_errors:
                detail = "\n".join(filter(None, (detail, *xlsx_errors)))
            suffix = f"\n{detail}" if detail else ""
            delivered = sum(value == "descargado" for files in state.batch_files.values() for value in files.values())
            expected = (len(verified_clients) * len(periods) * len(_LIBROS)
                        - sum(value in {"sin_libro", "sin_solapa"} for files in state.batch_files.values()
                              for value in files.values()))
            errors = sum(value == "error" for files in state.batch_files.values()
                         for value in files.values())
            omitted = (f"\nNo se enviaron {len(skipped_delivery)} archivo(s) que exceden el límite de Telegram; "
                       "quedaron en Documentos y en el panel." if skipped_delivery else "")
            if not source and not evidence:
                delivery_text = "Sin archivos para enviar."
            elif len(skipped_delivery) == len(source) + len(evidence):
                delivery_text = "Sin archivos enviados por Telegram."
            else:
                delivery_text = "Resultados enviados."
            if batch_failed:
                # #144: ningún caso se completó: no hay Excel ni «completado».
                await self._edit_progress(state,
                    f"Lote fallido: ningún caso se completó ({summary.get('total', len(result['casos']))} casos). "
                    f"No se generaron archivos.{suffix}{self._excluded_summary(state)}")
            else:
                await self._edit_progress(state,
                    f"Lote completado: {summary.get('completados', 0)} de {summary.get('total', 0)} casos; "
                    f"{delivered}/{expected} archivos descargados, {errors} con error. "
                    f"{delivery_text}{omitted}{suffix}{self._excluded_summary(state)}")
        except asyncio.CancelledError:
            if proc and proc.returncode is None: await self._terminate_process(proc)
            if not database_authoritative and history_run is not None and verified_clients and periods:
                try:
                    await asyncio.to_thread(self._register_terminal_batch, history_run.run_id, verified_clients,
                                            periods, "cancelado", "cancelado_por_usuario")
                    database_authoritative = True
                except Exception:
                    logger.exception("[PORTAL-IVA] lote cancelado no pudo registrarse para aviso")
            if not database_authoritative:
                try:
                    await finish_remaining("cancelado", "cancelado_por_usuario", "El usuario canceló el lote.")
                except Exception:
                    logger.exception("[PORTAL-IVA] lote cancelado no pudo cerrar historial")
            raise
        except Exception as exc:
            logger.exception("[PORTAL-IVA] lote no completado")
            # Sin espacio en Documentos: falla con el mensaje de ContaBot (Ágora #115).
            quota = mensaje_si_cuota(result) if result is not None else None
            code = CODIGO_CUOTA if quota else "lote_no_completado"
            texto = quota or "No pude completar el lote. El avance y la evidencia quedaron preservados."
            # #144: un ejecutor que no terminó, un resultado ilegible o una
            # excepción no prevista del flujo es un error interno de ContaBot:
            # se avisa al equipo técnico en el momento y no se presenta como ARCA.
            if not quota and not isinstance(exc, PermissionError) and str(exc) not in _FALLOS_NO_INTERNOS:
                code = "error_interno_contabot"
                if result is not None and result.get("motivo_codigo") == "error_interno_contabot":
                    # El ejecutor ya avisó (o ya dijo que no pudo).
                    texto = str(result.get("motivo_texto") or _ERROR_INTERNO_SIN_AVISO)
                else:
                    avisado = await self._avisar_error_interno(
                        adapter, exc, f"{len(verified_clients)} contribuyentes · {state.period_from} a {state.period_to}")
                    texto = _ERROR_INTERNO_AVISADO if avisado else _ERROR_INTERNO_SIN_AVISO
            if not database_authoritative and history_run is not None and verified_clients and periods:
                try:
                    await asyncio.to_thread(self._register_terminal_batch, history_run.run_id, verified_clients,
                                            periods, "fallido", code, texto)
                    database_authoritative = True
                except Exception:
                    logger.exception("[PORTAL-IVA] lote fallido no pudo registrarse para aviso")
            if not database_authoritative:
                try:
                    await finish_remaining("fallido", code, texto if code != "lote_no_completado" else "El lote no pudo completarse.")
                except Exception:
                    logger.exception("[PORTAL-IVA] lote fallido no pudo cerrar historial")
            await self._edit_progress(state, texto)
        finally:
            if staging: shutil.rmtree(staging, ignore_errors=True)
            for folder in archive_staging:
                shutil.rmtree(folder, ignore_errors=True)
            if result_dir: shutil.rmtree(result_dir, ignore_errors=True)
            self.processes.pop(key, None)

    async def _run(self, adapter, chat_id: Any, thread_id: Any, key: str, state: FlowState) -> None:
        ticker = None
        result: dict[str, Any] | None = None
        staging: Path | None = None
        proc: asyncio.subprocess.Process | None = None
        execution_key: str | None = None
        execution_lock_acquired = False
        history_run: RunHandle | None = None
        history_items: dict[str, int] = {}
        history_finished: set[int] = set()
        reported = False

        async def finish_remaining(item_state: str, code: str, text: str) -> None:
            if history_run is None or self.history is None:
                return
            effects = self._history_effects(state.operation, prepared=False)
            for item_id in history_items.values():
                if item_id not in history_finished:
                    await self.history.finish_item(
                        history_run, item_id, state=item_state, reason_code=code,
                        reason_text=text, effects=effects,
                        contributor_id=state.contributor_id, period=state.period,
                    )
                    history_finished.add(item_id)
            await self.history.close(history_run)
        try:
            if state.cancelled:
                return
            if state.contributor_id is None or not state.slug or not state.cuit or not state.period:
                raise RuntimeError("PORTAL_IVA_STATE_INVALID")
            contributor_id = state.contributor_id
            slug, cuit, period = state.slug, state.cuit, state.period
            operation_code = (
                "portal_iva_generar_csv"
                if state.operation == "generar"
                else "portal_iva_descargar_presentados"
            )
            if self.history is not None:
                history_run = await self.history.start(
                    telegram_id=int(state.user_id), operation=operation_code,
                    key_material=f"portal-iva:{chat_id}:{thread_id or ''}:{state.nonce}:{state.operation}",
                    reference=f"{slug}-{period}", lease_seconds=_RUN_TIMEOUT_SECONDS + 120,
                )
                prepared_items = await self.history.prepare_items(
                    history_run, ["Libro IVA Ventas", "Libro IVA Compras", *(["Importaciones de bienes"] if state.operation == "descargar-presentados" else [])],
                )
                history_items = {
                    label: int(item["id_item"])
                    for label, item in zip((_LIBROS if state.operation == "descargar-presentados" else ("ventas", "compras")), prepared_items, strict=True)
                }
            verified = await asyncio.to_thread(self._by_id, state.contributor_id, state.user_id)
            if state.cancelled:
                return
            if (len(verified) != 1 or not verified[0].get("access_id")
                    or verified[0].get("slug") != slug
                    or verified[0].get("cuit") != cuit
                    or state.scope_item is None
                    or verified[0].get("relation_id") != state.scope_item.get("relation_id")
                    or verified[0].get("relation_revision") != state.scope_item.get("relation_revision")):
                raise RuntimeError("PORTAL_IVA_SELECTION_STALE")
            execution_key = f"{contributor_id}:{period}"
            owner = self.execution_locks.get(execution_key)
            if owner is not None and owner != key:
                raise RuntimeError("PORTAL_IVA_EXECUTION_ALREADY_RUNNING")
            self._acquire_execution_lock(execution_key)
            execution_lock_acquired = True
            self.execution_locks[execution_key] = key
            command = self._command(slug, period, state.operation)
            if state.operation=='generar':command.extend(['--solicitante-telegram',str(int(state.user_id))])
            if state.operation=='generar' and state.configuracion_version is not None:
                command.extend(['--configuracion-version',str(state.configuracion_version)])
            started = time.monotonic()
            proc = await asyncio.create_subprocess_exec(
                *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True,
                limit=_PIPE_STREAM_LIMIT,
            )
            self.processes[key] = proc
            if state.cancelled:
                await self._terminate_process(proc)
                return
            ticker = asyncio.create_task(self._ticker(state, started))
            try:
                raw, _ = await asyncio.wait_for(
                    self._communicate_with_progress(
                        proc, state, adapter=adapter, chat_id=chat_id, thread_id=thread_id,
                    ),
                    timeout=_RUN_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                await self._terminate_process(proc)
                raise RuntimeError("PORTAL_IVA_TIMEOUT")
            if state.cancelled:
                return
            result = self._parse_result(raw)
            if proc.returncode != 0 or not result.get("ok"):
                failure_message = aviso_del_ejecutor(result, state.operation, verified[0]) or self._error_message(
                    result, f"{state.operation} no se completó.", state.operation,
                )
                saved_names = self._saved_before_failure(result)
                if saved_names:
                    # Lo ya guardado no se pierde ni se calla (Ágora #115).
                    failure_message += ("\nQuedaron guardados en Documentos: "
                                        + ", ".join(saved_names) + ".")
                # A terminal outcome must create a fresh, visible notification; the
                # progress message only points to it, so the text is not repeated (#192).
                await self._edit_progress(state, self._progress_closed(state.operation))
                await self._send(adapter, chat_id, failure_message, thread_id)
                reported = True
                try:
                    await finish_remaining(
                        "fallido",
                        CODIGO_CUOTA if mensaje_si_cuota(result) else self._history_reason_code(result.get("motivo")),
                        failure_message,
                    )
                except Exception:
                    logger.exception("[PORTAL-IVA] history failure close failed")
                return
            if result.get("etapa") != "completado":
                raise RuntimeError("PORTAL_IVA_OUTPUT_INCOMPLETE")
            await require_delivery_scope(
                state.user_id, verified[0], "ARCA",
                str(result.get("representado_verificado", "")),
            )
            state.progress_label = "Validando archivos…"
            await self._edit_progress(state, state.progress_label, keyboard=self._cancel_keyboard(state.nonce))
            source_deliverables = self._deliverables(slug, cuit, period, result, state.operation)
            f2083 = self._f2083_deliverable(result.get("f2083"))
            respaldo = state.operation == 'generar' and any(
                isinstance(i, dict) and i.get('libro') == 'respaldo' for i in result.get('archivos') or [])
            deliverables = ([] if respaldo else source_deliverables) + ([f2083] if f2083 else [])
            if state.cancelled:
                return
            staging, deliverables = self._stage_delivery_files(deliverables)
            if state.cancelled:
                return
            state.stage = "delivering"
            has_imports = any(label == 'importaciones_bienes' for _, _, label in source_deliverables)
            await self._edit_progress(state, ("Portal IVA completado. El Borrador IVA e IIBB se arma con los libros y te llega por acá." if respaldo else
                                              "Portal IVA completado. Entregando Ventas, Compras e Importaciones de bienes…" if has_imports else "Portal IVA completado. Entregando Ventas y Compras…"))
            for path, rows, label in deliverables:
                delivery = await adapter.send_document(
                    chat_id=str(chat_id), file_path=str(path), file_name=path.name,
                    caption=("Portal IVA F.2083." if label == "F.2083" else f"Portal IVA {_LIBRO_UI.get(label, label)}: {rows} fila(s)."),
                    metadata={"thread_id": thread_id} if thread_id is not None else None,
                )
                if not delivery.success:
                    raise RuntimeError("PORTAL_IVA_DELIVERY_FAILED")
                delivered_filename = getattr(delivery, "delivered_filename", None)
                if delivered_filename != path.name:
                    logger.error(
                        "[PORTAL-IVA] stage=delivery status=DELIVERY_FILENAME_MISMATCH "
                        "expected=%r delivered=%r",
                        path.name,
                        delivered_filename,
                    )
            warnings = result.get("advertencias") if isinstance(result.get("advertencias"), list) else []
            safe_warnings = [
                str(code) for code in warnings
                if re.fullmatch(r"[A-Z][A-Za-z0-9_]{0,127}", str(code))
            ]
            if safe_warnings:
                logger.warning(
                    "[PORTAL-IVA] completed_with_warnings codes=%s",
                    ",".join(safe_warnings),
                )
            if self.history is not None and history_run is not None:
                source_by_label = {label: (path, rows) for path, rows, label in source_deliverables}
                for label in (_LIBROS if state.operation == "descargar-presentados" else ("ventas", "compras")):
                    if label == 'importaciones_bienes' and result.get('importaciones_bienes_estado') == 'sin_solapa':
                        await self.history.finish_item(
                            history_run, history_items[label], state='completado', reason_code='sin_solapa',
                            reason_text='ARCA no ofrece la solapa Impor. de Bienes para esta presentación: no hay importaciones que bajar.',
                            effects=self._history_effects(state.operation, prepared=False),
                            contributor_id=contributor_id, period=period)
                        history_finished.add(history_items[label])
                        continue
                    path, rows = source_by_label[label]
                    item_state, reason_code, reason_text = self._history_outcome(label, safe_warnings)
                    await self.history.finish_item(
                        history_run, history_items[label],
                        state=item_state, reason_code=reason_code, reason_text=reason_text,
                        effects=self._history_effects(state.operation, prepared=True),
                        contributor_id=contributor_id, period=period, delivered_count=rows,
                        output=path, output_relative=str(path.relative_to(self.clients_root)),
                    )
                    history_finished.add(history_items[label])
                await self.history.close(history_run)
            completion = self._completion_message(deliverables)
            if respaldo:
                completion += '\nLos libros quedaron como respaldo. El Borrador IVA e IIBB se arma con ellos y te llega por acá.'
            if state.operation=='generar' and isinstance(result.get('clasificacion_compras'),dict):
                apertura = result.get('apertura_iva') if isinstance(result.get('apertura_iva'), dict) else {}
                if apertura.get('estado') == 'verificada':
                    completion += '\nApertura de compras verificada en el borrador; sin presentar.'
                    aviso = (apertura.get('computable') or {}).get('advertencia') if isinstance(apertura.get('computable'), dict) else None
                    if aviso:
                        completion += '\n' + str(aviso)
                elif apertura.get('estado') == 'no_verificada':
                    completion += '\nLibros obtenidos. ' + str(apertura.get('motivo') or 'Revisá la apertura en el borrador de ARCA antes de presentar.')
                else:
                    # Criterios del 21/11/2026: el motivo concreto (excepciones, ajuste o control) lo da el ejecutor.
                    completion += '\nLibros obtenidos. Apertura de IVA pendiente: ' + str(apertura.get('motivo') or 'revisá la clasificación en ARCA › Preparar › Borrador IVA e IIBB.')
            if result.get('importaciones_bienes_estado') == 'sin_solapa':
                completion += '\nARCA no ofrece la solapa Impor. de Bienes para esta presentación: no hay importaciones que bajar.'
            await self._edit_progress(state, completion)
        except asyncio.CancelledError:
            state.cancelled = True
            if proc is not None and proc.returncode is None:
                await self._terminate_process(proc)
            try:
                await asyncio.shield(finish_remaining(
                    "cancelado", "cancelado_por_usuario", "La operación fue cancelada por el usuario.",
                ))
            except Exception:
                logger.exception("[PORTAL-IVA] history cancellation failed")
            raise
        except Exception as exc:
            logger.error(
                "[PORTAL-IVA] run failed error_type=%s error_code=%s",
                type(exc).__name__,
                self._safe_error_code(exc),
            )
            if not state.cancelled and not reported:
                error_result = result if result is not None else {"motivo": str(exc)}
                await self._edit_progress(
                    state,
                    self._error_message(
                        error_result, f"{state.operation} no se completó.", state.operation,
                    ),
                )
                try:
                    await finish_remaining(
                        "fallido", self._history_reason_code(str(exc)),
                        self._error_message(error_result, f"{state.operation} no se completó.", state.operation),
                    )
                except Exception:
                    logger.exception("[PORTAL-IVA] history failure close failed")
        finally:
            if ticker is not None:
                ticker.cancel()
            self.processes.pop(key, None)
            if execution_key and self.execution_locks.get(execution_key) == key:
                self.execution_locks.pop(execution_key, None)
            if execution_lock_acquired and execution_key:
                self._release_execution_lock(execution_key)
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _progress_closed(operation: str) -> str:
        prefix = "Generar CSV de período nuevo" if operation == "generar" else "Descargar CSV presentados"
        return f"{prefix}: terminó. El resultado está en el mensaje siguiente."

    @staticmethod
    def _history_reason_code(reason: object) -> str:
        normalized = re.sub(r"[^a-z0-9]+", "_", str(reason).lower()).strip("_")
        return normalized[:80] if len(normalized) >= 3 else "error_portal_iva"

    @staticmethod
    def _history_effects(operation: str, *, prepared: bool) -> list[dict[str, Any]]:
        if operation == "generar":
            return [
                {"codigo": "preparar", "realizado": prepared},
                {"codigo": "presentar", "realizado": False, "detalle": "Esta operación no presenta la DDJJ."},
                {"codigo": "pagar", "realizado": False, "detalle": "Esta operación no realiza pagos."},
            ]
        return [
            {"codigo": "consultar", "realizado": prepared},
            {"codigo": "preparar", "realizado": False, "detalle": "Sólo descarga libros ya presentados."},
            {"codigo": "presentar", "realizado": False, "detalle": "No modifica la presentación."},
        ]

    @staticmethod
    def _history_outcome(label: str, warnings: list[str]) -> tuple[str, str, str]:
        # #142: «no se leyeron los números» no es «hay comprobantes sin importar».
        if f"IMPORTACION_COMPROBANTES_NO_IMPORTADOS_{label}" in warnings:
            return (
                "incompleto", f"comprobantes_no_importados_{label}",
                f"Hay comprobantes de {label} que no se pudieron importar; revisalos antes de presentar.",
            )
        if f"IMPORTACION_NUMEROS_NO_PARSEADOS_{label}" in warnings:
            return (
                "incompleto", f"numeros_importacion_no_leidos_{label}",
                f"ARCA terminó de procesar la importación de {label}, pero no se pudieron leer sus números "
                f"(encontrados y agregados); revisá el Historial de Importaciones antes de presentar.",
            )
        return (
            "completado", "archivo_entregado",
            f"El Libro IVA {_LIBRO_UI.get(label, label)} fue entregado correctamente.",
        )

    def _release(self, key: str, task: asyncio.Task) -> None:
        self.tasks.pop(key, None)
        state = self.states.pop(key, None)
        if state and state.captcha_response is not None and not state.captcha_response.done():
            state.captcha_response.set_result(None)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("[PORTAL-IVA] background task failed")
