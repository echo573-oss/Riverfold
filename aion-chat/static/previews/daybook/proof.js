// 仅供排印校样，文字和临时修改不写入日记。
const samples = [
  [
    ['今日关键词', '冬阳　旧票根　红茶'],
    ['完成的事', '早上给窗边的植物浇了水。午后整理书桌，发现去年夹在书里的一张电影票。'],
    ['小开心', '票根背面有一行铅笔字：“散场以后，去吃碗热面。”'],
    ['元宝记录', '元宝把两片银杏叶夹进书里，说要给春天留一封信。'],
    ['饮食与外出就餐', '晚饭做了番茄牛腩。米饭焖好时，玻璃上已经蒙了一层白雾。'],
    ['Lesson Learned', '出门前先把要寄的信放在钥匙旁。'],
    ['自由记录', '今天的阳光很好，想把这份暖意留在冬天的纸页里。', '傍晚煮了一壶红茶，窗外的风变得更轻了。'],
    ['运动类型', '散步'],
    ['管家事务', '换了净水器滤芯。']
  ],
  [
    ['今日关键词', '夜雨　烤栗子'],
    ['小开心', '绕远路经过街角，卖栗子的小摊还亮着灯。牛皮纸袋捧在手里，刚好暖了一路。'],
    ['自由记录', '夜里忽然落雨。先是几粒敲在窗台上，很轻，像有人从远处撒来一小把米。然后才是屋檐上的水声，细细密密，直到很晚都没停。', '早上起来，院子里的石板一块深、一块浅。']
  ]
];
const tabs = [...document.querySelectorAll('nav button')];
const article = document.querySelector('article');
const time = document.querySelector('time');
const date = new Date(2026, 11, 29);
const pad = n => String(n).padStart(2, '0');
const drafts = new Map();
let mode = 0;

function render() {
  const y = date.getFullYear(), m = date.getMonth(), d = date.getDate();
  const md = pad(m + 1) + '.' + pad(d);
  const key = y + '.' + md;
  tabs.forEach((tab, i) => {
    if (i === mode) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  });
  time.textContent = [md, y + '.' + pad(m + 1), y, md][mode];
  if (!mode) {
    const weekday = document.createElement('small');
    weekday.textContent = '周' + '日一二三四五六'[date.getDay()];
    time.append(weekday);
  }
  document.querySelector('img').hidden = !!mode || d % 2 === 0;
  const sample = samples[1 - d % 2];
  const groups = [
    sample,
    [['完成的事', '29日　整理书桌，给窗边的植物浇水。', '18日　寄出了给外婆的围巾。'], ['小开心', '28日　绕远路买到热栗子。', '06日　在书里找到了去年的电影票。']],
    [['十二月', '冬阳　旧票根　红茶'], ['十一月', '银杏　晚秋　第一场霜'], ['十月', '桂花　归途　山间散步']],
    ['给窗边的植物浇了水。', '下班时下了雨，街角还亮着灯。', '元宝把两片银杏叶夹进书里。', '在旧书店待了一下午。', '傍晚煮了一壶红茶。'].map((s, i) => [y - i + '年', s])
  ][mode];
  article.replaceChildren();
  for (const [title, ...lines] of groups) {
    const section = document.createElement('section');
    const heading = document.createElement('h2');
    heading.textContent = title;
    section.append(heading);
    lines.forEach((line, i) => {
      const p = document.createElement('p');
      const id = key + title + i;
      if (!mode && title !== '管家事务') {
        p.contentEditable = 'plaintext-only';
        p.spellcheck = false;
        p.addEventListener('input', () => drafts.set(id, p.innerText));
        line = drafts.get(id) ?? line;
      }
      p.textContent = line;
      section.append(p);
    });
    article.append(section);
  }
}
function turn(step) {
  if (mode === 1 || mode === 2) {
    const day = date.getDate();
    date.setMonth(date.getMonth() + step * (mode === 1 ? 1 : 12) + 1, 0);
    date.setDate(Math.min(day, date.getDate()));
  } else date.setDate(date.getDate() + step);
  render();
}
tabs.forEach((tab, i) => tab.onclick = () => { mode = i; render(); });
document.querySelector('#prev').onclick = () => turn(-1);
document.querySelector('#next').onclick = () => turn(1);
render();
