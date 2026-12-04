"use strict";

const byId = (id) => document.getElementById(id);
const nameOf = (id) => state.employees[id].name;
const hours = (minutes) => Number((minutes / 60).toFixed(2)) + " 小时";
const money = (cents) => "¥" + (cents / 100).toFixed(2);
const shiftTime = ({ start, end }) => start.slice(11) + "–" + end.slice(11);
let state;
let activeEventId;

function node(tag, text = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  element.className = className;
  return element;
}

function button(label, className, handler) {
  const element = node("button", label, className);
  element.type = "button";
  element.addEventListener("click", () => handler(element));
  return element;
}

function notice(text, error = false) {
  const area = byId("notice");
  area.textContent = text;
  area.hidden = !text;
  area.classList.toggle("error", error);
}

async function request(path, data) {
  const options = data ? {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  } : {};
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "请求未完成。");
  return result;
}

function clearPreview() {
  const area = byId("preview");
  area.replaceChildren();
  area.hidden = true;
}

async function update(trigger, path, data, message) {
  if (trigger.disabled) return;
  trigger.disabled = true;
  notice("");
  try {
    const result = await request(path, data);
    state = result.state;
    activeEventId = result.eventId;
    if (path === "/api/leave") {
      clearPreview();
      byId("message").value = "";
    }
    render();
    notice(message);
    byId("events-title").scrollIntoView({ block: "nearest" });
  } catch (error) {
    notice(error.message, true);
  } finally {
    trigger.disabled = false;
  }
}

function showPreview(preview) {
  const area = byId("preview");
  const actions = node("div", "", "actions");
  actions.append(
    button("确认登记", "primary", (control) =>
      update(control, "/api/leave", { token: preview.token }, "请假已登记。")),
    button("取消", "quiet", () => {
      clearPreview();
      notice("已取消登记。");
      byId("message").focus();
    }),
  );
  area.replaceChildren(
    node("h3", "请假班次预览"),
    node("p", preview.employeeName + " · " + state.roles[preview.role]),
    node("p", preview.start.slice(0, 10) + " · " + shiftTime(preview), "number"),
    actions,
  );
  area.hidden = false;
}

function tableRow(cells) {
  const row = node("tr");
  for (const cell of cells) row.append(node("td", cell));
  return row;
}

function renderSchedule() {
  byId("shift-date").textContent = state.slots[0]?.start.slice(0, 10) ?? "";
  const rows = state.slots.map((slot) => tableRow([
    state.roles[slot.role], shiftTime(slot),
    slot.employee ? nameOf(slot.employee) : "缺岗",
    slot.employee ? hours(state.employees[slot.employee].weekMinutes) : "—",
  ]));
  byId("roster").replaceChildren(...rows);
  const open = Object.values(state.coverage)
    .reduce((missing, { actual, minimum }) => missing + Math.max(0, minimum - actual), 0);
  const coverage = byId("coverage");
  coverage.textContent = open ? "缺岗 " + open + " 人" : "高峰配置达标";
  coverage.classList.toggle("warn", open > 0);
}

function renderInvitation(event) {
  const box = node("div", "", "invitation");
  const actions = node("div", "", "actions");
  const reason = node("input");
  reason.setAttribute("aria-label", "拒绝原因");
  reason.placeholder = "拒绝原因（可留空）";
  reason.maxLength = 150;
  function reply(control, accepted) {
    const data = { id: event.id, employee: event.invited, accepted, reason: reason.value };
    update(control, "/api/reply", data, accepted ? "已记录同意回复。" : "已记录拒绝回复。");
  }
  actions.append(
    button("同意顶班", "primary", (control) => reply(control, true)),
    button("拒绝顶班", "quiet", (control) => reply(control, false)),
    reason,
  );
  box.append(node("strong", "当前邀请 · " + nameOf(event.invited)), actions);
  return box;
}

function renderRanking(event) {
  const box = node("div", "", "detail");
  const scroll = node("div", "", "table-scroll");
  const table = node("table", "", "rank-table");
  const head = table.createTHead().insertRow();
  for (const label of ["候补", "替补成本", "顶班后工时", "顺位与依据"]) {
    head.append(node("th", label));
  }
  const body = table.createTBody();
  let rank = 0;
  for (const row of event.ranking) {
    const eligible = row.reasons.length === 0;
    const result = eligible ? "第 " + ++rank + " 顺位" : row.reasons.join("；");
    const line = tableRow([nameOf(row.employee), money(row.cost), hours(row.after), result]);
    if (eligible) line.lastElementChild.classList.add("eligible");
    body.append(line);
  }
  scroll.append(table);
  box.append(node("h3", "候补排序"), scroll, node("p", "成本较低者优先，同价时比较剩余工时。", "caption"));
  return box;
}

function appendChange(list, label, value) {
  const item = node("div");
  item.append(node("dt", label), node("dd", value));
  list.append(item);
}

function renderActivity(event) {
  const box = node("div", "", "detail");
  if (event.change) {
    const change = event.change;
    const delta = change.cost - event.baseline_cost;
    const sign = delta > 0 ? "+" : delta < 0 ? "−" : "";
    const list = node("dl", "", "changes");
    appendChange(list, "岗位交接", nameOf(event.absent) + " → " + nameOf(change.employee));
    appendChange(list, "替补周工时", hours(change.before) + " → " + hours(change.after));
    appendChange(list, "请假员工周工时", hours(event.absent_before) + " → " + hours(event.absent_after));
    appendChange(list, "岗位计划工资",
      money(event.baseline_cost) + " → " + money(change.cost) + "（" + sign + money(Math.abs(delta)) + "）");
    box.append(node("h3", "排班变更单"), list);
  } else {
    box.append(node("h3", "调整日志"));
  }
  const log = node("ol", "", "log");
  if (event.change) log.setAttribute("aria-label", "调整日志");
  for (const entry of event.log) {
    const item = node("li");
    const time = node("time", entry.time.slice(11, 19));
    time.dateTime = entry.time;
    item.append(time, document.createTextNode(entry.message));
    log.append(item);
  }
  box.append(log);
  return box;
}

function renderEmergency(event) {
  const box = node("div", "", "review");
  if (event.plan) {
    box.append(node("h3", "已审批 · " + state.plans[event.plan][0]),
      node("p", state.plans[event.plan][1]));
  } else {
    box.append(node("h3", "待审批预案"));
    for (const [key, [title, description]] of Object.entries(state.plans)) {
      const actions = node("div", "", "actions");
      actions.append(
        button("批准" + title, "quiet", (control) =>
          update(control, "/api/approve", { id: event.id, plan: key }, "已记录店长审批。")),
        node("p", description, "muted"),
      );
      box.append(actions);
    }
  }
  return box;
}

function renderEvents() {
  const select = byId("event-select");
  const content = byId("event-content");
  const events = [...state.events].reverse();
  select.hidden = events.length === 0;
  select.replaceChildren(...events.map((event) =>
    new Option("#" + event.id + " · " + nameOf(event.absent) + " · " + state.statuses[event.status], event.id)));
  if (events.length === 0) {
    content.replaceChildren(node("p", "暂无请假记录。", "empty"));
    return;
  }
  const event = events.find((entry) => entry.id === activeEventId) ?? events[0];
  activeEventId = event.id;
  select.value = event.id;
  const slot = state.slots.find((entry) => entry.id === event.slot_id);
  const summary = node("div", "", "summary");
  const pending = event.status === "review" || event.status === "approved";
  summary.append(node("h3", nameOf(event.absent) + "请假 · " + shiftTime(slot)),
    node("span", state.statuses[event.status], pending ? "badge warn" : "badge"));
  const details = node("div", "", "detail-grid");
  details.append(renderRanking(event), renderActivity(event));
  content.replaceChildren(summary, node("p", event.message, "message"));
  if (event.invited) content.append(renderInvitation(event));
  if (pending) content.append(renderEmergency(event));
  content.append(details);
}

function render() {
  renderSchedule();
  renderEvents();
}

byId("leave-form").addEventListener("input", clearPreview);
byId("event-select").addEventListener("change", (event) => {
  activeEventId = Number(event.target.value);
  renderEvents();
});
byId("example-button").addEventListener("click", () => {
  byId("employee").value = "O";
  byId("message").value = "发烧了，明早来不了";
  clearPreview();
  byId("message").focus();
});
byId("leave-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  clearPreview();
  notice("");
  const trigger = byId("preview-button");
  const employee = byId("employee").value;
  const message = byId("message").value;
  trigger.disabled = true;
  try {
    const preview = await request("/api/preview", { employee, message });
    if (employee === byId("employee").value && message === byId("message").value) showPreview(preview);
  } catch (error) {
    notice(error.message, true);
  } finally {
    trigger.disabled = false;
  }
});

async function start() {
  try {
    state = await request("/api/state");
    byId("store").textContent = state.store;
    byId("reference-date").textContent = state.referenceDate;
    byId("employee").replaceChildren(...Object.entries(state.employees).map(
      ([id, employee]) => new Option(employee.name, id),
    ));
    render();
  } catch (error) {
    notice("无法加载班表。请确认本地服务已启动，再刷新页面。", true);
  }
}

start();
