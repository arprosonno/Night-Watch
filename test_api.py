# Minimal manual smoke-test checklist (run server, then use /docs)
# 1. GET /health -> {"status": "ok"}
# 2. POST SESSION_START with config.accounts and config.rules
# 3. POST a TRANSFER using the same session_id
# 4. Repeat the same seq/payload and verify the cached response is returned
