/* 书页前端：《河》与《记忆星云》共用。目录、阅读、写作、版本、目录整理与记忆续写面板。
   每本书的接口、书名、作者与能力写在 <body data-book-*>，脚本里不按书名分支。 */
(() => {
  "use strict";
  const byId = id => document.getElementById(id);
  const cfg = document.body.dataset;
  const base = cfg.bookApi;
  const bookName = cfg.bookName || "这本书";
  const author = cfg.authorName || "";
  const themeLabel = cfg.themeLabel || "主题";
  const wsPrefix = cfg.wsPrefix;
  const capability = cfg.capability;
  const hasFront = cfg.frontispiece === "true";
  const hasStar = cfg.star === "true";
  const skyPath = cfg.skyPath || "";
  const ARCHIVE_TEXT = "将这一篇归档？正文与历史版本都会保留。";
  let chapters = [];
  let navigation = {volumes: [], themes: []};
  let navigationFailed = false;
  let navigationRequest = 0;
  let directoryMode = "volume";
  let activeSearch = "";
  let showArchived = false;
  let directoryRequest = 0;
  const groupState = new Map();
  let view = "chapter";
  let current = null;
  let currentGroup = null;
  let front = null;
  let editingId = null;
  let editVersion = null;
  let editorDirty = false;
  let editingGroup = null;
  let chapterRequest = 0;
  let notesRequest = 0;
  let toastTimer = 0;
  let searchTimer = 0;
  let finderTimer = 0;

  function toast(message) {
    const node = byId("riverToast");
    node.textContent = message;
    node.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => node.classList.remove("show"), 3300);
  }

  function ask(message, danger) {
    if (typeof window.aionConfirm === "function") return window.aionConfirm(message, {danger: Boolean(danger)});
    return Promise.resolve(false);
  }

  async function requestJson(url, method, payload) {
    const options = {method, credentials: "same-origin", headers: {"Accept": "application/json"}};
    if (payload !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(payload);
    }
    const response = await fetch(url, options);
    let data;
    try { data = await response.json(); } catch (_) { data = {}; }
    if (!response.ok) {
      const detail = data.detail;
      let message = typeof detail === "string" ? detail : "操作失败（HTTP " + response.status + "）";
      if (Array.isArray(detail)) message = detail.map(item => item.msg || "字段不正确").join("；");
      const error = new Error(message);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function request(method, path, payload) {
    return requestJson(base + path, method, payload);
  }

  function dateText(seconds) {
    if (!seconds) return "";
    const date = new Date(seconds * 1000);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleDateString("zh-CN", {year:"numeric", month:"2-digit", day:"2-digit"});
  }

  function dateTimeText(seconds) {
    if (!seconds) return "";
    const date = new Date(seconds * 1000);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleString("zh-CN", {year:"numeric", month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit"});
  }

  function cleanList(text, splitLinesOnly) {
    const values = splitLinesOnly ? text.split(/\r?\n/) : text.split(/[\s,，;；]+/);
    return [...new Set(values.map(s => s.trim()).filter(Boolean))];
  }

  function element(tag, className, content) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (content !== undefined && content !== null) el.textContent = content;
    return el;
  }

  function isAutoWritten(chapter) {
    return Boolean(chapter.source_key) && /^(DIGEST-RIVER|NEBULA)-\d+$/i.test(chapter.source_key);
  }

  function groupById(id) {
    return [...(navigation.volumes || []), ...(navigation.themes || [])].find(group => group.id === id) || null;
  }

  function placementOf(chapterId) {
    const volume = (navigation.volumes || []).find(group => (group.chapter_ids || []).includes(chapterId)) || null;
    const themes = (navigation.themes || []).filter(group => (group.entries || []).some(entry => entry.chapter_id === chapterId));
    return {volume, themes};
  }

  // ── 目录 ─────────────────────────────────────────────────────────

  function sidebarEntry(chapter) {
    const active = view === "chapter" && current && current.id === chapter.id;
    const button = element("button", "river-chapter" + (active ? " active" : ""));
    button.type = "button";
    button.dataset.id = chapter.id;
    button.setAttribute("aria-current", active ? "true" : "false");
    const text = element("span");
    text.append(element("span", "river-chapter-name", chapter.title));
    const auto = isAutoWritten(chapter);
    if (chapter.period_label || auto || chapter.status === "archived") {
      const parts = [];
      if (chapter.period_label) parts.push(chapter.period_label);
      if (auto) parts.push("记忆续写");
      if (chapter.status === "archived") parts.push("已归档");
      text.append(element("small", "river-chapter-period", parts.join(" · ")));
    }
    button.append(text);
    button.addEventListener("click", () => openChapter(chapter.id, true));
    return button;
  }

  function groupEntry(group) {
    const active = view === "group" && currentGroup && currentGroup.id === group.groupId;
    const button = element("button", "river-chapter river-group-entry" + (active ? " active" : ""));
    button.type = "button";
    const text = element("span");
    text.append(element("span", "river-chapter-name", group.kind === "volume" ? "卷首 · 这一卷" : "关于这条线"));
    if (group.description) text.append(element("small", "river-chapter-period", group.description.replace(/\s+/g, " ").slice(0, 40)));
    button.append(text);
    button.addEventListener("click", () => openGroup(group.groupId, true));
    return button;
  }

  function frontEntry() {
    const active = view === "front";
    const button = element("button", "river-chapter river-front-entry" + (active ? " active" : ""));
    button.type = "button";
    const text = element("span");
    text.append(element("span", "river-chapter-name", "扉页 · " + ((front && front.title) || "灵魂核心")));
    button.append(text);
    button.addEventListener("click", () => openFront(true));
    return button;
  }

  function drawSidebar() {
    const list = byId("chapterList");
    const scroll = list.scrollTop;
    list.replaceChildren();
    const visible = chapters.filter(chapter => showArchived || chapter.status !== "archived");
    const volumeMode = directoryMode === "volume";
    byId("volumeMode").setAttribute("aria-pressed", String(volumeMode));
    byId("echoMode").setAttribute("aria-pressed", String(!volumeMode));
    if (activeSearch) {
      visible.forEach(chapter => list.append(sidebarEntry(chapter)));
      if (!visible.length) list.append(element("p", "river-directory-hint", "没有找到匹配的篇章。"));
    } else {
      if (hasFront && volumeMode) list.append(frontEntry());
      const groups = window.NarrativeDirectory.buildDirectory(chapters, navigation, directoryMode, showArchived);
      for (const group of groups) {
        const details = element("details", "river-directory-group");
        const containsCurrent = (view === "chapter" && current && group.items.some(item => item.chapter?.id === current.id)) ||
          (view === "group" && currentGroup && currentGroup.id === group.groupId);
        details.open = groupState.get(group.id) === true;
        const summary = element("summary");
        summary.append(element("span", "", group.title), element("small", "", String(group.items.length)));
        if (containsCurrent) summary.classList.add("contains-current");
        summary.addEventListener("click", () => groupState.set(group.id, !details.open));
        details.append(summary);
        if (group.groupId) details.append(groupEntry(group));
        for (const {chapter, title} of group.items) {
          details.append(chapter ? sidebarEntry(chapter) :
            element("p", "river-directory-hint river-unavailable", title + " · 未找到篇章"));
        }
        list.append(details);
      }
      if (!groups.length && !volumeMode) {
        list.append(element("p", "river-directory-hint", navigationFailed ? "暂时读不到" + themeLabel + "索引。" : "还没有" + themeLabel + "。"));
      }
    }
    list.scrollTop = scroll;
    const themeCount = (navigation.themes || []).length;
    byId("chapterCount").textContent = !activeSearch && !volumeMode
      ? (themeCount ? themeCount + " 条" + themeLabel + " · 一篇可以同时在好几条里" : "")
      : (visible.length ? (activeSearch ? "找到 " : "共 ") + visible.length + " 篇" : "");
  }

  async function loadNavigation() {
    const ticket = ++navigationRequest;
    try {
      const loaded = await request("GET", "/navigation");
      if (ticket !== navigationRequest) return;
      navigation = loaded;
      navigationFailed = false;
    } catch (_) {
      if (ticket !== navigationRequest) return;
      navigationFailed = true;
    }
    drawSidebar();
    if (view === "chapter" && current) drawPlacement(current.id);
  }

  async function loadFront() {
    if (!hasFront) return;
    try { front = await request("GET", "/frontispiece"); } catch (_) { front = null; }
  }

  function changeDirectory(mode) {
    directoryMode = mode;
    if (byId("chapterSearch").value || activeSearch) {
      byId("chapterSearch").value = "";
      clearTimeout(searchTimer);
      refreshChapters().catch(error => toast(error.message));
    } else drawSidebar();
  }

  async function refreshChapters(preferId) {
    const ticket = ++directoryRequest;
    const search = byId("chapterSearch").value.trim();
    const archived = byId("showArchived").checked;
    const query = "?include_archived=true&q=" + encodeURIComponent(search);
    let offset = 0;
    const all = [];
    let total = 0;
    do {
      const response = await request("GET", "/chapters" + query + "&limit=300&offset=" + offset);
      if (ticket !== directoryRequest || search !== byId("chapterSearch").value.trim()) return;
      all.push(...response.items);
      total = response.total;
      if (!response.items.length) break;
      offset = all.length;
    } while (offset < total && offset < 3000);
    chapters = all;
    activeSearch = search;
    showArchived = archived;
    if (offset < total) toast("目录较长，当前展示前 3000 篇");
    drawSidebar();
    if (preferId) {
      await openChapter(preferId);
      return;
    }
    if ((view === "chapter" && current) || view !== "chapter" || search) return;
    const deepLink = new URLSearchParams(location.search).get("chapter");
    if (deepLink && await openChapter(deepLink)) return;
    if (hasFront && front && front.content) { openFront(false); return; }
    const groups = window.NarrativeDirectory.buildDirectory(chapters, navigation, "volume", archived);
    const first = groups[0]?.items[0]?.chapter;
    if (first) await openChapter(first.id);
    else showEmpty();
  }

  function showEmpty() {
    current = null;
    byId("readerArticle").hidden = true;
    byId("readerEmpty").hidden = false;
    drawSidebar();
  }

  // ── 阅读 ─────────────────────────────────────────────────────────

  function setReaderMode(mode) {
    view = mode;
    byId("readerArticle").dataset.view = mode;
    byId("readerEmpty").hidden = true;
    byId("readerArticle").hidden = false;
    const chapterMode = mode === "chapter";
    byId("readerSources").hidden = !chapterMode;
    byId("readerMembers").hidden = mode !== "group";
    byId("readerPlacement").hidden = !chapterMode;
    byId("editButton").textContent = chapterMode ? "编辑这一篇" : mode === "group" ? "编辑说明" : "编辑扉页";
    byId("historyButton").hidden = mode === "group";
    byId("archiveButton").hidden = !chapterMode;
    const skyLink = byId("skyLink");
    if (skyLink) skyLink.hidden = !chapterMode && mode !== "front";
    if (!chapterMode) {
      byId("readerReflection").hidden = true;
      byId("readerMargins").hidden = true;
      byId("readerArticle").classList.remove("has-margins");
    }
  }

  function drawLinkedMemories(items) {
    const host = byId("linkedMemories");
    host.replaceChildren();
    if (!items.length) {
      host.append(element("p", "", "还没有关联原子记忆。"));
      return;
    }
    items.forEach(memory => {
      const entry = element("div", "river-memory-line");
      const head = element("div", "river-source-head");
      head.append(element("small", "", memory.id + (memory.archive_state === "cold" ? " · 已归档" : "")));
      if (!memory.missing) {
        const jump = element("a", "river-source-link", "记忆库 ↗");
        jump.href = cfg.memoryHref || "/memory";
        head.append(jump);
      }
      entry.append(head);
      entry.append(element("div", "", memory.missing ? "原记忆已不存在或还未导入" : memory.content));
      host.append(entry);
    });
  }

  function drawMarginNotes(items, chapterVersion) {
    const host = byId("riverMarginItems");
    host.replaceChildren();
    byId("readerMargins").hidden = !items.length;
    byId("readerArticle").classList.toggle("has-margins", Boolean(items.length));
    for (const note of items) {
      const entry = element("div", "river-margin-note");
      const meta = [(author || "作者") + " · 重读", dateTimeText(note.created_at)];
      if (note.chapter_version !== chapterVersion) meta.push("读的是第 " + note.chapter_version + " 版");
      entry.append(element("small", "river-margin-meta", meta.filter(Boolean).join(" · ")));
      entry.append(element("p", "river-margin-text", note.body));
      host.append(entry);
    }
  }

  async function refreshCurrentMarginNotes() {
    const reading = current;
    if (!reading || view !== "chapter") return;
    const ticket = ++notesRequest;
    const chapter = await request("GET", "/chapters/" + encodeURIComponent(reading.id));
    if (current === reading && ticket === notesRequest) {
      drawMarginNotes(chapter.margin_notes || [], reading.version);
    }
  }

  function placementLink(group, label) {
    const link = element("button", "river-placement-link", label);
    link.type = "button";
    link.addEventListener("click", () => openGroup(group.id, false));
    return link;
  }

  function drawPlacement(chapterId) {
    const host = byId("readerPlacement");
    host.replaceChildren();
    const {volume, themes} = placementOf(chapterId);
    const part = (label, groups) => {
      const span = element("span", "river-placement-part");
      span.append(element("span", "river-placement-label", label), ...groups.map(group => placementLink(group, group.title)));
      host.append(span);
    };
    if (volume) part("收在", [volume]);
    if (themes.length) part(themeLabel, themes);
    if (!volume && !themes.length) host.append(element("span", "river-placement-label", "还没有归进卷或" + themeLabel));
  }

  function drawChapter(chapter) {
    current = chapter;
    currentGroup = null;
    setReaderMode("chapter");
    const {volume} = placementOf(chapter.id);
    byId("readerKicker").textContent = (volume ? volume.title : bookName) + (chapter.period_label ? " · " + chapter.period_label : "");
    byId("readerTitle").textContent = chapter.title;
    byId("readerSubtitle").textContent = chapter.subtitle || " ";
    byId("readerBody").textContent = chapter.content;
    const hasReflection = Boolean(chapter.reflection.trim());
    byId("readerReflection").hidden = !hasReflection;
    byId("reflectionText").textContent = chapter.reflection;
    drawPlacement(chapter.id);
    drawMarginNotes(chapter.margin_notes || [], chapter.version);
    byId("archiveButton").textContent = chapter.status === "archived" ? "取消归档" : "归档";
    byId("readerFooter").textContent = "版本 " + chapter.version + "  ·  " + dateText(chapter.updated_at) + " 更新" +
      (chapter.source_key ? "  ·  " + chapter.source_key : "") + (isAutoWritten(chapter) ? "  ·  记忆自动续写" : "");
    const skyLink = byId("skyLink");
    if (skyLink) skyLink.href = skyPath + "?star=" + encodeURIComponent(chapter.source_key || chapter.id);
    const sourceRefs = byId("sourceRefs");
    sourceRefs.replaceChildren();
    const links = Array.isArray(chapter.source_links) && chapter.source_links.length
      ? chapter.source_links
      : (chapter.source_refs || []).map(ref => ({ref, kind: "note", available: false}));
    links.forEach(item => {
      const box = element("div", "river-source-line");
      if (item.available && item.href) {
        const head = element("div", "river-source-head");
        const metaText = (item.window_title || (item.kind === "chatroom" ? "群聊" : "私聊")) +
          (item.created_at ? " · " + dateTimeText(item.created_at) : "");
        head.append(element("span", "river-source-meta", metaText));
        const jump = element("a", "river-source-link", "打开对话 ↗");
        jump.href = item.href;
        jump.target = "_top";
        head.append(jump);
        box.append(head);
        if (item.snippet) box.append(element("div", "river-source-snippet", item.snippet));
      } else {
        box.textContent = item.ref || "";
      }
      sourceRefs.append(box);
    });
    if (!links.length) sourceRefs.append(element("p", "", "暂未记录原文线索。"));
    drawLinkedMemories(chapter.linked_memories || []);
    byId("sourceCount").textContent = "(" + ((chapter.source_refs || []).length + (chapter.memory_ids || []).length) + ")";
    drawSidebar();
  }

  async function openChapter(id, fromDirectory = false) {
    const ticket = ++chapterRequest;
    try {
      const item = await request("GET", "/chapters/" + encodeURIComponent(id));
      if (ticket !== chapterRequest) return false;
      drawChapter(item);
      scrollReader(fromDirectory);
      setDeepLink(item.id);
      return true;
    } catch (error) {
      if (ticket === chapterRequest) toast(error.message);
      return false;
    }
  }

  function scrollReader(fromDirectory) {
    byId("riverReader").scrollTop = 0;
    if (fromDirectory && window.matchMedia("(max-width:740px)").matches) {
      byId("riverReader").scrollIntoView({block: "start"});
    }
  }

  function setDeepLink(chapterId) {
    if (location.pathname !== cfg.bookPath) return;
    const url = new URL(location.href);
    if (chapterId) url.searchParams.set("chapter", chapterId);
    else url.searchParams.delete("chapter");
    history.replaceState(null, "", url.pathname + url.search);
  }

  function openGroup(groupId, fromDirectory) {
    const group = groupById(groupId);
    if (!group) return;
    ++chapterRequest;
    current = null;
    currentGroup = group;
    setReaderMode("group");
    const isVolume = (navigation.volumes || []).includes(group);
    const ids = isVolume ? (group.chapter_ids || []) : (group.entries || []).map(entry => entry.chapter_id);
    const members = ids.map(id => chapters.find(chapter => chapter.id === id)).filter(chapter => chapter && (showArchived || chapter.status !== "archived"));
    byId("readerKicker").textContent = isVolume ? "卷" : themeLabel;
    byId("readerTitle").textContent = group.title;
    byId("readerSubtitle").textContent = members.length + " 篇";
    byId("readerBody").textContent = group.description || (isVolume ? "这一卷还没有写下卷首说明。" : "这条线还没有写下说明。");
    const host = byId("readerMembers");
    host.replaceChildren();
    members.forEach(chapter => {
      const button = element("button", "river-member");
      button.type = "button";
      button.append(element("span", "river-member-title", chapter.title));
      if (chapter.period_label) button.append(element("small", "", chapter.period_label));
      button.addEventListener("click", () => openChapter(chapter.id, false));
      host.append(button);
    });
    byId("readerFooter").textContent = group.created_by && group.created_by !== "migration" && group.created_by !== "user"
      ? (author || "作者") + " 自己起的" + (isVolume ? "一卷" : "一条线") : "";
    drawSidebar();
    scrollReader(fromDirectory);
    setDeepLink("");
  }

  function openFront(fromDirectory) {
    ++chapterRequest;
    current = null;
    currentGroup = null;
    setReaderMode("front");
    byId("readerKicker").textContent = bookName + " · 扉页";
    byId("readerTitle").textContent = (front && front.title) || "灵魂核心";
    byId("readerSubtitle").textContent = " ";
    byId("readerBody").textContent = (front && front.content) || "扉页还空着。";
    byId("readerFooter").textContent = front && front.version ? "版本 " + front.version + "  ·  " + dateText(front.updated_at) + " 更新" : "";
    const skyLink = byId("skyLink");
    if (skyLink) skyLink.href = skyPath + "?star=core";
    drawSidebar();
    scrollReader(fromDirectory);
    setDeepLink("");
  }

  // ── 写作与整理 ───────────────────────────────────────────────────

  function fillPlacementControls(chapterId) {
    const select = byId("editVolume");
    const themesHost = byId("editThemes");
    if (!select || !themesHost) return;
    const {volume, themes} = chapterId ? placementOf(chapterId) : {volume: null, themes: []};
    select.replaceChildren(new Option("暂不归卷", ""));
    (navigation.volumes || []).forEach(group => select.append(new Option(group.title, group.id)));
    select.append(new Option("新开一卷…", "__new__"));
    select.value = volume ? volume.id : "";
    byId("newVolumeRow").hidden = true;
    byId("editNewVolume").value = "";
    themesHost.replaceChildren();
    (navigation.themes || []).forEach(group => {
      const label = element("label", "river-theme-pick");
      const box = document.createElement("input");
      box.type = "checkbox";
      box.value = group.id;
      box.checked = themes.some(theme => theme.id === group.id);
      label.append(box, element("span", "", group.title));
      themesHost.append(label);
    });
    if (!(navigation.themes || []).length) themesHost.append(element("p", "river-directory-hint", "还没有" + themeLabel + "。"));
    byId("editNewTheme").value = "";
  }

  function starValues(chapter) {
    const star = (chapter && chapter.star) || {importance: 3, valence: 0, arousal: 0.3};
    return star;
  }

  function starHint() {
    const valence = Number(byId("editValence").value);
    const arousal = Number(byId("editArousal").value);
    const tone = arousal >= 0.5 ? (valence >= 0 ? "金色 · 惊喜热烈" : "橘色 · 碰撞与张力") : (valence >= 0 ? "紫色 · 温柔安宁" : "蓝色 · 沉静想念");
    byId("starHint").textContent = "在星空里会是" + tone + "，大小 " + byId("editImportance").value + " / 5";
  }

  function formValues() {
    const values = {
      title: byId("editTitle").value.trim(),
      source_key: byId("editSourceKey").value.trim(),
      subtitle: byId("editSubtitle").value.trim(),
      period_label: byId("editPeriod").value.trim(),
      content: byId("editContent").value.trim(),
      reflection: byId("editReflection").value.trim(),
      source_refs: cleanList(byId("editSources").value, true),
      memory_ids: cleanList(byId("editMemoryIds").value, false),
      status: byId("editStatus").value,
      ...(editingId ? {expected_version: editVersion} : {})
    };
    if (hasStar && byId("editImportance")) {
      values.star = {
        importance: Number(byId("editImportance").value),
        valence: Number(byId("editValence").value),
        arousal: Number(byId("editArousal").value)
      };
    }
    return values;
  }

  function showEditor(chapter) {
    editingId = chapter ? chapter.id : null;
    editVersion = chapter ? chapter.version : null;
    byId("editorHeading").textContent = chapter ? "编辑 · " + chapter.title : "写一篇" + bookName;
    byId("editTitle").value = chapter ? chapter.title : "";
    byId("editSourceKey").value = chapter ? chapter.source_key : "";
    byId("editPeriod").value = chapter ? chapter.period_label : "";
    byId("editSubtitle").value = chapter ? chapter.subtitle : "";
    byId("editContent").value = chapter ? chapter.content : "";
    byId("editReflection").value = chapter ? chapter.reflection : "";
    byId("editSources").value = chapter ? (chapter.source_refs || []).join("\n") : "";
    byId("editMemoryIds").value = chapter ? (chapter.memory_ids || []).join("\n") : "";
    byId("editStatus").value = chapter ? chapter.status : "draft";
    byId("memorySearch").value = "";
    byId("memorySearchResults").replaceChildren();
    byId("editorMessage").textContent = "";
    fillPlacementControls(chapter ? chapter.id : null);
    if (hasStar && byId("editImportance")) {
      const star = starValues(chapter);
      byId("editImportance").value = String(star.importance);
      byId("editValence").value = String(star.valence);
      byId("editArousal").value = String(star.arousal);
      starHint();
    }
    editorDirty = false;
    byId("editorOverlay").hidden = false;
    byId("editTitle").focus();
  }

  async function closeEditor(force) {
    if (!force && editorDirty && !(await ask("这次修改还没有保存，确定离开吗？", true))) return;
    byId("editorOverlay").hidden = true;
    editingId = null;
    editVersion = null;
    editorDirty = false;
  }

  async function savePlacement(chapterId) {
    const select = byId("editVolume");
    if (!select) return;
    let volumeId = select.value || null;
    if (volumeId === "__new__") {
      const title = byId("editNewVolume").value.trim();
      volumeId = title ? (await request("POST", "/groups", {kind: "volume", title})).id : null;
    }
    const themeIds = [...byId("editThemes").querySelectorAll("input:checked")].map(box => box.value);
    const newTheme = byId("editNewTheme").value.trim();
    if (newTheme) themeIds.push((await request("POST", "/groups", {kind: "theme", title: newTheme})).id);
    await request("PUT", "/chapters/" + encodeURIComponent(chapterId) + "/placement", {volume_id: volumeId, theme_ids: themeIds});
  }

  async function submitEditor(event) {
    event.preventDefault();
    const btn = byId("saveChapter");
    const values = formValues();
    if (!values.title || !values.content) {
      byId("editorMessage").textContent = "标题与正文都要填写。";
      return;
    }
    btn.disabled = true;
    btn.textContent = "保存中…";
    byId("editorMessage").textContent = "";
    try {
      const saved = editingId
        ? await request("PUT", "/chapters/" + encodeURIComponent(editingId), values)
        : await request("POST", "/chapters", values);
      await savePlacement(saved.id);
      await closeEditor(true);
      await loadNavigation();
      await refreshChapters(saved.id);
      toast("这一篇已经保存。");
    } catch (error) {
      byId("editorMessage").textContent = error.message;
      if (error.status === 409) byId("editorMessage").textContent += "（草稿还在编辑框中，请保留内容）";
    } finally {
      btn.disabled = false;
      btn.textContent = "保存这一篇";
    }
  }

  function showGroupEditor(group) {
    editingGroup = group;
    byId("groupHeading").textContent = "编辑 · " + group.title;
    byId("groupTitle").value = group.title;
    byId("groupDescription").value = group.description || "";
    byId("groupMessage").textContent = "";
    byId("groupOverlay").hidden = false;
    byId("groupTitle").focus();
  }

  async function submitGroup(event) {
    event.preventDefault();
    if (!editingGroup) return;
    const btn = byId("saveGroup");
    btn.disabled = true;
    btn.textContent = "保存中…";
    try {
      await request("PUT", "/groups/" + encodeURIComponent(editingGroup.id), {
        title: byId("groupTitle").value.trim(), description: byId("groupDescription").value.trim()
      });
      const id = editingGroup.id;
      byId("groupOverlay").hidden = true;
      editingGroup = null;
      await loadNavigation();
      openGroup(id, false);
      toast("已经保存。");
    } catch (error) {
      byId("groupMessage").textContent = error.message;
    } finally {
      btn.disabled = false;
      btn.textContent = "保存";
    }
  }

  function showFrontEditor() {
    byId("frontContent").value = (front && front.content) || "";
    byId("frontMessage").textContent = "";
    byId("frontOverlay").hidden = false;
    byId("frontContent").focus();
  }

  async function submitFront(event) {
    event.preventDefault();
    const btn = byId("saveFront");
    btn.disabled = true;
    btn.textContent = "保存中…";
    try {
      front = await request("PUT", "/frontispiece", {
        content: byId("frontContent").value, expected_version: front && front.version ? front.version : null
      });
      byId("frontOverlay").hidden = true;
      openFront(false);
      toast("扉页已经保存，旧版本留在修改历史里。");
    } catch (error) {
      byId("frontMessage").textContent = error.message;
    } finally {
      btn.disabled = false;
      btn.textContent = "保存扉页";
    }
  }

  async function setArchive() {
    if (!current || view !== "chapter") return;
    const chapterId = current.id;
    const next = current.status === "archived" ? "draft" : "archived";
    if (next === "archived" && !(await ask(ARCHIVE_TEXT, true))) return;
    const values = {...current, status: next, expected_version: current.version};
    for (const key of ["id", "linked_memories", "source_links", "margin_notes", "created_at", "updated_at", "version",
      "sort_order", "placement", "links"]) delete values[key];
    try {
      await request("PUT", "/chapters/" + encodeURIComponent(chapterId), values);
      await refreshChapters(current?.id === chapterId ? chapterId : undefined);
      toast(next === "archived" ? "已经归档。可以勾选「显示归档篇章」找回。" : "已恢复为草稿。");
    } catch (error) { toast(error.message); }
  }

  async function openHistory() {
    if (view === "front") return openFrontHistory();
    if (!current) return;
    try {
      const data = await request("GET", "/chapters/" + encodeURIComponent(current.id) + "/revisions");
      drawHistory(data.items, version => restore(version));
    } catch (error) { toast(error.message); }
  }

  async function openFrontHistory() {
    try {
      const data = await request("GET", "/frontispiece/revisions");
      drawHistory(data.items, version => restoreFront(version));
    } catch (error) { toast(error.message); }
  }

  function drawHistory(items, onRestore) {
    const host = byId("historyItems");
    host.replaceChildren();
    if (!items.length) host.append(element("p", "", "还没有旧版本。"));
    items.forEach(entry => {
      const row = element("div", "river-history-item");
      row.append(element("span", "", "第 " + entry.version + " 版 · " + dateText(entry.saved_at) + "\n" + (entry.title || "")));
      const button = element("button", "", "恢复这一版");
      button.type = "button";
      button.addEventListener("click", () => onRestore(entry.version));
      row.append(button);
      host.append(row);
    });
    byId("historyOverlay").hidden = false;
  }

  async function restore(version) {
    if (!current || !(await ask("恢复第 " + version + " 版？当前版本会先保留到修改历史中。"))) return;
    const id = current.id;
    try {
      await request("POST", "/chapters/" + encodeURIComponent(id) + "/restore", {version, expected_version: current.version});
      byId("historyOverlay").hidden = true;
      await refreshChapters(id);
      toast("已恢复旧版本，之前的内容仍然保留。");
    } catch (error) { toast(error.message); }
  }

  async function restoreFront(version) {
    if (!front || !(await ask("恢复扉页第 " + version + " 版？当前版本会先保留到修改历史中。"))) return;
    try {
      front = await request("POST", "/frontispiece/restore", {version, expected_version: front.version});
      byId("historyOverlay").hidden = true;
      openFront(false);
      toast("已恢复旧版本，之前的内容仍然保留。");
    } catch (error) { toast(error.message); }
  }

  async function findMemories() {
    const query = byId("memorySearch").value.trim();
    const host = byId("memorySearchResults");
    host.replaceChildren();
    if (query.length < 2) return;
    try {
      const results = await request("GET", "/memory-search?q=" + encodeURIComponent(query));
      if (byId("memorySearch").value.trim() !== query) return;
      if (!results.items.length) host.append(element("p", "", "没有找到对应记忆。"));
      results.items.forEach(mem => {
        const btn = element("button", "river-find-result");
        btn.type = "button";
        btn.append(element("strong", "", mem.id + (mem.archive_state === "cold" ? " · 已归档" : "")));
        btn.append(element("span", "", mem.content));
        btn.addEventListener("click", () => {
          const ids = cleanList(byId("editMemoryIds").value, false);
          if (!ids.includes(mem.id)) ids.push(mem.id);
          byId("editMemoryIds").value = ids.join("\n");
          editorDirty = true;
          toast("已经关联这条记忆。");
        });
        host.append(btn);
      });
    } catch (error) { host.append(element("p", "", error.message)); }
  }

  function parseManuscript(markdown) {
    // 与 Lan Memory/搬家施工/河 下的手稿格式一致。
    const pattern = /^##\s+([a-z0-9_-]+-RIVER-\d+)\s*[｜|]\s*(.+?)\s*$/gim;
    const matches = Array.from(markdown.matchAll(pattern));
    return matches.map((match, index) => {
      const start = match.index + match[0].length;
      const end = index + 1 < matches.length ? matches[index + 1].index : markdown.length;
      const fragment = markdown.slice(start, end).trim();
      const sourceLine = fragment.match(/^\*\*原文来源\*\*[：:]\s*(.+)$/m);
      const memoryLine = fragment.match(/^\*\*关联记忆\*\*[：:]\s*(.+)$/m);
      const sourceRefs = [];
      if (sourceLine) sourceRefs.push(sourceLine[1].trim());
      if (memoryLine) sourceRefs.push("原子记忆卡片：" + memoryLine[1].trim());
      const firstFooter = fragment.search(/^\*\*(?:原文来源|关联记忆|后续线索)\*\*[：:]/m);
      const body = (firstFooter >= 0 ? fragment.slice(0, firstFooter) : fragment).trim();
      return {
        source_key: match[1], title: match[2].trim(), subtitle: "",
        period_label: "", content: body, reflection: "",
        source_refs: sourceRefs, memory_ids: [], status: "draft"
      };
    }).filter(item => item.title && item.content);
  }

  async function importFile(file) {
    const text = await file.text();
    const imported = parseManuscript(text);
    if (!imported.length) {
      toast("没有找到符合格式的篇章标题：## RAW-0005-RIVER-0001｜标题");
      return;
    }
    if (!(await ask("发现 " + imported.length + " 篇散文。导入为" + bookName + "的草稿？已有相同手稿编号会跳过。"))) return;
    let saved = 0, skipped = 0, failed = 0, lastId = null;
    byId("importButton").disabled = true;
    try {
      for (const chapter of imported) {
        try {
          const result = await request("POST", "/chapters", chapter);
          saved += 1;
          lastId = result.id;
        } catch (error) {
          if (error.status === 409) skipped += 1;
          else failed += 1;
        }
      }
      await refreshChapters(lastId);
      toast("导入完成：新增 " + saved + " 篇，跳过重复 " + skipped + " 篇" + (failed ? "，失败 " + failed + " 篇" : "") + "。");
    } finally {
      byId("importButton").disabled = false;
    }
  }

  // ── 记忆续写面板 ─────────────────────────────────────────────────

  let digestBusy = false;
  const DECISION_LABELS = {written: "新写草稿", reflection_added: "追加后来", skipped: "已跳过", error: "调用失败"};
  const MODE_LABELS = {recent: "近期补写", pending: "接着评估", history: "补写旧日", legacy: "旧版星云", digest: "记忆整理", disabled: "开关关闭"};
  const EVENT_LABELS = {
    volume_created: "新开一卷", theme_created: "新起一条" + themeLabel, member_added: "放进", member_removed: "拿出",
    volume_revised: "改了卷首说明", theme_revised: "改了" + themeLabel + "说明", link_added: "连了一条线",
    frontispiece_revised: "改了扉页", legacy_import: "迁入旧目录"
  };
  const ACTOR_LABELS = {user: "知", migration: "迁移"};

  function renderDigestStatus(status) {
    byId("riverDigestToggle").checked = Boolean(status.enabled);
    byId("digestStatusMeta").textContent =
      "记忆整理到：" + (status.anchor_label || "从未整理") +
      " · 待整理新消息：" + (status.pending_count ?? 0) + " 条" +
      " · 已整理、待续写评估：" + (status.awaiting_count ?? 0) + " 条" +
      " · 自动续写篇章：" + (status.digest_chapter_count ?? 0) + " 篇" +
      " · 上次写入至：" + (status.last_written_label || "尚无续写记录");
    const host = byId("digestRunsList");
    host.replaceChildren();
    const runs = Array.isArray(status.runs) ? status.runs : [];
    if (!runs.length) host.append(element("p", "river-digest-empty", "还没有过记忆续写判断记录。开启上方开关后，每次整理记忆时会自动评估。"));
    runs.forEach(run => {
      const card = element("div", "river-digest-run");
      const head = element("div", "river-digest-run-head");
      head.append(element("span", "river-digest-badge " + (run.decision || "skipped"), DECISION_LABELS[run.decision] || run.decision || "已记录"));
      head.append(element("time", "", (MODE_LABELS[run.mode] || "记忆整理") + " · " + (run.created_label || dateTimeText(run.created_at))));
      card.append(head);
      if (run.reason) card.append(element("p", "", run.reason));
      if (run.chapter_id) {
        const jump = element("button", "river-digest-run-link", "打开《" + (run.chapter_title || "这一篇") + "》");
        jump.type = "button";
        jump.addEventListener("click", () => {
          byId("digestOverlay").hidden = true;
          refreshChapters(run.chapter_id).catch(() => openChapter(run.chapter_id));
        });
        card.append(jump);
      }
      host.append(card);
    });
    const eventsHost = byId("digestEventsList");
    if (!eventsHost) return;
    eventsHost.replaceChildren();
    const events = Array.isArray(status.index_events) ? status.index_events : [];
    if (!events.length) eventsHost.append(element("p", "river-digest-empty", "还没有整理记录。"));
    events.forEach(item => {
      const who = ACTOR_LABELS[item.actor] || author || "作者";
      const line = element("div", "river-digest-event");
      line.append(element("time", "", dateTimeText(item.created_at)));
      line.append(element("span", "", who + " · " + (EVENT_LABELS[item.action] || "整理") + (item.summary ? "「" + item.summary + "」" : "")));
      eventsHost.append(line);
    });
  }

  async function loadDigestStatus(quiet) {
    try {
      const status = await request("GET", "/digest/status");
      renderDigestStatus(status);
      return status;
    } catch (error) {
      if (!quiet) byId("digestRunFeedback").textContent = error.message;
      throw error;
    }
  }

  async function openDigestModal() {
    byId("digestRunFeedback").textContent = "";
    byId("digestOverlay").hidden = false;
    try { await loadDigestStatus(false); } catch (_) {}
  }

  async function toggleDigest(event) {
    const checkbox = event.target;
    const enabled = Boolean(checkbox.checked);
    checkbox.disabled = true;
    byId("digestRunFeedback").textContent = "";
    try {
      await requestJson("/api/capabilities/" + encodeURIComponent(capability), "PUT", {enabled});
      toast(enabled ? "已开启" + bookName + "自动续写" : "已暂停" + bookName + "自动续写");
    } catch (error) {
      checkbox.checked = !enabled;
      byId("digestRunFeedback").textContent = error.message;
    } finally {
      checkbox.disabled = false;
    }
  }

  async function runDigestAction(url, payload, runningLabel) {
    if (digestBusy) return;
    digestBusy = true;
    const buttons = [byId("digestSyncBtn"), byId("digestRecentBtn")];
    buttons.forEach(button => { button.disabled = true; });
    byId("digestRunFeedback").textContent = runningLabel;
    try {
      const result = await request("POST", url, payload);
      if (result.river_status) renderDigestStatus(result.river_status);
      else await loadDigestStatus(true);
      const generation = result.narrative_generation || result.river_generation || result;
      if (generation.chapter_id || generation.written || generation.reflection_added) {
        await loadNavigation();
        await refreshChapters(generation.chapter_id || undefined);
      }
      const msg = result.message || generation.message || "处理完成";
      byId("digestRunFeedback").textContent = msg;
      toast(msg);
    } catch (error) {
      byId("digestRunFeedback").textContent = error.message;
    } finally {
      digestBusy = false;
      buttons.forEach(button => { button.disabled = false; });
    }
  }

  // ── 事件 ─────────────────────────────────────────────────────────

  byId("volumeMode").addEventListener("click", () => changeDirectory("volume"));
  byId("echoMode").addEventListener("click", () => changeDirectory("echo"));
  byId("chapterSearch").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => refreshChapters().catch(e => toast(e.message)), 220);
  });
  byId("showArchived").addEventListener("change", () => refreshChapters().catch(e => toast(e.message)));
  byId("digestButton").addEventListener("click", openDigestModal);
  byId("closeDigest").addEventListener("click", () => { byId("digestOverlay").hidden = true; });
  byId("riverDigestToggle").addEventListener("change", toggleDigest);
  byId("digestSyncBtn").addEventListener("click", () => runDigestAction("/digest/sync", undefined,
    "正在整理未总结消息并评估是否续写" + bookName + "，请稍候…"));
  byId("digestRecentBtn").addEventListener("click", () => runDigestAction("/digest/continue-recent", {days: 3},
    "正在重读最近三天对话并评估是否续写" + bookName + "，请稍候…"));
  byId("digestOverlay").addEventListener("click", e => { if (e.target === byId("digestOverlay")) byId("digestOverlay").hidden = true; });
  byId("newButton").addEventListener("click", () => showEditor());
  byId("emptyNewButton").addEventListener("click", () => showEditor());
  byId("editButton").addEventListener("click", () => {
    if (view === "chapter" && current) showEditor(current);
    else if (view === "group" && currentGroup) showGroupEditor(currentGroup);
    else if (view === "front") showFrontEditor();
  });
  byId("closeEditor").addEventListener("click", () => closeEditor(false));
  byId("cancelEdit").addEventListener("click", () => closeEditor(false));
  byId("editorForm").addEventListener("submit", submitEditor);
  byId("editorForm").addEventListener("input", () => { editorDirty = true; });
  if (byId("editVolume")) {
    byId("editVolume").addEventListener("change", () => { byId("newVolumeRow").hidden = byId("editVolume").value !== "__new__"; });
  }
  if (hasStar && byId("editImportance")) {
    ["editImportance", "editValence", "editArousal"].forEach(id => byId(id).addEventListener("input", starHint));
  }
  byId("archiveButton").addEventListener("click", setArchive);
  byId("historyButton").addEventListener("click", openHistory);
  byId("closeHistory").addEventListener("click", () => { byId("historyOverlay").hidden = true; });
  byId("groupForm").addEventListener("submit", submitGroup);
  byId("closeGroup").addEventListener("click", () => { byId("groupOverlay").hidden = true; });
  byId("cancelGroup").addEventListener("click", () => { byId("groupOverlay").hidden = true; });
  if (hasFront) {
    byId("frontForm").addEventListener("submit", submitFront);
    byId("closeFront").addEventListener("click", () => { byId("frontOverlay").hidden = true; });
    byId("cancelFront").addEventListener("click", () => { byId("frontOverlay").hidden = true; });
  }
  byId("memorySearch").addEventListener("input", () => {
    clearTimeout(finderTimer);
    finderTimer = setTimeout(findMemories, 260);
  });
  const importButton = byId("importButton");
  if (importButton) {
    importButton.addEventListener("click", () => byId("manuscriptFile").click());
    byId("manuscriptFile").addEventListener("change", async event => {
      const file = event.target.files && event.target.files[0];
      event.target.value = "";
      if (file) {
        try { await importFile(file); } catch (error) { toast("导入中断：" + error.message); }
      }
    });
  }
  for (const id of ["editorOverlay", "historyOverlay", "groupOverlay", "frontOverlay"]) {
    const overlay = byId(id);
    if (!overlay) continue;
    overlay.addEventListener("click", e => {
      if (e.target !== overlay) return;
      if (id === "editorOverlay") closeEditor(false);
      else overlay.hidden = true;
    });
  }
  window.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    for (const id of ["digestOverlay", "historyOverlay", "groupOverlay", "frontOverlay"]) {
      if (byId(id) && !byId(id).hidden) { byId(id).hidden = true; return; }
    }
    if (!byId("editorOverlay").hidden) closeEditor(false);
  });
  window.addEventListener("beforeunload", event => {
    if (editorDirty && !byId("editorOverlay").hidden) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  if (typeof connectRetainedPageWS === "function") {
    connectRetainedPageWS(msg => {
      if (!msg || !msg.type) return;
      if (msg.type === wsPrefix + "_changed") {
        const action = msg.data?.action;
        if (action === "margin_note_added") {
          if (current?.id === msg.data.id) refreshCurrentMarginNotes().catch(() => {});
          return;
        }
        if (action === "frontispiece_updated") {
          loadFront().then(() => { if (view === "front") openFront(false); drawSidebar(); }).catch(() => {});
          return;
        }
        if (!editorDirty || byId("editorOverlay").hidden) {
          const changedId = msg.data?.id;
          loadNavigation().catch(() => {});
          refreshChapters(view === "chapter" && current && changedId === current.id ? changedId : undefined).catch(() => {});
        }
      } else if (msg.type === wsPrefix + "_digest_changed") {
        if (!byId("digestOverlay").hidden) loadDigestStatus(true).catch(() => {});
        const decision = msg.data && msg.data.decision;
        if (decision === "written" || decision === "reflection_added") {
          toast(bookName + "新增了记忆续写：" + (msg.data.chapter_title || "新篇章"));
        }
      } else if (msg.type === "capability_config_changed" && msg.data && msg.data.key === capability) {
        byId("riverDigestToggle").checked = Boolean(msg.data.enabled);
      }
    }, {
      reconcile: () => {
        loadNavigation().catch(() => {});
        if (!editorDirty || byId("editorOverlay").hidden) refreshChapters().catch(() => {});
        refreshCurrentMarginNotes().catch(() => {});
        if (!byId("digestOverlay").hidden) loadDigestStatus(true).catch(() => {});
      }
    });
  }
  Promise.all([loadNavigation(), loadFront()]).then(() => refreshChapters())
    .catch(error => toast("读取" + bookName + "失败：" + error.message));
})();
