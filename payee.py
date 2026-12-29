"""Extrait un bénéficiaire lisible du libellé bancaire (l'API ne renseigne pas toujours creditor/debtor)."""
from __future__ import annotations

import re

_PATTERNS = [
    (r"^CARTE X\d{4} RETRAIT DAB", lambda m: "Retrait DAB"),
    (r"^CARTE X\d{4} TRANSF \d{2}/\d{2} (?P<p>.+)", None),
    (r"^CARTE X\d{4} \d{2}/\d{2} (?P<p>.+)", None),
    (r"^PAIEMENT CARTE DU \d{2}/\d{2}(?: \d{2}:\d{2})? (?P<p>.+)", None),
    (r"\bDE: ?(?P<p>.+?)(?= ID:| MOTIF:| DATE:| REF:|$)", None),
    (r"\bPOUR: ?(?P<p>.+?)(?= REF:| IBAN:| \d{2} \d{2} | CHEZ:|$)", None),
    (r"^(ECHEANCE PRET|PR[EÊ]T OPERATION PRET)", lambda m: "Échéance prêt"),  # comptabilisée / à venir
    (r"^(COTISATION|OPTION|ARRETE|FRAIS|COMMISSION)", lambda m: "Frais bancaires"),
    (r"^CHEQUE", lambda m: "Chèque"),
    (r"^VIR PERM", lambda m: "Virement permanent"),
]

# Noms commerciaux à la place de la raison sociale
ALIASES = {
    "Uber *Eats": "Uber Eats",
    "Uber *One Membership": "Uber One",
}

_CLEAN = [
    r"\s+comptabilis[ée] le .*$",
    r"\s+COMMERCE ELECTRONIQUE.*$",
    r"\s+\d+,\d{2} [A-Z]{3}.*$",        # montant en devise : "10,00 EUR ESPAGNE"
    r"\s+(?=[A-Z]*\d)[A-Z0-9]{8}$",     # identifiant terminal (contient un chiffre)
    r"\*+\d*\*?$",                       # EXEMPLE**0000*
    r"^WL ",                             # préfixe Worldline
]


def extract_payee(label: str | None) -> str | None:
    if not label:
        return None
    label = re.sub(r"\s+", " ", label).strip()
    for pat, fn in _PATTERNS:
        m = re.search(pat, label, flags=re.IGNORECASE)
        if m:
            if fn:
                return fn(m)  # libellé fixe, renvoyé tel quel
            p = m.group("p")
            break
    else:
        p = label[:40]
    for c in _CLEAN:
        p = re.sub(c, "", p, flags=re.IGNORECASE).strip()
    paypal = re.match(r"PAYPAL \*(.+)", p, flags=re.IGNORECASE)
    if paypal:
        p = paypal.group(1)
    p = re.sub(r"^(M\.|MME|MR|MLLE) ", "", p, flags=re.IGNORECASE)
    p = p.title() if p else None
    p = ALIASES.get(p, p)
    return f"{p} (PayPal)" if p and paypal else p
