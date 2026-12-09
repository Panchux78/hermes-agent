"""Entrada y entrega de consultas ARCA que comparten la cola del panel."""
import asyncio
import json
import logging
import re

from plugins.platforms.telegram.menu_buttons import menu_label
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from plugins.platforms.telegram.documentos_contabot import archivo_guardado
from plugins.platforms.telegram.fiscal_scope import FiscalScope, _literal
from plugins.platforms.telegram.panel_captcha_bridge import teclado_menu

log = logging.getLogger(__name__)
ACTIVOS = {'pendiente', 'consultando'}
TIPOS = {'ddjj_iva':'DDJJ de IVA','mis_retenciones':'Mis Retenciones',
         'mis_comprobantes':'Mis Comprobantes','arca_cuenta':'Consulta de cuenta ARCA','libros_iva':'Libros IVA presentados'}



def teclado(pedido, tipo):
    return InlineKeyboardMarkup([[InlineKeyboardButton(menu_label('✕', 'Cancelar'), callback_data=f'pi:cola:{tipo}:{pedido}')]])


def _call(flow, actor, pedido, accion, datos=None, *, tipo='ddjj_iva'):
    raw = _literal(json.dumps(datos or {}, ensure_ascii=False))
    if tipo not in TIPOS:
        raise ValueError('tipo_pedido_invalido')
    target = (f"fn_ddjj_iva_telegram_operar({int(actor)}" if tipo=='ddjj_iva' else
              f"fn_telegram_consulta_arca_operar({int(actor)},'{tipo}'")
    rows = flow._write_query(f"SELECT console.{target},{int(pedido)},'{accion}',{raw}::jsonb)::text;")
    return rows[0] if rows else None


async def submit(flow, adapter, message, state, key, selection):
    chat = message.chat_id
    if flow.states.get(key) is not state or str(chat) != str(state.user_id):
        return True
    actor = FiscalScope._telegram_id(state.user_id)
    binding = state.scope_item or {}
    try:
        desde, hasta = selection.months[0], selection.months[-1]
        if not all(re.fullmatch(r'[0-9]{4}-[0-9]{2}', fecha) for fecha in (desde, hasta)):
            raise ValueError('periodo_invalido')
        rows = await asyncio.to_thread(flow._write_query,
            f"SELECT console.fn_ddjj_iva_telegram_encolar({actor},{int(state.contributor_id)},"
            f"DATE '{desde}-01',DATE '{hasta}-01',{int(binding['access_id'])},{int(binding['representative_id'])})::text;")
        row = rows[0]
    except (RuntimeError, ValueError, TypeError, KeyError, IndexError):
        row = {'estado': 'error'}
    finally:
        if flow.states.get(key) is state:
            flow.states.pop(key)
    return await confirmar(flow,adapter,chat,actor,row,'ddjj_iva')


async def confirmar(flow, adapter, chat, actor, row, tipo, titulo=None):
    if row['estado'] != 'ok':
        text = {
            'duplicado':'Ya hay una consulta equivalente en curso para ese contribuyente.',
            'rechazado':'El pedido requiere acceso vigente y un período válido.',
        }.get(row['estado'], 'No pude confirmar el pedido. Revisá Operaciones antes de volver a pedirlo.')
        await flow._send(adapter, chat, text)
        return True
    pedido = int(row['id_pedido'])
    sent = await flow._send(adapter, chat, f'{titulo or TIPOS[tipo]} · Pedido #{pedido} en cola.',
                            reply_markup=teclado(pedido,tipo))
    await asyncio.to_thread(_call, flow, actor, pedido, 'mensaje', {'id': int(sent.message_id)}, tipo=tipo)
    return True


async def encolar_libros(flow, adapter, chat, state, contribuyentes, desde, hasta):
    if str(chat)!=str(state.user_id):
        return True
    actor = FiscalScope._telegram_id(state.user_id)
    try:
        ids = ','.join(str(int(cid)) for cid in contribuyentes)
        if not all(re.fullmatch(r'[0-9]{4}-[0-9]{2}', fecha) for fecha in (desde, hasta)):
            raise ValueError('periodo_invalido')
        rows = await asyncio.to_thread(flow._write_query,
            f"SELECT console.fn_libros_iva_telegram_encolar({actor},ARRAY[{ids}]::bigint[],"
            f"DATE '{desde}-01',DATE '{hasta}-01')::text;")
        row = rows[0]
    except (RuntimeError, ValueError, TypeError, KeyError, IndexError):
        row = {'estado':'error'}
    return await confirmar(flow,adapter,chat,actor,row,'libros_iva')


async def encolar_consulta(flow, adapter, chat, state, tipo, inicio, fin, opcion, forma, titulo=None):
    if tipo not in TIPOS or tipo=='ddjj_iva' or str(chat)!=str(state.user_id):
        return True
    actor = FiscalScope._telegram_id(state.user_id)
    binding = state.scope_item or {}
    try:
        desde = f'{_literal(inicio.isoformat())}::date' if inicio is not None else 'NULL'
        hasta = f'{_literal(fin.isoformat())}::date' if fin is not None else 'NULL'
        rows = await asyncio.to_thread(flow._write_query, 'SELECT console.fn_telegram_consulta_arca_encolar('
            f"{actor},'{tipo}',{int(state.contributor_id)},{int(binding['access_id'])},{int(binding['representative_id'])},"
            f"{desde},{hasta},{_literal(opcion)},{_literal(forma)})::text;")
        row = rows[0]
    except (RuntimeError, ValueError, TypeError, KeyError, IndexError):
        row = {'estado': 'error'}
    return await confirmar(flow,adapter,chat,actor,row,tipo,titulo)


async def cancelar(flow, query, chat, user, pedido, tipo):
    if str(chat) != str(user):
        await query.answer('La consulta se cancela en el chat privado.')
        return True
    try:
        row = await asyncio.to_thread(_call, flow, FiscalScope._telegram_id(user), pedido, 'cancelar', tipo=tipo)
    except RuntimeError:
        row = None
    await query.answer('Solicité cancelar el pedido.' if row else 'El pedido ya terminó o no está disponible.')
    return True


async def respuesta_captcha(flow, message):
    reply = getattr(message, 'reply_to_message', None)
    if reply is None or str(message.chat_id) != str(message.from_user.id):
        return False
    solution = (message.text or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9]{4,20}', solution):
        return False
    actor = FiscalScope._telegram_id(message.from_user.id)
    token = _literal(solution)
    try:
        msg = int(reply.message_id)
        rows = await asyncio.to_thread(flow._write_query,
            "SELECT jsonb_build_object('ok',"
            f'console.fn_ddjj_iva_telegram_responder({actor},{msg},{token}) OR '
            f'console.fn_telegram_consulta_arca_responder({actor},{msg},{token}))::text;')
    except RuntimeError:
        return False
    if not rows or not rows[0]['ok']:
        return False
    await message.reply_text('CAPTCHA recibido. La consulta continúa.', reply_markup=teclado_menu())
    return True


async def actualizar(flow, adapter, actor, pedido, tipo):
    if tipo == 'vep_mes':
        async def aviso(accion):
            query = f"SELECT console.fn_vep_mes_aviso({int(actor)},{int(pedido)},'{accion}')::text"
            rows = await asyncio.to_thread(flow._write_query, query)
            return rows[0] if rows else None

        claimed = await aviso('reclamar')
        if claimed:
            try:
                abrir = InlineKeyboardMarkup([[InlineKeyboardButton('Ver lista', callback_data=f'vm:ver:{pedido}:0')]])
                await flow._send(adapter, actor, f"VEP del mes · {claimed['mes']} · Consulta #{pedido} terminada.", reply_markup=abrir)
            except Exception:
                await aviso('error')
                raise
            await aviso('enviada')
        return
    async def estado(accion, data=None):
        return await asyncio.to_thread(_call, flow, actor, pedido, accion, data, tipo=tipo)

    row = await estado('estado')
    if row is None:
        return
    text = f"{row.get('titulo',TIPOS[tipo])} · Pedido #{pedido}\n{row['progreso']}"
    active = row['estado'] in ACTIVOS
    if row['mensaje_id']:
        try:
            await adapter._bot.edit_message_text(chat_id=actor, message_id=row['mensaje_id'], text=text,
                reply_markup=teclado(pedido,tipo) if active else None)
        except BadRequest as exc:
            if 'message is not modified' not in str(exc).lower() and active:
                raise
        await estado('mostrado', {'progreso': row['progreso']})
    if active:
        if image := row.get('captcha'):
            data = bytes.fromhex(image)
            if not data.startswith(b'\x89PNG\r\n\x1a\n') or len(data) > 1_048_576:
                raise ValueError('imagen_captcha_invalida')
            sent = await adapter._bot.send_photo(chat_id=actor, photo=data,
                caption=f'ARCA solicita el CAPTCHA del pedido #{pedido}. Respondé a esta imagen.',
                reply_markup=ForceReply(selective=True))
            await estado('captcha_enviado', {'id': int(sent.message_id), 'nonce': row['nonce']})
        return
    claimed = await estado('reclamar')
    if not claimed:
        return
    try:
        def archivos(item):
            if 'archivos' in item:
                return item['archivos']
            return [item['archivo']] if item.get('archivo') else []

        pesados = 0
        for archivo in archivos(claimed):
            path = archivo_guardado(None, flow.clients_root, archivo['ruta'], archivo['sha256'])
            vigente = await estado('estado')
            if path.stat().st_size > 45_000_000:
                pesados += 1
                continue
            if not vigente or archivo not in archivos(vigente):
                raise RuntimeError('alcance_entrega_cambio')
            sent = await adapter.send_document(chat_id=str(actor), file_path=str(path),
                file_name=archivo['nombre'], caption=text[:1000])
            if not sent.success:
                raise RuntimeError('entrega_arca_no_confirmada')
        if pesados:
            await flow._send(adapter, actor, f'{pesados} archivos superan el límite de Telegram y quedaron en Documentos.')
        if not archivos(claimed) and not row['mensaje_id']:
            await flow._send(adapter, actor, text)
        await estado('enviada')
    except Exception:
        await estado('error')
        raise


async def entregas(flow, adapter):
    while True:
        try:
            rows = await asyncio.to_thread(flow._write_query,
                "SELECT row_to_json(x)::text FROM (SELECT actor,'ddjj_iva'::text tipo,id_pedido pedido "
                'FROM console.fn_ddjj_iva_telegram_actualizaciones() UNION ALL '
                'SELECT actor,tipo,pedido FROM console.fn_telegram_consulta_arca_pendientes()) x;')
            for row in rows:
                try:
                    await actualizar(flow, adapter, int(row['actor']), int(row['pedido']), row['tipo'])
                except Exception as exc:
                    log.warning('Pedido ARCA sin actualización, clase=%s', type(exc).__name__)
        except Exception as exc:
            log.warning('Cola ARCA no disponible, clase=%s', type(exc).__name__)
        await asyncio.sleep(3)
