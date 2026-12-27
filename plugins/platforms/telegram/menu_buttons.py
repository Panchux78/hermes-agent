"""Shared visible-label contract for ContaBot Telegram buttons."""

MENU_SEPARATOR = "  "
HAIR_SPACE = "\u200a"
BRAILLE_PATTERN_BLANK = "\u2800"

# #199: un solo menú para el panel y Telegram. Mismos grupos, orden y nombres que la barra lateral
# del panel; ARCA sigue el orden de la contadora (07/12/2026). Lo que todavía no existe no se muestra.
ARCA_CONSULTAS = (
    ('📋', 'VEP del mes', 'vm:start'),
    ('📅', 'Vencimientos', 've:start'),
    ('🪪', 'Constancias de inscripción', 'ci:start'),
    ('📇', 'Padrón: Actividad y domicilio', 'pa:externo'),
    ('🔎', 'Proveedores apócrifos', 'apo:uno'),
    ('🧮', 'Mis Retenciones', 'pi:mr'),
    ('📋', 'SCT Estado de cumplimiento', 'fq:sct'),
    ('📊', 'CCMA Obligaciones y pagos', 'fq:ccma'),
    ('📑', 'Mis Comprobantes', 'pi:mc'),
    ('📚', 'Libros IVA', 'om:arca_libros'),
    ('🧾', 'DDJJ IVA a Excel', 'pi:ddjj'),
    ('🧾', 'DDJJ F.931 a Excel', 'pi:f931'),
)
ARCA_PREPARAR = (
    ('🧾', 'Portal IVA', 'pp:lote'),
    ('📄', 'DDJJ IVA', 'dc:uno'),
    ('🖨️', 'F.8010 · Controladores fiscales', 'om:panel_f8010'),
    ('🚢', 'Despachos de importación', 'om:panel_despachos'),
    ('📝', 'Borrador IVA e IIBB', 'pa:uno'),
    ('📄', 'Facturación electrónica', 'fe:start'),
    ('📈', 'Recategorización de Monotributo', 'rm:lote'),  # #341
    ('📖', 'Copiativos de IVA', 'cv:start'),
)
# página -> (página anterior, botones). «main» suma Administración y Ayuda según quién mira.
MENU_PAGINAS = {
    'main': (None, (('🏛️', 'Organismos fiscales', 'om:organismos'), ('🏦', 'Bancos', 'om:bancos'),
                    ('📊', 'Contabilidad', 'om:contabilidad'), ('🧰', 'Herramientas', 'om:herramientas'))),
    'organismos': ('main', (('🏛️', 'ARCA', 'om:arca'), ('💵', 'AGIP', 'om:agip'), ('🪙', 'ARBA', 'om:arba'), ('🌿', 'Tucumán', 'om:tucuman'),
                            ('🌾', 'Santa Fe', 'om:santafe'), ('🏔️', 'Córdoba', 'om:cordoba'), ('🤝', 'COMARB', 'om:comarb'))),
    'arca': ('organismos', (('🔎', 'Consultar', 'om:arca_consultar'), ('🧾', 'Preparar', 'om:arca_preparar'))),
    'arca_consultar': ('arca', ARCA_CONSULTAS),
    # Paso «Formato» de Libros IVA: los dos caminos que ya existían, dentro de una sola entrada.
    'arca_libros': ('arca_consultar', (('📊', 'Excel por contribuyente', 'pi:lote'), ('📄', 'CSV original de ARCA', 'pi:descargar'))),
    'arca_preparar': ('arca', ARCA_PREPARAR),
    'agip': ('organismos', (('🧾', 'DDJJ de IIBB', 'ad:start'), ('📑', 'Retenciones y Percepciones', 'ar:lote'))),
    'comarb': ('organismos', (('📑', 'Deducciones de IIBB', 'cd:lote'), ('🧾', 'DDJJ presentadas', 'om:comarb_presentadas'),
                              ('📄', 'Actividades para SIFERE', 'sa:uno'), ('📇', 'Padrón y coeficientes', 'om:panel_comarb'))),
    # Paso «Período» de DDJJ presentadas.
    'comarb_presentadas': ('comarb', (('📅', 'Un mes', 'dj:periodo'), ('📦', 'Varios meses', 'dj:lote'))),
    'bancos': ('main', (('🏦', 'Resumen bancario → Excel', 'px:start'), ('📦', 'Lote de resúmenes bancarios → Excel', 'bx:start'),
                        ('💳', 'Procesar liquidaciones de tarjetas', 'tj:start'),  # #258
                        ('🔀', 'Cruce con Libros IVA', 'cx:start'), ('📦', 'Cruce de varios meses con Libros IVA', 'cx:meses'),
                        ('⚖️', 'Conciliación con el mayor', 'cm:start'))),
    'herramientas': ('main', (('🔒', 'Proteger PDF', 'ps:protect:start'), ('🔓', 'Desbloquear PDF', 'ps:unlock:start'))),
    'contabilidad': ('main', (('📋', 'Hechos contables', 'hc:start'),)),
    'ayuda': ('main', (('ℹ️', 'Qué hace ContaBot', 'om:que_hace'), ('💬', 'Hacer una consulta', 'om:consulta'))),
    'que_hace': ('ayuda', ()),
    'consulta': ('ayuda', ()),
    'administracion': ('main', (('🧭', 'Actualizar mapa de impuestos', 'oa:arca:start'), ('🏦', 'Actualizar bancos BCRA', 'oa:bcra:start'))),
    # Funciones que sólo corren en el panel: el bot lo dice y ofrece abrirlo.
    'panel_f8010': ('arca_preparar', ()),
    'panel_despachos': ('arca_preparar', ()),
    'panel_comarb': ('comarb', ()),
    # Botón de un mensaje anterior: «Presentar» ya no está en el menú porque todavía no hay presentaciones.
    'arca_presentar': ('arca', (('🔎', 'Consultar', 'om:arca_consultar'), ('🧾', 'Preparar', 'om:arca_preparar'))),
}
PANEL_RUTAS = {'panel_f8010': '/operaciones/f8010', 'panel_despachos': '/operaciones/despachos', 'panel_comarb': '/operaciones/comarb-lecturas'}
# Botones de mensajes anteriores: llevan al lugar equivalente del menú vigente.
MENU_ALIAS = {
    'agip_consultar': 'agip', 'agip_preparar': 'agip', 'agip_presentar': 'agip',
    'comarb_consultar': 'comarb',
}
# Entradas que abren directo su función: una sola respuesta posible no se pregunta (#199, caso 7),
# y los botones anteriores de «Un cliente / Elegir clientes» llegan al mismo selector.
MENU_DIRECTO = {
    'om:arca_preparar_nuevo': 'pp:lote', 'om:agip_retenciones': 'ar:lote', 'om:comarb_deducciones': 'cd:lote',
    **{f'om:{codigo}{sufijo}': f'{prefijo}:lote'
       for codigo, prefijo in (('arba', 'ab'), ('tucuman', 'tu'), ('santafe', 'sf'), ('cordoba', 'co'))
       for sufijo in ('', '_consultar', '_retenciones', '_preparar', '_presentar')},
}


# Mismo origen público por defecto que la consola (console_api/config.py); el equipo puede declarar otro
# en CONTABOT_PANEL_ORIGIN, o dejarlo vacío para no ofrecer el enlace.
PANEL_ORIGEN = 'https://contabot.vectux.com'
# Permisos que pide cada pantalla del panel (permisoPorRuta): el enlace se ofrece sólo a quien puede usarla.
PANEL_PERMISOS = {'panel_f8010': ('contribuyentes.ver', 'documentos.ver', 'operaciones.ejecutar'),
                  'panel_despachos': ('operaciones.ejecutar',), 'panel_comarb': ('operaciones.ejecutar',)}


def panel_url(page: str):
    """Dirección de la pantalla del panel (https), o None si el equipo no ofrece el enlace."""
    import os
    origen = os.environ.get('CONTABOT_PANEL_ORIGIN', PANEL_ORIGEN).rstrip('/')
    ruta = PANEL_RUTAS.get(page)
    return origen + ruta if ruta and origen.startswith('https://') and ' ' not in origen else None


# (page, visible text) -> (braille blanks, hair spaces).
# Telegram centers every label independently. These suffixes compensate fixed
# labels from the captured client evidence and remain subject to visual QA.
MENU_ALIGNMENT_PADDING = {
    ("main", "Organismos fiscales"): (3, 3),
    ("main", "Bancos"): (12, 3),
    ("main", "Herramientas"): (7, 4),
    ("main", "Ayuda"): (14, 0),
    ("main", "Administración"): (7, 1),
    ("organismos", "AGIP"): (0, 2),
    ("arca", "Preparar"): (0, 2),
    # #199: se conservan las medidas de las leyendas que no cambiaron. Las de nombre nuevo son una
    # estimación por largo contra sus vecinas ya medidas; falta la captura del cliente de Telegram.
    ("arca_consultar", "Vencimientos"): (12, 0),
    ("arca_consultar", "Constancias de inscripción"): (2, 0),
    ("arca_consultar", "Proveedores apócrifos"): (6, 2),
    ("arca_consultar", "Mis Retenciones"): (9, 2),
    ("arca_consultar", "SCT Estado de cumplimiento"): (1, 2),
    ("arca_consultar", "CCMA Obligaciones y pagos"): (1, 3),
    ("arca_consultar", "Mis Comprobantes"): (8, 2),
    ("arca_consultar", "Libros IVA"): (13, 0),
    ("arca_consultar", "DDJJ IVA a Excel"): (8, 2),
    ("arca_consultar", "DDJJ F.931 a Excel"): (7, 3),
    ("arca_preparar", "Portal IVA"): (15, 0),
    ("arca_preparar", "Despachos de importación"): (5, 0),
    ("arca_preparar", "Borrador IVA e IIBB"): (8, 0),
    ("arca_preparar", "Facturación electrónica"): (6, 0),
    # #341: estimación por largo contra «Despachos de importación»; falta la captura del cliente.
    ("arca_preparar", "Recategorización de Monotributo"): (0, 0),
    ("vencimientos_formato", "Excel"): (14, 0),
    ("vencimientos_formato", "ICS para Google Calendar"): (0, 0),
    ("bancos", "Resumen bancario → Excel"): (7, 2),
    # Ágora #122: estimado sin captura, interpolando contra «Resumen bancario →
    # Excel» (7, 2) y «Lote de Libros IVA» (7, 3) de arca_consultar. Requiere
    # verificación con captura real del cliente antes de darlo por alineado.
    ("bancos", "Cruce con Libros IVA"): (11, 2),
    # #102: estimación contra Resumen bancario; requiere captura del cliente Telegram.
    ("bancos", "Conciliación con el mayor"): (7, 2),
    ("herramientas", "Proteger PDF"): (3, 0),
    ("ayuda", "Hacer una consulta"): (0, 1),
    ("administracion", "Actualizar bancos BCRA"): (4, 0),
    ("pdf_consentimiento", "Cancelar"): (7, 0),
    ("admin_confirmacion", "Cancelar"): (10, 1),
    ("lote_confirmacion", "Cancelar"): (3, 0),
}


def menu_label(icon: str, text: str) -> str:
    """Return an icon label separated by exactly two ASCII spaces."""
    if not icon or not text:
        raise ValueError("menu button icon and text are required")
    if icon != icon.strip() or text != text.strip():
        raise ValueError("menu button icon and text must not have edge whitespace")
    return f"{icon}{MENU_SEPARATOR}{text}"


def aligned_menu_label(page: str, icon: str, text: str) -> str:
    """Return a fixed menu label with its declared visual compensation."""
    braille_padding, hair_padding = MENU_ALIGNMENT_PADDING.get((page, text), (0, 0))
    return (
        f"{menu_label(icon, text)}"
        f"{HAIR_SPACE * hair_padding}"
        f"{BRAILLE_PATTERN_BLANK * braille_padding}"
    )
