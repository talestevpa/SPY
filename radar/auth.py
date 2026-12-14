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
    ("certidoes", "Certidões e documentos", "Validades, arquivos e emissão automática"),
    ("declaracoes", "Empresa e declarações", "Papel timbrado e declarações em Word"),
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


def criar_token(usuario_id: int, admin: bool, segredo: str, horas: int) -> str:
    dados = {"uid": usuario_id, "adm": admin, "exp": int(time.time()) + horas * 3600}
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
