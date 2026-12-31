'use strict';
(() => {
  const $ = s => document.querySelector(s);
  const article = $('article'), base = '/api/life-diary';
  const labels = {today_keywords:'今日关键词', 完成:'完成的事', 小开心:'小开心', 元宝记录:'元宝记录',
    diet_note:'饮食', 外出就餐:'外出就餐', lesson:'Lesson Learned', 自由记录:'自由记录', exercise_type:'运动类型'};
  const colors = ['#d5e4ed','#dce7d1','#f3dcca','#e5dbf0','#f4e8c7','#f2d9de'];
  const pad = n => String(n).padStart(2,'0');
  const iso = d => [d.getFullYear(),pad(d.getMonth()+1),pad(d.getDate())].join('-');
  const md = d => iso(d).slice(5).replace('-','.');
  const dateOf = key => new Date(key+'T12:00:00');
  const weekday = d => '周'+'日一二三四五六'[d.getDay()];
  const offset = (d,n) => new Date(d.getFullYear(),d.getMonth(),d.getDate()+n,12);
  function shift(d,n) {
    const last = new Date(d.getFullYear(),d.getMonth()+n+1,0,12);
    last.setDate(Math.min(last.getDate(),d.getDate()));
    return last;
  }
  let fiveOffset=0, exerciseView=false, mode='day', current=new Date(), serial=0, dirty=false, saving=false, sports=[], days={}, empty;
  const node = (parent,tag,text,cls) => {
    const el=document.createElement(tag);
    if (text != null) el.textContent=text;
    if (cls) el.className=cls;
    parent.append(el);
    return el;
  };
  function button(parent,text,action,cls) {
    const el=node(parent,'button',text,cls);
    el.type='button';
    el.onclick=action;
    return el;
  }
  function section(parent,title) {
    const el=node(parent,'section');
    node(el,'h2',title);
    return el;
  }
  // 五页只改强调墨色，正文、纸色和运动图例独立。
  const inkKey='riverfold_daybook_ink';
  const inks=[
    ['赭红','#915340','#e3a890'], ['松绿','#426453','#a5ceb5'], ['黛蓝','#425d7c','#aac6e6'],
    ['梅紫','#735475','#d5b4d7'], ['秋茶','#80602e','#dfc18a'], ['青碧','#32686b','#92ccca']
  ];
  function applyInk(name) {
    const selected=inks.find(row=>row[0]===name)||inks[0];
    document.documentElement.style.setProperty('--ink-light',selected[1]);
    document.documentElement.style.setProperty('--ink-dark',selected[2]);
    for (const b of $('#inks').children) b.setAttribute('aria-pressed',String(b.textContent===selected[0]));
  }
  for (const [name,light,dark] of inks) {
    const b=button($('#inks'),name,()=>{
      applyInk(name);
      try { localStorage.setItem(inkKey,name); }
      catch { showToast('墨色仅在本次打开时生效'); }
    });
    b.style.setProperty('--ink-light',light);
    b.style.setProperty('--ink-dark',dark);
  }
  let savedInk;
  try { savedInk=localStorage.getItem(inkKey); } catch { savedInk=null; }
  applyInk(savedInk);
  $('#ink').onclick=()=>{
    const palette=$('#inks');
    palette.hidden=!palette.hidden;
    $('#ink').setAttribute('aria-expanded',String(!palette.hidden));
    if (!palette.hidden) palette.scrollIntoView({block:'nearest'});
  };
  const footer=$('footer'), back=$('#back'), ink=$('#ink');
  function resetFooter() {
    footer.append(ink,back);
    footer.hidden=false;
    back.textContent='返回';
    $('#inks').hidden=true;
    ink.setAttribute('aria-expanded','false');
  }
  const records = key => days[key]?.fields || {};
  const open = key => navigate('day',dateOf(key));
  const showPicker = visible => {
    $('#picker').hidden=!visible;
    $('#date').setAttribute('aria-expanded',String(visible));
    $('.week-number')?.setAttribute('aria-expanded',String(visible));
    $('#jump').value=iso(current);
  };
  function range() {
    const y=current.getFullYear(), m=current.getMonth();
    const monday=offset(current,-((current.getDay()+6)%7));
    if (mode==='week') return [monday,offset(monday,6)];
    if (mode==='month') return [new Date(y,m,1),new Date(y,m+1,0)];
    if (mode==='year') return [new Date(y,0,1),new Date(y,11,31)];
    return [current,current];
  }
  async function navigate(next=mode, d=current) {
    if (saving || !Number.isFinite(d.getTime()) || d.getFullYear()<1004 || d.getFullYear()>9999) return;
    if (dirty && !await aionConfirm('放弃这页还没保存的修改？',{danger:true})) return;
    dirty=false;
    const id=++serial;
    current=d;
    if (next!=='year') exerciseView=false;
    if (next!=='five' || mode!=='five') fiveOffset=0;
    mode=next;
    const [first,last]=range(), y=d.getFullYear();
    $('main').dataset.mode=mode;
    document.querySelectorAll('nav button').forEach(b=>{
      if (b.dataset.mode===mode) b.setAttribute('aria-current','page');
      else b.removeAttribute('aria-current');
    });
    showPicker(false);
    $('header').hidden=mode==='week';
    $('#date').textContent=({day:md(d),month:y+'.'+pad(d.getMonth()+1),year:y,five:md(d)})[mode];
    if (mode==='day') node($('#date'),'small',weekday(d));
    resetFooter();
    article.replaceChildren();
    window.scrollTo(0,0);
    const dates=mode==='five' ? Array.from({length:5},(_,i)=>new Date(y+fiveOffset-i,d.getMonth(),d.getDate(),12))
      .filter(dt=>dt.getMonth()===d.getMonth()) : [first];
    try {
      const results=await Promise.all(dates.map(dt=>api('GET',base+'/pages?view='+mode+'&start='+iso(dt)+'&end='+iso(mode==='five'?dt:last))));
      if (id!==serial) return;
      ({sports,empty}=results[0]);
      days=Object.assign({},...results.map(r=>r.days));
      if (mode==='day') daily();
      if (mode==='week') weekly(first);
      if (mode==='month') monthly();
      if (mode==='year') yearly();
      if (mode==='five') five(dates);
    } catch(err) {
      if (id!==serial) return;
      node(article,'p',err.message);
      button(article,'重试',()=>navigate());
    }
  }
  function daily() {
    const key=iso(current), fields=records(key);
    for (const [name,title] of Object.entries(labels)) {
      const items=fields[name];
      if (!items?.length) continue;
      const box=section(article,title);
      if (['today_keywords','exercise_type','diet_note'].includes(name)) node(box,'p',items.join('　'));
      else items.forEach(item=>node(box,'p',item));
    }
    if (days[key]?.facts?.length) {
      const box=section(article,'管家事务');
      days[key].facts.forEach((item,index)=>{
        const line=node(box,'p',item);
        const links=days[key].originals?.[index] || [];
        links.forEach((url,i)=>{
          const link=node(line,'a',links.length===1?'查看原件':'原件 '+(i+1));
          link.href=url;
        });
      });
    }
    const tools=node(article,'div',null,'status');
    const actions=node(tools,'div',null,'day-actions');
    footer.hidden=true;
    back.textContent='‹';
    back.setAttribute('aria-label','返回');
    actions.append(back);
    button(actions,Object.values(fields).some(v=>v.length)?'编辑日记':(key===iso(new Date())?'写下今天':'写下这一天'),()=>editor(key));
    const panel=node(tools,'div',null,'day-actions');
    panel.id='diary-options';
    panel.hidden=true;
    const more=button(actions,'⋯',()=>{
      panel.hidden=!panel.hidden;
      more.setAttribute('aria-expanded',String(!panel.hidden));
      if (panel.hidden && !$('#inks').hidden) ink.click();
      if (!panel.hidden) panel.scrollIntoView({block:'nearest'});
    });
    more.setAttribute('aria-controls',panel.id);
    more.setAttribute('aria-expanded','false');
    more.setAttribute('aria-label','更多选项');
    panel.append(ink);
    const label=node(panel,'label','自动整理');
    const control=node(label,'span',null,'toggle-switch');
    const status=node(panel,'div');
    const notice=node(tools,'div');
    notice.setAttribute('role','status');
    async function refresh() {
      try {
        const info=await api('GET',base+'?date='+key);
        status.replaceChildren();
        control.replaceChildren();
        const toggle=node(control,'input');
        node(control,'span',null,'toggle-slider');
        toggle.type='checkbox';
        toggle.setAttribute('role','switch');
        toggle.checked=info.enabled;
        toggle.onchange=async()=>{
          toggle.disabled=true;
          try { await api('PUT','/api/capabilities/life_diary',{enabled:toggle.checked}); }
          catch(err) { showToast(err.message); }
          await refresh();
        };
        if (info.enabled) {
          if (info.pending) node(status,'small','待整理 '+info.pending+' 条');
          else if (info.last_run_at) node(status,'small','上次整理 '+new Date(info.last_run_at*1000).toLocaleString());
          const run=button(status,'立即整理',async()=>{
            run.disabled=true;
            try {
              const result=await api('POST',base+'/run',null,{timeoutMs:180000});
              if (!result.ok) showToast('暂无待整理消息');
              if (article.contains(status)) await navigate();
            } catch(err) { showToast(err.message); }
            finally { run.disabled=false; }
          });
        }
        notice.textContent=info.last_error || (info.failed?'有消息未能整理，请查看任务记录':'');
      } catch(err) { label.hidden=true;notice.textContent=err.message; }
    }
    refresh();
  }
  function editor(key) {
    const fields=records(key), revision=days[key]?.revision||empty;
    resetFooter();
    article.replaceChildren();
    const form=node(article,'form'), readers={};
    window.scrollTo(0,0);
    for (const [name,title] of Object.entries(labels)) {
      const label=node(form,'label',title), original=fields[name]||[];
      if (name==='exercise_type') {
        const group=node(form,'div',null,'tools');
        const chosen=[...original];
        for (const sport of new Set([...sports,...original])) {
          const chip=button(group,sport,()=>{
            if (chosen.includes(sport)) chosen.splice(chosen.indexOf(sport),1);
            else chosen.push(sport);
            chip.setAttribute('aria-pressed',String(chosen.includes(sport)));
            dirty=true;
          });
          chip.setAttribute('aria-pressed',String(chosen.includes(sport)));
        }
        readers[name]=()=>chosen;
        continue;
      }
      const input=node(form,'textarea');
      input.id='field-'+name;
      label.htmlFor=input.id;
      const lines=['完成','today_keywords','diet_note'].includes(name);
      input.value=original.join(lines?'\n':'\n\n');
      if (lines) input.placeholder='每行一项';
      const before=input.value;
      readers[name]=()=>input.value===before?original:input.value.split(lines?/\r?\n/:/\r?\n(?:\s*\r?\n)+/).map(x=>x.trim()).filter(Boolean);
    }
    form.oninput=()=>{dirty=true;};
    const notice=node(form,'div',null,'status');
    const tools=node(form,'div',null,'tools');
    button(tools,'取消',()=>navigate());
    const save=button(tools,'保存',async()=>{
      const changes={};
      for (const [name,read] of Object.entries(readers)) {
        const value=read();
        if (JSON.stringify(value)!==JSON.stringify(fields[name]||[])) changes[name]=value;
      }
      if (!Object.keys(changes).length) {dirty=false;return navigate();}
      saving=true;
      form.inert=true;
      try {
        await api('PUT',base+'/pages/'+key,{revision,changes});
        dirty=false;
      } catch(err) {
        notice.textContent=err.message;
        if (err.status===409) {
          const latest=(await api('GET',base+'/pages?start='+key+'&end='+key)).days[key]?.fields||{};
          for (const name of Object.keys(changes)) {
            node(notice,'p','当前'+labels[name]+'：'+(latest[name]||[]).join('；'));
          }
          button(notice,'复制草稿',()=>navigator.clipboard.writeText(Object.entries(changes).map(([k,v])=>labels[k]+'：'+v.join('\n')).join('\n')));
        }
        notice.scrollIntoView({block:'center'});
        return;
      } finally { saving=false;form.inert=false; }
      await navigate();
    });
    form.onsubmit=e=>{e.preventDefault();save.click();};
  }
  function overview(parent,keys,limit=Infinity) {
    for (const [name,title] of Object.entries(labels)) {
      const rows=keys.flatMap(key=>{
        const items=records(key)[name]||[];
        if (items.length && ['today_keywords','exercise_type','diet_note'].includes(name)) return [{key,text:items.join('　')}];
        return items.map(text=>({key,text}));
      });
      if (!rows.length) continue;
      const box=section(parent,title);
      const entries=rows.map(({key,text},i)=>{
        const b=button(box,'',()=>open(key),'entry');
        node(b,'span',md(dateOf(key)));
        b.append(text);
        b.hidden=i>=limit;
        return b;
      });
      if (rows.length>limit) {
        const more=button(box,'展开全部',()=>{
          const hide=!entries[limit].hidden;
          entries.slice(limit).forEach(e=>e.hidden=hide);
          more.textContent=hide?'展开全部':'收起';
        },'more');
      }
    }
    if (!parent.childElementCount) node(parent,'p','还没有记录','empty');
  }
  function weekly(first) {
    const keys=Array.from({length:7},(_,i)=>iso(offset(first,i)));
    const book=node(article,'div',null,'week');
    const cover=node(book,'section',null,'cover');
    const thursday=offset(first,3);
    const year=thursday.getFullYear();
    const week=1+Math.floor((Date.UTC(year,thursday.getMonth(),thursday.getDate())-Date.UTC(year,0,1))/604800000);
    const suffix=week>=11 && week<=13 ? 'th' : ({1:'st',2:'nd',3:'rd'}[week%10]||'th');
    const turn=node(cover,'div',null,'turn');
    button(turn,'‹',()=>navigate('week',offset(current,-7))).setAttribute('aria-label','上一周');
    const number=button(turn,week+suffix,()=>showPicker($('#picker').hidden),'week-number');
    number.setAttribute('aria-label','第'+week+'周，选择日期');
    number.setAttribute('aria-expanded','false');
    button(turn,'›',()=>navigate('week',offset(current,7))).setAttribute('aria-label','下一周');
    node(cover,'div','WEEK','caption');
    node(cover,'div',first.toLocaleString('en-US',{month:'long'}).toUpperCase(),'month-title');
    calendar(cover,first.getMonth(),'cover',first.getFullYear());
    const overviewBox=node(article,'div',null,'week-overview');
    button(cover,'本周概览',()=>overviewBox.scrollIntoView(),'summary-link');
    const keywords=[...new Set(keys.flatMap(k=>records(k).today_keywords||[]))];
    if (keywords.length) node(cover,'p',keywords.join('　'));
    keys.forEach((key,i)=>{
      const d=dateOf(key), box=node(book,'section');
      const heading=button(box,'',()=>open(key),'week-day');
      heading.setAttribute('aria-label',key+' '+weekday(d));
      node(heading,'small',pad(d.getMonth()+1));
      node(heading,'strong',pad(d.getDate()));
      node(heading,'span',['MON','TUE','WED','THU','FRI','SAT','SUN'][i]);
      for (const k of ['today_keywords','diet_note','完成','小开心']) {
        if (records(key)[k]?.length) node(box,'p',records(key)[k].join('　'));
      }
    });
    overview(overviewBox,keys);
  }
  function calendar(parent,m,mini,y=current.getFullYear()) {
    const start=new Date(y,m,1), end=new Date(y,m+1,0);
    const grid=node(parent,'span',null,mini?'cells':'grid');
    if (mini==='cover') {
      grid.className='week-calendar';
      for (const name of 'MTWTFSS') node(grid,'b',name);
    }
    if (!mini) for (const name of '一二三四五六日') node(grid,'span',name);
    const blank=(start.getDay()+6)%7;
    for (let i=0;i<blank;i++) node(grid,'span');
    let total=0;
    for (let day=1;day<=end.getDate();day++) {
      const key=iso(new Date(y,m,day)), data=days[key], fields=records(key);
      if (mini==='cover') {
        node(grid,'span',day,key===iso(current)?'marked':'');
      } else if (!mini) {
        const b=button(grid,day,()=>open(key),key===iso(current)?'selected':'');
        b.setAttribute('aria-label',key);
        for (const item of (fields.today_keywords||[]).slice(0,3)) node(b,'small',item);
        b.title=(fields.today_keywords||[]).join('、');
      } else {
        const cell=node(grid,'span',day);
        cell.title=key;
        if (key===iso(new Date()) && data?.fields) cell.classList.add('now');
        if (data?.period) cell.classList.add('period');
        if (fields.exercise_type?.length) {
          total++;
          cell.classList.add('active');
          cell.style.setProperty('--sport',colors[sports.indexOf(fields.exercise_type[0])]||'#e7e1d9');
        }
      }
    }
    return total;
  }
  function monthly() {
    calendar(article,current.getMonth(),false);
    overview(node(article,'div'),Object.keys(days).sort().reverse(),3);
  }
  function yearly() {
    const tools=node(article,'div',null,'tools'), body=node(article,'div');
    const y=current.getFullYear();
    function display(exercise) {
      exerciseView=exercise;
      body.replaceChildren();
      tools.querySelectorAll('button').forEach((b,i)=>b.setAttribute('aria-pressed',String(!!i===exercise)));
      if (exercise) {
        const annual=node(body,'div',null,'annual');
        for (let i=0;i<12;i++) {
          const b=button(annual,(i+1)+'月',()=>navigate('month',new Date(y,i,1)),'mini');
          const count=node(b,'small');
          const total=calendar(b,i,true);
          if (total) count.textContent='运动 '+total+' 天';
        }
        const legend=node(body,'div',null,'legend');
        sports.forEach((sport,i)=>{
          const n=Object.values(days).filter(d=>d.fields?.exercise_type?.includes(sport)).length;
          if (n) node(legend,'span',sport+' '+n+' 天').style.setProperty('--sport',colors[i]);
        });
        return;
      }
      const index=node(body,'div',null,'index');
      for (let i=1;i<=12;i++) {
        const details=node(body,'details');
        node(details,'summary',i+'月');
        const keys=Object.keys(days).filter(k=>k.slice(5,7)===pad(i)).sort();
        details.ontoggle=()=>{
          if (details.open && !details.querySelector('div')) overview(node(details,'div'),keys);
        };
        button(index,i+'月',()=>{ details.open=true;details.scrollIntoView(); });
      }
    }
    button(tools,'年概览',()=>display(false));
    button(tools,'运动日历',()=>display(true));
    display(exerciseView);
  }
  function five(dates) {
    const y=current.getFullYear()+fiveOffset,tools=node(article,'div',null,'tools');
    const move=n=>{
      if (y+n<1004 || y+n>9999) return;
      fiveOffset+=n;
      navigate();
    };
    button(tools,'往前五年',()=>move(-5));
    node(tools,'span',(y-4)+' – '+y);
    button(tools,'往后五年',()=>move(5));
    for (const d of dates) {
      const key=iso(d), box=node(article,'section');
      button(node(box,'h2'),d.getFullYear()+'年　'+weekday(d),()=>open(key));
      for (const [name,title] of Object.entries(labels)) {
        if (records(key)[name]?.length) node(box,'p',title+'　'+records(key)[name].join('；'));
      }
      if (box.childElementCount===1) node(box,'p','没有记录','empty');
    }
  }
  document.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>navigate(b.dataset.mode));
  $('#date').onclick=()=>showPicker($('#picker').hidden);
  $('#today').onclick=()=>navigate('day',new Date());
  $('#jump').onchange=e=>{fiveOffset=0;navigate(mode,dateOf(e.target.value));};
  for (const step of [-1,1]) $(step<0?'#prev':'#next').onclick=()=>navigate(mode,
    mode==='month'||mode==='year'?shift(current,step*(mode==='year'?12:1)):offset(current,step*(mode==='week'?7:1)));
  $('#back').onclick=async()=>{if (!saving && (!dirty || await aionConfirm('放弃当前修改？',{danger:true}))) navigateSubPageBack();};
  window.addEventListener('beforeunload',e=>{if (dirty) {e.preventDefault();e.returnValue=true;}});
  navigate();
})();
