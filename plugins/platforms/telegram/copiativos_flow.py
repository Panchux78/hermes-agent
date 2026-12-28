"""Vista previa de Copiativos de IVA por la botonera central de Telegram."""
from __future__ import annotations

import asyncio
from base64 import b64decode
import json
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.error import BadRequest

from .contributor_selector import ACCIONES, POR_PAGINA, Lote, selection_command
from .fiscal_scope import AccountNotLinked, FiscalScope, _literal
from .period_input import parse_period

_PREFIJO = 'cv'
_TTL = 600
_MAXIMO = 60
_MAX_RESPUESTA_IMPRESION = 28 * 1024**2  # PDF de Documentos de hasta 20 MiB, codificado en base64.
_PERMISOS = ('contribuyentes.ver', 'documentos.ver', 'operaciones.ejecutar')
_LIBROS = {'compras': ('compras',), 'ventas': ('ventas',), 'ambos': ('compras', 'ventas')}
_TITULO = 'Copiativos de IVA'
_ART = ZoneInfo('America/Argentina/Buenos_Aires')


class _SinRedireccion(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _consultar(origen, ticket, impresion=False):
    url = urlsplit(origen)
    if (url.scheme != 'http' or url.hostname not in ('127.0.0.1', '::1') or not url.port
            or url.path not in ('', '/') or url.query or url.fragment or url.username is not None
            or url.password is not None):
        raise ValueError('origen_copiativos_invalido')
    host = '[::1]' if url.hostname == '::1' else '127.0.0.1'
    paso = 'impresion' if impresion else 'vista-previa'
    request = Request(f'http://{host}:{url.port}/api/internal/copiativos-iva/{paso}', data=b'', method='POST')
    request.add_unredirected_header('X-Copiativos-Ticket', str(UUID(ticket)))
    try:
        with build_opener(ProxyHandler({}), _SinRedireccion()).open(request, timeout=60) as response:
            data = json.loads(response.read(_MAX_RESPUESTA_IMPRESION if impresion else 1_000_000))
            return data if isinstance(data, dict) else {'estado': 'error'}
    except HTTPError as exc:
        with exc:
            if exc.code == 422:
                if impresion:
                    try:
                        motivo = json.loads(exc.read(4096)).get('detail')
                    except (ValueError, AttributeError):
                        motivo = None
                    if isinstance(motivo, str) and motivo.startswith((
                        'El PDF con letra ', 'El listado tiene datos que no pueden representarse en el formato acordado.',
                    )):
                        return {'estado': 'pdf_no_cabe', 'motivo': motivo}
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
    casos: tuple[dict, ...] = ()
    elegido: dict | None = None
    pagina: int = 0
    folio: int | None = None
    oferta: str | None = None
    letra: int | None = None   # None: la letra guardada para el libro
    marcados_pdf: set[int] = field(default_factory=set)
    numeracion_corrida: bool = False


class CopiativosFlow:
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
        state.nonce = secrets.token_hex(6)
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
            rows = self.portal._query(f'SELECT row_to_json(c)::text FROM console.fn_copiativos_telegram_cartera({actor}) c;')
            return Lote.desde_filas(state.nonce, rows, maximo=_MAXIMO)

        try:
            lote = await asyncio.to_thread(cargar)
            aviso = None if lote.items else 'No hay clientes disponibles para esta consulta.'
        except AccountNotLinked:
            aviso = 'Vinculá tu cuenta de Telegram con tu usuario de ContaBot para consultar.'
        except PermissionError:
            aviso = 'Tu usuario no tiene permiso para consultar Copiativos de IVA.'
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
        state.stage = 'copiativos_periodo'
        await self._enviar(adapter, chat, 'Ingresá el mes o el rango de meses. Por ejemplo, 09/2026 o 07/2026-09/2026.',
                           self._teclado(state))

    async def _elegir_libros(self, adapter, chat, state):
        state.stage = 'libros'
        await self._enviar(adapter, chat, 'Elegí qué libros revisar.',
                           self._teclado(state, ('Compras', 'compras'), ('Ventas', 'ventas'),
                                         ('Compras y ventas', 'ambos'), ('Cambiar período', 'periodo')))

    async def text(self, adapter, message):
        chat = message.chat_id
        actor = message.from_user.id
        if str(chat) != str(actor) or getattr(message, 'message_thread_id', None) is not None:
            return False
        clave = self._key(chat, None, actor)
        state = self._activa(clave)
        if not state or state.stage not in {'lote', 'copiativos_periodo', 'folio'}:
            return False
        texto = (message.text or '').strip()
        comando = selection_command(texto)
        if comando == 'cancelar':
            self.states.pop(clave)
            await self._enviar(adapter, chat, 'Consulta cancelada.')
            return True
        if state.stage == 'folio':
            if texto.casefold() == 'sin numeración':
                state.folio = None
            elif len(texto) <= 18 and texto.isascii() and texto.isdecimal():
                state.folio = int(texto)
            else:
                await self._enviar(adapter, chat, 'Ingresá un número de folio o escribí «sin numeración».')
                return True
            state.stage = 'opciones'
            formato = 'Sin numeración' if state.folio is None else f'Último folio {state.folio}'
            await self._enviar(adapter, chat, formato, self._teclado(state, ('Revisar configuración', 'cfg')))
        elif state.stage == 'lote':
            if comando == 'listo' and state.lote.marcados:
                await self._pedir_periodo(adapter, chat, state)
            else:
                state.lote.filtrar(texto if comando != 'listo' else '')
                await self._enviar(adapter, chat, state.lote.texto(_TITULO), self._teclado_lote(state))
        else:
            try:
                periodo = parse_period(texto, 'copiativos-iva')
            except ValueError as exc:
                await self._enviar(adapter, chat, str(exc), self._teclado(state))
                return True
            if len(periodo.months) * len(state.lote.marcados) > 120:
                await self._enviar(adapter, chat, 'Elegí menos clientes o un rango más corto para la vista previa.',
                                   self._teclado(state))
                return True
            state.meses = periodo.months
            await self._elegir_libros(adapter, chat, state)
        return True

    async def callback(self, adapter, query, data, cb):
        chat, actor = cb['chat_id'], query.from_user.id
        thread = getattr(query.message, 'message_thread_id', None)
        if cb['chat_type'] != 'private' or str(chat) != str(actor) or thread is not None:
            await query.answer('Consultá Copiativos de IVA desde el chat privado.')
            return
        clave = self._key(chat, thread, actor)
        if data == 'cv:start':
            await self._abrir(adapter, query, clave, chat)
            return
        state = self._activa(clave)
        partes = data.split(':')
        if len(partes) < 3 or state is None or partes[2] != state.nonce:
            await query.answer('Este botón ya no está vigente. Usá la selección actual.')
            return
        accion = partes[1]
        if accion == 'cancel' and state.stage != 'consultando':
            self.states.pop(clave)
            await query.answer('Consulta cancelada.')
        elif state.stage == 'lote' and accion in ACCIONES:
            item = partes[3] if len(partes) == 4 else None
            inicio = state.lote.pagina * POR_PAGINA
            ofrecidos = state.lote.visibles[inicio:inicio + POR_PAGINA]
            if accion in {'lt', 'lu'} and item not in {str(fila['id']) for fila in ofrecidos if fila['elegible']}:
                await query.answer('Ese contribuyente no está en la selección ofrecida.')
                return
            estado = state.lote.accion(ACCIONES[accion], item)
            teclado = self._teclado_lote(state)
            await query.answer(estado or '')
            try:
                await query.edit_message_text(state.lote.texto(_TITULO), reply_markup=teclado)
            except BadRequest as exc:
                if 'message is not modified' not in str(exc).lower():
                    raise
        elif state.stage == 'lote' and accion == 'lc' and state.lote.marcados:
            state.stage = 'copiativos_periodo'
            await query.answer()
            await self._pedir_periodo(adapter, chat, state)
        elif state.stage == 'resultados' and accion in {'siguiente', 'anterior'}:
            state.pagina += 1 if accion == 'siguiente' else -1
            await query.answer()
            await self._opciones(adapter, chat, state)
        elif state.stage == 'resultados' and accion == 'elegirvarios':
            state.marcados_pdf.clear()
            await query.answer()
            await self._opciones_lote(adapter, chat, state)
        elif state.stage == 'seleccionar_pdf' and accion in {'pdfsig', 'pdfant', 'pdfvolver'}:
            await query.answer()
            if accion == 'pdfvolver':
                await self._opciones(adapter, chat, state)
            else:
                state.pagina += 1 if accion == 'pdfsig' else -1
                await self._opciones_lote(adapter, chat, state)
        elif state.stage == 'seleccionar_pdf' and accion.startswith('m') and accion[1:].isascii() and accion[1:].isdigit():
            indice = int(accion[1:])
            if not state.pagina * 6 <= indice < min((state.pagina + 1) * 6, len(state.casos)):
                await query.answer('Elegí un período de esta página.')
                return
            self._marcar_periodos(state, indice)
            await query.answer()
            await self._opciones_lote(adapter, chat, state)
        elif ((state.stage == 'seleccionar_pdf' and accion == 'pdfrevisar' and state.marcados_pdf)
              or (state.stage == 'aceptar_lote_pdf' and accion == 'pdfguardar')):
            state.stage = 'consultando'
            await query.answer('Procesando…')
            await self._procesar_lote(adapter, chat, actor, clave, state, aceptar=accion == 'pdfguardar')
        elif state.stage == 'aceptar_lote_pdf' and accion == 'pdfeditar':
            await query.answer()
            await self._opciones_lote(adapter, chat, state)
        elif state.stage == 'resultados' and accion.startswith('e') and accion[1:].isascii() and accion[1:].isdigit():
            indice = int(accion[1:])
            if not state.pagina * 6 <= indice < min((state.pagina + 1) * 6, len(state.casos)):
                await query.answer('Elegí uno de los libros de esta página.')
                return
            state.elegido, state.stage, state.letra = state.casos[indice], 'opciones', None
            await query.answer()
            await self._menu_libro(adapter, chat, state)
        elif state.stage == 'opciones' and accion == 'letra':
            # Recorre las letras posibles; «la del libro» usa la última elegida para ese libro.
            state.letra = _LETRAS[(_LETRAS.index(state.letra) + 1) % len(_LETRAS)]
            await query.answer()
            await self._menu_libro(adapter, chat, state)
        elif state.stage == 'opciones' and accion == 'casos':
            await query.answer()
            await self._opciones(adapter, chat, state)
        elif state.stage == 'opciones' and accion == 'folio':
            state.stage = 'folio'
            await query.answer()
            await self._enviar(adapter, chat, 'Ingresá el último folio usado o escribí «sin numeración».',
                               self._teclado(state))
        elif state.stage == 'aceptar' and accion == 'pdfvolveruno':
            state.numeracion_corrida = False
            await query.answer()
            await self._menu_libro(adapter, chat, state)
        elif (state.stage == 'opciones' and accion in {'cfg', 'pdf', 'xls'}) or (state.stage == 'aceptar' and accion == 'aceptar'):
            state.stage = 'consultando'
            await query.answer('Procesando…')
            await self._impresion(adapter, chat, actor, clave, state, accion)
        elif state.stage == 'libros' and accion == 'periodo':
            await self._pedir_periodo(adapter, chat, state)
            await query.answer()
        elif state.stage == 'libros' and accion in _LIBROS:
            if len(state.meses) * len(state.lote.marcados) * len(_LIBROS[accion]) > 120:
                await query.answer('Elegí un libro o un rango más corto.')
                return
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
                f"SELECT json_build_object('ticket',console.fn_copiativos_telegram_emitir({origen},"
                f"ARRAY[{ids}]::bigint[],{_literal(state.meses[0])},{_literal(state.meses[-1])},"
                f"ARRAY[{tipos}]::text[]))::text;"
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
        state.casos = tuple(c for c in resultado.get('casos', [])
                            if c.get('estado') == 'disponible' and c.get('id_contribuyente'))
        if not state.casos:
            self.states.pop(clave)
        for mensaje in _mensajes(resultado):
            await self._enviar(adapter, chat, mensaje)

        if state.casos:
            await self._opciones(adapter, chat, state)

    async def _menu_libro(self, adapter, chat, state):
        letra = 'la del libro' if state.letra is None else f'{state.letra} puntos'
        await self._enviar(adapter, chat, f'{self._nombre(state.elegido)}\nLetra: {letra}.',
                           self._teclado(state, ('Preparar PDF', 'pdf'), ('Preparar Excel', 'xls'),
                                         ('Cambiar letra', 'letra'), ('Configurar folio', 'folio'),
                                         ('Ver otros libros', 'casos')))

    @staticmethod
    def _nombre(caso):
        return f"{_texto(caso.get('contribuyente'), 42)} · {caso.get('libro', '').title()} · {caso.get('periodo')}"

    async def _opciones(self, adapter, chat, state):
        state.stage = 'resultados'
        inicio = state.pagina * 6
        botones = [(self._nombre(caso), f'e{i}') for i, caso in
                   enumerate(state.casos[inicio:inicio + 6], inicio)]
        if inicio:
            botones.append(('Anterior', 'anterior'))
        if inicio + 6 < len(state.casos):
            botones.append(('Siguiente', 'siguiente'))
        if any(not caso.get('definitivo') for caso in state.casos):
            botones.append(('Elegir varios PDF', 'elegirvarios'))
        await self._enviar(adapter, chat, 'Elegí el libro que querés imprimir o configurar.',
                           self._teclado(state, *botones))

    @staticmethod
    def _periodo_api(caso):
        mes, anio = caso['periodo'].split('/')
        return f'{anio}-{mes}'

    def _marcar_periodos(self, state, indice):
        caso = state.casos[indice]
        if caso.get('definitivo'):
            return
        if indice in state.marcados_pdf:
            state.marcados_pdf.remove(indice)
        else:
            state.marcados_pdf.add(indice)

    async def _opciones_lote(self, adapter, chat, state):
        state.numeracion_corrida = False
        state.stage = 'seleccionar_pdf'
        inicio = state.pagina * 6
        botones = [(f"{'☑' if i in state.marcados_pdf else '☐'} {self._nombre(caso)}", f'm{i}')
                   for i, caso in enumerate(state.casos[inicio:inicio + 6], inicio) if not caso.get('definitivo')]
        if inicio:
            botones.append(('Anterior', 'pdfant'))
        if inicio + 6 < len(state.casos):
            botones.append(('Siguiente', 'pdfsig'))
        if state.marcados_pdf:
            botones.append((f'Revisar {len(state.marcados_pdf)} PDF', 'pdfrevisar'))
        botones.append(('Volver a los libros', 'pdfvolver'))
        await self._enviar(adapter, chat, 'Elegí los períodos a confirmar. Se guardan sólo los períodos que marques.',
                           self._teclado(state, *botones))

    async def _procesar_lote(self, adapter, chat, actor, clave, state, *, aceptar):
        if aceptar:
            pedido = {'lote_accion': 'confirmar', 'oferta': state.oferta, 'aceptada': True}
            if state.numeracion_corrida:
                pedido['numeracion_corrida'] = True
        else:
            items = []
            for i in sorted(state.marcados_pdf):
                caso = state.casos[i]
                items.append({'id_contribuyente': caso['id_contribuyente'], 'libro': caso['libro'],
                              'periodo': self._periodo_api(caso)})
            pedido = {'lote_accion': 'preparar', 'desde': state.meses[0], 'items': items, 'seleccion_explicita': True}

        def consultar():
            persona = FiscalScope._telegram_id(actor)
            entrada = _literal(json.dumps(pedido, ensure_ascii=True))
            filas = self.portal._write_query(
                f"SELECT json_build_object('ticket',console.fn_copiativos_telegram_lote({persona},"
                f"{entrada}::jsonb))::text;"
            )
            return self.consultar(self.origen, filas[0]['ticket'], impresion=True) if len(filas) == 1 and filas[0].get('ticket') else {}

        try:
            salida = await asyncio.to_thread(consultar)
        except (OSError, RuntimeError, ValueError):
            salida = {}
        if self.states.get(clave) is not state:
            return
        if not salida.get('clave'):
            if aceptar and (not salida or salida.get('estado') == 'error'):
                state.stage = 'aceptar_lote_pdf'
                await self._enviar(adapter, chat, 'El resultado está pendiente de verificar. Se conserva la misma confirmación.',
                                   self._teclado(state, ('Verificar lote', 'pdfguardar'), ('Volver', 'pdfeditar')))
            else:
                await self._enviar(adapter, chat, 'No pude completar la revisión. Volvé a seleccionar los períodos.')
                await self._opciones_lote(adapter, chat, state)
            return
        items = salida.get('items', [])
        guardados = sum(i['estado'] == 'confirmado' for i in items)
        por_confirmar = [i for i in items if i['estado'] == 'previa']
        pendientes = len(por_confirmar)

        def referencia(item):
            return item['id_contribuyente'], item['libro'], item['periodo']

        if not aceptar and {referencia(i) for i in items} != {referencia(i) for i in pedido['items']}:
            await self._enviar(adapter, chat, 'La revisión no coincide con los períodos elegidos. Volvé a prepararla.')
            await self._opciones_lote(adapter, chat, state)
            return

        lineas = []
        for i in items:
            folios = f"folios {i['desde']} a {i['hasta']}" if i.get('desde') is not None else 'sin numeración'
            estado = {
                'previa': f"{i['paginas']} páginas, {folios}",
                'confirmado': f"Confirmado, {folios}",
                'confirmado_previo': f"Ya confirmado, {folios}",
            }.get(i['estado'], _texto(i.get('motivo'), 180))
            lineas.append(f'{self._nombre(i)} · {estado}')
        for inicio in range(0, len(lineas), 10):
            await self._enviar(adapter, chat, '\n'.join(lineas[inicio:inicio + 10]))
        if aceptar:
            cerrados = {referencia(i) for i in items
                        if i['estado'] in ('confirmado', 'confirmado_previo')}
            for caso in state.casos:
                if (caso['id_contribuyente'], caso['libro'], self._periodo_api(caso)) in cerrados:
                    caso['definitivo'] = True
            await self._enviar(adapter, chat, f'Se guardaron {guardados} PDF definitivos. Están en Documentos junto con sus Excel.')
            state.marcados_pdf.clear()
            await self._opciones(adapter, chat, state)
        elif pendientes:
            state.oferta, state.stage = salida['clave'], 'aceptar_lote_pdf'
            con_folios = sum(i.get('desde') is not None for i in por_confirmar)
            if not con_folios:
                detalle = 'guarda los libros sin numeración'
            elif con_folios == pendientes:
                detalle = 'usa los folios indicados'
            else:
                detalle = 'usa los folios indicados en los libros numerados'
            advertencias = [f'{self._nombre(i)}: {_meses_pendientes(i)}' for i in por_confirmar
                            if i.get('desde') is not None and i.get('pendientes_anteriores')]
            state.numeracion_corrida = bool(advertencias)
            if state.numeracion_corrida:
                await self._enviar(adapter, chat, _AVISO_NUMERACION_CORRIDA)
                for inicio in range(0, len(advertencias), 10):
                    await self._enviar(adapter, chat, 'Meses anteriores sin cerrar:\n' + '\n'.join(advertencias[inicio:inicio + 10]))
            boton = 'Acepto la numeración corrida y guardo' if state.numeracion_corrida else f'Guardar {pendientes} definitivos'
            await self._enviar(adapter, chat, f'Confirmar {pendientes} PDF definitivos {detalle}.',
                               self._teclado(state, (boton, 'pdfguardar'), ('Volver', 'pdfeditar')))
        else:
            await self._opciones_lote(adapter, chat, state)

    async def _impresion(self, adapter, chat, actor, clave, state, accion):
        elegido = state.elegido
        if accion == 'aceptar':
            pedido = {'oferta': state.oferta}
            if state.numeracion_corrida:
                pedido['numeracion_corrida'] = True
        else:
            state.numeracion_corrida = False
            mes, anio = elegido['periodo'].split('/')
            pedido = {'id_contribuyente': elegido['id_contribuyente'], 'libro': elegido['libro'],
                      'periodo': f'{anio}-{mes}',
                      'accion': {'cfg': 'configurar', 'xls': 'excel'}.get(accion, 'confirmar')}
            if accion == 'cfg':
                pedido['ultimo_folio'] = state.folio
            elif state.letra is not None:
                pedido['letra'] = state.letra

        def consultar():
            persona = FiscalScope._telegram_id(actor)
            entrada = _literal(json.dumps(pedido, ensure_ascii=True))
            filas = self.portal._write_query(
                f"SELECT json_build_object('ticket',console.fn_copiativos_telegram_impresion({persona},"
                f"{entrada}::jsonb))::text;"
            )
            if len(filas) == 1 and filas[0].get('ticket'):
                return self.consultar(self.origen, filas[0]['ticket'], impresion=True)
            return {}

        try:
            salida = await asyncio.to_thread(consultar)
        except (OSError, RuntimeError, ValueError):
            salida = {}
        if self.states.get(clave) is not state:
            return
        if accion == 'pdf' and salida.get('estado') == 'pdf_no_cabe':
            state.stage = 'opciones'
            await self._enviar(adapter, chat, salida['motivo'])
            await self._menu_libro(adapter, chat, state)
            return
        if accion != 'aceptar' and salida.get('clave'):
            state.oferta, state.stage = salida['clave'], 'aceptar'
            if accion == 'cfg':
                base, nuevo = salida['ultimo_folio'], salida['solicitado']
                texto = f"Último folio: {base if base is not None else 'sin numeración'} → {nuevo if nuevo is not None else 'sin numeración'}."
                boton = 'Confirmar configuración'
            elif accion == 'xls':
                rango = (f"Numeración desde {salida['desde']} al imprimir." if salida.get('desde')
                         else 'Sin numeración.')
                texto = (f"Presentación {salida['secuencia']}. Letra inicial de {salida.get('letra')} puntos. "
                         f"{rango} Sólo el Excel editable: no se guarda el PDF definitivo ni cambia el último folio. "
                         "Después de imprimir, informá el último folio usado en Configurar folio.")
                boton = 'Generar Excel'
            else:
                rango = f"Folios {salida['desde']} a {salida['hasta']}." if salida.get('desde') else 'Sin numeración.'
                texto = (f"Presentación {salida['secuencia']}. {salida['paginas']} páginas con letra {salida.get('letra')}. "
                         f"{rango} Se guardan el PDF definitivo y el Excel editable.")
                state.numeracion_corrida = salida.get('desde') is not None and bool(salida.get('pendientes_anteriores'))
                if state.numeracion_corrida:
                    texto += f'\n\n{_AVISO_NUMERACION_CORRIDA}\nMeses anteriores sin cerrar: {_meses_pendientes(salida)}.'
                    boton = 'Acepto la numeración corrida y guardo'
                else:
                    boton = 'Confirmar PDF definitivo'
            if detalle_formato := _texto(salida.get('detalle_formato'), 180):
                texto = f"{detalle_formato} {texto}"
            botones = [(boton, 'aceptar')]
            if state.numeracion_corrida:
                botones.append(('Volver', 'pdfvolveruno'))
            await self._enviar(adapter, chat, f"{self._nombre(elegido)}\n{texto}", self._teclado(state, *botones))
            return
        if salida.get('codigo') == 'confirmada':
            if salida.get('pdf'):
                # El Excel es el mismo listado, editable para achicar la letra antes de imprimir.
                archivos = [(salida['pdf'], 'copiativo-iva.pdf')]
                if salida.get('excel'):
                    archivos.append((salida['excel'], 'copiativo-iva.xlsx'))
                try:
                    for contenido, nombre in archivos:
                        await adapter._bot.send_document(chat_id=chat, document=InputFile(
                            b64decode(contenido, validate=True), filename=nombre))
                except Exception:
                    state.stage = 'aceptar'
                    await self._enviar(adapter, chat, 'El PDF y el Excel ya están en Documentos. Podés reintentar el envío.',
                                       self._teclado(state, ('Reenviar PDF', 'aceptar')))
                    return
            else:
                await self._enviar(adapter, chat, 'PDF definitivo y Excel editable guardados. Descargalos desde Documentos.')
        elif salida.get('codigo') == 'excel_generado' and salida.get('excel'):
            try:
                await adapter._bot.send_document(chat_id=chat, document=InputFile(
                    b64decode(salida['excel'], validate=True), filename='copiativo-iva.xlsx'))
            except Exception:
                state.stage = 'aceptar'
                await self._enviar(adapter, chat, 'El Excel ya está en Documentos. Podés reintentar el envío.',
                                   self._teclado(state, ('Reenviar Excel', 'aceptar')))
                return
        elif salida.get('codigo') == 'folio_configurado':
            await self._enviar(adapter, chat, 'Configuración de folios guardada.')
        else:
            if accion == 'aceptar' and (not salida or salida.get('estado') == 'error'):
                state.stage = 'aceptar'
                await self._enviar(adapter, chat, 'No pude verificar el resultado. Podés volver a consultarlo.',
                                   self._teclado(state, ('Verificar resultado', 'aceptar')))
                return
            await self._enviar(adapter, chat, salida.get('motivo') or 'No pude preparar la operación. Probá nuevamente.')
        await self._opciones(adapter, chat, state)


_LETRAS = (None, 6, 7, 8, 9, 10, 11, 12)
_AVISO_NUMERACION_CORRIDA = 'Quedan meses anteriores sin cerrar, la numeración quedará corrida.'


def _meses_pendientes(item):
    return ', '.join('/'.join(mes.split('-')[::-1]) for mes in item['pendientes_anteriores'])


def _texto(valor, maximo=180):
    return ' '.join(str(valor or '').split())[:maximo]


def _formato_pesos(valor):
    try:
        importe = Decimal(valor)
    except (InvalidOperation, TypeError, ValueError):
        return '—'
    if not importe.is_finite():
        return '—'
    # Mismo redondeo de presentación que Intl.NumberFormat('es-AR') en el panel.
    with localcontext() as contexto:
        contexto.rounding = ROUND_HALF_UP
        numero = format(importe, ',.2f').translate(str.maketrans(',.', '.,'))
    return f"-$ {numero[1:]}" if numero.startswith('-') else f"$ {numero}"


def _detalle(caso):
    libro = {'compras': 'Compras', 'ventas': 'Ventas'}.get(caso['libro'], 'Libro')
    titulo = f"{_texto(caso['contribuyente'])} · {libro} · {caso['periodo']}"
    if caso['estado'] != 'disponible':
        motivo = _texto(caso.get('motivo'), 320) or 'Libro pendiente de verificación.'
        if caso.get('estado') == 'no_presentado':
            motivo += ' Volvé a comprobarlo desde ARCA › Consultar › Libros IVA.'
        return f"{titulo}\n{motivo}"
    lineas = [titulo, f"{caso['cantidad']} comprobantes · Presentación {caso['secuencia']}."]
    if caso.get('condiciones_pendientes'):
        lineas.append(f"{caso['condiciones_pendientes']} condiciones de IVA pendientes.")
    if caso.get('encabezado'):
        faltantes = sum(not dato.get('valor') for dato in caso['encabezado'].values())
        if faltantes:
            lineas.append(f"{faltantes} datos del encabezado pendientes.")
    if caso.get('muestra'):
        lineas.append(f"Muestra de {len(caso['muestra'])}:")
        for fila in caso['muestra']:
            fecha = '/'.join(reversed(fila['fecha'].split('-')))
            detalle = f"{fecha} · {_texto(fila['comprobante'], 90)} · {_texto(fila.get('contraparte'), 70)}"
            if fila.get('importe_ars') is not None:
                detalle += f" · {_formato_pesos(fila['importe_ars'])}"
            linea = _texto(fila.get('condicion_iva') or fila.get('aviso'), 130)
            if fila.get('consultado_en'):
                fecha_padron = datetime.fromisoformat(fila['consultado_en']).astimezone(_ART).strftime('%d/%m/%Y')
                linea = f"{linea} (padrón del {fecha_padron})" if linea else f"Padrón del {fecha_padron}"
            lineas.append(f"{detalle} · {linea}" if linea else detalle)
    return '\n'.join(lineas)


def _mensajes(resultado):
    estado = resultado.get('estado')
    resumen = {
        'completa': 'Vista previa lista.',
        'parcial': 'Vista previa con libros pendientes.',
        'sin_libros': 'No encontramos libros verificables en la selección.',
    }
    if estado not in resumen:
        return ({'sin_permiso': 'No pude verificar el acceso a todos los clientes elegidos.',
                 'rango': 'Elegí menos clientes o un rango más corto para la vista previa.'}.get(
                     estado, 'No pude revisar los libros guardados. Probá de nuevo en un momento.'),)
    partes = [f"Copiativos de IVA\n{resumen[estado]}"]
    bloques = []
    for caso in resultado['casos']:
        detalle = _detalle(caso)
        if len('\n\n'.join((*partes, detalle)).encode('utf-16-le')) > 7200:
            bloques.append('\n\n'.join(partes))
            partes = []
        if len(detalle.encode('utf-16-le')) <= 7200:
            partes.append(detalle)
            continue
        lineas = []
        for linea in detalle.splitlines():
            if len('\n'.join((*lineas, linea)).encode('utf-16-le')) > 7200:
                bloques.append('\n'.join(lineas))
                lineas = []
            lineas.append(linea)
        partes.append('\n'.join(lineas))
    return (*bloques, '\n\n'.join(partes))
