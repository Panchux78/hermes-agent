"""Comportamiento del flujo DDJJ IVA con tickets internos, sin red ni ARCA."""
import asyncio
from io import BytesIO
import json
import threading
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import AsyncMock, Mock, call

import pytest

from plugins.platforms.telegram import padron_act_dom_flow as ingreso
from plugins.platforms.telegram import portal_iva_ddjj_carga_flow as telegram
from plugins.platforms.telegram.portal_iva_ddjj_carga_flow import DdjjCargaFlow, OfertaEscritura


TICKET = '00000000-0000-0000-0000-000000000314'


@pytest.mark.parametrize('base', ['http://127.0.0.1:8000', 'http://[::1]:8000/'])
@pytest.mark.parametrize('metodo,payload', [('GET', None), ('POST', {'autorizacion': {'acepta': True}})])
def test_http_ddjj_conserva_metodo_cuerpo_y_ticket(monkeypatch, base, metodo, payload):
    abrir = Mock(return_value=BytesIO(b'{"estado":"revision"}'))
    construir = Mock(return_value=SimpleNamespace(open=abrir))
    monkeypatch.setattr(ingreso, 'build_opener', construir)
    monkeypatch.setattr(ingreso.PadronActDomFlow, 'console_api_url', base)

    assert DdjjCargaFlow()._llamar('autorizar', TICKET, payload, metodo=metodo) == {'estado': 'revision'}
    request, = abrir.call_args.args
    assert request.full_url == base.rstrip('/') + '/api/internal/iva-ddjj/autorizar'
    assert request.get_method() == metodo
    assert (json.loads(request.data) if request.data is not None else None) == payload
    assert request.unredirected_hdrs == {'X-iva-ddjj-ticket': TICKET}
    assert abrir.call_args.kwargs == {'timeout': 120}
    proxy, redireccion = construir.call_args.args
    assert proxy.proxies == {}
    assert redireccion.redirect_request(request, None, 302, '', {}, 'http://127.0.0.1:8000/otra') is None


@pytest.mark.parametrize('base', ['https://127.0.0.1:8000', 'http://localhost:8000',
                                  'http://127.0.0.1', 'http://127.0.0.1:8000/api',
                                  'http://usuario@127.0.0.1:8000'])
def test_http_ddjj_rechaza_bases_no_admitidas_antes_de_abrir(monkeypatch, base):
    construir = Mock(side_effect=AssertionError('No se debe abrir un cliente HTTP'))
    monkeypatch.setattr(ingreso, 'build_opener', construir)
    monkeypatch.setattr(ingreso.PadronActDomFlow, 'console_api_url', base)
    with pytest.raises(ValueError, match='loopback'):
        DdjjCargaFlow()._llamar('estado', TICKET)
    construir.assert_not_called()


@pytest.mark.parametrize('accion,metodo', [('desconocida', 'POST'), ('captcha', 'GET'), ('autorizar', 'PUT')])
def test_http_ddjj_rechaza_ruta_o_metodo_no_admitidos(monkeypatch, accion, metodo):
    construir = Mock(side_effect=AssertionError('No se debe abrir un cliente HTTP'))
    monkeypatch.setattr(ingreso, 'build_opener', construir)
    with pytest.raises(ValueError, match='operacion_iva_ddjj_no_admitida'):
        DdjjCargaFlow()._llamar(accion, TICKET, metodo=metodo)
    construir.assert_not_called()


@pytest.mark.parametrize('status,detalle,esperado', [
    (302, 'Redirección', None),
    (409, 'Cambió la validación.', 'Cambió la validación.'),
    (403, f'Ticket {TICKET}', None),
])
def test_http_ddjj_devuelve_estado_sin_exponer_ticket(monkeypatch, status, detalle, esperado):
    error = HTTPError('http://127.0.0.1:8000/api/internal/iva-ddjj/autorizar', status, '', {},
                      BytesIO(json.dumps({'detail': detalle}).encode()))
    abrir = Mock(side_effect=error)
    monkeypatch.setattr(ingreso, 'build_opener', Mock(return_value=SimpleNamespace(open=abrir)))
    assert DdjjCargaFlow()._llamar('autorizar', TICKET, metodo='GET') == {
        'estado': 'error', 'detalle': esperado, 'status': status,
    }
    abrir.assert_called_once()


def test_http_padron_externo_conserva_su_ingreso_y_cabeceras(monkeypatch):
    abrir = Mock(return_value=BytesIO(b'{"id_consulta":71}'))
    monkeypatch.setattr(ingreso, 'build_opener', Mock(return_value=SimpleNamespace(open=abrir)))
    assert ingreso.PadronActDomFlow()._enviar_externo(TICKET, 'lista sintética.xlsx', b'PK') == {'id_consulta': 71}
    request, = abrir.call_args.args
    assert request.full_url == 'http://127.0.0.1:8000/api/internal/padron-act-dom/externo'
    assert request.get_method() == 'POST' and request.data == b'PK'
    assert request.unredirected_hdrs == {'X-padron-ticket': TICKET}
    assert request.headers == {'X-archivo-nombre': 'lista%20sint%C3%A9tica.xlsx',
                               'Content-type': 'application/octet-stream'}


def flow():
    value = object.__new__(DdjjCargaFlow)
    value.states = {}
    value.watchers = {}
    value.captcha_espera = {}
    value.autorizaciones = {}
    value.revisiones_en_curso = set()
    value._write = Mock(return_value=['00000000-0000-0000-0000-000000000314'])
    value._llamar = Mock()
    return value


def test_candidatos_y_autorizacion_conservan_la_misma_revision():
    value = flow()
    papel = {'id_devolucion': 7, 'id_archivo': 314, 'nombre': 'borrador.xlsx',
             'revision': 'a' * 64, 'aceptada_en': '2026-12-15T10:00:00'}
    value._llamar.side_effect = [
        {'items': [papel]},
        {'items': [papel], 'huella': 'b' * 64, 'autorizacion': {'version': '1', 'casilla': 'Acepto'}},
        {'id_carga': 314, 'estado': 'pendiente', 'progreso': 'En cola'},
    ]
    value._mirar = AsyncMock()
    state = SimpleNamespace(user_id='104', contributor={'id': 11, 'nombre': 'Sintético'}, periodo=None,
                            devoluciones=None, stage='periodo', nonce='n', modo='uno', created_at=time.monotonic())
    value.states['104::104'] = state
    msg = SimpleNamespace(reply_text=AsyncMock())
    asyncio.run(value._submit_period(None, msg, state, '104::104', SimpleNamespace(visible=['10/2026'])))
    assert state.stage == 'elegir_devolucion'
    query = SimpleNamespace(answer=AsyncMock())
    adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(value.callback(adapter, query, 'dc:dev:7:n', 104, None, '104'))
    assert state.stage == 'autorizar_simulacion'
    assert 'Acepto' in adapter._bot.send_message.await_args.kwargs['text']
    asyncio.run(value.callback(adapter, query, f'dc:auth:{state.nonce}', 104, None, '104'))
    llamada = value._llamar.call_args_list[-1]
    assert llamada.args[0] == 'cargar'
    assert llamada.args[2] == {'acepta': True, 'texto_version': '1', 'huella': 'b' * 64}
    assert value.watchers[314] is not None


def test_captcha_se_responde_con_ticket_propio():
    value = flow()
    value.captcha_espera[(104, 104)] = 314
    value._llamar.return_value = {'recibido': True}
    msg = SimpleNamespace(chat_id=104, from_user=SimpleNamespace(id=104), text='ABCD', reply_text=AsyncMock())
    asyncio.run(value.text(None, msg))
    assert value.captcha_espera == {}
    value._llamar.assert_called_once_with('captcha', value._write.return_value[0], {'solucion': 'ABCD'})



def test_segunda_autorizacion_usa_la_huella_de_la_simulacion():
    value = flow()
    autorizacion = {'acepta': True, 'texto_version': '2', 'huella': 'c' * 64}
    value.autorizaciones[(104, 104, 314)] = OfertaEscritura('n', time.monotonic() + 60, autorizacion)
    value._llamar.return_value = {'id_carga': 314, 'estado': 'pendiente'}
    value._mirar = AsyncMock()
    query = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(value.callback(None, query, 'dc:exec:314:n', 104, None, 104))
    assert value.autorizaciones == {}
    assert "'autorizar',NULL,NULL,NULL,'" + 'c' * 64 + "',314" in value._write.call_args.args[0]
    value._llamar.assert_called_once_with('autorizar', value._write.return_value[0], {
        'autorizacion': {'acepta': True, 'texto_version': '2', 'huella': 'c' * 64}})


@pytest.mark.parametrize('clave,vencimiento,nonce,chat,actor', [
    ((104, 104, 314), -1, 'n', 104, 104),
    ((104, 104, 314), 60, 'otro', 104, 104),
    ((104, 104, 315), 60, 'n', 104, 104),
    ((104, 104, 314), 60, 'n', 105, 105),
    ((104, 104, 314), 60, 'n', 104, 105),
])
def test_oferta_vencida_o_de_otro_contexto_no_emite_ticket(clave, vencimiento, nonce, chat, actor):
    value = flow()
    value.autorizaciones[clave] = OfertaEscritura('n', time.monotonic() + vencimiento, {})
    query = SimpleNamespace(answer=AsyncMock())
    asyncio.run(value.callback(None, query, f'dc:exec:314:{nonce}', chat, None, actor))
    query.answer.assert_awaited_once()
    value._write.assert_not_called()
    value._llamar.assert_not_called()


@pytest.mark.parametrize('plan', [{}, {'bajas': ['1'], 'bajas_detalle': []}, {'bajas': ['1'], 'bajas_detalle': [
    {'id': '1', 'clave': [1, 2, 3], 'arca': {'Importe Total': None}, 'papel': {'Importe Total': '100.00'}},
]}])
def test_plan_sin_detalle_de_bajas_no_puede_ofrecer_aceptacion(plan):
    with pytest.raises(ValueError, match='detalle de todas las bajas'):
        DdjjCargaFlow._texto_plan(plan)


PREVISION = {'huella': 'c' * 64, 'autorizacion': {'version': '2', 'casilla': 'Texto vigente'},
             'resultado': {'plan': {'bajas': [], 'bajas_detalle': []}}}
REVISION = {'estado': 'revision', 'progreso': 'Revisá la simulación.'}


def mensaje_prueba():
    return SimpleNamespace(chat_id=104, edit_text=AsyncMock(), reply_text=AsyncMock())


def test_plan_incompleto_indica_como_descartar_sin_ofrecer_escritura():
    value = flow()
    mensaje = mensaje_prueba()
    query = SimpleNamespace(answer=AsyncMock(), message=mensaje)
    value._botones_revision = Mock(return_value=[])
    incompleta = {**PREVISION, 'resultado': {'plan': {'bajas': ['BAJA-QA']}}}
    value._llamar.side_effect = [REVISION, incompleta, {'estado': 'cancelada', 'id_carga': 314}]

    async def recorrido():
        await asyncio.wait_for(value._mirar(mensaje, 104, 314), 1)
        texto = mensaje.reply_text.await_args.args[0]
        assert 'carga 314 queda en revisión' in texto and 'Operaciones' in texto
        value._botones_revision.assert_called_once_with(314)
        assert not value.autorizaciones
        assert [c.args[0] for c in value._llamar.call_args_list] == ['estado', 'autorizar']
        await value.callback(None, query, 'dc:descartar:314', 104, None, '104')
        assert "'cancelar',NULL,NULL,NULL,NULL,314" in value._write.call_args.args[0]
        assert value._llamar.call_args.args[0] == 'descartar'
        assert 'Simulación descartada' in mensaje.reply_text.await_args.args[0]

    asyncio.run(recorrido())


def test_revision_solo_se_vuelve_a_ofrecer_por_un_clic(monkeypatch):
    monkeypatch.setattr(telegram, '_STATE_TTL_SECONDS', .03)
    value = flow()
    mensaje = mensaje_prueba()
    query = SimpleNamespace(answer=AsyncMock(), message=mensaje)
    value._llamar.side_effect = [REVISION, PREVISION, PREVISION]

    async def recorrido():
        await asyncio.wait_for(value._mirar(mensaje, 104, 314), 1)
        nonce = value.autorizaciones[104, 104, 314].nonce
        await asyncio.sleep(.08)
        assert not value.autorizaciones
        assert value._llamar.call_count == 2
        assert mensaje.reply_text.await_count == 1
        await value.callback(None, query, f'dc:exec:314:{nonce}', 104, None, '104')
        assert 'venció' in query.answer.await_args.args[0]
        assert value._llamar.call_count == 2
        await value.callback(None, query, 'dc:ver:314', 104, None, '104')
        assert value.autorizaciones[104, 104, 314].nonce != nonce
        assert mensaje.reply_text.await_count == 2
        assert value._llamar.call_args == call('autorizar', value._write.return_value[0], metodo='GET')

    asyncio.run(recorrido())


def test_post_en_curso_no_permite_otra_oferta_ni_otro_post():
    value = flow()
    mensaje = mensaje_prueba()
    query = SimpleNamespace(answer=AsyncMock(), message=mensaje)
    value._mirar = AsyncMock()
    value.autorizaciones[104, 104, 314] = OfertaEscritura('n', time.monotonic() + 60, {'huella': 'c' * 64})
    entro = threading.Event()
    liberar = threading.Event()

    def autorizar(*args, **kwargs):
        entro.set()
        assert liberar.wait(3)
        return {'id_carga': 314, 'estado': 'pendiente'}

    value._llamar.side_effect = autorizar

    async def recorrido():
        primero = asyncio.create_task(value.callback(None, query, 'dc:exec:314:n', 104, None, '104'))
        try:
            assert await asyncio.to_thread(entro.wait, 2)
            await value.callback(None, query, 'dc:ver:314', 104, None, '104')
            assert 'pedido en curso' in query.answer.await_args.args[0]
            await value.callback(None, query, 'dc:exec:314:n', 104, None, '104')
            await value.callback(None, query, 'dc:descartar:314', 104, None, '104')
            assert value._llamar.call_count == 1
            mensaje.reply_text.assert_not_awaited()
        finally:
            liberar.set()
            await primero
        assert 'Escritura autorizada' in mensaje.reply_text.await_args.args[0]
        assert not value.revisiones_en_curso

    asyncio.run(recorrido())
