"""Liaison (une fois tous les ~180 jours) : autorise l'accès à tes comptes bancaires.

Usage : python link.py
"""
from __future__ import annotations

import json
import unicodedata
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

from eb_client import SESSION_PATH, EnableBanking, account_label, load_config


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def pick_aspsp(eb: EnableBanking, cfg: dict) -> dict:
    country = cfg.get("country", "FR")
    wanted = _norm(cfg["aspsp_name"])
    banks = eb.aspsps(country)
    exact = [b for b in banks if _norm(b["name"]) == wanted]
    if exact:
        return exact[0]
    candidates = [b for b in banks if wanted in _norm(b["name"])]
    if not candidates:
        raise SystemExit(f"Aucune banque correspondant à '{cfg.get('aspsp_name')}' en {country}.")
    print("Plusieurs banques correspondent :")
    for i, b in enumerate(candidates):
        print(f"  [{i}] {b['name']}  (types : {', '.join(b.get('psu_types', []))})")
    idx = int(input("Numéro à utiliser : ").strip())
    return candidates[idx]


def main() -> None:
    cfg = load_config()
    eb = EnableBanking(cfg)

    aspsp = pick_aspsp(eb, cfg)
    print(f"Banque : {aspsp['name']} ({aspsp['country']})")

    # Durée de consentement : le max autorisé par la banque, plafonné à 180 jours
    max_sec = aspsp.get("maximum_consent_validity") or 180 * 86400
    validity = min(timedelta(seconds=max_sec), timedelta(days=180)) - timedelta(minutes=5)
    valid_until = (datetime.now(timezone.utc) + validity).isoformat()

    state = str(uuid.uuid4())
    auth = eb.start_auth(aspsp, cfg["redirect_url"], valid_until, state)

    print("\n1. Une page va s'ouvrir : connecte-toi à ta banque et valide.")
    print("2. Tu seras redirigé vers ton redirect_url (la page peut afficher une erreur, c'est normal).")
    print("3. Copie l'URL COMPLÈTE de la barre d'adresse et colle-la ici.\n")
    print(auth["url"], "\n")
    webbrowser.open(auth["url"])

    redirected = input("URL de redirection : ").strip()
    qs = parse_qs(urlparse(redirected).query)
    if "error" in qs:
        raise SystemExit(f"Autorisation refusée : {qs}")
    if qs.get("state", [state])[0] != state:
        raise SystemExit("Le paramètre 'state' ne correspond pas, recommence.")
    code = qs["code"][0]

    session = eb.create_session(code)
    accounts = [
        {
            "uid": a["uid"],
            "iban": (a.get("account_id") or {}).get("iban"),
            "name": a.get("name") or a.get("product") or "",
            "currency": a.get("currency"),
        }
        for a in session.get("accounts", [])
        if a.get("uid")  # certains comptes remontent sans identifiant : inaccessibles via l'API
    ]
    SESSION_PATH.write_text(
        json.dumps(
            {
                "session_id": session["session_id"],
                "aspsp": aspsp["name"],
                "valid_until": valid_until,
                "linked_at": datetime.now(timezone.utc).isoformat(),
                "accounts": accounts,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"\nOK : {len(accounts)} compte(s) lié(s), consentement valable jusqu'au {valid_until[:10]}.")
    for a in accounts:
        try:
            d = eb.account_details(a["uid"])
            a["name"], a["type"] = account_label(d), d.get("cash_account_type")
        except Exception:
            pass
        print(f"  - {a['name']}  {a['iban'] or ''}")
    SESSION_PATH.write_text(json.dumps({**json.loads(SESSION_PATH.read_text(encoding="utf-8")), "accounts": accounts},
                                       indent=2, ensure_ascii=False), encoding="utf-8")
    print("\nLance maintenant : python sync.py --since 2020-01-01")


if __name__ == "__main__":
    main()
