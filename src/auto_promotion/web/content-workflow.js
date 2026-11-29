"use strict";

function workflowBeijingTime(value) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date(value));
  const fields = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${fields.year}-${fields.month}-${fields.day}T${fields.hour}:${fields.minute}`;
}

async function renderContentWorkflow() {
  const intro = heading(
    "内容创作",
    "从研究到成品，再交接为可核对的 Auto Promotion 任务。创建草稿不会发布。",
    '<a class="button secondary" href="http://127.0.0.1:8788/" target="_blank" rel="noopener noreferrer">打开内容工作台 ↗</a>',
  );
  let packages, workflowStatus;
  try {
    [packages, workflowStatus] = await Promise.all([
      api("/content-workflow/packages"), api("/content-workflow/status"),
    ]);
  } catch (error) {
    $("#main").innerHTML = intro + `<div class="banner warning"><div><strong>内容工作台尚未连接</strong><p>${esc(error.message)}</p><p>启动本地内容工作台后重新打开此页面。</p></div></div>`;
    return;
  }
  let html = intro + `<div class="banner"><div><strong>成品交接</strong> <span class="badge ${workflowStatus.connected ? "green" : "amber"}">${workflowStatus.connected ? "结果回流已连接" : "结果回流未连接"}</span><p>只显示当前有效版本；正文、素材和账号将按发布包核对。模拟成品只能用于模拟账号。</p><button class="secondary compact" id="wf-connect">${workflowStatus.connected ? "重新检测连接" : "连接发布结果回流"}</button></div></div>`;
  if (!packages.length) html += empty("还没有可交接的成品", "在内容工作台完成内容与质量检查后，成品会显示在这里。");
  for (const p of packages) {
    const binding = p.ap_binding;
    html += `<article class="item-preview"><div class="section-header"><div><strong>${esc(p.title || "未命名成品")}</strong> <span class="badge">${esc(names[p.platform] || p.platform)}</span> ${p.is_test ? '<span class="badge amber">模拟成品</span>' : ""}</div><span class="help">版本 ${esc(p.revision)}</span></div>
      <p class="content-wrap">${esc(p.caption)}</p><p class="help">素材 ${esc(p.assets?.length || 0)} 项 · 目标账号 ${esc(p.account_id)} · 摘要 ${esc(p.digest)}</p>
      <div class="actions">${binding?.task_id ? `<a class="button secondary compact" href="#tasks/${esc(binding.task_id)}">查看任务草稿</a>${!p.is_test ? `<button class="secondary compact" data-wf-bind="${esc(binding.content_id)}">关联已冻结清单</button>` : ""}` : `<button class="secondary compact" data-wf-prepare="${esc(p.task_id)}">创建任务草稿</button>`}</div></article>`;
  }
  $("#main").innerHTML = html;
  $("#wf-connect").onclick = (event) => busy(event.target, async () => {
    await api("/content-workflow/connect", "POST", {});
    await renderContentWorkflow();
    toast("已连接本机 Auto Promotion；后续新运行使用此配置，账号授权仍需分别核验");
  });
  document.querySelectorAll("[data-wf-prepare]").forEach((button) => {
    button.onclick = () => workflowDraftPanel(packages.find((p) => p.task_id === button.dataset.wfPrepare));
  });
  document.querySelectorAll("[data-wf-bind]").forEach((button) => {
    button.onclick = () => busy(button, async () => {
      await api("/content-workflow/" + encodeURIComponent(button.dataset.wfBind) + "/bind", "POST", {});
      toast("已关联冻结清单；启动仍由任务中心控制");
    });
  });
}

function workflowDraftPanel(p) {
  const candidates = state.accounts.filter((a) => a.platform === p.platform &&
    (p.is_test ? a.mode === "simulation" : a.mode === "live" && a.id === p.account_id));
  if (!candidates.length) {
    toast(p.is_test ? "请先准备同平台的模拟账号" : "成品指定的真实账号尚未在 Auto Promotion 中匹配", true);
    return;
  }
  const start = new Date(p.window_start).getTime();
  const end = new Date(p.window_end).getTime();
  const suggested = Math.max(start, Math.min(Date.now() + 10 * 60000, end - 60000));
  openPanel("交接成品为任务草稿", `<p class="help">${p.is_test ? "模拟成品，只能使用模拟账号。" : "将使用成品指定的账号。"} 草稿不会自动启动或发布。</p>
    <label>账号<select id="wf-account">${candidates.map((a) => `<option value="${esc(a.id)}">${esc(a.label)} · ${esc(a.mode === "simulation" ? "模拟" : "真实")}</option>`).join("")}</select></label>
    <label>自有发布目标<input id="wf-target" placeholder="该账号的自有目标 ID 或主页链接" required></label>
    <label>计划时间（北京时间）<input id="wf-time" type="datetime-local" value="${esc(workflowBeijingTime(suggested))}" required></label>
    <p class="help">许可窗口：${esc(fmt(p.window_start))} 至 ${esc(fmt(p.window_end))}（北京时间）</p>
    <label>执行通道<select id="wf-channel"><option value="inherit">跟随当前默认</option><option value="local">本地</option><option value="cloud">在线</option></select></label>
    ${p.platform === "x" ? '<label><input id="wf-local-x" type="checkbox"> 允许此任务通过本机发布自有 X 原创内容</label><p class="help">仅用于所选账号和任务；草稿不会启动发送，账号仍需有效的本机归属。</p>' : ""}
    <label>执行方式<select id="wf-method"><option value="inherit">跟随账号配置</option><option value="api">API</option><option value="browser">浏览器</option></select></label>
    <label>素材 HTTPS 地址<textarea id="wf-urls" placeholder="需要公开素材地址的平台，每项素材按顺序填写一行；本地模拟可留空"></textarea></label>
    ${p.platform === "tiktok" ? '<label>TikTok 可见范围<select id="wf-privacy"><option value="">请选择</option><option value="SELF_ONLY">仅自己</option><option value="FOLLOWER_OF_CREATOR">粉丝</option><option value="MUTUAL_FOLLOW_FRIENDS">互相关注</option><option value="PUBLIC_TO_EVERYONE">公开</option></select></label><label>是否包含 AI 生成素材<select id="wf-ai"><option value="">请选择</option><option value="yes">是</option><option value="no">否</option></select></label>' : ""}
    <div class="actions"><button id="wf-create">创建草稿</button></div>`);
  $("#wf-create").onclick = (event) => busy(event.target, async () => {
    const when = new Date($("#wf-time").value ? $("#wf-time").value + "+08:00" : "");
    if (!Number.isFinite(when.getTime())) throw Error("请选择有效的计划时间");
    if (p.platform === "tiktok" && !$("#wf-ai").value) throw Error("请确认是否包含 AI 生成素材");
    const urls = $("#wf-urls").value.trim();
    const result = await api("/content-workflow/drafts", "POST", {
      task_id: p.task_id, digest: p.digest, account_id: $("#wf-account").value,
      target: $("#wf-target").value.trim(), scheduled_at: when.toISOString(),
      execution_channel: $("#wf-channel").value, execution_method: $("#wf-method").value,
      ...(p.platform === "x" && $("#wf-local-x").checked ? {allow_local_owned_x_posts: true, execution_channel_source: "用户在内容工作台明确选择此任务使用本机发布"} : {}),
      source_urls: urls ? urls.split(/\r?\n/).map((v) => v.trim()) : [],
      ...(p.platform === "tiktok" ? {tiktok_options: {privacy_level: $("#wf-privacy").value}, is_ai_generated: $("#wf-ai").value === "yes"} : {}),
    });
    closePanel();
    await refresh();
    location.hash = "#tasks/" + result.task_id;
    toast("已创建任务草稿，请核对内容与执行条件");
  });
}
