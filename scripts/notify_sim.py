"""Симуляция правил напоминаний на истории. Запуск: python scripts/notify_sim.py <копия reports.db> scripts/backtest_forecast.py [порог_раздачи=6] [правила=AB|A|B|ABmax2|...] [norepeat] [pairs]
(функции прогноза берутся из backtest_forecast.py; результаты от 2026-12-06 — в комментарии src/notify.py)."""
"""Симуляция уведомлений «скорее всего, в ближайшую раздачу» на истории (копия БД, ничего не пишет).

Раздачи берём из данных: дни, когда по округу пришло >= 3 писем. Накануне каждой раздачи W (срез T = W-1)
берём ждущие анкеты, известные на T, и решаем, кому слать по правилу:
  A) согласованный прогноз (медиана фронт-4 / позиционный / KM) попадает в окно [W-3, W+3]   ИЛИ
  B) разрыв между датой пользователя и фронтом <= типичного шага фронта за одну раздачу (медиана
     последних 4 ненулевых шагов по этому городу×визе), т.е. «следующая волна вас, вероятно, накроет».
Факт: письмо с датой W или W+1. Считаем точность (из уведомлённых — сколько получили письмо в эту раздачу),
полноту (из получивших в эту раздачу — скольких предупредили) и сколько «пустых» уведомлений приходится
на одну анкету до её письма.
"""
import io, sys
from collections import defaultdict
from datetime import date, datetime, timedelta

src = io.open(sys.argv[2], encoding="utf-8").read()
exec(src.split("# ---------- прогон ----------")[0].replace("DB = sys.argv[1]", f"DB = r'{sys.argv[1]}'"))

DISTRICTS = {"Минский": ["Минск", "Гомель", "Могилев", "Витебск"], "Брестский": ["Брест", "Пинск", "Барановичи"],
             "Гродненский": ["Гродно", "Лида"]}
SINCE = date(2026, 9, 1)
WINDOW = 3


def district_of(city):
    return next(d for d, cs in DISTRICTS.items() if city in cs)


# --- раздачи по округам из данных ---
letters_by_day = defaultdict(lambda: defaultdict(int))
for (city, visa), lst in data.items():
    for q, l, ca, _ in lst:
        if l and l >= SINCE:
            letters_by_day[district_of(city)][l] += 1
WAVE_MIN = int(sys.argv[3]) if len(sys.argv) > 3 else 6
MODE = sys.argv[4] if len(sys.argv) > 4 else "AB"        # A | B | AB
NOREPEAT = len(sys.argv) > 5 and sys.argv[5] == "norepeat"
waves = {d: sorted(day for day, n in days.items() if n >= WAVE_MIN) for d, days in letters_by_day.items()}
for d, ws in waves.items():
    print(f"{d:12} раздач: {len(ws)} → " + ", ".join(w.strftime("%d.%m") for w in ws))
print()


def front_at(letters, T):
    ls = [q for q, l in letters if l <= T]
    return max(ls) if ls else None


def typical_step(letters, wave_list, T):
    """Медиана последних 4 ненулевых продвижений фронта за раздачу (по раздачам до T)."""
    fronts = []
    for w in wave_list:
        if w > T:
            break
        f = front_at(letters, w)
        if f:
            fronts.append(f)
    steps = [days(b - a) for a, b in zip(fronts, fronts[1:]) if b > a]
    steps = steps[-4:]
    return st.median(steps) if steps else None


# --- симуляция ---
stat = defaultdict(lambda: defaultdict(int))   # ключ (округ|пара) -> счётчики
last_front = {}
empty_per_anketa = defaultdict(int)             # (пара, q_dt) -> пустых уведомлений до письма
rule_hits = defaultdict(int)
lead = []                                       # для «заблаговременного»: раздач между первым попаданием в 2 волны и письмом

for dname, ws in waves.items():
    for i, W in enumerate(ws):
        T = W - timedelta(days=1)
        now0 = datetime.combine(T, datetime.min.time())
        for (city, visa), lst in data.items():
            if district_of(city) != dname:
                continue
            known = [(q, l if (l and l <= T) else None) for q, l, ca, _ in lst if ca <= T and q <= now0]
            letters_all = [(q, l) for q, l, ca, _ in lst if l]           # для факта
            letters_known = [(q, l) for q, l in known if l]
            if len(letters_known) < MIN_LETTERS:
                continue
            front = max(q for q, _ in letters_known)
            step = typical_step(letters_known, ws, T)
            pending = [(q, l, ca) for q, l, ca, _ in lst if ca <= T and q <= now0 and (not l or l > T)]
            for q, l, ca in pending:
                got_now = bool(l) and W <= l <= W + timedelta(days=1)
                fc = forecasts(T, known, q)
                main = fc.get("MIX2")
                rule_a = main is not None and (W - timedelta(days=WINDOW)) <= main <= (W + timedelta(days=WINDOW))
                gap = days(q - front)
                frac = 0.5 if "half" in MODE else 1.0
                rule_b = gap <= 0 or (step is not None and gap <= step * frac)
                if "both" in MODE:
                    send = rule_a and rule_b
                else:
                    send = (rule_a and "A" in MODE) or (rule_b and "B" in MODE)
                maxempty = int(MODE.split("max")[1][:1]) if "max" in MODE else 99
                if send and empty_per_anketa.get((city, visa, q), 0) >= maxempty:
                    send = False
                if NOREPEAT and send and last_front.get((city, visa, q)) == front:
                    send = False          # уже слали при этом же положении фронта — молчим, пока фронт не сдвинется
                if send:
                    last_front[(city, visa, q)] = front
                reporter = any(l2 for _, l2, _, _ in lst if l2) and (l is not None)   # автор письмо в итоге отметил
                for key in (dname, f"{city} {visa}"):
                    c = stat[key]
                    c["letters"] += got_now
                    c["sent"] += send
                    c["sent_ok"] += send and got_now
                    c["sent_rep"] += send and reporter
                    c["missed"] += got_now and not send
                if send:
                    rule_hits["A" if rule_a else "B"] += 1
                    rule_hits["A&B"] += rule_a and rule_b
                    if not got_now:
                        empty_per_anketa[(city, visa, q)] += 1
                # заблаговременное: первое попадание прогноза в ближайшие 2 раздачи
                if main is not None and i + 2 < len(ws) and ws[i] <= main <= ws[i + 1] and l:
                    k = sum(1 for w in ws if W <= w <= l)   # сколько раздач от уведомления до письма
                    lead.append(k)

print(f"порог раздачи >= {WAVE_MIN} писем, правила {MODE}, {'без повторов при стоящем фронте' if NOREPEAT else 'с повторами'}")
print(f"{'разрез':34} {'писем в раздачу':>15} {'уведомлений':>11} {'точность':>9} {'точн.среди отмечающих':>22} {'полнота':>8}")
for key in list(DISTRICTS) + sorted(k for k in stat if k not in DISTRICTS):
    c = stat[key]
    if c["letters"] < 8 and key not in DISTRICTS:
        continue
    prec = c["sent_ok"] / c["sent"] if c["sent"] else 0
    prec_r = c["sent_ok"] / c["sent_rep"] if c["sent_rep"] else 0
    rec = c["sent_ok"] / c["letters"] if c["letters"] else 0
    if key in DISTRICTS or len(sys.argv) > 6:
        print(f"{key:34} {c['letters']:15d} {c['sent']:11d} {prec:9.0%} {prec_r:22.0%} {rec:8.0%}")
print()
tot = sum(1 for _ in empty_per_anketa)
dist = defaultdict(int)
for v in empty_per_anketa.values():
    dist[min(v, 5)] += 1
print("Пустых уведомлений на анкету (среди анкет, получивших хоть одно пустое):",
      ", ".join(f"{k}{'+' if k == 5 else ''}: {dist[k]}" for k in sorted(dist)))
print("Сработавшее правило:", dict(rule_hits))
if lead:
    print(f"«Заблаговременное» (прогноз впервые в ближайших 2 раздачах): n={len(lead)}, "
          f"письмо пришло через {st.median(lead):.0f} раздач (медиана); распределение: "
          + ", ".join(f"{k}: {lead.count(k)}" for k in sorted(set(lead))[:7]))
