"use strict";
const $ = id => document.getElementById(id);
const node = (tag, text) => { const el = document.createElement(tag); if(text !== undefined) el.textContent = text; return el; };
async function api(path, method="GET", body) {
  const response = await fetch(path, {method, headers:{"Content-Type":"application/json"}, body:body === undefined ? undefined : JSON.stringify(body)});
  if(response.status === 401) { $("login").hidden=false; $("content").hidden=true; throw Error("Sign in to see your routines."); }
  if(!response.ok) { const data=await response.json(); throw Error(typeof data.detail === "string" ? data.detail : "Check the form and try again."); }
  return response.json();
}
async function action(fn) { try { await fn(); $("status").textContent="Saved."; await load(); } catch(e) { $("status").textContent=e.message; } }
function field(parent, title, type, value) { const label=node("label",title); const input=node("input"); input.type=type; if(type === "checkbox") input.checked=Boolean(value); else input.value=value; label.append(input); parent.append(label); return input; }
function button(parent,title,fn) { const b=node("button",title); b.type="button"; b.onclick=()=>action(fn); parent.append(b); }
async function load() {
 const data=await api("/api/routines"); $("login").hidden=true; $("content").hidden=false;
 $("paused").checked=data.settings.paused; $("timezone").value=data.settings.timezone;
 $("quiet-start").value=data.settings.quiet_start; $("quiet-end").value=data.settings.quiet_end;
 $("routine-list").replaceChildren();
 for(const r of data.routines) {
  const card=node("article"); card.append(node("h3",r.title));
  const enabled=field(card,"Enabled","checkbox",r.enabled), time=field(card,"Time","time",r.time);
  const days=node("div"); days.className="days"; const checks=["Mon","Tue","Wed","Thu","Fri","Sat","Sun"].map((d,i)=>field(days,d,"checkbox",r.days.split(",").includes(String(i)))); card.append(days);
  const label=node("label","Focus / preferences"); const text=node("textarea"); text.value=r.instruction; text.maxLength=2000; label.append(text); card.append(label);
  button(card,"Save",()=>api("/api/routines","POST",{id:r.id,kind:r.kind,title:r.title,time:time.value,enabled:enabled.checked,days:checks.flatMap((c,i)=>c.checked?[i]:[]),instruction:text.value}));
  if(r.kind === "follow_up") button(card,"Delete",()=>api("/api/routines/routines/"+encodeURIComponent(r.id),"DELETE"));
  $("routine-list").append(card);
 }
 $("goal-list").replaceChildren();
 for(const g of data.goals) {
  const card=node("article"); card.append(node("h3",g.title)); const label=node("label","Recorded progress"); const progress=node("textarea"); progress.value=g.progress; progress.maxLength=2000; label.append(progress); card.append(label);
  const stateLabel=node("label","Status"), state=node("select"); for(const s of ["active","paused","done"]) { const o=node("option",s); o.value=s; state.append(o); } state.value=g.state; stateLabel.append(state); card.append(stateLabel);
  button(card,"Save progress",()=>api("/api/routines/goals","POST",{id:g.id,title:g.title,progress:progress.value,state:state.value}));
  button(card,"Delete",()=>api("/api/routines/goals/"+encodeURIComponent(g.id),"DELETE")); $("goal-list").append(card);
 }
 $("updates").replaceChildren();
 if(!data.updates.length) $("updates").append(node("p","Your first update will appear when a routine is due."));
 for(const u of data.updates) {
  const card=node("article"); card.append(node("h3",u.title),node("p",`${u.slot} · ${u.state}${u.read ? " · read" : ""}`));
  const text=node("p",u.content || u.error || "Preparing your update…"); text.className="update-text"; card.append(text);
  if(!u.read && u.state === "ready") button(card,"Mark read",()=>api(`/api/routines/updates/${encodeURIComponent(u.id)}/read`,"POST"));
  $("updates").append(card);
 }
}
$("settings").onsubmit=e=>{e.preventDefault(); action(()=>api("/api/routines/settings","PUT",{paused:$("paused").checked,timezone:$("timezone").value,quiet_start:$("quiet-start").value,quiet_end:$("quiet-end").value}));};
$("new-routine").onsubmit=e=>{e.preventDefault(); const f=new FormData(e.target); action(async()=>{await api("/api/routines","POST",{kind:"follow_up",title:f.get("title"),instruction:f.get("instruction"),time:f.get("time"),days:[0,1,2,3,4,5,6],enabled:true}); e.target.reset();});};
$("new-goal").onsubmit=e=>{e.preventDefault(); const f=new FormData(e.target); action(async()=>{await api("/api/routines/goals","POST",{title:f.get("title"),progress:"",state:"active"}); e.target.reset();});};
$("login-form").onsubmit=e=>{e.preventDefault(); action(async()=>{await api("/api/login","POST",{passcode:$("passcode").value}); $("passcode").value="";});};
$("refresh").onclick=()=>action(load);
load().then(()=>$("status").textContent="").catch(e=>$("status").textContent=e.message);
