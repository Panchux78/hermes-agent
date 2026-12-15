"""#191/#199: ARCA › Preparar › Portal IVA (contribuyentes tildados × un período, con autorización).

Mismo selector, período, avance y cancelación que Deducciones de IIBB; la cola es la fiscal común
(operación portal_iva_generar) y la atiende el worker de Portal IVA con el ejecutor de un cliente.
El menú individual conserva su selección y encola un lote de un cliente.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from pathlib import Path
from typing import Any

from plugins.platforms.telegram import autorizacion_fiscal
from plugins.platforms.telegram.comarb_deducciones_flow import ComarbDeduccionesFlow, FiscalScope, RECHAZOS, State, _STATE_TTL_SECONDS
from plugins.platforms.telegram.documentos_contabot import archivo_guardado
from plugins.platforms.telegram.portal_iva_flow import _IVA_INELIGIBLE

logger = logging.getLogger(__name__)
TITULO = '🧾 Portal IVA'
CANCELADA_ANTES = 'No se preparó: cancelaste la corrida antes de llegar a este contribuyente.'


class PrepararLoteFlow(ComarbDeduccionesFlow):
    callback_prefix = 'pp'
    title = TITULO
    organismo = 'ARCA'
    back_page = 'om:arca_preparar'
    operacion = 'portal_iva_generar'
    cartera_en_selector = False
    lote_funcion = 'preparar'
    espera = 'En espera de Portal IVA.'
    rechazos = {**RECHAZOS,
        'periodo_invalido': 'Elegí un período MM/AAAA que no sea posterior al mes actual.',
        'lote_invalido': 'Elegí entre 1 y 100 clientes.',
        'sin_telegram': 'Tu usuario no tiene Telegram vinculado: el CAPTCHA de ARCA llega por acá.',
        'varios_estudios': 'Elegí clientes de un mismo estudio.',
        'ocupado': 'Ya hay una consulta fiscal en curso en tu estudio. Esperá que termine o cancelala; no se inició otra.',
        'sin_permiso': 'Tu usuario no tiene permiso para preparar períodos. No se ingresó a ARCA.'}

    async def encolar_uno(self, adapter, chat, actor, nonce, item, periodo, send, thread_id=None):
        # Botón anterior de «Un cliente»: mismo paso de autorización que el selector.
        state = State(actor,nonce,'confirmar','uno',contributor=item,clave=self._key(chat,thread_id,actor))
        return await self._pedir_autorizacion(state,periodo,send)

    def _lote_titulo(self) -> str:
        return ('ARCA › Preparar › Portal IVA\nContribuyentes\n'
                'Crea el período en Portal IVA, si no existe, e importa los comprobantes de ARCA. Cambia algo en ARCA: '
                'antes de hacerlo vas a revisar el detalle y autorizarlo. Sólo aparecen los Responsables Inscriptos '
                'con un acceso ARCA comprobado.')

    @staticmethod
    def _ids(state) -> str:
        return ','.join(str(int(i['id'])) for i in (state.lote.elegidos if state.modo == 'lote' else [state.contributor]))

    def _lote_sql(self, actor: int, state, period: str) -> str:
        return (f"SELECT console.fn_portal_iva_preparar_lote_telegram_v3({actor},'{period}',ARRAY[{self._ids(state)}]::bigint[],"
                f"{autorizacion_fiscal.literal_sql(state.autorizacion)})::text;")

    _pedir_sql = _lote_sql

    def _no_incluidos(self, filas: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**f, 'motivo': f['motivo'] if str(f.get('motivo','')).startswith('Completá Ficha › Impuestos › IVA:') else _IVA_INELIGIBLE.get(f.get('motivo'), 'No se puede preparar con tu acceso actual.')} for f in filas]

    async def _respuesta(self,send,state,period,answer):
        estado = answer.get('estado') if answer else None
        if state.autorizacion and estado in ('autorizacion_invalidada', 'texto_desactualizado',
                                             'sin_configuracion', 'sin_candidatos'):
            state.nonce = secrets.token_hex(4)
            return await self._pedir_autorizacion(state, period, send, anterior=state.autorizacion)
        if estado=='sin_configuracion':
            from plugins.platforms.telegram.iva_configuracion import dividir
            text='No se inició ARCA. Completá las fichas antes de preparar:\n'+'\n'.join(f"• {r['nombre']}: {r['motivo']}" for r in self._no_incluidos(answer.get('no_incluidos') or []))
            for chunk in dividir(text):await send(chunk,reply_markup=self._back())
            return True
        if estado in ('sin_autorizacion','autorizacion_invalidada','texto_desactualizado'):
            aut = state.autorizacion or {}
            await send(autorizacion_fiscal.INVALIDADA if estado=='autorizacion_invalidada' else
                       autorizacion_fiscal.DESACTUALIZADA if estado=='texto_desactualizado' else
                       (autorizacion_fiscal.cartel(aut) if aut else 'OPERACIÓN NO AUTORIZADA') + '\n\nNo se ingresó a ARCA.',
                       reply_markup=self._back())
            return True
        return await super()._respuesta(send,state,period,answer)

    async def _submit_period(self, adapter, msg, state, key, selection):
        state.clave = key
        return await super()._submit_period(adapter, msg, state, key, selection)

    async def _encolar(self,adapter,chat_id,state,period,send):
        """Tras elegir contribuyentes y período: configuración, revisión y pedido de autorización (#199)."""
        from plugins.platforms.telegram.iva_configuracion import consulta,mensajes_lote
        try:
            ids=[int(i['id']) for i in state.lote.elegidos]
            rows=await asyncio.to_thread(self._write,consulta(int(state.user_id),ids,period[3:]+'-'+period[:2]))
            if len(rows)!=1 or not isinstance(rows[0],list):raise ValueError('preflight_no_verificado')
            # Compactar por límite de Telegram, no un mensaje por cliente.
            for text in mensajes_lote(rows[0],period):await send(text)
        except Exception:
            await send('No se pudo comprobar la configuración de IVA. No se inició ARCA.',reply_markup=self._back())
            return True
        return await self._pedir_autorizacion(state,period,send)

    async def _pedir_autorizacion(self,state,period,send, *, anterior=None):
        from plugins.platforms.telegram.iva_configuracion import dividir
        actor = FiscalScope._telegram_id(state.user_id)
        try:
            rows = await asyncio.to_thread(self._write,
                f"SELECT console.fn_portal_iva_preparar_revision_telegram({actor},'{period}',ARRAY[{self._ids(state)}]::bigint[])::text;")
            rev = rows[0] if len(rows)==1 and isinstance(rows[0],dict) else None
        except Exception:
            rev = None
        if rev is not None and rev.get('estado')=='sin_permiso':
            await send(self.rechazos['sin_permiso'],reply_markup=self._back())
            return True
        registros = [r for r in (rev or {}).get('registros') or [] if isinstance(r,dict)]
        aut = autorizacion_fiscal.nueva(rev) if registros else None
        if aut is None or not state.clave:
            await send('No hay nada para crear en ARCA con esa selección, o no pude armar la revisión. No se ingresó a ARCA.' if rev is not None else
                       'No pude armar la revisión de lo que se va a hacer. No se ingresó a ARCA.',reply_markup=self._back())
            return True
        cambios = self._cambios_revision(anterior, aut, registros) if anterior else ''
        pedidos = len(state.lote.elegidos) if state.modo=='lote' else 1
        detalle = (f'ARCA › Preparar › Portal IVA · {period}\nRevisión y autorización\n\n'
                   f'{cambios}'
                   f'Se va a crear el período en Portal IVA, si no existe, e importar los comprobantes de ARCA para '
                   f'{len(registros)} de {pedidos} contribuyentes:\n'
                   + '\n'.join(f"• {r.get('contribuyente')} · CUIT {r.get('cuit')} · {r.get('periodo')}" for r in registros)
                   + ('\n\nEl resto no se incluye: le falta completar la ficha o no tiene un acceso ARCA utilizable.' if pedidos>len(registros) else '')
                   + '\n\nNo se presenta ninguna declaración jurada.')
        aut['registros'] = registros
        aut['accion'] = f'Autorizar y crear en ARCA · {len(registros)}'
        partes = dividir(autorizacion_fiscal.mensaje(detalle,aut),3300)
        # El detalle largo va antes; el mensaje con la casilla y los botones es el último y es corto.
        if len(partes) > 1:
            for chunk in dividir(detalle):await send(chunk)
            aut['detalle'] = f'ARCA › Preparar › Portal IVA · {period}\nRevisión y autorización\n\nEl detalle de los {len(registros)} contribuyentes está en los mensajes anteriores.'
        else:
            aut['detalle'] = detalle
        state.stage='autorizar'; state.periodo=period; state.autorizacion=aut; state.created_at=time.monotonic()
        self.states[state.clave]=state
        await send(autorizacion_fiscal.mensaje(aut['detalle'],aut),reply_markup=autorizacion_fiscal.teclado(self.callback_prefix,state.nonce,aut,aut['accion']))
        return True

    @staticmethod
    def _cambios_revision(anterior, aut, registros):
        from plugins.platforms.telegram.iva_configuracion import resumen
        previos = {r['id_contribuyente']: r for r in anterior.get('registros', [])}
        cambios = []
        for r in registros:
            previo = previos.pop(r['id_contribuyente'], None)
            if previo is None:
                cambios.append(f"Ahora se incluye · {r['contribuyente']}")
            elif r.get('configuracion') != previo.get('configuracion'):
                detalle = resumen({'faltantes': [], 'valor': r['configuracion']})
                cambios.append(f"Cambió la configuración de IVA de {r['contribuyente']}.\n{detalle}")
            elif r.get('contribuyente') != previo.get('contribuyente'):
                cambios.append(f"Cambió el nombre registrado · {r['contribuyente']}")
        if previos:
            cambios.append(f"{len(previos)} de los clientes de la revisión anterior ya no se pueden incluir.")
        if aut['version'] != anterior['version']:
            cambios.append('Cambió el texto que vas a autorizar.')
        if not cambios:
            cambios.append('Se actualizó la información fiscal que se va a usar.')
        return 'Revisión actualizada. No se inició la preparación.\n' + '\n'.join(cambios) + '\n\n'

    async def callback(self, adapter, query, data: str, chat_id: Any, thread_id: Any, user_id: str) -> bool:
        parts = data.split(':')
        if len(parts)==3 and parts[0]==self.callback_prefix and parts[1] in ('am','au'):
            key = self._key(chat_id, thread_id, user_id)
            state = self.states.get(key)
            send = lambda text, reply_markup=None: adapter._bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
            if (not state or state.stage!='autorizar' or state.nonce!=parts[2] or not state.autorizacion
                    or time.monotonic()-state.created_at > _STATE_TTL_SECONDS):
                if state and state.stage=='autorizar' and state.nonce==parts[2]:
                    self.states.pop(key,None)
                await query.answer(autorizacion_fiscal.VENCIDA[:200], show_alert=True)
                return True
            aut = state.autorizacion
            if parts[1]=='am':
                aut['marcada'] = not aut['marcada']
                await query.answer('Casilla marcada' if aut['marcada'] else 'Casilla sin marcar')
                await query.edit_message_text(autorizacion_fiscal.mensaje(aut['detalle'],aut),
                    reply_markup=autorizacion_fiscal.teclado(self.callback_prefix,state.nonce,aut,aut['accion']))
                return True
            if not aut['marcada']:
                await autorizacion_fiscal.avisar_sin_marcar(query,send,aut)
                return True
            # Retirar el botón antes del primer await: dos clics no pueden tomar la misma aceptación.
            self.states.pop(key,None)
            await query.answer('Confirmación recibida')
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            # La base vuelve a calcular la huella: si algo cambió desde la revisión, no encola nada.
            return await ComarbDeduccionesFlow._encolar(self,adapter,chat_id,state,state.periodo,send)
        return await super().callback(adapter, query, data, chat_id, thread_id, user_id)

    async def text(self, adapter, msg) -> bool:
        user_id = str(getattr(msg.from_user, 'id', ''))
        state = self.states.get(self._key(msg.chat_id, getattr(msg, 'message_thread_id', None), user_id))
        if state is not None and state.stage=='autorizar' and time.monotonic()-state.created_at <= _STATE_TTL_SECONDS:
            await msg.reply_text('Marcá la casilla y tocá el botón de autorizar, o «Cancelar», en el mensaje anterior. No se cambió nada en ARCA.')
            return True
        return await super().text(adapter, msg)


class PrepararLoteEntregas:
    """Lo terminado de cada cliente, apenas termina: resumen y libros, revalidando el acceso."""

    def __init__(self, flow: PrepararLoteFlow) -> None:
        self.flow = flow

    async def poll(self, bot) -> None:
        rows = await asyncio.to_thread(self.flow._write,
            'SELECT row_to_json(e)::text FROM console.fn_portal_iva_preparar_entregas_telegram() e;')
        for row in rows:
            if not isinstance(row, dict):
                continue
            chat = int(row['telegram_id'])
            claimed = await asyncio.to_thread(self.flow._write,
                f"SELECT console.fn_portal_iva_preparar_entregada_telegram({int(row['id_lectura'])},{int(row['id_contribuyente'])})::text;")
            if claimed != [True] or (row.get('estado') == 'cancelada' and row.get('motivo') == CANCELADA_ANTES):
                continue
            head = f"{TITULO} · {row['nombre_legal']} · {row['periodo']}"
            if not row.get('autorizado'):
                await bot.send_message(chat_id=chat, text=f'{TITULO} · {row["periodo"]}: terminó, pero tu usuario ya no tiene acceso a ese contribuyente. No se entregó el resultado.')
                continue
            if row['estado'] != 'terminada':
                await bot.send_message(chat_id=chat, text=f"{head}\n{'Cancelada' if row['estado'] == 'cancelada' else 'No se completó'}. {row.get('motivo') or ''}".rstrip())
                continue
            archivos = [a for a in (row.get('archivos') or []) if isinstance(a, dict)]
            csv = [a for a in archivos if str(a.get('nombre', '')).lower().endswith('.csv')] or archivos
            # #192 (22/11/2026): se entrega un solo archivo, el Borrador IVA e IIBB, que llega aparte.
            # Los libros quedan como respaldo; sólo una corrida anterior al cambio trae libros sueltos.
            await bot.send_message(chat_id=chat, text=f'{head}\nPeríodo preparado en ARCA. ' + (
                'Te mando los libros; también quedan en Documentos.' if csv else
                'Ahora se arma el Borrador IVA e IIBB con los libros y te llega por acá.'))
            for a in csv:
                try:
                    path = archivo_guardado(None, self.flow.clients_root, a['ruta'], a.get('sha256'))
                    if path.stat().st_size > 45_000_000:
                        raise ValueError('archivo_grande')
                    with open(path, 'rb') as stream:
                        await bot.send_document(chat_id=chat, document=stream, filename=path.name, caption='También en Documentos')
                except Exception:
                    logger.warning('[PREPARAR-LOTE] libro no entregado; conservado en Documentos')
                    await bot.send_message(chat_id=chat, text=f"{a.get('nombre') or 'Un libro'} quedó en Documentos, pero no pude mandarlo por acá. Descargalo desde el panel.")

    async def run(self, adapter) -> None:
        while True:
            try:
                if adapter._bot is not None:
                    await self.poll(adapter._bot)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning('[PREPARAR-LOTE] entrega: diagnóstico técnico no disponible')
            await asyncio.sleep(5)
