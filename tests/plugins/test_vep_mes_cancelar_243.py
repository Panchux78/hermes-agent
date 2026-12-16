"""Cancelación VEP por la cola real de PTB, con transporte y consultas sintéticos."""

import asyncio
from contextlib import asynccontextmanager
import json
from threading import Event

import pytest
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.update_admission import TelegramApplication, TelegramUpdateQueue, build_update_processor
from plugins.platforms.telegram.vencimientos_flow import VencimientosFlow


ACTOR = 910001
BOT = {'id': 910002, 'is_bot': True, 'first_name': 'Bot sintético', 'username': 'offline_qa_bot'}
OTRO_ACTOR = 910003
VENCIDO = 'Esta selección ya no está vigente. Volvé a buscar.'


class Transporte(BaseRequest):
    def __init__(self):
        self.mensajes = []
        self.respuestas = {}

    @property
    def read_timeout(self):
        return 1

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        metodo = url.rsplit('/', 1)[-1]
        if metodo == 'getMe':
            resultado = BOT
        elif metodo == 'answerCallbackQuery':
            params = request_data.parameters
            self.respuestas[params['callback_query_id']] = params.get('text')
            resultado = True
        elif metodo == 'sendMessage':
            params = request_data.parameters
            resultado = {**mensaje(101 + len(self.mensajes), int(params['chat_id']), params['text'],
                                   tema=params.get('message_thread_id')), 'from': BOT}
            if 'reply_markup' in params:
                resultado['reply_markup'] = params['reply_markup']
            self.mensajes.append(resultado)
        else:
            raise AssertionError(f'Transporte inesperado: {metodo}')
        return 200, json.dumps(dict(ok=True, result=resultado)).encode()


def usuario(actor):
    return {'id': actor, 'is_bot': False, 'first_name': 'Usuario sintético'}


def mensaje(numero, actor, texto, *, tema=None):
    datos = dict(message_id=numero, date=1800000000, chat={'id': actor, 'type': 'private'},
                 text=texto, **{'from': usuario(actor)})
    if tema is not None:
        datos.update(is_topic_message=True, message_thread_id=int(tema))
    return datos


def botones(enviado, prefijo):
    return [b['callback_data'] for fila in enviado.get('reply_markup', {}).get('inline_keyboard', [])
            for b in fila if b['callback_data'].startswith(prefijo)]


class Escenario:
    def __init__(self, monkeypatch, tmp_path, *, elegibles, concurrencia=32):
        self.elegibles = elegibles
        self.buscando = asyncio.Event()
        self.liberar = Event()
        self.loop = asyncio.get_running_loop()
        self.orden = []
        self.textos_generales = []
        self.errores = []
        self.transporte = Transporte()
        self.numero = 1000
        config = PlatformConfig(enabled=True, token='910002:offline-test', extra={
            'allow_from': [str(ACTOR), str(OTRO_ACTOR)], 'max_concurrent_updates': concurrencia,
        })
        monkeypatch.setenv('HOME', str(tmp_path / 'home'))
        monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'hermes'))
        monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', f'{ACTOR},{OTRO_ACTOR}')
        self.adapter = TelegramAdapter(config)
        self.adapter._update_receipt_dir = tmp_path / 'recibos'
        self.flujo = self.adapter._vep_mes_flow
        self.app = (Application.builder().token(config.token)
                    .application_class(TelegramApplication, {'adapter': self.adapter})
                    .update_queue(TelegramUpdateQueue(self.adapter._note_pending_vep_cancellation))
                    .concurrent_updates(build_update_processor(self.adapter)).updater(None).job_queue(None)
                    .request(self.transporte).get_updates_request(Transporte()).build())
        self.adapter._app, self.adapter._bot = self.app, self.app.bot

        callback_real = self.adapter._handle_callback_query
        texto_real = self.adapter._handle_text_message

        async def callback(update, context):
            if update.callback_query.data.startswith('vm:cancel:'):
                self.orden.append('procesa_boton')
            await callback_real(update, context)

        async def texto(update, context):
            if update.message.text == 'Cancelar':
                self.orden.append('procesa_texto')
            await texto_real(update, context)

        monkeypatch.setattr(self.adapter, '_handle_callback_query', callback)
        monkeypatch.setattr(self.adapter, '_handle_text_message', texto)
        monkeypatch.setattr(VencimientosFlow, '_query', staticmethod(self.consulta))
        monkeypatch.setattr(self.flujo, 'resultado', self.resultado)
        monkeypatch.setattr(self.adapter, '_enqueue_text_event', self.despacho_general)

        async def registrar_error(_update, context):
            self.errores.append(context.error)

        self.adapter._register_handlers(self.app)
        self.app.add_error_handler(registrar_error)

    def consulta(self, sql):
        if 'fn_vep_mes_buscar_telegram(' in sql:
            self.orden.append('buscando')
            self.loop.call_soon_threadsafe(self.buscando.set)
            assert self.liberar.wait(8), 'La consulta sintética no se liberó'
            self.orden.append('respuesta_busqueda')
            return [dict(id=cliente, nombre=f'Sintético {cliente}', cuit=f'{cliente:011}', elegible=True)
                    for cliente in range(7, 7 + self.elegibles)]
        if "'iniciar'" in sql:
            self.orden.append('inicio')
            return [{'r': {'id': 1}}]
        if "'recientes'" in sql:
            self.orden.append('menu')
            return [{'r': []}]
        if "'config'" in sql:
            return [{'r': {'editable': False}}]
        raise AssertionError('Consulta fuera del escenario')

    async def resultado(self, msg, actor, jid, pagina):
        assert (actor, jid, pagina) == (ACTOR, 1, 0)

    def despacho_general(self, evento):
        self.textos_generales.append((evento.source.chat_id, evento.text))
        self.orden.append('despacho_general')

    def poner(self, *, texto=None, boton=None, origen=None, actor=ACTOR, tema=None):
        self.numero += 1
        datos = mensaje(self.numero, actor, texto or 'VEP del mes', tema=tema)
        if boton is None:
            contenido = {'message': datos}
        else:
            contenido = {'callback_query': {'id': str(self.numero), 'chat_instance': 'sintético',
                                           'from': usuario(actor), 'data': boton, 'message': origen or datos}}
        self.app.update_queue.put_nowait(Update.de_json({'update_id': self.numero, **contenido}, self.app.bot))
        return str(self.numero)

    async def drenar(self):
        await asyncio.wait_for(self.app.update_queue.join(), 5)
        assert not self.errores, self.errores

    async def abrir(self, *, actor=ACTOR, tema=None):
        anteriores = len(self.transporte.mensajes)
        self.poner(boton='vm:buscar', actor=actor, tema=tema)
        await self.drenar()
        assert len(self.transporte.mensajes) == anteriores + 1, 'El menú no emitió un selector nuevo'
        return self.transporte.mensajes[-1]

    @asynccontextmanager
    async def activo(self):
        async with self.app:
            await self.app.start()
            try:
                yield
            finally:
                self.liberar.set()
                await self.app.stop()
                if self.adapter._update_receipt_flush is not None:
                    await self.adapter._update_receipt_flush


@pytest.mark.parametrize('forma,elegibles,concurrencia', [('texto', 1, 1), ('boton', 1, 32), ('boton', 2, 32)])
def test_cancelar_durante_busqueda(monkeypatch, tmp_path, forma, elegibles, concurrencia):
    async def caso():
        h = Escenario(monkeypatch, tmp_path, elegibles=elegibles, concurrencia=concurrencia)
        async with h.activo():
            prompt = await h.abrir()
            cancelar, = botones(prompt, 'vm:cancel:')
            h.poner(texto='Sintético')
            await asyncio.wait_for(h.buscando.wait(), 5)
            estado = h.flujo.sesiones[ACTOR]
            assert estado['selector_nonce'] != cancelar.removeprefix('vm:cancel:')
            if forma == 'boton':
                primero = h.poner(boton=cancelar, origen=prompt)
                segundo = h.poner(boton=cancelar, origen=prompt)
            else:
                h.poner(texto='Cancelar')
            assert estado['cancelacion_pendiente'] and 'inicio' not in h.orden
            h.liberar.set()
            await h.drenar()
            esperado = ['buscando', 'respuesta_busqueda', f'procesa_{forma}', 'menu']
            assert h.orden == (esperado + ['procesa_boton'] if forma == 'boton' else esperado)
            assert len(h.transporte.mensajes) == 2
            assert botones(h.transporte.mensajes[-1], 'vm:buscar') == ['vm:buscar']
            if forma == 'boton':
                assert h.transporte.respuestas[primero] is None
                assert h.transporte.respuestas[segundo] == VENCIDO

    asyncio.run(caso())


@pytest.mark.parametrize('primero,reabrir', [('texto', False), ('boton', False), ('texto', True)])
def test_segundo_texto_cancelar_ya_admitido(monkeypatch, tmp_path, primero, reabrir):
    async def caso():
        h = Escenario(monkeypatch, tmp_path, elegibles=1)
        async with h.activo():
            prompt = await h.abrir()
            cancelar, = botones(prompt, 'vm:cancel:')
            h.poner(texto='Sintético')
            await asyncio.wait_for(h.buscando.wait(), 5)
            if primero == 'boton':
                h.poner(boton=cancelar, origen=prompt)
            else:
                h.poner(texto='Cancelar')
            if reabrir:
                h.poner(boton='vm:buscar')
            h.poner(texto='Cancelar')
            h.poner(texto='Cancelar', actor=OTRO_ACTOR)
            assert h.flujo.sesiones[ACTOR]['cancelacion_pendiente']
            h.liberar.set()
            await h.drenar()

            assert 'inicio' not in h.orden
            assert h.textos_generales == [(str(OTRO_ACTOR), 'Cancelar')]
            assert h.orden.count('menu') == 1
            estado = h.flujo.sesiones[ACTOR]
            assert (estado.get('campo') == 'buscar') is reabrir
            if reabrir:
                assert botones(h.transporte.mensajes[-1], 'vm:cancel:') != [cancelar]

    asyncio.run(caso())


def test_dos_elegibles_con_aislamiento_y_oferta_vigente(monkeypatch, tmp_path):
    async def caso():
        h = Escenario(monkeypatch, tmp_path, elegibles=2)
        async with h.activo():
            anterior = await h.abrir()
            prompt = await h.abrir()
            cancelar, = botones(prompt, 'vm:cancel:')
            viejo, = botones(anterior, 'vm:cancel:')
            otro_tema = await h.abrir(tema=35)
            otro_actor = await h.abrir(actor=OTRO_ACTOR)
            h.poner(texto='Sintético')
            await asyncio.wait_for(h.buscando.wait(), 5)
            h.poner(boton=cancelar, actor=OTRO_ACTOR, origen=otro_actor)
            h.poner(boton=cancelar, origen=otro_tema)
            h.poner(texto='Cancelar', tema=35)
            vencido = h.poner(boton=viejo, origen=anterior)
            assert not h.flujo.sesiones[ACTOR].get('cancelacion_pendiente')
            h.liberar.set()
            await h.drenar()
            assert h.transporte.respuestas[vencido] == VENCIDO
            assert 'inicio' not in h.orden
            oferta, = [m for m in h.transporte.mensajes if botones(m, 'vm:select:')]
            opciones = botones(oferta, 'vm:select:')
            assert [o.rsplit(':', 1)[1] for o in opciones] == ['7', '8']
            antiguo = h.poner(boton=cancelar, origen=prompt)
            h.poner(boton=opciones[0], origen=oferta)
            duplicado = h.poner(boton=opciones[0], origen=oferta)
            await h.drenar()
            assert h.transporte.respuestas[antiguo] == h.transporte.respuestas[duplicado] == VENCIDO
            assert h.orden.count('inicio') == 1

    asyncio.run(caso())
