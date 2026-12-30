from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from app.deps import CurrentUser
from app.services import taxid as tx

router = APIRouter(prefix="/api/tax-id", tags=["tax-id"])


def get_es_sources() -> tx.EsSources:
    return tx.build_es_sources()


@router.get("/{country}/validate")
def validate(country: str, _: CurrentUser, tax_id: Annotated[str, Query(min_length=1, max_length=50)]):
    """Offline check of a Spanish company tax id (CIF checksum). Calls no service and stores nothing. Natural-person ids answer 422."""
    if country.upper() != "ES":
        raise HTTPException(422, f"No tax-id connector for '{country}'. Supported countries: ES")
    c = tx.check_tax_id(tax_id)
    if c.natural_person:
        raise HTTPException(422, f"{c.reason}. This source handles companies only")
    return {"country": "ES", "tax_id": c.tax_id, "kind": c.kind, "valid": c.valid, "reason": c.reason}
