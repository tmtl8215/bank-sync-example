"""Client minimal pour l'API Enable Banking (mode restreint, usage perso)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import jwt
import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
SESSION_PATH = ROOT / "session.json"
API_BASE = os.environ.get("EB_API_BASE", "https://api.enablebanking.com")


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(
            "config.json introuvable : copie config.example.json en config.json et remplis-le."
        )
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    key_path = Path(cfg["private_key_path"])
    if not key_path.is_absolute():
        key_path = ROOT / key_path
    cfg["_private_key"] = key_path.read_text(encoding="utf-8")
    db = Path(cfg.get("db_path", "data/banque.duckdb"))
    cfg["_db_path"] = db if db.is_absolute() else ROOT / db
    return cfg


class EnableBanking:
    def __init__(self, cfg: dict):
        self.app_id = cfg["application_id"]
        self.private_key = cfg["_private_key"]
        self.http = requests.Session()
        self._token: str | None = None
        self._token_exp = 0

    def _auth_header(self) -> dict:
        now = int(time.time())
        if not self._token or now > self._token_exp - 60:
            self._token_exp = now + 3600
            self._token = jwt.encode(
                {
                    "iss": "enablebanking.com",
                    "aud": "api.enablebanking.com",
                    "iat": now,
                    "exp": self._token_exp,
                },
                self.private_key,
                algorithm="RS256",
                headers={"kid": self.app_id},
            )
        return {"Authorization": f"Bearer {self._token}"}

    def _request(self, method: str, path: str, **kw) -> dict:
        r = self.http.request(
            method, f"{API_BASE}{path}", headers=self._auth_header(), timeout=60, **kw
        )
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {path} -> HTTP {r.status_code} : {r.text[:500]}")
        return r.json()

    # --- Endpoints -------------------------------------------------------
    def application(self) -> dict:
        return self._request("GET", "/application")

    def aspsps(self, country: str) -> list[dict]:
        return self._request("GET", "/aspsps", params={"country": country})["aspsps"]

    def start_auth(self, aspsp: dict, redirect_url: str, valid_until: str, state: str) -> dict:
        body = {
            "access": {"valid_until": valid_until},
            "aspsp": {"name": aspsp["name"], "country": aspsp["country"]},
            "state": state,
            "redirect_url": redirect_url,
            "psu_type": "personal",
        }
        return self._request("POST", "/auth", json=body)

    def create_session(self, code: str) -> dict:
        return self._request("POST", "/sessions", json={"code": code})

    def get_session(self, session_id: str) -> dict:
        return self._request("GET", f"/sessions/{session_id}")

    def account_details(self, account_uid: str) -> dict:
        return self._request("GET", f"/accounts/{account_uid}/details")

    def balances(self, account_uid: str) -> list[dict]:
        return self._request("GET", f"/accounts/{account_uid}/balances").get("balances", [])

    def transactions(self, account_uid: str, date_from: str | None = None):
        """Itère sur toutes les transactions (gère la pagination continuation_key)."""
        params: dict = {}
        if date_from:
            params["date_from"] = date_from
        while True:
            page = self._request("GET", f"/accounts/{account_uid}/transactions", params=params)
            yield from page.get("transactions", [])
            key = page.get("continuation_key")
            if not key:
                break
            params["continuation_key"] = key


def account_label(d: dict) -> str:
    """Nom lisible : 'Compte Bancaire •1234', 'CB Visa •5678 (différé)'..."""
    ids = d.get("account_id") or {}
    num = ids.get("iban") or (ids.get("other") or {}).get("identification") or ""
    last4 = num[-4:] if num else ""
    details = (d.get("details") or d.get("product") or d.get("name") or "Compte").strip()
    if d.get("cash_account_type") == "CARD":
        kind = details.split(" numéro")[0].split(" numero")[0]
        diff = " (différé)" if "différé" in details.lower() or "differe" in details.lower() else ""
        return f"{kind} •{last4}{diff}"
    return f"{details} •{last4}" if last4 else details


def load_session() -> dict:
    if not SESSION_PATH.exists():
        raise SystemExit("Aucune session : lance d'abord `python link.py`.")
    return json.loads(SESSION_PATH.read_text(encoding="utf-8"))
