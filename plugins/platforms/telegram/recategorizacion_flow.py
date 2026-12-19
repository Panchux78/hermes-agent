"""#341 · ARCA › Preparar › Recategorización de Monotributo por Telegram.

Mismo selector de contribuyentes que las otras funciones de lote (#243: Lote compartido, `rm:lote`), misma cola,
alcance y papel que el panel (console.fn_recategorizacion_*, migración 0229). Sólo por privado. No presenta ni
recategoriza ante ARCA: prepara el papel de trabajo y lo entrega a quien lo pidió, si sigue alcanzando a todos los
contribuyentes del libro.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from datetime import date
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from plugins.platforms.telegram.comarb_deducciones_flow import (ComarbDeduccionesFlow, FiscalScope, RECHAZOS, State,
                                                                _STATE_TTL_SECONDS)
from plugins.platforms.telegram.contributor_selector import MAXIMO, PICK_AT_LEAST_ONE, Lote, selection_command
from plugins.platforms.telegram.documentos_contabot import archivo_guardado
from plugins.platforms.telegram.fiscal_scope import _literal
from plugins.platforms.telegram.menu_buttons import menu_label
from plugins.platforms.telegram.telegram_media_retry import request_may_have_delivered

log = logging.getLogger(__name__)
TITULO = 'Recategorización de Monotributo'
MESES = ('enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio', 'agosto', 'septiembre', 'octubre',
         'noviembre', 'diciembre')
LIMITE_TELEGRAM = 45_000_000
OPERAR = frozenset({'estado', 'mensaje', 'mostrado', 'reclamar', 'parte', 'cerrar', 'cancelar'})
RUTA_PANEL = 'Panel › Operaciones › Recategorización de Monotributo'
MOTIVOS = {
    'no_elegible': 'Alguno de los contribuyentes ya no está a tu alcance o dejó de ser monotributista con acceso ARCA.',
    'sin_elegibles': 'No hay monotributistas con acceso ARCA verificado a tu alcance.',
    'varios_estudios': 'Elegí contribuyentes de un mismo estudio.',
    'vuelta_o_seleccion_invalida': 'Esa recategorización todavía no cerró o la selección no es válida.',
    'actor': 'Tu usuario de Telegram no está vinculado a ContaBot.',
}


def vueltas_cerradas(hoy: date | None = None, cantidad: int = 4) -> list[tuple[str, str]]:
    """Las mismas que el panel: enero mira ene–dic del año anterior; julio, jul–jun. Sólo con la ventana cerrada."""
    hoy = hoy or date.today()
    out = []
    for y in range(hoy.year + 1, 2020, -1):
        for m in (7, 1):
            corte = date(y - 1, 12, 31) if m == 1 else date(y, 6, 30)
            if corte >= hoy or len(out) >= cantidad:
                continue
            out.append((f'{y}-{m:02d}', f'{MESES[m - 1].capitalize()} {y} · rige desde {MESES[m]}'))
    return out


def _cancelar_pedido(pedido: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(menu_label('✕', 'Cancelar'), callback_data=f'rm:c:{int(pedido)}')]])


class RecategorizacionFlow(ComarbDeduccionesFlow):
    callback_prefix = 'rm'
    title = TITULO
    organismo = 'ARCA'
    back_page = 'om:arca_preparar'
    cartera_en_selector = False   # «todos» = Marcar todos + Listo, con el teclado común sin retoques (#243)
    rechazos = RECHAZOS

    def _lote_titulo(self) -> str:
        return ('ARCA › Preparar › Recategorización de Monotributo\nContribuyentes\n'
                'Prepara el papel de trabajo con lo que hay en Mis Comprobantes y consulta a ARCA sólo lo que falta. '
                'No presenta ni recategoriza. Sólo aparecen los monotributistas con acceso ARCA verificado.')

    def _lista_sql(self, actor: int) -> str:
        return f'SELECT console.fn_recategorizacion_elegibles_telegram({int(actor)})::text;'

    async def _abrir_lote(self, adapter, query, chat_id, key, user_id, nonce):
        actor = FiscalScope._telegram_id(user_id)
        try:
            rows = await asyncio.to_thread(self._query, self._lista_sql(actor))
            lista = rows[0] if len(rows) == 1 and isinstance(rows[0], list) else None
            if lista is None:
                raise ValueError('lista_no_verificada')
            # La cartera entera entra en un pedido «todos» (la base la recalcula): sin el tope de 200 del selector.
            lote = Lote.desde_filas(nonce, [
                {'id': e['id_contribuyente'], 'nombre': e['nombre'], 'cuit': e.get('cuit')} for e in lista],
                maximo=max(MAXIMO, len(lista)))
        except Exception:
            await query.answer('No disponible')
            await adapter._bot.send_message(chat_id=chat_id, text='No pude leer tus monotributistas en la base. No se consultó ARCA.')
            return True
        await query.answer()
        if not lote.items:
            await adapter._bot.send_message(chat_id=chat_id, text=MOTIVOS['sin_elegibles'] + ' No se consultó ARCA.',
                                            reply_markup=self._back())
            return True
        self.states[key] = State(user_id, nonce, 'lote', 'lote', lote=lote)
        await adapter._bot.send_message(chat_id=chat_id, text=lote.texto(self._lote_titulo()),
                                        reply_markup=lote.teclado(self.callback_prefix, cartera=self.cartera_en_selector))
        return True

    @staticmethod
    def _vigente(state, nonce, etapa) -> bool:
        return (state is not None and state.stage == etapa and state.nonce == nonce
                and time.monotonic() - state.created_at <= _STATE_TTL_SECONDS)

    @staticmethod
    def _elegidos(state) -> list[dict[str, Any]]:
        return [state.contributor] if state.modo == 'uno' else state.lote.elegidos

    async def _pedir_vuelta(self, adapter, chat_id, state, modo):
        state.stage, state.modo, state.offer = 'vuelta', modo, None
        state.nonce = secrets.token_hex(5)
        state.created_at = time.monotonic()
        elegidos = self._elegidos(state)
        nombres = ', '.join(i['nombre'] for i in elegidos[:5]) + (' y otros' if len(elegidos) > 5 else '')
        quien = f'{len(elegidos)} contribuyente{"s" if len(elegidos) != 1 else ""}: {nombres}.'
        filas = [[InlineKeyboardButton(texto, callback_data=f'rm:v:{state.nonce}:{valor}')] for valor, texto in vueltas_cerradas()]
        filas.append([InlineKeyboardButton(menu_label('✕', 'Cancelar'), callback_data=f'rm:cancel:{state.nonce}')])
        await adapter._bot.send_message(chat_id=chat_id, text=f'{quien}\nElegí la recategorización.',
                                        reply_markup=InlineKeyboardMarkup(filas))
        return True

    async def _chosen_contributor(self, adapter, chat_id, state, item):
        # «Un contribuyente» (botón anterior rm:uno): mismo buscador común; la base revalida que sea monotributista.
        state.contributor = item
        await self._pedir_vuelta(adapter, chat_id, state, 'uno')

    async def _encolar_vuelta(self, adapter, query, chat_id, key, state, vuelta):
        self.states.pop(key, None)   # antes del primer await: dos toques no encolan dos veces
        await query.answer('Encolando')
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        actor = FiscalScope._telegram_id(state.user_id)
        elegidos = [int(i['id']) for i in self._elegidos(state)]
        # «Marcar todos» + Listo es «Todos los monotributistas»: el mismo pedido que «Todos» del panel (la base
        # recalcula la cartera al encolar) y, si ya hay uno activo, se sigue ése.
        todos = state.modo == 'lote' and len(state.lote.elegibles) > 1 and (
            state.lote.todos or {int(i['id']) for i in state.lote.elegibles} == set(elegidos))
        seleccion = 'todos' if todos else 'uno' if len(elegidos) == 1 else 'seleccion'
        ids = 'NULL::bigint[]' if todos else f"ARRAY[{','.join(map(str, elegidos))}]::bigint[]"
        try:
            rows = await asyncio.to_thread(self._write, f"SELECT console.fn_recategorizacion_encolar_telegram({actor},"
                                                        f"'{vuelta}','{seleccion}',{ids})::text;")
            fila = rows[0] if len(rows) == 1 and isinstance(rows[0], dict) else {}
        except Exception:
            fila = {}
        if fila.get('estado') not in ('ok', 'existente'):
            texto = MOTIVOS.get(fila.get('motivo'), 'No pude registrar el pedido. Revisá Operaciones antes de volver a pedirlo.')
            await adapter._bot.send_message(chat_id=chat_id, text=f'{texto} No se consultó ARCA.', reply_markup=self._back())
            return True
        pedido = int(fila['id_pedido'])
        previo = ' Ya estaba en curso: seguís ese pedido.' if fila['estado'] == 'existente' else ''
        enviado = await adapter._bot.send_message(chat_id=chat_id, reply_markup=_cancelar_pedido(pedido),
                                                  text=f'{TITULO} · {vuelta} · Pedido #{pedido} en espera.{previo}')
        try:
            await asyncio.to_thread(_operar, self, actor, pedido, 'mensaje', {'id': int(enviado.message_id)})
        except Exception:
            log.warning('Recategorización sin mensaje vinculado, pedido=%s', pedido)
        return True

    async def callback(self, adapter, query, data: str, chat_id: Any, thread_id: Any, user_id: str) -> bool:
        if str(chat_id) != str(user_id):
            await query.answer('La recategorización se pide en el chat privado con el bot.')
            return True
        partes = data.split(':')
        key = self._key(chat_id, thread_id, user_id)
        state = self.states.get(key)
        if len(partes) == 3 and partes[1] == 'c' and partes[2].isdigit():
            try:
                fila = await asyncio.to_thread(_operar, self, FiscalScope._telegram_id(user_id), int(partes[2]), 'cancelar')
            except Exception:
                fila = None
            await query.answer('Solicité cancelar el pedido.' if fila and fila.get('estado') == 'ok'
                               else 'El pedido ya terminó o no está disponible.')
            return True
        if len(partes) == 3 and partes[1] == 'lc':
            if not self._vigente(state, partes[2], 'lote'):
                await query.answer('Esa lista ya no está vigente. Volvé a empezar desde el menú.')
                return True
            if not state.lote.elegidos:
                await query.answer(PICK_AT_LEAST_ONE)
                return True
            await query.answer()
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            return await self._pedir_vuelta(adapter, chat_id, state, 'lote')
        if len(partes) == 4 and partes[1] == 'v':
            if not self._vigente(state, partes[2], 'vuelta') or partes[3] not in dict(vueltas_cerradas()):
                await query.answer('Esa elección ya no está vigente. Volvé a empezar desde el menú.')
                return True
            return await self._encolar_vuelta(adapter, query, chat_id, key, state, partes[3])
        if len(partes) > 1 and partes[1] in ('stop', 'cc', 'cartera'):
            await query.answer('Esa opción ya no está vigente. Volvé a empezar desde el menú.')
            return True
        return await super().callback(adapter, query, data, chat_id, thread_id, user_id)

    async def text(self, adapter, msg) -> bool:
        state = self.states.get(self._key(msg.chat_id, getattr(msg, 'message_thread_id', None), str(msg.from_user.id)))
        if state is not None and state.stage == 'lote' and selection_command(msg.text) == 'listo':
            if not state.lote.elegidos:
                await msg.reply_text(PICK_AT_LEAST_ONE)
                return True
            return await self._pedir_vuelta(adapter, msg.chat_id, state, 'lote')
        if state is not None and state.stage == 'vuelta':
            await msg.reply_text('Elegí la recategorización con los botones del mensaje anterior, o «Cancelar». No se consultó ARCA.')
            return True
        return await super().text(adapter, msg)


def _operar(flow, actor, pedido, accion, datos=None):
    if accion not in OPERAR:
        raise ValueError('accion_invalida')
    rows = flow._write(f"SELECT console.fn_recategorizacion_telegram_operar({int(actor)},{int(pedido)},'{accion}',"
                       f"{_literal(json.dumps(datos or {}, ensure_ascii=False))}::jsonb)::text;")
    return rows[0] if rows and isinstance(rows[0], dict) else None


def _resultado_envio(enviado) -> str:
    """enviada | incierta (pudo haber llegado: no se reenvía) | rechazada (se reintenta)."""
    raw = getattr(enviado, 'raw_response', None) or {}
    if isinstance(raw, dict) and (raw.get('ambiguous') or raw.get('delivery_uncertain')):
        return 'incierta'
    return 'enviada' if getattr(enviado, 'success', False) else 'rechazada'


def _vencido(respuesta) -> bool:
    """Otro seguidor retomó la entrega (dictamen 3702): éste no envía, no cierra y no avisa."""
    return isinstance(respuesta, dict) and respuesta.get('reclamo') == 'vencido'


def _aviso(pedido: int, entrega: str, partes: int, inciertas: int = 0) -> str | None:
    if entrega == 'error' and inciertas:
        return (f'Pedido #{pedido}: no pude entregarte todos los papeles por Telegram y no pude confirmar si '
                f'{"alguno llegó" if inciertas > 1 else "uno llegó"}. Están en {RUTA_PANEL} (pedido #{pedido}).')
    if entrega == 'incierta':
        return (f'Pedido #{pedido}: no pude confirmar que te llegaron todos los papeles. Si falta alguno, '
                f'está en {RUTA_PANEL} (pedido #{pedido}).')
    if entrega == 'error':
        return (f'Pedido #{pedido}: no pude entregarte el papel por Telegram. Está en {RUTA_PANEL} (pedido #{pedido}).'
                if partes else f'Pedido #{pedido}: el papel incluye contribuyentes que ya no están a tu alcance y no se entrega.')
    return None


async def actualizar(flow, adapter, actor, pedido):
    """Avance en el mensaje del pedido y, al terminar, el papel por privado parte por parte a quien lo sigue.

    Cada parte queda registrada en la base: una confirmada no se reenvía, una rechazada se reintenta (hasta tres
    intentos), una dudosa no se repite y se avisa. Si el proceso cae a mitad, la base vuelve a ofrecer la entrega."""
    async def operar(accion, datos=None):
        return await asyncio.to_thread(_operar, flow, actor, pedido, accion, datos)

    fila = await operar('estado')
    if fila is None:
        return
    texto = f"{fila['titulo']} · Pedido #{pedido}\n{fila['progreso'] or 'En espera.'}"
    if fila.get('mensaje_id'):
        try:
            await adapter._bot.edit_message_text(chat_id=actor, message_id=fila['mensaje_id'], text=texto[:4000],
                                                 reply_markup=_cancelar_pedido(pedido) if fila.get('cancelable') else None)
        except BadRequest as exc:
            if 'message is not modified' not in str(exc).lower() and fila['activo']:
                raise
        await operar('mostrado', {'progreso': fila['progreso']})
    if fila['activo']:
        return
    reclamado = await operar('reclamar')
    if not reclamado:
        return
    if reclamado.get('entrega') == 'error':          # agotó los intentos: aviso y fin
        await adapter._bot.send_message(chat_id=actor, text=_aviso(pedido, 'error', 1, int(reclamado.get('inciertas') or 0)))
        return
    # Las partes y el cierre llevan el número de este reclamo: si otro seguidor lo retomó, la base los rechaza.
    intento = reclamado.get('intento')

    async def parte(archivo, resultado):
        return await operar('parte', {'archivo': archivo, 'resultado': resultado, 'intento': intento})
    pesados = 0
    for archivo in reclamado['archivos']:
        if archivo['entrega'] in ('enviada', 'incierta', 'en_panel'):
            continue
        # El alcance se revalida antes de cada parte: si cambió, esa parte no sale.
        vigente = await operar('estado')
        clave = (archivo['nombre'], archivo['sha256'], archivo['ruta'])
        if not vigente or clave not in {(a['nombre'], a['sha256'], a['ruta']) for a in vigente['archivos']}:
            continue
        try:
            path = archivo_guardado(None, flow.clients_root, archivo['ruta'], archivo['sha256'])
        except Exception as exc:
            log.warning('Recategorización: papel no disponible, pedido=%s clase=%s', pedido, type(exc).__name__)
            if _vencido(await parte(archivo['nombre'], 'rechazada')):
                return
            continue
        if path.stat().st_size > LIMITE_TELEGRAM:
            pesados += 1
            if _vencido(await parte(archivo['nombre'], 'en_panel')):
                return
            continue
        titulo = texto if archivo.get('partes', 1) == 1 else f"{texto}\nParte {archivo['parte']} de {archivo['partes']}"
        # Intención anotada antes de mandar (dictamen 3652): si el proceso se corta entre el envío y el registro del
        # resultado, la base la toma como incierta al reclamar y no la reenvía. Sin la anotación, no sale.
        autorizada = await parte(archivo['nombre'], 'saliendo')
        if _vencido(autorizada):
            return
        if not autorizada:
            continue
        try:
            resultado = _resultado_envio(await adapter.send_document(
                chat_id=str(actor), file_path=str(path), file_name=archivo['nombre'], caption=titulo[:1000]))
        except Exception as exc:
            resultado = 'incierta' if request_may_have_delivered(exc) else 'rechazada'
        if _vencido(await parte(archivo['nombre'], resultado)):
            return                                    # la base ya la dio por incierta al retomar
    if pesados:
        await adapter._bot.send_message(chat_id=actor, text=f'Pedido #{pedido}: {pesados} papel{"es superan" if pesados > 1 else " supera"} '
                                                            f'el límite de Telegram: está{"n" if pesados > 1 else ""} en {RUTA_PANEL}.')
    cierre = await operar('cerrar', {'intento': intento})
    if cierre is None or _vencido(cierre):
        return
    if not reclamado['archivos'] and not fila.get('mensaje_id') and cierre.get('entrega') == 'enviada':
        await adapter._bot.send_message(chat_id=actor, text=texto[:4000])
    aviso = _aviso(pedido, cierre.get('entrega', 'error'), len(reclamado['archivos']))
    if aviso:
        await adapter._bot.send_message(chat_id=actor, text=aviso)


async def entregas(flow, adapter):
    """Seguidor de la cola, con su propia tarea: avance y entrega privada."""
    while True:
        try:
            rows = await asyncio.to_thread(flow._write, 'SELECT row_to_json(x)::text FROM '
                                                        'console.fn_recategorizacion_telegram_pendientes() x;')
            for row in rows:
                try:
                    await actualizar(flow, adapter, int(row['actor']), int(row['pedido']))
                except Exception as exc:
                    log.warning('Recategorización sin actualización, clase=%s', type(exc).__name__)
        except Exception as exc:
            log.warning('Cola de recategorización no disponible, clase=%s', type(exc).__name__)
        await asyncio.sleep(3)
