"""#346: generar un VEP desde «VEP del mes» por Telegram, con el motor publicado y la base simulada. Datos inventados."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import unittest

from plugins.platforms.telegram.contabot_compartido import cargar
from plugins.platforms.telegram.vep_mes_flow import VepMesFlow


CLAVE = '30|19|19|2026-11|0'


def vep(numero, estado='Nuevo', importe='$ 1.234,50'):
    return dict(numero=numero, estado=estado, importe=importe, impuesto='30', concepto='19', subconcepto='19',
                periodo='2026-11', cuota='0')


def datos(monto='1.234,50', pendientes=0, lista=4, seti=None, captcha=None, repetida=False):
    sct = [dict(impuesto_codigo='30', impuesto='IVA', concepto='DDJJ', periodo='20261100', anticipo_cuota='', deuda=monto)]
    if repetida:
        sct.append(dict(sct[0], deuda='2.345,67'))
    cliente = dict(nombre='Cliente inventado', agenda_vigente=True, captcha=captcha,
                   agenda=[dict(id_impuesto='30', impuesto='IVA', id_concepto='19', concepto='DDJJ',
                                periodo='2026-11', anticipo_cuota='', fecha='2026-12-18')],
                   fuente=None if pendientes else dict(
                       sct=sct, seti=seti if seti is not None else {'completa': True, 'items': []}))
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
            relectura = self.g.get('relectura_lista')
            return dict(self.g, habilitada=self.habilitada, entidad_sugerida='Interbanking',
                        datos=self.listas[self.g['lista']],
                        relectura=self.listas.get(relectura) if self.g['estado'] == 'incierto' and relectura else None)
        if accion == 'confirmar':
            self.g.update(estado='pendiente' if self.habilitada else 'no_habilitada', importe=d['importe'],
                          previos=d['previos'])
            return {'id': 7, 'estado': self.g['estado']}
        if accion == 'releer':
            self.listas[12] = datos(pendientes=1, lista=12)
            self.g['relectura_lista'] = 12
            return {'id': 7, 'estado': 'incierto', 'lista': 12, 'existente': False}
        if accion == 'resolver':
            self.g.update(estado='confirmado' if d['resultado'] == 'generado' else 'fallida', numero=d.get('numero'))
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

    def gok(self, entidad):
        return next(b for b in self.ultimo()[1] if b[1].startswith('vm:gok:'))[1]

    async def test_de_la_lista_a_la_confirmacion_con_la_generacion_apagada(self):
        await self.flow.callback(self.query, 'vm:ver:4:0')
        _, botones = self.ultimo()
        self.assertIn(('Generar VEP · IVA 2026-11', 'vm:gen:4:' + CLAVE), botones)
        self.assertTrue(all(len(b[1].encode()) <= 64 for b in botones))
        await self.flow.callback(self.query, 'vm:gen:4:' + CLAVE)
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
                      'Importe: $ 1.234,50', 'Vencimiento: 18/12/2026', 'Entidad de pago: Interbanking',
                      'todavía no está habilitada'):
            self.assertIn(parte, texto)
        motor = cargar('contabot_vep_mes')
        ofertas = motor.ofertas(7, motor.tarjeta(motor.buscar_obligacion(datos(lista=9), CLAVE)))
        self.assertIn(('✓ Interbanking', 'vm:gent:7:1'), botones)
        self.assertIn(('Confirmar y generar VEP', f"vm:gok:7:1:{ofertas['Interbanking'][:16]}"), botones)
        await self.flow.callback(self.query, 'vm:gent:7:2')
        texto, botones = self.ultimo()
        self.assertIn(('✓ Red Link', 'vm:gent:7:2'), botones)
        await self.flow.callback(self.query, self.gok('Red Link'))
        confirmar = [d for a, d in self.base.llamadas if a == 'confirmar']
        self.assertEqual(confirmar, [{'id': 7, 'huella': ofertas['Red Link'], 'entidad': 'Red Link',
                                      'importe': '1234.50', 'vencimiento': '2026-12-18', 'previos': []}])
        texto, _ = self.ultimo()
        self.assertIn('todavía no está habilitada', texto)
        # Otro toque no vuelve a confirmar.
        await self.flow.callback(self.query, f"vm:gok:7:2:{ofertas['Red Link'][:16]}")
        self.assertEqual([a for a, _ in self.base.llamadas].count('confirmar'), 1)

    async def test_si_cambio_el_importe_no_confirma_lo_viejo(self):
        await self.flow.callback(self.query, 'vm:gen:4:' + CLAVE)
        self.base.listas[9] = datos(lista=9)
        await self.flow.callback(self.query, 'vm:gver:7')
        viejo = self.gok('Interbanking')
        self.base.listas[9] = datos(lista=9, monto='2.000,00')
        await self.flow.callback(self.query, viejo)
        self.assertNotIn('confirmar', [a for a, _ in self.base.llamadas])
        textos = [c.args[0] for c in self.msg.reply_text.await_args_list]
        self.assertIn('Los datos o la entidad cambiaron desde esta tarjeta. Revisá la tarjeta nueva y confirmá ahí.', textos)
        self.assertIn('Cambió Importe: 1234.50 → 2000.00', textos[-1])

    async def test_h3_dos_tarjetas_cada_boton_confirma_la_suya(self):
        """Revisión 4732: la tarjeta A (1.234,50 · Banelco) y la B (2.000,00 · Red Link) no comparten el botón."""
        await self.flow.callback(self.query, 'vm:gen:4:' + CLAVE)
        self.base.listas[9] = datos(lista=9)
        await self.flow.callback(self.query, 'vm:gent:7:0')
        boton_a = self.gok('Banelco')
        self.base.listas[9] = datos(lista=9, monto='2.000,00')
        await self.flow.callback(self.query, 'vm:gent:7:2')
        boton_b = self.gok('Red Link')
        self.assertNotEqual(boton_a, boton_b)
        await self.flow.callback(self.query, boton_a)
        self.assertNotIn('confirmar', [a for a, _ in self.base.llamadas])
        await self.flow.callback(self.query, boton_b)
        (confirmado,) = [d for a, d in self.base.llamadas if a == 'confirmar']
        self.assertEqual((confirmado['importe'], confirmado['entidad']), ('2000.00', 'Red Link'))

    async def test_h2_obligacion_repetida_no_ofrece_boton(self):
        self.base.listas[4] = datos(repetida=True)
        await self.flow.callback(self.query, 'vm:ver:4:0')
        self.assertFalse([b for b in self.ultimo()[1] if b[1].startswith('vm:gen:')])
        await self.flow.callback(self.query, 'vm:gen:4:' + CLAVE)
        self.assertEqual(self.base.llamadas, [])
        self.assertIn('no se puede generar', self.ultimo()[0])

    async def test_h3_captcha_dice_que_responda_la_imagen_en_el_chat(self):
        await self.flow.callback(self.query, 'vm:gen:4:' + CLAVE)
        self.base.listas[9] = datos(lista=9, pendientes=1, captcha=31)
        await self.flow.callback(self.query, 'vm:gver:7')
        texto, botones = self.ultimo()
        self.assertIn('imagen del CAPTCHA', texto)
        self.assertIn(('Actualizar', 'vm:gver:7'), botones)

    async def test_h4_incierto_se_concilia_con_su_relectura(self):
        self.base.habilitada = True
        await self.flow.callback(self.query, 'vm:gen:4:' + CLAVE)
        self.base.listas[9] = datos(lista=9, seti={'completa': True, 'items': [vep('111', 'Expirado')]})
        await self.flow.callback(self.query, 'vm:gver:7')
        await self.flow.callback(self.query, self.gok('Interbanking'))
        self.assertEqual(self.base.g['previos'], ['111'])
        self.base.g['estado'] = 'incierto'
        await self.flow.callback(self.query, 'vm:gver:7')
        self.assertIn(('Volver a consultar SETI', 'vm:grel:7'), self.ultimo()[1])
        await self.flow.callback(self.query, 'vm:grel:7')
        self.assertIn('Consultando SETI de nuevo', self.ultimo()[0])
        # Sólo el expirado anterior: no se atribuye.
        self.base.listas[12] = datos(lista=12, seti={'completa': True, 'items': [vep('111', 'Expirado'), vep('333')]})
        await self.flow.callback(self.query, 'vm:grel:7')
        self.assertEqual([d for a, d in self.base.llamadas if a == 'resolver'],
                         [{'id': 7, 'lista': 12, 'resultado': 'generado', 'numero': '333'}])
        self.assertIn('VEP 333', self.ultimo()[0])

    async def test_fila_sin_boton_no_genera(self):
        self.base.listas[4] = datos(monto='0,00')
        await self.flow.callback(self.query, 'vm:ver:4:0')
        _, botones = self.ultimo()
        self.assertFalse([b for b in botones if b[1].startswith('vm:gen:')])
        await self.flow.callback(self.query, 'vm:gen:4:' + CLAVE)
        self.assertEqual(self.base.llamadas, [])
        self.assertIn('no se puede generar', self.ultimo()[0])


if __name__ == '__main__':
    unittest.main()
