"""Single authorization boundary for Telegram fiscal operations."""
from __future__ import annotations

import base64
import re
from typing import Any, Callable


ACCOUNT_NOT_LINKED_MESSAGE = (
    "Tu cuenta de Telegram todavía no está vinculada a un usuario de ContaBot. "
    "Pedile al administrador del estudio que complete la vinculación."
)


class AccountNotLinked(RuntimeError):
    """The allowlisted Telegram identity has no unique active console actor."""


class InvalidCuit(ValueError):
    """The supplied CUIT has an invalid checksum."""


def valid_cuit(value: str) -> bool:
    digits = re.sub(r"[^0-9]", "", value or "")
    if len(digits) != 11:
        return False
    weights = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)
    remainder = sum(int(digit) * weight for digit, weight in zip(digits[:10], weights)) % 11
    check = 11 - remainder
    expected = 0 if check == 11 else 9 if check == 10 else check
    return int(digits[-1]) == expected


def aviso_representacion_ausente(representado, titular):
    if not all(isinstance(cuit, str) and re.fullmatch(r'[0-9]{11}', cuit) for cuit in (representado, titular)):
        raise ValueError('ARCA_IDENTIDAD_INVALIDA')
    return f'No figura {representado} entre los representados de {titular} en ARCA: posible error en la representación'


def aviso_del_ejecutor(result, operation, subject):
    if (not isinstance(result, dict) or result.get('ok') is not False
            or result.get('operacion') != operation or result.get('motivo') != 'ARCA_REPRESENTACION_AUSENTE'
            or result.get('cuit') != subject.get('cuit') or result.get('cuit_titular') != subject.get('holder_cuit')):
        return None
    return aviso_representacion_ausente(subject['cuit'], subject['holder_cuit'])


def validate_search_term(value: str) -> str:
    term = (value or "").strip()
    digits = re.sub(r"[^0-9]", "", term)
    if digits and re.fullmatch(r"[0-9.\-\s]+", term) and len(digits) == 11 and not valid_cuit(digits):
        raise InvalidCuit("CUIT_INVALID_CHECKSUM")
    return term


def _literal(value: str) -> str:
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"convert_from(decode('{encoded}','base64'),'UTF8')"


class FiscalScope:
    """Resolve only contributors visible to one Telegram actor."""

    def __init__(self, query: Callable[[str], list[Any]], entity: str, binding: str = "portal_iva") -> None:
        if binding not in ("portal_iva", "mis_retenciones", "ddjj", "f931"):
            raise ValueError("fiscal_scope_binding_invalid")
        self.query = query
        self.entity = entity
        # Mis Retenciones (#157) no exige Responsable Inscripto: Ganancias, Bienes Personales
        # y seguridad social también se consultan para quien no está inscripto en IVA.
        self.binding = binding

    @staticmethod
    def _telegram_id(value: Any) -> int:
        text = str(value)
        if not re.fullmatch(r"[1-9][0-9]{0,19}", text):
            raise AccountNotLinked("telegram_actor_invalid")
        return int(text)

    def require_actor(self, telegram_id: Any) -> None:
        actor = self._telegram_id(telegram_id)
        rows = self.query(
            "SELECT json_build_object('linked',"
            f"console.fn_actor_telegram_vinculado({actor}))::text;"
        )
        if len(rows) != 1 or rows[0] != {"linked": True}:
            raise AccountNotLinked("telegram_actor_not_linked")

    def require_permission(self, telegram_id: Any, permission: str) -> None:
        actor = self._telegram_id(telegram_id)
        if not re.fullmatch(r"[a-z_]+\.[a-z_]+", permission):
            raise PermissionError("telegram_permission_invalid")
        rows = self.query(
            "SELECT json_build_object('allowed',console.fn_actor_telegram_permiso("
            f"{actor},{_literal(permission)}))::text;"
        )
        if len(rows) != 1 or rows[0] != {"allowed": True}:
            raise PermissionError("telegram_permission_denied")

    def search(self, telegram_id: Any, term: str) -> list[dict[str, Any]]:
        actor = self._telegram_id(telegram_id)
        normalized = validate_search_term(term)
        return self._resolve(actor, _literal(normalized), "NULL")

    def visible(self, telegram_id: Any, term: str) -> list[dict[str, Any]]:
        actor = self._telegram_id(telegram_id)
        value = _literal(validate_search_term(term))
        return self.query(
            "SELECT row_to_json(s)::text FROM console.fn_comarb_deducciones_buscar_telegram("
            f"{actor},{value},NULL) s;"
        )

    def by_id(self, telegram_id: Any, contributor_id: int) -> list[dict[str, Any]]:
        actor = self._telegram_id(telegram_id)
        if type(contributor_id) is not int or contributor_id <= 0:
            return []
        return self._resolve(actor, "NULL", str(contributor_id))

    def _resolve(self, actor: int, term_sql: str, contributor_sql: str) -> list[dict[str, Any]]:
        if self.binding == "f931":
            rows = self.query(f"SELECT row_to_json(f)::text FROM "
                              f"console.fn_f931_telegram_contribuyentes({actor},{term_sql},{contributor_sql}) f;")
        elif self.binding == "ddjj":
            # DDJJ de IVA (#177, turno 1900): búsqueda propia con el mismo alcance del usuario y la regla general
            # de acceso de ContaBot (la del panel). La búsqueda general exige una única representación con acceso
            # y deja afuera al contribuyente con dos accesos; ésta lo devuelve con su clave o con el motivo.
            rows = self.query(f"""
              SELECT json_build_object(
                'id',s.id_contribuyente,'nombre',s.nombre_legal,'cuit',s.cuit,'slug',s.slug,
                'study_id',s.id_estudio,'relation_id',s.id_representacion,
                'relation_revision',s.revision_representacion,
                'representative_id',s.id_representante,'holder_cuit',s.cuit_representante,
                'access_id',s.id_acceso
              )::text
              FROM console.fn_ddjj_iva_buscar_telegram({actor},{term_sql},{contributor_sql}) s;
            """)
        else:
            rows = self.query(f"""
          SELECT json_build_object(
            'id',s.id_contribuyente,'nombre',s.nombre_legal,'cuit',s.cuit,'slug',s.slug,
            'study_id',s.id_estudio,'relation_id',s.id_representacion,
            'relation_revision',s.revision_representacion,
            'representative_id',s.id_representante,'holder_cuit',s.cuit_representante,
            'access_id',b.id_acceso{",'iva',b.iva" if self.binding == "mis_retenciones" else ""}
          )::text
          FROM console.fn_buscar_contribuyente_fiscal(
            {actor},{_literal(self.entity)},{term_sql},{contributor_sql}
          ) s
          LEFT JOIN LATERAL console.{"fn_mis_retenciones_binding_telegram" if self.binding == "mis_retenciones" else "fn_portal_iva_lote_binding_telegram"}(
            {actor},s.id_contribuyente
          ) b ON {"TRUE" if self.entity == "ARCA" else "FALSE"};
        """)
        safe: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if not valid_cuit(str(row.get("cuit", ""))) or not valid_cuit(str(row.get("holder_cuit", ""))):
                continue
            safe.append(row)
        return safe


def delivery_scope_sql(telegram_id, item, entity, returned_cuit, *, ddjj=False):
    """La identidad devuelta y la cartera vigente deben coincidir antes de entregar datos."""
    actor = FiscalScope._telegram_id(telegram_id)
    if not valid_cuit(returned_cuit) or returned_cuit != item['cuit']:
        raise InvalidCuit("VERIFIED_SUBJECT_MISMATCH")
    cid = int(item['id'])
    if ddjj:
        source = f"console.fn_ddjj_iva_buscar_telegram({actor},NULL,{cid})"
    else:
        source = f"console.fn_buscar_contribuyente_fiscal({actor},{_literal(entity)},NULL,{cid})"
    return f"""SELECT EXISTS (SELECT 1 FROM {source} s
        WHERE s.id_representacion={int(item['relation_id'])}
          AND s.revision_representacion={int(item['relation_revision'])}
          AND s.cuit={_literal(returned_cuit)})::int;"""
