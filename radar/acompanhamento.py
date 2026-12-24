"""Acompanhamento de licitações: o Spy confere no PNCP as licitações salvas/acompanhadas e avisa quando algo muda.

Avisa quando: a situação muda (suspensa, revogada, anulada, homologada…), a data da sessão é remarcada,
sai um documento novo (esclarecimento, impugnação, adendo, ata, resultado), um item muda de situação
(deserto, fracassado, homologado) e quando sai o vencedor — com destaque se for a empresa do usuário.

Convocação no chat do pregoeiro acontece dentro do sistema da disputa (Compras.gov.br, BLL, Licitanet…),
com o login da empresa; o PNCP não mostra isso, então o Spy não consegue ver.
"""
import json
import logging
import re
from datetime import datetime

from . import auth, avisos, config, pncp
from .db import Banco

log = logging.getLogger("radar.acompanhamento")

INTERVALO_MIN = 30
MAX_ITENS_RESULTADO = 40


def _buscar(url: str):
    return pncp._get_json(url, tentativas=2)


def _base(lic: dict) -> str | None:
    if not (lic.get("orgao_cnpj") and lic.get("ano") and lic.get("sequencial")):
        m = re.fullmatch(r"(\d{14})-\d+-0*(\d+)/(\d{4})", str(lic.get("id") or ""))
        if not m:
            return None
        lic = {**lic, "orgao_cnpj": m.group(1), "sequencial": m.group(2), "ano": m.group(3)}
    return f"{config.PNCP_API}/v1/orgaos/{lic['orgao_cnpj']}/compras/{lic['ano']}/{lic['sequencial']}"


def _detalhe(base: str) -> str:
    """Dados gerais da compra: o PNCP mudou só este endereço para /api/consulta (o antigo devolve 301);
    itens, arquivos e resultados continuam em /api/pncp."""
    return base.replace(config.PNCP_API, config.PNCP_CONSULTA, 1)


def _lista(dados) -> list:
    if isinstance(dados, list):
        return dados
    if isinstance(dados, dict):
        for k in ("data", "content", "itens", "resultados", "listaResultados"):
            if isinstance(dados.get(k), list):
                return dados[k]
    return []


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _moeda(v) -> str:
    return ("R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")) if v is not None else "valor não informado"


def _data_br(v: str | None) -> str:
    v = str(v or "")
    if len(v) < 10:
        return "data não informada"
    s = f"{v[8:10]}/{v[5:7]}/{v[:4]}"
    return s + (f" às {v[11:16]}" if len(v) >= 16 and v[11:16] != "00:00" else "")


def foto(lic: dict, buscar=None) -> dict:
    """Estado atual da licitação no PNCP."""
    buscar = buscar or _buscar
    base = _base(lic)
    if not base:
        raise ValueError("Licitação sem número do PNCP")
    c = buscar(_detalhe(base)) or {}
    arquivos = []
    try:
        for a in _lista(buscar(f"{base}/arquivos")):
            arquivos.append({"id": str(a.get("sequencialDocumento") or a.get("url") or a.get("titulo")),
                             "titulo": (a.get("titulo") or "").strip() or None,
                             "tipo": a.get("tipoDocumentoNome") or a.get("tipoDocumentoDescricao"),
                             "url": a.get("url") or a.get("uri"), "data": a.get("dataPublicacaoPncp")})
    except Exception as e:
        log.info("Arquivos de %s não lidos: %s", lic.get("id"), e)
    itens, resultados = {}, {}
    try:
        pagina = 1
        while pagina <= 5:
            lista = _lista(buscar(f"{base}/itens?pagina={pagina}&tamanhoPagina=100"))
            for i in lista:
                if i.get("numeroItem") is None:
                    continue
                itens[str(i["numeroItem"])] = {"descricao": " ".join(str(i.get("descricao") or "").split())[:200],
                                               "situacao": i.get("situacaoCompraItemNome"),
                                               "tem_resultado": bool(i.get("temResultado"))}
            if len(lista) < 100:
                break
            pagina += 1
        for n, it in list(itens.items())[:MAX_ITENS_RESULTADO]:
            if not it["tem_resultado"]:
                continue
            res = []
            for r in _lista(buscar(f"{base}/itens/{n}/resultados")):
                if r.get("dataCancelamento") or r.get("situacaoCompraItemResultadoId") in (2, "2"):
                    continue
                res.append({"cnpj": re.sub(r"\D", "", str(r.get("niFornecedor") or "")),
                            "nome": (r.get("nomeRazaoSocialFornecedor") or "").strip(),
                            "valor": _num(r.get("valorUnitarioHomologado")), "quantidade": _num(r.get("quantidadeHomologada"))})
            if res:
                resultados[n] = res
    except Exception as e:
        log.info("Itens/resultados de %s não lidos: %s", lic.get("id"), e)
    return {"situacao": c.get("situacaoCompraNome"), "data_sessao": str(c.get("dataEncerramentoProposta") or "")[:16] or None,
            "data_abertura": str(c.get("dataAberturaProposta") or "")[:16] or None,
            "valor_homologado": _num(c.get("valorTotalHomologado")), "arquivos": arquivos, "itens": itens,
            "resultados": resultados}


def comparar(antes: dict, agora: dict) -> list[dict]:
    """O que mudou entre duas fotos, em linguagem de gente."""
    ev = []
    if agora.get("situacao") and antes.get("situacao") and agora["situacao"] != antes["situacao"]:
        ev.append({"tipo": "situacao", "titulo": f"Situação mudou para “{agora['situacao']}”",
                   "texto": f"Antes: {antes['situacao']}."})
    if agora.get("data_sessao") and antes.get("data_sessao") and agora["data_sessao"] != antes["data_sessao"]:
        ev.append({"tipo": "data", "titulo": f"Sessão remarcada para {_data_br(agora['data_sessao'])}",
                   "texto": f"Antes: {_data_br(antes['data_sessao'])}. Confira o aviso no PNCP."})
    vistos = {a["id"] for a in antes.get("arquivos") or []}
    for a in agora.get("arquivos") or []:
        if a["id"] not in vistos:
            nome = a.get("titulo") or a.get("tipo") or "Documento"
            ev.append({"tipo": "documento", "titulo": f"Novo documento: {nome}",
                       "texto": (a.get("tipo") or "") + (f" · publicado em {_data_br(a.get('data'))}" if a.get("data") else ""),
                       "link": a.get("url")})
    itens_antes = antes.get("itens") or {}
    for n, it in (agora.get("itens") or {}).items():
        sa = (itens_antes.get(n) or {}).get("situacao")
        if it.get("situacao") and sa and it["situacao"] != sa:
            ev.append({"tipo": "item", "titulo": f"Item {n}: {it['situacao']}", "texto": (it.get("descricao") or "")[:160]})
    res_antes = antes.get("resultados") or {}
    for n, lista in (agora.get("resultados") or {}).items():
        if n in res_antes:
            continue
        desc = ((agora.get("itens") or {}).get(n) or {}).get("descricao") or ""
        for r in lista[:1]:
            ev.append({"tipo": "resultado", "item": n, "cnpj_vencedor": r.get("cnpj"),
                       "titulo": f"Resultado do item {n}: {r.get('nome') or 'vencedor não informado'}",
                       "texto": f"{desc[:140]} · {_moeda(r.get('valor'))} por unidade"})
    if agora.get("valor_homologado") and not antes.get("valor_homologado"):
        ev.append({"tipo": "homologada", "titulo": f"Licitação homologada: {_moeda(agora['valor_homologado'])}", "texto": ""})
    return ev


def _seguidores(banco: Banco, lic_id: str) -> list[dict]:
    """Quem acompanha: a equipe de cada empresa que tem a licitação na carteira."""
    with banco.conexao() as con:
        donos = [r[0] for r in con.execute(
            "SELECT usuario_id FROM salvos WHERE licitacao_id=? AND acompanhar=1 "
            "AND COALESCE(etapa,'analisando') NOT IN ('perdeu','desistiu')", (lic_id,))]
        return [{"id": uid, "cnpj": con.execute("SELECT cnpj FROM usuarios WHERE id=?", (uid,)).fetchone()[0]}
                for d in donos for uid in auth.equipe_do_ambiente(con, d, "licitacoes")]


def verificar(banco: Banco, lic_id: str, buscar=None, avisar: bool = True) -> list[dict]:
    """Tira uma foto nova, grava o que mudou e avisa quem acompanha. Na primeira vez só guarda a foto."""
    with banco.conexao() as con:
        lic = con.execute("SELECT * FROM licitacoes WHERE id=?", (lic_id,)).fetchone()
        est = con.execute("SELECT estado FROM acompanhamento WHERE licitacao_id=?", (lic_id,)).fetchone()
    if not lic:
        raise KeyError(lic_id)
    lic = dict(lic)
    agora = foto(lic, buscar)
    antes = json.loads(est["estado"]) if est else None
    seguidores = _seguidores(banco, lic_id)
    eventos = comparar(antes, agora) if antes else []
    with banco.escrita() as con:
        con.execute("INSERT INTO acompanhamento (licitacao_id, estado, verificado_em) VALUES (?, ?, datetime('now')) "
                    "ON CONFLICT(licitacao_id) DO UPDATE SET estado=excluded.estado, verificado_em=excluded.verificado_em",
                    (lic_id, json.dumps(agora, ensure_ascii=False)))
        if not antes:
            con.execute("INSERT INTO acompanhamento_eventos (licitacao_id, tipo, titulo, texto) VALUES (?, 'inicio', ?, ?)",
                        (lic_id, "Acompanhamento ligado",
                         f"Situação no PNCP: {agora.get('situacao') or 'não informada'} · {len(agora['arquivos'])} documento(s)"))
        for e in eventos:
            con.execute("INSERT INTO acompanhamento_eventos (licitacao_id, tipo, titulo, texto, link) VALUES (?, ?, ?, ?, ?)",
                        (lic_id, e["tipo"], e["titulo"][:300], (e.get("texto") or "")[:600], e.get("link")))
        # a data nova vale também para a carteira e a agenda
        if agora.get("data_sessao") and antes and agora["data_sessao"] != (antes or {}).get("data_sessao"):
            con.execute("UPDATE licitacoes SET data_sessao=? WHERE id=?", (agora["data_sessao"].replace("T", " ") + ":00", lic_id))
        if agora.get("situacao"):
            con.execute("UPDATE licitacoes SET situacao=? WHERE id=?", (agora["situacao"], lic_id))
    if avisar and eventos:
        objeto = (lic.get("objeto") or "")[:90]
        for s in seguidores:
            meu = re.sub(r"\D", "", s.get("cnpj") or "")
            for e in eventos[:5]:
                nosso = bool(meu) and e["tipo"] == "resultado" and e.get("cnpj_vencedor") == meu
                titulo = f"🏆 Sua empresa venceu o item {e['item']}!" if nosso else e["titulo"]
                avisos.avisar(banco, s["id"], titulo, f"{objeto}\n{lic.get('orgao_nome') or ''}\n{e.get('texto') or ''}".strip())
            if len(eventos) > 5:
                avisos.avisar(banco, s["id"], f"Mais {len(eventos) - 5} movimentações na licitação", objeto)
    return eventos


def pendentes(banco: Banco, minutos: int = INTERVALO_MIN) -> list[str]:
    with banco.conexao() as con:
        return [r[0] for r in con.execute(
            "SELECT DISTINCT s.licitacao_id FROM salvos s JOIN licitacoes l ON l.id=s.licitacao_id "
            "LEFT JOIN acompanhamento a ON a.licitacao_id=s.licitacao_id "
            "WHERE s.acompanhar=1 AND COALESCE(s.etapa,'analisando') NOT IN ('perdeu','desistiu') AND l.fonte='pncp' "
            # depois de 120 dias da sessão sem novidade, para de conferir
            "AND (l.data_sessao IS NULL OR l.data_sessao > datetime('now','-120 days')) "
            "AND (a.verificado_em IS NULL OR a.verificado_em < datetime('now', ?)) ORDER BY a.verificado_em", (f"-{minutos} minutes",))]


def rodar(banco: Banco, buscar=None, limite: int = 80) -> dict:
    ok = falhas = novidades = 0
    for lic_id in pendentes(banco)[:limite]:
        try:
            novidades += len(verificar(banco, lic_id, buscar))
            ok += 1
        except Exception as e:
            falhas += 1
            log.info("Acompanhamento de %s falhou: %s", lic_id, e)
            with banco.escrita() as con:   # não insiste toda hora numa que está dando erro
                con.execute("INSERT INTO acompanhamento (licitacao_id, estado, verificado_em) VALUES (?, '{}', datetime('now')) "
                            "ON CONFLICT(licitacao_id) DO UPDATE SET verificado_em=datetime('now')", (lic_id,))
    return {"verificadas": ok, "falhas": falhas, "novidades": novidades}


def historico(banco: Banco, lic_id: str) -> dict:
    with banco.conexao() as con:
        a = con.execute("SELECT estado, verificado_em FROM acompanhamento WHERE licitacao_id=?", (lic_id,)).fetchone()
        ev = [dict(r) for r in con.execute("SELECT tipo, titulo, texto, link, quando FROM acompanhamento_eventos "
                                           "WHERE licitacao_id=? ORDER BY id DESC LIMIT 100", (lic_id,))]
    est = json.loads(a["estado"]) if a and a["estado"] else {}
    return {"verificado_em": a["verificado_em"] if a else None, "situacao": est.get("situacao"),
            "documentos": len(est.get("arquivos") or []), "eventos": ev}
