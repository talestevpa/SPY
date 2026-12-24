"""Login: senhas com scrypt e tokens assinados (sem dependências externas)."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time

from .db import Banco

# Módulos que o administrador libera por usuário (o administrador sempre tem todos)
MODULOS = [
    ("licitacoes", "Licitações", "Busca, funil, alertas e origem dos recursos"),
    ("ia", "Análise com IA", "Resumo do edital feito por inteligência artificial"),
    ("contratos", "Contratos", "Vigência, aditivos, planilha, financeiro e comunicações"),
    ("agenda", "Agenda", "Eventos e lembretes por WhatsApp e e-mail"),
    ("certidoes", "Documentação da empresa", "Habilitação completa: certidões, CNPJs, documentos e pasta pronta"),
    ("declaracoes", "Declarações em Word", "Papel timbrado e declarações de habilitação"),
    ("contatos", "Contatos de WhatsApp", "Cadastro de contatos e envio de licitações"),
]
CHAVES_MODULOS = [m[0] for m in MODULOS]


def modulos_de(row) -> list[str]:
    """Lista de módulos liberados (None no banco = todos)."""
    if not row:
        return []
    r = dict(row)
    if r.get("admin"):
        return list(CHAVES_MODULOS)
    try:
        lista = json.loads(r.get("modulos")) if r.get("modulos") else None
    except (TypeError, ValueError):
        lista = None
    if lista is None:
        return list(CHAVES_MODULOS)
    return [m for m in CHAVES_MODULOS if m in lista]


def tem_modulo(row, modulo: str) -> bool:
    return bool(row) and dict(row).get("ativo", 1) != 0 and modulo in modulos_de(row)


def modulos_efetivos(row, modulos_empresa: str | None = None) -> list[str]:
    """Acesso em dois níveis: primeiro o que a EMPRESA (CNPJ) tem liberado, depois o que o USUÁRIO tem dentro disso.
    O usuário master (admin) tem tudo."""
    mods = modulos_de(row)
    if not row or dict(row).get("admin") or not modulos_empresa:
        return mods
    try:
        emp = json.loads(modulos_empresa)
    except (TypeError, ValueError):
        return mods
    if not isinstance(emp, list):
        return mods
    return [m for m in mods if m in emp]


def dono_do_ambiente(con, uid: int, cnpj: str | None = None, admin: bool | None = None) -> int:
    """Os dados da empresa ficam no nome de quem cuida da conta (gestor) e valem para toda a equipe do CNPJ."""
    if admin is None:
        r = con.execute("SELECT cnpj, admin FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not r:
            return uid
        cnpj, admin = r[0], bool(r[1])
    if admin or not cnpj:
        return uid
    r = con.execute("SELECT id FROM usuarios WHERE cnpj=? AND admin=0 AND gestor=1 ORDER BY id LIMIT 1", (cnpj,)).fetchone()
    return r[0] if r else uid


def mods_do_usuario(con, row) -> list[str]:
    """Módulos liberados: os da empresa e, dentro deles, os da pessoa."""
    d = dict(row)
    emp = None
    if not d.get("admin") and d.get("cnpj"):
        a = con.execute("SELECT modulos FROM assinantes WHERE cnpj=?", (d["cnpj"],)).fetchone()
        emp = a[0] if a else None
    return modulos_efetivos(d, emp)


def equipe_do_ambiente(con, dono: int, modulo: str) -> list[int]:
    """Quem deve ser avisado sobre um dado da empresa guardado no nome de `dono`:
    as pessoas ativas do mesmo ambiente que têm o módulo. Nunca alguém de outra empresa."""
    r = con.execute("SELECT id, cnpj, admin, modulos, ativo FROM usuarios WHERE id=?", (dono,)).fetchone()
    if not r:
        return []
    gente = [r]
    if r["cnpj"] and not r["admin"]:
        gente = con.execute("SELECT id, cnpj, admin, modulos, ativo FROM usuarios WHERE cnpj=? AND admin=0 ORDER BY id",
                            (r["cnpj"],)).fetchall()
    return [p["id"] for p in gente if p["ativo"] and dono_do_ambiente(con, p["id"], p["cnpj"], bool(p["admin"])) == dono
            and modulo in mods_do_usuario(con, p)]


def limpar_modulos(lista) -> str | None:
    """Guarda a escolha: None quando todos estão marcados (novos módulos entram liberados)."""
    if lista is None:
        return None
    escolhidos = [m for m in CHAVES_MODULOS if m in lista]
    return None if len(escolhidos) == len(CHAVES_MODULOS) else json.dumps(escolhidos)


def hash_senha(senha: str) -> str:
    sal = os.urandom(16)
    h = hashlib.scrypt(senha.encode(), salt=sal, n=2**14, r=8, p=1)
    return f"scrypt${sal.hex()}${h.hex()}"


def conferir_senha(senha: str, guardado: str) -> bool:
    try:
        _, sal, h = guardado.split("$")
        novo = hashlib.scrypt(senha.encode(), salt=bytes.fromhex(sal), n=2**14, r=8, p=1)
        return hmac.compare_digest(novo.hex(), h)
    except ValueError:
        return False


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def criar_token(usuario_id: int, admin: bool, segredo: str, horas: int, sid: str | None = None) -> str:
    dados = {"uid": usuario_id, "adm": admin, "exp": int(time.time()) + horas * 3600}
    if sid:
        dados["sid"] = sid   # sessão (aparelho) — permite limitar o uso simultâneo
    corpo = _b64(json.dumps(dados, separators=(",", ":")).encode())
    assinatura = _b64(hmac.new(segredo.encode(), corpo.encode(), hashlib.sha256).digest())
    return f"{corpo}.{assinatura}"


def ler_token(token: str, segredo: str) -> dict | None:
    try:
        corpo, assinatura = token.split(".")
    except ValueError:
        return None
    esperado = _b64(hmac.new(segredo.encode(), corpo.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(esperado, assinatura):
        return None
    dados = json.loads(_unb64(corpo))
    if dados.get("exp", 0) < time.time():
        return None
    return dados


def garantir_admin(banco: Banco, usuario: str, senha: str) -> str | None:
    """Cria o administrador na primeira execução. Devolve a senha gerada, se gerou uma."""
    with banco.escrita() as con:
        if con.execute("SELECT 1 FROM usuarios WHERE admin=1").fetchone():
            return None
        gerada = None
        if not senha:
            senha = gerada = secrets.token_urlsafe(12)
        con.execute(
            "INSERT INTO usuarios (usuario, senha_hash, admin) VALUES (?, ?, 1)",
            (usuario, hash_senha(senha)),
        )
        return gerada


def autenticar(banco: Banco, usuario: str, senha: str) -> dict | None:
    with banco.conexao() as con:
        login = (usuario or "").strip()
        r = con.execute("SELECT * FROM usuarios WHERE email=? ORDER BY id LIMIT 1", (login.lower(),)).fetchone() \
            or con.execute("SELECT * FROM usuarios WHERE usuario=?", (login,)).fetchone()
    if r and conferir_senha(senha, r["senha_hash"]):
        return dict(r)
    # mesmo tempo de resposta com ou sem usuário, para não revelar quem existe
    if not r:
        conferir_senha(senha, "scrypt$" + "00" * 16 + "$00")
    return None


# ---------------------------------------------------------------- verificação em duas etapas (TOTP, RFC 6238)
import struct


def novo_segredo_2fa() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _codigo_totp(segredo: str, passo: int) -> str:
    chave = base64.b32decode(segredo + "=" * (-len(segredo) % 8), casefold=True)
    h = hmac.new(chave, struct.pack(">Q", passo), "sha1").digest()
    o = h[-1] & 0x0F
    return f"{(struct.unpack('>I', h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


def conferir_2fa(segredo: str | None, codigo: str | None, agora: float | None = None) -> bool:
    """Aceita o código atual e os de 30 s antes/depois (relógio do celular adiantado ou atrasado)."""
    codigo = "".join(c for c in str(codigo or "") if c.isdigit())
    if not segredo or len(codigo) != 6:
        return False
    passo = int((agora if agora is not None else time.time()) // 30)
    return any(hmac.compare_digest(_codigo_totp(segredo, passo + d), codigo) for d in (-1, 0, 1))


def uri_2fa(segredo: str, conta: str) -> str:
    from urllib.parse import quote
    return f"otpauth://totp/Spy:{quote(conta)}?secret={segredo}&issuer=Spy&digits=6&period=30"


def qr_svg(texto: str) -> str | None:
    try:
        import segno
    except ImportError:
        return None
    return segno.make(texto, error="m").svg_inline(scale=5, dark="#0d2740", light="#ffffff")


def desligar_2fa(banco: Banco, email: str) -> bool:
    """Socorro para quem perdeu o celular: python -m radar.auth desligar-2fa email@empresa.com"""
    with banco.escrita() as con:
        return con.execute("UPDATE usuarios SET totp_segredo=NULL, totp_ativo=0 WHERE lower(email)=lower(?) OR usuario=?",
                           (email, email)).rowcount > 0


if __name__ == "__main__":
    import sys
    from . import config as _cfg
    if len(sys.argv) == 3 and sys.argv[1] == "desligar-2fa":
        print("Verificação em duas etapas desligada." if desligar_2fa(Banco(_cfg.DB_PATH), sys.argv[2]) else "Usuário não encontrado.")
    else:
        print("Uso: python -m radar.auth desligar-2fa email@empresa.com")
