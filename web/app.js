"use strict";

const byId = (id) => document.getElementById(id);
const money = (cents) => "¥" + (cents / 100).toFixed(2);
const hours = (minutes) => Number((minutes / 60).toFixed(2)) + " 小时";
const nameOf = (id) => id === "agent" ? "排班助手" : state.people[id];
const period = ({ start, end }) => start.slice(0, 10) + " · " + start.slice(11) + "–" + end.slice(11);
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Singapore", hour: "2-digit", minute: "2-digit", hour12: false,
});
let state;
let tab = "shift";
let busy = false;
let refreshSeq = 0;
let visibleMessages = "";
let retry = null;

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

function notice(text) {
  const area = byId("notice");
  area.hidden = !text;
  area.textContent = text;
}

async function request(path, payload) {
  const response = await fetch(path, payload ? {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  } : {});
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

function renderFeed(follow = false) {
  const feed = byId("feed");
  const messages = state.chat.messages;
  const key = messages.map((item) => item.id).join(",");
  const nearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 70;
  if (key !== visibleMessages || !feed.querySelector(".msg")) {
    const welcome = {
      sender_id: "agent",
      text: "排班工作群已开启。请在群里说明请假日期和时段，或以受邀人身份回复整班邀约。",
    };
    feed.replaceChildren(messageNode(welcome), ...messages.map(messageNode));
    visibleMessages = key;
  }
  for (const item of feed.children) item.classList.toggle("mine", item.dataset.sender === byId("speaker").value);
  if (nearBottom || follow) feed.scrollTop = feed.scrollHeight;
}

function changeSpeaker(sender) {
  byId("speaker").value = sender;
  sessionStorage.setItem("slai-speaker", sender);
  renderFeed();
  renderQuick();
}

function renderQuick() {
  const sender = byId("speaker").value;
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
  if (sender !== "manager" && state.chat.manager_waiting) {
    controls.push(button("切换为店长", "action-button switch-button", () => changeSpeaker("manager")));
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
  return shift.team.map((row) => [state.roles[row.role], row.name || "待补", money(row.cost_cents)]);
}

function scheduleView(desk, board) {
  desk.append(table(["岗位", "当前在岗", "本周已排", "班段成本"], board.current.team.map((row) =>
    [state.roles[row.role], row.name || "待补", row.employee_id ? hours(board.weekly[row.employee_id]) : "—", money(row.cost_cents)])));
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
    if (invite) section.append(element("p", "正在等待" + nameOf(invite.employee_id) + "在群内回复。"));
    if (item.approved_plan) section.append(element("p", "店长已批准「" + state.plans[item.approved_plan].title + "」。"));
    if (item.status === "manager") section.append(element("p", "店长可在群内批准借调、暂停复杂饮品或驳回预案。"));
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
    const detail = element("details");
    detail.append(element("summary", "查看变更前后班表"), element("p", "请假前"),
      table(["岗位", "员工", "成本"], roster(order.before)), element("p", "接班后"),
      table(["岗位", "员工", "成本"], roster(order.after)));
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
    const detail = event.kind === "declined" && event.detail ? JSON.parse(event.detail).reason : "";
    row.append(time, document.createTextNode(event.message + (detail ? "（" + detail + "）" : "")));
    list.append(row);
  }
  if (audit.length) desk.append(list);
  else desk.append(element("p", "暂无排班操作记录。", "empty"));
}

function renderDesk() {
  const { board } = state;
  byId("shift").value = state.shift_id;
  const desk = byId("deskbody");
  byId("coverage-cost").textContent = "班段人工成本 " + money(board.current.cost_cents) +
    " · " + Number((board.current.staff_minutes / 60).toFixed(2)) + " 人时";
  byId("coverage").replaceChildren(...Object.entries(state.staffing).map(([role, needed]) => {
    const filled = board.current.team.filter((item) => item.role === role && item.employee_id).length;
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

function showState(next, follow = false) {
  state = next;
  const speaker = byId("speaker");
  if (!speaker.options.length) {
    speaker.replaceChildren(...Object.entries(state.people).map(([id, name]) => new Option(name, id)));
    const chosen = sessionStorage.getItem("slai-speaker");
    if (state.people[chosen]) speaker.value = chosen;
    byId("shift").replaceChildren(...state.shifts.map((shift) => new Option(period(shift), shift.id)));
    byId("store").textContent = state.store;
    byId("reference-date").textContent = state.demo_now.replace("T", " ");
  }
  renderFeed(follow);
  renderQuick();
  renderDesk();
}

function setBusy(value) {
  busy = value;
  for (const id of ["speaker", "shift", "body", "send"]) byId(id).disabled = value || !state;
  for (const item of byId("quick").querySelectorAll("button")) item.disabled = value;
}

async function send(fields) {
  if (busy || !state || (fields.text !== undefined && !fields.text)) return;
  const data = { sender_id: byId("speaker").value, shift_id: state.shift_id, ...fields };
  const key = JSON.stringify(data);
  if (retry?.key !== key) retry = { key, id: crypto.randomUUID() };
  setBusy(true);
  refreshSeq++;
  notice("");
  try {
    const next = await request("/api/message", { ...data, request_id: retry.id });
    retry = null;
    if (fields.text !== undefined) byId("body").value = "";
    showState(next, true);
  } catch (error) {
    notice(error.message);
  } finally {
    setBusy(false);
    byId("body").focus();
  }
}

async function refresh(shift = state?.shift_id, manual = false) {
  if (busy && !manual) return;
  if (manual) setBusy(true);
  const seq = ++refreshSeq;
  const path = "/api/state" + (shift ? "?shift=" + encodeURIComponent(shift) : "");
  try {
    const next = await request(path);
    if (seq === refreshSeq && (manual || !busy) && JSON.stringify(next) !== JSON.stringify(state)) showState(next);
  } catch (error) {
    if (manual || !state) {
      notice(error.message);
      if (state) byId("shift").value = state.shift_id;
    }
  } finally {
    if (manual || !busy) setBusy(false);
  }
}

byId("speaker").addEventListener("change", (event) => changeSpeaker(event.target.value));
byId("shift").addEventListener("change", (event) => refresh(event.target.value, true));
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
