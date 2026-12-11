"""Read a lead CSV (our template or an Apollo export) into clean lead dicts."""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

from .phone import PhoneError, normalise

# accepted header names (lower-cased, spaces/underscores removed) -> our field
HEADER_MAP = {
    "firstname": "first_name", "first": "first_name",
    "lastname": "last_name", "last": "last_name", "surname": "last_name",
    "name": "full_name", "fullname": "full_name", "contactname": "full_name",
    "company": "company", "companyname": "company", "organization": "company", "organisation": "company",
    "account": "company", "accountname": "company",
    "title": "title", "jobtitle": "title", "designation": "title", "role": "title",
    "email": "email", "emailaddress": "email", "workemail": "email",
    "phone": "phone", "phonenumber": "phone", "mobile": "phone", "mobilephone": "phone",
    "mobilenumber": "phone", "directphone": "phone", "workdirectphone": "phone",
    "corporatephone": "phone_alt", "companyphone": "phone_alt", "otherphone": "phone_alt",
    "homephone": "phone_alt",
    "consent": "consent", "consenttocall": "consent", "optin": "consent", "agreedtocall": "consent",
    "consentsource": "consent_source", "optinsource": "consent_source",
    "ncprchecked": "ncpr_checked", "dndchecked": "ncpr_checked",
    "notes": "notes", "note": "notes", "context": "notes",
    "industry": "industry", "sector": "industry", "vertical": "industry",
}

YES = {"yes", "y", "true", "1", "agreed", "opted in", "opt-in", "optin"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass
class ImportResult:
    leads: list[dict] = field(default_factory=list)
    rejected: list[tuple[int, str, str]] = field(default_factory=list)   # (row number, name, reason)
    duplicates: list[tuple[int, str]] = field(default_factory=list)


def _key(h: str) -> str:
    return re.sub(r"[\s_\-\.]", "", (h or "").strip().lower())


def _clean(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def read_leads(text: str, allowed_cc: list[str]) -> ImportResult:
    res = ImportResult()
    text = text.lstrip("﻿")
    if not text.strip():
        return res
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        return res
    mapping = {}
    for h in reader.fieldnames:
        f = HEADER_MAP.get(_key(h))
        if f and f not in mapping.values():
            mapping[h] = f
    if "phone" not in mapping.values() and "phone_alt" not in mapping.values():
        res.rejected.append((1, "", "no phone column found (expected Phone, Mobile or Mobile Phone)"))
        return res

    seen = set()
    for i, row in enumerate(reader, start=2):
        if row is None or not any(_clean(v) for v in row.values() if isinstance(v, str)):
            continue
        r = {f: _clean(row.get(h)) for h, f in mapping.items()}
        if r.get("full_name") and not r.get("first_name"):
            parts = r["full_name"].split(" ", 1)
            r["first_name"] = parts[0]
            r.setdefault("last_name", parts[1] if len(parts) > 1 else "")
            if not r.get("last_name") and len(parts) > 1:
                r["last_name"] = parts[1]
        name = f"{r.get('first_name', '')} {r.get('last_name', '')}".strip() or r.get("company", "")
        phone = None
        reason = "no phone number"
        for src in ("phone", "phone_alt"):
            if r.get(src):
                try:
                    phone = normalise(r[src], allowed_cc)
                    break
                except PhoneError as e:
                    reason = f"bad phone {r[src]!r}: {e}"
        if not phone:
            res.rejected.append((i, name, reason))
            continue
        if phone in seen:
            res.duplicates.append((i, phone))
            continue
        seen.add(phone)
        email = r.get("email", "").lower()
        if email and not EMAIL_RE.match(email):
            email = ""
        res.leads.append({
            "phone": phone,
            "first_name": r.get("first_name", "")[:60],
            "last_name": r.get("last_name", "")[:60],
            "company": r.get("company", "")[:120],
            "title": r.get("title", "")[:120],
            "email": email,
            "consent": "yes" if r.get("consent", "").lower() in YES else "no",
            "consent_source": r.get("consent_source", "")[:200],
            "ncpr_checked": "yes" if r.get("ncpr_checked", "").lower() in YES else "no",
            "notes": r.get("notes", "")[:500],
            "industry": r.get("industry", "")[:80],
        })
    return res
