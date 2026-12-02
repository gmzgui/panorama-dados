"""
Panorama — dados fundamentalistas a partir da CVM (Dados Abertos)
------------------------------------------------------------------
Baixa os formulários oficiais das companhias abertas (DFP anual e ITR trimestral),
extrai os números das empresas listadas em ativos.txt e grava um resumo por ticker
em dados/<TICKER>.json. Roda sozinho toda semana pelo GitHub Actions.

Fontes (Portal de Dados Abertos da CVM):
  FCA  (ticker → CNPJ):  /dados/CIA_ABERTA/DOC/FCA/DADOS/fca_cia_aberta_<ano>.zip
  ITR  (trimestral):     /dados/CIA_ABERTA/DOC/ITR/DADOS/itr_cia_aberta_<ano>.zip
  DFP  (anual):          /dados/CIA_ABERTA/DOC/DFP/DADOS/dfp_cia_aberta_<ano>.zip

Versão 2.2 (02/12/2026): grava também dados/_resumo.json (múltiplos-base de todas as empresas num arquivo só,
usado pela ferramenta fundamentos_lote do conector 1.8); IGTI11 como unit de 3 ações; ativos.txt com o Ibovespa inteiro.
Versão 2.1 (20/11/2026): conferência da DRE não acusa mais os bancos no modelo COSIF (3.11 = reversão de JCP).
Versão 2 (19/11/2026): uma base (consolidado OU individual) por empresa em todos os anos; lucro dos
controladores conferido contra o lucro do período; tipo "seguradora" (PSSA3); conferência das somas
da DRE por trimestre; erro ou download falho em uma empresa não apaga nem derruba as outras.

Uso:  python atualizar.py            (anos padrão: últimos 6)
      python atualizar.py --anos 3
"""
import csv, io, json, os, re, sys, unicodedata, urllib.request, zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

BASE = os.environ.get("CVM_BASE", "https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC")
PASTA = os.path.dirname(os.path.abspath(__file__))
SAIDA = os.path.join(PASTA, "dados")
CACHE = os.path.join(PASTA, ".cache")

# Quantas ações formam uma unit (ticker terminado em 11 que não é FII/ETF).
# CNPJ de emissores cujo ticker pode não aparecer no FCA (ex.: units). Pode sobrescrever no ativos.txt.
CNPJ_PADRAO = {"BPAC11": "30306294000145"}

UNITS_PADRAO = {"IGTI11": 3, "BPAC11": 3, "SAPR11": 5, "TAEE11": 3, "KLBN11": 5, "SANB11": 2, "ALUP11": 3, "ENGI11": 5}

# Tipo de empresa quando a DRE da CVM não deixa claro (ex.: Porto Seguro publica no modelo de empresa comum,
# mas as aplicações da seguradora não são "caixa" e EV/dívida líquida não fazem sentido).
# Pode sobrescrever no ativos.txt: "PSSA3 seguradora", "XXXX3 banco" ou "XXXX3 geral".
TIPO_PADRAO = {"PSSA3": "seguradora", "BBSE3": "seguradora", "CXSE3": "seguradora", "IRBR3": "seguradora", "WIZC3": "seguradora"}
TIPOS = ("geral", "banco", "seguradora")

csv.field_size_limit(10_000_000)


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return s.strip().lower()


def num(v):
    """VL_CONTA vem como '2398719197.0000000000' ou '1.234,56'."""
    s = str(v or "").strip()
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def baixar(url):
    """Baixa com cache local (o Actions começa sempre limpo; localmente evita baixar de novo)."""
    os.makedirs(CACHE, exist_ok=True)
    destino = os.path.join(CACHE, url.rsplit("/", 1)[-1])
    if os.path.exists(destino) and os.path.getsize(destino) > 0:
        return destino
    print(f"  baixando {url}", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "panorama-dados (uso pessoal)"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r, open(destino, "wb") as f:
            while True:
                bloco = r.read(1 << 20)
                if not bloco:
                    break
                f.write(bloco)
    except Exception as e:
        print(f"  ! não foi possível baixar {url}: {e}", flush=True)
        if os.path.exists(destino):
            os.remove(destino)
        return None
    return destino


def linhas_csv(zip_path, padrao):
    """Itera as linhas (dict) do primeiro CSV do zip cujo nome casa com o padrão."""
    with zipfile.ZipFile(zip_path) as z:
        nomes = [n for n in z.namelist() if re.search(padrao, n, re.I)]
        if not nomes:
            return
        with z.open(nomes[0]) as bruto:
            texto = io.TextIOWrapper(bruto, encoding="latin-1", newline="")
            leitor = csv.DictReader(texto, delimiter=";")
            for linha in leitor:
                yield {k.strip(): (v or "").strip() for k, v in linha.items() if k}


def col(linha, *trechos):
    """Acha a coluna cujo nome contém todos os trechos (robusto a mudanças de caixa)."""
    for k in linha:
        nk = norm(k)
        if all(t in nk for t in trechos):
            return k
    return None


def so_digitos(s):
    return re.sub(r"\D", "", s or "")


# ---------------------------------------------------------------- ativos.txt
def ler_ativos():
    ativos, units = [], dict(UNITS_PADRAO)
    caminho = os.path.join(PASTA, "ativos.txt")
    with open(caminho, encoding="utf-8") as f:
        for bruto in f:
            linha = bruto.split("#", 1)[0].strip()
            if not linha:
                continue
            partes = linha.replace(";", " ").replace(",", " ").split()
            t = partes[0].upper()
            ativos.append(t)
            for p in partes[1:]:
                if p.lower() in TIPOS:
                    units["__tipo__" + t] = p.lower()
                elif p.isdigit():
                    units[t] = int(p)
                elif re.fullmatch(r"\d{14}", so_digitos(p)):
                    units.setdefault("__cnpj__" + t, so_digitos(p))
    return ativos, units


# ---------------------------------------------------------------- ticker → CNPJ
def mapa_tickers(anos, ativos, extras):
    alvo = set(ativos)
    mapa = {t: extras["__cnpj__" + t] for t in ativos if "__cnpj__" + t in extras}
    for ano in sorted(anos, reverse=True):
        if alvo <= set(mapa):
            break
        z = baixar(f"{BASE}/FCA/DADOS/fca_cia_aberta_{ano}.zip")
        if not z:
            continue
        ck = cn = None
        for l in linhas_csv(z, r"valor_mobiliario"):
            if ck is None:
                ck, cn = col(l, "negocia"), col(l, "cnpj")
                if not ck or not cn:
                    print("  ! colunas de ticker/CNPJ não encontradas no FCA:", list(l)[:12])
                    break
            t = l.get(ck, "").upper()
            if t in alvo and t not in mapa:
                mapa[t] = so_digitos(l.get(cn))
    # Units e tickers sem cadastro próprio: tenta o mesmo prefixo (BPAC11 → BPAC3/BPAC5)
    return mapa


# ---------------------------------------------------------------- leitura dos formulários
def ultimo_versao(linhas_por_doc):
    """Mantém só a maior VERSAO de cada (CNPJ, DT_REFER)."""
    melhor = {}
    for (cnpj, ref, versao) in linhas_por_doc:
        k = (cnpj, ref)
        if k not in melhor or versao > melhor[k]:
            melhor[k] = versao
    return melhor


def ler_formulario(zip_path, prefixo, cnpjs):
    """Lê as duas bases (consolidado e individual), marcadas em "_base". A escolha de UMA base por
    empresa, igual para todos os anos, é feita em montar(): misturar as duas entre anos estraga os
    trimestres calculados por diferença (ex.: 4º tri = DFP consolidada − 9 meses do ITR individual)."""
    out = {"DRE": [], "BPA": [], "BPP": [], "DFC": [], "CAP": []}
    for chave, padrao in (("DRE", r"_DRE_con_"), ("BPA", r"_BPA_con_"), ("BPP", r"_BPP_con_"), ("DFC", r"_DFC_MI_con_")):
        for base, pad in (("con", padrao), ("ind", padrao.replace("_con_", "_ind_"))):
            for l in linhas_csv(zip_path, pad) or []:
                if so_digitos(l.get("CNPJ_CIA")) in cnpjs:
                    l["_base"] = base
                    out[chave].append(l)
    for l in linhas_csv(zip_path, r"composicao_capital") or []:
        if so_digitos(l.get("CNPJ_CIA")) in cnpjs:
            out["CAP"].append(l)
    return out


def escala(l):
    return 1000.0 if norm(l.get("ESCALA_MOEDA")) == "mil" else 1.0


def meses(ini, fim):
    a, b = date.fromisoformat(ini), date.fromisoformat(fim)
    return (b.year - a.year) * 12 + (b.month - a.month) + 1


def filtra_ultima_versao(linhas):
    versoes = ultimo_versao([(so_digitos(l.get("CNPJ_CIA")), l.get("DT_REFER"), int(l.get("VERSAO") or 0)) for l in linhas])
    return [l for l in linhas if versoes.get((so_digitos(l.get("CNPJ_CIA")), l.get("DT_REFER"))) == int(l.get("VERSAO") or 0)]


# ---------------------------------------------------------------- identificação das contas
def tipo_empresa(dre):
    for l in dre:
        if l.get("CD_CONTA") == "3.01":
            d = norm(l.get("DS_CONTA"))
            if "intermedia" in d:
                return "banco"
            if "premio" in d or "seguro" in d or "previdencia" in d:
                return "seguradora"
            return "geral"
    return "geral"


def nivel(cd):
    return cd.count(".")


def contas_dre(cd, ds):
    """Devolve o(s) nome(s) padronizado(s) desta conta da DRE."""
    d = norm(ds)
    nomes = []
    if cd == "3.01":
        nomes.append("receita")
    if nivel(cd) == 1 and "resultado bruto" in d:
        nomes.append("resultado_bruto")
    if nivel(cd) == 1 and "antes do resultado financeiro" in d:
        nomes.append("ebit")
    if nivel(cd) == 1 and ("lucro" in d or "prejuizo" in d) and ("periodo" in d or "exercicio" in d) and "antes" not in d:
        nomes.append("lucro_liquido")
    if nivel(cd) == 2 and "controladora" in d and "nao" not in d and cd.startswith("3."):
        nomes.append("lucro_controladores")
    if nivel(cd) == 2 and "nao controlador" in d and cd.startswith("3."):
        nomes.append("lucro_minoritarios")
    # resultado operacional (empresas comuns; em bancos e seguradoras os nomes das contas são outros)
    if nivel(cd) == 1 and "custo" in d and "resultado" not in d:
        nomes.append("custo")
    if nivel(cd) == 1 and "despesas" in d and "operaciona" in d and "intermedia" not in d:
        nomes.append("despesas_operacionais")
    if nivel(cd) == 2 and cd.startswith("3.04.") and "vendas" in d:
        nomes.append("despesas_vendas")
    if nivel(cd) == 2 and cd.startswith("3.04.") and "administrativ" in d:
        nomes.append("despesas_ga")
    if nivel(cd) == 2 and cd.startswith("3.04.") and "equivalencia" in d:
        nomes.append("equivalencia")
    if nivel(cd) == 1 and d.startswith("resultado financeiro"):
        nomes.append("resultado_financeiro")
    if nivel(cd) == 1 and "antes" in d and "tributos" in d and "financeiro" not in d:
        nomes.append("lair")
    if nivel(cd) == 1 and "imposto de renda" in d:
        nomes.append("ir")
    return nomes


# Depreciação, amortização e exaustão: linhas de ajuste da DFC (método indireto), 6.01.01.xx
NAO_DA = ("transac", "juros", "emprest", "financiamento", "debenture", "premio", "desagio", "ajuste a valor presente")


def eh_da(cd, ds):
    d = norm(ds)
    if not cd.startswith("6.01.01.") or nivel(cd) != 3:
        return False
    if any(x in d for x in NAO_DA):
        return False
    return "deprecia" in d or "exaust" in d or "deple" in d or "amortiza" in d


def valor_trimestre(tab, n, fim, calculados):
    """Valor de 3 meses da conta n no trimestre que termina em fim.
    Usa o valor trimestral; se faltar, deriva do acumulado no ano (YTD) menos o acumulado do trimestre anterior."""
    f = date.fromisoformat(fim)
    ini_tri = date(f.year, f.month - 2, 1).isoformat()
    ini_ano = date(f.year, 1, 1).isoformat()
    v = tab.get((n, ini_tri, fim))
    if v is not None:
        return v
    ytd = tab.get((n, ini_ano, fim))
    if ytd is None:
        return None
    if f.month == 3:
        return ytd
    fim_ant = (date(f.year, f.month - 2, 1) - timedelta(days=1)).isoformat()
    ant = tab.get((n, ini_ano, fim_ant))
    if ant is not None:
        return ytd - ant
    # sem o acumulado anterior: acumulado do ano − trimestres já calculados do mesmo ano
    feitos = calculados.get(n, {})
    anteriores = [v for ff, v in feitos.items() if ff[:4] == fim[:4] and ff < fim]
    if len(anteriores) == f.month // 3 - 1 and all(x is not None for x in anteriores):
        return ytd - sum(anteriores)
    return None


# ---------------------------------------------------------------- montagem por empresa
def escolher_base(cnpj, itrs, dfps):
    """Uma base só por empresa: a que cobre mais fins de trimestre na DRE (empate → consolidado)."""
    cob = {"con": set(), "ind": set()}
    for bloco in itrs + dfps:
        for l in bloco["DRE"]:
            if so_digitos(l.get("CNPJ_CIA")) == cnpj and norm(l.get("ORDEM_EXERC")).startswith("ultimo"):
                cob.setdefault(l.get("_base", "con"), set()).add(l.get("DT_FIM_EXERC"))
    return "con" if len(cob["con"]) >= len(cob["ind"]) and cob["con"] else ("ind" if cob["ind"] else "con")


def da_empresa(bloco, chave, cnpj, base):
    for l in bloco.get(chave, []):
        if so_digitos(l.get("CNPJ_CIA")) == cnpj and l.get("_base", "con") == base and norm(l.get("ORDEM_EXERC")).startswith("ultimo"):
            yield l


def corrigir_controladores(tab, cod, cd_nome):
    """Lucro dos controladores coerente com o lucro do período, em cada período informado (antes de
    calcular trimestres por diferença). Algumas empresas deixam 3.11.01 zerado no ITR (ex.: Dexxos):
    sem a correção, o 4º trimestre (anual − 9 meses) sai inflado e o P/L/ROE ficam errados."""
    ajustes = []
    for (n, ini, fim) in list(tab):
        if n != "lucro_liquido":
            continue
        luc = tab[(n, ini, fim)]
        c = tab.get(("lucro_controladores", ini, fim))
        m = tab.get(("lucro_minoritarios", ini, fim)) or 0.0
        if c is None or luc is None:
            continue
        tol = max(0.01 * abs(luc), 5e3)  # CVM arredonda em milhares de reais
        if abs(c + m - luc) <= tol:
            continue
        novo = luc - m
        tab[("lucro_controladores", ini, fim)] = novo
        cd = cd_nome.get(("lucro_controladores", ini, fim))
        if cd and (cd, ini, fim) in cod:
            cod[(cd, ini, fim)] = novo
        ajustes.append(f"{ini} a {fim}: lucro dos controladores informado {c/1e6:.1f} mi não fecha com o lucro "
                       f"{luc/1e6:.1f} mi − minoritários {m/1e6:.1f} mi; usado {novo/1e6:.1f} mi")
    return ajustes


def conferir_trimestre(contas, tipo):
    """Confere as somas da DRE do trimestre. Devolve a lista de problemas (vazia = ok)."""
    x = {c: v for c, _, v in contas}
    ds = {c: norm(d) for c, d, _ in contas}
    probs = []
    def ok(a, b):
        return a is None or b is None or abs(a - b) <= max(0.02 * max(abs(a), abs(b)), 5e3)
    g = x.get
    if tipo == "geral" and g("3.03") is not None and g("3.01") is not None and g("3.02") is not None and not ok(g("3.03"), g("3.01") + g("3.02")):
        probs.append("lucro bruto ≠ receita + custo")
    if g("3.05") is not None and g("3.03") is not None and g("3.04") is not None and not ok(g("3.05"), g("3.03") + g("3.04")):
        probs.append("EBIT ≠ lucro bruto + despesas operacionais")
    # bancos (modelo COSIF) usam 3.11 para "Reversão dos JCP" e o lucro fica em 3.13: só confere quando 3.11 é o lucro
    eh_lucro = "lucro" in ds.get("3.11", "") or "prejuizo" in ds.get("3.11", "")
    if eh_lucro and g("3.11") is not None and g("3.09") is not None and not ok(g("3.11"), g("3.09") + (g("3.10") or 0)):
        probs.append("lucro do período ≠ operações continuadas + descontinuadas")
    return probs


def montar(cnpj, dfps, itrs, tipo_forcado=None):
    """dfps/itrs: listas de dicts {DRE,BPA,BPP,DFC,CAP} já filtrados por versão."""
    base = escolher_base(cnpj, itrs, dfps)
    # valores de DRE por (conta, inicio, fim) — só ÚLTIMO exercício
    dre = defaultdict(dict)
    cod, desc, cd_nome = {}, {}, {}
    todas_dre = []
    for bloco in dfps + itrs:
        for l in da_empresa(bloco, "DRE", cnpj, base):
            todas_dre.append(l)
            ini, fim = l.get("DT_INI_EXERC"), l.get("DT_FIM_EXERC")
            if not ini or not fim:
                continue
            v = num(l.get("VL_CONTA"))
            if v is None:
                continue
            cd = l.get("CD_CONTA", "")
            for nome in contas_dre(cd, l.get("DS_CONTA")):
                # se a mesma conta padronizada aparecer duas vezes no mesmo período, fica a 1ª (nível mais alto)
                if "v" not in dre[(nome, ini, fim)]:
                    dre[(nome, ini, fim)]["v"] = v * escala(l)
                    cd_nome[(nome, ini, fim)] = cd
            # DRE completa por código de conta (níveis 1 e 2), para a tabela da ficha
            if cd.startswith("3.") and nivel(cd) <= 2:
                cod[(cd, ini, fim)] = v * escala(l)
                desc.setdefault(cd, {})[fim] = (l.get("DS_CONTA") or "").strip()
    tipo = tipo_forcado or tipo_empresa(todas_dre)

    # DFC: depreciação/amortização (para o EBITDA) e caixa das operações — sempre acumulado no ano
    dfc = defaultdict(float)
    for bloco in dfps + itrs:
        for l in da_empresa(bloco, "DFC", cnpj, base):
            ini, fim, cd = l.get("DT_INI_EXERC"), l.get("DT_FIM_EXERC"), l.get("CD_CONTA", "")
            v = num(l.get("VL_CONTA"))
            if not ini or not fim or v is None:
                continue
            v *= escala(l)
            if eh_da(cd, l.get("DS_CONTA")):
                dfc[("da", ini, fim)] += v
            elif cd == "6.01":
                dfc[("fco", ini, fim)] = v

    # trimestres: valores de 3 meses; se faltar, deriva de acumulados (YTD)
    fins = sorted({fim for (_, ini, fim) in dre})
    nomes = ["receita", "resultado_bruto", "ebit", "lucro_liquido", "lucro_controladores"]
    extras = ["custo", "despesas_operacionais", "despesas_vendas", "despesas_ga", "equivalencia",
              "resultado_financeiro", "lair", "ir"]
    tab = {k: d["v"] for k, d in dre.items()}
    ajustes = corrigir_controladores(tab, cod, cd_nome)
    codigos = sorted({c for (c, _, _) in cod}, key=lambda c: [int(x) for x in c.split(".")])
    calc, calc_cod, calc_dfc = {}, {}, {}
    trimestres = []
    for fim in fins:
        f = date.fromisoformat(fim)
        if f.month not in (3, 6, 9, 12):
            continue
        # "trimestral" = a CVM informou os 3 meses; "diferenca" = acumulado do ano − acumulado anterior
        ini_tri = date(f.year, f.month - 2, 1).isoformat()
        linha = {"fim": fim, "origem": "trimestral" if ("lucro_liquido", ini_tri, fim) in tab or f.month == 3 else "diferenca"}
        tem = False
        for n in nomes + extras:
            v = valor_trimestre(tab, n, fim, calc)
            calc.setdefault(n, {})[fim] = v
            if v is not None and n in nomes:
                tem = True
            if n in nomes or v is not None:
                linha[n] = v
        if not tem:
            continue
        # depreciação/amortização, EBITDA (critério ICVM 527: EBIT + D&A) e caixa das operações
        for n in ("da", "fco"):
            v = valor_trimestre(dfc, n, fim, calc_dfc)
            calc_dfc.setdefault(n, {})[fim] = v
            linha[n] = v
        linha["ebitda"] = linha["ebit"] + linha["da"] if linha.get("ebit") is not None and linha.get("da") is not None else None
        # DRE completa: [código, descrição, valor do trimestre]
        contas = []
        for c in codigos:
            v = valor_trimestre(cod, c, fim, calc_cod)
            calc_cod.setdefault(c, {})[fim] = v
            if v is not None:
                ds = desc[c].get(fim) or desc[c][max(desc[c])]
                contas.append([c, ds, round(v)])
        linha["dre"] = contas
        probs = conferir_trimestre(contas, tipo)
        if probs:
            linha["conferencia"] = probs
        trimestres.append(linha)

    # balanço por data de referência (ÚLTIMO)
    bal = defaultdict(dict)
    for bloco in dfps + itrs:
        for chave in ("BPA", "BPP"):
            for l in da_empresa(bloco, chave, cnpj, base):
                ref = l.get("DT_FIM_EXERC") or l.get("DT_REFER")
                cd, d = l.get("CD_CONTA", ""), norm(l.get("DS_CONTA"))
                v = num(l.get("VL_CONTA"))
                if v is None:
                    continue
                v *= escala(l)
                b = bal[ref]
                if cd == "1":
                    b["ativo_total"] = v
                elif cd == "1.01.01":
                    b["caixa"] = b.get("caixa", 0) + v
                elif cd == "1.01.02" and "aplica" in d:
                    b["caixa"] = b.get("caixa", 0) + v
                elif nivel(cd) == 1 and cd.startswith("2.") and "patrimonio liquido" in d:
                    b["pl"] = v
                elif nivel(cd) == 2 and cd.startswith("2.0") and "nao controlador" in d:
                    b["minoritarios"] = v
                elif nivel(cd) == 2 and cd.startswith(("2.01.", "2.02.")) and "emprestimos e financiamentos" in d:
                    b["divida_bruta"] = b.get("divida_bruta", 0) + v
    balancos = []
    for ref in sorted(bal):
        b = bal[ref]
        if "pl" not in b and "ativo_total" not in b:
            continue
        pl = b.get("pl")
        item = {"data": ref, "ativo_total": b.get("ativo_total"), "pl": pl,
                "pl_controladores": (pl - b.get("minoritarios", 0)) if pl is not None else None}
        if tipo == "geral":
            item["caixa"] = b.get("caixa")
            item["divida_bruta"] = b.get("divida_bruta", 0.0)
            item["divida_liquida"] = item["divida_bruta"] - (b.get("caixa") or 0)
        balancos.append(item)

    # ações (composição do capital mais recente)
    acoes = None
    caps = [l for bloco in itrs + dfps for l in bloco["CAP"] if so_digitos(l.get("CNPJ_CIA")) == cnpj]
    if caps:
        caps.sort(key=lambda l: (l.get("DT_REFER", ""), int(l.get("VERSAO") or 0)))
        l = caps[-1]
        tot, tes = col(l, "total", "integr"), col(l, "total", "tesour")
        on, pn = col(l, "ordin", "integr"), col(l, "pref", "integr")
        total = num(l.get(tot)) if tot else None
        if total is None and on:
            total = (num(l.get(on)) or 0) + (num(l.get(pn)) or 0 if pn else 0)
        tesouraria = num(l.get(tes)) if tes else 0
        if total:
            acoes = {"data": l.get("DT_REFER"), "total": total, "tesouraria": tesouraria or 0,
                     "em_circulacao": total - (tesouraria or 0),
                     "ordinarias": num(l.get(on)) if on else None, "preferenciais": num(l.get(pn)) if pn else None}

    # Algumas companhias informam a composição do capital em milhares de ações.
    # Se o patrimônio por ação passar de R$ 1.000, a quantidade está em milhares.
    if acoes and balancos:
        pl_ref = balancos[-1].get("pl_controladores") or balancos[-1].get("pl")
        if pl_ref and acoes["em_circulacao"] and pl_ref / acoes["em_circulacao"] > 1000:
            for k in ("total", "tesouraria", "em_circulacao", "ordinarias", "preferenciais"):
                if acoes.get(k) is not None:
                    acoes[k] *= 1000
            acoes["ajuste"] = "quantidade informada em milhares; multiplicada por 1.000"
    denom = next((l.get("DENOM_CIA") for l in todas_dre if l.get("DENOM_CIA")), None)
    cd_cvm = next((l.get("CD_CVM") for l in todas_dre if l.get("CD_CVM")), None)
    avisos = []
    if base == "ind":
        avisos.append("Demonstrações individuais (a empresa não publica o consolidado no ITR): o lucro pode diferir do consolidado do release.")
    ult = trimestres[-24:]
    ruins = [t["fim"] for t in ult[-8:] if t.get("conferencia")]
    if ruins:
        avisos.append("Somas da DRE não fecham em " + ", ".join(ruins) + ": confira esses trimestres no release da empresa.")
    return {"empresa": denom, "cnpj": cnpj, "cd_cvm": cd_cvm, "tipo": tipo, "demonstracoes": "individual" if base == "ind" else "consolidado",
            "trimestres": ult, "balancos": balancos[-12:], "acoes": acoes, "avisos": avisos, "ajustes": ajustes[-12:]}


def ttm(trimestres):
    ult = trimestres[-4:]
    if len(ult) < 4:
        return None
    out = {"periodo": f"{ult[0]['fim'][:7]} a {ult[-1]['fim'][:7]}"}
    for n in ("receita", "resultado_bruto", "ebit", "ebitda", "da", "lucro_liquido", "lucro_controladores", "fco"):
        vals = [t.get(n) for t in ult]
        out[n] = sum(vals) if all(v is not None for v in vals) else None
    return out


# ---------------------------------------------------------------- principal
def gravar_resumo(ativos, agora):
    """dados/_resumo.json: o essencial de cada empresa para calcular múltiplos com o preço do dia
    (ações, units, lucro/EBIT/receita dos 12 meses, patrimônio e dívida do último balanço)."""
    out = {"atualizado_em": agora, "fonte": "CVM — Portal de Dados Abertos (DFP/ITR)", "ativos": {}}
    for t in ativos:
        caminho = os.path.join(SAIDA, f"{t}.json")
        if not os.path.exists(caminho):
            continue
        try:
            with open(caminho, encoding="utf-8") as f:
                r = json.load(f)
        except Exception:
            continue
        bal = (r.get("balancos") or [{}])[-1]
        tri = r.get("trimestres") or []
        out["ativos"][t] = {
            "empresa": r.get("empresa"), "tipo": r.get("tipo"), "demonstracoes": r.get("demonstracoes"),
            "acoes_em_circulacao": (r.get("acoes") or {}).get("em_circulacao"), "acoes_por_unit": r.get("acoes_por_unit", 1),
            "ttm": {k: (r.get("ttm") or {}).get(k) for k in ("receita", "ebit", "ebitda", "lucro_liquido", "lucro_controladores")},
            "pl": bal.get("pl"), "pl_controladores": bal.get("pl_controladores"), "divida_liquida": bal.get("divida_liquida"),
            "data_balanco": bal.get("data"), "ultimo_trimestre": tri[-1]["fim"] if tri else None,
        }
    with open(os.path.join(SAIDA, "_resumo.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(f"  _resumo.json: {len(out['ativos'])} empresas")


def main():
    anos_n = 6
    if "--anos" in sys.argv:
        anos_n = int(sys.argv[sys.argv.index("--anos") + 1])
    hoje = date.today()
    anos = list(range(hoje.year - anos_n + 1, hoje.year + 1))
    ativos, extras = ler_ativos()
    print(f"Ativos: {', '.join(ativos)}")

    print("1/3 Identificando empresas (FCA)…")
    mapa = mapa_tickers(anos, ativos, extras)
    # units/tickers sem código próprio no FCA: tenta outra classe do mesmo emissor
    if set(ativos) - set(mapa):
        for ano in sorted(anos, reverse=True):
            z = baixar(f"{BASE}/FCA/DADOS/fca_cia_aberta_{ano}.zip")
            if not z:
                continue
            for l in linhas_csv(z, r"valor_mobiliario"):
                ck, cn = col(l, "negocia"), col(l, "cnpj")
                t = l.get(ck, "").upper() if ck else ""
                for alvo in set(ativos) - set(mapa):
                    if t[:4] == alvo[:4] and t != alvo:
                        mapa[alvo] = so_digitos(l.get(cn))
            break
    for t in ativos:
        if t not in mapa and t in CNPJ_PADRAO:
            mapa[t] = CNPJ_PADRAO[t]
            print(f"  {t}: usando CNPJ conhecido {mapa[t]}")
    for t in ativos:
        print(f"  {t}: {'CNPJ ' + mapa[t] if t in mapa else 'não encontrado na CVM (ETF, FII, BDR ou ticker errado)'}")
    cnpjs = set(mapa.values())
    if not cnpjs:
        print("Nenhuma empresa encontrada. Confira ativos.txt.")
        return 1

    print("2/3 Lendo DFP (anual) e ITR (trimestral)…")
    dfps, itrs, faltou = [], [], []
    for ano in anos:
        for tipo, lista in (("DFP", dfps), ("ITR", itrs)):
            z = baixar(f"{BASE}/{tipo}/DADOS/{tipo.lower()}_cia_aberta_{ano}.zip")
            if not z:
                # o DFP do ano corrente ainda não existe; qualquer outro arquivo faltando é falha de download
                if not (tipo == "DFP" and ano == hoje.year):
                    faltou.append(f"{tipo} {ano}")
                continue
            bloco = ler_formulario(z, tipo, cnpjs)
            for k in ("DRE", "BPA", "BPP", "DFC", "CAP"):
                bloco[k] = filtra_ultima_versao(bloco[k])
            lista.append(bloco)
            print(f"  {tipo} {ano}: {sum(len(v) for v in bloco.values())} linhas das empresas", flush=True)

    print("3/3 Gravando dados/…")
    os.makedirs(SAIDA, exist_ok=True)
    agora = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    indice = {"atualizado_em": agora, "fonte": "CVM — Portal de Dados Abertos (DFP/ITR/FCA)", "ativos": {}}
    if faltou:
        print(f"  ! arquivos que não baixaram: {', '.join(faltou)} — quem ficar com menos dados mantém o arquivo anterior")
    erros = 0
    for t in ativos:
        if t not in mapa:
            indice["ativos"][t] = {"status": "sem dados na CVM"}
            continue
        destino = os.path.join(SAIDA, f"{t}.json")
        antigo = None
        if os.path.exists(destino):
            try:
                with open(destino, encoding="utf-8") as f:
                    antigo = json.load(f)
            except Exception:
                antigo = None
        try:
            tipo_t = extras.get("__tipo__" + t) or TIPO_PADRAO.get(t)
            r = montar(mapa[t], dfps, itrs, tipo_t)
            if not r["trimestres"]:
                raise ValueError("nenhum trimestre encontrado")
            r.update({"ticker": t, "acoes_por_unit": extras.get(t, 1), "ttm": ttm(r["trimestres"]),
                      "atualizado_em": agora, "fonte": "CVM — Portal de Dados Abertos (DFP/ITR)",
                      "unidade": "R$ (valores já convertidos da escala da CVM)"})
            ult = r["trimestres"][-1]["fim"]
            ult_ant = antigo["trimestres"][-1]["fim"] if antigo and antigo.get("trimestres") else None
            if ult_ant and ult < ult_ant:
                # download incompleto: não troca dados bons por dados com menos trimestres
                indice["ativos"][t] = {"status": "mantido (download incompleto)", "empresa": antigo.get("empresa"),
                                       "ultimo_trimestre": ult_ant, "trimestres": len(antigo["trimestres"])}
                print(f"  {t}: novo último trimestre {ult} é anterior ao já gravado {ult_ant}; arquivo anterior mantido")
                continue
            with open(destino, "w", encoding="utf-8") as f:
                json.dump(r, f, ensure_ascii=False, separators=(",", ":"))
            indice["ativos"][t] = {"status": "ok", "empresa": r["empresa"], "ultimo_trimestre": ult, "trimestres": len(r["trimestres"]),
                                   "demonstracoes": r["demonstracoes"], "tipo": r["tipo"], "avisos": r["avisos"]}
            print(f"  {t}: {r['empresa']} · {len(r['trimestres'])} trimestres · último {ult} · tipo {r['tipo']} · {r['demonstracoes']}")
            for a in r["ajustes"]:
                print(f"     ajuste: {a}")
            for a in r["avisos"]:
                print(f"     aviso: {a}")
        except Exception as e:  # erro em uma empresa não derruba as outras
            erros += 1
            indice["ativos"][t] = {"status": f"erro: {e}" + (" (arquivo anterior mantido)" if antigo else "")}
            print(f"  ! {t}: erro ao montar ({e}); {'arquivo anterior mantido' if antigo else 'sem arquivo'}")
    if faltou:
        indice["downloads_falharam"] = faltou
    with open(os.path.join(SAIDA, "_indice.json"), "w", encoding="utf-8") as f:
        json.dump(indice, f, ensure_ascii=False, indent=1)
    gravar_resumo(ativos, agora)
    print("Pronto." + (f" ({erros} empresa(s) com erro)" if erros else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
