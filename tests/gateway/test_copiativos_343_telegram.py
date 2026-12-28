"""Botonera PTB y procedencia nativa con clientes sintéticos, sin servicio Telegram."""
import asyncio
import json
import re
import time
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
        inicio = _boton(TelegramAdapter._menu_panel_keyboard('arca_preparar'), 'cv:start')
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


def test_confirmacion_multiple_revisa_y_envia_una_aceptacion_del_actor():
    from plugins.platforms.telegram.copiativos_flow import Seleccion

    casos = tuple(dict(id_contribuyente=411, libro="ventas", periodo=f"0{m}/2026",
                       contribuyente="Cliente de ensayo") for m in (7, 8, 9))
    casos += (dict(casos[0], id_contribuyente=412, libro="compras", contribuyente="Otro cliente"),)
    escritos = []

    def emitir(sql):
        prefijo = f"console.fn_copiativos_telegram_lote({ACTOR},"
        assert prefijo in sql
        literal = re.search(r"decode\('([^']+)'", sql.split(prefijo)[1]).group(1)
        escritos.append(json.loads(b64decode(literal)))
        return [{"ticket": LLAVE}]

    def consultar(_, ticket, *, impresion):
        assert ticket == LLAVE and impresion
        items = []
        for idx, caso in enumerate(casos):
            confirmar = escritos[-1]["lote_accion"] == "confirmar"
            estado = ["confirmado", "fallo", "sin_confirmar", "confirmado"][idx] if confirmar else "previa"
            items.append(dict(caso, periodo=flow._periodo_api(caso), estado=estado,
                              desde=idx + 1 if idx < 3 else 1, hasta=idx + 1 if idx < 3 else 1, paginas=1,
                              motivo={"fallo": "Falló septiembre", "sin_confirmar": "Quedó pendiente"}.get(estado)))
        return dict(clave=LLAVE, items=items)

    flow = CopiativosFlow(NS(_write_query=emitir), consultar=consultar)
    bot = NS(send_message=AsyncMock(), send_document=AsyncMock())
    adapter = NS(_bot=bot)
    state = Seleccion("inicio", time.monotonic(), "resultados", meses=("2026-07", "2026-08", "2026-09"), casos=casos)
    flow.states[flow._key(ACTOR, None, ACTOR)] = state

    def teclado():
        return bot.send_message.await_args.kwargs["reply_markup"]

    async def tocar(data, actor=ACTOR):
        query = NS(from_user=NS(id=actor), answer=AsyncMock(), message=NS(message_thread_id=None))
        await flow.callback(adapter, query, data, dict(chat_id=ACTOR, chat_type="private"))

    async def prueba():
        await tocar("cv:elegirvarios:inicio")
        await tocar(_boton(teclado(), "cv:m2:"))
        assert state.marcados_pdf == {0, 1, 2}
        await tocar(_boton(teclado(), "cv:m3:"))
        assert escritos == []
        await tocar(_boton(teclado(), "cv:pdfrevisar:"))
        pedido = escritos[0]
        assert pedido["lote_accion"] == "preparar"
        assert [x["periodo"] for x in pedido["items"]] == ["2026-07", "2026-08", "2026-09", "2026-07"]
        assert "definitivos usa los folios" in bot.send_message.await_args.kwargs["text"]
        assert "folios 3 a 3" in bot.send_message.await_args_list[-2].kwargs["text"]
        aceptar = _boton(teclado(), "cv:pdfguardar:")
        await tocar(aceptar, ACTOR + 1)
        assert len(escritos) == 1
        await tocar(aceptar)
        await tocar(aceptar)
        assert escritos[1:] == [dict(lote_accion="confirmar", oferta=LLAVE, aceptada=True)]
        assert "Se guardaron 2 PDF definitivos" in bot.send_message.await_args_list[-2].kwargs["text"]
        assert "Quedó pendiente" in bot.send_message.await_args_list[-3].kwargs["text"]
        assert [bool(c.get("definitivo")) for c in state.casos] == [True, False, False, True]
        bot.send_document.assert_not_awaited()

    asyncio.run(prueba())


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


@pytest.mark.parametrize('con_folios', [False, True])
def test_revision_avisa_que_se_suma_un_periodo_y_marca_solo_ese(con_folios):
    from plugins.platforms.telegram.copiativos_flow import Seleccion

    casos = tuple(dict(id_contribuyente=411, libro='ventas', periodo=f'0{mes}/2026',
                       contribuyente='Cliente de ensayo') for mes in (8, 9))
    escritos = []

    def emitir(sql):
        literal = re.search(r"decode\('([^']+)'", sql).group(1)
        escritos.append(json.loads(b64decode(literal)))
        return [{'ticket': LLAVE}]

    def consultar(_, ticket, *, impresion):
        assert ticket == LLAVE and impresion
        return dict(clave=LLAVE, items=[
            dict(casos[0], periodo=f'2026-0{mes}', estado='previa', paginas=1,
                 desde=mes if con_folios else None, hasta=mes if con_folios else None)
            for mes in (7, 8, 9)
        ])

    flow = CopiativosFlow(NS(_write_query=emitir), consultar=consultar)
    bot = NS(send_message=AsyncMock(), send_document=AsyncMock())
    adapter = NS(_bot=bot)
    state = Seleccion('inicio', time.monotonic(), 'seleccionar_pdf', meses=('2026-08', '2026-09'), casos=casos)
    state.marcados_pdf.update((0, 1))
    clave = flow._key(ACTOR, None, ACTOR)
    flow.states[clave] = state
    asyncio.run(flow._procesar_lote(adapter, ACTOR, ACTOR, clave, state, aceptar=False))
    assert escritos == [dict(lote_accion='preparar', desde='2026-08', items=[
        dict(id_contribuyente=411, libro='ventas', periodo=f'2026-0{mes}') for mes in (8, 9)
    ])]
    causa = 'para no dejar huecos de folios' if con_folios else 'para mantener el orden del libro'
    aviso, filas, confirmar = [llamada.kwargs['text'] for llamada in bot.send_message.await_args_list]
    assert aviso == f'Elegiste 2. Se suma 1 período anterior sin confirmar, {causa}.'
    anterior, elegido, otro = filas.splitlines()
    assert '2026-07' in anterior and 'Anterior pendiente' in anterior
    assert 'Anterior pendiente' not in elegido + otro
    final = 'usa los folios indicados' if con_folios else 'guarda los libros sin numeración'
    assert confirmar == f'Confirmar 3 PDF definitivos {final}.'
    bot.send_document.assert_not_awaited()


def test_revision_mixta_distingue_orden_y_folios():
    from plugins.platforms.telegram.copiativos_flow import Seleccion

    casos = tuple(dict(id_contribuyente=411, libro=libro, periodo='09/2026',
                       contribuyente='Cliente de ensayo') for libro in ('compras', 'ventas'))
    escritos = []

    def emitir(sql):
        literal = re.search(r"decode\('([^']+)'", sql).group(1)
        escritos.append(json.loads(b64decode(literal)))
        return [{'ticket': LLAVE}]

    def consultar(_, ticket, *, impresion):
        assert ticket == LLAVE and impresion
        return dict(clave=LLAVE, items=[
            dict(caso, periodo=f'2026-0{mes}', estado='previa', paginas=1,
                 desde=mes if caso['libro'] == 'ventas' else None,
                 hasta=mes if caso['libro'] == 'ventas' else None)
            for caso in casos for mes in (8, 9)
        ])

    flow = CopiativosFlow(NS(_write_query=emitir), consultar=consultar)
    bot = NS(send_message=AsyncMock(), send_document=AsyncMock())
    adapter = NS(_bot=bot)
    state = Seleccion('inicio', time.monotonic(), 'seleccionar_pdf', meses=('2026-09',), casos=casos)
    state.marcados_pdf.update((0, 1))
    clave = flow._key(ACTOR, None, ACTOR)
    flow.states[clave] = state

    async def prueba():
        await flow._procesar_lote(adapter, ACTOR, ACTOR, clave, state, aceptar=False)
        aviso, filas, confirmar = [llamada.kwargs['text'] for llamada in bot.send_message.await_args_list]
        assert aviso == ('Elegiste 2. Se suman 2 períodos anteriores sin confirmar, para mantener el orden de cada libro. '
                         'En los libros numerados, también se evitan huecos de folios.')
        compras, compras_elegida, ventas, ventas_elegida = filas.splitlines()
        assert 'Compras' in compras and '2026-08 · Anterior pendiente · 1 páginas, sin numeración' in compras
        assert 'Ventas' in ventas and '2026-08 · Anterior pendiente · 1 páginas, folios 8 a 8' in ventas
        assert 'Anterior pendiente' not in compras_elegida + ventas_elegida
        assert confirmar == 'Confirmar 4 PDF definitivos usa los folios indicados en los libros numerados.'
        teclado = bot.send_message.await_args.kwargs['reply_markup']
        assert _boton(teclado, 'cv:pdfguardar:')
        query = NS(from_user=NS(id=ACTOR), answer=AsyncMock(), message=NS(message_thread_id=None))
        await flow.callback(adapter, query, _boton(teclado, 'cv:pdfeditar:'),
                            dict(chat_id=ACTOR, chat_type='private'))

    asyncio.run(prueba())
    assert escritos == [dict(lote_accion='preparar', desde='2026-09', items=[
        dict(id_contribuyente=411, libro=libro, periodo='2026-09') for libro in ('compras', 'ventas')
    ])]
    assert state.stage == 'seleccionar_pdf'
    bot.send_document.assert_not_awaited()


def test_copiativos_es_la_ultima_entrada_de_arca_preparar():
    from plugins.platforms.telegram.menu_buttons import ARCA_PREPARAR

    assert [callback for _, _, callback in ARCA_CONSULTAS[-3:]] == [
        'om:arca_libros', 'pi:ddjj', 'pi:f931',
    ]
    assert all(callback != 'cv:start' for _, _, callback in ARCA_CONSULTAS)
    assert ARCA_PREPARAR[-1] == ('📖', 'Copiativos de IVA', 'cv:start')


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


def test_comprobacion_guardada_indica_como_volver_a_consultar():
    caso = dict(RESULTADO['casos'][0], estado='no_presentado',
                motivo='Comprobación guardada el 02/11/2026 10:30 (hora argentina). Un intento posterior falló.')
    texto = ' '.join(_mensajes(dict(estado='sin_libros', casos=[caso])))
    assert 'Comprobación guardada el 02/11/2026 10:30' in texto
    assert 'Un intento posterior falló.' in texto
    assert 'ARCA › Consultar › Libros IVA' in texto


@pytest.mark.parametrize('origen', ['https://127.0.0.1:8000', 'http://192.0.2.10:8000', 'http://127.0.0.1:8000/otra'])
def test_transporte_no_envia_boleto_fuera_de_ruta(origen):
    with pytest.raises(ValueError, match='origen_copiativos_invalido'):
        _consultar(origen, str(UUID(LLAVE)))


def test_pdf_sale_solo_tras_aceptar_y_se_reintenta_la_entrega():
    from base64 import b64encode
    from plugins.platforms.telegram.copiativos_flow import Seleccion

    llamadas = []
    pdf = b"%PDF-1.7\nprueba sintetica"
    excel = b"PK\x03\x04 excel sintetico"
    portal = NS(_write_query=Mock(return_value=[{"ticket": LLAVE}]))

    def consultar(_, ticket, *, impresion):
        assert impresion is True and ticket == LLAVE
        llamadas.append(ticket)
        if len(llamadas) == 1:
            return dict(clave=LLAVE, secuencia=7, paginas=1, desde=4, hasta=4)
        return dict(codigo="confirmada", pdf=b64encode(pdf).decode("ascii"), excel=b64encode(excel).decode("ascii"))

    flow = CopiativosFlow(portal, consultar=consultar)
    bot = NS(send_message=AsyncMock(), send_document=AsyncMock(side_effect=[OSError("envío fallido"), None, None]))
    adapter = NS(_bot=bot)
    key = flow._key(ACTOR, None, ACTOR)
    state = Seleccion("inicio", time.monotonic(), "opciones",
                      elegido=dict(id_contribuyente=411, libro="ventas", periodo="09/2026", contribuyente="QA"))
    state.casos = (state.elegido,)
    flow.states[key] = state

    async def tocar(data, actor=ACTOR):
        query = NS(from_user=NS(id=actor), answer=AsyncMock(), message=NS(message_thread_id=None))
        await flow.callback(adapter, query, data, dict(chat_id=ACTOR, chat_type="private"))
        return query

    async def prueba():
        await tocar("cv:pdf:inicio")
        assert "Folios 4 a 4" in bot.send_message.await_args.kwargs["text"]
        boton = _boton(bot.send_message.await_args.kwargs["reply_markup"], "cv:aceptar:")
        bot.send_document.assert_not_awaited()
        await tocar(boton, ACTOR + 1)
        assert len(llamadas) == 1
        await tocar(boton)
        boton_reintento = _boton(bot.send_message.await_args.kwargs["reply_markup"], "cv:aceptar:")
        await tocar(boton)
        assert len(llamadas) == 2
        await tocar(boton_reintento)
        assert len(llamadas) == 3
        assert "Se guardan el PDF definitivo y el Excel editable" in bot.send_message.await_args_list[0].kwargs["text"]
        enviados = [(c.kwargs["document"].filename, c.kwargs["document"].input_file_content)
                    for c in bot.send_document.await_args_list]
        # El primer envío falló con el PDF; el reintento entrega el PDF y el Excel editable.
        assert enviados[1:] == [("copiativo-iva.pdf", pdf), ("copiativo-iva.xlsx", excel)]
        assert bot.send_document.await_count == 3
        sqls = [x.args[0] for x in portal._write_query.call_args_list]
        assert all("fn_copiativos_telegram_impresion" in sql for sql in sqls)
        assert sqls[1] == sqls[2]
        assert sqls[0] != sqls[1]

    asyncio.run(prueba())


def test_excel_solo_y_letra_elegida_no_envian_pdf():
    # Codex2 (3912): el Excel sale sin PDF definitivo ni folios; la letra elegida viaja en el pedido.
    from base64 import b64encode
    from plugins.platforms.telegram.copiativos_flow import Seleccion

    excel = b"PK\x03\x04 excel sintetico"
    pedidos = []
    portal = NS(_write_query=Mock(side_effect=lambda sql: pedidos.append(sql) or [{"ticket": LLAVE}]))
    respuestas = [dict(clave=LLAVE, secuencia=7, paginas=None, desde=4, hasta=None, letra=7),
                  dict(codigo="excel_generado", excel=b64encode(excel).decode("ascii"))]
    flow = CopiativosFlow(portal, consultar=lambda _, ticket, *, impresion: respuestas.pop(0))
    bot = NS(send_message=AsyncMock(), send_document=AsyncMock())
    adapter = NS(_bot=bot)
    key = flow._key(ACTOR, None, ACTOR)
    state = Seleccion("inicio", time.monotonic(), "opciones",
                      elegido=dict(id_contribuyente=411, libro="ventas", periodo="09/2026", contribuyente="QA"))
    state.casos = (state.elegido,)
    flow.states[key] = state

    async def tocar(data):
        query = NS(from_user=NS(id=ACTOR), answer=AsyncMock(), message=NS(message_thread_id=None))
        await flow.callback(adapter, query, data, dict(chat_id=ACTOR, chat_type="private"))

    async def prueba():
        def boton(prefijo):
            return _boton(bot.send_message.await_args.kwargs["reply_markup"], prefijo)

        await tocar("cv:letra:inicio")
        assert "Letra: 6 puntos." in bot.send_message.await_args.kwargs["text"]
        await tocar(boton("cv:letra:"))
        assert "Letra: 7 puntos." in bot.send_message.await_args.kwargs["text"]
        await tocar(boton("cv:xls:"))
        import base64, json, re
        literal = re.search(r"decode\('([A-Za-z0-9+/=]+)','base64'\)", pedidos[0]).group(1)
        assert json.loads(base64.b64decode(literal)) == {
            "id_contribuyente": 411, "libro": "ventas", "periodo": "2026-09", "accion": "excel", "letra": 7}
        texto = bot.send_message.await_args.kwargs["text"]
        assert "Sólo el Excel editable" in texto and "no se guarda el PDF definitivo" in texto
        assert "Numeración desde 4 al imprimir" in texto and "Letra inicial de 7 puntos" in texto
        await tocar(boton("cv:aceptar:"))
        enviados = [c.kwargs["document"].filename for c in bot.send_document.await_args_list]
        assert enviados == ["copiativo-iva.xlsx"]
        # Ocho toques vuelven a «la del libro»: el pedido no lleva letra.
        state.stage = "opciones"
        await flow._menu_libro(adapter, ACTOR, state)
        for _ in range(6):
            await tocar(boton("cv:letra:"))
        assert "Letra: la del libro." in bot.send_message.await_args.kwargs["text"]

    asyncio.run(prueba())


def test_pdf_fuera_de_margen_permanece_en_opciones_sin_confirmar():
    from plugins.platforms.telegram.copiativos_flow import Seleccion

    motivo = 'El PDF con letra 9 no entra completo y legible en A4 apaisada. Elegí 8 puntos y volvé a preparar el PDF.'
    portal = NS(_write_query=Mock(return_value=[{'ticket': LLAVE}]))
    flow = CopiativosFlow(portal, consultar=lambda *args, **kwargs: {'estado': 'pdf_no_cabe', 'motivo': motivo})
    bot = NS(send_message=AsyncMock(), send_document=AsyncMock())
    adapter = NS(_bot=bot)
    state = Seleccion('inicio', time.monotonic(), 'opciones',
                      elegido=dict(id_contribuyente=411, libro='ventas', periodo='09/2026', contribuyente='QA'), letra=9)
    flow.states[flow._key(ACTOR, None, ACTOR)] = state
    query = NS(from_user=NS(id=ACTOR), answer=AsyncMock(), message=NS(message_thread_id=None))
    asyncio.run(flow.callback(adapter, query, 'cv:pdf:inicio', dict(chat_id=ACTOR, chat_type='private')))
    assert state.stage == 'opciones' and state.letra == 9 and state.oferta is None
    assert any(call.kwargs.get('text') == motivo for call in bot.send_message.await_args_list)
    bot.send_document.assert_not_awaited()
