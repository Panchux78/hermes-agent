"""Consulta de hechos contables archivados por la botonera central de Telegram."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass
from datetime import date, datetime
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .contributor_selector import ACCIONES, POR_PAGINA, Lote, selection_command
from .fiscal_scope import AccountNotLinked, FiscalScope, _literal
from .period_input import parse_period

_PREFIJO = 'hc'
_TTL = 600
_MAXIMO = 60
_PERMISOS = ('contribuyentes.ver', 'documentos.ver', 'operaciones.ejecutar')
_LIBROS = {'compras': ('compras',), 'ventas': ('ventas',), 'ambos': ('compras', 'ventas')}
_TITULO = 'Hechos contables'


class _SinRedireccion(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _consultar(origen, ticket):
    url = urlsplit(origen)
    if (url.scheme != 'http' or url.hostname not in ('127.0.0.1', '::1') or not url.port
            or url.path not in ('', '/') or url.query or url.fragment or url.username is not None
            or url.password is not None):
        raise ValueError('origen_contabilidad_invalido')
    host = '[::1]' if url.hostname == '::1' else '127.0.0.1'
    request = Request(f'http://{host}:{url.port}/api/internal/contabilidad/hechos', data=b'', method='POST')
    request.add_unredirected_header('X-Contabilidad-Ticket', str(UUID(ticket)))
    try:
        with build_opener(ProxyHandler({}), _SinRedireccion()).open(request, timeout=60) as response:
            return json.loads(response.read(1_000_000))
    except HTTPError as exc:
        with exc:
            if exc.code == 422:
                return {'estado': 'rango'}
            if exc.code in (403, 404):
                return {'estado': 'sin_permiso'}
        return {'estado': 'error'}


@dataclass
class Seleccion:
    nonce: str
    created_at: float
    stage: str = 'cargando'
    lote: Lote | None = None
    meses: tuple[str, ...] = ()
    corte: date | None = None


class HechosContablesFlow:
    def __init__(self, portal, origen='http://127.0.0.1:8000', consultar=_consultar):
        self.portal = portal
        self.origen = origen
        self.consultar = consultar
        self.states: dict[tuple[str, str, str], Seleccion] = {}

    @staticmethod
    def _key(chat, thread, actor):
        return str(chat), str(thread or ''), str(actor)

    def cancelar_menu(self, chat, thread, actor):
        self.states.pop(self._key(chat, thread, actor), None)

    def _activa(self, clave):
        state = self.states.get(clave)
        if state and time.monotonic() - state.created_at <= _TTL:
            return state
        self.states.pop(clave, None)
        return None

    @staticmethod
    async def _enviar(adapter, chat, texto, teclado=None):
        return await adapter._bot.send_message(chat_id=chat, text=texto, reply_markup=teclado, parse_mode=None)

    @staticmethod
    def _teclado(state, *filas):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(texto, callback_data=f'{_PREFIJO}:{accion}:{state.nonce}')]
            for texto, accion in (*filas, ('✕  Cancelar', 'cancel'))
        ])

    @staticmethod
    def _teclado_lote(state):
        state.nonce = state.lote.nonce = secrets.token_hex(6)
        return state.lote.teclado(_PREFIJO)

    async def _abrir(self, adapter, query, clave, chat):
        if self._activa(clave) and self.states[clave].stage == 'consultando':
            await query.answer('La consulta está en curso.')
            return
        state = Seleccion(secrets.token_hex(6), time.monotonic())
        self.states[clave] = state
        await query.answer()
        actor = FiscalScope._telegram_id(clave[2])
        scope = FiscalScope(self.portal._query, 'ContaBot')

        def cargar():
            scope.require_actor(actor)
            for permiso in _PERMISOS:
                scope.require_permission(actor, permiso)
            rows = self.portal._query(f'SELECT row_to_json(c)::text FROM console.fn_contabilidad_telegram_cartera({actor}) c;')
            return Lote.desde_filas(state.nonce, rows, maximo=_MAXIMO)

        try:
            lote = await asyncio.to_thread(cargar)
            aviso = None if lote.items else 'No hay clientes disponibles para esta consulta.'
        except AccountNotLinked:
            aviso = 'Vinculá tu cuenta de Telegram con tu usuario de ContaBot para consultar.'
        except PermissionError:
            aviso = 'Tu usuario no tiene permiso para consultar Hechos contables.'
        except (RuntimeError, OSError, ValueError):
            aviso = 'No pude cargar tus clientes. Probá de nuevo en un momento.'
        if self.states.get(clave) is not state:
            return
        if aviso:
            self.states.pop(clave)
            await self._enviar(adapter, chat, aviso)
            return
        state.lote, state.stage = lote, 'lote'
        await self._enviar(adapter, chat, lote.texto(_TITULO), self._teclado_lote(state))

    async def _pedir_periodo(self, adapter, chat, state):
        state.stage = 'hechos_periodo'
        await self._enviar(adapter, chat, 'Ingresá el mes o el rango de meses. Por ejemplo, 09/2026 o 07/2026-09/2026.',
                           self._teclado(state))

    async def _elegir_libros(self, adapter, chat, state):
        state.stage = 'libros'
        await self._enviar(adapter, chat, 'Elegí qué libros revisar.',
                           self._teclado(state, ('Compras', 'compras'), ('Ventas', 'ventas'), ('Compras y ventas', 'ambos')))

    async def text(self, adapter, message):
        chat = message.chat_id
        actor = message.from_user.id
        if str(chat) != str(actor) or getattr(message, 'message_thread_id', None) is not None:
            return False
        clave = self._key(chat, None, actor)
        state = self._activa(clave)
        if not state or state.stage not in {'lote', 'hechos_periodo', 'hechos_corte_fecha'}:
            return False
        texto = (message.text or '').strip()
        if selection_command(texto) == 'cancelar':
            self.states.pop(clave)
            await self._enviar(adapter, chat, 'Consulta cancelada.')
            return True
        if state.stage == 'lote':
            if selection_command(texto) == 'listo' and state.lote.marcados:
                await self._pedir_periodo(adapter, chat, state)
            else:
                state.lote.filtrar(texto if selection_command(texto) != 'listo' else '')
                await self._enviar(adapter, chat, state.lote.texto(_TITULO), self._teclado_lote(state))
        elif state.stage == 'hechos_periodo':
            try:
                periodo = parse_period(texto, 'hechos-contables')
            except ValueError as exc:
                await self._enviar(adapter, chat, str(exc), self._teclado(state))
                return True
            desde, hasta = (datetime.strptime(dia, '%d/%m/%Y').date() for dia in periodo.dates())
            hoy = datetime.now(ZoneInfo('America/Argentina/Buenos_Aires')).date()
            state.meses = periodo.months
            state.corte = max(desde, min(hasta, hoy))
            state.stage = 'corte'
            await self._enviar(adapter, chat, f'Período {periodo.summary}. Fecha de corte {state.corte:%d/%m/%Y}.',
                               self._teclado(state, ('Usar esta fecha', 'usar'), ('Elegir otra fecha', 'otra')))
        else:
            try:
                corte = datetime.strptime(texto, '%d/%m/%Y').date() if '/' in texto else date.fromisoformat(texto)
                if corte < date.fromisoformat(state.meses[0] + '-01'):
                    raise ValueError('corte_anterior_al_periodo')
            except ValueError:
                await self._enviar(adapter, chat, 'Ingresá una fecha de corte válida, a partir del primer mes elegido.',
                                   self._teclado(state))
                return True
            state.corte = corte
            await self._elegir_libros(adapter, chat, state)
        return True

    async def callback(self, adapter, query, data, cb):
        chat, actor = cb['chat_id'], query.from_user.id
        thread = getattr(query.message, 'message_thread_id', None)
        if cb['chat_type'] != 'private' or str(chat) != str(actor) or thread is not None:
            await query.answer('Consultá Hechos contables desde el chat privado.')
            return
        clave = self._key(chat, thread, actor)
        if data == 'hc:start':
            await self._abrir(adapter, query, clave, chat)
            return
        state = self._activa(clave)
        partes = data.split(':')
        if state is None or len(partes) < 3:
            await query.answer('Esta selección venció. Volvé a abrir Hechos contables.')
            return
        if partes[2] != state.nonce:
            await query.answer('Este botón ya no está vigente. Usá la selección actual.')
            return
        accion = partes[1]
        if accion == 'cancel' and state.stage != 'consultando':
            self.states.pop(clave)
            await query.answer('Consulta cancelada.')
        elif state.stage == 'lote' and accion in ACCIONES:
            item = partes[3] if len(partes) == 4 else None
            if accion in {'lt', 'lu'}:
                inicio = state.lote.pagina * POR_PAGINA
                ofrecidos = state.lote.visibles[inicio:inicio + POR_PAGINA]
                if item not in {str(fila['id']) for fila in ofrecidos if fila['elegible']}:
                    await query.answer('Ese contribuyente no está en la selección ofrecida.')
                    return
            estado = state.lote.accion(ACCIONES[accion], item)
            teclado = self._teclado_lote(state)
            await query.answer(estado or '')
            from telegram.error import BadRequest
            try:
                await query.edit_message_text(state.lote.texto(_TITULO), reply_markup=teclado)
            except BadRequest as exc:
                if 'message is not modified' not in str(exc).lower():
                    raise
        elif state.stage == 'lote' and accion == 'lc' and state.lote.marcados:
            state.stage = 'hechos_periodo'
            await query.answer()
            await self._pedir_periodo(adapter, chat, state)
        elif state.stage == 'corte' and accion == 'usar':
            state.stage = 'libros'
            await query.answer()
            await self._elegir_libros(adapter, chat, state)
        elif state.stage == 'corte' and accion == 'otra':
            state.stage = 'hechos_corte_fecha'
            await query.answer()
            await self._enviar(adapter, chat, 'Ingresá la fecha de corte como DD/MM/AAAA.', self._teclado(state))
        elif state.stage == 'libros' and accion in _LIBROS:
            state.stage = 'consultando'  # Antes de esperar la respuesta a este toque.
            await query.answer('Consultando…')
            await self._buscar(adapter, chat, actor, clave, state, _LIBROS[accion])
        else:
            await query.answer('Este paso ya se completó o todavía no está disponible.')

    async def _buscar(self, adapter, chat, actor, clave, state, libros):
        def cargar():
            ids = ','.join(str(item['id']) for item in state.lote.elegidos)
            origen = FiscalScope._telegram_id(actor)
            tipos = ','.join(_literal(libro) for libro in libros)
            filas = self.portal._write_query(
                f"SELECT json_build_object('ticket',console.fn_contabilidad_telegram_emitir({origen},"
                f"ARRAY[{ids}]::bigint[],{_literal(state.meses[0])},{_literal(state.meses[-1])},"
                f"{_literal(state.corte.isoformat())}::date,ARRAY[{tipos}]::text[]))::text;"
            )
            if len(filas) != 1 or not filas[0].get('ticket'):
                return {'estado': 'sin_permiso'}
            return self.consultar(self.origen, filas[0]['ticket'])

        try:
            resultado = await asyncio.to_thread(cargar)
        except (RuntimeError, OSError, ValueError):
            resultado = {'estado': 'error'}
        if self.states.get(clave) is not state:
            return
        self.states.pop(clave)
        for mensaje in _mensajes(resultado):
            await self._enviar(adapter, chat, mensaje)


def _mensajes(resultado):
    estado = resultado.get('estado')
    if estado not in ('completa', 'parcial'):
        return ({'sin_permiso': 'No pude verificar el acceso a todos los clientes elegidos.',
                 'rango': 'Elegí menos clientes o un rango más corto para esta consulta.'}.get(
                     estado, 'No pude revisar los libros guardados. Probá de nuevo en un momento.'),)
    lineas = [f"Hechos contables · Corte {resultado['corte']}", 'Revisión parcial.' if estado == 'parcial' else 'Revisión completa.']
    bloques = []
    for fila in resultado['cobertura']:
        detalle = (f"{fila['contribuyente']} · {fila['periodo']}\n{fila['incluidos']} incluidos · "
                   f"{fila['excluidos']} excluidos · {fila['conflictos']} conflictos · {fila['pendientes']} pendientes")
        if fila['motivos']:
            detalle += '\n' + '\n'.join(fila['motivos'])
        if len('\n\n'.join((*lineas, detalle)).encode('utf-16-le')) > 7200:
            if lineas:
                bloques.append('\n\n'.join(lineas))
            lineas = []
        lineas.append(detalle)
    return (*bloques, '\n\n'.join(lineas))
