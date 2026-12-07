# ============================================================
# 선정 종목 검증: 과거 스냅샷의 선정 종목이 이후 실제로 어땠는지 계산 -> data/verify*.json
#
# 흐름:  load_snapshots -> download_prices -> evaluate(종목별) -> summarize(통계) -> 저장
# 전략(모멘텀 / 조용한 매집)마다 설정이 다르므로 STRATEGIES 표에 한 줄씩 적는다.
# 검증 기준을 바꾸고 싶으면 아래 [설정]만 고치면 된다.
# ============================================================
import os, re, sys, json, glob, time
from datetime import datetime, timedelta
from statistics import mean, median
from zoneinfo import ZoneInfo
import pandas as pd

# ---------------- [설정] ----------------
SNAP_DIR = 'data/snapshots'
COST_PCT = 0.25                    # 수수료·세금 가정(왕복 %), 종목 수익률에서만 차감
WINDOW_DAYS = 5                    # 목표가·손절가 도달 / 최대 하락폭을 볼 기간(거래일)
NLP_THRESHOLD = 30                 # 뉴스·공시 일치/엇갈림 기준 (index.html과 동일)
BENCH = {'KOSPI': '^KS11', 'KOSDAQ': '^KQ11'}   # 비교 지수
RECORD_LIMIT = 600                 # 파일에 담을 최근 종목별 기록 수 (통계는 전체로 계산)
SIGNAL_LIMIT = 40                  # 파일에 담을 최근 신호(날짜·시간대) 수
FINAL_TIME = (20, 10)              # 오늘 일봉 확정 시각(KST). quant_v32.py와 같은 값. 이 전에는 오늘 일봉을 계산에서 뺀다

STRATEGIES = [
    {   # 모멘텀 순위 (이미 오른 종목)
        'key': 'momentum', 'title': '모멘텀 순위', 'out': 'data/verify.json',
        'snap_re': r'^(\d{4}-\d{2}-\d{2})_(1200|2100)\.json$',     # 날짜_슬롯.json
        'nlp_file': '{date}_{slot}_nlp.json',
        'horizons': (1, 3, 5, 10, 20),                             # 선정일 기준 N거래일 뒤 종가로 평가
        'entry_rules': {'2100': 'next_open', '1200': 'same_close'},  # 21시 선정=다음 거래일 시가 매수, 12시 선정=그날 종가 매수
        'window': True,                                            # 목표가·손절가 도달을 볼지
        'groups': ['rank', 'ma5', 'nlp', 'slot'],
    },
    {   # 조용한 매집 (아직 안 오른 종목): 효과가 천천히 나타나므로 평가 기간을 길게 잡는다
        'key': 'accumulation', 'title': '조용한 매집', 'out': 'data/verify_acc.json',
        'snap_re': r'^(\d{4}-\d{2}-\d{2})_(2100)_acc\.json$',
        'nlp_file': '{date}_{slot}_acc_nlp.json',
        'horizons': (5, 10, 20, 40),
        'entry_rules': {'2100': 'next_open'},
        'window': False,                                           # 매집 목록에는 목표가·손절가가 없다
        'groups': ['rank', 'market', 'nlp'],
    },
]
# 평가 기간 안내 ('signal' = 스냅샷 가격, 'same_close', 'next_open' 중 매수 가정 선택)

KST = ZoneInfo('Asia/Seoul')
NOW = datetime.now(KST)


# ---------------- 1. 스냅샷 읽기 ----------------
def load_nlp_snapshot(cfg, date, slot):
    """선정 당시의 감성 점수 {'ver': 규칙 버전, 'scores': {종목코드: 점수}}. 없으면 빈 값.
    버전이 적혀 있지 않은 이전 기록은 v1로 본다."""
    path = f"{SNAP_DIR}/{cfg['nlp_file'].format(date=date, slot=slot)}"
    try:
        with open(path, encoding='utf-8') as f:
            d = json.load(f)
        return {'ver': d.get('meta', {}).get('rules_version', 1),
                'scores': {c: v.get('score') for c, v in d.get('stocks', {}).items()}}
    except Exception:
        return {'ver': None, 'scores': {}}


def load_snapshots(cfg):
    """data/snapshots/ 에서 이 전략의 신호 목록을 읽는다 [{date, slot, stocks, nlp}]"""
    signals = []
    for path in sorted(glob.glob(f'{SNAP_DIR}/*.json')):
        m = re.match(cfg['snap_re'], os.path.basename(path))
        if not m:
            continue
        try:
            with open(path, encoding='utf-8') as f:
                stocks = json.load(f).get('stocks', [])
        except Exception as e:
            print('[건너뜀]', os.path.basename(path), type(e).__name__)
            continue
        date, slot = m.groups()
        signals.append({'date': date, 'slot': slot, 'stocks': stocks, 'nlp': load_nlp_snapshot(cfg, date, slot)})
    return signals


# ---------------- 2. 가격 내려받기 ----------------
def _extract(raw, ticker):
    """yfinance 결과에서 한 종목의 open/high/low/close 표를 꺼낸다"""
    try:
        if isinstance(raw.columns, pd.MultiIndex):
            if ticker not in raw.columns.get_level_values(0):
                return None
            d = raw[ticker].copy()
        else:
            d = raw.copy()
        d.columns = [str(c).lower() for c in d.columns]
        d = d[['open', 'high', 'low', 'close']].apply(pd.to_numeric, errors='coerce').dropna(subset=['close'])
        d.index = pd.to_datetime(d.index).tz_localize(None).normalize()
        return d[~d.index.duplicated()]
    except Exception:
        return None


def download_prices(tickers, start, end, chunk=60):
    """{티커: 일봉 표}. 실패한 종목은 빠진다"""
    import yfinance as yf
    out = {}
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        raw = None
        for _ in range(3):
            try:
                raw = yf.download(part, start=start, end=end, auto_adjust=True, progress=False,
                                  group_by='ticker', threads=True)
                if raw is not None and not raw.empty:
                    break
            except Exception as e:
                print('  [다운로드 오류]', type(e).__name__)
            time.sleep(2)
        if raw is None or raw.empty:
            continue
        for t in part:
            df = _extract(raw, t)
            if df is not None and len(df):
                out[t] = df
    return out


def drop_partial_today(prices):
    """오늘 일봉이 확정되기 전(FINAL_TIME 이전)이면 오늘 일봉을 모두 뺀다 (장중·애프터마켓 값이 섞이지 않도록)"""
    if (NOW.hour, NOW.minute) >= FINAL_TIME:
        return
    today = pd.Timestamp(NOW.date())
    for t in list(prices):
        prices[t] = prices[t][prices[t].index < today]


# ---------------- 3. 종목별 평가 ----------------
def _ok(x):
    """NaN이 아닌 양수인가"""
    return x is not None and x == x and x > 0


def entry_point(df, sig_pos, rule, signal_price):
    """(진입 위치, 진입 가격). 진입할 수 없으면 (None, None)"""
    if rule == 'next_open':
        pos = sig_pos + 1
        price = df['open'].iloc[pos] if pos < len(df) else None
        return (pos, float(price)) if _ok(price) else (None, None)
    if rule == 'signal' and _ok(signal_price):
        return sig_pos, float(signal_price)
    price = df['close'].iloc[sig_pos]
    return (sig_pos, float(price)) if _ok(price) else (None, None)


def bench_price(bdf, date, field):
    """지수의 특정 날짜 가격. 없으면 None"""
    if bdf is None or date not in bdf.index:
        return None
    v = bdf[field].loc[date]
    return float(v) if _ok(v) else None


def window_result(df, start, entry, target, stop):
    """진입 후 WINDOW_DAYS 동안의 결과: ('target'|'stop'|'none'|'pending', 최대 하락폭 %)
    같은 날 둘 다 닿으면 보수적으로 손절로 본다. 목표·손절 가격은 선정 시점 기준 절대값."""
    if start is None:
        return 'pending', None
    end = start + WINDOW_DAYS
    if end > len(df):
        return 'pending', None
    outcome = 'none'
    for i in range(start, end):
        hi, lo = df['high'].iloc[i], df['low'].iloc[i]
        if _ok(stop) and lo <= stop:
            outcome = 'stop'
            break
        if _ok(target) and hi >= target:
            outcome = 'target'
            break
    mae = (df['low'].iloc[start:end].min() / entry - 1) * 100
    return outcome, round(float(mae), 2)


def nlp_group(score):
    if score is None:
        return '데이터 없음'
    if score >= NLP_THRESHOLD:
        return '일치'
    if score <= -NLP_THRESHOLD:
        return '엇갈림'
    return '중립'


def evaluate(sig, stock, prices, cfg):
    """한 신호(날짜·시간대)의 한 종목을 평가해 기록(dict)을 만든다. 가격 자료가 없으면 None"""
    ticker = stock.get('ticker')
    df, bdf = prices.get(ticker), prices.get(BENCH.get(stock.get('market')))
    date = pd.Timestamp(sig['date'])
    if df is None or date not in df.index:
        return None
    sig_pos = df.index.get_loc(date)
    rule = cfg['entry_rules'].get(sig['slot'], 'next_open')
    entry_pos, entry = entry_point(df, sig_pos, rule, stock.get('price'))

    code = stock.get('code')
    nlp_score = sig['nlp']['scores'].get(code)
    rec = {'date': sig['date'], 'slot': sig['slot'], 'code': code, 'ticker': ticker, 'name': stock.get('name'),
           'market': stock.get('market'), 'rank': stock.get('rank'),
           'score': stock.get('final_score', stock.get('acc_score')), 'grade': stock.get('grade'),
           'ma5_status': stock.get('ma5_status'),
           'sel_ret20': (stock.get('ctx') or {}).get('ret20'), 'cmf20': (stock.get('ind') or {}).get('cmf20'),
           'nlp_score': nlp_score, 'nlp_ver': sig['nlp']['ver'] if nlp_score is not None else None,
           'nlp_group': nlp_group(nlp_score), 'entry_rule': rule,
           'entry': round(entry, 2) if entry else None, 'ret': {}, 'excess': {},
           'outcome': 'pending' if cfg['window'] else 'na', 'mae': None}
    if entry_pos is None:
        return rec

    b_entry = bench_price(bdf, df.index[entry_pos], 'open' if rule == 'next_open' else 'close')
    for h in cfg['horizons']:
        exit_pos = sig_pos + h
        if exit_pos >= len(df):                       # 아직 N거래일이 지나지 않음
            continue
        ret = (float(df['close'].iloc[exit_pos]) / entry - 1) * 100 - COST_PCT
        rec['ret'][h] = round(ret, 2)
        b_exit = bench_price(bdf, df.index[exit_pos], 'close')
        if b_entry and b_exit:
            rec['excess'][h] = round(ret - (b_exit / b_entry - 1) * 100, 2)

    if cfg['window']:
        start = entry_pos if rule == 'next_open' else sig_pos + 1
        rec['outcome'], rec['mae'] = window_result(df, start, entry, stock.get('target_price'), stock.get('stop_price'))
    return rec


# ---------------- 4. 통계 ----------------
def stats(records, h):
    """기간 h의 평균·중앙값·승률·지수 대비. 표본이 없으면 None"""
    rets = [r['ret'][h] for r in records if h in r['ret']]
    exs = [r['excess'][h] for r in records if h in r['excess']]
    if not rets:
        return None
    return {'n': len(rets), 'avg': round(mean(rets), 2), 'median': round(median(rets), 2),
            'win': round(100 * sum(x > 0 for x in rets) / len(rets), 1),
            'avg_excess': round(mean(exs), 2) if exs else None,
            'beat': round(100 * sum(x > 0 for x in exs) / len(exs), 1) if exs else None}


def hit_stats(records):
    """목표가·손절가 도달 비율 (WINDOW_DAYS가 지난 기록만)"""
    done = [r for r in records if r['outcome'] not in ('pending', 'na')]
    if not done:
        return None
    n = len(done)
    return {'n': n, 'target': round(100 * sum(r['outcome'] == 'target' for r in done) / n, 1),
            'stop': round(100 * sum(r['outcome'] == 'stop' for r in done) / n, 1)}


# 그룹 분류 함수: (기록, 문맥) -> 라벨 (None이면 그 그룹 표에서 제외). 문맥 ctx = {'nlp_ver': 최신 규칙 버전}
def rank_group(r, ctx):
    return '1~10위' if r['rank'] <= 10 else '11~20위' if r['rank'] <= 20 else '21~30위'


def ma5_group(r, ctx):
    s = r.get('ma5_status')
    return '상승전환' if s == '상승전환' else '5일선 위(유지)' if s == '5일선 위' else '5일선 아래·하락전환'


def nlp_label(r, ctx):
    if r['nlp_score'] is None:
        return '데이터 없음'
    if ctx['nlp_ver'] is not None and r['nlp_ver'] != ctx['nlp_ver']:
        return None                                  # 이전 규칙 버전으로 저장된 점수는 비교에서 제외
    return r['nlp_group']


# 키 -> (제목, 분류 함수, 표시 순서).  비교 그룹을 늘리려면 여기에 한 줄 추가하고 STRATEGIES의 groups에 키를 적는다
GROUP_DEFS = {
    'rank': ('순위 구간', rank_group, ['1~10위', '11~20위', '21~30위']),
    'ma5': ('5일선 상태', ma5_group, ['상승전환', '5일선 위(유지)', '5일선 아래·하락전환']),
    'nlp': ('뉴스·공시', nlp_label, ['일치', '중립', '엇갈림', '데이터 없음']),
    'slot': ('선정 시간대', lambda r, ctx: '12시 장중' if r['slot'] == '1200' else '21시 종가', ['21시 종가', '12시 장중']),
    'market': ('시장', lambda r, ctx: r['market'], ['KOSPI', 'KOSDAQ']),
}


def _row(label, rs, cfg):
    return {'label': label, 'records': len(rs), 'stats': {str(h): stats(rs, h) for h in cfg['horizons']},
            'hit': hit_stats(rs) if cfg['window'] else None}


def summarize(records, cfg, ctx):
    groups = []
    for key in cfg['groups']:
        title, fn, order = GROUP_DEFS[key]
        buckets = {}
        for r in records:
            label = fn(r, ctx)
            if label is not None:
                buckets.setdefault(label, []).append(r)
        groups.append({'key': key, 'title': title, 'rows': [_row(lb, buckets[lb], cfg) for lb in order if lb in buckets]})
    return {'overall': _row('전체', records, cfg), 'groups': groups}


def per_signal(records, cfg):
    """신호(날짜·시간대)별 평균 수익률 / 초과수익 (최근 SIGNAL_LIMIT개)"""
    buckets = {}
    for r in records:
        buckets.setdefault((r['date'], r['slot']), []).append(r)
    out = []
    for (date, slot), rs in sorted(buckets.items(), reverse=True)[:SIGNAL_LIMIT]:
        item = {'date': date, 'slot': slot, 'n': len(rs), 'ret': {}, 'excess': {}}
        for h in cfg['horizons']:
            st = stats(rs, h)
            item['ret'][str(h)] = st['avg'] if st else None
            item['excess'][str(h)] = st['avg_excess'] if st else None
        out.append(item)
    return out


# ---------------- 5. 가격 수집 점검 ----------------
def check_prices(tickers, prices, latest_tickers, label):
    """가격 수집 결과를 점검해 로그로 남기고 요약(dict)을 돌려준다.
    - 수신 실패: 요청했는데 yfinance가 아무것도 주지 않은 종목
    - 오래된 종목: 마지막 가격 날짜가 지수의 최신 거래일보다 앞선 종목 (거래정지·데이터 지연 가능)
    - 오늘 종가 반영: 지수의 최신 날짜가 오늘(KST) 이상인지 (확정 시각 전이거나 주말이면 해당 없음)"""
    missing = [t for t in tickers if t not in prices]
    ref = max(prices[b].index[-1] for b in BENCH.values() if b in prices)
    stale = [t for t in tickers if t in prices and prices[t].index[-1] < ref]
    final_now = (NOW.hour, NOW.minute) >= FINAL_TIME
    today_ok = ref.date() >= NOW.date() or not final_now or NOW.weekday() >= 5
    latest_bad = [t for t in latest_tickers if t in missing or t in stale]

    print(f'[가격 점검] 요청 {len(tickers)}개 중 수신 {len(tickers) - len(missing)}개, 실패 {len(missing)}개')
    if missing:
        print('  - 수신 실패:', ', '.join(label(t) for t in missing[:30]))
    print(f'[가격 점검] 지수 기준 최신 거래일 {ref.date()} / 오늘({NOW.date()}) 종가 반영: {"예" if today_ok else "아니오 (지연 가능)"}')
    if stale:
        print(f'  - 최신 날짜 가격이 없는 종목 {len(stale)}개 (거래정지 또는 데이터 지연 가능):', ', '.join(label(t) for t in stale[:30]))
    if latest_bad:
        print('  - 가장 최근 선정 종목 중 최신 종가가 없는 종목:', ', '.join(label(t) for t in latest_bad))
    else:
        print('[가격 점검] 가장 최근 선정 종목은 모두 최신 종가까지 수신')
    return {'requested': len(tickers), 'received': len(tickers) - len(missing), 'missing': missing[:30],
            'stale_count': len(stale), 'stale': stale[:30], 'reference_date': str(ref.date()),
            'today_close_ok': today_ok, 'latest_missing': latest_bad}


# ---------------- 6. 실행 ----------------
def run_strategy(cfg, signals, prices, quality_base):
    """한 전략의 기록을 평가·집계해 cfg['out'] 파일로 저장한다"""
    records, total, no_price, no_date = [], 0, 0, 0
    for sig in signals:
        for stock in sig['stocks']:
            total += 1
            if stock.get('ticker') not in prices:
                no_price += 1
                continue
            rec = evaluate(sig, stock, prices, cfg)
            if rec is None:                          # 가격은 있는데 선정일 가격이 없는 경우
                no_date += 1
                continue
            records.append(rec)
    quality = dict(quality_base)
    quality.update({'total': total, 'evaluated': len(records), 'skipped_no_price': no_price, 'skipped_no_date': no_date})
    print(f'[{cfg["title"]}] 평가한 기록 {len(records)}건 / 전체 {total}건 (가격 없음 {no_price}건, 선정일 가격 없음 {no_date}건 제외)')

    vers = [r['nlp_ver'] for r in records if r['nlp_ver']]
    latest_ver = max(vers) if vers else None
    ctx = {'nlp_ver': latest_ver}
    records.sort(key=lambda r: (r['date'], r['slot'], -r['rank']), reverse=True)
    shown = records[:RECORD_LIMIT]                   # 최신 선정부터, 같은 선정 안에서는 1위부터
    payload = {
        'meta': {'strategy': cfg['key'], 'title': cfg['title'], 'generated_at': NOW.strftime('%Y-%m-%d %H:%M'),
                 'n_signals': len(signals), 'n_records': len(records),
                 'first_date': min(s['date'] for s in signals), 'last_date': max(s['date'] for s in signals),
                 'horizons': list(cfg['horizons']), 'entry_rules': cfg['entry_rules'], 'cost_pct': COST_PCT,
                 'window_days': WINDOW_DAYS if cfg['window'] else None, 'nlp_threshold': NLP_THRESHOLD, 'bench': BENCH,
                 'nlp_latest_ver': latest_ver, 'nlp_excluded': sum(1 for r in records if r['nlp_ver'] and r['nlp_ver'] != latest_ver),
                 'records_shown': len(shown), 'data_quality': quality},
        'summary': summarize(records, cfg, ctx),
        'signals': per_signal(records, cfg),
        'records': shown,
    }
    with open(cfg['out'], 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f'[저장] {cfg["out"]}')


def main():
    loaded = [(cfg, load_snapshots(cfg)) for cfg in STRATEGIES]
    loaded = [(cfg, sigs) for cfg, sigs in loaded if sigs]
    if not loaded:
        print('[종료] 검증할 스냅샷(data/snapshots)이 없습니다')
        return

    all_signals = [s for _, sigs in loaded for s in sigs]
    tickers = sorted({x['ticker'] for sig in all_signals for x in sig['stocks'] if x.get('ticker')})
    start = (datetime.strptime(min(s['date'] for s in all_signals), '%Y-%m-%d') - timedelta(days=7)).strftime('%Y-%m-%d')
    end = (NOW + timedelta(days=1)).strftime('%Y-%m-%d')
    print(f'[검증] 전략 {len(loaded)}개, 신호 {len(all_signals)}개, 종목 {len(tickers)}개, 기간 {start} ~ {end}')
    prices = download_prices(tickers + list(BENCH.values()), start, end)
    if not any(b in prices for b in BENCH.values()):
        print('[오류] 비교 지수 가격을 가져오지 못했습니다. 기존 verify 파일을 유지합니다.')
        sys.exit(1)
    drop_partial_today(prices)

    names = {x['ticker']: x.get('name') for sig in all_signals for x in sig['stocks'] if x.get('ticker')}
    label = lambda t: f'{t}({names.get(t, "")})'
    latest_date = max(s['date'] for s in all_signals)
    latest_tickers = sorted({x['ticker'] for sig in all_signals if sig['date'] == latest_date
                             for x in sig['stocks'] if x.get('ticker')})
    quality_base = check_prices(tickers, prices, latest_tickers, label)
    for cfg, sigs in loaded:
        run_strategy(cfg, sigs, prices, quality_base)


if __name__ == '__main__':
    main()
