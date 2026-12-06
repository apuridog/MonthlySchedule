import csv
import io
import re
import urllib.request
from collections import Counter
from datetime import date, datetime, time as dtime
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

try:
    import jpholiday
except ImportError:  # 祝日ライブラリが無くても動くようにする
    jpholiday = None

# ===== 設定 =====
WEEKDAYS = "月火水木金土日"
DATE_RE = re.compile(r'(\d{1,2})\s*/\s*(\d{1,2})\s*[（(]\s*([月火水木金土日祝・]+)\s*[）)]')
TIME_RE = re.compile(r'\d{1,2}:\d{2}\s*(?:[~〜～\-ー,，]+\s*\d{1,2}:\d{2})?')
CATEGORY_WORDS = ["クラブチーム", "スクール", "出張", "MTG", "会議"]
SKIP_CATEGORIES = ["出張", "MTG", "会議"]          # チームのスケジュールには出さない
CANCEL_WORDS = ["キャンセル", "中止"]              # 「中止」として出力する
CANCEL_EXACT = ["無", "無し", "なし", "ナシ"]       # もともと予定なし → 出さない
CHECK_WORDS = ["仮", "時間確認", "未定", "要確認", "連絡待ち"]  # 出すけど要確認
DEFAULT_STRIP = "TAT, キヅバス, フォースクラブ"
DEFAULT_TAB = "T's Factory練習スケジュール({年度})"
CLASS_COLS = ["U10", "U12/15", "ステップアップ", "エリート"]

HANKAKU_DIGITS = str.maketrans('０１２３４５６７８９／：', '0123456789/:')


def now_jst():
    return datetime.now(ZoneInfo("Asia/Tokyo"))


# ===== 解析 =====
def find_dates(text):
    """テキスト内の日付を [(月, 日, 曜日表記), ...] で返す"""
    text = (text or "").translate(HANKAKU_DIGITS)
    return [(int(m.group(1)), int(m.group(2)), m.group(3)) for m in DATE_RE.finditer(text)]


def format_date(dates):
    parts = [f"{m}/{d}（{w}）" for m, d, w in dates]
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]}〜{parts[-1]}"


def classify(*texts):
    """タイトルなどからクラスを判定（U 12 や U10.12 のような書き方にも対応）"""
    t = " ".join(x or "" for x in texts).translate(HANKAKU_DIGITS).upper()
    t = re.sub(r'U\s+(?=\d)', 'U', t)
    nums = set()
    for m in re.finditer(r'U(\d{2}(?:\s*[.,，、・/／]\s*\d{2})*)', t):
        nums.update(re.findall(r'\d{2}', m.group(1)))
    return {
        "U10": "10" in nums,
        "U12/15": bool(nums & {"12", "13", "14", "15"}),
        "ステップアップ": "ステップアップ" in t,
        "エリート": "エリート" in t,
    }


def judge_status(status_text):
    """状態欄から (出力するか, 要確認か, 中止か) を返す"""
    s = (status_text or "").strip()
    if not s:
        return True, False, False
    if s in CANCEL_EXACT:
        return False, False, False
    if any(w in s for w in CANCEL_WORDS):
        return True, s.startswith("要"), True   # 「要キャンセル」はまだ連絡前なので要確認
    if any(w in s for w in CHECK_WORDS):
        return True, True, False
    return True, False, False


def cancel_reason(status_text):
    """状態欄から、保護者向けの中止理由を作る（内部向けの書き方はそのまま出さない）"""
    s = status_text or ""
    if "台風" in s:
        return "台風の影響により"
    if any(w in s for w in ["雨", "雪", "天候", "天気", "警報"]):
        return "天候不良のため"
    if any(w in s for w in ["施設", "体育館", "会場"]):
        return "施設の都合により"
    return ""


def strip_location(loc, strip_words):
    loc = loc or ""
    for w in strip_words:
        loc = re.sub(r'[（(]\s*' + re.escape(w) + r'\s*[）)]', '', loc)
    return loc.strip()


def make_event(dates, category, status, title, location, time_str, memo, strip_words):
    output, check, cancelled = judge_status(status)
    classes = classify(title)
    title = re.sub(r'U\s+(?=\d)', 'U', (title or "").strip())  # 「U 12」→「U12」
    time_str = re.sub(r'\s*\n\s*', ' / ', (time_str or "").strip()).replace('　', ' ')
    time_str = re.sub(r'(?<=\d)\s+|\s+(?=\d)', '', time_str)
    location = strip_location(location, strip_words)
    notes = []
    if status:
        notes.append(status)
    if memo:
        notes.append(memo)
    if output and cancelled:
        if not any(classes.values()):
            notes.append("⚠️振り分け先なし")
        if check:
            notes.append("⚠️要確認")
    elif output:
        if not any(classes.values()):
            notes.append("⚠️振り分け先なし")
        if not time_str:
            notes.append("⚠️時間なし")
        elif not TIME_RE.search(time_str):
            notes.append("⚠️時間があいまい")
        if not location and not classes["ステップアップ"]:
            notes.append("⚠️場所なし")
        if "仮" in location or "仮" in title:
            check = True
        if check:
            notes.append("⚠️要確認")
    return {
        "出力": output,
        "中止": cancelled,
        "中止理由": cancel_reason(status) if cancelled else "",
        "日付": format_date(dates),
        "タイトル": title,
        "場所": location,
        "時間": time_str,
        **classes,
        "区分": category,
        "メモ": " / ".join(dict.fromkeys(n for n in notes if n)),
        "_dates": dates,
    }


def parse_sheet_rows(text, strip_words):
    """スプレッドシートからコピーした（タブ区切りの）テキストを解析"""
    return parse_rows(csv.reader(io.StringIO(text), delimiter="\t"), strip_words)


def sheet_id_from_url(url):
    m = re.search(r'/spreadsheets/d/([A-Za-z0-9_-]+)', url or "")
    return m.group(1) if m else None


def fiscal_year(year, month):
    """4月始まりの年度（2027年1月 → 2026年度）"""
    return year if month >= 4 else year - 1


def cell_text(v):
    if v is None:
        return ""
    if isinstance(v, datetime):
        if (v.hour, v.minute) != (0, 0) and v.year < 1901:
            return f"{v.hour}:{v.minute:02d}"
        return f"{v.month}/{v.day}"
    if isinstance(v, dtime):
        return f"{v.hour}:{v.minute:02d}"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


@st.cache_data(ttl=60, show_spinner=False)
def fetch_workbook(sheet_id):
    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as res:
        body = res.read()
    if not body.startswith(b"PK"):
        raise PermissionError("スプレッドシートが「リンクを知っている全員」に共有されていないため読み込めません。")
    return body


@st.cache_data(ttl=60, show_spinner=False)
def read_tab(sheet_id, tab_name_wanted, fy):
    """年度に合うタブを探して、その行を返す → (タブ名, 行のリスト)"""
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(fetch_workbook(sheet_id)), read_only=True, data_only=True)
    names = wb.sheetnames
    name = tab_name_wanted if tab_name_wanted in names else next(
        (n for n in names if "練習スケジュール" in n and re.search(rf'[（(]\s*{fy}\s*[）)]', n)), None)
    if name is None:
        cands = "、".join(n for n in names if "スケジュール" in n) or "なし"
        raise LookupError(f"{fy}年度のタブ「{tab_name_wanted}」が見つかりません（今あるタブ：{cands}）")
    rows = [[cell_text(v) for v in row] for row in wb[name].iter_rows(values_only=True)]
    wb.close()
    return name, rows


def parse_rows(rows, strip_words, month=None):
    """行（セルのリスト）の並びを解析。month を指定するとその月の行だけ"""
    events, skipped = [], []
    for row in rows:
        cells = [c.strip() for c in row]
        idx = next((i for i, c in enumerate(cells) if find_dates(c)), None)
        if idx is None:
            continue
        dates = find_dates(cells[idx])
        if month is not None and all(m != month for m, _, _ in dates):
            continue
        before = cells[:idx]
        after = cells[idx + 1:] + [""] * 4
        category = next((c for c in before if c in CATEGORY_WORDS), "")
        others = [c for c in before if c and c not in CATEGORY_WORDS]
        status = next((c for c in others if judge_status(c) != (True, False, False)), "")
        memo = " ".join(c for c in others if c != status)
        title, location, time_str = after[0], after[1], after[2]
        if category in SKIP_CATEGORIES:
            skipped.append(f"{format_date(dates)} {category} {title or location}")
            continue
        events.append(make_event(dates, category, status, title, location, time_str, memo, strip_words))
    return events, skipped


def parse_freeform(text, strip_words):
    """タブなしのテキスト（LINEなどから貼り付け）を解析（従来方式）"""
    events, skipped = [], []
    clean_text = text.replace('\n', ' ')
    pattern = re.compile(
        r'(クラブチーム|スクール|出張|MTG|会議|未定|無|確定)?'
        r'\s*'
        r'(\d{1,2}/\d{1,2}\s*[（\(][月火水木金土日祝・]+[）\)])'
        r'(.*?)'
        r'(?=(?:クラブチーム|スクール|出張|MTG|会議|未定|無|確定)?\s*\d{1,2}/\d{1,2}\s*[（\(]|$)'
    )
    for match in pattern.finditer(clean_text):
        category_prefix = match.group(1) or ""
        dates = find_dates(match.group(2))
        raw = match.group(3).strip()
        if category_prefix in SKIP_CATEGORIES or category_prefix == "無":
            skipped.append(f"{format_date(dates)} {category_prefix} {raw[:20]}")
            continue
        time_match = TIME_RE.search(raw)
        time_str = time_match.group(0) if time_match else ""
        content = raw.split(time_str)[0].strip() if time_str else raw
        title, location = content, ""
        split_match = re.search(
            r'(.*?練習|.*?合同|.*?GAME|.*?Game|.*?試合|エリート|ステップアップ|.*?Camp|.*?クリニック|.*?ONE)(.*)',
            content, re.IGNORECASE)
        if split_match:
            title, location = split_match.group(1).strip(), split_match.group(2)
        ev = make_event(dates, "", category_prefix if category_prefix == "未定" else "",
                        title, location, time_str, "", strip_words)
        # 従来どおり、タイトル以外（場所など）に書かれたクラス名も拾う
        extra = classify(raw)
        for k in CLASS_COLS:
            ev[k] = ev[k] or extra[k]
        if any(ev[k] for k in CLASS_COLS):
            ev["メモ"] = ev["メモ"].replace("⚠️振り分け先なし", "").strip(" /")
        events.append(ev)
    return events, skipped


def infer_month(events):
    months = [e["_dates"][0][0] for e in events if e["出力"] and e["_dates"]]
    if not months:
        return now_jst().month
    return Counter(months).most_common(1)[0][0]


def infer_year(month):
    today = now_jst()
    if month - today.month > 6:
        return today.year - 1
    if today.month - month > 6:
        return today.year + 1
    return today.year


def year_for(m, target_year, target_month):
    """12月の予定表に1月の行が混ざっても年がずれないようにする"""
    if m - target_month > 6:
        return target_year - 1
    if target_month - m > 6:
        return target_year + 1
    return target_year


def check_weekdays(events, target_year, target_month):
    """曜日の書き間違いを探す"""
    problems = []
    for e in events:
        for m, d, w in e["_dates"]:
            try:
                real = WEEKDAYS[date(year_for(m, target_year, target_month), m, d).weekday()]
            except ValueError:
                problems.append(f"{m}/{d}：存在しない日付です")
                continue
            if w[0] in WEEKDAYS and w[0] != real:
                problems.append(f"{m}/{d}（{w}）→ 正しくは（{real}）")
    return list(dict.fromkeys(problems))


# ===== 出力フォーマット（全クラス共通の丁寧な形） =====
CLASS_LABELS = {
    "U12/15": "U12・U15クラブチーム",
    "U12/15男子": "U12・U15クラブチーム（男子）",
    "U12/15女子": "U12・U15クラブチーム（女子）",
    "U10": "U10クラブチーム",
    "ステップアップ": "ステップアップクラス",
    "エリート": "エリートクラス",
}
CLASS_TITLE_WORDS = {"ステップアップ": "ステップアップ", "エリート": "エリート"}

DEFAULT_GREETING = (
    "{クラス}の皆様\n"
    "いつもT's Factoryの活動にご理解・ご協力いただき、誠にありがとうございます。\n"
    "{月}月のスケジュールをお知らせいたします。ご確認のほど、よろしくお願いいたします。"
)
DEFAULT_CLOSING = (
    "※試合などの予定が入った場合や、日程・会場に変更がある場合は、改めてご連絡いたします。\n"
    "引き続きどうぞよろしくお願いいたします。"
)


def is_holiday(d):
    return bool(jpholiday and jpholiday.is_holiday(d))


def weekday_label(m, d, w, year=None, month=None):
    """カレンダーどおりの曜日に、祝日なら「・祝」を付ける"""
    if year:
        try:
            dt = date(year_for(m, year, month), m, d)
            return WEEKDAYS[dt.weekday()] + ("・祝" if is_holiday(dt) else "")
        except ValueError:
            pass
    w = (w or "").replace("・", "")
    if w and w[0] in WEEKDAYS:
        return w[0] + ("・祝" if "祝" in w[1:] else "")
    return w


def polite_date(date_text, year=None, month=None):
    """12/14（月） → 12月14日（月）、2日間なら 12月26日（土）〜27日（日）"""
    dates = find_dates(date_text)
    if not dates:
        return date_text
    m0, d0, w0 = dates[0]
    text = f"{m0}月{d0}日（{weekday_label(m0, d0, w0, year, month)}）"
    if len(dates) > 1:
        m1, d1, w1 = dates[-1]
        wl = weekday_label(m1, d1, w1, year, month)
        text += f"〜{d1}日（{wl}）" if m1 == m0 else f"〜{m1}月{d1}日（{wl}）"
    return text


def polite_time(t):
    t = (t or "").translate(HANKAKU_DIGITS)
    t = re.sub(r'\s*[~〜～\-－ー]\s*(?=\d)', '〜', t)
    t = re.sub(r'(?<=\d)\s*[,，、]\s*(?=\d)', '／', t)
    return t


def fill(template, label, year, month):
    return template.replace("{クラス}", label).replace("{年}", str(year)).replace("{月}", str(month))


def generate_output(key, evs, year, month, greeting=DEFAULT_GREETING, closing=DEFAULT_CLOSING):
    label = CLASS_LABELS[key]
    lines = [f"【T's Factory {label}】", f"{year}年{month}月 スケジュールのお知らせ", ""]
    if greeting.strip():
        lines += [fill(greeting.strip(), label, year, month), ""]
    if not evs:
        lines += [f"{month}月の予定は現在ありません。", ""]
    evs = drop_moved_cancellations(evs)
    for ev in evs:
        title = ev['タイトル']
        if ev.get('中止'):
            lines.append(f"■{polite_date(ev['日付'], year, month)}【中止】")
            if title and title != CLASS_TITLE_WORDS.get(key):
                lines.append(f"内容：{title}")
            reason = str(ev.get('中止理由') or "").strip()
            lines.append(f"※こちらの日程は{reason}中止となりました。ご迷惑をおかけしますが、よろしくお願いいたします。")
            lines.append("")
            continue
        lines.append(f"■{polite_date(ev['日付'], year, month)}")
        if title and title != CLASS_TITLE_WORDS.get(key):
            lines.append(f"内容：{title}")
        lines.append(f"時間：{polite_time(ev['時間']) or '未定（決まり次第ご連絡いたします）'}")
        lines.append(f"場所：{ev['場所'] or '未定（決まり次第ご連絡いたします）'}")
        lines.append("")
    if closing.strip():
        lines.append(fill(closing.strip(), label, year, month))
    return "\n".join(lines).rstrip() + "\n"


def gender_of(title):
    """タイトルから 男子のみ / 女子のみ / 両方 を判定"""
    t = str(title or "")
    girls = "女子" in t
    boys = "男子" in t
    if "男女" in t or girls == boys:
        return "both"
    return "girls" if girls else "boys"


def output_groups(split_gender):
    """出力タブ → (タブ名, 表のクラス列, 絞り込み条件)"""
    groups = []
    if split_gender:
        groups.append(("U12/15男子", "U12/15", lambda r: gender_of(r.get("タイトル")) != "girls"))
        groups.append(("U12/15女子", "U12/15", lambda r: gender_of(r.get("タイトル")) != "boys"))
    else:
        groups.append(("U12/15", "U12/15", lambda r: True))
    groups += [("U10", "U10", lambda r: True),
               ("ステップアップ", "ステップアップ", lambda r: True),
               ("エリート", "エリート", lambda r: True)]
    return groups


def drop_moved_cancellations(evs):
    """同じ日・同じ内容の予定が別の会場で組まれている中止分（会場変更）を除く"""
    def same_key(ev):
        return (ev['日付'], re.sub(r'\s', '', str(ev['タイトル'])).upper())
    active = {same_key(ev) for ev in evs if not ev.get('中止')}
    return [ev for ev in evs if not (ev.get('中止') and same_key(ev) in active)]


# ===== 変更のお知らせ =====
PREV_HEAD_RE = re.compile(
    r'^\s*■?\s*(\d{1,2})\s*(?:月|/)\s*(\d{1,2})\s*日?\s*(?:[（(][^）)]*[）)])?'
    r'(?:\s*[〜~]\s*(?:\d{1,2}\s*(?:月|/)\s*)?\d{1,2}\s*日?\s*(?:[（(][^）)]*[）)])?)?')
UNDECIDED = "未定"


def norm(text):
    t = str(text or "").translate(HANKAKU_DIGITS)
    t = t.translate(str.maketrans("ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ（）",
                                  "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz()"))
    if t.strip().startswith(UNDECIDED):
        return ""
    return re.sub(r'\s', '', t)


def norm_time(t):
    return norm(polite_time(norm(t)).replace("-", "〜"))


def looks_like_time(line):
    return bool(re.search(r'\d{1,2}\s*[:：]\s*\d{2}', line.translate(HANKAKU_DIGITS))) or \
        line.strip() in ("午前", "午後", "AM", "PM", "終日")


def looks_like_title(line):
    return bool(re.search(r'U\s*[0-9０-９]|練習|GAME|Game|game|試合|合同|Cup|CUP|カップ|大会|リーグ|キャンプ|クリニック', line))


def parse_previous(text):
    """前に送った文（新しい形・前の形どちらも）から予定を読み取る"""
    items, cur = [], None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            cur = None
            continue
        h = PREV_HEAD_RE.match(line.translate(HANKAKU_DIGITS))
        if h and (line.lstrip().startswith("■") or re.match(r'^\s*[0-9０-９]{1,2}\s*[/／月]', line)):
            rest = line.translate(HANKAKU_DIGITS)[h.end():]
            cur = {"m": int(h.group(1)), "d": int(h.group(2)), "title": "", "time": "", "place": "",
                   "cancelled": "中止" in rest}
            rest = rest.replace("【中止】", "").strip()
            if rest:
                cur["title"] = rest
            items.append(cur)
            continue
        if cur is None or line.startswith("※"):
            continue
        for label, key in (("内容", "title"), ("時間", "time"), ("場所", "place")):
            if re.match(rf'^{label}\s*[:：]', line):
                cur[key] = re.split(r'[:：]', line, maxsplit=1)[1].strip()
                break
        else:
            if looks_like_time(line) and not cur["time"]:
                cur["time"] = line
            elif looks_like_title(line) and not cur["title"]:
                cur["title"] = line
            elif not cur["place"]:
                cur["place"] = line
    return items


def make_change_notice(key, prev_text, evs, year, month):
    """前回の文と今の予定を比べて、変更のお知らせ文と変更点の一覧を返す"""
    label = CLASS_LABELS[key]
    class_word = norm(CLASS_TITLE_WORDS.get(key, ""))
    prev = parse_previous(prev_text)
    cur = []
    for ev in drop_moved_cancellations(evs):
        dts = find_dates(ev["日付"])
        if not dts:
            continue
        cur.append({"m": dts[0][0], "d": dts[0][1], "ev": ev, "title": ev["タイトル"],
                    "time": ev["時間"], "place": ev["場所"], "cancelled": bool(ev.get("中止"))})

    def tkey(x):
        t = norm(x["title"]).upper()
        return "" if t == class_word.upper() else t

    changes = []   # (月, 日, 種類, 前, 今)
    days = sorted({(x["m"], x["d"]) for x in prev + cur}, key=lambda md: (year_for(md[0], year, month), md))
    for md in days:
        p_list = [x for x in prev if (x["m"], x["d"]) == md]
        c_list = [x for x in cur if (x["m"], x["d"]) == md]
        pairs = []
        for c in list(c_list):          # まず内容が同じもの同士を対応させる
            p = next((p for p in p_list if tkey(p) and tkey(p) == tkey(c)), None)
            if p:
                pairs.append((p, c)); p_list.remove(p); c_list.remove(c)
        while p_list and c_list:        # 残りは順番どおりに対応させる
            pairs.append((p_list.pop(0), c_list.pop(0)))
        for p, c in pairs:
            if c["cancelled"] and not p["cancelled"]:
                changes.append((md, "中止", p, c))
            elif p["cancelled"] and not c["cancelled"]:
                changes.append((md, "実施", p, c))
            elif not c["cancelled"] and (norm_time(p["time"]) != norm_time(c["time"])
                                         or norm(p["place"]) != norm(c["place"])):
                changes.append((md, "変更", p, c))
        for p in p_list:
            if not p["cancelled"]:
                changes.append((md, "なし", p, None))
        for c in c_list:
            changes.append((md, "中止" if c["cancelled"] else "追加", None, c))

    if not changes:
        return None, []

    def date_text(md, x):
        if x is not None and x.get("ev"):
            return polite_date(x["ev"]["日付"], year, month)
        m, d = md
        return polite_date(f"{m}/{d}（月）", year, month)

    def title_line(x):
        t = (x or {}).get("title") or ""
        return [f"内容：{t}"] if t and norm(t).upper() != class_word.upper() else []

    undecided = "未定（決まり次第ご連絡いたします）"
    lines = [f"【T's Factory {label}】", f"{year}年{month}月 スケジュール変更のお知らせ", "",
             f"{label}の皆様",
             "いつもT's Factoryの活動にご理解・ご協力いただき、誠にありがとうございます。",
             f"先日お送りした{month}月のスケジュールに変更がございますので、お知らせいたします。", ""]
    summary = []
    for md, kind, p, c in changes:
        x = c or p
        if kind == "変更":
            lines.append(f"■{date_text(md, c)}【変更】")
            lines += title_line(c)
            for lab, k, fmt in (("時間", "time", polite_time), ("場所", "place", str)):
                old, new = fmt(p[k]) if p[k] else "", fmt(c[k]) if c[k] else ""
                if (norm_time if k == "time" else norm)(old) != (norm_time if k == "time" else norm)(new):
                    lines.append(f"{lab}：{old or '未定'} → {new or undecided}")
                else:
                    lines.append(f"{lab}：{new or undecided}")
        elif kind == "追加":
            lines.append(f"■{date_text(md, c)}【追加】")
            lines += title_line(c)
            lines.append(f"時間：{polite_time(c['time']) or undecided}")
            lines.append(f"場所：{c['place'] or undecided}")
        elif kind in ("中止", "なし"):
            lines.append(f"■{date_text(md, x)}【中止】")
            lines += title_line(x)
            reason = str((c or {}).get("ev", {}).get("中止理由") or "").strip() if c else ""
            lines.append(f"※こちらの日程は{reason}中止となりました。ご迷惑をおかけしますが、よろしくお願いいたします。")
        elif kind == "実施":
            lines.append(f"■{date_text(md, c)}【実施】")
            lines += title_line(c)
            lines.append("※中止とお伝えしておりましたが、予定どおり実施いたします。")
            lines.append(f"時間：{polite_time(c['time']) or undecided}")
            lines.append(f"場所：{c['place'] or undecided}")
        lines.append("")
        summary.append(f"{md[0]}/{md[1]} {kind}" + ("（前回の文にはあったが今の表に無い → 中止として出力）" if kind == "なし" else ""))
    lines.append("ご迷惑をおかけいたしますが、ご確認のほどよろしくお願いいたします。")
    return "\n".join(lines) + "\n", summary


def first_month(date_text):
    d = find_dates(date_text)
    return d[0][0] if d else None


# ===== Streamlit UI（画面表示部分） =====
st.set_page_config(page_title="スケジュール自動振り分けツール", layout="centered")

st.title("🏀 月間スケジュール自動振り分けツール")
st.markdown("T's Factoryの練習スケジュールから、クラスごとのお知らせ文を自動で作ります。")

with st.expander("使い方・ルール"):
    st.markdown(
        "- **スプレッドシートから読み込む**：年と月を選んで「読み込んで生成」を押すだけ。年度のタブ（4月〜翌3月）も自動で選びます\n"
        "- **テキストを貼り付ける**：シートの行をコピーして貼り付け（A列〜H列どこからでもOK）。LINEなどの文章でも読めます\n"
        "- **キャンセル・中止**の行は「【中止】」として出力します（要キャンセルは⚠️要確認付き）\n"
        "- **無・無し**の行（もともと予定なし）は出力しません（下の表で☑を入れれば出せます）\n"
        "- **仮・時間確認・未定**などは出力しますが「⚠️要確認」が付きます\n"
        "- **出張・MTG**の行はチーム予定に出さないので除外します\n"
        "- 振り分け結果は表で直接直せます（クラスの☑、タイトル・場所・時間の書き換え、行の追加）\n"
        "- 祝日は「（月・祝）」のように自動で付きます\n"
        "- 月の途中で予定が変わったら、③に前回送った文を貼ると「変更のお知らせ」を作れます\n"
        "- 出力欄の右上のアイコンでコピーできます"
    )


def secret_sheet_url():
    try:
        return st.secrets.get("sheet_url", "")
    except Exception:
        return ""


with st.sidebar:
    st.header("設定")
    sheet_url = st.text_input(
        "スプレッドシートのURL", secret_sheet_url(),
        help="スプレッドシートのURL（どのタブを開いた状態でもOK）。年度のタブは選んだ年月から自動で選びます。"
             "毎回入れるのが面倒なら、Streamlitの Settings → Secrets に sheet_url = \"URL\" と登録すると最初から入ります。")
    split_gender = st.checkbox("U12/15を男子・女子で分けて出す", value=True,
                               help="「女子Game」は女子だけ、「男子Game」は男子だけ、「男女練習」は両方に入ります")
    strip_text = st.text_input("場所から消すカッコ書き（カンマ区切り）", DEFAULT_STRIP,
                               help="例：TAT を入れると「中野区立鷺の杜小学校（TAT）」→「中野区立鷺の杜小学校」")
    strip_words = [w.strip() for w in re.split(r'[,、，]', strip_text) if w.strip()]
    with st.expander("お知らせ文（あいさつ・結び）の編集"):
        st.caption("{クラス} {年} {月} は自動で置き換わります。空にするとその部分は出しません。")
        greeting = st.text_area("あいさつ", DEFAULT_GREETING, height=150)
        closing = st.text_area("結び", DEFAULT_CLOSING, height=120)
    with st.expander("詳細設定"):
        tab_template = st.text_input("読み込むタブの名前", DEFAULT_TAB,
                                     help="{年度} は4月始まりの年度に置き換わります（2027年1月 → 2026）")


def set_result(events, skipped, year, month):
    st.session_state["events"] = events
    st.session_state["skipped"] = skipped
    st.session_state["editor_ver"] = st.session_state.get("editor_ver", 0) + 1
    st.session_state["target_month"] = month
    st.session_state["target_year"] = year


today = now_jst()
next_year, next_month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)

mode = st.radio("読み込み方法", ["スプレッドシートから読み込む", "テキストを貼り付ける"], horizontal=True)

if mode == "スプレッドシートから読み込む":
    c1, c2 = st.columns(2)
    pick_year = c1.number_input("年", min_value=2020, max_value=2100, step=1, value=next_year, key="pick_year")
    pick_month = c2.selectbox("月", list(range(1, 13)), index=next_month - 1, key="pick_month",
                              format_func=lambda m: f"{m}月")
    fy = fiscal_year(int(pick_year), int(pick_month))
    if st.button("読み込んで生成", type="primary"):
        sheet_id = sheet_id_from_url(sheet_url)
        if not sheet_id:
            st.warning("左の「設定」にスプレッドシートのURLを入れてください。")
        else:
            try:
                with st.spinner("スプレッドシートを読み込み中…（10秒ほどかかることがあります）"):
                    tab_name, sheet_rows = read_tab(sheet_id, tab_template.replace("{年度}", str(fy)), fy)
                events, skipped = parse_rows(sheet_rows, strip_words, month=int(pick_month))
            except Exception as e:
                st.error(f"読み込めませんでした：{e}")
            else:
                if not events:
                    st.error(f"「{tab_name}」に{pick_month}月の予定が見つかりませんでした。")
                else:
                    set_result(events, skipped, int(pick_year), int(pick_month))
                    st.session_state["tab_name"] = tab_name
else:
    raw_input_text = st.text_area("ここにテキストを貼り付けてください：", height=200,
                                  placeholder="スプレッドシートの行をコピーして貼り付け")
    if st.button("スケジュールを生成する", type="primary"):
        if raw_input_text.strip() == "":
            st.warning("テキストが入力されていません。")
        else:
            if "\t" in raw_input_text:
                events, skipped = parse_sheet_rows(raw_input_text, strip_words)
            else:
                events, skipped = parse_freeform(raw_input_text, strip_words)
            if not events:
                st.error("日付（例：12/6（土））が見つかりませんでした。貼り付けた内容を確認してください。")
            else:
                month = infer_month(events)
                set_result(events, skipped, infer_year(month), month)
                st.session_state["tab_name"] = ""

if "events" in st.session_state:
    events = st.session_state["events"]

    st.divider()
    if st.session_state.get("tab_name"):
        st.caption(f"読み込んだタブ：{st.session_state['tab_name']}")
    c1, c2 = st.columns(2)
    target_year = c1.number_input("年", min_value=2020, max_value=2100, step=1, key="target_year")
    target_month = c2.number_input("月", min_value=1, max_value=12, step=1, key="target_month")

    # 曜日チェック
    problems = check_weekdays(events, int(target_year), int(target_month))
    if problems:
        st.warning("曜日がカレンダーと合っていない日付があります：\n\n" + "\n".join(f"- {p}" for p in problems))

    st.subheader("① 振り分けの確認・修正")
    st.caption("☑や文字を直すと、下の出力にすぐ反映されます。「⚠️」が付いた行は特に確認してください。")

    base_df = pd.DataFrame([{k: v for k, v in e.items() if not k.startswith("_")} for e in events])
    edited = st.data_editor(
        base_df,
        key=f"editor_{st.session_state['editor_ver']}",
        hide_index=True,
        num_rows="dynamic",
        width="stretch",
        column_order=["出力", "中止", "日付", *CLASS_COLS, "タイトル", "場所", "時間", "中止理由", "メモ", "区分"],
        column_config={
            "出力": st.column_config.CheckboxColumn("出力", width="small", default=True),
            "中止": st.column_config.CheckboxColumn("中止", width="small", default=False,
                                                  help="☑すると「中止」として出力します"),
            "日付": st.column_config.TextColumn("日付", help="例：12/6（土）"),
            "中止理由": st.column_config.TextColumn("中止理由", help="例：施設の都合により／天候不良のため（空なら理由なし）"),
            "U10": st.column_config.CheckboxColumn("U10", width="small", default=False),
            "U12/15": st.column_config.CheckboxColumn("U12/15", width="small", default=False),
            "ステップアップ": st.column_config.CheckboxColumn("ステップ", width="small", default=False),
            "エリート": st.column_config.CheckboxColumn("エリート", width="small", default=False),
            "メモ": st.column_config.TextColumn("メモ", disabled=True),
            "区分": st.column_config.TextColumn("区分", disabled=True),
        },
    )

    only_month = st.checkbox(f"{int(target_month)}月以外の日付は出力しない", value=True)

    rows = []
    for r in edited.fillna("").to_dict("records"):
        if not r.get("出力") or not str(r.get("日付", "")).strip():
            continue
        if only_month and first_month(str(r["日付"])) not in (None, int(target_month)):
            continue
        rows.append({k: (str(v).strip() if isinstance(v, str) else v) for k, v in r.items()})

    unassigned = [r for r in rows if not any(r.get(k) for k in CLASS_COLS)]
    if unassigned:
        st.info("どのクラスにも振り分けられていない予定があります（表で☑を入れると出力されます）：\n\n"
                + "\n".join(f"- {r['日付']} {r['タイトル'] or r['場所']}" for r in unassigned))

    st.subheader("② 出力結果")
    groups = output_groups(split_gender)
    group_rows = {name: [r for r in rows if r.get(col) and cond(r)] for name, col, cond in groups}
    tabs = st.tabs([f"{name}（{len(group_rows[name])}件）" for name, _, _ in groups])
    for tab, (name, _, _) in zip(tabs, groups):
        with tab:
            evs = group_rows[name]
            if not evs:
                st.caption("該当する予定はありません。")
            undecided = sum(1 for r in evs if not r.get("中止") and (not r.get("時間") or not r.get("場所")))
            if undecided:
                st.caption(f"⚠️ 時間か場所が「未定」の予定が{undecided}件あります")
            st.code(generate_output(name, evs, int(target_year), int(target_month), greeting, closing),
                    language=None, wrap_lines=True)

    st.subheader("③ 変更のお知らせを作る")
    st.caption("月の途中で予定が変わったとき用。前回送った文を貼ると、今の内容と比べて変わった所だけのお知らせ文を作ります。")
    group_names = [name for name, _, _ in groups]
    ch_key = st.selectbox("クラス", group_names, key="change_class")
    prev_text = st.text_area("前回送った文を貼り付け", height=180, key=f"prev_{ch_key}",
                             placeholder="【T's Factory …】から最後までそのまま貼ってください（前の形式の文でも大丈夫です）")
    if prev_text.strip():
        notice, summary = make_change_notice(ch_key, prev_text, group_rows[ch_key], int(target_year), int(target_month))
        if notice is None:
            st.success("前回の文から変わったところはありません。")
        else:
            st.caption("見つかった変更：" + "、".join(summary))
            st.code(notice, language=None, wrap_lines=True)

    if st.session_state.get("skipped"):
        with st.expander(f"除外した行（出張・MTGなど {len(st.session_state['skipped'])}件）"):
            st.text("\n".join(st.session_state["skipped"]))
