"""雙機器人多資產模擬操作（紙上交易，無真實下單）。

A 定案版 / B 挑戰版（弱訊號 |VWAP norm|<1 不進場），各 NT$1,000,000。
C 花生逆向版（2026-12-16 花生拍板新增）：VWAP 乖離 |norm|>=3 極端才反手，
急跌抄底做多、急彈過熱做空（股票只做多），停利回 VWAP（上限3 ATR）、停損 1.5 ATR，
出場後同商品冷卻 1 小時；風控/成本/部位上限與 A/B 相同，NT$1,000,000 起跑。
D 混合版（2026-12-16 花生拍板）：順勢突破只在乖離未過熱 |norm|<3 時進；
逆向只在極端 |norm|>=4 且出現反轉確認 K（收盤往 VWAP 方向）才進。
E 波動突破版（同日新增）：Donchian 突破＋ATR 擴張（現 ATR>=20根前1.2倍）才進，
賭波動放大時的趨勢延續。D/E 各 NT$1,000,000 起跑，風控/成本與 A/B 相同。
資產：加密貨幣 BTC/ETH（OKX 公開行情）、台股 2330/0050、美股 ETF SPY/QQQ、
微型美股期貨 MES/MNQ（Yahoo 行情，可能延遲）。微台 TMF 待玉山行情連通後加入。
策略：5 分 K 20 根 Donchian 突破，ATR14 停損 1.0 ATR、停利 1.5R，
單筆風險 0.5% 淨值、單一部位名目上限 25%、最多 4 部位、
單日虧損 -1.5% 停開新倉、回撤 -20% 全停。
"""
import csv, json, pathlib, statistics, time, urllib.request
from datetime import datetime, timezone

HERE = pathlib.Path(__file__).parent
STATE = HERE / 'multi_asset_state.json'
LEDGER = HERE / 'multi_asset_ledger.csv'
START_EQUITY = 1_000_000.0
RISK_PCT = 0.005
MAX_NOTIONAL_PCT = 0.25
MAX_POSITIONS = 4
DAILY_STOP_PCT = -0.015
DD_STOP_PCT = -0.20
MAX_HOLD_BARS = 576  # 5分K * 576 = 2天

# symbol: (source, code, currency, multiplier, cost_bps, allow_short)
# 成本模型修正(2026-12-18花生拍板,樣本在此分段,歷史帳本不回寫):
# BTC/ETH可放空=永續合約口徑,taker約5bps/邊(原10為現貨口徑;資金費率未建模)
# MES/MNQ手續費+滑價約1bp/邊(原5過高);SPY/QQQ零手續費+價差約1bp/邊(原5過高)
# 2330/0050原15漏賣出證交稅,改來回均攤:2330 (14.25+44.25)/2=29、0050 (14.25+24.25)/2=19
UNIVERSE = {
    'BTC': ('okx', 'BTC-USDT', 'USD', 1, 5, True),
    'ETH': ('okx', 'ETH-USDT', 'USD', 1, 5, True),
    '2330': ('yahoo', '2330.TW', 'TWD', 1, 29, False),
    '0050': ('yahoo', '0050.TW', 'TWD', 1, 19, False),
    'SPY': ('yahoo', 'SPY', 'USD', 1, 1, False),
    'QQQ': ('yahoo', 'QQQ', 'USD', 1, 1, False),
    'MES': ('yahoo', 'MES=F', 'USD', 5, 1, True),
    'MNQ': ('yahoo', 'MNQ=F', 'USD', 2, 1, True),
    # TMF模擬行情(2026-12-17花生拍板):以加權指數^TWII代理微台,NT$10/點,小數口模擬;真行情通後換源
    'TMF': ('yahoo', '%5ETWII', 'TWD', 10, 1, True),
}


def fetch_json(url):
    # systemd 環境下 urllib 經 egress proxy 讀 chunked 回應會 IncompleteRead，
    # curl 正常；優先 curl，失敗才退回 urllib。不改策略參數。
    import subprocess
    last_err = None
    for attempt in range(2):
        try:
            out = subprocess.run(
                ['curl', '-fsS', '-A', 'Mozilla/5.0', '--max-time', '20', url],
                capture_output=True, timeout=25, check=True)
            return json.loads(out.stdout)
        except Exception as e:
            last_err = e
            time.sleep(2)
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except Exception:
        raise last_err


def fetch_okx(code):
    d = fetch_json(f'https://www.okx.com/api/v5/market/candles?instId={code}&bar=5m&limit=100')
    bars = [{'ts': int(x[0]) // 1000, 'o': float(x[1]), 'h': float(x[2]),
             'l': float(x[3]), 'c': float(x[4]), 'v': float(x[5])}
            for x in d['data']]
    return sorted(bars, key=lambda b: b['ts'])


def fetch_coinbase(code):
    pair = code.replace('-USDT', '-USD')
    d = fetch_json(f'https://api.exchange.coinbase.com/products/{pair}/candles?granularity=300')
    bars = [{'ts': x[0], 'o': x[3], 'h': x[2], 'l': x[1], 'c': x[4], 'v': x[5]} for x in d]
    return sorted(bars, key=lambda b: b['ts'])


def fetch_yahoo(code):
    d = fetch_json(f'https://query1.finance.yahoo.com/v8/finance/chart/{code}?interval=5m&range=5d')
    res = d['chart']['result'][0]
    q = res['indicators']['quote'][0]
    bars = []
    for i, ts in enumerate(res['timestamp']):
        if q['close'][i] is None:
            continue
        bars.append({'ts': ts, 'o': q['open'][i], 'h': q['high'][i],
                     'l': q['low'][i], 'c': q['close'][i], 'v': q['volume'][i] or (1 if 'TWII' in code else 0)})
    return bars


DAILY_CACHE = HERE / 'daily_bars_cache.json'


def fetch_daily(sym, code, src):
    if src == 'okx':
        d = fetch_json(f'https://www.okx.com/api/v5/market/candles?instId={code}&bar=1Dutc&limit=100')
        bars = [{'ts': int(x[0]) // 1000, 'o': float(x[1]), 'h': float(x[2]),
                 'l': float(x[3]), 'c': float(x[4]), 'v': float(x[5])} for x in d['data']]
        return sorted(bars, key=lambda b: b['ts'])
    d = fetch_json(f'https://query1.finance.yahoo.com/v8/finance/chart/{code}?interval=1d&range=1y')
    res = d['chart']['result'][0]
    q = res['indicators']['quote'][0]
    bars = []
    for i, ts in enumerate(res['timestamp']):
        if q['close'][i] is None:
            continue
        bars.append({'ts': ts, 'o': q['open'][i], 'h': q['high'][i],
                     'l': q['low'][i], 'c': q['close'][i], 'v': q['volume'][i] or 0})
    return bars


def load_daily_market():
    try:
        cache = json.loads(DAILY_CACHE.read_text())
        if time.time() - cache.get('_fetched', 0) < 6 * 3600:
            return cache['bars']
    except Exception:
        cache = {}
    bars_all = {}
    for sym, (src, code, *_r) in UNIVERSE.items():
        try:
            bars_all[sym] = fetch_daily(sym, code, src)
        except Exception as e:
            print(f'{sym} daily fetch fail: {e}')
            if sym in cache.get('bars', {}):
                bars_all[sym] = cache['bars'][sym]
    try:
        DAILY_CACHE.write_text(json.dumps({'_fetched': time.time(), 'bars': bars_all}))
    except Exception:
        pass
    return bars_all


def entry_session_open(sym, now=None):
    """進場時段閘門：只准在該市場交易時段內開新倉。

    延遲行情會在收盤後才送到收盤 K 棒，光靠 stale 門檻擋不住
    （2026-12-16 13:52 以 13:30 收盤價買 0050，花生抓到）；
    SPY/QQQ 收盤後 15 分鐘內、MES/MNQ 每日休市與週末前同理。
    出場不受此限：停損/停利是掛著的單，延遲送到的 K 棒觸及仍算成交。
    假日不另查行事曆，stale 門檻會擋下舊 K 棒。
    """
    from zoneinfo import ZoneInfo
    now = now or datetime.now(timezone.utc)
    if sym == 'TMF':  # 微台日盤08:45-13:45+夜盤15:00-次日05:00(花生拍板盤後可進場)
        t = now.astimezone(ZoneInfo('Asia/Taipei'))
        m = t.hour * 60 + t.minute
        if m < 300:
            return t.weekday() in (1, 2, 3, 4, 5)
        return t.weekday() < 5 and (525 <= m < 825 or m >= 900)
    if sym in ('2330', '0050'):
        t = now.astimezone(ZoneInfo('Asia/Taipei'))
        return t.weekday() < 5 and 540 <= t.hour * 60 + t.minute < 810
    if sym in ('SPY', 'QQQ'):
        t = now.astimezone(ZoneInfo('America/New_York'))
        return t.weekday() < 5 and 570 <= t.hour * 60 + t.minute < 960
    if sym in ('MES', 'MNQ'):
        t = now.astimezone(ZoneInfo('America/New_York'))
        m = t.hour * 60 + t.minute
        if t.weekday() == 5:      # 週六全天休市
            return False
        if t.weekday() == 6:      # 週日 18:00 ET 開盤
            return m >= 1080
        if t.weekday() == 4:      # 週五 17:00 ET 收盤
            return m < 1020
        return not 1020 <= m < 1080  # 週一至週四每日 17:00-18:00 ET 休市
    return True  # BTC/ETH 24 小時


def fetch_fx():
    try:
        d = fetch_json('https://query1.finance.yahoo.com/v8/finance/chart/TWD=X?interval=1d&range=5d')
        return float(d['chart']['result'][0]['meta']['regularMarketPrice'])
    except Exception:
        return 32.0


def atr14(bars):
    trs = []
    for i in range(1, len(bars)):
        b, p = bars[i], bars[i - 1]
        trs.append(max(b['h'] - b['l'], abs(b['h'] - p['c']), abs(b['l'] - p['c'])))
    return statistics.mean(trs[-14:]) if len(trs) >= 14 else None


def vwap_norm(bars, side):
    win = bars[-96:]
    vol = sum(b['v'] for b in win)
    if not vol:
        return None
    vw = sum((b['h'] + b['l'] + b['c']) / 3 * b['v'] for b in win) / vol
    atr = atr14(bars)
    if not atr:
        return None
    dist = bars[-1]['c'] - vw if side == 'long' else vw - bars[-1]['c']
    return dist / atr


def vwap_signed(bars):
    """回傳 (有號 norm, VWAP)：norm>0 價格在 VWAP 上方（過熱），<0 下方（恐慌）。"""
    win = bars[-96:]
    vol = sum(b['v'] for b in win)
    atr = atr14(bars)
    if not vol or not atr:
        return None, None
    vw = sum((b['h'] + b['l'] + b['c']) / 3 * b['v'] for b in win) / vol
    return (bars[-1]['c'] - vw) / atr, vw


def aggregate15(bars):
    out = {}
    for b in bars:
        k = b['ts'] // 900 * 900
        if k not in out:
            out[k] = {'ts': k, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c'], 'v': b['v']}
        else:
            a = out[k]
            a['h'] = max(a['h'], b['h']); a['l'] = min(a['l'], b['l'])
            a['c'] = b['c']; a['v'] += b['v']
    return [out[k] for k in sorted(out)]


class Robot:
    def __init__(self, rid, weak_filter, saved=None, style='breakout'):
        self.rid = rid
        self.weak_filter = weak_filter
        self.style = style
        self.cooldown_until = {}
        self.entries_today = {}  # F: symbol -> count
        self.cash = START_EQUITY
        self.positions = {}   # symbol -> pos dict
        self.realized = 0.0
        self.peak = START_EQUITY
        self.halted = False
        self.day_key = None
        self.day_start_equity = START_EQUITY
        self.last_signal_ts = {}
        if saved:
            self.__dict__.update(saved)

    def equity(self, prices, fx):
        eq = self.cash
        for sym, p in self.positions.items():
            if sym in prices:
                eq += self._pnl_twd(sym, p, prices[sym], fx)
        return eq

    def _pnl_twd(self, sym, p, price, fx):
        _, _, cur, mult, _, _ = UNIVERSE[sym]
        diff = price - p['entry'] if p['side'] == 'long' else p['entry'] - price
        return diff * p['qty'] * mult * (fx if cur == 'USD' else 1)

    def to_dict(self):
        return {k: v for k, v in self.__dict__.items() if k not in ('rid', 'weak_filter', 'style')}


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {}


def append_ledger(row):
    new = not LEDGER.exists()
    with open(LEDGER, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if new:
            w.writeheader()
        w.writerow(row)


def run_once():
    fx = fetch_fx()
    market = {}
    for sym, (src, code, *_rest) in UNIVERSE.items():
        try:
            if src == 'okx':
                try:
                    bars = fetch_okx(code)
                except Exception:
                    bars = fetch_coinbase(code)
            else:
                bars = fetch_yahoo(code)
            if len(bars) >= 30:
                market[sym] = bars
        except Exception as e:
            print(f'{sym} fetch fail: {e}')
    # TMF夜盤合成K棒:指數收盤後以MES漲跌幅推估微台夜盤價(模擬,真行情通後移除)
    if 'TMF' in market and 'MES' in market:
        tw, mes = market['TMF'], market['MES']
        base_ts, base_px = tw[-1]['ts'], tw[-1]['c']
        mes_base = [b for b in mes if b['ts'] <= base_ts]
        if mes_base and time.time() - base_ts > 900:
            mb = mes_base[-1]['c']
            t = base_ts + 300
            while t <= time.time():
                cand = [b for b in mes if b['ts'] <= t]
                if cand:
                    px = base_px * cand[-1]['c'] / mb
                    tw.append({'ts': t, 'o': px, 'h': px, 'l': px, 'c': px, 'v': 1})
                t += 300
    prices = {s: bars[-1]['c'] for s, bars in market.items()}
    daily_market = load_daily_market()
    saved = load_state()
    robots = [Robot('A', False, saved.get('A')), Robot('B', True, saved.get('B')),
              Robot('C', False, saved.get('C'), style='contrarian'),
              Robot('D', False, saved.get('D'), style='hybrid'),
              Robot('E', False, saved.get('E'), style='volbreak'),
              Robot('F', False, saved.get('F'), style='improved'),
              Robot('G', False, saved.get('G'), style='daily_trend'),
              Robot('H', False, saved.get('H'), style='improved2'),
              Robot('I', False, saved.get('I'), style='ladder')]
    now = datetime.now(timezone.utc).isoformat()
    today = datetime.now().strftime('%Y-%m-%d')
    events = []

    for r in robots:
        eq = r.equity(prices, fx)
        r.peak = max(r.peak, eq)
        if r.day_key != today:
            r.day_key, r.day_start_equity = today, eq
            r.entries_today = {}
        if eq <= r.peak * (1 + DD_STOP_PCT):
            r.halted = True
        daily_pnl_pct = (eq - r.day_start_equity) / r.day_start_equity

        # 出場檢查
        for sym in list(r.positions):
            if sym not in market:
                continue
            p, bar = r.positions[sym], market[sym][-1]
            p['bars_held'] = p.get('bars_held', 0) + 1
            if p['side'] == 'long':
                p['mfe'] = max(p.get('mfe', 0), bar['h'] - p['entry'])
                p['mae'] = max(p.get('mae', 0), p['entry'] - bar['l'])
            else:
                p['mfe'] = max(p.get('mfe', 0), p['entry'] - bar['l'])
                p['mae'] = max(p.get('mae', 0), bar['h'] - p['entry'])
            if p.get('vwap') and bar['l'] <= p['vwap'] <= bar['h']:
                p['vwap_touch'] = 1
            if p.get('trail') == 'ladder':  # H台TMF突破單階梯移動停利(Pro建議裁決版)
                # <1R(300)固定停損;1R移至成本+15;1.5R(450)追蹤200;2.5R(750)追蹤130
                if p['side'] == 'long':
                    p['best'] = max(p.get('best', p['entry']), bar['h']); prof = p['best'] - p['entry']
                    if prof >= 750: p['sl'] = max(p['sl'], p['best'] - 130)
                    elif prof >= 450: p['sl'] = max(p['sl'], p['best'] - 200)
                    elif prof >= 300: p['sl'] = max(p['sl'], p['entry'] + 15)
                    if prof >= 300: p['sl'] = max(p['sl'], p['entry'] + 0.5 * prof)  # 保留獲利:至少鎖住最佳浮盈一半
                else:
                    p['best'] = min(p.get('best', p['entry']), bar['l']); prof = p['entry'] - p['best']
                    if prof >= 750: p['sl'] = min(p['sl'], p['best'] + 130)
                    elif prof >= 450: p['sl'] = min(p['sl'], p['best'] + 200)
                    elif prof >= 300: p['sl'] = min(p['sl'], p['entry'] - 15)
                    if prof >= 300: p['sl'] = min(p['sl'], p['entry'] - 0.5 * prof)
            elif p.get('trail'):  # 移動停利:停損跟著最佳價走,只往獲利方向移
                # 參數(2026-12-17參考主流ATR移動停利):距離300點約真盤2.5-3倍ATR15;
                # 獲利達2R(600點)後距離收緊至200點鎖利;達1R時停損自然移到成本價
                if p['side'] == 'long':
                    p['best'] = max(p.get('best', p['entry']), bar['h'])
                    td = 200 if p['best'] - p['entry'] >= 600 else p['trail']
                    p['sl'] = max(p['sl'], p['best'] - td)
                    prof = p['best'] - p['entry']
                    if prof >= 300: p['sl'] = max(p['sl'], p['entry'] + 0.5 * prof)  # 保留獲利:至少鎖住最佳浮盈一半
                else:
                    p['best'] = min(p.get('best', p['entry']), bar['l'])
                    td = 200 if p['entry'] - p['best'] >= 600 else p['trail']
                    p['sl'] = min(p['sl'], p['best'] + td)
                    prof = p['entry'] - p['best']
                    if prof >= 300: p['sl'] = min(p['sl'], p['entry'] - 0.5 * prof)
            if r.style == 'ladder' and p['side'] == 'long':
                p['best'] = max(p.get('best', p['entry']), bar['h'])
                if p['best'] > p['entry'] * 1.10:
                    p['sl'] = max(p['sl'], p['best'] * 0.92)  # 保留獲利:漲10%後回檔8%出場
            reason = exit_price = None
            if p['side'] == 'long':
                if bar['l'] <= p['sl']:
                    reason, exit_price = 'stop', p['sl']
                elif bar['h'] >= p['tp']:
                    reason, exit_price = 'target', p['tp']
            else:
                if bar['h'] >= p['sl']:
                    reason, exit_price = 'stop', p['sl']
                elif bar['l'] <= p['tp']:
                    reason, exit_price = 'target', p['tp']
            if reason is None and r.style == 'daily_trend':
                try:
                    held_days = (datetime.now(timezone.utc) - datetime.fromisoformat(p['entry_time'])).days
                except Exception:
                    held_days = 0
                if held_days >= 56:  # 40根日K約56曆日
                    reason, exit_price = 'time_end', bar['c']
            if reason is None and r.style not in ('daily_trend', 'ladder') and p['bars_held'] >= MAX_HOLD_BARS:
                reason, exit_price = 'time_end', bar['c']
            if reason:
                _, _, cur, mult, bps, _ = UNIVERSE[sym]
                gross = r._pnl_twd(sym, p, exit_price, fx)
                cost = abs(exit_price * p['qty'] * mult) * bps / 10000 * (fx if cur == 'USD' else 1)
                pnl = gross - cost - p.get('entry_cost', 0)
                r.cash += pnl
                r.realized += pnl
                del r.positions[sym]
                if r.style in ('contrarian', 'hybrid', 'improved', 'improved2'):
                    r.cooldown_until[sym] = bar['ts'] + (7200 if r.style in ('improved', 'improved2') else 3600)  # 出場後冷卻1小時，不接同一把刀
                row = {'time': now, 'robot': r.rid, 'symbol': sym, 'action': 'close',
                       'side': p['side'], 'price': exit_price, 'qty': p['qty'],
                       'reason': (f"{reason} mfe={p.get('mfe',0):.1f} mae={p.get('mae',0):.1f} "
                                  f"vwap_touch={p.get('vwap_touch',0)} vwap={p.get('vwap') or ''} "
                                  f"slip={abs(bar['c']-exit_price):.1f}"),
                       'pnl_twd': round(pnl), 'equity': round(r.equity(prices, fx))}
                append_ledger(row)
                events.append(row)

        # 進場訊號
        if r.halted or daily_pnl_pct <= DAILY_STOP_PCT:
            continue
        if r.style == 'ladder':
            # I階梯抄底版(2026-12-18花生拍板,參考Pahud代管策略):核心0050/SPY各15%長抱,
            # BTC/ETH/2330跌破20日高-3%/-6%/-9%分三階各買8%名目,現金至少留25%,急漲不追
            eq = r.equity(prices, fx)
            def notional_used():
                tot = 0
                for s2, p2 in r.positions.items():
                    _, _, c2, m2, _, _ = UNIVERSE[s2]
                    tot += p2['qty'] * prices.get(s2, p2['entry']) * m2 * (fx if c2 == 'USD' else 1)
                return tot
            for sym in ('0050', 'SPY', 'BTC', 'ETH', '2330'):
                if sym not in market or not entry_session_open(sym):
                    continue
                bars = market[sym]; last = bars[-1]
                if time.time() - last['ts'] > (1500 if sym in ('2330', '0050') else 900):
                    continue
                _, _, cur, mult, bps, _ = UNIVERSE[sym]
                fxr = fx if cur == 'USD' else 1
                core = sym in ('0050', 'SPY')
                if core and sym in r.positions:
                    continue
                if core:
                    alloc, level = 0.15, 0
                else:
                    dbars = daily_market.get(sym) or []
                    if len(dbars) < 22:
                        continue
                    hi20 = max(b['h'] for b in dbars[-22:-2])
                    dd = last['c'] / hi20 - 1
                    level = 3 if dd <= -0.09 else 2 if dd <= -0.06 else 1 if dd <= -0.03 else 0
                    cur_level = r.positions.get(sym, {}).get('ladder_level', 0)
                    if level <= cur_level:
                        continue
                    alloc = 0.08 * (level - cur_level)
                if notional_used() + eq * alloc > eq * 0.75:
                    continue  # 現金至少留25%
                qty = eq * alloc / (last['c'] * mult * fxr)
                qty = int(qty) if sym in ('2330', '0050') else round(qty, 6)
                if qty <= 0:
                    continue
                cost = abs(last['c'] * qty * mult) * bps / 10000 * fxr
                if sym in r.positions:
                    p = r.positions[sym]
                    p['entry'] = (p['entry'] * p['qty'] + last['c'] * qty) / (p['qty'] + qty)
                    p['qty'] += qty; p['entry_cost'] += cost; p['ladder_level'] = level
                    p['sl'] = p['entry'] * 0.85
                else:
                    r.positions[sym] = {'side': 'long', 'entry': last['c'], 'sl': last['c'] * 0.85,
                                        'tp': last['c'] * 999, 'qty': qty, 'bars_held': 0,
                                        'entry_cost': cost, 'entry_time': now, 'norm': 0,
                                        'ladder_level': level, 'mfe': 0, 'mae': 0, 'vwap_touch': 0}
                row = {'time': now, 'robot': r.rid, 'symbol': sym, 'action': 'open',
                       'side': 'long', 'price': last['c'], 'qty': qty,
                       'reason': 'core' if core else f'ladder{level}', 'pnl_twd': 0,
                       'equity': round(r.equity(prices, fx))}
                append_ledger(row); events.append(row)
            continue
        for sym, bars in market.items():
            if sym in r.positions or len(r.positions) >= MAX_POSITIONS:
                continue
            last, prev20 = bars[-1], bars[-21:-1]
            # 行情太舊不進場（休市/延遲）。Yahoo 台股延遲約20分鐘，
            # 2330/0050 門檻放寬至25分鐘（2026-12-16 花生拍板），其餘15分鐘。
            stale_limit = 1500 if sym in ('2330', '0050', 'TMF') else 900
            if time.time() - last['ts'] > stale_limit:
                continue
            # 交易時段外不進場：延遲行情收盤後送到的收盤 K 棒不算成交機會
            # （台股/美股/美期皆同，見 entry_session_open）。
            if not entry_session_open(sym):
                continue
            if r.last_signal_ts.get(sym) == last['ts']:
                continue
            _, _, cur, mult, bps, allow_short = UNIVERSE[sym]
            atr = atr14(bars)
            if not atr:
                continue
            vwap_tp = None
            stop_mult = 1.0
            hi = max(b['h'] for b in prev20)
            lo = min(b['l'] for b in prev20)
            break_side = 'long' if last['c'] > hi else 'short' if last['c'] < lo else None
            if r.style == 'daily_trend':
                if sym == 'TMF':
                    continue  # G台鎖定原8標的,TMF模擬不進G
                dual = sym in ('BTC', 'ETH', 'MES', 'MNQ')
                pool = [x for x in r.positions if (x in ('BTC', 'ETH', 'MES', 'MNQ')) == dual]
                if len(pool) >= 2:
                    continue
                dbars = daily_market.get(sym) or []
                if len(dbars) < 55:
                    continue
                sig, prev20d = dbars[-2], dbars[-22:-2]
                if r.last_signal_ts.get(sym) == sig['ts']:
                    continue
                atr_d = atr14(dbars[:-1])
                if not atr_d:
                    continue
                if 2.5 * atr_d < 3 * (2 * bps / 10000) * last['c']:
                    continue
                ma50 = statistics.mean(b['c'] for b in dbars[-52:-2])
                hi_d = max(b['h'] for b in prev20d)
                lo_d = min(b['l'] for b in prev20d)
                if sig['c'] > hi_d and sig['c'] > ma50:
                    side = 'long'
                elif sig['c'] < lo_d and sig['c'] < ma50 and allow_short:
                    side = 'short'
                else:
                    continue
                r.last_signal_ts[sym] = sig['ts']
                entry = last['c']
                stop_dist = 2.5 * atr_d
                fxr = fx if cur == 'USD' else 1
                qty = min(r.equity(prices, fx) * 0.0025 / (stop_dist * mult * fxr),
                          r.equity(prices, fx) * MAX_NOTIONAL_PCT / (entry * mult * fxr))
                if sym in ('MES', 'MNQ', 'BTC', 'ETH'):
                    qty = round(qty, 6)
                    if qty <= 0:
                        continue
                else:
                    qty = int(qty)
                    if qty < 1:
                        continue
                sl = entry - stop_dist if side == 'long' else entry + stop_dist
                tp = entry + 3 * stop_dist if side == 'long' else entry - 3 * stop_dist
                entry_cost = abs(entry * qty * mult) * bps / 10000 * fxr
                r.positions[sym] = {'side': side, 'entry': entry, 'sl': sl, 'tp': tp,
                                    'qty': qty, 'bars_held': 0, 'entry_cost': entry_cost,
                                    'entry_time': now, 'norm': 0}
                row = {'time': now, 'robot': r.rid, 'symbol': sym, 'action': 'open',
                       'side': side, 'price': entry, 'qty': qty,
                       'reason': 'daily_breakout', 'pnl_twd': 0,
                       'equity': round(r.equity(prices, fx))}
                append_ledger(row)
                events.append(row)
                continue
            if r.style in ('improved', 'improved2'):
                if r.entries_today.get(sym, 0) >= 2 or last['ts'] < r.cooldown_until.get(sym, 0):
                    continue
                bars15 = aggregate15(bars)
                if len(bars15) < 35:
                    continue
                last15, prev20_15 = bars15[-1], bars15[-21:-1]
                if r.last_signal_ts.get(sym) == last15['ts']:
                    continue
                atr = atr14(bars15)
                if not atr:
                    continue
                # 成本濾網：停損距離(2ATR) 至少為來回成本的 3 倍
                if 2 * atr < 3 * (2 * bps / 10000) * last['c']:
                    continue
                snorm, vw = vwap_signed(bars)
                if snorm is None:
                    continue
                norm = snorm
                hi15 = max(b['h'] for b in prev20_15)
                lo15 = min(b['l'] for b in prev20_15)
                break15 = 'long' if last15['c'] > hi15 else 'short' if last15['c'] < lo15 else None
                prev_c15 = bars15[-2]['c']
                if abs(snorm) >= 5 and ((snorm < 0 and last15['c'] > prev_c15)
                                        or (snorm > 0 and last15['c'] < prev_c15)):
                    side = 'long' if snorm < 0 else 'short'
                    vwap_tp = vw
                elif break15 and abs(snorm) < 5:
                    side = break15
                else:
                    continue
                if side == 'short' and not allow_short:
                    continue
                if r.style == 'improved2':
                    # H=F進化版(2026-12-17花生拍板)：兩道證據型防護，不調F參數
                    groups = [{'BTC','ETH'}, {'MES','MNQ','SPY','QQQ'}, {'2330','0050','TMF'}]
                    grp = next((g for g in groups if sym in g), {sym})
                    same = [x for x in r.positions if x in grp and r.positions[x]['side'] == side]
                    opp = [x for x in r.positions if x in grp and r.positions[x]['side'] != side]
                    if len(same) >= 2:
                        continue  # 相關組同向最多2部位，避免單一beta重壓
                    if vwap_tp is not None and opp:
                        continue  # 逆向單不與同組順勢部位打架
                    if vwap_tp is None:
                        dbars = daily_market.get(sym) or []
                        if len(dbars) >= 52:
                            ma50 = statistics.mean(b['c'] for b in dbars[-52:-2])
                            if (side == 'long' and last['c'] < ma50) or (side == 'short' and last['c'] > ma50):
                                continue  # 突破腿加日K MA50趨勢濾網(同G台證據)
                if sym == 'TMF' and r.style == 'improved2' and vwap_tp is not None and abs(vwap_tp - last['c']) < 240:
                    continue  # 逆向單目標太近(<0.8R)不開倉(Pro建議,2026-12-17裁決採納)
                stop_mult = 2.0
                r.last_signal_ts[sym] = last15['ts']
                # 跳過下方通用 last_signal_ts 設定（已用 15分K 時間戳）
                entry = last['c']
                stop_dist = stop_mult * atr
                if sym == 'TMF':
                    stop_dist = min(max(stop_dist, 300), 350)  # TMF停損限制300-350點(2026-12-17花生拍板:停損要限制)
                fxr = fx if cur == 'USD' else 1
                risk_twd = r.equity(prices, fx) * RISK_PCT
                qty = min(risk_twd / (stop_dist * mult * fxr),
                          r.equity(prices, fx) * MAX_NOTIONAL_PCT / (entry * mult * fxr))
                if sym == 'TMF':
                    qty = max(1, int(qty))  # 微台最低1口(花生拍板),名目可超25%上限
                elif sym in ('MES', 'MNQ'):
                    qty = round(qty, 6)
                    if qty <= 0:
                        continue
                elif sym in ('2330', '0050'):
                    qty = int(qty)
                    if qty < 1:
                        continue
                else:
                    qty = round(qty, 6)
                sl = entry - stop_dist if side == 'long' else entry + stop_dist
                if vwap_tp is not None:
                    cap = 2 * stop_dist
                    tp = min(vwap_tp, entry + cap) if side == 'long' else max(vwap_tp, entry - cap)
                else:
                    tp = entry + 2 * stop_dist if side == 'long' else entry - 2 * stop_dist
                entry_cost = abs(entry * qty * mult) * bps / 10000 * fxr
                r.positions[sym] = {'side': side, 'entry': entry, 'sl': sl, 'tp': tp,
                                    'qty': qty, 'bars_held': 0, 'entry_cost': entry_cost,
                                    'entry_time': now, 'norm': round(norm, 3), 'vwap': vw, 'mfe': 0, 'mae': 0, 'vwap_touch': 0, **(
                                        {'trail': 'ladder', 'best': entry, 'tp': entry + (99999 if side == 'long' else -99999)}
                                        if sym == 'TMF' and r.style == 'improved2' else
                                        {'trail': 300, 'best': entry, 'tp': entry + (99999 if side == 'long' else -99999)}
                                        if sym == 'TMF' and r.style != 'improved2' else {})}
                r.entries_today[sym] = r.entries_today.get(sym, 0) + 1
                row = {'time': now, 'robot': r.rid, 'symbol': sym, 'action': 'open',
                       'side': side, 'price': entry, 'qty': qty,
                       'reason': f"{'fade' if vwap_tp is not None else 'breakout'}15m norm={norm:.2f}",
                       'pnl_twd': 0, 'equity': round(r.equity(prices, fx))}
                append_ledger(row)
                events.append(row)
                continue
            if r.style in ('contrarian', 'hybrid'):
                if last['ts'] < r.cooldown_until.get(sym, 0):
                    continue
                snorm, vw = vwap_signed(bars)
                if snorm is None:
                    continue
                norm = snorm
                if r.style == 'contrarian':
                    if abs(snorm) < 3:
                        continue
                    side = 'long' if snorm <= -3 else 'short'  # 急跌抄底 / 急彈反空
                    vwap_tp, stop_mult = vw, 1.5
                else:  # hybrid：未過熱才順勢，極端+反轉確認才逆向
                    prev_c = bars[-2]['c']
                    if abs(snorm) >= 4 and ((snorm < 0 and last['c'] > prev_c)
                                            or (snorm > 0 and last['c'] < prev_c)):
                        side = 'long' if snorm < 0 else 'short'
                        vwap_tp, stop_mult = vw, 1.5
                    elif break_side and abs(snorm) < 3:
                        side = break_side
                    else:
                        continue
                if side == 'short' and not allow_short:
                    continue
            elif r.style == 'volbreak':
                if not break_side:
                    continue
                atr_old = atr14(bars[:-20])
                if not atr_old or atr < 1.2 * atr_old:
                    continue
                side = break_side
                if side == 'short' and not allow_short:
                    continue
                norm = vwap_norm(bars, side)
            else:
                if not break_side:
                    continue
                side = break_side
                if side == 'short' and not allow_short:
                    continue
                norm = vwap_norm(bars, side)
            r.last_signal_ts[sym] = last['ts']
            if r.weak_filter and norm is not None and abs(norm) < 1:
                row = {'time': now, 'robot': r.rid, 'symbol': sym, 'action': 'blocked_weak',
                       'side': side, 'price': last['c'], 'qty': 0, 'reason': f'norm={norm:.2f}',
                       'pnl_twd': 0, 'equity': round(r.equity(prices, fx))}
                append_ledger(row)
                events.append(row)
                continue
            entry = last['c']
            stop_dist = stop_mult * atr
            if sym == 'TMF':
                stop_dist = min(max(stop_dist, 300), 350)
            fxr = fx if cur == 'USD' else 1
            risk_twd = r.equity(prices, fx) * RISK_PCT
            qty_risk = risk_twd / (stop_dist * mult * fxr)
            qty_cap = r.equity(prices, fx) * MAX_NOTIONAL_PCT / (entry * mult * fxr)
            qty = min(qty_risk, qty_cap)
            # MES/MNQ 一口名目（約NT$116萬/174萬）超過25%部位上限，
            # 取整數永遠0口；改小數口模擬（2026-12-16 花生拍板），上限不變。
            if sym == 'TMF':
                qty = max(1, int(qty))
            elif sym in ('MES', 'MNQ'):
                qty = round(qty, 6)
                if qty <= 0:
                    continue
            elif sym in ('2330', '0050'):
                qty = int(qty)
                if qty < 1:
                    continue
            else:
                qty = round(qty, 6)
            sl = entry - stop_dist if side == 'long' else entry + stop_dist
            if vwap_tp is not None:
                # 逆向版停利：乖離回歸 VWAP，上限 3 ATR（2R）
                cap = 3 * atr
                tp = min(vwap_tp, entry + cap) if side == 'long' else max(vwap_tp, entry - cap)
            else:
                tp = entry + 1.5 * stop_dist if side == 'long' else entry - 1.5 * stop_dist
            entry_cost = abs(entry * qty * mult) * bps / 10000 * fxr
            r.positions[sym] = {'side': side, 'entry': entry, 'sl': sl, 'tp': tp,
                                'qty': qty, 'bars_held': 0, 'entry_cost': entry_cost,
                                'entry_time': now, 'norm': round(norm, 3) if norm is not None else None, **({'trail': 300, 'best': entry, 'tp': entry + (99999 if side == 'long' else -99999)} if sym == 'TMF' else {})}
            row = {'time': now, 'robot': r.rid, 'symbol': sym, 'action': 'open',
                   'side': side, 'price': entry, 'qty': qty,
                   'reason': (f"{'fade' if vwap_tp is not None else 'breakout'} norm={norm:.2f}"
                                  if norm is not None else 'breakout'),
                   'pnl_twd': 0, 'equity': round(r.equity(prices, fx))}
            append_ledger(row)
            events.append(row)

    state = {r.rid: r.to_dict() for r in robots}
    state['_meta'] = {'updated': now, 'fx_usdtwd': fx, 'prices': prices}
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    summary = {r.rid: {'equity': round(r.equity(prices, fx)),
                       'positions': {s: (p['side'], p['qty'], p['entry'])
                                     for s, p in r.positions.items()},
                       'halted': r.halted} for r in robots}
    print(json.dumps({'time': now, 'fx': fx, 'events': events, 'summary': summary},
                     ensure_ascii=False))
    return summary


if __name__ == '__main__':
    import sys
    if '--loop' in sys.argv:
        interval = int(sys.argv[sys.argv.index('--loop') + 1]) if len(sys.argv) > 2 else 300
        while True:
            try:
                run_once()
            except Exception as e:
                print('loop error:', e, flush=True)
            time.sleep(interval)
    else:
        run_once()
