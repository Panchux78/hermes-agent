"""#346: generar un VEP desde «VEP del mes» por Telegram, con el motor publicado y la base simulada. Datos inventados."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import unittest

from plugins.platforms.telegram.contabot_compartido import cargar
from plugins.platforms.telegram.vep_mes_flow import VepMesFlow


def datos(monto='1.234,50', pendientes=0, lista=4):
    cliente = dict(nombre='Cliente inventado', agenda_vigente=True,
                   agenda=[dict(id_impuesto='30', impuesto='IVA', id_concepto='19', concepto='DDJJ',
                                periodo='2026-11', anticipo_cuota='', fecha='2026-12-18')],
                   fuente=None if pendientes else dict(
                       sct=[dict(impuesto_codigo='30', impuesto='IVA', concepto='DDJJ', periodo='20261100',
                                 anticipo_cuota='', deuda=monto)], seti={'completa': True, 'items': []}))
    return dict(id=lista, mes='2026-12', fecha_consulta='2026-12-08', pendientes=pendientes, impuestos=['iva'],
                clientes=[cliente])


class Base:
    def __init__(self):
        self.listas = {4: datos(), 9: datos(pendientes=1, lista=9)}
        self.g = None
        self.habilitada = False
        self.llamadas = []

    async def operar(self, actor, accion, **d):
        assert accion == 'leer'
        return self.listas[d['id']]

    async def sql(self, actor, accion, **d):
        self.llamadas.append((accion, d))
        if accion == 'preparar':
            self.g = dict(id=7, estado='preparando', lista=9, obligacion=d['obligacion'],
                          original={'importe': d['importe'], 'vencimiento': d['vencimiento']})
            return {'id': 7, 'estado': 'preparando', 'existente': False}
        if accion == 'leer':
            return dict(self.g, habilitada=self.habilitada, entidad_sugerida='Interbanking',
                        datos=self.listas[self.g['lista']])
        if accion == 'confirmar':
            self.g['estado'] = 'pendiente' if self.habilitada else 'no_habilitada'
            return {'id': 7, 'estado': self.g['estado']}
        raise AssertionError(accion)


class GenerarTelegram(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flow = VepMesFlow()
        self.base = Base()
        self.flow.operar = self.base.operar
        self.flow.generar_sql = self.base.sql
        chat = SimpleNamespace(type='private', id=123)
        self.msg = SimpleNamespace(chat=chat, reply_text=AsyncMock())
        self.query = SimpleNamespace(message=self.msg, from_user=SimpleNamespace(id=123), answer=AsyncMock())

    def ultimo(self):
        args = self.msg.reply_text.await_args
        teclado = args.kwargs.get('reply_markup')
        botones = [(b.text, b.callback_data) for fila in (teclado.inline_keyboard if teclado else []) for b in fila]
        return args.args[0], botones

    async def test_de_la_lista_a_la_confirmacion_con_la_generacion_apagada(self):
        await self.flow.callback(self.query, 'vm:ver:4:0')
        _, botones = self.ultimo()
        self.assertIn(('Generar VEP · IVA 2026-11', 'vm:gen:4:0'), botones)
        await self.flow.callback(self.query, 'vm:gen:4:0')
        self.assertEqual(self.base.llamadas[0], ('preparar', {'lista': 4, 'obligacion': {
            'impuesto': '30', 'concepto': '19', 'subconcepto': '19', 'periodo': '2026-11', 'cuota': '0'},
            'importe': '1234.50', 'vencimiento': '2026-12-18'}))
        texto, botones = self.ultimo()
        self.assertIn('Consultando de nuevo el SCT y SETI', texto)
        self.assertIn(('Actualizar', 'vm:gver:7'), botones)
        # Terminó la consulta nueva: tarjeta completa y la entidad que se usó la última vez, elegida.
        self.base.listas[9] = datos(lista=9)
        await self.flow.callback(self.query, 'vm:gver:7')
        texto, botones = self.ultimo()
        for parte in ('Cliente: Cliente inventado', 'Impuesto: IVA (30)', 'Subconcepto 19', 'Período: 2026-11',
                      'Importe: $ 1.234,50', 'Vencimiento: 18/12/2026', 'Entidad de pago: Interbanking'):
            self.assertIn(parte, texto)
        self.assertIn(('✓ Interbanking', 'vm:gent:7:1'), botones)
        self.assertIn(('Confirmar y generar VEP', 'vm:gok:7'), botones)
        await self.flow.callback(self.query, 'vm:gent:7:2')
        texto, botones = self.ultimo()
        self.assertIn(('✓ Red Link', 'vm:gent:7:2'), botones)
        await self.flow.callback(self.query, 'vm:gok:7')
        confirmar = [d for a, d in self.base.llamadas if a == 'confirmar']
        motor = cargar('contabot_vep_mes')
        self.assertEqual(confirmar, [{'id': 7, 'huella': motor.huella(7, motor.tarjeta(
            motor.buscar_obligacion(datos(lista=9), '30|19|19|2026-11|0'))), 'entidad': 'Red Link',
            'importe': '1234.50', 'vencimiento': '2026-12-18'}])
        texto, _ = self.ultimo()
        self.assertIn('todavía no está habilitada', texto)
        # Otro toque no vuelve a confirmar.
        await self.flow.callback(self.query, 'vm:gok:7')
        self.assertEqual([a for a, _ in self.base.llamadas].count('confirmar'), 1)

    async def test_si_cambio_el_importe_no_confirma_lo_viejo(self):
        await self.flow.callback(self.query, 'vm:gen:4:0')
        self.base.listas[9] = datos(lista=9)
        await self.flow.callback(self.query, 'vm:gver:7')
        self.base.listas[9] = datos(lista=9, monto='2.000,00')
        await self.flow.callback(self.query, 'vm:gok:7')
        self.assertNotIn('confirmar', [a for a, _ in self.base.llamadas])
        textos = [c.args[0] for c in self.msg.reply_text.await_args_list]
        self.assertIn('Los datos cambiaron desde la vista previa. Revisalos y confirmá de nuevo.', textos)
        self.assertIn('Cambió Importe: 1234.50 → 2000.00', textos[-1])

    async def test_fila_sin_boton_no_genera(self):
        self.base.listas[4] = datos(monto='0,00')
        await self.flow.callback(self.query, 'vm:ver:4:0')
        _, botones = self.ultimo()
        self.assertFalse([b for b in botones if b[1].startswith('vm:gen:')])
        await self.flow.callback(self.query, 'vm:gen:4:0')
        self.assertEqual(self.base.llamadas, [])
        self.assertIn('no se puede generar', self.ultimo()[0])


if __name__ == '__main__':
    unittest.main()
