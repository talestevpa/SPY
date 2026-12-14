#!/usr/bin/env bash
# Instala e liga a API do Radar numa VPS Ubuntu/Debian.
# Uso:  sudo bash instalar.sh
set -euo pipefail
cd "$(dirname "$0")"

if [ "$(id -u)" -ne 0 ]; then
  echo "Rode com sudo: sudo bash instalar.sh"; exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo ">> Instalando o Docker..."
  curl -fsSL https://get.docker.com | sh
fi

if [ ! -f .env ]; then
  echo
  read -rp "Domínio da API (ex.: api.seusite.com.br) — deixe vazio para usar só o IP: " DOMINIO
  read -rp "Nome de usuário do administrador [admin]: " ADMIN_USUARIO
  ADMIN_USUARIO=${ADMIN_USUARIO:-admin}
  ADMIN_SENHA=$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 16)
  SEGREDO=$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 60)
  cp .env.example .env
  sed -i "s|^DOMINIO=.*|DOMINIO=${DOMINIO:-:80}|" .env
  sed -i "s|^ADMIN_USUARIO=.*|ADMIN_USUARIO=${ADMIN_USUARIO}|" .env
  sed -i "s|^ADMIN_SENHA=.*|ADMIN_SENHA=${ADMIN_SENHA}|" .env
  sed -i "s|^RADAR_SEGREDO=.*|RADAR_SEGREDO=${SEGREDO}|" .env
  chmod 600 .env
  NOVA=1
fi

echo ">> Subindo o Spy..."
docker compose up -d --build

source .env
ENDERECO=$([ "${DOMINIO}" = ":80" ] && echo "http://$(curl -fsS https://ifconfig.me 2>/dev/null || hostname -I | awk '{print $1}')" || echo "https://${DOMINIO}")

echo
echo "=============================================="
echo " Spy no ar!"
echo " Site:  ${ENDERECO}"
echo " (documentação técnica da API em ${ENDERECO}/docs)"
if [ "${NOVA:-0}" = 1 ]; then
  echo " Usuário: ${ADMIN_USUARIO}"
  echo " Senha:   ${ADMIN_SENHA}"
  echo " (guarde essa senha; ela também fica no arquivo .env)"
fi
echo " A primeira coleta no PNCP já começou e leva alguns minutos."
echo "=============================================="
