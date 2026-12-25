"""Streamlit interface for EventOS scheduling and human confirmation."""

import json
from uuid import uuid4

import streamlit as st

from eventos.__main__ import DEMO_DIRECTORY
from eventos.agent import Agent
from eventos.dashboard import render_dashboard
from eventos.llm import MODEL, OllamaRouter
from eventos.roster import FIELDS, EventOSError, load_directory, load_roster
from eventos.state import Confirmation, RosterStore, Snapshot, StateError, state_db_path

EXAMPLES = {
    "臨時缺席": "S03 下午兩點的報到工作無法出席，請幫我找人代班。",
    "檢查全表": "檢查目前排班",
    "無人可替補": "S06 在 P09 缺席，請找替補",
    "資訊不足": "S03 缺席，請找人代班",
}


def render_inspection(report: dict) -> None:
    with st.expander("排班檢查", expanded=True):
        if report["hard_issues"]:
            st.table([{"人員": item["staff_id"], "崗位": "、".join(item["position_ids"]), "違規": item["message"]}
                      for item in report["hard_issues"]])
        else:
            st.write("未發現硬性違規。")
        if report["shortages"]:
            st.table([{"崗位": gap["position_id"], "需求": gap["required_count"],
                       "有效人數": gap["valid_count"], "缺員": gap["missing_count"]}
                      for gap in report["shortages"]])
        else:
            st.write("各崗位皆達最低人數。")


def render_result(result: dict, version: int) -> None:
    st.subheader("調度結果")
    st.caption(f"依排班 v{version} 產生")
    status = result["status"]
    if status == "model_error":
        st.error(result["message"])
    elif status in ("clarification", "no_replacement"):
        st.warning(result["message"])
    else:
        st.success(result["message"])
    if "search" in result:
        search = result["search"]
        start = search["start_at"].replace("T", " ")[:16]
        end = search["end_at"].replace("T", " ")[:16]
        st.caption(f"{search['position_id']}｜{start} 至 {end}｜技能 {search['required_skill'] or '不限'}")
        if result["proposals"]:
            st.table([{"缺席人員": proposal["remove"]["staff_id"], "建議替補": proposal["replacement_id"],
                       "崗位": proposal["add"]["position_id"], "驗證": proposal["message"]}
                      for proposal in result["proposals"]])
        with st.expander("排除人員與原因", expanded=status == "no_replacement"):
            excluded = [{"人員": item["staff_id"], "原因": "、".join(item["reasons"])}
                        for item in search["excluded"]]
            excluded.extend({"人員": item["replacement_id"], "原因": item["message"]}
                            for item in result["rejected"])
            st.table(excluded)
    if "inspection" in result:
        st.caption(f"排班 v{version} 檢查結果")
        render_inspection(result["inspection"])
    with st.expander("Agent 執行追蹤"):
        for entry in result["trace"]:
            st.markdown(f"**{entry['stage']}**" + (f" · `{entry['tool']}`" if "tool" in entry else ""))
            if "message" in entry:
                st.write(entry["message"])
            else:
                st.json({key: value for key, value in entry.items() if key not in ("stage", "tool")}, expanded=False)
    st.download_button("下載執行紀錄", json.dumps(result, ensure_ascii=False, indent=2),
                       file_name="eventos-trace.json", mime="application/json")


def apply_example(request: str) -> None:
    st.session_state.request = request
    st.session_state.pop("review", None)


def render_current(snapshot: Snapshot) -> None:
    with st.expander(f"目前指派與變更紀錄 · v{snapshot.version}"):
        st.table([{"崗位": item.position_id, "人員": item.staff_id} for item in snapshot.roster.assignments])
        st.markdown("**已確認的異動**")
        if snapshot.changes:
            st.table([
                {"版本": f"v{item.version}", "崗位": item.position_id, "原指派": item.absent_id,
                 "替補": item.replacement_id, "確認時間": item.confirmed_at}
                for item in reversed(snapshot.changes)
            ])
        else:
            st.caption("尚無已確認的異動。")


def queue_confirmation() -> None:
    review = st.session_state.review
    operation_id = review["operation_id"]
    person = st.session_state[f"replacement-{operation_id}"]
    st.session_state.pending_confirmation = (review, person)


def confirm_replacement(store: RosterStore, review: dict, person: str) -> None:
    target = review["result"]["target"]
    selection = Confirmation(store.dataset_id, review["version"], review["operation_id"],
                             target["position_id"], target["staff_id"], person)
    try:
        if person not in [proposal["replacement_id"] for proposal in review["result"]["proposals"]]:
            raise StateError("invalid_plan", "請選擇已驗證的替補方案。")
        change = store.confirm(selection)
    except StateError as error:
        review["error"] = str(error)
    else:
        review["operation_id"] = None
        review.pop("error", None)
        review["message"] = f"已更新至 v{change.version}。{change.position_id} 由 {change.replacement_id} 接替 {change.absent_id}。"


def cancel_replacement() -> None:
    review = st.session_state.review
    review["operation_id"] = None
    review.pop("error", None)
    review["message"] = "已取消本次方案。"


def render_confirmation(store: RosterStore, snapshot: Snapshot, review: dict) -> None:
    operation_id = review["operation_id"]
    result = review["result"]
    st.subheader("確認排班異動")
    is_stale = snapshot.version != review["version"]
    if is_stale:
        st.warning(f"排班已更新至 v{snapshot.version}。請重新執行調度以取得新方案。")
    if review.get("error"):
        st.error(review["error"])
    st.radio("選擇替補人員", [item["replacement_id"] for item in result["proposals"]],
             horizontal=True, key=f"replacement-{operation_id}", disabled=is_stale)
    confirm, cancel = st.columns(2)
    confirm.button("確認並更新排班", type="primary", disabled=is_stale,
                   on_click=queue_confirmation)
    cancel.button("取消方案", on_click=cancel_replacement)


st.set_page_config(page_title="EventOS｜活動人力調度", page_icon=None, layout="wide")
st.title("EventOS")
st.write("檢查活動排班、查看人力缺口，並在確認後更新替補指派。")

with st.sidebar:
    st.header("排班資料")
    source = st.radio("資料來源", ("示範資料", "上傳 CSV"))
    uploads = {}
    if source == "上傳 CSV":
        for filename in FIELDS:
            upload = st.file_uploader(filename, type="csv", key=filename)
            if upload is not None:
                uploads[filename] = upload.getvalue()
    st.caption(f"需求解析使用本機 Ollama 模型 {MODEL}。")

try:
    initial = load_directory(DEMO_DIRECTORY) if source == "示範資料" else load_roster(uploads)
    store = RosterStore(state_db_path(), initial)
    snapshot = store.snapshot()
except EventOSError as error:
    st.session_state.pop("pending_confirmation", None)
    st.session_state.pop("review", None)
    st.error(str(error))
    st.stop()

context = (store.dataset_id, str(store.path.resolve()))
review = st.session_state.get("review")
pending = st.session_state.pop("pending_confirmation", None)
if review and review["context"] != context:
    st.session_state.pop("review")
    review = None
    st.warning("排班資料或儲存位置已切換，請重新執行調度。")
if review and review.get("request") != st.session_state.get("request"):
    if review["operation_id"]:
        st.info("排班需求已變更，請重新執行調度。")
    st.session_state.pop("review")
    review = None
if pending and review and review is pending[0]:
    confirm_replacement(store, review, pending[1])
    snapshot = store.snapshot()

roster = snapshot.roster
columns = st.columns(3)
columns[0].metric("工作人員", len(roster.staff))
columns[1].metric("崗位", len(roster.positions))
columns[2].metric("現有指派", len(roster.assignments))
render_current(snapshot)

st.subheader("排班需求")
if source == "示範資料":
    for column, (label, request) in zip(st.columns(len(EXAMPLES)), EXAMPLES.items()):
        column.button(label, on_click=apply_example, args=(request,), width="stretch")

request = st.text_area("輸入排班檢查或代班需求", key="request", max_chars=1000,
                       placeholder="例如：S03 在 P05 缺席，請找人代班")
submitted = st.button("執行調度", type="primary")

if submitted:
    try:
        router = OllamaRouter.from_environment()
    except EventOSError as error:
        result = {
            "status": "model_error", "error_code": error.code, "message": str(error),
            "trace": [
                {"stage": "User Input", "request": request.strip()},
                {"stage": "Decision", "mode": "model_error", "error_code": error.code},
                {"stage": "Final", "status": "model_error", "message": str(error)},
            ],
        }
    else:
        result = Agent(router).run(request, roster)
    result["roster_version"] = snapshot.version
    review = {
        "context": context,
        "request": request,
        "version": snapshot.version,
        "result": result,
        "operation_id": uuid4().hex if result["status"] == "proposed" else None,
    }
    st.session_state.review = review
if review:
    if review.get("message"):
        st.info(review["message"])
    render_result(review["result"], review["version"])
    if review["operation_id"]:
        render_confirmation(store, snapshot, review)

render_dashboard(snapshot)
