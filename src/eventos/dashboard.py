"""Display the effective roster without calling the language model."""

from collections import defaultdict
from datetime import timezone

import altair as alt
import streamlit as st

from .roster import Roster, TAIPEI
from .state import Snapshot
from .tools import inspect_roster

PAGE_SIZE = 50
STATUS_ORDER = ["人力達標", "有硬性違規", "缺員"]


def dashboard_data(roster: Roster) -> tuple[list[dict], dict]:
    report = inspect_roster(roster)
    shortages = {gap["position_id"]: gap for gap in report["shortages"]}
    invalid = defaultdict(set)
    assigned = defaultdict(list)
    for issue in report["hard_issues"]:
        for position_id in issue["position_ids"]:
            invalid[position_id].add(issue["staff_id"])
    for assignment in roster.assignments:
        assigned[assignment.position_id].append(assignment.staff_id)

    rows = []
    for position_id, position in sorted(
        roster.positions.items(), key=lambda item: (item[1].interval.start, item[1].interval.end, item[0])
    ):
        start = position.interval.start.astimezone(TAIPEI)
        end = position.interval.end.astimezone(TAIPEI)
        staff = assigned[position_id]
        rows.append({
            "崗位": position_id,
            "開始": start.isoformat(sep=" "),
            "結束": end.isoformat(sep=" "),
            # Store Taipei wall time on a UTC axis so the browser cannot shift the labels.
            "start_ms": start.replace(tzinfo=timezone.utc).timestamp() * 1000,
            "end_ms": end.replace(tzinfo=timezone.utc).timestamp() * 1000,
            "技能": position.required_skill or "不限",
            "指派": "、".join(staff) or "—",
            "有效人數": len(staff) - len(invalid[position_id]),
            "需求": position.required_count,
            "缺員": shortages.get(position_id, {}).get("missing_count", 0),
            "狀態": "缺員" if position_id in shortages else "有硬性違規" if invalid[position_id] else "人力達標",
        })
    return rows, report


def render_dashboard(snapshot: Snapshot) -> None:
    rows, report = dashboard_data(snapshot.roster)
    st.subheader(f"人力看板 · v{snapshot.version}")
    minimum = sum(row["需求"] for row in rows)
    missing = sum(row["缺員"] for row in rows)
    covered = len(rows) - len(report["shortages"])
    metrics = st.columns(4)
    metrics[0].metric("人力達標崗位", f"{covered} / {len(rows)}")
    metrics[1].metric("已滿足的最低人力", f"{minimum - missing} / {minimum}")
    metrics[2].metric("缺員人次", missing)
    metrics[3].metric("硬性違規筆數", len(report["hard_issues"]))

    st.markdown("**異常清單**")
    anomalies = [
        {"崗位": "、".join(issue["position_ids"]), "人員": issue["staff_id"], "異常": issue["message"]}
        for issue in report["hard_issues"]
    ]
    anomalies.extend(
        {"崗位": gap["position_id"], "人員": "—", "異常": f"有效 {gap['valid_count']} / 需求 {gap['required_count']}，缺 {gap['missing_count']} 人次。"}
        for gap in report["shortages"]
    )
    if anomalies:
        st.dataframe(anomalies, hide_index=True, width="stretch")
    else:
        st.caption("沒有硬性違規或缺員。")

    st.markdown("**排班時段圖**")
    if not rows:
        st.caption("目前沒有崗位可顯示。")
        return
    st.caption("時間為 UTC+8。圖表依開始時間排序，缺員優先標色。")
    pages = (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE
    page = 1
    if pages > 1:
        page = st.selectbox("時段圖頁次", range(1, pages + 1), format_func=lambda value: f"{value} / {pages}")
    visible = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    chart = alt.Chart(alt.Data(values=visible)).mark_bar(cornerRadius=3).encode(
        x=alt.X("start_ms:T", title="活動時間 (UTC+8)", scale=alt.Scale(type="utc"), axis=alt.Axis(format="%m/%d %H:%M")),
        x2="end_ms:T",
        y=alt.Y("崗位:N", title=None, sort=[row["崗位"] for row in visible]),
        color=alt.Color("狀態:N", scale=alt.Scale(domain=STATUS_ORDER, range=["#16836d", "#bb6918", "#a73546"])),
        tooltip=[
            alt.Tooltip("崗位:N"), alt.Tooltip("開始:N"), alt.Tooltip("結束:N"), alt.Tooltip("技能:N"),
            alt.Tooltip("指派:N"), alt.Tooltip("有效人數:Q"), alt.Tooltip("需求:Q"), alt.Tooltip("缺員:Q"),
        ],
    ).properties(height=max(130, 23 * len(visible)))
    st.altair_chart(chart, width="stretch")
    with st.expander("時段圖資料表"):
        st.dataframe(
            [{key: value for key, value in row.items() if key not in ("start_ms", "end_ms")} for row in visible],
            hide_index=True,
            width="stretch",
        )
