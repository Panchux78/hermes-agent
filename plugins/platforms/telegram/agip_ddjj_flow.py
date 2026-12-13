"""Estado y consultas del flujo inline de DDJJ AGIP."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from plugins.platforms.telegram.contributor_selector import begin_contributor_offer, consume_selection_command, include_unavailable
from plugins.platforms.telegram.menu_buttons import menu_label
from plugins.platforms.telegram.bot_run_history import BotRunHistory, RunHandle
from plugins.platforms.telegram.documentos_contabot import CODIGO_CUOTA, archivo_guardado, mensaje_si_cuota
from plugins.platforms.telegram.contributor_selector import (
    CONTRIBUTOR_PROMPT,
    ContributorOffer,
)
from plugins.platforms.telegram.fiscal_scope import (
    ACCOUNT_NOT_LINKED_MESSAGE,
    AccountNotLinked,
    FiscalScope,
    InvalidCuit,
)
from plugins.platforms.telegram.fiscal_credentials import (
    lookup_connection,
    sanitized_psql_failure,
    require_delivery_scope,
)

try:
    import fcntl
except ImportError:  # Windows gateway: keep Telegram importable, hide this Linux-only feature.
    fcntl = None

logger = logging.getLogger(__name__)
_CLIENTS_ROOT = str(Path(os.environ.get("CONTABOT_CLIENTES_ROOT", Path.home() / "clientes")))
_STATE_ROOT = Path(os.environ.get(
    "CONTABOT_STATE_ROOT", Path.home() / ".local/state/contabot"
))
_LOCK_ROOT = _STATE_ROOT / "agip-ddjj/telegram-locks"
_FAILURE_ROOT = _STATE_ROOT / "agip-ddjj/failures"
_DEFAULT_PROJECT_DIR = Path(os.environ.get(
    "CONTABOT_PROJECT_DIR", Path.home() / "hermes-workspace/Contabot"
))
_DEFAULT_RUNTIME_PYTHON = Path(os.environ.get(
    "CONTABOT_FISCAL_RUNTIME_PYTHON",
    Path.home() / "hermes-workspace/agip-consulta-2025/.venv-selenium/bin/python",
))
_STATE_TTL_SECONDS = 600
_AGIP_CLAVE_CIUDAD_ENTITY = "AGIP - Clave Ciudad"
_RUN_TIMEOUT_SECONDS = 1800
_WORKER_DIAGNOSTIC_TAIL_BYTES = 8192
def delivery_path(result: dict[str, Any], clients_root: Path) -> Path | None:
    """XLSX que el worker guardó en Documentos, verificado (Ágora #115).

    Usa ``xlsx`` (absoluto) y ``xlsx_ruta_clientes`` («estudios/…»): debe estar
    dentro de <raíz>/estudios/, ser regular y sin enlaces. None si no cumple.
    """
    try:
        path = archivo_guardado(result.get("xlsx"), clients_root, result.get("xlsx_ruta_clientes"),
                                result.get("xlsx_sha256"))
    except ValueError:
        return None
    return path if path.suffix.lower() == ".xlsx" else None


def visible_cuit(cuit: str) -> str:
    return f"{cuit[:2]}-******-{cuit[-1:]}" if re.fullmatch(r"\d{11}", cuit or "") else "CUIT oculto"


from plugins.platforms.telegram.period_input import SPECS, parse_period, propose_period, route_period_callback, sender

def normalize_period(value: str) -> str:
    selection = parse_period(value, 'agip-ddjj')
    return selection.year or selection.months[0]


def display_period(value: str) -> str:
    return f"{value[5:]}/{value[:4]}" if re.fullmatch(r"\d{4}-\d{2}", value) else value


@dataclass
class FlowState:
    user_id: str
    nonce: str
    stage: str
    contributor_id: int | None = None
    represented_id: int | None = None
    progress_message: Any = None
    cancelled: bool = False
    created_at: float = field(default_factory=time.monotonic)
    candidates: dict[int, dict[str, Any]] = field(default_factory=dict)
    scope_item: dict[str, Any] | None = None


class AgipDdjjFlow:
    """Inline flow; credentials remain in PostgreSQL and never leave the host."""
    def __init__(self, *, clients_root: Path | None = None,
                 runtime_python: Path | None = None, worker: Path | None = None,
                 query_connection=None, history: BotRunHistory | None = None) -> None:
        self.clients_root = Path(clients_root or _CLIENTS_ROOT)
        self.runtime_python = Path(runtime_python or _DEFAULT_RUNTIME_PYTHON)
        self.worker = Path(worker or (_DEFAULT_PROJECT_DIR / "scripts/agip-ddjj-worker.py"))
        self.query_connection = query_connection or lookup_connection
        self.states: dict[str, FlowState] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.processes: dict[str, asyncio.subprocess.Process] = {}
        self.execution_locks: dict[str, str] = {}
        self.execution_lock_fds: dict[str, int] = {}
        self.history = history

    @staticmethod
    def _key(chat_id: Any, thread_id: Any, user_id: Any) -> str:
        return f"{chat_id}:{thread_id or ''}:{user_id}"

    @staticmethod
    def _sql_scalar(value: str) -> str:
        return base64.b64encode(value.encode()).decode()

    def _query(self, sql: str) -> list[dict[str, Any]]:
        command, environment = self.query_connection()
        run = subprocess.run(
            [*command, "-At", "-v", "VERBOSITY=sqlstate", "-c", sql], env=environment,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, check=False,
        )
        if run.returncode:
            sqlstate, first_line = sanitized_psql_failure(run.stderr)
            logger.error(
                "[AGIP-DDJJ] database query failed returncode=%s sqlstate=%s first_line=%s",
                run.returncode, sqlstate, first_line,
            )
            raise RuntimeError("No se pudo consultar la base canónica")
        return [json.loads(line) for line in run.stdout.splitlines() if line.strip()]

    def _scope(self) -> FiscalScope:
        return FiscalScope(self._query, _AGIP_CLAVE_CIUDAD_ENTITY)

    def _search(self, term: str, telegram_id: Any) -> list[dict[str, Any]]:
        scope = self._scope()
        return include_unavailable(scope.search(telegram_id, term), scope.visible(telegram_id, term),
                                   "Revisá la representación y la Clave Ciudad en Mis claves.")

    async def _send(self, adapter, chat_id, text: str, keyboard=None, thread_id=None):
        kwargs = {"chat_id": chat_id, "text": text, "reply_markup": keyboard}
        if thread_id is not None:
            kwargs["message_thread_id"] = thread_id
        return await adapter._bot.send_message(**kwargs)

    async def _reject(self, *, user_id: Any, key_material: str, code: str, text: str,
                      contributor_id: int | None = None) -> None:
        if self.history is None:
            return
        try:
            await self.history.reject(
                telegram_id=int(user_id), operation="agip_ddjj_iibb",
                key_material=key_material, reference="DDJJ IIBB",
                reason_code=code, reason_text=text, contributor_id=contributor_id,
            )
        except Exception:
            logger.exception("[AGIP-DDJJ] terminal rejection could not be persisted")

    @staticmethod
    def _cancel_keyboard(nonce: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(menu_label("✕", "Cancelar"), callback_data=f"ad:cancel:{nonce}")]]
        )

    @staticmethod
    def _candidate_keyboard(candidates: list[dict[str, Any]], nonce: str) -> InlineKeyboardMarkup:
        return ContributorOffer.from_rows(candidates).keyboard(
            callback_prefix="ad",
            nonce=nonce,
            cancel_text=menu_label("✕", "Cancelar"),
            button_factory=InlineKeyboardButton,
            markup_factory=InlineKeyboardMarkup,
        )

    @staticmethod
    def _expired(state: FlowState) -> bool:
        return state.stage != "running" and time.monotonic() - state.created_at > _STATE_TTL_SECONDS

    def _acquire_execution_lock(self, key: str) -> None:
        if fcntl is None:
            raise RuntimeError("AGIP_RUNTIME_UNAVAILABLE")
        _LOCK_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(_LOCK_ROOT, 0o700)
        path = _LOCK_ROOT / f"{hashlib.sha256(key.encode()).hexdigest()}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise RuntimeError("AGIP_EXECUTION_ALREADY_RUNNING") from exc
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

    async def _finish(self, adapter, chat_id, thread_id, state: FlowState, text: str) -> None:
        if state.progress_message is not None:
            try:
                await state.progress_message.edit_text(text, reply_markup=None)
                return
            except Exception:
                logger.warning("[AGIP-DDJJ] progress edit failed")
        await self._send(adapter, chat_id, text, thread_id=thread_id)

    @staticmethod
    def _worker_error_message(result: dict[str, Any], evidence_preserved: bool = False) -> str:
        """Translate known business outcomes without exposing worker internals."""
        cuota = mensaje_si_cuota(result)
        if cuota:
            # Sin espacio en Documentos: el mensaje de ContaBot, tal cual (Ágora #115).
            return cuota
        code = str(result.get("error_code", ""))
        period = str(result.get("period", ""))
        if code == "AGIP_DDJJ_NOT_FOUND":
            message = "Consulta AGIP no completada: no hay DDJJ para el período solicitado."
        elif code == "AGIP_ACCESS_UNAVAILABLE":
            message = "Consulta AGIP no completada: el acceso o la representación ya no está disponible."
        elif code == "AGIP_DDJJ_LIST_UNAVAILABLE":
            message = "Consulta AGIP no completada: AGIP no terminó de cargar el listado de DDJJ."
        elif code == "AGIP_ESICOL_UNAVAILABLE":
            message = (
                "Consulta AGIP no completada: Clave Ciudad no muestra e-SICOL "
                "habilitado para ese contribuyente. Revisá la delegación del servicio en AGIP."
            )
        elif code == "AGIP_DOCUMENTO_NO_GUARDADO":
            message = "Consulta AGIP no completada: no se pudo guardar el resultado en Documentos."
        elif code.startswith("AGIP_DDJJ_PDF_") and re.fullmatch(r"\d{4}-\d{2}", period):
            message = f"Consulta AGIP no completada: AGIP no entregó el PDF de {period[5:7]}/{period[:4]}."
        else:
            stage = str(result.get("stage", ""))
            stage_messages = {
                "start_browser": "Consulta AGIP no completada: no se pudo iniciar el navegador.",
                "load_login": "Consulta AGIP no completada: no se pudo abrir Clave Ciudad.",
                "submit_login": "Consulta AGIP no completada: no se pudo completar el acceso a Clave Ciudad.",
                "select_represented": "Consulta AGIP no completada: no se pudo seleccionar el contribuyente representado.",
                "open_esicol": "Consulta AGIP no completada: no se pudo abrir e-SICOL.",
                "load_ddjj_list": "Consulta AGIP no completada: AGIP no terminó de cargar el listado de DDJJ.",
                "build_xlsx": "Consulta AGIP no completada al obtener o procesar las DDJJ.",
                "check_quota": "Consulta AGIP no completada: no se pudo verificar el espacio en Documentos.",
            }
            message = stage_messages.get(stage, "Consulta AGIP no completada por un error técnico.")
        if evidence_preserved:
            message += " El diagnóstico quedó registrado para revisión."
        return message

    @staticmethod
    def _parse_worker_result(raw: bytes) -> dict[str, Any] | None:
        """Return the last valid worker result, ignoring unrelated stdout lines."""
        for line in reversed(raw.decode("utf-8", errors="replace").splitlines()):
            if not line.strip().startswith("{"):
                continue
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and isinstance(candidate.get("ok"), bool):
                return candidate
        return None

    @staticmethod
    def _diagnostic_tail(raw: bytes) -> str:
        """Keep a bounded, redacted diagnostic excerpt outside the repository."""
        text = raw[-_WORKER_DIAGNOSTIC_TAIL_BYTES:].decode("utf-8", errors="replace")
        text = "".join(character for character in text if character in "\n\r\t" or ord(character) >= 32)
        text = re.sub(r"(?<!\d)\d{11}(?!\d)", "<cuit-redacted>", text)
        text = re.sub(
            r"(?i)\b(password|contrasena|contraseña|token|sign|cookie|authorization)"
            r"\s*[:=]\s*([^\s,;]+)",
            r"\1=<redacted>",
            text,
        )
        text = re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?<query-redacted>", text)
        return text[-4096:]

    @staticmethod
    def _persist_failure(
        result: dict[str, Any],
        period: str,
        returncode: int | None,
        *,
        worker_stdout: bytes | None = None,
        worker_stderr: bytes | None = None,
    ) -> Path:
        """Persist only allowlisted diagnostic fields, atomically and mode 0600."""
        _FAILURE_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        if _FAILURE_ROOT.is_symlink() or not _FAILURE_ROOT.is_dir():
            raise RuntimeError("AGIP_FAILURE_STORE_INVALID")
        os.chmod(_FAILURE_ROOT, 0o700)
        payload: dict[str, Any] = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "error_code": str(result.get("error_code", "AGIP_WORKER_RESULT_INVALID")),
            "requested_period": period,
            "process_returncode": returncode,
        }
        if re.fullmatch(r"\d{4}-\d{2}", str(result.get("period", ""))):
            payload["failed_period"] = str(result["period"])
        if str(result.get("response_kind", "")) in {"html", "non_pdf"}:
            payload["response_kind"] = str(result["response_kind"])
        stage = str(result.get("stage", ""))
        if stage in {
            "validate_arguments", "load_access", "resolve_output", "start_browser",
            "load_login", "submit_login", "select_represented", "open_esicol",
            "load_ddjj_list", "build_xlsx", "complete", "check_quota",
        }:
            payload["stage"] = stage
        codigo = str(result.get("codigo", ""))
        if re.fullmatch(r"[a-z0-9_]{1,80}", codigo):
            # Código saneado del módulo de documentos (Ágora #115).
            payload["codigo"] = codigo
        error_type = str(result.get("error_type", ""))
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", error_type):
            payload["error_type"] = error_type
        status = result.get("http_status")
        if isinstance(status, int) and 100 <= status <= 599:
            payload["http_status"] = status
        if payload["error_code"] == "AGIP_WORKER_RESULT_INVALID":
            if worker_stdout is not None:
                payload["worker_stdout_sha256"] = hashlib.sha256(worker_stdout).hexdigest()
                payload["worker_stdout_tail"] = AgipDdjjFlow._diagnostic_tail(worker_stdout)
            if worker_stderr is not None:
                payload["worker_stderr_sha256"] = hashlib.sha256(worker_stderr).hexdigest()
                payload["worker_stderr_tail"] = AgipDdjjFlow._diagnostic_tail(worker_stderr)
        name = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex}.json"
        fd, temporary = tempfile.mkstemp(prefix=".failure-", dir=_FAILURE_ROOT)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=True, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            destination = _FAILURE_ROOT / name
            os.replace(temporary, destination)
            return destination
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            Path(temporary).unlink(missing_ok=True)
            raise

    async def start(self, adapter, query, chat_id, thread_id, user_id) -> None:
        key = self._key(chat_id, thread_id, user_id)
        if key in self.tasks:
            await query.answer("Ya hay una consulta AGIP en curso.")
            await self._reject(user_id=user_id, key_material=f"active:{key}:{getattr(getattr(query, 'message', None), 'message_id', 0)}", code="consulta_en_curso", text="Ya había una consulta AGIP en ejecución para este usuario.")
            return
        try:
            await asyncio.to_thread(self._scope().require_actor, user_id)
        except AccountNotLinked:
            await query.answer("Cuenta no vinculada")
            await self._send(adapter, chat_id, ACCOUNT_NOT_LINKED_MESSAGE, thread_id=thread_id)
            return
        self.states[key] = FlowState(
            user_id=str(user_id), nonce=uuid.uuid4().hex[:10], stage="contributor"
        )
        await query.answer("Consulta DDJJ IIBB")
        await self._send(adapter, chat_id, CONTRIBUTOR_PROMPT, thread_id=thread_id)

    async def text(self, adapter, message) -> bool:
        chat_id, user_id = message.chat_id, message.from_user.id
        thread_id = getattr(message, "message_thread_id", None)
        key = self._key(chat_id, thread_id, user_id)
        state = self.states.get(key)
        if not state:
            return False
        if self._expired(state):
            self.states.pop(key, None)
            await self._reject(user_id=user_id, key_material=f"expired:{state.nonce}", code="solicitud_vencida", text="La solicitud venció antes de iniciar la consulta.", contributor_id=state.represented_id)
            await self._send(adapter, chat_id, "La solicitud venció. Iniciá una consulta nueva.", thread_id=thread_id)
            return True
        if state.stage == "running":
            await self._send(adapter, chat_id, "La consulta AGIP ya está en ejecución.", thread_id=thread_id)
            return True
        if state.stage == "period":
            await propose_period(state, 'agip-ddjj', message.text, prefix='ad',
                send=sender(adapter, chat_id, thread_id),
                submit=lambda selection: self._submit_period(adapter, message, state, key, selection))
            return True
        if state.stage == "contributor" and await consume_selection_command(self.states, key, message.text,
                lambda text: self._send(adapter, chat_id, text, thread_id=thread_id)):
            return True
        nonce = begin_contributor_offer(state)
        try:
            candidates = await asyncio.to_thread(self._search, message.text, user_id)
        except InvalidCuit:
            await self._send(adapter, chat_id, "El CUIT ingresado no es válido.", thread_id=thread_id)
            return True
        if self.states.get(key) is not state or state.nonce != nonce:
            return True
        offer = ContributorOffer.from_rows(candidates)
        state.candidates = offer.candidates
        if not offer.candidates:
            if len(re.sub(r"\D", "", message.text or "")) == 11:
                await self._reject(user_id=user_id, key_material=f"unauthorized:{state.nonce}", code="contribuyente_no_autorizado", text="El CUIT solicitado no tenía una única Clave Ciudad y representación autorizadas.")
        if offer.status == "single":
            await self._select(adapter, chat_id, thread_id, user_id, state, offer.single)
            return True
        await self._send(
            adapter,
            chat_id,
            offer.message,
            self._candidate_keyboard(candidates, state.nonce),
            thread_id,
        )
        return True

    def _by_id(self, item_id: int, telegram_id: Any) -> list[dict[str, Any]]:
        return self._scope().by_id(telegram_id, item_id)

    async def _submit_period(self, adapter, message, state, key, selection):
        chat_id, thread_id = message.chat_id, getattr(message, "message_thread_id", None)
        period = selection.year or selection.months[0]
        from plugins.platforms.telegram.comarb_deducciones_flow import State
        from plugins.platforms.telegram.period_input import sender
        if self.states.get(key) is not state or str(chat_id)!=str(state.user_id):
            return True
        flujo = adapter._agip_ddjj_cola
        cliente = {'id':int(state.represented_id),'nombre':state.scope_item['nombre']}
        consulta = State(state.user_id,state.nonce,'confirmar','uno',contributor=cliente)
        self.states.pop(key,None)
        return await flujo._encolar(adapter,chat_id,consulta,display_period(period),sender(adapter,chat_id,thread_id))

    async def callback(self, adapter, query, data: str, chat_id, thread_id, user_id) -> bool:
        key = self._key(chat_id, thread_id, user_id)
        if await route_period_callback(self.states, key, query, data, 'ad'):
            return True
        if data == "ad:start":
            await self.start(adapter, query, chat_id, thread_id, user_id)
            return True
        cancel = re.fullmatch(r"ad:cancel:([0-9a-f]{10})", data)
        if cancel:
            state = self.states.get(key)
            if not state or state.nonce != cancel.group(1) or state.stage != "running":
                await query.answer("Esta consulta ya no está activa.")
                return True
            await query.answer("Cancelando consulta AGIP…")
            state.cancelled = True
            proc = self.processes.get(key)
            if proc is not None and proc.returncode is None:
                await self._terminate_process(proc)
            await self._finish(
                adapter, chat_id, thread_id, state,
                "Consulta AGIP cancelada. No se entregó ningún archivo.",
            )
            return True
        m = re.fullmatch(r"ad:select:([0-9a-f]{10}):(\d+)", data)
        if not m:
            return False
        state = self.states.get(key)
        if state and self._expired(state):
            self.states.pop(key, None)
            await self._reject(user_id=user_id, key_material=f"expired:{state.nonce}", code="seleccion_vencida", text="La selección del contribuyente venció antes de iniciar la consulta.", contributor_id=state.represented_id)
            await query.answer("Esta selección venció. Iniciá una consulta nueva.")
            return True
        if not state or state.nonce != m.group(1) or state.stage != "contributor":
            await query.answer("Esta selección venció. Iniciá una consulta nueva.")
            return True
        selected_id = int(m.group(2))
        if selected_id not in state.candidates:
            await query.answer("La opción ya no está disponible.")
            await self._reject(user_id=user_id, key_material=f"stale:{state.nonce}:{selected_id}", code="contribuyente_no_disponible", text="El contribuyente elegido ya no estaba autorizado.")
            return True
        found = self._by_id(selected_id, state.user_id)
        if not found:
            await query.answer("La opción ya no está disponible.")
            await self._reject(user_id=user_id, key_material=f"revalidate:{state.nonce}:{selected_id}", code="contribuyente_no_autorizado", text="El contribuyente elegido ya no tenía acceso o representación válidos.")
            return True
        await query.answer("Seleccionado")
        if self.states.get(key) is state and state.nonce == m.group(1) and state.stage == "contributor":
            await self._select(adapter, chat_id, thread_id, user_id, state, found[0])
        return True

    async def _select(self, adapter, chat_id, thread_id, user_id, state, row) -> None:
        if state.stage == "contributor":
            state.contributor_id = int(row["representative_id"])
            state.represented_id = int(row["id"])
            state.scope_item = dict(row)
            state.stage = "period"
            await self._send(
                adapter, chat_id,
                SPECS['agip-ddjj'].prompt,
                thread_id=thread_id,
            )
            return
        raise RuntimeError("AGIP_STATE_INVALID")

    async def _run_query(self, adapter, chat_id, thread_id, key: str, state: FlowState, period: str) -> None:
        execution_key: str | None = None
        execution_lock_acquired = False
        proc: asyncio.subprocess.Process | None = None
        history_run: RunHandle | None = None
        history_closed = False

        async def finish_history(item_state: str, code: str, text: str, *,
                                 output: Path | None = None) -> None:
            nonlocal history_closed
            if history_run is None or history_closed or self.history is None:
                return
            await self.history.finish_single(
                history_run, state=item_state, reason_code=code, reason_text=text,
                effects=[
                    {"codigo": "consultar", "realizado": item_state in {"completado", "incompleto"}},
                    {"codigo": "presentar", "realizado": False, "detalle": "Esta operación no presenta DDJJ."},
                    {"codigo": "pagar", "realizado": False, "detalle": "Esta operación no realiza pagos."},
                ],
                contributor_id=state.represented_id, period=period,
                output=output,
                output_relative=(str(output.relative_to(self.clients_root)) if output is not None else None),
            )
            history_closed = True
        try:
            if state.cancelled:
                return
            if state.contributor_id is None or state.represented_id is None:
                raise RuntimeError("AGIP_STATE_INVALID")
            if self.history is not None:
                history_run = await self.history.start(
                    telegram_id=int(state.user_id), operation="agip_ddjj_iibb",
                    key_material=f"agip-ddjj:{chat_id}:{thread_id or ''}:{state.nonce}:{period}",
                    reference=f"DDJJ IIBB {display_period(period)}", lease_seconds=_RUN_TIMEOUT_SECONDS + 120,
                )
            execution_key = f"{state.contributor_id}:{state.represented_id}:{period}"
            owner = self.execution_locks.get(execution_key)
            if owner is not None and owner != key:
                raise RuntimeError("AGIP_EXECUTION_ALREADY_RUNNING")
            self._acquire_execution_lock(execution_key)
            execution_lock_acquired = True
            self.execution_locks[execution_key] = key
            if state.cancelled:
                return

            # The worker receives only opaque internal IDs and reads credentials locally.
            proc = await asyncio.create_subprocess_exec(
                "xvfb-run", "-a", "-s", "-screen 0 1440x1100x24 -nolisten tcp",
                str(self.runtime_python),
                str(self.worker),
                str(state.contributor_id), str(state.represented_id), period,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            self.processes[key] = proc
            if state.cancelled:
                await self._terminate_process(proc)
                return
            try:
                raw, error = await asyncio.wait_for(
                    proc.communicate(), timeout=_RUN_TIMEOUT_SECONDS
                )
            except TimeoutError:
                await self._terminate_process(proc)
                await finish_history(
                    "fallido", "tiempo_maximo_superado",
                    "La consulta superó el tiempo máximo y no entregó un archivo.",
                )
                await self._finish(
                    adapter, chat_id, thread_id, state,
                    "Consulta AGIP cancelada porque superó el tiempo máximo. No se entregó ningún archivo.",
                )
                return
            if state.cancelled:
                return
            result = self._parse_worker_result(raw)
            invalid_worker_result = result is None
            if invalid_worker_result:
                result = {"ok": False, "error_code": "AGIP_WORKER_RESULT_INVALID"}
            if not result.get("ok"):
                evidence = None
                try:
                    evidence = self._persist_failure(
                        result,
                        period,
                        proc.returncode,
                        worker_stdout=raw if invalid_worker_result else None,
                        worker_stderr=error if invalid_worker_result else None,
                    )
                except Exception as exc:
                    logger.error("[AGIP-DDJJ] failure evidence error_type=%s", type(exc).__name__)
                logger.warning(
                    "[AGIP-DDJJ] worker blocked code=%s evidence=%s",
                    result.get("error_code", "AGIP_WORKER_RESULT_INVALID"),
                    str(evidence) if evidence is not None else "unavailable",
                )
                await self._finish(
                    adapter, chat_id, thread_id, state,
                    self._worker_error_message(result, evidence is not None),
                )
                await finish_history(
                    "fallido",
                    CODIGO_CUOTA if mensaje_si_cuota(result)
                    else self._history_reason_code(result.get("error_code")),
                    self._worker_error_message(result, evidence is not None),
                )
                return
            if state.scope_item is None:
                raise RuntimeError("AGIP_SCOPE_STATE_INVALID")
            current = await asyncio.to_thread(
                self._by_id, int(state.represented_id), state.user_id
            )
            if (len(current) != 1
                    or current[0].get("relation_id") != state.scope_item.get("relation_id")
                    or current[0].get("relation_revision") != state.scope_item.get("relation_revision")):
                raise RuntimeError("AGIP_SELECTION_STALE")
            await require_delivery_scope(
                state.user_id, current[0], _AGIP_CLAVE_CIUDAD_ENTITY,
                str(result.get("representado_verificado", "")),
            )
            saved = delivery_path(result, self.clients_root)
            path = str(saved) if saved is not None else ""
            if saved is None:
                await finish_history(
                    "fallido", "archivo_invalido",
                    "El Excel no pasó la validación de entrega.",
                )
                await self._finish(
                    adapter, chat_id, thread_id, state,
                    "Consulta AGIP no completada: el Excel no pasó la validación de entrega.",
                )
                return
            delivery = await adapter.send_document(
                chat_id=str(chat_id), file_path=path, file_name=os.path.basename(path),
                caption="DDJJ IIBB — Excel con importes.",
                metadata={"thread_id": thread_id} if thread_id is not None else None,
            )
            if not delivery.success:
                logger.error("[AGIP-DDJJ] XLSX delivery failed: %s", type(delivery.error).__name__)
                await finish_history(
                    "incompleto", "entrega_no_confirmada",
                    "El Excel fue generado, pero Telegram no confirmó la entrega.",
                    output=Path(path),
                )
                await self._finish(
                    adapter, chat_id, thread_id, state,
                    "Consulta AGIP no completada: Telegram no confirmó la entrega del Excel.",
                )
                return
            logger.info("[AGIP-DDJJ] XLSX delivered message_id=%s", delivery.message_id)
            await finish_history(
                "completado", "archivo_entregado",
                "La consulta y la entrega del Excel finalizaron correctamente.",
                output=Path(path),
            )
            await self._finish(
                adapter, chat_id, thread_id, state,
                f"{str(result.get('message', '')).replace(period, display_period(period))} Excel enviado (mensaje {delivery.message_id}).",
            )
        except asyncio.CancelledError:
            state.cancelled = True
            if proc is not None and proc.returncode is None:
                await self._terminate_process(proc)
            try:
                await asyncio.shield(finish_history(
                    "cancelado", "cancelado_por_usuario", "La consulta fue cancelada por el usuario.",
                ))
            except Exception:
                logger.exception("[AGIP-DDJJ] history cancellation failed")
            raise
        except Exception as exc:
            logger.error("[AGIP-DDJJ] run failed error_type=%s", type(exc).__name__)
            if not state.cancelled:
                message = (
                    "Ya hay una consulta AGIP en curso para ese contribuyente y período."
                    if str(exc) == "AGIP_EXECUTION_ALREADY_RUNNING"
                    else "Consulta AGIP no completada por un error técnico."
                )
                await self._finish(adapter, chat_id, thread_id, state, message)
                try:
                    await finish_history(
                        "fallido", self._history_reason_code(str(exc)), message,
                    )
                except Exception:
                    logger.exception("[AGIP-DDJJ] history failure close failed")
        finally:
            self.processes.pop(key, None)
            if execution_key and self.execution_locks.get(execution_key) == key:
                self.execution_locks.pop(execution_key, None)
            if execution_lock_acquired and execution_key:
                self._release_execution_lock(execution_key)

    @staticmethod
    def _history_reason_code(reason: object) -> str:
        normalized = re.sub(r"[^a-z0-9]+", "_", str(reason).lower()).strip("_")
        return normalized[:80] if len(normalized) >= 3 else "error_agip"

    def _release(self, key: str, task: asyncio.Task) -> None:
        self.tasks.pop(key, None)
        self.states.pop(key, None)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("[AGIP-DDJJ] background task failed")
