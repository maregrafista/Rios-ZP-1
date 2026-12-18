#!/usr/bin/env python3
"""Atualiza o app a partir da planilha de réguas.

Uso (na raiz do repositório):
    python3 tools/atualizar.py                # usa a planilha mais recente de dados/*.xlsx
    python3 tools/atualizar.py planilha.xlsx  # planilha indicada
    opções: --revisar  aceita valores diferentes em dias já fechados
            --forcar   regera mesmo que a planilha não tenha mudado
            --regenerar  só recalcula a partir de dados/base (após lançamentos manuais), sem ler planilha

Fluxo: lê o cabeçalho (pares "Data" | "<Estação>"), reduz a um valor por dia (a última leitura),
cadastra só o que é novo em dados/base/leituras.json, refaz o controle de qualidade, recalcula
a previsão e grava data.json. Dia fechado com valor diferente não é sobrescrito: vai ao relatório.
Dependência: openpyxl.
"""
import sys, json, hashlib, statistics as st, unicodedata, datetime as dt
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
BASE = RAIZ / "dados" / "base"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from previsao import prever_estacao  # noqa: E402

LIMITE_QC_M, JANELA_QC, PASSADAS_QC = 0.5, 5, 3
RELATORIO = []


def log(*a):
    s = " ".join(str(x) for x in a)
    RELATORIO.append(s)
    print(s)


def norm(s):
    return "".join(c for c in unicodedata.normalize("NFD", str(s)) if unicodedata.category(c) != "Mn").strip().lower()


def slug(s):
    return norm(s).replace(" ", "-")


def _quando(p):
    """Instante do último commit que tocou o arquivo (senão, a data de modificação)."""
    import subprocess
    try:
        s = subprocess.run(["git", "log", "-1", "--format=%ct", "--", str(p)], cwd=RAIZ, capture_output=True, text=True).stdout.strip()
        return float(s) if s else p.stat().st_mtime
    except Exception:
        return p.stat().st_mtime


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def ler_planilha(caminho, estacoes):
    import openpyxl
    ws = openpyxl.load_workbook(caminho, data_only=True, read_only=True).worksheets[0]
    linhas = ws.iter_rows(values_only=True)
    cab = next(linhas)
    nomes = {norm(e["estacao"]): e["estacao"] for e in estacoes}
    cols, ignoradas = {}, []
    for c in range(len(cab) - 1):
        if cab[c] is not None and norm(cab[c]) == "data" and cab[c + 1] is not None:
            (cols.__setitem__(nomes[norm(cab[c + 1])], (c, c + 1)) if norm(cab[c + 1]) in nomes else ignoradas.append(str(cab[c + 1])))
    dia = {e: {} for e in cols}
    lidas = 0
    for r in linhas:
        for e, (cd, cv) in cols.items():
            if cv >= len(r) or r[cd] is None or r[cv] is None or not isinstance(r[cd], dt.datetime):
                continue
            try:
                v = float(r[cv])
            except (TypeError, ValueError):
                continue
            lidas += 1
            k = r[cd].date().isoformat()
            if k not in dia[e] or r[cd].isoformat() > dia[e][k][1]:
                dia[e][k] = (round(v, 3), r[cd].isoformat(timespec="minutes"))
    return dia, lidas, ignoradas


def qc(serie):
    """Controle de qualidade em dois filtros.
    1) Pico local: descarta leitura a mais de LIMITE_QC_M da mediana dos vizinhos em ±JANELA_QC dias (≥ 3 vizinhos; 3 passadas).
    2) Série: descarta leitura com |valor − média| ≥ 3 desvios-padrão da série quando forma sequência de até 5 dias (isolada)."""
    import bisect
    desc = []
    ords = {k: dt.date.fromisoformat(k).toordinal() for k in serie}
    atual = dict(serie)
    for _ in range(PASSADAS_QC):
        ks = sorted(atual, key=lambda k: ords[k])
        o = [ords[k] for k in ks]
        ruins = []
        for i, k in enumerate(ks):
            a, b = bisect.bisect_left(o, o[i] - JANELA_QC), bisect.bisect_right(o, o[i] + JANELA_QC)
            viz = [atual[ks[j]] for j in range(a, b) if j != i]
            if len(viz) >= 3 and abs(atual[k] - st.median(viz)) > LIMITE_QC_M:
                # Fim da série: enchente ou vazante rápida deixa a mediana dos vizinhos (só do lado passado) atrasada.
                # Nos últimos 14 dias, leitura contínua com os vizinhos imediatos (passo ≤ 0,8 m) é mantida.
                if o[i] >= o[-1] - 14:
                    ant = [atual[ks[j]] for j in range(max(0, i - 2), i) if o[i] - o[j] <= 2]
                    prox = [atual[ks[j]] for j in range(i + 1, min(len(ks), i + 3)) if o[j] - o[i] <= 2]
                    if ant and abs(atual[k] - ant[-1]) <= 0.8 and (not prox or abs(prox[0] - atual[k]) <= 0.8):
                        continue
                ruins.append((k, st.median(viz)))
        if not ruins:
            break
        for k, med in ruins:
            desc.append({"data": k, "regua": atual[k], "mediana_local": round(med, 2), "desvio_m": round(atual[k] - med, 2), "criterio": "pico local"})
        for k, _ in ruins:
            del atual[k]
    if len(atual) > 30:
        # 3 σ da série: candidatos são as leituras com |valor − média| ≥ 3 desvios-padrão. Só são descartadas as que formam
        # sequências curtas (≤ 5 dias): erro de digitação ou de transmissão. Sequências longas são cheias/vazantes reais
        # (ex.: vazante recorde de Manaus em out/2024, ~12,3 m, fica a ~3 σ da média geral) e permanecem na série.
        v = list(atual.values())
        mu, sd = st.fmean(v), st.pstdev(v)
        cand = sorted(k for k in atual if sd > 0 and abs(atual[k] - mu) >= 3 * sd)
        runs, cur = [], []
        for k in cand:
            if cur and ords[k] - ords[cur[-1]] > 3:
                runs.append(cur); cur = []
            cur.append(k)
        if cur:
            runs.append(cur)
        for r in runs:
            if ords[r[-1]] - ords[r[0]] + 1 <= 5:
                for k in r:
                    desc.append({"data": k, "regua": atual[k], "mediana_local": round(mu, 2), "desvio_m": round(atual[k] - mu, 2), "criterio": "≥ 3 σ da série (isolada)"})
                    del atual[k]
    return atual, desc


def mesclar(mestre, dia, estacoes, revisar):
    for e in estacoes:
        n = e["estacao"]
        if n not in dia:
            log(f"{n:<16} sem coluna na planilha")
            continue
        m = mestre.setdefault(n, {})
        ultimo = max(m) if m else ""
        novos = atual = iguais = 0
        conflitos = []
        for k, (v, ts) in sorted(dia[n].items()):
            if k not in m:
                m[k] = [v, ts]; novos += 1
            elif abs(m[k][0] - v) < 1e-9:
                iguais += 1
            elif k == ultimo or revisar:
                m[k] = [v, ts]; atual += 1
            else:
                conflitos.append((k, m[k][0], v))
        log(f"{n:<16} novos {novos:>5}  atualizados {atual:>3}  iguais {iguais:>5}  conflitos {len(conflitos):>3}  último dia {max(m)}")
        for k, a, b in conflitos[:10]:
            log(f"    conflito {k}: base {a} × planilha {b} (não alterado)")
    return mestre


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    revisar, forcar = "--revisar" in sys.argv, "--forcar" in sys.argv
    estacoes = json.load(open(BASE / "estacoes.json", encoding="utf-8"))
    mestre_p, data_p = BASE / "leituras.json", RAIZ / "data.json"
    mestre = json.load(open(mestre_p, encoding="utf-8")) if mestre_p.exists() else {}
    antigo = json.load(open(data_p, encoding="utf-8")) if data_p.exists() else {}
    xlsx = Path(args[0]) if args else None
    if xlsx is None:
        c = sorted((RAIZ / "dados").glob("*.xlsx"), key=_quando)
        xlsx = c[-1] if c else None
    regen = "--regenerar" in sys.argv
    h = sha(xlsx) if xlsx else None
    if regen:
        h = antigo.get("planilha", {}).get("sha256"); xlsx = Path(antigo.get("planilha", {}).get("nome") or "") if antigo else None
    if xlsx and not regen and h == antigo.get("planilha", {}).get("sha256") and not forcar and not args:
        print("Planilha sem mudança desde a última atualização. Nada a fazer.")
        return 0
    if xlsx and not regen:
        dia, lidas, ign = ler_planilha(xlsx, estacoes)
        log(f"Planilha: {xlsx.name} ({lidas} leituras)")
        if ign:
            log("Colunas ignoradas (estação não cadastrada): " + ", ".join(ign))
        mestre = mesclar(mestre, dia, estacoes, revisar)
        json.dump(mestre, open(mestre_p, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    elif not mestre and not regen:
        sys.exit("Coloque a planilha .xlsx em dados/ ou informe o caminho.")
    sipam = json.load(open(BASE / "sipam.json", encoding="utf-8"))
    prog = json.load(open(BASE / "sipam_prog.json", encoding="utf-8"))
    hp = BASE / "historico.json"
    historico = json.load(open(hp, encoding="utf-8")) if hp.exists() else {}
    saida, descartes = [], []
    for e in estacoes:
        n = e["estacao"]
        bruto = dict(historico.get(n, {}))
        bruto.update({k: v[0] for k, v in mestre.get(n, {}).items()})  # planilha e lançamentos prevalecem sobre o histórico
        # reparo de sinal: a planilha perdeu o "−" de níveis negativos (ex.: Parintins, 2023–24). Quando o histórico (ANA) do mesmo dia
        # é negativo e a planilha traz o mesmo valor sem o sinal, vale o histórico.
        hh, fix = historico.get(n, {}), 0
        for k, v in mestre.get(n, {}).items():
            hv = hh.get(k)
            if hv is not None and v[0] > 0 and hv < -0.05 and abs(v[0] + hv) < 0.15:
                bruto[k] = hv; fix += 1
        if fix:
            log(f"{n:<16} reparo de sinal em {fix} dias (planilha sem o '−'; valor da ANA)")
        # continuidade: onde não há ANA, o "−" perdido é detectado pela série: leitura positiva cujo oposto fica bem mais perto do dia anterior
        for k in sorted(bruto):
            v = bruto.get(k)
            if v is None or v <= 0:
                continue
            o = dt.date.fromisoformat(k).toordinal()
            ref = next((bruto[x] for x in (dt.date.fromordinal(o - j).isoformat() for j in (1, 2, 3, 4)) if x in bruto), None)
            if ref is not None and ref < 0.35 and abs(-v - ref) <= 0.15 and abs(v - ref) >= 0.3:
                bruto[k] = -v; fix += 1
        if fix:
            log(f"{n:<16} reparo de sinal em {fix} dias no total (planilha sem o '−')")
        bom, desc = qc(bruto)
        descartes += [{"estacao": n, **d} for d in desc]
        ks = sorted(bom)
        ini = dt.date.fromisoformat(ks[0]).toordinal(); fim = dt.date.fromisoformat(ks[-1]).toordinal()
        vals = [None] * (fim - ini + 1)
        for k in ks:
            vals[dt.date.fromisoformat(k).toordinal() - ini] = round(bom[k], 2)
        prev = prever_estacao({dt.date.fromisoformat(k).toordinal(): bom[k] for k in ks})
        log(f"{n:<16} série {ks[0]} a {ks[-1]} ({len(ks)} dias; QC descartou {len(desc)}); +30 d: {prev['f'][30]}")
        saida.append({"id": slug(n), "nome": n, "rio": e["rio"], "uf": e["uf"], "ordem": e["ordem"], "ana": e["codigo_ana"], "carta": e["carta"], "rn": e["rn"],
                      "nr": e["nr_adotado_m"], "nr_f43": e["nr_f43_m"], "fonte_nr": e["fonte_nr"], "criterio": e["criterio"],
                      "nr_rn_cm": e["nr_abaixo_rn_cm"], "zero_rn_cm": e["zero_abaixo_rn_cm"], "ficha": e.get("ficha"),
                      "ini": dt.date.fromordinal(ini).isoformat(), "v": vals, "prev": prev})
    out = {"schema": 1, "gerado": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "hoje": max(s["prev"]["origem"] for s in saida),
           "planilha": {"nome": xlsx.name if xlsx and xlsx.name else None, "sha256": h},
           "estacoes": saida, "qc": descartes,
           "fontes": json.load(open(BASE / "historico_meta.json", encoding="utf-8")) if (BASE / "historico_meta.json").exists() else {},
           "sipam": {"boletim": sipam[0]["boletim"], "var15": sipam, "prog": prog}}
    json.dump(out, open(data_p, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    # versão do cache do app (para os celulares baixarem a atualização)
    sw = RAIZ / "sw.js"
    if sw.exists():
        t = sw.read_text(encoding="utf-8")
        import re
        sw.write_text(re.sub(r"const VERSAO='[^']*'", f"const VERSAO='{out['hoje']}-{out['gerado'][11:19].replace(':','')}'", t), encoding="utf-8")
    idx = RAIZ / "index.html"
    if idx.exists():
        import re as _re
        v = out["hoje"].replace("-", "") + out["gerado"][11:19].replace(":", "")
        idx.write_text(_re.sub(r"(styles\.css|app\.js)\?v=[^\"]*", lambda m: m.group(1) + "?v=" + v, idx.read_text(encoding="utf-8")), encoding="utf-8")
    if not regen:
        (BASE / "relatorio.txt").write_text("\n".join(RELATORIO) + "\n", encoding="utf-8")
    try:
        import subprocess as _sp
        _sp.run([sys.executable, str(RAIZ / "tools" / "gerar_previa.py")], check=False, capture_output=True)
    except Exception:
        pass
    print(f"\ndata.json gravado ({data_p.stat().st_size // 1024} KB), dados até {out['hoje']}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
