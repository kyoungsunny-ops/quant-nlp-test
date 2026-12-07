# ============================================================
# 조용한 매집 후보: 주가는 아직 오르지 않았는데 매수 압력이 꾸준히 쌓이는 종목 찾기
#
# 구조 (고칠 곳은 아래 [설정]과 [지표 표]뿐입니다)
#   1) 지표 함수   : 종목 하나의 일봉(open/high/low/close/volume)에서 값 하나를 계산
#   2) 지표 표     : INDICATORS - (키, 이름, 함수, 비중). 지표를 추가·삭제·재조정하는 곳
#   3) 후보 조건   : GATES - 조용한 종목만 남기는 자격 조건
#   4) build_candidates() : 전체 종목 계산 -> 조건 통과 -> 순위 점수 -> 상위 TOP_N
#   5) save()      : data/accumulation.json + 날짜별 스냅샷 저장
# quant_v32.py가 이미 내려받은 시세(raw)를 그대로 넘겨 받아 쓴다 (추가 다운로드 없음).
# ============================================================
import json, os
from datetime import datetime
import numpy as np
import pandas as pd

# ---------------- [설정] ----------------
STRATEGY = '조용한 매집 후보 v1'
TOP_N = 30                 # 화면에 보여줄 최대 종목 수
MIN_HISTORY = 130          # 이보다 일봉이 적은 종목은 제외
CHART_DAYS = 60            # 화면의 미니 차트에 쓸 최근 거래일 수
GATES = {                  # 후보 자격 조건 (전부 통과해야 대상)
    'ret20_min': -8.0,     #  20일 수익률 하한(%)  -> 너무 빠진 종목 제외
    'ret20_max': 8.0,      #  20일 수익률 상한(%)  -> 이미 오른 종목 제외
    'ret5_max': 6.0,       #  최근 5일 수익률 상한(%) -> 막 급등한 종목 제외
    'ret1_min': -8.0,      #  하루 수익률 하한(%)  -> 급락(악재 가능성) 제외
    'ma60_gap_min': -8.0,  #  현재가의 60일선 대비 위치 하한(%) -> 하락 추세 종목 제외
    'min_turnover_krw': 1.0e9,   # 20일 평균 거래대금 하한(원) -> 거래가 너무 적은 종목 제외
}


# ---------------- 1) 지표 함수 ----------------
def _mfm(df):
    """하루 매수 압력(-1~+1): 종가가 그날 가격 범위의 위쪽에 마감할수록 +, 아래쪽일수록 -"""
    rng = (df['high'] - df['low']).replace(0, np.nan)
    return (((df['close'] - df['low']) - (df['high'] - df['close'])) / rng).fillna(0)


def cmf(df, n):
    """CMF: 최근 n일 매수 압력을 거래량으로 가중 평균 (-1~+1, 클수록 매수 우위)"""
    vol = df['volume'].tail(n).sum()
    if vol <= 0:
        return np.nan
    return float((_mfm(df) * df['volume']).tail(n).sum() / vol)


def obv_change(df, n=20):
    """누적 거래량(OBV)의 n일 변화 / n일 평균 거래량: 오른 날 거래량은 더하고 내린 날은 빼서 쌓은 값이 늘었는가"""
    if len(df) <= n:
        return np.nan
    obv = (np.sign(df['close'].diff()).fillna(0) * df['volume']).cumsum()
    avg = df['volume'].tail(n).mean()
    return float((obv.iloc[-1] - obv.iloc[-1 - n]) / avg) if avg > 0 else np.nan


def updown_volume_ratio(df, n=20, cap=4.0):
    """최근 n일 중 오른 날 거래량 합 / 내린 날 거래량 합 (cap으로 상한, 1보다 크면 오를 때 거래가 더 붙음)"""
    chg, vol = df['close'].diff().tail(n), df['volume'].tail(n)
    up, down = vol[chg > 0].sum(), vol[chg < 0].sum()
    if up <= 0 and down <= 0:
        return np.nan
    return float(min(cap, up / down)) if down > 0 else cap


def buy_day_ratio(df, n=60):
    """최근 n일 중 종가가 그날 가격 범위의 위쪽 절반에 마감한 날의 비율 (0~1)"""
    return float((_mfm(df).tail(n) > 0).mean())


# ---------------- 2) 지표 표: (키, 이름, 계산 함수, 비중) -> 비중 합계는 100 ----------------
INDICATORS = [
    ('cmf20',      '매수 압력 20일',          lambda d: cmf(d, 20),                25),
    ('cmf60',      '매수 압력 60일',          lambda d: cmf(d, 60),                25),
    ('obv20',      '누적 거래량 20일 변화',    lambda d: obv_change(d, 20),         20),
    ('udvr20',     '상승일/하락일 거래량 비',   lambda d: updown_volume_ratio(d, 20), 20),
    ('buy_days60', '매수 우위일 비율',         lambda d: buy_day_ratio(d, 60),      10),
]
assert sum(w for *_, w in INDICATORS) == 100, '지표 비중의 합계는 100이어야 합니다'


# ---------------- 참고 지표 (점수에는 쓰지 않고 화면에 보여주기만) ----------------
def _ret(c, n):
    return float((c.iloc[-1] / c.iloc[-1 - n] - 1) * 100) if len(c) > n else np.nan


def context_metrics(df):
    c, v = df['close'], df['volume']
    ma20, ma60 = c.tail(20).mean(), c.tail(60).mean()
    hi, lo = c.tail(20).max(), c.tail(20).min()
    return {
        'ret1': _ret(c, 1), 'ret5': _ret(c, 5), 'ret20': _ret(c, 20), 'ret60': _ret(c, 60),
        'ma20_gap': float((c.iloc[-1] / ma20 - 1) * 100), 'ma60_gap': float((c.iloc[-1] / ma60 - 1) * 100),
        'range20_pct': float((hi / lo - 1) * 100) if lo > 0 else np.nan,          # 최근 20일 박스권 폭
        'turnover20_krw': float((c * v).tail(20).mean()),                         # 20일 평균 거래대금(원)
        'volume_ratio': float(v.tail(5).mean() / v.tail(20).mean()) if v.tail(20).mean() > 0 else np.nan,
    }


# ---------------- 3) 후보 조건 ----------------
def passes_gates(m):
    """조건을 모두 통과하면 True (값이 비어 있으면 탈락)"""
    g = GATES
    checks = [
        g['ret20_min'] <= m['ret20'] <= g['ret20_max'],
        m['ret5'] <= g['ret5_max'],
        m['ret1'] >= g['ret1_min'],
        m['ma60_gap'] >= g['ma60_gap_min'],
        m['turnover20_krw'] >= g['min_turnover_krw'],
    ]
    return all(bool(x) for x in checks)          # NaN 비교는 False -> 탈락


# ---------------- 4) 후보 계산 ----------------
def _chart(df):
    """미니 차트용: 최근 CHART_DAYS일의 종가와 누적 거래량(OBV)"""
    d = df.tail(CHART_DAYS)
    obv = (np.sign(df['close'].diff()).fillna(0) * df['volume']).cumsum().tail(CHART_DAYS)
    return {'close': [round(float(x), 2) for x in d['close']], 'obv': [int(x) for x in obv]}


def build_candidates(raw, universe, get_ohlcv, as_of=None, now=None):
    """전체 종목에서 조용한 매집 후보를 골라 {'meta':..., 'stocks':[...]} 로 돌려준다.
    raw/universe/get_ohlcv는 quant_v32.py가 넘겨 준다. as_of가 있으면 그 날짜까지의 일봉만 쓴다."""
    rows, charts = [], {}
    for _, st in universe.iterrows():
        df = get_ohlcv(raw, st['ticker'])
        if df is None:
            continue
        df = df.copy()
        df.index = pd.to_datetime(df.index).tz_localize(None)       # 시간대 정보 제거
        if as_of is not None:
            df = df[df.index <= pd.Timestamp(as_of)]
        if len(df) < MIN_HISTORY:
            continue
        row = {'ticker': st['ticker'], 'name': st['name'], 'market': st['market'], 'price': float(df['close'].iloc[-1]),
               'data_date': df.index[-1].strftime('%Y-%m-%d')}
        row.update(context_metrics(df))
        for key, _label, fn, _w in INDICATORS:
            row[key] = fn(df)
        rows.append(row)
        charts[st['ticker']] = df

    frame = pd.DataFrame(rows)
    universe_size = len(frame)
    stocks, passed = [], 0
    if universe_size:
        cand = frame[frame.apply(passes_gates, axis=1)].dropna(subset=[k for k, *_ in INDICATORS]).copy()
        passed = len(cand)
        if passed:
            cand['acc_score'] = 0.0
            for key, _label, _fn, weight in INDICATORS:           # 후보들 사이의 상대 순위(0~100) x 비중
                cand['acc_score'] += cand[key].rank(pct=True) * weight
            cand = cand.sort_values('acc_score', ascending=False).head(TOP_N).reset_index(drop=True)
            for i, r in cand.iterrows():
                stocks.append({
                    'rank': i + 1, 'code': r['ticker'].split('.')[0], 'ticker': r['ticker'], 'name': r['name'],
                    'market': r['market'], 'price': round(r['price'], 2), 'acc_score': round(float(r['acc_score']), 1),
                    'ind': {k: round(float(r[k]), 3) for k, *_ in INDICATORS},
                    'ctx': {k: (None if pd.isna(r[k]) else round(float(r[k]), 2)) for k in
                            ('ret1', 'ret5', 'ret20', 'ret60', 'ma20_gap', 'ma60_gap', 'range20_pct', 'turnover20_krw', 'volume_ratio')},
                    'chart': _chart(charts[r['ticker']]),
                })
    data_dates = sorted({r['data_date'] for r in rows})
    now = now or datetime.now()
    return {
        'meta': {'generated_at': now.strftime('%Y-%m-%d %H:%M'), 'analysis_date': data_dates[-1] if data_dates else None,
                 'slot': '2100', 'strategy': STRATEGY, 'universe_size': universe_size,
                 'passed_gate': int(passed),
                 'gates': GATES, 'indicators': [{'key': k, 'label': lb, 'weight': w} for k, lb, _f, w in INDICATORS]},
        'stocks': stocks,
    }


# ---------------- 5) 저장 ----------------
def save(result, json_dir='data'):
    """data/accumulation.json (최신) + data/snapshots/날짜_2100_acc.json (검증용 이력)"""
    os.makedirs(f'{json_dir}/snapshots', exist_ok=True)
    date = result['meta']['analysis_date']
    paths = [f'{json_dir}/accumulation.json']
    if date:
        paths.append(f'{json_dir}/snapshots/{date}_2100_acc.json')
    for p in paths:
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False)
    return paths
