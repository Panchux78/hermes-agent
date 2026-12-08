"""Cargar uno o varios PDF y entregar la liquidación desde la cola de ContaBot."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

log = logging.getLogger(__name__)
MAX_LOTE = 20 * 1024 * 1024
MAX_PDF = 5 * 1024 * 1024


@dataclass
class Carga:
    hasta: float
    archivos: dict[str, tuple[str, int]] = field(default_factory=dict)


class TarjetasFlow:
    def __init__(self, project_dir, runtime_python):
        # La instalación central fija el release en el entorno de su unidad.
        project_dir = project_dir or os.environ.get('CONTABOT_PROJECT_DIR')
        self.script = Path(project_dir) / 'scripts/bancos/tarjetas/telegram_cola.py' if project_dir else None
        self.python = str(runtime_python)
        self.pendientes: dict[tuple[int, int], Carga] = {}
        self.tareas: set[asyncio.Task] = set()

    def cancelar(self, chat, actor):
        self.pendientes.pop((int(chat), int(actor)), None)

    @staticmethod
    def _botones(*opciones):
        return InlineKeyboardMarkup([[InlineKeyboardButton(texto, callback_data='tj:' + codigo)]
                                     for texto, codigo in opciones])

    async def _enviar(self, adapter, chat, texto, thread, botones=None):
        kwargs = {'chat_id': chat, 'text': texto, 'reply_markup': botones}
        if thread is not None:
            kwargs['message_thread_id'] = thread
        await adapter._bot.send_message(**kwargs)

    async def _ejecutar(self, accion, actor, pedido=None, datos=None):
        if not self.script or not self.script.is_file():
            raise RuntimeError('tarjetas_no_disponible')
        args = [self.python, '-B', str(self.script), accion, str(actor)]
        if pedido is not None:
            args.append(str(pedido))
        proceso = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            salida, _ = await asyncio.wait_for(proceso.communicate(datos), 60)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if proceso.returncode is None:
                proceso.kill()
                await proceso.wait()
            raise
        if proceso.returncode:
            raise RuntimeError('tarjetas_no_disponible')
        return json.loads(salida)

    async def document(self, adapter, message):
        chat = int(message.chat.id)
        actor = int(message.from_user.id) if message.from_user else 0
        key = (chat, actor)
        carga = self.pendientes.get(key)
        if carga is None or str(message.chat.type) != 'private':
            return False
        if not adapter._is_user_authorized_from_message(message):
            self.pendientes.pop(key, None)
            return False
        thread = getattr(message, 'message_thread_id', None)
        if carga.hasta <= time.monotonic():
            self.pendientes.pop(key, None)
            await self._enviar(adapter, chat, 'La carga venció. Volvé a iniciarla desde Bancos.', thread)
            return True
        documento = message.document
        if not (documento.file_name or '').lower().endswith('.pdf') or not 0 < (documento.file_size or 0) <= MAX_PDF:
            await self._enviar(adapter, chat, 'Enviá un PDF de hasta 5 MB.', thread)
            return True
        codigo = str(documento.file_unique_id)
        if codigo in carga.archivos:
            await self._enviar(adapter, chat, 'Ese PDF ya está en la carga. Se va a procesar una sola vez.', thread)
            return True
        if len(carga.archivos) >= 20 or sum(x[1] for x in carga.archivos.values()) + documento.file_size > MAX_LOTE:
            await self._enviar(adapter, chat, 'El pedido admite hasta 20 PDF y 20 MB en total.', thread)
            return True
        carga.archivos[codigo] = (documento.file_id, documento.file_size)
        await self._enviar(adapter, chat, f'PDF recibidos: {len(carga.archivos)}.', thread,
            self._botones(('Procesar PDF', 'procesar'), ('Cancelar carga', 'cancelar')))
        return True

    async def callback(self, adapter, query, data, chat, thread, actor):
        key = (int(chat), int(actor))
        await query.answer()
        if data == 'tj:start':
            ahora = time.monotonic()
            self.pendientes = {k: v for k, v in self.pendientes.items() if v.hasta > ahora}
            self.pendientes[key] = Carga(ahora + 900)
            await self._enviar(adapter, chat,
                'Enviá las liquidaciones PDF y tocá Procesar PDF cuando estén todas.',
                thread, self._botones(('Procesar PDF', 'procesar'), ('Consultar último pedido', 'ultimo'),
                                     ('Cancelar carga', 'cancelar')))
            return
        if data == 'tj:cancelar':
            self.cancelar(*key)
            await self._enviar(adapter, chat, 'Carga cancelada.', thread)
            return
        if data == 'tj:ultimo':
            try:
                estado = await self._ejecutar('estado', actor)
                await self._resultado(adapter, chat, thread, estado)
            except Exception:
                await self._enviar(adapter, chat, 'No se pudo consultar el último pedido.', thread)
            return
        if data != 'tj:procesar':
            return
        carga = self.pendientes.get(key)
        if not carga or carga.hasta <= time.monotonic() or not carga.archivos:
            await self._enviar(adapter, chat, 'No hay una carga vigente con PDF.', thread)
            return
        self.pendientes.pop(key)
        tarea = asyncio.create_task(self._procesar(adapter, chat, thread, actor, tuple(carga.archivos.values())))
        self.tareas.add(tarea)
        tarea.add_done_callback(self.tareas.discard)

    async def _procesar(self, adapter, chat, thread, actor, archivos):
        try:
            documentos = []
            total = 0
            for file_id, _ in archivos:
                fichero = await adapter._bot.get_file(file_id)
                datos = await fichero.download_as_bytearray()
                total += len(datos)
                if len(datos) > MAX_PDF or total > MAX_LOTE or not datos.startswith(b'%PDF'):
                    await self._enviar(adapter, chat, 'El pedido contiene un archivo que no cumple los límites del PDF.', thread)
                    return
                documentos.append(base64.b64encode(datos).decode('ascii'))
            pedido = await self._ejecutar('encolar', actor, datos=json.dumps(documentos).encode())
            if pedido is None:
                await self._enviar(adapter, chat, 'No hay un estudio habilitado para este pedido.', thread)
                return
            boton = self._botones(('Consultar último pedido', 'ultimo'))
            await self._enviar(adapter, chat, f'Pedido #{pedido} en espera.', thread, boton)
            for _ in range(45):
                await asyncio.sleep(2)
                estado = await self._ejecutar('estado', actor, pedido)
                if estado is None or estado['estado'] in ('terminado', 'error'):
                    await self._resultado(adapter, chat, thread, estado)
                    return
            await self._enviar(adapter, chat, 'La conversión sigue en curso.', thread, boton)
        except Exception as exc:
            log.warning('Liquidaciones de tarjetas: %s', type(exc).__name__)
            await self._enviar(adapter, chat, 'No se pudo confirmar el pedido. Consultá el último pedido antes de volver a cargar.',
                               thread, self._botones(('Consultar último pedido', 'ultimo')))

    async def _resultado(self, adapter, chat, thread, estado):
        if not estado:
            await self._enviar(adapter, chat, 'No hay un pedido de liquidaciones disponible.', thread)
            return
        info = estado['resultado']
        if estado['estado'] == 'error':
            await self._enviar(adapter, chat, info.get('motivo', 'No se pudo convertir el pedido.'), thread)
            return
        if estado['estado'] != 'terminado':
            await self._enviar(adapter, chat, 'El pedido sigue en curso.', thread, self._botones(('Consultar último pedido','ultimo')))
            return
        if not estado.get('ruta'):
            await self._enviar(adapter, chat, 'El Excel ya no está disponible en Documentos.', thread)
            return
        ruta = Path(estado['ruta'])
        raiz = Path(os.environ.get('CONTABOT_CLIENTES_ROOT', str(Path.home() / 'clientes'))).resolve(strict=True)
        if ruta.is_absolute() or '..' in ruta.parts or ruta.suffix.lower() != '.xlsx':
            raise RuntimeError('tarjetas_ruta_invalida')
        original = (raiz / ruta).resolve(strict=True)
        if original != raiz / ruta or not original.is_relative_to(raiz):
            raise RuntimeError('tarjetas_ruta_invalida')
        fd = os.open(original, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as archivo:
            if not stat.S_ISREG(os.fstat(archivo.fileno()).st_mode):
                raise RuntimeError('tarjetas_ruta_invalida')
            datos = archivo.read(MAX_LOTE + 1)
        if len(datos) > MAX_LOTE or hashlib.sha256(datos).hexdigest() != estado['sha256']:
            raise RuntimeError('tarjetas_archivo_alterado')
        texto = [f"Resúmenes procesados: {info['resumenes']}."]
        if info.get('duplicados'):
            texto.append(f"Repetidos omitidos: {info['duplicados']}.")
        if info.get('revisar'):
            texto.append(f"Resúmenes con observaciones: {info['revisar']}.")
        conceptos = info.get('conceptos_nuevos', [])
        if conceptos:
            await self._enviar(adapter, chat, 'Conceptos nuevos: ' + ', '.join(conceptos)[:3000], thread)
        with TemporaryDirectory(prefix='contabot-tarjetas-entrega-') as temp:
            copia = Path(temp) / 'liquidaciones-de-tarjetas.xlsx'
            copia.write_bytes(datos)
            await adapter.send_document(chat_id=str(chat), file_path=str(copia),
                file_name=copia.name, caption=' '.join(texto),
                metadata={'thread_id': thread} if thread is not None else None)
