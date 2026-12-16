"""Comportamiento del flujo DDJJ IVA con tickets internos, sin red ni ARCA."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.platforms.telegram.portal_iva_ddjj_carga_flow import DdjjCargaFlow, OfertaEscritura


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
    query = SimpleNamespace(answer=AsyncMock())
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


def test_plan_sin_detalle_de_bajas_no_puede_ofrecer_aceptacion():
    with pytest.raises(ValueError, match='detalle de todas las bajas'):
        DdjjCargaFlow._texto_plan({'bajas': ['1'], 'bajas_detalle': []})
