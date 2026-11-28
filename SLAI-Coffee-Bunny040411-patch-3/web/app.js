"use strict";

const byId = (id) => document.getElementById(id);
const money = (cents) => "¥" + (cents / 100).toFixed(2);
const hours = (minutes) => Number((minutes / 60).toFixed(2)) + " 小时";
const nameOf = (id) => id === "agent" ? "排班助手" : state.people[id];
const period = ({ start, end }) => start.slice(0, 10) + " · " + start.slice(11) + "–" + end.slice(11);
const interval = ({ start, end }) => start && end ? start.slice(11, 16) + "–" + end.slice(11, 16) : "—";
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Singapore", hour: "2-digit", minute: "2-digit", hour12: false,
});
let state;
let tab = "shift";
let selectedShift = null;
let channel = "group";
const drafts = { group: "", manager: "" };
let busy = false;
let modelSaving = false;
let refreshSeq = 0;
let visibleMessages = "";
let retry = null;
let resetGeneration;

function element(tag, text = "", className = "") {
  const item = document.createElement(tag);
  item.textContent = text;
  item.className = className;
  return item;
}

function button(label, className, run) {
  const item = element("button", label, className);
  item.type = "button";
  item.addEventListener("click", run);
  return item;
}

function notice(text, success = false) {
  const area = byId("notice");
  area.hidden = !text;
  area.textContent = text;
  area.classList.toggle("success", success);
}

async function request(path, payload) {
  let response;
  try {
    response = await fetch(path, payload ? {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    } : {});
  } catch (error) {
    throw new Error("无法连接本地排班服务。请运行 python3 web_demo.py 后重试。", { cause: error });
  }
  if (response.headers.get("Content-Type")?.includes("application/json")) {
    const value = await response.json();
    if (response.ok) return value;
    throw new Error(value.error || "请求未完成，请稍后重试。");
  }
  throw new Error("本地服务未响应，请刷新后重试。");
}

function messageNode(message) {
  const bot = message.sender_id === "agent";
  const name = nameOf(message.sender_id);
  const item = element("article", "", bot ? "msg agent" : "msg");
  item.dataset.sender = message.sender_id;
  const avatar = element("span", bot ? "助" : name.slice(0, 1), "avatar");
  avatar.setAttribute("aria-hidden", "true");
  const content = element("div", "", "message-content");
  const sent = message.time ? " · " + clock.format(new Date(message.time.replace(" ", "T") + "Z")) : "";
  content.append(element("p", name + sent, "message-meta"), element("p", message.text, "bubble"));
  item.append(avatar, content);
  return item;
}

function currentSender() {
  return channel === "manager" ? "manager" : byId("speaker").value;
}

function renderChannel() {
  const manager = channel === "manager";
  byId("chat-title").textContent = manager ? "店长会话" : "门店工作群";
  byId("speaker-field").hidden = manager;
  byId("manager-speaker").hidden = !manager;
  byId("body").placeholder = manager ? "例如「查班表」或「批准借调」" : "例如「明早九点到十一点请假」";
  for (const button of byId("channels").querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.channel === channel));
  }
  renderModelMode();
}

function renderFeed(follow = false) {
  const feed = byId("feed");
  const messages = state.chat.messages;
  const key = channel + ":" + messages.map((item) => item.id).join(",");
  const nearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 70;
  if (key !== visibleMessages) {
    const empty = channel === "manager"
      ? "排班助手会在这里发送最终班表、成本工时分析和待审批的跨店借调。"
      : "可以在群里请假、回复邀约，或在另有员工受邀时主动顶班。";
    feed.replaceChildren(...(messages.length ? messages.map(messageNode) : [element("p", empty, "empty")]));
    visibleMessages = key;
  }
  for (const item of feed.children) item.classList.toggle("mine", item.dataset.sender === currentSender());
  if (nearBottom || follow) feed.scrollTop = feed.scrollHeight;
}

function changeSpeaker(sender) {
  byId("speaker").value = sender;
  sessionStorage.setItem("slai-speaker", sender);
  renderFeed();
  renderQuick();
}

function renderQuick() {
  const sender = currentSender();
  const quick = byId("quick");
  const actions = state.chat.actions[sender] || [];
  const controls = actions.map(({ action, label, target, detail }) => {
    const control = button(label, "action-button", () => send({ action, target }));
    if (detail) control.append(element("small", detail));
    return control;
  });
  if (!state.chat.waiting_members.includes(sender) && state.chat.waiting_members.length) {
    const next = state.chat.waiting_members[0];
    controls.push(button("切换为" + nameOf(next), "action-button switch-button", () => changeSpeaker(next)));
  }
  for (const control of controls) control.disabled = busy;
  quick.replaceChildren(...controls);
}

function table(columns, rows) {
  const wrapper = element("div", "", "table-scroll");
  const grid = element("table");
  const head = grid.createTHead().insertRow();
  for (const column of columns) {
    const cell = element("th", column);
    cell.scope = "col";
    head.append(cell);
  }
  const body = grid.createTBody();
  for (const row of rows) {
    const line = body.insertRow();
    for (const item of row) line.append(element("td", item));
  }
  wrapper.append(grid);
  return wrapper;
}

function badge(label, warning) {
  return element("span", label, warning ? "badge warn" : "badge");
}

function roster(shift) {
  return shift.team.map((row) => [state.roles[row.role], row.name || "待补", interval(row), money(row.cost_cents)]);
}

function scheduleView(desk, board) {
  if (!state.shift_id) {
    desk.append(element("p", "暂无后续演示班次，可从上方选择历史班次。", "empty"));
    return;
  }
  desk.append(table(["岗位", "员工", "时段", "本周已排", "班段成本"], board.current.team.map((row) =>
    [state.roles[row.role], row.name || "待补", interval(row), row.employee_id ? hours(board.weekly[row.employee_id]) : "—",
      money(row.cost_cents)])));
}

function caseView(desk, cases) {
  if (!cases.length) desk.append(element("p", "目前没有补位记录。请在群内处理请假或查询班表。", "empty"));
  for (const item of cases) {
    const section = element("section", "", "case");
    const header = element("div", "", "case-head");
    header.append(element("h3", "#" + item.id + " · " + nameOf(item.departed) + " · " + state.roles[item.role]),
      badge(state.statuses[item.status], item.status !== "filled"));
    section.append(header);
    const invite = item.invitations.find((row) => row.status === "pending");
    section.append(element("p", "缺岗时段 " + interval(item)));
    if (invite) section.append(element("p", "等待" + nameOf(invite.employee_id) + "回复 · 截止 " +
      invite.expires_at.replace("T", " ")));
    const expired = item.invitations.filter((row) => row.status === "expired");
    if (expired.length) section.append(element("p", "超时未回复 · " + expired.map((row) => nameOf(row.employee_id)).join("、")));
    const queued = item.volunteers.filter((row) => row.status === "queued").map((row) => nameOf(row.employee_id));
    if (queued.length) section.append(element("p", "主动顶班已排队 · " + queued.join("、")));
    if (item.approved_plan) section.append(element("p", "店长已批准「" + state.plans[item.approved_plan].title + "」。"));
    if (item.status === "manager") section.append(element("p", "请在店长会话处理跨店借调或其他应急预案。"));
    if (item.ranking.length) {
      const detail = element("details");
      detail.append(element("summary", "查看候补顺位与排除依据"));
      let place = 0;
      detail.append(table(["员工", "预计工时", "替补成本", "顺位与依据"], item.ranking.map((row) =>
        [row.name, hours(row.projected_minutes), money(row.cost_cents),
          row.reasons.join("；") || "第 " + ++place + " 顺位"])));
      section.append(detail);
    }
    desk.append(section);
  }
}

function downloadOrder(order) {
  const link = element("a");
  const url = URL.createObjectURL(new Blob([JSON.stringify(order, null, 2)], { type: "application/json" }));
  link.href = url;
  link.download = "schedule-change-" + order.vacancy_id + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function orderView(desk, cases) {
  const orders = cases.map((item) => item.change_order).filter(Boolean);
  if (!orders.length) desk.append(element("p", "候补在群内接受并通过复核后，将生成变更单。", "empty"));
  for (const order of orders) {
    const section = element("section", "", "case");
    section.append(element("h3", "变更单 #" + order.vacancy_id + " · " + state.roles[order.role]),
      element("p", "班段人工成本 " + money(order.before.cost_cents) + " → " + money(order.after.cost_cents), "num"),
      table(["员工", "调整前周工时", "调整后周工时"], order.weekly.map((row) =>
        [row.name, hours(row.before), hours(row.after)])));
    if (order.replied_at) {
      const replyTime = order.replied_at.replace("T", " ");
      const timing = order.source === "volunteer" ? "自动补位 " + replyTime : "邀约 " + order.invited_at.replace("T", " ") +
        " · 回复 " + replyTime + " · 等待 " + order.reply_wait_minutes + " 分钟";
      section.append(element("p", timing));
    }
    const detail = element("details");
    detail.append(element("summary", "查看变更前后班表"), element("p", "请假前"),
      table(["岗位", "员工", "时段", "成本"], roster(order.before)), element("p", "接班后"),
      table(["岗位", "员工", "时段", "成本"], roster(order.after)));
    section.append(detail, button("下载变更单", "action-button", () => downloadOrder(order)));
    desk.append(section);
  }
}

function logView(desk, audit) {
  const list = element("ol", "", "log");
  for (const event of audit) {
    const row = element("li");
    const stamp = event.time.replace(" ", "T") + "Z";
    const time = element("time", clock.format(new Date(stamp)));
    time.dateTime = stamp;
    const detail = ["declined", "model_fallback", "volunteer_invalid"].includes(event.kind) && event.detail
      ? JSON.parse(event.detail).reason : "";
    row.append(time, document.createTextNode(event.message + (detail ? "（" + detail + "）" : "")));
    list.append(row);
  }
  if (audit.length) desk.append(list);
  else desk.append(element("p", "暂无排班操作记录。", "empty"));
}

function renderDesk() {
  const { board } = state;
  byId("shift").value = selectedShift ?? "";
  const desk = byId("deskbody");
  const viewed = state.shifts.find((shift) => shift.id === state.shift_id);
  byId("coverage-cost").textContent = viewed ? period(viewed) + " · " + money(board.current.cost_cents) +
    " · " + Number((board.current.staff_minutes / 60).toFixed(2)) + " 人时" : "";
  const staffing = viewed ? Object.entries(state.staffing) : [];
  byId("coverage").replaceChildren(...staffing.map(([role, needed]) => {
    const filled = board.coverage[role];
    return badge(state.roles[role] + " " + filled + " / " + needed + (filled < needed ? " · 缺岗" : ""), filled < needed);
  }));
  for (const control of byId("tabs").querySelectorAll("button")) {
    control.setAttribute("aria-pressed", String(control.dataset.tab === tab));
  }
  desk.replaceChildren();
  if (tab === "shift") scheduleView(desk, board);
  if (tab === "cases") caseView(desk, board.cases);
  if (tab === "orders") orderView(desk, board.cases);
  if (tab === "log") logView(desk, board.audit);
}

function renderModelMode() {
  const model = state?.model;
  const mode = model?.enabled ? "模型解析 · " + model.name : "离线解析";
  byId("chat-context").textContent = channel === "manager"
    ? "排班结果、成本工时与借调审批"
    : "请假、邀约和主动顶班 · " + mode;
  byId("model-current").textContent = "当前模式 · " + mode;
  byId("model-offline").disabled = modelSaving || !model?.enabled;
}

function modelFeedback(text, error = false) {
  const status = byId("model-result");
  status.textContent = text;
  status.hidden = !text;
  status.classList.toggle("error", error);
}

function openModel() {
  if (!state?.model) {
    notice("当前服务还没有模型设置，请重启排班服务。");
    return;
  }
  byId("model-endpoint").value = state.model.endpoint || byId("model-endpoint").placeholder;
  byId("model-name").value = state.model.name || byId("model-name").placeholder;
  byId("model-key").value = "";
  modelFeedback("");
  byId("model-dialog").showModal();
  byId("model-endpoint").focus();
}

async function saveModel(data) {
  if (modelSaving) return;
  modelSaving = true;
  const controls = ["model-endpoint", "model-name", "model-key", "model-enable", "close-model"];
  controls.forEach((id) => { byId(id).disabled = true; });
  byId("model-offline").disabled = true;
  modelFeedback(data.mode === "online" ? "正在用模拟请假消息测试模型…" : "正在切换到离线解析…");
  try {
    const model = await request("/api/model", data);
    refreshSeq++;
    state = { ...state, model };
    byId("model-key").value = "";
    modelFeedback(model.enabled ? "连接测试通过，模型解析已启用。" : "已切回离线解析。");
  } catch (error) {
    modelFeedback(error.message, true);
  } finally {
    modelSaving = false;
    controls.forEach((id) => { byId(id).disabled = false; });
    renderModelMode();
  }
}

function showState(next, follow = false) {
  if (next?.board && (next.chat?.channel !== channel || !Number.isInteger(next.generation))) {
    throw new Error("当前运行的是旧版排班服务。请停止旧服务，再运行 python3 web_demo.py。");
  }
  if (!next?.chat || !next.people || !next.board) {
    throw new Error("服务返回的工作台数据不完整，请重启排班服务后重试。");
  }
  if (state && state.generation !== next.generation) {
    selectedShift = null;
    tab = "shift";
    retry = null;
    visibleMessages = "";
    drafts.group = "";
    drafts.manager = "";
    byId("body").value = "";
  }
  state = next;
  const speaker = byId("speaker");
  if (!speaker.options.length) {
    speaker.replaceChildren(...Object.entries(state.people)
      .filter(([id]) => id !== "manager").map(([id, name]) => new Option(name, id)));
    const chosen = sessionStorage.getItem("slai-speaker");
    if (chosen !== "manager" && state.people[chosen]) speaker.value = chosen;
    byId("shift").replaceChildren(new Option("随演示时间", ""),
      ...state.shifts.map((shift) => new Option(period(shift), shift.id)));
    byId("store").textContent = state.store;
  }
  byId("reference-date").textContent = state.demo_now.replace("T", " ");
  byId("manager-pending").hidden = !state.chat.manager_waiting;
  renderChannel();
  renderFeed(follow);
  renderQuick();
  renderDesk();
}

function setBusy(value) {
  busy = value;
  const ready = state?.chat.channel === channel;
  for (const id of ["speaker", "shift", "body", "send"]) byId(id).disabled = value || !ready;
  for (const item of document.querySelectorAll(".top-action")) item.disabled = value || !state;
  for (const item of byId("channels").querySelectorAll("button")) item.disabled = value || !state;
  for (const item of byId("quick").querySelectorAll("button")) item.disabled = value;
}

async function send(fields) {
  if (busy || state?.chat.channel !== channel || (fields.text !== undefined && !fields.text)) return;
  const data = { sender_id: currentSender(), shift_id: state.shift_id, channel, generation: state.generation, ...fields };
  const key = JSON.stringify(data);
  if (retry?.key !== key) retry = { key, id: crypto.randomUUID() };
  setBusy(true);
  refreshSeq++;
  notice("");
  try {
    const next = await request("/api/message", { ...data, request_id: retry.id });
    retry = null;
    if (fields.text !== undefined) byId("body").value = "";
    if (next.shift_id !== state.shift_id) selectedShift = next.shift_id;
    showState(next, true);
  } catch (error) {
    notice(error.message);
  } finally {
    setBusy(false);
    byId("body").focus();
  }
}

async function refresh(shift = selectedShift, manual = false) {
  if (busy && !manual) return;
  if (manual) setBusy(true);
  const seq = ++refreshSeq;
  const params = new URLSearchParams({ channel });
  if (shift) params.set("shift", shift);
  try {
    const next = await request("/api/state?" + params);
    if (seq === refreshSeq && (manual || !busy) && JSON.stringify(next) !== JSON.stringify(state)) {
      const initializing = !state;
      showState(next);
      if (initializing || manual) notice("");
    }
  } catch (error) {
    if (seq === refreshSeq && (manual || !state)) {
      notice(error.message);
      if (state) byId("shift").value = selectedShift ?? "";
      if (state?.chat.channel !== channel) {
        byId("feed").replaceChildren(element("p", "会话暂不可用。", "empty"));
      }
      if (!state) {
        byId("deskbody").replaceChildren(element("p", "班表暂不可用。", "empty"));
      }
    }
  } finally {
    if (manual || !busy) setBusy(false);
  }
}

function openClock() {
  const point = state.shifts.find((shift) => shift.id === state.active_shift_id);
  const before = point ? new Date(Date.parse(point.start + "Z") - 15 * 60000).toISOString().slice(0, 16) : "";
  byId("clock-before").disabled = before <= state.demo_now;
  byId("clock-before").dataset.at = before;
  byId("clock-current").textContent = "当前 " + state.demo_now.replace("T", " ");
  byId("clock-at").min = state.demo_now;
  byId("clock-at").value = before > state.demo_now ? before : state.demo_now;
  byId("clock-result").hidden = true;
  byId("clock-dialog").showModal();
}

async function advanceClock(fields) {
  if (busy || !state) return;
  setBusy(true);
  refreshSeq++;
  notice("");
  const dialog = byId("clock-dialog");
  const status = byId("clock-result");
  const controls = [...byId("clock-form").querySelectorAll("button, input")];
  const enabled = controls.filter((item) => !item.disabled);
  enabled.forEach((item) => { item.disabled = true; });
  status.hidden = true;
  try {
    const next = await request("/api/clock", { ...fields, expected: state.demo_now, channel, generation: state.generation });
    selectedShift = null;
    showState(next, true);
    if (dialog.open) dialog.close();
  } catch (error) {
    if (dialog.open) {
      status.textContent = error.message;
      status.hidden = false;
    } else {
      notice(error.message);
    }
  } finally {
    enabled.forEach((item) => { item.disabled = false; });
    setBusy(false);
  }
}

async function resetCase() {
  if (busy || !state) return;
  const dialog = byId("reset-dialog");
  const status = byId("reset-result");
  const controls = [byId("cancel-reset"), byId("confirm-reset")];
  setBusy(true);
  refreshSeq++;
  controls.forEach((item) => { item.disabled = true; });
  status.hidden = true;
  try {
    const next = await request("/api/reset", { confirmed: true, generation: resetGeneration, channel });
    showState(next, true);
    dialog.close();
    notice("案例已重置，已恢复初始班表和时间。", true);
  } catch (error) {
    status.textContent = error.message;
    status.hidden = false;
  } finally {
    controls.forEach((item) => { item.disabled = false; });
    setBusy(false);
  }
}

byId("speaker").addEventListener("change", (event) => changeSpeaker(event.target.value));
byId("channels").addEventListener("click", (event) => {
  const control = event.target.closest("[data-channel]");
  if (!control || busy || !state || control.dataset.channel === channel) return;
  const textarea = byId("body");
  drafts[channel] = textarea.value;
  channel = control.dataset.channel;
  textarea.value = drafts[channel];
  renderChannel();
  visibleMessages = "";
  byId("feed").replaceChildren(element("p", "正在加载会话…", "empty"));
  byId("quick").replaceChildren();
  notice("");
  refresh(selectedShift, true);
});
byId("open-clock").addEventListener("click", openClock);
byId("close-clock").addEventListener("click", () => byId("clock-dialog").close());
byId("clock-dialog").addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
byId("clock-form").addEventListener("submit", (event) => {
  event.preventDefault();
  advanceClock({ at: byId("clock-at").value });
});
byId("clock-before").addEventListener("click", (event) => advanceClock({ at: event.target.dataset.at }));
for (const step of document.querySelectorAll(".top-steps [data-minutes]")) {
  step.addEventListener("click", () => advanceClock({ minutes: Number(step.dataset.minutes) }));
}
byId("open-reset").addEventListener("click", () => {
  if (!state || busy) return;
  resetGeneration = state.generation;
  byId("reset-result").hidden = true;
  byId("reset-dialog").showModal();
});
byId("cancel-reset").addEventListener("click", () => byId("reset-dialog").close());
byId("reset-dialog").addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
byId("reset-form").addEventListener("submit", (event) => {
  event.preventDefault();
  resetCase();
});
byId("open-model").addEventListener("click", openModel);
byId("close-model").addEventListener("click", () => byId("model-dialog").close());
byId("model-dialog").addEventListener("cancel", (event) => {
  if (modelSaving) event.preventDefault();
});
byId("model-dialog").addEventListener("close", () => { byId("model-key").value = ""; });
byId("model-form").addEventListener("submit", (event) => {
  event.preventDefault();
  saveModel({
    mode: "online",
    endpoint: byId("model-endpoint").value.trim(),
    name: byId("model-name").value.trim(),
    api_key: byId("model-key").value,
  });
});
byId("model-offline").addEventListener("click", () => saveModel({ mode: "offline" }));
byId("shift").addEventListener("change", (event) => {
  selectedShift = event.target.value || null;
  refresh(selectedShift, true);
});
byId("tabs").addEventListener("click", (event) => {
  const control = event.target.closest("[data-tab]");
  if (!control || !state) return;
  tab = control.dataset.tab;
  renderDesk();
});
byId("composer").addEventListener("submit", (event) => {
  event.preventDefault();
  send({ text: byId("body").value.trim() });
});
byId("body").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    byId("composer").requestSubmit();
  }
});
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 4000);
