import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from plugins.platforms.telegram.f931_flow import delivery, submit
from plugins.platforms.telegram.period_input import parse_period


def test_confirmacion_encola_los_clientes_y_periodos_en_una_sola_operacion():
    state = SimpleNamespace(user_id='244281', selected_clients=[{'id': 1}, {'id': 2}])
    flow = SimpleNamespace(states={'privado': state}, _send=AsyncMock(),
                           _write_query=Mock(return_value=[{'estado':'ok','pedidos':[17,18]}]))
    selection = parse_period('10/2025-11/2025, 01/2026', 'f931')

    asyncio.run(submit(flow,None,'grupo',state,'privado',selection))
    flow._write_query.assert_not_called()
    asyncio.run(submit(flow,None,'244281',state,'privado',selection))

    sql, = flow._write_query.call_args.args
    assert 'ARRAY[1,2]::bigint[]' in sql
    assert all(f"DATE '{mes}-01'" in sql for mes in ('2025-10','2025-11','2026-01'))
    assert not flow.states
    flow._send.assert_awaited_once_with(None,'244281','2 pedidos agregados a la cola. Te aviso cuando terminen.')


def test_entrega_registra_una_respuesta_confirmada():
    flow = SimpleNamespace(
        _send=AsyncMock(return_value=SimpleNamespace(message_id=303)),
        _write_query=Mock(side_effect=[
            [{'estado':'cancelada','progreso':'Quitada de la cola.','nombre':'Cliente sintético'}],
            [{'ok':True}],
        ]),
    )
    asyncio.run(delivery(flow,None,244281,19))

    flow._send.assert_awaited_once_with(None,244281,'F.931 · Cargas sociales · Cliente sintético\nQuitada de la cola.')
    assert "19,'enviada',303" in flow._write_query.call_args.args[0]
