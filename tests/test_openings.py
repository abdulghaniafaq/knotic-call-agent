"""The opening line: human hook first, AI + recording disclosed in the same breath, short, no invented numbers."""
import itertools
import re

import pytest

from callagent.assistant import call_variables
from callagent.openings import HOOKS, industry_of, opening_line, role_of
from conftest import TUE_11, lead


class Row(dict):
    pass


TITLES = {"ceo": ["CEO", "Founder & MD", "Managing Director", "Owner", "Chairman"],
          "sales": ["Head of Sales", "VP Business Development", "Marketing Manager", "Pre-Sales Lead", "CRM Head"],
          "ops": ["COO", "Head of Operations", "Process Excellence Lead", "Customer Experience Head"],
          "other": ["Analyst", "", "Consultant"]}


@pytest.mark.parametrize("role,title", [(r, t) for r, ts in TITLES.items() for t in ts])
def test_role_detection(role, title):
    assert role_of(title) == role


@pytest.mark.parametrize("company,notes,industry,expected", [
    ("Acme Realty", "", "", "real_estate"), ("Shah Builders", "", "", "real_estate"),
    ("Iyer Homes", "", "", "real_estate"), ("Zeta Logistics", "", "", "general"),
    ("Zeta", "they sell properties in Pune", "", "real_estate"), ("Zeta", "", "Real Estate", "real_estate"),
    ("Mehta Group", "", "Software", "general"),
])
def test_industry_detection(company, notes, industry, expected):
    assert industry_of(Row(company=company, notes=notes, industry=industry)) == expected


@pytest.mark.parametrize("industry,role,mode,first,company", list(itertools.product(
    ["real_estate", "general"], ["ceo", "sales", "ops", "other"], ["warm", "cold", "callback"],
    ["Ravi", ""], ["Acme Realty Pvt Ltd", ""])))
def test_every_opening_is_short_honest_and_clean(industry, role, mode, first, company):
    title = TITLES[role][0]
    comp = company or ("" if industry == "general" else "")
    row = Row(first_name=first, company=comp, title=title, notes="property" if industry == "real_estate" else "",
              industry="")
    s = opening_line(row, mode)
    words = len(s.split())
    assert words <= 52, (words, s)                                  # about 18 seconds at most
    assert "AI assistant" in s and "recorded" in s and "KNOTiC Labs" in s
    # disclosure comes within the first ~30 words, i.e. the first ~10 seconds
    assert len(s[: s.index("AI assistant")].split()) <= 30, s
    assert not re.search(r"\d|%|percent", s), s                    # no statistics we can't back up
    assert "{" not in s and "  " not in s and ", ." not in s
    assert s.startswith(f"Hi {first}," if first else "Hi there,")
    assert s.rstrip().endswith("?")                                 # hands the turn to the person


def test_hooks_never_claim_clients_or_results():
    for h in HOOKS.values():
        assert not re.search(r"our clients|we helped|customers of ours|guarantee|\d", h, re.I), h


def test_dialler_sends_the_opening(cfg, db):
    db.upsert_lead(lead(title="Head of Sales", company="Rao Estates"), TUE_11)
    v = call_variables(db.get_lead("+919876543210"), "warm", cfg, TUE_11)
    assert v["opening_line"].startswith("Hi Ravi, portal leads that wait till morning")
    assert "You'd said a quick call was okay" in v["opening_line"]
    v2 = call_variables(db.get_lead("+919876543210"), "callback", cfg, TUE_11)
    assert "calling back as you asked" in v2["opening_line"]
    assert call_variables(db.get_lead("+919876543210"), "inbound", cfg, TUE_11)["opening_line"] == ""


def test_industry_column_imported():
    from callagent.leads import read_leads
    r = read_leads("First Name,Company,Industry,Phone,consent\nAsha,Zeta,Real Estate,9876543210,yes\n", ["91"])
    assert r.leads[0]["industry"] == "Real Estate"


@pytest.mark.parametrize("raw,spoken", [
    ("Acme Realty Pvt Ltd", "Acme Realty"), ("Acme Realty Pvt. Ltd.", "Acme Realty"),
    ("Rao Estates Private Limited", "Rao Estates"), ("Emaar Properties PJSC", "Emaar Properties PJSC"),
    ("Damac Holding LLC", "Damac Holding"), ("Sobha FZ-LLC", "Sobha"), ("Zeta Co", "Zeta"),
    ("Ltd", "Ltd"), ("", ""), ("Shah Infra, LLP", "Shah Infra"), ("Al Futtaim Est.", "Al Futtaim"),
])
def test_spoken_company(raw, spoken):
    from callagent.openings import spoken_company
    assert spoken_company(raw) == spoken
