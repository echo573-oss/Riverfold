const {test}=require('node:test');
const assert=require('node:assert/strict');
const path=require('node:path');
const {loadPlaywright,STATIC}=require('../scripts/device-visual/chat-fixtures');

test('折页：只有点选可读项才记已读，折叠时保留阅读位置、草稿和权限', async () => {
  const browser=await loadPlaywright().chromium.launch({channel:'chrome'});
  try {
    const page=await browser.newPage({viewport:{width:698,height:751}});
    page.setDefaultTimeout(5000);
    const errors=[], opens=[];
    const entry={owner_id:'aion',id:'winter',day_key:'2026-12-28',created_at:1798440000,
      title:'初雪',mood:'平静',status:'diary',can_read:true,access_state:'diary_open',opened_by_me:false};
    const items=[entry,
      {...entry,id:'secret',can_read:false,can_unlock:true,access_state:'locked_invited',passphrase_hint:'提示'},
      {...entry,id:'sealed:aion:2026-12-28:1',can_read:false,access_state:'sealed',day_seq:1}];
    page.on('pageerror',error=>errors.push(error.message));
    await page.routeWebSocket('**/ws',()=>{});
    await page.route('**/*',route=>{
      const url=new URL(route.request().url());
      const p=url.pathname;
      if(p==='/rooms')return route.fulfill({path:path.join(STATIC,'rooms.html')});
      if(p.startsWith('/static/'))return route.fulfill({path:path.join(STATIC,p.slice(8))});
      if(p==='/api/rooms/overview')return route.fulfill({json:{rooms:[{owner_id:'aion'},{owner_id:'user'}]}});
      if(p==='/api/rooms/aion/notes')return route.fulfill({json:{items}});
      if(p==='/api/rooms/user/notes')return route.fulfill({json:{items:[]}});
      if(p.endsWith('/thought-cards'))return route.fulfill({json:{cards:[{id:'t',content:p.includes('/connor/')?'Lumi 的想法':'岚的想法'}]}});
      if(p.endsWith('/recent-thoughts'))return route.fulfill({json:{items:[{id:'r',status:'active',content:'窗边的想法。'.repeat(30)}]}});
      if(p.includes('/notes/')){
        opens.push([p,url.search]);
        return route.fulfill({json:{...entry,content:'窗外下雪了。\n\n'.repeat(90),can_comment:true,comments:Array.from({length:32},(_,i)=>({id:String(i),author_id:'aion',content:'雪天的留言。'.repeat(12)}))}});
      }
      return route.fulfill({json:{items:[],cards:[]}});
    });
    await page.goto('http://localhost/rooms?room=aion');
    const rows=page.locator('.entry');
    await rows.nth(1).click();
    await page.waitForSelector('.letter');
    assert.ok(await page.locator('.letter button').evaluate(el=>getComputedStyle(el).backgroundImage.includes('brush.webp')));
    await rows.nth(2).click();
    await page.waitForSelector('.door');
    assert.equal(await page.locator('.door').innerText().then(t=>t.includes('初雪')),false);
    assert.deepEqual(opens,[]);
    await rows.first().click();
    await page.waitForSelector('.detail-content');
    // 内屏两栏同一条下边界，滚到最末也不能占用溪流和系统手势区。
    const bounds=await page.evaluate(()=>{
      const reader=document.getElementById('detailBody');
      reader.scrollTop=reader.scrollHeight;
      const index=document.querySelector('.rooms-page').getBoundingClientRect();
      const bottom=reader.getBoundingClientRect().bottom;
      const send=document.querySelector('#commentForm button').getBoundingClientRect().bottom;
      reader.scrollTop=0;
      return {bottom,send,indexBottom:index.bottom,height:innerHeight};
    });
    assert.ok(bounds.bottom<=bounds.height*0.88);
    assert.ok(Math.abs(bounds.indexBottom-bounds.bottom)<1);
    assert.ok(bounds.send<=bounds.bottom);
    assert.equal(await page.locator('#notesFeed [data-tts-id],#notesFeed .jump').count(),0);
    assert.equal(await page.locator('#detailBody .note-mood').innerText(),'平静');
    assert.ok(await page.locator('#detailBody .note-mood').isVisible());
    assert.ok(await page.locator('#detailBody [data-tts-id]').isVisible());
    await page.evaluate(()=>document.fonts.ready);
    assert.ok(await page.evaluate(()=>[...document.fonts].some(f=>f.family==='Zhuque' && f.status==='loaded')));
    const more=page.locator('.note-more summary');
    assert.equal(await page.locator('.detail-meta-bar').isVisible(),false);
    await more.click();
    assert.ok(await page.locator('.detail-meta-bar').isVisible());
    await more.click();
    await page.locator('#commentInput').fill('还没写完');
    await page.locator('#commentInput').blur();
    for (const width of [698,343,1080]) {
      await page.setViewportSize({width,height:760});
      const recent=page.locator(width<650?'[data-panel="recent"]':'#recentThoughtsBtn');
      const long=page.locator(width<650?'[data-panel="long"]':'#longThoughtsBtn');
      await recent.click();
      await page.waitForSelector('.thought-item');
      if(width>=650){
        const drawer=await page.locator('#thoughtsDrawer').boundingBox();
        const directory=await page.locator('.rooms-page').boundingBox();
        assert.ok(drawer.x>=directory.x+directory.width-1);
        assert.ok((await page.locator('#detailBody').boundingBox()).y>=drawer.y+drawer.height);
      }
      await page.locator('#closeThoughtsBtn').click();
      await long.click();
      await page.waitForSelector('.thought-card-body');
      assert.equal(await page.locator('.thought-card-body').textContent(),'岚的想法');
      await page.locator('[data-thought-actor="connor"]').click();
      await page.waitForFunction(()=>document.querySelector('.thought-card-body')?.textContent==='Lumi 的想法');
      await page.locator('#closeThoughtsBtn').click();
      assert.equal(await page.locator('#commentInput').inputValue(),'还没写完');
      assert.equal(opens.length,1);
    }
    await page.locator('#detailBody').evaluate(el=>el.scrollTop=350);
    for(const [width,height] of [[343,764],[698,751],[1080,1785]]){
      await page.setViewportSize({width,height});
      assert.equal(await page.locator('#commentInput').inputValue(),'还没写完');
      assert.ok(await page.locator('#detailBody').evaluate(el=>el.scrollTop>0 && el.scrollWidth<=el.clientWidth));
      assert.equal(await page.locator('#detailEditBtn').count(),0);
    }
    // 等待浏览器完成布局与滚动事件派发，再模拟下一次折叠。
    const painted=()=>page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve()))));
    await page.locator('#commentInput').blur();
    await painted();
    const fifth=page.locator('.comment-item').nth(4);
    await fifth.evaluate(el=>el.scrollIntoView({block:'start'}));
    const aligned=()=>page.waitForFunction(()=>{
      const item=document.querySelectorAll('.comment-item')[4];
      return Math.abs(item.getBoundingClientRect().top-document.querySelector('#detailBody').getBoundingClientRect().top)<3;
    });
    await aligned(); await painted();
    for(const [width,height] of [[343,764],[698,751]]){
      await page.setViewportSize({width,height});
      await aligned(); await painted();
    }
    await page.locator('[data-room="user"]').click();
    await page.waitForSelector('.rooms-empty');
    assert.equal(await page.locator('#detailBody').innerText(),'');
    assert.deepEqual(opens,[['/api/rooms/aion/notes/winter','?mark_opened=true']]);
    assert.deepEqual(errors,[]);
  } finally {
    await browser.close();
  }
});
