"""Shared contributor chooser for Telegram workflows.

The data source remains owned by each workflow. This module owns the common
zero/one/many decision, the offered-candidate snapshot and its inline picker.
"""
from __future__ import annotations

import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from plugins.platforms.telegram.menu_buttons import menu_label


CONTRIBUTOR_PROMPT = "Ingresá nombre, CUIT o alias del contribuyente."
MULTIPLE_CONTRIBUTORS_TEXT = "Encontré varias coincidencias. Elegí un contribuyente:"
NO_CONTRIBUTORS_TEXT = "No encontré contribuyentes con ese dato. " + CONTRIBUTOR_PROMPT
NOT_ELIGIBLE_TEXT = "No está habilitado para esta función."
CANCELLED_TEXT = "Selección cancelada."
PICK_AT_LEAST_ONE = "Elegí al menos un contribuyente."
BATCH_PROMPT = CONTRIBUTOR_PROMPT + " Escribí LISTO para continuar o Cancelar."

def selection_command(text: str | None) -> str:
    return (text or '').strip().casefold()

async def consume_selection_command(states, key, text, send, *, batch=False) -> bool:
    command = selection_command(text)
    if command == 'cancelar':
        states.pop(key, None)
        await send(CANCELLED_TEXT)
    elif command == 'listo' and not batch:
        await send(CONTRIBUTOR_PROMPT)
    else:
        return False
    return True

def add_contributor(selected: list[dict[str, Any]], item: dict[str, Any]) -> str:
    if any(int(row['id']) == int(item['id']) for row in selected):
        return f"{item['nombre']} ya estaba en la selección."
    selected.append(dict(item))
    return f"Agregado: {item['nombre']}."

def include_unavailable(eligible, visible, reason=NOT_ELIGIBLE_TEXT):
    by_id = {int(row['id']): row for row in eligible}
    return [*eligible, *({**row, 'elegible': False, 'motivo': reason}
                          for row in visible if int(row['id']) not in by_id)]



def begin_contributor_offer(state) -> str:
    """Invalidate buttons before resolving a replacement search."""
    state.nonce = secrets.token_hex(5)
    state.candidates = {}
    return state.nonce


def visible_cuit(cuit: str) -> str:
    return f"{cuit[:2]}-******-{cuit[-1:]}" if re.fullmatch(r"\d{11}", cuit or "") else "CUIT oculto"


@dataclass(frozen=True)
class ContributorOffer:
    """Immutable snapshot of the candidates actually offered to the user."""

    candidates: dict[int, dict[str, Any]]
    unavailable: dict[int, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_rows(cls, rows: Iterable[dict[str, Any]], *, allow_missing_cuit: bool = False) -> "ContributorOffer":
        candidates: dict[int, dict[str, Any]] = {}
        unavailable: dict[int, dict[str, Any]] = {}
        for source in rows:
            if not isinstance(source, dict):
                raise ValueError("contributor_candidate_invalid")
            try:
                item_id = int(source["id"])
                name = str(source["nombre"]).strip()
                cuit = source["cuit"]
                if cuit is not None:
                    cuit = re.sub(r"[^0-9]", "", str(cuit))
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("contributor_candidate_invalid") from exc
            valid_cuit = allow_missing_cuit if cuit is None else bool(re.fullmatch(r"\d{11}", cuit))
            if item_id <= 0 or not name or not valid_cuit:
                raise ValueError("contributor_candidate_invalid")
            if item_id in candidates or item_id in unavailable:
                raise ValueError("contributor_candidate_duplicate")
            target = unavailable if source.get("elegible") is False else candidates
            target[item_id] = {**source, "cuit": cuit}
        return cls(candidates, unavailable)

    @property
    def status(self) -> str:
        if not self.candidates:
            return "unavailable" if self.unavailable else "empty"
        return "single" if len(self.candidates) == 1 and not self.unavailable else "multiple"

    @property
    def message(self) -> str:
        heading = {
            "empty": NO_CONTRIBUTORS_TEXT,
            "unavailable": "Ninguna coincidencia está habilitada. " + CONTRIBUTOR_PROMPT,
            "multiple": MULTIPLE_CONTRIBUTORS_TEXT,
            "single": CONTRIBUTOR_PROMPT,
        }[self.status]
        return "\n".join([heading, *(unavailable_text(row) for row in self.unavailable.values())])

    @property
    def candidate_ids(self) -> tuple[int, ...]:
        return tuple(self.candidates)

    @property
    def single(self) -> dict[str, Any] | None:
        return next(iter(self.candidates.values())) if self.status == "single" else None

    def pick(self, item_id: int) -> dict[str, Any] | None:
        return self.candidates.get(item_id)

    def keyboard(
        self,
        *,
        callback_prefix: str,
        nonce: str,
        cancel_text: str,
        selected_count: int = 0,
        button_factory=None,
        markup_factory=None,
    ) -> InlineKeyboardMarkup:
        # Most flows use two letters; Apócrifos uses the registered `apo` prefix.
        if not re.fullmatch(r"[a-z]{2,3}", callback_prefix) or not nonce:
            raise ValueError("contributor_callback_invalid")
        button_factory = button_factory or InlineKeyboardButton
        markup_factory = markup_factory or InlineKeyboardMarkup
        rows = [
            [button_factory(
                contributor_label(row),
                callback_data=f"{callback_prefix}:select:{nonce}:{item_id}",
            )]
            for item_id, row in self.candidates.items()
        ]
        rows.extend(selection_actions(callback_prefix, nonce, selected_count, cancel_text, button_factory))
        return markup_factory(rows)


def selection_actions(prefix, nonce, count, cancel_text=None, button_factory=None):
    button = button_factory or InlineKeyboardButton
    rows = [[button(cancel_text or menu_label('✕', 'Cancelar'), callback_data=f'{prefix}:cancel:{nonce}')]]
    if count:
        rows.insert(0, [button(menu_label('✅', f'Listo ({count})'), callback_data=f'{prefix}:lc:{nonce}')])
    return rows


def contributor_label(row) -> str:
    return menu_label("👤", f"{row['nombre'][:48]} — {visible_cuit(str(row['cuit']))}")


def unavailable_text(row) -> str:
    reason = str(row.get('motivo') or NOT_ELIGIBLE_TEXT).replace('\n', ' ')[:160]
    return f"• {row['nombre'][:72]} — {visible_cuit(str(row['cuit']))}: {reason}"


POR_PAGINA = 8
MAXIMO = 200


def plano(texto: str) -> str:
    texto = unicodedata.normalize('NFKD', texto or '').encode('ascii', 'ignore').decode()
    return re.sub(r'\s+', ' ', texto).strip().casefold()


@dataclass
class Lote:
    nonce: str
    items: list[dict[str, Any]]
    marcados: set[int] = field(default_factory=set)
    filtro: str = ''
    pagina: int = 0
    coincidencias_alias: set[int] = field(default_factory=set)
    maximo: int = MAXIMO
    # «Marcar todos» sin filtro y sin desmarcar después: quien llama puede pedir «toda la cartera» aunque el
    # tope de la corrida haya dejado marcados menos (#341, dictamen 3652).
    todos: bool = False

    @classmethod
    def desde_filas(cls, nonce: str, rows: list[Any], maximo: int = MAXIMO) -> 'Lote':
        items = []
        for r in rows:
            if not isinstance(r, dict) or not str(r.get('id', '')).isdigit() or not r.get('nombre'):
                raise ValueError('lote_fila_invalida')
            items.append({'id': int(r['id']), 'nombre': str(r['nombre']).strip(), 'cuit': re.sub(r'\D', '', str(r.get('cuit') or '')),
                          'slug': str(r.get('slug') or r.get('alias') or ''),
                          'asignado': bool(r.get('asignado')), 'elegible': r.get('elegible', True) is not False,
                          'motivo': r.get('motivo')})
        return cls(nonce, items, maximo=maximo)

    @property
    def elegibles(self) -> list[dict[str, Any]]:
        return [i for i in self.items if i['elegible']]

    @property
    def visibles(self) -> list[dict[str, Any]]:
        if not self.filtro:
            return self.items
        f = plano(self.filtro); digitos = re.sub(r'\D', '', self.filtro)
        return [i for i in self.items if f in plano(i['nombre']) or f in plano(i['slug'])
                or i['id'] in self.coincidencias_alias
                or (len(digitos) >= 3 and digitos in i['cuit'])]

    @property
    def seleccionables(self) -> list[dict[str, Any]]:
        return [i for i in self.visibles if i['elegible']]

    @property
    def paginas(self) -> int:
        return max(1, -(-len(self.visibles) // POR_PAGINA))

    @property
    def elegidos(self) -> list[dict[str, Any]]:
        return [i for i in self.elegibles if i['id'] in self.marcados]

    def filtrar(self, texto: str, coincidencias_alias=()) -> None:
        self.coincidencias_alias = set(coincidencias_alias)
        self.filtro = (texto or '').strip()[:60]
        self.pagina = 0

    def accion(self, accion: str, valor: str | None = None) -> str | None:
        """Aplica un toque; devuelve un aviso corto para la respuesta del botón, si hace falta."""
        validos = {i['id'] for i in self.elegibles}
        if accion in {'t', 'u'} and valor and valor.isdigit() and int(valor) in validos:
            cid = int(valor)
            if accion == 'u':
                self.marcados.discard(cid)
                self.todos = False
            elif cid in self.marcados:
                return "Ese contribuyente ya estaba en la selección."
            elif len(self.marcados) >= self.maximo:
                return f'Hasta {self.maximo} clientes por corrida.'
            else:
                self.marcados.add(cid)
        elif accion == 'p' and valor and valor.isdigit():
            self.pagina = min(max(int(valor), 0), self.paginas - 1)
        elif accion == 'a':
            self.todos = self.todos or not self.filtro
            nuevos = [i['id'] for i in self.seleccionables if i['id'] not in self.marcados]
            espacio = self.maximo - len(self.marcados)
            self.marcados.update(nuevos[:espacio])
            if len(nuevos) > espacio:
                return f'Marqué {espacio}: hasta {self.maximo} clientes por corrida.'
        elif accion == 'n':
            self.marcados -= {i['id'] for i in self.visibles}
            self.todos = False
        elif accion == 'm':
            self.todos = False
            mios = [i['id'] for i in self.elegibles if i['asignado']]
            self.marcados = set(mios[:self.maximo])
        elif accion == 'f':
            self.filtrar('')
        return None

    def texto(self, titulo: str) -> str:
        lineas = [titulo, BATCH_PROMPT]
        if self.filtro:
            lineas.append(f'Filtro: «{self.filtro}» · {len(self.visibles)} de {len(self.items)}.')
        lineas.append(f'Tildados: {len(self.marcados)}.')
        if not self.visibles:
            lineas.append(NO_CONTRIBUTORS_TEXT)
        inicio = self.pagina * POR_PAGINA
        lineas.extend(unavailable_text(i) for i in self.visibles[inicio:inicio + POR_PAGINA] if not i['elegible'])
        if len(self.visibles) == 1 and self.visibles[0]['id'] in self.marcados:
            lineas.append(f"{self.visibles[0]['nombre']} ya estaba en la selección.")
        return '\n'.join(lineas)

    def teclado(self, prefix: str, *, cartera: bool = False) -> InlineKeyboardMarkup:
        if not re.fullmatch(r'[a-z]{2,3}', prefix):
            raise ValueError('lote_prefijo_invalido')
        n = self.nonce
        inicio = self.pagina * POR_PAGINA
        rows = [[InlineKeyboardButton(('☑ ' if i['id'] in self.marcados else '☐ ') + contributor_label(i),
                                      callback_data=f'{prefix}:l{"u" if i["id"] in self.marcados else "t"}:{n}:{i["id"]}')]
                for i in self.visibles[inicio:inicio + POR_PAGINA] if i['elegible']]
        if self.paginas > 1:
            nav = []
            if self.pagina > 0:
                nav.append(InlineKeyboardButton('‹ Anterior', callback_data=f'{prefix}:lp:{n}:{self.pagina - 1}'))
            nav.append(InlineKeyboardButton(f'{self.pagina + 1}/{self.paginas}', callback_data=f'{prefix}:lp:{n}:{self.pagina}'))
            if self.pagina < self.paginas - 1:
                nav.append(InlineKeyboardButton('Siguiente ›', callback_data=f'{prefix}:lp:{n}:{self.pagina + 1}'))
            rows.append(nav)
        if self.seleccionables:
            rows.append([InlineKeyboardButton(menu_label('☑', f'Marcar todos ({len(self.seleccionables)})'), callback_data=f'{prefix}:la:{n}'),
                         InlineKeyboardButton(menu_label('☐', 'Desmarcar todos'), callback_data=f'{prefix}:ln:{n}')])
        mios = sum(i['asignado'] for i in self.elegibles)
        if mios:
            rows.append([InlineKeyboardButton(menu_label('👤', f'Mis clientes ({mios})'), callback_data=f'{prefix}:lm:{n}')])
        if self.filtro:
            rows.append([InlineKeyboardButton(menu_label('✕', 'Quitar filtro'), callback_data=f'{prefix}:lf:{n}')])
        if cartera and not self.marcados:
            # #199: «todos» es una opción del mismo paso, no una entrada del menú.
            rows.append([InlineKeyboardButton(menu_label('📋', 'Toda la cartera de IIBB'), callback_data=f'{prefix}:cartera:{n}')])
        rows.extend(selection_actions(prefix, n, len(self.marcados)))
        return InlineKeyboardMarkup(rows)


ACCIONES = {'lt': 't', 'lu': 'u', 'lp': 'p', 'la': 'a', 'ln': 'n', 'lm': 'm', 'lf': 'f'}


async def route_active_selection(adapter, message, update_id=None) -> bool:
    """Deliver inbound text to the current selector before other flows or the agent."""
    from plugins.platforms.telegram.provinciales_iibb import flows as iibb_flows

    chat = message.chat_id
    thread = getattr(message, 'message_thread_id', None)
    actor = str(message.from_user.id)
    sessions = []
    named = ('_apocrifos_flow', '_ddjj_carga_flow', '_padron_act_dom_flow', '_sifere_actividades_flow',
             '_comarb_presentadas_flow', '_agip_ddjj_flow', '_portal_iva_flow',
             '_vencimientos_flow', '_constancias_flow', '_cruce_iva_flow',
             '_cruce_iva_meses_flow', '_conciliacion_mayor_flow', '_copiativos_flow', '_hechos_contables_flow')
    apoc = getattr(adapter, '_apocrifos_flow', None)
    for flow in (*(getattr(adapter, name, None) for name in named), *iibb_flows(adapter).values()):
        if flow is None:
            continue
        key = flow._key(chat, thread, actor)
        state = flow.states.get(key)
        if getattr(state, 'stage', None) in {'buscar', 'lote', 'client', 'batch_clients', 'contributor', 'search',
                                            'copiativos_periodo', 'hechos_periodo', 'hechos_corte_fecha'}:
            sessions.append((state.created_at, flow.states, key, flow))
    fiscal = getattr(adapter, '_fiscal_query_flow', None)
    if fiscal is not None:
        key = fiscal._workflow_menu_state_key(message)
        state = fiscal._workflow_menu_state.get(key)
        if getattr(state, 'stage', None) == 'client':
            sessions.append((state.started_monotonic, fiscal._workflow_menu_state, key, fiscal))
    vep = getattr(adapter, '_vep_mes_flow', None)
    if vep is not None and str(chat) == actor:
        state = vep.entrada_pendiente(message)
        if state and state.get('campo') == 'buscar':
            sessions.append((state['selector_started'], vep.sesiones, vep.clave(int(actor), message), vep))
    if not sessions:
        return False
    current = max(sessions, key=lambda item: item[0])
    for session in sessions:
        if session is not current:
            session[1].pop(session[2], None)
    flow = current[3]
    if flow is vep:
        handled = await flow.text(message)
    elif flow is apoc:
        handled = await flow.text(adapter, message, update_id=update_id)
    else:
        handled = await flow.text(adapter, message)
    if not handled:
        current[1].pop(current[2], None)
        await message.reply_text('La selección venció. Volvé a abrir la función desde el menú.')
    return True
