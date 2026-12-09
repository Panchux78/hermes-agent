"""Acceptance matrix from the visible ContaBot Telegram menu (#243)."""
import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.agip_ddjj_flow import AgipDdjjFlow
from plugins.platforms.telegram.agip_deducciones_flow import AgipDeduccionesFlow
from plugins.platforms.telegram.apocrifos_flow import ApocrifosFlow
from plugins.platforms.telegram.comarb_ddjj_flow import ComarbPresentadasFlow
from plugins.platforms.telegram.comarb_deducciones_flow import ComarbDeduccionesFlow
from plugins.platforms.telegram.conciliacion_mayor_flow import ConciliacionMayorFlow
from plugins.platforms.telegram.constancias_flow import ConstanciasFlow
from plugins.platforms.telegram.cruce_iva_flow import CruceIvaFlow
from plugins.platforms.telegram.cruce_iva_meses_flow import CruceIvaMesesFlow
from plugins.platforms.telegram.fiscal_query_flow import FiscalQueryFlow
from plugins.platforms.telegram.menu_buttons import MENU_PAGINAS
from plugins.platforms.telegram.padron_act_dom_flow import PadronActDomFlow
from plugins.platforms.telegram.portal_iva_flow import PortalIvaFlow
from plugins.platforms.telegram.preparar_lote_flow import PrepararLoteFlow
from plugins.platforms.telegram.provinciales_iibb import PROVINCIAS, ProvincialDeduccionesFlow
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
    Entry('ddjj-iva', ARCA, 'pi:ddjj', 'portal_iva', 'pi'),
    Entry('f931', ARCA, 'pi:f931', 'portal_iva', 'pi', 'varios'),
    Entry('preparar-portal-iva', 'arca_preparar', 'pp:lote', 'pp', 'pp', 'casillas'),
    Entry('borrador-iva-iibb', 'arca_preparar', 'pa:uno', 'padron_act_dom', 'pa'),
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
)
CASES = ('una', 'varias', 'ninguna', 'repetido', 'no-elegible')
FIRST = dict(id=71, nombre='Luisa Duragoma Accesorios Norte', cuit='20000000001', slug='accesorios',
             study_id=1, access_id=25, holder_cuit='20000000001', representative_id=71, relation_id=5)
SECOND = dict(FIRST, id=72, nombre='Luisa de Ejemplo', cuit='20000000002', slug='segunda')
THIRD = dict(FIRST, id=73, nombre='Medi de Ejemplo', cuit='20000000003', slug='media')
DENIED = dict(FIRST, id=74, nombre='Cuenta Sin Alcance Norte', cuit='20000000004', slug='sin-alcance',
              access_id=None, elegible=False, motivo='Falta habilitación de prueba.')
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
        scope = SimpleNamespace(require_actor=lambda *_: None, require_permission=lambda *_: None,
                                search=lambda _, t: self.search(t), by_id=lambda _, cid: self.by_id(cid),
                                visible=lambda _, t: self.search(t))
        adapter._portal_iva_flow = portal = PortalIvaFlow(executor=tmp_path/'portal_iva.py')
        for name in ('portal_iva.py', 'portal_iva_ddjj.py', 'mis_comprobantes.py', 'mis_retenciones.py'):
            (tmp_path/name).touch()
        portal.available = lambda: True
        portal.batch_executor = tmp_path/'portal_iva.py'
        fiscal_scope = SimpleNamespace(**vars(scope))
        fiscal_scope.search = lambda _, term: [row for row in self.search(term) if row.get('elegible', True)]
        portal._scope = lambda *_: fiscal_scope
        portal._query = portal._write = self.unexpected_db
        portal._iva_reason = lambda *_: 'sin_consultar'
        portal._reject = AsyncMock()
        adapter._fiscal_query_flow = FiscalQueryFlow(portal)
        adapter._agip_ddjj_flow = agip = AgipDdjjFlow()
        agip._scope = lambda: fiscal_scope
        agip._query = self.unexpected_db
        agip._reject = AsyncMock()
        for key, factory in {
            'apocrifos': ApocrifosFlow,
            'padron_act_dom': PadronActDomFlow,
            'sifere_actividades': SifereActividadesFlow,
            'comarb_presentadas': ComarbPresentadasFlow,
            'agip_deducciones': AgipDeduccionesFlow,
            'comarb_deducciones': ComarbDeduccionesFlow,
        }.items():
            setattr(adapter, f'_{key}_flow', self.with_scope(factory(), scope))
        adapter._provinciales_iibb_flows = {
            prefix: self.with_scope(ProvincialDeduccionesFlow(name), scope) for name, (_, _, prefix) in PROVINCIAS.items()
        }
        adapter._provinciales_iibb_flows['pp'] = self.with_scope(PrepararLoteFlow(), scope)
        adapter._vencimientos_flow = VencimientosFlow()
        adapter._constancias_flow = const = ConstanciasFlow()
        const._studies = lambda *_: []
        const._begin = lambda _actor, _study, cid, _confirmation: self.accepted.append(cid) or 1
        const._poll = AsyncMock(return_value=None)
        adapter._cruce_iva_flow = CruceIvaFlow()
        adapter._cruce_iva_meses_flow = meses = CruceIvaMesesFlow()
        meses._call = lambda _actor, action: {} if action == 'activo' else self.unexpected_db(action)
        adapter._conciliacion_mayor_flow = ConciliacionMayorFlow()
        for flow in (adapter._vencimientos_flow, const, adapter._cruce_iva_flow, adapter._conciliacion_mayor_flow):
            flow._search = lambda _actor, term: self.search(term)
        monkeypatch.setattr(CruceIvaFlow, '_search', classmethod(lambda _class, _actor, term: self.search(term)))
        adapter._vep_mes_flow = vep = VepMesFlow()
        vep.directorio._search = lambda _actor, term: self.search(term)
        vep.operar = self.vep_operation
        vep.resultado = AsyncMock(return_value=None)
        self.flow = getattr(adapter, f'_{entry.attr}_flow', None) or adapter._provinciales_iibb_flows[entry.attr]

    def with_scope(self, flow, scope):
        flow._scope = lambda: scope
        flow._query = self.lot_query
        flow._write = self.unexpected_db
        return flow

    @staticmethod
    def unexpected_db(*_):
        raise AssertionError('Operación fuera del alcance de la selección')

    @staticmethod
    def lot_query(sql):
        assert 'fn_lote_contribuyentes_telegram' in sql
        return [dict(row) for row in ROWS]

    def search(self, term):
        self.terms.append(term)
        from plugins.platforms.telegram.contributor_selector import plano
        query = plano(term)
        return [dict(r) for r in ROWS if query and (query in plano(r['nombre'])
                or query == r['slug'] or query.replace('-', '') == r['cuit'])]

    @staticmethod
    def by_id(cid):
        return [dict(row) for row in ROWS if row['id'] == cid and row.get('elegible', True)]

    async def vep_operation(self, _actor, action, **data):
        if action == 'config':
            return {'editable': False}
        if action == 'recientes':
            return []
        if action == 'clientes':
            return [{'cid': int(data['q'])}] if self.by_id(int(data['q'])) else []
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
                    assert 'ya estaba' in h.ack[-1]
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
}


def test_every_public_operational_leaf_is_classified():
    branches = {'organismos', 'arca', 'arca_consultar', 'arca_preparar', 'agip', 'comarb', 'bancos', 'herramientas'}
    leaves = {cb for page in branches for _, _, cb in MENU_PAGINAS[page][1]
              if cb.removeprefix('om:') not in branches}
    entries = {entry.button for entry in ENTRIES}
    assert entries.isdisjoint(EXCLUDED)
    assert leaves == entries | EXCLUDED.keys()
    for page, entry in [('arca_libros', 'om:arca_libros'), ('comarb_presentadas', 'om:comarb_presentadas')]:
        assert {cb for _, _, cb in MENU_PAGINAS[page][1]} == {
            route.submenu for route in ENTRIES if route.button == entry
        }
