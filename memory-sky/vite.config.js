import {defineConfig} from 'vite';
// mode=pages：GitHub Pages；mode=home：构建进小家（aion-chat/memory_nebula/static），见 aion-chat/docs/narrative-books.md
export default defineConfig(({mode})=>{
  if (mode==='home') return {
    base:'/memory-nebula-assets/',
    // 小家里的数据接口与书卷入口写在这里，构建不依赖本机未入库的 .env 文件。
    define:{
      'import.meta.env.VITE_SKY_URL':JSON.stringify('/api/memory-nebula/sky.json'),
      'import.meta.env.VITE_BOOK_URL':JSON.stringify('/memory-nebula'),
    },
    build:{outDir:'../aion-chat/memory_nebula/static', emptyOutDir:true, rollupOptions:{input:'sky.html'}},
  };
  return {base:mode==='pages'?'/memory-sky/':'/'};
});
