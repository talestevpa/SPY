"""Raio-X de um fornecedor (por nome ou CNPJ): licitações que venceu e atas de registro de preço.

Fontes oficiais, pelo CNPJ do fornecedor:
- Resultados homologados das contratações da Lei 14.133 (Compras.gov.br / PNCP), de todos os entes que publicam no PNCP;
- Itens de atas de registro de preço (Compras.gov.br), com vigência, valor e saldo para adesão.
A busca por nome usa os fornecedores que o Spy já guardou; o CNPJ consulta direto o governo.
"""
import json
import logging
import re
import threading
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from . import cadastro, config, pncp
from .db import Banco

log = logging.getLogger("radar.fornecedores")

COMPRAS = "https://dadosabertos.compras.gov.br"
CACHE_HORAS = 12
MAX_PAGINAS = 6          # por janela de 1 ano (500 por página)
MAX_DETALHES = 40        # compras buscadas no PNCP para descobrir o objeto/descrição

_travas: dict = {}
_trava_global = threading.Lock()


class Falha(RuntimeError):
    pass


def _buscar(url: str):
    return pncp._get_json(url, tentativas=2)


def _lista(dados) -> tuple[list, int | None]:
    if isinstance(dados, list):
        return dados, None
    if isinstance(dados, dict):
        for k in ("resultado", "data", "content", "itens"):
            if isinstance(dados.get(k), list):
                return dados[k], dados.get("totalPaginas")
    return [], None


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _sem_acento(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", (t or "").lower()) if unicodedata.category(c) != "Mn")


def _janelas(meses: int, hoje: date) -> list[tuple[date, date]]:
    """Períodos de no máximo 1 ano, do mais novo para o mais antigo."""
    inicio = hoje - timedelta(days=30 * meses)
    out, fim = [], hoje + timedelta(days=1)
    while fim > inicio:
        ini = max(inicio, fim - timedelta(days=364))
        out.append((ini, fim))
        fim = ini - timedelta(days=1)
    return out


def _paginar(caminho: str, params: dict, buscar) -> list:
    todos, pagina = [], 1
    while pagina <= MAX_PAGINAS:
        dados = buscar(f"{COMPRAS}/{caminho}?{urllib.parse.urlencode({**params, 'pagina': pagina, 'tamanhoPagina': 500})}")
        lista, paginas = _lista(dados)
        todos += lista
        if not lista or len(lista) < 500 or (paginas and pagina >= paginas):
            break
        pagina += 1
    return todos


# ---------------------------------------------------------------- busca por nome

def buscar_nomes(banco: Banco, q: str, limite: int = 20) -> list[dict]:
    """Fornecedores já conhecidos pelo Spy cujo nome (ou CNPJ) combina com o que foi digitado."""
    q = " ".join((q or "").split())
    d = cadastro.digitos(q)
    with banco.conexao() as con:
        if len(d) >= 8 and len(d) == len(re.sub(r"[\s./-]", "", q)):
            linhas = con.execute(
                "SELECT fornecedor_cnpj cnpj, MAX(fornecedor_nome) nome, MAX(porte) porte, COUNT(DISTINCT licitacao_id) n, MAX(data) ultima "
                "FROM resultados WHERE fornecedor_cnpj LIKE ? GROUP BY fornecedor_cnpj ORDER BY n DESC LIMIT ?", (d + "%", limite))
        else:
            termos = list(dict.fromkeys(t for t in (q.lower().split() + _sem_acento(q).split()) if len(t) >= 2))[:8]
            if not termos:
                return []
            # cada palavra digitada precisa aparecer no nome (com ou sem acento)
            pal = [t for t in _sem_acento(q).split() if len(t) >= 2][:6]
            cond = " AND ".join("(fornecedor_nome LIKE ? OR fornecedor_nome LIKE ?)" for _ in pal)
            params = []
            for t in pal:
                orig = next((o for o in q.lower().split() if _sem_acento(o) == t), t)
                params += [f"%{t}%", f"%{orig}%"]
            linhas = con.execute(
                f"SELECT fornecedor_cnpj cnpj, MAX(fornecedor_nome) nome, MAX(porte) porte, COUNT(DISTINCT licitacao_id) n, MAX(data) ultima "
                f"FROM resultados WHERE fornecedor_cnpj IS NOT NULL AND {cond} GROUP BY fornecedor_cnpj ORDER BY n DESC LIMIT ?",
                [*params, limite])
        out = [dict(r) for r in linhas]
    for x in out:
        x["cnpj_fmt"] = cadastro.fmt_cnpj(x["cnpj"])
    return out



# ---------------------------------------------------------------- cache

def _cache_ler(banco: Banco, cnpj: str, meses: int) -> dict | None:
    with banco.conexao() as con:
        r = con.execute("SELECT dados, buscado_em FROM fornecedor_cache WHERE cnpj=? AND meses=? "
                        "AND buscado_em > datetime('now', ?)", (cnpj, meses, f"-{CACHE_HORAS} hours")).fetchone()
    if not r:
        return None
    d = json.loads(r["dados"])
    d["atualizado_em"] = r["buscado_em"]
    return d


def _cache_gravar(banco: Banco, cnpj: str, meses: int, dados: dict):
    with banco.escrita() as con:
        con.execute("INSERT INTO fornecedor_cache (cnpj, meses, dados, buscado_em) VALUES (?, ?, ?, datetime('now')) "
                    "ON CONFLICT(cnpj, meses) DO UPDATE SET dados=excluded.dados, buscado_em=excluded.buscado_em",
                    (cnpj, meses, json.dumps(dados, ensure_ascii=False)))


# ---------------------------------------------------------------- compras no PNCP (objeto, órgão, cidade)

def _partes(controle: str) -> tuple[str, str, str] | None:
    """"12345678000190-1-000123/2025" -> (cnpj, ano, sequencial)."""
    m = re.fullmatch(r"(\d{14})-\d+-0*(\d+)/(\d{4})", (controle or "").strip())
    return (m.group(1), m.group(3), m.group(2)) if m else None


def link_pncp(controle: str) -> str | None:
    p = _partes(controle)
    return f"https://pncp.gov.br/app/editais/{p[0]}/{p[1]}/{p[2]}" if p else None


def _compra(banco: Banco, controle: str, buscar) -> dict:
    """Objeto, órgão e cidade da compra: primeiro do que o Spy já tem, depois do PNCP (fica guardado)."""
    with banco.conexao() as con:
        r = con.execute("SELECT dados FROM compras_cache WHERE id=?", (controle,)).fetchone()
        if r:
            return json.loads(r["dados"])
        lic = con.execute("SELECT objeto, orgao_nome, municipio, uf, modalidade, srp FROM licitacoes WHERE id=?", (controle,)).fetchone()
    if lic:
        return {"objeto": lic["objeto"], "orgao": lic["orgao_nome"], "municipio": lic["municipio"], "uf": lic["uf"],
                "modalidade": lic["modalidade"], "srp": bool(lic["srp"])}
    p = _partes(controle)
    if not p:
        return {}
    try:
        j = buscar(f"{config.PNCP_CONSULTA}/v1/orgaos/{p[0]}/compras/{p[1]}/{p[2]}") or {}
    except Exception as e:
        log.info("Compra %s não encontrada no PNCP: %s", controle, e)
        return {}
    uo, oe = j.get("unidadeOrgao") or {}, j.get("orgaoEntidade") or {}
    d = {"objeto": " ".join(str(j.get("objetoCompra") or "").split())[:600] or None,
         "orgao": (oe.get("razaoSocial") or uo.get("nomeUnidade") or "").strip() or None,
         "municipio": (uo.get("municipioNome") or "").strip() or None, "uf": (uo.get("ufSigla") or "").strip() or None,
         "modalidade": j.get("modalidadeNome"), "srp": bool(j.get("srp"))}
    with banco.escrita() as con:
        con.execute("INSERT OR REPLACE INTO compras_cache (id, dados) VALUES (?, ?)", (controle, json.dumps(d, ensure_ascii=False)))
    return d


def _descricao_item(banco: Banco, controle: str, numero, buscar) -> tuple[str | None, str | None]:
    with banco.conexao() as con:
        r = con.execute("SELECT descricao, unidade FROM itens WHERE licitacao_id=? AND numero=?", (controle, numero)).fetchone() or \
            con.execute("SELECT descricao, unidade FROM resultados WHERE licitacao_id=? AND numero_item=? LIMIT 1",
                        (controle, numero)).fetchone()
    if r:
        return r["descricao"], r["unidade"]
    p = _partes(controle)
    if not p:
        return None, None
    try:
        j = buscar(f"{config.PNCP_API}/v1/orgaos/{p[0]}/compras/{p[1]}/{p[2]}/itens/{numero}") or {}
    except Exception:
        return None, None
    return (" ".join(str(j.get("descricao") or "").split()) or None), (j.get("unidadeMedida") or None)


# ---------------------------------------------------------------- licitações vencidas

def resultados_api(cnpj: str, meses: int, hoje: date, buscar) -> list[dict]:
    brutos = []
    for ini, fim in _janelas(meses, hoje):
        brutos += _paginar("modulo-contratacoes/3_consultarResultadoItensContratacoes_PNCP_14133",
                           {"niFornecedor": cnpj, "dataResultadoPncpInicial": ini.isoformat(),
                            "dataResultadoPncpFinal": fim.isoformat()}, buscar)
    out = []
    for r in brutos:
        if r.get("dataCancelamentoPncp") or "cancel" in str(r.get("situacaoCompraItemResultadoNome") or "").lower():
            continue
        controle = str(r.get("numeroControlePNCPCompra") or "").strip()
        if not controle:
            continue
        out.append({"licitacao_id": controle, "numero_item": int(_num(r.get("numeroItemPncp")) or 0),
                    "sequencial": int(_num(r.get("sequencialResultado")) or 1),
                    "quantidade": _num(r.get("quantidadeHomologada")), "valor_unitario": _num(r.get("valorUnitarioHomologado")),
                    "valor_total": _num(r.get("valorTotalHomologado")), "desconto": _num(r.get("percentualDesconto")),
                    "fornecedor_cnpj": re.sub(r"\D", "", str(r.get("niFornecedor") or "")) or cnpj,
                    "fornecedor_nome": (r.get("nomeRazaoSocialFornecedor") or "").strip() or None,
                    "porte": r.get("porteFornecedorNome"), "uf": r.get("unidadeOrgaoUfSigla"),
                    "data": str(r.get("dataResultadoPncp") or "")[:10] or None,
                    "me_epp": r.get("aplicacaoBeneficioMeepp") in (True, "true", 1)})
    return out


def _completar_resultados(banco: Banco, res: list[dict], buscar) -> list[dict]:
    """Junta por licitação e descobre objeto/órgão/itens (do Spy ou do PNCP)."""
    por_lic: dict[str, dict] = {}
    for r in res:
        g = por_lic.setdefault(r["licitacao_id"], {"licitacao_id": r["licitacao_id"], "data": r["data"], "uf": r["uf"],
                                                   "itens": [], "valor": 0.0, "link": link_pncp(r["licitacao_id"])})
        g["itens"].append(r)
        g["valor"] += r["valor_total"] or (r["valor_unitario"] or 0) * (r["quantidade"] or 1)
        if r["data"] and (not g["data"] or r["data"] > g["data"]):
            g["data"] = r["data"]
    grupos = sorted(por_lic.values(), key=lambda g: g["data"] or "", reverse=True)
    with ThreadPoolExecutor(max_workers=6) as ex:
        compras = dict(zip([g["licitacao_id"] for g in grupos[:MAX_DETALHES]],
                           ex.map(lambda c: _compra(banco, c, buscar), [g["licitacao_id"] for g in grupos[:MAX_DETALHES]])))
    guardar = []
    for i, g in enumerate(grupos):
        c = compras.get(g["licitacao_id"]) or {}
        g.update({"objeto": c.get("objeto"), "orgao": c.get("orgao"), "municipio": c.get("municipio"),
                  "uf": c.get("uf") or g["uf"], "modalidade": c.get("modalidade"), "srp": c.get("srp")})
        if i < MAX_DETALHES:
            for it in g["itens"][:8]:
                it["descricao"], it["unidade"] = _descricao_item(banco, g["licitacao_id"], it["numero_item"], buscar)
                if it["descricao"] and it["valor_unitario"] is not None:
                    guardar.append({"licitacao_id": g["licitacao_id"], "numero_item": it["numero_item"], "sequencial": it["sequencial"],
                                    "descricao": it["descricao"], "unidade": it["unidade"], "quantidade": it["quantidade"],
                                    "valor_unitario": it["valor_unitario"], "valor_estimado": None, "desconto": it["desconto"],
                                    "fornecedor_cnpj": it["fornecedor_cnpj"], "fornecedor_nome": it["fornecedor_nome"],
                                    "porte": it["porte"], "data": it["data"], "orgao_nome": g["orgao"], "uf": g["uf"],
                                    "municipio": g["municipio"], "segmento": None, "link": g["link"]})
        g["valor"] = round(g["valor"], 2)
        g["n_itens"] = len(g["itens"])
        g["itens"] = g["itens"][:8]
    # o que o Spy aprendeu entra no histórico de preços (e a busca por nome passa a achar o fornecedor)
    if guardar:
        from .itens import gravar_resultados
        with banco.conexao() as con:
            ja = {(r[0], r[1], r[2]) for r in con.execute(
                "SELECT licitacao_id, numero_item, sequencial FROM resultados WHERE fornecedor_cnpj=?", (guardar[0]["fornecedor_cnpj"],))}
        novos = [x for x in guardar if (x["licitacao_id"], x["numero_item"], x["sequencial"]) not in ja]
        try:
            gravar_resultados(banco, novos)
        except Exception:
            log.exception("Resultados do fornecedor não gravados")
    return grupos


# ---------------------------------------------------------------- atas de registro de preço

def atas_api(cnpj: str, meses: int, hoje: date, buscar) -> list[dict]:
    brutos = []
    for ini, fim in _janelas(max(meses, 12), hoje):
        brutos += _paginar("modulo-arp/2_consultarARPItem",
                           {"niFornecedor": cnpj, "dataVigenciaInicialMin": ini.isoformat(),
                            "dataVigenciaInicialMax": fim.isoformat()}, buscar)
    atas: dict[str, dict] = {}
    for i in brutos:
        if i.get("itemExcluido") in (True, "true", 1) or i.get("dataHoraExclusao"):
            continue
        chave = str(i.get("numeroControlePncpAta") or f"{i.get('codigoUnidadeGerenciadora')}-{i.get('numeroAtaRegistroPreco')}")
        fim = str(i.get("dataVigenciaFinal") or "")[:10] or None
        a = atas.setdefault(chave, {
            "id": chave, "numero": i.get("numeroAtaRegistroPreco"), "orgao": (i.get("nomeUnidadeGerenciadora") or "").strip() or None,
            "uasg": i.get("codigoUnidadeGerenciadora"), "modalidade": i.get("nomeModalidadeCompra"),
            "compra": f"{i.get('numeroCompra') or ''}/{i.get('anoCompra') or ''}".strip("/"),
            "vigencia_inicio": str(i.get("dataVigenciaInicial") or "")[:10] or None, "vigencia_fim": fim,
            "vigente": bool(fim and fim >= hoje.isoformat()), "assinatura": str(i.get("dataAssinatura") or "")[:10] or None,
            "controle_compra": i.get("numeroControlePncpCompra"), "itens": [], "valor": 0.0,
            "fornecedor_nome": (i.get("nomeRazaoSocialFornecedor") or "").strip() or None})
        valor = _num(i.get("valorTotal")) or (_num(i.get("valorUnitario")) or 0) * (_num(i.get("quantidadeHomologadaVencedor")) or 1)
        a["valor"] += valor or 0
        a["itens"].append({"numero": i.get("numeroItem"), "descricao": " ".join(str(i.get("descricaoItem") or "").split()) or None,
                           "tipo": i.get("tipoItem"), "quantidade": _num(i.get("quantidadeHomologadaVencedor")),
                           "valor_unitario": _num(i.get("valorUnitario")), "valor_total": valor,
                           "classificacao": i.get("classificacaoFornecedor"), "empenhado": _num(i.get("quantidadeEmpenhada")),
                           "maximo_adesao": _num(i.get("maximoAdesao")), "desconto": _num(i.get("percentualMaiorDesconto"))})
    lista = sorted(atas.values(), key=lambda a: a["vigencia_fim"] or "", reverse=True)
    lista.sort(key=lambda a: not a["vigente"])   # vigentes primeiro
    for a in lista:
        a["valor"] = round(a["valor"], 2)
        a["n_itens"] = len(a["itens"])
        a["itens"] = sorted(a["itens"], key=lambda x: -(x["valor_total"] or 0))[:10]
        if a.get("controle_compra"):
            a["link"] = link_pncp(a["controle_compra"])
    return lista


# ---------------------------------------------------------------- tudo junto

def raio_x(banco: Banco, numero: str, meses: int = 24, atualizar: bool = False, buscar=None, hoje: date | None = None) -> dict:
    cnpj = cadastro.cnpj(numero)  # levanta Invalido
    meses = max(6, min(int(meses or 24), 60))
    if not atualizar and (c := _cache_ler(banco, cnpj, meses)):
        return c
    with _trava_global:
        trava = _travas.setdefault(cnpj, threading.Lock())
    with trava:   # dois cliques seguidos não fazem a consulta duas vezes
        if not atualizar and (c := _cache_ler(banco, cnpj, meses)):
            return c
        buscar = buscar or _buscar
        hoje = hoje or date.today()
        avisos = []
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_res = ex.submit(resultados_api, cnpj, meses, hoje, buscar)
            f_ata = ex.submit(atas_api, cnpj, meses, hoje, buscar)
            try:
                res = f_res.result()
            except Exception as e:
                log.warning("Resultados do fornecedor %s falharam: %s", cnpj, e)
                res, avisos = [], avisos + ["O governo não respondeu a consulta de licitações vencidas agora."]
            try:
                atas = f_ata.result()
            except Exception as e:
                log.warning("Atas do fornecedor %s falharam: %s", cnpj, e)
                atas, avisos = [], avisos + ["O governo não respondeu a consulta de atas de registro de preço agora."]
        if len(avisos) == 2:
            raise Falha("O Compras.gov.br não respondeu agora. Tente de novo em alguns minutos.")
        licitacoes = _completar_resultados(banco, res, buscar)
        nome = next((r["fornecedor_nome"] for r in res if r.get("fornecedor_nome")), None) or \
            next((a["fornecedor_nome"] for a in atas if a.get("fornecedor_nome")), None)
        porte = next((r["porte"] for r in res if r.get("porte")), None)
        if not nome:
            try:
                d = cadastro.consultar_cnpj(cnpj)
                nome, porte = d.get("razao_social"), porte or d.get("porte")
            except Exception:
                pass
        ufs: dict = {}
        for g in licitacoes:
            if g.get("uf"):
                ufs[g["uf"]] = ufs.get(g["uf"], 0) + 1
        vig = [a for a in atas if a["vigente"]]
        dados = {
            "cnpj": cnpj, "cnpj_fmt": cadastro.fmt_cnpj(cnpj), "nome": nome, "porte": porte, "meses": meses,
            "resumo": {"licitacoes": len(licitacoes), "itens": len(res), "valor_vencido": round(sum(g["valor"] for g in licitacoes), 2),
                       "atas": len(atas), "atas_vigentes": len(vig), "valor_atas_vigentes": round(sum(a["valor"] for a in vig), 2),
                       "ufs": sorted(ufs.items(), key=lambda x: -x[1])[:8],
                       "me_epp": any(r.get("me_epp") for r in res)},
            "licitacoes": licitacoes[:150], "atas": atas[:150], "avisos": avisos,
            "atualizado_em": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}
        if not avisos:
            _cache_gravar(banco, cnpj, meses, dados)
        return dados
