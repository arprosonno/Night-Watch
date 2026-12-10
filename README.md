# Night Watch – AI Fraud Detection Rule Engine

A compact Python/FastAPI starter project based on the two supplied PDFs:
- `Night_Watch_Problem_Statement.pdf`
- `Night_Watch_Rule_Language.pdf`

## Run with very few commands

1. Extract this ZIP.
2. Open the extracted `Night_Watch_Project` folder in VS Code.
3. Open Terminal in VS Code and run:

```bash
python -m pip install -r requirements.txt
python -m uvicorn main:app --reload
```

4. Open `http://127.0.0.1:8000/docs` to test the API.
5. Health check: `http://127.0.0.1:8000/health`

## API
- `GET /health` returns `{"status":"ok"}`.
- `POST /decide` accepts one JSON event.

## Important honesty note
This is a working starter/MVP, not a guaranteed full-score contest submission. The official specification requires exact natural-language rule compilation, all keyword-table features, precise event reordering with the configured gap timeout, and full concurrency-safe accounting. This compact implementation supports a useful subset of rules/features and basic session/ledger behavior, but does **not** yet implement the complete official rule grammar, every feature, or the 1500 ms out-of-order event buffer. The PDF also references a separate `Night_Watch_Night_0.json` practice file and Participant Guidelines, which were not among the two uploaded PDFs.

Do not submit it as fully compliant without completing and testing those missing pieces against the official practice JSON and hidden-style test cases.

## Project structure
- `main.py` – app entry point
- `app/main.py` – API, state, rule parsing/evaluation and ledger logic
- `requirements.txt` – dependencies
- `tests/test_api.py` – simple smoke-test instructions

## Example test
Send a `POST` request to `/decide` with a `SESSION_START` event first. See the Problem Statement PDF §7.7 for the required `config` structure. Then send money events with the same `session_id`.
