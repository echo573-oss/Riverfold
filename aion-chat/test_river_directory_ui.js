const test = require("node:test");
const assert = require("node:assert/strict");
const {buildDirectory} = require("./static/narrative-directory.js");

const chapters = [
  {id:"new", title:"后来的篇章"},
  {id:"1", source_key:"RAW-0019-RIVER-0001"},
  {id:"2", source_key:"raw-0019-river-0002"},
  {id:"old", source_key:"RAW-0019-RIVER-0003", status:"archived"}
];
const navigation = {
  volumes: [{title:"第五卷", keys:["RAW-0019-RIVER-0002", "RAW-0019-RIVER-0001"]}],
  themes: [
    {title:"靠近", entries:[{key:"RAW-0019-RIVER-0002"}, {key:"RAW-0019-RIVER-0003"}]},
    {title:"重读", entries:[{key:"RAW-0019-RIVER-0002"}, {key:"7-RIVER-0010", title:"还没导入"}]}
  ]
};
test("分卷遵守正式编排顺序，新篇保留独立入口", () => {
  const groups = buildDirectory(chapters, navigation, "volume");
  assert.deepEqual(groups.map(group => group.items.map(item => item.chapter.id)), [["2","1"], ["new"]]);
  assert.equal(groups[1].title, "未编入卷");
});
test("回声允许一篇多主题，区别缺失与归档", () => {
  const groups = buildDirectory(chapters, navigation, "echo");
  assert.equal(groups[0].items.length, 1);
  assert.equal(groups[0].items[0].chapter, groups[1].items[0].chapter);
  assert.deepEqual(groups[1].items[1], {title:"还没导入", chapter:undefined});
  assert.equal(buildDirectory(chapters, navigation, "echo", true)[0].items[1].chapter.id, "old");
});

test("数据库目录按篇章 ID 归组，带组 ID 与说明；有说明的空组仍保留入口", () => {
  const navigationById = {
    volumes: [
      {id: "v1", title: "第一卷", description: "开始", chapter_ids: ["1", "2"], keys: ["RAW-0019-RIVER-0001", "raw-0019-river-0002"]},
      {id: "v2", title: "第二卷", description: "还没写", chapter_ids: [], keys: []}
    ],
    themes: [
      {id: "t1", title: "灯", description: "灯的故事", entries: [{chapter_id: "new", key: "", title: "后来的篇章"}, {chapter_id: "old", key: "RAW-0019-RIVER-0003", title: "旧"}]}
    ]
  };
  const volumes = buildDirectory(chapters, navigationById, "volume");
  assert.deepEqual(volumes.map(group => [group.groupId, group.items.map(item => item.chapter.id)]), [["v1", ["1", "2"]], ["v2", []], ["", ["new"]]]);
  assert.equal(volumes[0].description, "开始");
  const themes = buildDirectory(chapters, navigationById, "echo");
  assert.deepEqual(themes[0].items.map(item => item.chapter.id), ["new"]);
  assert.equal(buildDirectory(chapters, navigationById, "echo", true)[0].items[1].chapter.id, "old");
});