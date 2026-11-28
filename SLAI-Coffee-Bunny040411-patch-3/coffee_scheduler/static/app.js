"use strict";
const $ = id => document.getElementById(id);
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const yuan = fen => "¥" + (fen / 100).toFixed(2);
const hrs = min => min == null ? "待核实" : Math.floor(min/60) + " h" + (min%60 ? " " + min%60 + " min" : "");
const short = id => esc(id.slice(0,8));
const shanghaiTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23"
});
const timestamp = value => {
  const instant = Date.parse(value);
  return Number.isFinite(instant) ? shanghaiTime.format(instant) : "—";
};
const minutesText = value => {
  if (value == null) return "—";
  if (value < 60) return value + " 分钟";
  return Math.floor(value / 60) + " 小时" + (value % 60 ? " " + (value % 60) + " 分钟" : "");
};
let state, tab = "shift", ticket = null, editVersion, configRevision = 0, refreshSeq = 0, timer, movingClock = false;
let weekAnchor = "current";
const GROUP = "coffee-shanghai", MANAGER = "coffee-manager";
let chat = GROUP;
const drafts = {[GROUP]: "", [MANAGER]: ""};
const nameOf = id => id === "manager" ? "店长" : id === "agent" ? "排班助手" : state.people.find(p => p.id === id)?.name || id;
const speaker = () => chat === MANAGER ? "manager" : $("speaker").value;
const badge = (s, warn=false) => '<span class="tag'+(warn?' warn':'')+'">'+esc(s)+'</span>';
const button = (label, action, id="", cls="mini") => '<button class="'+cls+'" data-action="'+esc(action)+'" data-id="'+esc(id)+'">'+esc(label)+'</button>';
const table = (head, body) => '<div class="tablewrap"><table><thead><tr>'+head.map(c=>'<th>'+esc(c)+'</th>').join("")+'</tr></thead><tbody>'+body.map(row=>'<tr>'+row.map(c=>'<td>'+c+'</td>').join("")+'</tr>').join("")+'</tbody></table></div>';
const block = (title, content) => '<section class="block"><div class="sectionhead"><h3>'+esc(title)+'</h3></div>'+content+'</section>';
const empty = s => '<p class="empty">'+esc(s)+'</p>';
const details = (label, html) => '<details><summary>'+esc(label)+'</summary>'+html+'</details>';
const facts = pairs => '<dl class="kv">'+pairs.map(([a,b])=>'<dt>'+esc(a)+'</dt><dd>'+esc(b)+'</dd>').join("")+'</dl>';

function canVolunteer(item){
  const me=speaker(), person=state.people.find(p=>p.id===me);
  return item.status==="邀约中" && item.employee!==me && person?.cover_roles?.includes(item.role) &&
    state.offers.some(o=>o.case_id===item.id && o.status==="待回复" && o.employee!==me) &&
    !state.volunteers.some(v=>v.case_id===item.id && v.employee===me && v.status==="排队中");
}
function notice(s){
  clearTimeout(timer); $("notice").textContent=s; $("notice").hidden=false;
  timer=setTimeout(()=>{$("notice").hidden=true;},4500);
}
async function post(path, data){
  const response=await fetch("/api/"+path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
  const value=await response.json();
  if(!response.ok) throw Error(value.error || "请求失败");
  return value;
}
async function refresh(){
  const seq=++refreshSeq;
  const url=tab==="week" ? "/api/state?week="+encodeURIComponent(weekAnchor) : "/api/state";
  const response=await fetch(url);
  const next=await response.json();
  if(seq!==refreshSeq) return;
  if(!response.ok) throw Error(next.error || "无法读取门店数据");
  if(JSON.stringify(next)===JSON.stringify(state)) return;
  state=next;
  if(!$("speaker").options.length){
    $("speaker").innerHTML=state.people.map(p=>'<option value="'+esc(p.id)+'">'+esc(p.name)+'</option>').join("");
    const lead=state.roster.find(item=>item.role==="持证资深咖啡师");
    if(lead) $("speaker").value=lead.employee;
  }
  render();
}
function render(){
  renderClock();
  const manager = chat === MANAGER, me = speaker();
  $("chat-title").textContent = manager ? "店长会话" : "梧桐店工作群";
  $("chat-icon").textContent = manager ? "店" : "群";
  $("speaker").hidden = $("speaker-label").hidden = manager;
  $("manager-identity").hidden = !manager;
  $("manager-pending").hidden = !state.approvals.some(a=>a.status==="待审批");
  $("body").placeholder = manager ? "例如：查询班表、批准借调…" : "输入群消息…";
  $("body").setAttribute("aria-label", manager ? "店长消息" : "群消息");
  $("feed").setAttribute("aria-label", manager ? "店长会话消息" : "群聊消息");
  for(const control of document.querySelectorAll("[data-chat]")){
    control.classList.toggle("on", control.dataset.chat === chat);
    control.setAttribute("aria-pressed", String(control.dataset.chat === chat));
  }
  $("mode").textContent=(manager ? "模拟店长会话 · " : "模拟群聊 · ")+state.settings.mode+(state.settings.model?" / "+state.settings.model:"");
  const feed=$("feed"), nearEnd=feed.scrollHeight-feed.scrollTop-feed.clientHeight<65;
  const welcomeText = manager ? "排班结果、成本工时分析和借调审批会发送到这里。" : "需要请假的同事，请在群里说明日期和时段。";
  const welcome='<div class="msg"><span class="avatar bot">助</span><div><p class="meta">排班助手</p><div class="bubble">'+welcomeText+'</div></div></div>';
  feed.innerHTML=welcome+state.messages.filter(m=>m.chat===chat).map(m=>{
    const name=nameOf(m.sender), bot=m.sender==="agent", mine=m.sender===me;
    const meta=bot?"":' · '+esc(m.source)+' · '+esc(m.status)+' · #'+short(m.id);
    const failure=m.status==="待重试"?state.calls.find(c=>c.message===m.id && c.result!=="旧响应已忽略"):null;
    return '<div class="msg '+(mine?"mine":"")+'"><span class="avatar '+(bot?"bot":"")+'">'+esc(bot?"助":name[0])+'</span><div><p class="meta">'+esc(name)+' · <time datetime="'+esc(m.sent)+'">'+esc(timestamp(m.sent))+'</time>'+meta+'</p><div class="bubble">'+esc(m.text)+'</div>'+
      (m.status==="待重试"?'<small>'+esc(failure?.result || "解析中断，可重试")+'</small> '+button("重试此消息","retry",m.id):"")+'</div></div>';
  }).join("");
  if(nearEnd) feed.scrollTop=feed.scrollHeight;
  const leave=state.cases.find(c=>c.employee===me && c.status==="待本人确认");
  const offer=state.offers.find(o=>o.employee===me && o.status==="待回复");
  const pending=state.offers.find(o=>o.status==="待回复");
  let quick=button("查班表","询问班表");
  if(manager){
    for(const approval of state.approvals.filter(a=>a.status==="待审批")){
      const item=state.cases.find(c=>c.id===approval.case_id);
      quick+='<div class="approval-actions"><span>'+esc(item ? item.period+" · "+item.role : "跨店借调")+'</span>'+button("批准借调","approve",approval.id)+button("驳回","deny",approval.id)+'</div>';
    }
  }else{
    const eligible = state.roster.find(s=>s.employee===me && s.start>=state.clock.slice(0,16));
    if(leave) quick+=button("确认请假","确认请假",leave.id);
    else if(eligible) quick+=button("请假该班段","申请请假",eligible.id);
    if(offer) quick+=button("接受该时段","接受邀约",offer.id)+button("拒绝邀约","拒绝邀约",offer.id);
    const openings=state.cases.filter(canVolunteer);
    if(openings.length===1) quick+=button("自愿补班","自愿补班",openings[0].id);
    const queued=state.cases.filter(c=>state.volunteers.some(v=>v.case_id===c.id && v.employee===me && v.status==="排队中"));
    for(const item of queued){
      const suffix=queued.length>1 ? " · "+item.period+" · "+item.role : "";
      quick+='<span class="queue-note">'+esc("已报名，等待顺延"+suffix)+'</span>';
    }
    if(!offer && pending) quick+=button("切换为"+nameOf(pending.employee),"switch",pending.employee);
    if(state.approvals.some(a=>a.status==="待审批")) quick+=button("查看店长会话","switch","manager");
  }
  $("quick").innerHTML=quick;
  $("period-kind").textContent = state.shift_start ? (state.shift_current ? "进行中的班次" : "下一班次") : "班次";
  $("period-label").textContent = state.period;
  $("coverage").innerHTML=state.coverage.map(d=>'<div class="metric '+(d.filled<d.needed?"short":"")+'"><span>'+esc(d.role)+(d.filled<d.needed?" · 待补":"")+'</span><b>'+d.filled+' / '+d.needed+'</b></div>').join("");
  desk();
}
function renderClock(){
  const value = $("clock-value");
  value.dateTime = state.clock;
  value.textContent = state.clock.slice(0,16).replace("T"," ");
  const distance = state.shift_start ? (Date.parse(state.shift_start + "+08:00") - Date.parse(state.clock)) / 60000 : null;
  $("clock-distance").textContent = distance === null ? ""
    : distance === 0 ? "已到开班时间" : (distance > 0 ? "距开班 " : "已开班 ") + minutesText(Math.abs(distance));
  for (const control of document.querySelectorAll(".clock-controls button")) control.disabled = movingClock;
}
function switchChat(next){
  if(!state || next===chat) return;
  drafts[chat]=$("body").value;
  chat=next;
  $("body").value=drafts[chat];
  render();
  $("feed").scrollTop=$("feed").scrollHeight;
}
function offerWait(offer){
  if (!offer.invited_at) return "—";
  const until = offer.replied_at || offer.closed_at || state.clock;
  const minutes = Math.max(0, Math.floor((Date.parse(until) - Date.parse(offer.invited_at)) / 60000));
  return minutesText(minutes);
}
function shiftTable(team){
  return table(["在岗员工","岗位","时段"],team.map(s=>[esc(s.name),esc(s.role),esc(s.start.slice(11)+"–"+s.end.slice(11))]));
}
function shiftView(){
  return block("当前有效班表",shiftTable(state.roster))+
    block("员工档案",table(["员工","岗位","时薪","本周已排"],state.people.map(p=>[esc(p.name),esc(p.role),p.rate==null?"待核实":yuan(p.rate),hrs(p.minutes)])))+
    details("查看资质与空闲时段",table(["员工","资深 / 持证","空闲时段"],state.people.map(p=>[esc(p.name),[p.senior,p.cert].map(v=>v==null?"待核实":v?"是":"否").join(" / "),esc(p.free_start?.slice(5).replace("T"," ")+"–"+p.free_end?.slice(11))])));
}
function weekDate(value, includeYear = false) {
  const [year, month, day] = value.split("-").map(Number);
  return (includeYear ? year + " 年 " : "") + month + " 月 " + day + " 日";
}
function weekView() {
  const week = state.week?.anchor === weekAnchor ? state.week : null;
  for (const control of document.querySelectorAll("[data-week-nav]")) {
    const direction = control.dataset.weekNav;
    control.disabled = direction === "current" ? weekAnchor === "current" : !week?.[direction];
  }
  const range = $("week-range");
  if (!week) {
    range.textContent = "";
    return '<p class="empty" role="status">正在读取周排班…</p>';
  }
  const first = week.days[0].date, last = week.days[6].date;
  const rangeText = weekDate(first, true) + " — " + weekDate(last, first.slice(0,4) !== last.slice(0,4));
  if (range.textContent !== rangeText) range.textContent = rangeText;

  const today = state.clock.slice(0,10);
  const headings = week.days.map(({date}, index) => {
    const current = date === today;
    return '<th scope="col"' + (current ? ' class="week-today"' : '') + '><span>周' + "一二三四五六日"[index] +
      '</span><time datetime="' + esc(date) + '"' + (current ? ' aria-current="date"' : '') + '>' +
      esc(weekDate(date)) + '</time></th>';
  }).join("");
  const hasShifts = week.days.some(day => day.shifts.length);
  const hasHistory = week.days.some(day => day.shifts.some(item => item.sample_history));
  const employees = hasShifts ? state.people.map(person => {
    const cells = week.days.map(({date, shifts}) => {
      const entries = shifts.filter(item => item.employee === person.id).map(item => {
        const leave = item.status === "请假";
        const history = item.sample_history;
        const end = item.end.slice(0,10) === date ? item.end.slice(11,16) : "24:00";
        const start = item.start.slice(11,16);
        const coverRole = item.role !== person.role ? '<small class="cover-role">代' + esc(item.role) + '</small>' : '';
        const style = leave ? ' week-leave' : history ? ' week-history' : '';
        return '<span class="week-slot' + style + '"' + (history ? ' title="样例补录"' : '') + '>' + (leave ? '请假 ' : '') +
          esc(start + "–" + end) + coverRole + '</span>';
      }).join("");
      return '<td' + (date === today ? ' class="week-today"' : '') + '>' +
        (entries || '<span class="week-unassigned" title="暂无排班明细">—</span>') + '</td>';
    }).join("");
    const total = week.totals?.[person.id], other = week.other_minutes?.[person.id];
    const weeklyHours = total == null ? "周工时待核实" : "周工时 " + minutesText(total);
    return '<tr><th scope="row" class="week-person">' + esc(person.name) + '<small>' + esc(person.role) +
      '</small><small class="week-hours">' + esc(weeklyHours) + '</small>' +
      (other ? '<small>未列明细 ' + esc(minutesText(other)) + '</small>' : '') + '</th>' + cells + '</tr>';
  }).join("") : "";

  return '<p class="week-swipe note">左右滑动查看日期</p>' +
    '<div class="week-scroll" data-week-start="' + esc(first) + '" role="region" aria-labelledby="week-heading" tabindex="0">' +
    '<table class="week-table" aria-labelledby="week-heading" aria-describedby="week-range week-note"><thead><tr>' +
    '<th scope="col" class="week-person">员工</th>' + headings + '</tr></thead><tbody>' + employees + '</tbody></table></div>' +
    (hasShifts ? "" : '<p class="empty">这周暂无排班明细。</p>') +
    '<p id="week-note" class="note">' +
    (hasHistory ? '<span class="week-history-key">样例补录</span> 浅灰班段按样例的历史累计工时排布。' : '') +
    '周工时合计历史累计工时和已确认班段。</p>';
}
function ranking(event){
  const entries=event.data.ranking, eligible=entries.filter(r=>!r.reasons.length);
  return '<p class="note">规则 v'+event.data.rule+' · 报价基线为当前待补班表</p>'+
    (eligible.length?table(["顺位 / 员工","周工时","新增加班","补班报价"],eligible.map((r,i)=>[(i+1)+" · "+esc(r.name),hrs(r.before)+" → "+hrs(r.after),hrs(r.overtime),yuan(r.pay)])):empty("本轮无合格候选"))+
    details("排除依据（"+(entries.length-eligible.length)+"）",entries.filter(r=>r.reasons.length).map(r=>'<p class="note"><b>'+esc(r.name)+'</b> · '+esc(r.reasons.join("；"))+'</p>').join(""));
}
function caseView(){
  if(!state.cases.length) return empty("暂无请假记录。");
  return state.cases.map(c=>{
    const events=state.audit.filter(e=>e.case_id===c.id), last=events.find(e=>e.data.ranking);
    const offers=state.offers.filter(o=>o.case_id===c.id).reverse(), approval=state.approvals.find(a=>a.case_id===c.id);
    const volunteers=state.volunteers.filter(v=>v.case_id===c.id);
    return '<article class="case"><div class="sectionhead"><h3>'+esc(nameOf(c.employee))+' · '+esc(c.role)+'</h3>'+badge(c.status,c.status!=="已补位")+'</div>'+
      '<p class="note">'+esc(c.period)+'<br>请假说明 · '+esc(c.reason)+'</p>'+
      (offers.length?table(["受邀人","邀约状态","发出 / 截止","回复时间","等待","说明"],offers.map(o=>[
        esc(nameOf(o.employee)),esc(o.status),
        esc(timestamp(o.invited_at))+"<br>"+esc(timestamp(o.expires_at)),esc(timestamp(o.replied_at)),
        esc(offerWait(o)),esc(o.reason||"—")
      ])):"")+
      (volunteers.length?'<p class="note">自愿补班队列 · 按候选顺位处理</p>'+table(["员工","报名时间","状态","说明"],volunteers.map(v=>[
        esc(nameOf(v.employee)),esc(timestamp(v.registered_at)),esc(v.status),esc(v.reason||"—")
      ])):"")+
      (canVolunteer(c)?button("自愿补班","自愿补班",c.id):"")+
      (approval?'<p class="note">跨店借调 · '+esc(approval.status)+'</p>'+(approval.status==="待审批"?(speaker()==="manager"?button("批准借调","approve",approval.id)+button("驳回","deny",approval.id):button("切换店长审批","switch","manager")):""):"")+
      (last?ranking(last):"")+'</article>';
  }).join("");
}
function orderView(){
  const orders=state.cases.map(c=>c.order).filter(Boolean);
  if(!orders.length) return empty("接班人接受整班并通过复核后，这里将显示排班变更单。");
  return orders.map(o=>{
    const r=o.replacement;
    const confirmation=o.source==="自愿补班"
      ? [["补班来源","自愿补班"],["报名时间",timestamp(o.registered_at)]]
      : [["补班来源",o.source||"历史记录未标注"],["邀约发出时间",timestamp(o.invited_at)],["员工回复时间",timestamp(o.replied_at)],["回复用时",minutesText(o.reply_wait_minutes)]];
    return '<article class="receipt"><div class="sectionhead"><small>变更单 #'+short(o.case_id)+'</small>'+badge(o.status)+'</div><h3>'+esc(o.old_name)+' → '+esc(o.new_name)+'</h3><p class="sub">'+esc(o.time+" · "+o.role)+'</p>'+
      facts([["原排班工资",yuan(o.original.pay)],["原员工周工时",hrs(o.original.after)+" → "+hrs(o.original.before)],["接班人周工时",hrs(r.before)+" → "+hrs(r.after)],["正常 / 加班",hrs(r.regular)+" / "+hrs(r.overtime)],["基础工资 + 加班溢价",yuan(r.base)+" + "+yuan(r.premium)],["补班排班工资",yuan(r.pay)],["原班 / 补班规则","v"+o.original_rule+" / v"+o.rule.version],...confirmation])+
      '<div class="sectionhead"><small>相对事件前原班表</small><b class="amount">'+(o.delta<0?"节省 ":o.delta>0?"增加 ":"持平 ")+yuan(Math.abs(o.delta))+'</b></div>'+
      details("事件前后班表与覆盖",shiftTable(o.before)+shiftTable(o.after)+'<p class="note">'+o.coverage.map(c=>esc(c.role)+" "+c.filled+"/"+c.needed).join(" · ")+'</p>')+
      details("邀约与拦截记录",o.audit.filter(e=>e.data.ranking || e.kind==="拒绝邀约").map(e=>e.data.ranking?ranking(e):'<p class="note">'+esc(nameOf(e.data.employee)+" · "+e.data.reason)+'</p>').join(""))+
      button("导出变更单 JSON","export",o.case_id)+'</article>';
  }).join("");
}
function logs(){
  return block("模型与消息调用记录",state.calls.length?table(["消息 / 来源","模型 / 耗时","意图 / 结果"],state.calls.map(c=>[
    '<span title="'+esc(c.message)+'">'+short(c.message)+'</span><br>'+esc(c.source),esc(c.model||"—")+"<br>"+c.ms+" ms",esc(c.intent||"—")+"<br>"+esc(c.result)])):empty("尚无消息调用。"))+
    block("决策日志",state.audit.length?state.audit.map(e=>'<div class="logline"><b>'+esc(e.kind)+'</b><small>消息或操作 #'+short(e.message)+' · '+esc(e.at)+'</small>'+
      (e.data.ranking?details("查看当次排序与排除依据",ranking(e)):details("查看事件数据",'<pre>'+esc(JSON.stringify(e.data,null,2))+'</pre>'))+'</div>').join(""):empty("尚无业务事件。"));
}
function ruleView(){
  const p=state.rules;
  return block("门店实训规则 v"+p.version,facts([["计时周期","上海时间 · 周一至下周一"],["周正常工时阈值",hrs(p.threshold)],["单人周上限",hrs(p.cap)],["加班倍率",p.multiplier+" 倍"],["持证资深代兼职",p.senior_covers_part?"允许":"关闭"],["整班最低配置","1 名持证资深咖啡师 + 2 名兼职"]])+
    '<p class="note">合格员工先按补班报价排序，同价时依次比较新增加班分钟和员工编号。报价合计四舍五入到分，包含基础工资与加班溢价。</p>'+
    (speaker()==="manager"?button("编辑规则","editrules"):button("切换店长维护规则","switch","manager")));
}
function desk(){
  const weekly = tab === "week";
  $("workbench").classList.toggle("week-layout", weekly);
  $("week-toolbar").hidden = !weekly;
  for (const control of document.querySelectorAll("[data-tab]")) {
    const selected = control.dataset.tab === tab;
    control.classList.toggle("on", selected);
    if (selected) control.setAttribute("aria-current", "page");
    else control.removeAttribute("aria-current");
  }

  const body = $("deskbody");
  const previous = weekly ? body.querySelector(".week-scroll") : null;
  const scrollLeft = previous?.scrollLeft;
  const restoreFocus = previous && document.activeElement === previous;
  const views = {shift:shiftView,week:weekView,cases:caseView,orders:orderView,log:logs,rules:ruleView};
  body.innerHTML = views[tab]();
  const scroller = body.querySelector(".week-scroll");
  if (!scroller) return;
  if (previous?.dataset.weekStart === scroller.dataset.weekStart) {
    scroller.scrollLeft = scrollLeft;
    if (restoreFocus) scroller.focus({preventScroll:true});
  } else if (scroller.scrollWidth > scroller.clientWidth) {
    const today = scroller.querySelector("thead .week-today");
    if (today) {
      const employee = scroller.querySelector("thead .week-person");
      scroller.scrollLeft = today.getBoundingClientRect().left - employee.getBoundingClientRect().right;
    }
  }
}
async function send(action, target){
  const shortcuts={"确认请假":"确认该时段请假","接受邀约":"接受该时段邀约","拒绝邀约":"拒绝邀约",
                   "询问班表":"查询当前或下一班表","主动顶班":"主动顶班"};
  if(action==="申请请假"){
    const shift=state.roster.find(item=>item.id===target);
    if(!shift)return;
    shortcuts[action]=shift.start.replace("T"," ")+"–"+shift.end.slice(11,16)+" 请假";
  }
  if(action==="主动顶班" || action==="自愿补班"){
    const gap=state.cases.find(c=>c.id===target);
    if(!gap)return;
    shortcuts[action]=gap.period+" 自愿补班";
  }
  const body=action?shortcuts[action]:$("body").value.trim();
  if(!body) return;
  const sentChat=chat;
  if(!action) $("body").value=drafts[sentChat]="";
  const req={message_id:crypto.randomUUID(),sender_id:speaker(),chat_id:sentChat,text:body};
  if(action) Object.assign(req,{action,target});
  try{
    const result=await post("message",req);
    if(result.status==="待重试") notice(result.result);
    await refresh();
    if(action==="接受邀约" && state.cases.some(c=>c.order?.message===req.message_id)) tab="orders";
    else if(action==="确认请假" || action==="拒绝邀约" || action==="主动顶班" || action==="自愿补班") tab="cases";
    desk(); $("feed").scrollTop=$("feed").scrollHeight;
  }catch(e){
    if(!action){
      if(chat===sentChat && !$("body").value) $("body").value=body;
      else if(chat!==sentChat && !drafts[sentChat]) drafts[sentChat]=body;
    }
    notice(e.message);
  }
}
$("composer").onsubmit=e=>{e.preventDefault();send();};
$("body").onkeydown=e=>{if(e.key==="Enter" && !e.shiftKey && !e.isComposing && e.keyCode!==229){e.preventDefault();send();}};
$("speaker").onchange=render;
async function moveClock(change, closeDialog = false){
  if (movingClock) return;
  movingClock = true;
  renderClock();
  $("save-clock").disabled = true;
  $("clock-error").textContent = "";
  try {
    await post("clock", change);
    await refresh();
    if (closeDialog) $("clockbox").close();
  } catch (error) {
    if (closeDialog) $("clock-error").textContent = error.message;
    else notice(error.message);
  } finally {
    movingClock = false;
    $("save-clock").disabled = false;
    renderClock();
  }
}
for (const control of document.querySelectorAll("[data-clock-minutes]")) {
  control.onclick = () => moveClock({minutes: Number(control.dataset.clockMinutes)});
}
$("open-clock").onclick = () => {
  const target = $("clock-target");
  const current = state.clock.slice(0,16);
  target.min = current;
  target.value = current;
  $("opening-preset").disabled = !state.before_opening || state.before_opening <= current;
  $("clock-error").textContent = "";
  $("clockbox").showModal();
};
$("opening-preset").onclick = () => {$("clock-target").value = state.before_opening;};
$("clockform").onsubmit = (event) => {
  event.preventDefault();
  moveClock({at: $("clock-target").value}, true);
};
document.addEventListener("click",async e=>{
  const b=e.target.closest("button"); if(!b) return;
  if(b.dataset.chat){switchChat(b.dataset.chat);return;}
  try{
    if(b.dataset.tab && state){
      const needsWeek = b.dataset.tab === "week" || tab === "week";
      tab=b.dataset.tab;
      desk();
      if(needsWeek) await refresh();
      return;
    }
    if(b.dataset.weekNav){
      const direction = b.dataset.weekNav;
      const anchor = direction === "current" ? "current" : state.week?.[direction];
      if(anchor){
        weekAnchor = anchor;
        desk();
        await refresh();
      }
      return;
    }
    const action=b.dataset.action, id=b.dataset.id; if(!action) return;
    if(action==="switch"){
      if(id==="manager") switchChat(MANAGER);
      else{$("speaker").value=id;switchChat(GROUP);render();}
      return;
    }
    if(action==="retry"){await post("retry",{message_id:id});await refresh();return;}
    if(action==="approve" || action==="deny"){await post("review",{id,sender_id:speaker(),approve:action==="approve"});await refresh();return;}
    if(action==="editrules"){
      for(const k of ["threshold","cap","multiplier"]) $(k).value=state.rules[k];
      $("senior-covers-part").checked=Boolean(state.rules.senior_covers_part);
      editVersion=state.rules.version;$("rulebox").showModal();return;
    }
    if(action==="export"){
      const order=state.cases.find(c=>c.id===id).order;
      const url=URL.createObjectURL(new Blob([JSON.stringify(order,null,2)],{type:"application/json"}));
      const a=document.createElement("a");a.href=url;a.download="排班变更单-"+id.slice(0,8)+".json";a.click();setTimeout(()=>URL.revokeObjectURL(url),1500);return;
    }
    await send(action,id);
  }catch(err){notice(err.message);}
});
$("ruleform").onsubmit=async e=>{
  e.preventDefault();
  try{
    await post("rules",{
      sender_id:speaker(), version:editVersion, threshold:Number($("threshold").value),
      cap:Number($("cap").value), multiplier:$("multiplier").value,
      senior_covers_part:$("senior-covers-part").checked
    });
    $("rulebox").close();await refresh();
  }catch(err){notice(err.message);}
};
function invalidate(){
  configRevision++;ticket=null;$("testresult").textContent="";
  $("online").hidden=$("modelmode").value!=="online";
  $("keylabel").hidden=$("credential").value==="backend";
  $("apply").disabled=!$("online").hidden;
}
$("settings").onclick=()=>{
  $("modelmode").value=state.settings.mode==="真实模型"?"online":"offline";
  $("preset").value="";$("base").value=state.settings.base;$("modelid").value=state.settings.model;
  $("key").value="";invalidate();$("testresult").textContent=state.settings.configured?"当前凭据已配置":"";
  $("model").showModal();
};
$("model").onclose=()=>{$("key").value="";invalidate();};
for(const k of ["modelmode","modelid","key","credential"]) $(k).oninput=invalidate;
$("base").oninput=()=>{$("key").value="";$("preset").value="";invalidate();};
$("preset").onchange=()=>{$("base").value=$("preset").value;$("key").value="";invalidate();};
$("test").onclick=async ()=>{
  invalidate();const revision=configRevision;
  const data={base:$("base").value,model:$("modelid").value,key:$("key").value,backend:$("credential").value==="backend"};
  $("key").value="";$("test").disabled=true;$("testresult").textContent="正在测试虚构样例…";
  try{const r=await post("test",data);if(revision!==configRevision)return;ticket=r.ticket;$("apply").disabled=false;$("testresult").textContent="已配置 · "+r.model+" · "+r.intent+" · "+r.ms+" ms";}
  catch(e){if(revision===configRevision)$("testresult").textContent=e.message;}finally{$("test").disabled=false;}
};
$("apply").onclick=async()=>{
  try{await post("apply",{mode:$("modelmode").value,ticket});$("model").close();await refresh();notice("配置已应用");}catch(e){$("testresult").textContent=e.message;}
};
$("reset").onclick=()=>$("resetbox").showModal();
$("cancelreset").onclick=()=>$("resetbox").close();
$("doreset").onclick=async()=>{
  try{await post("reset",{});$("speaker").value="E01";chat=GROUP;drafts[GROUP]=drafts[MANAGER]=$("body").value="";tab="shift";weekAnchor="current";$("resetbox").close();await refresh();render();}catch(e){notice(e.message);}
};
refresh().catch(e=>notice(e.message));
setInterval(()=>{if(!document.hidden)refresh().catch(e=>notice(e.message));},1000);
