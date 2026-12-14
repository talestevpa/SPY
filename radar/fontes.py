"""Fontes de licitações além do PNCP.

- comprasgov: dados abertos do Compras.gov.br (módulo legado), onde estão as
  licitações de estatais federais pela Lei 13.303 e as licitações antigas.
- diarios: avisos de licitação nos diários oficiais das prefeituras (Querido Diário),
  que cobre municípios pequenos que ainda não publicam no PNCP.
- petrobras: oportunidades divulgadas no Canal Fornecedor da Petrobras (Petronect).

Cada coletor devolve registros no mesmo formato do PNCP e é tolerante a falhas:
se uma fonte sair do ar ou mudar, as outras continuam funcionando.
"""
import hashlib
import html
import logging
import re
import time
import urllib.error
import urllib.parse
from datetime import date, datetime, timedelta
from html.parser import HTMLParser

from . import config
from .db import Banco
from .estatais import eh_estatal
from .pncp import _get_json, detectar_financiamento, salvar, sem_acento

log = logging.getLogger("radar.fontes")

UF_IBGE = {"11": "RO", "12": "AC", "13": "AM", "14": "RR", "15": "PA", "16": "AP", "17": "TO", "21": "MA", "22": "PI",
           "23": "CE", "24": "RN", "25": "PB", "26": "PE", "27": "AL", "28": "SE", "29": "BA", "31": "MG", "32": "ES",
           "33": "RJ", "35": "SP", "41": "PR", "42": "SC", "43": "RS", "50": "MS", "51": "MT", "52": "GO", "53": "DF"}

MESES = {"janeiro": 1, "fevereiro": 2, "marco": 3, "abril": 4, "maio": 5, "junho": 6, "julho": 7, "agosto": 8,
         "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12}

# nome da modalidade no texto -> (código PNCP aproximado, nome)
MODALIDADES_TXT = [
    (r"preg[aã]o\s+eletr", 6, "Pregão - Eletrônico"),
    (r"preg[aã]o\s+presencial", 7, "Pregão - Presencial"),
    (r"preg[aã]o", 6, "Pregão"),
    (r"concorr[eê]ncia\s+eletr", 4, "Concorrência - Eletrônica"),
    (r"concorr[eê]ncia", 5, "Concorrência"),
    (r"tomada\s+de\s+pre[cç]os", None, "Tomada de Preços"),
    (r"convite", None, "Convite"),
    (r"dispensa", 8, "Dispensa de Licitação"),
    (r"inexigibilidade", 9, "Inexigibilidade"),
    (r"credenciamento", 12, "Credenciamento"),
    (r"chamada\s+p[uú]blica|chamamento\s+p[uú]blico", None, "Chamada Pública"),
    (r"leil[aã]o", 1, "Leilão"),
    (r"\brdc\b|regime\s+diferenciado", None, "RDC"),
]


def _modalidade(texto: str) -> tuple[int | None, str | None]:
    for padrao, cod, nome in MODALIDADES_TXT:
        if re.search(padrao, texto or "", re.I):
            return cod, nome
    return None, None


def _valor(texto: str) -> float | None:
    m = re.search(r"R\$\s*([\d.]{1,15},\d{2})", texto or "")
    if not m:
        return None
    try:
        return float(m.group(1).replace(".", "").replace(",", "."))
    except ValueError:
        return None


def _data_iso(d: int, m: int, a: int, h: int = 0, mi: int = 0) -> str | None:
    if a < 100:
        a += 2000
    try:
        return datetime(a, m, d, h, mi).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _data_abertura(texto: str, nao_antes_de: str | None = None) -> str | None:
    """Procura a data da sessão/abertura num texto livre."""
    t = sem_acento(texto or "").lower()
    candidatos = []
    chave = r"(?:abertura|sessao|realiza|disputa|recebimento|entrega das propostas|propostas ate|dia)"
    for m in re.finditer(chave + r".{0,60}?(\d{1,2})[/.](\d{1,2})[/.](\d{2,4})(?:\D{0,8}(\d{1,2})\s*[h:]\s*(\d{2})?)?", t):
        d, mo, a = int(m.group(1)), int(m.group(2)), int(m.group(3))
        h = int(m.group(4)) if m.group(4) and int(m.group(4)) < 24 else 0
        mi = int(m.group(5)) if m.group(5) else 0
        candidatos.append(_data_iso(d, mo, a, h, mi))
    for m in re.finditer(chave + r".{0,60}?(\d{1,2})\s+de\s+([a-z]+)\s+de\s+(\d{4})", t):
        mo = MESES.get(m.group(2))
        if mo:
            candidatos.append(_data_iso(int(m.group(1)), mo, int(m.group(3))))
    for c in candidatos:
        if c and (not nao_antes_de or c[:10] >= nao_antes_de[:10]):
            return c
    return None


def _limpar(texto: str) -> str:
    t = html.unescape(re.sub(r"<[^>]+>", " ", texto or ""))
    return re.sub(r"\s+", " ", t).strip()


def _registro(**kw) -> dict:
    fin, tipo = detectar_financiamento(kw.get("objeto"), kw.get("informacao"))
    kw.setdefault("financiamento", fin)
    kw.setdefault("financiamento_tipo", tipo)
    kw.setdefault("estatal", 1 if eh_estatal(kw.get("orgao_nome")) else 0)
    from .pncp import origens_do_texto
    for k, v in origens_do_texto(kw.get("objeto"), kw.get("informacao")).items():
        kw.setdefault(k, v)
    return kw


# ---------------------------------------------------------------- Compras.gov.br

COMPRAS = "https://dadosabertos.compras.gov.br"


def _itens(dados) -> tuple[list, int | None]:
    if isinstance(dados, list):
        return dados, None
    if isinstance(dados, dict):
        for k in ("resultado", "data", "content", "itens"):
            if isinstance(dados.get(k), list):
                return dados[k], dados.get("totalPaginas")
    return [], None


def _uasg(banco: Banco, codigo) -> dict:
    codigo = str(codigo or "").strip()
    if not codigo:
        return {}
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM uasgs WHERE codigo=?", (codigo,)).fetchone()
    if r:
        return dict(r)
    info = {"codigo": codigo, "nome": None, "uf": None, "municipio": None}
    try:
        dados = _get_json(f"{COMPRAS}/modulo-uasg/1_consultarUasg?codigoUasg={codigo}", tentativas=2)
        itens, _ = _itens(dados)
        if itens:
            u = itens[0]
            info["nome"] = u.get("nomeUasg") or u.get("nome_uasg") or u.get("nome")
            info["uf"] = u.get("siglaUf") or u.get("sigla_uf") or u.get("uf")
            info["municipio"] = u.get("nomeMunicipioIbge") or u.get("nome_municipio") or u.get("municipio")
    except Exception as e:  # a falta do nome do órgão não impede a coleta
        log.info("UASG %s sem detalhes: %s", codigo, e)
    with banco.escrita() as con:
        con.execute("INSERT OR REPLACE INTO uasgs VALUES (:codigo, :nome, :uf, :municipio)", info)
    return info


def converter_comprasgov(i: dict, uasg: dict) -> dict | None:
    sessao = i.get("data_abertura_proposta") or i.get("data_entrega_proposta")
    sessao = sessao.replace("T", " ")[:19] if sessao else None
    if sessao and len(sessao) == 10:
        sessao += " 00:00:00"
    num = str(i.get("numero_aviso") or "")
    mod = i.get("modalidade")
    link = None
    if i.get("uasg") and mod and len(num) > 4:
        link = f"https://www.gov.br/compras/edital/{i['uasg']}-{mod}-{num[:-4]}-{num[-4:]}"
    cod_mun = str(i.get("codigo_municipio_uasg") or "")
    uf = uasg.get("uf") or (UF_IBGE.get(cod_mun[:2]) if len(cod_mun) == 7 else None)
    nome_mod = i.get("nome_modalidade") or ""
    cod_pncp, _ = _modalidade(nome_mod)
    ident = i.get("id_compra") or i.get("identificador")
    if not ident:
        return None
    return _registro(
        id=f"cg:{ident}",
        objeto=_limpar(i.get("objeto") or ""),
        informacao=_limpar(i.get("informacoes_gerais") or "")[:2000] or None,
        valor_estimado=i.get("valor_estimado_total"),
        modalidade_id=cod_pncp,
        modalidade=nome_mod.title() or None,
        srp=bool(re.search(r"registro de pre", sem_acento(i.get("objeto") or "").lower())),
        orgao_nome=uasg.get("nome") or f"UASG {i.get('uasg')}",
        unidade_nome=uasg.get("nome"),
        uf=uf,
        municipio=uasg.get("municipio"),
        municipio_ibge=cod_mun if len(cod_mun) == 7 else None,
        data_publicacao=(i.get("data_publicacao") or "")[:19].replace("T", " ") or None,
        data_abertura=(i.get("data_entrega_edital") or "")[:19].replace("T", " ") or None,
        data_sessao=sessao,
        situacao=i.get("situacao_aviso"),
        link_origem=link or "https://www.gov.br/compras/pt-br/acesso-a-informacao/consulta-detalhada",
        fonte="comprasgov",
    )


def coletar_comprasgov(banco: Banco, dias: int = 45) -> tuple[int, int]:
    hoje = date.today()
    base = {"data_publicacao_inicial": (hoje - timedelta(days=dias)).isoformat(),
            "data_publicacao_final": hoje.isoformat(), "tamanhoPagina": 500}
    total_n = total_a = 0
    pagina, usar_filtro = 1, True
    while True:
        q = dict(base, pagina=pagina)
        if usar_filtro:
            q["pertence14133"] = "false"  # só o que não está no PNCP
        try:
            dados = _get_json(f"{COMPRAS}/modulo-legado/1_consultarLicitacao?{urllib.parse.urlencode(q)}")
        except urllib.error.HTTPError as e:
            if e.code == 400 and usar_filtro:
                usar_filtro = False
                continue
            raise
        itens, paginas = _itens(dados)
        if not itens:
            break
        regs = []
        for i in itens:
            sessao = (i.get("data_abertura_proposta") or "")[:10]
            if sessao and sessao < hoje.isoformat():
                continue  # já aconteceu
            r = converter_comprasgov(i, _uasg(banco, i.get("uasg")))
            if r:
                regs.append(r)
        n, a = salvar(banco, regs)
        total_n += n
        total_a += a
        if (paginas and pagina >= paginas) or len(itens) < base["tamanhoPagina"] or pagina >= 200:
            break
        pagina += 1
        time.sleep(0.5)
    return total_n, total_a


# ---------------------------------------------------------------- Diários oficiais (Querido Diário)

QD = "https://api.queridodiario.ok.org.br"
QD_BUSCA = '"aviso de licitação" | "aviso de licitacao" | "aviso de pregão" | "edital de licitação"'


def _objeto_do_trecho(t: str) -> str:
    m = re.search(r"objeto\s*[:\-–]?\s*(.{15,500}?)(?:\.\s+[A-Z]|;|\s(?:abertura|data|valor|sess[aã]o|edital|informa)|$)", t, re.I)
    o = m.group(1).strip(" .,-") if m else t[:500]
    return o[:1].upper() + o[1:]


def converter_trecho(g: dict, trecho: str) -> dict | None:
    t = _limpar(trecho)
    if len(t) < 40 or not re.search(r"licita|preg[aã]o|concorr|tomada de pre|dispensa|credenciamento|chamada", t, re.I):
        return None
    pub = g.get("date")
    cod, nome_mod = _modalidade(t)
    ibge = str(g.get("territory_id") or "")
    h = hashlib.sha1(f"{ibge}{pub}{t[:300]}".encode()).hexdigest()[:12]
    cidade = g.get("territory_name") or ""
    return _registro(
        id=f"qd:{ibge}:{pub}:{h}",
        objeto=_objeto_do_trecho(t),
        informacao=t[:2000],
        valor_estimado=_valor(t),
        modalidade_id=cod,
        modalidade=nome_mod,
        srp=bool(re.search(r"registro de pre", sem_acento(t).lower())),
        esfera="municipal",
        orgao_nome=f"Município de {cidade}" if cidade else "Diário oficial municipal",
        uf=g.get("state_code"),
        municipio=cidade or None,
        municipio_ibge=ibge or None,
        data_publicacao=f"{pub} 00:00:00" if pub else None,
        data_sessao=_data_abertura(t, pub),
        situacao="Publicada em diário oficial",
        link_origem=g.get("url") or g.get("txt_url"),
        fonte="diario",
    )


def coletar_diarios(banco: Banco, dias: int = 4) -> tuple[int, int]:
    desde = (date.today() - timedelta(days=dias)).isoformat()
    ate = date.today().isoformat()
    total_n = total_a = 0
    offset, tamanho = 0, 100
    while True:
        q = {"querystring": QD_BUSCA, "published_since": desde, "published_until": ate, "since": desde, "until": ate,
             "excerpt_size": 800, "number_of_excerpts": 10, "pre_tags": "", "post_tags": "",
             "size": tamanho, "offset": offset}
        dados = _get_json(f"{QD}/gazettes?{urllib.parse.urlencode(q)}")
        gazetas = (dados or {}).get("gazettes") or []
        if not gazetas:
            break
        regs = []
        for g in gazetas:
            for trecho in g.get("excerpts") or []:
                r = converter_trecho(g, trecho)
                if r:
                    regs.append(r)
        n, a = salvar(banco, regs)
        total_n += n
        total_a += a
        offset += tamanho
        if offset >= ((dados or {}).get("total_gazettes") or 0) or offset >= 3000:
            break
        time.sleep(1.2)  # a API pede no máximo ~60 consultas por minuto
    return total_n, total_a


# ---------------------------------------------------------------- Petrobras

PETRO_PAGINAS = [
    "https://canalfornecedor.petrobras.com.br/pt/lives-eventos-oportunidades/oportunidades",
    "https://canalfornecedor.petrobras.com.br/en/lives-eventos-oportunidades/oportunidades",
]
PETRONECT = ("https://www.petronect.com.br/irj/go/km/docs/pccshrcontent/Site%20Content%20(Legacy)/"
             "Portal2018/pt/lista_licitacoes_publicadas_ft.html")


class _Tabelas(HTMLParser):
    """Extrai as linhas de todas as tabelas de uma página."""

    def __init__(self):
        super().__init__()
        self.linhas, self._linha, self._celula = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._linha = []
        elif tag in ("td", "th") and self._linha is not None:
            self._celula = []
        elif tag == "br" and self._celula is not None:
            self._celula.append(" ")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._celula is not None and self._linha is not None:
            self._linha.append(re.sub(r"\s+", " ", "".join(self._celula)).strip())
            self._celula = None
        elif tag == "tr" and self._linha is not None:
            if any(self._linha):
                self.linhas.append(self._linha)
            self._linha = None

    def handle_data(self, data):
        if self._celula is not None:
            self._celula.append(data)


def _baixar_html(url: str) -> str:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; Spy/1.0)",
                                               "Accept-Language": "pt-BR,pt;q=0.9"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", errors="replace")


def converter_petrobras(linhas: list[list[str]]) -> list[dict]:
    vistos, regs = set(), []
    for cel in linhas:
        texto = " ".join(cel)
        m = re.search(r"\b(70\d{8})\b", texto)
        if not m:
            continue
        num = m.group(1)
        if num in vistos:
            continue
        vistos.add(num)
        d = re.search(r"\b(\d{2})/(\d{2})/(\d{4})\b", texto)
        sessao = _data_iso(int(d.group(1)), int(d.group(2)), int(d.group(3)), 23, 59) if d else None
        outros = [c for c in cel if c and num not in c and not re.fullmatch(r"\d{2}/\d{2}/\d{4}", c)]
        objeto = max(outros, key=len) if outros else f"Oportunidade {num}"
        escopo = [c for c in outros if c != objeto]
        regs.append(_registro(
            id=f"pb:{num}",
            objeto=objeto,
            informacao=("Escopo: " + ", ".join(escopo)) if escopo else None,
            modalidade="Petronect",
            esfera="federal",
            orgao_nome="Petróleo Brasileiro S.A. – Petrobras",
            orgao_cnpj="33000167000101",
            data_sessao=sessao,
            situacao=f"Oportunidade Petronect nº {num}",
            link_origem=PETRONECT,
            fonte="petrobras",
            estatal=1,
            origens="proprio", origem_detalhe="Recursos da Petrobras", origem_fonte="texto",
        ))
    return regs


def coletar_petrobras(banco: Banco) -> tuple[int, int]:
    ultimo_erro = None
    for url in PETRO_PAGINAS:
        try:
            p = _Tabelas()
            p.feed(_baixar_html(url))
            regs = converter_petrobras(p.linhas)
            if regs:
                return salvar(banco, regs)
        except Exception as e:
            ultimo_erro = e
    if ultimo_erro:
        raise ultimo_erro
    return 0, 0


# ---------------------------------------------------------------- execução

COLETORES = {
    "comprasgov": coletar_comprasgov,
    "diarios": coletar_diarios,
    "petrobras": coletar_petrobras,
}


def rodar(banco: Banco, nome: str) -> dict:
    """Roda um coletor registrando o resultado na tabela de coletas."""
    with banco.escrita() as con:
        cid = con.execute("INSERT INTO coletas (fonte) VALUES (?)", (nome,)).lastrowid
    novas = atual = 0
    erro = None
    try:
        novas, atual = COLETORES[nome](banco)
    except Exception as e:
        erro = f"{type(e).__name__}: {e}"[:500]
        log.exception("Falha na fonte %s", nome)
    with banco.escrita() as con:
        con.execute("UPDATE coletas SET fim=datetime('now'), novas=?, atualizadas=?, erro=? WHERE id=?",
                    (novas, atual, erro, cid))
    return {"fonte": nome, "novas": novas, "atualizadas": atual, "erro": erro}
