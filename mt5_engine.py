"""
Moteur de trading B2K : indicateurs, signaux, gestion du risque, compte simule, backtest.

Aucune dependance externe et aucun appel reseau ici. Le trading en direct et le
backtest utilisent exactement les memes fonctions (signal, taille, sortie).

Convention de prix : les bougies recues sont traitees comme des prix BID.
  Achat : on entre au ASK (prix + spread), on sort au BID.
  Vente : on entre au BID, on sort au ASK (prix + spread).
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional

TF_SECONDS = {"1min": 60, "5min": 300, "15min": 900, "1h": 3600}
MODES = {"strict": "MACD", "actif": "RSI"}


@dataclass
class Config:
    risk_pct: float = 1.0          # % du solde risque par trade
    max_daily_loss_pct: float = 3.0
    max_trades_day: int = 3
    atr_sl_mult: float = 1.5
    risk_reward: float = 1.5
    spread: float = 0.30           # en $ par once
    session_start: int = 7         # heures UTC
    session_end: int = 20
    min_sl_spreads: float = 5.0    # le SL doit valoir au moins 5 fois le spread


@dataclass
class Bar:
    t: int      # debut de la bougie, timestamp UTC
    o: float
    h: float
    l: float
    c: float


# ───────────────────────── Indicateurs (alignes sur les bougies) ─────────────────────────
def ema(values: list, period: int) -> list:
    out = [None] * len(values)
    if len(values) < period:
        return out
    k = 2 / (period + 1)
    prev = sum(values[:period]) / period
    out[period - 1] = prev
    for i in range(period, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def rsi(values: list, period: int = 14) -> list:
    out = [None] * len(values)
    if len(values) < period + 1:
        return out

    def value(gain, loss):
        if loss == 0:
            return 50.0 if gain == 0 else 100.0
        return 100 - 100 / (1 + gain / loss)

    diffs = [values[i] - values[i - 1] for i in range(1, len(values))]
    gain = sum(max(d, 0.0) for d in diffs[:period]) / period
    loss = sum(max(-d, 0.0) for d in diffs[:period]) / period
    out[period] = value(gain, loss)
    for i in range(period, len(diffs)):
        gain = (gain * (period - 1) + max(diffs[i], 0.0)) / period
        loss = (loss * (period - 1) + max(-diffs[i], 0.0)) / period
        out[i + 1] = value(gain, loss)
    return out


def macd(values: list, fast: int = 12, slow: int = 26, signal: int = 9):
    ef, es = ema(values, fast), ema(values, slow)
    line = [None if a is None or b is None else a - b for a, b in zip(ef, es)]
    start = slow - 1
    sig = [None] * len(values)
    if len(values) > start:
        sig[start:] = ema(line[start:], signal)
    return line, sig


def atr(bars: list, period: int = 14) -> list:
    out = [None] * len(bars)
    if len(bars) < period + 1:
        return out
    trs = [
        max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c))
        for p, b in zip(bars, bars[1:])
    ]
    prev = sum(trs[:period]) / period
    out[period] = prev
    for i in range(period, len(trs)):
        prev = (prev * (period - 1) + trs[i]) / period
        out[i + 1] = prev
    return out


class Indicators:
    def __init__(self, bars: list):
        closes = [b.c for b in bars]
        self.bars = bars
        self.fast = ema(closes, 50)
        self.slow = ema(closes, 200)
        self.rsi = rsi(closes, 14)
        self.macd, self.sig = macd(closes)
        self.atr = atr(bars, 14)

    def trend(self, i: int) -> int:
        if self.fast[i] is None or self.slow[i] is None:
            return 0
        c = self.bars[i].c
        if self.fast[i] > self.slow[i] and c > self.fast[i]:
            return 1
        if self.fast[i] < self.slow[i] and c < self.fast[i]:
            return -1
        return 0

    def signal(self, i: int, mode: str) -> int:
        """1 = achat, -1 = vente, 0 = rien. N'utilise que les bougies <= i."""
        if i < 1 or self.slow[i] is None or self.sig[i - 1] is None:
            return 0
        trend = self.trend(i)
        if trend == 0:
            return 0
        now, prev = self.macd[i] - self.sig[i], self.macd[i - 1] - self.sig[i - 1]
        r, r_prev = self.rsi[i], self.rsi[i - 1]
        if mode == "actif":
            # Tendance + MACD du bon cote + RSI qui retraverse 50 dans le sens de la tendance.
            if trend == 1 and now > 0 and r_prev <= 50 < r:
                return 1
            if trend == -1 and now < 0 and r_prev >= 50 > r:
                return -1
            return 0
        # Strict : croisement MACD sur cette bougie precise.
        if trend == 1 and prev <= 0 < now and 40 < r < 70:
            return 1
        if trend == -1 and prev >= 0 > now and 30 < r < 60:
            return -1
        return 0


# ───────────────────────── Position et compte simule ─────────────────────────
@dataclass
class Position:
    side: int
    entry: float
    sl: float
    tp: float
    oz: float
    risk: float        # $ perdus si le SL est touche
    opened: int        # timestamp UTC
    managed: int       # debut de la derniere minute deja verifiee
    tf: str
    mode: str


def day_key(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def in_session(ts: int, cfg: Config) -> bool:
    d = datetime.fromtimestamp(ts, timezone.utc)
    return d.weekday() < 5 and cfg.session_start <= d.hour < cfg.session_end


def exit_price(pos: Position, bar: Bar, spread: float) -> Optional[float]:
    """Prix de sortie si la bougie touche le SL ou le TP. SL et TP dans la meme bougie = SL."""
    add = 0.0 if pos.side == 1 else spread
    o, h, l = bar.o + add, bar.h + add, bar.l + add
    if pos.side == 1:
        if l <= pos.sl:
            return min(o, pos.sl)      # gap : execution au prix d'ouverture, pire que le SL
        if h >= pos.tp:
            return pos.tp
    else:
        if h >= pos.sl:
            return max(o, pos.sl)
        if l <= pos.tp:
            return pos.tp
    return None


@dataclass
class Account:
    start: float = 30.0
    balance: float = 30.0
    peak: float = 30.0
    max_dd: float = 0.0            # en %
    wins: int = 0
    losses: int = 0
    gross_win: float = 0.0
    gross_loss: float = 0.0
    sum_r: float = 0.0
    day: str = ""
    day_start: float = 30.0
    day_trades: int = 0
    pos: Optional[Position] = None
    history: list = field(default_factory=list)   # [timestamp, sens, R, pnl]

    @classmethod
    def new(cls, capital: float) -> "Account":
        return cls(start=capital, balance=capital, peak=capital, day_start=capital)

    @property
    def trades(self) -> int:
        return self.wins + self.losses

    def roll_day(self, ts: int) -> None:
        d = day_key(ts)
        if d != self.day:
            self.day, self.day_start, self.day_trades = d, self.balance, 0

    def blocked(self, ts: int, cfg: Config) -> str:
        """Raison pour laquelle un nouveau trade est interdit, ou chaine vide."""
        self.roll_day(ts)
        if self.pos:
            return "une position est déjà ouverte"
        if self.balance <= 0:
            return "le solde est à zéro"
        if not in_session(ts, cfg):
            return f"hors horaires ({cfg.session_start}h-{cfg.session_end}h UTC, lundi-vendredi)"
        if self.day_trades >= cfg.max_trades_day:
            return f"maximum de {cfg.max_trades_day} trades atteint aujourd'hui"
        if self.day_start - self.balance >= self.day_start * cfg.max_daily_loss_pct / 100 - 1e-9:
            return f"perte maximale du jour atteinte ({cfg.max_daily_loss_pct:g}%)"
        return ""

    def open(self, side: int, bid: float, atr_value: float, ts: int, tf: str, mode: str,
             cfg: Config) -> Optional[Position]:
        dist = atr_value * cfg.atr_sl_mult
        if dist < cfg.spread * cfg.min_sl_spreads:
            return None    # mouvement trop petit : le spread mangerait le gain
        entry = bid + cfg.spread if side == 1 else bid
        risk = self.balance * cfg.risk_pct / 100
        self.pos = Position(
            side=side, entry=entry, sl=entry - side * dist,
            tp=entry + side * dist * cfg.risk_reward,
            oz=risk / dist, risk=risk, opened=ts, managed=ts - ts % 60, tf=tf, mode=mode,
        )
        self.day_trades += 1
        return self.pos

    def close(self, price: float, ts: int) -> tuple:
        p = self.pos
        pnl = p.side * (price - p.entry) * p.oz
        r = pnl / p.risk
        self.roll_day(ts)
        self.balance += pnl
        self.sum_r += r
        if pnl > 0:
            self.wins += 1
            self.gross_win += pnl
        else:
            self.losses += 1
            self.gross_loss -= pnl
        self.peak = max(self.peak, self.balance)
        self.max_dd = max(self.max_dd, (self.peak - self.balance) / self.peak * 100)
        self.history = (self.history + [[ts, p.side, round(r, 2), round(pnl, 3)]])[-20:]
        self.pos = None
        return pnl, r

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Account":
        d = dict(d)
        if d.get("pos"):
            d["pos"] = Position(**d["pos"])
        return cls(**d)


# ───────────────────────── Backtest ─────────────────────────
def backtest(bars: list, tf: str, mode: str, cfg: Config, capital: float = 30.0) -> dict:
    ind = Indicators(bars)
    acc = Account.new(capital)
    step = TF_SECONDS[tf]
    days = set()
    for i in range(1, len(bars)):
        bar = bars[i]
        # 1) Entree a l'ouverture de cette bougie, sur le signal de la bougie precedente fermee.
        if ind.slow[i - 1] is not None:
            if in_session(bar.t, cfg):
                days.add(day_key(bar.t))
            fresh = bar.t - bars[i - 1].t == step      # pas d'entree par-dessus un trou (week-end)
            if fresh and not acc.blocked(bar.t, cfg):
                side = ind.signal(i - 1, mode)
                if side:
                    acc.open(side, bar.o, ind.atr[i - 1], bar.t, tf, mode, cfg)
        # 2) Sortie, y compris dans la bougie d'entree.
        if acc.pos:
            px = exit_price(acc.pos, bar, cfg.spread)
            if px is not None:
                acc.close(px, bar.t + step - 1)
    n = acc.trades
    return {
        "mode": mode, "trades": n, "days": len(days),
        "from": bars[0].t if bars else 0, "to": bars[-1].t if bars else 0,
        "winrate": acc.wins / n * 100 if n else 0.0,
        "pf": acc.gross_win / acc.gross_loss if acc.gross_loss else (float("inf") if n else 0.0),
        "avg_r": acc.sum_r / n if n else 0.0,
        "net": acc.balance - capital, "max_dd": acc.max_dd,
        "per_day": (acc.balance - capital) / len(days) if days else 0.0,
    }
