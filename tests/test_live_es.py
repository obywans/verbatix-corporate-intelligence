"""Hits the REAL BDNS service (one large public company, one request per test). Run with: pytest -m live"""
import pytest

pytestmark = pytest.mark.live


def test_live_bdns_grants_for_a_large_company():
    from app.config import get_settings
    from app.services.taxid import EsSources
    b = EsSources(get_settings().bdns_base_url).grants("A28015865")
    assert b.total_elements >= 1 and b.grants and all(g["beneficiario"].startswith("A28015865 ") for g in b.grants)


def test_live_ingest_end_to_end(analyst):
    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app) as c:
        inv = c.post("/api/investigations", json={"title": "live"}, headers=analyst).json()["id"]
        r = c.post(f"/api/investigations/{inv}/ingest/tax-id", json={"country": "ES", "tax_id": "A28015865", "name": "Telefonica, S.A."}, headers=analyst)
        assert r.status_code == 200, r.text
        assert r.json()["grants_found"] >= 1 and r.json()["last_record_date"]
