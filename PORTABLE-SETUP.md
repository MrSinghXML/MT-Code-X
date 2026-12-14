# MT-Code-X portable Windows package

## Start

1. Extract the ZIP to a folder you can write to, such as Documents or Desktop.
2. Double-click `start.bat`.
3. On first launch, the setup checks for Python 3.10 or newer. If missing, it installs Python 3.14.11 for the current Windows user from python.org, creates a local `.venv`, and installs `requirements.txt` (Flask, Flask-CORS, pandas, and openpyxl).
4. The launcher starts the local backend and opens `dashboard.html`. Keep the launcher window open while using the dashboard.

Python and dependencies need an internet connection only when first installed, or when `requirements.txt` changes. The setup does not require administrator access for the Python install.

## Separate requirement

MTQuant desktop and its configured MCP connection are separate software and are not bundled in this ZIP. They must be installed and signed in on a PC for dashboard operations that call MTQuant. The dashboard can still open without MTQuant, but those connected operations will not be available.

Local Build Basket history and user settings are stored under `basket_data` and `report_runs`. Keep those folders if you want to retain saved data when moving the project to another PC.
