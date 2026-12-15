"""Análise do edital com IA (Claude, da Anthropic).

Baixa o edital publicado no PNCP (PDF, Word ou ZIP), extrai o texto e pede um
resumo estruturado: objeto, prazos, habilitação, declarações exigidas e
pontos de atenção. O resultado fica guardado para não pagar duas vezes.
"""
import base64
import io
import json
import logging
import re
import urllib.error
import urllib.request
import zipfile

from . import config, pncp
from .declaracoes import ORDEM as DECLARACOES

log = logging.getLogger("radar.ia")

LIMITE_ARQUIVO = 30 * 1024 * 1024
LIMITE_TEXTO = 180_000  # caracteres enviados à IA (editais muito longos são cortados)


class SemChave(Exception):
    pass


class FalhaIA(Exception):
    pass


def configurada() -> bool:
    return bool(config.ANTHROPIC_API_KEY)


# ---------------------------------------------------------------- edital → texto

def _baixar(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Spy/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        dados = r.read(LIMITE_ARQUIVO + 1)
    if len(dados) > LIMITE_ARQUIVO:
        raise FalhaIA("O arquivo do edital é grande demais para analisar (mais de 30 MB)")
    return dados


def _tipo(dados: bytes) -> str:
    if dados[:5] == b"%PDF-":
        return "pdf"
    if dados[:2] == b"PK":
        try:
            nomes = zipfile.ZipFile(io.BytesIO(dados)).namelist()
        except zipfile.BadZipFile:
            return "?"
        return "docx" if "word/document.xml" in nomes else "zip"
    return "?"


def texto_pdf(dados: bytes, limite: int = LIMITE_TEXTO) -> str:
    from pypdf import PdfReader
    leitor = PdfReader(io.BytesIO(dados))
    partes, total = [], 0
    for pag in leitor.pages:
        try:
            t = pag.extract_text() or ""
        except Exception:
            t = ""
        partes.append(t)
        total += len(t)
        if total > limite:
            break
    return "\n".join(partes)


def texto_docx(dados: bytes) -> str:
    import docx
    d = docx.Document(io.BytesIO(dados))
    linhas = [p.text for p in d.paragraphs]
    for tab in d.tables:
        for lin in tab.rows:
            linhas.append(" | ".join(c.text for c in lin.cells))
    return "\n".join(linhas)


def _peso_nome(nome: str) -> int:
    n = nome.lower()
    return (3 if "edital" in n else 0) + (1 if "termo" in n or "referencia" in n or "referência" in n else 0)


def texto_arquivo(dados: bytes, nome: str = "", limite: int = LIMITE_TEXTO, max_zip: int = 3) -> tuple[str, bytes | None]:
    """Devolve (texto, pdf_original_se_houver)."""
    tipo = _tipo(dados)
    if tipo == "pdf":
        return texto_pdf(dados, limite), dados
    if tipo == "docx":
        return texto_docx(dados), None
    if tipo == "zip":
        z = zipfile.ZipFile(io.BytesIO(dados))
        candidatos = [i for i in z.infolist() if not i.is_dir() and re.search(r"\.(pdf|docx)$", i.filename, re.I)
                      and i.file_size < LIMITE_ARQUIVO]
        candidatos.sort(key=lambda i: (_peso_nome(i.filename), i.file_size), reverse=True)
        textos, pdf = [], None
        for i in candidatos[:max_zip]:
            t, p = texto_arquivo(z.read(i), i.filename, limite)
            textos.append(f"===== {i.filename} =====\n{t}")
            pdf = pdf or p
            if sum(len(x) for x in textos) > limite:
                break
        return "\n\n".join(textos), pdf
    raise FalhaIA("Formato do edital não reconhecido (esperado PDF, Word ou ZIP)")


LIMITE_COMPLETO = 2_000_000   # caracteres lidos de cada arquivo para a conferência (o edital inteiro)
MAX_ARQUIVOS = 8              # edital, termo de referência, projeto básico e anexos


class Material:
    """Tudo o que foi lido de uma licitação: o aviso e o texto INTEIRO de cada arquivo do edital."""

    def __init__(self, base: str):
        self.base = base
        self.partes: list[tuple[str, str]] = []
        self.pdf: bytes | None = None
        self.falhas: list[str] = []

    @property
    def leu_edital(self) -> bool:
        return bool(self.partes) or bool(self.pdf)

    @property
    def completo(self) -> str:
        return "\n\n".join(f"===== {n} =====\n{t}" for n, t in self.partes)

    @property
    def escaneado(self) -> bool:
        """Edital em imagem (sem texto): a busca no texto não vale, só a leitura da IA no PDF."""
        return bool(self.pdf) and len(self.completo.strip()) < 3000

    @property
    def fonte(self) -> str:
        if not self.leu_edital:
            return "Dados do aviso (o edital não estava disponível para leitura)"
        nomes = ", ".join(n for n, _ in self.partes) or "PDF escaneado"
        return f"Edital: {nomes}" + (f" (não abriu: {', '.join(self.falhas)})" if self.falhas else "")


def obter_material(lic: dict) -> Material:
    base = (f"Objeto: {lic.get('objeto')}\nÓrgão: {lic.get('orgao_nome')}\nModalidade: {lic.get('modalidade')}\n"
            f"Local: {lic.get('municipio')}/{lic.get('uf')}\nValor estimado: {lic.get('valor_estimado')}\n"
            f"Abertura: {lic.get('data_sessao')}\nInformações: {lic.get('informacao') or ''}")
    m = Material(base)
    if (lic.get("fonte") or "pncp") != "pncp":
        return m
    try:
        arquivos = [a for a in pncp.arquivos_edital(lic) if a.get("url")]
    except Exception as e:
        log.warning("Arquivos do PNCP indisponíveis: %s", e)
        arquivos = []
    arquivos.sort(key=lambda a: _peso_nome(f"{a.get('titulo', '')} {a.get('tipo', '')}"), reverse=True)
    for a in arquivos[:MAX_ARQUIVOS]:
        nome = a.get("titulo") or a.get("tipo") or a["url"]
        try:
            texto, pdf = texto_arquivo(_baixar(a["url"]), nome, LIMITE_COMPLETO, max_zip=MAX_ARQUIVOS)
        except Exception as e:
            log.warning("Não deu para ler %s: %s", a.get("url"), e)
            m.falhas.append(str(nome))
            continue
        if texto.strip():
            m.partes.append((str(nome), texto))
        if pdf and not m.pdf:
            m.pdf = pdf
    return m


_CHAVES = re.compile(r"consorci|qualificac\w* tecnic|capacidade tecnic|tecnico[- ]?operacional|tecnico[- ]?profissional|atestad|"
                     r"acervo|\bcats?\b|certidao de acervo|parcelas? de maior relevancia|parcela relevante|responsav\w* tecnic|"
                     r"\bcrea\b|\bcau\b|\bcrt\b|conselho (?:regional|profissional)|entidade profissional competente")


def trechos_chave(texto: str, limite: int = 160_000) -> tuple[str, bool]:
    """Junta as partes do edital que falam de consórcio, atestados e acervo (com folga antes e depois).
    Devolve (texto, cortou?)."""
    from .consorcio import plano
    p = plano(texto)
    janelas = []
    for m in _CHAVES.finditer(p):
        ini, fim = max(0, m.start() - 1500), min(len(p), m.end() + 3000)
        if janelas and ini <= janelas[-1][1]:
            janelas[-1][1] = max(janelas[-1][1], fim)
        else:
            janelas.append([ini, fim])
    saida, total, cortou = [], 0, False
    for ini, fim in janelas:
        if total + (fim - ini) > limite:
            cortou = True
            break
        saida.append(texto[ini:fim])
        total += fim - ini
    return "\n[...]\n".join(saida), cortou


def _selecionar(texto: str, limite: int) -> tuple[str, bool]:
    """Para a análise geral: o edital inteiro se couber; se for longo demais, o começo + as partes de habilitação."""
    if len(texto) <= limite:
        return texto, False
    chave, _ = trechos_chave(texto, limite // 2)
    return texto[: limite - len(chave) - 20] + "\n[...]\n" + chave, True


def obter_texto(lic: dict) -> tuple[str, str, bytes | None]:
    """Compatibilidade: texto para a análise geral, fonte e PDF."""
    m = obter_material(lic)
    texto, _ = _selecionar(m.completo, LIMITE_TEXTO)
    return m.base + ("\n\n" + texto if texto else ""), m.fonte, m.pdf


# ---------------------------------------------------------------- IA

INSTRUCOES = """Você é um especialista em licitações públicas no Brasil (Lei 14.133/2021, Lei 13.303/2016, LC 123/2006).
Leia o material abaixo e responda SOMENTE com um JSON válido, sem texto antes ou depois, neste formato:
{
 "resumo": "3 a 6 frases em português simples: o que está sendo comprado, quem compra, quando e como é a disputa",
 "objeto": "objeto resumido",
 "orgao": "órgão licitante",
 "numero": "número da licitação/pregão, ex.: 90012/2026 (ou null)",
 "processo": "número do processo administrativo (ou null)",
 "modalidade": "ex.: Pregão Eletrônico",
 "criterio_julgamento": "ex.: menor preço por item",
 "data_abertura": "data e hora da sessão no formato AAAA-MM-DD HH:MM (ou null)",
 "plataforma": "onde acontece a disputa, ex.: Compras.gov.br, BLL, Licitanet (ou null)",
 "valor_estimado": "valor total estimado em reais, como texto (ou 'sigiloso' ou null)",
 "participacao_me_epp": "exclusiva ME/EPP, cota reservada, ampla ou não informado",
 "registro_de_precos": true ou false,
 "prazo_entrega_execucao": "prazo de entrega ou execução (ou null)",
 "vigencia": "vigência do contrato ou da ata (ou null)",
 "garantia": "garantia de proposta/contrato exigida (ou null)",
 "visita_tecnica": "obrigatória, facultativa ou não exigida, com detalhes",
 "amostra": "se exige amostra ou prova de conceito, com detalhes (ou null)",
 "habilitacao": {
   "juridica": ["..."], "fiscal_trabalhista": ["..."], "economico_financeira": ["..."], "tecnica": ["..."]
 },
 "declaracoes_exigidas": ["use somente estas chaves quando aplicável: %s"],
 "outras_declaracoes": ["declarações exigidas que não estão na lista acima"],
 "pontos_de_atencao": ["riscos, exigências incomuns, prazos curtos, penalidades relevantes"],
 "prazos_importantes": ["impugnação até ..., esclarecimentos até ..., envio de proposta até ..."],
 "fonte_recursos": {
   "origens": ["use somente: proprio (recursos do próprio órgão/ente), federal (transferência da União: convênio, fundo a fundo, FNDE, SUS, emenda), estadual (transferência do Estado), emprestimo (operação de crédito: BID, BIRD, CAF, BNDES etc.)"],
   "financiador": "banco ou organismo financiador, se houver (ou null)",
   "programa": "programa, convênio ou fundo citado (ou null)",
   "detalhe": "trecho curto da dotação orçamentária/fonte de recursos do edital (ou null)"
 }
}
Se uma informação não estiver no material, use null ou lista vazia. Não invente."""


def _chamar(conteudo: list[dict]) -> str:
    if not configurada():
        raise SemChave("A análise com IA ainda não foi configurada no servidor")
    corpo = {"model": config.ANTHROPIC_MODELO, "max_tokens": 6000,
             "messages": [{"role": "user", "content": conteudo}]}
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=json.dumps(corpo).encode(), method="POST",
        headers={"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detalhe = e.read().decode(errors="replace")[:300]
        log.warning("IA respondeu %s: %s", e.code, detalhe)
        raise FalhaIA({401: "A chave da IA está incorreta", 429: "Limite de uso da IA atingido; tente daqui a pouco",
                       529: "A IA está sobrecarregada; tente daqui a pouco"}.get(e.code, f"A IA respondeu com erro {e.code}"))
    except (urllib.error.URLError, TimeoutError) as e:
        raise FalhaIA(f"Não consegui falar com a IA: {e}")
    return "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")


def ler_json(texto: str) -> dict:
    t = texto.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    ini, fim = t.find("{"), t.rfind("}")
    if ini < 0 or fim < ini:
        raise FalhaIA("A IA não devolveu um resumo no formato esperado")
    try:
        d = json.loads(t[ini:fim + 1])
    except json.JSONDecodeError:
        raise FalhaIA("A IA não devolveu um resumo no formato esperado")
    d["declaracoes_exigidas"] = [c for c in (d.get("declaracoes_exigidas") or []) if c in DECLARACOES]
    return d


def analisar(lic: dict) -> tuple[dict, str]:
    m = obter_material(lic)
    texto, cortou = _selecionar(m.completo, LIMITE_TEXTO)
    instrucoes = INSTRUCOES % ", ".join(DECLARACOES)
    conteudo: list[dict] = []
    # PDF escaneado (sem texto): manda o próprio arquivo para a IA ler as páginas
    if m.pdf and m.escaneado and len(m.pdf) < 20 * 1024 * 1024:
        conteudo.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                         "data": base64.b64encode(m.pdf).decode()}})
    conteudo.append({"type": "text", "text": instrucoes + "\n\n===== MATERIAL =====\n" + m.base + "\n\n" + texto})
    analise = ler_json(_chamar(conteudo))
    analise["verificacao"] = verificar(m, analise)
    if cortou:
        analise["edital_longo"] = True
    return analise, m.fonte


# ---------------------------------------------------------------- conferência: consórcio e acervo

INSTRUCOES_VERIFICA = """Você confere editais de licitação no Brasil. Abaixo estão os TRECHOS do edital (e anexos, como o termo
de referência) que falam de consórcio, qualificação técnica, atestados e acervo técnico.
Responda SOMENTE com um JSON válido, neste formato:
{
 "consorcio": {"situacao": "permitido" | "vedado" | "nao_informado", "item": "número do item/subitem ou null",
               "trecho_literal": "a frase do edital que decide, copiada EXATAMENTE (ou null)"},
 "atestados_empresa": [{"servico": "...", "quantidade_minima": "como está no texto, com unidade, ou null",
                        "parcela_relevante": true/false, "item": "número do item/subitem ou null",
                        "trecho_literal": "cópia EXATA do trecho que exige este atestado"}],
 "acervo_profissional": [{"servico": "...", "profissional": "engenheiro civil, arquiteto... ou null",
                          "quantidade_minima": "ou null", "item": "ou null", "trecho_literal": "cópia EXATA"}],
 "registro_conselho": {"texto": "registro exigido (CREA, CAU, CRA...)", "trecho_literal": "cópia EXATA"} ou null,
 "vinculo_profissional": {"texto": "como comprovar o vínculo do responsável técnico", "trecho_literal": "cópia EXATA"} ou null,
 "contradicoes": ["onde o edital e o termo de referência (ou dois itens) dizem coisas diferentes sobre estes assuntos"]
}
Regras obrigatórias:
- "trecho_literal" é copiado palavra por palavra do texto abaixo (até 400 caracteres), sem resumir, corrigir ou juntar frases
  de lugares diferentes. Um sistema confere cada trecho no edital e descarta o que não bater.
- Atestado da EMPRESA (capacidade técnico-operacional) é diferente do acervo/CAT do PROFISSIONAL (técnico-profissional).
  Se o edital não separar, coloque em "atestados_empresa" e diga isso em "contradicoes".
- "quantidade_minima" exatamente como no texto (ex.: "50% (cinquenta por cento) da área", "2.000 m²"). Não calcule.
- Consórcio: "nao_informado" só se o texto não falar de consórcio como regra de participação. Não aplique a lei por conta própria.
- Não inclua nada que não esteja escrito. Se faltar, use null ou lista vazia."""


def _norm(t: str) -> str:
    from .consorcio import plano
    t = plano(t or "").replace("-\n", "")
    return " ".join(re.sub(r"[^0-9a-z]+", " ", t).split())


def confere_trecho(trecho: str | None, alvo_norm: str) -> bool:
    """O trecho citado está mesmo no edital? Aceita só pequenas diferenças de quebra de linha/pontuação do PDF."""
    n = _norm(trecho or "")
    if len(n) < 20:
        return False
    if n in alvo_norm:
        return True
    w = n.split()
    if len(w) < 8:
        return False
    grams = [" ".join(w[i:i + 5]) for i in range(len(w) - 4)]
    return sum(g in alvo_norm for g in grams) / len(grams) >= 0.9


def _numeros(t: str | None) -> set[str]:
    return {re.sub(r"\D", "", x) for x in re.findall(r"\d[\d.,]*", t or "")} - {""}


def confere_quantidade(qtd: str | None, trecho: str | None) -> bool:
    """Todo número da quantidade mínima precisa aparecer no próprio trecho citado."""
    return _numeros(qtd) <= _numeros(trecho)


def verificar(m: "Material", analise: dict | None = None) -> dict:
    """Segunda leitura, só das partes de consórcio e acervo, com cada informação conferida no texto do edital.
    Tudo que não for comprovado pelo texto fica marcado como 'conferir'."""
    from . import consorcio as cons
    res: dict = {"escaneado": m.escaneado, "leu_edital": m.leu_edital}
    local = cons.analisar_texto(m.completo) if m.leu_edital and not m.escaneado else None
    if not m.leu_edital or m.escaneado:
        res["consorcio"] = {"situacao": cons.CONFERIR, "conferido": False,
                            "motivo": "edital escaneado (imagem): confira no PDF" if m.escaneado else "o edital não estava disponível"}
        res["itens_conferidos"] = False
        return res
    trechos, cortou = trechos_chave(m.completo)
    res["cortou"] = cortou
    res["menciona_acervo"] = bool(re.search(r"atestad|acervo|\bcats?\b|qualificac\w* tecnic|capacidade tecnic", _norm(trechos)))
    alvo = _norm(m.completo)
    v: dict = {}
    if trechos.strip():
        try:
            v = ler_json_livre(_chamar([{"type": "text", "text": INSTRUCOES_VERIFICA + "\n\n===== TRECHOS DO EDITAL =====\n" + trechos}]))
        except FalhaIA as e:
            log.warning("Conferência de acervo/consórcio falhou: %s", e)
            res["falhou"] = str(e)
    # consórcio: IA (com trecho comprovado) e busca no texto inteiro precisam concordar
    ci = v.get("consorcio") if isinstance(v.get("consorcio"), dict) else {}
    sit_ia = ci.get("situacao") if ci.get("situacao") in (cons.PERMITIDO, cons.VEDADO, cons.NAO_INFORMADO) else None
    ia_ok = sit_ia in (cons.PERMITIDO, cons.VEDADO) and confere_trecho(ci.get("trecho_literal"), alvo)
    sit_local = local["situacao"]
    if ia_ok and sit_local in (sit_ia, cons.CONFERIR):
        c = {"situacao": sit_ia, "conferido": True, "trecho": ci.get("trecho_literal"), "item": ci.get("item")}
    elif ia_ok and sit_local != sit_ia:
        c = {"situacao": cons.CONFERIR, "conferido": False, "trecho": ci.get("trecho_literal"), "item": ci.get("item"),
             "motivo": "a leitura da IA e a busca no texto discordam", "outro_trecho": local.get("trecho")}
    elif sit_local in (cons.PERMITIDO, cons.VEDADO):          # a IA não comprovou o que disse: vale o texto
        c = {"situacao": sit_local, "conferido": True, "trecho": local["trecho"]}
    elif sit_local == cons.NAO_INFORMADO:
        c = {"situacao": cons.NAO_INFORMADO, "conferido": True,
             "motivo": "a palavra consórcio não aparece como regra de participação em nenhum arquivo lido"}
    else:
        c = {"situacao": cons.CONFERIR, "conferido": False, "trecho": local.get("trecho") or ci.get("trecho_literal"),
             "motivo": "o edital fala de consórcio, mas não de forma clara"}
    if m.falhas and c["situacao"] == cons.NAO_INFORMADO:
        c = {"situacao": cons.CONFERIR, "conferido": False, "motivo": f"não consegui abrir {', '.join(m.falhas)}"}
    res["consorcio"] = c
    # acervo: cada exigência só vale com o trecho achado no edital e a quantidade dentro do trecho
    def marcar(lista):
        saida = []
        for x in lista if isinstance(lista, list) else []:
            if not isinstance(x, dict) or not x.get("servico"):
                continue
            ok_t = confere_trecho(x.get("trecho_literal"), alvo)
            ok_q = confere_quantidade(x.get("quantidade_minima"), x.get("trecho_literal"))
            x["conferido"] = ok_t and ok_q
            if not ok_t:
                x["motivo"] = "trecho não encontrado no edital"
            elif not ok_q:
                x["motivo"] = "a quantidade não aparece no trecho"
            saida.append(x)
        return saida
    res["atestados_empresa"] = marcar(v.get("atestados_empresa"))
    res["acervo_profissional"] = marcar(v.get("acervo_profissional"))
    for k in ("registro_conselho", "vinculo_profissional"):
        x = v.get(k)
        if isinstance(x, dict) and x.get("texto"):
            x["conferido"] = confere_trecho(x.get("trecho_literal"), alvo)
            res[k] = x
    res["contradicoes"] = [c for c in (v.get("contradicoes") or []) if isinstance(c, str)][:10]
    res["itens_conferidos"] = not res.get("falhou")
    return res


def ler_json_livre(texto: str) -> dict:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", texto.strip())
    ini, fim = t.find("{"), t.rfind("}")
    try:
        return json.loads(t[ini:fim + 1])
    except (ValueError, json.JSONDecodeError):
        raise FalhaIA("A IA não devolveu a conferência no formato esperado")


INSTRUCOES_CONTRATO = """Você lê contratos administrativos brasileiros (Lei 14.133/2021 e 8.666/1993).
Extraia os dados do contrato abaixo e responda SOMENTE com um JSON válido, sem comentários, neste formato:
{
 "numero": "número do contrato, ex. 012/2026",
 "orgao": "órgão contratante",
 "orgao_cnpj": "CNPJ do contratante",
 "objeto": "objeto do contrato, resumido em até 300 caracteres",
 "processo": "número do processo administrativo",
 "modalidade": "modalidade da licitação que originou o contrato",
 "valor_inicial": 0.0,
 "data_assinatura": "AAAA-MM-DD",
 "vigencia_inicio": "AAAA-MM-DD",
 "vigencia_fim": "AAAA-MM-DD",
 "gestor_nome": "gestor do contrato pelo órgão",
 "gestor_email": "e-mail do gestor, se houver",
 "fiscal_nome": "fiscal do contrato",
 "data_base": "AAAA-MM-DD da data-base do reajuste (data do orçamento ou da proposta), se houver",
 "indice_reajuste": "índice de reajuste (IPCA, INPC, IGP-M, INCC...), se houver",
 "itens": [{"numero": "1", "descricao": "...", "unidade": "un", "quantidade": 0, "valor_unitario": 0.0}]
}
Use null quando a informação não estiver no texto. Valores numéricos sem "R$" e com ponto decimal.
Se a vigência estiver em meses/dias a partir de uma data, calcule a data final."""


def ler_contrato(dados: bytes, nome: str = "") -> dict:
    """Lê o PDF/Word de um contrato e devolve os campos para preencher o cadastro."""
    if len(dados) > LIMITE_ARQUIVO:
        raise FalhaIA("O arquivo é grande demais (máximo 30 MB)")
    texto, pdf = texto_arquivo(dados, nome)
    texto = (texto or "")[:LIMITE_TEXTO]
    conteudo: list[dict] = []
    if pdf and len(texto.strip()) < 1500 and len(pdf) < 20 * 1024 * 1024:
        conteudo.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                         "data": base64.b64encode(pdf).decode()}})
    elif len(texto.strip()) < 200:
        raise FalhaIA("Não consegui ler o texto desse arquivo")
    conteudo.append({"type": "text", "text": INSTRUCOES_CONTRATO + "\n\n===== CONTRATO =====\n" + texto})
    t = _chamar(conteudo).strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    ini, fim = t.find("{"), t.rfind("}")
    try:
        d = json.loads(t[ini:fim + 1])
    except (ValueError, json.JSONDecodeError):
        raise FalhaIA("A IA não devolveu os dados no formato esperado")
    itens = [i for i in (d.pop("itens", None) or []) if isinstance(i, dict) and i.get("descricao")]
    campos = {k: v for k, v in d.items() if v not in (None, "", "null")}
    return {"dados": campos, "itens": itens[:500]}
