/* 书页目录：纵向的卷与横向的主题都来自数据库；新篇不需要先编入某卷。《河》与《记忆星云》共用。 */
(() => {
  "use strict";
  function buildDirectory(chapters, navigation, mode, showArchived = false) {
    const key = value => String(value || "").trim().toUpperCase();
    const visible = chapters.filter(chapter => showArchived || chapter.status !== "archived");
    const byId = new Map(visible.map(chapter => [chapter.id, chapter]));
    const byKey = new Map(visible.filter(chapter => key(chapter.source_key)).map(chapter => [key(chapter.source_key), chapter]));
    const hiddenIds = new Set(chapters.filter(chapter => !showArchived && chapter.status === "archived").map(chapter => chapter.id));
    const hiddenKeys = new Set(chapters.filter(chapter => !showArchived && chapter.status === "archived").map(chapter => key(chapter.source_key)));
    const find = (chapterId, sourceKey) => (chapterId && byId.get(chapterId)) || byKey.get(key(sourceKey));
    const isHidden = (chapterId, sourceKey) => (chapterId && hiddenIds.has(chapterId)) || (!chapterId && hiddenKeys.has(key(sourceKey)));
    if (mode === "echo") {
      return (navigation.themes || []).map((theme, index) => ({
        id: theme.id || "theme-" + index, groupId: theme.id || "", kind: "theme", title: theme.title,
        description: theme.description || "",
        items: (theme.entries || []).filter(entry => !isHidden(entry.chapter_id, entry.key)).map(entry => ({
          title: entry.title, chapter: find(entry.chapter_id, entry.key)
        }))
      })).filter(group => group.items.length || group.description);
    }
    const assigned = new Set();
    const groups = (navigation.volumes || []).map((volume, index) => {
      const ids = volume.chapter_ids || [];
      const keys = volume.keys || [];
      const refs = ids.length ? ids.map((chapterId, i) => [chapterId, keys[i]]) : keys.map(sourceKey => ["", sourceKey]);
      return {
        id: volume.id || "volume-" + index, groupId: volume.id || "", kind: "volume", title: volume.title,
        description: volume.description || "",
        items: refs.flatMap(([chapterId, sourceKey]) => {
          const chapter = find(chapterId, sourceKey);
          if (!chapter || assigned.has(chapter.id)) return [];
          assigned.add(chapter.id);
          return [{chapter}];
        })
      };
    }).filter(group => group.items.length || group.description);
    const others = visible.filter(chapter => !assigned.has(chapter.id));
    if (others.length) {
      groups.push({id: "unfiled", groupId: "", kind: "volume", title: "未编入卷", description: "", items: others.map(chapter => ({chapter}))});
    }
    return groups;
  }

  if (typeof module === "object" && module.exports) module.exports = {buildDirectory};
  else window.NarrativeDirectory = {buildDirectory};
})();
