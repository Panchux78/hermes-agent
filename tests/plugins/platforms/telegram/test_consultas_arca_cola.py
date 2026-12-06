"""Contrato del SQL que el gateway envía a las colas fiscales del panel."""
import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from plugins.platforms.telegram import consultas_arca_cola as cola
from plugins.platforms.telegram.fiscal_scope import _literal


def test_encolar_retenciones_envia_texto_y_fechas_como_expresiones_sql(monkeypatch):
    monkeypatch.setattr(cola, 'InlineKeyboardButton',
                        lambda _, callback_data: SimpleNamespace(callback_data=callback_data))
    monkeypatch.setattr(cola, 'InlineKeyboardMarkup', lambda rows: SimpleNamespace(inline_keyboard=rows))

    async def scenario():
        flow = SimpleNamespace(
            _write_query=Mock(side_effect=[[{'estado': 'ok', 'id_pedido': 41}], [{'ok': True}]]),
            _send=AsyncMock(return_value=SimpleNamespace(message_id=52)),
        )
        state = SimpleNamespace(user_id='100', contributor_id=1,
                               scope_item={'access_id': 2, 'representative_id': 3})

        await cola.encolar_consulta(flow, None, 100, state, 'mis_retenciones',
                                    date(2025, 2, 1), date(2025, 2, 28), 'ganancias', 'retencion')

        alta, mensaje = [call.args[0] for call in flow._write_query.call_args_list]
        desde, hasta = (_literal(value) + '::date' for value in ('2025-02-01', '2025-02-28'))
        assert alta == (
            "SELECT console.fn_telegram_consulta_arca_encolar(100,'mis_retenciones',1,2,3,"
            f"{desde},{hasta},{_literal('ganancias')},{_literal('retencion')})::text;"
        )
        datos = _literal('{"id": 52}')
        assert mensaje == f"SELECT console.fn_telegram_consulta_arca_operar(100,'mis_retenciones',41,'mensaje',{datos}::jsonb)::text;"
        assert flow._send.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data == 'pi:cola:mis_retenciones:41'

    asyncio.run(scenario())


def test_respuesta_de_captcha_busca_el_mensaje_vinculado_con_texto_sql():
    async def scenario():
        flow = SimpleNamespace(_write_query=Mock(return_value=[{'ok': False}]))
        message = SimpleNamespace(chat_id=100, from_user=SimpleNamespace(id=100), text='abcd',
                                  reply_to_message=SimpleNamespace(message_id=61))

        assert not await cola.respuesta_captcha(flow, message)
        sql = flow._write_query.call_args.args[0]
        token = _literal('abcd')
        assert f'console.fn_ddjj_iva_telegram_responder(100,61,{token})' in sql
        assert f'console.fn_telegram_consulta_arca_responder(100,61,{token})' in sql

    asyncio.run(scenario())
