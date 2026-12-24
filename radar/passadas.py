"""Licitações passadas: pesquisa no PNCP das contratações já encerradas, com o resultado (quem venceu e por quanto)."""
import json
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from . import acompanhamento, config, pncp
from .db import Banco

log = logging.getLogger("radar.passadas")

BUSCA = "https://pncp.gov.br/api/search/"
ESFERAS = {"federal": "F", "estadual": "E", "municipal": "M", "distrital": "D"}
# códigos de modalidade do PNCP (agrupados como o usuário pensa)
MODALIDADES = {"pregao": "6|7", "concorrencia": "4|5", "dispensa": "8", "inexigibilidade": "9",
               "leilao": "1|13", "credenciamento": "12", "concurso": "3", "dialogo": "2"}
ANO_MIN = 2021   # o PNCP começou a receber contratações em 2021


def anos_periodo(ano_de: int | None, ano_ate: int | None, ano_atual: int | None = None) -> list[int]:
    """Lista de anos do período pedido (o PNCP filtra pelo ano da contratação)."""
    import datetime
    atual = ano_atual or datetime.date.today().year
    if not ano_de and not ano_ate:
        return []
    de = max(ANO_MIN, min(int(ano_de or ANO_MIN), atual))
    ate = max(ANO_MIN, min(int(ano_ate or atual), atual))
    if de > ate:
        de, ate = ate, de
    return list(range(de, ate + 1))


def _buscar(url: str):
    """A busca do PNCP falha de vez em quando: tenta 3 vezes, rápido, em vez de esperar muito numa só."""
    erro = None
    for n in range(3):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Spy/1.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                corpo = r.read()
                return json.loads(corpo) if corpo else None
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:
                raise
            erro = e
        except Exception as e:   # rede, tempo esgotado, JSON quebrado
            erro = e
        log.info("Busca do PNCP falhou (%s), tentativa %s", erro, n + 1)
        time.sleep(1 + n * 2)
    raise RuntimeError(f"PNCP indisponível: {erro}")


def _sem_acento(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", (t or "").lower()) if unicodedata.category(c) != "Mn")


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _ano(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def converter(i: dict) -> dict:
    controle = i.get("numero_controle_pncp")
    cnpj, ano, seq = i.get("orgao_cnpj"), i.get("ano"), i.get("numero_sequencial")
    return {"id": controle, "ano": _ano(ano), "titulo": i.get("title"), "objeto": " ".join(str(i.get("description") or "").split()),
            "orgao": i.get("orgao_nome"), "unidade": i.get("unidade_nome"), "municipio": i.get("municipio_nome"), "uf": i.get("uf"),
            "esfera": i.get("esfera_nome"), "modalidade": i.get("modalidade_licitacao_nome"), "situacao": i.get("situacao_nome"),
            "srp": bool(i.get("srp")), "cancelado": bool(i.get("cancelado")),
            "data_publicacao": str(i.get("data_publicacao_pncp") or "")[:16] or None,
            "data_sessao": str(i.get("data_fim_recebimento_propostas") or "")[:16] or None,
            "valor_estimado": _num(i.get("valor_total_estimado")), "valor_homologado": _num(i.get("valor_total_homologado")),
            "tem_resultado": bool(i.get("tem_resultado")), "tem_ata": bool(i.get("tem_ata_registro_preco")),
            "link": f"https://pncp.gov.br/app/editais/{cnpj}/{ano}/{seq}" if cnpj and ano and seq else None}


def pesquisar(q: str, uf: str | None = None, esfera: str | None = None, pagina: int = 1, buscar=None,
              ano_de: int | None = None, ano_ate: int | None = None, modalidade: str | None = None) -> dict:
    buscar = buscar or _buscar
    params = {"q": q, "tipos_documento": "edital", "ordenacao": "-data", "pagina": max(1, pagina), "tam_pagina": 20,
              "status": "encerradas"}
    if uf:
        params["ufs"] = uf.upper()
    if esfera in ESFERAS:
        params["esferas"] = ESFERAS[esfera]
    anos = anos_periodo(ano_de, ano_ate)
    if anos:
        params["anos"] = "|".join(map(str, anos))
    if modalidade in MODALIDADES:
        params["modalidades"] = MODALIDADES[modalidade]
    dados = buscar(BUSCA + "?" + urllib.parse.urlencode(params)) or {}
    brutos = [i for i in dados.get("items") or [] if i.get("numero_controle_pncp")]
    itens = [converter(i) for i in brutos]
    if uf:   # garante o filtro mesmo se o PNCP ignorar o parâmetro
        itens = [i for i in itens if (i["uf"] or "").upper() == uf.upper()]
    if anos:   # idem para o período
        itens = [i for i in itens if i["ano"] is None or i["ano"] in anos]
    return {"total": dados.get("total") or len(itens), "pagina": pagina, "itens": itens, "tem_mais": len(brutos) >= 20}


def _partes_contrato(controle: str):
    """"08348971000139-2-000093/2024" -> (cnpj, ano, sequencial)."""
    m = re.fullmatch(r"(\d{14})-2-0*(\d+)/(\d{4})", (controle or "").strip())
    return (m.group(1), m.group(3), m.group(2)) if m else None


def converter_contrato(i: dict) -> dict:
    p = _partes_contrato(i.get("numero_controle_pncp"))
    cnpj, ano, seq = p if p else (i.get("orgao_cnpj"), i.get("ano"), i.get("numero_sequencial"))
    ni = re.sub(r"\D", "", str(i.get("fornecedor_ni") or ""))
    return {"id": i.get("numero_controle_pncp"), "ano": _ano(ano), "titulo": i.get("title"),
            "objeto": " ".join(str(i.get("description") or "").split()),
            "orgao": i.get("orgao_nome"), "orgao_cnpj": i.get("orgao_cnpj"), "unidade": i.get("unidade_nome"),
            "municipio": i.get("municipio_nome"), "uf": i.get("uf"), "esfera": i.get("esfera_nome"),
            "fornecedor": i.get("fornecedor_nome"), "fornecedor_cnpj": ni or None,
            "valor": _num(i.get("valor_global")), "data_assinatura": str(i.get("data_assinatura") or "")[:10] or None,
            "vigencia_inicio": str(i.get("data_inicio_vigencia") or "")[:10] or None,
            "vigencia_fim": str(i.get("data_fim_vigencia") or "")[:10] or None,
            "link": f"https://pncp.gov.br/app/contratos/{cnpj}/{ano}/{int(seq)}" if cnpj and ano and str(seq or "").isdigit() else None}


def ganhador(q: str, uf: str | None = None, esfera: str | None = None, pagina: int = 1, buscar=None,
             ano_de: int | None = None, ano_ate: int | None = None, por_objeto: bool = False) -> dict:
    """Contratos assinados com a empresa vencedora (por nome ou CNPJ), no Brasil todo.
    Com por_objeto=True, procura contratos pelo que foi contratado (sem filtrar pelo nome do fornecedor)."""
    buscar = buscar or _buscar
    digitos = re.sub(r"\D", "", q)
    por_cnpj = not por_objeto and len(digitos) >= 8 and len(digitos) == len(re.sub(r"[\s./-]", "", q))
    params = {"q": digitos if por_cnpj else q, "tipos_documento": "contrato", "ordenacao": "-data",
              "pagina": max(1, pagina), "tam_pagina": 30}
    if uf:
        params["ufs"] = uf.upper()
    if esfera in ESFERAS:
        params["esferas"] = ESFERAS[esfera]
    anos = anos_periodo(ano_de, ano_ate)
    if anos:
        params["anos"] = "|".join(map(str, anos))
    dados = buscar(BUSCA + "?" + urllib.parse.urlencode(params)) or {}
    brutos = [i for i in dados.get("items") or [] if i.get("numero_controle_pncp")]
    itens = [converter_contrato(i) for i in brutos]
    # o PNCP também acha nomes parecidos ("Emk", "Emke"): fica só quem tem todas as palavras digitadas no nome
    if por_objeto:
        pass
    elif por_cnpj:
        itens = [i for i in itens if (i["fornecedor_cnpj"] or "").startswith(digitos)]
    else:
        pal = [p for p in _sem_acento(q).split() if len(p) >= 2]
        itens = [i for i in itens if all(p in _sem_acento(i["fornecedor"] or "") for p in pal)]
    if uf:
        itens = [i for i in itens if (i["uf"] or "").upper() == uf.upper()]
    if anos:
        itens = [i for i in itens if i["ano"] is None or i["ano"] in anos]
    return {"total": dados.get("total") or len(itens), "pagina": pagina, "itens": itens, "tem_mais": len(brutos) >= 30}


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
    c = buscar(acompanhamento._detalhe(base))
    if not c or not c.get("numeroControlePNCP"):
        raise LookupError("Licitação não encontrada no PNCP")
    reg = pncp.converter(c)
    pncp.salvar(banco, [reg])
    with banco.conexao() as con:
        return dict(con.execute("SELECT * FROM licitacoes WHERE id=?", (controle,)).fetchone())


def dados_contrato(controle: str, enviado: dict | None = None, buscar=None) -> dict:
    """Campos para o módulo Contratos a partir de um contrato do PNCP (consulta o PNCP; se falhar, usa o que veio da tela)."""
    buscar = buscar or _buscar
    p = _partes_contrato(controle)
    if not p:
        raise ValueError("Número do contrato inválido")
    e = enviado or {}
    c = {}
    try:
        c = buscar(f"https://pncp.gov.br/api/pncp/v1/orgaos/{p[0]}/contratos/{p[1]}/{p[2]}") or {}
    except Exception as erro:
        log.info("Contrato %s não veio do PNCP: %s", controle, erro)
    org, uni = c.get("orgaoEntidade") or {}, c.get("unidadeOrgao") or {}
    def d(v):
        v = str(v or "")[:10]
        return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) else None
    fornecedor = c.get("nomeRazaoSocialFornecedor") or e.get("fornecedor")
    ni = re.sub(r"\D", "", str(c.get("niFornecedor") or e.get("fornecedor_cnpj") or ""))
    obs = f"Importado do PNCP ({controle})."
    if fornecedor:
        obs += f" Contratado: {fornecedor}" + (f" (CNPJ/CPF {ni})" if ni else "") + "."
    orgao = org.get("razaoSocial") or e.get("orgao")
    if uni.get("nomeUnidade") and orgao and uni["nomeUnidade"].upper() != orgao.upper():
        orgao = f"{orgao} — {uni['nomeUnidade']}"
    objeto = " ".join(str(c.get("objetoContrato") or e.get("objeto") or "").split())
    return {"numero": str(c.get("numeroContratoEmpenho") or e.get("titulo") or "").strip() or None,
            "orgao": orgao, "orgao_cnpj": org.get("cnpj") or e.get("orgao_cnpj") or p[0],
            "objeto": objeto or "Contrato importado do PNCP", "processo": (str(c.get("processo") or "").strip() or None),
            "valor_inicial": _num(c.get("valorGlobal") if c.get("valorGlobal") is not None else e.get("valor")) or 0,
            "data_assinatura": d(c.get("dataAssinatura") or e.get("data_assinatura")),
            "vigencia_inicio": d(c.get("dataVigenciaInicio") or e.get("vigencia_inicio")),
            "vigencia_fim": d(c.get("dataVigenciaFim") or e.get("vigencia_fim")),
            "licitacao_id": c.get("numeroControlePncpCompra") or None,
            "observacoes": obs, "chave_externa": "pncp:" + controle}
