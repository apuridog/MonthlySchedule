import csv
import io
import re
import urllib.request
from collections import Counter
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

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


def sheet_csv_url(url):
    """スプレッドシートのURLから、そのタブのCSV書き出しURLを作る"""
    m = re.search(r'/spreadsheets/d/([A-Za-z0-9_-]+)', url or "")
    if not m:
        return None
    gid = re.search(r'[#&?]gid=(\d+)', url)
    return (f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv"
            + (f"&gid={gid.group(1)}" if gid else ""))


@st.cache_data(ttl=60, show_spinner=False)
def fetch_sheet_csv(csv_url):
    req = urllib.request.Request(csv_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as res:
        body = res.read().decode("utf-8")
    if body.lstrip().lower().startswith("<!doctype html") or body.lstrip().startswith("<html"):
        raise PermissionError("スプレッドシートが「リンクを知っている全員」に共有されていないため読み込めません。")
    return body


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


def polite_date(date_text):
    """12/14（月） → 12月14日（月）、2日間なら 12月26日（土）〜27日（日）"""
    dates = find_dates(date_text)
    if not dates:
        return date_text
    m0, d0, w0 = dates[0]
    text = f"{m0}月{d0}日（{w0}）"
    if len(dates) > 1:
        m1, d1, w1 = dates[-1]
        text += f"〜{d1}日（{w1}）" if m1 == m0 else f"〜{m1}月{d1}日（{w1}）"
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
    # 同じ日・同じ内容の予定が別の会場で組まれている中止分（会場変更）は出さない
    def same_key(ev):
        return (ev['日付'], re.sub(r'\s', '', str(ev['タイトル'])).upper())
    active = {same_key(ev) for ev in evs if not ev.get('中止')}
    evs = [ev for ev in evs if not (ev.get('中止') and same_key(ev) in active)]
    for ev in evs:
        title = ev['タイトル']
        if ev.get('中止'):
            lines.append(f"■{polite_date(ev['日付'])}【中止】")
            if title and title != CLASS_TITLE_WORDS.get(key):
                lines.append(f"内容：{title}")
            reason = str(ev.get('中止理由') or "").strip()
            lines.append(f"※こちらの日程は{reason}中止となりました。ご迷惑をおかけしますが、よろしくお願いいたします。")
            lines.append("")
            continue
        lines.append(f"■{polite_date(ev['日付'])}")
        if title and title != CLASS_TITLE_WORDS.get(key):
            lines.append(f"内容：{title}")
        lines.append(f"時間：{polite_time(ev['時間']) or '未定（決まり次第ご連絡いたします）'}")
        lines.append(f"場所：{ev['場所'] or '未定（決まり次第ご連絡いたします）'}")
        lines.append("")
    if closing.strip():
        lines.append(fill(closing.strip(), label, year, month))
    return "\n".join(lines).rstrip() + "\n"


def first_month(date_text):
    d = find_dates(date_text)
    return d[0][0] if d else None


# ===== Streamlit UI（画面表示部分） =====
st.set_page_config(page_title="スケジュール自動振り分けツール", layout="centered")

st.title("🏀 月間スケジュール自動振り分けツール")
st.markdown("T's Factoryの練習スケジュールから、クラスごとのお知らせ文を自動で作ります。")

with st.expander("使い方・ルール"):
    st.markdown(
        "- **スプレッドシートから読み込む**：年と月を選んで「読み込んで生成」を押すだけ（シートの最新の内容を読みます）\n"
        "- **テキストを貼り付ける**：シートの行をコピーして貼り付け（A列〜H列どこからでもOK）。LINEなどの文章でも読めます\n"
        "- **キャンセル・中止**の行は「【中止】」として出力します（要キャンセルは⚠️要確認付き）\n"
        "- **無・無し**の行（もともと予定なし）は出力しません（下の表で☑を入れれば出せます）\n"
        "- **仮・時間確認・未定**などは出力しますが「⚠️要確認」が付きます\n"
        "- **出張・MTG**の行はチーム予定に出さないので除外します\n"
        "- 振り分け結果は表で直接直せます（クラスの☑、タイトル・場所・時間の書き換え、行の追加）\n"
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
        help="練習スケジュールのタブを開いた状態のURL（#gid=… まで）を貼ってください。"
             "毎回入れるのが面倒なら、Streamlitの Settings → Secrets に sheet_url = \"URL\" と登録すると最初から入ります。")
    strip_text = st.text_input("場所から消すカッコ書き（カンマ区切り）", DEFAULT_STRIP,
                               help="例：TAT を入れると「中野区立鷺の杜小学校（TAT）」→「中野区立鷺の杜小学校」")
    strip_words = [w.strip() for w in re.split(r'[,、，]', strip_text) if w.strip()]
    with st.expander("お知らせ文（あいさつ・結び）の編集"):
        st.caption("{クラス} {年} {月} は自動で置き換わります。空にするとその部分は出しません。")
        greeting = st.text_area("あいさつ", DEFAULT_GREETING, height=150)
        closing = st.text_area("結び", DEFAULT_CLOSING, height=120)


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
    if st.button("読み込んで生成", type="primary"):
        csv_url = sheet_csv_url(sheet_url)
        if not csv_url:
            st.warning("左の「設定」にスプレッドシートのURLを入れてください。")
        else:
            try:
                with st.spinner("スプレッドシートを読み込み中…"):
                    body = fetch_sheet_csv(csv_url)
                events, skipped = parse_rows(csv.reader(io.StringIO(body)), strip_words, month=int(pick_month))
            except Exception as e:
                st.error(f"読み込めませんでした：{e}")
            else:
                if not events:
                    st.error(f"{pick_month}月の予定が見つかりませんでした。URLのタブ（年度）が合っているか確認してください。")
                else:
                    set_result(events, skipped, int(pick_year), int(pick_month))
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

if "events" in st.session_state:
    events = st.session_state["events"]

    st.divider()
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
    counts = {k: sum(1 for r in rows if r.get(k)) for k in CLASS_COLS}
    tab_names = ["U12/15", "U10", "ステップアップ", "エリート"]
    tabs = st.tabs([f"{k}（{counts[k]}件）" for k in tab_names])
    for tab, key in zip(tabs, tab_names):
        with tab:
            evs = [r for r in rows if r.get(key)]
            if not evs:
                st.caption("該当する予定はありません。")
            st.code(generate_output(key, evs, int(target_year), int(target_month), greeting, closing),
                    language=None, wrap_lines=True)

    if st.session_state.get("skipped"):
        with st.expander(f"除外した行（出張・MTGなど {len(st.session_state['skipped'])}件）"):
            st.text("\n".join(st.session_state["skipped"]))
