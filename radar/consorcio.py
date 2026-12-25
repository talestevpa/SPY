"""Se a licitação aceita empresas reunidas em consórcio.

Lê o texto do aviso ou do edital inteiro (sem IA) e procura as frases de praxe:
"é vedada a participação de empresas reunidas em consórcio", "será permitida a
participação de consórcios" etc.

Regra de segurança: o Spy só afirma "aceita" ou "não aceita" quando o texto diz isso
sem contradição. Se o edital fala de consórcio mas não de forma clara, ou se diz
coisas diferentes em lugares diferentes, a resposta é CONFERIR — nunca um palpite.
"""
import re

PERMITIDO, VEDADO, NAO_INFORMADO, CONFERIR = "permitido", "vedado", "nao_informado", "conferir"

_DE = "áàâãäéèêëíìîïóòôõöúùûüçñÁÀÂÃÄÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇÑ"
_PARA = "aaaaaeeeeiiiiooooouuuucnaaaaaeeeeiiiiooooouuuucn"
_TAB = str.maketrans(_DE, _PARA)

_ORGAO = re.compile(r"(?:o|os|a|as)?\s*(intermunicipal|interfederativ|public|de saude|de desenvolvimento|regional|metropolitan|"
                    r"de municipios|multifinalitari)")
_VEDA = re.compile(r"vedad|proibid|impedid|nao (?:sera|serao|e|sao|ficara|fica|esta|estao) (?:permitid|admitid|aceit|autorizad)|"
                   r"nao (?:podera|poderao) participar|nao se admit|nao admit|nao e admissivel|nao sera aceit|nao e aceit")
_PERMITE = re.compile(r"(?:sera|serao|e|sao|fica|ficam|esta|estao) (?:permitid|admitid|aceit|autorizad)|permitida a participacao|"
                      r"admitida a participacao|poderao participar|podera participar|admite-se|admitir-se-a|e facultad|permite-se|"
                      r"autorizada a participacao")


_TEM = re.compile(r"cons[oóòôõö]r[cç][iíìîï]", re.I)


def plano(t: str) -> str:
    """Minúsculas sem acento, com o MESMO tamanho do texto original (para recortar o trecho certo)."""
    return (t or "").translate(_TAB).lower()


def analisar_texto(texto: str) -> dict:
    """Lê o texto e devolve {situacao, trecho, menciona}.

    situacao: permitido / vedado (texto claro e sem contradição), nao_informado (a palavra
    consórcio nem aparece como regra de participação) ou conferir (aparece, mas sem frase
    decisiva, ou com frases que se contradizem).
    """
    original = texto or ""
    if not _TEM.search(original):   # quase todos os avisos nem falam de consórcio: não gasta tempo com eles
        return {"situacao": NAO_INFORMADO, "trecho": None, "menciona": None}
    p = plano(original)
    votos = {PERMITIDO: 0, VEDADO: 0}
    trechos: dict[str, str] = {}
    menciona = None
    for m in re.finditer(r"consorci", p):
        i = m.start()
        resto = p[m.end():m.end() + 40]
        if _ORGAO.match(resto):
            continue                                       # "Consórcio Intermunicipal..." é o órgão, não a regra
        if menciona is None:
            menciona = " ".join(original[max(0, i - 160):m.end() + 160].split())
        antes = p[max(0, i - 400):i]
        # só a frase atual e as anteriores do MESMO item (para no começo de outro item numerado, ex.: "9.2 ")
        corte = list(re.finditer(r"(?:^|\n|\.\s)\s*\d+(?:\.\d+)+[.)]?\s", antes))
        if corte and len(antes) - corte[-1].start() < len(antes):
            antes = antes[corte[-1].start():]
        depois = re.split(r"[.;]\s|\n\s*\d+(?:\.\d+)*[.)]?\s", p[m.end():m.end() + 120])[0]   # só a mesma frase
        cand = []
        for rx, sit in ((_VEDA, VEDADO), (_PERMITE, PERMITIDO)):
            for x in rx.finditer(antes):
                cand.append((len(antes) - x.end(), sit))
            for x in rx.finditer(depois[:80]):
                cand.append((x.start() + 5, sit))
        if not cand:
            continue
        dist, sit = min(cand, key=lambda c: (c[0], c[1] != VEDADO))
        if dist > 330:
            continue
        votos[sit] += 1
        if sit not in trechos:
            ini = max(0, i - min(dist + 40, 260))
            trechos[sit] = " ".join(original[ini:m.end() + 90].split())
    if votos[PERMITIDO] and votos[VEDADO]:
        return {"situacao": CONFERIR, "menciona": menciona,
                "trecho": f"O edital diz coisas diferentes. Num ponto: “{trechos[VEDADO]}” Em outro: “{trechos[PERMITIDO]}”"}
    if votos[VEDADO] or votos[PERMITIDO]:
        sit = VEDADO if votos[VEDADO] else PERMITIDO
        return {"situacao": sit, "trecho": trechos[sit], "menciona": menciona}
    if menciona:
        return {"situacao": CONFERIR, "trecho": menciona, "menciona": menciona}
    return {"situacao": NAO_INFORMADO, "trecho": None, "menciona": None}


def detectar(texto: str) -> tuple[str, str | None]:
    r = analisar_texto(texto)
    return r["situacao"], r["trecho"]


def do_aviso(lic: dict) -> str | None:
    """Situação só pelo aviso (objeto + informação complementar), quando ele é claro. Senão None (ver o edital)."""
    sit, _ = detectar(f"{lic.get('objeto') or ''}\n{lic.get('informacao') or ''}")
    return sit if sit in (PERMITIDO, VEDADO) else None
