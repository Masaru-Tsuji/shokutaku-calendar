"""彦根市のごみ収集カレンダーを読み取り、gomi.json に保存する（GitHub Actions から定期的に実行）。

1. 市の「ごみ収集日程」ページの表から、全学区の曜日と週を読む
2. 学区別カレンダーPDFの色つきマスから、1日ごとの収集を読む（年末年始・祝日の変更を含む）
3. 1と2を突き合わせ、食い違いが多いときは読み間違いとみなして保存しない
"""
import calendar, datetime as dt, html, io, json, re, sys, urllib.parse, urllib.request
import numpy as np
from PIL import Image

PAGE = 'https://www.city.hikone.lg.jp/kakuka/seiso/gomibunbetu/18945.html'
INDEX = 'https://www.city.hikone.lg.jp/kakuka/seiso/gomibunbetu/index.html'
OUT = 'gomi.json'
# 学区の一部だけ日程が違う地域：（アプリでの名前, PDFのリンク名にある言葉, 種類ごとに同じ曜日の学区）
PARTS = [('城東（下後三条町の一部）', '下後三条町', dict.fromkeys('bpcgu', '金城')),
         ('城南（レインボータウン・コモンライフ・メイタウン南彦根）', 'レインボータウン', dict.fromkeys('bpcgu', '旭森')),
         ('城南（小泉町1-3〜1-34）', '小泉町', dict(b='旭森', p='旭森', u='旭森', c='城南', g='城南'))]
WD = '日月火水木金土'
KINDS = 'bpcgu'  # 燃やす・プラ・缶・びん・埋立


# ---- PDFの画像から1日ごとの収集を読む ----
def masks(img):
    a = np.asarray(img.convert('RGB'))
    hsv = np.asarray(img.convert('HSV')).astype(np.float32)
    h, s, v = hsv[..., 0] * 360 / 255, hsv[..., 1] / 255, hsv[..., 2] / 255
    return {
        'head': (h > 70) & (h < 125) & (s > .2) & (v > .55),            # 曜日の行（黄緑）
        'b': (h > 48) & (h < 68) & (s > .55) & (v > .75),               # 黄
        'p': (h > 185) & (h < 212) & (s > .45) & (v > .75),             # 水色
        'c': (h > 5) & (h < 30) & (s > .35) & (s < .75) & (v > .8),     # オレンジ
        'g': (h > 250) & (h < 290) & (s > .1) & (s < .5) & (v > .6),    # 紫
        'u': (s < .06) & (v > .62) & (v < .80),                         # 濃い灰
        'dark': a.max(2) < 150,
    }


def runs(on, gap):
    out, start, last = [], None, None
    for i in np.flatnonzero(on):
        if start is None: start = i
        elif i - last > gap: out.append((start, last + 1)); start = i
        last = i
    if start is not None: out.append((start, last + 1))
    return out


def find_heads(m, W):
    """曜日の行（黄緑の帯）を探し、(左端, 右端, 下端) を返す"""
    head, found = m['head'], []
    for y0, y1 in runs(head.sum(1) > W * .15, 2):
        if not W * .004 < y1 - y0 < W * .02: continue  # 点線や大きな色面を除く
        for x0, x1 in runs(head[y0:y1].mean(0) > .3, W * .006):
            if W * .10 < x1 - x0 < W * .14: found.append((int(x0), int(x1), int(y1)))
    return sorted(found, key=lambda t: (round(t[2] / (W * .03)), t[0]))


def find_months(m, W):
    """12個の表を、4月〜翌3月の順に並べる"""
    found = find_heads(m, W)
    left, right = [f for f in found if f[0] < W / 2], [f for f in found if f[0] >= W / 2]
    if len(left) != 6 or len(right) != 6: raise ValueError('月の表が12個見つかりません（%d個）' % len(found))
    return left + right


def table_bottom(m, x0, x1, y, W):
    """表の左右の縦線がどこまで続くかで、下端を決める"""
    pad, ends = max(3, W // 600), []
    for x in (x0, x1):
        on = m['dark'][y:int(y + W * .17), max(0, x - pad):x + pad].any(1)
        ends.append(y + runs(on, max(3, W // 500))[0][1])
    if abs(ends[0] - ends[1]) > W * .006 or not W * .10 < ends[0] - y < W * .15: raise ValueError('表の下端が見つかりません')
    return min(ends)


def read_month(m, box, W, y, mo):
    x0, x1, top = box
    first, n = (calendar.monthrange(y, mo)[0] + 1) % 7, calendar.monthrange(y, mo)[1]
    weeks, days = -(-(first + n) // 7), {}
    cw, ch = (x1 - x0) / 7, (table_bottom(m, x0, x1, top, W) - top) / weeks
    for d in range(1, n + 1):
        r, c = divmod(first + d - 1, 7)
        ys = slice(round(top + r * ch + ch * .06), round(top + (r + 1) * ch - ch * .03))
        xs = slice(round(x0 + c * cw + cw * .08), round(x0 + (c + 1) * cw - cw * .08))
        got = ''.join(t for t in KINDS if m[t][ys, xs].mean() > (.035 if t == 'u' else .05))
        if got: days['%d-%02d-%02d' % (y, mo, d)] = got
    return days


def read_calendar(img, year):
    if img.width > 5200: img = img.resize((5200, round(img.height * 5200 / img.width)), Image.BOX)
    m, days = masks(img), {}
    for k, box in enumerate(find_months(m, img.width)):
        days.update(read_month(m, box, img.width, year + (k >= 9), (k + 3) % 12 + 1))
    return days


# ---- 市のページ ----
def get(url):
    q = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (household garbage calendar; checks twice a week)'})
    with urllib.request.urlopen(q, timeout=60) as r: return r.read()


def parse_page(src):
    text = lambda s: re.sub(r'\s+', '', html.unescape(re.sub(r'<[^>]+>', '', s)))
    title = re.search(r'<h1.*?</h1>', src, re.S)
    y = re.search(r'令和(\d+)年度', text(title.group(0)) if title else text(src).translate(str.maketrans('０１２３４５６７８９', '0123456789')))
    if not y: raise ValueError('年度が読み取れません')
    rule = lambda t: {'days': sorted(WD.index(c) for c in re.findall('([日月火水木金土])曜', t)), 'weeks': sorted(map(int, re.findall(r'第(\d)', t)))}
    rules = {}
    for row in re.findall(r'<tr.*?</tr>', src, re.S):
        cells = [text(c) for c in re.findall(r'<t[dh].*?</t[dh]>', row, re.S)]
        if len(cells) != 6 or '曜' not in cells[1]: continue
        b, u, p, c, g = map(rule, cells[1:])  # 表の列順：燃やす・埋立・プラ・缶・びん
        rules[re.match('[^(（]*', cells[0]).group(0)] = dict(b=b, p=p, c=c, g=g, u=u)
    if len(rules) < 10 or any(not t['days'] for r in rules.values() for t in r.values()): raise ValueError('曜日の表の形が変わっています')
    links = [(h, text(t)) for h, t in re.findall(r'<a[^>]+href="([^"]+\.pdf)"[^>]*>(.*?)</a>', src, re.S | re.I)]
    out = {}
    for name, r in rules.items():
        short = re.sub('(?<=稲枝)[東西北]', '', name)
        out[name] = (r, next((h for h, t in links if short in t and '一部' not in t), None))
    for name, word, same in PARTS:
        if all(a in rules for a in same.values()):
            out[name] = ({t: rules[a][t] for t, a in same.items()}, next((h for h, t in links if word in t), None))
    return 2018 + int(y.group(1)), out


def expected(rules, year):
    out, d = {}, dt.date(year, 4, 1)
    while d < dt.date(year + 1, 4, 1):
        wd, nth = (d.weekday() + 1) % 7, (d.day + 6) // 7
        k = ''.join(t for t in KINDS if wd in rules[t]['days'] and (not rules[t]['weeks'] or nth in rules[t]['weeks']))
        if k: out[d.isoformat()] = k
        d += dt.timedelta(1)
    return out


def check(days, rules, year):
    """読み取り結果が曜日の表とおおむね一致するか。違う日の一覧を返す"""
    exp = expected(rules, year)
    diff = [d for d in sorted(set(exp) | set(days)) if exp.get(d, '') != days.get(d, '')]
    if len(diff) > 20: raise ValueError('カレンダーと曜日の表が合いません（%d日）' % len(diff))
    return diff


def pdf_image(data):
    import pymupdf
    page = pymupdf.open(stream=data, filetype='pdf')[0]
    z = 5200 / page.rect.width
    x = page.get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False)
    return Image.open(io.BytesIO(x.tobytes('png')))


def find_pages():
    """いつものページに加え、新年度のページが別に作られていればそれも見る"""
    urls = [PAGE]
    try:
        for h, t in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', get(INDEX).decode('utf-8', 'replace'), re.S):
            t = re.sub(r'<[^>]+>|\s', '', t)
            if re.search(r'令和.+年度.*ごみ収集日程', t) and '外国語' not in t: urls.append(urllib.parse.urljoin(INDEX, h))
    except Exception as e: print('一覧ページは読めませんでした:', e)
    return list(dict.fromkeys(urls))


def main():
    try: data = json.load(open(OUT, encoding='utf-8'))
    except FileNotFoundError: data = {}
    years, problems, ok = data.get('years', {}), [], 0
    for url in find_pages():
        try:
            year, areas = parse_page(get(url).decode('utf-8', 'replace'))
        except Exception as e:
            problems.append('%s を読めませんでした（%s）' % (url, e))
            continue
        ok, old = ok + 1, years.get(str(year), {}).get('sets', {})
        new = {'page': url, 'areas': {}, 'sets': {}}
        for name, (rules, pdf) in areas.items():
            sid = re.sub(r'.*/|\.pdf$', '', pdf) if pdf else name
            new['areas'][name] = sid
            if sid in new['sets']: continue
            entry = {'rules': rules}
            try:
                if not pdf: raise ValueError('カレンダーPDFが見つかりません')
                days = read_calendar(pdf_image(get(urllib.parse.urljoin(url, pdf))), year)
                entry.update(changed=check(days, rules, year), days=days)
            except Exception as e:
                problems.append('令和%d年度 %s：カレンダーPDFを読めませんでした（%s）' % (year - 2018, name, e))
                if old.get(sid, {}).get('days'): entry = old[sid]  # 前に読めたものを残す
            new['sets'][sid] = entry
            print('令和%d年度' % (year - 2018), name, 'いつもと違う日:', entry.get('changed', 'PDF未読'))
        years[str(year)] = new
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
    if today >= dt.date(today.year, 3, 15) and today.month < 5 and str(today.year) not in years:
        problems.append('%d年4月からの収集日が、まだ市のページに見つかりません' % today.year)
    if ok:
        data = {'checked': today.isoformat(), 'years': {k: years[k] for k in sorted(years)[-2:]}}
        json.dump(data, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    if problems: print('\n'.join(problems)); sys.exit(1)


if __name__ == '__main__': main()
