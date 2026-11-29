"use strict";

const wakeActions = {review_task: "任务复核", step_x_discovery: "续跑 X 搜索"};
const wakeStates = {scheduled: "待唤醒", running: "处理中", ready: "待处理", attention: "需检查",
  paused: "已暂停", completed: "已完成"};
const wakeReasons = {task_due_for_review: "请核对任务和原帖", task_advanced: "任务状态已更新",
  review_window_elapsed: "原任务复核窗口已结束", task_missing: "原任务已不存在",
  wake_interrupted: "服务中断，请核对后续跑", query_backoff: "等待搜索退避结束",
  aurax_realtime_discovery_window: "等待实时搜索窗口", batch_running: "原搜索批次正在读取",
  visible_no_results: "页面显示无结果", browser_window_not_exhaustive: "已保存可见搜索结果"};
const wakeControls = {
  scheduled: [["pause", "暂停"]],
  paused: [["resume", "恢复"]],
  ready: [["acknowledge", "标为已处理"]],
  attention: [["resume", "重试"], ["acknowledge", "标为已处理"]],
};
let wakeListLoading = false;

async function refreshLocalWakes() {
  if (wakeListLoading) return;
  wakeListLoading = true;
  try {
    const {jobs} = await api("/local/wakes");
    const due = jobs.filter(j => j.state === "ready" || j.state === "attention").length;
    $("#local-wake-count").textContent = due ? String(due) : "";
    const list = $("#wake-list");
    if (!list) return;
    list.innerHTML = jobs.map(job => {
      const taskLink = job.action === "review_task"
        ? `<a href="#tasks/${encodeURIComponent(job.target_id)}">${esc(job.target_name)}</a>`
        : esc(job.target_name);
      const result = job.result;
      const reason = wakeReasons[result.reason] || result.reason || "";
      const shortlist = result.shortlist
        ? ` · 已观察 ${result.shortlist.unique_observed} · 剩余 ${result.shortlist.remaining}` : "";
      const controls = (wakeControls[job.state] || []).map(([action, label]) =>
        `<button type="button" class="secondary compact" data-wake-id="${esc(job.id)}" data-wake-action="${action}">${label}</button>`).join(" ");
      return `<p>${taskLink} · ${esc(wakeActions[job.action])} · ${esc(wakeStates[job.state])} · ${fmt(job.due_at)}
        ${reason ? ` · ${esc(reason)}` : ""}${result.observed_count === undefined ? "" : ` · 本次 ${result.observed_count} 条`}
        ${shortlist} ${controls}</p>`;
    }).join("") || "<p>暂无唤醒安排</p>";
  } finally {
    wakeListLoading = false;
  }
}

async function renderWakeWorkbench() {
  $("#main").innerHTML = `<div class="page-head"><div><h1>任务唤醒</h1></div></div>
    <section class="panel"><h2>安排唤醒</h2>
      <form id="wake-schedule"><label>到点动作<select name="action"><option value="review_task">提醒复核任务</option><option value="step_x_discovery">续跑一条 X 搜索</option></select></label>
        <label><span id="wake-target-label">任务 ID</span><input name="target_id" required maxlength="100"></label>
        <label>唤醒时间（北京时间）<input name="due_at" type="datetime-local" required></label>
        <button>安排唤醒</button>
      </form></section>
    <section class="panel"><h2>唤醒记录</h2><div id="wake-list">正在读取…</div></section>`;
  const wakeForm = $("#wake-schedule");
  const wakeAction = wakeForm.elements.action;
  const requestedTask = new URLSearchParams(location.hash.split("?")[1] || "").get("review_task");
  if (requestedTask) wakeForm.elements.target_id.value = requestedTask;
  wakeAction.onchange = () => {
    $("#wake-target-label").textContent = wakeAction.value === "review_task" ? "任务 ID" : "X 搜索批次 ID";
  };
  wakeForm.onsubmit = (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(wakeForm));
    busy(event.submitter, async () => {
      await api("/local/wakes", "POST", {...data, target_id: data.target_id.trim(), due_at: data.due_at + ":00+08:00"});
      wakeForm.elements.due_at.value = "";
      toast("已安排本机唤醒");
      await refreshLocalWakes();
    });
  };
  $("#wake-list").onclick = (event) => {
    const button = event.target.closest("[data-wake-action]");
    if (!button) return;
    busy(button, async () => {
      await api("/local/wakes/" + encodeURIComponent(button.dataset.wakeId), "POST", {
        action: button.dataset.wakeAction,
      });
      await refreshLocalWakes();
    });
  };
  try {
    await refreshLocalWakes();
  } catch (error) {
    const list = $("#wake-list");
    if (list) list.textContent = error.message;
  }
}

async function renderLocalOperations() {
  const view = await api("/local/overview");
  const noticeLabels = {executor_not_claimed: "到点后尚未领取", desktop_executor_offline: "桌面执行端尚未连接",
    delivery_deadline_approaching: "执行窗口即将结束", delivery_incomplete: "本批执行已结束，请核对交付结果",
    task_paused: "任务已暂停", discovery_blocked: "搜索等待连接恢复", discovery_exhausted: "查询已完成，目标数量仍不足"};
  $("#main").innerHTML = `<div class="page-head"><div><h1>本机运行</h1><p>查看任务进展、桌面接单和搜索准备工作。</p></div><button id="local-refresh">刷新</button></div>
    <p>当前发行 ${esc(view.runtime.release_id)} · ${esc(view.runtime.source_fingerprint.slice(0, 12))}</p>
    <p><a href="#wake">管理任务唤醒</a></p>
    <section class="panel"><h2>待处理</h2>${view.notices.filter(n => !n.resolved_at).map(n =>
      `<p>${view.tasks.some(t => t.id === n.object_id) ? `<a href="#tasks/${encodeURIComponent(n.object_id)}">${esc(n.object_id)}</a>` : esc(n.object_id)} · ${esc(noticeLabels[n.reason] || n.reason)} · ${fmt(n.last_seen)}${n.details.next_check_at ? ` · 下次检查 ${fmt(n.details.next_check_at)}` : ""}</p>`).join("") || "<p>当前没有停滞通知。</p>"}</section>
    <section class="panel"><h2>连接诊断</h2>${view.accounts.map(a => `<p>${esc(a.label)} · ${esc(a.stage || a.connection_state || "待核验")} · ${esc(a.reason || "")} · 最近检查 ${a.checked_at ? fmt(a.checked_at) : "未知"}${a.outbound_block ? `<span>发送限制 ${esc(a.outbound_block.reason)} · 首次记录 ${fmt(a.outbound_block.since)}</span>` : ""}</p>`).join("")}</section>
    <section class="panel"><h2>桌面执行端</h2>${view.executors.map(e =>
      `<p>${esc(e.account_id)} · ${esc(e.browser)} · ${e.online ? "在线" : "等待浏览器连接"} · ${e.heartbeat_at ? fmt(e.heartbeat_at) : "尚未回报"}</p>`).join("") || "<p>尚无执行端登记。</p>"}
      <form id="executor-enroll"><label>已登记账号<select name="account_id">${state.accounts.filter(a =>
        a.mode === "live" && a.execution_backend === "desktop").map(a => `<option value="${esc(a.id)}">${esc(a.label)}</option>`).join("")}</select></label><button>生成本机执行端扩展</button></form><p id="executor-directory"></p></section>
    <section class="panel"><h2>发现进度</h2>${view.discovery.map(d =>
      `<p>${esc(d.batch_id)} · 发现 ${d.unique_found} · 已复核 ${d.qualified}/${d.target_count} · ${esc(d.state)}</p>`).join("")}
      <form id="discovery-goal"><label>已建搜索批次<input name="batch_id" required></label><label>目标数<input name="target_count" type="number" min="1" max="10000" value="25" required></label><button>保存并继续只读搜索</button></form></section>
    <section class="panel"><h2>推广实验</h2><form id="experiment-create"><label>实验名称<input name="name" required></label><label>产品标识<input name="project_id" required placeholder="aurax"></label><label>产品类型<select name="product_kind"><option value="app">应用</option><option value="website">独立站</option></select></label><label>增长目标 ID（可选）<input name="growth_goal_id"></label><button>创建实验</button></form>
      <div id="experiment-list">${view.experiments.map(e => `<button class="text-button" data-experiment="${esc(e.id)}">${esc(e.name)}</button>`).join("")}</div><pre id="experiment-report"></pre>
      <form id="demand-evidence"><label>已保存条目 ID<input name="item_id" required></label><label>实验<select name="experiment_id">${view.experiments.map(e => `<option value="${esc(e.id)}">${esc(e.name)}</option>`).join("")}</select></label>
      <label>回复策略<input name="variant" required></label><label>原帖地址<input name="source_url" type="url" required></label><label>原帖依据<textarea name="source_quote" required></textarea></label>
      <label>具体需求<textarea name="need" required></textarea></label><label>对应产品价值<textarea name="product_value" required></textarea></label><label>语言<input name="language" required></label>
      <label>当前版本号<input name="expected_revision" type="number" value="0" min="0" required></label><button>保存需求依据</button></form></section>`;
  $("#local-refresh").onclick = () => renderLocalOperations().catch(error => toast(error.message, "error"));
  const submit = (id, callback) => {$(id).onsubmit = async (event) => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("button");
    button.disabled = true;
    try {await callback(Object.fromEntries(new FormData(event.currentTarget)));} catch (error) {
      toast(error.message, "error");
    } finally {button.disabled = false;}
  };};
  submit("#executor-enroll", async (data) => {
    const result = await api("/local/desktop/" + encodeURIComponent(data.account_id) + "/enroll", "POST");
    $("#executor-directory").textContent = "扩展目录 " + result.extension_directory + "。在该账号原浏览器加载后等待连接回报。";
  });
  submit("#discovery-goal", async (data) => {
    await api("/local/discovery/goals", "POST", {...data, target_count: Number(data.target_count), enabled: true});
    await renderLocalOperations();
  });
  submit("#experiment-create", async (data) => {
    await api("/local/experiments", "POST", data);
    await renderLocalOperations();
  });
  submit("#demand-evidence", async (data) => {
    const result = await api("/local/evidence", "PUT", {...data, expected_revision: Number(data.expected_revision)});
    toast("已保存版本 " + result.revision);
    $("#demand-evidence [name=expected_revision]").value = result.revision;
  });
  document.querySelectorAll("[data-experiment]").forEach(button => {
    button.onclick = async () => {
      try {
        const report = await api("/local/experiments/" + encodeURIComponent(button.dataset.experiment));
        $("#experiment-report").textContent = JSON.stringify(report.variants, null, 2);
      } catch (error) {toast(error.message, "error");}
    };
  });
}

setInterval(() => {
  if (!document.hidden && ($("#wake-list") || state.overview.worker !== undefined)) {
    refreshLocalWakes().catch(() => {});
  }
}, 15000);
