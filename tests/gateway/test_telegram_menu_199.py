"""#199: un solo menú para el panel y Telegram, y autorización expresa de lo que cambia algo en un organismo."""
import asyncio
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.platforms.telegram import autorizacion_fiscal
from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.menu_buttons import MENU_ALIAS, MENU_DIRECTO, MENU_PAGINAS, PANEL_RUTAS, panel_url
from plugins.platforms.telegram.preparar_lote_flow import PrepararLoteFlow
from plugins.platforms.telegram.provinciales_iibb import PAGINAS, PROVINCIAS
from tests.gateway.period_helpers import confirm_period
from tests.gateway.test_lote_191 import adapter, botones, flujo, msg, query

CHECKOUT = os.environ.get('CONTABOT_CHECKOUT')
HUELLA = 'ab' * 32
PASOS = {'arca_libros', 'comarb_presentadas'}
TEXTO = {'tipo': 'carga', 'version': '2026-12-07', 'casilla': 'Declaro haber revisado la información seleccionada y autorizo expresamente.',
         'cartel_titulo': 'OPERACIÓN NO AUTORIZADA', 'cartel_cuerpo': 'No es posible continuar sin la autorización expresa del usuario.'}


@pytest.fixture(autouse=True)
def teclados(monkeypatch):
    import plugins.platforms.telegram.adapter as a
    import plugins.platforms.telegram.comarb_deducciones_flow as cdf
    import plugins.platforms.telegram.contributor_selector as ls
    for module in (a, ls, cdf, autorizacion_fiscal):
        monkeypatch.setattr(module, 'InlineKeyboardButton', lambda text, callback_data=None, url=None: SimpleNamespace(text=text, callback_data=callback_data, url=url))
        monkeypatch.setattr(module, 'InlineKeyboardMarkup', lambda rows: SimpleNamespace(inline_keyboard=rows))
    monkeypatch.setenv('CONTABOT_PANEL_ORIGIN', '')  # sin enlace, salvo en la prueba que lo mira


def visible(text):
    return text.rstrip(' ⠀').split('  ', 1)[1]


def arbol(page='main', camino=()):
    """Caminos de todas las entradas, leídos del teclado como los ve el usuario técnico."""
    salida = []
    for row in TelegramAdapter._menu_panel_keyboard(page, show_administration=True).inline_keyboard:
        for b in row:
            nombre = visible(b.text)
            if nombre in ('Volver', 'Cerrar', 'Abrir en el panel'):
                continue
            salida.append((*camino, nombre))
            # «Formato» de Libros IVA y «Período» de DDJJ presentadas son pasos de la función, no entradas.
            if b.callback_data.startswith('om:') and b.callback_data[3:] not in PASOS:
                salida += arbol(b.callback_data[3:], (*camino, nombre))
    return salida


def test_el_arbol_es_el_del_documento_canonico():
    if not CHECKOUT:
        raise RuntimeError('Indicá CONTABOT_CHECKOUT para el contrato de menú')
    bloque = (Path(CHECKOUT) / 'documentos/workspace/menu-telegram-canonico.md').read_text().split('## Estructura funcional vigente')[1].split('```')[1]
    esperado, pila = [], []
    for linea in bloque.splitlines():
        m = re.match(r'^((?:│   |    )*)[├└]── (.+)$', linea)
        if not m:
            continue
        nivel = len(m[1]) // 4
        nombre = re.split(r' → (?!Excel$)(?=\S)| \(| — ', m[2])[0]
        nombre = re.sub(r'^[^\wÁÉÍÓÚáéíóú]+ ', '', nombre) if not nombre[0].isalnum() else nombre
        if m[2].startswith(('Resumen bancario → Excel', 'Lote de resúmenes bancarios → Excel')):
            nombre = m[2]
        pila[nivel:] = [nombre.strip()]
        esperado.append(tuple(pila))
    assert arbol() == esperado


def test_la_ultima_fila_es_volver_y_cerrar_y_ninguna_pagina_queda_sin_salida():
    for page in [*MENU_PAGINAS, *PAGINAS, *MENU_ALIAS]:
        rows = TelegramAdapter._menu_panel_keyboard(page, show_administration=True).inline_keyboard
        ultima = [(visible(b.text), b.callback_data) for b in rows[-1]]
        if MENU_ALIAS.get(page, page) == 'main':
            assert ultima == [('Ayuda', 'om:ayuda')]  # el principal no tiene a dónde volver
            continue
        assert [n for n, _ in ultima] == ['Volver', 'Cerrar'] and ultima[1][1] == 'om:close'
        assert ultima[0][1][3:] in MENU_PAGINAS
        assert all(len(row) == 1 for row in rows[:-1])
        assert len(TelegramAdapter._menu_panel_title(page).encode('utf-16-le')) // 2 <= 1024
        for row in rows:
            for b in row:
                assert b.callback_data and len(b.callback_data.encode()) <= 64


def test_administracion_va_antes_de_ayuda_y_solo_para_el_usuario_tecnico():
    tecnico = [visible(r[0].text) for r in TelegramAdapter._menu_panel_keyboard('main', show_administration=True).inline_keyboard]
    comun = [visible(r[0].text) for r in TelegramAdapter._menu_panel_keyboard('main').inline_keyboard]
    assert tecnico == ['Organismos fiscales', 'Bancos', 'Contabilidad', 'Herramientas', 'Administración', 'Ayuda']
    assert comun == ['Organismos fiscales', 'Bancos', 'Contabilidad', 'Herramientas', 'Ayuda']


def test_solo_arca_muestra_etapas_y_no_hay_botones_que_no_llevan_a_nada():
    nombres = lambda page: [visible(r[0].text) for r in TelegramAdapter._menu_panel_keyboard(page).inline_keyboard[:-1]]
    assert nombres('arca') == ['Consultar', 'Preparar']
    assert nombres('agip') == ['DDJJ de IIBB', 'Retenciones y Percepciones']
    assert nombres('comarb') == ['Deducciones de IIBB', 'DDJJ presentadas', 'Actividades para SIFERE', 'Padrón y coeficientes']
    todas = {n for camino in arbol() for n in camino}
    assert not todas & {'Presentar', 'Un cliente', 'Elegir clientes', 'Cartera de IIBB', 'Preparar período nuevo',
                        'Lote de Libros IVA', 'CSV de períodos presentados', 'Padrón ACT/Dom', 'Padrón desde Excel'}


def test_los_botones_de_mensajes_anteriores_siguen_llevando_a_un_lugar():
    # Páginas que ya no están en el árbol: muestran el nivel equivalente.
    for vieja, nueva in MENU_ALIAS.items():
        assert nueva in MENU_PAGINAS
        assert TelegramAdapter._menu_panel_title(vieja) == TelegramAdapter._menu_panel_title(nueva)
    # «Presentar» de ARCA explica por qué ya no está y ofrece lo que sí hay.
    assert 'todavía no presenta' in TelegramAdapter._menu_panel_title('arca_presentar')
    assert [b.callback_data for r in TelegramAdapter._menu_panel_keyboard('arca_presentar').inline_keyboard[:-1] for b in r] == ['om:arca_consultar', 'om:arca_preparar']
    # Entradas con una sola función, y los viejos «Un cliente / Elegir clientes», abren el selector.
    assert MENU_DIRECTO['om:arca_preparar_nuevo'] == 'pp:lote' and MENU_DIRECTO['om:comarb_deducciones'] == 'cd:lote'
    for codigo, (_, _, prefijo) in PROVINCIAS.items():
        for sufijo in ('', '_consultar', '_retenciones', '_preparar', '_presentar'):
            assert MENU_DIRECTO[f'om:{codigo}{sufijo}'] == f'{prefijo}:lote'


def test_lo_que_solo_corre_en_el_panel_lo_dice_y_ofrece_abrirlo(monkeypatch):
    for page in PANEL_RUTAS:
        assert 'se usa en el panel' in TelegramAdapter._menu_panel_title(page)
        assert panel_url(page) is None
        assert len(TelegramAdapter._menu_panel_keyboard(page).inline_keyboard) == 1
    # Por defecto el bot usa el mismo origen público que la consola; el equipo puede declarar otro.
    monkeypatch.delenv('CONTABOT_PANEL_ORIGIN')
    assert panel_url('panel_despachos') == 'https://contabot.vectux.com/operaciones/despachos'
    monkeypatch.setenv('CONTABOT_PANEL_ORIGIN', 'https://panel.example')
    rows = TelegramAdapter._menu_panel_keyboard('panel_f8010').inline_keyboard
    assert (visible(rows[0][0].text), rows[0][0].url, rows[0][0].callback_data) == ('Abrir en el panel', 'https://panel.example/operaciones/f8010', None)
    assert 'no cambia nada' in TelegramAdapter._menu_panel_title('panel_f8010')
    monkeypatch.setenv('CONTABOT_PANEL_ORIGIN', 'http://sin-cifrar.example')
    assert panel_url('panel_f8010') is None


def test_el_enlace_al_panel_se_ofrece_solo_a_quien_tiene_el_permiso(monkeypatch):
    from plugins.platforms.telegram.menu_buttons import PANEL_PERMISOS
    assert PANEL_PERMISOS.keys() == PANEL_RUTAS.keys()

    async def scenario():
        pedidos = []
        def permiso(user, codigo):
            pedidos.append(codigo)
            if codigo == 'documentos.ver':
                raise PermissionError(codigo)
        a = object.__new__(TelegramAdapter)
        a.config = SimpleNamespace(extra={})
        a._comarb_deducciones_flow = SimpleNamespace(_scope=lambda: SimpleNamespace(require_actor=lambda u: None, require_permission=permiso))
        q = SimpleNamespace(from_user=SimpleNamespace(id=42), answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(photo=None))
        # F.8010 pide ver contribuyentes, ver documentos y ejecutar: sin uno, no se muestra la pantalla ni el enlace.
        await a._handle_operational_menu_callback(q, 'om:panel_f8010')
        assert pedidos == ['contribuyentes.ver', 'documentos.ver']
        q.answer.assert_awaited_once_with(text='Tu usuario no tiene permiso para usar esta función.', show_alert=True)
        q.edit_message_text.assert_not_awaited()
        # Despachos sólo pide ejecutar: se muestra.
        q2 = SimpleNamespace(from_user=SimpleNamespace(id=42), answer=AsyncMock(), edit_message_text=AsyncMock(),
                             message=SimpleNamespace(photo=None))
        await a._handle_operational_menu_callback(q2, 'om:panel_despachos')
        assert 'Despachos de importación' in q2.edit_message_text.await_args.args[0]
    asyncio.run(scenario())


def test_el_selector_ofrece_la_cartera_sin_ser_una_entrada_del_menu():
    from plugins.platforms.telegram.comarb_deducciones_flow import ComarbDeduccionesFlow
    async def scenario():
        filas = [{'id': i, 'nombre': f'Empresa Sintética {i:02d}', 'cuit': f'300000000{i:02d}', 'asignado': False} for i in range(1, 4)]
        f, fake = flujo(ComarbDeduccionesFlow, [filas])
        a = adapter()
        await f.callback(a, query('cd:lote'), 'cd:lote', 42, None, '42')
        enviado = a._bot.send_message.await_args.kwargs
        assert enviado['text'].startswith('COMARB › Deducciones de IIBB\nContribuyentes')
        pares = botones(enviado['reply_markup'])
        n = f.states[f._key(42, None, '42')].nonce
        assert ('📋  Toda la cartera de IIBB', f'cd:cartera:{n}') in pares and visible(pares[-1][0]) == 'Cancelar'
        await f.callback(a, query(f'cd:lt:{n}:1'), f'cd:lt:{n}:1', 42, None, '42')
        # Con alguien tildado, «toda la cartera» deja de ofrecerse: no hay dos alcances a la vez.
        assert f.states[f._key(42, None, '42')].lote.marcados == {1}
    asyncio.run(scenario())


def _preparar(respuesta_final):
    filas = [{'id': 1, 'nombre': 'RI Sintético', 'cuit': '30000000017', 'elegible': True}]
    cfg = dict(faltantes=[], valor=dict(prorrateo=False, modalidad=None, importador=False, tipo_importacion=None, exportador=False))
    revision = {'estado': 'ok', 'texto': TEXTO, 'huella': HUELLA,
                'registros': [{'id_contribuyente': 1, 'contribuyente': 'RI Sintético', 'cuit': '30000000017', 'periodo': '10/2026',
                               'operacion': 'Crear el período en Portal IVA e importar los comprobantes', 'configuracion': cfg['valor']}]}
    return flujo(PrepararLoteFlow, [filas, [[dict(nombre='RI Sintético', configuracion=cfg)]], [revision], *respuesta_final])


async def _hasta_la_autorizacion(f, a):
    await f.callback(a, query('pp:lote'), 'pp:lote', 42, None, '42')
    n = f.states[f._key(42, None, '42')].nonce
    mark = query(f'pp:la:{n}')
    await f.callback(a, mark, mark.data, 42, None, '42')
    current = next(cb for _, cb in botones(mark.edit_message_text.await_args.kwargs['reply_markup']) if cb.startswith('pp:lc:'))
    await f.callback(a, query(current), current, 42, None, '42')
    n = f.states[f._key(42, None, '42')].nonce
    m = msg('10/2026'); await f.text(a, m); await confirm_period(f, a, 42, '42')
    return n, m


def test_portal_iva_no_encola_sin_marcar_la_casilla():
    async def scenario():
        f, fake = _preparar([])
        a = adapter()
        n, m = await _hasta_la_autorizacion(f, a)
        assert fake.sql[-1] == "SELECT console.fn_portal_iva_preparar_revision_telegram(42,'10/2026',ARRAY[1]::bigint[])::text;"
        texto, teclado = m.reply_text.await_args.args[0], m.reply_text.await_args.kwargs['reply_markup']
        assert 'RI Sintético · CUIT 30000000017 · 10/2026' in texto and f"☐ {TEXTO['casilla']}" in texto
        assert [cb for _, cb in botones(teclado)] == [f'pp:am:{n}', f'pp:au:{n}', f'pp:cancel:{n}']
        q = query(f'pp:au:{n}')
        await f.callback(a, q, f'pp:au:{n}', 42, None, '42')
        # El cartel de la contadora; nada llegó a la base y la casilla sigue sin marcar.
        assert q.answer.await_args.args[0].startswith('OPERACIÓN NO AUTORIZADA') and q.answer.await_args.kwargs == {'show_alert': True}
        assert len(fake.sql) == 3 and not fake.answers
        assert f.states[f._key(42, None, '42')].autorizacion['marcada'] is False
        # Escribir en el chat no autoriza.
        otro = msg('sí, autorizo'); await f.text(a, otro)
        assert 'No se cambió nada en ARCA' in otro.reply_text.await_args.args[0] and len(fake.sql) == 3
    asyncio.run(scenario())


def test_portal_iva_encola_con_la_casilla_marcada_y_la_huella_revisada():
    async def scenario():
        f, fake = _preparar([[{'estado': 'encolada', 'id_lectura': 8, 'solicitados': 1, 'no_incluidos': []}]])
        a = adapter()
        n, _ = await _hasta_la_autorizacion(f, a)
        q = query(f'pp:am:{n}')
        await f.callback(a, q, f'pp:am:{n}', 42, None, '42')
        assert f"☑ {TEXTO['casilla']}" in q.edit_message_text.await_args.args[0]
        await f.callback(a, query(f'pp:au:{n}'), f'pp:au:{n}', 42, None, '42')
        assert fake.sql[-1] == ("SELECT console.fn_portal_iva_preparar_lote_telegram_v3(42,'10/2026',ARRAY[1]::bigint[],"
                                '\'{"acepta": true, "texto_version": "2026-12-07", "huella": "' + HUELLA + '"}\'::jsonb)::text;')
        assert 'En espera de Portal IVA.' in a._bot.send_message.await_args.kwargs['text']
        # La autorización es de ese pedido: el botón ya no sirve para otro.
        viejo = query(f'pp:au:{n}')
        await f.callback(a, viejo, f'pp:au:{n}', 42, None, '42')
        assert viejo.answer.await_args.kwargs == {'show_alert': True} and len(fake.sql) == 4
    asyncio.run(scenario())


def test_portal_iva_actualiza_la_revision_y_pide_otra_aceptacion():
    async def scenario():
        revision = {'estado': 'ok', 'texto': TEXTO, 'huella': 'bc' * 32,
                    'registros': [{'id_contribuyente': 1, 'contribuyente': 'RI Sintético', 'cuit': '30000000017',
                                   'periodo': '10/2026', 'configuracion': {'prorrateo': True, 'modalidad': 'global',
                                                                          'importador': False, 'exportador': False}}]}
        f, fake = _preparar([[{'estado': 'autorizacion_invalidada'}], [revision],
                            [{'estado': 'encolada', 'id_lectura': 8, 'solicitados': 1, 'no_incluidos': []}]])
        a = adapter()
        n, _ = await _hasta_la_autorizacion(f, a)
        await f.callback(a, query(f'pp:am:{n}'), f'pp:am:{n}', 42, None, '42')
        await f.callback(a, query(f'pp:au:{n}'), f'pp:au:{n}', 42, None, '42')
        texto = a._bot.send_message.await_args.kwargs['text']
        assert 'Revisión actualizada. No se inició la preparación.' in texto
        assert 'Prorrateo: sí · global' in texto and f"☐ {TEXTO['casilla']}" in texto
        estado = f.states[f._key(42, None, '42')]
        nuevo = estado.nonce
        assert nuevo != n and estado.periodo == '10/2026' and not f._watch.await_count
        assert estado.autorizacion['marcada'] is False and estado.autorizacion['huella'] == revision['huella']
        for intento in (n, nuevo):
            await f.callback(a, query(f'pp:au:{intento}'), f'pp:au:{intento}', 42, None, '42')
        assert len(fake.sql) == 5 and not f._watch.await_count
        await f.callback(a, query(f'pp:am:{nuevo}'), f'pp:am:{nuevo}', 42, None, '42')
        await f.callback(a, query(f'pp:au:{nuevo}'), f'pp:au:{nuevo}', 42, None, '42')
        assert revision['huella'] in fake.sql[-1]
        assert 'En espera de Portal IVA.' in a._bot.send_message.await_args.kwargs['text']
    asyncio.run(scenario())


def test_la_casilla_nace_sin_marcar_y_la_revision_sin_texto_o_huella_no_se_ofrece():
    assert autorizacion_fiscal.nueva({'texto': TEXTO, 'huella': HUELLA})['marcada'] is False
    for malo in (None, {}, {'texto': TEXTO, 'huella': None}, {'texto': TEXTO, 'huella': 'zz'},
                 {'texto': {**TEXTO, 'casilla': ' '}, 'huella': HUELLA}, {'texto': {**TEXTO, 'version': "x' OR 1=1"}, 'huella': HUELLA}):
        assert autorizacion_fiscal.nueva(malo) is None


def test_facturacion_no_emite_sin_marcar_la_casilla(monkeypatch):
    import plugins.platforms.telegram.facturacion_flow as ff
    monkeypatch.setattr(ff, 'InlineKeyboardButton', lambda text, callback_data=None: SimpleNamespace(text=text, callback_data=callback_data))
    monkeypatch.setattr(ff, 'InlineKeyboardMarkup', lambda rows: SimpleNamespace(inline_keyboard=rows))
    monkeypatch.setattr(ff, 'cargar', lambda nombre: SimpleNamespace())
    monkeypatch.setattr(ff, 'origen_callback_confirmado', lambda actor: 'origen-de-prueba')

    async def scenario():
        flow = object.__new__(ff.FacturacionFlow)
        flow.confirmaciones, flow.busy, flow.jobs = {}, set(), {}
        flow._actor = lambda user: 42
        llamadas = []
        flow._emision = lambda actor, jid, action, data=None, origin=None: llamadas.append((action, data)) or {'estado': 'autorizacion_invalidada'}
        aut = autorizacion_fiscal.nueva({'texto': {**TEXTO, 'tipo': 'emision', 'cartel_titulo': 'EMISIÓN NO AUTORIZADA'}, 'huella': HUELLA})
        aut['detalle'] = 'Revisá antes de emitir:\n\nFactura B sintética'
        nonce = 'nonce_ficticio'
        flow.confirmaciones[('42', '42')] = (77, nonce, ff.monotonic() + 60, [2], 900, aut)
        assert [b.callback_data for r in flow._teclado_emision(77, nonce, aut).inline_keyboard for b in r] == [f'fe:am:77:{nonce}', f'fe:emit:77:{nonce}']
        def q(data):
            return SimpleNamespace(data=data, answer=AsyncMock(), from_user=SimpleNamespace(id=42), edit_message_text=AsyncMock(),
                                   message=SimpleNamespace(message_id=900, reply_text=AsyncMock()))
        cb = {'chat_id': 42, 'chat_type': 'private'}
        sin = q(f'fe:emit:77:{nonce}')
        await flow.callback(sin, sin.data, cb)
        assert not llamadas and sin.answer.await_args.kwargs == {'show_alert': True}
        assert ('42', '42') in flow.confirmaciones
        marcar = q(f'fe:am:77:{nonce}')
        await flow.callback(marcar, marcar.data, cb)
        assert '☑' in marcar.edit_message_text.await_args.args[0]
        con = q(f'fe:emit:77:{nonce}')
        await flow.callback(con, con.data, cb)
        assert llamadas == [('emitir', {'confirmo': True, 'filas': [2],
                                        'autorizacion': {'acepta': True, 'texto_version': '2026-12-07', 'huella': HUELLA}})]
        # La base dijo que la información cambió: no hay emisión en curso y se avisa.
        assert con.message.reply_text.await_args.args[0] == autorizacion_fiscal.INVALIDADA and not flow.jobs
    asyncio.run(scenario())
