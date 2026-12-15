"""Chat interno de cada empresa: um canal geral e um canal por licitação. Mensagens curtas, como o Twitter antigo."""
from .db import Banco

LIMITE = 140   # caracteres por mensagem

ESQUEMA = """
CREATE TABLE IF NOT EXISTS chat_mensagens (
    id          INTEGER PRIMARY KEY,
    empresa     TEXT NOT NULL,                 -- CNPJ da empresa (o ambiente)
    canal       TEXT NOT NULL,                 -- 'geral' ou o número da licitação no PNCP
    usuario_id  INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    autor       TEXT,                          -- nome guardado (fica mesmo se a pessoa sair da empresa)
    texto       TEXT NOT NULL,
    apagada     INTEGER NOT NULL DEFAULT 0,
    criada_em   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_chat_canal ON chat_mensagens(empresa, canal, id);
CREATE TABLE IF NOT EXISTS chat_lidas (
    usuario_id  INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    empresa     TEXT NOT NULL,
    canal       TEXT NOT NULL,
    ultima_id   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (usuario_id, empresa, canal)
);
CREATE TABLE IF NOT EXISTS chat_ocultos (          -- canais que a pessoa tirou da lista dela (voltam se chegar mensagem nova)
    usuario_id  INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    empresa     TEXT NOT NULL,
    canal       TEXT NOT NULL,
    ate_id      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (usuario_id, empresa, canal)
);
"""

# licitação cuja sessão já aconteceu (horário de Brasília): a conversa sai do chat e fica só na Carteira
JA_ACONTECEU = ("EXISTS (SELECT 1 FROM licitacoes lx WHERE lx.id={c} AND lx.data_sessao IS NOT NULL "
                "AND lx.data_sessao < datetime('now','-3 hours'))")
OCULTO = "EXISTS (SELECT 1 FROM chat_ocultos o WHERE o.usuario_id=? AND o.empresa=m.empresa AND o.canal=m.canal AND o.ate_id >= {ult})"


class Invalida(ValueError):
    pass


def preparar(con):
    con.executescript(ESQUEMA)


def limpar_texto(t: str) -> str:
    t = " ".join(str(t or "").replace("\r", "").split(" ")).strip()
    t = "\n".join(l.rstrip() for l in t.split("\n"))
    while "\n\n\n" in t:
        t = t.replace("\n\n\n", "\n\n")
    if not t:
        raise Invalida("Escreva a mensagem")
    if len(t) > LIMITE:
        raise Invalida(f"A mensagem passou de {LIMITE} caracteres ({len(t)}). Encurte e envie de novo.")
    return t


def _linha(r, uid: int) -> dict:
    d = dict(r)
    d["minha"] = d.get("usuario_id") == uid
    if d.pop("apagada", 0):
        d["texto"] = None
        d["apagada"] = True
    return d


def mensagens(banco: Banco, empresa: str, canal: str, uid: int, depois: int = 0, antes: int = 0, limite: int = 60) -> list[dict]:
    with banco.conexao() as con:
        if depois:
            rs = con.execute("SELECT id, canal, usuario_id, autor, texto, apagada, criada_em FROM chat_mensagens "
                             "WHERE empresa=? AND canal=? AND id>? ORDER BY id LIMIT ?", (empresa, canal, depois, limite)).fetchall()
        else:
            rs = con.execute("SELECT id, canal, usuario_id, autor, texto, apagada, criada_em FROM chat_mensagens "
                             "WHERE empresa=? AND canal=? AND (?=0 OR id<?) ORDER BY id DESC LIMIT ?",
                             (empresa, canal, antes, antes, limite)).fetchall()[::-1]
    return [_linha(r, uid) for r in rs]


def marcar_lido(banco: Banco, empresa: str, canal: str, uid: int):
    with banco.escrita() as con:
        ult = con.execute("SELECT coalesce(max(id),0) FROM chat_mensagens WHERE empresa=? AND canal=?", (empresa, canal)).fetchone()[0]
        con.execute("INSERT INTO chat_lidas (usuario_id, empresa, canal, ultima_id) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(usuario_id, empresa, canal) DO UPDATE SET ultima_id=max(ultima_id, excluded.ultima_id)",
                    (uid, empresa, canal, ult))


def enviar(banco: Banco, empresa: str, canal: str, uid: int, autor: str, texto: str) -> dict:
    t = limpar_texto(texto)
    with banco.escrita() as con:
        # freio contra mensagens em rajada (robô ou dedo preso): até 20 por minuto por pessoa
        n = con.execute("SELECT count(*) FROM chat_mensagens WHERE usuario_id=? AND criada_em > datetime('now','-1 minute')",
                        (uid,)).fetchone()[0]
        if n >= 20:
            raise Invalida("Muitas mensagens seguidas. Espere um pouco.")
        mid = con.execute("INSERT INTO chat_mensagens (empresa, canal, usuario_id, autor, texto) VALUES (?, ?, ?, ?, ?)",
                          (empresa, canal, uid, autor, t)).lastrowid
        con.execute("INSERT INTO chat_lidas (usuario_id, empresa, canal, ultima_id) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(usuario_id, empresa, canal) DO UPDATE SET ultima_id=excluded.ultima_id", (uid, empresa, canal, mid))
        r = con.execute("SELECT id, canal, usuario_id, autor, texto, apagada, criada_em FROM chat_mensagens WHERE id=?", (mid,)).fetchone()
    return _linha(r, uid)


def apagar(banco: Banco, empresa: str, mid: int, uid: int, pode_tudo: bool) -> bool:
    with banco.escrita() as con:
        r = con.execute("SELECT usuario_id FROM chat_mensagens WHERE id=? AND empresa=?", (mid, empresa)).fetchone()
        if not r or (r[0] != uid and not pode_tudo):
            return False
        con.execute("UPDATE chat_mensagens SET apagada=1, texto='' WHERE id=?", (mid,))
    return True


def apagar_varias(banco: Banco, empresa: str, ids: list[int], uid: int, pode_tudo: bool) -> list[int]:
    """Apaga de uma vez as mensagens escolhidas. Quem não é gestor só apaga as próprias. Devolve os ids apagados."""
    ids = sorted({int(i) for i in ids if int(i) > 0})[:500]
    if not ids:
        return []
    marcas = ",".join("?" * len(ids))
    with banco.escrita() as con:
        rs = con.execute(f"SELECT id, usuario_id FROM chat_mensagens WHERE empresa=? AND apagada=0 AND id IN ({marcas})",
                         (empresa, *ids)).fetchall()
        ok = [r[0] for r in rs if pode_tudo or r[1] == uid]
        if ok:
            con.execute(f"UPDATE chat_mensagens SET apagada=1, texto='' WHERE id IN ({','.join('?' * len(ok))})", ok)
    return ok


def canais(banco: Banco, empresa: str, uid: int, ocultos: bool = False) -> list[dict]:
    """Canal geral + licitações que já têm conversa, com a última mensagem e quantas não foram lidas.
    Com ocultos=True devolve só os canais que a pessoa escondeu (para poder mostrar de novo)."""
    with banco.conexao() as con:
        rs = con.execute(
            "SELECT * FROM (SELECT m.canal, max(m.id) AS ultima, count(*) AS total, "
            "sum(CASE WHEN m.id > coalesce(l.ultima_id,0) AND coalesce(m.usuario_id,0)<>? AND m.apagada=0 THEN 1 ELSE 0 END) AS nao_lidas "
            "FROM chat_mensagens m LEFT JOIN chat_lidas l ON l.usuario_id=? AND l.empresa=m.empresa AND l.canal=m.canal "
            "WHERE m.empresa=? AND (m.canal='geral' OR NOT " + JA_ACONTECEU.format(c="m.canal") + ") GROUP BY m.canal) g "
            "WHERE " + ("" if ocultos else "NOT ") + "EXISTS (SELECT 1 FROM chat_ocultos o WHERE o.usuario_id=? AND o.empresa=? "
            "AND o.canal=g.canal AND o.ate_id >= g.ultima) ORDER BY g.ultima DESC",
            (uid, uid, empresa, uid, empresa)).fetchall()
        saida = []
        for r in rs:
            u = con.execute("SELECT autor, texto, apagada, criada_em FROM chat_mensagens WHERE id=?", (r["ultima"],)).fetchone()
            c = {"canal": r["canal"], "nao_lidas": r["nao_lidas"] or 0, "total": r["total"],
                 "ultima": {"autor": u["autor"], "texto": None if u["apagada"] else u["texto"], "criada_em": u["criada_em"]}}
            if r["canal"] != "geral":
                lic = con.execute("SELECT objeto, orgao_nome, data_sessao FROM licitacoes WHERE id=?", (r["canal"],)).fetchone()
                c["titulo"] = (lic["objeto"] if lic else "Licitação " + r["canal"])
                c["orgao"] = lic["orgao_nome"] if lic else None
                c["data_sessao"] = lic["data_sessao"] if lic else None
            saida.append(c)
        # canal geral sem nenhuma mensagem: aparece, a não ser que a pessoa tenha escondido
        if not any(c["canal"] == "geral" for c in saida) and not con.execute(
                "SELECT 1 FROM chat_mensagens WHERE empresa=? AND canal='geral' LIMIT 1", (empresa,)).fetchone():
            geral_oculto = bool(con.execute("SELECT 1 FROM chat_ocultos WHERE usuario_id=? AND empresa=? AND canal='geral'",
                                            (uid, empresa)).fetchone())
            if geral_oculto == ocultos:
                saida.insert(0, {"canal": "geral", "nao_lidas": 0, "total": 0, "ultima": None})
    saida.sort(key=lambda c: c["canal"] != "geral")
    for c in saida:
        if c["canal"] == "geral":
            c["titulo"] = "Geral da equipe"
    return saida


def nao_lidas(banco: Banco, empresa: str, uid: int) -> int:
    with banco.conexao() as con:
        return con.execute(
            "SELECT count(*) FROM chat_mensagens m LEFT JOIN chat_lidas l ON l.usuario_id=? AND l.empresa=m.empresa AND l.canal=m.canal "
            "WHERE m.empresa=? AND m.id > coalesce(l.ultima_id,0) AND coalesce(m.usuario_id,0)<>? AND m.apagada=0 "
            "AND (m.canal='geral' OR NOT " + JA_ACONTECEU.format(c="m.canal") + ") AND NOT " + OCULTO.format(ult="m.id"),
            (uid, empresa, uid, uid)).fetchone()[0]


def _lista(lista) -> list[str]:
    return [c for c in dict.fromkeys(str(c) for c in lista or []) if c][:200]


def ocultar_canais(banco: Banco, empresa: str, lista: list[str], uid: int) -> list[str]:
    """Esconde canais só da lista desta pessoa. O canal volta sozinho se chegar mensagem nova."""
    lista = _lista(lista)
    with banco.escrita() as con:
        for c in lista:
            ult = con.execute("SELECT coalesce(max(id),0) FROM chat_mensagens WHERE empresa=? AND canal=?", (empresa, c)).fetchone()[0]
            con.execute("INSERT INTO chat_ocultos (usuario_id, empresa, canal, ate_id) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(usuario_id, empresa, canal) DO UPDATE SET ate_id=excluded.ate_id", (uid, empresa, c, ult))
    return lista


def mostrar_canais(banco: Banco, empresa: str, lista: list[str], uid: int) -> list[str]:
    lista = _lista(lista)
    if lista:
        with banco.escrita() as con:
            con.execute(f"DELETE FROM chat_ocultos WHERE usuario_id=? AND empresa=? AND canal IN ({','.join('?' * len(lista))})",
                        (uid, empresa, *lista))
    return lista


def apagar_canais(banco: Banco, empresa: str, lista: list[str]) -> list[str]:
    """Apaga a conversa inteira dos canais para toda a empresa (só gestor). O canal geral fica, vazio."""
    lista = _lista(lista)
    if lista:
        marcas = ",".join("?" * len(lista))
        with banco.escrita() as con:
            for t in ("chat_mensagens", "chat_lidas", "chat_ocultos"):
                con.execute(f"DELETE FROM {t} WHERE empresa=? AND canal IN ({marcas})", (empresa, *lista))
    return lista


def contagem(banco: Banco, empresa: str, lista: list[str]) -> dict:
    """Quantas mensagens (não apagadas) cada licitação tem na conversa da empresa — para o botão 💬 na Carteira."""
    lista = [c for c in lista if c][:1000]
    if not lista:
        return {}
    with banco.conexao() as con:
        return {c: n for c, n in con.execute(
            f"SELECT canal, count(*) FROM chat_mensagens WHERE empresa=? AND apagada=0 AND canal IN ({','.join('?' * len(lista))}) GROUP BY canal",
            (empresa, *lista))}
