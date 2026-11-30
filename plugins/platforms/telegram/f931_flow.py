"""Selección y entrega privada de los pedidos durables de F.931."""
import asyncio
import logging

from plugins.platforms.telegram.documentos_contabot import archivo_guardado
from plugins.platforms.telegram.fiscal_scope import FiscalScope
from plugins.platforms.telegram.period_input import propose_period, sender

log = logging.getLogger(__name__)


async def receive_period(flow, adapter, message, state, key):
    chat = message.chat_id
    await propose_period(state, 'f931', message.text, prefix='pi', send=sender(adapter, chat),
                         submit=lambda selection: submit(flow, adapter, chat, state, key, selection))
    return True


async def submit(flow, adapter, chat, state, key, selection):
    if flow.states.get(key) is not state or str(chat) != str(state.user_id):
        return
    actor = FiscalScope._telegram_id(state.user_id)
    ids = ','.join(str(int(c['id'])) for c in state.selected_clients)
    dates = ','.join(f"DATE '{m}-01'" for m in selection.months)
    try:
        rows = await asyncio.to_thread(flow._write_query,
            f"SELECT console.fn_f931_telegram_encolar({actor},ARRAY[{ids}]::bigint[],ARRAY[{dates}]::date[])::text;")
        reply = rows[0]['estado']
    except (KeyError, IndexError, TypeError, RuntimeError):
        reply = 'error'
    finally:
        flow.states.pop(key, None)
    if reply == 'ok':
        text = f"{len(rows[0]['pedidos'])} pedidos agregados a la cola. Te aviso cuando terminen."
    else:
        text = {
            'duplicado': 'Ya hay una consulta de F.931 para un contribuyente y ese rango de períodos.',
            'rechazado': 'Revisá el acceso ARCA de los contribuyentes seleccionados.',
        }.get(reply, 'No pude confirmar el pedido. Revisá la cola en el panel.')
    await flow._send(adapter, chat, text)


async def delivery(flow, adapter, actor, pedido):
    async def estado(accion, mensaje=None):
        sentencia = f"SELECT console.fn_f931_telegram_entregar({actor},{pedido},'{accion}',{mensaje or 'NULL'})::text;"
        rows = await asyncio.to_thread(flow._write_query, sentencia)
        return rows[0] if rows else None

    row = await estado('reclamar')
    if not row:
        return
    try:
        texto = f"F.931 · Cargas sociales · {row['nombre']}\n{row['progreso']}"
        if row['estado'] in ('terminada','incompleta'):
            archivo = row['archivo']
            path = archivo_guardado(None, flow.clients_root, archivo['ruta'], archivo['sha256'])
            vigente = await estado('estado')
            if not vigente or vigente.get('archivo') != archivo:
                return
            enviado = await adapter.send_document(chat_id=str(actor), file_path=str(path),
                                                  file_name=archivo['nombre'], caption=texto[:1000])
            if not enviado.success:
                raise RuntimeError('f931_entrega_no_confirmada')
        else:
            enviado = await flow._send(adapter, actor, texto)
        mensaje = int(enviado.message_id)
        if mensaje <= 0:
            raise RuntimeError('f931_entrega_no_confirmada')
        await estado('enviada', mensaje)
    except Exception as exc:
        log.warning('F.931: entrega no confirmada, clase=%s', type(exc).__name__)
        await estado('error')


async def deliveries(flow, adapter):
    while True:
        try:
            rows = await asyncio.to_thread(flow._write_query, 'SELECT row_to_json(e)::text FROM console.fn_f931_telegram_entregas() e;')
            for row in rows:
                await delivery(flow, adapter, int(row['actor']), int(row['id_pedido']))
        except Exception as exc:
            log.warning('F.931: cola de entregas no disponible, clase=%s', type(exc).__name__)
        await asyncio.sleep(3)
