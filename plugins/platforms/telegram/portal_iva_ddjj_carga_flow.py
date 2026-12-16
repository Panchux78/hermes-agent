"""ARCA › Preparar › DDJJ IVA: carga autorizada en borrador, por ticket interno."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from gateway.platforms.base import BasePlatformAdapter, utf16_len
from plugins.platforms.telegram.comarb_deducciones_flow import ComarbDeduccionesFlow, _STATE_TTL_SECONDS
from plugins.platforms.telegram.fiscal_scope import FiscalScope
from plugins.platforms.telegram.menu_buttons import menu_label
from plugins.platforms.telegram.padron_act_dom_flow import PadronActDomFlow


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class OfertaEscritura:
    nonce: str
    vence: float
    autorizacion: dict


class DdjjCargaFlow(ComarbDeduccionesFlow):
    callback_prefix = 'dc'
    title = 'DDJJ IVA'
    organismo = 'ARCA'
    back_page = 'om:arca_preparar'
    rechazos = {
        'sin_permiso': 'Tu usuario no tiene permiso para operar DDJJ de IVA.',
        'sin_acceso': 'No encontré un contribuyente que puedas consultar. Probá con nombre, CUIT o slug.',
    }

    def cancel_pending(self, chat_id, thread_id, user_id):
        self.states.pop(self._key(chat_id, thread_id, user_id), None)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.captcha_espera = {}
        self.autorizaciones = {}
        self.revisiones_en_curso = set()

    @staticmethod
    def _url():
        parsed = urlparse(PadronActDomFlow.console_api_url)
        if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', '::1') or parsed.port is None
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment or parsed.username or parsed.password):
            raise ValueError('iva_ddjj_console_api_url_debe_ser_loopback')
        return PadronActDomFlow.console_api_url

    def _ticket(self, actor, accion, cid=None, periodo=None, dev=None, revision=None, jid=None):
        def entero(valor):
            return 'NULL' if valor is None else str(int(valor))
        texto = lambda valor: 'NULL' if valor is None else "'" + str(valor).replace("'", "''") + "'"
        sql = (f"SELECT console.fn_iva_ddjj_carga_ticket({int(actor)},'{accion}',{entero(cid)},{texto(periodo)},"
               f"{entero(dev)},{texto(revision)},{entero(jid)})::text;")
        rows = self._write(sql)
        if len(rows) != 1 or not isinstance(rows[0], str):
            raise RuntimeError('DDJJ_TICKET_NO_DISPONIBLE')
        return rows[0]

    def _llamar(self, accion, ticket, payload=None, *, metodo='POST'):
        data = None if payload is None else json.dumps(payload).encode()
        request = Request(self._url() + f'/api/internal/iva-ddjj/{accion}', data=data, method=metodo,
                          headers={'X-Iva-Ddjj-Ticket': ticket, 'Content-Type': 'application/json'})
        try:
            with build_opener(ProxyHandler({})).open(request, timeout=120) as response:
                return json.loads(response.read(4_000_000))
        except HTTPError as exc:
            try:
                detail = json.loads(exc.read(4096)).get('detail')
            except Exception:
                detail = None
            return {'estado': 'error', 'detalle': detail if isinstance(detail, str) else None, 'status': exc.code}

    @staticmethod
    def _cancel(jid):
        return InlineKeyboardMarkup([[InlineKeyboardButton(menu_label('✕', 'Cancelar'), callback_data=f'dc:stop:{jid}')]])

    @staticmethod
    def _botones_revision(jid):
        return [[InlineKeyboardButton('Ver de nuevo', callback_data=f'dc:ver:{jid}')],
                [InlineKeyboardButton('Descartar simulación', callback_data=f'dc:descartar:{jid}')]]

    @staticmethod
    def _texto_plan(plan):
        bajas = plan.get('bajas')
        detalle = plan.get('bajas_detalle') or []
        if (not isinstance(bajas, list) or not isinstance(detalle, list)
                or len(detalle) != len(bajas) or {b['id'] for b in detalle} != set(bajas)
                or any(not b.get('clave') or b.get('arca', {}).get('Importe Total') is None
                       or b.get('papel', {}).get('Importe Total') is None for b in detalle)):
            raise ValueError('El plan no incluye el detalle de todas las bajas.')
        lineas = [f"Altas {len(plan.get('altas') or [])} · bajas {len(bajas)} · modificaciones {len(plan.get('modificadas') or [])}"]
        for item in detalle:
            lineas.append(f"Baja {item['id']} · " + ' · '.join(map(str, item['clave'])))
            arca, papel = item['arca'], item['papel']
            for campo in dict.fromkeys(('Importe Total', *arca, *papel)):
                lineas.append(f"{campo}: ARCA {arca.get(campo, 'sin dato')} → papel {papel.get(campo, 'sin dato')}")
        for item in plan.get('diferencias') or []:
            for campo, valores in (item.get('diferencias') or {}).items():
                lineas.append(f"{item['id']} · {campo}: ARCA {valores[0]} → papel {valores[1]}")
        if plan.get('fuera_del_papel'):
            lineas.append(f"Fuera del papel: {plan['fuera_del_papel']} conservados, pendientes de decisión; no se borran.")
        return '\n'.join(lineas)

    @staticmethod
    def _aceptacion(previo):
        if not isinstance(previo, dict) or not re.fullmatch(r'[a-f0-9]{64}', previo.get('huella') or ''):
            return None
        texto = previo.get('autorizacion') or {}
        if not texto.get('version') or not texto.get('casilla'):
            return None
        return {'acepta': True, 'texto_version': texto['version'], 'huella': previo['huella']}

    @staticmethod
    async def _mostrar(enviar, texto, botones):
        partes = BasePlatformAdapter.truncate_message(texto, 4096, len_fn=utf16_len)
        for parte in partes[:-1]:
            await enviar(parte)
        await enviar(partes[-1], reply_markup=InlineKeyboardMarkup(botones))

    async def _submit_period(self, adapter, msg, state, key, selection):
        actor = FiscalScope._telegram_id(state.user_id)
        cid = int(state.contributor['id'])
        periodo = selection.visible[0]
        state.stage = 'buscando_devoluciones'
        try:
            ticket = await asyncio.to_thread(self._ticket, actor, 'candidatos', cid, periodo)
            salida = await asyncio.to_thread(self._llamar, 'candidatos', ticket)
        except Exception:
            salida = None
        if self.states.get(key) is not state:
            return True
        if not isinstance(salida, dict) or 'items' not in salida:
            state.stage = 'periodo'
            await msg.reply_text('No se pudieron buscar las devoluciones validadas. No se inició una carga.')
            return True
        if not salida['items']:
            state.stage = 'periodo'
            await msg.reply_text('No hay una liquidación regenerada y validada con su versión vigente. Revisala en el Borrador IVA e IIBB antes de cargar.')
            return True
        state.periodo = periodo
        state.devoluciones = {int(item['id_devolucion']): item for item in salida['items']}
        state.stage = 'elegir_devolucion'
        botones = [[InlineKeyboardButton(f"Devolución {item['id_devolucion']}", callback_data=f"dc:dev:{item['id_devolucion']}:{state.nonce}")]
                   for item in salida['items']]
        botones.append([InlineKeyboardButton(menu_label('✕', 'Cancelar'), callback_data=f'dc:cancel:{state.nonce}')])
        await msg.reply_text(f"{self.title} · {state.contributor['nombre']} · {periodo}\nElegí la devolución validada para revisar y cargar en Portal IVA. No se presenta la declaración.",
                             reply_markup=InlineKeyboardMarkup(botones))
        return True

    async def callback(self, adapter, query, data, chat_id, thread_id, user_id):
        if not data.startswith('dc:'):
            return False
        if str(chat_id) != str(user_id):
            await query.answer('Esta operación se realiza por privado.')
            return True
        parts = data.split(':')
        accion = parts[1]
        if data == 'dc:uno' or accion in ('select', 'cancel', 'period'):
            return await super().callback(adapter, query, data, chat_id, thread_id, user_id)

        actor = FiscalScope._telegram_id(user_id)
        if len(parts) == 3 and accion == 'stop' and parts[2].isdigit():
            jid = int(parts[2])
            try:
                ticket = await asyncio.to_thread(self._ticket, actor, 'cancelar', jid=jid)
                salida = await asyncio.to_thread(self._llamar, 'cancelar', ticket)
            except Exception:
                salida = None
            await query.answer('Cancelación pedida.' if salida and salida.get('cancelacion_solicitada') else 'No se pudo confirmar. Revisá Operaciones.')
            return True
        if ((len(parts) == 4 and accion == 'exec') or (len(parts) == 3 and accion in ('ver', 'descartar'))) and parts[2].isdigit():
            jid = int(parts[2])
            revision = (chat_id, actor, jid)
            if revision in self.revisiones_en_curso:
                await query.answer('Ya hay un pedido en curso para esta simulación.')
                return True
            self.revisiones_en_curso.add(revision)
            try:
                if accion == 'exec':
                    await self._autorizar_escritura(query, revision, parts[3])
                elif accion == 'descartar':
                    await self._descartar_simulacion(query, revision)
                else:
                    await query.answer('Buscando la simulación vigente…')
                    await self._ofrecer_escritura(query.message, revision)
            finally:
                self.revisiones_en_curso.discard(revision)
            return True

        key = self._key(chat_id, thread_id, user_id)
        state = self.states.get(key)
        if not state or parts[-1] != state.nonce or time.monotonic() - state.created_at > _STATE_TTL_SECONDS:
            await query.answer('Esa oferta venció o ya fue utilizada. Volvé a empezar desde el menú.')
            return True
        if len(parts) == 4 and accion == 'dev' and parts[2].isdigit() and state.stage == 'elegir_devolucion':
            await self._revisar_devolucion(adapter, query, chat_id, actor, state, key, int(parts[2]))
            return True
        if len(parts) == 3 and accion == 'auth' and state.stage == 'autorizar_simulacion':
            await self._autorizar_simulacion(adapter, query, chat_id, actor, state, key)
            return True
        await query.answer('Esa opción ya no está disponible.')
        return True

    async def _revisar_devolucion(self, adapter, query, chat_id, actor, state, key, id_devolucion):
        papel = state.devoluciones.get(id_devolucion)
        if papel is None:
            await query.answer('Esa devolución ya no está disponible.')
            return
        state.stage = 'revisando_devolucion'
        try:
            ticket = await asyncio.to_thread(self._ticket, actor, 'preflight', state.contributor['id'], state.periodo,
                                             papel['id_devolucion'], papel['revision'])
            salida = await asyncio.to_thread(self._llamar, 'preflight', ticket)
        except Exception:
            salida = None
        if self.states.get(key) is not state:
            return
        autorizacion = self._aceptacion(salida)
        if autorizacion is None:
            state.stage = 'elegir_devolucion'
            detalle = salida.get('detalle') if isinstance(salida, dict) else None
            await query.answer(detalle or 'No se pudo revisar la devolución. Actualizala y volvé a intentarlo.', show_alert=True)
            return
        state.papel = papel
        state.autorizacion = autorizacion
        state.nonce = secrets.token_hex(5)
        state.stage = 'autorizar_simulacion'
        await query.answer()
        async def enviar(texto, **kw):
            return await adapter._bot.send_message(chat_id=chat_id, text=texto, **kw)
        await self._mostrar(enviar,
            f"{self.title} · {state.contributor['nombre']} · {state.periodo} · devolución {id_devolucion}\n"
            'Este paso sólo inicia la simulación. La escritura requiere otra autorización cuando esté listo el plan.\n\n'
            + salida['autorizacion']['casilla'],
            [[InlineKeyboardButton(menu_label('✅', 'Autorizar simulación'), callback_data=f'dc:auth:{state.nonce}')],
             [InlineKeyboardButton(menu_label('✕', 'Cancelar'), callback_data=f'dc:cancel:{state.nonce}')]])

    async def _autorizar_simulacion(self, adapter, query, chat_id, actor, state, key):
        self.states.pop(key)
        try:
            ticket = await asyncio.to_thread(self._ticket, actor, 'cargar', state.contributor['id'], state.periodo,
                                             state.papel['id_devolucion'], state.papel['revision'])
            salida = await asyncio.to_thread(self._llamar, 'cargar', ticket, state.autorizacion)
        except Exception:
            salida = None
        if not isinstance(salida, dict) or not salida.get('id_carga'):
            detalle = salida.get('detalle') if isinstance(salida, dict) else None
            await query.answer(detalle or 'No se inició la simulación. Volvé a revisar la devolución.', show_alert=True)
            return
        jid = int(salida['id_carga'])
        await query.answer('Simulación autorizada. La escritura se confirma en otro paso.')
        mensaje = await adapter._bot.send_message(chat_id=chat_id, text=f'{self.title} · carga {jid}\nSimulación en cola.',
                                                   reply_markup=self._cancel(jid))
        self.watchers[jid] = asyncio.create_task(self._mirar(mensaje, actor, jid))

    async def _autorizar_escritura(self, query, key, nonce):
        _, actor, jid = key
        oferta = self.autorizaciones.get(key)
        if oferta is None or oferta.nonce != nonce or time.monotonic() >= oferta.vence:
            await query.answer('La oferta venció o ya se usó. Tocá «Ver de nuevo» para revisar la simulación vigente.')
            return
        self.autorizaciones.pop(key)
        await query.answer('Registrando tu autorización…')
        try:
            ticket = await asyncio.to_thread(self._ticket, actor, 'autorizar',
                                             revision=oferta.autorizacion['huella'], jid=jid)
            salida = await asyncio.to_thread(self._llamar, 'autorizar', ticket, {'autorizacion': oferta.autorizacion})
        except Exception:
            salida = None
        if isinstance(salida, dict) and salida.get('id_carga') == jid:
            mensaje = await query.message.reply_text(
                f'{self.title} · carga {jid}\nEscritura autorizada. La carga continúa en borrador, sin presentar.',
                reply_markup=self._cancel(jid))
            self.watchers[jid] = asyncio.create_task(self._mirar(mensaje, actor, jid))
        else:
            detalle = salida.get('detalle') if isinstance(salida, dict) else None
            await query.message.reply_text(detalle or 'No pude confirmar el resultado de la autorización. Revisá la carga en Operaciones.')

    async def _descartar_simulacion(self, query, key):
        _, actor, jid = key
        await query.answer('Solicitando descartar la simulación…')
        try:
            ticket = await asyncio.to_thread(self._ticket, actor, 'cancelar', jid=jid)
            salida = await asyncio.to_thread(self._llamar, 'descartar', ticket)
        except Exception:
            salida = None
        if isinstance(salida, dict) and salida.get('estado') == 'cancelada' and salida.get('id_carga') == jid:
            self.autorizaciones.pop(key, None)
            await query.message.reply_text(f'{self.title} · carga {jid}\nSimulación descartada. Podés iniciar otra desde el menú.')
            return
        detalle = salida.get('detalle') if isinstance(salida, dict) else None
        await query.message.reply_text(detalle or 'No pude confirmar el descarte. Revisá la carga en Operaciones.')

    async def _mirar(self, mensaje, actor, jid):
        ultima_vista = None
        key = (mensaje.chat_id, actor, jid)
        try:
            while True:
                ticket = await asyncio.to_thread(self._ticket, actor, 'estado', jid=jid)
                salida = await asyncio.to_thread(self._llamar, 'estado', ticket)
                if not isinstance(salida, dict) or not salida.get('progreso'):
                    detalle = salida.get('detalle') if isinstance(salida, dict) else None
                    await mensaje.reply_text(detalle or 'No pude actualizar la carga. Revisá su estado en Operaciones.')
                    return
                texto = f'{self.title} · carga {jid}\n{salida["progreso"]}'
                puede_cancelar = bool(salida.get('puede_cancelar'))
                if (texto, puede_cancelar) != ultima_vista:
                    await mensaje.edit_text(texto, reply_markup=self._cancel(jid) if puede_cancelar else None)
                    ultima_vista = (texto, puede_cancelar)
                if salida['estado'] == 'revision':
                    if key not in self.revisiones_en_curso:
                        self.revisiones_en_curso.add(key)
                        try:
                            await self._ofrecer_escritura(mensaje, key)
                        finally:
                            self.revisiones_en_curso.discard(key)
                    return
                if salida.get('captcha_imagen'):
                    self.captcha_espera[(mensaje.chat_id, actor)] = jid
                    await mensaje.reply_text('ARCA pide un CAPTCHA. Respondé a este mensaje con el texto de la imagen que aparece en ARCA › Preparar › DDJJ IVA.')
                if salida['estado'] not in ('pendiente', 'consultando'):
                    return
                await asyncio.sleep(3)
        except Exception as exc:
            log.warning('Seguimiento de DDJJ IVA no disponible: %s', type(exc).__name__)
        finally:
            if self.watchers.get(jid) is asyncio.current_task():
                self.watchers.pop(jid)

    async def _ofrecer_escritura(self, mensaje, key):
        _, actor, jid = key
        self.autorizaciones.pop(key, None)
        botones = self._botones_revision(jid)
        try:
            ticket = await asyncio.to_thread(self._ticket, actor, 'autorizar', jid=jid)
            previo = await asyncio.to_thread(self._llamar, 'autorizar', ticket, metodo='GET')
        except Exception:
            previo = None
        autorizacion = self._aceptacion(previo)
        if autorizacion is None:
            detalle = previo.get('detalle') if isinstance(previo, dict) else None
            texto = detalle or 'No pude obtener el plan vigente. Revisá la carga en Operaciones.'
            puede_revisar = not isinstance(previo, dict) or previo.get('status') not in (403, 404)
            await mensaje.reply_text(f'Carga {jid}. {texto}', reply_markup=InlineKeyboardMarkup(botones) if puede_revisar else None)
            return
        plan = (previo.get('resultado') or {}).get('plan')
        try:
            if not isinstance(plan, dict):
                raise ValueError('La previsión no incluye el plan de escritura.')
            texto = self._texto_plan(plan)
        except (AttributeError, KeyError, TypeError, ValueError):
            await mensaje.reply_text(
                f'La carga {jid} queda en revisión porque el plan de bajas está incompleto. '
                'Revisala en Operaciones o descartá la simulación para iniciar otra.',
                reply_markup=InlineKeyboardMarkup(botones))
            return
        oferta = OfertaEscritura(secrets.token_hex(5), time.monotonic() + _STATE_TTL_SECONDS, autorizacion)
        self.autorizaciones[key] = oferta
        asyncio.get_running_loop().call_later(_STATE_TTL_SECONDS, self._vencer_oferta, key, oferta)
        botones.insert(0, [InlineKeyboardButton(menu_label('✅', 'Autorizar escritura'), callback_data=f'dc:exec:{jid}:{oferta.nonce}')])
        await self._mostrar(mensaje.reply_text,
            f'Simulación terminada · carga {jid}. Revisá el plan antes de autorizar la escritura.\n{texto}\n\n'
            + previo['autorizacion']['casilla'], botones)

    def _vencer_oferta(self, key, oferta):
        if self.autorizaciones.get(key) is oferta:
            self.autorizaciones.pop(key)

    async def text(self, adapter, msg):
        if str(msg.chat_id) != str(msg.from_user.id):
            return False
        actor = FiscalScope._telegram_id(msg.from_user.id)
        jid = self.captcha_espera.get((msg.chat_id, actor))
        if jid is None:
            state = self.states.get(self._key(msg.chat_id, getattr(msg, 'message_thread_id', None), msg.from_user.id))
            if state and time.monotonic() - state.created_at <= _STATE_TTL_SECONDS and state.stage in (
                    'buscando_devoluciones', 'elegir_devolucion', 'revisando_devolucion', 'autorizar_simulacion'):
                await msg.reply_text('Usá los botones de la devolución para continuar.')
                return True
            return await super().text(adapter, msg)
        solucion = (msg.text or '').strip()
        if not re.fullmatch(r'[A-Za-z0-9]{4,20}', solucion):
            await msg.reply_text('Escribí sólo el texto del CAPTCHA, de 4 a 20 letras o números.')
            return True
        ticket = await asyncio.to_thread(self._ticket, actor, 'captcha', jid=jid)
        salida = await asyncio.to_thread(self._llamar, 'captcha', ticket, {'solucion': solucion})
        if salida.get('recibido'):
            self.captcha_espera.pop((msg.chat_id, actor), None)
            await msg.reply_text('CAPTCHA recibido. Sigue la carga; te aviso al terminar.')
        else:
            await msg.reply_text((salida or {}).get('detalle') or 'El CAPTCHA venció o ya fue respondido. Revisá la carga en el panel.')
        return True
