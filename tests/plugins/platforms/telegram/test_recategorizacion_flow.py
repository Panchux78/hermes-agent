"""#341 · Recategorización de Monotributo por Telegram: SQL que envía el gateway, vuelta, cancelación y entrega privada.

La selección de contribuyentes es la común y la cubre la matriz #243 (tests/gateway/test_telegram_selector_matrix.py).
Dobles: la base responde con funciones fijas; las de 0229 se prueban en ContaBot contra PostgreSQL real.
"""
import asyncio
import time
from datetime import date
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.platforms.telegram import recategorizacion_flow as rf
from plugins.platforms.telegram.comarb_deducciones_flow import State
from plugins.platforms.telegram.contributor_selector import Lote
from plugins.platforms.telegram.fiscal_scope import _literal
from plugins.platforms.telegram.menu_buttons import ARCA_PREPARAR, MENU_ALIGNMENT_PADDING
from plugins.platforms.telegram.provinciales_iibb import organismo_prefijo

VUELTA = rf.vueltas_cerradas()[0][0]
ID_900 = '{"id": 900}'


def _flow(write):
    flow = rf.RecategorizacionFlow(query_connection=lambda: None, write_connection=lambda: None)
    flow._write = Mock(side_effect=write)
    flow._query = Mock(side_effect=AssertionError('sin consultas en estas pruebas'))
    return flow


def _adapter():
    enviados = []

    async def send_message(chat_id, text, reply_markup=None, **_):
        enviados.append((chat_id, text, reply_markup))
        return NS(message_id=900)
    return NS(_bot=NS(send_message=send_message, edit_message_text=AsyncMock()),
              send_document=AsyncMock(return_value=NS(success=True)), enviados=enviados)


def _query():
    return NS(answer=AsyncMock(), edit_message_reply_markup=AsyncMock())


def _botones(markup):
    return [b.callback_data for fila in markup.inline_keyboard for b in fila]


def _en_lote(flow, ids):
    lote = Lote.desde_filas('n1', [{'id': 11, 'nombre': 'Contribuyente 1'}, {'id': 12, 'nombre': 'Contribuyente 2'}])
    lote.marcados = set(ids)
    flow.states[flow._key(100, None, '100')] = State('100', 'n1', 'lote', 'lote', lote=lote)


def test_boton_en_preparar_con_el_nombre_del_panel():
    assert ARCA_PREPARAR[-1] == ('📈', 'Recategorización de Monotributo', 'rm:lote')
    assert ('arca_preparar', 'Recategorización de Monotributo') in MENU_ALIGNMENT_PADDING
    assert organismo_prefijo('rm') == 'ARCA'


def test_vueltas_cerradas_igual_que_el_panel():
    assert [v for v, _ in rf.vueltas_cerradas(date(2026, 12, 19))] == ['2026-07', '2026-01', '2025-07', '2025-01']
    assert rf.vueltas_cerradas(date(2026, 6, 30))[0][0] == '2026-01'   # julio cierra el 30/06: todavía no
    assert rf.vueltas_cerradas(date(2026, 7, 1))[0] == ('2026-07', 'Julio 2026 · rige desde agosto')


def test_grupo_no_opera_ni_toca_la_base():
    flow = _flow(AssertionError)
    q = _query()
    asyncio.run(flow.callback(_adapter(), q, 'rm:lote', -5, None, '100'))
    q.answer.assert_awaited_with('La recategorización se pide en el chat privado con el bot.')
    flow._write.assert_not_called()


def test_listo_pide_la_vuelta_y_encola_lo_tildado_y_vincula_el_mensaje():
    vistos = []

    def write(sql):
        vistos.append(sql)
        return [{'estado': 'ok', 'id_pedido': 7}] if 'encolar_telegram' in sql else [{'ok': True}]
    flow, ad = _flow(write), _adapter()
    _en_lote(flow, {11, 12})

    async def escenario():
        await flow.callback(ad, _query(), 'rm:lc:n1', 100, None, '100')
        state = flow.states[flow._key(100, None, '100')]
        assert state.stage == 'vuelta' and '2 contribuyentes' in ad.enviados[-1][1]
        assert _botones(ad.enviados[-1][2])[0] == f'rm:v:{state.nonce}:{VUELTA}'
        await flow.callback(ad, _query(), f'rm:v:{state.nonce}:{VUELTA}', 100, None, '100')
    asyncio.run(escenario())
    assert vistos[0] == f"SELECT console.fn_recategorizacion_encolar_telegram(100,'{VUELTA}','seleccion',ARRAY[11,12]::bigint[])::text;"
    assert vistos[1] == f"SELECT console.fn_recategorizacion_telegram_operar(100,7,'mensaje',{_literal(ID_900)}::jsonb)::text;"
    assert ad.enviados[-1][1].endswith('Pedido #7 en espera.') and _botones(ad.enviados[-1][2]) == ['rm:c:7']
    assert not flow.states


def test_un_contribuyente_va_como_uno_y_existente_se_avisa():
    vistos = []
    flow, ad = _flow(lambda s: vistos.append(s) or ([{'estado': 'existente', 'id_pedido': 8}] if 'encolar' in s else [{'ok': True}])), _adapter()
    state = State('100', 'n2', 'buscar', 'uno')
    flow.states[flow._key(100, None, '100')] = state

    async def escenario():
        await flow._chosen_contributor(ad, 100, state, {'id': 12, 'nombre': 'Contribuyente 2'})
        await flow.callback(ad, _query(), f'rm:v:{state.nonce}:{VUELTA}', 100, None, '100')
    asyncio.run(escenario())
    assert f"'{VUELTA}','uno',ARRAY[12]::bigint[]" in vistos[0]
    assert 'Ya estaba en curso' in ad.enviados[-1][1]


def test_vuelta_abierta_o_menu_viejo_no_encolan():
    flow, ad = _flow(AssertionError), _adapter()
    _en_lote(flow, {11})

    async def escenario():
        q = _query()
        await flow.callback(ad, q, 'rm:lc:viejo', 100, None, '100')
        q.answer.assert_awaited_with('Esa lista ya no está vigente. Volvé a empezar desde el menú.')
        await flow.callback(ad, _query(), 'rm:lc:n1', 100, None, '100')
        state = flow.states[flow._key(100, None, '100')]
        q = _query()
        await flow.callback(ad, q, f'rm:v:{state.nonce}:2099-01', 100, None, '100')
        q.answer.assert_awaited_with('Esa elección ya no está vigente. Volvé a empezar desde el menú.')
        state.created_at = time.monotonic() - 3600
        await flow.callback(ad, q, f'rm:v:{state.nonce}:{VUELTA}', 100, None, '100')
    asyncio.run(escenario())
    flow._write.assert_not_called()


def test_rechazo_de_la_base_en_castellano():
    flow, ad = _flow(lambda s: [{'estado': 'rechazado', 'motivo': 'no_elegible'}]), _adapter()
    _en_lote(flow, {11})

    async def escenario():
        await flow.callback(ad, _query(), 'rm:lc:n1', 100, None, '100')
        state = flow.states[flow._key(100, None, '100')]
        await flow.callback(ad, _query(), f'rm:v:{state.nonce}:{VUELTA}', 100, None, '100')
    asyncio.run(escenario())
    assert ad.enviados[-1][1].startswith('Alguno de los contribuyentes ya no está a tu alcance')


def test_cancelar_pedido_por_boton():
    flow = _flow(lambda s: [{'estado': 'ok'}])
    q = _query()
    asyncio.run(flow.callback(_adapter(), q, 'rm:c:7', 100, None, '100'))
    q.answer.assert_awaited_with('Solicité cancelar el pedido.')
    assert "fn_recategorizacion_telegram_operar(100,7,'cancelar'" in flow._write.call_args.args[0]
    flow = _flow(lambda s: [])
    asyncio.run(flow.callback(_adapter(), q, 'rm:c:7', 100, None, '100'))
    q.answer.assert_awaited_with('El pedido ya terminó o no está disponible.')


def _accion(sql):
    return sql.split(',')[2].strip("'")


def test_entrega_privada_una_vez_y_con_alcance_revalidado(monkeypatch, tmp_path):
    papel = tmp_path / 'p.xlsx'
    papel.write_bytes(b'x')
    monkeypatch.setattr(rf, 'archivo_guardado', lambda _p, _r, ruta, sha: papel)
    archivo = {'ruta': 'estudios/1/recategorizacion-monotributo/p.xlsx', 'sha256': 'a' * 64, 'nombre': 'p.xlsx'}
    estado = {'estado': 'listo', 'progreso': 'Listo.', 'titulo': 'Recategorización 2026-07', 'mensaje_id': 900,
              'archivos': [archivo], 'activo': False}
    acciones = []
    flow = NS(clients_root=tmp_path, _write=Mock(side_effect=lambda s: acciones.append(_accion(s)) or
                                                  ([estado] if _accion(s) in ('estado', 'reclamar') else [{'ok': True}])))
    ad = _adapter()
    asyncio.run(rf.actualizar(flow, ad, 100, 7))
    assert acciones == ['estado', 'mostrado', 'reclamar', 'estado', 'enviada']
    assert ad.send_document.await_args.kwargs['chat_id'] == '100'
    assert ad._bot.edit_message_text.await_args.kwargs['reply_markup'] is None

    # Si entre el reclamo y el envío el actor perdió a un contribuyente, el libro no sale y la entrega queda en error.
    acciones.clear()
    vistas = iter([estado, estado, {**estado, 'archivos': []}])
    flow._write = Mock(side_effect=lambda s: acciones.append(_accion(s)) or
                       ([next(vistas)] if _accion(s) in ('estado', 'reclamar') else [{'ok': True}]))
    ad = _adapter()
    with pytest.raises(RuntimeError, match='alcance_entrega_cambio'):
        asyncio.run(rf.actualizar(flow, ad, 100, 7))
    ad.send_document.assert_not_awaited()
    assert acciones[-1] == 'error'


def test_en_curso_solo_actualiza_el_mensaje_con_cancelar():
    estado = {'estado': 'preparando', 'progreso': 'Consultando 1 de 3', 'titulo': 'Recategorización 2026-07',
              'mensaje_id': 900, 'archivos': [], 'activo': True}
    flow = NS(_write=Mock(side_effect=lambda s: [estado] if "'estado'" in s else [{'ok': True}]))
    ad = _adapter()
    asyncio.run(rf.actualizar(flow, ad, 100, 7))
    kw = ad._bot.edit_message_text.await_args.kwargs
    assert kw['text'].endswith('Consultando 1 de 3')
    assert _botones(kw['reply_markup']) == ['rm:c:7']
    assert not any("'reclamar'" in c.args[0] for c in flow._write.call_args_list)


def test_accion_desconocida_no_llega_a_la_base():
    flow = NS(_write=Mock())
    with pytest.raises(ValueError):
        rf._operar(flow, 100, 7, "estado');DROP")
    flow._write.assert_not_called()
