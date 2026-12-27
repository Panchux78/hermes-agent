"""Acceptance matrix from the visible ContaBot Telegram menu (#243)."""
import asyncio
import base64
import json
import re
from dataclasses import dataclass, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.agip_ddjj_flow import AgipDdjjFlow
from plugins.platforms.telegram.agip_deducciones_flow import AgipDeduccionesFlow
from plugins.platforms.telegram.apocrifos_flow import ApocrifosFlow
from plugins.platforms.telegram.comarb_ddjj_flow import ComarbPresentadasFlow
from plugins.platforms.telegram.comarb_deducciones_flow import ComarbDeduccionesFlow
from plugins.platforms.telegram.conciliacion_mayor_flow import ConciliacionMayorFlow
from plugins.platforms.telegram.constancias_flow import ConstanciasFlow
from plugins.platforms.telegram.contributor_selector import ContributorOffer, Lote
from plugins.platforms.telegram.copiativos_flow import CopiativosFlow
from plugins.platforms.telegram.cruce_iva_flow import CruceIvaFlow
from plugins.platforms.telegram.cruce_iva_meses_flow import CruceIvaMesesFlow
from plugins.platforms.telegram.fiscal_query_flow import FiscalQueryFlow
from plugins.platforms.telegram.hechos_contables_flow import HechosContablesFlow
from plugins.platforms.telegram.menu_buttons import MENU_DIRECTO, MENU_PAGINAS
from plugins.platforms.telegram.padron_act_dom_flow import PadronActDomFlow
from plugins.platforms.telegram.portal_iva_ddjj_carga_flow import DdjjCargaFlow
from plugins.platforms.telegram.portal_iva_flow import PortalIvaFlow
from plugins.platforms.telegram.preparar_lote_flow import PrepararLoteFlow
from plugins.platforms.telegram.provinciales_iibb import PROVINCIAS, ProvincialDeduccionesFlow
from plugins.platforms.telegram.recategorizacion_flow import RecategorizacionFlow
from plugins.platforms.telegram.sifere_actividades_flow import SifereActividadesFlow
from plugins.platforms.telegram.vencimientos_flow import VencimientosFlow
from plugins.platforms.telegram.vep_mes_flow import VepMesFlow


@dataclass(frozen=True)
class Entry:
    key: str
    page: str
    button: str
    attr: str
    prefix: str
    mode: str = 'uno'
    step: str | None = None
    submenu: str | None = None

    @property
    def path(self):
        if self.button not in [cb for _, _, cb in MENU_PAGINAS[self.page][1]]:
            raise AssertionError(self.button)
        label = next(title for _, title, cb in MENU_PAGINAS[self.page][1] if cb == self.button)
        if self.submenu:
            branch = self.button.removeprefix('om:')
            label += ' › ' + next(title for _, title, cb in MENU_PAGINAS[branch][1] if cb == self.submenu)
        if self.step:
            label += ' › ' + {'ci:single': 'Un contribuyente', 'vm:buscar': 'Un cliente', 'apo:varios': 'Elegir varios'}[self.step]
        parents = []
        page = self.page
        while MENU_PAGINAS[page][0]:
            parent = MENU_PAGINAS[page][0]
            parents.insert(0, next(title for _, title, cb in MENU_PAGINAS[parent][1] if cb == 'om:' + page))
            page = parent
        return ' › '.join([*parents, label])


ARCA = 'arca_consultar'
ENTRIES = (
    Entry('vep', ARCA, 'vm:start', 'vep_mes', 'vm', step='vm:buscar'),
    Entry('vencimientos', ARCA, 've:start', 'vencimientos', 've'),
    Entry('constancias', ARCA, 'ci:start', 'constancias', 'ci', step='ci:single'),
    Entry('apoc-uno', ARCA, 'apo:uno', 'apocrifos', 'apo'),
    Entry('apoc-varios', ARCA, 'apo:uno', 'apocrifos', 'apo', 'varios', 'apo:varios'),
    Entry('mis-retenciones', ARCA, 'pi:mr', 'portal_iva', 'pi'),
    Entry('sct', ARCA, 'fq:sct', 'fiscal_query', 'fq'),
    Entry('ccma', ARCA, 'fq:ccma', 'fiscal_query', 'fq'),
    Entry('mis-comprobantes', ARCA, 'pi:mc', 'portal_iva', 'pi'),
    Entry('libros-excel', ARCA, 'om:arca_libros', 'portal_iva', 'pi', 'varios', submenu='pi:lote'),
    Entry('libros-csv', ARCA, 'om:arca_libros', 'portal_iva', 'pi', submenu='pi:descargar'),
    Entry('copiativos', 'arca_preparar', 'cv:start', 'copiativos', 'cv', 'casillas'),
    Entry('ddjj-iva', ARCA, 'pi:ddjj', 'portal_iva', 'pi'),
    Entry('f931', ARCA, 'pi:f931', 'portal_iva', 'pi', 'varios'),
    Entry('preparar-portal-iva', 'arca_preparar', 'pp:lote', 'pp', 'pp', 'casillas'),
    Entry('cargar-ddjj-iva', 'arca_preparar', 'dc:uno', 'ddjj_carga', 'dc'),
    Entry('borrador-iva-iibb', 'arca_preparar', 'pa:uno', 'padron_act_dom', 'pa'),
    Entry('recategorizacion-monotributo', 'arca_preparar', 'rm:lote', 'rm', 'rm', 'casillas'),  # #341
    Entry('agip-ddjj', 'agip', 'ad:start', 'agip_ddjj', 'ad'),
    Entry('agip-retenciones', 'agip', 'ar:lote', 'agip_deducciones', 'ar', 'casillas'),
    Entry('comarb-deducciones', 'comarb', 'cd:lote', 'comarb_deducciones', 'cd', 'casillas'),
    Entry('comarb-un-mes', 'comarb', 'om:comarb_presentadas', 'comarb_presentadas', 'dj', submenu='dj:periodo'),
    Entry('comarb-varios-meses', 'comarb', 'om:comarb_presentadas', 'comarb_presentadas', 'dj', submenu='dj:lote'),
    Entry('sifere-actividades', 'comarb', 'sa:uno', 'sifere_actividades', 'sa'),
    *(Entry(name, 'organismos', 'om:' + name, prefix, prefix, 'casillas')
      for name, (_, _, prefix) in PROVINCIAS.items()),
    Entry('cruce-iva', 'bancos', 'cx:start', 'cruce_iva', 'cx'),
    Entry('cruce-varios-meses', 'bancos', 'cx:meses', 'cruce_iva_meses', 'cxm'),
    Entry('conciliacion-mayor', 'bancos', 'cm:start', 'conciliacion_mayor', 'cm'),
    Entry('hechos-contables', 'contabilidad', 'hc:start', 'hechos_contables', 'hc', 'casillas'),
)
CASES = ('una', 'varias', 'ninguna', 'repetido', 'no-elegible')
# These functions' identity queries omit people outside the actor's scope.
# Operation-specific conditions (files, period, access to download) come later.
IDENTITY_ONLY = {'hechos-contables', 'vencimientos', 'constancias', 'cruce-iva', 'cruce-varios-meses',
                 'conciliacion-mayor', 'apoc-uno', 'apoc-varios', 'borrador-iva-iibb', 'cargar-ddjj-iva',
                 'comarb-un-mes', 'comarb-varios-meses', 'sifere-actividades', 'copiativos', 'vep',
                 'recategorizacion-monotributo'}  # #341: la lista ya es sólo la de monotributistas a su alcance
FIRST = dict(id=71, nombre='Luisa Duragoma Accesorios Norte', cuit='20000000001', slug='accesorios',
             study_id=1, access_id=25, holder_cuit='20000000001', representative_id=71, relation_id=5)
SECOND = dict(FIRST, id=72, nombre='Luisa de Ejemplo', cuit='20000000002', slug='segunda')
THIRD = dict(FIRST, id=73, nombre='Medi de Ejemplo', cuit='20000000003', slug='media')
DENIED = dict(FIRST, id=74, nombre='Cuenta Sin Alcance Norte', cuit='20000000004', slug='sin-alcance',
              access_id=None)
FOURTH = dict(FIRST, id=75, nombre='Medi Sur de Ejemplo', cuit='20000000005', slug='media-sur')
ROWS = (FIRST, SECOND, THIRD, FOURTH, DENIED)


class Harness:
    def __init__(self, monkeypatch, tmp_path, entry):
        self.entry = entry
        self.messages = []
        self.ack = []
        self.accepted = []
        self.terms = []
        self.step = 0
        self.user = SimpleNamespace(id=42, username='prueba_selector')
        self.adapter = adapter = TelegramAdapter.__new__(TelegramAdapter)
        adapter._accept_update = MagicMock()
        adapter._callback_authorized = AsyncMock(return_value=True)
        adapter._is_callback_user_authorized = MagicMock(return_value=True)
        adapter._is_user_authorized_from_message = MagicMock(return_value=True)
        adapter.consume_vault_code_reply = AsyncMock(return_value=False)
        adapter._gate_or_observe = MagicMock(side_effect=AssertionError('La búsqueda llegó al despacho general'))
        adapter._enqueue_text_event = MagicMock(side_effect=AssertionError('La búsqueda llegó al agente'))
        adapter._effective_update_message = lambda update: update.message
        adapter._background_tasks = set()
        adapter._bot = SimpleNamespace(send_message=self.send)
        adapter.send = self.gateway_send
        adapter.send_document = AsyncMock(side_effect=AssertionError('Envío fuera de la selección'))
        adapter._pdf_security_flow = SimpleNamespace(_key=lambda *_: '', states={}, text=AsyncMock(return_value=False))
        adapter._portal_iva_flow = portal = PortalIvaFlow(executor=tmp_path/'portal_iva.py')
        for name in ('portal_iva.py', 'portal_iva_ddjj.py', 'mis_comprobantes.py', 'mis_retenciones.py'):
            (tmp_path/name).touch()
        portal.available = lambda: True
        portal.batch_executor = tmp_path/'portal_iva.py'
        fiscal_scope = SimpleNamespace(require_actor=lambda *_: None, require_permission=lambda *_: None,
                                       search=lambda _, term: self.search(term),
                                       by_id=lambda _, cid: self.by_id(cid),
                                       visible=lambda _, term: self.search(term))
        portal._scope = lambda *_: fiscal_scope
        portal._query = portal._write = self.unexpected_db
        if entry.attr == 'copiativos':
            portal._query = self.db
            adapter._copiativos_flow = CopiativosFlow(portal)

        if entry.attr == 'hechos_contables':
            portal._query = self.db
            adapter._hechos_contables_flow = HechosContablesFlow(portal)
        portal._iva_reason = lambda *_: 'sin_consultar'
        portal._reject = AsyncMock()
        adapter._fiscal_query_flow = FiscalQueryFlow(portal)
        adapter._agip_ddjj_flow = agip = AgipDdjjFlow()
        agip_scope = SimpleNamespace(**vars(fiscal_scope))
        agip_scope.search = lambda _, term: [row for row in self.search(term) if row['access_id']]
        agip._scope = lambda: agip_scope
        agip._query = self.unexpected_db
        agip._reject = AsyncMock()
        for key, factory in {
            'apocrifos': ApocrifosFlow,
            'padron_act_dom': PadronActDomFlow,
            'ddjj_carga': DdjjCargaFlow,
            'sifere_actividades': SifereActividadesFlow,
            'comarb_presentadas': ComarbPresentadasFlow,
            'agip_deducciones': AgipDeduccionesFlow,
            'comarb_deducciones': ComarbDeduccionesFlow,
        }.items():
            setattr(adapter, f'_{key}_flow', self.with_db(factory()))
        adapter._provinciales_iibb_flows = {
            prefix: self.with_db(ProvincialDeduccionesFlow(name)) for name, (_, _, prefix) in PROVINCIAS.items()
        }
        adapter._provinciales_iibb_flows['pp'] = self.with_db(PrepararLoteFlow())
        adapter._provinciales_iibb_flows['rm'] = self.with_db(RecategorizacionFlow())
        adapter._vencimientos_flow = VencimientosFlow()
        adapter._constancias_flow = const = ConstanciasFlow()
        const._begin = lambda _actor, _study, cid, _confirmation: self.accepted.append(cid) or 1
        const._poll = AsyncMock(return_value=None)
        adapter._cruce_iva_flow = CruceIvaFlow()
        adapter._cruce_iva_meses_flow = CruceIvaMesesFlow()
        adapter._conciliacion_mayor_flow = ConciliacionMayorFlow()
        monkeypatch.setattr(VencimientosFlow, '_query', staticmethod(self.db))
        adapter._vep_mes_flow = vep = VepMesFlow()
        vep.resultado = AsyncMock(return_value=None)
        self.flow = getattr(adapter, f'_{entry.attr}_flow', None) or adapter._provinciales_iibb_flows[entry.attr]

    def with_db(self, flow):
        flow._query = self.db
        flow._write = self.unexpected_db
        return flow

    @staticmethod
    def unexpected_db(*_):
        raise AssertionError('Operación fuera del alcance de la selección')

    @staticmethod
    def literals(sql):
        return [base64.b64decode(value).decode() for value in re.findall(r"decode\('([^']*)','base64'\)", sql)]

    def db(self, sql):
        if 'fn_actor_telegram_vinculado(42)' in sql:
            return [{'linked': True}]
        if 'fn_actor_telegram_permiso(42,' in sql:
            return [{'allowed': True}]
        if 'fn_constancia_telegram_estudios(42)' in sql:
            return []
        if 'fn_copiativos_telegram_cartera(42)' in sql:
            return [row for row in ROWS if row['id'] != DENIED['id']]

        if 'fn_contabilidad_telegram_cartera(42)' in sql:
            return [dict(id=row['id'], nombre=row['nombre'], cuit=row['cuit'], slug=row['slug'], asignado=True)
                    for row in ROWS if row['id'] != DENIED['id']]
        if 'fn_lote_contribuyentes_telegram(42,' in sql:
            return [dict(id=row['id'], nombre=row['nombre'], cuit=row['cuit'], asignado=True,
                         elegible=bool(row['access_id']), motivo=None if row['access_id'] else 'No tiene acceso verificado.')
                    for row in ROWS]
        if 'fn_recategorizacion_elegibles_telegram(42)' in sql:
            return [[dict(id_contribuyente=row['id'], nombre=row['nombre'], cuit=row['cuit']) for row in ROWS if row['access_id']]]
        if 'fn_vep_mes_telegram(42,' in sql:
            action = sql.split("fn_vep_mes_telegram(42,'", 1)[1].split("'", 1)[0]
            return [{'r': self.vep_operation(action, json.loads(self.literals(sql)[0]))}]
        if 'fn_vep_mes_buscar_telegram(42,' in sql:
            return [dict(id=row['id'], nombre=row['nombre'], cuit=row['cuit'], slug=row['slug'],
                         elegible=True, motivo=None)
                    for row in self.search(self.literals(sql)[0]) if row['id'] != DENIED['id']]
        if 'fn_cruce_iva_meses_telegram(42,' in sql:
            action, _ = self.literals(sql)
            if action == 'activo':
                return [{}]
            if action == 'preparar':
                assert ',NULL,71,' in sql
                return [dict(planillas=[{'banco': 'Banco sintético'}],
                             meses=[dict(periodo='10/2026', rol='movimientos', bajar=True)],
                             elegible=False, motivo_acceso='no tiene acceso ARCA verificado', activo=None)]
        if 'fn_cruce_iva_telegram_planillas(42,71)' in sql:
            return []
        if any(f'console.{function}(' in sql for function in (
            'fn_buscar_contribuyente_telegram', 'fn_constancia_telegram_buscar',
            'fn_comarb_deducciones_buscar_telegram',
        )):
            if values := self.literals(sql):
                rows = self.search(values[0])
            else:
                rows = self.by_id(int(re.search(r'42,NULL,(\d+)', sql)[1]))
            rows = [row for row in rows if row['id'] != DENIED['id']]
            keys = ('id', 'nombre', 'cuit', 'slug')
            if 'fn_constancia_telegram_buscar' in sql:
                keys += ('study_id',)
            return [{key: row[key] for key in keys} for row in rows]
        self.unexpected_db(sql)

    def search(self, term):
        self.terms.append(term)
        from plugins.platforms.telegram.contributor_selector import plano
        query = plano(term)
        return [dict(r) for r in ROWS if query and (query in plano(r['nombre'])
                or query == r['slug'] or query.replace('-', '') == r['cuit'])]

    @staticmethod
    def by_id(cid):
        return [dict(row) for row in ROWS if row['id'] == cid and row['access_id']]

    def vep_operation(self, action, data):
        if action == 'config':
            return {'editable': False}
        if action == 'recientes':
            return []
        if action == 'iniciar':
            assert self.by_id(data['cliente'])
            self.accepted.append(data['cliente'])
            return {'id': 1}
        self.unexpected_db(action)

    async def send(self, text='', reply_markup=None, **_):
        self.messages.append((text, reply_markup))
        return self.message()

    async def gateway_send(self, _chat_id, text, **kwargs):
        return await self.send(text, **kwargs)

    def message(self, text=''):
        self.step += 1
        return SimpleNamespace(chat=SimpleNamespace(id=42, type='private'), chat_id=42, message_thread_id=None,
                               message_id=self.step, from_user=self.user, text=text, photo=None,
                               reply_to_message=None, reply_text=self.send, edit_text=self.send)

    async def click(self, data):
        async def answer(text=None, **_):
            if text:
                self.ack.append(text)
        query = SimpleNamespace(data=data, message=self.message(), from_user=self.user, answer=answer,
                                edit_message_text=self.send, edit_message_reply_markup=AsyncMock())
        await self.adapter._handle_callback_query(SimpleNamespace(callback_query=query), SimpleNamespace())

    async def type(self, text):
        msg = self.message(text)
        await self.adapter._handle_text_message(SimpleNamespace(message=msg, update_id=msg.message_id),
                                                SimpleNamespace(bot=self.adapter._bot))

    @staticmethod
    def buttons(markup):
        return [b.callback_data for row in getattr(markup, 'inline_keyboard', ()) for b in row if b.callback_data]

    def last_buttons(self):
        return self.buttons(self.messages[-1][1])

    def subjects(self):
        action = 'lt' if self.entry.mode == 'casillas' else 'select'
        return {int(cb.rsplit(':', 1)[1]): cb for cb in self.last_buttons()
                if cb.startswith(f'{self.entry.prefix}:{action}:')}

    def state(self):
        if self.entry.attr == 'vep_mes':
            return self.flow.sesiones[42]
        store = self.flow._workflow_menu_state if self.entry.attr == 'fiscal_query' else self.flow.states
        return next(iter(store.values()), None)

    def selected(self):
        if self.entry.attr in {'vep_mes', 'constancias'}:
            return list(self.accepted)
        state = self.state()
        if state is None:
            return []
        if self.entry.mode == 'casillas':
            return sorted(state.lote.marcados)
        if self.entry.mode == 'varios':
            return [x['id'] for x in state.selected_clients]
        subject = (getattr(state, 'represented_id', None) or getattr(state, 'contributor_id', None) or
                   (getattr(state, 'contributor', None) or getattr(state, 'candidate', None) or {}).get('id'))
        return [subject] if subject else []

    async def open(self):
        entry = self.entry
        ancestors = [entry.page]
        while (parent := MENU_PAGINAS[ancestors[-1]][0]) is not None:
            ancestors.append(parent)
        for page in reversed(ancestors):
            if page != 'main':
                assert f'om:{page}' in self.last_buttons()
            await self.click(f'om:{page}')
        assert entry.button in self.last_buttons(), entry.path
        await self.click(entry.button)
        if entry.submenu:
            assert entry.submenu in self.last_buttons()
            await self.click(entry.submenu)
        if entry.step:
            data = next(cb for cb in self.last_buttons() if cb == entry.step or cb.startswith(entry.step + ':'))
            await self.click(data)
        assert self.state() is not None, self.messages
        assert self.messages, self.ack


@pytest.mark.parametrize('entry', ENTRIES, ids=lambda entry: entry.key)
@pytest.mark.parametrize('case', CASES)
def test_menu_contributor_matrix(entry, case, monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, entry)

    async def choose(token, cid):
        await h.type(token)
        if entry.mode == 'casillas':
            await h.click(h.subjects()[cid])
        assert h.selected() == [cid], h.messages

    async def scenario():
        await h.open()
        if case == 'una':
            await choose('duragoma', 71)
        elif case == 'varias':
            # Two real buttons offered by the controller before committing the choice.
            await h.type('Luisa')
            options = h.subjects()
            assert set(options) == {71, 72}, h.messages
            assert h.selected() == []
            await h.click(options[72])
            assert h.selected() == [72], h.messages
        elif case == 'ninguna':
            await h.type('texto sin coincidencias')
            assert h.selected() == [] and not h.subjects(), h.messages
            assert 'No encontré contribuyentes' in h.messages[-1][0]
            await choose(FIRST['cuit'], 71)  # same menu session, no fallback as chat
        elif case == 'repetido':
            if entry.mode == 'varios':
                await choose('duragoma', 71)
                await choose('accesorios', 71)
                assert 'ya estaba' in h.messages[-1][0]
            else:
                await h.type('Luisa')
                button = h.subjects()[71]
                await h.click(button)
                assert h.selected() == [71]
                await h.click(button)
                assert h.selected() == [71]
                if entry.mode == 'casillas':
                    assert 'ya no está vigente' in h.ack[-1]
        elif entry.key in IDENTITY_ONLY:
            await h.type('Sin Alcance')
            assert not h.subjects() and not h.selected()
            assert 'No encontré contribuyentes' in h.messages[-1][0]
            assert DENIED['nombre'] not in h.messages[-1][0]
            cancel = next(cb for cb in h.last_buttons() if ':cancel:' in cb)
            action = 'lt' if entry.mode == 'casillas' else 'select'
            await h.click(cancel.replace(':cancel:', f':{action}:') + ':74')
            assert not h.selected()
            await choose('Norte', 71)
        else:
            await h.type('Sin Alcance')
            assert not h.subjects() and h.selected() == []
            assert DENIED['nombre'] in h.messages[-1][0], h.messages
            assert any(marker in h.messages[-1][0] for marker in ('Falta habilitación', 'acceso', 'verific', 'consultó', 'alcance', 'Clave Ciudad'))
            # A callback created from the cancel nonce cannot select an unoffered identity.
            cancel = next(cb for cb in h.last_buttons() if ':cancel:' in cb)
            action = 'lt' if entry.mode == 'casillas' else 'select'
            await h.click(cancel.replace(':cancel:', f':{action}:') + ':74')
            assert h.selected() == []
            await h.type('Norte')
            assert not h.selected() and DENIED['nombre'] in h.messages[-1][0]
            options = h.subjects()
            assert set(options) == {71}  # the eligible homonym is offered, not chosen for the person
            await h.click(options[71])
            assert h.selected() == [71]
        h.adapter._enqueue_text_event.assert_not_called()
        await asyncio.sleep(0)  # let the mocked Constancias polling task finish

    asyncio.run(scenario())


def test_apoc_nov27_partial_duplicates_and_unreplied_text_in_one_session(monkeypatch, tmp_path):
    entry = next(entry for entry in ENTRIES if entry.key == 'apoc-varios')
    h = Harness(monkeypatch, tmp_path, entry)

    async def scenario():
        await h.open()
        await h.type('Luisa')
        assert set(h.subjects()) == {71, 72}
        assert not h.selected()
        await h.type('Duragoma')
        await h.type('Accesorios')
        assert h.selected() == [71]
        assert 'ya estaba' in h.messages[-1][0]
        await h.type('Medi')
        assert h.terms[-1] == 'Medi' and h.selected() == [71]
        options = h.subjects()
        assert set(options) == {73, 75}
        await h.click(options[73])
        assert h.selected() == [71, 73]
        h.adapter._enqueue_text_event.assert_not_called()

    asyncio.run(scenario())


def test_vep_recientes_identifican_y_reabren_dos_consultas(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, next(entry for entry in ENTRIES if entry.key == 'vep'))
    datos = [{'cid': 71, 'nombre': 'Cliente Uno'}, {'cid': 72, 'nombre': 'Cliente Dos'}]
    recientes = [
        {'id': 29, 'mes': '2026-12', 'contribuyentes': [datos[1]], 'total': 1},
        {'id': 28, 'mes': '2026-12', 'contribuyentes': [datos[0]], 'total': 1},
        {'id': 27, 'mes': '2026-12', 'contribuyentes': datos, 'total': 2},
        {'id': 26, 'mes': '2026-12', 'contribuyentes': [], 'total': 1},
        {'id': 25, 'mes': '2026-12'},
    ]
    operar = h.vep_operation
    h.vep_operation = lambda accion, data: recientes if accion == 'recientes' else operar(accion, data)

    async def scenario():
        await h.click('vm:start')
        botones_vep = {b.callback_data: b.text for fila in h.messages[-1][1].inline_keyboard for b in fila}
        assert {accion: texto for accion, texto in botones_vep.items() if accion.startswith('vm:ver:')} == {
            'vm:ver:29:0': 'Cliente Dos · 2026-12 · Consulta #29',
            'vm:ver:28:0': 'Cliente Uno · 2026-12 · Consulta #28',
            'vm:ver:27:0': 'Cliente Uno y 1 más · 2026-12 · Consulta #27',
            'vm:ver:26:0': 'Contribuyente no disponible · 2026-12 · Consulta #26',
            'vm:ver:25:0': 'Sin contribuyente registrado · 2026-12 · Consulta #25',
        }
        for ident in (29, 28):
            await h.click(f'vm:ver:{ident}:0')
            h.flow.resultado.assert_awaited_once()
            assert h.flow.resultado.await_args.args[1:] == (42, ident, 0)
            h.flow.resultado.reset_mock()

    asyncio.run(scenario())


# Each public menu leaf has exactly one of the two classifications. Some
# entries intentionally have more than one selector route under their button.
EXCLUDED = {
    'pa:externo': 'CUIT/CUIL from Excel',
    'fe:start': 'issuer from Excel',
    'px:start': 'identity from PDF',
    'bx:start': 'identity from each PDF',
    'tj:start': 'identity from the settlement files',
    'ps:protect:start': 'PDF and password',
    'ps:unlock:start': 'PDF and password',
    'om:panel_f8010': 'link to the panel',
    'om:panel_despachos': 'link to the panel',
    'om:panel_comarb': 'link to the panel',
    'om:que_hace': 'help text',
    'om:consulta': 'help and chat',
    'oa:arca:start': 'technical maintenance of tax reference data',
    'oa:bcra:start': 'technical maintenance of bank reference data',
}


def test_every_public_operational_leaf_is_classified():
    # Some root pages (Ayuda and Administración) are appended by the adapter.
    pages = ['main', *(page for page, (parent, _) in MENU_PAGINAS.items() if parent == 'main')]
    visited = set()
    leaves = set()
    while pages:
        page = pages.pop()
        if page in visited:
            continue
        visited.add(page)
        for _, _, cb in MENU_PAGINAS[page][1]:
            child = cb.removeprefix('om:')
            if cb.startswith('om:') and cb not in MENU_DIRECTO and MENU_PAGINAS.get(child, (None, ()))[1]:
                pages.append(child)
            else:
                leaves.add(cb)
    entries = {entry.submenu or entry.button for entry in ENTRIES}
    assert entries.isdisjoint(EXCLUDED)
    assert leaves == entries | EXCLUDED.keys()


def track_shared_keyboards(monkeypatch, entry):
    shared = []
    factory = Lote if entry.mode == 'casillas' else ContributorOffer
    method = 'teclado' if factory is Lote else 'keyboard'
    render = getattr(factory, method)

    def capture(*args, **kwargs):
        markup = render(*args, **kwargs)
        shared.append(markup)
        return markup

    monkeypatch.setattr(factory, method, capture)
    return shared


def assert_shared_keyboard(harness, shared):
    assert shared and harness.messages[-1][1] is shared[-1], (
        f'{harness.entry.path}: el teclado publicado no salió del selector compartido'
    )


def alternative_entries():
    lotes = {f'{entry.prefix}:lote': entry for entry in ENTRIES if entry.mode == 'casillas'}
    canonicos = {entry.button for entry in ENTRIES}
    for alias, destino in MENU_DIRECTO.items():
        if alias not in canonicos:
            yield alias, lotes[destino]
    for entry in lotes.values():
        if entry.attr not in {'copiativos', 'hechos_contables'}:
            yield f'{entry.prefix}:uno', replace(entry, mode='uno')
    csv = next(entry for entry in ENTRIES if entry.key == 'libros-csv')
    yield 'pi:generar', csv


@pytest.mark.parametrize('callback,entry', [pytest.param(cb, e, id=cb) for cb, e in alternative_entries()])
def test_selector_from_an_alternative_callback(callback, entry, monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, entry)
    shared = track_shared_keyboards(monkeypatch, entry)

    async def scenario():
        await h.click(callback)
        assert h.state() is not None, h.ack
        await h.type('Luisa')
        assert_shared_keyboard(h, shared)
        assert set(h.subjects()) == {71, 72}
        assert h.selected() == []

    asyncio.run(scenario())


@pytest.mark.parametrize('entry', ENTRIES, ids=lambda entry: entry.key)
def test_replaced_contributor_offer_rejects_previous_buttons(entry, monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, entry)
    shared = track_shared_keyboards(monkeypatch, entry)

    async def scenario():
        await h.open()
        await h.type('Luisa')
        old = h.subjects()[71]
        old_bulk = next((cb for cb in h.last_buttons() if ':la:' in cb), None)
        await h.type('Norte' if old_bulk else 'Luisa')
        new = h.subjects()[71]
        assert new != old
        assert_shared_keyboard(h, shared)
        await h.click(new.rsplit(':', 1)[0] + ':73')
        await h.click(old)
        if old_bulk:
            await h.click(old_bulk)
        assert not h.selected()
        await h.click(new)
        assert h.selected() == [71]

    asyncio.run(scenario())


def test_vencimientos_rejects_button_after_ttl(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, next(e for e in ENTRIES if e.key == 'vencimientos'))

    async def scenario():
        await h.open()
        await h.type('Luisa')
        button = h.subjects()[71]
        h.state().created_at -= h.flow.TTL + 1
        await h.click(button)
        assert not h.selected() and 'venció' in h.ack[-1]

    asyncio.run(scenario())


def test_cruce_varios_meses_shows_download_reason_from_period_plan(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, next(e for e in ENTRIES if e.key == 'cruce-varios-meses'))

    async def scenario():
        await h.open()
        await h.type('Duragoma')
        assert h.selected() == [71]
        await h.type('10/2026 a 10/2026')
        assert 'no tiene acceso ARCA verificado' in h.messages[-1][0]
        assert any(cb.startswith('cxm:go:') for cb in h.last_buttons())

    asyncio.run(scenario())


def test_control_rejects_private_picker_even_with_shared_import(monkeypatch, tmp_path):
    entry = next(e for e in ENTRIES if e.key == 'vencimientos')
    h = Harness(monkeypatch, tmp_path, entry)
    shared = track_shared_keyboards(monkeypatch, entry)

    async def private_picker(_adapter, message):
        rows = h.flow._search(message.from_user.id, message.text)
        state = h.state()
        state.candidates = {row['id']: row for row in rows}
        buttons = [[InlineKeyboardButton(row['nombre'], callback_data=f"ve:select:{state.nonce}:{row['id']}")]
                   for row in rows]
        await message.reply_text('Elegí un contribuyente', reply_markup=InlineKeyboardMarkup(buttons))
        return True

    async def scenario():
        await h.open()
        monkeypatch.setattr(h.flow, 'text', private_picker)
        await h.type('Luisa')
        assert set(h.subjects()) == {71, 72}
        with pytest.raises(AssertionError, match='Vencimientos.*selector compartido'):
            assert_shared_keyboard(h, shared)

    asyncio.run(scenario())
