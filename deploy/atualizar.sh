#!/bin/sh
# Atualização automática do Spy: confere o GitHub e, se houver versão nova, instala.
# Roda pelo cron a cada 5 minutos. O .env e os dados (volume do Docker) não são tocados.
set -e
PASTA=/root/radar-api
LOG=/root/spy-atualizar.log
export GIT_SSH_COMMAND="ssh -i /root/.ssh/spy_deploy -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
GIT="git --git-dir=/root/spy.git --work-tree=$PASTA"
$GIT fetch -q origin main
ANTES=$($GIT rev-parse -q --verify HEAD 2>/dev/null || echo nenhuma)
NOVA=$($GIT rev-parse origin/main)
[ "$ANTES" = "$NOVA" ] && exit 0
echo "$(date '+%d/%m/%Y %H:%M') nova versão $NOVA (antes $ANTES)" >> "$LOG"
$GIT checkout -q -f -B main origin/main
cd "$PASTA"
if docker compose up -d --build >> "$LOG" 2>&1; then
  # aplica mudanças do Caddyfile sem derrubar o site (se houver erro no arquivo, o Caddy mantém o anterior)
  docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile >> "$LOG" 2>&1 || \
    echo "$(date '+%d/%m/%Y %H:%M') aviso: Caddyfile não recarregado (o anterior continua valendo)" >> "$LOG"
  echo "$(date '+%d/%m/%Y %H:%M') atualizado com sucesso" >> "$LOG"
else
  echo "$(date '+%d/%m/%Y %H:%M') ERRO ao reconstruir; o Spy anterior continua no ar se possível" >> "$LOG"
fi
