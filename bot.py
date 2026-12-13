# bot.py — pip install "discord.py>=2.4" beautifulsoup4 aiohttp playwright
# playwright install
import os
import re
import json
import asyncio
import traceback
from datetime import date, datetime, time as dtime, timedelta, timezone
import aiohttp
import db
import contests
from urllib.parse import urljoin
from bs4 import BeautifulSoup
import discord
from discord.ext import tasks
from dotenv import load_dotenv

# [핵심 변경] 비동기 Playwright 임포트
from playwright.async_api import async_playwright

load_dotenv()

TOKEN = os.environ["DISCORD_TOKEN"]
ID = os.environ["ID"]
PW = os.environ["PW"]
CHECK_MIN = 10
KST = timezone(timedelta(hours=9))  # 마감일 판단은 한국 시간 기준
# 사이버캠퍼스는 Chromium을 띄우고 포털 계정으로 로그인해야 해서 비싸다. 정해진 시각에만 확인한다.
CYBER_TIMES = [dtime(13, 0, tzinfo=KST), dtime(18, 0, tzinfo=KST)]
# 한 주기가 영원히 멈추는 것을 막기 위한 상한(초). CHECK_MIN 주기보다 반드시 짧게 둔다.
CYBER_TIMEOUT_SEC = 180   # 사이버캠퍼스 크롤 1회 상한
CRAWL_TIMEOUT_SEC = 420   # 크롤 주기 전체 상한
# 이 시간 동안 한 번도 성공하지 못한 크롤 소스가 있으면 봇 소유자에게 DM으로 알린다.
# 학교 사이트 야간 점검에 울리지 않도록 크롤 주기보다 넉넉하게 둔다.
STALE_ALERT_MIN = 180
CYBER_STALE_MIN = 26 * 60   # 사이버캠퍼스는 하루 두 번만 돌므로 하루+여유
# 공모전: 하루 한 번 아침에 IT·SW·AI 공모전만 골라 소유자 DM으로 (사용자 지정 시각)
CONTEST_TIMES = [dtime(10, 0, tzinfo=KST)]
CONTEST_SRC = "공모전"
CONTEST_KEEP = 3000   # 몇 달씩 걸려 있는 공모전이 기록에서 밀려나 다시 '새 글'로 뜨지 않도록 넉넉히
CRAWL_LOOP = "크롤 주기"   # 주기 전체가 끝까지 돌았는지(행 감지용)
CYBER_SRC = "사이버캠퍼스"            # /상태용: 로그인~수집 전체의 성공 여부
CYBER_NOTICE = "사이버캠퍼스 공지"     # 알림 카테고리(본 글 기록·통계)
CYBER_REPORT = "사이버캠퍼스 과제"
CHANNEL_NAME = "공지알림"

CATEGORIES = {
    "학사공지":   "https://comai.cnu.ac.kr/computer/notice/bachelor.do",
    "일반공지":   "https://comai.cnu.ac.kr/computer/notice/notice.do",
    "취업정보":   "https://comai.cnu.ac.kr/computer/notice/job.do",
    "사업단공지": "https://comai.cnu.ac.kr/computer/notice/project.do",
}

# 사이버 캠퍼스 URL
cyber_campus_URL = "https://dcs-lcms.cnu.ac.kr/login"
todo_URL = "https://dcs-learning.cnu.ac.kr/std/todo"

# 비교과 (CNU with U+): 목록 페이지는 포털 2차 인증을 거쳐야 열려서 봇이 로그인할 수 없다.
# 대신 비로그인 메인 화면의 '신규 비교과 프로그램' 위젯과 상세 팝업은 로그인 없이 열린다.
WITH_BASE = "https://with.cnu.ac.kr"
WITH_LIST_URL = WITH_BASE + "/ptfol/imng/icmpNsbjtPgm/findIcmpNsbjtPgmList.do"
WITH_SRC = "비교과"

# 학식 (생협 모바일 식단 페이지: 날짜 하나에 식당들이 열로 나오는 표)
MENU_URL = "https://mobileadmin.cnu.ac.kr/food/index.jsp"
MENU_CACHE_SEC = 600   # 점심시간 동시 조회로 학교 서버를 두드리지 않도록 날짜별로 잠시 캐시
# 사이트 표 머리글(정식 이름) -> 디스코드에 보일 줄임말
CAFETERIAS = {"제1학생회관": "1학", "제2학생회관": "2학", "제3학생회관": "3학",
              "제4학생회관": "4학", "생활과학대학": "생과대"}


# 디스코드 클라이언트 초기화
intents = discord.Intents.default()
intents.guilds = True
client = discord.Client(intents=intents)
tree = discord.app_commands.CommandTree(client)  # 슬래시 커맨드용

# ---------- 채널 자동 확보 (기존과 동일) ----------
async def ensure_channel(guild: discord.Guild):
    cid = db.get_guild_channel(guild.id)
    if cid:
        ch = guild.get_channel(cid)
        if ch: return ch

    for ch in guild.text_channels:
        if ch.name == CHANNEL_NAME and ch.permissions_for(guild.me).send_messages:
            db.upsert_guild_channel(guild.id, ch.id)
            return ch

    try:
        ch = await guild.create_text_channel(
            CHANNEL_NAME, topic="충남대 컴퓨터인공지능학부 공지 자동 알림",
            reason="공지 봇 초기 설정"
        )
        db.upsert_guild_channel(guild.id, ch.id)
        return ch
    except discord.Forbidden:
        fallback = guild.system_channel
        if not (fallback and fallback.permissions_for(guild.me).send_messages):
            fallback = next(
                (c for c in guild.text_channels if c.permissions_for(guild.me).send_messages), None
            )
        if fallback:
            db.upsert_guild_channel(guild.id, fallback.id)
            try:
                await fallback.send(f"⚠️ `#{CHANNEL_NAME}` 채널 생성 권한이 부족합니다.")
            except discord.HTTPException: pass
        return fallback

# ---------- 크롤러 함수 모음 ----------

async def fetch(session, url):
    async with session.get(url, timeout=30, headers={'User-Agent': 'Mozilla/5.0'}) as r:
        return await r.text()

def parse_general(html, base):
    soup = BeautifulSoup(html, 'html.parser')
    items = []
    for row in soup.select('table.board-table tbody tr'):
        a = row.select_one('td.b-td-left a')
        if not a: continue
        m = re.search(r'articleNo=(\d+)', a.get('href', ''))
        if not m: continue
        items.append({
            'id': m.group(1),
            'title': a.get_text(strip=True),
            'link': urljoin(base, a['href']),
            'sticky': 'b-top-box' in (row.get('class') or []),
        })
    return items

# ---------- 마감일 추출 (제목 기반, best-effort) ----------
_DATE_RE = re.compile(r'(?:(\d{4})\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?')
# 아래 힌트가 제목에 없으면 날짜가 있어도 마감일로 보지 않는다(게시일 등 오탐 방지).
_DEADLINE_HINTS = ('까지', '마감', '신청', '접수', '기한', '모집', '~')

def _today_kst() -> date:
    return datetime.now(KST).date()

def _find_dates(text: str, today: date):
    out = []
    for m in _DATE_RE.finditer(text):
        y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            continue
        year = int(y) if y else today.year
        try:
            dt = date(year, mo, d)
        except ValueError:
            continue
        # 연도 미기재 & 이미 30일 이상 지난 날짜면 내년으로 보정
        if not y and dt < today - timedelta(days=30):
            try:
                dt = date(year + 1, mo, d)
            except ValueError:
                continue
        out.append(dt)
    return out

def extract_deadline(title: str):
    """제목에서 마감일로 추정되는 날짜를 'YYYY-MM-DD'로 반환. 없으면 None."""
    if not title or not any(kw in title for kw in _DEADLINE_HINTS):
        return None
    today = _today_kst()
    # 범위(예: 7.15~7.30)면 '~' 뒤(종료일)를 우선 본다.
    search_text = title.rsplit('~', 1)[1] if '~' in title else title
    cands = _find_dates(search_text, today)
    if not cands:
        cands = _find_dates(title, today)
    if not cands:
        return None
    return cands[-1].isoformat()  # 가장 뒤의 날짜를 마감일로 본다

# ---------- 학식 메뉴 ----------
_menu_cache = {}   # 'YYYY.MM.DD' -> (fetched_at, parsed)

def parse_menu(html):
    """식단 표를 {식당: {'menus': [{'meal','target','title','items'}], 'link': url|None}}로."""
    soup = BeautifulSoup(html, 'html.parser')
    table = soup.select_one('table.menu-tbl')
    if not table:
        return {}
    names = [th.get_text(strip=True) for th in table.select('thead th')][1:]  # 첫 칸은 '구분'
    out = {n: {'menus': [], 'link': None} for n in names}

    # 제1학생회관은 rowspan으로 모든 행을 덮는 '메뉴운영내역' 링크(외부 페이지)만 있다.
    m = re.search(r"const url = '([^']+)'", html)
    ext_link = m.group(1) if m else MENU_URL

    pending = [0] * len(names)   # 열마다 위 행의 rowspan이 아직 덮고 있는 행 수
    meal = ''
    for tr in table.select('tbody > tr'):
        tds = tr.find_all('td', recursive=False)
        if tds and 'building' in (tds[0].get('class') or []):
            meal = tds[0].get_text(strip=True)
            tds = tds[1:]
        if not tds:
            continue
        target, cells = tds[0].get_text(strip=True), iter(tds[1:])
        for i, name in enumerate(names):
            if pending[i]:
                pending[i] -= 1
                continue
            td = next(cells, None)
            if td is None:
                break
            pending[i] = int(td.get('rowspan', 1)) - 1
            if td.select_one('a[onclick*="openWindow"]'):
                out[name]['link'] = ext_link
                continue
            for li in td.select('li'):
                h3, p = li.select_one('h3'), li.select_one('p')
                items = [s for s in (p.get_text('\n', strip=True).split('\n') if p else []) if s]
                out[name]['menus'].append({
                    'meal': meal, 'target': target,
                    'title': h3.get_text(strip=True) if h3 else '',
                    'items': items,
                })
    return out

async def fetch_menu(day: date):
    key = day.strftime('%Y.%m.%d')
    now = asyncio.get_running_loop().time()
    hit = _menu_cache.get(key)
    if hit and now - hit[0] < MENU_CACHE_SEC:
        return hit[1]
    params = {'searchYmd': key, 'searchLang': 'OCL04.10', 'searchView': 'cafeteria'}
    async with aiohttp.ClientSession() as session:
        async with session.get(MENU_URL, params=params, timeout=aiohttp.ClientTimeout(total=15),
                               headers={'User-Agent': 'Mozilla/5.0'}) as r:
            r.raise_for_status()
            parsed = parse_menu(await r.text())
    # 날짜가 바뀌며 쌓이지 않게 만료된 항목은 버린다
    for k in [k for k, (t, _) in _menu_cache.items() if now - t >= MENU_CACHE_SEC]:
        del _menu_cache[k]
    _menu_cache[key] = (now, parsed)
    return parsed

class CyberAuthError(RuntimeError):
    """학교 서버가 아이디·비밀번호가 틀렸다고 답함. 계속 재시도하면 포털 계정이 잠길 수 있다."""

# 설정되면 재시작(.env 수정 후) 전까지 사이버캠퍼스 로그인을 다시 시도하지 않는다.
_cyber_auth_error = None

# 사이버 캠퍼스 Playwright 비동기 접근 및 파싱
async def fetch_and_parse_cyber_campus():
    """{CYBER_NOTICE: [...], CYBER_REPORT: [...]} — 로그인·수집 중 하나라도 실패하면 예외."""
    found = {CYBER_NOTICE: [], CYBER_REPORT: []}
    # async_playwright를 컨텍스트 매니저로 실행
    async with async_playwright() as p:
        # headless=True로 설정하여 백그라운드에서 실행 (서버 배포 시 필수)
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()
        page = await context.new_page()

        try:
            # 1. 로그인 페이지 이동
            await page.goto(cyber_campus_URL)
            # 페이지 JS가 소속 대학(CNU)과 통합로그인(포털 비밀번호) 체크를 채운 뒤에 눌러야 한다.
            await page.wait_for_function(
                "() => document.loginForm && document.loginForm.univ_no.value === 'CNU'"
                " && document.querySelector('#cnu_auth')?.checked",
                timeout=15000,
            )
            await page.fill('input[name="user_id"]', ID)
            await page.fill('input[name="user_password"]', PW)

            # 로그인은 AJAX라 클릭 직후엔 페이지가 그대로다(networkidle 대기는 즉시 끝나 버린다).
            # 성공하면 JS가 곧장 페이지를 옮겨 응답 본문이 사라지므로, 브라우저에 넘기기 전에 가로채 읽는다.
            login_res = asyncio.get_running_loop().create_future()
            async def capture(route):
                resp = await route.fetch()
                try:
                    if not login_res.done():
                        login_res.set_result(await resp.json())
                except Exception as e:
                    if not login_res.done():
                        login_res.set_exception(e)
                await route.fulfill(response=resp)
            await page.route(lambda u: '/user/apiCnuAuthLogin' in u, capture)
            await page.click('button[data-act="clickLogin"]')
            res = await asyncio.wait_for(login_res, timeout=30)
            header = res.get('header') or {}
            if str(header.get('code')) != '200':
                msg = f"로그인 거부({header.get('code')}): {header.get('msg')}"
                raise (CyberAuthError if str(header.get('code')) == '2003' else RuntimeError)(msg)
            ret = str((res.get('body') or {}).get('ret_code'))
            blocked = {"0": "개인정보 약관 동의 필요 — 브라우저로 한 번 로그인해 동의하세요",
                       "-1": "미승인 사용자", "-2": "초기 비밀번호 변경 필요"}
            if ret in blocked:
                raise RuntimeError(f"로그인 후 진행 불가: {blocked[ret]}")
            await page.wait_for_url(lambda u: '/login' not in u, timeout=20000)

            # 2. To-Do 페이지로 이동 — 학기 정보와 API 호출 함수(comm)가 이 페이지에서 준비된다
            await page.goto(todo_URL, wait_until='networkidle')
            # 세션이 안 잡혔으면 예외 없이 로그인 페이지로 돌려보내져 '할 일 없음'처럼 보인다.
            if 'login' in page.url:
                raise RuntimeError(f"로그인 실패로 보임 (도착 URL: {page.url})")
            # 3. 페이지는 학기 → 강의 → 목록 순으로 AJAX를 이어 불러서, networkidle 직후 표가 아직 빌 수 있다.
            # 화면 표를 읽지 않고 페이지가 쓰는 API 호출 함수(comm.send)를 같은 인자로 직접 부른다.
            await page.wait_for_function(
                "() => window.comm && document.querySelector('#currentYearTerm')?.getAttribute('data-val')",
                timeout=15000,
            )
            call = """([url, extra]) => new Promise((resolve, reject) => {
                const [term_year, term_cd] = document.querySelector('#currentYearTerm').getAttribute('data-val').split('/');
                comm.send(url, {term_year, term_cd, ...extra}, 'post', data => resolve(data || {}),
                          err => reject(new Error(url + ' 실패: ' + ((err && (err.msg || err.code)) || ''))));
            })"""

            # 공지사항. 화면의 '번호'(rseq)는 26, 25, …로 매기는 순번이라 고유 ID로 못 쓴다.
            notices = await page.evaluate(call, ['/board/std/notice/list', {'type': 'notice', 'limit': 20, 'offset': 0}])
            for d in notices.get('list') or []:
                found[CYBER_NOTICE].append({
                    'id': f"notice_{d.get('boarditem_no') or d.get('course_id', '') + '-' + str(d.get('rseq'))}",
                    # 디스코드 알림 제목에 과목명을 함께 표시합니다.
                    'title': f"[{d.get('course_nm') or '사이버캠퍼스'}] {d.get('boarditem_title', '')}",
                    'link': todo_URL,
                })

            # 4. '진행 가능'(P) 학습요소 중 과제(LR)
            todo = (await page.evaluate(call, ['/week/getStdTodoList', {'to_do_type': 'P'}])).get('todo_list') or []
            for d in todo:
                if d.get('module_type') != 'LR':   # LR=과제 (LV 콘텐츠, LS 자료실, LQ 퀴즈 …)
                    continue
                found[CYBER_REPORT].append({
                    'id': f"report_{d.get('item_id') or d.get('contents_id')}",
                    'title': f"[{d.get('course_nm') or '사이버캠퍼스'}] {d.get('item_title_temp', '')}",
                    'link': todo_URL,
                    'due': (d.get('info') or '')[:16],   # 'YYYY-MM-DD HH:MM'
                })

        except Exception as e:
            print(f"사이버 캠퍼스 크롤링 실패: {e}")
            raise   # 호출 쪽에서 실패로 기록한다
        finally:
            # context를 닫지 않으면 크롬 자식 프로세스가 남는다. 정리 자체가 멈출 수도 있어 상한을 둔다.
            for closer in (context.close, browser.close):
                try:
                    await asyncio.wait_for(closer(), timeout=30)
                except Exception as e:
                    print(f"playwright 정리 실패(무시): {e!r}")

    return found


# ---------- 비교과 (CNU with U+) ----------

WITH_SECTIONS = (('.left_program li.program_tag', '신규'),
                 ('.popDiv li', '인기순'), ('.endDiv li', '마감 임박순'))

def parse_with_programs(html):
    """메인 화면 비교과 위젯의 왼쪽 '신규' 카드와 오른쪽 인기순·마감 임박순 목록.
    신규 목록이 빠짐없이 최신순인지 확인할 길이 없어, 오른쪽 목록은 놓친 것을 잡는 보조로 함께 읽는다.
    id는 상세 팝업 키(세션과 무관하게 고정)다. 마감 임박순 항목엔 그 키가 없어 제목으로 대신한다."""
    soup = BeautifulSoup(html, 'html.parser')
    items, seen = [], set()
    for sel, section in WITH_SECTIONS:
        for li in soup.select(sel):
            def text(css):
                el = li.select_one(css)
                return el.get_text(' ', strip=True) if el else ''
            a = li.select_one('a[onclick]')
            m = re.search(r"nonLogin\('([0-9a-f]+)'\)", a.get('onclick', '')) if a else None
            title = text('.cprom_tit') or text('dd h2')
            if not title:
                continue
            item_id = m.group(1) if m else f"title:{title}"
            # 같은 프로그램이 여러 목록에 나오면 먼저 읽은(정보가 많은 신규 카드) 쪽만 남긴다.
            if item_id in seen or title in seen:
                continue
            seen.update((item_id, title))
            if section == '신규':
                items.append({'id': item_id, 'title': title, 'org': text('.cprom_tag'), 'section': section,
                              'apply': text('dl.date dd'), 'target': text('dl.target dd'),
                              'quota': text('dl.personnel dd')})
            else:
                applied = text('dd.application').replace('신청', '').strip()
                items.append({'id': item_id, 'title': title, 'org': text('span.online'), 'section': section,
                              'apply': ' '.join(text('dd.date').replace('접수', '').split()),
                              'target': text('.cdDiv'), 'quota': f"신청 {applied}" if applied else ''})
    return items

async def fetch_with_programs(session):
    async with session.post(WITH_BASE + "/non/htmlAdd/addDiv.do", data={'addType': '0029'}, timeout=30,
                            headers={'User-Agent': 'Mozilla/5.0', 'ajax': 'true'}) as r:
        r.raise_for_status()
        return parse_with_programs(await r.text())

async def fetch_with_detail(session, enc_id):
    """상세 팝업의 표를 {머리글: 값}으로. 교육기간처럼 회차마다 반복되는 항목은 첫 회차만 남긴다."""
    async with session.get(WITH_BASE + "/ptfol/imng/icmpNsbjtPgm/dialog/findIcmpNsbjtPgmInfo.do",
                           params={'encSddpbSeq': enc_id}, timeout=30,
                           headers={'User-Agent': 'Mozilla/5.0', 'X-Requested-With': 'XMLHttpRequest'}) as r:
        r.raise_for_status()
        soup = BeautifulSoup(await r.text(), 'html.parser')
    info = {}
    for th in soup.find_all('th'):
        td = th.find_next_sibling('td')
        key = th.get_text(strip=True)
        if td and key not in info:
            info[key] = ' '.join(td.get_text(' ', strip=True).split())
    return info

def with_embed(item, info):
    embed = discord.Embed(title=f"🎓 {item['title']}", url=WITH_LIST_URL,
                          description=info.get('프로그램 한줄 소개') or None, color=0x16A085)
    found_in = "" if item['section'] == '신규' else f" ({item['section']}에서 발견)"
    embed.set_author(name=f"새 비교과 프로그램{found_in} · {item['org']}")
    edu = info.get('교육기간')
    if edu and info.get('진행속성') not in (None, '', '1회'):
        edu += f" ({info['진행속성']})"
    # 학점·활동비·시상금·마일리지 중 0이 아닌 것만
    support = [f"{k} {v}{u}" for k, v, u in re.findall(r'(\S+) - 최대 ([\d,.]+) (\S+)', info.get('지원내용', ''))
               if v.strip('0.,')]
    for name, value in (("신청기간", info.get('신청기간') or item['apply']), ("교육기간", edu),
                        ("장소/강사", info.get('교육장소/강사')), ("대상", item['target']),
                        ("정원" if item['section'] == '신규' else "신청/정원", item['quota']),
                        ("선정", info.get('선정방법')),
                        ("인정시간", info.get('인정시간')), ("지원", ", ".join(support))):
        if value:
            embed.add_field(name=name, value=value[:1024], inline=name not in ("교육기간", "장소/강사"))
    return embed

async def _with_once(session):
    """새 비교과 프로그램을 소유자 DM으로. 사용자가 개인 DM으로 받기를 원했다(채널 공지와 분리)."""
    try:
        programs = await fetch_with_programs(session)
    except Exception as e:
        print(f"crawl fail {WITH_SRC}: {e}")
        db.record_crawl(WITH_SRC, False, repr(e))
        return
    if not programs:
        db.record_crawl(WITH_SRC, False, "프로그램 목록을 찾지 못함 (페이지 구조 변경?)")
        return
    db.record_crawl(WITH_SRC, True)
    for item in reversed(_take_new(WITH_SRC, programs)):
        # 마감 임박순(제목 id)으로 먼저 알린 프로그램이 나중에 키를 달고 나와도(또는 그 반대) 다시 알리지 않는다.
        if db.title_seen_elsewhere(WITH_SRC, item['title'], item['id']):
            continue
        info = {}   # 상세를 못 읽어도 목록 카드 정보로는 알린다
        if not item['id'].startswith('title:'):
            try:
                info = await fetch_with_detail(session, item['id'])
            except Exception as e:
                print(f"비교과 상세 조회 실패 {item['id']}: {e!r}")
        db.log_notification(WITH_SRC, item['id'], 0, await _notify_owner(embed=with_embed(item, info)))

# ---------- 메인 루프 ----------

async def _crawl_once():
    broadcasts = []      # [(category, article_no, embed), ...] — 모든 서버 알림 채널로
    
    # 1. 기존 일반 웹사이트 크롤링 (aiohttp)
    async with aiohttp.ClientSession() as session:
        for cat, url in CATEGORIES.items():
            try:
                html = await fetch(session, url)
                items = parse_general(html, url)
            except Exception as e:
                print(f"crawl fail {cat}: {e}")
                db.record_crawl(cat, False, repr(e))
                continue

            # 게시판이 비어 있을 리는 없으니, 빈 목록은 페이지 구조가 바뀐 것으로 본다.
            if not items:
                db.record_crawl(cat, False, "게시글 목록을 찾지 못함 (페이지 구조 변경?)")
                continue
            db.record_crawl(cat, True)
            
            if db.is_baseline_empty(cat):
                db.mark_seen(cat, items)
                continue

            new_ids = db.filter_new(cat, [n['id'] for n in items])
            new_items = [n for n in items if n['id'] in new_ids]

            today_str = _today_kst().isoformat()
            for n in reversed(new_items):
                tag = "📌공지" if n['sticky'] else "🆕 새 글"
                embed = discord.Embed(
                    title=n['title'], url=n['link'],
                    description=f"**[{cat}]** 게시판에 {tag}가 등록되었습니다.", color=0x0054A6
                )
                broadcasts.append((cat, n['id'], embed))

                # 제목에서 마감일을 뽑아 미래 날짜면 리마인더용으로 저장
                dl = extract_deadline(n['title'])
                if dl and dl >= today_str:
                    db.add_deadline(cat, n['id'], n['title'], n['link'], dl)

            db.mark_seen(cat, new_items)
            db.trim_old(cat, keep=500)

        await _with_once(session)

    # 2. 디스코드로 메시지 전송
    if not broadcasts:
        return

    for guild_id, channel_id in db.all_guild_channels():
        guild = client.get_guild(guild_id)
        if not guild: continue
        ch = guild.get_channel(channel_id) or await ensure_channel(guild)
        if not ch: continue

        for cat, art_no, embed in broadcasts:
            try:
                await ch.send(embed=embed)
                db.log_notification(cat, art_no, guild_id, True)
            except discord.HTTPException as e:
                print(f"send fail guild={guild_id}: {e}")
                db.log_notification(cat, art_no, guild_id, False)


@tasks.loop(minutes=CHECK_MIN)
async def crawl():
    # 한 주기에서 예외가 나도, 또 응답 없이 멈춰도(행) 루프가 다음 주기로 계속 가도록 감싼다.
    try:
        await asyncio.wait_for(_crawl_once(), timeout=CRAWL_TIMEOUT_SEC)
        db.record_crawl(CRAWL_LOOP, True)
    except asyncio.TimeoutError:
        print(f"⚠️ crawl 주기가 {CRAWL_TIMEOUT_SEC}초를 넘겨 중단했습니다. 다음 주기에 계속합니다.")
        db.record_crawl(CRAWL_LOOP, False, f"{CRAWL_TIMEOUT_SEC}초 시간 초과")
    except Exception as e:
        print(f"⚠️ crawl 주기 실패, 다음 주기에 계속합니다: {e!r}")
        traceback.print_exc()
        db.record_crawl(CRAWL_LOOP, False, repr(e))

@crawl.error
async def crawl_error(error: Exception):
    # 위 try/except를 벗어난 경로로 루프가 멈춘 경우를 대비한 안전망.
    print(f"⚠️ crawl 루프가 중단되어 재시작합니다: {error!r}")
    traceback.print_exc()
    if not crawl.is_running():
        crawl.restart()

# ---------- 사이버캠퍼스 루프 (매일 정해진 시각) ----------

def _take_new(category, items):
    """처음 본 항목만 돌려주고 기록한다. 첫 수집은 기준선으로만 저장(기존 항목 폭탄 방지).
    과제처럼 빈 목록이 흔한 곳은 첫 수집이 0건이어도 기준선을 남겨야, 이후 첫 과제를 놓치지 않는다."""
    if db.is_baseline_empty(category):
        db.mark_seen(category, [{'id': '_baseline', 'title': ''}, *items])
        return []
    new_ids = db.filter_new(category, [n['id'] for n in items])
    new_items = [n for n in items if n['id'] in new_ids]
    db.mark_seen(category, new_items)
    db.trim_old(category, keep=500)
    return new_items

async def _cyber_once():
    global _cyber_auth_error
    if _cyber_auth_error:
        db.record_crawl(CYBER_SRC, False, f"{_cyber_auth_error} (잠금 방지로 재시도 중단 — .env 수정 후 재시작)")
        return
    try:
        found = await asyncio.wait_for(fetch_and_parse_cyber_campus(), timeout=CYBER_TIMEOUT_SEC)
        db.record_crawl(CYBER_SRC, True)
    except CyberAuthError as e:
        _cyber_auth_error = str(e)
        db.record_crawl(CYBER_SRC, False, f"{e} (잠금 방지로 재시도 중단 — .env 수정 후 재시작)")
        await _notify_owner(
            f"🔒 사이버캠퍼스 로그인 실패: {e}\n포털 계정이 잠기지 않도록 재시작 전까지 로그인을 다시 시도하지 않습니다.\n"
            "서버의 `.env`에서 `ID`/`PW`를 고친 뒤 컨테이너를 다시 띄워 주세요."
        )
        return
    except asyncio.TimeoutError:
        print(f"⚠️ 사이버캠퍼스 크롤이 {CYBER_TIMEOUT_SEC}초를 넘겨 중단했습니다.")
        db.record_crawl(CYBER_SRC, False, f"{CYBER_TIMEOUT_SEC}초 시간 초과")
        return
    except Exception as e:
        db.record_crawl(CYBER_SRC, False, repr(e))
        return

    # 개인 수강 정보다. 공개 봇이라 누가 초대한 서버 채널에도 올라가면 안 되므로 소유자 DM으로만 보낸다.
    for cat in (CYBER_NOTICE, CYBER_REPORT):
        for n in reversed(_take_new(cat, found[cat])):
            if cat == CYBER_REPORT:
                desc = f"**[{cat}]** 새 과제가 열렸습니다." + (f"\n⏰ 마감 **{n['due']}**" if n.get('due') else "")
                embed = discord.Embed(title=f"📝 {n['title']}", url=n['link'], description=desc, color=0x9B59B6)
            else:
                embed = discord.Embed(title=n['title'], url=n['link'],
                                      description=f"**[{cat}]** 새 공지가 올라왔습니다.", color=0xE74C3C)
            db.log_notification(cat, n['id'], 0, await _notify_owner(embed=embed))   # guild_id 0 = 소유자 DM

@tasks.loop(time=CYBER_TIMES)
async def cyber_crawl():
    try:
        await _cyber_once()
    except Exception as e:
        print(f"⚠️ cyber_crawl 실패: {e!r}")
        traceback.print_exc()

@cyber_crawl.before_loop
async def _before_cyber_crawl():
    await client.wait_until_ready()
    # 기준선이 없으면 첫 정시 실행까지 올라온 글이 기준선에 묻혀 알림이 안 간다. 처음 한 번만 바로 잡아 둔다.
    if any(db.is_baseline_empty(c) for c in (CYBER_NOTICE, CYBER_REPORT)):
        await _cyber_once()

# ---------- 공모전 루프 (매일 아침) ----------

def contest_embed(g):
    links = " · ".join(f"[{name}]({url})" for name, url in g['links'])
    embed = discord.Embed(title=f"🏆 {g['title']}"[:256], url=g['links'][0][1], color=0xF1C40F,
                          description=f"**{g['host']}**" if g['host'] else None)
    for name, value in (("기간", g['period']), ("분야", g['fields']), ("올라온 곳", links)):
        if value:
            embed.add_field(name=name, value=value[:1024], inline=name != "올라온 곳")
    return embed

async def _contest_once():
    async with aiohttp.ClientSession() as session:
        found, errors = await contests.fetch_all(session)
    failed = "; ".join(f"{contests.SITE_NAMES[s]}: {e}" for s, e in errors.items())
    if failed:
        print(f"공모전 사이트 실패: {failed}")
    if not found:
        db.record_crawl(CONTEST_SRC, False, failed)
        return
    db.record_crawl(CONTEST_SRC, True)
    if failed:   # 일부 사이트만 실패: 나머지로 알림은 보내고 /상태에 실패 사유를 남긴다
        db.record_crawl(CONTEST_SRC, False, f"일부 사이트 실패 — {failed}")

    # 같은 사이트 안의 id만 고유하므로 사이트 이름을 붙여 기록한다.
    items = list({f"{i['site']}:{i['id']}": dict(i, id=f"{i['site']}:{i['id']}")
                  for v in found.values() for i in v}.values())
    if db.is_baseline_empty(CONTEST_SRC):
        db.mark_seen(CONTEST_SRC, [{'id': '_baseline', 'title': ''}, *items])
        return
    new_ids = db.filter_new(CONTEST_SRC, [i['id'] for i in items])
    new = [i for i in items if i['id'] in new_ids]
    # 다른 사이트에서 이미 본 공모전은 제목 비교로 거른다(기록 전에 읽어야 이번 항목끼리 섞이지 않는다).
    groups = contests.group_new([i for i in new if contests.is_it_contest(i)], db.seen_titles(CONTEST_SRC))
    db.mark_seen(CONTEST_SRC, new)
    db.trim_old(CONTEST_SRC, keep=CONTEST_KEEP)
    for g in groups:
        db.log_notification(CONTEST_SRC, g['links'][0][1], 0, await _notify_owner(embed=contest_embed(g)))

@tasks.loop(time=CONTEST_TIMES)
async def contest_crawl():
    try:
        await asyncio.wait_for(_contest_once(), timeout=CRAWL_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        db.record_crawl(CONTEST_SRC, False, f"{CRAWL_TIMEOUT_SEC}초 시간 초과")
    except Exception as e:
        print(f"⚠️ contest_crawl 실패: {e!r}")
        traceback.print_exc()
        db.record_crawl(CONTEST_SRC, False, repr(e))

@contest_crawl.before_loop
async def _before_contest_crawl():
    await client.wait_until_ready()
    # 기준선이 없으면 첫 아침 실행에서 기존 공모전이 전부 '새 글'이 되지 않고 기준선으로만 묻힌다.
    # 그 사이 올라온 것을 놓치지 않도록 처음 한 번만 바로 잡아 둔다.
    if db.is_baseline_empty(CONTEST_SRC):
        await contest_crawl()

# ---------- 이상 감지 루프 ----------

# 디스코드엔 초록불인데 크롤만 조용히 멈추는 경우(예: PID 고갈로 인한 행)를 잡기 위한 것.
# 크롤 루프와 별개 태스크라서 크롤이 멈춰도 이 루프는 돈다.
_started_at = datetime.now(timezone.utc)
_alerted = set()   # 이미 알린 소스(복구되면 빠진다)

def _monitored_sources():
    return [CRAWL_LOOP, *CATEGORIES, WITH_SRC, CYBER_SRC, CONTEST_SRC]

def _stale_limit(src):
    return CYBER_STALE_MIN if src in (CYBER_SRC, CONTEST_SRC) else STALE_ALERT_MIN

def _stale_sources(statuses):
    """소스별 기준 시간 동안 성공이 없는 소스 목록. 재시작 직후 오탐을 막으려 기동 시각도 기준에 넣는다."""
    now = datetime.now(timezone.utc)
    out = []
    for src in _monitored_sources():
        last_ok = (statuses.get(src) or {}).get("last_ok")
        since = max(_started_at, datetime.fromisoformat(last_ok)) if last_ok else _started_at
        if now - since > timedelta(minutes=_stale_limit(src)):
            out.append(src)
    return out

async def _notify_owner(text: str = None, embed: discord.Embed = None) -> bool:
    try:
        app = await client.application_info()
        owner = app.team.owner if app.team else app.owner
        await owner.send(text, embed=embed)
        return True
    except Exception as e:
        print(f"소유자 DM 실패: {e!r}")
        return False

@tasks.loop(minutes=15)
async def health_check():
    try:
        statuses = db.crawl_statuses()
        stale = set(_stale_sources(statuses))
        for src in sorted(stale - _alerted):
            err = (statuses.get(src) or {}).get("last_error") or "기록된 오류 없음"
            await _notify_owner(
                f"⚠️ **{src}** 크롤이 {_stale_limit(src) // 60}시간 넘게 한 번도 성공하지 못했습니다.\n"
                f"마지막 오류: `{err}`\n`/상태`로 전체 현황을 볼 수 있습니다."
            )
        for src in sorted(_alerted - stale):
            await _notify_owner(f"✅ **{src}** 크롤이 다시 정상입니다.")
        _alerted.clear()
        _alerted.update(stale)
    except Exception as e:
        print(f"⚠️ health_check 실패: {e!r}")
        traceback.print_exc()

@health_check.before_loop
async def _before_health_check():
    await client.wait_until_ready()

# ---------- 마감 리마인더 루프 ----------

async def _broadcast(embed: discord.Embed):
    """등록된 모든 길드 알림 채널로 임베드 전송."""
    for guild_id, channel_id in db.all_guild_channels():
        guild = client.get_guild(guild_id)
        if not guild:
            continue
        ch = guild.get_channel(channel_id) or await ensure_channel(guild)
        if not ch:
            continue
        try:
            await ch.send(embed=embed)
        except discord.HTTPException as e:
            print(f"reminder send fail guild={guild_id}: {e}")

@tasks.loop(hours=6)
async def deadline_reminder():
    try:
        today = _today_kst()
        tomorrow = today + timedelta(days=1)
        due = db.due_deadlines(today.isoformat(), tomorrow.isoformat())
        for row in due:
            dl = date.fromisoformat(row["deadline_date"])
            when = "오늘" if dl == today else "내일"
            embed = discord.Embed(
                title=f"⏰ 마감 임박: {row['title']}",
                url=row["link"],
                description=f"**[{row['category']}]** 마감이 **{when}({row['deadline_date']})**입니다.",
                color=0xF39C12,
            )
            await _broadcast(embed)
            db.mark_deadline_reminded(row["category"], row["article_no"])
        # 마감 지난 지 오래된 항목 정리(7일 이전)
        db.trim_old_deadlines((today - timedelta(days=7)).isoformat())
    except Exception as e:
        print(f"⚠️ deadline_reminder 실패: {e!r}")
        traceback.print_exc()

@deadline_reminder.before_loop
async def _before_deadline_reminder():
    await client.wait_until_ready()

# ---------- 슬래시 커맨드 ----------

@tree.command(name="상태", description="공지 크롤링이 정상적으로 돌고 있는지 봅니다.")
async def status_cmd(interaction: discord.Interaction):
    statuses = db.crawl_statuses()
    stale = set(_stale_sources(statuses))
    embed = discord.Embed(
        title="🩺 봇 상태",
        description=(f"기동 {discord.utils.format_dt(_started_at, 'R')} · 서버 {len(client.guilds)}개\n"
                     f"{STALE_ALERT_MIN // 60}시간(사이버캠퍼스·공모전은 {CYBER_STALE_MIN // 60}시간) 넘게 성공이 없으면 ⚠️로 표시합니다."
                     + "".join(f"\n{name} 다음 확인 {discord.utils.format_dt(lp.next_iteration, 'R')}"
                               for name, lp in (("사이버캠퍼스", cyber_crawl), ("공모전", contest_crawl))
                               if lp.next_iteration)),
        color=0xE67E22 if stale else 0x2ECC71,
    )
    for src in _monitored_sources():
        st = statuses.get(src) or {}
        last_ok, last_fail = st.get("last_ok"), st.get("last_fail")
        lines = [f"마지막 성공 {discord.utils.format_dt(datetime.fromisoformat(last_ok), 'R')}"
                 if last_ok else "아직 성공 기록 없음"]
        # 마지막 성공 이후에 난 실패만 보여준다(이미 복구된 옛 오류는 생략).
        if last_fail and (not last_ok or last_fail > last_ok):
            lines.append(f"실패 {discord.utils.format_dt(datetime.fromisoformat(last_fail), 'R')}: "
                         f"`{(st.get('last_error') or '')[:150]}`")
        embed.add_field(name=f"{'⚠️' if src in stale else '✅'} {src}", value="\n".join(lines), inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)

@tree.command(name="통계", description="공지 전송 통계와 감지 현황을 봅니다.")
async def stats_cmd(interaction: discord.Interaction):
    s = db.notification_stats(days=7)
    embed = discord.Embed(title="📊 공지 봇 통계", color=0x0054A6)

    if s["per_category"]:
        lines = [f"`{cat}` ✅ {ok}  ❌ {fail}" for cat, ok, fail in s["per_category"]]
        embed.add_field(name=f"최근 {s['days']}일 전송", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name=f"최근 {s['days']}일 전송", value="기록 없음", inline=False)

    embed.add_field(name="전체 누계", value=f"✅ {s['total_ok']}  ❌ {s['total_fail']}", inline=True)
    if s["last_at"]:
        embed.add_field(name="마지막 전송", value=s["last_at"][:19].replace("T", " ") + " UTC", inline=True)

    if s["seen_counts"]:
        lines = [f"`{cat}` {n}건" for cat, n in s["seen_counts"]]
        embed.add_field(name="감지·저장된 공지 수", value="\n".join(lines), inline=False)

    await interaction.response.send_message(embed=embed, ephemeral=True)

@tree.command(name="마감", description="다가오는 마감 일정을 봅니다.")
async def deadline_cmd(interaction: discord.Interaction):
    today = _today_kst()
    rows = db.upcoming_deadlines(today.isoformat(), limit=10)
    if not rows:
        await interaction.response.send_message("다가오는 마감 일정이 없습니다.", ephemeral=True)
        return
    embed = discord.Embed(title="⏰ 다가오는 마감", color=0xF39C12)
    for row in rows:
        dl = date.fromisoformat(row["deadline_date"])
        days = (dl - today).days
        d_label = "D-DAY" if days == 0 else f"D-{days}"
        embed.add_field(
            name=f"{d_label} · {row['deadline_date']}",
            value=f"[{row['title']}]({row['link']})",
            inline=False,
        )
    await interaction.response.send_message(embed=embed, ephemeral=True)

PROBE_TIMEOUT_SEC = 15
PROBE_COOLDOWN_SEC = 30   # 여러 번 눌러 학교 서버를 두드리지 않도록
_last_probe = None

def _proc_counts():
    """컨테이너 안 (전체 프로세스 수, 좀비 수). /proc가 없으면(리눅스 아님) None."""
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return None
    zombies = 0
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat") as f:
                # 형식: pid (이름) 상태 ... — 이름에 공백·괄호가 있을 수 있어 마지막 ')' 뒤를 본다
                if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                    zombies += 1
        except (OSError, IndexError):
            pass   # 그 사이 종료된 프로세스
    return len(pids), zombies

async def _probe(session, url, parse=None, params=None):
    """(성공 여부, 설명) — 지금 바로 요청해 보고 응답 시간을 잰다. DB에는 기록하지 않는다."""
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_SEC),
                               headers={'User-Agent': 'Mozilla/5.0'}) as r:
            html = await r.text()
            ms = round((loop.time() - t0) * 1000)
            if r.status != 200:
                return False, f"HTTP {r.status} · {ms}ms"
    except Exception as e:
        return False, f"접속 실패: `{e!r}`"[:200]
    if not parse:
        return True, f"{ms}ms"
    try:
        detail = parse(html)
    except Exception as e:
        return False, f"{ms}ms · 읽기 실패: `{e!r}`"[:200]
    return detail is not None, f"{ms}ms · {detail or '내용을 찾지 못함 (페이지 구조 변경?)'}"

@tree.command(name="점검", description="학교 사이트에 지금 바로 접속되는지와 봇 내부 상태를 확인합니다.")
async def probe_cmd(interaction: discord.Interaction):
    global _last_probe
    now = datetime.now(timezone.utc)
    if _last_probe and now - _last_probe < timedelta(seconds=PROBE_COOLDOWN_SEC):
        left = PROBE_COOLDOWN_SEC - int((now - _last_probe).total_seconds())
        await interaction.response.send_message(f"방금 점검했습니다. {left}초 뒤에 다시 시도해 주세요.", ephemeral=True)
        return
    _last_probe = now
    await interaction.response.defer(ephemeral=True)

    def board(html):
        n = len(parse_general(html, ""))
        return f"게시글 {n}건" if n else None

    def menu(html):
        return f"식당 {len(parse_menu(html))}곳"

    def with_list(html):
        n = len(parse_with_programs(html))
        return f"신규 프로그램 {n}건" if n else None

    targets = {cat: (url, board, None) for cat, url in CATEGORIES.items()}
    targets[WITH_SRC] = (WITH_BASE + "/non/htmlAdd/addDiv.do", with_list, {'addType': '0029'})
    targets["학식"] = (MENU_URL, menu, {'searchYmd': _today_kst().strftime('%Y.%m.%d'),
                                       'searchLang': 'OCL04.10', 'searchView': 'cafeteria'})
    # 사이버캠퍼스는 계정 잠금 위험이 있어 로그인하지 않고 로그인 페이지가 열리는지만 본다.
    targets[CYBER_SRC] = (cyber_campus_URL, None, None)
    async with aiohttp.ClientSession() as session:
        results = await asyncio.gather(*(_probe(session, url, parse, params)
                                         for url, parse, params in targets.values()))

    failed = sum(1 for ok, _ in results if not ok)
    embed = discord.Embed(
        title="🔌 실시간 점검",
        description="지금 바로 요청해 본 결과입니다. (기록된 크롤 이력은 `/상태`)",
        color=0xE74C3C if failed else 0x2ECC71,
    )
    for name, (ok, detail) in zip(targets, results):
        if name == CYBER_SRC:
            detail += " · 로그인 페이지만 확인"
            if _cyber_auth_error:
                ok, detail = False, detail + "\n⛔ 비밀번호 오류로 로그인 중단됨 (`.env` 수정 후 재시작 필요)"
        embed.add_field(name=f"{'✅' if ok else '❌'} {name}", value=detail, inline=False)

    loops = {"공지 크롤": crawl, "사이버캠퍼스": cyber_crawl, "공모전": contest_crawl,
             "마감 알림": deadline_reminder, "이상 감지": health_check}
    lines = [f"디스코드 지연 {round(client.latency * 1000)}ms",
             "루프 " + " · ".join(f"{'✅' if lp.is_running() else '❌'}{n}" for n, lp in loops.items())]
    procs = _proc_counts()
    if procs:
        total, zombies = procs
        lines.append(f"프로세스 {total}개 · 좀비 {zombies}개" + (" ⚠️" if zombies else ""))
    embed.add_field(name="🤖 봇 내부", value="\n".join(lines), inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)

# 날짜 선택지: 상대 날짜(+N일) 또는 요일(오늘 포함 가장 가까운 그 요일)
MENU_DAY_CHOICES = [("오늘", "+0"), ("내일", "+1"), ("모레", "+2")] + \
                   [(f"{w}요일", f"w{i}") for i, w in enumerate("월화수목금토")]
MEALS = ("조식", "중식", "석식")
# 끼니가 끝나는 시각(KST). 옵션 없이 부르면 아직 안 끝난 첫 끼니를 보여준다.
MEAL_ENDS = ((9, 30), (14, 0), (19, 0))

def _menu_day(choice: str, today: date) -> date:
    if choice.startswith("w"):
        return today + timedelta(days=(int(choice[1:]) - today.weekday()) % 7)
    return today + timedelta(days=int(choice))

def _upcoming_meal(now: datetime):
    """(날짜 오프셋, 끼니). 석식까지 끝났으면 내일 중식."""
    for meal, (h, m) in zip(MEALS, MEAL_ENDS):
        if (now.hour, now.minute) < (h, m):
            return 0, meal
    return 1, "중식"

@tree.command(name="학식", description="충남대 학생식당 메뉴를 봅니다. (예: /학식 2학, /학식 전체)")
@discord.app_commands.describe(식당="볼 식당 (전체 가능)", 날짜="조회할 날짜 (기본: 다음 끼니)", 끼니="특정 끼니만 보기")
@discord.app_commands.choices(
    # 식당을 첫 번째 '필수' 옵션으로 둬야 '/학식 2학'처럼 옵션 이름 없이 바로 입력된다.
    식당=[discord.app_commands.Choice(name="전체", value="전체")] +
         [discord.app_commands.Choice(name=short, value=n) for n, short in CAFETERIAS.items()],
    날짜=[discord.app_commands.Choice(name=n, value=v) for n, v in MENU_DAY_CHOICES],
    끼니=[discord.app_commands.Choice(name=m, value=m) for m in (*MEALS, "전체")],
)
async def menu_cmd(interaction: discord.Interaction,
                   식당: discord.app_commands.Choice[str],
                   날짜: discord.app_commands.Choice[str] = None,
                   끼니: discord.app_commands.Choice[str] = None):
    # 학교 서버가 느리면 3초 응답 제한을 넘기므로 먼저 defer한다. 메뉴는 채널에 공개로 올린다.
    await interaction.response.defer()
    today = _today_kst()
    auto = 날짜 is None and 끼니 is None   # 날짜·끼니를 안 고르면 다음 끼니를 자동으로
    only = None if 식당.value == "전체" else 식당.value
    if auto:
        offset, meal = _upcoming_meal(datetime.now(KST))
        day = today + timedelta(days=offset)
    else:
        day = _menu_day(날짜.value, today) if 날짜 else today
        meal = 끼니.value if 끼니 and 끼니.value != "전체" else None
    try:
        menu = await fetch_menu(day)
    except Exception as e:
        print(f"학식 조회 실패: {e!r}")
        await interaction.followup.send("학식 정보를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.")
        return

    def pick(info, meal):
        return [m for m in info['menus'] if not meal or m['meal'] == meal]

    targets = {n: info for n, info in menu.items() if not only or n == only}
    # 자동으로 고른 끼니를 운영하는 곳이 없으면(예: 석식) 그날 전체를 보여준다.
    if auto and not any(pick(info, meal) for info in targets.values()):
        meal = None

    weekday = "월화수목금토일"[day.weekday()]
    title = " ".join(filter(None, ("🍚", f"{day.isoformat()}({weekday})", meal, "학식")))
    embed = discord.Embed(title=title, url=MENU_URL, color=0x27AE60)
    for name, info in targets.items():
        menus = pick(info, meal)
        if menus:
            blocks = [
                f"**{m['meal']}·{m['target']}** {m['title']}\n" + " · ".join(m['items'])
                for m in menus
            ]
            value = "\n".join(blocks)
            if len(value) > 1024:   # 임베드 필드 값 상한
                value = value[:1023] + "…"
        elif info['link']:
            value = f"[메뉴운영내역 보기]({info['link']})"
        else:
            continue
        embed.add_field(name=CAFETERIAS.get(name, name), value=value, inline=False)

    # 제1학생회관 링크는 날짜와 무관하게 항상 있으므로, 실제 메뉴가 있었는지로 판단한다.
    if not any(pick(info, meal) for info in targets.values()):
        where = f"{식당.name}은(는) " if only else ""
        embed.description = f"{where}운영하지 않거나 식단이 아직 등록되지 않았습니다."
    if auto and meal:
        embed.set_footer(text="지금 시각 기준 다음 끼니만 표시 · 끼니:전체로 모두 보기")
    await interaction.followup.send(embed=embed)

# ---------- 이벤트 ----------

@client.event
async def on_ready():
    db.init()
    print(f"✅ Logged in as {client.user}  | servers: {len(client.guilds)}")
    for g in client.guilds:
        await ensure_channel(g)
    try:
        synced = await tree.sync()
        print(f"🔧 슬래시 커맨드 {len(synced)}개 동기화 완료")
    except Exception as e:
        print(f"슬래시 커맨드 동기화 실패: {e!r}")
    if not crawl.is_running():
        crawl.start()
    if not deadline_reminder.is_running():
        deadline_reminder.start()
    if not health_check.is_running():
        health_check.start()
    if not cyber_crawl.is_running():
        cyber_crawl.start()
    if not contest_crawl.is_running():
        contest_crawl.start()

@client.event
async def on_guild_join(guild: discord.Guild):
    ch = await ensure_channel(guild)
    if ch:
        welcome_embed = discord.Embed(
            title="🤖 공지 알림 봇이 추가되었습니다!",
            description=f"앞으로 학부 공지를 이 채널로 전달해 드릴게요.\n자동으로 {CHECK_MIN}분마다 업데이트됩니다.",
            color=0x2ECC71
        )
        await ch.send(embed=welcome_embed)

client.run(TOKEN)