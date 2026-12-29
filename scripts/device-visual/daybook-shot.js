// 先启动同目录 daybook-fixture.py，只操作隔离样本。
const {loadPlaywright}=require('./chat-fixtures');
const assert=require('node:assert/strict');
const path=require('node:path');
const out=process.argv[2];
const url='http://127.0.0.1:18746';
(async()=>{
  const browser=await loadPlaywright().chromium.launch({channel:'msedge'});
  try {
    for (const [name,width,height,dpr] of [['phone',343,764,3.25],['fold',698,751,1],['desktop',1280,664,1.5]]) {
      for (const theme of ['light','dark']) {
        const page=await browser.newPage({viewport:{width,height},deviceScaleFactor:dpr,
          ...(name!=='desktop'?{userAgent:'AionChatApp',isMobile:true}:{})});
        page.setDefaultTimeout(6500);
        const errors=[];
        page.on('pageerror',e=>errors.push(e.message));
        await page.addInitScript(t=>{if (window===top) localStorage.setItem('aion_chat_theme',t);},theme);
        await page.goto(url+'/static/journal.html');
        await page.click('#go-daybook');
        await page.waitForSelector('.status .toggle-slider');
        const shot=async label=>{
          await page.evaluate(()=>document.fonts.ready);
          assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),width);
          await page.screenshot({path:path.join(out,name+'-'+theme+'-'+label+'.png'),scale:'css'});
        };
        assert.equal(await page.locator('nav button').count(),5);
        assert.match(await page.evaluate(()=>getComputedStyle(document.body,'::before').backgroundImage),/daybook-paper/);
        assert.equal(await page.locator('html').getAttribute('data-theme'),theme);
        assert.equal(await page.evaluate(()=>getComputedStyle(document.body).getPropertyValue('--aion-safe-bg').trim()),
          theme==='dark'?'#1a1816':'#f6f4ef');
        if (name==='phone') assert.ok((await page.locator('nav').boundingBox()).y>=39);
        const gap=selector=>page.evaluate(s=>{
          const item=document.querySelector(s).getBoundingClientRect();
          return item.top+item.height/2-document.querySelector('header').getBoundingClientRect().bottom;
        },selector);
        const dayGap=await gap('article h2');
        await shot('day');
        if (name==='phone' && theme==='light') await page.screenshot({path:path.join(out,'print.png')});
        const click=text=>page.getByText(text,{exact:true}).first().click();
        const control=page.getByRole('switch',{name:'自动整理'});
        const slider=page.locator('.day-actions .toggle-slider');
        assert.equal((await slider.boundingBox()).height,26);
        assert.ok((await page.locator('.day-actions label').boundingBox()).height>=44);
        assert.equal(await control.evaluate(e=>getComputedStyle(e).opacity),'0');
        await page.evaluate(()=>window.scrollTo(0,document.body.scrollHeight));
        await shot('controls');
        const inkColors=()=>page.evaluate(()=>['article h2','article p'].map(s=>getComputedStyle(document.querySelector(s)).color));
        const original=await inkColors();
        await click('墨色');
        await click('松绿');
        const chosen=await inkColors();
        assert.notEqual(chosen[0],original[0]);
        assert.equal(chosen[1],original[1]);
        await shot('ink');
        await page.reload();
        await page.waitForSelector('.status .toggle-slider');
        assert.deepEqual(await inkColors(),chosen);
        await click('墨色');
        await click('赭红');
        assert.deepEqual(await inkColors(),original);
        await click('墨色');
        if (name==='phone' && theme==='light') {
          const initial=await control.isChecked();
          for (const enabled of [!initial,initial]) {
            await slider.click();
            await page.waitForFunction(v=>{
              const el=document.querySelector('.day-actions input');
              return el && !el.disabled && el.checked===v;
            },enabled);
            assert.equal(await page.getByText('立即整理',{exact:true}).isVisible(),enabled);
          }
        }
        await click('编辑日记');
        await shot('edit');
        await page.fill('#field-lesson','记得给花浇水。');
        await click('保存');
        await page.waitForSelector('.status .toggle-slider');
        assert.ok((await page.locator('article').innerText()).includes('记得给花浇水。'));
        await click('周');
        await page.waitForSelector('.week');
        assert.equal(await page.locator('.week section').count(),8);
        const shape=await page.locator('.week').evaluate(book=>{
          const style=n=>getComputedStyle(book.children[n]);
          return [getComputedStyle(book).gridTemplateColumns.split(' ').length,
            style(1).borderLeftWidth, style(4).borderTopWidth, style(0).borderLeftWidth,
            book.querySelectorAll('.week-day').length,book.querySelectorAll('.week-calendar b').length];
        });
        assert.deepEqual(shape,[width>=600?4:2,'1px','1px','0px',7,7]);
        assert.deepEqual(await page.locator('.week-day span').allTextContents(),['MON','TUE','WED','THU','FRI','SAT','SUN']);
        assert.ok(await page.locator('header').isHidden());
        await page.click('.week-number');
        assert.ok(await page.locator('#jump').isVisible());
        await page.click('.week-number');
        const number=await page.locator('.turn .week-number').innerText();
        await page.getByLabel('上一周').click();
        await page.waitForSelector('.turn .week-number');
        assert.notEqual(await page.locator('.turn .week-number').innerText(),number);
        await page.getByLabel('下一周').click();
        await page.waitForSelector('.turn .week-number');
        assert.equal(await page.locator('.turn .week-number').innerText(),number);
        await shot('week');
        await click('月');
        await page.waitForSelector('.grid');
        assert.ok(Math.abs(await gap('.grid>span')-dayGap)<1);
        await shot('month');
        await click('展开全部');
        await click('收起');
        await click('年');
        await page.waitForSelector('details');
        assert.equal(await page.locator('details').count(),12);
        assert.ok(Math.abs(await gap('article>.tools')-dayGap)<1);
        await click('运动日历');
        assert.equal(await page.locator('.mini').count(),12);
        assert.equal(await page.locator('.now.period.active').count(),1);
        const today=page.locator('.now.period.active');
        const ink=await today.evaluate(e=>[getComputedStyle(e).color,getComputedStyle(e).backgroundColor,getComputedStyle(e).boxShadow]);
        assert.equal(ink[0],'rgb(72, 63, 55)');
        assert.equal(ink[1],'rgb(213, 228, 237)');
        assert.match(ink[2],/197, 74, 81/);
        const legend=await page.locator('.legend span').allTextContents();
        assert.ok(legend[0].startsWith('普拉提 ') && legend[1].startsWith('瑜伽 '));
        assert.equal(legend.reduce((n,item)=>n+Number(item.split(' ')[1]),0),2*await page.locator('.cells .active').count());
        await shot('sport');
        await page.click('#prev');
        await page.waitForSelector('.annual');
        await page.click('#next');
        await page.waitForSelector('.annual');
        await click('5年');
        await page.waitForSelector('section');
        assert.ok(Math.abs(await gap('article>.tools')-dayGap)<1);
        assert.ok(await page.evaluate(()=>document.querySelector('article section').getBoundingClientRect().top
          -document.querySelector('article>.tools').getBoundingClientRect().bottom<1));
        await shot('five');
        await click('往前五年');
        await page.waitForSelector('section');
        await click('日');
        await page.waitForSelector('.status .toggle-slider');
        await page.click('#date');
        await click('今天');
        await page.waitForSelector('.status .toggle-slider');
        assert.deepEqual(errors,[]);
        await page.close();
        console.log(name,theme,'OK');
      }
    }
  } finally {await browser.close();}
})();
