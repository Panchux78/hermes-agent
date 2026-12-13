import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import unittest
from openpyxl import load_workbook
from plugins.platforms.telegram.contributor_selector import CONTRIBUTOR_PROMPT, route_active_selection
from plugins.platforms.telegram.vep_mes_flow import VepMesFlow

class VepTelegram(unittest.IsolatedAsyncioTestCase):
    async def test_nombre_sin_reply_sigue_por_la_botonera(self):
        from plugins.platforms.telegram.adapter import TelegramAdapter

        flow = VepMesFlow()
        chat = SimpleNamespace(type='private', id=123)
        persona = SimpleNamespace(id=123)
        botonera = SimpleNamespace(chat=chat, reply_text=AsyncMock(return_value=SimpleNamespace(message_id=80)))
        query = SimpleNamespace(message=botonera, from_user=persona, answer=AsyncMock())
        datos = {'id': 4, 'mes': '2026-12', 'pendientes': 1, 'clientes': [], 'impuestos': []}
        clientes = [
            {'id': 7, 'nombre': 'Cliente sintético Norte', 'cuit': '20000000001'},
            {'id': 8, 'nombre': 'Cliente sintético Sur', 'cuit': '20000000002'},
        ]
        flow._clientes = AsyncMock(return_value=clientes)
        flow.operar = AsyncMock(side_effect=[{'id': 4}, datos])
        await flow.callback(query, 'vm:buscar')
        self.assertEqual(botonera.reply_text.await_args.args[0], CONTRIBUTOR_PROMPT)
        chat_msg = SimpleNamespace(chat=chat, chat_id=123, from_user=persona, reply_to_message=None,
                                   text='Cliente sintético', reply_text=AsyncMock())
        update = SimpleNamespace(message=chat_msg)
        otros = SimpleNamespace(text=AsyncMock(return_value=False), states={},
                              _key=lambda chat, tema, actor: (chat, tema, actor))
        adapter = SimpleNamespace(
            _effective_update_message=lambda evento: evento.message,
            _is_user_authorized_from_message=Mock(return_value=True),
            consume_vault_code_reply=AsyncMock(return_value=False),
            _vep_mes_flow=flow, _gate_or_observe=Mock(return_value=False),
            _pdf_security_flow=otros, _agip_ddjj_flow=otros, _portal_iva_flow=otros,
            _vencimientos_flow=otros, _constancias_flow=otros,
        )
        await TelegramAdapter._handle_text_message(adapter, update, SimpleNamespace())
        adapter._gate_or_observe.assert_not_called()
        flow._clientes.assert_awaited_once_with(123, 'Cliente sintético')
        flow.operar.assert_not_awaited()
        teclado = chat_msg.reply_text.await_args.kwargs['reply_markup'].inline_keyboard
        opciones = [boton.callback_data for fila in teclado for boton in fila
                    if boton.callback_data.startswith('vm:select:')]
        nonce = flow.sesiones[123]['selector_nonce']
        self.assertEqual(set(opciones), {f'vm:select:{nonce}:7', f'vm:select:{nonce}:8'})
        await flow.callback(query, f'vm:select:{nonce}:9')
        flow.operar.assert_not_awaited()
        await flow.callback(query, f'vm:select:{nonce}:7')
        flow.operar.assert_any_await(123, 'iniciar', mes=flow.sesiones[123]['mes'], cliente=7)
        self.assertIn('Consulta #4', botonera.reply_text.await_args.args[0])
        self.assertFalse(await flow.text(chat_msg))

    async def test_busqueda_conserva_hasta_50_resultados_de_vep(self):
        flow = VepMesFlow()
        chat = SimpleNamespace(type='private', id=123)
        person = SimpleNamespace(id=123)
        message = SimpleNamespace(chat=chat, from_user=person, reply_to_message=None,
                                  text='Cliente', reply_text=AsyncMock(return_value=SimpleNamespace(message_id=80)))
        query = SimpleNamespace(message=message, from_user=person, answer=AsyncMock())
        eligible = [{'id': ident, 'nombre': f'Cliente B {ident}', 'cuit': f'30000000{ident:03}'}
                    for ident in range(20, 70)]
        flow._clientes = AsyncMock(return_value=eligible)
        flow.operar = AsyncMock(return_value={'id': 4})
        flow.resultado = AsyncMock()
        await flow.callback(query, 'vm:buscar')
        self.assertTrue(await flow.text(message))
        flow._clientes.assert_awaited_once_with(123, 'Cliente')
        flow.operar.assert_not_awaited()
        keyboard = message.reply_text.await_args.kwargs['reply_markup'].inline_keyboard
        buttons = {int(btn.callback_data.rsplit(':', 1)[1]): btn.callback_data
                   for row in keyboard for btn in row if btn.callback_data.startswith('vm:select:')}
        self.assertEqual(list(buttons), list(range(20, 70)))
        await flow.callback(query, buttons[69])
        flow.operar.assert_any_await(123, 'iniciar', mes=flow.sesiones[123]['mes'], cliente=69)

    async def test_texto_fuera_de_la_busqueda_no_se_desvia(self):
        flow = VepMesFlow()
        msg = SimpleNamespace(chat=SimpleNamespace(type='private', id=123), chat_id=123,
                              from_user=SimpleNamespace(id=123),
                              reply_text=AsyncMock(return_value=SimpleNamespace(message_id=80)),
                              text='Cliente sintético', reply_to_message=None)
        query = SimpleNamespace(message=msg, from_user=msg.from_user, answer=AsyncMock())
        adapter = SimpleNamespace(_vep_mes_flow=flow)
        flow._clientes = AsyncMock()
        flow.operar = AsyncMock(return_value=[])
        await flow.callback(query, 'vm:buscar')
        msg.reply_to_message = SimpleNamespace(message_id=81)
        self.assertFalse(await route_active_selection(adapter, msg))
        self.assertFalse(await flow.text(msg))
        self.assertEqual(flow.sesiones[123]['campo'], 'buscar')
        msg.reply_to_message = None
        msg.chat.type = 'group'
        self.assertFalse(await route_active_selection(adapter, msg))
        self.assertFalse(await flow.text(msg))
        msg.chat.type = 'private'
        msg.from_user = SimpleNamespace(id=124)
        self.assertFalse(await route_active_selection(adapter, msg))
        self.assertFalse(await flow.text(msg))
        msg.from_user = query.from_user
        flow.cancelar_entrada(123)
        self.assertFalse(await route_active_selection(adapter, msg))
        self.assertFalse(await flow.text(msg))
        await flow.callback(query, 'vm:buscar')
        flow.sesiones[123]['hasta'] = 0
        self.assertFalse(await flow.text(msg))
        self.assertTrue(await route_active_selection(adapter, msg))
        self.assertIn('La selección venció', msg.reply_text.await_args.args[0])
        await flow.callback(query, 'vm:dia')
        self.assertFalse(await route_active_selection(adapter, msg))
        self.assertFalse(await flow.text(msg))
        flow.sesiones[123]['config'] = {'dia': 1}
        flow.config = AsyncMock()
        msg.reply_to_message = SimpleNamespace(message_id=80)
        msg.text = '12'
        self.assertTrue(await flow.text(msg, solo_preferencia=True))
        self.assertEqual(flow.sesiones[123]['config']['dia'], 12)
        flow.config.assert_awaited_once()
        flow._clientes.assert_not_awaited()
        flow.operar.assert_not_awaited()

    async def test_solo_un_cliente_sin_cartera(self):
        flow = VepMesFlow()
        msg = SimpleNamespace(chat=SimpleNamespace(type='private', id=123), reply_text=AsyncMock())
        query = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=123), answer=AsyncMock())
        flow.operar = AsyncMock(side_effect=[[], {'editable': True}] * 2)
        await flow.callback(query, 'vm:start')
        # Un teclado anterior sigue tocable después de instalar la corrección.
        await flow.callback(query, 'vm:cartera')
        teclado = msg.reply_text.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertEqual([(fila[0].text, fila[0].callback_data) for fila in teclado], [
            ('Elegir mes', 'vm:mes'),
            ('Consultar ARCA', 'vm:buscar'),
            ('Preferencias del estudio', 'vm:config'),
        ])
        self.assertEqual([op.args[1] for op in flow.operar.await_args_list], ['recientes', 'config'] * 2)

    async def test_excel_de_un_cliente_separa_avisos_de_las_obligaciones(self):
        flow=VepMesFlow()
        cliente={'nombre':'Cliente sintético','agenda_vigente':False,'agenda':[],'progreso':'ARCA sin respuesta'}
        datos={'id':4,'mes':'2026-12','pendientes':0,'clientes':[cliente],'impuestos':['iva']}
        persona=SimpleNamespace(id=123)
        msg=SimpleNamespace(chat=SimpleNamespace(type='private',id=123),from_user=persona,
                            text='Cliente sintético',reply_to_message=None,reply_document=AsyncMock(),
                            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=80)))
        query=SimpleNamespace(message=msg,from_user=persona,answer=AsyncMock())
        operar=AsyncMock(side_effect=[{'id':4},datos,datos])
        flow.operar=operar
        flow._clientes=AsyncMock(return_value=[
            {'id':7,'nombre':'Cliente sintético Norte','cuit':'20000000001'},
            {'id':8,'nombre':'Cliente sintético Sur','cuit':'20000000002'},
        ])
        await flow.callback(query,'vm:buscar')
        self.assertTrue(await flow.text(msg))
        teclado=msg.reply_text.await_args.kwargs['reply_markup'].inline_keyboard
        [consulta]=[boton.callback_data for fila in teclado for boton in fila
                    if boton.callback_data.startswith('vm:select:') and boton.callback_data.endswith(':7')]
        await flow.callback(query,consulta)
        assert 'ARCA sin respuesta' in msg.reply_text.await_args.args[0]
        await flow.callback(query,'vm:excel:4')
        doc=msg.reply_document.await_args.kwargs
        assert doc['filename']=='VEP-2026-12.xlsx'
        libro=load_workbook(io.BytesIO(doc['document']))
        assert libro.sheetnames==['Del mes','Deuda anterior','Por verificar','Avisos']
        assert libro['Por verificar'].max_row == 1
        assert libro['Avisos']['A2'].value=='Cliente sintético'
        libro.close()
        assert operar.await_args_list[0].kwargs['cliente'] == 7

    async def test_resultado_formatea_importe_muestra_vep_y_separa_f931(self):
        flow = VepMesFlow()
        fila = dict(impuesto_codigo='30', impuesto='IVA', concepto='DDJJ', periodo='20261100',
                    anticipo_cuota='', deuda='891,157.09')
        f931 = dict(fila, impuesto_codigo='301', impuesto='F.931 · Contribuciones')
        agenda = dict(id_impuesto='30', id_concepto='19', periodo='20261100', anticipo_cuota='',
                      fecha='2026-12-18')
        seti = dict(completa=False, paginas_completas=True, sin_detalle=[{}], items=[
            dict(impuesto='30', concepto='19', subconcepto='19', periodo='20261100', cuota='',
                 importe='891.157,09', numero='90000123', estado='Nuevo'),
        ])
        cliente = dict(nombre='Cliente sintético', fuente=dict(sct=[fila, f931], seti=seti, agenda=[
            agenda, dict(agenda, id_impuesto='301'),
        ]))
        flow.operar = AsyncMock(return_value=dict(id=4, mes='2026-12', pendientes=0, impuestos=['iva'], clientes=[cliente]))
        msg = SimpleNamespace(reply_text=AsyncMock())
        await flow.resultado(msg, 123, 4, 0)
        await_msg = msg.reply_text.await_args.args[0]
        self.assertIn('$ 891.157,09', await_msg)
        self.assertIn('VEP 90000123', await_msg)
        self.assertIn('F.931 informativo · Cliente sintético · F.931 · Contribuciones', await_msg)
        self.assertIn('Aviso · Cliente sintético · Consulta de SETI parcial', await_msg)
        flow.operar.assert_awaited_once_with(123, 'leer', id=4)

    async def test_selector_dos_meses(self):
        flow=VepMesFlow()
        msg=SimpleNamespace(chat=SimpleNamespace(type='private',id=123),reply_text=AsyncMock())
        query=SimpleNamespace(message=msg,from_user=SimpleNamespace(id=123),answer=AsyncMock())
        flow.operar=AsyncMock(return_value=['2026-12','2027-01'])
        for accion in ('vm:mes','vm:mes:2028-01'):
            await flow.callback(query,accion)
            botones=msg.reply_text.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertEqual([b[0].callback_data for b in botones],['vm:mes:2026-12','vm:mes:2027-01'])

    async def test_aviso_entregado_una_vez(self):
        from unittest.mock import Mock
        from plugins.platforms.telegram.consultas_arca_cola import actualizar
        flow=SimpleNamespace(_write_query=Mock(side_effect=[[{'mes':'2026-12'}],[{'ok':True}],[]]),_send=AsyncMock())
        for _ in range(2):
            await actualizar(flow,None,4263,55,'vep_mes')
        flow._send.assert_awaited_once()
        self.assertIn('VEP del mes',flow._send.await_args.args[2])
        self.assertEqual(flow._send.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data,'vm:ver:55:0')
