// Lumi 的记忆星云星空页：数据由小家从书稿实时换算（/api/memory-nebula/sky.json），每颗星可跳到书卷里对应的那一篇。原版演示仍是 index.html。
import {createMemorySky} from '../src/index.js';
import '../demo/demo.css';

const host = document.querySelector('#sky');
const fail = text => { host.textContent = text; host.style.cssText = 'color:#ccc;padding:2rem;font:14px sans-serif'; };

try {
  const SKY_URL = import.meta.env.VITE_SKY_URL || '/data/sky.json'; // 小家里是只读接口，开发时是 vite 的 /data
  const res = await fetch(SKY_URL + '?t=' + Date.now(), {cache: 'no-store'});
  if (!res.ok) throw new Error('HTTP ' + res.status);
  const raw = await res.json();
  const nodes = Array.isArray(raw.nodes) ? raw.nodes : [];
  const ids = new Set(nodes.map(n => n.id));
  const pairs = list => (Array.isArray(list) ? list : []).filter(p => Array.isArray(p) && ids.has(p[0]) && ids.has(p[1]));
  const families = (Array.isArray(raw.families) ? raw.families : [])
    .map(f => ({...f, members: (f.members || []).filter(id => ids.has(id))}))
    .filter(f => f.members.length);
  const BOOK = import.meta.env.VITE_BOOK_URL || '';
  const sky = createMemorySky(host, {
    data: {nodes, links: pairs(raw.links), softlinks: pairs(raw.softlinks), families}, title: 'Lumi 的记忆星云',
    backLink: BOOK ? {href: BOOK, label: '‹ 书卷'} : null,
    readLink: node => BOOK && node.chapter_id ? {href: BOOK + '?chapter=' + encodeURIComponent(node.chapter_id), label: '去书卷'} : null,
  });
  const wanted = new URLSearchParams(location.search).get('star');
  if (wanted && ids.has(wanted)) setTimeout(() => sky.focus(wanted), 600);
} catch (e) {
  fail('读不到星云数据：' + e.message);
}
