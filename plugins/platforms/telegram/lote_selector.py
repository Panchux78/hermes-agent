"""Compatibility imports for the Telegram contributor selector."""

from plugins.platforms.telegram.contributor_selector import ACCIONES, MAXIMO, POR_PAGINA, Lote, plano

__all__ = ["ACCIONES", "MAXIMO", "POR_PAGINA", "Lote", "plano", "resumen_no_incluidos"]


def resumen_no_incluidos(filas: list[dict[str, Any]], limite: int = 10) -> str:
    """Los tildados que no corrieron, con su motivo; nunca más de `limite` renglones."""
    if not filas:
        return ''
    lineas = [f'No incluidos ({len(filas)}):'] + [f"• {f.get('nombre') or 'Contribuyente'}: {f.get('motivo') or 'no corresponde.'}" for f in filas[:limite]]
    if len(filas) > limite:
        lineas.append(f'… y {len(filas) - limite} más (el detalle queda en Operaciones).')
    return '\n'.join(lineas)
