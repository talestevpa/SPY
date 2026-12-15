# Teste de carga do Spy

Simula muitas empresas usando o Spy ao mesmo tempo, com o servidor de verdade (uvicorn) e um banco parecido com o de produção.

1. `python3 semear.py dados/spy.db` — cria ~25 mil licitações e 1000 empresas (3 usuários cada) com carteira, contatos,
   documentos, contratos, agenda e chat. Grava as contas em `dados/contas.txt`.
2. `./servidor.sh --workers 2` — sobe o Spy como em produção (ajuste os caminhos no arquivo).
3. `python3 carga.py 1000 90 8090 30` — 1000 empresas, 90 s de uso depois de 30 s para todas entrarem.

`shim/` é um FastAPI mínimo sobre Starlette, usado só quando o pacote fastapi não está instalado na máquina do teste.
O resultado de 15/12/2026 está em `resultado-2026-12-15.txt`.
