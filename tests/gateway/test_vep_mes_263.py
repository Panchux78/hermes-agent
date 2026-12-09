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
