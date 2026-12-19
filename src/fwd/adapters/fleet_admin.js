"use strict";
const $ = id => document.getElementById(id);
const states = {running:"运行中", exited:"已停止", created:"已创建", restarting:"重启中",
  missing:"未创建", paused:"已暂停", dead:"异常", conflict:"绑定冲突", unknown:"状态未知"};
const captions = {create:"创建并启动", defaults:"保存默认镜像", start:"启动实例", stop:"停止实例", restart:"重启实例",
  update:"切换镜像版本并更新", delete:"删除实例"};
let model, filter="all", modal, submitting=false, connected=false;
let timer, generation=0, lastRender="", lastJob, selected, frameKey, deadline;
function message(id, text="", error=false) {
  const el=$(id);
  el.hidden=!text;
  el.classList.toggle("error",error);
  el.textContent=text;
}
function group(c) {
  if (c.busy) return "attention";
  if (c.state==="running" && c.ready) return "on";
  return c.state==="exited" ? "off" : "attention";
}
function badge(el,c) {
  el.className="badge "+group(c);
  el.textContent=c.busy?"处理中":c.state==="running"&&!c.ready?"等待就绪":states[c.state]||"异常";
}
function build(c) {
  const node=$("card").content.firstElementChild.cloneNode(true);
  const button=node.querySelector("button");
  button.setAttribute("aria-pressed",String(selected===c.client_name));
  button.title=c.display_name+" · "+c.client_name;
  button.querySelector(".avatar").textContent=Array.from(c.display_name)[0].toUpperCase();
  button.querySelector("strong").textContent=c.display_name;
  button.querySelector(".port").textContent=c.port;
  badge(button.querySelector(".badge"),c);
  button.onclick=()=>{
    selected=c.client_name;
    draw();
    $("list").querySelector('[aria-pressed="true"]').focus({preventScroll:true});
  };
  return node;
}
function placeholder(title,hint="",label="",action=null,clean=false) {
  $("placeholder").hidden=false;
  $("stateTitle").textContent=title;
  $("hint").textContent=hint;
  $("next").hidden=!label;
  $("next").textContent=label;
  $("next").onclick=action;
  $("clean").hidden=!clean;
}
function unmount() {
  clearTimeout(deadline);
  $("console")?.remove();
  frameKey=null;
}
function embed(c,url) {
  const key=[c.client_name,c.revision,url].join("/");
  if (frameKey===key) return;
  unmount();
  frameKey=key;
  placeholder("正在连接转发总台…",c.display_name+" · 端口 "+c.port);
  const frame=document.createElement("iframe");
  frame.id="console";
  frame.title=c.display_name+" · 转发总台";
  frame.referrerPolicy="origin";
  frame.src=url;
  frame.hidden=true;
  $("stage").append(frame);
  deadline=setTimeout(()=>{
    frame.remove();
    placeholder("未能连接转发总台","请核对端口映射和客户镜像版本，或在新标签页独立打开。",
      "重新连接",()=>{unmount();refresh();});
  },10000);
}
window.addEventListener("message",event=>{
  const frame=$("console");
  if (!frame || event.source!==frame.contentWindow || event.origin!==new URL(frame.src).origin ||
      event.data!=="fwd:ready") return;
  clearTimeout(deadline);
  $("placeholder").hidden=true;
  frame.hidden=false;
});
function workspace(c,online) {
  $("controls").hidden=!c;
  message("feedback");
  if (!c) {
    unmount();
    placeholder("尚未添加客户","新增客户后，可在这里登录飞书并设置转发线路。",
      $("add").disabled?"":"＋ 新增客户",()=>$("add").click());
    return;
  }
  const running=c.state==="running";
  const blocked=!online || c.busy || ["conflict","unknown"].includes(c.state);
  const ready=running && c.ready && !blocked;
  if ($("project").textContent!==c.client_name) document.querySelector("details").open=false;
  document.querySelector("h1").textContent=c.display_name;
  badge($("status"),c);
  $("project").textContent=c.client_name;
  $("directory").textContent=c.runtime;
  $("port").textContent=c.port;
  $("version").textContent=c.actual_image||c.image;
  $("memory").textContent=c.memory||"暂无数据";
  const job=model.operations.findLast(j=>j.client_name===c.client_name);
  const notes=[];
  if (c.actual_image && c.actual_image!==c.image) notes.push("配置镜像为 "+c.image+"，与运行版本不同。");
  if (job && job.status!=="done") {
    notes.push(job.message);
    if (job.previous_image) notes.push("原镜像 "+job.previous_image);
  }
  message("feedback",notes.join(" "),job?.status==="failed");
  for (const button of document.querySelectorAll("[data-action]")) {
    let act=button.dataset.action;
    if (act==="toggle") {
      act=running?"stop":"start";
      button.textContent=running?"停止":"启动";
    }
    button.disabled=blocked || submitting || (act==="restart" && !running);
    button.onclick=()=>openDialog(c,act);
  }
  $("open").setAttribute("aria-disabled",String(!ready));
  if (ready) {
    const url="http://"+location.hostname+":"+c.port+"/";
    $("open").href=url;
    embed(c,url);
    return;
  }
  $("open").removeAttribute("href");
  unmount();
  if (c.busy) placeholder("正在处理实例…","完成后将自动刷新。");
  else if (c.state==="conflict") placeholder("实例绑定冲突","请核对登记的项目、端口和目录。","刷新状态",refresh);
  else if (blocked) placeholder("暂时无法核实实例状态","请检查 Docker 和总控台连接。","刷新状态",refresh);
  else if (running || c.state==="restarting") placeholder("正在等待总台就绪","连接成功后将自动显示转发总台。","刷新状态",refresh);
  else {
    const missing=c.state==="missing";
    placeholder(missing?"实例尚未创建":"实例"+(states[c.state]||"异常"),
      missing?"客户已登记，启动后将创建独立容器。":"启动实例后，可在这里管理飞书账号和转发线路。",
      missing?"创建并启动":"启动实例",()=>openDialog(c,"start"),true);
    $("clean").onclick=()=>openDialog(c,"delete");
  }
}
function draw() {
  if (!model) return;
  const online=connected && model.docker_status==="online";
  $("engine").textContent=online?"Docker 已连接":connected?"Docker 未连接":"服务未连接";
  $("engine").className="badge "+(online?"on":"attention");
  const warnings=[];
  if (!connected) warnings.push("无法连接总控台，当前显示上次数据。请检查启动窗口并刷新。");
  else if (!online) warnings.push("无法连接本机 Docker。请启动 Docker Desktop 或检查引擎权限，再刷新状态。");
  if (model.invalid) warnings.push(model.invalid+" 份客户配置异常，请检查 clients 目录，修复后再开户。");
  if (!model.default_image) warnings.push("默认镜像配置异常，请重新保存。");
  message("warning",warnings.join(" "));
  $("add").disabled=!online || submitting || !!model.invalid || !model.default_image;
  $("settings").disabled=!connected || submitting;
  const query=$("search").value.trim().toLowerCase();
  const all=model.clients;
  const current=all.find(c=>c.client_name===selected)||all.find(c=>group(c)==="on")||all[0];
  selected=current?.client_name;
  $("count").textContent=all.length+" 个客户";
  for (const b of $("filters").children) {
    const key=b.dataset.filter;
    b.setAttribute("aria-pressed",String(filter===key));
  }
  const shown=all.filter(c=>(filter==="all"||group(c)===filter)
    && [c.display_name,c.client_name,String(c.port)].some(v=>v.toLowerCase().includes(query)));
  const stamp=JSON.stringify([selected,shown.map(c=>[c.client_name,c.display_name,c.port,c.state,c.ready,c.busy])]);
  if (stamp!==lastRender) {
    lastRender=stamp;
    $("list").replaceChildren(...shown.map(build));
  }
  $("list").setAttribute("aria-busy","false");
  message("empty",shown.length?"":all.length?"没有匹配的客户":"暂无客户");
  workspace(current,online);
}
function schedule() {
  clearTimeout(timer);
  timer=setTimeout(refresh,model?.operations.some(j=>j.status==="busy")?1400:12000);
}
async function request(path,body) {
  const res=await fetch("/api/fleet"+path,body?{method:"POST",headers:{
    "Content-Type":"application/json","X-Console-Token":model.token},body:JSON.stringify(body)}:{cache:"no-store"});
  const data=await res.json();
  if (!res.ok) throw new Error(res.status===403?"页面已过期，请重新加载。":
    data.error && /[\u3400-\u9fff]/.test(data.error)?data.error:"操作未完成，请刷新并检查服务。");
  return data;
}
async function refresh() {
  const ticket=++generation;
  clearTimeout(timer);
  $("refresh").disabled=true;
  try {
    const fresh=await request("");
    if (ticket!==generation) return;
    model=fresh;
    connected=true;
    $("time").textContent="更新于 "+new Date().toLocaleTimeString("zh-CN",{hour12:false});
    const job=model.operations.find(j=>j.id===lastJob);
    if (job) {
      const client=model.clients.find(c=>c.client_name===job.client_name);
      message("notice",(client?.display_name || job.client_name)+" · "+job.message,job.status==="failed");
      if (job.status!=="busy") lastJob=null;
    } else if (lastJob) {
      lastJob=null;
      message("notice","未查询到操作结果，请核对当前状态，避免重复提交。",true);
    }
  } catch {
    if (ticket!==generation) return;
    connected=false;
    if (!model) {
      $("engine").textContent="服务未连接";
      placeholder("无法读取客户列表","请检查总控台服务，然后刷新。","刷新状态",refresh);
    }
  } finally {
    if (ticket===generation) {
      $("refresh").disabled=false;
      draw();
      schedule();
    }
  }
}
async function send(path,body) {
  if (submitting || !connected) return;
  submitting=true;
  generation++;
  clearTimeout(timer);
  draw();
  $("accept").disabled=true;
  $("cancel").disabled=true;
  message("problem");
  message("notice","正在核对配置，请稍候…");
  try {
    const result=await request(path,body);
    if (path==="/default-image") {
      lastJob=null;
      message("notice","默认镜像已保存，仅用于之后开户的客户。");
    } else {
      lastJob=result.id;
      if (path==="/clients") {
        selected=result.client_name;
        $("search").value="";
        filter="all";
      }
      message("notice","已提交，正在核实实例状态…");
    }
    if (["restart","update"].includes(body.action) && selected===body.client_name) unmount();
    $("modal").close();
  } catch (error) {
    const detail=error instanceof TypeError?"连接中断，请先刷新核对操作结果。":error.message;
    message("notice",detail,true);
    if ($("modal").open) message("problem",detail,true);
  } finally {
    submitting=false;
    $("cancel").disabled=false;
    confirmState();
    await refresh();
  }
}
function confirmState() {
  const deleting=modal?.act==="delete";
  const purge=deleting && $("purge").checked;
  $("purgeWarning").hidden=!purge;
  $("retain").hidden=purge;
  const empty=modal.act==="create" && !$("name").value.trim();
  $("accept").disabled=submitting || empty || (deleting && $("typed").value!==modal.c.display_name);
  $("accept").textContent=purge?"永久删除":captions[modal.act]||"知道了";
}
function openDialog(c,act) {
  if (submitting) return;
  modal={c,act,revision:model?.revision};
  $("title").textContent=act==="create"?"新增客户":act==="defaults"?"默认镜像":captions[act]||"开户指南";
  const deleting=act==="delete";
  $("create").hidden=act!=="create";
  $("name").required=act==="create";
  $("name").value="";
  $("defaults").hidden=act!=="defaults";
  $("image").required=act==="defaults";
  $("image").value=model?.default_image||"";
  $("saved").textContent="默认镜像  "+$("image").value;
  $("details").hidden=deleting || act==="create" || act==="defaults";
  $("details").textContent=deleting?"":c?[c.display_name+" · 端口 "+c.port,c.client_name,
    act==="update"?"当前镜像 "+(c.actual_image||c.image):
    act==="start"?"确认启动此客户的转发服务？":"操作会中断此客户的转发服务，不会修改客户业务状态。"].join("\n"):
    "1. 确认 Docker 已连接，在「默认镜像」中核对版本。\n\n2. 点击「新增客户」，输入名称，创建并启动实例。\n\n3. 在右侧转发总台扫码登录，配置转发线路并保存生效。\n\n远程管理时，请将 8700 和客户端口分别转发到本机同号回环端口。";
  $("remove").hidden=!deleting;
  if (deleting) {
    $("deleteName").textContent=c.display_name;
    $("deletePort").textContent=c.port;
    $("deletePath").textContent=c.runtime;
    $("typed").placeholder=c.display_name;
  }
  $("upgrade").hidden=act!=="update";
  $("newImage").value=act==="update"?c.image:"";
  $("newImage").required=act==="update";
  $("purge").checked=false;
  $("typed").value="";
  $("accept").className=act==="delete"?"red":"primary";
  $("cancel").hidden=!act;
  message("problem");
  confirmState();
  $("modal").showModal();
  if (act==="create") $("name").focus();
  if (act==="defaults") $("image").focus();
  $("confirm").querySelector(".modal-body").scrollTop=0;
}
$("confirm").onsubmit=e=>{
  e.preventDefault();
  if ($("accept").disabled) return;
  const {c,act,revision}=modal;
  if (act==="create") return send("/clients",{revision,display_name:$("name").value.trim()});
  if (act==="defaults") return send("/default-image",{revision,image:$("image").value.trim()});
  if (!c) return $("modal").close();
  const data={action:act,client_name:c.client_name,revision:c.revision};
  if (act==="update") data.image=$("newImage").value.trim();
  if (act==="delete") {
    data.purge_data=$("purge").checked;
    data.confirm_name=$("typed").value;
  }
  send("/action",data);
};
$("modal").oncancel=e=>{if(submitting)e.preventDefault();};
$("cancel").onclick=()=>$("modal").close();
$("name").oninput=confirmState;
$("typed").oninput=confirmState;
$("purge").onchange=confirmState;
$("settings").onclick=()=>openDialog(null,"defaults");
$("add").onclick=()=>openDialog(null,"create");
$("guide").onclick=()=>openDialog();
$("refresh").onclick=refresh;
$("search").oninput=draw;
for (const button of $("filters").children) button.onclick=()=>{filter=button.dataset.filter;draw();};
refresh();
