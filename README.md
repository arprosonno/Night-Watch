# Night Watch rule engine
Python standard library only. `GET /health`, `POST /decide`.

## Run
    export LLM_API_KEY=your_gemini_key      # Windows PowerShell: $env:LLM_API_KEY="..."
    python app.py
    python test.py Night_Watch_Night_0.json

## Deploy (Render)
1. Push this folder to GitHub.
2. Render > New > Web Service > pick the repo (it uses the Dockerfile).
3. Environment variable: LLM_API_KEY. Run exactly ONE instance (state is in memory).
4. Ping /health every 5 minutes (e.g. UptimeRobot) until 12 Dec 10 PM, so it does not sleep.

Optional: LLM_MODEL, LLM_URL, LLM_EFFORT (any OpenAI-compatible API).

## How it works
- English rules are compiled to JSON by an LLM, cached by text, then evaluated deterministically.
- Per-night ordering with gap timeout, idempotent duplicates, in-memory ledger, holds and freezes.
