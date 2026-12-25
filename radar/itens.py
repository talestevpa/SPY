"""Itens das licitações do PNCP, resultados (quem venceu e por quanto), histórico de preços e concorrentes."""
import logging
import re
import statistics
import time
from datetime import datetime, timedelta

from . import pncp
from .db import Banco

log = logging.getLogger("radar.itens")

POR_PAGINA = 100


def _lista(resp, *chaves) -> list:
    """O PNCP às vezes devolve a lista pura, às vezes dentro de um objeto."""
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        for k in chaves + ("data", "content", "itens", "resultados"):
            if isinstance(resp.get(k), list):
                return resp[k]
    return []


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _base(lic: dict) -> str | None:
    if lic.get("fonte") != "pncp" or not (lic.get("orgao_cnpj") and lic.get("ano") and lic.get("sequencial")):
        return None
    return f"{pncp.config.PNCP_API}/v1/orgaos/{lic['orgao_cnpj']}/compras/{lic['ano']}/{lic['sequencial']}/itens"


def baixar_itens(lic: dict, buscar=None) -> list[dict]:
    buscar = buscar or pncp._get_json
    base = _base(lic)
    if not base:
        return []
    saida, pagina = [], 1
    while pagina <= 20:
        lista = _lista(pncp.get_compra(lic["orgao_cnpj"], lic["ano"], lic["sequencial"],
                                       f"/itens?pagina={pagina}&tamanhoPagina={POR_PAGINA}", tentativas=2, buscar=buscar))
        for i in lista:
            desc = " ".join(str(i.get("descricao") or "").split())
            if not desc or i.get("numeroItem") is None:
                continue
            saida.append({"licitacao_id": lic["id"], "numero": int(i["numeroItem"]), "descricao": desc[:1000],
                          "quantidade": _num(i.get("quantidade")), "unidade": (i.get("unidadeMedida") or "")[:40] or None,
                          "valor_unitario": _num(i.get("valorUnitarioEstimado")), "valor_total": _num(i.get("valorTotal")),
                          "tipo": i.get("materialOuServicoNome") or ({"M": "Material", "S": "Serviço"}.get(i.get("materialOuServico"))),
                          "situacao": i.get("situacaoCompraItemNome"), "tem_resultado": 1 if i.get("temResultado") else 0})
        if len(lista) < POR_PAGINA:
            break
        pagina += 1
    return saida


def gravar_itens(banco: Banco, lic_id: str, itens: list[dict]):
    with banco.escrita() as con:
        con.execute("DELETE FROM itens WHERE licitacao_id=?", (lic_id,))
        con.executemany("INSERT INTO itens (licitacao_id, numero, descricao, quantidade, unidade, valor_unitario, valor_total, tipo, "
                        "situacao, tem_resultado) VALUES (:licitacao_id, :numero, :descricao, :quantidade, :unidade, :valor_unitario, "
                        ":valor_total, :tipo, :situacao, :tem_resultado)", itens)
        con.execute("UPDATE licitacoes SET itens_ok=datetime('now') WHERE id=?", (lic_id,))


def itens_de(banco: Banco, lic: dict, buscar=None) -> list[dict]:
    """Itens da licitação: do banco ou, se ainda não baixados, direto do PNCP."""
    if not lic.get("itens_ok") and _base(lic):
        gravar_itens(banco, lic["id"], baixar_itens(lic, buscar))
    with banco.conexao() as con:
        return [dict(r) for r in con.execute("SELECT * FROM itens WHERE licitacao_id=? ORDER BY numero", (lic["id"],))]


def baixar_resultados(lic: dict, item: dict, buscar=None) -> list[dict]:
    buscar = buscar or pncp._get_json
    base = _base(lic)
    if not base:
        return []
    saida = []
    try:
        resp = pncp.get_compra(lic["orgao_cnpj"], lic["ano"], lic["sequencial"], f"/itens/{item['numero']}/resultados",
                               tentativas=2, buscar=buscar)
    except pncp.SemDados:
        return []
    for r in _lista(resp, "listaResultados"):
        if r.get("dataCancelamento") or r.get("situacaoCompraItemResultadoId") in (2, "2"):
            continue  # resultado cancelado
        saida.append({"licitacao_id": lic["id"], "numero_item": item["numero"], "sequencial": int(r.get("sequencialResultado") or 1),
                      "descricao": item["descricao"], "unidade": item.get("unidade"), "quantidade": _num(r.get("quantidadeHomologada")),
                      "valor_unitario": _num(r.get("valorUnitarioHomologado")), "valor_estimado": item.get("valor_unitario"),
                      "desconto": _num(r.get("percentualDesconto")),
                      "fornecedor_cnpj": re.sub(r"\D", "", str(r.get("niFornecedor") or "")) or None,
                      "fornecedor_nome": (r.get("nomeRazaoSocialFornecedor") or "").strip() or None,
                      "porte": r.get("porteFornecedorNome"), "data": str(r.get("dataResultado") or "")[:10] or None,
                      "orgao_nome": lic.get("orgao_nome"), "uf": lic.get("uf"), "municipio": lic.get("municipio"),
                      "segmento": lic.get("segmento") if isinstance(lic.get("segmento"), str) else None,
                      "link": lic.get("link_pncp")})
    return [x for x in saida if x["valor_unitario"] is not None]


def gravar_resultados(banco: Banco, res: list[dict]):
    if not res:
        return
    with banco.escrita() as con:
        con.executemany("INSERT OR REPLACE INTO resultados (licitacao_id, numero_item, sequencial, descricao, unidade, quantidade, "
                        "valor_unitario, valor_estimado, desconto, fornecedor_cnpj, fornecedor_nome, porte, data, orgao_nome, uf, "
                        "municipio, segmento, link) VALUES (:licitacao_id, :numero_item, :sequencial, :descricao, :unidade, :quantidade, "
                        ":valor_unitario, :valor_estimado, :desconto, :fornecedor_cnpj, :fornecedor_nome, :porte, :data, :orgao_nome, "
                        ":uf, :municipio, :segmento, :link)", res)


# ---------------------------------------------------------------- tarefas de fundo


def tentou(banco: Banco, lic_id: str, coluna: str):
    """Anota a tentativa, para uma licitação sem resposta não ficar sempre na frente das outras."""
    with banco.escrita() as con:
        con.execute(f"UPDATE licitacoes SET {coluna}=datetime('now') WHERE id=?", (lic_id,))


def enriquecer_itens(banco: Banco, limite: int = 500, pausa: float = 0.3, buscar=None) -> dict:
    """Baixa os itens das licitações abertas do PNCP (primeiro as do funil, depois as que abrem antes)."""
    with banco.conexao() as con:
        lics = [dict(r) for r in con.execute(
            "SELECT l.* FROM licitacoes l WHERE l.fonte='pncp' AND l.itens_ok IS NULL AND (l.itens_tentado IS NULL OR l.itens_tentado < datetime('now','-6 hours')) AND l.data_sessao >= datetime('now','-3 hours') "
            "ORDER BY (l.id IN (SELECT licitacao_id FROM salvos)) DESC, l.data_sessao LIMIT ?", (limite,))]
    feitas = erros = seguidos = sem = 0
    for lic in lics:
        try:
            gravar_itens(banco, lic["id"], baixar_itens(lic, buscar))
            feitas += 1
            seguidos = 0
        except pncp.SemDados:
            sem += 1   # o órgão ainda não publicou os itens: não é falha do PNCP, tenta de novo mais tarde
            tentou(banco, lic["id"], "itens_tentado")
        except Exception as e:
            erros += 1
            seguidos += 1
            log.info("Itens de %s não baixados: %s", lic["id"], e)
            tentou(banco, lic["id"], "itens_tentado")
            if seguidos >= 10:
                break
        if pausa:
            time.sleep(pausa)
    if lics:
        log.info("Itens: %s baixados, %s sem itens publicados, %s com erro", feitas, sem, erros)
    return {"itens_baixados": feitas, "sem_itens": sem, "erros": erros}


def enriquecer_resultados(banco: Banco, limite: int = 300, pausa: float = 0.3, buscar=None) -> dict:
    """Depois da abertura, busca quem venceu cada item. Avisa quem tem a licitação no funil."""
    from . import avisos
    with banco.conexao() as con:
        lics = [dict(r) for r in con.execute(
            "SELECT l.* FROM licitacoes l WHERE l.fonte='pncp' AND l.resultados_ok IS NULL "
            "AND (l.resultados_tentado IS NULL OR l.resultados_tentado < datetime('now','-12 hours')) "
            "AND l.data_sessao < datetime('now','-1 day') AND l.data_sessao > datetime('now','-120 days') "
            "ORDER BY (l.id IN (SELECT licitacao_id FROM salvos)) DESC, l.data_sessao DESC LIMIT ?", (limite,))]
    feitas = com_resultado = erros = seguidos = 0
    for lic in lics:
        tentou(banco, lic["id"], "resultados_tentado")   # sem resultado ainda: volta para a fila daqui a 12 horas
        try:
            itens = baixar_itens(lic, buscar)
            gravar_itens(banco, lic["id"], itens)
            res = []
            for it in [i for i in itens if i["tem_resultado"]][:60]:
                res += baixar_resultados(lic, it, buscar)
                if pausa:
                    time.sleep(pausa / 3)
            gravar_resultados(banco, res)
            antigo = (lic.get("data_sessao") or "") < (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
            if res or antigo:
                with banco.escrita() as con:
                    con.execute("UPDATE licitacoes SET resultados_ok=datetime('now') WHERE id=?", (lic["id"],))
            if res:
                com_resultado += 1
                _avisar_resultado(banco, lic, res, avisos)
            feitas += 1
            seguidos = 0
        except Exception as e:
            erros += 1
            seguidos += 1
            log.info("Resultados de %s não baixados: %s", lic["id"], e)
            if seguidos >= 10:
                break
        if pausa:
            time.sleep(pausa)
    return {"licitacoes": feitas, "com_resultado": com_resultado, "erros": erros}


def _avisar_resultado(banco: Banco, lic: dict, res: list[dict], avisos):
    from . import auth
    with banco.conexao() as con:
        donos = [uid for r in con.execute("SELECT usuario_id FROM salvos WHERE licitacao_id=?", (lic["id"],)).fetchall()
                 for uid in auth.equipe_do_ambiente(con, r[0], "licitacoes")]
    if not donos:
        return
    venc = {}
    for r in res:
        venc.setdefault(r["fornecedor_nome"] or "Fornecedor não informado", 0)
        venc[r["fornecedor_nome"] or "Fornecedor não informado"] += (r["valor_unitario"] or 0) * (r["quantidade"] or 1)
    top = sorted(venc.items(), key=lambda x: -x[1])[:3]
    texto = "Vencedores: " + "; ".join(f"{n} (R$ {v:,.2f})".replace(",", "X").replace(".", ",").replace("X", ".") for n, v in top)
    for uid in donos:
        avisos.notificar(banco, uid, f"Saiu o resultado: {lic['objeto'][:90]}", texto)


# ---------------------------------------------------------------- consultas para a tela


def _fts(q: str) -> str | None:
    from .busca import montar_fts
    return montar_fts(q)


def precos(banco: Banco, q: str, uf: str | None = None, meses: int = 24) -> dict:
    """Quanto o governo pagou por itens parecidos: estatística e últimos resultados."""
    expr = _fts(q)
    if not expr:
        return {"total": 0, "estatistica": None, "itens": []}
    desde = (datetime.now() - timedelta(days=30 * meses)).strftime("%Y-%m-%d")
    sql = ("SELECT r.* FROM resultados_fts f JOIN resultados r ON r.rowid=f.rowid WHERE resultados_fts MATCH ? "
           "AND (r.data IS NULL OR r.data >= ?)")
    params: list = [expr, desde]
    if uf:
        sql += " AND r.uf=?"
        params.append(uf.upper())
    with banco.conexao() as con:
        linhas = [dict(r) for r in con.execute(sql + " ORDER BY r.data DESC LIMIT 2000", params)]
    if not linhas:
        return {"total": 0, "estatistica": None, "itens": []}
    # compara só a unidade mais comum (preço por "un" x por "caixa" não se mistura)
    unidades: dict = {}
    for r in linhas:
        unidades[(r.get("unidade") or "").strip().lower()] = unidades.get((r.get("unidade") or "").strip().lower(), 0) + 1
    principal = max(unidades.items(), key=lambda x: x[1])[0]
    vals = sorted(r["valor_unitario"] for r in linhas if (r.get("unidade") or "").strip().lower() == principal and r["valor_unitario"])
    est = None
    if vals:
        est = {"unidade": principal or "não informada", "n": len(vals), "minimo": vals[0], "maximo": vals[-1],
               "mediana": statistics.median(vals), "media": round(sum(vals) / len(vals), 2),
               "quartil_baixo": vals[len(vals) // 4], "quartil_alto": vals[(3 * len(vals)) // 4]}
        descontos = [r["desconto"] for r in linhas if r.get("desconto") is not None]
        if descontos:
            est["desconto_medio"] = round(sum(descontos) / len(descontos), 2)
    return {"total": len(linhas), "estatistica": est, "itens": linhas[:80]}


def concorrentes(banco: Banco, q: str | None = None, segmento: str | None = None, uf: str | None = None, meses: int = 24) -> dict:
    """Quem mais vence: por palavra do item, segmento e estado."""
    desde = (datetime.now() - timedelta(days=30 * meses)).strftime("%Y-%m-%d")
    where, params, join = ["r.fornecedor_nome IS NOT NULL", "(r.data IS NULL OR r.data >= ?)"], [desde], ""
    if q and (expr := _fts(q)):
        join = "JOIN resultados_fts f ON f.rowid = r.rowid"
        where.append("resultados_fts MATCH ?")
        params.append(expr)
    if segmento:
        where.append("COALESCE(r.segmento,'') LIKE ?")
        params.append(f"%,{segmento},%")
    if uf:
        where.append("r.uf=?")
        params.append(uf.upper())
    sql = (f"SELECT COALESCE(r.fornecedor_cnpj, r.fornecedor_nome) chave, MAX(r.fornecedor_nome) nome, MAX(r.fornecedor_cnpj) cnpj, "
           f"MAX(r.porte) porte, COUNT(DISTINCT r.licitacao_id) licitacoes, COUNT(*) itens, "
           f"SUM(r.valor_unitario * COALESCE(r.quantidade,1)) valor, AVG(r.desconto) desconto, "
           f"GROUP_CONCAT(DISTINCT r.uf) ufs, MAX(r.data) ultima "
           f"FROM resultados r {join} WHERE {' AND '.join(where)} GROUP BY chave ORDER BY licitacoes DESC, valor DESC LIMIT 30")
    with banco.conexao() as con:
        lista = [dict(r) for r in con.execute(sql, params)]
        total = con.execute(f"SELECT COUNT(*) FROM resultados r {join} WHERE {' AND '.join(where)}", params).fetchone()[0]
    for x in lista:
        x["valor"] = round(x["valor"] or 0, 2)
        x["desconto"] = round(x["desconto"], 2) if x["desconto"] is not None else None
        x["ufs"] = sorted(set((x["ufs"] or "").split(","))) if x["ufs"] else []
    return {"total_resultados": total, "fornecedores": lista}


def itens_que_casam(banco: Banco, ids: list[str], q: str) -> dict:
    """Para os cartões da busca: quais itens de cada licitação têm a palavra procurada."""
    expr = _fts(q)
    if not expr or not ids:
        return {}
    from . import memoria
    return memoria.lembrar(("itens", banco.caminho, expr, tuple(ids)), 45, lambda: _itens_que_casam(banco, ids, expr))


def _itens_que_casam(banco: Banco, ids: list[str], expr: str) -> dict:
    out: dict = {}
    with banco.conexao() as con:
        for lid, desc in con.execute(
                f"SELECT i.licitacao_id, i.descricao FROM itens_fts f JOIN itens i ON i.rowid=f.rowid WHERE itens_fts MATCH ? "
                f"AND i.licitacao_id IN ({','.join('?' * len(ids))}) LIMIT 300", [expr, *ids]):
            lst = out.setdefault(lid, [])
            if len(lst) < 2:
                lst.append(desc[:160])
    return out
