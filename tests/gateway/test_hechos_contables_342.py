"""Botonera PTB y procedencia nativa con clientes sintéticos, sin servicio Telegram."""
import asyncio
import re
from base64 import b64decode
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from plugins.platforms.telegram import execution_origin
from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.hechos_contables_flow import HechosContablesFlow, _consultar

ACTOR = 901000342
LLAVE = '67118122-66d1-45a4-96b1-9717957bd15a'
RESULTADO = {
    'estado': 'parcial', 'corte': '2026-09-30', 'cobertura': [
        dict(contribuyente='Cliente de ensayo', periodo='09/2026', incluidos=1, excluidos=0,
             conflictos=0, pendientes=1, motivos=['No se encontró el libro de compras guardado.'])
    ],
}


def _leer(sql):
    if 'fn_actor_telegram_vinculado' in sql:
        return [{'linked': True}]
    if 'fn_actor_telegram_permiso' in sql:
        return [{'allowed': True}]
    assert 'fn_contabilidad_telegram_cartera' in sql
    return [dict(id=411, nombre='Cliente de ensayo', cuit='20000000001', asignado=True)]


def _boton(markup, prefijo):
    return next(b.callback_data for fila in markup.inline_keyboard for b in fila if b.callback_data.startswith(prefijo))


def test_botonera_nativa_conserva_persona_periodo_y_rechaza_repeticion(monkeypatch):
    from plugins.platforms.telegram import lunix_origin
    monkeypatch.setattr(lunix_origin, 'claim', lambda *_: False)
    escrituras = []
    tareas = []

    def emitir(sql):
        escrituras.append((sql, execution_origin.environment({})))
        return [{'ticket': LLAVE}]

    def consultar(origen, ticket):
        tareas.append((origen, ticket))
        return RESULTADO

    flow = HechosContablesFlow(NS(_query=_leer, _write_query=emitir), consultar=consultar)
    adapter = object.__new__(TelegramAdapter)
    adapter._bot = NS(send_message=AsyncMock())
    adapter._hechos_contables_flow = flow
    adapter._accept_update = Mock()
    adapter._callback_authorized = AsyncMock(return_value=True)
    entrada = execution_origin.incoming(adapter._handle_callback_query)

    def mensaje(texto=None, chat=ACTOR, thread=None):
        return NS(from_user=NS(id=ACTOR), chat_id=chat, text=texto, message_thread_id=thread, message_id=21)

    async def tocar(data, numero, chat=ACTOR, tipo='private', thread=None):
        msg = mensaje(chat=chat, thread=thread)
        query = NS(data=data, from_user=msg.from_user, message=msg, answer=AsyncMock(),
                   edit_message_text=AsyncMock())
        adapter._callback_ctx = Mock(return_value=dict(chat_id=chat, chat_type=tipo, thread_id=thread))
        await entrada(NS(update_id=numero, callback_query=query, effective_message=msg,
                         effective_chat=NS(id=chat)), None)
        return query

    def teclado():
        return adapter._bot.send_message.await_args.kwargs['reply_markup']

    async def caso():
        assert _boton(TelegramAdapter._menu_panel_keyboard('main'), 'om:contabilidad')
        inicio = _boton(TelegramAdapter._menu_panel_keyboard('contabilidad'), 'hc:start')
        await tocar(inicio, 1, chat=-20, tipo='group')
        await tocar(inicio, 2, thread=2)
        adapter._bot.send_message.assert_not_awaited()
        await tocar(inicio, 3)
        anterior = _boton(teclado(), 'hc:lt:')
        assert await flow.text(adapter, mensaje('Cliente de ensayo'))
        vencido = await tocar(anterior, 4)
        assert 'ya no está vigente' in vencido.answer.await_args.args[0]
        vencido.edit_message_text.assert_not_awaited()
        edicion = await tocar(_boton(teclado(), 'hc:lt:'), 5)
        listo = _boton(edicion.edit_message_text.await_args.kwargs['reply_markup'], 'hc:lc:')
        await tocar(listo, 6)
        assert await flow.text(adapter, mensaje('09/2026'))
        await tocar(_boton(teclado(), 'hc:otra:'), 7)
        assert await flow.text(adapter, mensaje('31/08/2026'))
        assert 'fecha de corte válida' in adapter._bot.send_message.await_args.kwargs['text']
        assert await flow.text(adapter, mensaje('30/09/2026'))
        libros = _boton(teclado(), 'hc:ambos:')
        await tocar(libros, 19)
        await tocar(libros, 20)
        assert len(escrituras) == 1
        sql, env = escrituras[0]
        assert f'({ACTOR},ARRAY[411]' in sql
        assert [b64decode(valor).decode() for valor in re.findall(r"decode\('([^']+)'", sql)] == [
            '2026-09', '2026-09', '2026-09-30', 'compras', 'ventas']
        assert env['CONTABOT_ORIGEN_ENTRADA'] == 'update:19/callback'
        assert env['CONTABOT_ORIGEN_CANAL'] == 'telegram'
        assert env['CONTABOT_ORIGEN_ACTOR'] == str(ACTOR)
        assert tareas == [('http://127.0.0.1:8000', LLAVE)]
        respuesta = adapter._bot.send_message.await_args.kwargs['text']
        assert 'Cliente de ensayo' in respuesta and '1 incluidos' in respuesta and '1 pendientes' in respuesta
        assert 'compras guardado' in respuesta and LLAVE not in respuesta

    asyncio.run(caso())


def test_denegacion_no_carga_cartera_ni_emite_boleto():
    def rechazar(sql):
        if 'fn_actor_telegram_vinculado' in sql:
            return [{'linked': True}]
        assert 'fn_actor_telegram_permiso' in sql
        return [{'allowed': False}]

    db = NS(_query=rechazar, _write_query=Mock())
    flow = HechosContablesFlow(db)
    adapter = NS(_bot=NS(send_message=AsyncMock()))
    query = NS(from_user=NS(id=ACTOR), answer=AsyncMock(), message=NS(message_thread_id=None))
    asyncio.run(flow.callback(adapter, query, 'hc:start', dict(chat_id=ACTOR, chat_type='private')))
    assert 'no tiene permiso' in adapter._bot.send_message.await_args.kwargs['text']
    assert not flow.states
    db._write_query.assert_not_called()


@pytest.mark.parametrize('origen', ['https://127.0.0.1:8000', 'http://192.0.2.10:8000', 'http://127.0.0.1:8000/otra'])
def test_transporte_no_envia_boleto_fuera_de_ruta(origen):
    with pytest.raises(ValueError, match='origen_contabilidad_invalido'):
        _consultar(origen, str(UUID(LLAVE)))


def test_libros_contables_confirman_una_vez_y_solo_descargan_archivos_ofrecidos():
    from time import monotonic
    from plugins.platforms.telegram.hechos_contables_flow import Seleccion

    bot = NS(send_message=AsyncMock(), send_document=AsyncMock())
    adapter = NS(_bot=bot)
    requests = []

    def emitir(sql):
        requests.append(sql)
        return [{'ticket': LLAVE}]

    def consultar(origen, ticket, **kwargs):
        assert origen == 'http://127.0.0.1:8000' and ticket == LLAVE
        assert kwargs['asientos']
        if kwargs['documento']:
            return {'datos': b'PKxlsx-sintetico', 'nombre': 'diario.xlsx'}
        if kwargs['modo']:
            return {'oferta': LLAVE, 'asientos': 1, 'pendientes': 0, 'excluidos': 0}
        return {'archivos': [{'contribuyente': 'Cliente de ensayo', 'tipo': 'diario', 'id_archivo': 23}]}

    flow = HechosContablesFlow(NS(_write_query=emitir), consultar=consultar)
    flow._ticket_lectura = lambda *args: [{'ticket': LLAVE}]
    state = Seleccion('ensayo', monotonic(), stage='revisados', libros=('ventas',))
    flow.states[(str(ACTOR), '', str(ACTOR))] = state

    async def tocar(accion, actor=ACTOR):
        query = NS(from_user=NS(id=actor), message=NS(message_thread_id=None), answer=AsyncMock())
        await flow.callback(adapter, query, f'hc:{accion}:ensayo', {'chat_id': ACTOR, 'chat_type': 'private'})

    async def caso():
        await tocar('libros')
        await tocar('B')
        assert state.oferta == LLAVE and not requests
        await tocar('generar', ACTOR + 1)
        assert not requests
        await tocar('generar')
        await tocar('generar')
        assert len(requests) == 1
        await tocar('d99')
        assert len(requests) == 1
        await tocar('d0')
        assert len(requests) == 2 and ',23)' in requests[-1]
        bot.send_document.assert_awaited_once_with(
            chat_id=ACTOR, document=b'PKxlsx-sintetico', filename='diario.xlsx')

    asyncio.run(caso())


def test_la_previa_ofrece_buscar_lo_que_falta_con_las_consultas_del_menu():
    from time import monotonic
    from plugins.platforms.telegram.hechos_contables_flow import Seleccion
    from plugins.platforms.telegram import menu_buttons

    bot = NS(send_message=AsyncMock())
    falta = lambda fuente, *meses: {'cliente_nombre': 'Cliente de ensayo', 'fuente': fuente,
                                    'etiqueta': fuente.upper(), 'periodos': list(meses)}
    previo = {'oferta': LLAVE, 'asientos': 3, 'pendientes': 2, 'excluidos': 0, 'cuentas_por_elegir': [{}],
              'faltantes': [falta('f931', '01/2026'), falta('iibb', '01/2026', '02/2026')]}

    async def previa(respuesta):
        flow = HechosContablesFlow(NS(), consultar=lambda *a, **k: respuesta)
        flow._ticket_lectura = lambda *args: [{'ticket': LLAVE}]
        flow.states[(str(ACTOR), '', str(ACTOR))] = Seleccion('ensayo', monotonic(), stage='modo', libros=('ventas',))
        query = NS(from_user=NS(id=ACTOR), message=NS(message_thread_id=None), answer=AsyncMock())
        await flow.callback(NS(_bot=bot), query, 'hc:B:ensayo', {'chat_id': ACTOR, 'chat_type': 'private'})
        enviado = bot.send_message.await_args.kwargs
        return enviado['text'], [b.callback_data for fila in enviado['reply_markup'].inline_keyboard for b in fila]

    texto, botones = asyncio.run(previa(previo))
    assert botones == ['pi:f931', 'dj:lote', 'ad:start', 'hc:generar:ensayo', 'hc:cancel:ensayo']
    assert 'IIBB · 01/2026 a 02/2026 · Cliente de ensayo' in texto and 'se eligen en el panel' in texto
    fuente_menu = open(menu_buttons.__file__).read()
    assert all(f"'{b}'" in fuente_menu for b in botones[:3])
    # Sin faltantes la previa queda igual que antes.
    texto, botones = asyncio.run(previa({'oferta': LLAVE, 'asientos': 3, 'pendientes': 0, 'excluidos': 0}))
    assert texto == '3 asientos · 0 pendientes · 0 excluidos. Los cuatro Excel quedarán en Documentos.'
    assert botones == ['hc:generar:ensayo', 'hc:cancel:ensayo']
