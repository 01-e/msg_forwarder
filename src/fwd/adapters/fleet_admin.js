"use strict";
const $ = id => document.getElementById(id);
const states = {running:"运行中", exited:"已停止", created:"已创建", restarting:"重启中",
  missing:"未创建", paused:"已暂停", dead:"异常", conflict:"绑定冲突", unknown:"状态未知"};
const captions = {start:"启动实例", stop:"停止实例", restart:"重启实例",
  update:"切换镜像版本并更新", delete:"删除实例"};
const filters = {all:"全部", on:"运行中", off:"已停止", attention:"待处理"};
let model, filter="all", modal, draft=false, submitting=false, connected=false;
let timer, generation=0, lastRender="", savedVersion, lastJob;
function message(id, text="", error=false) {
  const el=$(id);
  el.hidden=!text;
  el.classList.toggle("error",error);
  el.textContent=text;
}
function group(c) {
  if (c.state==="running" && c.ready) return "on";
  return c.state==="exited" ? "off" : "attention";
}
function build(c) {
  const node=$("card").content.firstElementChild.cloneNode(true);
  const get=s=>node.querySelector(s);
  const text=(s,v)=>{get(s).textContent=v;};
  const job=model.operations.findLast(j=>j.client_name===c.client_name);
  const disabled=!connected || c.busy || ["conflict","unknown"].includes(c.state);
  const running=c.state==="running";
  text(".avatar",c.display_name[0].toUpperCase());
  text("h2",c.display_name);
  text(".project",c.client_name);
  text(".port",c.port);
  text(".memory",c.memory || (c.state==="exited"?"—":"暂无数据"));
  text(".version",c.actual_image || c.image);
  text(".directory",c.runtime);
  text(".badge",c.busy?"处理中":running&&!c.ready?"等待就绪":states[c.state]||"异常");
  get(".badge").classList.add(c.busy?"attention":group(c));
  let info="";
  if (c.state==="conflict") info="项目、端口或目录存在冲突，操作已暂停。请核对客户登记。";
  if (running && !c.ready) info="正在等待转发总台就绪。";
  if (c.actual_image && c.actual_image!==c.image) info+=" 配置镜像为 "+c.image+"，与当前运行版本不同。";
  if (job && job.status!=="done") {
    info+=" "+job.message;
    if (job.status==="failed" && job.previous_image) info+=" 原镜像 "+job.previous_image;
  }
  if (info) {
    get(".feedback").hidden=false;
    get(".feedback").classList.toggle("error",!c.busy);
    text(".feedback",info.trim());
  }
  if (c.ready && !disabled) get("a").href="http://127.0.0.1:"+c.port+"/";
  else get("a").setAttribute("aria-disabled","true");
  for (const button of node.querySelectorAll("button")) {
    let act=button.dataset.action;
    if (act==="toggle") {
      act=running?"stop":"start";
      button.textContent=captions[act];
    }
    button.disabled=disabled || (act==="restart" && !running);
    button.onclick=()=>openDialog(c,act);
  }
  return node;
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
  $("create").querySelector("button").disabled=!online || submitting || !!model.invalid || !model.default_image;
  $("defaults").querySelector("button").disabled=!connected || submitting;
  $("saved").textContent=model.default_image?"开户使用 "+model.default_image+"，不影响已有客户。":"请填写默认镜像。";
  const query=$("search").value.trim().toLowerCase();
  const all=model.clients;
  for (const b of $("filters").children) {
    const key=b.dataset.filter;
    const count=all.filter(c=>key==="all"||group(c)===key).length;
    b.textContent=filters[key]+" "+count;
    b.setAttribute("aria-pressed",String(filter===key));
  }
  const shown=all.filter(c=>(filter==="all"||group(c)===filter)
    && [c.display_name,c.client_name,String(c.port)].some(v=>v.toLowerCase().includes(query)));
  const stamp=JSON.stringify([connected,shown,model.operations]);
  if (stamp!==lastRender) {
    lastRender=stamp;
    $("list").replaceChildren(...shown.map(build));
  }
  $("list").setAttribute("aria-busy","false");
  message("empty",shown.length?"":all.length?"没有匹配的客户，请更换筛选条件。":
    "尚未登记客户。在上方输入客户名称，点击「新增客户」即可开户。");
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
    if (!draft) {
      $("image").value=model.default_image;
      savedVersion=model.revision;
    }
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
    if (!model) message("warning","无法读取看板。请检查总控台服务，然后刷新。",true);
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
      draft=false;
      lastJob=null;
      message("notice","默认镜像已保存，仅用于之后开户的客户。");
    } else {
      lastJob=result.id;
      if (path==="/clients") {
        $("name").value="";
        $("search").value="";
        filter="all";
      }
      message("notice","已提交，正在核实实例状态…");
    }
    $("modal").close();
  } catch (error) {
    const detail=error instanceof TypeError?"连接中断，请先刷新核对操作结果。":error.message;
    message("notice",detail,true);
    if ($("modal").open) message("problem",detail,true);
    if (path==="/default-image") draft=false;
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
  $("accept").disabled=submitting || (deleting && $("typed").value!==modal.c.display_name);
  $("accept").textContent=purge?"永久删除":modal?captions[modal.act]:"知道了";
}
function openDialog(c,act) {
  if (submitting) return;
  modal=c?{c,act}:null;
  $("title").textContent=c?captions[act]:"咸鱼客户 3 步开户操作说明";
  const deleting=act==="delete";
  $("details").hidden=deleting;
  $("details").textContent=deleting?"":c?[c.display_name+" · 端口 "+c.port,c.client_name,
    act==="update"?"当前镜像 "+(c.actual_image||c.image):
    act==="start"?"确认启动此客户的转发服务？":"操作会中断此客户的转发服务，不会修改客户业务状态。"].join("\n"):
    "1. 确认 Docker 已连接，核对上方默认镜像。\n\n2. 输入客户名称，点击「新增客户」。系统分配端口并启动独立实例。\n\n3. 等待总台就绪，点击「打开转发总台」，扫码登录、配置转发线路并保存生效。\n\n远程操作还需将对应的客户端口转发到本机同号端口。";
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
  $("cancel").hidden=!c;
  message("problem");
  confirmState();
  $("modal").showModal();
  $("confirm").querySelector(".modal-body").scrollTop=0;
}
$("confirm").onsubmit=e=>{
  e.preventDefault();
  if ($("accept").disabled) return;
  if (!modal) return $("modal").close();
  const {c,act}=modal;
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
$("typed").oninput=confirmState;
$("purge").onchange=confirmState;
$("image").oninput=()=>{draft=true;};
$("defaults").onsubmit=e=>{
  e.preventDefault();
  send("/default-image",{revision:savedVersion,image:$("image").value.trim()});
};
$("create").onsubmit=e=>{
  e.preventDefault();
  send("/clients",{revision:model.revision,display_name:$("name").value});
};
$("guide").onclick=()=>openDialog();
$("refresh").onclick=refresh;
$("search").oninput=draw;
for (const button of $("filters").children) button.onclick=()=>{filter=button.dataset.filter;draw();};
refresh();
