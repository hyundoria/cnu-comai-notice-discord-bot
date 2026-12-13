"""공모전 사이트 크롤링 — IT·SW·AI 개발 공모전만 골라 사이트 간 중복을 묶는다.

사이트마다 목록을 내려주는 방식이 달라 파서가 각각 있다.
- 위비티·씽유: 서버가 그린 HTML 표
- 링커리어: Next.js __NEXT_DATA__ 안의 Apollo 캐시
- 요즘것들: Next.js RSC 스트림(self.__next_f.push) 안의 JSON
- 올콘: 목록을 별도 AJAX(JSON)로 받아 그린다
"""
import asyncio
import json
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0 Safari/537.36')

WEVITY_URLS = [f"https://www.wevity.com/?c=find&s=1&gub=1&cidx={c}" for c in (20, 21, 22)]  # 웹/모바일/IT, 게임/SW, 과학/공학
LINKAREER_URL = ("https://linkareer.com/list/contest?filterBy_categoryIDs=35&filterType=CATEGORY"
                 "&orderBy_direction=DESC&orderBy_field=CREATED_AT&page=1")
ALLFORYOUNG_URLS = [f"https://www.allforyoung.com/posts/contest?tags={t}" for t in (34, 28)]  # 과학/공학, IT/AI/데이터
THINKYOU_URL = "https://thinkyou.co.kr/contest/?serfield=5"   # IT/SW 분야
ALLCON_URL = "https://www.all-con.co.kr/page/ajax.contest_list.php"
ALLCON_SUBCATES = ('29', '30', '31')   # 과학·공학·개발

SITE_NAMES = {"wevity": "위비티", "linkareer": "링커리어", "allforyoung": "요즘것들",
              "thinkyou": "씽유", "allcon": "올콘"}


# ---------- 사이트별 파서: [{site, id, title, host, period, fields, link}, ...] ----------

def parse_wevity(html, base):
    soup = BeautifulSoup(html, 'html.parser')
    items = []
    for li in soup.select('ul.list li'):
        a = li.select_one('.tit a')
        m = re.search(r'ix=(\d+)', a.get('href', '')) if a else None
        if not m:
            continue   # 머리글 행
        for badge in a.select('span.stat'):   # SPECIAL·IDEA 같은 배지
            badge.decompose()
        sub = li.select_one('.sub-tit')
        day = li.select_one('.day')
        items.append({
            'site': 'wevity', 'id': m.group(1), 'title': a.get_text(' ', strip=True),
            'host': li.select_one('.organ').get_text(strip=True) if li.select_one('.organ') else '',
            'period': ' '.join(day.get_text(' ', strip=True).split()) if day else '',
            'fields': sub.get_text(strip=True).replace('분야 :', '').strip() if sub else '',
            'link': f"https://www.wevity.com/?c=find&s=1&gub=1&gbn=view&ix={m.group(1)}",
        })
    return items

def parse_linkareer(html):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return []
    state = json.loads(m.group(1))['props']['pageProps'].get('__APOLLO_STATE__', {})
    items = []
    for key, v in state.items():
        if not key.startswith('Activity:') or not v.get('title'):
            continue
        close = v.get('recruitCloseAt')
        items.append({
            'site': 'linkareer', 'id': str(v['id']), 'title': v['title'],
            'host': v.get('organizationName') or '',
            'period': _ms_to_date(close) + ' 마감' if close else '', 'fields': '',
            'link': f"https://linkareer.com/activity/{v['id']}",
        })
    return items

def parse_allforyoung(html):
    chunks = []
    for m in re.finditer(r'self\.__next_f\.push\((\[.*?\])\)</script>', html, re.S):
        part = json.loads(m.group(1))
        if part and part[0] == 1:
            chunks.append(part[1])
    blob = ''.join(chunks)
    dec = json.JSONDecoder()
    items = []
    # type "ad"는 태그와 무관하게 끼는 광고라 건너뛴다.
    for m in re.finditer(r'\{"type":"post","data":\{"id":', blob):
        obj, _ = dec.raw_decode(blob, m.start())
        d = obj['data']
        if d.get('is_expired'):
            continue
        items.append({
            'site': 'allforyoung', 'id': str(d['id']), 'title': d['title'],
            'host': d.get('organization') or '', 'period': d.get('dday') or '',
            'fields': ', '.join(t['name'] for t in d.get('tags', [])),
            'link': f"https://www.allforyoung.com/posts/{d['id']}",
        })
    return items

def parse_thinkyou(html):
    soup = BeautifulSoup(html, 'html.parser')
    items = []
    for row in soup.select('div.table div.tr'):
        a = row.select_one('.title a')
        m = re.match(r'/contest/(\d+)/', a.get('href', '')) if a else None
        if not m:
            continue
        host = row.select_one('.title dd')
        etc = row.select_one('.etc')
        items.append({
            'site': 'thinkyou', 'id': m.group(1), 'title': a.select_one('h3').get_text(' ', strip=True),
            'host': host.get_text(strip=True).replace('주최 :', '').strip() if host else '',
            'period': etc.get_text(strip=True) if etc else '', 'fields': '',
            'link': f"https://thinkyou.co.kr/contest/{m.group(1)}/",
        })
    return items

def parse_allcon(data):
    items = []
    for r in data.get('rows', []):
        if not r.get('cl_srl'):
            continue
        text = lambda k: BeautifulSoup(r.get(k) or '', 'html.parser').get_text(', ', strip=True)
        items.append({
            'site': 'allcon', 'id': str(r['cl_srl']),
            # 사이트가 긴 제목을 '…'로 자른다. 중복 판정은 앞부분 포함 관계로 한다.
            'title': BeautifulSoup(r.get('cl_title') or '', 'html.parser').get_text(' ', strip=True),
            'host': r.get('cl_host') or '', 'period': r.get('cl_date') or '', 'fields': text('cl_cate'),
            'link': f"https://www.all-con.co.kr/view/contest/{r['cl_srl']}",
        })
    return items

def _ms_to_date(ms):
    from datetime import datetime, timedelta, timezone
    return datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=9))).strftime('%Y-%m-%d')


# ---------- 수집 ----------

async def _get(session, url, **kw):
    async with session.get(url, timeout=30, headers={'User-Agent': UA}, **kw) as r:
        r.raise_for_status()
        return await r.text()

async def _fetch_site(session, site):
    if site == 'wevity':
        pages = await asyncio.gather(*(_get(session, u) for u in WEVITY_URLS))
        return [i for html, u in zip(pages, WEVITY_URLS) for i in parse_wevity(html, u)]
    if site == 'linkareer':
        return parse_linkareer(await _get(session, LINKAREER_URL))
    if site == 'allforyoung':
        pages = await asyncio.gather(*(_get(session, u) for u in ALLFORYOUNG_URLS))
        return [i for html in pages for i in parse_allforyoung(html)]
    if site == 'thinkyou':
        return parse_thinkyou(await _get(session, THINKYOU_URL))
    if site == 'allcon':
        form = [('page', '1'), ('ct[]', '5'), *(('sc[]', s) for s in ALLCON_SUBCATES),
                ('sortname', 'cl_order'), ('sortorder', 'asc'), ('rows', '30'), ('t', '1')]
        async with session.post(ALLCON_URL, data=form, timeout=30,
                                headers={'User-Agent': UA, 'X-Requested-With': 'XMLHttpRequest'}) as r:
            r.raise_for_status()
            return parse_allcon(json.loads(await r.text()))
    raise ValueError(site)

async def fetch_all(session):
    """(사이트별 결과 {site: [items]}, 사이트별 오류 {site: 메시지}). 한 사이트가 실패해도 나머지는 쓴다.
    목록이 비어 있으면 페이지 구조가 바뀐 것으로 보고 오류로 친다."""
    sites = list(SITE_NAMES)
    results = await asyncio.gather(*(_fetch_site(session, s) for s in sites), return_exceptions=True)
    found, errors = {}, {}
    for site, res in zip(sites, results):
        if isinstance(res, Exception):
            errors[site] = repr(res)[:200]
        elif not res:
            errors[site] = "목록을 찾지 못함 (페이지 구조 변경?)"
        else:
            found[site] = res
    return found, errors


# ---------- 분야 필터 ----------

# 사용자 요청: 영상 제작·논문/학술·문학 공모전은 빼고 IT·SW·AI 개발 쪽만.
EXCLUDE = ('영상', '숏폼', '쇼츠', 'ucc', '유튜브', '뮤직비디오', '사진', '영화', 'film', 'video',
           '논문', '학술', '리포트', '문학', '소설', '수필', '에세이', '수기', '신춘문예', '극본',
           '시나리오', '동화', '백일장', '글짓기', '웹툰', '웹소설',
           # 개발과 거리가 먼 게임·예술 쪽
           '보드게임', 'e-스포츠', 'e스포츠', '이스포츠', '음악', 'music', '서포터즈', '디지털아트',
           # AI로 만든 콘텐츠·부업 상품 공모(개발이 아님)
           '콘텐츠', '부업',
           # 공모전이 아닌 교육과정·이벤트
           '과정', '교육', '교육생', '수강생', '국비', 'kdt', '이벤트', 'event', '베타테스터', '발표회')
INCLUDE = ('ai', '인공지능', 'sw', '소프트웨어', '개발', '해커톤', '프로그래밍', '코딩', '알고리즘',
           '데이터', 'it', 'ict', '앱', '웹', '보안', '해킹', 'ctf', '블록체인', '클라우드', '로봇', '로보틱스',
           '드론', '자율주행', '메타버스', '게임잼', '머신러닝', '딥러닝', '컴퓨터', '에이전트', '오픈소스',
           'llm', 'gpt', 'hackathon', 'software', 'robot', 'robotics', 'agent', 'data', 'coding')

def _has_word(text, words):
    """영문 약어(ai, it, sw…)는 'paint'·'swim' 같은 단어 안에서 잡히지 않게 단어 경계로 본다."""
    for w in words:
        if w.isascii():
            if re.search(rf'(?<![a-z]){re.escape(w)}(?![a-z])', text):
                return True
        elif w in text:
            return True
    return False

def is_it_contest(item):
    """제목으로만 판단한다. 사이트 분야 꼬리표(예: 웹/모바일/IT)는 보드게임·창업 IR까지 붙어 있어 믿지 않는다."""
    title = item['title'].lower()
    if re.search(r'D\+\d', item.get('period', '')):   # 위비티는 마감된 공모전(D+4 마감)도 목록에 남긴다
        return False
    return not _has_word(title, EXCLUDE) and _has_word(title, INCLUDE)


# ---------- 사이트 간 중복 ----------

_BRACKETS = re.compile(r'\[[^\]]*\]|\([^)]*\)|【[^】]*】|<[^>]*>')
_NOISE = re.compile(r'참가자|참가팀|참여자|모집|공고|개최|안내|공모전|공모|경진대회|대회|챌린지|제\s*\d+\s*회|\d+\s*기')

def norm_title(title):
    """비교용 제목: 괄호 속 홍보 문구·흔한 접미어·기호·공백을 걷어낸 소문자 문자열."""
    t = title.lower().replace('…', '')
    t = _BRACKETS.sub(' ', t)
    t = _NOISE.sub(' ', t)
    return re.sub(r'[^0-9a-z가-힣]', '', t)

def _bigrams(s):
    return {s[i:i + 2] for i in range(len(s) - 1)}

def same_contest(a, b):
    """두 비교용 제목이 같은 공모전인지. 사이트마다 주최명을 앞에 붙이거나 꼬리를 자르므로
    한쪽이 다른 쪽에 통째로 들어 있으면 같다고 보고, 아니면 글자쌍 유사도로 본다."""
    if not a or not b:
        return False
    short, long_ = sorted((a, b), key=len)
    if len(short) >= 8 and short in long_:
        return True
    x, y = _bigrams(a), _bigrams(b)
    return bool(x and y) and 2 * len(x & y) / (len(x) + len(y)) >= 0.8

def group_new(new_items, known_titles):
    """새 항목 중 이미 아는 공모전(다른 사이트로 본 것 포함)을 빼고, 이번에 여러 사이트에 함께 뜬 것은 하나로 묶는다.
    반환: [{'title', 'host', 'period', 'fields', 'links': [(사이트이름, url), ...]}]"""
    known = [norm_title(t) for t in known_titles]
    groups = []
    for it in new_items:
        n = norm_title(it['title'])
        if any(same_contest(n, k) for k in known):
            continue
        for g in groups:
            if same_contest(n, g['norm']):
                if it['site'] not in {s for s, _ in g['sites']}:
                    g['sites'].append((it['site'], it['link']))
                # 잘린 제목('…')보다 온전한 쪽, 정보가 더 있는 쪽을 대표로
                if len(it['title']) > len(g['title']) and '…' not in it['title']:
                    g['title'] = it['title']
                for k in ('host', 'period', 'fields'):
                    g[k] = g[k] or it.get(k, '')
                break
        else:
            groups.append({'norm': n, 'title': it['title'], 'host': it['host'], 'period': it['period'],
                           'fields': it.get('fields', ''), 'sites': [(it['site'], it['link'])]})
    return [{**g, 'links': [(SITE_NAMES[s], u) for s, u in g['sites']]} for g in groups]
