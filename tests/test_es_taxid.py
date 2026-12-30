"""Spain: offline tax-id check and BDNS. Responses are REAL recordings made on 2026-12-14: BDNS for A28015865 (9 grants)
and for A15075062 (no grants). The BDNS records hold company beneficiaries only."""
import json

import httpx
import pytest

from app.services.registry import registration_key
from app.services.taxid import check_tax_id, normalize_tax_id
from tests.conftest import REG_FIXTURES, es_transport, use_es

INDITEX, TELEF = "A15075062", "A28015865"


def post(client, h, inv, tax_id, name="Test SA", country="ES"):
    return client.post(f"/api/investigations/{inv}/ingest/tax-id", json={"country": country, "tax_id": tax_id, "name": name}, headers=h)


def claims(client, h, inv, **p):
    return client.get(f"/api/investigations/{inv}/claims", params=p, headers=h).json()


def keys():
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Entity
    with SessionLocal() as db:
        return sorted(k for k in db.scalars(select(Entity.registration_key)) if k)


def ents(client, h):
    return client.get("/api/entities", headers=h).json()


# ---- offline check ----
@pytest.mark.parametrize("nif", [INDITEX, TELEF, "A28037224", "A08000143", "P0808400F", "P0822700A", "P0814200B", "A12345674"])
def test_real_cifs_pass_the_checksum(nif):
    # the first four are large companies, the next three are Catalan municipalities taken from real BDNS records (letter control type P)
    c = check_tax_id(nif)
    assert c.kind == "cif" and c.valid and c.reason is None


@pytest.mark.parametrize("nif,ok", [
    ("A15075062", True), ("A15075063", False), ("A1507506B", False),  # A: digit control only; the digit is 2 (letter B)
    ("B12345674", True), ("B1234567D", False),  # B: digit only
    ("P1234567D", True), ("P12345674", False),  # P: letter only
    ("Q1234567D", True), ("S12345674", False), ("N1234567D", True), ("W12345674", False),
    ("C12345674", True), ("C1234567D", True), ("G12345674", True), ("G1234567D", True), ("C12345675", False),  # C, G: digit or letter
    ("E12345674", True), ("E1234567D", False), ("H12345674", True),
])
def test_cif_control_rules(nif, ok):
    assert check_tax_id(nif).valid is ok


def test_normalisation_and_shapes():
    assert normalize_tax_id(" es a-150.750 62 ") == INDITEX and normalize_tax_id("ESA15075062") == INDITEX
    assert check_tax_id("A1507506").kind == "unknown" and not check_tax_id("ZZZZZZZZZ").valid and not check_tax_id("").valid
    assert registration_key("ES", "A15075062") == "ES:A15075062" and registration_key("es", "A15075063") is None
    assert registration_key("ES", "12345678Z") is None and registration_key("ES", "garbage") is None


@pytest.mark.parametrize("nif,kind", [("12345678Z", "dni"), ("12345678A", "dni"), ("X1234567L", "nie"), ("Y1234567X", "nie"), ("Z1234567R", "nie"),
                                      ("K1234567D", "natural_person_nif"), ("L12345674", "natural_person_nif"), ("M1234567D", "natural_person_nif")])
def test_natural_persons_are_recognised(nif, kind):
    c = check_tax_id(nif)
    assert c.kind == kind and c.natural_person
    assert check_tax_id("12345678Z").valid and not check_tax_id("12345678A").valid and check_tax_id("X1234567L").valid  # DNI/NIE letters: 12345678 mod 23, 1234567 mod 23


@pytest.mark.parametrize("nif", ["12345678Z", "12345678A", "X1234567L", "K1234567D", "L12345674", "M1234567D"])
def test_natural_person_is_refused_and_nothing_is_queried_or_stored(client, analyst, inv, nif):
    def boom(req):
        raise AssertionError("a natural-person id must not reach any service")
    use_es(httpx.MockTransport(boom))
    r = post(client, analyst, inv, nif)
    assert r.status_code == 422 and "natural person" in r.text and "companies only" in r.text
    assert ents(client, analyst) == [] and claims(client, analyst, inv) == []
    v = client.get("/api/tax-id/ES/validate", params={"tax_id": nif}, headers=analyst)
    assert v.status_code == 422 and "natural person" in v.text
    assert not any(a["action"] == "ingest_tax_id" for a in client.get(f"/api/investigations/{inv}/audit", headers=analyst).json())


def test_validate_endpoint_is_offline_and_read_only(client, analyst, viewer):
    use_es(httpx.MockTransport(lambda req: (_ for _ in ()).throw(AssertionError("offline only"))))
    r = client.get("/api/tax-id/es/validate", params={"tax_id": "ES A15075062"}, headers=viewer)
    assert r.status_code == 200 and r.json() == {"country": "ES", "tax_id": INDITEX, "kind": "cif", "valid": True, "reason": None}
    r = client.get("/api/tax-id/ES/validate", params={"tax_id": "A15075063"}, headers=viewer).json()
    assert r["valid"] is False and "should be 2" in r["reason"]
    assert client.get("/api/tax-id/ES/validate", params={"tax_id": INDITEX}).status_code == 401
    assert client.get("/api/tax-id/FR/validate", params={"tax_id": INDITEX}, headers=viewer).status_code == 422
    assert ents(client, viewer) == []


@pytest.mark.parametrize("nif", ["E12345674", "J12345674"])
def test_partnerships_are_refused_and_nothing_is_queried_or_stored(client, analyst, inv, nif):
    use_es(httpx.MockTransport(lambda req: (_ for _ in ()).throw(AssertionError("must not reach any service"))))
    r = post(client, analyst, inv, nif)
    assert r.status_code == 422 and "can identify natural persons" in r.text
    assert ents(client, analyst) == [] and claims(client, analyst, inv) == []


# ---- BDNS ----
def test_no_grants_is_missing_and_the_name_stays_unverified(client, analyst, inv):
    r = post(client, analyst, inv, "es a15075062", "Industria de Diseno Textil, S.A.")
    assert r.status_code == 200, r.text
    assert r.json()["grants_found"] == 0 and r.json()["tax_id"] == INDITEX and r.json()["last_record_date"] is None
    assert claims(client, analyst, inv, status="verified") == []  # the checksum proves nothing about the company
    miss = claims(client, analyst, inv, status="missing")
    assert len(miss) == 1 and "No public grants" in miss[0]["text"] and "does not prove that none exist" in miss[0]["text"]
    un = claims(client, analyst, inv, status="unverified")
    assert len(un) == 1 and "Industria de Diseno Textil, S.A." in un[0]["text"] and "does not confirm" in un[0]["text"] and not un[0]["evidence"]
    e = ents(client, analyst)
    assert len(e) == 1 and keys() == ["ES:A15075062"] and e[0]["lei"] is None and e[0]["country"] == "ES"
    assert client.get(f"/api/investigations/{inv}/risks", headers=analyst).json() == []
    assert [a["action"] for a in client.get(f"/api/investigations/{inv}/audit", headers=analyst).json()][-1] == "ingest_tax_id"
    assert client.get(f"/api/investigations/{inv}", headers=analyst).json()["subject_entity_id"] == e[0]["id"]


def test_report_prints_the_source_line_that_the_bdns_terms_ask_for(client, analyst, inv):
    r = post(client, analyst, inv, TELEF, "Telefonica, S.A.").json()
    line = "Origen de los datos: Intervención General de la Administración del Estado"
    assert r["source_attribution"] == line
    rep = client.post(f"/api/investigations/{inv}/reports", headers=analyst).json()
    html = client.get(f"/api/reports/{rep['id']}/html", headers=analyst).text
    assert line in html and f"data date {r['last_record_date']}" in html


def test_bdns_grants_become_verified_claims(client, analyst, inv):
    r = post(client, analyst, inv, TELEF, "Telefonica, S.A.")
    assert r.status_code == 200 and r.json()["grants_found"] == 9 and r.json()["latest_grant_date"] == "2026-11-25"
    assert r.json()["bdns_legal_notice"].endswith("/avisolegal")
    v = {c["text"]: c for c in claims(client, analyst, inv, status="verified")}
    summary = next(t for t in v if t.startswith("BDNS lists 9 public grant(s)"))
    assert "835,796.54" in summary and "2022-01-01 to 2026-11-25" in summary and "currency not stated" in summary
    latest = next(t for t in v if t.startswith("Most recent BDNS grant"))
    assert "2026-11-25" in latest and "11,056.00" in latest and "ESTADO / MINISTERIO DE INDUSTRIA Y TURISMO" in latest
    assert any("by level of government: ESTADO 9." in t for t in v)
    ev = v[summary]["evidence"][0]
    assert ev["reference"].startswith("https://bdns.test/api/concesiones/busqueda?") and "nifCif=A28015865" in ev["reference"]
    assert ev["retrieved_at"] and ev["data_date"].startswith("2026-12-02")
    ex = json.loads(ev["excerpt"])
    assert ex["legal_notice"] == "https://www.infosubvenciones.es/bdnstrans/GE/es/avisolegal" and ex["totalElements"] == 9 and ex["grants"][0]["urlBR"]
    assert not any("No public grants" in c["text"] for c in claims(client, analyst, inv, status="missing"))


def test_bdns_ignores_other_beneficiaries_the_api_returns(client, analyst, inv):
    # CRAFTED: the recorded page with two extra records whose beneficiary is NOT the queried NIF (a natural-person-style id and another company);
    # the real API returns every record when it ignores an unknown filter parameter, so the adapter must keep only the queried NIF
    d = json.loads((REG_FIXTURES / "es_bdns_A28015865.json").read_text(encoding="utf-8"))
    d["content"] += [{**d["content"][0], "beneficiario": "12345678Z PERSONA FISICA DE PRUEBA", "importe": 1}, {**d["content"][0], "beneficiario": "B12345674 OTRA SL"}]
    use_es(es_transport(bdns={TELEF: json.dumps(d)}))
    post(client, analyst, inv, TELEF)
    blob = json.dumps([claims(client, analyst, inv), client.get(f"/api/investigations/{inv}/evidence", headers=analyst).json()], ensure_ascii=False)
    assert "PERSONA FISICA" not in blob and "12345678Z" not in blob and "OTRA SL" not in blob and "835,796.54" in blob


def test_bdns_more_records_than_read_is_stated(client, analyst, inv):
    # CRAFTED: recorded page with totalElements raised to 400 and last=false is not realistic for paging, so only the totals wording is checked
    d = json.loads((REG_FIXTURES / "es_bdns_A28015865.json").read_text(encoding="utf-8"))
    d["totalElements"], d["last"] = 400, True
    use_es(es_transport(bdns={TELEF: json.dumps(d)}))
    post(client, analyst, inv, TELEF)
    assert any("Totals cover only the first 9 of 400 records" in c["text"] for c in claims(client, analyst, inv, status="verified"))


@pytest.mark.parametrize("handler", [
    lambda req: httpx.Response(429, text="slow down"),
    lambda req: httpx.Response(503),
    lambda req: httpx.Response(200, text="not json"),
    lambda req: httpx.Response(200, json={"unexpected": True}),
    lambda req: (_ for _ in ()).throw(httpx.ConnectError("down")),
])
def test_bdns_errors_are_502_and_store_nothing(client, analyst, inv, handler):
    base = es_transport()
    use_es(httpx.MockTransport(lambda req: handler(req) if req.url.path.endswith("/concesiones/busqueda") else base.handle_request(req)))
    assert post(client, analyst, inv, TELEF).status_code == 502
    assert ents(client, analyst) == [] and claims(client, analyst, inv) == []


def test_bdns_request_uses_the_nif_filter_and_a_generic_user_agent(client, analyst, inv):
    seen = []
    base = es_transport()
    def spy(req):
        seen.append(req)
        return base.handle_request(req)
    use_es(httpx.MockTransport(spy))
    post(client, analyst, inv, TELEF)
    bdns = next(r for r in seen if r.url.path.endswith("/concesiones/busqueda"))
    assert bdns.url.params["nifCif"] == TELEF and bdns.url.params["vpd"] == "GE"
    assert all("@" not in r.headers["user-agent"] and "verbatix-corporate-intelligence" in r.headers["user-agent"] for r in seen)


# ---- merge rules, re-ingest, auth ----
def test_reingest_does_not_duplicate(client, analyst, inv):
    post(client, analyst, inv, TELEF, "Telefonica, S.A.")
    n = len(claims(client, analyst, inv))
    r = post(client, analyst, inv, "ES A28015865", "Telefonica, S.A.")
    assert r.json()["new_claims"] == 0 and len(claims(client, analyst, inv)) == n and len(ents(client, analyst)) == 1
    assert all(len(c["evidence"]) == 2 for c in claims(client, analyst, inv, status="verified"))


def gleif_es_transport(registered_as: str):
    """GLEIF record of the real recorded BE-terna entity, edited so jurisdiction, country and registeredAs say Spain and the given number
    (a crafted variant: the recorded GLEIF fixtures hold no Spanish entity)."""
    from tests.conftest import FIXTURES, fixture_transport
    base = fixture_transport()
    def handler(req):
        if req.url.path.endswith("/lei-records/5067006V17V2546PTO87"):
            d = json.loads((FIXTURES / "lei-records__5067006V17V2546PTO87.json").read_text(encoding="utf-8"))
            e = d["data"]["attributes"]["entity"]
            e["jurisdiction"], e["registeredAs"], e["legalAddress"]["country"] = "ES", registered_as, "ES"
            return httpx.Response(200, json=d)
        return base.handle_request(req)
    return httpx.MockTransport(handler)


def use_gleif(t):
    from app.main import app
    from app.routers.gleif import get_gleif_client
    from app.services.gleif import GleifClient
    app.dependency_overrides[get_gleif_client] = lambda: GleifClient(transport=t)


def test_exact_key_match_merges_with_the_gleif_entity(client, analyst, inv):
    use_gleif(gleif_es_transport(INDITEX))
    client.post(f"/api/investigations/{inv}/ingest/gleif", json={"lei": "5067006V17V2546PTO87"}, headers=analyst)
    assert "ES:A15075062" in keys()  # set by GLEIF ingestion: registeredAs is a valid company NIF
    n = len(ents(client, analyst))  # GLEIF ingestion also stores the parent entity
    assert post(client, analyst, inv, INDITEX, "Some other label").status_code == 200
    e = ents(client, analyst)
    child = next(x for x in e if x["lei"] == "5067006V17V2546PTO87")
    assert len(e) == n and child["name"] == "BE-terna Automation AG"  # merged; GLEIF's own name is kept
    assert claims(client, analyst, inv, status="inference") == []


def test_no_exact_key_means_separate_entity_and_inference_claim(client, analyst, inv):
    use_gleif(gleif_es_transport("RM Madrid T 1234"))  # a register number is not the NIF: no key
    client.post(f"/api/investigations/{inv}/ingest/gleif", json={"lei": "5067006V17V2546PTO87"}, headers=analyst)
    n = len(ents(client, analyst))
    post(client, analyst, inv, INDITEX, "BE-terna Automation AG")
    assert len(ents(client, analyst)) == n + 1
    inf = claims(client, analyst, inv, status="inference")
    assert len(inf) == 1 and "similar name" in inf[0]["text"] and "not merged" in inf[0]["text"]


def test_auth_roles_and_input_errors(client, analyst, viewer, inv):
    body = {"country": "ES", "tax_id": INDITEX, "name": "X"}
    assert client.post(f"/api/investigations/{inv}/ingest/tax-id", json=body).status_code == 401
    assert client.post(f"/api/investigations/{inv}/ingest/tax-id", json=body, headers=viewer).status_code == 403
    r = post(client, analyst, inv, INDITEX, country="DE")
    assert r.status_code == 422 and "Supported countries: ES" in r.text
    assert post(client, analyst, inv, "A15075063").status_code == 422  # wrong control character
    assert post(client, analyst, inv, "nonsense").status_code == 422
    assert client.post(f"/api/investigations/{inv}/ingest/tax-id", json={"country": "ES", "tax_id": INDITEX}, headers=analyst).status_code == 422  # name missing
    assert post(client, analyst, 9999, INDITEX).status_code == 404
    assert ents(client, analyst) == []
