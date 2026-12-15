"""ARCA › Preparar › DDJJ IVA: carga autorizada en borrador, por ticket interno."""
from __future__ import annotations

import asyncio
import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from plugins.platforms.telegram.fiscal_scope import FiscalScope
from plugins.platforms.telegram.menu_buttons import menu_label
from plugins.platforms.telegram.padron_act_dom_flow import PadronActDomFlow


class DdjjCargaFlow(PadronActDomFlow):
    callback_prefix = 'dc'
    title = 'DDJJ IVA'
    organismo = 'ARCA'
    back_page = 'om:arca_preparar'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.captcha_espera = {}
        self.autorizaciones = {}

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

    def _llamar(self, accion, ticket, payload=None):
        metodo = 'GET' if payload == 'GET' else 'POST'
        data = None if payload is None or metodo == 'GET' else json.dumps(payload).encode()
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
    def _texto_plan(salida):
        plan = (salida.get('resultado') or {}).get('plan') or {}
        lineas = [f"Altas {len(plan.get('altas') or [])} · bajas {len(plan.get('bajas') or [])} · modificaciones {len(plan.get('modificadas') or [])}"]
        for item in (plan.get('diferencias') or [])[:10]:
            for campo, valores in (item.get('diferencias') or {}).items():
                lineas.append(f"{item['id']} · {campo}: ARCA {valores[0]} → papel {valores[1]}")
        if plan.get('fuera_del_papel'):
            lineas.append(f"Fuera del papel: {plan['fuera_del_papel']} conservados, pendientes de decisión; no se borran.")
        return '\n'.join(lineas)

    async def _submit_period(self, adapter, msg, state, key, selection):
        actor = FiscalScope._telegram_id(state.user_id)
        cid = int(state.contributor['id'])
        periodo = selection.visible[0]
        try:
            ticket = await asyncio.to_thread(self._ticket, actor, 'candidatos', cid, periodo)
            salida = await asyncio.to_thread(self._llamar, 'candidatos', ticket)
        except Exception:
            salida = None
        if not isinstance(salida, dict) or 'items' not in salida:
            await msg.reply_text('No se pudieron buscar las devoluciones validadas. No se inició una carga.')
            return True
        if not salida['items']:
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
        key = self._key(chat_id, thread_id, user_id)
        state = self.states.get(key)
        actor = FiscalScope._telegram_id(user_id)
        parts = data.split(':')
        if len(parts) == 3 and parts[1] == 'stop' and parts[2].isdigit():
            jid = int(parts[2])
            try:
                ticket = await asyncio.to_thread(self._ticket, actor, 'cancelar', jid=jid)
                salida = await asyncio.to_thread(self._llamar, 'cancelar', ticket)
            except Exception:
                salida = None
            await query.answer('Cancelación pedida.' if salida and salida.get('cancelacion_solicitada') else 'No se pudo confirmar. Revisá Operaciones.')
            return True
        if len(parts) == 3 and parts[1] == 'exec' and parts[2].isdigit():
            jid = int(parts[2])
            previo = self.autorizaciones.get((chat_id, actor))
            if not previo:
                await query.answer('La simulación cambió o ya fue autorizada. Revisala de nuevo.')
                return True
            texto = previo['autorizacion']
            autorizacion = {'autorizacion': {'acepta': True, 'texto_version': texto['version'], 'huella': previo['huella']}}
            ticket = await asyncio.to_thread(self._ticket, actor, 'autorizar', jid=jid)
            salida = await asyncio.to_thread(self._llamar, 'autorizar', ticket, autorizacion)
            if salida.get('id_carga'):
                self.autorizaciones.pop((chat_id, actor), None)
                await query.answer('Escritura autorizada. La carga continúa; no se presenta la declaración.')
            else:
                await query.answer((salida or {}).get('detalle') or 'No se pudo autorizar. Revisá la simulación.', show_alert=True)
            return True
        if not state or parts[-1] != state.nonce:
            return await super().callback(adapter, query, data, chat_id, thread_id, user_id)
        if len(parts) == 4 and parts[1] == 'dev' and parts[2].isdigit() and state.stage == 'elegir_devolucion':
            papel = state.devoluciones.get(int(parts[2]))
            if papel is None:
                await query.answer('Esa devolución ya no está disponible.')
                return True
            try:
                ticket = await asyncio.to_thread(self._ticket, actor, 'preflight', state.contributor['id'], state.periodo,
                                                 papel['id_devolucion'], papel['revision'])
                salida = await asyncio.to_thread(self._llamar, 'preflight', ticket)
            except Exception:
                salida = None
            if not isinstance(salida, dict) or not salida.get('huella'):
                detalle = (salida or {}).get('detalle') if isinstance(salida, dict) else None
                await query.answer(detalle or 'No se pudo revisar la devolución. Actualizala y volvé a intentarlo.', show_alert=True)
                return True
            state.papel = papel
            state.previo = salida
            state.stage = 'autorizar'
            await query.answer()
            botones = [[InlineKeyboardButton(menu_label('✅', 'Autorizar y cargar'), callback_data=f'dc:auth:{state.nonce}')],
                       [InlineKeyboardButton(menu_label('✕', 'Cancelar'), callback_data=f'dc:cancel:{state.nonce}')]]
            await adapter._bot.send_message(chat_id=chat_id,
                text=(f"{self.title} · {state.contributor['nombre']} · {state.periodo} · devolución {papel['id_devolucion']}\n"
                      'Se cargan compras, aperturas, saldos, retenciones, percepciones y pagos a cuenta. '
                      'Se finaliza el Libro F.2083 para habilitar la F.2051 como borrador. No se presenta la declaración de IVA.'),
                reply_markup=InlineKeyboardMarkup(botones))
            return True
        if len(parts) == 3 and parts[1] == 'auth' and state.stage == 'autorizar':
            texto = state.previo['autorizacion']
            autorizacion = {'acepta': True, 'texto_version': texto['version'], 'huella': state.previo['huella']}
            try:
                ticket = await asyncio.to_thread(self._ticket, actor, 'cargar', state.contributor['id'], state.periodo,
                                                 state.papel['id_devolucion'], state.papel['revision'])
                salida = await asyncio.to_thread(self._llamar, 'cargar', ticket, autorizacion)
            except Exception:
                salida = None
            if not isinstance(salida, dict) or not salida.get('id_carga'):
                detalle = (salida or {}).get('detalle') if isinstance(salida, dict) else None
                await query.answer(detalle or 'No se inició la carga. Revisá la autorización.', show_alert=True)
                return True
            jid = int(salida['id_carga'])
            self.states.pop(key, None)
            await query.answer('Carga autorizada.')
            mensaje = await adapter._bot.send_message(chat_id=chat_id, text=f'{self.title} · carga {jid}\n{salida["progreso"]}',
                                                       reply_markup=self._cancel(jid))
            self.watchers[jid] = asyncio.create_task(self._mirar(mensaje, actor, jid))
            return True
        return await super().callback(adapter, query, data, chat_id, thread_id, user_id)

    async def _mirar(self, mensaje, actor, jid):
        ultimo = ''
        try:
            while True:
                ticket = await asyncio.to_thread(self._ticket, actor, 'estado', jid=jid)
                salida = await asyncio.to_thread(self._llamar, 'estado', ticket)
                if not isinstance(salida, dict) or not salida.get('estado'):
                    return
                texto = f'{self.title} · carga {jid}\n{salida["progreso"]}'
                if texto != ultimo:
                    await mensaje.edit_text(texto, reply_markup=None if salida['estado'] not in ('pendiente', 'consultando', 'revision') else self._cancel(jid))
                    ultimo = texto
                if salida['estado'] == 'revision' and (mensaje.chat_id, actor) not in self.autorizaciones:
                    previo = await asyncio.to_thread(self._llamar, 'autorizar', await asyncio.to_thread(self._ticket, actor, 'autorizar', jid=jid), 'GET')
                    if previo.get('huella'):
                        self.autorizaciones[(mensaje.chat_id, actor)] = previo
                        botones = [[InlineKeyboardButton(menu_label('✅', 'Autorizar escritura'), callback_data=f'dc:exec:{jid}')],
                                   [InlineKeyboardButton(menu_label('✕', 'Cancelar'), callback_data=f'dc:stop:{jid}')]]
                        await mensaje.reply_text('Simulación terminada. Revisá las diferencias antes de autorizar la escritura:\n' + self._texto_plan(salida),
                                                 reply_markup=InlineKeyboardMarkup(botones))
                if salida.get('captcha_imagen'):
                    self.captcha_espera[(mensaje.chat_id, actor)] = jid
                    await mensaje.reply_text('ARCA pide un CAPTCHA. Respondé a este mensaje con el texto de la imagen que aparece en ARCA › Preparar › DDJJ IVA.')
                if salida['estado'] not in ('pendiente', 'consultando', 'revision'):
                    return
                await asyncio.sleep(3)
        except Exception:
            return
        finally:
            self.watchers.pop(jid, None)

    async def text(self, adapter, msg):
        actor = FiscalScope._telegram_id(msg.from_user.id)
        jid = self.captcha_espera.get((msg.chat_id, actor))
        if jid is None:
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
