"use strict";

const byId = (id) => document.getElementById(id);
const hours = (minutes) => Number((minutes / 60).toFixed(2)) + " 小时";
const money = (cents) => "¥" + (cents / 100).toFixed(2);
const windowOf = ({ start, end }) => start.slice(0, 10) + " · " + start.slice(11) + "–" + end.slice(11);
const localTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Singapore", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
let state;
let activeCaseId;
let previewRevision = 0;
let writePending = false;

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
  const response = await fetch(path, data ? {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  } : {});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "请求未完成。");
  return result;
}

function clearPreview() {
  previewRevision++;
  const area = byId("preview");
  area.replaceChildren();
  area.hidden = true;
}

async function update(trigger, path, data) {
  if (writePending) return;
  writePending = trigger.disabled = byId("shift").disabled = true;
  notice("");
  try {
    const result = await request(path, data);
    state = result.state;
    if (path === "/api/leave") {
      activeCaseId = null;
      clearPreview();
      byId("message").value = "";
    }
    render();
    notice(result.message);
  } catch (error) {
    notice(error.message, true);
  } finally {
    writePending = trigger.disabled = byId("shift").disabled = false;
  }
}

function showPreview(preview) {
  const area = byId("preview");
  const confirm = button("确认登记", "primary", (control) =>
    update(control, "/api/leave", { token: preview.token }));
  const actions = node("div", "", "actions");
  actions.append(confirm, button("取消", "quiet", () => {
    clearPreview();
    byId("message").focus();
  }));
  area.replaceChildren(
    node("h3", preview.name + " · " + windowOf(preview)),
    node("p", preview.roles.join("、") || "登记该班段不可接班"),
    node("p", preview.summary, "caption"),
    actions,
  );
  area.hidden = false;
  confirm.focus();
}

async function preview(trigger, manual = false) {
  clearPreview();
  const revision = previewRevision;
  const data = { employee_id: byId("employee").value, message: byId("message").value };
  if (manual) data.shift_id = state.shift_id;
  trigger.disabled = true;
  notice("");
  try {
    const draft = await request("/api/preview", data);
    if (revision === previewRevision) showPreview(draft);
  } catch (error) {
    if (revision === previewRevision) notice(error.message, true);
  } finally {
    trigger.disabled = false;
  }
}

function tableRow(cells) {
  const row = node("tr");
  for (const cell of cells) row.append(node("td", cell));
  return row;
}

function renderSchedule() {
  const { current, weekly } = state.board;
  byId("shift").value = state.shift_id;
  byId("roster").replaceChildren(...current.team.map((person) => tableRow([
    state.roles[person.role], person.name || "缺岗",
    person.employee_id ? hours(weekly[person.employee_id]) : "—", money(person.cost_cents),
  ])));
  const open = current.team.filter((person) => !person.employee_id).length;
  const coverage = byId("coverage");
  coverage.textContent = open ? "缺岗 " + open + " 人" : "高峰配置达标";
  coverage.classList.toggle("warn", open > 0);
  byId("coverage-cost").textContent = "班段人工成本 " + money(current.cost_cents) + " · " +
    Number((current.staff_minutes / 60).toFixed(2)) + " 人时";
}

function renderInvitation(invite) {
  const box = node("div", "", "invitation");
  const actions = node("div", "", "actions");
  const reason = node("input");
  reason.setAttribute("aria-label", "拒绝原因");
  reason.placeholder = "拒绝原因（选填）";
  reason.maxLength = 500;
  function reply(control, accepted) {
    update(control, "/api/reply", {
      shift_id: state.shift_id, invitation_id: invite.id, accepted, reason: reason.value,
    });
  }
  actions.append(
    button("同意顶班", "primary", (control) => reply(control, true)),
    button("拒绝顶班", "quiet", (control) => reply(control, false)),
    reason,
  );
  box.append(node("strong", "当前邀请 · " + state.employees[invite.employee_id]), actions);
  return box;
}

function renderRanking(entry) {
  const box = node("div", "", "detail");
  const scroll = node("div", "", "table-scroll");
  const table = node("table", "", "rank-table");
  const head = table.createTHead().insertRow();
  for (const label of ["候补", "替补成本", "预计周工时", "顺位与依据"]) {
    const column = node("th", label);
    column.scope = "col";
    head.append(column);
  }
  const body = table.createTBody();
  let rank = 0;
  for (const row of entry.ranking) {
    const eligible = row.reasons.length === 0;
    const result = eligible ? "第 " + ++rank + " 顺位" : row.reasons.join("；");
    const line = tableRow([row.name, money(row.cost_cents), hours(row.projected_minutes), result]);
    if (eligible) line.lastElementChild.classList.add("eligible");
    body.append(line);
  }
  scroll.append(table);
  box.append(node("h3", "候补排序"), scroll);
  return box;
}

function appendChange(list, label, value) {
  const item = node("div");
  item.append(node("dt", label), node("dd", value));
  list.append(item);
}

function downloadOrder(order) {
  const link = node("a");
  const url = URL.createObjectURL(new Blob([JSON.stringify(order, null, 2)], { type: "application/json" }));
  link.href = url;
  link.download = "schedule-change-" + order.vacancy_id + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function renderActivity(entry) {
  const box = node("div", "", "detail");
  const order = entry.change_order;
  if (order) {
    const list = node("dl", "", "changes");
    const before = order.before.team.find((item) => item.slot_id === entry.slot_id);
    const after = order.after.team.find((item) => item.slot_id === entry.slot_id);
    if (before && after) {
      appendChange(list, "岗位交接", before.name + " → " + after.name);
      appendChange(list, "该岗位成本", money(before.cost_cents) + " → " + money(after.cost_cents));
    }
    appendChange(list, "班段人工成本", money(order.before.cost_cents) + " → " + money(order.after.cost_cents));
    for (const person of order.weekly) {
      appendChange(list, person.name + "周工时", hours(person.before) + " → " + hours(person.after));
    }
    box.append(node("h3", "排班变更单"), list,
      button("下载变更单", "quiet actions", () => downloadOrder(order)));
  }
  box.append(node("h3", "调整日志", "actions"));
  const log = node("ol", "", "log");
  const events = state.board.audit.filter((event) => event.vacancy_id === entry.id && event.kind !== "ranking");
  for (const event of events.reverse()) {
    const item = node("li");
    const stamp = event.time.replace(" ", "T") + "Z";
    const time = node("time", localTime.format(new Date(stamp)));
    time.dateTime = stamp;
    const detail = event.kind === "declined" && event.detail ? JSON.parse(event.detail).reason : "";
    item.append(time, document.createTextNode(event.message + (detail ? "（" + detail + "）" : "")));
    log.append(item);
  }
  box.append(log);
  return box;
}

function renderEmergency(entry) {
  const box = node("div", "", "review");
  if (entry.approved_plan) {
    const plan = state.plans[entry.approved_plan];
    box.append(node("h3", "已审批 · " + plan.title), node("p", plan.action));
  } else if (entry.status === "denied") {
    box.append(node("h3", "预案已驳回"), node("p", "岗位仍缺人，等待店长处理。"));
  } else {
    box.append(node("h3", "待审批预案"));
    function decide(control, approved, plan) {
      return update(control, "/api/approve", { shift_id: state.shift_id, vacancy_id: entry.id, approved, plan });
    }
    for (const [key, plan] of Object.entries(state.plans)) {
      const actions = node("div", "", "actions");
      actions.append(button("批准" + plan.title, "quiet", (control) => decide(control, true, key)),
        node("p", plan.action, "muted"));
      box.append(actions);
    }
    box.append(button("驳回预案", "quiet actions", (control) => decide(control, false, "borrow")));
  }
  if (entry.contingency?.fallback) box.append(node("p", entry.contingency.fallback, "caption"));
  return box;
}

function renderEvents() {
  const select = byId("event-select");
  const content = byId("event-content");
  const cases = state.board.cases;
  select.hidden = cases.length === 0;
  select.replaceChildren(...cases.map((item) => new Option(
    "#" + item.id + " · " + state.employees[item.departed] + " · " + state.statuses[item.status], item.id)));
  if (cases.length === 0) {
    content.replaceChildren(node("p", "登记请假后，这里会显示候补和审批进度。", "empty"));
    return;
  }

  const entry = cases.find((item) => item.id === activeCaseId) ?? cases[0];
  activeCaseId = entry.id;
  select.value = entry.id;
  const summary = node("div", "", "summary");
  summary.append(node("h3", state.employees[entry.departed] + "请假 · " + state.roles[entry.role]),
    node("span", state.statuses[entry.status], entry.status === "filled" ? "badge" : "badge warn"));
  content.replaceChildren(summary);
  if (entry.note) content.append(node("p", entry.note, "message"));
  const pending = entry.invitations.find((invite) => invite.status === "pending");
  if (pending) content.append(renderInvitation(pending));
  if (["manager", "approved", "denied"].includes(entry.status)) content.append(renderEmergency(entry));
  const details = node("div", "", "detail-grid");
  details.append(renderRanking(entry), renderActivity(entry));
  content.append(details);
}

function render() {
  renderSchedule();
  renderEvents();
}

byId("leave-form").addEventListener("input", clearPreview);
byId("event-select").addEventListener("change", (event) => {
  activeCaseId = Number(event.target.value);
  renderEvents();
});
byId("shift").addEventListener("change", async (event) => {
  clearPreview();
  const control = event.target;
  control.disabled = true;
  try {
    state = await request("/api/state?shift=" + encodeURIComponent(control.value));
    activeCaseId = null;
    render();
    notice("");
  } catch (error) {
    control.value = state.shift_id;
    notice(error.message, true);
  } finally {
    control.disabled = false;
  }
});
byId("example-button").addEventListener("click", () => {
  byId("employee").value = "E01";
  byId("message").value = "发烧了，明早来不了";
  clearPreview();
  byId("message").focus();
});
byId("leave-form").addEventListener("submit", (event) => {
  event.preventDefault();
  preview(byId("preview-button"));
});
byId("manual-button").addEventListener("click", (event) => preview(event.currentTarget, true));

async function start() {
  try {
    state = await request("/api/state");
    byId("store").textContent = state.store;
    byId("reference-date").textContent = state.demo_now.replace("T", " ");
    byId("employee").replaceChildren(...Object.entries(state.employees).map(
      ([id, name]) => new Option(name, id),
    ));
    byId("shift").replaceChildren(...state.shifts.map((shift) => new Option(windowOf(shift), shift.id)));
    for (const key of ["employee", "shift", "preview-button", "manual-button", "example-button"]) {
      byId(key).disabled = false;
    }
    render();
  } catch (error) {
    notice("无法加载班表。请确认本地服务已启动，再刷新页面。", true);
  }
}

start();
