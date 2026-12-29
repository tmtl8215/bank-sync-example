# Bank sync example

A sanitized extract of a personal tool that copies bank transactions into a local database every day.
It uses the Enable Banking API (PSD2, read access), Python and DuckDB. The full version also has a Streamlit
dashboard and a Windows tray app, which are not included here. Code comments and messages are in French.
All data in this repository is fictional.

```
Enable Banking API -> sync.py -> DuckDB -> categorised SQL view
        ^
     link.py (bank consent, renewed about every 180 days)
```

## How it works

- **Incremental and repeatable:** each run restarts 15 days before the last booked transaction and updates existing
  rows, so running it twice creates no duplicates.
- **Pending transactions:** their identifier changes once they are booked, so they are replaced at each run.
- **Errors:** a failing account is logged and the others still load. The script then exits with an error code.
- **Consent:** a warning appears 10 days before it expires.
- **Categories:** rules live in a CSV file, and the first matching rule wins.
- **Secrets:** the private key, configuration, session and database are excluded from Git. API tokens last one hour.

## Run the tests

They need no bank account and no network.

```
pip install -r requirements.txt
python -m unittest discover tests
```

## Use it

Copy `config.example.json` to `config.json`, add your application ID and private key, then run `python link.py`
and `python sync.py`.
