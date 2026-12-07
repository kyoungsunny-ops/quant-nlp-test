# ============================================================
# 뉴스·공시 수집 + 규칙 기반 감성 분석 -> data/nlp.json
#  - 입력: data/latest.json (퀀트 TOP 30)
#  - 공시: OpenDART API (환경변수 DART_API_KEY 필요)
#  - 뉴스: 구글 뉴스 RSS (키 불필요, 제목·링크·언론사만 사용)
#  - 감성: 키워드 규칙 (숫자는 코드가 계산, LLM 미사용)
# ============================================================
import os, re, sys, io, json, html, time, zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
from urllib.parse import quote
import requests

KST = ZoneInfo('Asia/Seoul')
NOW = datetime.now(KST)
LATEST = 'data/latest.json'
OUT = 'data/nlp.json'
ACC_LATEST = 'data/accumulation.json'     # 조용한 매집 후보 (quant_v32.py가 21시 종가 신호에서 만든다)
ACC_OUT = 'data/nlp_acc.json'
DART_KEY = os.environ.get('DART_API_KEY', '').strip()
FORCE_RUN = os.environ.get('FORCE_RUN') == '1'

DART_DAYS = 14      # 공시 조회 기간(일)
NEWS_DAYS = 3       # 뉴스 조회 기간(일)
MAX_DART = 3        # 종목당 표시할 공시 수
MAX_NEWS = 4        # 종목당 표시할 뉴스 수
RULES_VERSION = 2   # 점수 계산·키워드 규칙을 크게 바꿀 때 직접 올린다 (검증 페이지가 같은 버전끼리만 비교)
                    #  v1 = 기사별 점수를 모두 더함 / v2 = 이슈(태그)별로 묶고 반복 보도는 약하게만 가산
REPEAT_BONUS = 0.25     # 같은 이슈를 다룬 추가 근거(공시·기사) 1건마다 대표 점수의 25%를 더한다
REPEAT_MAX_EXTRA = 2    # 추가 근거는 최대 2건까지만 인정 (대표 점수의 1.5배가 상한)
FRESH_MINUTES = 180     # latest.json이 이 시간(분) 안에 만들어진 것일 때만 실행 (이미 처리한 신호는 건너뜀)
HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36'}

# ------------------------------------------------------------
# 키워드 규칙: (키워드, 가중치, 이슈 태그)  + 가중치는 항목당 -2 ~ +2로 제한
# ------------------------------------------------------------
RULES = [
    ('공급계약', 2, '수주'), ('수주', 2, '수주'), ('단일판매', 2, '수주'),
    ('흑자전환', 2, '실적 개선'), ('사상 최대', 2, '실적 개선'), ('최대 실적', 2, '실적 개선'),
    ('어닝 서프라이즈', 2, '실적 개선'), ('실적 개선', 1, '실적 개선'), ('호실적', 1, '실적 개선'),
    ('영업이익 증가', 1, '실적 개선'), ('적자 탈출', 1, '실적 개선'), ('상회', 1, '실적 개선'),
    ('목표주가 상향', 1, '목표가 상향'), ('목표가 상향', 1, '목표가 상향'), ('투자의견 상향', 1, '목표가 상향'),
    ('자기주식 취득', 1, '자사주'), ('자사주 매입', 1, '자사주'), ('자기주식취득', 1, '자사주'),
    ('자기주식 소각', 2, '자사주'), ('자사주 소각', 2, '자사주'), ('주식소각', 2, '자사주'),
    ('배당결정', 1, '배당'), ('배당 확대', 1, '배당'), ('임상 성공', 2, '임상'), ('허가 획득', 1, '허가'),
    ('신고가', 1, '신고가'), ('증설', 1, '증설'),
    ('유상증자', -2, '유상증자'), ('전환사채', -1, '자금조달'), ('신주인수권부사채', -1, '자금조달'), ('교환사채', -1, '자금조달'),
    ('적자전환', -2, '실적 부진'), ('어닝 쇼크', -2, '실적 부진'), ('영업손실', -1, '실적 부진'),
    ('적자', -1, '실적 부진'), ('실적 부진', -1, '실적 부진'), ('하회', -1, '실적 부진'),
    ('목표주가 하향', -1, '목표가 하향'), ('목표가 하향', -1, '목표가 하향'), ('투자의견 하향', -1, '목표가 하향'),
    ('소송', -1, '소송'), ('횡령', -2, '횡령·배임'), ('배임', -2, '횡령·배임'),
    ('거래정지', -2, '거래정지'), ('관리종목', -2, '관리종목'), ('상장폐지', -2, '상장폐지'), ('의견거절', -2, '감사의견'),
    ('불성실공시', -1, '불성실공시'), ('임상 실패', -2, '임상 지연'), ('임상 중단', -2, '임상 지연'), ('임상 지연', -1, '임상 지연'),
    ('리콜', -1, '리콜'), ('과징금', -1, '제재'), ('제재', -1, '제재'), ('영업정지', -2, '영업정지'),
    ('감자결정', -1, '감자'), ('급락', -1, '급락'), ('블록딜', -1, '지분 매각'),
    ('투자경고', -1, '시장조치'), ('투자위험', -2, '시장조치'), ('투자주의', -1, '시장조치'),
    ('부도', -2, '부도'), ('파산', -2, '파산'), ('회생절차', -2, '회생'),
]
EXCLUDE = {'적자': ['탈출', '축소', '개선'], '소송': ['승소', '취하']}   # 이런 말이 같이 있으면 해당 키워드는 무시
DART_NOISE = ('소유상황보고서', '대량보유상황보고서')                    # 너무 잦아 의미가 적은 공시 제외

# 뒤집기 규칙: 키워드 바로 뒤에 아래 단어가 붙으면 그 키워드의 점수 부호를 뒤집는다
#   "실적 부진 선반영" -> 긍정, "유상증자 철회" -> 긍정, "수주 무산" -> 부정
#   'full' = 점수를 그대로 뒤집음 / 'soft' = 뒤집되 크기를 +-FLIP_MAX로 제한(영향이 작은 경우)
FLIP_RULES = (('선반영', 'soft'), ('둔화', 'soft'), ('우려 완화', 'soft'),
              ('철회', 'full'), ('무산', 'full'), ('취소', 'full'), ('해소', 'full'))
FLIP_MAX = 1          # 'soft' 뒤집기의 최대 점수 크기
FLIP_GAP = 12         # 키워드와 뒤집기 단어 사이 허용 글자 수
DELIMS = set(',，·…‘’“”"\'!?.;:()[]「」』『|/')   # 이런 기호가 사이에 있으면 서로 다른 문구로 보고 뒤집지 않음


def _flip_mode(text, start, end):
    """키워드(start~end) 바로 뒤에 뒤집기 단어가 붙었거나('실적 부진 선반영'),
    '철회된 유상증자'처럼 바로 앞에 '단어+된/한'으로 붙어 있으면 (단어, 방식)을, 아니면 None을 반환"""
    tail = text[end:end + FLIP_GAP + 6]
    for word, mode in FLIP_RULES:
        i = tail.find(word)
        if i != -1 and i <= FLIP_GAP and not any(c in DELIMS for c in tail[:i]):
            return word, mode
    head = text[max(0, start - 10):start]
    for word, mode in FLIP_RULES:
        j = head.rfind(word)
        if j != -1:
            rest = head[j + len(word):]
            if len(rest.strip()) <= 3 and rest.strip().startswith(('된', '한', '되는', '하는')) \
                    and not any(c in DELIMS for c in rest):
                return word, mode
    return None


def classify_detail(text):
    """텍스트 -> (항목 점수 -2~+2, 이슈 태그 목록, 태그별 점수 {태그: -2~+2})"""
    w, soft_w, tags, tw = 0, 0, [], {}
    for kw, wt, tag in RULES:
        i = text.find(kw)
        if i == -1:
            continue
        if kw in EXCLUDE and any(x in text for x in EXCLUDE[kw]):
            continue
        t, add = tag, wt
        fm = _flip_mode(text, i, i + len(kw))
        if fm:
            word, mode = fm
            t = f'{tag} {word}'
            if mode == 'full':
                add = -wt
                w += add
            else:
                add = max(-FLIP_MAX, min(FLIP_MAX, -wt))
                soft_w += -wt        # 항목 점수에서는 soft 합계를 제한 ('적자전환'+'적자' 중복 방지)
        else:
            w += wt
        tw[t] = tw.get(t, 0) + add
        if t not in tags:
            tags.append(t)
    w += max(-FLIP_MAX, min(FLIP_MAX, soft_w))
    tw = {t: max(-2, min(2, v)) for t, v in tw.items() if v != 0}
    return max(-2, min(2, w)), [t for t in tags if t in tw], tw


def classify(text):
    """텍스트 -> (항목 점수, 이슈 태그 목록)  (태그별 점수가 필요 없을 때)"""
    w, tags, _ = classify_detail(text)
    return w, tags


def label(w):
    return 'pos' if w > 0 else 'neg' if w < 0 else 'neu'


def safe_get(url, **kw):
    """오류 메시지에 URL(키 포함)이 노출되지 않도록 예외 내용을 가린다"""
    try:
        r = requests.get(url, headers=HEADERS, timeout=kw.pop('timeout', 20), **kw)
        if r.status_code != 200:
            print(f'  [HTTP {r.status_code}] {url.split("?")[0]}')
            return None
        return r
    except Exception as e:
        print(f'  [요청 실패] {type(e).__name__} {url.split("?")[0]}')
        return None


def load_corp_map():
    """종목코드(6자리) -> DART 고유번호(8자리)"""
    r = safe_get('https://opendart.fss.or.kr/api/corpCode.xml', params={'crtfc_key': DART_KEY}, timeout=60)
    if r is None:
        return None
    try:
        z = zipfile.ZipFile(io.BytesIO(r.content))
    except zipfile.BadZipFile:
        print('  [DART] 고유번호 응답이 ZIP이 아닙니다 (키 오류 또는 한도 초과 가능):', r.text[:120].replace(DART_KEY, '***'))
        return None
    root = ET.fromstring(z.read(z.namelist()[0]))
    m = {}
    for it in root.iter('list'):
        sc = (it.findtext('stock_code') or '').strip()
        cc = (it.findtext('corp_code') or '').strip()
        if sc and cc:
            m[sc] = cc
    return m


def fetch_dart(corp_code):
    """최근 공시 목록. 실패 None, 데이터 없음 []"""
    p = {'crtfc_key': DART_KEY, 'corp_code': corp_code,
         'bgn_de': (NOW - timedelta(days=DART_DAYS)).strftime('%Y%m%d'), 'end_de': NOW.strftime('%Y%m%d'),
         'page_count': 30, 'sort': 'date', 'sort_mth': 'desc'}
    r = safe_get('https://opendart.fss.or.kr/api/list.json', params=p)
    if r is None:
        return None
    j = r.json()
    if j.get('status') == '013':
        return []
    if j.get('status') != '000':
        print(f'  [DART status {j.get("status")}] {j.get("message")}')
        return None
    items = []
    for it in j.get('list', []):
        nm = (it.get('report_nm') or '').strip()
        if not nm or any(n in nm for n in DART_NOISE):
            continue
        dt = it.get('rcept_dt') or ''
        if len(dt) != 8:
            continue
        w, tags, tw = classify_detail(nm)
        items.append({'k': '공시', 't': nm, 'd': '', 'u': f'https://dart.fss.or.kr/dsaf001/main.do?rcpNo={it.get("rcept_no")}',
                      'l': label(w), 'dt': f'{dt[4:6]}-{dt[6:8]}', 'ts': dt, 'w': w, 'tags': tags, 'tw': tw, 'mult': 1.5})
    return items


def fetch_news(name, code=None):
    """구글 뉴스 RSS (제목·링크·언론사만). 실패 None"""
    q = f'"{name}" when:{NEWS_DAYS}d'
    r = safe_get('https://news.google.com/rss/search?q=' + quote(q) + '&hl=ko&gl=KR&ceid=KR:ko')
    if r is None:
        return None
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError:
        return None
    items, seen = [], set()
    cutoff = NOW - timedelta(days=NEWS_DAYS)
    for it in root.iter('item'):
        title = html.unescape(it.findtext('title') or '').strip()
        src = (it.findtext('source') or '').strip()
        if src and title.endswith(' - ' + src):
            title = title[:-(len(src) + 3)]
        try:
            pub = parsedate_to_datetime(it.findtext('pubDate')).astimezone(KST)
        except Exception:
            continue
        key = title[:25]
        if not title or key in seen or pub < cutoff:
            continue
        seen.add(key)
        w, tags, tw = classify_detail(title)
        items.append({'k': '뉴스', 't': title, 'd': src, 'u': (it.findtext('link') or '').strip(),
                      'l': label(w), 'dt': pub.strftime('%m-%d'), 'ts': pub.strftime('%Y%m%d%H%M'),
                      'w': w, 'tags': tags, 'tw': tw, 'mult': 1.0})
    return items


def pick(items, n):
    """중요도(가중치 절댓값) 높은 순으로 n개 고른 뒤 최신순 정렬"""
    top = sorted(items, key=lambda x: (abs(x['w']), x['ts']), reverse=True)[:n]
    return sorted(top, key=lambda x: x['ts'], reverse=True)


def issue_scores(chosen):
    """이슈(태그)별로 묶어 점수를 계산한다 {태그: 점수}.
    - 대표 점수 = 그 이슈에서 가장 큰 점수 (공시는 1.5배)
    - 같은 방향의 추가 근거 1건마다 대표 점수의 25%를 더하고, 최대 2건까지만 인정 (상한 1.5배)
    -> 같은 사건을 여러 언론이 반복 보도해도 점수가 폭주하지 않지만, 반복 자체는 약하게 반영된다."""
    groups = {}
    for x in chosen:
        for tag, v in x['tw'].items():
            groups.setdefault(tag, []).append(v * x['mult'])
    out = {}
    for tag, vals in groups.items():
        base = max(vals, key=abs)
        extra = sum(1 for v in vals if v * base > 0) - 1
        out[tag] = base * (1 + REPEAT_BONUS * min(max(extra, 0), REPEAT_MAX_EXTRA))
    return out


def build_stock(dart, news):
    chosen = pick(dart or [], MAX_DART) + pick(news or [], MAX_NEWS)     # 화면에 보이는 항목 = 점수의 근거
    issues = issue_scores(chosen)
    score = max(-100, min(100, round(sum(issues.values()) * 25)))
    tags = [t for t, _ in sorted(issues.items(), key=lambda kv: -abs(kv[1]))]
    evidence = sum(1 for x in chosen if x['tw'])                          # 점수에 실제로 쓰인 공시·기사 수
    news_out = [{k: x[k] for k in ('k', 't', 'd', 'u', 'l', 'dt')} for x in chosen]
    return {'score': score, 'issues': tags[:4], 'evidence': {'items': evidence, 'issues': len(issues)}, 'news': news_out}


def load_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def is_fresh(meta):
    """이 목록이 방금(FRESH_MINUTES 안에) 만들어진 새 신호인가. 이미 처리한 옛 신호면 False"""
    try:
        age = (NOW - datetime.strptime(meta.get('generated_at') or '', '%Y-%m-%d %H:%M').replace(tzinfo=KST)).total_seconds() / 60
    except ValueError:
        return False
    return age <= FRESH_MINUTES


def analyze(stocks, corp):
    """종목 목록 -> ({코드: 분석 결과}, 수집에 성공한 종목 수)"""
    out, ok = {}, 0
    for s in stocks:
        code, name = s['code'], s['name']
        dart = fetch_dart(corp[code]) if corp and code in corp else None
        time.sleep(0.2)
        news = fetch_news(name, code)
        time.sleep(0.5)
        if dart is not None or news is not None:
            ok += 1
        out[code] = build_stock(dart, news)
        r = out[code]
        print(f'{s["rank"]:>2}위 {name} | 공시 {len(dart) if dart is not None else "미조회"} 뉴스 {len(news) if news is not None else "실패"}'
              f' -> 감성 {r["score"]:+d} 근거 {r["evidence"]["items"]}건/이슈 {r["evidence"]["issues"]}개 {r["issues"]}')
    return out, ok


def write_result(out, analysis_date, corp, out_path, snap_path):
    """분석 결과 저장 + 검증 페이지용 스냅샷(점수·태그만) 저장"""
    payload = {'meta': {'generated_at': NOW.strftime('%Y-%m-%d %H:%M'), 'analysis_date': analysis_date,
                        'method': f'키워드 규칙 v{RULES_VERSION} (이슈별 대표 점수 + 반복 근거 1건당 25% 가산·최대 1.5배, 공시 1.5배, 점수 = 합 x 25, 범위 -100~100)',
                        'rules_version': RULES_VERSION,
                        'sources': ['OpenDART', 'Google News RSS'], 'dart_enabled': bool(corp)},
               'stocks': out}
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f'[저장] {out_path} ({len(out)}종목)')
    if snap_path:
        os.makedirs('data/snapshots', exist_ok=True)
        small = {'meta': payload['meta'],
                 'stocks': {c: {'score': v['score'], 'issues': v['issues']} for c, v in out.items()}}
        with open(snap_path, 'w', encoding='utf-8') as f:
            json.dump(small, f, ensure_ascii=False)
        print(f'[스냅샷] {snap_path}')


def main():
    # 이번 실행에서 새로 만들어진 목록만 처리한다: (이름, 목록 파일, 결과 파일, 스냅샷 경로를 만드는 함수)
    jobs = [
        ('모멘텀', LATEST, OUT, lambda m: f"data/snapshots/{m.get('analysis_date')}_{m.get('slot')}_nlp.json"),
        ('조용한 매집', ACC_LATEST, ACC_OUT, lambda m: f"data/snapshots/{m.get('analysis_date')}_2100_acc_nlp.json"),
    ]
    todo = []
    for name, src, out_path, snap_fn in jobs:
        d = load_json(src)
        if d is None:
            print(f'[{name}] {src} 없음 - 건너뜁니다')
        elif not FORCE_RUN and not is_fresh(d.get('meta', {})):
            print(f'[{name}] {src}({d.get("meta", {}).get("generated_at")})은 이번 실행에서 만든 것이 아니라 건너뜁니다 (이미 처리한 신호). 강제 실행은 FORCE_RUN=1')
        elif d.get('stocks'):
            todo.append((name, d, out_path, snap_fn))
    if not todo:
        return

    corp = None
    if DART_KEY:
        corp = load_corp_map()
        print(f'[DART] 고유번호 {"불러오기 실패" if corp is None else str(len(corp)) + "개 로드"}')
    else:
        print('[DART] DART_API_KEY 없음 - 공시 수집 생략')

    failed = False
    for name, d, out_path, snap_fn in todo:
        print(f'===== {name} 목록 분석 =====')
        out, ok = analyze(d['stocks'], corp)
        if ok == 0:
            print(f'[오류] {name}: 모든 종목의 수집이 실패했습니다. 기존 {out_path} 를 유지합니다.')
            failed = True
            continue
        meta = d.get('meta', {})
        snap = snap_fn(meta) if meta.get('analysis_date') else None
        write_result(out, meta.get('analysis_date'), corp, out_path, snap)
    if failed:
        sys.exit(1)


if __name__ == '__main__':
    main()
