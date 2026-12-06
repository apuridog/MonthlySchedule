import csv
import io
import re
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
CANCEL_WORDS = ["キャンセル", "中止"]              # 含まれていたら「出さない」
CANCEL_EXACT = ["無", "無し", "なし", "ナシ"]
CHECK_WORDS = ["仮", "時間確認", "未定", "要確認", "連絡待ち"]  # 出すけど要確認
DEFAULT_STRIP = "TAT, キヅバス, フォースクラブ"
CLASS_COLS = ["U10", "U12/15", "ステップアップ", "エリート"]

HANKAKU_DIGITS = str.maketrans('０１２３４５６７８９／：', '0123456789/:')


def to_zenkaku(text):
    """半角数字や記号を全角に変換する"""
    zenkaku_table = str.maketrans('0123456789/:~-〜()', '０１２３４５６７８９／：〜〜〜（）')
    return text.translate(zenkaku_table)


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
    """状態欄から (出力するか, 要確認か) を返す"""
    s = (status_text or "").strip()
    if not s:
        return True, False
    if s in CANCEL_EXACT or any(w in s for w in CANCEL_WORDS):
        return False, False
    if any(w in s for w in CHECK_WORDS):
        return True, True
    return True, False


def strip_location(loc, strip_words):
    loc = loc or ""
    for w in strip_words:
        loc = re.sub(r'[（(]\s*' + re.escape(w) + r'\s*[）)]', '', loc)
    return loc.strip()


def make_event(dates, category, status, title, location, time_str, memo, strip_words):
    output, check = judge_status(status)
    classes = classify(title)
    title = re.sub(r'U\s+(?=\d)', 'U', (title or "").strip())  # 「U 12」→「U12」
    time_str = (time_str or "").strip().replace(' ', '')
    location = strip_location(location, strip_words)
    notes = []
    if status:
        notes.append(status)
    if memo:
        notes.append(memo)
    if output:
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
    events, skipped = [], []
    for row in csv.reader(io.StringIO(text), delimiter="\t"):
        cells = [c.strip() for c in row]
        idx = next((i for i, c in enumerate(cells) if find_dates(c)), None)
        if idx is None:
            continue
        dates = find_dates(cells[idx])
        before = cells[:idx]
        after = cells[idx + 1:] + [""] * 4
        category = next((c for c in before if c in CATEGORY_WORDS), "")
        others = [c for c in before if c and c not in CATEGORY_WORDS]
        status = next((c for c in others if judge_status(c) != (True, False)), "")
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


# ===== 出力フォーマット =====
def generate_u12_15_output(evs, year, month):
    m = to_zenkaku(str(month))
    output = [f"【{year}年{m}月 U12,15クラブチーム予定表】\n⚠️試合等のスケジュール変更があった場合、\nアナウンスしますので、ご確認よろしくお願い致します🙇\n"]
    for ev in evs:
        output.append(to_zenkaku(ev['日付']))
        output.append(to_zenkaku(ev['タイトル']))
        if ev['時間']: output.append(to_zenkaku(ev['時間']))
        if ev['場所']: output.append(ev['場所'])
        output.append("")
    return "\n".join(output)


def generate_u10_output(evs, year, month):
    output = [f"【T's Factory U10 クラブチーム】\n{year}年{month}月予定\n⚠️試合などが入った場合ノートで詳細アナウンス致します。\n"]
    for ev in evs:
        output.append(f"{ev['日付']} {ev['タイトル']}")
        if ev['場所']: output.append(ev['場所'])
        if ev['時間']: output.append(ev['時間'].replace('~', '-').replace('〜', '-'))
        output.append("")
    return "\n".join(output)


def generate_step_up_output(evs, year, month):
    output = [f"【{year}年{month}月スケジュール】\n\n■ステップアップ"]
    for ev in evs:
        output.append(f"{ev['日付']} ステップアップ")
        if ev['場所']: output.append(ev['場所'])
        if ev['時間']: output.append(ev['時間'].replace('~', '-').replace('〜', '-'))
        output.append("")
    return "\n".join(output)


def generate_elite_output(evs, year, month):
    m = to_zenkaku(str(month))
    output = [f"【{year}年{m}月エリートクラス】\nT's Factory\nエリートクラスの皆様\n日頃よりお世話になっております。\n{m}月のスケジュールご確認お願い致します。\n"]
    for ev in evs:
        output.append(to_zenkaku(ev['日付']))
        if ev['時間']: output.append(to_zenkaku(ev['時間']))
        if ev['場所']: output.append(ev['場所'])
        output.append("")
    return "\n".join(output)


GENERATORS = {
    "U12/15": generate_u12_15_output,
    "U10": generate_u10_output,
    "ステップアップ": generate_step_up_output,
    "エリート": generate_elite_output,
}


def first_month(date_text):
    d = find_dates(date_text)
    return d[0][0] if d else None


# ===== Streamlit UI（画面表示部分） =====
st.set_page_config(page_title="スケジュール自動振り分けツール", layout="centered")

st.title("🏀 月間スケジュール自動振り分けツール")
st.markdown("スプレッドシートの行をそのままコピーして貼り付けると、各クラスのフォーマットに自動で振り分けます。")

with st.expander("使い方・ルール"):
    st.markdown(
        "- スプレッドシートの**A列〜H列の行をまとめて範囲選択 → コピー → 貼り付け**。列の位置は自動で見つけます\n"
        "- **無・無し・キャンセル・中止・要キャンセル**の行は出力しません（下の表で☑を入れれば出せます）\n"
        "- **仮・時間確認・未定**などは出力しますが「⚠️要確認」が付きます\n"
        "- **出張・MTG**の行はチーム予定に出さないので除外します\n"
        "- 振り分け結果は表で直接直せます（クラスの☑、タイトル・場所・時間の書き換え、行の追加）\n"
        "- 出力欄の右上のアイコンでコピーできます"
    )

with st.sidebar:
    st.header("設定")
    strip_text = st.text_input("場所から消すカッコ書き（カンマ区切り）", DEFAULT_STRIP,
                               help="例：TAT を入れると「中野区立鷺の杜小学校（TAT）」→「中野区立鷺の杜小学校」")
    strip_words = [w.strip() for w in re.split(r'[,、，]', strip_text) if w.strip()]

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
            st.session_state["events"] = events
            st.session_state["skipped"] = skipped
            st.session_state["editor_ver"] = st.session_state.get("editor_ver", 0) + 1
            month = infer_month(events)
            st.session_state["target_month"] = month
            st.session_state["target_year"] = infer_year(month)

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
        column_order=["出力", "日付", *CLASS_COLS, "タイトル", "場所", "時間", "メモ", "区分"],
        column_config={
            "出力": st.column_config.CheckboxColumn("出力", width="small", default=True),
            "日付": st.column_config.TextColumn("日付", help="例：12/6（土）"),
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
            st.code(GENERATORS[key](evs, int(target_year), int(target_month)), language=None, wrap_lines=True)

    if st.session_state.get("skipped"):
        with st.expander(f"除外した行（出張・MTGなど {len(st.session_state['skipped'])}件）"):
            st.text("\n".join(st.session_state["skipped"]))
