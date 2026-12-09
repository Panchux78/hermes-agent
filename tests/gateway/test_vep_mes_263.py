import io
from types import SimpleNamespace
from unittest.mock import AsyncMock
import unittest
from openpyxl import load_workbook
from plugins.platforms.telegram.vep_mes_flow import VepMesFlow

class VepTelegram(unittest.IsolatedAsyncioTestCase):
    async def test_cartera_y_excel_del_mismo_informe(self):
        flow=VepMesFlow()
        cliente={'nombre':'Cliente sintético','agenda_vigente':False,'agenda':[],'progreso':'ARCA sin respuesta'}
        datos={'id':4,'mes':'2026-12','pendientes':0,'clientes':[cliente],'impuestos':['iva']}
        msg=SimpleNamespace(chat=SimpleNamespace(type='private',id=123),reply_text=AsyncMock(),reply_document=AsyncMock())
        query=SimpleNamespace(message=msg,from_user=SimpleNamespace(id=123),answer=AsyncMock())
        operar=AsyncMock(side_effect=[{'id':4},datos,datos])
        flow.operar=operar
        await flow.callback(query,'vm:cartera')
        assert 'ARCA sin respuesta' in msg.reply_text.await_args.args[0]
        await flow.callback(query,'vm:excel:4')
        doc=msg.reply_document.await_args.kwargs
        assert doc['filename']=='VEP-2026-12.xlsx'
        libro=load_workbook(io.BytesIO(doc['document']))
        assert libro.sheetnames==['Del mes','Deuda anterior','Por verificar']
        assert libro['Por verificar']['A2'].value=='Cliente sintético'
        assert operar.await_args_list[0].kwargs['cliente'] is None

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
