/* Minimal DOM execution harness; this is NOT a browser/layout test. */
const fs=require("fs"),vm=require("vm"),assert=require("assert");
const source=fs.readFileSync(process.argv[2],"utf8");
const data=fs.readFileSync(process.argv[3],"utf8");
let focused=null;
class Node {
  constructor(tag){this.tag=tag;this.children=[];this.dataset={};this.attrs={};this.listeners={};this.classList={toggle:()=>{}};this._text="";}
  set textContent(x){this.children=[];this._text=String(x);}
  get textContent(){return this._text+this.children.map(c=>c.textContent).join("");}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this._text="";this.children=[...nodes];}
  setAttribute(k,v){this.attrs[k]=v;}
  removeAttribute(k){delete this.attrs[k];}
  addEventListener(k,v){this.listeners[k]=v;}
  scrollIntoView(){}
  focus(){focused=this;}
  click(){if(!this.disabled){if(this.listeners.click)this.listeners.click();else if(this.onclick)this.onclick();}}
  showModal(){this.open=true;}
  close(){this.open=false;}
}
const ids={};
for(const k of ["app-data","mode","run-label","snapshot-status","metrics","morning-metrics","evening","morning","breadcrumb","queue","queue-count","task-panel","preview","dialog-title","dialog-explanation","dialog-target","close-preview","evidence-note","proof-list","morning-actions","capture-note","task-search","clear-search","filter-notice","morning-priorities","digest-text"])ids[k]=new Node("div");
ids["app-data"].textContent=data;
function button(key,v){let b=new Node("button");b.dataset[key]=v;return b;}
const nav=[button("view","evening"),button("view","morning")],filters=["all","questions","review","ready"].map(v=>button("filter",v)),stop=button("action","stop");
const document={
  getElementById:k=>ids[k],
  createElement:tag=>new Node(tag),
  querySelectorAll:key=>key==="[data-view]"?nav:key==="[data-filter]"?filters:key==="[data-action=stop]"?[stop]:[]
};
vm.runInNewContext(source,{document,window:{matchMedia:()=>({matches:false})},JSON,Set,String,Number,Math});
if(process.argv[4]==="review"){
  const snapshot=JSON.parse(data);
  assert.equal(snapshot.recorded_reviews,1);
  filters[1].click();
  assert.equal(ids.queue.children.length,1);
  assert(ids.queue.textContent.includes("Recorded open review"));
  ids.queue.children[0].click();
  assert(ids["task-panel"].textContent.includes("Provider-native approval"));
  assert(ids["task-panel"].textContent.includes("Reference:"));
  assert(ids["task-panel"].textContent.includes("no live state"));
  assert(!ids["task-panel"].textContent.includes("Approve now"));
  assert(ids["digest-text"].textContent.includes("Open reviews attached: 1"));
  assert(ids["morning-priorities"].textContent.includes("Recorded open reviews · 1"));
  console.log("DOM harness: actual fixture's recorded open review visible, exact opaque reference, no approval action.");
  process.exit(0);
}
assert(ids.mode.textContent.includes("Synthetic"));
assert(ids.queue.children.length>=3);
assert(ids["task-panel"].textContent.includes("Decision preview"));
filters[1].click();
assert(ids.queue.textContent.includes("No tasks in this view."));
filters[2].click();
assert(ids.queue.children.length<3);
filters[3].click();
assert(ids.queue.children.length>=1);
ids.queue.children[0].click();
const recursive=(x,p)=>x.children.flatMap(c=>[...(p(c)?[c]:[]),...recursive(c,p)]);
const controls=recursive(ids["task-panel"],x=>x.tag==="button");
const merge=controls.find(x=>x.textContent==="Merge preview"),improve=controls.find(x=>x.textContent==="Improve preview");
assert(merge.disabled);
assert(!improve.disabled);
improve.click();
assert(ids.preview.open);
const target=JSON.parse(ids["dialog-target"].textContent);
assert(target.action==="revise" && target.executed===false && target.commit.length===40);
ids["close-preview"].click();
assert(!ids.preview.open);
assert(focused===improve);
ids["task-search"].value="billing";
ids["task-search"].listeners.input({target:ids["task-search"]});
assert(ids["filter-notice"].textContent.includes("outside this filter"));
assert(ids.queue.textContent.includes("No tasks in this view"));
filters[0].click();
assert(ids.queue.textContent.includes("Billing review") && !ids.queue.textContent.includes("Welcome copy"));
ids["clear-search"].click();
assert(ids.queue.children.length===3);
ids.queue.children[0].click();
const back=recursive(ids["task-panel"],x=>x.tag==="button").find(x=>x.textContent.includes("Back to queue"));
back.click();assert(focused===ids.queue.children[0]);
nav[1].click();
assert(ids.evening.hidden && !ids.morning.hidden);
assert(ids["proof-list"].textContent.includes("No demo video attached."));
assert(ids["proof-list"].children[0].children.some(x=>x.tag==="details"));
assert(ids["digest-text"].textContent.includes("Unsent, unauthenticated"));
assert(ids["digest-text"].textContent.includes("capture time unknown"));
assert(ids["morning-priorities"].textContent.includes("Recorded open reviews"));
stop.click();
assert(JSON.parse(ids["dialog-target"].textContent).executed===false);
console.log("DOM harness: queue filters, detail selection, proof view, preview dialogs and disabled merge PASS");
