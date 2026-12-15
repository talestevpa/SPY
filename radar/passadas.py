"""Licitações passadas: pesquisa no PNCP das contratações já encerradas, com o resultado (quem venceu e por quanto)."""
import logging
import re
import urllib.parse

from . import acompanhamento, config, pncp
from .db import Banco

log = logging.getLogger("radar.passadas")

BUSCA = "https://pncp.gov.br/api/search/"
ESFERAS = {"federal": "F", "estadual": "E", "municipal": "M", "distrital": "D"}


def _buscar(url: str):
    return pncp._get_json(url, tentativas=2)


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def converter(i: dict) -> dict:
    controle = i.get("numero_controle_pncp")
    cnpj, ano, seq = i.get("orgao_cnpj"), i.get("ano"), i.get("numero_sequencial")
    return {"id": controle, "titulo": i.get("title"), "objeto": " ".join(str(i.get("description") or "").split()),
            "orgao": i.get("orgao_nome"), "unidade": i.get("unidade_nome"), "municipio": i.get("municipio_nome"), "uf": i.get("uf"),
            "esfera": i.get("esfera_nome"), "modalidade": i.get("modalidade_licitacao_nome"), "situacao": i.get("situacao_nome"),
            "srp": bool(i.get("srp")), "cancelado": bool(i.get("cancelado")),
            "data_publicacao": str(i.get("data_publicacao_pncp") or "")[:16] or None,
            "data_sessao": str(i.get("data_fim_recebimento_propostas") or "")[:16] or None,
            "valor_estimado": _num(i.get("valor_total_estimado")), "valor_homologado": _num(i.get("valor_total_homologado")),
            "tem_resultado": bool(i.get("tem_resultado")), "tem_ata": bool(i.get("tem_ata_registro_preco")),
            "link": f"https://pncp.gov.br/app/editais/{cnpj}/{ano}/{seq}" if cnpj and ano and seq else None}


def pesquisar(q: str, uf: str | None = None, esfera: str | None = None, pagina: int = 1, buscar=None) -> dict:
    buscar = buscar or _buscar
    params = {"q": q, "tipos_documento": "edital", "ordenacao": "-data", "pagina": max(1, pagina), "tam_pagina": 20,
              "status": "encerradas"}
    if uf:
        params["ufs"] = uf.upper()
    if esfera in ESFERAS:
        params["esferas"] = ESFERAS[esfera]
    dados = buscar(BUSCA + "?" + urllib.parse.urlencode(params)) or {}
    itens = [converter(i) for i in dados.get("items") or [] if i.get("numero_controle_pncp")]
    if uf:   # garante o filtro mesmo se o PNCP ignorar o parâmetro
        itens = [i for i in itens if (i["uf"] or "").upper() == uf.upper()]
    return {"total": dados.get("total") or len(itens), "pagina": pagina, "itens": itens}


def resultado(banco: Banco, controle: str, buscar=None) -> dict:
    """Itens e vencedores de uma licitação encerrada (direto do PNCP)."""
    buscar = buscar or _buscar
    if not re.fullmatch(r"\d{14}-\d+-\d+/\d{4}", controle or ""):
        raise ValueError("Número da licitação inválido")
    f = acompanhamento.foto({"id": controle}, buscar)
    itens = []
    for n, it in f["itens"].items():
        res = f["resultados"].get(n) or []
        itens.append({"numero": n, "descricao": it["descricao"], "situacao": it["situacao"],
                      "vencedor": res[0]["nome"] if res else None, "cnpj": res[0]["cnpj"] if res else None,
                      "valor_unitario": res[0]["valor"] if res else None, "quantidade": res[0]["quantidade"] if res else None,
                      "outros": max(0, len(res) - 1)})
    return {"situacao": f["situacao"], "valor_homologado": f["valor_homologado"], "documentos": f["arquivos"][:30],
            "itens": itens[:200]}


def importar(banco: Banco, controle: str, buscar=None) -> dict:
    """Traz a licitação do PNCP para o Spy (para salvar/acompanhar uma que já passou)."""
    buscar = buscar or _buscar
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM licitacoes WHERE id=?", (controle,)).fetchone()
    if r:
        return dict(r)
    base = acompanhamento._base({"id": controle})
    if not base:
        raise ValueError("Número da licitação inválido")
    c = buscar(base)
    if not c or not c.get("numeroControlePNCP"):
        raise LookupError("Licitação não encontrada no PNCP")
    reg = pncp.converter(c)
    pncp.salvar(banco, [reg])
    with banco.conexao() as con:
        return dict(con.execute("SELECT * FROM licitacoes WHERE id=?", (controle,)).fetchone())
