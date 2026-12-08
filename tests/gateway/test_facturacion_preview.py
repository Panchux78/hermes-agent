from types import SimpleNamespace as V
from time import monotonic
from unittest.mock import AsyncMock,patch
from unittest import IsolatedAsyncioTestCase

from plugins.platforms.telegram.facturacion_flow import FacturacionFlow


class FacturacionTests(IsolatedAsyncioTestCase):
    async def test_confirmacion_muestra_ambas_partes_y_no_envia_si_falta_el_receptor(self):
        flow=FacturacionFlow(None)
        msg=V(reply_text=AsyncMock(return_value=V(message_id=800)))
        status={'filas':[{'fila':4,'estado':'verificada'}],'autorizacion':{'tipo':'emision','version':'2026-12-07','huella':'ab'*32,
                'casilla':'Declaro y autorizo la emisión.','cartel_titulo':'EMISIÓN NO AUTORIZADA','cartel_cuerpo':'No es posible emitir.'}}
        row={'fila':4,'estado':'resumen_arca','emisor':'Emisor de ensayo','emisor_cuit':'99000000312',
             'receptor_nombre':'Receptor de ensayo','receptor':'99000000001','tipo_documento':80,
             'tipo':11,'punto_venta':1,'fecha':'2026-11-28','total':'12.30','moneda':'PES'}
        detalle='Emisor: Emisor de ensayo · CUIT 99000000312\nReceptor: Receptor de ensayo · CUIT 99000000001\nFactura C · Punto de venta 1 · 28/11/2026\nTotal: $ 12,30'
        key=('44','44')
        boton=lambda text,callback_data=None:V(text=text,callback_data=callback_data)
        with patch.object(flow,'_emision',return_value=status) as em,patch(
                'plugins.platforms.telegram.facturacion_flow.cargar',return_value=V(detalle_emision=lambda _:detalle)),patch(
                'plugins.platforms.telegram.facturacion_flow.InlineKeyboardButton',boton),patch(
                'plugins.platforms.telegram.facturacion_flow.InlineKeyboardMarkup',lambda rows:V(inline_keyboard=rows)):
            await flow._ofrecer_emision(msg,key,44,21,{'comprobantes':[row]})
            self.assertIn(detalle,msg.reply_text.await_args.args[0])
            teclado=msg.reply_text.await_args.kwargs['reply_markup'].inline_keyboard
            # #199: casilla sin marcar y botón de autorizar; la declaración va en el mensaje.
            self.assertIn('☐ Declaro y autorizo la emisión.',msg.reply_text.await_args.args[0])
            self.assertEqual([r[0].callback_data.split(':')[1] for r in teclado],['am','emit'])
            em.assert_called_once_with(44,21,'estado')
            flow.confirmaciones.clear()
            row['receptor_nombre']=None
            await flow._ofrecer_emision(msg,key,44,21,{'comprobantes':[row]})
            self.assertIn('Volvé a verificar',msg.reply_text.await_args.args[0])
            self.assertFalse(flow.confirmaciones)

    def test_scope_acota_longitud_del_lote_maximo_y_rechaza_no_cuit(self):
        flow=FacturacionFlow(None)
        with patch.object(flow,'_query',return_value=[]) as q:
            assert flow._scope(44,tuple(f'{20_000_000_000+i:011d}' for i in range(2000)))=={}
            assert len(q.call_args.args[0])<32_000
            with self.assertRaises(ValueError):
                flow._scope(44,('no es CUIT',))
            assert q.call_count==1

    def fake_doc(self,user=44,chat=44):
        archivo=V(file_name='modelo.xlsx',file_size=12,
                  get_file=AsyncMock(return_value=V(download_as_bytearray=AsyncMock(return_value=bytearray(b'X')))))
        return V(from_user=V(id=user),chat_id=chat,document=archivo,reply_document=AsyncMock(),reply_text=AsyncMock())

    async def test_no_descarga_sin_chat_privado_ni_pedido(self):
        flow=FacturacionFlow(None)
        for msg in (self.fake_doc(44,45),self.fake_doc()):
            assert not await flow.document(msg)
            msg.document.get_file.assert_not_called()

    async def test_envia_revision_no_emision(self):
        flow=FacturacionFlow(None);flow.pending[('44','44')]=monotonic()+60
        message=self.fake_doc()
        res={'comprobantes':[{'estado':'por_verificar'},{'estado':'bloqueada'}],
             'observaciones':[{'fila':4},{'fila':4}],'emitidos':0}
        with patch.object(flow,'_actor',return_value=44) as actor,patch(
                'plugins.platforms.telegram.facturacion_flow.cargar') as cargar,patch(
                'plugins.platforms.telegram.facturacion_flow.InputFile',side_effect=lambda _,filename:V(filename=filename)):
            cargar.return_value.revisar.return_value=(res,[({}, {})])
            cargar.return_value.MAX_PREVIA=30
            cargar.return_value.control_excel.return_value=b'excel'
            assert await flow.document(message)
        assert actor.call_count==2
        args,kwargs=message.reply_document.await_args
        assert args[0].filename=='control-facturacion.xlsx'
        assert '1 fila para corregir' in kwargs['caption']
        assert 'No se emitió nada.' in kwargs['caption']
        assert not flow.pending

    async def test_captcha_solo_responde_a_la_imagen_del_pedido_y_no_sale_al_agente(self):
        flow=FacturacionFlow(None)
        flow.challenges[('44','44')]=(18,'a'*16,20,monotonic()+30)
        flow.challenge_messages[('44','44',19)]=monotonic()+100
        msg=V(from_user=V(id=44),chat_id=44,reply_to_message=V(message_id=19),text='ABCD',
              reply_text=AsyncMock(),delete=AsyncMock())
        with patch.object(flow,'_job',return_value={'ok':True}) as write:
            assert await flow.captcha_text(msg)
            write.assert_not_called()
            msg.reply_to_message.message_id=20
            assert await flow.captcha_text(msg)
            write.assert_called_once_with(44,18,'captcha',{'nonce':'a'*16,'solucion':'ABCD'})
        assert msg.delete.await_count==2
        assert not flow.challenges

    def test_cola_no_intenta_escribir_con_el_rol_solo_lectura(self):
        flow=FacturacionFlow(lambda:(['lector'],{}))
        module='plugins.platforms.telegram.facturacion_flow'
        with patch(module+'.catalog_connection',return_value=(['escritor'],{})),patch(
                module+'.subprocess.run',return_value=V(returncode=0,stdout='null')) as run:
            for action in ('crear','captcha','cancelar','estado','imagen'):
                flow._job(44,None if action=='crear' else 20,action)
            assert [c.args[0][0] for c in run.call_args_list]==['escritor']*3+['lector']*2
            assert all('console.fn_facturacion_previa_usuario' in c.kwargs['input'] for c in run.call_args_list)
