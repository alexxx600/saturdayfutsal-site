# Saturday Futsal Stats Importer MVP

Local, read-only Streamlit dry-run importer. It does not publish, rename players, create players, or modify PocketBase.

## Windows startup

```powershell
cd "C:\Users\Admin\Saturday Futsal website\saturdayfutsal-site\importer"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m streamlit run app.py --server.address 127.0.0.1
```

The app binds to localhost only. The fixture can be loaded from `fixtures/2026-10-24.json`.

## Configuration

The default public API URL is read-only. Override it with `SATURDAY_FUTSAL_PB_URL` if needed. No credentials are accepted or stored by this MVP.
