"""Entrega de avisos: notificação no app, WhatsApp e e-mail.

Todo aviso vira uma notificação no sino do app. Além disso:
- WhatsApp: se a API oficial da Meta estiver configurada, envia sozinho;
  senão, a notificação traz um link que abre o WhatsApp com a mensagem pronta.
- E-mail: se o SMTP estiver configurado e o usuário tiver e-mail cadastrado.
"""
import json
import logging
import smtplib
import ssl
from email.message import EmailMessage

from . import auth, config, whatsapp
from .db import Banco

log = logging.getLogger("radar.avisos")


def _remetente() -> str:
    return config.SMTP_REMETENTE or config.SMTP_USUARIO


def email_configurado() -> bool:
    return bool(config.SMTP_HOST and _remetente())


def enviar_email(destino: str, assunto: str, texto: str) -> bool:
    if not (email_configurado() and destino):
        return False
    msg = EmailMessage()
    msg["From"] = f"Spy <{_remetente()}>"
    msg["To"] = destino
    msg["Subject"] = assunto
    msg.set_content(texto)
    try:
        if config.SMTP_PORTA == 465:
            with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORTA, context=ssl.create_default_context(), timeout=30) as s:
                if config.SMTP_USUARIO:
                    s.login(config.SMTP_USUARIO, config.SMTP_SENHA)
                s.send_message(msg)
        else:
            with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORTA, timeout=30) as s:
                s.starttls(context=ssl.create_default_context())
                if config.SMTP_USUARIO:
                    s.login(config.SMTP_USUARIO, config.SMTP_SENHA)
                s.send_message(msg)
        return True
    except Exception as e:
        log.warning("E-mail para %s falhou: %s", destino, e)
        return False


def notificar(banco: Banco, usuario_id: int, titulo: str, texto: str = "", link: str | None = None) -> int:
    with banco.escrita() as con:
        return con.execute(
            "INSERT INTO notificacoes (usuario_id, titulo, texto, link) VALUES (?, ?, ?, ?)",
            (usuario_id, titulo[:200], (texto or "")[:4000], link),
        ).lastrowid


def avisar(banco: Banco, usuario_id: int, titulo: str, texto: str, contato_ids: list[int] | None = None,
           avisar_eu: bool = True) -> dict:
    """Manda um aviso para o usuário (app, WhatsApp e e-mail) e para contatos escolhidos."""
    with banco.conexao() as con:
        u = con.execute("SELECT id, usuario, email, whatsapp FROM usuarios WHERE id=?", (usuario_id,)).fetchone()
        contatos = []
        if contato_ids:
            ph = ",".join("?" * len(contato_ids))
            contatos = [dict(r) for r in con.execute(
                f"SELECT id, nome, whatsapp FROM contatos WHERE usuario_id=? AND id IN ({ph})",
                [auth.dono_do_ambiente(con, usuario_id), *contato_ids])]   # contatos são da empresa
    if not u:
        return {"ok": False}
    mensagem = f"*{titulo}*\n{texto}".strip()
    destinos = []
    if avisar_eu and u["whatsapp"]:
        destinos.append(("Você", u["whatsapp"]))
    destinos += [(c["nome"], c["whatsapp"]) for c in contatos]

    resultados, links = [], []
    for nome, numero in destinos:
        r = whatsapp.enviar_texto(numero, mensagem)
        resultados.append({"nome": nome, "whatsapp": numero, **r})
        if r.get("link") and r["status"] != "enviado":
            links.append((nome, r["link"]))

    # notificação no app: se o WhatsApp não foi automático, o link já abre a conversa pronta
    link_app = links[0][1] if links else None
    extra = ""
    if len(links) > 1:
        extra = "\n\nToque para enviar no WhatsApp para: " + ", ".join(n for n, _ in links)
    if avisar_eu or links:
        notificar(banco, usuario_id, titulo, texto + extra, link_app)
        if len(links) > 1:  # um link por contato
            for nome, l in links[1:]:
                notificar(banco, usuario_id, f"Enviar para {nome}: {titulo}", texto, l)

    email_ok = enviar_email(u["email"], f"Spy · {titulo}", texto) if avisar_eu and u["email"] else False
    return {"ok": True, "whatsapp": resultados, "email": email_ok}


def lista_json(v, padrao=None):
    try:
        x = json.loads(v) if isinstance(v, str) else v
        return x if isinstance(x, list) else (padrao or [])
    except (TypeError, ValueError):
        return padrao or []
