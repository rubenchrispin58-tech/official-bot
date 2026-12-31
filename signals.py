"""
Analyse du marché sur de vraies bougies : indicateurs, état du marché, signal, test sur le passé.

Une bougie est un tuple (t, open, high, low, close), t en secondes UTC.
Aucun appel réseau ici : le direct et le test sur le passé utilisent la même fonction decide().
"""
import math

WARMUP = 60          # bougies nécessaires avant le premier signal


def _ema(x: list, n: int) -> list:
    k, out = 2 / (n + 1), [x[0]]
    for v in x[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _wilder(x: list, n: int) -> list:
    out, cur = [], x[0]
    for v in x:
        cur += (v - cur) / n
        out.append(cur)
    return out


class Series:
    """Tous les indicateurs, alignés sur les bougies. La valeur i ne dépend que des bougies <= i."""

    def __init__(self, bars: list):
        self.bars = bars
        h, l, c = ([b[k] for b in bars] for k in (2, 3, 4))
        self.c = c
        n = len(c)
        d = [0.0] + [c[i] - c[i - 1] for i in range(1, n)]
        up, dn = _wilder([max(v, 0) for v in d], 14), _wilder([max(-v, 0) for v in d], 14)
        self.rsi = [50.0 if u + w == 0 else 100 * u / (u + w) for u, w in zip(up, dn)]
        self.e9, self.e21 = _ema(c, 9), _ema(c, 21)
        line = [a - b for a, b in zip(_ema(c, 12), _ema(c, 26))]
        self.hist = [a - b for a, b in zip(line, _ema(line, 9))]
        tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, n)]
        self.atr = _wilder(tr, 14)
        plus, minus = [0.0], [0.0]
        for i in range(1, n):
            a, b = h[i] - h[i - 1], l[i - 1] - l[i]
            plus.append(a if a > b and a > 0 else 0.0)
            minus.append(b if b > a and b > 0 else 0.0)
        dx = []
        for p, m in zip(_wilder(plus, 14), _wilder(minus, 14)):
            dx.append(100 * abs(p - m) / (p + m) if p + m else 0.0)
        self.adx = _wilder(dx, 14)

    def bands(self, i: int) -> tuple:
        w = self.c[max(0, i - 19):i + 1]
        m = sum(w) / len(w)
        sd = math.sqrt(sum((v - m) ** 2 for v in w) / len(w))
        return m - 2 * sd, m, m + 2 * sd


def regime(s: Series, i: int) -> str:
    """"plat", "agite", "hausse", "baisse", "range" ou "flou"."""
    past = sorted(s.atr[max(14, i - 50):i + 1])
    typical = past[len(past) // 2]
    if s.atr[i] <= 0 or typical <= 0 or s.atr[i] < 0.5 * typical:
        return "plat"
    if s.atr[i] > 2.0 * typical:
        return "agite"
    if s.adx[i] >= 25 and s.e9[i] != s.e21[i]:
        return "hausse" if s.e9[i] > s.e21[i] else "baisse"
    if s.adx[i] <= 20:
        return "range"
    return "flou"


def decide(s: Series, i: int) -> tuple:
    """(sens, état du marché) : sens 1 = BUY, -1 = SELL, 0 = pas de signal."""
    if i < WARMUP:
        return 0, "flou"
    state, r = regime(s, i), s.rsi[i]
    if state in ("hausse", "baisse"):
        k = 1 if state == "hausse" else -1
        # Reprise dans le sens de la tendance : le MACD repart, le RSI n'est pas déjà à l'extrême.
        restart = k * (s.hist[i] - s.hist[i - 1]) > 0 and k * (s.hist[i - 1] - s.hist[i - 2]) <= 0
        if restart and k * (s.c[i] - s.e21[i]) > 0 and k * (r - 50) < 20:
            return k, state
    elif state == "range":
        # Marché sans direction : on joue le retour vers la moyenne depuis les bords.
        low, _, high = s.bands(i)
        if s.c[i] <= low and r < 35:
            return 1, state
        if s.c[i] >= high and r > 65:
            return -1, state
    return 0, state


def read(bars: list) -> dict | None:
    """Lecture complète de la dernière bougie fermée, pour l'affichage."""
    if len(bars) <= WARMUP:
        return None
    s, i = Series(bars), len(bars) - 1
    side, state = decide(s, i)
    low, mid, high = s.bands(i)
    return {
        "side": side, "state": state, "t": bars[i][0], "price": s.c[i],
        "rsi": round(s.rsi[i], 1), "macd": s.hist[i], "adx": round(s.adx[i], 1),
        "fast": s.e9[i], "slow": s.e21[i], "low": low, "mid": mid, "high": high,
        "closes": s.c[-90:],
    }


def wilson(wins: int, n: int) -> tuple:
    """Fourchette à 95 % du vrai taux de réussite."""
    if not n:
        return 0.0, 1.0
    z, p = 1.96, wins / n
    d = 1 + z * z / n
    mid, half = (p + z * z / (2 * n)) / d, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return mid - half, mid + half


def verdict(wins: int, losses: int, payout: float = 0.92) -> str:
    """"court" (trop peu de trades), "gagnant", "perdant" ou "incertain"."""
    n, need = wins + losses, 1 / (1 + payout)
    if n < 100:
        return "court"
    lo, hi = wilson(wins, n)
    return "gagnant" if lo > need else "perdant" if hi < need else "incertain"


def backtest(bars: list, payout: float = 0.92) -> dict:
    """Rejoue decide() sur chaque bougie ; le trade dure une bougie, un seul à la fois."""
    s = Series(bars)
    step = min((b[0] - a[0] for a, b in zip(bars, bars[1:])), default=0)
    wins = losses = ties = 0
    states: dict = {}
    i = WARMUP
    while i < len(bars) - 1:
        side, state = decide(s, i)
        states[state] = states.get(state, 0) + 1
        if side and bars[i + 1][0] - bars[i][0] == step:      # pas de trade par-dessus un trou
            move = (s.c[i + 1] - s.c[i]) * side
            if move > 0:
                wins += 1
            elif move < 0:
                losses += 1
            else:
                ties += 1
            i += 1
        i += 1
    n = wins + losses
    return {
        "bars": len(bars), "wins": wins, "losses": losses, "ties": ties,
        "rate": wins / n if n else 0.0, "net": round(wins * payout - losses, 2),
        "need": 1 / (1 + payout), "verdict": verdict(wins, losses, payout), "states": states,
    }
