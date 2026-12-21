"""#341 · Recategorización de Monotributo por Telegram: SQL que envía el gateway, vuelta, cancelación y entrega privada.

La selección de contribuyentes es la común y la cubre la matriz #243 (tests/gateway/test_telegram_selector_matrix.py).
Dobles: la base responde con funciones fijas; las de 0229 se prueban en ContaBot contra PostgreSQL real.
"""
import asyncio
import base64
import json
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
    boton = ('📈', 'Recategorización de Monotributo', 'rm:lote')
    assert [entrada for entrada in ARCA_PREPARAR if entrada[2] == 'rm:lote'] == [boton]
    callbacks = [callback for _, _, callback in ARCA_PREPARAR]
    assert callbacks.index('fe:start') < callbacks.index('rm:lote') < callbacks.index('cv:start')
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
    rf_lote = Lote.desde_filas('n1', [{'id': 11, 'nombre': 'Contribuyente 1'}, {'id': 12, 'nombre': 'Contribuyente 2'},
                                      {'id': 13, 'nombre': 'Contribuyente 3'}])

    def write(sql):
        vistos.append(sql)
        return [{'estado': 'ok', 'id_pedido': 7}] if 'encolar_telegram' in sql else [{'ok': True}]
    flow, ad = _flow(write), _adapter()
    rf_lote.marcados = {11, 12}
    flow.states[flow._key(100, None, '100')] = State('100', 'n1', 'lote', 'lote', lote=rf_lote)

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


def _datos(sql):
    """El gateway manda el JSON en base64 (fiscal_scope._literal): se decodifica para ver qué parte informó."""
    return json.loads(base64.b64decode(sql.split("decode('", 1)[1].split("'", 1)[0]))


def _entrega(tmp_path, monkeypatch, archivos, envios, cierre='enviada', vistas=None):
    """Doble de la base para una entrega: registra acciones y partes; ``envios``: resultado de cada send_document."""
    papel = tmp_path / 'p.xlsx'
    papel.write_bytes(b'x')
    monkeypatch.setattr(rf, 'archivo_guardado', lambda _p, _r, ruta, sha: papel)
    estado = {'estado': 'listo', 'progreso': 'Listo.', 'titulo': 'Recategorización 2026-07', 'mensaje_id': 900,
              'archivos': archivos, 'activo': False, 'cancelable': False}
    vistas = iter(vistas) if vistas is not None else None
    acciones, partes = [], []

    def write(sql):
        accion = _accion(sql)
        if accion in ('parte', 'cerrar'):        # cada parte y el cierre llevan el número del reclamo vigente
            assert _datos(sql).pop('intento') == 4
        if accion == 'parte' and _datos(sql)['resultado'] == 'saliendo':
            acciones.append('saliendo')          # intención anotada antes de cada envío
            return [{'ok': True}]
        acciones.append(accion)
        if accion == 'parte':
            partes.append({k: v for k, v in _datos(sql).items() if k != 'intento'})
        if accion == 'cerrar':
            return [{'ok': True, 'entrega': cierre, 'reintento': cierre == 'pendiente'}]
        if accion == 'reclamar':
            return [{**estado, 'intento': 4}]
        if accion == 'estado':
            return [next(vistas) if vistas is not None and acciones.count('estado') > 1 else estado]
        return [{'ok': True}]
    flow = NS(clients_root=tmp_path, _write=Mock(side_effect=write))
    ad = _adapter()
    ad.send_document = AsyncMock(side_effect=envios)
    asyncio.run(rf.actualizar(flow, ad, 100, 7))
    return acciones, partes, ad


def _parte(n, entrega='pendiente'):
    return {'ruta': f'estudios/1/recategorizacion-monotributo/7/p{n}.xlsx', 'sha256': str(n) * 64, 'nombre': f'p{n}.xlsx',
            'parte': n, 'partes': 2, 'entrega': entrega}


def test_entrega_privada_parte_por_parte(monkeypatch, tmp_path):
    acciones, partes, ad = _entrega(tmp_path, monkeypatch, [_parte(1), _parte(2)], [NS(success=True), NS(success=True)])
    assert acciones == ['estado', 'mostrado', 'reclamar', 'estado', 'saliendo', 'parte', 'estado', 'saliendo', 'parte', 'cerrar']
    assert partes == [{'archivo': 'p1.xlsx', 'resultado': 'enviada'}, {'archivo': 'p2.xlsx', 'resultado': 'enviada'}]
    assert ad.send_document.await_args.kwargs['chat_id'] == '100'
    assert ad.send_document.await_args.kwargs['caption'].endswith('Parte 2 de 2')
    assert ad._bot.edit_message_text.await_args.kwargs['reply_markup'] is None
    assert ad.enviados == []                                     # sin avisos


def test_reintento_no_reenvia_lo_confirmado(monkeypatch, tmp_path):
    acciones, partes, ad = _entrega(tmp_path, monkeypatch, [_parte(1, 'enviada'), _parte(2, 'rechazada')], [NS(success=True)])
    assert ad.send_document.await_count == 1 and ad.send_document.await_args.kwargs['file_name'] == 'p2.xlsx'
    assert partes == [{'archivo': 'p2.xlsx', 'resultado': 'enviada'}]


def test_parcial_rechazado_queda_para_reintento_y_dudoso_se_avisa(monkeypatch, tmp_path):
    # La primera sale, la segunda falla: la base la vuelve a ofrecer (sin aviso todavía).
    _, partes, ad = _entrega(tmp_path, monkeypatch, [_parte(1), _parte(2)], [NS(success=True), NS(success=False)],
                             cierre='pendiente')
    assert [x['resultado'] for x in partes] == ['enviada', 'rechazada'] and ad.enviados == []
    # Pudo haber llegado: no se reenvía y se avisa con el pedido y el camino del panel.
    dudoso = NS(success=True, raw_response={'ambiguous': True})
    _, partes, ad = _entrega(tmp_path, monkeypatch, [_parte(1), _parte(2)], [NS(success=True), dudoso], cierre='incierta')
    assert [x['resultado'] for x in partes] == ['enviada', 'incierta']
    assert 'Pedido #7' in ad.enviados[-1][1] and rf.RUTA_PANEL in ad.enviados[-1][1]
    # Agotados los intentos: aviso de error.
    _, _, ad = _entrega(tmp_path, monkeypatch, [_parte(2, 'rechazada')], [NS(success=False)], cierre='error')
    assert ad.enviados[-1][1].startswith('Pedido #7: no pude entregarte el papel por Telegram.')


def test_alcance_revalidado_antes_de_cada_parte(monkeypatch, tmp_path):
    # Entre el reclamo y el envío el actor perdió a un contribuyente de la segunda parte: esa no sale.
    p1, p2 = _parte(1), _parte(2)
    sin_p2 = {'estado': 'listo', 'progreso': 'Listo.', 'titulo': 'R', 'mensaje_id': 900, 'archivos': [p1], 'activo': False}
    acciones, partes, ad = _entrega(tmp_path, monkeypatch, [p1, p2], [NS(success=True)], vistas=[sin_p2, sin_p2])
    assert ad.send_document.await_count == 1
    assert partes == [{'archivo': 'p1.xlsx', 'resultado': 'enviada'}]
    assert acciones[-1] == 'cerrar'


def test_reclamo_agotado_avisa_y_no_envia(monkeypatch, tmp_path):
    papel = tmp_path / 'p.xlsx'
    papel.write_bytes(b'x')
    estado = {'estado': 'listo', 'progreso': 'Listo.', 'titulo': 'R', 'mensaje_id': 900, 'archivos': [], 'activo': False}
    flow = NS(clients_root=tmp_path, _write=Mock(side_effect=lambda s: [estado] if _accion(s) == 'estado'
                                                   else [{'ok': False, 'entrega': 'error'}] if _accion(s) == 'reclamar' else [{'ok': True}]))
    ad = _adapter()
    asyncio.run(rf.actualizar(flow, ad, 100, 7))
    ad.send_document.assert_not_awaited()
    assert rf.RUTA_PANEL in ad.enviados[-1][1]


def test_marcar_todos_es_el_pedido_todos_del_panel():
    vistos = []
    flow, ad = _flow(lambda s: vistos.append(s) or ([{'estado': 'existente', 'id_pedido': 9}] if 'encolar' in s else [{'ok': True}])), _adapter()
    _en_lote(flow, {11, 12})

    async def escenario():
        await flow.callback(ad, _query(), 'rm:lc:n1', 100, None, '100')
        state = flow.states[flow._key(100, None, '100')]
        await flow.callback(ad, _query(), f'rm:v:{state.nonce}:{VUELTA}', 100, None, '100')
    asyncio.run(escenario())
    # Con todos marcados va como «todos» (sin ids): si el panel ya lo pidió, Telegram sigue ese pedido.
    assert vistos[0] == f"SELECT console.fn_recategorizacion_encolar_telegram(100,'{VUELTA}','todos',NULL::bigint[])::text;"
    assert 'Pedido #9' in ad.enviados[-1][1] and 'Ya estaba en curso' in ad.enviados[-1][1]


def test_en_curso_solo_actualiza_el_mensaje_con_cancelar():
    estado = {'estado': 'preparando', 'progreso': 'Consultando 1 de 3', 'titulo': 'Recategorización 2026-07',
              'mensaje_id': 900, 'archivos': [], 'activo': True, 'cancelable': True}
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


# --------------------------------------------------------------------------- dictamen 3652
@pytest.mark.parametrize('total', [2, 201, 450])
def test_marcar_todos_con_cartera_grande_es_todos(total):
    """«Marcar todos» + Listo con más de 200 elegibles sigue siendo el pedido «todos» del panel."""
    vistos = []
    flow, ad = _flow(lambda s: vistos.append(s) or ([{'estado': 'ok', 'id_pedido': 7}] if 'encolar' in s else [{'ok': True}])), _adapter()
    filas = [{'id_contribuyente': i, 'nombre': f'Caso {i:03}', 'cuit': '20000000001'} for i in range(1, total + 1)]
    flow._query = lambda _sql: [filas]

    async def escenario():
        await flow._abrir_lote(ad, _query(), 100, flow._key(100, None, '100'), '100', 'n1')
        state = flow.states[flow._key(100, None, '100')]
        assert state.lote.maximo >= total
        for accion in ('la', 'lc'):                     # el teclado cambia de nonce en cada toque
            await flow.callback(ad, _query(), f'rm:{accion}:{state.lote.nonce}', 100, None, '100')
        state = flow.states[flow._key(100, None, '100')]
        await flow.callback(ad, _query(), f'rm:v:{state.nonce}:{VUELTA}', 100, None, '100')

    asyncio.run(escenario())
    encolar = [s for s in vistos if 'encolar_telegram' in s]
    assert len(encolar) == 1 and ",'todos',NULL::bigint[]" in encolar[0]


def test_marcar_todos_con_tope_del_selector_sigue_siendo_todos():
    """El selector común conserva su tope de 200: «Marcar todos» sin filtro igual se pide como «todos»."""
    lote = Lote.desde_filas('n1', [{'id': i, 'nombre': f'Caso {i:03}'} for i in range(1, 202)])
    assert lote.accion('a') and len(lote.elegidos) == 200 and lote.todos
    lote.accion('u', '5')
    assert not lote.todos                               # desmarcar uno deja de ser «todos»
    filtrado = Lote.desde_filas('n2', [{'id': i, 'nombre': f'Caso {i:03}'} for i in range(1, 30)])
    filtrado.filtrar('Caso 01')
    filtrado.accion('a')
    assert not filtrado.todos                           # «todos» de un filtro es una selección


def test_corte_entre_envio_y_registro_no_reenvia(monkeypatch, tmp_path):
    """La parte sale, el registro del resultado se corta. La intención quedó anotada: al reclamar, la base la
    da por incierta y no se vuelve a mandar."""
    papel = tmp_path / 'p.xlsx'
    papel.write_bytes(b'x')
    monkeypatch.setattr(rf, 'archivo_guardado', lambda *_: papel)
    partes, cortar = {}, [True]

    def write(sql):
        accion = _accion(sql)
        if accion == 'parte':
            dato = _datos(sql)
            if dato['resultado'] != 'saliendo' and cortar[0]:
                raise ConnectionError('registro del resultado interrumpido')
            partes[dato['archivo']] = dato['resultado']
            return [{'ok': True}]
        if accion == 'reclamar':                        # como la base: «saliendo» pasa a incierta
            partes.update({k: 'incierta' for k, v in partes.items() if v == 'saliendo'})
        if accion == 'cerrar':
            return [{'ok': True, 'entrega': 'incierta'}]
        if accion in ('estado', 'reclamar'):
            return [{'titulo': 'R', 'progreso': 'Listo.', 'mensaje_id': 900, 'activo': False, 'cancelable': False,
                     'archivos': [{**_parte(1), 'entrega': partes.get('p1.xlsx', 'pendiente')}]}]
        return [{'ok': True}]

    flow, ad = NS(clients_root=tmp_path, _write=write), _adapter()
    ad.send_document = AsyncMock(return_value=NS(success=True))
    with pytest.raises(ConnectionError):
        asyncio.run(rf.actualizar(flow, ad, 100, 7))
    assert partes == {'p1.xlsx': 'saliendo'} and ad.send_document.await_count == 1
    cortar[0] = False
    asyncio.run(rf.actualizar(flow, ad, 100, 7))
    assert ad.send_document.await_count == 1 and partes == {'p1.xlsx': 'incierta'}
    assert rf.RUTA_PANEL in ad.enviados[-1][1]


def test_sin_intencion_anotada_no_se_envia(monkeypatch, tmp_path):
    papel = tmp_path / 'p.xlsx'
    papel.write_bytes(b'x')
    monkeypatch.setattr(rf, 'archivo_guardado', lambda *_: papel)

    def write(sql):
        accion = _accion(sql)
        if accion == 'parte':
            return [None]                               # la base no aceptó la anotación
        if accion == 'cerrar':
            return [{'ok': True, 'entrega': 'pendiente', 'reintento': True}]
        if accion in ('estado', 'reclamar'):
            return [{'titulo': 'R', 'progreso': 'Listo.', 'mensaje_id': 900, 'activo': False, 'cancelable': False,
                     'archivos': [_parte(1)]}]
        return [{'ok': True}]

    flow, ad = NS(clients_root=tmp_path, _write=write), _adapter()
    asyncio.run(rf.actualizar(flow, ad, 100, 7))
    ad.send_document.assert_not_awaited()


def _seguidor(tmp_path, monkeypatch, responder):
    """Doble de la base que reclama con el número 2; ``responder(accion, datos)`` decide parte y cierre."""
    papel = tmp_path / 'p.xlsx'
    papel.write_bytes(b'x')
    monkeypatch.setattr(rf, 'archivo_guardado', lambda *_: papel)
    estado = {'titulo': 'R', 'progreso': 'Listo.', 'mensaje_id': 900, 'activo': False, 'cancelable': False,
              'archivos': [_parte(1), _parte(2)]}
    vistos = []

    def write(sql):
        accion = _accion(sql)
        datos = _datos(sql) if accion in ('parte', 'cerrar') else {}
        vistos.append((accion, datos.get('resultado'), datos.get('intento')))
        if accion == 'reclamar':
            return [{**estado, 'intento': 2}]
        if accion == 'estado':
            return [estado]
        if accion in ('parte', 'cerrar'):
            return [responder(accion, datos)]
        return [{'ok': True}]
    flow, ad = NS(clients_root=tmp_path, _write=write), _adapter()
    ad.send_document = AsyncMock(return_value=NS(success=True))
    asyncio.run(rf.actualizar(flow, ad, 100, 7))
    return vistos, ad


def test_seguidor_vencido_no_autoriza_envio_ni_cierra_ni_avisa(monkeypatch, tmp_path):
    """Dictamen 3702: otro seguidor retomó la entrega; la base rechaza la reserva de éste."""
    vistos, ad = _seguidor(tmp_path, monkeypatch, lambda a, d: {'ok': False, 'reclamo': 'vencido'})
    ad.send_document.assert_not_awaited()
    assert ('parte', 'saliendo', 2) in vistos and not any(a == 'cerrar' for a, *_ in vistos)
    assert ad.enviados == []


def test_vencido_al_anotar_el_resultado_no_sigue_ni_cierra(monkeypatch, tmp_path):
    """La primera parte salió con el reclamo vigente; al anotar el resultado otro ya lo había retomado (y la dio
    por incierta): éste no manda la segunda, no cierra y no avisa."""
    def responder(accion, datos):
        return {'ok': True} if datos.get('resultado') == 'saliendo' else {'ok': False, 'reclamo': 'vencido'}
    vistos, ad = _seguidor(tmp_path, monkeypatch, responder)
    assert ad.send_document.await_count == 1
    assert [v for v in vistos if v[0] == 'parte'] == [('parte', 'saliendo', 2), ('parte', 'enviada', 2)]
    assert not any(a == 'cerrar' for a, *_ in vistos) and ad.enviados == []


def test_cierre_rechazado_por_reclamo_vencido_no_avisa(monkeypatch, tmp_path):
    vistos, ad = _seguidor(tmp_path, monkeypatch,
                           lambda a, d: {'ok': False, 'reclamo': 'vencido'} if a == 'cerrar' else {'ok': True})
    assert ad.send_document.await_count == 2 and ('cerrar', None, 2) in vistos and ad.enviados == []


@pytest.mark.parametrize('inciertas,texto', [(0, 'no pude entregarte el papel por Telegram'),
                                             (1, 'no pude confirmar si uno llegó'),
                                             (2, 'no pude confirmar si alguno llegó')])
def test_agotado_avisa_las_partes_dudosas(monkeypatch, tmp_path, inciertas, texto):
    estado = {'estado': 'listo', 'progreso': 'Listo.', 'titulo': 'R', 'mensaje_id': 900, 'archivos': [], 'activo': False}
    flow = NS(clients_root=tmp_path, _write=Mock(side_effect=lambda s: [estado] if _accion(s) == 'estado'
              else [{'ok': False, 'entrega': 'error', 'inciertas': inciertas}] if _accion(s) == 'reclamar' else [{'ok': True}]))
    ad = _adapter()
    asyncio.run(rf.actualizar(flow, ad, 100, 7))
    ad.send_document.assert_not_awaited()
    assert texto in ad.enviados[-1][1] and rf.RUTA_PANEL in ad.enviados[-1][1]
