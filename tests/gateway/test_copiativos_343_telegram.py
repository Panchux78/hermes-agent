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
from plugins.platforms.telegram.contributor_selector import route_active_selection
from plugins.platforms.telegram.copiativos_flow import CopiativosFlow, _consultar, _mensajes
from plugins.platforms.telegram.menu_buttons import ARCA_CONSULTAS

ACTOR = 901000343
LLAVE = '67118122-66d1-45a4-96b1-9717957bd15a'
RESULTADO = {
    'estado': 'parcial', 'casos': [
        dict(contribuyente='Cliente de ensayo', periodo='09/2026', libro='compras',
             estado='presentacion_no_verificable', motivo='No pudimos verificar la última presentación.'),
        dict(contribuyente='Cliente de ensayo', periodo='09/2026', libro='ventas',
             estado='disponible', secuencia=2, cantidad=1, condiciones_pendientes=1, muestra=[
                 dict(fecha='2026-09-01', comprobante='Factura A · 00004-00000021',
                      contraparte='Ejemplo', importe_ars='30.12', consultado_en='2026-09-13T15:00:00Z',
                      aviso='La condición queda pendiente.')
             ]),
    ],
}


def _leer(sql):
    if 'fn_actor_telegram_vinculado' in sql:
        return [{'linked': True}]
    if 'fn_actor_telegram_permiso' in sql:
        return [{'allowed': True}]
    assert 'fn_copiativos_telegram_cartera' in sql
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

    flow = CopiativosFlow(NS(_query=_leer, _write_query=emitir), consultar=consultar)
    adapter = object.__new__(TelegramAdapter)
    adapter._bot = NS(send_message=AsyncMock())
    adapter._copiativos_flow = flow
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
        inicio = _boton(TelegramAdapter._menu_panel_keyboard('arca_consultar'), 'cv:start')
        await tocar(inicio, 1, chat=-20, tipo='group')
        await tocar(inicio, 2, thread=2)
        adapter._bot.send_message.assert_not_awaited()
        await tocar(inicio, 3)
        anterior = _boton(teclado(), 'cv:lt:')
        assert await flow.text(adapter, mensaje('Cliente de ensayo'))
        vigente = _boton(teclado(), 'cv:lt:')
        assert anterior != vigente
        viejo = await tocar(anterior, 4)
        viejo.edit_message_text.assert_not_awaited()
        edicion = await tocar(vigente, 5)
        listo = _boton(edicion.edit_message_text.await_args.kwargs['reply_markup'], 'cv:lc:')
        await tocar(listo, 6)
        assert await flow.text(adapter, mensaje('10/2026-09/2026'))
        assert not escrituras
        assert await route_active_selection(adapter, mensaje('09/2026-10/2026'), 7)
        libros = _boton(teclado(), 'cv:ambos:')
        await tocar(libros, 19)
        await tocar(libros, 20)
        assert len(escrituras) == 1
        sql, env = escrituras[0]
        assert f'({ACTOR},ARRAY[411]' in sql
        assert [b64decode(valor).decode() for valor in re.findall(r"decode\('([^']+)'", sql)] == [
            '2026-09', '2026-10', 'compras', 'ventas']
        assert env['CONTABOT_ORIGEN_ENTRADA'] == 'update:19/callback'
        assert env['CONTABOT_ORIGEN_CANAL'] == 'telegram'
        assert env['CONTABOT_ORIGEN_ACTOR'] == str(ACTOR)
        assert tareas == [('http://127.0.0.1:8000', LLAVE)]
        respuesta = adapter._bot.send_message.await_args.kwargs['text']
        assert 'Cliente de ensayo' in respuesta and 'No pudimos verificar' in respuesta
        assert '00004-00000021' in respuesta and 'padrón del 13/09/2026' in respuesta and LLAVE not in respuesta

    asyncio.run(caso())


def test_denegacion_no_carga_cartera_ni_emite_boleto():
    def rechazar(sql):
        if 'fn_actor_telegram_vinculado' in sql:
            return [{'linked': True}]
        assert 'fn_actor_telegram_permiso' in sql
        return [{'allowed': False}]

    db = NS(_query=rechazar, _write_query=Mock())
    flow = CopiativosFlow(db)
    adapter = NS(_bot=NS(send_message=AsyncMock()))
    query = NS(from_user=NS(id=ACTOR), answer=AsyncMock(), message=NS(message_thread_id=None))
    asyncio.run(flow.callback(adapter, query, 'cv:start', dict(chat_id=ACTOR, chat_type='private')))
    assert 'no tiene permiso' in adapter._bot.send_message.await_args.kwargs['text']
    assert not flow.states
    db._write_query.assert_not_called()


def test_copiativos_es_la_ultima_consulta_de_arca():
    assert [callback for _, _, callback in ARCA_CONSULTAS[-4:]] == [
        'om:arca_libros', 'pi:ddjj', 'pi:f931', 'cv:start',
    ]


@pytest.mark.parametrize(('importe', 'esperado'), [
    ('1234.50', '$ 1.234,50'),
    ('-12345.01', '-$ 12.345,01'),
    ('1234567.5', '$ 1.234.567,50'),
    ('1.005', '$ 1,01'),
    ('-1.005', '-$ 1,01'),
    ('9007199254740993.10', '$ 9.007.199.254.740.993,10'),
])
def test_vista_previa_muestra_pesos_como_en_el_panel(importe, esperado):
    caso = RESULTADO['casos'][1]
    fila = dict(caso['muestra'][0], importe_ars=importe)
    mensajes = _mensajes(dict(estado='completa', casos=[dict(caso, muestra=[fila])]))
    assert f' · {esperado} · ' in mensajes[-1]


def test_mensajes_conservan_casos_sin_libro_y_respetan_el_limite_de_telegram():
    casos = [dict(RESULTADO['casos'][0], contribuyente=f'Sintético {n} ' + 'á🙂' * 100)
             for n in range(120)]
    mensajes = _mensajes(dict(estado='sin_libros', casos=casos))
    assert 'No encontramos libros verificables' in mensajes[0]
    assert all(0 < len(m.encode('utf-16-le')) <= 7200 for m in mensajes)
    assert sum(m.count('No pudimos verificar la última presentación.') for m in mensajes) == 120


def test_mensajes_conservan_cotejo_del_despacho_en_un_libro_extenso():
    caso = RESULTADO['casos'][1]
    comparacion = ('422: $ 1.234,50 / $ 1.234,50 · 424: -$ 12.345,01 / -$ 12.345,019 (difiere)'
                   ' · 900: sin dato / $ 0,00 (sin cotejo)')
    avisos = [f'Despacho {n} · Portal IVA / PDF: {comparacion}' for n in range(3)]
    fila = dict(caso['muestra'][0], contraparte='Á' * 70, comprobante='Despacho ' + 'X' * 80,
                importe_ars='9007199254740993.10', condicion_iva='A' * 130)
    mensajes = _mensajes(dict(estado='completa', casos=[dict(caso, muestra=[fila] * 12, avisos_despachos=avisos)]))
    assert all(0 < len(m.encode('utf-16-le')) <= 7200 for m in mensajes)
    assert all('\n'.join(mensajes).count(aviso) == 1 for aviso in avisos)


@pytest.mark.parametrize('origen', ['https://127.0.0.1:8000', 'http://192.0.2.10:8000', 'http://127.0.0.1:8000/otra'])
def test_transporte_no_envia_boleto_fuera_de_ruta(origen):
    with pytest.raises(ValueError, match='origen_copiativos_invalido'):
        _consultar(origen, str(UUID(LLAVE)))


def test_ambos_flujos_coexisten_sin_desviar_un_callback_de_otro_flujo():
    from plugins.platforms.telegram.hechos_contables_flow import HechosContablesFlow

    habilitado = True

    def leer(sql):
        if 'fn_actor_telegram_permiso' in sql:
            return [{'allowed': habilitado}]
        if 'fn_contabilidad_telegram_cartera' in sql:
            return [_leer('fn_copiativos_telegram_cartera')[0]]
        return _leer(sql)

    portal = NS(_query=leer, _write_query=Mock())
    adapter = object.__new__(TelegramAdapter)
    adapter._bot = NS(send_message=AsyncMock())
    adapter._accept_update = Mock()
    adapter._callback_authorized = AsyncMock(return_value=True)
    hechos = adapter._hechos_contables_flow = HechosContablesFlow(portal)
    copiativos = adapter._copiativos_flow = CopiativosFlow(portal)
    clave = hechos._key(ACTOR, None, ACTOR)
    otro = hechos._key(ACTOR+1, None, ACTOR+1)
    hechos.states[otro] = NS(stage='lote')

    async def tocar(data):
        msg = NS(from_user=NS(id=ACTOR), chat_id=ACTOR, message_thread_id=None, message_id=21)
        query = NS(data=data, from_user=msg.from_user, message=msg, answer=AsyncMock(),
                   edit_message_text=AsyncMock())
        adapter._callback_ctx = Mock(return_value=dict(chat_id=ACTOR, chat_type='private', thread_id=None))
        await adapter._handle_callback_query(NS(update_id=1, callback_query=query), None)
        return query

    async def probar():
        nonlocal habilitado
        await tocar('hc:start')
        inicial = hechos.states[clave]
        habilitado = False
        await tocar('cv:start')
        assert hechos.states[clave] is inicial and clave not in copiativos.states
        habilitado = True
        await tocar('cv:start')
        assert clave not in hechos.states
        actual = copiativos.states[clave]
        viejo = await tocar(f'hc:lc:{inicial.nonce}')
        assert 'venció' in viejo.answer.await_args.args[0]
        assert copiativos.states[clave] is actual
        actual.stage = 'consultando'
        await tocar('hc:start')
        assert hechos.states[clave].stage == 'lote'
        assert copiativos.states[clave] is actual
        assert otro in hechos.states
        portal._write_query.assert_not_called()

    asyncio.run(probar())
