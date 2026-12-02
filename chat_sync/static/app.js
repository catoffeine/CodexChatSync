"use strict";

const byId = (id) => document.getElementById(id);
const token = document.querySelector('meta[name="chat-sync-token"]').content;
const device = document.body.dataset.device;
const selected = new Map();
const selectedProjects = new Set();
const views = [
  ["all", "Все чаты", "▤"],
  ["local", "На устройстве", "▣"],
  ["shared", "Опубликованные", "◈"],
  ["peer", "Другие устройства", "≋"],
];
const state = {
  library: null, project: "", view: "all", current: null, chat: null,
  running: false, checkingCloud: false, rereadCloud: false, libraryRequest: 0, pendingAction: null,
  deleteTarget: null, selectingProjects: false, chatRequest: 0, preparingBranch: false,
};

function element(tag, className = "", text = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

async function api(path, body) {
  const headers = {"X-Chat-Sync-Token": token};
  const options = {headers, cache: "no-store"};
  if (body) {
    options.method = "POST";
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("Связь с локальным приложением потеряна.");
  }
  const value = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(value.error || "Запрос к локальному приложению завершился ошибкой.");
  return value;
}

function status(text, error = false) {
  byId("status").textContent = text;
  byId("status").classList.toggle("error", error);
}

function setPill(id, label, variant = "") {
  const pill = byId(id);
  pill.textContent = label;
  pill.className = variant ? `status-pill ${variant}` : "status-pill";
}

function statusTime(id, time, label) {
  const node = byId(id);
  node.hidden = !time;
  if (!time) return;
  const date = new Date(time * 1000);
  node.dateTime = date.toISOString();
  const formatted = date.toLocaleString("ru", {dateStyle: "short", timeStyle: "short"});
  node.textContent = `${label} · ${formatted}`;
}

function renderCloud(cloud) {
  for (const name of ["bucket", "crypt"]) {
    const result = cloud.result?.[name];
    if (cloud.running) {
      setPill(`${name}-state`, "Проверка…", "running");
    } else if (result) {
      setPill(`${name}-state`, result.available ? "Доступен" : "Недоступен",
        result.available ? "success" : "failure");
    } else {
      setPill(`${name}-state`, "Не проверен");
    }
    byId(`${name}-detail`).textContent = cloud.running ? "" : result?.text || "";
  }
  statusTime("cloud-time", cloud.running ? null : cloud.result?.checked_at, "Проверено");
}

function renderSync(sync) {
  const operations = {sync: "Синхронизация с облаком", refresh: "Получение из облака", publish: "Публикация", "publish-shared": "Синхронизация с облаком",
    unpublish: "Снятие с синхронизации", delete: "Удаление сессии"};
  let label = "Ожидание";
  let variant = "";
  if (sync?.running) {
    [label, variant] = ["В работе", "running"];
  } else if (sync) {
    [label, variant] = sync.error ? ["Ошибка", "failure"] : ["Завершено", "success"];
  }
  setPill("sync-state", label, variant);
  byId("sync-operation").textContent = operations[sync?.action] || "";
  byId("sync-detail").textContent = sync?.text || "Синхронизация ещё не запускалась.";
  statusTime("sync-time", sync?.finished_at, "Завершено");
}

async function checkCloud(force = false) {
  if (state.checkingCloud) {
    state.rereadCloud = true;
    return;
  }
  state.checkingCloud = true;
  const button = byId("check-cloud");
  button.disabled = true;
  try {
    let cloud = await api("/api/cloud", force ? {} : undefined);
    if (!cloud.running && !cloud.result) cloud = await api("/api/cloud", {});
    renderCloud(cloud);
    while (cloud.running) {
      await new Promise((resolve) => setTimeout(resolve, 650));
      cloud = await api("/api/cloud");
      renderCloud(cloud);
    }
  } catch (error) {
    renderCloud({running: false});
    status(error.message, true);
  } finally {
    state.checkingCloud = false;
    button.disabled = false;
    if (state.rereadCloud) {
      state.rereadCloud = false;
      void checkCloud();
    }
  }
}

function navigationButton(name, count, icon, active, onClick) {
  const button = element("button", active ? "nav-item active" : "nav-item");
  button.type = "button";
  button.title = name;
  button.setAttribute("aria-pressed", String(active));
  const label = element("span", "nav-label");
  const glyph = icon ? element("span", "nav-glyph", icon) : element("span", "folder-icon");
  glyph.setAttribute("aria-hidden", "true");
  label.append(glyph, element("span", "", name));
  button.append(label, element("span", "nav-count", count === null ? "" : String(count)));
  button.addEventListener("click", onClick);
  return button;
}

function viewMatches(chat) {
  if (state.view === "local") return chat.local;
  if (state.view === "shared") return chat.can_remove;
  if (state.view === "peer") return !chat.local || chat.owners.some((owner) => owner !== device);
  return true;
}

function visibleChats() {
  const chats = state.library.sessions.filter((chat) => viewMatches(chat) &&
    (!state.project || chat.project_key === state.project));
  switch (byId("sort").value) {
    case "oldest": return chats.reverse();
    case "title": return chats.sort((left, right) => left.title.localeCompare(right.title, "ru"));
    case "project": {
      const order = new Map(state.library.projects.map((project, index) => [project.key, index]));
      return chats.sort((left, right) =>
        order.get(left.project_key) - order.get(right.project_key) || right.updated - left.updated);
    }
    default: return chats;
  }
}

let projectMenu = null;
let editingProject = null;

function closeProjectMenu(restoreFocus = false) {
  if (!projectMenu) return;
  const {trigger} = projectMenu;
  projectMenu = null;
  byId("project-menu").hidden = true;
  trigger.setAttribute("aria-expanded", "false");
  if (restoreFocus && trigger.isConnected) trigger.focus();
}

function positionProjectMenu(menu, x, y) {
  const {width, height} = menu.getBoundingClientRect();
  menu.style.left = `${Math.max(8, Math.min(x, window.innerWidth - width - 8))}px`;
  menu.style.top = `${Math.max(8, Math.min(y, window.innerHeight - height - 8))}px`;
}

async function openProjectMenu(key, trigger, x, y, keyboard = false) {
  closeProjectMenu();
  const current = {key, trigger};
  projectMenu = current;
  const menu = byId("project-menu");
  const open = byId("project-open-folder");
  const copy = byId("project-copy-path");
  const edit = byId("project-edit-folder");
  const message = byId("project-menu-message");
  menu.hidden = false;
  trigger.setAttribute("aria-expanded", "true");
  open.disabled = true;
  copy.disabled = true;
  edit.disabled = true;
  copy.textContent = "Скопировать путь";
  message.textContent = "Чтение пути…";
  message.hidden = false;
  positionProjectMenu(menu, x, y);
  menu.focus({preventScroll: true});
  try {
    const location = await api(`/api/project-folder?${new URLSearchParams({key})}`);
    if (projectMenu !== current) return;
    current.location = location;
    open.disabled = !location.can_open;
    copy.disabled = !location.path;
    edit.disabled = false;
    copy.textContent = location.path && !location.local ? "Скопировать путь с другого устройства" : "Скопировать путь";
    message.textContent = "Локальная папка недоступна.";
    message.hidden = location.can_open;
    if (keyboard && document.activeElement === menu) {
      menu.querySelector("button:not(:disabled)")?.focus();
    }
  } catch (error) {
    if (projectMenu !== current) return;
    message.textContent = error.message;
  }
  positionProjectMenu(menu, x, y);
}

async function copyText(path, prompt = "Путь к папке проекта") {
  try {
    await navigator.clipboard.writeText(path);
    return true;
  } catch {
    // Older browsers can still copy from a selected local text control.
    const field = element("textarea", "clipboard-buffer");
    field.value = path;
    field.readOnly = true;
    document.body.append(field);
    field.select();
    try {
      if (document.execCommand("copy")) return true;
    } catch {
      // The path can be copied manually if browser permissions block the clipboard.
    } finally {
      field.remove();
    }
    window.prompt(prompt, path);
    return false;
  }
}

function renderNavigation() {
  closeProjectMenu();
  const library = state.library;
  const counts = {
    all: library.total,
    local: library.local_count,
    shared: library.shared_count,
    peer: library.peer_count,
  };
  byId("views").replaceChildren(...views.map(([key, name, icon]) =>
    navigationButton(name, counts[key], icon, key === state.view, () => {
      state.view = key;
      const projectHasChats = library.sessions.some((chat) => chat.project_key === state.project && viewMatches(chat));
      if (key === "all" || !projectHasChats) state.project = "";
      render();
    }),
  ));
  const projectCounts = new Map();
  for (const chat of library.sessions) {
    if (viewMatches(chat)) projectCounts.set(chat.project_key, (projectCounts.get(chat.project_key) || 0) + 1);
  }
  const projects = library.projects.filter((project) => projectCounts.has(project.key));
  if (!byId("search").value.trim() && !projectCounts.has(state.project)) state.project = "";
  byId("project-count").textContent = projects.length || "";
  const selectButton = byId("project-select");
  selectButton.textContent = state.selectingProjects ? "Готово" : "Выбрать";
  selectButton.setAttribute("aria-pressed", String(state.selectingProjects));
  selectButton.disabled = state.running || (!state.selectingProjects && !projects.length);
  byId("projects").replaceChildren(...projects.map((project) => {
    const button = navigationButton(project.name, projectCounts.get(project.key), "", state.project === project.key, () => {
      state.project = state.project === project.key ? "" : project.key;
      render();
    });
    button.setAttribute("aria-haspopup", "menu");
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-controls", "project-menu");
    button.addEventListener("keydown", (event) => {
      if (event.key !== "ContextMenu" && !(event.key === "F10" && event.shiftKey)) return;
      event.preventDefault();
      const {left, bottom} = button.getBoundingClientRect();
      void openProjectMenu(project.key, button, left, bottom, true);
    });
    const row = element("div", "project-row");
    row.addEventListener("contextmenu", (event) => {
      event.preventDefault();
      void openProjectMenu(project.key, button, event.clientX, event.clientY);
    });
    if (state.selectingProjects) {
      row.classList.add("selecting-project");
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.checked = selectedProjects.has(project.key);
      checkbox.disabled = state.running;
      checkbox.setAttribute("aria-label", `Выбрать проект «${project.name}»`);
      row.classList.toggle("marked", checkbox.checked);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) selectedProjects.add(project.key);
        else selectedProjects.delete(project.key);
        row.classList.toggle("marked", checkbox.checked);
        renderProjectActions();
      });
      row.append(checkbox);
    }
    row.append(button);
    return row;
  }));
  renderProjectActions();
  byId("cloud-dot").classList.toggle("known", library.cloud_known);
  byId("cloud-state").textContent = library.cloud_known ? "Каталог облака сохранён" : "Локальная библиотека";
}

function renderProjectActions() {
  byId("project-actions").hidden = !state.selectingProjects;
  byId("project-selection-count").textContent = `Выбрано проектов: ${selectedProjects.size}`;
  byId("project-delete").disabled = state.running || !selectedProjects.size;
}

function syncLabel(chat) {
  if (chat.owners.length) return ["sync-badge", "Синхронизирован"];
  if (!chat.local) return ["peer", chat.device];
  return ["", "Локально"];
}

function renderChatRow(chat) {
  const row = element("li", "chat-entry");
  if (state.current === chat.id) row.classList.add("current");
  row.classList.toggle("cloud-synced", chat.owners.length > 0);
  if (chat.local || chat.can_remove) {
    const checkbox = element("input");
    checkbox.type = "checkbox";
    checkbox.checked = selected.has(chat.id);
    checkbox.disabled = state.running;
    checkbox.setAttribute("aria-label", `Отметить чат «${chat.title}»`);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) selected.set(chat.id, chat);
      else selected.delete(chat.id);
      renderSelection(visibleChats());
    });
    row.append(checkbox);
  } else {
    row.append(element("span", "check-gap"));
  }
  const open = element("button", "open-chat");
  open.type = "button";
  open.title = chat.title;
  if (state.current === chat.id) open.setAttribute("aria-current", "true");
  const [kind, label] = syncLabel(chat);
  const info = element("span", "chat-info");
  info.append(
    element("span", "entry-project", chat.project),
    element("span", kind, label),
    element("time", "", chat.date),
  );
  if (chat.branch_count > 1) info.insertBefore(element("span", "tag branch-tag", `Ветки: ${chat.branch_count}`), info.lastChild);
  open.append(element("span", "chat-title", chat.title), info);
  open.addEventListener("click", () => {
    void openChat(chat.id, true);
    for (const active of byId("chats").querySelectorAll(".current")) {
      active.classList.remove("current");
      active.querySelector("button").removeAttribute("aria-current");
    }
    row.classList.add("current");
    open.setAttribute("aria-current", "true");
  });
  row.append(open);
  return row;
}

function renderSelection(visible) {
  const eligible = visible.filter((chat) => chat.local || chat.can_remove);
  const marked = eligible.filter((chat) => selected.has(chat.id)).length;
  const master = byId("select-visible");
  master.checked = eligible.length > 0 && marked === eligible.length;
  master.indeterminate = marked > 0 && marked < eligible.length;
  master.disabled = state.running || eligible.length === 0;
  byId("select-label").classList.toggle("muted", master.disabled);

  const uploads = [...selected.values()].filter((chat) => chat.local).length;
  const removals = [...selected.values()].filter((chat) => chat.can_remove).length;
  const deletions = [...selected.values()].filter((chat) => chat.can_delete).length;
  byId("selection").hidden = !selected.size;
  byId("selection-count").textContent = `Выбрано: ${selected.size}`;
  byId("clear-selection").disabled = state.running;
  byId("delete-selected").textContent = `Удалить выбранные чаты · ${deletions}`;
  byId("delete-selected").hidden = deletions === 0;
  byId("delete-selected").disabled = state.running;
  byId("unpublish").textContent = `Снять с синхронизации · ${removals}`;
  byId("unpublish").hidden = removals === 0;
  byId("unpublish").disabled = state.running;
  const sync = byId("sync-shared");
  sync.textContent = uploads ? `Синхронизировать · ${uploads}` : "Синхронизировать";
  sync.title = uploads ? "Синхронизировать отмеченные локальные чаты" : "Получить облачные копии и обновить опубликованные чаты";
  sync.disabled = state.running || state.preparingBranch;
}

function renderList() {
  const visible = visibleChats();
  const project = state.library.projects.find((item) => item.key === state.project);
  byId("list-title").textContent = project?.name || views.find(([key]) => key === state.view)[1];
  byId("result-count").textContent = visible.length;
  const list = byId("chats");
  const scroll = list.scrollTop;
  const fragment = document.createDocumentFragment();
  const grouped = byId("sort").value === "project" && !state.project;
  let previousProject = "";
  for (const chat of visible) {
    if (grouped && chat.project_key !== previousProject) {
      fragment.append(element("li", "group-label", chat.project));
      previousProject = chat.project_key;
    }
    fragment.append(renderChatRow(chat));
  }
  list.replaceChildren(fragment);
  list.scrollTop = scroll;
  const hint = byId("empty-list");
  hint.hidden = visible.length > 0;
  hint.textContent = byId("search").value.trim()
    ? "По этому запросу чатов нет."
    : "В этом разделе пока нет чатов.";
  renderSelection(visible);
}

function render() {
  if (!state.library) return;
  renderNavigation();
  renderList();
  byId("scan").disabled = state.running;
  renderChatActions();
  const {total, shared_count: shared, skipped} = state.library;
  byId("status-summary").textContent = `Сессий: ${total} · опубликовано: ${shared}${skipped ? ` · пропущено: ${skipped}` : ""}`;
}

async function loadLibrary() {
  const version = ++state.libraryRequest;
  const q = new URLSearchParams({q: byId("search").value.trim()});
  try {
    const library = await api(`/api/library?${q}`);
    if (version !== state.libraryRequest) return;
    state.library = library;
    renderSync(library.job.sync);
    const projectKeys = new Set(library.projects.map((project) => project.key));
    if (!projectKeys.has(state.project)) state.project = "";
    for (const key of selectedProjects) if (!projectKeys.has(key)) selectedProjects.delete(key);
    if (!projectKeys.size) state.selectingProjects = false;
    for (const chat of library.sessions) {
      if (selected.has(chat.id)) {
        if (chat.local || chat.can_remove) selected.set(chat.id, chat);
        else selected.delete(chat.id);
      }
    }
    render();
  } catch (error) {
    if (version === state.libraryRequest) status(error.message, true);
    throw error;
  }
}

function appendInline(target, value) {
  const tokens = value.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/u);
  for (const part of tokens) {
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
      target.append(element("code", "", part.slice(1, -1)));
    } else if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      target.append(element("strong", "", part.slice(2, -2)));
    } else {
      target.append(document.createTextNode(part));
    }
  }
}

function renderMessageBody(text) {
  const body = element("div", "message-body");
  const lines = text.split(/\r?\n/u);
  let paragraph = [];
  let block = null;
  let code = [];
  const flushParagraph = () => {
    if (!paragraph.length) return;
    const node = element("p");
    appendInline(node, paragraph.join("\n"));
    body.append(node);
    paragraph = [];
  };
  const flushCode = () => {
    const node = element("pre");
    node.append(element("code", "", code.join("\n")));
    body.append(node);
    block = null;
    code = [];
  };
  let list = null;
  for (const line of lines) {
    const fence = line.match(/^\s*(`{3,}|~{3,})(.*)$/u);
    if (block) {
      if (fence && fence[1][0] === block[0] && fence[1].length >= block.length && !fence[2].trim()) flushCode();
      else code.push(line);
      continue;
    }
    const bullet = line.match(/^\s*[-*+]\s+(.+)$/u);
    if (!bullet) list = null;
    if (fence) {
      flushParagraph();
      block = fence[1];
    } else if (!line.trim()) {
      flushParagraph();
    } else if (bullet) {
      flushParagraph();
      if (!list) {
        list = element("ul");
        body.append(list);
      }
      const node = element("li");
      appendInline(node, bullet[1]);
      list.append(node);
    } else if (/^#{1,6}\s/u.test(line)) {
      flushParagraph();
      const node = element("h3");
      appendInline(node, line.replace(/^#+\s+/u, ""));
      body.append(node);
    } else if (/^>\s?/u.test(line)) {
      flushParagraph();
      const node = element("blockquote");
      appendInline(node, line.replace(/^>\s?/u, ""));
      body.append(node);
    } else {
      paragraph.push(line);
    }
  }
  if (block) flushCode();
  flushParagraph();
  return body;
}

function renderTranscript() {
  const chat = state.chat;
  if (!chat) return;
  const container = byId("transcript");
  const roles = {user: "Вы", assistant: "Codex", tool: "Инструмент"};
  const includeTools = byId("show-tools").checked;
  const messages = chat.messages.filter((message) => includeTools || message.role !== "tool");
  const fragment = document.createDocumentFragment();
  for (const message of messages) {
    const role = Object.hasOwn(roles, message.role) ? message.role : "tool";
    const card = element("section", `message ${role}`);
    const heading = element("div", "message-heading");
    heading.append(element("strong", "", roles[role]));
    const timestamp = new Date(message.timestamp);
    if (Number.isFinite(timestamp.getTime())) {
      const time = element("time", "", timestamp.toLocaleTimeString("ru", {hour: "2-digit", minute: "2-digit"}));
      time.dateTime = timestamp.toISOString();
      time.title = timestamp.toLocaleString("ru");
      heading.append(time);
    }
    card.append(heading, renderMessageBody(message.text));
    fragment.append(card);
  }
  if (!messages.length) fragment.append(element("p", "transcript-empty", "В этой сессии пока нет сообщений."));
  container.replaceChildren(fragment);
  byId("show-tools").disabled = !chat.messages.some((message) => message.role === "tool");
}

function renderChatActions() {
  const chat = state.chat?.id === state.current ? state.chat : null;
  byId("chat-actions").hidden = !chat || !(chat.can_remove || chat.can_delete);
  byId("chat-unpublish").hidden = !chat?.can_remove;
  byId("chat-delete").hidden = !chat?.can_delete;
  byId("chat-unpublish").disabled = state.running;
  byId("chat-delete").disabled = state.running;
  byId("branch-continue").disabled = state.running || state.preparingBranch;
}

function preferredBranch(id, branch) {
  const key = `chat-sync-branch:${device}:${id}`;
  try {
    if (branch) localStorage.setItem(key, branch);
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function renderBranches(chat) {
  const versions = chat.branches || [];
  const multiple = versions.length > 1;
  byId("branches").hidden = !versions.length || (!multiple && chat.source_local);
  byId("branch-continue").textContent = chat.source_local ? "Продолжить в Codex" : "Импортировать в Codex";
  byId("branch-select").closest("label").hidden = !multiple;
  const saved = preferredBranch(chat.id);
  const preferred = versions.find((branch) => branch.id === saved)?.id || versions[0]?.id;
  byId("branch-select").replaceChildren(...versions.map((branch, index) => {
    const time = new Date(branch.updated * 1000).toLocaleString("ru", {dateStyle: "short", timeStyle: "short"});
    const source = branch.local ? "Локальная" : `Облако · ${branch.device}`;
    const label = branch.id === preferred ? `Основная · ${source}` : source;
    return new Option(`${index + 1}. ${label} · ${time}`, branch.id, false, branch.id === chat.branch);
  }));
  byId("branch-prefer").hidden = !multiple || preferred === chat.branch;
}

function closeChat() {
  state.chatRequest += 1;
  state.current = null;
  state.chat = null;
  byId("reader-empty").hidden = false;
  byId("conversation").hidden = true;
  byId("branch-command").hidden = true;
  for (const id of ["chat-title", "chat-cwd", "chat-project", "chat-meta", "transcript"]) {
    byId(id).replaceChildren();
  }
  renderChatActions();
}

async function openChat(id, reveal = false, branch = preferredBranch(id)) {
  const version = ++state.chatRequest;
  state.current = id;
  renderChatActions();
  try {
    const suffix = branch ? `?branch=${encodeURIComponent(branch)}` : "";
    const chat = await api(`/api/chats/${encodeURIComponent(id)}${suffix}`);
    if (version !== state.chatRequest) return;
    const sameBranch = state.chat?.id === id && state.chat?.branch === chat.branch;
    state.chat = chat;
    byId("reader-empty").hidden = true;
    byId("conversation").hidden = false;
    byId("chat-project").textContent = chat.project;
    byId("chat-title").textContent = chat.title;
    byId("chat-cwd").textContent = chat.cwd;
    byId("chat-cwd").hidden = !chat.cwd;
    const tags = [element("span", "tag", chat.device), element("span", "tag", chat.date)];
    if (chat.source_local) tags.push(element("span", "tag", "Локальная версия"));
    if (chat.branch_count > 1) tags.push(element("span", "tag branch-tag", `Ветки: ${chat.branch_count}`));
    for (const owner of chat.owners) tags.push(element("span", "tag synced", `Облако · ${owner}`));
    byId("chat-meta").replaceChildren(...tags);
    renderChatActions();
    renderBranches(chat);
    renderTranscript();
    if (!sameBranch) {
      byId("transcript").scrollTop = 0;
      byId("branch-command").hidden = true;
    }
    if (reveal && matchMedia("(max-width: 770px)").matches) {
      byId("conversation").scrollIntoView({block: "start"});
    }
  } catch (error) {
    if (version !== state.chatRequest) return;
    closeChat();
    status(error.message, true);
    render();
  }
}

async function followJob(initial) {
  let job = initial;
  state.running = Boolean(job.running);
  render();
  try {
    while (job.running) {
      renderSync(job.sync);
      status(job.text);
      await new Promise((resolve) => setTimeout(resolve, 450));
      job = await api("/api/job");
    }
    renderSync(job.sync);
    if (job.action && job.action !== "scan") void checkCloud();
    for (const id of job.ids || []) selected.delete(id);
    if (job.action === "delete" && job.ids?.includes(state.current)) closeChat();
    state.running = false;
    await loadLibrary();
    if (state.current) await openChat(state.current);
    status(job.text || "Локальная библиотека готова", job.error);
  } catch (error) {
    state.running = false;
    status(error.message, true);
  }
  render();
}

async function startJob(action, ids = [], hold = undefined) {
  if (state.running) return;
  state.running = true;
  render();
  try {
    const result = await api("/api/job", {action, ids, hold});
    await followJob(result.job);
  } catch (error) {
    state.running = false;
    status(error.message, true);
    render();
  }
}

function askConfirmation(action, chats = [...selected.values()]) {
  const upload = action === "sync";
  const ids = chats
    .filter((chat) => upload ? chat.local : chat.can_remove)
    .map((chat) => chat.id);
  if (!ids.length) return;
  if (ids.length > 500) {
    status("За одну операцию можно выбрать до 500 сессий.", true);
    return;
  }
  state.pendingAction = {action, ids};
  byId("confirm-title").textContent = upload ? "Синхронизировать выбранные чаты?" : "Снять выбранные чаты?";
  byId("confirm-text").textContent = upload
    ? `Сессий: ${ids.length}. Приложение сравнит их с облаком. Новые версии будут зашифрованы и отправлены в S3.`
    : `Сессий: ${ids.length}. Облачные копии устройства ${device} будут удалены. Исходные чаты останутся на диске.`;
  const button = byId("confirm-action");
  button.textContent = upload ? "Синхронизировать" : "Снять с синхронизации";
  button.className = upload ? "button primary" : "button danger";
  byId("confirm").showModal();
  byId("cancel").focus();
}

let deleteHold = null;

function cancelDeleteHold() {
  if (deleteHold?.frame !== undefined) cancelAnimationFrame(deleteHold.frame);
  deleteHold = null;
  byId("delete-progress").value = 0;
}

function openDeleteDialog(target, title, name, description, items = []) {
  state.deleteTarget = target;
  byId("delete-title").textContent = title;
  byId("delete-name").hidden = !name;
  byId("delete-name").textContent = name;
  byId("delete-description").textContent = description;
  byId("delete-items").hidden = !items.length;
  byId("delete-items").replaceChildren(...items.map((item) => element("li", "", item)));
  byId("delete-error").hidden = true;
  byId("delete-dialog").showModal();
  byId("delete-cancel").focus();
}

function askDelete(chat) {
  if (state.running || !chat?.can_delete) return;
  const scope = chat.branch_count > 1 ? "Это действие относится ко всему чату и его веткам. " : "";
  openDeleteDialog({id: chat.id}, "Удалить сессию навсегда?", chat.title, scope
    + "Будут удалены исходник Codex, его дочерние сессии, локальный кэш и облачные копии этого устройства. Если в облаке есть копия другого устройства, удаление остановится. Действие необратимо.");
}

function askDeleteSelected() {
  if (state.running) return;
  const chats = [...selected.values()].filter((chat) => chat.can_delete);
  if (!chats.length) return;
  if (chats.length > 500) {
    status("За одну операцию можно удалить до 500 чатов. Уменьшите выбор.", true);
    return;
  }
  openDeleteDialog({ids: chats.map((chat) => chat.id)}, "Удалить выбранные чаты?", `Чатов: ${chats.length}`,
    "Будут удалены исходники выбранных чатов, включая их ветки в локальном кэше и облачные копии этого устройства. Если есть дочерние чаты, отметьте их тоже.",
    chats.map((chat) => `${chat.project} · ${chat.title}`));
}

function askDeleteProjects() {
  if (state.running || !state.library || !selectedProjects.size) return;
  const projects = state.library.projects.filter((project) => selectedProjects.has(project.key));
  const count = projects.reduce((total, project) => total + project.count, 0);
  if (!count || count > 500) {
    status("За одну операцию можно удалить до 500 чатов. Уменьшите выбор.", true);
    return;
  }
  openDeleteDialog({projects: projects.map((project) => project.key), count},
    "Удалить чаты выбранных проектов?", `Проектов: ${projects.length} · чатов: ${count}`,
    "Будут удалены исходники чатов Codex, локальный кэш и облачные копии этого устройства. Папки проектов и Git-репозитории сохранятся.",
    projects.map((project) => `${project.name} · ${project.count}`));
}

async function beginDeleteHold(input) {
  if (deleteHold || !state.deleteTarget || !byId("delete-dialog").open) return;
  const attempt = {input, target: state.deleteTarget};
  deleteHold = attempt;
  byId("delete-error").hidden = true;
  try {
    const ticket = await api("/api/delete/hold", attempt.target);
    if (deleteHold !== attempt) return;
    const started = performance.now();
    function advance(now) {
      if (deleteHold !== attempt) return;
      const ratio = Math.min(1, (now - started) / ticket.duration_ms);
      byId("delete-progress").value = ratio;
      if (ratio < 1) {
        attempt.frame = requestAnimationFrame(advance);
      } else {
        cancelDeleteHold();
        byId("delete-dialog").close();
        void startJob("delete", ticket.ids, ticket.hold);
      }
    }
    attempt.frame = requestAnimationFrame(advance);
  } catch (error) {
    if (deleteHold !== attempt) return;
    cancelDeleteHold();
    byId("delete-error").textContent = error.message;
    byId("delete-error").hidden = false;
  }
}

let searchTimer;
byId("search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { void loadLibrary().catch(() => {}); }, 140);
});
byId("sort").addEventListener("change", () => { if (state.library) renderList(); });
byId("select-visible").addEventListener("change", (event) => {
  for (const chat of visibleChats()) {
    if (!chat.local && !chat.can_remove) continue;
    if (event.target.checked) selected.set(chat.id, chat);
    else selected.delete(chat.id);
  }
  renderList();
});
byId("clear-selection").addEventListener("click", () => {
  selected.clear();
  renderList();
});
byId("check-cloud").addEventListener("click", () => { void checkCloud(true); });
byId("scan").addEventListener("click", () => { void startJob("scan"); });
byId("sync-shared").addEventListener("click", () => {
  if ([...selected.values()].some((chat) => chat.local)) askConfirmation("sync");
  else void startJob("sync");
});
byId("delete-selected").addEventListener("click", askDeleteSelected);
byId("unpublish").addEventListener("click", () => { askConfirmation("unpublish"); });
byId("chat-unpublish").addEventListener("click", () => {
  if (state.chat?.can_remove) askConfirmation("unpublish", [state.chat]);
});
byId("branch-select").addEventListener("change", (event) => {
  if (state.chat) void openChat(state.chat.id, false, event.target.value);
});
byId("branch-prefer").addEventListener("click", () => {
  if (!state.chat) return;
  if (preferredBranch(state.chat.id, state.chat.branch) === state.chat.branch) {
    renderBranches(state.chat);
    status("Основная ветка сохранена.");
  } else {
    status("Браузер не сохранил выбор ветки.", true);
  }
});
const continueDialog = byId("continue-dialog");
byId("branch-continue").addEventListener("click", () => {
  if (state.running || state.preparingBranch || state.chat?.id !== state.current) return;
  byId("continue-title").textContent = byId("branch-continue").textContent;
  byId("continue-cwd").value = state.chat.local_folder || "";
  byId("continue-error").hidden = true;
  continueDialog.showModal();
  byId("continue-cwd").select();
});
byId("continue-cancel").addEventListener("click", () => continueDialog.close());
continueDialog.addEventListener("cancel", (event) => {
  if (state.preparingBranch) event.preventDefault();
});
byId("continue-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (state.running || state.preparingBranch || state.chat?.id !== state.current) return;
  const {id, branch} = state.chat;
  const field = byId("continue-cwd");
  const controls = [field, byId("continue-cancel"), byId("continue-submit")];
  const cwd = field.value;
  const errorMessage = byId("continue-error");
  errorMessage.hidden = true;
  state.preparingBranch = true;
  for (const control of controls) control.disabled = true;
  byId("branch-command").hidden = true;
  render();
  try {
    const result = await api(`/api/chats/${encodeURIComponent(id)}/continue`, {branch, cwd});
    continueDialog.close();
    if (state.chat?.id === id && state.chat.branch === branch) {
      byId("resume-command").value = result.command;
      byId("branch-command").hidden = false;
      byId("resume-command").select();
    }
    await loadLibrary().catch(() => {});
    status("Продолжение подготовлено в новой сессии Codex.");
  } catch (error) {
    errorMessage.textContent = error.message;
    errorMessage.hidden = false;
  } finally {
    state.preparingBranch = false;
    for (const control of controls) control.disabled = false;
    if (continueDialog.open) field.focus();
    render();
  }
});
byId("copy-resume-command").addEventListener("click", async () => {
  if (await copyText(byId("resume-command").value, "Команда для терминала")) status("Команда скопирована.");
});
byId("project-open-folder").addEventListener("click", async () => {
  if (!projectMenu) return;
  const {key} = projectMenu;
  closeProjectMenu(true);
  try {
    await api("/api/project-folder", {key});
    status("Папка открыта в файловом менеджере.");
  } catch (error) {
    status(error.message, true);
  }
});
byId("project-copy-path").addEventListener("click", async () => {
  const path = projectMenu?.location?.path;
  if (!path) return;
  closeProjectMenu(true);
  if (await copyText(path)) status("Путь скопирован.");
});
const projectFolderDialog = byId("project-folder-dialog");
byId("project-edit-folder").addEventListener("click", () => {
  if (!projectMenu?.location) return;
  const {key, location} = projectMenu;
  editingProject = key;
  closeProjectMenu(true);
  const input = byId("project-folder-input");
  input.value = location.local ? location.path : "";
  byId("project-folder-reset").hidden = !location.manual;
  byId("project-folder-error").hidden = true;
  projectFolderDialog.showModal();
  input.select();
});
byId("project-folder-cancel").addEventListener("click", () => projectFolderDialog.close());
projectFolderDialog.addEventListener("cancel", (event) => {
  if (byId("project-folder-save").disabled) event.preventDefault();
});
async function saveProjectFolder(cwd) {
  const key = editingProject;
  const input = byId("project-folder-input");
  const errorMessage = byId("project-folder-error");
  const controls = [input, ...projectFolderDialog.querySelectorAll("button")];
  errorMessage.hidden = true;
  for (const control of controls) control.disabled = true;
  try {
    const location = await api("/api/project-folder", {key, cwd});
    if (state.chat?.project_key === key) {
      state.chat.local_folder = location.can_open || location.manual ? location.path : "";
    }
    projectFolderDialog.close();
    status(cwd === null ? "Папка проекта определяется автоматически." : "Папка проекта сохранена.");
  } catch (error) {
    errorMessage.textContent = error.message;
    errorMessage.hidden = false;
  } finally {
    for (const control of controls) control.disabled = false;
    if (projectFolderDialog.open) input.focus();
  }
}
byId("project-folder-reset").addEventListener("click", () => { void saveProjectFolder(null); });
byId("project-folder-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void saveProjectFolder(byId("project-folder-input").value);
});
byId("project-menu").addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.preventDefault();
    closeProjectMenu(true);
  } else if (event.key === "Tab") {
    closeProjectMenu(true);
  } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
    event.preventDefault();
    const items = [...byId("project-menu").querySelectorAll("button:not(:disabled)")];
    if (!items.length) return;
    const index = items.indexOf(document.activeElement);
    const step = event.key === "ArrowUp" ? -1 : 1;
    const next = event.key === "Home" ? 0 : event.key === "End" || (index === -1 && step < 0)
      ? items.length - 1 : (index + step + items.length) % items.length;
    items[next].focus();
  }
});
document.addEventListener("pointerdown", (event) => {
  if (projectMenu && !byId("project-menu").contains(event.target)) closeProjectMenu();
});
window.addEventListener("resize", () => closeProjectMenu());
byId("project-select").addEventListener("click", () => {
  state.selectingProjects = !state.selectingProjects;
  selectedProjects.clear();
  renderNavigation();
});
byId("project-delete").addEventListener("click", askDeleteProjects);
byId("chat-delete").addEventListener("click", () => { askDelete(state.chat); });
const holdButton = byId("delete-hold");
holdButton.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || !event.isPrimary || deleteHold) return;
  event.preventDefault();
  holdButton.focus();
  holdButton.setPointerCapture(event.pointerId);
  void beginDeleteHold(event.pointerId);
});
holdButton.addEventListener("pointermove", (event) => {
  if (deleteHold?.input !== event.pointerId) return;
  const rect = holdButton.getBoundingClientRect();
  if (event.clientX < rect.left || event.clientX > rect.right ||
      event.clientY < rect.top || event.clientY > rect.bottom) cancelDeleteHold();
});
for (const eventName of ["pointerup", "pointercancel", "lostpointercapture"]) {
  holdButton.addEventListener(eventName, (event) => {
    if (deleteHold?.input === event.pointerId) cancelDeleteHold();
  });
}
holdButton.addEventListener("contextmenu", (event) => { event.preventDefault(); });
holdButton.addEventListener("keydown", (event) => {
  if (event.key !== " " && event.key !== "Enter") return;
  event.preventDefault();
  if (!event.repeat) void beginDeleteHold(event.key);
});
holdButton.addEventListener("keyup", (event) => {
  if (deleteHold?.input === event.key) cancelDeleteHold();
});
holdButton.addEventListener("blur", cancelDeleteHold);
window.addEventListener("blur", cancelDeleteHold);
document.addEventListener("visibilitychange", () => { if (document.hidden) cancelDeleteHold(); });
byId("delete-cancel").addEventListener("click", () => { byId("delete-dialog").close(); });
byId("delete-dialog").addEventListener("cancel", cancelDeleteHold);
byId("delete-dialog").addEventListener("close", () => {
  cancelDeleteHold();
  state.deleteTarget = null;
});
byId("show-tools").addEventListener("change", renderTranscript);
byId("cancel").addEventListener("click", () => { byId("confirm").close(); });
byId("confirm-action").addEventListener("click", () => {
  const pending = state.pendingAction;
  byId("confirm").close();
  if (pending) void startJob(pending.action, pending.ids);
});
byId("confirm").addEventListener("close", () => { state.pendingAction = null; });
document.addEventListener("keydown", (event) => {
  if (event.key === "/" && !event.ctrlKey && !event.metaKey &&
      !event.target.matches("input, textarea, select, [contenteditable]") &&
      !projectMenu && !byId("confirm").open && !byId("delete-dialog").open) {
    event.preventDefault();
    byId("search").focus();
  }
});

async function initialize() {
  try {
    await loadLibrary();
    const job = state.library.job;
    if (job.running) {
      await followJob(job);
    } else {
      status(job.text || "Локальная библиотека готова", job.error);
    }
  } catch {
    // The failed request has already populated the status bar.
  }
}

void initialize();
void checkCloud();
