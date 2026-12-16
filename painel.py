#!/usr/bin/env python3
"""Painel solar local.

Faz duas coisas ao mesmo tempo:
  1. Coleta: consulta a página /status.html de cada logger Solarman a cada N segundos
     e grava no SQLite (tabela 'leituras').
  2. Painel web: mostra potência, produção diária e a comparação
     produzido x injetado usando leituras do relógio da CPFL digitadas por você.

Uso:
    python painel.py                      # lê config.ini
    python painel.py --config outro.ini

Só usa a biblioteca padrão do Python (3.8 ou mais novo).
"""
import argparse
import base64
import configparser
import io
import json
import re
import socket
import sqlite3
import sys
import threading
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

# ----------------------------------------------------------------------------
# Configuração
# ----------------------------------------------------------------------------


def carregar_config(caminho: str) -> dict:
    p = Path(caminho)
    if not p.exists():
        sys.exit(f"Não achei '{caminho}'. Copie config.example.ini para config.ini e ajuste IPs e senhas.")
    cp = configparser.ConfigParser(interpolation=None)  # senhas podem ter '%'
    cp.read(p, encoding="utf-8")
    geral = cp["geral"] if cp.has_section("geral") else {}
    cfg = {
        "intervalo_s": int(geral.get("intervalo_s", "60")),
        "timeout_s": float(geral.get("timeout_s", "10")),
        "porta_web": int(geral.get("porta_web", "8080")),
        "bind": geral.get("bind", "0.0.0.0"),
        "banco": str(p.parent / geral.get("banco", "solar.db")),  # relativo à pasta do config.ini
        "dispositivos": [],
    }
    for secao in cp.sections():
        if secao == "geral":
            continue
        s = cp[secao]
        if "host" not in s:
            sys.exit(f"Seção [{secao}] do {caminho} está sem 'host'.")
        cfg["dispositivos"].append({
            "id": secao,
            "nome": s.get("nome", secao),
            "host": s["host"].strip(),
            "usuario": s.get("usuario", "admin"),
            "senha": s.get("senha", "admin"),
        })
    if not cfg["dispositivos"]:
        sys.exit(f"Nenhum inversor configurado em {caminho}.")
    return cfg


# ----------------------------------------------------------------------------
# Banco de dados
# ----------------------------------------------------------------------------

SQL_LEITURAS = """
CREATE TABLE IF NOT EXISTS leituras (
    ts              TEXT NOT NULL,
    host            TEXT NOT NULL,
    logger_sn       TEXT,
    inversor_sn     TEXT,
    potencia_w      REAL,
    hoje_kwh        REAL,
    total_kwh       REAL,
    alarme          TEXT,
    atualizado_ha_s REAL,
    wifi_pct        REAL,
    nuvem_ok        INTEGER,
    nome            TEXT
)
"""

SQL_MEDIDOR = """
CREATE TABLE IF NOT EXISTS medidor (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             TEXT NOT NULL,   -- momento da leitura do relógio
    consumo_kwh    REAL NOT NULL,   -- código 03 (energia consumida da rede)
    injetada_kwh   REAL NOT NULL,   -- código 103 (energia injetada na rede)
    prod_total_kwh REAL,            -- soma do total acumulado dos inversores nesse momento
    prod_origem    TEXT             -- 'coletor' ou 'manual'
)
"""

SQL_CICLOS = """
CREATE TABLE IF NOT EXISTS ciclos (
    uc            TEXT NOT NULL,
    ref           TEXT NOT NULL,   -- mês de referência MM/AAAA
    ini           TEXT NOT NULL,   -- data da leitura anterior (AAAA-MM-DD)
    fim           TEXT NOT NULL,   -- data da leitura atual
    injetada_kwh  REAL NOT NULL,
    consumo_kwh   REAL NOT NULL,
    gerado_em     TEXT,            -- quando a planilha de origem foi gerada (a mais recente prevalece)
    PRIMARY KEY (uc, ref)
)
"""


def abrir_db(caminho: str) -> sqlite3.Connection:
    conn = sqlite3.connect(caminho, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def preparar_db(caminho: str) -> None:
    conn = abrir_db(caminho)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(SQL_LEITURAS)
    colunas = {r["name"] for r in conn.execute("PRAGMA table_info(leituras)")}
    if "nome" not in colunas:  # banco de uma versão anterior, sem essa coluna
        conn.execute("ALTER TABLE leituras ADD COLUMN nome TEXT")
    conn.execute(SQL_MEDIDOR)
    conn.execute(SQL_CICLOS)
    if "gerado_em" not in {r["name"] for r in conn.execute("PRAGMA table_info(ciclos)")}:
        conn.execute("ALTER TABLE ciclos ADD COLUMN gerado_em TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_leituras_ts ON leituras (ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_leituras_host_ts ON leituras (host, ts)")
    conn.commit()
    conn.close()


def agora() -> datetime:
    return datetime.now().astimezone()


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


# ----------------------------------------------------------------------------
# Coleta (página /status.html dos loggers)
# ----------------------------------------------------------------------------

VAR_RE = re.compile(r'var\s+(\w+)\s*=\s*"([^"]*)"\s*;')


def baixar_status(host: str, usuario: str, senha: str, timeout: float) -> str:
    req = Request(f"http://{host}/status.html")
    token = base64.b64encode(f"{usuario}:{senha}".encode()).decode()
    req.add_header("Authorization", f"Basic {token}")
    with urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def numero(texto):
    texto = (texto or "").strip().rstrip("%").strip()
    try:
        return float(texto)
    except ValueError:
        return None


def extrair(html: str) -> dict:
    v = {nome: valor.strip() for nome, valor in VAR_RE.findall(html)}
    if "cover_mid" not in v and "webdata_sn" not in v:
        raise ValueError("página inesperada (não achei as variáveis de status)")
    return {
        "logger_sn": v.get("cover_mid") or None,
        "inversor_sn": v.get("webdata_sn") or None,
        "potencia_w": numero(v.get("webdata_now_p")),
        "hoje_kwh": numero(v.get("webdata_today_e")),
        "total_kwh": numero(v.get("webdata_total_e")),
        "alarme": v.get("webdata_alarm") or None,
        "atualizado_ha_s": numero(v.get("webdata_utime")),
        "wifi_pct": numero(v.get("cover_sta_rssi")),
        "nuvem_ok": 1 if v.get("status_a") == "1" else 0,
    }


def gravar_leitura(conn, d: dict, ts: str, x: dict) -> None:
    conn.execute(
        "INSERT INTO leituras (ts, host, logger_sn, inversor_sn, potencia_w, hoje_kwh, total_kwh, "
        "alarme, atualizado_ha_s, wifi_pct, nuvem_ok, nome) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts, d["host"], x["logger_sn"], x["inversor_sn"], x["potencia_w"], x["hoje_kwh"],
         x["total_kwh"], x["alarme"], x["atualizado_ha_s"], x["wifi_pct"], x["nuvem_ok"], d["nome"]),
    )
    conn.commit()


def coletar_loop(cfg: dict, parar: threading.Event) -> None:
    conn = abrir_db(cfg["banco"])
    erros = {}
    while not parar.is_set():
        t0 = time.monotonic()
        for d in cfg["dispositivos"]:
            inicio = agora()
            try:
                dados = extrair(baixar_status(d["host"], d["usuario"], d["senha"], cfg["timeout_s"]))
                gravar_leitura(conn, d, inicio.isoformat(timespec="seconds"), dados)
                if d["id"] in erros:
                    print(f"[{inicio:%H:%M:%S}] {d['nome']}: voltou a responder", flush=True)
                    erros.pop(d["id"])
            except HTTPError as e:
                msg = f"HTTP {e.code}" + (" (confira usuário e senha no config.ini)" if e.code == 401 else "")
                if erros.get(d["id"]) != msg:
                    print(f"[{inicio:%H:%M:%S}] {d['nome']} ({d['host']}): {msg}", flush=True)
                erros[d["id"]] = msg
            except Exception as e:  # logger fora do ar não pode derrubar o painel
                msg = str(e)
                if erros.get(d["id"]) != msg:
                    print(f"[{inicio:%H:%M:%S}] {d['nome']} ({d['host']}): {msg}", flush=True)
                erros[d["id"]] = msg
        parar.wait(max(1.0, cfg["intervalo_s"] - (time.monotonic() - t0)))
    conn.close()


# ----------------------------------------------------------------------------
# Consultas para a API
# ----------------------------------------------------------------------------


def api_resumo(conn, cfg: dict) -> dict:
    hoje = agora().date().isoformat()
    limite = 3 * cfg["intervalo_s"] + 15
    itens = []
    for d in cfg["dispositivos"]:
        r = conn.execute("SELECT * FROM leituras WHERE host=? ORDER BY ts DESC LIMIT 1", (d["host"],)).fetchone()
        item = {"id": d["id"], "nome": d["nome"], "host": d["host"], "ts": None, "idade_s": None,
                "online": False, "potencia_w": None, "hoje_kwh": None, "total_kwh": None,
                "wifi_pct": None, "nuvem_ok": None}
        if r:
            idade = (agora() - parse_ts(r["ts"])).total_seconds()
            online = idade <= limite
            item.update({
                "ts": r["ts"], "idade_s": idade, "online": online,
                # logger respondeu mas o inversor não mandou potência (ex.: à noite) = 0 W
                "potencia_w": r["potencia_w"] if r["potencia_w"] is not None else (0.0 if online else None),
                "total_kwh": r["total_kwh"],
                "hoje_kwh": r["hoje_kwh"] if r["ts"][:10] == hoje else None,
                "wifi_pct": r["wifi_pct"], "nuvem_ok": r["nuvem_ok"],
            })
        itens.append(item)

    def soma(chave, so_online=False):
        vals = [i[chave] for i in itens if i[chave] is not None and (i["online"] or not so_online)]
        return sum(vals) if vals else None

    sem_potencia_online = any(i["online"] for i in itens)
    return {
        "inversores": itens,
        "total": {
            "potencia_w": (soma("potencia_w", True) or 0.0) if sem_potencia_online else None,
            "hoje_kwh": soma("hoje_kwh"),
            "total_kwh": soma("total_kwh"),
        },
    }


def api_potencia(conn, cfg: dict, dia: str) -> dict:
    series = []
    for d in cfg["dispositivos"]:
        pontos = []
        for r in conn.execute(
            "SELECT ts, potencia_w FROM leituras WHERE host=? AND substr(ts,1,10)=? ORDER BY ts",
            (d["host"], dia),
        ):
            t = parse_ts(r["ts"])
            pontos.append([t.hour * 3600 + t.minute * 60 + t.second, r["potencia_w"] or 0.0])
        series.append({"nome": d["nome"], "pontos": pontos})
    return {"dia": dia, "intervalo_s": cfg["intervalo_s"], "series": series}


def api_diario(conn, cfg: dict, dias: int) -> dict:
    hoje = agora().date()
    inicio = (hoje - timedelta(days=dias - 1)).isoformat()
    por_dia = {}
    for r in conn.execute(
        "SELECT substr(ts,1,10) AS dia, host, MAX(hoje_kwh) AS kwh, MAX(ts) AS ultimo "
        "FROM leituras WHERE substr(ts,1,10) >= ? GROUP BY dia, host",
        (inicio,),
    ):
        x = por_dia.setdefault(r["dia"], {"kwh": 0.0, "hosts": 0, "ultimo": ""})
        x["kwh"] += r["kwh"] or 0.0
        x["hosts"] += 1
        x["ultimo"] = max(x["ultimo"], r["ultimo"])
    saida = []
    for dia in sorted(por_dia):
        x = por_dia[dia]
        hora_ultimo = int(x["ultimo"][11:13])
        em_andamento = dia == hoje.isoformat()
        incompleto = (not em_andamento) and (hora_ultimo < 18 or x["hosts"] < len(cfg["dispositivos"]))
        saida.append({"dia": dia, "kwh": round(x["kwh"], 2), "incompleto": incompleto,
                      "em_andamento": em_andamento})
    return {"dias": saida}


def total_em(conn, host: str, quando: datetime):
    """Total acumulado do inversor no instante 'quando' (amostra próxima ou interpolação)."""
    iso = quando.isoformat(timespec="seconds")
    a = conn.execute("SELECT ts, total_kwh FROM leituras WHERE host=? AND total_kwh IS NOT NULL "
                     "AND ts<=? ORDER BY ts DESC LIMIT 1", (host, iso)).fetchone()
    b = conn.execute("SELECT ts, total_kwh FROM leituras WHERE host=? AND total_kwh IS NOT NULL "
                     "AND ts>=? ORDER BY ts ASC LIMIT 1", (host, iso)).fetchone()
    ta = parse_ts(a["ts"]) if a else None
    tb = parse_ts(b["ts"]) if b else None
    if a and (quando - ta).total_seconds() <= 900:
        return a["total_kwh"]
    if b and (tb - quando).total_seconds() <= 900:
        return b["total_kwh"]
    if a and b and (tb - ta).total_seconds() <= 7200:
        frac = (quando - ta).total_seconds() / (tb - ta).total_seconds()
        return a["total_kwh"] + frac * (b["total_kwh"] - a["total_kwh"])
    return None


def prod_total_em(conn, cfg: dict, quando: datetime):
    total = 0.0
    for d in cfg["dispositivos"]:
        v = total_em(conn, d["host"], quando)
        if v is None:
            return None
        total += v
    return total


def derivar(d: dict) -> dict:
    """Preenche autoconsumo etc. a partir de produção, injetada e consumo da rede."""
    d["autoconsumo"] = d["consumo_casa"] = d["pct_autoconsumo"] = None
    if d.get("producao") is not None:
        d["autoconsumo"] = d["producao"] - d["injetada"]
        d["consumo_casa"] = d["consumo_rede"] + d["autoconsumo"]
        if d["producao"] > 0:
            d["pct_autoconsumo"] = d["autoconsumo"] / d["producao"] * 100
    return d


def calc_delta(p: dict, r: dict, ciclos=()) -> dict:
    horas = (parse_ts(r["ts"]) - parse_ts(p["ts"])).total_seconds() / 3600
    d = {"horas": horas, "fonte": "relogio",
         "consumo_rede": r["consumo_kwh"] - p["consumo_kwh"],
         "injetada": r["injetada_kwh"] - p["injetada_kwh"],
         "producao": None}
    if r["prod_total_kwh"] is not None and p["prod_total_kwh"] is not None:
        d["producao"] = r["prod_total_kwh"] - p["prod_total_kwh"]
    # Conflito: se o intervalo das leituras coincide (±2 dias) com um ciclo da planilha, a planilha prevalece.
    di, df = parse_ts(p["ts"]).date(), parse_ts(r["ts"]).date()
    for c in ciclos:
        if abs((di - date.fromisoformat(c["ini"])).days) <= 2 and abs((df - date.fromisoformat(c["fim"])).days) <= 2:
            d["fonte"] = "planilha"
            d["relogio_injetada"], d["relogio_consumo"] = d["injetada"], d["consumo_rede"]
            d["injetada"], d["consumo_rede"] = c["injetada_kwh"], c["consumo_kwh"]
            break
    return derivar(d)


def api_medidor_get(conn) -> dict:
    ciclos = [dict(c) for c in conn.execute("SELECT * FROM ciclos")]
    rows = [dict(r) for r in conn.execute("SELECT * FROM medidor ORDER BY ts")]
    for i, r in enumerate(rows):
        r["delta"] = calc_delta(rows[i - 1], r, ciclos) if i > 0 else None
    # Acumulado: soma dos intervalos entre leituras que têm produção (se houver duas); senão, só o relógio.
    com_prod = [r for r in rows if r["prod_total_kwh"] is not None]
    base = com_prod if len(com_prod) >= 2 else rows
    acumulado = None
    if len(base) >= 2:
        ds = [calc_delta(base[i - 1], base[i], ciclos) for i in range(1, len(base))]
        acumulado = {"horas": sum(d["horas"] for d in ds), "injetada": sum(d["injetada"] for d in ds),
                     "consumo_rede": sum(d["consumo_rede"] for d in ds),
                     "producao": None if any(d["producao"] is None for d in ds) else sum(d["producao"] for d in ds),
                     "de": base[0]["ts"], "ate": base[-1]["ts"]}
        derivar(acumulado)
    return {"leituras": rows, "acumulado": acumulado}


# ---- planilha da CPFL (Relatório GD, .xlsx) ----

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
      "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}


def _col(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + ord(ch.upper()) - 64
    return n - 1


def ler_xlsx(data: bytes, aba_preferida: str = "Histórico de Saldo") -> list:
    """Lê a aba como lista de linhas (listas de texto) usando só a biblioteca padrão."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        nomes = set(zf.namelist())
        if "xl/workbook.xml" not in nomes:
            raise ValueError
        textos = []
        if "xl/sharedStrings.xml" in nomes:
            for si in ET.fromstring(zf.read("xl/sharedStrings.xml")).iter(f"{{{NS['m']}}}si"):
                textos.append("".join(t.text or "" for t in si.iter(f"{{{NS['m']}}}t")))
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        abas = [(s.get("name"), s.get(f"{{{NS['r']}}}id")) for s in wb.iter(f"{{{NS['m']}}}sheet")]
        alvo = next((a for a in abas if a[0] == aba_preferida), abas[0])
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        alvo_path = next(r.get("Target") for r in rels.iter(f"{{{NS['pr']}}}Relationship") if r.get("Id") == alvo[1])
        alvo_path = alvo_path.lstrip("/")
        if not alvo_path.startswith("xl/"):
            alvo_path = "xl/" + alvo_path
        linhas = []
        for row in ET.fromstring(zf.read(alvo_path)).iter(f"{{{NS['m']}}}row"):
            vals = {}
            pos = 0
            for c in row.iter(f"{{{NS['m']}}}c"):
                if c.get("r"):  # algumas planilhas (como a da CPFL) omitem a referência da célula
                    pos = _col(c.get("r"))
                t = c.get("t")
                if t == "inlineStr":
                    v = "".join(x.text or "" for x in c.iter(f"{{{NS['m']}}}t"))
                else:
                    ve = c.find(f"{{{NS['m']}}}v")
                    v = ve.text if ve is not None and ve.text is not None else ""
                    if t == "s" and v != "":
                        v = textos[int(v)]
                vals[pos] = v
                pos += 1
            if vals:
                linhas.append([vals.get(i, "") for i in range(max(vals) + 1)])
        return linhas
    except (zipfile.BadZipFile, ValueError, KeyError, StopIteration, ET.ParseError, IndexError):
        raise ErroUsuario("Não consegui ler o arquivo. Envie o .xlsx do Relatório GD da CPFL, sem alterações.")


def _data_br(s: str) -> str:
    d, m, a = s.strip().split("/")
    return date(int(a), int(m), int(d)).isoformat()


def data_da_planilha(nome: str, data: bytes) -> str:
    """Quando a planilha foi gerada: pelo nome (Relatorio_GD_..._DDMMAAAAHHMMSS.xlsx), senão pelos metadados do arquivo."""
    m = re.search(r"(\d{2})(\d{2})(\d{4})(\d{2})(\d{2})(\d{2})(?!\d)", nome or "")
    if m:
        d, mo, a, h, mi, se = map(int, m.groups())
        try:
            return datetime(a, mo, d, h, mi, se).isoformat(timespec="seconds")
        except ValueError:
            pass
    try:
        core = ET.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("docProps/core.xml"))
        for tag in ("modified", "created"):
            el = next((e for e in core.iter() if e.tag.endswith("}" + tag) and e.text), None)
            if el is not None:
                return el.text.strip().replace("Z", "")[:19]
    except Exception:
        pass
    return datetime.now().isoformat(timespec="seconds")


def importar_cpfl(conn, data: bytes, nome: str = "") -> dict:
    gerado_em = data_da_planilha(nome, data)
    linhas = ler_xlsx(data)
    if not linhas:
        raise ErroUsuario("A planilha está vazia.")
    cab = [c.strip() for c in linhas[0]]
    obrig = ["Unidade Consumidora", "Mês de referência", "Data de Leitura Anterior", "Data de Leitura Atual"]
    faltam = [c for c in obrig if c not in cab]
    postos = ("Fora Ponta", "Reservado", "Intermediaria", "Ponta")
    col_inj = [cab.index(f"Energia Injetada ({p})") for p in postos if f"Energia Injetada ({p})" in cab]
    col_con = [cab.index(f"Energia Consumida ({p})") for p in postos if f"Energia Consumida ({p})" in cab]
    if faltam or not col_inj or not col_con:
        raise ErroUsuario("Esse arquivo não parece o Relatório GD (aba 'Histórico de Saldo'): faltam colunas.")
    ix = {c: cab.index(c) for c in obrig}

    def num(row, cols):
        return sum(float(row[i].strip() or 0) for i in cols if i < len(row))

    novos = atualizados = ignorados = 0
    for row in linhas[1:]:
        try:
            uc, ref = row[ix["Unidade Consumidora"]].strip(), row[ix["Mês de referência"]].strip()
            ini, fim = _data_br(row[ix["Data de Leitura Anterior"]]), _data_br(row[ix["Data de Leitura Atual"]])
            inj, con = num(row, col_inj), num(row, col_con)
        except (ValueError, IndexError):
            continue
        if not uc or not ref:
            continue
        existe = conn.execute("SELECT gerado_em FROM ciclos WHERE uc=? AND ref=?", (uc, ref)).fetchone()
        if existe and existe["gerado_em"] and existe["gerado_em"] > gerado_em:
            ignorados += 1  # já temos esse ciclo de uma planilha mais recente
            continue
        conn.execute("INSERT OR REPLACE INTO ciclos (uc, ref, ini, fim, injetada_kwh, consumo_kwh, gerado_em) "
                     "VALUES (?,?,?,?,?,?,?)", (uc, ref, ini, fim, inj, con, gerado_em))
        atualizados += bool(existe)
        novos += not existe
    conn.commit()
    if not (novos or atualizados or ignorados):
        raise ErroUsuario("Não encontrei nenhum ciclo válido na planilha.")
    return {"novos": novos, "atualizados": atualizados, "ignorados": ignorados,
            "gerado_em": gerado_em}


def total_fim_do_dia(conn, host: str, dia: str):
    r = conn.execute("SELECT ts, total_kwh FROM leituras WHERE host=? AND substr(ts,1,10)=? AND total_kwh IS NOT NULL "
                     "ORDER BY ts DESC LIMIT 1", (host, dia)).fetchone()
    if r and int(r["ts"][11:13]) >= 17:
        return r["total_kwh"]
    prox = (date.fromisoformat(dia) + timedelta(days=1)).isoformat()  # de noite o total não muda
    r2 = conn.execute("SELECT ts, total_kwh FROM leituras WHERE host=? AND substr(ts,1,10)=? AND total_kwh IS NOT NULL "
                      "ORDER BY ts ASC LIMIT 1", (host, prox)).fetchone()
    if r2 and int(r2["ts"][11:13]) < 9:
        return r2["total_kwh"]
    return None


def api_ciclos(conn, cfg: dict) -> dict:
    saida = []
    for c in conn.execute("SELECT * FROM ciclos ORDER BY fim"):
        c = dict(c)
        prod = 0.0
        for d in cfg["dispositivos"]:
            a, b = total_fim_do_dia(conn, d["host"], c["ini"]), total_fim_do_dia(conn, d["host"], c["fim"])
            if a is None or b is None:
                prod = None
                break
            prod += b - a
        c["producao"] = prod
        c["injetada"], c["consumo_rede"] = c.pop("injetada_kwh"), c.pop("consumo_kwh")
        derivar(c)
        saida.append(c)
    return {"ciclos": saida}


class ErroUsuario(Exception):
    pass


def api_medidor_post(conn, cfg: dict, corpo: dict) -> dict:
    try:
        consumo = float(str(corpo.get("consumo_kwh", "")).replace(",", "."))
        injetada = float(str(corpo.get("injetada_kwh", "")).replace(",", "."))
    except ValueError:
        raise ErroUsuario("Preencha o consumo (código 03) e a injetada (código 103) com números.")
    if consumo < 0 or injetada < 0:
        raise ErroUsuario("Os valores não podem ser negativos.")

    if corpo.get("ts"):
        try:
            quando = parse_ts(corpo["ts"])
        except ValueError:
            raise ErroUsuario("Data e hora inválidas.")
        if quando.tzinfo is None:
            quando = quando.astimezone()
    else:
        quando = agora()
    iso = quando.isoformat(timespec="seconds")

    ant = conn.execute("SELECT * FROM medidor WHERE ts<? ORDER BY ts DESC LIMIT 1", (iso,)).fetchone()
    prox = conn.execute("SELECT * FROM medidor WHERE ts>? ORDER BY ts ASC LIMIT 1", (iso,)).fetchone()
    for outro, sentido in ((ant, "anterior"), (prox, "seguinte")):
        if not outro:
            continue
        menor = (consumo < outro["consumo_kwh"] or injetada < outro["injetada_kwh"]) if sentido == "anterior" \
            else (consumo > outro["consumo_kwh"] or injetada > outro["injetada_kwh"])
        if menor:
            raise ErroUsuario(f"Os valores não batem com a leitura {sentido} ({outro['ts'][:16].replace('T', ' ')}): "
                              "os contadores do relógio só aumentam. Confira o que digitou.")

    manual = str(corpo.get("prod_total_kwh", "")).strip().replace(",", ".")
    if manual:
        try:
            prod, origem = float(manual), "manual"
        except ValueError:
            raise ErroUsuario("Produção total inválida.")
    else:
        prod = prod_total_em(conn, cfg, quando)
        origem = "coletor" if prod is not None else None
    cur = conn.execute(
        "INSERT INTO medidor (ts, consumo_kwh, injetada_kwh, prod_total_kwh, prod_origem) VALUES (?,?,?,?,?)",
        (iso, consumo, injetada, prod, origem))
    conn.commit()
    return {"id": cur.lastrowid, "prod_total_kwh": prod, "prod_origem": origem}


# ----------------------------------------------------------------------------
# Servidor web
# ----------------------------------------------------------------------------

PAGINA = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Painel solar</title>
<style>
  :root { --fundo:#f5f6f8; --card:#fff; --texto:#1f2937; --suave:#6b7280; --linha:#e5e7eb;
          --azul:#2563eb; --laranja:#d97706; --verde:#15803d; --vermelho:#b91c1c; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; background:var(--fundo); color:var(--texto); }
  main { max-width:980px; margin:0 auto; padding:16px; }
  h1 { font-size:20px; margin:8px 0 16px; }
  h2 { font-size:16px; margin:0 0 10px; }
  section { background:var(--card); border:1px solid var(--linha); border-radius:10px; padding:16px; margin-bottom:16px; }
  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:12px; margin-bottom:16px; }
  .card { background:var(--card); border:1px solid var(--linha); border-radius:10px; padding:14px; }
  .titulo { font-size:13px; color:var(--suave); display:flex; justify-content:space-between; align-items:center; gap:8px; }
  .grande { font-size:30px; font-weight:600; margin:4px 0; }
  .sub { font-size:13px; }
  .peq { font-size:12px; color:var(--suave); margin-top:4px; }
  .pill { font-size:11px; padding:2px 8px; border-radius:99px; }
  .pill.ok { background:#dcfce7; color:var(--verde); }
  .pill.off { background:#fee2e2; color:var(--vermelho); }
  .linha-topo { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:8px; }
  .legenda span { display:inline-flex; align-items:center; gap:6px; margin-right:14px; font-size:13px; }
  .legenda i { width:12px; height:3px; display:inline-block; border-radius:2px; }
  svg { width:100%; height:auto; display:block; }
  svg text { fill:var(--suave); font-size:11px; }
  form { display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:10px; align-items:end; margin-bottom:10px; }
  label { font-size:12px; color:var(--suave); display:flex; flex-direction:column; gap:4px; }
  input { width:100%; min-width:0; padding:8px; border:1px solid var(--linha); border-radius:6px; font-size:14px; background:#fff; color:var(--texto); }
  button { padding:9px 14px; border:0; border-radius:6px; background:var(--azul); color:#fff; font-size:14px; cursor:pointer; }
  button.link { background:none; color:var(--vermelho); padding:0; font-size:12px; }
  .msg { font-size:13px; margin:6px 0; min-height:18px; }
  .msg.erro { color:var(--vermelho); } .msg.ok { color:var(--verde); }
  .tabela { overflow-x:auto; }
  table { border-collapse:collapse; width:100%; font-size:13px; }
  th, td { padding:6px 8px; text-align:right; border-bottom:1px solid var(--linha); white-space:nowrap; }
  th:first-child, td:first-child { text-align:left; }
  th { color:var(--suave); font-weight:500; font-size:12px; }
  .nota { font-size:12px; color:var(--suave); margin-top:8px; line-height:1.5; }
  .destaque { background:#eff6ff; border-radius:8px; padding:10px 12px; font-size:13px; margin-bottom:10px; }
</style>
</head>
<body>
<main>
  <h1>Painel solar</h1>
  <div class="cards" id="cards"></div>

  <section>
    <div class="linha-topo">
      <h2>Potência ao longo do dia</h2>
      <label style="flex-direction:row;align-items:center">Dia <input type="date" id="dia"></label>
    </div>
    <div class="legenda" id="leg-potencia"></div>
    <div id="graf-potencia"></div>
  </section>

  <section>
    <h2>Produção por dia (kWh)</h2>
    <div id="graf-diario"></div>
    <div class="nota">Barra clara com * = dia possivelmente incompleto (o computador ou um logger ficou sem coletar parte do dia).</div>
  </section>

  <section>
    <h2>Planilha da CPFL (ciclos mensais)</h2>
    <div class="linha-topo">
      <label>Relatório GD (.xlsx) <input type="file" id="arq-cpfl" accept=".xlsx"></label>
      <button type="button" id="btn-cpfl">Importar</button>
    </div>
    <div class="msg" id="msg-cpfl"></div>
    <div class="legenda" id="leg-ciclos"></div>
    <div id="graf-ciclos"></div>
    <div class="tabela" id="tab-ciclos"></div>
    <div class="nota">
      Cada linha é um ciclo de faturamento (leitura anterior até leitura atual). Se o mesmo ciclo vier em duas planilhas, vale a mais recente (pela data no nome do arquivo); se um valor divergir do que você digitou do relógio, vale a planilha.
      A produção só aparece nos ciclos em que o painel já coletava os dois inversores nas duas datas (a precisão é de ±1 dia).
    </div>
  </section>

  <section>
    <h2>Relógio da CPFL: produzido x injetado</h2>
    <form id="form-medidor">
      <label>Data e hora da leitura <input type="datetime-local" id="m-ts"></label>
      <label>Consumo da rede (código 03), kWh <input type="number" step="any" id="m-consumo" required></label>
      <label>Injetada (código 103), kWh <input type="number" step="any" id="m-injetada" required></label>
      <label>Produção total dos inversores, kWh (opcional) <input type="number" step="any" id="m-prod" placeholder="automático"></label>
      <button type="submit">Registrar leitura</button>
    </form>
    <div class="msg" id="msg-medidor"></div>
    <div id="acumulado"></div>
    <div class="tabela" id="tab-medidor"></div>
    <div class="nota">
      Produzido = soma dos inversores. Autoconsumo = produzido − injetado. Consumo da casa = consumo da rede (03) + autoconsumo.<br>
      O relógio mostra kWh inteiros, então intervalos curtos têm erro de até ±1 kWh. Quanto mais dias entre duas leituras, mais confiável a comparação.<br>
      ▣ = intervalo que coincide com um ciclo da planilha da CPFL; nesse caso vale o valor da planilha.<br>
      Deixe a produção em branco para usar o que o painel coletou nesse horário; se não houver coleta (computador desligado), digite o total somado dos dois inversores.
    </div>
  </section>
</main>

<script>
const $ = (s) => document.querySelector(s);
const CORES = ['#2563eb', '#d97706', '#15803d', '#7c3aed'];
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = (v, c = 1, u = '') => (v === null || v === undefined || Number.isNaN(v)) ? '—' :
  Number(v).toLocaleString('pt-BR', {minimumFractionDigits: c, maximumFractionDigits: c}) + u;
const idade = (s) => s < 90 ? Math.round(s) + ' s' : s < 5400 ? Math.round(s / 60) + ' min' : (s / 3600).toFixed(1).replace('.', ',') + ' h';

async function api(url, opts) {
  const r = await fetch(url, opts);
  let j = {};
  try { j = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(j.erro || r.statusText);
  return j;
}

function hoje() {
  const d = new Date();
  return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}
function agoraLocal() {
  const d = new Date();
  return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

// ---------- cartões ----------
async function carregarResumo() {
  const r = await api('/api/resumo');
  const cartoes = r.inversores.map((i) => `
    <div class="card">
      <div class="titulo"><span>${esc(i.nome)}</span><span class="pill ${i.online ? 'ok' : 'off'}">${i.online ? 'online' : 'sem resposta'}</span></div>
      <div class="grande">${fmt(i.potencia_w, 0, ' W')}</div>
      <div class="sub">Hoje ${fmt(i.hoje_kwh, 2, ' kWh')} · Total ${fmt(i.total_kwh, 1, ' kWh')}</div>
      <div class="peq">${i.ts ? 'última leitura há ' + idade(i.idade_s) : 'ainda sem leituras'} · Wi-Fi ${fmt(i.wifi_pct, 0, '%')}</div>
    </div>`);
  const t = r.total;
  cartoes.push(`
    <div class="card" style="border-color:#bfdbfe;background:#f8fbff">
      <div class="titulo"><span>Total dos inversores</span></div>
      <div class="grande">${fmt(t.potencia_w, 0, ' W')}</div>
      <div class="sub">Hoje ${fmt(t.hoje_kwh, 2, ' kWh')} · Acumulado ${fmt(t.total_kwh, 1, ' kWh')}</div>
    </div>`);
  $('#cards').innerHTML = cartoes.join('');
}

// ---------- gráfico de potência ----------
function passoBonito(max, alvo) {
  const bruto = max / alvo, mag = Math.pow(10, Math.floor(Math.log10(bruto))), n = bruto / mag;
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * mag;
}

async function carregarPotencia() {
  const dia = $('#dia').value || hoje();
  const r = await api('/api/potencia?dia=' + encodeURIComponent(dia));
  const W = 900, H = 280, ml = 48, mr = 12, mt = 10, mb = 26;
  const todos = r.series.flatMap((s) => s.pontos);
  $('#leg-potencia').innerHTML = r.series.map((s, i) => `<span><i style="background:${CORES[i % CORES.length]}"></i>${esc(s.nome)}</span>`).join('');
  if (!todos.length) {
    $('#graf-potencia').innerHTML = '<div class="peq" style="padding:30px 0;text-align:center">Sem leituras neste dia.</div>';
    return;
  }
  const xs = todos.map((p) => p[0]);
  const x0 = Math.min(5 * 3600, Math.floor(Math.min(...xs) / 3600) * 3600);
  const x1 = Math.max(20 * 3600, Math.ceil(Math.max(...xs) / 3600) * 3600);
  const ymax0 = Math.max(100, ...todos.map((p) => p[1]));
  const passo = passoBonito(ymax0, 5), y1 = Math.ceil(ymax0 * 1.05 / passo) * passo;
  const X = (s) => ml + (s - x0) / (x1 - x0) * (W - ml - mr);
  const Y = (w) => mt + (1 - w / y1) * (H - mt - mb);
  let g = '';
  for (let w = 0; w <= y1 + 1e-9; w += passo) {
    g += `<line x1="${ml}" x2="${W - mr}" y1="${Y(w)}" y2="${Y(w)}" stroke="#e5e7eb"/><text x="${ml - 6}" y="${Y(w) + 4}" text-anchor="end">${w}</text>`;
  }
  const passoH = (x1 - x0) / 3600 > 12 ? 2 : 1;
  for (let h = x0 / 3600; h <= x1 / 3600; h += passoH) {
    g += `<text x="${X(h * 3600)}" y="${H - 8}" text-anchor="middle">${String(h).padStart(2, '0')}h</text>`;
  }
  g += `<text x="12" y="${mt + 8}" transform="rotate(-90 12 ${mt + 8})" text-anchor="end">W</text>`;
  r.series.forEach((s, i) => {
    const cor = CORES[i % CORES.length], lim = 3 * r.intervalo_s;
    let seg = [], segs = [];
    s.pontos.forEach((p, k) => {
      if (k > 0 && p[0] - s.pontos[k - 1][0] > lim) { segs.push(seg); seg = []; }
      seg.push(p);
    });
    segs.push(seg);
    segs.forEach((sg) => {
      if (sg.length === 1) g += `<circle cx="${X(sg[0][0])}" cy="${Y(sg[0][1])}" r="2.5" fill="${cor}"/>`;
      else g += `<polyline fill="none" stroke="${cor}" stroke-width="2" stroke-linejoin="round" points="${sg.map((p) => X(p[0]).toFixed(1) + ',' + Y(p[1]).toFixed(1)).join(' ')}"/>`;
    });
  });
  $('#graf-potencia').innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Potência ao longo do dia">${g}</svg>`;
}

// ---------- produção diária ----------
async function carregarDiario() {
  const r = await api('/api/diario?dias=30');
  const dias = r.dias;
  if (!dias.length) { $('#graf-diario').innerHTML = '<div class="peq" style="padding:30px 0;text-align:center">Ainda sem dados.</div>'; return; }
  const W = 900, H = 240, ml = 40, mr = 8, mt = 18, mb = 26;
  const max = Math.max(1, ...dias.map((d) => d.kwh)), passo = passoBonito(max, 4), y1 = Math.ceil(max * 1.05 / passo) * passo;
  const Y = (v) => mt + (1 - v / y1) * (H - mt - mb);
  const n = dias.length, larg = (W - ml - mr) / Math.max(n, 12), bw = larg * 0.7;
  let g = '';
  for (let v = 0; v <= y1 + 1e-9; v += passo) {
    g += `<line x1="${ml}" x2="${W - mr}" y1="${Y(v)}" y2="${Y(v)}" stroke="#e5e7eb"/><text x="${ml - 6}" y="${Y(v) + 4}" text-anchor="end">${v}</text>`;
  }
  dias.forEach((d, i) => {
    const x = ml + i * larg + (larg - bw) / 2, y = Y(d.kwh);
    const claro = d.incompleto || d.em_andamento;
    g += `<rect x="${x}" y="${y}" width="${bw}" height="${H - mb - y}" rx="2" fill="${claro ? '#93c5fd' : '#2563eb'}"><title>${d.dia}: ${fmt(d.kwh, 2, ' kWh')}${d.incompleto ? ' (possivelmente incompleto)' : d.em_andamento ? ' (em andamento)' : ''}</title></rect>`;
    g += `<text x="${x + bw / 2}" y="${y - 4}" text-anchor="middle">${fmt(d.kwh, 1)}${d.incompleto ? '*' : ''}</text>`;
    if (n <= 16 || i % 2 === 0) g += `<text x="${x + bw / 2}" y="${H - 8}" text-anchor="middle">${d.dia.slice(8, 10)}/${d.dia.slice(5, 7)}</text>`;
  });
  $('#graf-diario').innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Produção por dia">${g}</svg>`;
}

// ---------- relógio da CPFL ----------
function dtBR(iso) { return iso.slice(8, 10) + '/' + iso.slice(5, 7) + ' ' + iso.slice(11, 16); }

async function carregarMedidor() {
  const r = await api('/api/medidor');
  const L = r.leituras.slice().reverse();
  if (r.acumulado) {
    const a = r.acumulado;
    $('#acumulado').innerHTML = `<div class="destaque"><b>De ${dtBR(a.de)} a ${dtBR(a.ate)} (${fmt(a.horas / 24, 1)} dias):</b>
      produzido ${fmt(a.producao, 1, ' kWh')} · injetado ${fmt(a.injetada, 0, ' kWh')} ·
      autoconsumo ${fmt(a.autoconsumo, 1, ' kWh')} (${fmt(a.pct_autoconsumo, 0, '%')} do produzido) ·
      consumo da rede ${fmt(a.consumo_rede, 0, ' kWh')} · consumo da casa ${fmt(a.consumo_casa, 1, ' kWh')}</div>`;
  } else {
    $('#acumulado').innerHTML = L.length ? '<div class="peq" style="margin-bottom:8px">Registre mais uma leitura para ver as diferenças.</div>' : '';
  }
  if (!L.length) { $('#tab-medidor').innerHTML = ''; return; }
  const lin = L.map((x) => {
    const d = x.delta;
    return `<tr><td>${dtBR(x.ts)}</td><td>${fmt(x.consumo_kwh, 0)}</td><td>${fmt(x.injetada_kwh, 0)}</td>
      <td>${fmt(x.prod_total_kwh, 1)}${x.prod_origem === 'manual' ? ' ✎' : ''}</td>
      <td>${d ? fmt(d.horas, 1) : '—'}</td><td>${d ? fmt(d.producao, 1) : '—'}</td><td>${d ? fmt(d.injetada, 0) + (d.fonte === 'planilha' ? ` <span title="planilha prevalece (relógio: ${fmt(d.relogio_injetada, 0)})">▣</span>` : '') : '—'}</td>
      <td>${d ? fmt(d.autoconsumo, 1) : '—'}</td><td>${d ? fmt(d.pct_autoconsumo, 0, '%') : '—'}</td>
      <td>${d ? fmt(d.consumo_rede, 0) + (d.fonte === 'planilha' ? ` <span title="planilha prevalece (relógio: ${fmt(d.relogio_consumo, 0)})">▣</span>` : '') : '—'}</td><td>${d ? fmt(d.consumo_casa, 1) : '—'}</td>
      <td><button class="link" onclick="apagar(${x.id})">apagar</button></td></tr>`;
  }).join('');
  $('#tab-medidor').innerHTML = `<table><thead><tr>
    <th>Leitura</th><th>03</th><th>103</th><th>Prod. acum.</th><th>Δ horas</th><th>Produzido</th><th>Injetado</th>
    <th>Autoconsumo</th><th>% auto</th><th>Consumo rede</th><th>Consumo casa</th><th></th></tr></thead><tbody>${lin}</tbody></table>`;
}

let todosCiclos = false;
async function carregarCiclos() {
  const r = await api('/api/ciclos');
  const C = r.ciclos;
  if (!C.length) { $('#graf-ciclos').innerHTML = ''; $('#tab-ciclos').innerHTML = ''; $('#leg-ciclos').innerHTML = ''; return; }
  const U = C.slice(-24), W = 900, H = 240, ml = 44, mr = 8, mt = 14, mb = 26;
  const max = Math.max(1, ...U.flatMap((c) => [c.injetada, c.consumo_rede])), passo = passoBonito(max, 4), y1 = Math.ceil(max * 1.05 / passo) * passo;
  const Y = (v) => mt + (1 - v / y1) * (H - mt - mb), larg = (W - ml - mr) / Math.max(U.length, 12), bw = larg * 0.38;
  let g = '';
  for (let v = 0; v <= y1 + 1e-9; v += passo) g += `<line x1="${ml}" x2="${W - mr}" y1="${Y(v)}" y2="${Y(v)}" stroke="#e5e7eb"/><text x="${ml - 6}" y="${Y(v) + 4}" text-anchor="end">${v}</text>`;
  U.forEach((c, i) => {
    const x = ml + i * larg + larg * 0.1;
    g += `<rect x="${x}" y="${Y(c.consumo_rede)}" width="${bw}" height="${H - mb - Y(c.consumo_rede)}" fill="#d97706"><title>${c.ref} consumo da rede: ${fmt(c.consumo_rede, 0, ' kWh')}</title></rect>`;
    g += `<rect x="${x + bw + 1}" y="${Y(c.injetada)}" width="${bw}" height="${H - mb - Y(c.injetada)}" fill="#2563eb"><title>${c.ref} injetado: ${fmt(c.injetada, 0, ' kWh')}</title></rect>`;
    if (U.length <= 14 || i % 2 === 0) g += `<text x="${x + bw}" y="${H - 8}" text-anchor="middle">${c.ref.slice(0, 2)}/${c.ref.slice(5)}</text>`;
  });
  $('#leg-ciclos').innerHTML = '<span><i style="background:#d97706"></i>Consumo da rede (03)</span><span><i style="background:#2563eb"></i>Injetado (103)</span>';
  $('#graf-ciclos').innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Ciclos da CPFL">${g}</svg>`;
  const dd = (iso) => iso.slice(8, 10) + '/' + iso.slice(5, 7) + '/' + iso.slice(2, 4);
  const lin = C.slice().reverse().slice(0, todosCiclos ? 999 : 12).map((c) => `<tr><td>${c.ref}</td><td>${dd(c.ini)} a ${dd(c.fim)}</td><td>${fmt(c.injetada, 0)}</td><td>${fmt(c.consumo_rede, 0)}</td>
    <td>${fmt(c.producao, 1)}</td><td>${fmt(c.autoconsumo, 1)}</td><td>${fmt(c.pct_autoconsumo, 0, '%')}</td><td>${fmt(c.consumo_casa, 1)}</td></tr>`).join('');
  $('#tab-ciclos').innerHTML = `<table><thead><tr><th>Ciclo</th><th>Período</th><th>Injetado</th><th>Consumo rede</th><th>Produzido</th><th>Autoconsumo</th><th>% auto</th><th>Consumo casa</th></tr></thead><tbody>${lin}</tbody></table>` +
    (C.length > 12 ? `<button type="button" style="margin-top:8px" onclick="todosCiclos=!todosCiclos;carregarCiclos()">${todosCiclos ? 'Mostrar só os últimos 12' : 'Mostrar todos os ' + C.length + ' ciclos'}</button>` : '');
}

$('#btn-cpfl').addEventListener('click', async () => {
  const msg = $('#msg-cpfl'), f = $('#arq-cpfl').files[0];
  msg.className = 'msg'; msg.textContent = '';
  if (!f) { msg.className = 'msg erro'; msg.textContent = 'Escolha o arquivo .xlsx primeiro.'; return; }
  try {
    const r = await api('/api/cpfl/importar', {method: 'POST', headers: {'Content-Type': 'application/octet-stream', 'X-Filename': encodeURIComponent(f.name)}, body: await f.arrayBuffer()});
    msg.className = 'msg ok';
    msg.textContent = `Importado: ${r.novos} ciclos novos, ${r.atualizados} atualizados` + (r.ignorados ? `, ${r.ignorados} ignorados (já havia uma planilha mais recente)` : '') + '.';
    carregarCiclos(); carregarMedidor();
  } catch (err) { msg.className = 'msg erro'; msg.textContent = err.message; }
});

async function apagar(id) {
  if (!confirm('Apagar esta leitura do relógio?')) return;
  await api('/api/medidor/apagar', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id})});
  carregarMedidor();
}

$('#form-medidor').addEventListener('submit', async (e) => {
  e.preventDefault();
  const msg = $('#msg-medidor');
  msg.className = 'msg'; msg.textContent = '';
  try {
    const r = await api('/api/medidor', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({
      ts: $('#m-ts').value, consumo_kwh: $('#m-consumo').value, injetada_kwh: $('#m-injetada').value, prod_total_kwh: $('#m-prod').value})});
    msg.className = 'msg ok';
    msg.textContent = r.prod_total_kwh === null
      ? 'Leitura registrada, mas sem produção nesse horário (sem coleta). Apague e registre de novo informando a produção total.'
      : 'Leitura registrada.';
    $('#m-consumo').value = ''; $('#m-injetada').value = ''; $('#m-prod').value = ''; $('#m-ts').value = agoraLocal();
    carregarMedidor();
  } catch (err) { msg.className = 'msg erro'; msg.textContent = err.message; }
});

async function tudo() {
  try { await carregarResumo(); await carregarPotencia(); await carregarDiario(); } catch (e) { console.error(e); }
}
$('#dia').value = hoje();
$('#dia').addEventListener('change', carregarPotencia);
$('#m-ts').value = agoraLocal();
tudo();
carregarMedidor();
carregarCiclos();
setInterval(tudo, 30000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    cfg = None

    def log_message(self, *args):  # sem poluir o console
        pass

    def _enviar(self, codigo: int, corpo: bytes, tipo: str) -> None:
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def _json(self, codigo: int, obj) -> None:
        self._enviar(codigo, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/":
            self._enviar(200, PAGINA.encode("utf-8"), "text/html; charset=utf-8")
            return
        conn = abrir_db(self.cfg["banco"])
        try:
            if url.path == "/api/resumo":
                self._json(200, api_resumo(conn, self.cfg))
            elif url.path == "/api/potencia":
                dia = q.get("dia", [agora().date().isoformat()])[0]
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dia):
                    self._json(400, {"erro": "dia inválido"})
                else:
                    self._json(200, api_potencia(conn, self.cfg, dia))
            elif url.path == "/api/diario":
                dias = max(1, min(366, int(q.get("dias", ["30"])[0])))
                self._json(200, api_diario(conn, self.cfg, dias))
            elif url.path == "/api/medidor":
                self._json(200, api_medidor_get(conn))
            elif url.path == "/api/ciclos":
                self._json(200, api_ciclos(conn, self.cfg))
            else:
                self._json(404, {"erro": "não encontrado"})
        except Exception as e:
            self._json(500, {"erro": str(e)})
        finally:
            conn.close()

    def do_POST(self):
        url = urlparse(self.path)
        try:
            tam = int(self.headers.get("Content-Length", "0"))
            if tam > 10_000_000:
                self._json(400, {"erro": "arquivo grande demais"})
                return
            bruto = self.rfile.read(tam)
            # Exigir estes tipos impede que outro site, aberto num navegador da rede, grave ou apague dados:
            # o navegador só os envia a outra origem após um preflight, que este servidor não autoriza.
            importar = url.path == "/api/cpfl/importar"
            esperado = "application/octet-stream" if importar else "application/json"
            if self.headers.get_content_type() != esperado:
                self._json(415, {"erro": f"use Content-Type: {esperado}"})
                return
            corpo = {} if importar else json.loads(bruto or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"erro": "corpo inválido"})
            return
        conn = abrir_db(self.cfg["banco"])
        try:
            if url.path == "/api/cpfl/importar":
                self._json(200, importar_cpfl(conn, bruto, unquote(self.headers.get("X-Filename", ""))))
            elif url.path == "/api/medidor":
                self._json(200, api_medidor_post(conn, self.cfg, corpo))
            elif url.path == "/api/medidor/apagar":
                conn.execute("DELETE FROM medidor WHERE id=?", (int(corpo.get("id", 0)),))
                conn.commit()
                self._json(200, {"ok": True})
            else:
                self._json(404, {"erro": "não encontrado"})
        except ErroUsuario as e:
            self._json(400, {"erro": str(e)})
        except Exception as e:
            self._json(500, {"erro": str(e)})
        finally:
            conn.close()


def ip_local() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # não envia nada, só descobre a interface
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "IP-DO-PC"


def main() -> None:
    ap = argparse.ArgumentParser(description="Painel solar local (coleta + web)")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.ini"))
    ap.add_argument("--log", help="grava as mensagens neste arquivo (usado quando roda sem janela)")
    args = ap.parse_args()
    if args.log:
        sys.stdout = sys.stderr = open(Path(__file__).resolve().parent / args.log, "a", buffering=1, encoding="utf-8")
        print(f"\n=== iniciado em {agora():%Y-%m-%d %H:%M:%S} ===", flush=True)

    cfg = carregar_config(args.config)
    preparar_db(cfg["banco"])

    parar = threading.Event()
    threading.Thread(target=coletar_loop, args=(cfg, parar), daemon=True).start()

    Handler.cfg = cfg
    try:
        servidor = ThreadingHTTPServer((cfg["bind"], cfg["porta_web"]), Handler)
    except OSError as e:
        sys.exit(f"Não consegui abrir a porta {cfg['porta_web']}: {e}")
    nomes = ", ".join(f"{d['nome']} ({d['host']})" for d in cfg["dispositivos"])
    print(f"Coletando {nomes} a cada {cfg['intervalo_s']}s | banco: {cfg['banco']}")
    print(f"Painel: http://localhost:{cfg['porta_web']}  (de outro aparelho: http://{ip_local()}:{cfg['porta_web']})")
    print("Ctrl+C para parar.", flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrado.")
    finally:
        parar.set()
        servidor.server_close()


if __name__ == "__main__":
    main()
