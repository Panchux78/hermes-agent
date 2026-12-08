"""#199: paso de autorización de las operaciones que cambian algo ante un organismo.

El texto, su versión y la huella de lo que se va a hacer los da la base; acá sólo se muestran y se
devuelve la aceptación. La base vuelve a calcular la huella al ejecutar: si la información cambió
desde la revisión, o falta la aceptación, no hace nada. La casilla nace sin marcar en cada pedido.
"""
from __future__ import annotations

import json
import re
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from plugins.platforms.telegram.menu_buttons import menu_label

INVALIDADA = ('La información cambió desde que la revisaste. No se cambió nada ante el organismo.\n'
              'Volvé a pedirlo para revisar los datos actuales y autorizar de nuevo.')
DESACTUALIZADA = ('El texto de la autorización cambió. No se cambió nada ante el organismo.\n'
                  'Volvé a pedirlo para leer el texto vigente y autorizar de nuevo.')
VENCIDA = 'Esa autorización ya no está vigente. No se cambió nada ante el organismo. Volvé a pedirlo desde el menú.'
_CAMPOS = ('version', 'casilla', 'cartel_titulo', 'cartel_cuerpo')


def nueva(revision: Any) -> dict[str, Any] | None:
    """Estado del paso a partir de la revisión de la base; None si no hay nada que autorizar."""
    if not isinstance(revision, dict):
        return None
    texto, huella = revision.get('texto'), revision.get('huella')
    if (not isinstance(texto, dict) or any(not isinstance(texto.get(c), str) or not texto[c].strip() for c in _CAMPOS)
            or not isinstance(huella, str) or not re.fullmatch(r'[0-9a-f]{64}', huella)
            or not re.fullmatch(r'[0-9A-Za-z._-]{1,40}', texto['version'])):
        return None
    return {**{c: texto[c] for c in _CAMPOS}, 'huella': huella, 'marcada': False}


def mensaje(detalle: str, aut: dict[str, Any]) -> str:
    return (f"{detalle}\n\n{'☑' if aut['marcada'] else '☐'} {aut['casilla']}\n\n"
            + ('Casilla marcada. Tocá el botón de autorizar para seguir.' if aut['marcada'] else
               'La casilla está sin marcar. Para seguir, marcala y después tocá el botón de autorizar.'))


def teclado(prefix: str, nonce: str, aut: dict[str, Any], accion: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(menu_label('☑' if aut['marcada'] else '☐', 'Casilla marcada' if aut['marcada'] else 'Marcar la casilla'),
                              callback_data=f'{prefix}:am:{nonce}')],
        [InlineKeyboardButton(menu_label('✅', accion), callback_data=f'{prefix}:au:{nonce}')],
        [InlineKeyboardButton(menu_label('✕', 'Cancelar'), callback_data=f'{prefix}:cancel:{nonce}')]])


def cartel(aut: dict[str, Any]) -> str:
    return f"{aut['cartel_titulo']}\n\n{aut['cartel_cuerpo']}"


async def avisar_sin_marcar(query, send, aut: dict[str, Any]) -> None:
    """El cartel de la contadora: en la ventana de Telegram si entra (200 caracteres), si no como mensaje."""
    texto = cartel(aut)
    if len(texto) <= 200:
        await query.answer(texto, show_alert=True)
        return
    await query.answer(aut['cartel_titulo'][:200], show_alert=True)
    await send(texto)


def aceptacion(aut: dict[str, Any]) -> dict[str, Any]:
    return {'acepta': True, 'texto_version': aut['version'], 'huella': aut['huella']}


def literal_sql(aut: dict[str, Any]) -> str:
    """La aceptación como literal jsonb. Versión y huella ya pasaron la validación de `nueva`."""
    return "'" + json.dumps(aceptacion(aut), ensure_ascii=True).replace("'", "''") + "'::jsonb"
