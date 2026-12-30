"""Spain: offline tax-id check and BDNS public grants, for companies only.

Spain has no free official company-registry API, so this source does not read the Registro Mercantil. Natural persons (DNI, NIE, NIF types K, L, M)
and joint-ownership or civil partnerships (NIF types E, J) are refused before any query or write.
Every stored fact keeps its source URL and retrieval time.
"""
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import httpx
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Entity, Investigation, User
from app.services.audit import audit
from app.services.gleif import _Ctx
from app.services.registry import USER_AGENT, RegistryError, _match
from app.services.resolution import normalize

BDNS_LEGAL_NOTICE = "https://www.infosubvenciones.es/bdnstrans/GE/es/avisolegal"
# The reuse terms ask for this source line; it is part of the source name, so every report prints it.
BDNS_ATTRIBUTION = "Origen de los datos: Intervención General de la Administración del Estado"
BDNS_NAME = f"BDNS (Base de Datos Nacional de Subvenciones). {BDNS_ATTRIBUTION}"
CIF_LETTERS = "ABCDEFGHJNPQRSUVW"  # company types; K, L, M are natural persons and are refused
CONTROL_LETTER_ONLY, CONTROL_DIGIT_ONLY = "NPQRSW", "ABEH"
BDNS_PAGE_SIZE, BDNS_MAX_PAGES = 50, 5


@dataclass
class TaxIdCheck:
    tax_id: str  # normalised, without the ES prefix
    kind: str  # cif | dni | nie | natural_person_nif | unknown
    valid: bool
    reason: str | None = None

    @property
    def natural_person(self) -> bool:
        return self.kind in ("dni", "nie", "natural_person_nif")


def normalize_tax_id(raw: str) -> str:
    s = re.sub(r"[\s.\-/]", "", raw or "").upper()
    return s[2:] if len(s) == 11 and s.startswith("ES") else s


def _cif_control(digits: str) -> tuple[str, str]:
    odd = sum(sum(divmod(int(d) * 2, 10)) for d in digits[0::2])  # positions 1,3,5,7 doubled, digits of the product added
    even = sum(int(d) for d in digits[1::2])
    n = (10 - (odd + even) % 10) % 10
    return str(n), "JABCDEFGHI"[n]


def check_tax_id(raw: str) -> TaxIdCheck:
    s = normalize_tax_id(raw)
    if re.fullmatch(r"\d{8}[A-Z]", s):
        return TaxIdCheck(s, "dni", "TRWAGMYFPDXBNJZSQVHLCKE"[int(s[:8]) % 23] == s[8], "DNI: a natural person")
    if re.fullmatch(r"[XYZ]\d{7}[A-Z]", s):
        return TaxIdCheck(s, "nie", "TRWAGMYFPDXBNJZSQVHLCKE"[int(str("XYZ".index(s[0])) + s[1:8]) % 23] == s[8], "NIE: a natural person")
    if re.fullmatch(r"[KLM]\d{7}[0-9A-Z]", s):
        return TaxIdCheck(s, "natural_person_nif", True, "NIF type K, L or M: a natural person")
    if not re.fullmatch(rf"[{CIF_LETTERS}]\d{{7}}[0-9A-J]", s):
        return TaxIdCheck(s, "unknown", False, "Not a Spanish company tax id (CIF: one letter, seven digits, one control character)")
    digit, letter = _cif_control(s[1:8])
    ok = (s[8] == letter if s[0] in CONTROL_LETTER_ONLY else s[8] == digit if s[0] in CONTROL_DIGIT_ONLY else s[8] in (digit, letter))
    want = letter if s[0] in CONTROL_LETTER_ONLY else digit if s[0] in CONTROL_DIGIT_ONLY else f"{digit} or {letter}"
    return TaxIdCheck(s, "cif", ok, None if ok else f"Control character should be {want}")


def require_company_nif(raw: str) -> str:
    """Normalised NIF of a company; 422 for natural persons (nothing is queried or stored) and for a failed check."""
    c = check_tax_id(raw)
    if c.natural_person:
        raise HTTPException(422, f"{c.reason}. This source ingests companies only; nothing was queried or stored")
    if not c.valid:
        raise HTTPException(422, c.reason)
    if c.tax_id[0] in "EJ":  # the BDNS terms restrict the reuse of personal data, and these names often contain the partners' names
        raise HTTPException(422, "NIF type E or J (joint ownership or civil partnership) can identify natural persons; nothing was queried or stored")
    return c.tax_id


@dataclass
class BdnsResult:
    grants: list[dict]
    total_elements: int
    url: str
    retrieved_at: datetime

    @property
    def truncated(self) -> bool:
        return self.total_elements > len(self.grants)


class EsSources:
    def __init__(self, bdns_base: str, transport: httpx.BaseTransport | None = None):
        self.bdns_base = bdns_base.rstrip("/")
        self.http = httpx.Client(timeout=25, transport=transport, headers={"User-Agent": USER_AGENT})

    def grants(self, nif: str) -> BdnsResult:
        at, url, out, total = datetime.now(UTC), f"{self.bdns_base}/concesiones/busqueda", [], 0
        first = None
        for page in range(BDNS_MAX_PAGES):  # one request at a time
            try:
                r = self.http.get(url, params={"nifCif": nif, "vpd": "GE", "page": page, "pageSize": BDNS_PAGE_SIZE},
                                  headers={"Accept": "application/json"})
            except httpx.HTTPError as e:
                raise RegistryError(f"BDNS unreachable: {type(e).__name__}") from None
            if r.status_code != 200:
                raise RegistryError(f"BDNS returned HTTP {r.status_code}")
            try:
                d = r.json()
                content, total, last = d["content"], int(d["totalElements"]), bool(d["last"])
            except (ValueError, KeyError, TypeError):
                raise RegistryError("BDNS returned an unexpected answer") from None
            first = first or str(r.url)
            # the API ignores parameters it does not know, so a wrong filter would return everything: keep only this NIF
            out += [g for g in content if str(g.get("beneficiario", "")).split(" ", 1)[0] == nif]
            if last or not content:
                break
        return BdnsResult(out, total, first or url, at)


def build_es_sources() -> EsSources:
    return EsSources(get_settings().bdns_base_url)


def _money(x) -> Decimal:
    return Decimal(str(x or 0))


def ingest(db: Session, user: User, inv: Investigation, src: EsSources, country: str, raw_id: str, name: str) -> dict:
    if country.upper() != "ES":
        raise HTTPException(422, f"No tax-id connector for '{country}'. Supported countries: ES")
    nif = require_company_nif(raw_id)
    try:  # the source is read before anything is written, so a failure leaves no partial data
        b = src.grants(nif)
    except RegistryError as e:
        db.rollback()
        raise HTTPException(502, str(e)) from None
    key = f"ES:{nif}"
    ent, doubt = _match(db, key, SimpleNamespace(country="ES", name=name))
    if ent is None:
        ent = Entity(kind="company", name=name.strip(), normalized_name=normalize(name), country="ES", jurisdiction="ES", registration_id=nif,
                     registration_key=key, attributes={})
        db.add(ent)
    else:
        ent.registration_key = key
    ent.attributes = {**(ent.attributes or {}), "es_tax_id": {"nif": nif}}
    db.flush()
    cx = _Ctx(db, user, inv)
    n = 0

    def claim(text: str, status: str, ev) -> None:
        nonlocal n
        n += bool(cx.claim(ent, text, status, ev))

    claim(f"Counterparty name was supplied as '{name.strip()[:200]}'. This source does not confirm that the name belongs to NIF {nif}.",
          "unverified", None)

    dates = sorted(g["fechaConcesion"] for g in b.grants if g.get("fechaConcesion"))
    updated = max((g["fechaAlta"] for g in b.grants if g.get("fechaAlta")), default=None)  # date of the newest record read
    shown = [{k: g.get(k) for k in ("codConcesion", "fechaConcesion", "fechaAlta", "importe", "nivel1", "nivel2", "urlBR")} for g in b.grants[:8]]
    bev = cx.evidence(BDNS_NAME, b.url, b.retrieved_at, datetime.fromisoformat(updated).replace(tzinfo=UTC) if updated else None,
                      {"source": BDNS_ATTRIBUTION, "legal_notice": BDNS_LEGAL_NOTICE, "last_record_date": updated, "nifCif": nif,
                       "totalElements": b.total_elements, "retrieved": len(b.grants), "grants": shown}, ent)
    latest = None
    if not b.grants:
        claim(f"No public grants with beneficiary NIF {nif} were found in BDNS on {b.retrieved_at.date().isoformat()}. "
              "This does not prove that none exist: BDNS withdraws a grant four calendar years after the year in which it was given.", "missing", bev)
    else:
        total = sum(_money(g.get("importe")) for g in b.grants)
        part = f" Totals cover only the first {len(b.grants)} of {b.total_elements} records." if b.truncated else ""
        claim(f"BDNS lists {b.total_elements} public grant(s) with beneficiary NIF {nif}; the {len(b.grants)} read add up to {total:,.2f} "
              f"(amount as published, currency not stated in the response); concession dates {dates[0]} to {dates[-1]}.{part}", "verified", bev)
        latest = max(b.grants, key=lambda g: g.get("fechaConcesion") or "")
        claim(f"Most recent BDNS grant to {nif}: {latest.get('fechaConcesion')}, amount {_money(latest.get('importe')):,.2f}, "
              f"{latest.get('nivel1')} / {latest.get('nivel2')}, call: {str(latest.get('convocatoria'))[:200].rstrip('. ')}.", "verified", bev)
        levels: dict[str, int] = {}
        for g in b.grants:
            levels[g.get("nivel1") or "unknown"] = levels.get(g.get("nivel1") or "unknown", 0) + 1
        claim(f"BDNS grants to {nif} by level of government: " + ", ".join(f"{k} {c}" for k, c in sorted(levels.items())) + ".", "verified", bev)
    if doubt:
        claim(doubt, "inference", bev)
    if inv.subject_entity_id is None:
        inv.subject_entity_id = ent.id
    audit(db, user, "ingest_tax_id", "entity", ent.id, inv.id, country="ES", tax_id=nif, grants=b.total_elements, new_claims=n)
    db.commit()
    return {"country": "ES", "tax_id": nif, "entity_id": ent.id, "name": ent.name, "grants_found": b.total_elements,
            "latest_grant_date": latest.get("fechaConcesion") if latest else None, "last_record_date": updated, "new_claims": n,
            "retrieved_at": b.retrieved_at.isoformat(), "sources": [b.url], "source_attribution": BDNS_ATTRIBUTION,
            "bdns_legal_notice": BDNS_LEGAL_NOTICE}
