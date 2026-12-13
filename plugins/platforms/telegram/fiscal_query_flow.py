"""CCMA/SCT entry flows recovered from Lea's previous fiscal keyboard.

Credential selection stays local; SCT runs directly, CCMA passes an opaque
selection to its local runner. Neither flow dispatches an agent turn.
"""
from __future__ import annotations
import asyncio
import calendar
import dataclasses
import logging
import os
import re
import secrets
import shutil
import sys
import time
from pathlib import Path as _Path
from typing import Dict, Optional
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message
from plugins.platforms.telegram.contributor_selector import begin_contributor_offer, consume_selection_command, include_unavailable
from plugins.platforms.telegram.menu_buttons import menu_label
from plugins.platforms.telegram.fiscal_execution import freeze_credentials, terminate_owned_group
from plugins.platforms.telegram.fiscal_runtime import browser_environment, excel_library_path, require_fiscal_runtime, unavailable_message
from plugins.platforms.telegram.fiscal_credentials import canonical_access, FiscalDatabaseError, require_delivery_scope
from plugins.platforms.telegram.fiscal_scope import ACCOUNT_NOT_LINKED_MESSAGE, AccountNotLinked, InvalidCuit
from plugins.platforms.telegram.fiscal_interaction import communicate as interactive_communicate
from plugins.platforms.telegram import documentos_contabot as documentos
from plugins.platforms.telegram.contributor_selector import (
    CONTRIBUTOR_PROMPT,
    ContributorOffer,
)

logger = logging.getLogger(__name__)
_WORKFLOW_MENU_CANCEL = "✕ Cancelar"
_WORKFLOW_MENU_OUTPUT_DIR = str(_Path.home() / "hermes-workspace" / "output")
_SCT_DISPATCH_TIMEOUT_SECONDS = 240
_SCT_RESULT_PATTERN = re.compile(r"^result=([a-z0-9_]+)$", re.MULTILINE)
_WORKFLOW_MENU_TIMEOUT_SECONDS = 600
# Previsión para el chequeo de cuota antes de consultar ARCA (Ágora #115).
_SCT_BYTES_PREVISTOS = 2_000_000


def _fecha_consulta():
    """Fecha de la consulta en horario de Argentina («a la fecha» de SCT)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo('America/Argentina/Buenos_Aires')).date()


def sct_failure_message(status: str, reference: str) -> str:
    reason = {
        'arca_certificado_no_verificable': 'ARCA presentó un certificado que no se pudo verificar; no se ingresó y no se reintentó',
        'sct_subject_mismatch': 'el CUIT de la cuenta abierta en ARCA no coincide con el contribuyente solicitado',
        'sct_subject_identity_missing': 'ARCA no mostró un CUIT verificable en Información del usuario',
        'sct_subject_identity_ambiguous': 'ARCA mostró más de una identidad y no se pudo confirmar el contribuyente',
        'sct_subject_selection_changed': 'ARCA cambió el selector de contribuyente durante la verificación',
        'sct_subject_selection_timeout': 'ARCA no confirmó la selección del contribuyente',
        'subject_selector_not_found': 'ARCA mostró un selector de contribuyente que no se pudo identificar de forma única',
        'subject_selector_does_not_contain_target': 'el contribuyente solicitado no figura entre los representados de ese acceso',
        'subject_selector_missing_after_selection': 'ARCA cambió el selector antes de confirmar el contribuyente',
        'login_credentials_rejected': 'ARCA rechazó el usuario o la clave del acceso guardado',
        'login_transition_timeout': 'ARCA no terminó de confirmar el ingreso',
        'login_not_verified': 'ARCA no confirmó el ingreso con la clave guardada',
        'sct_login_not_verified': 'ARCA no confirmó el ingreso al abrir el Sistema de Cuentas Tributarias',
        'sct_period_rejected': 'ARCA rechazó el período consultado',
        'service_open_timeout': 'el Sistema de Cuentas Tributarias no terminó de abrir',
        'sct_service_not_found': 'no se encontró el acceso al Sistema de Cuentas Tributarias',
        'sct_compliance_menu_load_timeout': 'ARCA no habilitó la opción Estado de cumplimiento en el menú de Cuenta corriente',
        'sct_parameters_load_timeout': 'ARCA no terminó de cargar el formulario de Estado de cumplimiento para consultar el período',
        'parameters_screen_not_verified': 'ARCA mostró un formulario de Estado de cumplimiento ambiguo y no se pudo confirmar dónde consultar el período',
    }.get(status, 'se produjo un error técnico durante la consulta')
    return (f'No se pudo consultar el estado de cumplimiento: {reason}. '
            f'No se generó ni se envió un Excel. Referencia: {reference}. '
            'El diagnóstico quedó guardado para revisión.')


@dataclasses.dataclass
class _WorkflowMenuState:
    """Ephemeral data for one fiscal workflow selection in one private chat."""

    skill_command: str
    label: str
    nonce: str = dataclasses.field(default_factory=lambda: secrets.token_hex(5))
    contributor_id: Optional[int] = None
    slug: Optional[str] = None
    cuit: Optional[str] = None
    candidates: dict[int, dict] = dataclasses.field(default_factory=dict)
    stage: str = "client"
    credential_line: Optional[int] = None
    credential_sha256: Optional[str] = None
    holder_cuit: Optional[str] = None
    captcha_response: Optional[asyncio.Future] = None
    captcha_nonce: Optional[str] = None
    captcha_message_id: Optional[int] = None
    period: Optional[str] = None
    started_monotonic: float = dataclasses.field(default_factory=time.monotonic)
    user_id: str = ""
    scope_item: dict | None = None


from plugins.platforms.telegram.period_input import SPECS, parse_period, propose_period, route_period_callback, sender

class FiscalQueryFlow:
    START_CALLBACKS = frozenset(('fq:ccma', 'fq:sct', 'pi:generar', 'pi:descargar', 'pi:lote', 'pi:ddjj', 'pi:f931',
                                'ad:start', 'ps:protect:start', 'ps:unlock:start'))

    def __init__(self, catalog=None):
        self._workflow_menu_state = {}
        self._sct_dispatch_tasks = {}
        self._sct_dispatch_processes = {}
        self._adapter = None
        self.catalog = catalog

    def conflicts_with_start(self, adapter, data, chat_id, thread_id, user_id):
        """Don't let another text flow consume a taxpayer, period or CAPTCHA."""
        if data not in self.START_CALLBACKS:
            return False
        if data.startswith('fq:'):
            for name in ('_portal_iva_flow', '_agip_ddjj_flow', '_pdf_security_flow'):
                flow = getattr(adapter, name, None)
                if flow is not None and flow._key(chat_id, thread_id, user_id) in flow.states:
                    return True
            return False
        return (str(chat_id), str(user_id)) in self._workflow_menu_state

    def bind(self, adapter):
        self._adapter = adapter
        self.send = adapter.send
        self.send_document = adapter.send_document
        self._background_tasks = adapter._background_tasks

    def _cancel_keyboard(self, state):
        return InlineKeyboardMarkup([[InlineKeyboardButton(
            menu_label("✕", "Cancelar"), callback_data=f'fq:cancel:{state.nonce}')]])

    def _candidate_keyboard(self, state, rows):
        return ContributorOffer.from_rows(rows).keyboard(
            callback_prefix="fq",
            nonce=state.nonce,
            cancel_text=menu_label("✕", "Cancelar"),
            button_factory=InlineKeyboardButton,
            markup_factory=InlineKeyboardMarkup,
        )

    async def _send_panel(self, chat_id, text, keyboard):
        await self._adapter._bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboard)

    async def _select(self, chat_id, key, state, item_id):
        # Revalidate the canonical ARCA relation; retrieve identities, never passwords.
        # La cola de CCMA y SCT (#219) acepta el acceso con la regla de Mis Retenciones, que no exige
        # Responsable Inscripto. Con la regla de Portal IVA, un monotributista quedaba sin acceso y
        # el pedido no se podía encolar.
        nonce = state.nonce
        rows = await asyncio.to_thread(self.catalog._by_id, item_id, state.user_id, 'mis-retenciones')
        if not rows:
            await self.send(chat_id, 'La opción ya no tiene un acceso ARCA válido. Probá otra búsqueda.')
            return False
        if len(rows) != 1:
            await self.send(chat_id, 'No pude resolver un único acceso ARCA. Revisá la representación.')
            return False
        if rows[0].get('access_id') is None or rows[0].get('representative_id') is None:
            await self.send(chat_id, 'La opción ya no tiene un acceso ARCA válido. Probá otra búsqueda.')
            return False
        if self._workflow_menu_state.get(key) is not state or state.nonce != nonce:
            return False
        state.slug, state.cuit = rows[0]["slug"], rows[0]["cuit"]
        state.contributor_id = item_id
        state.holder_cuit = rows[0]['holder_cuit']
        state.scope_item = dict(rows[0])
        state.stage = 'period'
        return True

    async def callback(self, adapter, query, data, chat_id, thread_id, user_id):
        self.bind(adapter)
        key = (str(chat_id), str(user_id))
        if await route_period_callback(self._workflow_menu_state, key, query, data, 'fq'):
            return
        action = data.partition(':')[2]
        state = self._workflow_menu_state.get(key)
        if state and state.stage not in ('running', 'captcha') and time.monotonic() - state.started_monotonic > _WORKFLOW_MENU_TIMEOUT_SECONDS:
            self._workflow_menu_state.pop(key, None)
            state = None
        if action.startswith(('cancel:', 'select:')):
            parts = action.split(':')
            if not state or parts[1] != state.nonce:
                await query.answer('Esta selección venció. Iniciá una consulta nueva.')
                return
            if parts[0] == 'cancel':
                self._workflow_menu_state.pop(key, None)
                task = self._sct_dispatch_tasks.get(key)
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await query.answer()
                await query.edit_message_text('Operación cancelada.')
                return
            if len(parts) != 3 or not parts[2].isdigit() or state.stage != 'client' or int(parts[2]) not in state.candidates:
                await query.answer('Esta opción ya no está disponible.')
                return
            await query.answer()
            try:
                if (self._workflow_menu_state.get(key) is state and state.nonce == parts[1]
                        and state.stage == 'client' and await self._select(chat_id, key, state, int(parts[2]))):
                    await self._request_period(chat_id, state)
            except Exception:
                await self.send(chat_id, 'No pude consultar la base. Probá nuevamente.')
            return
        choices = {
            'ccma': ('ccma_obligaciones_pagos', 'CCMA Obligaciones y pagos'),
            'sct': ('sct_estado_cumplimiento', 'SCT Estado de cumplimiento'),
        }
        if action not in choices:
            await query.answer('Esta opción ya no está disponible.')
            return
        if state or (key in self._sct_dispatch_tasks and not self._sct_dispatch_tasks[key].done()):
            await query.answer('Completá o cancelá la consulta fiscal en curso.')
            return
        command, label = choices[action]
        try:
            await asyncio.to_thread(self.catalog._scope().require_actor, user_id)
        except AccountNotLinked:
            await query.answer('Cuenta no vinculada')
            await self.send(chat_id, ACCOUNT_NOT_LINKED_MESSAGE)
            return
        except Exception:
            logger.exception("fiscal_scope_actor_lookup_failed")
            await query.answer('Consulta no disponible')
            await self.send(
                chat_id,
                'No pude consultar la base de ContaBot. Probá nuevamente en unos minutos.'
            )
            return
        state = _WorkflowMenuState(skill_command=command, label=label, user_id=str(user_id))
        self._workflow_menu_state[key] = state
        try:
            await query.answer()
            await query.edit_message_text(
                f'{label}\n{CONTRIBUTOR_PROMPT}',
                reply_markup=self._cancel_keyboard(state))
        except BaseException:
            # A failed Telegram acknowledgement/prompt must not leave a phantom
            # consultation. Keep any newer state or one already advanced by input.
            if self._workflow_menu_state.get(key) is state and state.stage == 'client':
                self._workflow_menu_state.pop(key, None)
            raise

    async def _request_period(self, chat_id, state):
        text = SPECS[state.skill_command].prompt
        await self._send_panel(chat_id, text, self._cancel_keyboard(state))

    async def text(self, adapter, message):
        self.bind(adapter)
        return await self._handle_workflow_menu_text(message)

    async def close(self):
        tasks = list(self._sct_dispatch_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._workflow_menu_state.clear()

    @staticmethod
    def _is_workflow_menu_private_message(message: Message) -> bool:
        chat = getattr(message, "chat", None)
        chat_type = getattr(chat, "type", None)
        return str(getattr(chat_type, "value", chat_type)).lower() == "private"


    @staticmethod
    def _workflow_menu_state_key(message: Message) -> tuple[str, str]:
        chat = getattr(message, "chat", None)
        user = getattr(message, "from_user", None)
        return (str(getattr(chat, "id", "")), str(getattr(user, "id", "")))


    @staticmethod
    def _parse_ccma_period_range(text: str) -> Optional[tuple[str, str]]:
        """Normalize one CCMA month, a month range, or a calendar year."""
        try:
            selection = parse_period(text, 'ccma_obligaciones_pagos')
            return selection.visible[0], selection.visible[-1]
        except ValueError:
            return None

    @classmethod
    def _parse_sct_period_selection(cls, text):
        try:
            return parse_period(text, 'sct_estado_cumplimiento').sct()
        except ValueError:
            return None


    async def _resolve_sct_credential_line(self, usuario: str, represented: str) -> Optional[tuple[int, str]]:
        """Resolve an SCT credential pair to an opaque line plus a CSV integrity fingerprint."""
        hermes_home = _Path(os.environ.get("HERMES_HOME", _Path.home() / ".hermes"))
        resolver = hermes_home / "skills" / "productivity" / "sct-estado-cumplimiento" / "scripts" / "arca_pair_resolver.py"
        if not resolver.is_file():
            logger.error("[Telegram] SCT credential-pair resolver is unavailable")
            return None
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                str(resolver),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(
                process.communicate(f"{usuario}\n{represented}\n".encode("ascii")),
                timeout=5,
            )
        except asyncio.TimeoutError:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            logger.warning("[Telegram] SCT credential-pair resolver timed out")
            return None
        except OSError:
            logger.warning("[Telegram] SCT credential-pair resolver could not start")
            return None
        if process.returncode != 0:
            logger.warning("[Telegram] SCT credential-pair resolver returned a non-zero status")
            return None
        match = re.fullmatch(
            r"result=selected\nline=(\d+)\ncsv_sha256=([a-f0-9]{64})\n?",
            stdout.decode("ascii", errors="ignore"),
        )
        if not match:
            return None
        line = int(match.group(1))
        return (line, match.group(2)) if line >= 2 else None


    @staticmethod
    def _sct_runner_status(stdout: bytes) -> Optional[str]:
        """Return only the runner's constrained result code, never its detail."""
        match = _SCT_RESULT_PATTERN.search(stdout.decode("utf-8", errors="ignore"))
        return match.group(1) if match else None


    def _sct_dispatch_paths(self) -> tuple[_Path, _Path, _Path, _Path, _Path]:
        """Allocate opaque output paths without incorporating chat or tax identifiers."""
        token = f"{int(time.time() * 1000)}-{secrets.token_hex(6)}"
        output_dir = _Path(_WORKFLOW_MENU_OUTPUT_DIR)
        private_dir = output_dir / "private"
        return (
            output_dir / f"sct_estado_cumplimiento_{token}.xlsx",
            private_dir / f"sct_estado_cumplimiento_{token}_fuente.csv",
            private_dir / f"sct_estado_cumplimiento_{token}_login.png",
            private_dir / f"sct_estado_cumplimiento_{token}_service.png",
            private_dir / f"sct_estado_cumplimiento_{token}_result.png",
        )


    def _sct_runner_env(
        self,
        *,
        credential_line: int,
        credential_sha256: str,
        period_mode: str,
        period_from: str,
        period_until: str,
        source_csv: _Path,
        login_screenshot: _Path,
        service_screenshot: _Path,
        result_screenshot: _Path,
        credential_file: Optional[_Path] = None,
    ) -> Dict[str, str]:
        """Build the complete, non-echoing environment passed to the SCT runner."""
        return {
            **browser_environment(_Path(os.environ.get("HERMES_HOME", _Path.home() / ".hermes")),
                                  python=getattr(self.catalog, 'runtime_python', None)),
            "ARCA_CSV_FILE": str(credential_file if credential_file is not None else
                os.environ.get("ARCA_CSV_FILE", _Path(os.environ.get("HERMES_HOME", _Path.home() / ".hermes")) / ".arca.csv")),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "ARCA_CSV_LINE": str(credential_line),
            "ARCA_CSV_SHA256": credential_sha256,
            "SCT_PERIOD_MODE": period_mode,
            "SCT_PERIOD_FROM": period_from,
            "SCT_PERIOD_UNTIL": period_until,
            "SCT_EXPORT_FILE": str(source_csv),
            "SCT_LOGIN_FAILURE_SCREENSHOT": str(login_screenshot),
            "SCT_SERVICE_FAILURE_SCREENSHOT": str(service_screenshot),
            "SCT_RESULT_SCREENSHOT": str(result_screenshot),
        }


    async def _start_ccma_dispatch(self, **kwargs):
        from plugins.platforms.telegram.ccma_dispatch import run_ccma
        from plugins.platforms.telegram.lunix_fiscal_history import tracked
        from functools import partial
        key = kwargs['state_key']
        if key in self._sct_dispatch_tasks and not self._sct_dispatch_tasks[key].done():
            await self.send(kwargs['chat_id'], 'Ya hay una consulta en curso.')
            return
        await self.send(kwargs['chat_id'], 'Consulta CCMA iniciada. Consultando ARCA para el período solicitado…')
        task = asyncio.create_task(tracked(self,'ccma',partial(run_ccma,self),kwargs))
        self._sct_dispatch_tasks[key] = task
        self._background_tasks.add(task)
        def done(finished):
            self._background_tasks.discard(finished)
            if self._sct_dispatch_tasks.get(key) is finished:
                self._sct_dispatch_tasks.pop(key, None)
                self._workflow_menu_state.pop(key, None)
            if not finished.cancelled():
                finished.exception()
        task.add_done_callback(done)

    async def _start_sct_dispatch(
        self,
        *,
        chat_id: str,
        state_key: tuple[str, str],
        credential_line: int,
        credential_sha256: str,
        period_mode: str,
        period_from: str,
        period_until: str,
        period_label: str,
        client_slug: str,
        client_cuit: str,
        contributor_id: Optional[int] = None,
        holder_cuit: Optional[str] = None,
        telegram_id: Optional[str] = None,
        scope_item: Optional[dict] = None,
    ) -> None:
        """Launch an SCT runner task directly, bypassing the general agent and its tools."""
        existing = self._sct_dispatch_tasks.get(state_key)
        if existing is not None and not existing.done():
            await self.send(chat_id, "Ya hay una consulta SCT en curso. Esperá su resultado o tocá Cancelar.")
            return

        from plugins.platforms.telegram.lunix_fiscal_history import tracked
        task = asyncio.get_running_loop().create_task(
            tracked(self,'sct',self._run_sct_dispatch,dict(
                chat_id=chat_id,
                state_key=state_key,
                credential_line=credential_line,
                credential_sha256=credential_sha256,
                period_mode=period_mode,
                period_from=period_from,
                period_until=period_until,
                period_label=period_label,
                client_slug=client_slug,
                client_cuit=client_cuit,
                contributor_id=contributor_id, holder_cuit=holder_cuit,
                telegram_id=telegram_id, scope_item=scope_item,
            ))
        )
        self._sct_dispatch_tasks[state_key] = task
        self._background_tasks.add(task)

        def _clear_finished_dispatch(finished: asyncio.Task) -> None:
            self._workflow_menu_state.pop(state_key, None)
            self._background_tasks.discard(finished)
            self._sct_dispatch_processes.pop(state_key, None)
            if self._sct_dispatch_tasks.get(state_key) is finished:
                self._sct_dispatch_tasks.pop(state_key, None)
            finished.exception() if not finished.cancelled() else None

        task.add_done_callback(_clear_finished_dispatch)
        await self.send(chat_id, "Consulta SCT iniciada. El runner se ejecuta localmente en modo lectura.")


    async def _run_sct_dispatch(
        self,
        *,
        chat_id: str,
        state_key: tuple[str, str],
        credential_line: int,
        credential_sha256: str,
        period_mode: str,
        period_from: str,
        period_until: str,
        period_label: str,
        client_slug: str,
        client_cuit: str,
        contributor_id: Optional[int] = None,
        holder_cuit: Optional[str] = None,
        telegram_id: Optional[str] = None,
        scope_item: Optional[dict] = None,
        qa_record=None,
    ) -> None:
        """Execute and deliver the bounded SCT runner without involving an LLM."""
        async def failed(code, text):
            if qa_record is not None:
                qa_record.failure(code,text)
            await self.send(chat_id,text)

        hermes_home = _Path(os.environ.get("HERMES_HOME", _Path.home() / ".hermes"))
        skill_dir = hermes_home / "skills" / "productivity" / "sct-estado-cumplimiento"
        probe = skill_dir / "scripts" / "sct_probe.js"
        xlsx_builder = skill_dir / "scripts" / "sct_xlsx.py"
        node = shutil.which("node")
        python = getattr(self.catalog, 'runtime_python', None)
        try:
            if not xlsx_builder.is_file():
                raise RuntimeError('fiscal_runtime_missing')
            await require_fiscal_runtime(python, node, probe, hermes_home, canonical=contributor_id is not None)
        except RuntimeError as error:
            await failed(str(error), unavailable_message('SCT', str(error)))
            return
        from plugins.platforms.telegram.ccma_artifact import sct_destino, nombre_guardado
        from plugins.platforms.telegram.ccma_dispatch import id_contribuyente_de
        try:
            # El documento se describe antes de consultar; la ruta la decide ContaBot.
            destino = sct_destino(
                client_slug, client_cuit, id_contribuyente_de(contributor_id, scope_item),
                period_mode, period_from, period_until, hoy=_fecha_consulta())
        except ValueError:
            await failed('periodo_o_contribuyente_no_acreditado','SCT no pudo verificar el contribuyente o período del archivo. No se consultó ARCA.')
            return
        try:
            await documentos.espacio(destino['id_contribuyente'], _SCT_BYTES_PREVISTOS)
        except documentos.CuotaInsuficiente as error:
            await failed('cuota_insuficiente',error.mensaje)
            return
        except documentos.DocumentoNoGuardado:
            await failed('documento_no_guardado','SCT no pudo verificar el espacio de Documentos. No se consultó ARCA.')
            return

        xlsx_file, source_csv, login_screenshot, service_screenshot, result_screenshot = self._sct_dispatch_paths()
        credential_copy = source_csv.with_suffix('.access.csv')
        source_csv.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        xlsx_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        environment = self._sct_runner_env(
            credential_line=credential_line,
            credential_sha256=credential_sha256,
            period_mode=period_mode,
            period_from=period_from,
            period_until=period_until,
            source_csv=source_csv,
            login_screenshot=login_screenshot,
            service_screenshot=service_screenshot,
            result_screenshot=result_screenshot,
            credential_file=credential_copy,
        )
        process: Optional[asyncio.subprocess.Process] = None
        credential_frozen = False
        source_exported = False
        try:
            initial = None
            if contributor_id is not None:
                initial = await canonical_access(contributor_id, client_cuit, client_slug, holder_cuit)
                for name in ('ARCA_CSV_FILE', 'ARCA_CSV_LINE', 'ARCA_CSV_SHA256'):
                    environment.pop(name, None)
                environment['FISCAL_CREDENTIAL_STDIN'] = '1'
            else:  # explicit legacy caller only; Telegram always supplies contributor_id
                freeze_credentials(_Path(os.environ.get('ARCA_CSV_FILE', hermes_home / '.arca.csv')),
                                   credential_copy, credential_sha256)
                credential_frozen = True
            captcha_dir = source_csv.parent / (source_csv.stem + '-captcha')
            captcha_dir.mkdir(mode=0o700)
            environment['FISCAL_CAPTCHA_DIR'] = str(captcha_dir)
            process = await asyncio.create_subprocess_exec(
                node,
                str(probe),
                cwd=str(skill_dir),
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            self._sct_dispatch_processes[state_key] = process
            stdout = await interactive_communicate(self, process, state_key, chat_id, captcha_dir, initial)
            initial = None
            status = self._sct_runner_status(stdout)
            if status is None:
                await failed('runner_exit_error',f"El runner SCT terminó sin un estado verificable (salida {process.returncode}). No se entregó ningún resultado. Referencia: {captcha_dir.name}.")
                return
            if status != "sct_exported":
                from plugins.platforms.telegram.fiscal_scope import aviso_representacion_ausente
                text = (aviso_representacion_ausente(client_cuit, holder_cuit)
                        if status == 'subject_selector_does_not_contain_target' and holder_cuit and client_cuit
                        else sct_failure_message(status, captcha_dir.name))
                await failed(status, text)
                return

            if process.returncode != 0:
                await failed('runner_exit_error',f"SCT informó exportación, pero terminó con error ({process.returncode}). No se entregó ningún resultado. Referencia: {captcha_dir.name}.")
                return

            source_exported = True
            if telegram_id is None or scope_item is None:
                raise RuntimeError('fiscal_scope_missing')
            await require_delivery_scope(telegram_id, scope_item, 'ARCA', client_cuit)

            await terminate_owned_group(process)
            process = None

            builder_env = {"HOME": str(_Path.home()), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                           "LANG": os.environ.get("LANG", "C.UTF-8"), "PYTHONPATH": excel_library_path()}
            process = await asyncio.create_subprocess_exec(
                str(python),
                "-B",
                str(xlsx_builder),
                str(source_csv),
                str(xlsx_file),
                "--period-label",
                period_label,
                cwd=str(skill_dir),
                env=builder_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            self._sct_dispatch_processes[state_key] = process
            await asyncio.wait_for(process.communicate(), timeout=60)
            if process.returncode != 0 or not xlsx_file.is_file():
                await failed('workbook_failed',"La fuente SCT se obtuvo, pero no se pudo generar el XLSX. No se entregó un archivo incompleto.")
                return
            try:
                guardado = await documentos.guardar(xlsx_file, destino)
            except documentos.CuotaInsuficiente as error:
                await failed('cuota_insuficiente',error.mensaje)
                return
            except documentos.DocumentoNoGuardado:
                await failed('documento_no_guardado',"SCT generó el XLSX, pero no se pudo guardar en Documentos. No se entregó el archivo.")
                return
            # Se envía el archivo producido, con el nombre con que quedó en Documentos.
            delivery = await self.send_document(
                chat_id=chat_id,
                file_path=str(xlsx_file),
                file_name=nombre_guardado(guardado, xlsx_file.name),
                caption="Estado de Cumplimiento SCT — consulta read-only.",
            )
            if qa_record is not None:
                qa_record.received(guardado,delivery.success)
            if not delivery.success:
                await failed('delivery_failed',"La consulta SCT finalizó, pero Telegram no pudo entregar el XLSX. No se informó una entrega inexistente.")
                return
            await self.send(chat_id, "Consulta SCT finalizada. Se entregó el XLSX; la fuente y evidencias quedan privadas.")
        except asyncio.TimeoutError:
            await failed('timeout',"La consulta SCT excedió el límite de ejecución y fue detenida. No se entregó ningún resultado.")
        except asyncio.CancelledError:
            raise
        except FiscalDatabaseError as error:
            if source_exported:
                await failed(
                    str(error),
                    'SCT consultó ARCA y obtuvo la exportación, pero no pudo registrar '
                    'la verificación local. No se generó ni entregó el Excel; requiere '
                    'mantenimiento local.',
                )
            else:
                await failed(str(error),unavailable_message('SCT', str(error)))
        except ValueError as error:
            if str(error) == 'canonical_access_changed_or_ambiguous' and process is None:
                await failed('canonical_access_changed_or_ambiguous','SCT no encontró un acceso ARCA habilitado y único para el titular seleccionado. No se consultó ARCA. Revisá Accesos en el panel.')
            else:
                await failed('sct_fiscal_input_invalid','SCT no pudo verificar el acceso o el CAPTCHA. Iniciá una consulta nueva.')
        except OSError:
            await failed('fiscal_runtime_error','SCT no pudo completar la consulta por un error local. No se entregó un archivo incompleto.')
        except Exception:
            await failed('unexpected_error','SCT no pudo completar la consulta por un error técnico. No se informó una entrega inexistente.')
        finally:
            try:
                await terminate_owned_group(process)
            finally:
                if credential_frozen:
                    credential_copy.unlink(missing_ok=True)
                self._sct_dispatch_processes.pop(state_key, None)


    async def _handle_workflow_menu_text(self, message: Message) -> bool:
        """Consume the fiscal keyboard's text replies before normal batching.

        State is keyed by chat and user. Canonical selection resolves the
        representative locally before accepting a period.
        """
        if not self._is_workflow_menu_private_message(message):
            return False

        chat_id = str(message.chat.id)
        state_key = self._workflow_menu_state_key(message)
        text = (getattr(message, "text", "") or "").strip()
        if text == _WORKFLOW_MENU_CANCEL:
            had_state = self._workflow_menu_state.pop(state_key, None) is not None
            dispatch_task = self._sct_dispatch_tasks.get(state_key)
            if dispatch_task is not None and not dispatch_task.done():
                dispatch_task.cancel()
                had_state = True
            message_text = "Operación cancelada." if had_state else "No hay una operación en curso."
            await self.send(chat_id, message_text)
            return True

        state = self._workflow_menu_state.get(state_key)
        if state is None:
            return False
        if state.stage not in ('running', 'captcha') and time.monotonic() - state.started_monotonic > _WORKFLOW_MENU_TIMEOUT_SECONDS:
            self._workflow_menu_state.pop(state_key, None)
            await self.send(
                chat_id,
                "La operación venció por inactividad. Seleccioná un flujo para empezar de nuevo.",
            )
            return True

        if state.stage == 'captcha':
            reply = getattr(message, 'reply_to_message', None)
            if (reply is not None and (state.captcha_message_id is None
                    or getattr(reply, 'message_id', None) != state.captcha_message_id)):
                await self.send(chat_id, 'Respondé a la imagen del CAPTCHA vigente, no a una anterior.')
            elif not re.fullmatch(r'[A-Za-z0-9]{4,20}', text):
                await self.send(chat_id, 'Ingresá sólo los caracteres del CAPTCHA (sin espacios).')
            elif state.captcha_response is not None and not state.captcha_response.done():
                state.captcha_response.set_result(text)
                # Release the native stdin relay before awaiting any notification.
                await self.send(chat_id, 'Respuesta recibida. Verificando el ingreso a ARCA…')
            return True
        if state.stage == 'running':
            await self.send(chat_id, 'La consulta ya está en ejecución.')
            return True
        if state.stage == 'client':
            if await consume_selection_command(self._workflow_menu_state, state_key, text,
                                               lambda body: self.send(chat_id, body)):
                return True
            if not text:
                await self.send(chat_id, CONTRIBUTOR_PROMPT)
                return True
            nonce = begin_contributor_offer(state)
            try:
                rows = await asyncio.to_thread(self.catalog._search, text, state.user_id, 'mis-retenciones')
                if self._workflow_menu_state.get(state_key) is not state or state.nonce != nonce:
                    return True
                eligible = [row for row in rows if row.get('elegible') is not False
                            and row.get('access_id') is not None and row.get('representative_id') is not None]
                rows = include_unavailable(eligible, rows,
                    'Revisá el acceso ARCA verificado y la representación en Mis claves.')
                offer = ContributorOffer.from_rows(rows)
                state.candidates = offer.candidates
                if offer.single is not None:
                    if await self._select(chat_id, state_key, state, int(offer.single['id'])):
                        await self._request_period(chat_id, state)
                else:
                    await self._send_panel(chat_id, offer.message, self._candidate_keyboard(state, rows))
            except InvalidCuit:
                await self.send(chat_id, 'El CUIT ingresado no es válido.')
            except Exception:
                await self.send(chat_id, 'No pude consultar la base canónica. Probá nuevamente.')
            return True
        await propose_period(state, state.skill_command, text, prefix='fq',
            send=sender(self._adapter, chat_id),
            submit=lambda selection: self._submit_period(chat_id, state_key, state, selection))
        return True

    async def _submit_period(self, chat_id, state_key, state, selection):
        try:
            if not await self._select(chat_id, state_key, state, state.contributor_id):
                if self._workflow_menu_state.get(state_key) is state:
                    self._workflow_menu_state.pop(state_key, None)
                return True
        except Exception:
            if self._workflow_menu_state.get(state_key) is state:
                self._workflow_menu_state.pop(state_key, None)
            await self.send(chat_id, 'No pude revalidar el acceso. Iniciá una consulta nueva desde el menú.')
            return True
        if self._workflow_menu_state.get(state_key) is not state:
            return True
        from datetime import date
        from plugins.platforms.telegram.consultas_arca_cola import encolar_consulta
        formas = {'month':'mes','range':'rango','year':'anio','all':'todos'}
        forma = formas[selection.form]
        desde,hasta = (date.fromisoformat(selection.months[0]+'-01'),
                       date.fromisoformat(selection.months[-1]+'-01')) if selection.months else (None,None)
        consulta = 'ccma' if state.skill_command=='ccma_obligaciones_pagos' else 'sct'
        self._workflow_menu_state.pop(state_key,None)
        return await encolar_consulta(self.catalog,self._adapter,chat_id,state,'arca_cuenta',
                                     desde,hasta,consulta,forma,consulta.upper())
