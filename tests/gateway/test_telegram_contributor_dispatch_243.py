"""Guard the contributor data boundaries, including paths outside the menu matrix."""
import ast
from collections import Counter
from pathlib import Path
import re


TELEGRAM = Path(__file__).resolve().parents[2] / 'plugins/platforms/telegram'
LOOKUP = re.compile(
    r'\b(?:fn_(?:buscar_contribuyente_\w+|constancia_telegram_buscar|'
    r'comarb_deducciones_buscar_telegram|lote_contribuyentes_telegram|'
    r'ddjj_iva_buscar_telegram|f931_telegram_contribuyentes|vep_mes_buscar_telegram)'
    r'|(?:from|join)\s+(?:public\.)?tbl_contribuyentes)\b', re.I,
)
SELECTION_BUTTON = re.compile(r'(?:^|:)(?:select|cliente|lt|ld):')

# Audited sources for the selector and rechecks after the person chooses.
# Each site records its lookup, even when it lives in a rendered menu flow.
AUDITED = {
    'agip_ddjj_flow': ('_search:search', '_search:visible', '_by_id:by_id', 'text:_search'),
    'comarb_deducciones_flow': ('_resolve:fn_comarb_deducciones_buscar_telegram',
                              '_lista_sql:fn_lote_contribuyentes_telegram', 'callback:by_id', 'text:search'),
    'conciliacion_mayor_flow': ('<módulo>:_search', '_text:_search'),
    'constancias_flow': ('_search:fn_constancia_telegram_buscar', 'text:_search'),
    'contributor_selector': ('keyboard:botón de selección propio',),
    'cruce_iva_flow': ('_search:fn_constancia_telegram_buscar', 'text:_search'),
    'cruce_iva_meses_flow': ('text:_search',),
    'fiscal_query_flow': ('_handle_workflow_menu_text:_search',),
    'fiscal_scope': ('visible:fn_comarb_deducciones_buscar_telegram',
                     '_resolve:fn_f931_telegram_contribuyentes', '_resolve:fn_ddjj_iva_buscar_telegram',
                     '_resolve:fn_buscar_contribuyente_fiscal',
                     'delivery_scope_sql:fn_ddjj_iva_buscar_telegram',
                     'delivery_scope_sql:fn_buscar_contribuyente_fiscal'),
    'portal_iva_flow': ('_search:search', '_search:visible', '_by_id:by_id', 'text:_search'),
    'vencimientos_flow': ('_search:fn_buscar_contribuyente_telegram', 'text:_search'),
    'vep_mes_flow': ('_buscar:_clientes', '_clientes:fn_vep_mes_buscar_telegram'),
    # File issuer and access verification. Neither builds a selection offer.
    'facturacion_flow': ('_scope:fn_buscar_contribuyente_fiscal',),
    'fiscal_credentials': ('access_sql:join public.tbl_contribuyentes',) * 2,
}


class ContributorLookups(ast.NodeVisitor):
    def __init__(self):
        self.functions = ['<módulo>']
        self.sites = Counter()

    def record(self, name):
        self.sites[f'{self.functions[-1]}:{name}'] += 1

    def visit_FunctionDef(self, node):
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Constant(self, node):
        if isinstance(node.value, str):
            for match in LOOKUP.findall(node.value):
                self.record(' '.join(match.lower().split()))

    def visit_Attribute(self, node):
        owner = node.value
        scope = (isinstance(owner, ast.Name) and owner.id == 'scope') or (
            isinstance(owner, ast.Call) and isinstance(owner.func, ast.Attribute) and owner.func.attr == '_scope')
        if node.attr in {'_search', '_clientes', 'by_id'} or (scope and node.attr in {'search', 'visible'}):
            self.record(node.attr)
        self.generic_visit(node)

    def visit_keyword(self, node):
        if node.arg == 'callback_data' and any(isinstance(part, ast.Constant) and isinstance(part.value, str)
                                               and SELECTION_BUTTON.search(part.value)
                                               for part in ast.walk(node.value)):
            self.record('botón de selección propio')
        self.generic_visit(node)


def unaudited_sites(sources):
    actual = {}
    for name, source in sources.items():
        visitor = ContributorLookups()
        visitor.visit(ast.parse(source))
        actual[name] = visitor.sites
    errors = []
    for name in sorted(actual.keys() | AUDITED.keys()):
        sites = actual.get(name, Counter())
        expected = Counter(AUDITED.get(name, ()))
        errors.extend(f'{name}.{site}: falta comprobar este despacho' for site in sorted(sites - expected))
        errors.extend(f'{name}.{site}: comprobación sin despacho' for site in sorted(expected - sites))
    return errors


def telegram_sources():
    return {path.stem: path.read_text() for path in TELEGRAM.glob('*.py')}


def test_every_contributor_lookup_has_an_audited_dispatch():
    assert unaudited_sites(telegram_sources()) == []


def test_control_rejects_an_alternate_private_lookup_with_shared_import():
    sources = telegram_sources()
    sources['alternate_flow'] = '''
from .contributor_selector import ContributorOffer

async def callback(query):
    if query.data == 'nuevo:buscar':
        return query.lookup("SELECT * FROM console.fn_buscar_contribuyente_telegram(42, 'consulta')")
'''
    assert unaudited_sites(sources) == [
        'alternate_flow.callback:fn_buscar_contribuyente_telegram: falta comprobar este despacho'
    ]


def test_control_rejects_an_extra_lookup_in_a_known_flow():
    sources = telegram_sources()
    sources['vencimientos_flow'] += '''
async def boton_anterior(self, message):
    return self._search(message.from_user.id, message.text)
'''
    assert unaudited_sites(sources) == ['vencimientos_flow.boton_anterior:_search: falta comprobar este despacho']
