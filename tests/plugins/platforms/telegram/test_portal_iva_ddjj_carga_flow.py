"""Comportamiento del flujo DDJJ IVA con tickets internos, sin red ni ARCA."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from plugins.platforms.telegram.portal_iva_ddjj_carga_flow import DdjjCargaFlow


def flow():
    value = object.__new__(DdjjCargaFlow)
    value.states = {}
    value.watchers = {}
    value.captcha_espera = {}
    value.autorizaciones = {}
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
                            devoluciones=None, stage='periodo', nonce='n', modo='uno')
    value.states['1::104'] = state
    msg = SimpleNamespace(reply_text=AsyncMock())
    asyncio.run(value._submit_period(None, msg, state, 'chat:104', SimpleNamespace(visible=['10/2026'])))
    assert state.stage == 'elegir_devolucion'
    query = SimpleNamespace(answer=AsyncMock())
    adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(value.callback(adapter, query, 'dc:dev:7:n', 1, None, '104'))
    assert state.stage == 'autorizar'
    asyncio.run(value.callback(adapter, query, 'dc:auth:n', 1, None, '104'))
    llamada = value._llamar.call_args_list[-1]
    assert llamada.args[0] == 'cargar'
    assert llamada.args[2] == {'acepta': True, 'texto_version': '1', 'huella': 'b' * 64}
    assert value.watchers[314] is not None


def test_captcha_se_responde_con_ticket_propio():
    value = flow()
    value.captcha_espera[(1, 104)] = 314
    value._llamar.return_value = {'recibido': True}
    msg = SimpleNamespace(chat_id=1, from_user=SimpleNamespace(id=104), text='ABCD', reply_text=AsyncMock())
    asyncio.run(value.text(None, msg))
    assert value.captcha_espera == {}
    value._llamar.assert_called_once_with('captcha', value._write.return_value[0], {'solucion': 'ABCD'})



def test_segunda_autorizacion_usa_la_huella_de_la_simulacion():
    value = flow()
    previo = {'huella': 'c' * 64, 'autorizacion': {'version': '1', 'casilla': 'Acepto'}}
    value.autorizaciones[(1, 104)] = previo
    value._llamar.return_value = {'id_carga': 314, 'estado': 'pendiente'}
    query = SimpleNamespace(answer=AsyncMock())
    asyncio.run(value.callback(None, query, 'dc:exec:314', 1, None, 104))
    assert value.autorizaciones == {}
    value._llamar.assert_called_once_with('autorizar', value._write.return_value[0], {
        'autorizacion': {'acepta': True, 'texto_version': '1', 'huella': 'c' * 64}})
