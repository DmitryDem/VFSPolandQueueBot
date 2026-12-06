"""Бэктест методов прогноза даты письма. Запуск: python scripts/backtest_forecast.py <копия reports.db>
(см. docstring ниже; результаты от 2026-12-06 — в README и комментарии к combined_forecast в src/stats.py)."""
"""Бэктест методов прогноза даты письма на копии БД (ничего не пишет, код бота не использует).

Для ряда прошлых дат-срезов T берём только то, что бот знал на T (анкеты с created_at <= T,
письма с letter_date <= T), строим прогноз для всех анкет, которые на T ещё ждали, и сравниваем
с фактической датой письма (если оно пришло до конца данных).
"""
import sqlite3
import statistics as st
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

DB = sys.argv[1]
END = date(2026, 12, 5)                       # последние полные данные
CUTOFFS = [date(2026, 8, 31) + timedelta(days=7 * i) for i in range(12)]   # 31.08 … 16.11
MIN_LETTERS = 8

rows = sqlite3.connect(DB).execute(
    "SELECT city, visa_type, queue_date, queue_time, letter_date, created_at, COALESCE(suspect,0) s "
    "FROM reports").fetchall()


def d(iso):
    return date.fromisoformat(iso[:10]) if iso else None


def qdt(qd, qt, default_h=12):
    h, m = (default_h, 0)
    if qt and ":" in qt:
        try:
            h, m = map(int, qt.split(":")[:2])
        except ValueError:
            pass
    return datetime(qd.year, qd.month, qd.day, h, m)


data = defaultdict(list)
for city, visa, qd, qt, ld, ca, s in rows:
    if s or not qd:
        continue
    qd, ld, ca = d(qd), d(ld), d(ca)
    if ld and ld < qd:
        continue
    data[(city, visa)].append((qdt(qd, qt), ld, ca, bool(qt)))

# ---------- методы: каждому даём известное на T, возвращают ETA для user_dt или None ----------

def days(td):
    return td.total_seconds() / 86400


def km_median(times_events):
    """Каплан–Майер: медиана ожидания по (длительность, событие)."""
    pts = sorted(times_events)
    n, surv = len(pts), 1.0
    i = 0
    while i < len(pts):
        t = pts[i][0]
        dcount = 0
        at_risk = n - i
        while i < len(pts) and pts[i][0] == t:
            dcount += pts[i][1]
            i += 1
        if dcount:
            surv *= 1 - dcount / at_risk
            if surv <= 0.5:
                return t
    return None


def weekly_front(letters, T):
    weeks = {}
    for q, l in letters:
        wk = l - timedelta(days=l.weekday())
        weeks[wk] = max(weeks.get(wk, q), q)
    pts = sorted((wk + timedelta(days=3), q) for wk, q in weeks.items())
    # фронт не убывает: берём кумулятивный максимум
    out, cur = [], None
    for x, q in pts:
        cur = q if cur is None else max(cur, q)
        out.append((x, cur))
    return out


def ols_speed(pts, T, weeks_window, now0):
    cutoff = T - timedelta(weeks=weeks_window)
    reg = [p for p in pts if p[0] >= cutoff]
    if len(reg) < 3:
        reg = pts[-3:]
    if len(reg) < 3:
        return None
    xs = [(x - T).days for x, _ in reg]
    ys = [days(y - now0) for _, y in reg]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    var = sum((x - mx) ** 2 for x in xs)
    if not var:
        return 0.0
    return max(0.0, sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var)


def theil_sen_speed(pts, T, weeks_window, now0):
    cutoff = T - timedelta(weeks=weeks_window)
    reg = [p for p in pts if p[0] >= cutoff]
    if len(reg) < 3:
        reg = pts[-3:]
    if len(reg) < 3:
        return None
    sl = []
    for i in range(len(reg)):
        for j in range(i + 1, len(reg)):
            dx = (reg[j][0] - reg[i][0]).days
            if dx:
                sl.append(days(reg[j][1] - reg[i][1]) / dx)
    return max(0.0, st.median(sl)) if sl else None


def endpoint_speed(pts, T, weeks_window):
    cutoff = T - timedelta(weeks=weeks_window)
    reg = [p for p in pts if p[0] >= cutoff]
    if len(reg) < 2:
        return None
    dx = (reg[-1][0] - reg[0][0]).days
    return max(0.0, days(reg[-1][1] - reg[0][1]) / dx) if dx else 0.0


def eta_by_speed(T, front, speed, user_dt):
    if speed is None:
        return None
    if user_dt <= front:
        return T  # очередь уже пройдена — письмо «в ближайшую волну»
    if speed * 7 * 24 < 0.25:
        return None  # стоит
    return T + timedelta(days=round(days(user_dt - front) / speed))


def forecasts(T, known, user_dt):
    """known: список (q_dt, letter_date|None) известных на T. Возвращает {метод: eta|None}."""
    now0 = datetime.combine(T, datetime.min.time())
    letters = [(q, l) for q, l in known if l]
    out = {}
    if len(letters) < MIN_LETTERS:
        return out
    waits_all = [days(datetime.combine(l, datetime.min.time()) - q) for q, l in letters]
    med_all = st.median(waits_all)
    out["MED"] = user_dt.date() + timedelta(days=round(med_all))
    recent = [days(datetime.combine(l, datetime.min.time()) - q) for q, l in letters if l >= T - timedelta(weeks=8)]
    out["MED8"] = user_dt.date() + timedelta(days=round(st.median(recent))) if len(recent) >= 5 else None
    te = [(days(datetime.combine(l, datetime.min.time()) - q), 1) for q, l in letters]
    te += [(days(now0 - q), 0) for q, l in known if not l and q <= now0]
    km = km_median(te)
    out["KM"] = user_dt.date() + timedelta(days=round(km)) if km is not None else None
    front = max(q for q, _ in letters)
    pts = weekly_front(letters, T)
    out["FRONT8"] = eta_by_speed(T, front, ols_speed(pts, T, 8, now0), user_dt)
    out["FRONT4"] = eta_by_speed(T, front, ols_speed(pts, T, 4, now0), user_dt)
    out["FRONT12"] = eta_by_speed(T, front, ols_speed(pts, T, 12, now0), user_dt)
    out["TS8"] = eta_by_speed(T, front, theil_sen_speed(pts, T, 8, now0), user_dt)
    out["EP8"] = eta_by_speed(T, front, endpoint_speed(pts, T, 8), user_dt)
    out["EP12"] = eta_by_speed(T, front, endpoint_speed(pts, T, 12), user_dt)
    # позиционный: сколько ждущих между фронтом и пользователем / писем в день за 8 недель
    ahead = sum(1 for q, l in known if not l and front < q <= user_dt)
    thr = sum(1 for q, l in letters if l > T - timedelta(weeks=8)) / 56
    out["POS"] = (T + timedelta(days=round(ahead / thr))) if thr > 0 and user_dt > front else (T if user_dt <= front else None)
    thr4 = sum(1 for q, l in letters if l > T - timedelta(weeks=4)) / 28
    out["POS4"] = (T + timedelta(days=round(ahead / thr4))) if thr4 > 0 and user_dt > front else (T if user_dt <= front else None)
    # когортный: медиана ожидания у вставших ±14 дней от пользователя, иначе KM
    coh = [days(datetime.combine(l, datetime.min.time()) - q) for q, l in letters if abs((q - user_dt).days) <= 14]
    out["COHORT"] = user_dt.date() + timedelta(days=round(st.median(coh))) if len(coh) >= 3 else out["KM"]
    # гибрид: среднее FRONT8 и KM, если оба есть
    if out["FRONT8"] and out["KM"]:
        out["MIX"] = out["FRONT8"] + (out["KM"] - out["FRONT8"]) / 2
    else:
        out["MIX"] = out["FRONT8"] or out["KM"]
    cands = [x for x in (out["FRONT4"], out["POS"], out["KM"]) if x]
    out["MIX2"] = sorted(cands)[len(cands) // 2] if cands else None   # медиана трёх методов
    # привязка к дню волны: мода дня недели писем за 8 недель, ближайший такой день не раньше ETA
    wd = [l.weekday() for q, l in letters if l > T - timedelta(weeks=8)]
    if wd:
        mode = max(set(wd), key=wd.count)
        def snap(e):
            if e is None:
                return None
            e = max(e, T)
            return e + timedelta(days=(mode - e.weekday()) % 7)
        out["POS~"] = snap(out["POS"])
        out["MIX2~"] = snap(out["MIX2"])
        out["FRONT4~"] = snap(out["FRONT4"])
    return out


# ---------- прогон ----------
errs = defaultdict(list)          # метод -> [(err_days, horizon_actual)]
errs_c = defaultdict(list)        # метод -> ошибки-нижние границы по цензурированным
nofc = defaultdict(int)            # метод -> число целей без прогноза
early_miss = defaultdict(int)      # метод -> прогноз раньше END, а письма нет (цензура)
early_tot = defaultdict(int)
targets_total = 0
per_pair = defaultdict(lambda: defaultdict(list))

for T in CUTOFFS:
    now0 = datetime.combine(T, datetime.min.time())
    for key, lst in data.items():
        known = [(q, l if (l and l <= T) else None) for q, l, ca, _ in lst if ca <= T and q <= now0 + timedelta(days=1)]
        targets = [(q, l) for q, l, ca, _ in lst if ca <= T and q <= now0 + timedelta(days=1) and (not l or l > T)]
        if not targets:
            continue
        for q, l in targets:
            fc = forecasts(T, known, q)
            if not fc:
                continue
            targets_total += 1
            for m, eta in fc.items():
                if eta is None:
                    nofc[m] += 1
                    continue
                if l:  # письмо пришло — считаем ошибку
                    err = (eta - l).days
                    errs[m].append((err, (l - T).days))
                    per_pair[key][m].append(err)
                else:   # письма до END нет
                    early_tot[m] += 1
                    if eta <= END:
                        early_miss[m] += 1
                        errs_c[m].append(-(END - eta).days)   # нижняя граница ошибки (оптимизм)

print(f"целей (анкета×срез) с достаточными данными: {targets_total}; срезы {CUTOFFS[0]}…{CUTOFFS[-1]}, факт до {END}")
print()
hdr = f"{'метод':8} {'n':>5} {'без прогн.':>10} {'MAE':>6} {'MAE+ценз':>9} {'медиана ош.':>12} {'|e|<=7':>7} {'|e|<=14':>8} {'ранний промах*':>15}"
print(hdr)
for m in ["MED", "MED8", "KM", "COHORT", "FRONT8", "FRONT4", "FRONT4~", "FRONT12", "TS8", "EP8", "POS", "POS4", "POS~", "MIX", "MIX2", "MIX2~"]:
    e = [x for x, _ in errs[m]]
    if not e:
        continue
    mae = sum(map(abs, e)) / len(e)
    ec = e + errs_c[m]
    maec = sum(map(abs, ec)) / len(ec)
    w7 = sum(abs(x) <= 7 for x in e) / len(e)
    w14 = sum(abs(x) <= 14 for x in e) / len(e)
    em = f"{early_miss[m]}/{early_tot[m]}"
    print(f"{m:8} {len(e):5d} {nofc[m]:10d} {mae:6.1f} {maec:9.1f} {st.median(e):12.1f} {w7:7.0%} {w14:8.0%} {em:>15}")
print("* ранний промах: прогноз обещал письмо до конца данных, а оно так и не пришло (из всех ещё ждущих)")
print()
print("По горизонту (сколько дней реально оставалось до письма на момент среза): MAE / доля |err|<=14")
for m in ["KM", "FRONT4", "FRONT4~", "POS", "POS~", "MIX2", "MIX2~"]:
    parts = []
    for lo, hi, name in [(0, 30, "≤30"), (31, 90, "31–90"), (91, 999, ">90")]:
        e = [x for x, h in errs[m] if lo <= h <= hi]
        if e:
            parts.append(f"{name}: {sum(map(abs, e))/len(e):5.1f} / {sum(abs(x)<=14 for x in e)/len(e):3.0%} (n={len(e)})")
    print(f"{m:8} " + " | ".join(parts))
print()
print("Пары город×виза, где методы расходятся сильнее всего (MAE, n≥15):")
for key, mm in sorted(per_pair.items(), key=lambda kv: -len(kv[1].get("FRONT8", [])))[:12]:
    fr = mm.get("FRONT4", []); km = mm.get("KM", []); ps = mm.get("POS~", []); mx = mm.get("MIX2~", [])
    if len(fr) < 15:
        continue
    f = lambda e: f"{sum(map(abs, e))/len(e):5.1f}" if e else "  -  "
    print(f"  {key[0]:11} {key[1]:9} n={len(fr):3d}  FRONT4 {f(fr)}  KM {f(km)}  POS~ {f(ps)}  MIX2~ {f(mx)}")
# доля писем, пришедших в модальный день недели (насколько «волновые» письма)
print()
print("Концентрация писем по дню недели (все известные письма, по округам):")
groups = {"Минск/Гомель/Могилёв/Витебск": ["Минск", "Гомель", "Могилев", "Витебск"], "Брест/Пинск/Барановичи": ["Брест", "Пинск", "Барановичи"], "Гродно/Лида": ["Гродно", "Лида"]}
WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
for g, cs in groups.items():
    for since, name in [(date(2026, 9, 1), "с 01.09"), (date(2026, 10, 15), "с 15.10")]:
        ls = [l for (c, v), lst in data.items() if c in cs for q, l, ca, _ in lst if l and l >= since]
        cnt = [sum(1 for l in ls if l.weekday() == i) for i in range(7)]
        top = max(range(7), key=lambda i: cnt[i])
        print(f"  {g:28} {name}: n={len(ls):4d}  " + " ".join(f"{WD[i]} {100*cnt[i]//max(1,len(ls)):2d}%" for i in range(7)) + f"  → мода {WD[top]}")
