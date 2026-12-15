#!/bin/sh
# sobe o Spy como em produção (1 processo uvicorn), com o banco do teste
cd /home/claude/spy
export PYTHONPATH=/home/claude/loadtest/shim RADAR_DB=/home/claude/loadtest/dados/spy.db ADMIN_SENHA=senha12345 \
  RADAR_SEGREDO=segredo-de-teste-0123456789abcdef COLETA_AUTOMATICA=0 SITE_URL=https://spy.local
exec python3 -m uvicorn radar.main:app --host 127.0.0.1 --port 8090 --log-level warning --no-access-log "$@"
