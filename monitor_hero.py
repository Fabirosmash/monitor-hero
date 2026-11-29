#!/usr/bin/env python3
"""
Monitor do item [100.000] Moeda Hero Points (id 40111) no Hero Saga.

Envia alerta no Telegram quando:
  - Venda Por = RMT  e  Valor < LIMITE_RMT
  - Venda Por = Zeny (qualquer valor)

Cada oferta é avisada uma única vez enquanto estiver à venda (sem spam a cada
5 minutos). Se a oferta sumir e voltar, avisa de novo.

v3: leitura mais robusta (tabela OU qualquer bloco com link de loja),
    distingue "sem lojas abertas" de "página bloqueada/mudou" e registra
    no log o que o site devolveu quando algo dá errado.

Dependências:  pip install requests beautifulsoup4
"""

import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ===================== CONFIGURAÇÃO =====================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "COLE_AQUI_O_TOKEN_DO_BOT")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "COLE_AQUI_SEU_CHAT_ID")

ITEM_URL = "https://rpgherosaga.com/?module=item&action=view&id=40111"
NOME_ITEM = "Moeda Hero Points"
LIMITE_RMT = 46  # alerta quando valor RMT for MENOR que isso

STATE_FILE = Path(__file__).with_name("monitor_hero_state.json")
# ========================================================

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    "Referer": "https://rpgherosaga.com/?module=item",
}


class PaginaInesperada(Exception):
    """A página veio, mas não parece a página do item (bloqueio, erro, mudança)."""


def enviar_telegram(texto: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    r = requests.post(
        url,
        data={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": texto,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=20,
    )
    r.raise_for_status()


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def numero(texto: str):
    """Primeiro número do texto: '45 RMT'->45 ; '45,00'->45.0 ; '1.500.000 z'->1500000"""
    m = re.search(r"\d[\d.]*(?:,\d+)?", texto or "")
    if not m:
        return None
    s = m.group(0).replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def baixar_pagina() -> requests.Response:
    """Baixa a página com até 3 tentativas."""
    ultimo_erro = None
    for tentativa in range(1, 4):
        try:
            r = requests.get(ITEM_URL, headers=HEADERS, timeout=30)
            if r.status_code == 200:
                return r
            ultimo_erro = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            ultimo_erro = str(e)
        print(f"Tentativa {tentativa} falhou: {ultimo_erro}")
        time.sleep(5)
    raise PaginaInesperada(f"Não consegui baixar a página ({ultimo_erro})")


def diagnostico(r: requests.Response, soup: BeautifulSoup) -> str:
    titulo = soup.title.get_text(strip=True) if soup.title else "(sem título)"
    texto = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    sinais = [s for s in ("cloudflare", "just a moment", "captcha", "access denied",
                          "forbidden", "manuten", "login", "entrar")
              if s in texto.lower()]
    return (
        f"HTTP {r.status_code} | URL final: {r.url} | título: {titulo!r} | "
        f"{len(r.text)} bytes | sinais: {sinais or 'nenhum'} | "
        f"início do texto: {texto[:300]!r}"
    )


# ---------- leitura das ofertas ----------

def ler_tabela(soup):
    """Formato clássico: <table> com cabeçalho Loja/Valor/Qtd/Venda Por."""
    for t in soup.find_all("table"):
        linhas = t.find_all("tr")
        if not linhas:
            continue
        cab = [c.get_text(" ", strip=True).lower() for c in linhas[0].find_all(["th", "td"])]
        if not any("venda" in c for c in cab):
            continue

        def col(nome):
            for i, c in enumerate(cab):
                if nome in c:
                    return i
            return None

        i_loja, i_valor, i_qtd, i_venda = col("loja"), col("valor"), col("qtd"), col("venda")
        if None in (i_loja, i_valor, i_venda):
            continue
        ofertas = []
        for tr in linhas[1:]:
            cels = tr.find_all("td")
            if len(cels) <= max(x for x in (i_loja, i_valor, i_qtd, i_venda) if x is not None):
                continue
            link = cels[i_loja].find("a")
            ofertas.append({
                "loja": cels[i_loja].get_text(" ", strip=True),
                "link": link["href"] if link and link.has_attr("href") else ITEM_URL,
                "valor_txt": cels[i_valor].get_text(" ", strip=True),
                "valor": numero(cels[i_valor].get_text()),
                "qtd": cels[i_qtd].get_text(" ", strip=True) if i_qtd is not None else "?",
                "venda_por": cels[i_venda].get_text(" ", strip=True),
            })
        return ofertas
    return None


RE_PRECO = re.compile(r"(\d[\d.,]*)\s*(RMT|Zeny|z)\b", re.I)


def ler_por_links(soup):
    """Plano B (se a tabela virar cards/divs): acha cada link de loja e lê o
    bloco em volta dele procurando 'NN RMT' / 'NN Zeny'."""
    ofertas, vistos = [], set()
    for a in soup.find_all("a", href=re.compile(r"action=viewshop")):
        href = a["href"]
        if href in vistos:
            continue
        bloco = a
        for _ in range(6):  # sobe até achar um bloco que contenha o preço
            bloco = bloco.parent
            if bloco is None:
                break
            txt = bloco.get_text(" ", strip=True)
            if RE_PRECO.search(txt.replace(a.get_text(" ", strip=True), "")):
                break
        if bloco is None:
            continue
        txt = bloco.get_text(" ", strip=True).replace(a.get_text(" ", strip=True), " ")
        m = RE_PRECO.search(txt)
        if not m:
            continue
        moeda = "Zeny" if m.group(2).lower() in ("zeny", "z") else "RMT"
        # "Venda Por" explícito, se existir no bloco
        if re.search(r"\bzeny\b", txt, re.I):
            moeda = "Zeny"
        vistos.add(href)
        ofertas.append({
            "loja": a.get_text(" ", strip=True),
            "link": href,
            "valor_txt": m.group(0),
            "valor": numero(m.group(1)),
            "qtd": "?",
            "venda_por": moeda,
        })
    return ofertas or None


def buscar_ofertas():
    """Retorna lista de ofertas ([] = página ok, mas sem lojas abertas).
    Levanta PaginaInesperada se a página não parecer a do item."""
    r = baixar_pagina()
    soup = BeautifulSoup(r.text, "html.parser")

    ofertas = ler_tabela(soup)
    if ofertas is not None:
        print("Formato lido: tabela")
        return ofertas

    ofertas = ler_por_links(soup)
    if ofertas is not None:
        print("Formato lido: blocos com link de loja (plano B)")
        return ofertas

    texto = soup.get_text(" ", strip=True).lower()
    if NOME_ITEM.lower() in texto:
        # É a página do item, só que sem nenhuma loja vendendo agora
        print("Página do item OK, mas nenhuma loja aberta no momento.")
        print("Diagnóstico:", diagnostico(r, soup))
        return []

    raise PaginaInesperada(diagnostico(r, soup))


# ---------- regras e estado ----------

def interessa(o) -> bool:
    venda = o["venda_por"].strip().lower()
    if "zeny" in venda:
        return True
    if "rmt" in venda and o["valor"] is not None and o["valor"] < LIMITE_RMT:
        return True
    return False


def carregar_estado():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {"avisados": [], "erro_estrutura": False}


def salvar_estado(estado):
    STATE_FILE.write_text(json.dumps(estado, ensure_ascii=False, indent=2))


def chave(o):
    return f'{o["link"]}|{o["valor_txt"]}|{o["venda_por"]}'


def main():
    estado = carregar_estado()

    try:
        ofertas = buscar_ofertas()
    except PaginaInesperada as e:
        print("PÁGINA INESPERADA:", e)
        # Avisa só uma vez até voltar ao normal
        if not estado.get("erro_estrutura"):
            enviar_telegram(
                "⚠️ <b>Monitor Hero Points</b>: o site devolveu uma página que não "
                "reconheço (bloqueio, manutenção ou mudança de layout).\n\n"
                f"<code>{esc(str(e)[:600])}</code>\n\n{ITEM_URL}"
            )
            estado["erro_estrutura"] = True
            salvar_estado(estado)
        return

    if estado.get("erro_estrutura"):
        enviar_telegram("✅ Monitor Hero Points voltou a ler a página normalmente.")
    estado["erro_estrutura"] = False

    print(f"{len(ofertas)} oferta(s) lida(s) | limite RMT < {LIMITE_RMT}")
    for o in ofertas:
        print(
            f'  [{"ALERTA" if interessa(o) else "ignora"}] '
            f'valor_txt={o["valor_txt"]!r} -> valor={o["valor"]} | '
            f'venda_por={o["venda_por"]!r} | loja={o["loja"]!r}'
        )

    boas = [o for o in ofertas if interessa(o)]
    ja_avisados = set(estado.get("avisados", []))
    novas = [o for o in boas if chave(o) not in ja_avisados]

    if novas:
        partes = ["🔔 <b>[100.000] Moeda Hero Points</b>\n"]
        for o in novas:
            tag = "💰 ZENY" if "zeny" in o["venda_por"].lower() else "📉 RMT barato"
            partes.append(
                f'{tag}: <b>{esc(o["valor_txt"])}</b> (qtd {esc(o["qtd"])})\n'
                f'Loja: <a href="{urljoin(ITEM_URL, o["link"])}">{esc(o["loja"])}</a>\n'
            )
        partes.append(ITEM_URL)
        enviar_telegram("\n".join(partes))
        print(f"Alerta enviado: {len(novas)} oferta(s).")
    else:
        print("Nada novo.")

    estado["avisados"] = sorted(chave(o) for o in boas)
    salvar_estado(estado)


if __name__ == "__main__":
    if "--teste" in sys.argv:
        enviar_telegram("✅ Monitor Hero Points configurado!")
        print("Mensagem de teste enviada.")
    else:
        try:
            main()
        except Exception as e:
            print(f"Erro: {e}", file=sys.stderr)
            sys.exit(1)
