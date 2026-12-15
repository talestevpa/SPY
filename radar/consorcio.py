"""Se a licitação aceita empresas reunidas em consórcio.

Lê o texto do aviso ou do edital (sem IA, de graça) e procura as frases de praxe:
"é vedada a participação de empresas reunidas em consórcio", "será permitida a
participação de consórcios" etc. A análise com IA, quando feita, tem a palavra final.
"""
import re
import unicodedata

PERMITIDO, VEDADO, NAO_INFORMADO = "permitido", "vedado", "nao_informado"

_ORGAO = re.compile(r"\s*(intermunicipal|interfederativo|publico|de saude|de desenvolvimento|regional|metropolitano)")
_VEDA = re.compile(r"vedad|proibid|impedid|nao (?:sera|serao|e|sao|ficara|fica) (?:permitid|admitid|aceit)|"
                   r"nao (?:podera|poderao) participar|nao se admit|nao admit|nao serao admitid|nao e permitid|nao sera aceit|nao e aceit")
_PERMITE = re.compile(r"(?:sera|serao|e|sao|fica|ficam) (?:permitid|admitid|aceit)|permitida a participacao|admitida a participacao|"
                      r"poderao participar|podera participar|admite-se|admitir-se-a|e facultad|permite-se|autorizada a participacao")


def _plano(t: str) -> str:
    """Minúsculas sem acento, mantendo o mesmo tamanho do texto original (para recortar o trecho)."""
    t = unicodedata.normalize("NFD", t or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return t.lower()


def detectar(texto: str) -> tuple[str, str | None]:
    """Devolve (situação, trecho do texto que decidiu)."""
    original = unicodedata.normalize("NFC", texto or "")
    plano = _plano(original)
    if len(plano) != len(original):          # segurança: se o tamanho mudou, recorta do texto sem acento
        original = plano
    votos = {PERMITIDO: 0, VEDADO: 0}
    trechos: dict[str, str] = {}
    for m in re.finditer(r"consorci", plano):
        i = m.start()
        if _ORGAO.match(plano, m.end() + 1 if plano[m.end():m.end() + 1] in "oa" else m.end()):
            continue                                       # "Consórcio Intermunicipal..." é o órgão, não a regra
        antes = plano[max(0, i - 400):i]
        depois = plano[m.end():m.end() + 120]
        if not re.search(r"particip|admit|permit|vedad|aceit|proib|reunid|empresa", antes[-250:] + depois):
            continue
        # vale a frase mais próxima da palavra "consórcio" (antes dela, ou logo depois)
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
        votos[sit] += 2 if dist < 120 else 1
        if sit not in trechos:
            ini = max(0, i - min(dist + 40, 260))
            trechos[sit] = " ".join(original[ini:m.end() + 90].split())
    if not votos[PERMITIDO] and not votos[VEDADO]:
        return NAO_INFORMADO, None
    sit = VEDADO if votos[VEDADO] >= votos[PERMITIDO] else PERMITIDO
    return sit, trechos.get(sit)


def do_aviso(lic: dict) -> str | None:
    """Situação só pelo texto do aviso (objeto + informação complementar). None se o aviso não fala de consórcio."""
    sit, _ = detectar(f"{lic.get('objeto') or ''}\n{lic.get('informacao') or ''}")
    return None if sit == NAO_INFORMADO else sit


def da_analise(analise: dict) -> tuple[str, str | None] | None:
    c = analise.get("consorcio") if isinstance(analise, dict) else None
    if not isinstance(c, dict):
        return None
    p = c.get("permitido")
    sit = PERMITIDO if p is True else VEDADO if p is False else NAO_INFORMADO
    return sit, (c.get("detalhe") or None)
