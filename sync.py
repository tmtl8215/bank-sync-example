"""Synchronise soldes + transactions des comptes liés dans DuckDB.

Usage :
  python sync.py                  # incrémental (repart 15 jours avant la dernière opération)
  python sync.py --since 2024-01-01
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from datetime import date, datetime, timedelta, timezone

import duckdb

from payee import extract_payee
from eb_client import ROOT, EnableBanking, account_label, load_config, load_session

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    uid VARCHAR PRIMARY KEY, iban VARCHAR, name VARCHAR, currency VARCHAR, updated_at TIMESTAMP
);
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS account_type VARCHAR;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS psu_status VARCHAR;
CREATE TABLE IF NOT EXISTS balances (
    account_uid VARCHAR, snapshot_date DATE, balance_type VARCHAR,
    amount DOUBLE, currency VARCHAR, reference_date DATE,
    PRIMARY KEY (account_uid, snapshot_date, balance_type)
);
CREATE TABLE IF NOT EXISTS transactions (
    tx_key VARCHAR PRIMARY KEY, account_uid VARCHAR, booking_date DATE, value_date DATE,
    amount DOUBLE, currency VARCHAR, status VARCHAR, counterparty VARCHAR, label VARCHAR,
    bank_code VARCHAR, raw JSON, first_seen TIMESTAMP, last_seen TIMESTAMP
);
ALTER TABLE transactions ADD COLUMN IF NOT EXISTS payee VARCHAR;
CREATE TABLE IF NOT EXISTS sync_log (
    run_at TIMESTAMP, account_uid VARCHAR, date_from DATE, n_tx INTEGER, status VARCHAR, message VARCHAR
);
"""

VIEW = """
CREATE OR REPLACE VIEW v_transactions AS
SELECT t.*,
       COALESCE(r.category, CASE WHEN t.amount >= 0 THEN 'Autres revenus' ELSE 'Non catégorisé' END) AS category,
       a.name AS account_name,
       a.account_type,
       date_trunc('month', t.booking_date)::DATE AS month
FROM transactions t
LEFT JOIN accounts a ON a.uid = t.account_uid
LEFT JOIN category_rules r
       ON (CASE WHEN starts_with(r.pattern, '=')   -- "=nom" : bénéficiaire exact
                THEN lower(t.payee) = substr(r.pattern, 2)
                ELSE regexp_matches(lower(coalesce(t.label,'') || ' ' || coalesce(t.counterparty,'') || ' ' || coalesce(t.payee,'')), r.pattern) END)
      AND (r.sign IS NULL OR r.sign = '' OR (r.sign = '+' AND t.amount >= 0) OR (r.sign = '-' AND t.amount < 0))
QUALIFY row_number() OVER (PARTITION BY t.tx_key ORDER BY r.priority NULLS LAST) = 1;
"""


def load_rules(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("CREATE OR REPLACE TABLE category_rules (priority INTEGER, pattern VARCHAR, category VARCHAR, sign VARCHAR)")
    path = ROOT / "categories.csv"
    if not path.exists():
        return
    with path.open(encoding="utf-8") as f:
        rows = [
            (i, r["pattern"].strip().lower(), r["category"].strip(), (r.get("sign") or "").strip())
            for i, r in enumerate(csv.DictReader(f, delimiter=";"))
            if r.get("pattern") and not r["pattern"].startswith("#")
        ]
    if rows:
        con.executemany("INSERT INTO category_rules VALUES (?, ?, ?, ?)", rows)


def refresh_payees(con: duckdb.DuckDBPyConnection) -> None:
    """(Re)calcule le bénéficiaire lisible de toutes les opérations (rapide, et suit les évolutions de payee.py)."""
    rows = con.execute("SELECT tx_key, label, counterparty FROM transactions").fetchall()
    con.execute("CREATE OR REPLACE TEMP TABLE _payee (tx_key VARCHAR, payee VARCHAR)")
    con.executemany("INSERT INTO _payee VALUES (?, ?)",
                    [(k, cp or extract_payee(lbl)) for k, lbl, cp in rows])
    con.execute("UPDATE transactions t SET payee = p.payee FROM _payee p WHERE p.tx_key = t.tx_key")


def normalize_tx(account_uid: str, t: dict) -> dict:
    amt = float(t["transaction_amount"]["amount"])
    if t.get("credit_debit_indicator") == "DBIT":
        amt = -abs(amt)
    else:
        amt = abs(amt)
    label = " ".join(x for x in (t.get("remittance_information") or []) if x).strip()
    party = (t.get("creditor") if amt < 0 else t.get("debtor")) or {}
    booking = t.get("booking_date") or t.get("value_date") or t.get("transaction_date")
    status = t.get("status") or "BOOK"
    ref = t.get("entry_reference") or t.get("transaction_id")
    if not ref:
        ref = hashlib.sha1(f"{booking}|{amt}|{label}|{status}".encode()).hexdigest()
    bank_code = t.get("bank_transaction_code") or {}
    return {
        "tx_key": f"{account_uid}:{ref}",
        "account_uid": account_uid,
        "booking_date": booking,
        "value_date": t.get("value_date"),
        "amount": amt,
        "currency": t["transaction_amount"].get("currency"),
        "status": status,
        "counterparty": party.get("name"),
        "label": label,
        "bank_code": bank_code.get("description") or bank_code.get("code") if isinstance(bank_code, dict) else str(bank_code),
        "raw": json.dumps(t, ensure_ascii=False),
        "payee": party.get("name") or extract_payee(label),
    }


def sync_account(eb, con, acc: dict, since: str | None) -> int:
    uid = acc["uid"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    name, acc_type, psu_status = acc.get("name"), acc.get("type"), None
    try:  # libellé lisible + type (CACC = compte courant, CARD = carte à débit différé...)
        d = eb.account_details(uid)
        name, acc_type, psu_status = account_label(d), d.get("cash_account_type"), d.get("psu_status")
    except Exception as e:
        print(f"  (détails indisponibles pour {uid} : {e})")
    con.execute(
        """INSERT OR REPLACE INTO accounts (uid, iban, name, currency, updated_at, account_type, psu_status)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        [uid, acc.get("iban"), name, acc.get("currency"), now, acc_type, psu_status],
    )
    acc["name"] = name

    for b in eb.balances(uid):
        con.execute(
            "INSERT OR REPLACE INTO balances (account_uid, snapshot_date, balance_type, amount, currency, reference_date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [uid, date.today(), b.get("balance_type") or b.get("name"),
             float(b["balance_amount"]["amount"]), b["balance_amount"].get("currency"),
             b.get("reference_date")],
        )

    if since is None:
        last = con.execute(
            "SELECT max(booking_date) FROM transactions WHERE account_uid = ? AND status = 'BOOK'", [uid]
        ).fetchone()[0]
        since = str((last - timedelta(days=15)) if last else date.today() - timedelta(days=89))

    txs = [normalize_tx(uid, t) for t in eb.transactions(uid, since)]
    # Les opérations en attente changent d'identifiant une fois comptabilisées : on les remplace à chaque synchro
    con.execute("DELETE FROM transactions WHERE account_uid = ? AND status <> 'BOOK'", [uid])
    for t in txs:
        con.execute(
            """INSERT INTO transactions (tx_key, account_uid, booking_date, value_date, amount, currency, status,
                                        counterparty, label, bank_code, raw, first_seen, last_seen, payee)
               VALUES ($tx_key, $account_uid, $booking_date, $value_date, $amount, $currency, $status,
                       $counterparty, $label, $bank_code, $raw, $now, $now, $payee)
               ON CONFLICT (tx_key) DO UPDATE SET
                   booking_date = excluded.booking_date, value_date = excluded.value_date,
                   amount = excluded.amount, status = excluded.status, counterparty = excluded.counterparty,
                   label = excluded.label, bank_code = excluded.bank_code, raw = excluded.raw, payee = excluded.payee,
                   last_seen = excluded.last_seen""",
            {**t, "now": now},
        )
    con.execute("INSERT INTO sync_log (run_at, account_uid, date_from, n_tx, status, message) VALUES (?, ?, ?, ?, 'ok', NULL)",
                [now, uid, since, len(txs)])
    return len(txs)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="date de début AAAA-MM-JJ (sinon incrémental)")
    args = ap.parse_args()

    cfg = load_config()
    session = load_session()
    valid_until = datetime.fromisoformat(session["valid_until"])
    days_left = (valid_until - datetime.now(timezone.utc)).days
    if days_left < 0:
        raise SystemExit("Consentement expiré : relance `python link.py`.")
    if days_left < 10:
        print(f"ATTENTION : consentement expire dans {days_left} jour(s) : pense à relancer link.py.")

    cfg["_db_path"].parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(cfg["_db_path"]))
    con.execute(SCHEMA)
    load_rules(con)
    con.execute(VIEW)

    eb = EnableBanking(cfg)
    errors = 0
    for acc in [a for a in session["accounts"] if a.get("uid")]:
        try:
            n = sync_account(eb, con, acc, args.since)
            print(f"{acc.get('name') or acc['uid']} : {n} opération(s) récupérée(s)")
        except Exception as e:  # on log et on continue avec les autres comptes
            con.execute(
                "INSERT INTO sync_log (run_at, account_uid, date_from, n_tx, status, message) VALUES (now(), ?, NULL, 0, 'error', ?)", [acc["uid"], str(e)[:1000]]
            )
            print(f"ERREUR {acc.get('name') or acc['uid']} : {e}")
            errors += 1
    refresh_payees(con)
    total = con.execute("SELECT count(*) FROM transactions").fetchone()[0]
    solde = con.execute(
        """SELECT sum(amount) FROM (
               SELECT b.amount FROM balances b JOIN accounts a ON a.uid = b.account_uid
               WHERE coalesce(a.account_type, '') <> 'CARD'  -- l'encours carte différée sera débité du compte courant
               QUALIFY row_number() OVER (PARTITION BY account_uid ORDER BY snapshot_date DESC,
                   CASE balance_type WHEN 'CLBD' THEN 1 WHEN 'ITBD' THEN 2 WHEN 'XPCD' THEN 3 ELSE 9 END) = 1)"""
    ).fetchone()[0]
    print(f"Base : {cfg['_db_path']}  ({total} opérations au total)")
    if solde is not None:
        print(f"SOLDE={solde:.2f}")  # lu par l'icône de la zone de notification
    print(f"CONSENTEMENT_JOURS={days_left}")
    con.close()
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
