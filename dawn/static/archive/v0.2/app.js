"use strict";
(() => {
  const model = JSON.parse(document.getElementById("app-data").textContent);
  const $ = id => document.getElementById(id);
  const el = (tag, cls, text) => {
    const x = document.createElement(tag);
    if (cls) x.className = cls;
    if (text !== undefined && text !== null) x.textContent = String(text);
    return x;
  };
  const states = {verified:"Verified",reported:"Reported",blocked:"Blocked",failed:"Failed",pending:"Pending",running:"Running",unverified:"Unverified",unknown:"Unknown"};
  const symbols = {verified:"✓",reported:"≈",blocked:"!",failed:"×",pending:"·",running:"↻",unverified:"?",unknown:"?"};
  const reviewStates = new Set(["blocked","failed","unverified","unknown"]);
  const completeStates = new Set(["verified","reported"]);
  const rank = {blocked:0,failed:1,unverified:2,unknown:3,pending:4,running:5,reported:6,verified:7};
  const tasks = model.tasks;
  let selected = [...tasks].sort((a,b)=>rank[a.status]-rank[b.status])[0] || null;
  let filter = "all";
  const val = x => x === null || x === undefined ? "Unknown" : String(x);
  const price = x => x === null ? "Unknown" : x > 0 && x < .0001 ? "< $0.0001" : "$" + Number(x).toFixed(4).replace(/\.?0+$/,"");
  const elapsed = x => x === null ? "Unknown" : (x<60 ? Math.round(x)+"s" : Math.floor(x/3600)+"h "+Math.floor((x%3600)/60)+"m");
  const pair = (a,b) => a===null||b===null?"Unknown":a+" / "+b;
  const pill = state => el("span","state "+state,states[state] || "Unknown");
  function metric(title,value,note,accent="") {
    const box=el("article","metric");
    box.append(el("div","eyebrow",title),el("div","metric-value "+accent,value),el("div","metric-sub",note));
    return box;
  }
  $("mode").textContent=model.simulated?"SYNTHETIC FIXTURE":"OFFLINE SNAPSHOT";
  $("run-label").textContent=model.run;
  if(model.recovery_required)$("snapshot-status").textContent="Recovery review required";
  const fixture = model.fixture_cap!==null;
  const budgetValue=fixture?pair(model.fixture_used,model.fixture_cap):price(model.cost);
  const budgetNote=fixture?("Fixture units · "+val(model.fixture_reserved)+" reserved · not USD"):model.budget_limit===null?"Measured USD or unknown":"USD · budget "+price(model.budget_limit);
  $("metrics").append(
    metric("Scheduled tasks",val(model.total),"Queue snapshot"),
    metric("Needs review",model.blocked===null||model.failed===null?"Unknown":String(model.blocked+model.failed),"Blocked or failed","gold"),
    metric("Verified",pair(model.verified,model.total),model.simulated?"No live acceptance":"Independent report receipts","green"),
    metric("Budget / usage",budgetValue,budgetNote)
  );
  $("morning-metrics").append(
    metric("Verified",pair(model.verified,model.total),model.simulated?"Fixture only · zero live proof":"Independently recorded","green"),
    metric("Reported",val(model.reported),"Not independent acceptance"),
    metric("Files changed",model.changed===null?(model.known_changed===null?"Unknown":"≥ "+model.known_changed):String(model.changed),"Unique reported paths"),
    metric("Elapsed / USD",elapsed(model.elapsed),price(model.cost)+" · reported spend")
  );
  function show(view) {
    for(const key of ["evening","morning"]) $(key).hidden=key!==view;
    for(const btn of document.querySelectorAll("[data-view]")){
      btn.classList.toggle("active",btn.dataset.view===view);
      if(btn.dataset.view===view)btn.setAttribute("aria-current","page");else btn.removeAttribute("aria-current");
    }
    $("breadcrumb").textContent=view==="morning"?"Morning brief":"Shift queue";
  }
  for(const b of document.querySelectorAll("[data-view]")) b.addEventListener("click",()=>show(b.dataset.view));
  function setFilter(value){
    filter=value;
    for(const b of document.querySelectorAll("[data-filter]")){
      b.classList.toggle("selected",b.dataset.filter===filter);
      b.setAttribute("aria-pressed",String(b.dataset.filter===filter));
    }
    drawQueue();
  }
  for(const b of document.querySelectorAll("[data-filter]")) b.addEventListener("click",()=>setFilter(b.dataset.filter));
  function choose(task, goToQueue=false){
    selected=task;
    if(goToQueue){show("evening");setFilter("all");}
    else drawQueue();
    drawTask();
    drawMorningActions();
    if(goToQueue || window.matchMedia("(max-width:1080px)").matches) {
      $("task-panel").scrollIntoView({block:"start",behavior:"auto"});
    }
  }
  function drawQueue(){
    const rows=tasks.filter(t=>filter==="all" || filter==="review"&&reviewStates.has(t.status) || filter==="ready"&&completeStates.has(t.status));
    $("queue").replaceChildren();
    $("queue-count").textContent=rows.length+" shown";
    for(const t of rows){
      const button=el("button","task-row");
      button.type="button";
      button.setAttribute("aria-pressed",String(selected===t));
      const copy=el("div","");
      copy.append(el("div","task-title",t.title),el("div","task-note",t.note));
      button.append(el("div","task-icon "+t.status,symbols[t.status]),copy,pill(t.status));
      button.addEventListener("click",()=>choose(t));
      $("queue").append(button);
    }
    if(!rows.length)$("queue").append(el("p","empty","No tasks in this view."));
  }
  function kv(key,value){
    const x=el("div","kv");x.append(el("div","eyebrow",key),el("b","",val(value)));return x;
  }
  const preview=$("preview");
  function intent(action, task=null){
    // A dialog is only a text preview. No provider, file, auth or mutation.
    $("dialog-title").textContent=action==="stop"?"Stop shift preview":action==="merge"?"Merge review preview":action==="revise"?"Improve task preview":"Rollback review preview";
    $("dialog-explanation").textContent=model.simulated?"Synthetic fixture; real operation disabled.":"Offline snapshot; operation disabled.";
    const target={action,run_id:model.run,executed:false,authorized:false,sent:false};
    if(task){target.task_id=task.id;target.worktree_id=task.worktree;target.commit=task.commit;}
    $("dialog-target").textContent=JSON.stringify(target,null,2);
    if(typeof preview.showModal==="function")preview.showModal();else preview.setAttribute("open","");
  }
  $("close-preview").onclick=()=>{if(typeof preview.close==="function")preview.close();else preview.removeAttribute("open");};
  for(const b of document.querySelectorAll("[data-action=stop]"))b.addEventListener("click",()=>intent("stop"));
  function actions(task){
    const box=el("div","actiongroup");
    for(const [name,label,allowed] of [["merge","Merge preview",task.merge_preview],["revise","Improve preview",task.decision_preview],["discard","Rollback preview",task.decision_preview]]){
      const b=el("button","button"+(name==="discard"?" warn":""),label);
      b.type="button";b.disabled=!allowed;
      if(!allowed)b.title=name==="merge"?"Independent non-fixture record required.":"Exact checkout and revision unavailable.";
      if(allowed)b.addEventListener("click",()=>intent(name,task));
      box.append(b);
    }
    return box;
  }
  function drawTask(){
    const panel=$("task-panel");panel.replaceChildren();
    if(!selected){panel.append(el("p","empty","Select a task when a snapshot is available."));return;}
    const t=selected,head=el("div","detail-title"),titles=el("div","");
    titles.append(el("p","eyebrow","TASK DETAIL"),el("h2","",t.title));
    head.append(titles,pill(t.status));panel.append(head);
    const note=el("div","notice");note.append(el("strong","",t.note),el("p","",t.hint));panel.append(note);
    const grid=el("div","detail-grid");
    grid.append(kv("TASK ID",t.id),kv("REVISION",t.commit?t.commit.slice(0,12):null),kv("WORKTREE",t.worktree),kv("CHANGED FILES",t.changed),kv("DEPENDENCIES",t.dependencies.length?t.dependencies.join(", "):"None listed"));panel.append(grid);
    panel.append(el("h3","","Decision preview"),actions(t),el("p","tiny","Offline intents only. No actual merge, rollback, stop or permission response."));
    const section=el("section","section-rule");section.append(el("h3","","Recorded timeline"));
    const list=el("ol","timeline");
    for(const e of t.events){
      const li=el("li","");li.append(el("time","",e.at),el("span","",e.kind+" · "+e.detail));list.append(li);
    }
    if(t.events.length)section.append(list);else section.append(el("p","tiny","No timeline attached."));
    panel.append(section);
  }
  $("evidence-note").textContent=model.simulated?"Synthetic shift. Matching records are not proof of unattended agent work.":model.verification_mode==="independent_records"?"Independent-record mode. This UI displays the report; it does not re-run the checks.":"Legacy or missing independent evidence. Do not treat manifest matches as proof.";
  const sorted=[...tasks].sort((a,b)=>rank[a.status]-rank[b.status]);
  for(const t of sorted){
    const card=el("article","proof-card"),head=el("div","proof-head");
    head.append(el("h3","",t.title),pill(t.status));card.append(head,el("p","",t.note));
    if(t.checks.length){
      const list=el("ul","proof-checks");
      for(const check of t.checks){
        const li=el("li",""),copy=el("div","");
        copy.append(el("b","",check.name),el("small","",check.provenance));
        li.append(copy,el("span","check-result "+(model.simulated?"":check.outcome),(model.simulated?"fixture · ":"")+check.outcome));
        list.append(li);
      }
      card.append(list);
    }else card.append(el("p","tiny","No acceptance checks attached."));
    if(t.problems.length)card.append(el("p","tiny",t.problems.join(" · ")));
    card.append(el("p","tiny",t.video_reported?(t.video_reported+" reported recording reference(s); playback not validated here."):"No demo video attached."));
    const b=el("button","button","Inspect task");b.type="button";b.addEventListener("click",()=>choose(t,true));card.append(b);
    $("proof-list").append(card);
  }
  if(!tasks.length)$("proof-list").append(el("p","empty","No task evidence available."));
  function drawMorningActions(){
    $("morning-actions").replaceChildren();
    if(!selected){$("morning-actions").append(el("p","tiny","No selected task."));return;}
    $("morning-actions").append(el("h3","",selected.title),actions(selected));
  }
  drawQueue();drawTask();drawMorningActions();
})();
