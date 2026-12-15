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
"""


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


def canais(banco: Banco, empresa: str, uid: int) -> list[dict]:
    """Canal geral + licitações que já têm conversa, com a última mensagem e quantas não foram lidas."""
    with banco.conexao() as con:
        rs = con.execute(
            "SELECT m.canal, max(m.id) AS ultima, count(*) AS total, "
            "sum(CASE WHEN m.id > coalesce(l.ultima_id,0) AND coalesce(m.usuario_id,0)<>? AND m.apagada=0 THEN 1 ELSE 0 END) AS nao_lidas "
            "FROM chat_mensagens m LEFT JOIN chat_lidas l ON l.usuario_id=? AND l.empresa=m.empresa AND l.canal=m.canal "
            "WHERE m.empresa=? GROUP BY m.canal ORDER BY ultima DESC", (uid, uid, empresa)).fetchall()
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
    if not any(c["canal"] == "geral" for c in saida):
        saida.insert(0, {"canal": "geral", "nao_lidas": 0, "total": 0, "ultima": None})
    else:
        saida.sort(key=lambda c: c["canal"] != "geral")
    for c in saida:
        if c["canal"] == "geral":
            c["titulo"] = "Geral da equipe"
    return saida


def nao_lidas(banco: Banco, empresa: str, uid: int) -> int:
    with banco.conexao() as con:
        return con.execute(
            "SELECT count(*) FROM chat_mensagens m LEFT JOIN chat_lidas l ON l.usuario_id=? AND l.empresa=m.empresa AND l.canal=m.canal "
            "WHERE m.empresa=? AND m.id > coalesce(l.ultima_id,0) AND coalesce(m.usuario_id,0)<>? AND m.apagada=0",
            (uid, empresa, uid)).fetchone()[0]
