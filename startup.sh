#!/bin/sh
# Azure App Service startup command:  bash startup.sh
# 1) Pre-flight check: results appear in the Log stream. A problem is reported but does not block startup;
#    unsafe settings still stop the app itself (see app/main.py).
python scripts/check_config.py || echo "CONFIG CHECK FOUND PROBLEMS - see the lines above"
# 2) Only the App Service front end can reach the app, so trust the client IP it reports (login throttling).
#    Set via the environment (uvicorn reads it) so no bare * ever sits on a command line.
export FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-*}"
# 3) One worker on purpose: SQLite, login throttling and the page cache live in this one process.
exec python -m uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1 --proxy-headers
