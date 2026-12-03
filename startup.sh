#!/bin/sh
# Container / Azure App Service startup command:  bash startup.sh  (or sh startup.sh)
# 1) Pre-flight check. Problems are printed to the log but don't stop the app, so you can still read them.
python scripts/check_config.py || echo "CONFIG CHECK FOUND PROBLEMS - see the lines above"
# 2) One worker on purpose: the database is a single SQLite file and the login throttle lives in memory.
#    No --proxy-headers: the app reads the client IP itself from the header the platform sets
#    (see app/guard.py), so it can't be faked by sending X-Forwarded-For.
exec python -m uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1
