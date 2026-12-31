"use strict";
(() => {
  const initial = [
    {id: 1, title: "Check welcome copy", reviewed: true},
    {id: 2, title: "Inspect account settings", reviewed: false},
    {id: 3, title: "Confirm navigation", reviewed: false},
  ];
  let tasks = initial.map(item => ({...item}));
  let onlyReviewed = false;
  function restore() {
    try {
      const saved = JSON.parse(localStorage.getItem("dawn-fixture-tasks") || "null");
      if (Array.isArray(saved) && saved.every(t => Number.isInteger(t.id) && typeof t.title === "string" && typeof t.reviewed === "boolean")) {
        tasks = saved;
      }
    } catch (_) { /* fresh fixture when storage is unavailable */ }
  }
  function save() { localStorage.setItem("dawn-fixture-tasks", JSON.stringify(tasks)); }
  function notify(message) { document.querySelector("#notice").textContent = message; }
  function render() {
    document.querySelector("#total").textContent = String(tasks.length);
    document.querySelector("#reviewed").textContent = String(tasks.filter(t => t.reviewed).length);
    document.querySelector("#all").setAttribute("aria-pressed", String(!onlyReviewed));
    document.querySelector("#filtered").setAttribute("aria-pressed", String(onlyReviewed));
    document.querySelector("#filter-hint").textContent = onlyReviewed ? "Reviewed tasks visible" : "All tasks visible";
    const list = document.querySelector("#tasks");
    list.replaceChildren();
    for (const t of tasks.filter(t => !onlyReviewed || t.reviewed)) {
      const row = document.createElement("li");
      row.className = "task";
      row.dataset.testid = "task-" + t.id;
      const title = document.createElement("span");
      title.className = "task-name";
      title.textContent = t.title;
      const actions = document.createElement("div");
      actions.className = "task-actions";
      const status = document.createElement("span");
      status.className = "badge" + (t.reviewed ? " reviewed" : "");
      status.textContent = t.reviewed ? "Reviewed" : "Pending";
      actions.append(status);
      if (!t.reviewed) {
        const action = document.createElement("button");
        action.type = "button";
        action.textContent = "Mark reviewed";
        action.setAttribute("aria-label", "Mark " + t.title + " reviewed");
        action.addEventListener("click", () => {
          t.reviewed = true;
          save();
          render();
          notify(t.title + " reviewed.");
        });
        actions.append(action);
      }
      row.append(title, actions);
      list.append(row);
    }
  }
  document.querySelector("#add-form").addEventListener("submit", event => {
    event.preventDefault();
    const input = document.querySelector("#task-name");
    const title = input.value.trim();
    if (!title) return;
    const id = Math.max(0, ...tasks.map(t => t.id)) + 1;
    tasks.push({id, title, reviewed: false});
    onlyReviewed = false;
    save();
    input.value = "";
    render();
    notify(title + " added.");
  });
  document.querySelector("#all").addEventListener("click", () => {onlyReviewed = false; render();});
  document.querySelector("#filtered").addEventListener("click", () => {onlyReviewed = true; render();});
  restore();
  render();
})();
