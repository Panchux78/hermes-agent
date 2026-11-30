"""Shared visible-label contract for ContaBot Telegram buttons."""

MENU_SEPARATOR = "  "
HAIR_SPACE = "\u200a"
BRAILLE_PATTERN_BLANK = "\u2800"

ARCA_CONSULTAS = (
    ('📅', 'Vencimientos', 've:start'),
    ('📥', 'CSV de períodos presentados', 'pi:descargar'),
    ('📚', 'Lote de Libros IVA', 'pi:lote'),
    ('🧾', 'DDJJ de IVA a Excel', 'pi:ddjj'),
    ('🧾', 'F.931 · Cargas sociales', 'pi:f931'),
    ('🪪', 'Constancias', 'ci:start'),
    ('📊', 'CCMA Obligaciones y pagos', 'fq:ccma'),
    ('📋', 'SCT Estado de cumplimiento', 'fq:sct'),
    ('🧮', 'Mis Retenciones', 'pi:mr'),
    ('📑', 'Mis Comprobantes', 'pi:mc'),
    ('🪪', 'Padrón ACT/Dom', 'pa:uno'),
    ('📤', 'Padrón desde Excel', 'pa:externo'),
    ('🔎', 'Proveedores apócrifos', 'apo:uno'),
)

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
    ("agip", "Preparar"): (0, 2),
    ("arba", "Preparar"): (0, 2),
    # menu8.png: hair-only suffix had no effect; keep a shared terminator.
    # menu10.png: owner confirmed the menu9 adjustment on 2026-09-14.
    # Vencimientos was added later: compensate its shorter visible label
    # against the same approved CSV reference instead of falling back to zero.
    # tlgm.png: Lote started 75-81 px to the right of its four neighbours;
    # (7, 3) shifts its visible content to the same measured left edge.
    # Keep these counts; other clients need their own visual verification.
    ("arca_consultar", "Vencimientos"): (12, 0),
    ("arca_consultar", "CSV de períodos presentados"): (1, 0),
    ("arca_consultar", "Lote de Libros IVA"): (7, 3),
    # Mismo ancho aproximado que Lote; pendiente comparación visual en cliente real.
    ("arca_consultar", "DDJJ de IVA a Excel"): (7, 3),
    ("arca_consultar", "F.931 · Cargas sociales"): (6, 3),
    ("arca_consultar", "Constancias"): (13, 0),
    ("arca_consultar", "CCMA Obligaciones y pagos"): (1, 3),
    ("arca_consultar", "SCT Estado de cumplimiento"): (1, 2),
    # #157: provisorio; se calibra con la captura real del cliente Telegram en la prueba de producción.
    ("arca_consultar", "Mis Retenciones"): (9, 2),
    # #158: mismo largo que Mis Retenciones; se calibra con la captura real del cliente Telegram.
    ("arca_consultar", "Mis Comprobantes"): (8, 2),
    ("arca_consultar", "Padrón ACT/Dom"): (9, 2),
    ("arca_consultar", "Proveedores apócrifos"): (6, 2),
    ("arca_preparar", "Facturación electrónica"): (2, 0),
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
