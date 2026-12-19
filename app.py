import io
import json
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.express as px
import requests
import streamlit as st
from bs4 import BeautifulSoup

# ==========================================
# 設定エリア（必要に応じて書き換え）
# ==========================================
st.set_page_config(
    page_title="統合読書ログ＆BOOK☆WALKER記録ツール",
    page_icon="📚",
    layout="wide",
)

JST = ZoneInfo("Asia/Tokyo")

# 4サイト共通のGoogle Apps Script URL
DEFAULT_GAS_URL = ""

# スプレッドシートの「ウェブに公開(CSV)」URL（複数シート分ある場合は改行で並べて設定可能）
DEFAULT_CSV_URLS = ""

# スプレッドシートの列定義（A列〜I列）
EXPECTED_COLUMNS = [
    "受信日時",
    "site",
    "作品名",
    "作者名",
    "ジャンル",
    "タイトル",
    "文字数",
    "URL",
    "記録時刻",
]

SITE_LABELS = {
    "kakuyomu": "カクヨム",
    "narou": "小説家になろう",
    "tales": "Tales",
    "note": "note",
    "bookwalker": "BOOK☆WALKER（概算）",
}

SITE_COLORS = {
    "カクヨム": "#3897f0",
    "小説家になろう": "#28a745",
    "Tales": "#ff8c00",
    "note": "#41c9b4",
    "BOOK☆WALKER（概算）": "#e83e8c",
}


# ==========================================
# データ読み込み・整形ロジック
# ==========================================
@st.cache_data(ttl=60)
def load_csv_from_url(url: str) -> pd.DataFrame:
    res = requests.get(url.strip(), timeout=15)
    res.raise_for_status()
    res.encoding = res.apparent_encoding or "utf-8"
    return pd.read_csv(io.StringIO(res.text))


def normalize_dataframe(df_list: list[pd.DataFrame], deduplicate: bool = True) -> pd.DataFrame:
    if not df_list:
        return pd.DataFrame(columns=EXPECTED_COLUMNS)

    normalized_parts = []
    for raw_df in df_list:
        part = raw_df.copy()
        if "ジャンル" not in part.columns:
            part["ジャンル"] = "note記事"

        for col in EXPECTED_COLUMNS:
            if col not in part.columns:
                part[col] = "-"

        normalized_parts.append(part[EXPECTED_COLUMNS])

    df = pd.concat(normalized_parts, ignore_index=True)

    df["文字数"] = (
        df["文字数"]
        .astype(str)
        .str.replace(",", "", regex=False)
        .str.extract(r"(\d+)")[0]
        .fillna(0)
        .astype(int)
    )

    for col in ["site", "作品名", "作者名", "ジャンル", "タイトル", "URL"]:
        df[col] = df[col].fillna("-").astype(str).str.strip()
        df.loc[df[col] == "", col] = "-"

    df["site_key"] = df["site"].str.lower()
    df["媒体"] = df["site_key"].map(SITE_LABELS).fillna(df["site"])

    df.loc[(df["site_key"] == "note") & (df["ジャンル"] == "-"), "ジャンル"] = "note記事"

    def parse_mixed_datetime(series: pd.Series) -> pd.Series:
        num = pd.to_numeric(series, errors="coerce")
        dt_ms = (
            pd.to_datetime(num, unit="ms", utc=True, errors="coerce")
            .dt.tz_convert("Asia/Tokyo")
            .dt.tz_localize(None)
        )
        dt_str = pd.to_datetime(series.where(num.isna()), errors="coerce")
        return dt_ms.fillna(dt_str)

    dt_record = parse_mixed_datetime(df["記録時刻"])
    dt_recv = parse_mixed_datetime(df["受信日時"])
    df["日時"] = dt_record.fillna(dt_recv)

    df["日付"] = df["日時"].dt.date
    df["年月"] = df["日時"].dt.to_period("M").astype(str)
    df.loc[df["日時"].isna(), "年月"] = "日付不明"

    if deduplicate:
        has_url = df["URL"].str.startswith("http")
        df_with_url = df[has_url].drop_duplicates(subset=["URL", "日付"], keep="last")
        df_no_url = df[~has_url]
        df = pd.concat([df_with_url, df_no_url], ignore_index=True)

    df = df.sort_values(by="日時", ascending=False, na_position="last").reset_index(drop=True)
    return df


def calc_streak(dates: set) -> int:
    """今日または昨日を起点とした連続読書日数（ストリーク）を計算"""
    if not dates:
        return 0
    today = datetime.now(JST).date()
    check_date = today if today in dates else (today - timedelta(days=1))
    streak = 0
    while check_date in dates:
        streak += 1
        check_date -= timedelta(days=1)
    return streak


# ==========================================
# BOOK☆WALKER スクレイピング＆履歴抽出処理
# ==========================================
def fetch_bookwalker_info(url: str) -> dict:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    res = requests.get(url.strip(), headers=headers, timeout=15)
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")

    title = ""
    h1 = soup.find("h1")
    if h1:
        title = h1.get_text(strip=True)
    if not title:
        og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            title = og_title["content"].split(" - ")[0].strip()

    author = "-"
    label = "BOOK☆WALKER"
    pages = 0

    pairs = []
    for dt in soup.find_all("dt"):
        dd = dt.find_next_sibling("dd")
        if dd:
            pairs.append((dt.get_text(strip=True), dd.get_text(strip=True)))
    for th in soup.find_all("th"):
        td = th.find_next_sibling("td")
        if td:
            pairs.append((th.get_text(strip=True), td.get_text(strip=True)))

    for key, val in pairs:
        if ("著者" in key or "作者" in key) and author == "-":
            author = re.sub(r"\s+", " ", val).strip()
        elif ("レーベル" in key or "ジャンル" in key) and label == "BOOK☆WALKER":
            label = re.sub(r"\s+", " ", val).strip()
        elif "ページ数" in key and pages == 0:
            m = re.search(r"(\d+)\s*ページ", val)
            if m:
                pages = int(m.group(1))

    if pages == 0:
        m = re.search(r"ページ数[：:\s]*(\d+)\s*ページ", soup.get_text())
        if m:
            pages = int(m.group(1))

    return {
        "workTitle": title or "タイトル不明",
        "author": author or "-",
        "genre": label or "BOOK☆WALKER",
        "pages": pages or 250,
        "cpp": 420,
        "lastEndPage": 0,
        "url": url.strip(),
    }


def extract_remembered_books(df_all: pd.DataFrame) -> dict[str, dict]:
    """過去のCSV記録とセッション内キャッシュから記憶済みのBOOK☆WALKER書籍辞書を構築"""
    books: dict[str, dict] = {}

    if not df_all.empty and "site_key" in df_all.columns:
        bw_df = df_all[df_all["site_key"] == "bookwalker"].copy()
        for _, row in bw_df.iterrows():
            w_title = str(row.get("作品名", "")).strip()
            if not w_title or w_title == "-":
                continue

            memo_title = str(row.get("タイトル", ""))
            # 「全320ページ」「全320P」から総ページ数を復元
            m_total = re.search(r"全(\d+)(?:ページ|P)", memo_title)
            total_p = int(m_total.group(1)) if m_total else 250

            # 「420字/P換算」から1ページあたり文字数を復元
            m_cpp = re.search(r"(\d+)字/P", memo_title)
            cpp_val = int(m_cpp.group(1)) if m_cpp else 420

            # 「1P〜45P」から前回どこまで読んだかを復元
            m_end = re.search(r"\d+P〜(\d+)P", memo_title)
            end_p = int(m_end.group(1)) if m_end else 0

            url_val = str(row.get("URL", "")).strip()
            if url_val == "-":
                url_val = ""

            if w_title not in books:
                books[w_title] = {
                    "workTitle": w_title,
                    "author": str(row.get("作者名", "-")).strip() or "-",
                    "genre": str(row.get("ジャンル", "BOOK☆WALKER")).strip() or "BOOK☆WALKER",
                    "pages": total_p,
                    "cpp": cpp_val,
                    "lastEndPage": end_p,
                    "url": url_val,
                }
            else:
                if not books[w_title]["url"] and url_val:
                    books[w_title]["url"] = url_val
                if m_total and total_p > 0:
                    books[w_title]["pages"] = total_p
                if end_p > books[w_title]["lastEndPage"]:
                    books[w_title]["lastEndPage"] = end_p

    # セッション中に新しく検索・登録した本をマージ（最新情報を優先）
    session_books = st.session_state.get("bw_remembered_books", {})
    for k, v in session_books.items():
        books[k] = v

    return books


def send_to_gas(gas_url: str, entry: dict) -> tuple[bool, str]:
    payload = {
        "action": "append",
        "site": "bookwalker",
        "entry": entry,
    }
    try:
        res = requests.post(
            gas_url.strip(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "text/plain;charset=utf-8"},
            timeout=15,
        )
        if res.status_code == 200:
            return True, "スプレッドシートへ記録しました！"
        return False, f"GASエラー (HTTP {res.status_code}): {res.text[:100]}"
    except Exception as e:
        return False, f"通信エラー: {e}"


# ==========================================
# サイドバー（データソース・設定）
# ==========================================
with st.sidebar:
    st.header("⚙️ データソース設定")

    secret_csv = st.secrets.get("CSV_URLS", DEFAULT_CSV_URLS) if hasattr(st, "secrets") else DEFAULT_CSV_URLS
    secret_gas = st.secrets.get("GAS_URL", DEFAULT_GAS_URL) if hasattr(st, "secrets") else DEFAULT_GAS_URL

    csv_urls_input = st.text_area(
        "スプレッドシートCSV公開URL（複数ある場合は改行区切り）",
        value=secret_csv,
        height=100,
        placeholder="https://docs.google.com/spreadsheets/d/e/.../pub?output=csv",
    )

    uploaded_files = st.file_uploader(
        "またはCSVファイルを直接アップロード（複数選択可）",
        type=["csv"],
        accept_multiple_files=True,
    )

    deduplicate = st.checkbox("同日・同一URLの重複記録を自動除外する", value=True)

    if st.button("🔄 最新データを再読み込み", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

    st.divider()
    gas_url_input = st.text_input("送信先 GAS URL", value=secret_gas)


# ==========================================
# データ取得実行
# ==========================================
raw_dfs = []
load_errors = []

if csv_urls_input.strip():
    for u in csv_urls_input.strip().splitlines():
        if u.strip():
            try:
                raw_dfs.append(load_csv_from_url(u))
            except Exception as e:
                load_errors.append(f"URL読み込みエラー ({u[:30]}...): {e}")

if uploaded_files:
    for f in uploaded_files:
        try:
            raw_dfs.append(pd.read_csv(f))
        except Exception as e:
            load_errors.append(f"ファイル読み込みエラー ({f.name}): {e}")

for err in load_errors:
    st.sidebar.error(err)

df_all = normalize_dataframe(raw_dfs, deduplicate=deduplicate)


# ==========================================
# メイン画面（タブ切り替え）
# ==========================================
st.title("📚 統合読書ログ ダッシュボード")

tab_dash, tab_today, tab_bw, tab_logs = st.tabs(
    ["📊 統合ダッシュボード", "📅 今日のログ", "➕ BOOK☆WALKER 記録追加", "📋 履歴一覧・検索"]
)

# ------------------------------------------
# タブ1: 統合ダッシュボード
# ------------------------------------------
with tab_dash:
    if df_all.empty:
        st.info(
            "👈 左のサイドバーにスプレッドシートの「ウェブに公開（CSV）」URLを入力するか、CSVファイルをアップロードするとグラフが表示されます。"
        )
    else:
        today_jst = datetime.now(JST).date()
        this_month_start = today_jst.replace(day=1)
        prev_month_end = this_month_start - timedelta(days=1)
        prev_month_start = prev_month_end.replace(day=1)

        valid_dates = df_all["日付"].dropna()
        if not valid_dates.empty:
            min_d, max_d = valid_dates.min(), valid_dates.max()
        else:
            min_d, max_d = this_month_start, today_jst

        # --- 前回選択した集計期間を URL クエリパラメータから復元 ---
        if "dash_date_input" not in st.session_state:
            qp_mode = st.query_params.get("period", "")
            qp_start = st.query_params.get("start", "")
            qp_end = st.query_params.get("end", "")

            if qp_mode == "this_month":
                s_val = max(min_d, this_month_start)
                e_val = max(s_val, min(max_d, today_jst))
                st.session_state["dash_date_input"] = (s_val, e_val)
            elif qp_mode == "last_month":
                s_val = max(min_d, prev_month_start)
                e_val = max(s_val, min(max_d, prev_month_end))
                st.session_state["dash_date_input"] = (s_val, e_val)
            elif qp_start and qp_end:
                try:
                    s_d = max(min_d, datetime.strptime(qp_start, "%Y-%m-%d").date())
                    e_d = min(max_d, datetime.strptime(qp_end, "%Y-%m-%d").date())
                    st.session_state["dash_date_input"] = (s_d, e_d) if s_d <= e_d else (min_d, max_d)
                except ValueError:
                    st.session_state["dash_date_input"] = (min_d, max_d)
            else:
                st.session_state["dash_date_input"] = (min_d, max_d)

        f_col1, f_col2 = st.columns([2, 2])
        with f_col1:
            available_sites = list(df_all["媒体"].unique())
            selected_sites = st.multiselect(
                "表示する媒体",
                options=available_sites,
                default=available_sites,
            )
        with f_col2:
            # 1. 先に「集計期間」のカレンダーを表示（左の「表示する媒体」と高さを揃える）
            date_range = st.date_input(
                "集計期間",
                min_value=min_d,
                max_value=max_d,
                key="dash_date_input",
            )

            # 2. その下にクイック切り替えボタン（全期間 / 今月 / 先月）を配置
            def set_period(s_val, e_val, mode):
                st.session_state["dash_date_input"] = (s_val, e_val)
                st.query_params["period"] = mode
                st.query_params.pop("start", None)
                st.query_params.pop("end", None)

            s_this = max(min_d, this_month_start)
            e_this = max(s_this, min(max_d, today_jst))
            s_last = max(min_d, prev_month_start)
            e_last = max(s_last, min(max_d, prev_month_end))

            b_col1, b_col2, b_col3 = st.columns(3)
            with b_col1:
                st.button(
                    "全期間",
                    use_container_width=True,
                    key="btn_all",
                    on_click=set_period,
                    args=(min_d, max_d, "all"),
                )
            with b_col2:
                st.button(
                    "今月",
                    use_container_width=True,
                    key="btn_this_month",
                    on_click=set_period,
                    args=(s_this, e_this, "this_month"),
                )
            with b_col3:
                st.button(
                    "先月",
                    use_container_width=True,
                    key="btn_last_month",
                    on_click=set_period,
                    args=(s_last, e_last, "last_month"),
                )

            # 手動でカレンダー変更した場合も記憶＆URL更新
            if isinstance(date_range, tuple) and len(date_range) == 2:
                cur_qp = st.query_params.get("period", "")
                if cur_qp not in ("all", "this_month", "last_month") or date_range not in (
                    (min_d, max_d),
                    (s_this, e_this),
                    (s_last, e_last),
                ):
                    st.query_params["period"] = "custom"
                    st.query_params["start"] = date_range[0].strftime("%Y-%m-%d")
                    st.query_params["end"] = date_range[1].strftime("%Y-%m-%d")

        df_filtered = df_all[df_all["媒体"].isin(selected_sites)].copy()
        if isinstance(date_range, tuple) and len(date_range) == 2:
            start_d, end_d = date_range
            df_filtered = df_filtered[
                (df_filtered["日付"] >= start_d) & (df_filtered["日付"] <= end_d)
            ]

        total_chars = int(df_filtered["文字数"].sum())
        total_records = len(df_filtered)
        unique_works = df_filtered["作品名"].nunique()
        bunko_equiv = total_chars / 100000

        # 読書ペース指標（読んだ日数ベースの平均＆現在の連続読書日数）
        active_dates = set(df_filtered["日付"].dropna().unique())
        active_days_count = len(active_dates)
        avg_chars_per_active_day = int(total_chars / active_days_count) if active_days_count > 0 else 0
        streak_days = calc_streak(set(df_all["日付"].dropna().unique()))

        k1, k2, k3, k4 = st.columns(4)
        k1.metric("累計読書文字数", f"{total_chars:,} 字")
        k2.metric("文庫本換算（10万字/冊）", f"約 {bunko_equiv:.1f} 冊分")
        k3.metric("読了エピソード / 冊数", f"{total_records:,} 件")
        k4.metric("読んだ作品数", f"{unique_works:,} 作品")

        p1, p2, p3 = st.columns(3)
        p1.metric("読んだ日数", f"{active_days_count:,} 日")
        p2.metric("1日平均（読んだ日ベース）", f"{avg_chars_per_active_day:,} 字 / 日")
        p3.metric("現在の連続読書日数", f"{streak_days:,} 日連続")

        st.divider()

        chart_header_col1, chart_header_col2 = st.columns([3, 1])
        with chart_header_col1:
            st.subheader("📈 読書文字数の推移（媒体別）")
        with chart_header_col2:
            granularity = st.radio("集計単位", ["月別", "日別"], horizontal=True)

        df_valid_time = df_filtered.dropna(subset=["日時"]).copy()
        if not df_valid_time.empty:
            group_col = "年月" if granularity == "月別" else "日付"
            trend_df = (
                df_valid_time.groupby([group_col, "媒体"], as_index=False)["文字数"]
                .sum()
                .sort_values(group_col)
            )
            fig_trend = px.bar(
                trend_df,
                x=group_col,
                y="文字数",
                color="媒体",
                color_discrete_map=SITE_COLORS,
                text_auto=".2s",
                labels={group_col: granularity, "文字数": "文字数"},
            )
            fig_trend.update_layout(barmode="stack", hovermode="x unified", height=400)
            st.plotly_chart(fig_trend, use_container_width=True)
        else:
            st.warning("有効な日時データがないため推移グラフを表示できません。")

        g_col1, g_col2 = st.columns(2)
        with g_col1:
            st.subheader("🌐 媒体別 読書文字数割合")
            site_summary = (
                df_filtered.groupby("媒体", as_index=False)["文字数"]
                .sum()
                .sort_values("文字数", ascending=False)
            )
            fig_site = px.pie(
                site_summary,
                names="媒体",
                values="文字数",
                color="媒体",
                color_discrete_map=SITE_COLORS,
                hole=0.4,
            )
            fig_site.update_traces(textposition="inside", textinfo="percent+label")
            st.plotly_chart(fig_site, use_container_width=True)

        with g_col2:
            st.subheader("🏷️ ジャンル / レーベル別 上位10")
            genre_summary = (
                df_filtered[df_filtered["ジャンル"] != "-"]
                .groupby("ジャンル", as_index=False)["文字数"]
                .sum()
                .sort_values("文字数", ascending=False)
                .head(10)
            )
            if not genre_summary.empty:
                fig_genre = px.bar(
                    genre_summary.sort_values("文字数", ascending=True),
                    x="文字数",
                    y="ジャンル",
                    orientation="h",
                    text_auto=".2s",
                )
                st.plotly_chart(fig_genre, use_container_width=True)
            else:
                st.info("ジャンルデータがありません。")

        # ==========================================
        # 追加要素：詳細ランキング＆日別クロス集計表
        # ==========================================
        st.divider()
        st.subheader("📑 詳細ランキング・日別クロス集計")

        r_col1, r_col2 = st.columns([2, 1])
        with r_col1:
            rank_site_filter = st.radio(
                "ランキング対象の媒体",
                options=["すべて"] + selected_sites,
                horizontal=True,
                key="rank_site_radio",
            )
        with r_col2:
            top_n = st.slider("表示件数（上位）", min_value=5, max_value=50, value=15, step=5)

        if rank_site_filter == "すべて":
            df_rank = df_filtered
        else:
            df_rank = df_filtered[df_filtered["媒体"] == rank_site_filter]

        rtab_work, rtab_author, rtab_genre, rtab_daily = st.tabs(
            ["📖 作品別", "✍️ 作者別", "🏷️ ジャンル別", "📅 日別×媒体別表"]
        )

        # 1. 作品別ランキング
        with rtab_work:
            work_ranking = (
                df_rank.groupby(["媒体", "作品名", "作者名", "ジャンル"], as_index=False)
                .agg(
                    記録数=("文字数", "count"),
                    累計文字数=("文字数", "sum"),
                    最終読書日時=("日時", "max"),
                )
                .sort_values("累計文字数", ascending=False)
                .head(top_n)
                .reset_index(drop=True)
            )
            work_ranking.index += 1
            work_ranking = work_ranking[["媒体", "累計文字数", "記録数", "作品名", "作者名", "ジャンル", "最終読書日時"]]
            st.dataframe(
                work_ranking,
                use_container_width=True,
                column_config={
                    "媒体": st.column_config.TextColumn(width="small"),
                    "累計文字数": st.column_config.NumberColumn(format="%d 字", width="small"),
                    "記録数": st.column_config.NumberColumn(format="%d 件", width="small"),
                    "作品名": st.column_config.TextColumn(width="medium"),
                    "作者名": st.column_config.TextColumn(width="small"),
                    "ジャンル": st.column_config.TextColumn(width="small"),
                },
            )

        # 2. 作者別ランキング
        with rtab_author:
            author_ranking = (
                df_rank[df_rank["作者名"] != "-"]
                .groupby(["媒体", "作者名"], as_index=False)
                .agg(
                    作品数=("作品名", "nunique"),
                    記録数=("文字数", "count"),
                    累計文字数=("文字数", "sum"),
                    最終読書日時=("日時", "max"),
                )
                .sort_values("累計文字数", ascending=False)
                .head(top_n)
                .reset_index(drop=True)
            )
            author_ranking.index += 1
            author_ranking = author_ranking[["媒体", "累計文字数", "作品数", "記録数", "作者名", "最終読書日時"]]
            st.dataframe(
                author_ranking,
                use_container_width=True,
                column_config={
                    "媒体": st.column_config.TextColumn(width="small"),
                    "累計文字数": st.column_config.NumberColumn(format="%d 字", width="small"),
                    "作品数": st.column_config.NumberColumn(format="%d 作品", width="small"),
                    "記録数": st.column_config.NumberColumn(format="%d 件", width="small"),
                    "作者名": st.column_config.TextColumn(width="medium"),
                },
            )

        # 3. ジャンル別ランキング
        with rtab_genre:
            genre_ranking = (
                df_rank[df_rank["ジャンル"] != "-"]
                .groupby(["媒体", "ジャンル"], as_index=False)
                .agg(
                    作品数=("作品名", "nunique"),
                    記録数=("文字数", "count"),
                    累計文字数=("文字数", "sum"),
                )
                .sort_values("累計文字数", ascending=False)
                .head(top_n)
                .reset_index(drop=True)
            )
            genre_ranking.index += 1
            genre_ranking = genre_ranking[["媒体", "累計文字数", "作品数", "記録数", "ジャンル"]]
            st.dataframe(
                genre_ranking,
                use_container_width=True,
                column_config={
                    "媒体": st.column_config.TextColumn(width="small"),
                    "累計文字数": st.column_config.NumberColumn(format="%d 字", width="small"),
                    "作品数": st.column_config.NumberColumn(format="%d 作品", width="small"),
                    "記録数": st.column_config.NumberColumn(format="%d 件", width="small"),
                    "ジャンル": st.column_config.TextColumn(width="medium"),
                },
            )

        # 4. 日別×媒体別クロス集計表（スプレッドシート風）
        with rtab_daily:
            if not df_valid_time.empty:
                pivot_df = pd.pivot_table(
                    df_valid_time,
                    index="日付",
                    columns="媒体",
                    values="文字数",
                    aggfunc="sum",
                    fill_value=0,
                ).sort_index(ascending=False)
                pivot_df["合計"] = pivot_df.sum(axis=1)

                st.caption(
                    f"表示期間 合計: {int(pivot_df['合計'].sum()):,} 字（全 {len(pivot_df)} 日分）"
                )
                st.dataframe(
                    pivot_df.style.format("{:,}"),
                    use_container_width=True,
                    height=450,
                )
            else:
                st.info("有効な日時データがありません。")


# ------------------------------------------
# タブ2: 今日のログ（日次専用ビュー）
# ------------------------------------------
with tab_today:
    today_jst = datetime.now(JST).date()

    head_col1, head_col2 = st.columns([3, 1])
    with head_col1:
        st.subheader("📅 今日の読書ログ")
    with head_col2:
        target_date = st.date_input("表示する日付", value=today_jst, key="today_tab_date")

    if df_all.empty:
        st.info("データがありません。サイドバーからCSVを設定してください。")
    else:
        df_day = df_all[df_all["日付"] == target_date].copy()
        prev_date = target_date - timedelta(days=1)
        df_prev = df_all[df_all["日付"] == prev_date]

        day_chars = int(df_day["文字数"].sum())
        prev_chars = int(df_prev["文字数"].sum())
        diff_chars = day_chars - prev_chars

        day_records = len(df_day)
        day_works = df_day["作品名"].nunique()
        day_bunko = day_chars / 100000

        m1, m2, m3, m4 = st.columns(4)
        m1.metric(
            f"{target_date.strftime('%m/%d')} の読書文字数",
            f"{day_chars:,} 字",
            delta=f"{diff_chars:+,} 字（前日比）",
        )
        m2.metric("文庫本換算（10万字/冊）", f"約 {day_bunko:.2f} 冊分")
        m3.metric("読了エピソード / 冊数", f"{day_records:,} 件")
        m4.metric("読んだ作品数", f"{day_works:,} 作品")

        st.divider()

        if df_day.empty:
            st.info(f"{target_date.strftime('%Y年%m月%d日')} の読書記録はまだありません。")
        else:
            d_col1, d_col2 = st.columns(2)
            with d_col1:
                st.markdown("#### 🌐 媒体別 文字数")
                day_site = (
                    df_day.groupby("媒体", as_index=False)["文字数"]
                    .sum()
                    .sort_values("文字数", ascending=True)
                )
                fig_day_site = px.bar(
                    day_site,
                    x="文字数",
                    y="媒体",
                    color="媒体",
                    color_discrete_map=SITE_COLORS,
                    orientation="h",
                    text_auto=",",
                )
                fig_day_site.update_layout(showlegend=False, height=280, margin=dict(t=10, b=10))
                st.plotly_chart(fig_day_site, use_container_width=True)

            with d_col2:
                st.markdown("#### 📖 この日に読んだ作品別内訳")
                day_works_df = (
                    df_day.groupby(["媒体", "作品名"], as_index=False)
                    .agg(件数=("文字数", "count"), 合計文字数=("文字数", "sum"))
                    .sort_values("合計文字数", ascending=False)
                    .reset_index(drop=True)
                )
                day_works_df.index += 1
                day_works_df = day_works_df[["媒体", "合計文字数", "件数", "作品名"]]
                st.dataframe(
                    day_works_df,
                    use_container_width=True,
                    height=280,
                    column_config={
                        "媒体": st.column_config.TextColumn(width="small"),
                        "合計文字数": st.column_config.NumberColumn(format="%d 字", width="small"),
                        "件数": st.column_config.NumberColumn(format="%d 件", width="small"),
                        "作品名": st.column_config.TextColumn(width="medium"),
                    },
                )

            st.markdown("#### 🕒 タイムライン履歴（新しい順）")
            df_day["時刻"] = df_day["日時"].dt.strftime("%H:%M").fillna("-")
            day_cols = ["時刻", "媒体", "文字数", "作品名", "タイトル", "作者名", "ジャンル", "URL"]
            st.dataframe(
                df_day[day_cols],
                use_container_width=True,
                hide_index=True,
                column_config={
                    "時刻": st.column_config.TextColumn(width="small"),
                    "媒体": st.column_config.TextColumn(width="small"),
                    "文字数": st.column_config.NumberColumn(format="%d 字", width="small"),
                    "作品名": st.column_config.TextColumn(width="medium"),
                    "タイトル": st.column_config.TextColumn(width="medium"),
                    "作者名": st.column_config.TextColumn(width="small"),
                    "ジャンル": st.column_config.TextColumn(width="small"),
                    "URL": st.column_config.LinkColumn("URL", width="small"),
                },
            )


# ------------------------------------------
# タブ3: BOOK☆WALKER 記録追加
# ------------------------------------------
with tab_bw:
    st.subheader("📖 BOOK☆WALKER 作品情報の取得と記録")
    st.caption(
        "一度検索または記録した本は自動的に記憶され、下のプルダウンからいつでも呼び出せます。続きのページから読む場合も自動で次のページをセットします。"
    )

    if "bw_remembered_books" not in st.session_state:
        st.session_state["bw_remembered_books"] = {}

    if "bw_data" not in st.session_state:
        st.session_state["bw_data"] = {
            "workTitle": "",
            "author": "-",
            "genre": "BOOK☆WALKER",
            "pages": 250,
            "cpp": 420,
            "lastEndPage": 0,
            "url": "",
        }

    remembered_books = extract_remembered_books(df_all)

    if remembered_books:
        book_options = ["（新規URLから検索 / 手動入力）"] + list(remembered_books.keys())
        selected_book = st.selectbox(
            "📚 記憶済みの本から呼び出す（過去ログ＆検索履歴から自動取得）",
            options=book_options,
            key="bw_saved_book_selector",
        )
        if selected_book != "（新規URLから検索 / 手動入力）":
            if st.session_state.get("last_selected_saved_book") != selected_book:
                chosen = remembered_books[selected_book]
                st.session_state["bw_data"] = chosen.copy()
                st.session_state["last_selected_saved_book"] = selected_book
                st.session_state["bw_url_input"] = chosen.get("url", "")
                last_end = int(chosen.get("lastEndPage", 0))
                tot_p = max(1, int(chosen.get("pages", 250)))
                if 0 < last_end < tot_p:
                    st.session_state["bw_start_page"] = last_end + 1
                    st.session_state["bw_end_page"] = tot_p
                else:
                    st.session_state["bw_start_page"] = 1
                    st.session_state["bw_end_page"] = tot_p
                st.session_state["bw_custom_cpp"] = int(chosen.get("cpp", 420))
        else:
            st.session_state["last_selected_saved_book"] = None

    bw_url = st.text_input(
        "作品詳細ページ URL",
        key="bw_url_input",
        placeholder="https://bookwalker.jp/deXXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX/",
    )

    col_fetch1, col_fetch2 = st.columns([1, 4])
    with col_fetch1:
        fetch_clicked = st.button("🔍 情報を取得", use_container_width=True)

    if bw_url and (fetch_clicked or st.session_state.get("last_bw_url") != bw_url):
        if "bookwalker.jp" not in bw_url:
            st.warning("BOOK☆WALKER (`bookwalker.jp`) のURLを入力してください。")
        else:
            with st.spinner("BOOK☆WALKERから書誌情報を取得しています..."):
                try:
                    fetched = fetch_bookwalker_info(bw_url)
                    st.session_state["bw_data"] = fetched
                    st.session_state["last_bw_url"] = bw_url
                    st.session_state["bw_start_page"] = 1
                    st.session_state["bw_end_page"] = max(1, int(fetched["pages"] or 250))
                    if fetched["workTitle"] and fetched["workTitle"] != "タイトル不明":
                        st.session_state["bw_remembered_books"][fetched["workTitle"]] = fetched.copy()
                except Exception as e:
                    st.error(f"ページの取得に失敗しました: {e}")

    bw_data = st.session_state["bw_data"]
    total_book_pages = max(1, int(bw_data.get("pages") or 250))

    c1, c2 = st.columns(2)
    with c1:
        in_title = st.text_input("作品名（巻数含む）", value=bw_data["workTitle"])
        in_author = st.text_input("作者名", value=bw_data["author"])
        in_genre = st.text_input("ジャンル / レーベル", value=bw_data["genre"])
        in_note = st.text_input(
            "タイトル列メモ（空欄なら「〇P〜〇P（全〇P中）」を自動入力）",
            value="",
        )

    with c2:
        p_col1, p_col2, p_col3 = st.columns(3)
        with p_col1:
            start_page = st.number_input(
                "開始ページ",
                min_value=1,
                max_value=5000,
                value=st.session_state.get("bw_start_page", 1),
                step=1,
            )
        with p_col2:
            end_page = st.number_input(
                "終了ページ",
                min_value=1,
                max_value=5000,
                value=st.session_state.get("bw_end_page", total_book_pages),
                step=1,
            )
        with p_col3:
            book_total_pages = st.number_input(
                "本の総ページ数",
                min_value=1,
                max_value=5000,
                value=total_book_pages,
                step=1,
            )

        preset_label = st.selectbox(
            "書籍タイプ（1ページあたりの換算目安）",
            options=[
                "ライトノベル（420字 / ページ）",
                "一般文芸・文庫（500字 / ページ）",
                "新書・ビジネス書（550字 / ページ）",
                "コミック（80字 / ページ）",
                "カスタム（下の数値を使用）",
            ],
        )
        preset_map = {
            "ライトノベル（420字 / ページ）": 420,
            "一般文芸・文庫（500字 / ページ）": 500,
            "新書・ビジネス書（550字 / ページ）": 550,
            "コミック（80字 / ページ）": 80,
            "カスタム（下の数値を使用）": st.session_state.get("bw_custom_cpp", 420),
        }
        custom_cpp = st.number_input(
            "換算文字数（1ページあたり・微調整可）",
            min_value=1,
            max_value=2000,
            value=preset_map[preset_label],
            step=10,
        )
        in_date = st.date_input("読書日（読了日）", value=datetime.now(JST).date())

    if end_page < start_page:
        st.error("終了ページは開始ページ以上の数値を指定してください。")
        read_pages = 0
    else:
        read_pages = int(end_page - start_page + 1)

    cpp = custom_cpp
    est_chars = int(read_pages * cpp)

    if start_page == 1 and end_page == book_total_pages:
        auto_title_str = f"読了: 全{book_total_pages}ページ（{cpp}字/P換算）"
    else:
        auto_title_str = f"{start_page}P〜{end_page}P（{read_pages}P分 / 全{book_total_pages}P・{cpp}字/P換算）"

    st.info(
        f"📊 **今回の記録内容:** `{read_pages}` ページ分（{start_page}P → {end_page}P） ＝ **`{est_chars:,}` 文字** ｜ 記録タイトル: `{in_note.strip() or auto_title_str}`"
    )

    if st.button("✅ この内容でスプレッドシートに記録する", type="primary", disabled=(read_pages <= 0)):
        if not in_title.strip():
            st.error("作品名を入力してください。")
        elif not gas_url_input.strip():
            st.error("サイドバーに送信先 GAS URL を設定してください。")
        else:
            now_dt = datetime.now(JST)
            if in_date == now_dt.date():
                rec_dt = now_dt
            else:
                rec_dt = datetime.combine(in_date, datetime.min.time().replace(hour=12), tzinfo=JST)

            clean_title = in_title.strip()
            clean_url = (bw_url or bw_data.get("url") or "-").strip()

            entry_payload = {
                "workTitle": clean_title,
                "author": in_author.strip() or "-",
                "genre": in_genre.strip() or "BOOK☆WALKER",
                "title": in_note.strip() or auto_title_str,
                "count": est_chars,
                "url": clean_url,
                "recordedAt": int(rec_dt.timestamp() * 1000),
                "site": "bookwalker",
            }

            with st.spinner("スプレッドシートへ送信中..."):
                ok, msg = send_to_gas(gas_url_input, entry_payload)
            if ok:
                st.success(f"{msg}（{clean_title} / {start_page}〜{end_page}P / {est_chars:,}字 / 日付: {in_date}）")
                st.session_state["bw_remembered_books"][clean_title] = {
                    "workTitle": clean_title,
                    "author": in_author.strip() or "-",
                    "genre": in_genre.strip() or "BOOK☆WALKER",
                    "pages": int(book_total_pages),
                    "cpp": int(cpp),
                    "lastEndPage": int(end_page),
                    "url": "" if clean_url == "-" else clean_url,
                }
                if end_page < book_total_pages:
                    st.session_state["bw_start_page"] = end_page + 1
                    st.session_state["bw_end_page"] = book_total_pages
                st.cache_data.clear()
            else:
                st.error(msg)


# ------------------------------------------
# タブ4: 履歴一覧・検索
# ------------------------------------------
with tab_logs:
    st.subheader("📋 全記録一覧・検索")
    if df_all.empty:
        st.info("データがありません。")
    else:
        search_kw = st.text_input("キーワード検索（作品名・作者名・タイトル・ジャンル）", "")
        df_search = df_all.copy()
        if search_kw.strip():
            kw = search_kw.strip().lower()
            mask = (
                df_search["作品名"].str.lower().str.contains(kw, na=False)
                | df_search["作者名"].str.lower().str.contains(kw, na=False)
                | df_search["タイトル"].str.lower().str.contains(kw, na=False)
                | df_search["ジャンル"].str.lower().str.contains(kw, na=False)
            )
            df_search = df_search[mask]

        st.caption(f"該当件数: {len(df_search):,} 件 / 合計: {int(df_search['文字数'].sum()):,} 字")

        df_search["読書日時"] = df_search["日時"].dt.strftime("%Y/%m/%d %H:%M").fillna("-")
        display_cols = ["読書日時", "媒体", "文字数", "作品名", "タイトル", "作者名", "ジャンル", "URL"]
        st.dataframe(
            df_search[display_cols],
            use_container_width=True,
            height=500,
            column_config={
                "読書日時": st.column_config.TextColumn(width="medium"),
                "媒体": st.column_config.TextColumn(width="small"),
                "文字数": st.column_config.NumberColumn(format="%d 字", width="small"),
                "作品名": st.column_config.TextColumn(width="medium"),
                "タイトル": st.column_config.TextColumn(width="medium"),
                "作者名": st.column_config.TextColumn(width="small"),
                "ジャンル": st.column_config.TextColumn(width="small"),
                "URL": st.column_config.LinkColumn("URL", width="small"),
            },
        )

        csv_bytes = df_search[display_cols].to_csv(index=False).encode("utf-8-sig")
        st.download_button(
            label="📥 表示中のデータをCSVでダウンロード",
            data=csv_bytes,
            file_name=f"reading_log_merged_{datetime.now(JST).strftime('%Y%m%d')}.csv",
            mime="text/csv",
        )