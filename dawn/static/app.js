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
  const taskRank=t=>t.attention==="recorded_review"||t.attention==="diagnostic_review"?-1:rank[t.status];
  const taskSort=(a,b)=>taskRank(a)-taskRank(b)||((b.review_impact??-1)-(a.review_impact??-1));
  let selected = [...tasks].sort(taskSort)[0] || null;
  let search = "";
  let rowsById = new Map();
  let dialogOpener = null;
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
  $("mode").textContent=model.simulated?"Synthetic fixture":"Offline snapshot";
  $("run-label").textContent=model.run;
  $("capture-note").textContent=model.capture_source+" · "+
      (model.captured_at?"recorded "+model.captured_at:"capture time unknown")+
      " · offline, not live status";
  if(model.recovery_required)$("snapshot-status").textContent="Recovery review required";
  const fixture = model.fixture_cap!==null;
  const budgetValue=fixture?pair(model.fixture_used,model.fixture_cap):price(model.cost);
  const budgetNote=fixture?("Fixture units · "+val(model.fixture_reserved)+" reserved · not USD"):model.budget_limit===null?"Measured USD or unknown":"USD · budget "+price(model.budget_limit);
  $("metrics").append(
    metric("Scheduled tasks",val(model.total),"Queue snapshot"),
    metric("Review references shown",String(model.recorded_reviews+model.diagnostic_reviews),!model.review_index_consistent?"Review index inconsistent":model.diagnostic_reviews?model.recorded_reviews+" exact · "+model.diagnostic_reviews+" advisory only":model.review_count===null?"No full review index supplied":"Snapshot declares "+model.review_count+" open in total"),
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
  function returnToQueue(){
    const target=selected&&rowsById.get(selected.id)||$("task-search");
    if(typeof target.focus==="function")target.focus({preventScroll:true});
    target.scrollIntoView({block:"nearest",behavior:"auto"});
  }
  function choose(task, goToQueue=false){
    selected=task;
    if(goToQueue){show("evening");}
    drawQueue();drawTask();drawMorningActions();
    // Filter/search and selection are separate. Do not reset filters or
    // jump an unrelated view. Explicit inspection focuses the detail.
    if(goToQueue || window.matchMedia("(max-width:850px)").matches){
      if(typeof $("task-panel").focus==="function")$("task-panel").focus({preventScroll:true});
      $("task-panel").scrollIntoView({block:"start",behavior:"auto"});
    }else{
      const row=rowsById.get(task.id);
      if(row&&typeof row.focus==="function")row.focus({preventScroll:true});
    }
  }
  function drawQueue(){
    const rows=tasks.filter(t=>
      (filter==="all" || filter==="questions"&&(t.attention==="recorded_review"||t.attention==="diagnostic_review") ||
       filter==="review"&&t.attention==="inspect" || filter==="ready"&&completeStates.has(t.status)) &&
      (!search || (t.title+" "+t.id).toLowerCase().includes(search))
    ).sort(taskSort);
    rowsById = new Map();
    $("queue").replaceChildren();
    $("queue-count").textContent=rows.length+" of "+tasks.length+" shown";
    $("filter-notice").textContent=selected&&!rows.includes(selected)?
      "Selected task is outside this filter. Detail remains pinned.":"";
    $("clear-search").disabled=!search;
    for(const t of rows){
      const button=el("button","task-row");
      button.type="button";
      button.setAttribute("aria-pressed",String(selected===t));
      button.setAttribute("aria-controls","task-panel");
      rowsById.set(t.id,button);
      const copy=el("div","");
      copy.append(el("div","task-title",t.title),el("div","task-note",t.note));
      if(t.review_questions.length)copy.append(el("span","review-tag","Recorded open review"));
      if(t.diagnostic_reviews.length)copy.append(el("span","review-tag","Advisory reference · exact request absent"));
      if(t.review_impact!==null)copy.append(el("span","dependency-tag",t.review_impact+" pending task"+(t.review_impact===1?"":"s")+" also waiting"));
      if(t.status==="pending"&&t.attention==="dependency")copy.append(el("span","dependency-tag","Waiting"));
      button.append(el("div","task-icon "+t.status,symbols[t.status]),copy,pill(t.status));
      button.addEventListener("click",()=>choose(t));
      $("queue").append(button);
    }
    if(!rows.length)$("queue").append(el("p","empty","No tasks in this view."));
  }
  $("task-search").addEventListener("input",e=>{search=e.target.value.trim().toLowerCase();drawQueue();});
  $("clear-search").addEventListener("click",()=>{$("task-search").value="";search="";drawQueue();if(typeof $("task-search").focus==="function")$("task-search").focus();});
  function kv(key,value){
    const x=el("div","kv");x.append(el("div","eyebrow",key),el("b","",val(value)));return x;
  }
  const preview=$("preview");
  function intent(action, task=null, opener=null){
    dialogOpener=opener;
    // A dialog is only a text preview. No provider, file, auth or mutation.
    $("dialog-title").textContent=action==="stop"?"Stop shift preview":action==="merge"?"Merge review preview":action==="revise"?"Improve task preview":"Rollback review preview";
    $("dialog-explanation").textContent=model.simulated?"Synthetic fixture; real operation disabled.":"Offline snapshot; operation disabled.";
    const target={action,run_id:model.run,executed:false,authorized:false,sent:false};
    if(task){target.task_id=task.id;target.worktree_id=task.worktree;target.commit=task.commit;}
    $("dialog-target").textContent=JSON.stringify(target,null,2);
    if(typeof preview.showModal==="function")preview.showModal();else preview.setAttribute("open","");
  }
  const restoreDialogFocus=()=>{if(dialogOpener&&typeof dialogOpener.focus==="function")dialogOpener.focus({preventScroll:true});dialogOpener=null;};
  $("close-preview").onclick=()=>{if(typeof preview.close==="function")preview.close();else preview.removeAttribute("open");restoreDialogFocus();};
  preview.addEventListener("close",restoreDialogFocus);
  for(const b of document.querySelectorAll("[data-action=stop]"))b.addEventListener("click",()=>intent("stop",null,b));
  function actions(task){
    const box=el("div","actiongroup");
    for(const [name,label,allowed] of [["merge","Merge preview",task.merge_preview],["revise","Improve preview",task.decision_preview],["discard","Rollback preview",task.decision_preview]]){
      const b=el("button","button"+(name==="discard"?" warn":""),label);
      b.type="button";b.disabled=!allowed;
      if(!allowed)b.title=name==="merge"?"Independent non-fixture record required.":"Exact checkout and revision unavailable.";
      if(allowed)b.addEventListener("click",()=>intent(name,task,b));
      box.append(b);
    }
    return box;
  }
  function drawTask(){
    const panel=$("task-panel");panel.replaceChildren();
    if(!selected){panel.append(el("p","empty","Select a task when a snapshot is available."));return;}
    const t=selected,head=el("div","detail-title"),titles=el("div","");
    const back=el("button","button back-queue","← Back to queue");back.type="button";back.addEventListener("click",returnToQueue);panel.append(back);
    titles.append(el("p","eyebrow","Task "+t.id),el("h2","",t.title));
    head.append(titles,pill(t.status));panel.append(head);
    const note=el("div","notice");note.append(el("strong","",t.note),el("p","",t.hint));panel.append(note);
    const grid=el("div","detail-grid");
    grid.append(kv("Task ID",t.id),kv("Revision",t.commit),kv("Worktree",t.worktree),kv("Changed files",t.changed),kv("Dependencies",t.dependency_states.length?t.dependency_states.map(d=>d.id+" ("+d.status+")").join(", "):"None listed"));panel.append(grid);
    if(t.review_questions.length){
      const reviews=el("details","request-details");reviews.append(el("summary","",t.review_questions.length+" recorded open review"+(t.review_questions.length===1?"":"s")));
      for(const q of t.review_questions){
        const item=el("div","request-item");item.append(el("b","",q.label),el("p","tiny","Question: "+q.question_id),el("p","tiny","Attempt: "+q.attempt_id),el("p","tiny","Reference: "+q.reference));
        if(q.pending_tasks_also_waiting!==undefined)item.append(el("p","tiny",q.pending_tasks_also_waiting+" pending task(s) also waiting; not guaranteed unblocked."));
        reviews.append(item);
      }
      reviews.append(el("p","tiny","Recorded only. Review the actual request in the provider before responding."));panel.append(reviews);
    }
    if(t.diagnostic_reviews.length){
      const advisory=el("details","request-details");advisory.append(el("summary","",t.diagnostic_reviews.length+" advisory priority reference(s)"));
      for(const q of t.diagnostic_reviews){
        const item=el("div","request-item");item.append(el("b","",q.label),el("p","tiny","Question ID: "+q.question_id),
          el("p","tiny",q.pending_tasks_also_waiting+" pending task(s) also waiting; not guaranteed unblocked."),
          el("p","tiny","Exact attempt/question reference unavailable. No approval or reply preview."));advisory.append(item);
      }
      panel.append(advisory);
    }
    panel.append(el("h3","","Decision preview"),el("p","tiny",t.target_note),actions(t),el("p","tiny","Offline intents only. No actual merge, rollback, stop or permission response."));
    const section=el("section","section-rule");section.append(el("h3","","Recorded timeline"));
    const list=el("ol","timeline");
    for(const e of t.events){
      const li=el("li",""),stamp=el("time","",e.at.replace("T"," ").replace(/\.\d+Z$/,"Z"));stamp.title=e.at;li.append(stamp,el("span","",e.kind+" · "+e.detail));list.append(li);
    }
    if(t.events.length)section.append(list);else section.append(el("p","tiny","No timeline attached."));
    panel.append(section);
  }
  $("evidence-note").textContent=model.simulated?"Synthetic shift. Matching records are not proof of unattended agent work.":model.verification_mode==="independent_records"?"Independent-record mode. This UI displays the report; it does not re-run the checks.":"Legacy or missing independent evidence. Do not treat manifest matches as proof.";
  const sorted=[...tasks].sort(taskSort);
  const priorityGroups=[
    ["Recorded open reviews",sorted.filter(t=>t.attention==="recorded_review"),"No open review record attached."],
    ["Advisory priority references",sorted.filter(t=>t.diagnostic_reviews.length),"No additional validated diagnostic reference."],
    ["Inspect blockers / failures",sorted.filter(t=>t.attention==="inspect"),"No additional blockers in this snapshot."],
    ["Waiting dependencies",sorted.filter(t=>t.attention==="dependency"),"None listed."]
  ];
  const digestLines=[
    "DAWN — "+(model.simulated?"synthetic fixture":"offline snapshot"),
    "Run: "+model.run,
    model.capture_source+": "+(model.captured_at||"capture time unknown")+" (not live)",
    "Verified: "+pair(model.verified,model.total)+"; reported: "+val(model.reported),
    "Open reviews attached: "+model.recorded_reviews+"; priority references only: "+model.diagnostic_reviews+"; total declared: "+val(model.review_count)+(model.review_index_consistent?"":" (inconsistent index)"),
    "Reported spend: "+price(model.cost)+"; elapsed: "+elapsed(model.elapsed),
    "Changed files: "+(model.changed===null?(model.known_changed===null?"Unknown":"At least "+model.known_changed):String(model.changed)),
  ];
  for(const [label,group,empty] of priorityGroups){
    const block=el("section","priority-group");block.append(el("h3","",label+" · "+group.length));
    const list=el("ul","priority-list");
    for(const t of group.slice(0,3)){
      const li=el("li",""),b=el("button","text-button",t.title);b.type="button";b.addEventListener("click",()=>choose(t,true));
      li.append(b,el("small","",t.note));
      if(t.review_impact!==null)li.append(el("small","",t.review_impact+" pending task(s) also waiting"));
      list.append(li);
    }
    if(group.length)block.append(list);else block.append(el("p","tiny",empty));
    if(group.length>3)block.append(el("p","tiny","+"+(group.length-3)+" more in evidence and outcomes below."));
    $("morning-priorities").append(block);
    digestLines.push("",label+" ("+group.length+"):",...group.slice(0,8).map(t=>"• "+t.id+" — "+t.note));
    if(group.length>8)digestLines.push("… "+(group.length-8)+" more in report.");
  }
  digestLines.push("","Recording references: "+tasks.reduce((n,t)=>n+t.video_reported,0)+" (playback not validated).","Unsent, unauthenticated, no actions executed.");
  $("digest-text").textContent=digestLines.join("\n");
  for(const t of sorted){
    const card=el("article","proof-card"),head=el("div","proof-head");
    head.append(el("h3","",t.title),pill(t.status));card.append(head,el("p","",t.note));
    const evidence=el("details","proof-details");
    evidence.append(el("summary","",t.checks.length?t.checks.length+" check record"+(t.checks.length===1?"":"s")+" · inspect evidence":"Evidence details"));
    if(t.checks.length){
      const list=el("ul","proof-checks");
      for(const check of t.checks){
        const li=el("li",""),copy=el("div","");
        copy.append(el("b","",check.name),el("small","",check.provenance));
        li.append(copy,el("span","check-result "+(model.simulated?"":check.outcome),(model.simulated?"fixture · ":"")+check.outcome));
        list.append(li);
      }
      evidence.append(list);
    }else evidence.append(el("p","tiny","No acceptance checks attached."));
    if(t.problems.length)evidence.append(el("p","tiny",t.problems.join(" · ")));
    evidence.append(el("p","tiny",t.video_reported?(t.video_reported+" reported recording reference(s); playback not validated here."):"No demo video attached."));
    card.append(evidence);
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
