"""De onde vem o dinheiro da licitação.

Classifica cada licitação em uma ou mais origens:
  proprio     – recursos do próprio órgão/ente (tesouro, receita própria)
  federal     – transferência da União (convênio, fundo a fundo, FNDE, SUS, emenda parlamentar…)
  estadual    – transferência do Estado
  emprestimo  – operação de crédito / financiamento (BID, BIRD, CAF, BNDES, NDB…)

Em ordem de confiança: dado oficial do PNCP (fonte orçamentária informada pelo
órgão) > IA lendo o edital > palavras no texto do aviso.
"""
import json
import logging
import re
import time

from . import config
from .db import Banco
from . import pncp  # importação do módulo (e não das funções) evita ciclo pncp ↔ recursos

log = logging.getLogger("radar.recursos")

ORIGENS = ["proprio", "federal", "estadual", "emprestimo"]
NOMES = {"proprio": "Recursos próprios", "federal": "Transferência federal", "estadual": "Transferência estadual",
         "emprestimo": "Empréstimo/financiamento"}

# (padrão no texto sem acento, origem, detalhe)
PADROES = [
    (r"recursos? proprios?|fonte propria|tesouro (municipal|estadual)|receita propria|recursos ordinarios|contrapartida", "proprio", None),
    (r"\bfnde\b|fundo nacional de desenvolvimento da educacao|\bpnae\b|alimentacao escolar.{0,40}federal", "federal", "FNDE"),
    (r"\bfundeb\b", None, "FUNDEB"),
    (r"\bfns\b|fundo nacional de saude|\bsus\b|bloco de (custeio|investimento)|fundo a fundo", "federal", "SUS/FNS"),
    (r"emenda (parlamentar|individual|de bancada)|transferencia especial", "federal", "Emenda parlamentar"),
    (r"novo pac|\bpac\b|programa de aceleracao do crescimento", "federal", "Novo PAC"),
    (r"(recursos?|oriund\w*|proveniente\w*|conta)\s+(d[oa]s?\s+)?convenio|convenio\s+(n[o.ºª°]|federal|siconv|com o ministerio|com a uniao)"
     r"|contrato de repasse|termo de compromisso|transferencia voluntaria|transferegov|plataforma \+brasil",
     "federal", "Convênio/repasse"),
    (r"recursos? (da uniao|federa(l|is))|transferencia (da uniao|federal)|governo federal", "federal", None),
    (r"recursos? (do estado|estadua(l|is))|transferencia estadual|convenio estadual|governo do estado", "estadual", None),
    (r"operacao de credito|contrato de emprestimo|contrato de financiamento|financiamento externo|\bfinisa\b",
     "emprestimo", None),
]


def _juntar(conj) -> str | None:
    return ",".join(o for o in ORIGENS if o in conj) or None


def classificar_texto(*textos: str) -> tuple[set, list[str]]:
    """Origens e detalhes encontrados no texto livre."""
    t = pncp.sem_acento(" ".join(x for x in textos if x)).lower()
    origens, detalhes = set(), []
    for padrao, origem, detalhe in PADROES:
        if re.search(padrao, t):
            if origem:
                origens.add(origem)
            if detalhe and detalhe not in detalhes:
                detalhes.append(detalhe)
    fin, _ = pncp.detectar_financiamento(*textos)
    if fin:
        origens.add("emprestimo")
    # "convênio" sozinho num órgão federal costuma ser outra coisa; o de estado é tratado acima
    return origens, detalhes


NIVEL = {"municipal": 1, "distrital": 2, "estadual": 2, "federal": 3}


def _nivel_fonte(texto: str) -> str | None:
    t = pncp.sem_acento(texto).lower()
    if re.search(r"internaciona|organismo|extern|\bbid\b|\bbird\b|banco mundial|\bcaf\b", t):
        return "internacional"
    if re.search(r"operacao de credito|financiamento|emprestimo", t):
        return "credito"
    if re.search(r"propri|tesouro|ordinari", t):
        return "proprio"
    if re.search(r"federa|uniao", t):
        return "federal"
    if re.search(r"estadua|distrit", t):
        return "estadual"
    if re.search(r"municip", t):
        return "municipal"
    return None


def classificar_fontes_pncp(fontes: list[dict], esfera: str | None) -> tuple[set, list[str]]:
    """Converte as fontes orçamentárias do PNCP nas origens do Spy, considerando a esfera do órgão."""
    origens, nomes = set(), []
    eu = NIVEL.get(esfera or "", 0)
    for f in fontes:
        nome = f.get("nome") or ""
        nivel = _nivel_fonte(f"{nome} {f.get('descricao') or ''}")
        if nome and nome not in nomes:
            nomes.append(nome)
        if nivel in ("internacional", "credito"):
            origens.add("emprestimo")
        elif nivel == "proprio":
            origens.add("proprio")
        elif nivel in NIVEL:
            n = NIVEL[nivel]
            if not eu or n == eu or (nivel == "estadual" and esfera == "distrital"):
                origens.add("proprio")          # mesma esfera do órgão: dinheiro dele mesmo
            elif n > eu:
                origens.add(nivel)              # veio de cima: transferência
            else:
                origens.add("proprio")
    return origens, nomes


# ---------------------------------------------------------------- PNCP

_dominio: dict[int, dict] = {}


def dominio_fontes() -> dict[int, dict]:
    if not _dominio:
        try:
            for f in pncp._get_json(f"{config.PNCP_API}/v1/fontes-orcamentarias", tentativas=2) or []:
                if isinstance(f, dict) and f.get("id") is not None:
                    _dominio[int(f["id"])] = {"nome": f.get("nome"), "descricao": f.get("descricao")}
        except Exception as e:
            log.info("Tabela de fontes do PNCP indisponível: %s", e)
    return _dominio


def ler_fontes(resposta) -> list[dict]:
    """A documentação do PNCP não detalha o retorno; aceita os formatos mais prováveis."""
    itens = resposta if isinstance(resposta, list) else (resposta or {}).get("data") or (resposta or {}).get("fontes") or []
    if isinstance(resposta, dict) and not itens and any(k in resposta for k in ("nome", "fonteOrcamentariaNome", "id")):
        itens = [resposta]
    saida = []
    for i in itens:
        if not isinstance(i, dict):
            continue
        sub = i.get("fonteOrcamentaria") if isinstance(i.get("fonteOrcamentaria"), dict) else {}
        fid = i.get("fonteOrcamentariaId") or sub.get("id") or i.get("id") or i.get("codigo")
        nome = i.get("fonteOrcamentariaNome") or sub.get("nome") or i.get("nome")
        desc = i.get("fonteOrcamentariaDescricao") or sub.get("descricao") or i.get("descricao")
        if not nome and fid is not None:
            d = dominio_fontes().get(int(fid)) if str(fid).isdigit() else None
            if d:
                nome, desc = d["nome"], desc or d["descricao"]
        if nome or desc:
            saida.append({"id": fid, "nome": nome, "descricao": desc})
    return saida


def consultar_pncp(lic: dict) -> list[dict] | None:
    cnpj, ano, seq = lic.get("orgao_cnpj"), lic.get("ano"), lic.get("sequencial")
    if not (cnpj and ano and seq):
        return None
    try:
        return ler_fontes(pncp.get_compra(cnpj, ano, seq, "/fonte-orcamentaria", tentativas=3))
    except pncp.SemDados:
        return []   # o órgão não informou a fonte no PNCP: segue para a leitura do texto e do edital


def gravar(banco: Banco, lic_id: str, origens: set, detalhe: str | None, fonte: str, verificada: bool | None = None):
    sets, vals = ["origens=?", "origem_detalhe=?", "origem_fonte=?"], [_juntar(origens), detalhe, fonte]
    if verificada is not None:
        sets.append("origem_verificada=?")
        vals.append(1 if verificada else 0)
    with banco.escrita() as con:
        con.execute(f"UPDATE licitacoes SET {', '.join(sets)} WHERE id=?", [*vals, lic_id])


def verificar(banco: Banco, lic: dict) -> dict:
    """Consulta o PNCP para uma licitação e grava o resultado. Devolve o que achou."""
    fontes = consultar_pncp(lic)
    if fontes:
        origens, nomes = classificar_fontes_pncp(fontes, lic.get("esfera"))
        # o texto pode dizer qual banco ou programa (o PNCP só diz "internacional", "federal"…)
        _, det_txt = classificar_texto(lic.get("objeto"), lic.get("informacao"))
        fin = lic.get("financiamento")
        fin_txt = ", ".join(fin) if isinstance(fin, list) else (fin or "")
        detalhe = "; ".join(x for x in [", ".join(nomes), fin_txt, ", ".join(det_txt)] if x) or None
        if origens:
            gravar(banco, lic["id"], origens, detalhe, "pncp", True)
            return {"origens": sorted(origens), "detalhe": detalhe, "fonte": "pncp"}
    with banco.escrita() as con:
        con.execute("UPDATE licitacoes SET origem_verificada=1 WHERE id=?", (lic["id"],))
    return {"origens": None, "fonte": None}


def enriquecer(banco: Banco, limite: int = 1500, pausa: float = 0.35) -> dict:
    """Consulta aos poucos a fonte orçamentária no PNCP, começando pelas que abrem primeiro."""
    with banco.conexao() as con:
        lics = [dict(r) for r in con.execute(
            "SELECT * FROM licitacoes WHERE fonte='pncp' AND origem_verificada=0 "
            "AND (origem_tentada IS NULL OR origem_tentada < datetime('now','-6 hours')) "
            "AND (data_sessao IS NULL OR data_sessao >= datetime('now','-3 hours')) "
            "ORDER BY data_sessao IS NULL, data_sessao LIMIT ?", (limite,))]
    feitas = achadas = erros = 0
    for lic in lics:
        try:
            r = verificar(banco, lic)
            feitas += 1
            achadas += 1 if r.get("origens") else 0
            erros = 0
        except Exception as e:
            erros += 1
            log.info("Fonte orçamentária de %s indisponível: %s", lic["id"], e)
            with banco.escrita() as con:
                con.execute("UPDATE licitacoes SET origem_tentada=datetime('now') WHERE id=?", (lic["id"],))
            if erros >= 10:
                break  # o PNCP está recusando; tenta de novo na próxima rodada
        time.sleep(pausa)
    return {"verificadas": feitas, "com_fonte": achadas}


def da_analise(banco: Banco, lic: dict, analise: dict):
    """Usa a leitura do edital pela IA quando o PNCP não informou a fonte."""
    fr = analise.get("fonte_recursos") or {}
    origens = {o for o in (fr.get("origens") or []) if o in ORIGENS}
    detalhe = "; ".join(x for x in [fr.get("financiador"), fr.get("programa"), fr.get("detalhe")] if x) or None
    if not origens and not detalhe:
        return
    if lic.get("origem_fonte") == "pncp":
        if detalhe:  # mantém a origem oficial, só acrescenta o detalhe lido no edital
            with banco.escrita() as con:
                con.execute("UPDATE licitacoes SET origem_detalhe=? WHERE id=?",
                            ("; ".join(x for x in [lic.get("origem_detalhe"), detalhe] if x), lic["id"]))
        return
    if origens:
        gravar(banco, lic["id"], origens, detalhe, "ia")


def rotulo(origens: str | None) -> str:
    if not origens:
        return "Não identificada"
    return " + ".join(NOMES[o] for o in origens.split(",") if o in NOMES)


def para_json(lic: dict) -> dict:
    return {"origens": (lic.get("origens") or "").split(",") if lic.get("origens") else [],
            "detalhe": lic.get("origem_detalhe"), "fonte": lic.get("origem_fonte")}
