"""Cópia de segurança completa (dados dos clientes + arquivos enviados), conferida e mandada para fora do servidor.

O que vai: contas, assinaturas, carteira, contratos, documentos, histórico de preços e os arquivos enviados.
O que não vai: a base de licitações abertas (o Spy baixa de novo das fontes oficiais) e as chaves dos serviços pagos.

Destino: qualquer armazenamento compatível com S3 (Backblaze B2, Cloudflare R2, Amazon S3...). Ficam 31 cópias, uma por dia do mês.

Para voltar uma cópia, com o Spy parado:
    docker compose run --rm -v /root/copia.zip:/tmp/copia.zip:ro api python -m radar.copia restaurar /tmp/copia.zip
"""
import hashlib
import hmac
import http.client
import logging
import os
import re
import sqlite3
import sys
import tempfile
import threading
import urllib.parse
import zipfile
from datetime import datetime

from . import agenda, config
from .db import Banco

log = logging.getLogger("radar.copia")

SEM_DADOS = {"itens", "fornecedor_cache", "compras_cache", "cadastros_pendentes", "sessoes", "coletas", "uasgs"}
_trava = threading.Lock()


class ErroCopia(Exception):
    """Falha com mensagem pronta para mostrar."""


# ---------------------------------------------------------------- montar e conferir

def _enxugar(origem: str, destino: str):
    """Banco menor, só com o que não dá para baixar de novo."""
    con = sqlite3.connect(destino)
    try:
        con.execute("ATTACH DATABASE ? AS o", (origem,))
        tabelas = con.execute("SELECT name, sql FROM o.sqlite_master WHERE type='table' AND sql IS NOT NULL "
                              "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%\\_fts%' ESCAPE '\\'").fetchall()
        for nome, sql in tabelas:
            if nome in SEM_DADOS:
                continue   # o Spy recria a tabela vazia ao abrir
            con.execute(sql)
            onde = " WHERE id IN (SELECT licitacao_id FROM o.salvos)" if nome == "licitacoes" else ""
            con.execute(f'INSERT INTO main."{nome}" SELECT * FROM o."{nome}"{onde}')
        # sem as chaves dos serviços pagos; e as marcas da coleta zeradas, para baixar as licitações de novo
        con.execute("DELETE FROM main.controle WHERE chave LIKE 'cfg:%' OR chave LIKE 'pncp:%' OR chave LIKE 'vigia:%' OR chave LIKE 'copia:%'")
        con.execute("UPDATE main.licitacoes SET itens_ok=NULL, itens_tentado=NULL")
        con.commit()
    finally:
        con.close()


def conferir(caminho: str) -> dict:
    """Abre a cópia de verdade: confere o ZIP, a integridade do banco e conta o que tem dentro."""
    with zipfile.ZipFile(caminho) as z, tempfile.TemporaryDirectory(dir=os.path.dirname(caminho) or None) as tmp:
        ruim = z.testzip()
        if ruim:
            raise ErroCopia(f"Arquivo danificado na cópia: {ruim}")
        z.extract("spy.db", tmp)
        con = sqlite3.connect(os.path.join(tmp, "spy.db"))
        try:
            r = con.execute("PRAGMA integrity_check").fetchone()[0]
            if r != "ok":
                raise ErroCopia(f"Banco da cópia com defeito: {r[:200]}")
            n = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("usuarios", "assinantes", "contratos", "documentos")}
        finally:
            con.close()
        n["arquivos"] = sum(1 for x in z.namelist() if x.startswith("arquivos/"))
    if not n["usuarios"]:
        raise ErroCopia("A cópia saiu sem nenhum usuário")
    return n


def montar(banco: Banco, novo: bool = False) -> tuple[str, dict]:
    """Gera backups/spy-completa.zip a partir do backup do dia. Só troca a anterior depois de conferir a nova."""
    base = agenda.fazer_backup(banco) if novo else agenda.ultimo_backup(banco) or agenda.fazer_backup(banco)
    pasta = os.path.dirname(base)
    destino = os.path.join(pasta, "spy-completa.zip")
    with _trava, tempfile.TemporaryDirectory(dir=pasta) as tmp:
        menor, parcial = os.path.join(tmp, "spy.db"), os.path.join(tmp, "copia.zip")
        _enxugar(base, menor)
        with zipfile.ZipFile(parcial, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
            z.write(menor, "spy.db")
            for raiz, _, nomes in os.walk(config.ARQUIVOS):
                for n in nomes:
                    cam = os.path.join(raiz, n)
                    try:
                        z.write(cam, "arquivos/" + os.path.relpath(cam, config.ARQUIVOS).replace(os.sep, "/"))
                    except FileNotFoundError:
                        pass   # apagado enquanto a cópia era feita
        os.remove(menor)
        n = conferir(parcial)
        os.replace(parcial, destino)
    return destino, n


# ---------------------------------------------------------------- mandar para fora (S3)

def configurada() -> bool:
    return all(getattr(config, k, "") for k in ("COPIA_ENDERECO", "COPIA_BALDE", "COPIA_CHAVE", "COPIA_SEGREDO"))


def _regiao(host: str) -> str:
    """Tira a região do endereço: s3.us-west-004.backblazeb2.com, s3.sa-east-1.amazonaws.com. No Cloudflare R2 é "auto"."""
    m = re.match(r"s3[.-]([a-z0-9-]+)\.(?:backblazeb2|amazonaws)\.com$", host)
    return m.group(1) if m else ("auto" if host.endswith(".r2.cloudflarestorage.com") else "us-east-1")


def assinar(metodo: str, host: str, caminho: str, regiao: str, chave: str, segredo: str, sha: str, quando: datetime,
            extras: dict | None = None) -> dict:
    """Cabeçalhos da assinatura AWS versão 4."""
    amz, dia = quando.strftime("%Y%m%dT%H%M%SZ"), quando.strftime("%Y%m%d")
    cab = {"host": host, "x-amz-content-sha256": sha, "x-amz-date": amz, **(extras or {})}
    nomes = ";".join(sorted(cab))
    canon = "\n".join([metodo, caminho, "", *[f"{k}:{cab[k]}" for k in sorted(cab)], "", nomes, sha])
    escopo = f"{dia}/{regiao}/s3/aws4_request"
    texto = "\n".join(["AWS4-HMAC-SHA256", amz, escopo, hashlib.sha256(canon.encode()).hexdigest()])
    k = ("AWS4" + segredo).encode()
    for parte in (dia, regiao, "s3", "aws4_request", texto):
        k = hmac.new(k, parte.encode(), hashlib.sha256).digest()
    cab["authorization"] = f"AWS4-HMAC-SHA256 Credential={chave}/{escopo},SignedHeaders={nomes},Signature={k.hex()}"
    return cab


def _pedir(metodo: str, nome: str, arquivo: str | None = None):
    end = config.COPIA_ENDERECO if "://" in config.COPIA_ENDERECO else "https://" + config.COPIA_ENDERECO
    host = urllib.parse.urlparse(end).netloc
    if not end.startswith("https://") or not host:
        raise ErroCopia("O endereço do armazenamento precisa começar com https://")
    caminho = "/" + urllib.parse.quote(config.COPIA_BALDE) + "/" + urllib.parse.quote(nome)
    h = hashlib.sha256()
    if arquivo:
        with open(arquivo, "rb") as f:
            for bloco in iter(lambda: f.read(1 << 20), b""):
                h.update(bloco)
    cab = assinar(metodo, host, caminho, _regiao(host), config.COPIA_CHAVE, config.COPIA_SEGREDO, h.hexdigest(), datetime.utcnow())
    if arquivo:
        cab["content-length"] = str(os.path.getsize(arquivo))
    con = http.client.HTTPSConnection(host, timeout=120)
    corpo = open(arquivo, "rb") if arquivo else None
    try:
        con.request(metodo, caminho, body=corpo, headers=cab)
        r = con.getresponse()
        return r.status, r.read(2000).decode("utf-8", "replace"), {k.lower(): v for k, v in r.getheaders()}
    except OSError as e:
        raise ErroCopia(f"O armazenamento não respondeu ({e})")
    finally:
        con.close()
        if corpo:
            corpo.close()


def mandar(arquivo: str) -> str:
    """Envia e confere o tamanho do que chegou. Uma cópia por dia do mês (a do mês passado é trocada)."""
    nome = f"spy-dia-{agenda.agora_br().day:02d}.zip"
    st, texto, _ = _pedir("PUT", nome, arquivo)
    if st >= 300:
        cod = re.search(r"<Code>(.*?)</Code>", texto)
        raise ErroCopia(f"O armazenamento recusou a cópia (erro {st}{': ' + cod.group(1) if cod else ''}). Confira endereço, nome e chaves.")
    st, _, cab = _pedir("HEAD", nome)
    if st != 200 or int(cab.get("content-length") or -1) != os.path.getsize(arquivo):
        raise ErroCopia("A cópia foi enviada, mas não chegou inteira")
    return nome


# ---------------------------------------------------------------- rotina

def _marcar(banco: Banco, **v):
    with banco.escrita() as con:
        for k, x in v.items():
            con.execute("INSERT INTO controle (chave, valor) VALUES (?, ?) ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor", ("copia:" + k, x))


def situacao(banco: Banco) -> dict:
    with banco.conexao() as con:
        d = {r[0][6:]: r[1] for r in con.execute("SELECT chave, valor FROM controle WHERE chave LIKE 'copia:%'")}
    return {"fora_ligada": configurada(), "local_em": d.get("local"), "fora_em": d.get("fora"), "erro": d.get("erro") or None,
            "resumo": d.get("resumo")}


def rodar(banco: Banco, novo: bool = False) -> dict:
    """Monta, confere e manda para fora (se o armazenamento estiver ligado). Falhou: avisa o dono."""
    try:
        cam, n = montar(banco, novo)
        mb = os.path.getsize(cam) / 1048576
        agora = datetime.utcnow().isoformat(sep=" ", timespec="seconds")
        _marcar(banco, local=agora, resumo=f"{n['assinantes']} empresas, {n['usuarios']} usuários, {n['contratos']} contratos, "
                                           f"{n['documentos']} documentos e {n['arquivos']} arquivos ({mb:.1f} MB)".replace(".", ","))
        if configurada():
            mandar(cam)
            _marcar(banco, fora=agora)
        _marcar(banco, erro="")
    except Exception as e:
        log.exception("Cópia de segurança falhou")
        msg = str(e) if isinstance(e, ErroCopia) else f"{type(e).__name__}: {e}"[:300]
        _marcar(banco, erro=msg)
        from . import vigia
        vigia.avisar_donos(banco, "A cópia de segurança do Spy falhou", msg + "\nVeja em Administração › Cópia de segurança.")
    return situacao(banco)


def restaurar(caminho: str, trocar: bool = False) -> dict:
    """Põe uma cópia no lugar do banco. O banco e os arquivos atuais nunca são apagados: ficam guardados com outro nome."""
    n = conferir(caminho)
    db, arq = config.DB_PATH, config.ARQUIVOS
    if os.path.exists(db) and not trocar:
        raise ErroCopia(f"Já existe um banco em {db}. Para trocar (o atual fica guardado), repita com --trocar")
    marca = datetime.now().strftime("%Y%m%d-%H%M%S")
    os.makedirs(os.path.dirname(db) or ".", exist_ok=True)
    for velho in (db, db + "-wal", db + "-shm", arq):
        if os.path.exists(velho):
            os.rename(velho, f"{velho}.antes-{marca}")
    with zipfile.ZipFile(caminho) as z:
        with z.open("spy.db") as de, open(db, "wb") as para:
            while bloco := de.read(1 << 20):
                para.write(bloco)
        raiz = os.path.realpath(arq)
        for nome in z.namelist():
            if not nome.startswith("arquivos/") or nome.endswith("/"):
                continue
            destino = os.path.realpath(os.path.join(raiz, nome[9:]))
            if not destino.startswith(raiz + os.sep):
                raise ErroCopia(f"Caminho estranho na cópia: {nome}")
            os.makedirs(os.path.dirname(destino), exist_ok=True)
            with z.open(nome) as de, open(destino, "wb") as para:
                while bloco := de.read(1 << 20):
                    para.write(bloco)
    b = Banco(db)   # recria as tabelas e índices que não vão na cópia
    with b.escrita() as con:
        for t in ("licitacoes_fts", "resultados_fts"):
            con.execute(f"INSERT INTO {t}({t}) VALUES('rebuild')")
    return n


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("restaurar", "conferir"):
        sys.exit("Uso: python -m radar.copia conferir|restaurar ARQUIVO.zip [--trocar]")
    try:
        print("Cópia boa:" if sys.argv[1] == "conferir" else "Restaurada:",
              conferir(sys.argv[2]) if sys.argv[1] == "conferir" else restaurar(sys.argv[2], "--trocar" in sys.argv))
    except (ErroCopia, zipfile.BadZipFile, KeyError, OSError) as e:
        sys.exit(f"Não deu certo: {e}")
