// Run at the local preview origin with playwright-cli run-code --filename=...
// Replay the Unicode key events used by MacOSTextInjector (virtual key 0/KeyA).
// Sample every rendered frame so a down-and-back jump cannot pass unnoticed.
async page => {
  const location = new URL(page.url());
  const origin = location.origin;
  const startPath = location.hostname === '127.0.0.1' || location.hostname === 'localhost' ? '/' : '/ui/index.html';
  const checks = [];
  const assert = (ok, message) => { if (!ok) throw new Error(message); checks.push(message); };
  for (const viewport of [{width:1512,height:900}, {width:390,height:844}]) {
    const context = await page.context().browser().newContext({viewport});
    const tab = await context.newPage();
    const entries = Array.from({length:55}, (_,i)=>({id:i+1,ts:new Date().toISOString(),raw:'Existing words',clean:'Existing words.',level:'light',words:2}));
    await tab.route('**/status',r=>r.fulfill({json:{account_mode:true,account_expires_at:Date.now()/1000+86400,status:'idle',hotkey:'ctrl_l',cleanup_level:'light',live_sessions:[]}}));
    await tab.route('**/stats',r=>r.fulfill({json:{total_words:110,avg_wpm:120,active_days:1}}));
    await tab.route('**/events',r=>r.fulfill({contentType:'text/event-stream',body:': heartbeat\n\n'}));
    await tab.route('**/history?*',r=>r.fulfill({json:entries}));
    await tab.route('**/history',r=>r.fulfill({json:entries}));
    await tab.route('**/recordings',r=>r.fulfill({json:[]}));
    const cdp = await context.newCDPSession(tab);
    async function unicodeKey(key) {
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key,code:'KeyA',windowsVirtualKeyCode:65,nativeVirtualKeyCode:0,text:key,unmodifiedText:key});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key,code:'KeyA',windowsVirtualKeyCode:65,nativeVirtualKeyCode:0});
    }
    try {
      await tab.goto(origin+startPath);
      await tab.waitForFunction(()=>document.querySelectorAll('#home-feed .entry-card').length===30);
      await tab.locator('#live-transcript').click();
      await tab.evaluate(()=>{
        window.scrollFrames=[];window.sampleScroll=true;
        const sample=()=>{
          if(!window.sampleScroll)return;
          window.scrollFrames.push(Math.max(window.scrollY,document.querySelector('#page-home').scrollTop,document.querySelector('.main').scrollTop));
          requestAnimationFrame(sample);
        };sample();
      });
      for (const key of 'A sentence spoken while viewing the Hush dashboard. '.repeat(3)) await unicodeKey(key);
      entries.unshift({id:900,ts:new Date().toISOString(),raw:'A new dictation',clean:'A new dictation.',level:'light',words:3});
      await tab.locator('.nav-item[data-page="home"]').click();
      await tab.waitForFunction(()=>document.querySelector('#home-feed .entry-clean').textContent==='A new dictation.');
      await tab.waitForTimeout(400);
      const max = await tab.evaluate(()=>{window.sampleScroll=false;return Math.max(...window.scrollFrames)});
      assert(max===0,`No intermediate scroll during dictation/history refresh at ${viewport.width}px (max ${max}px)`);
      await tab.locator('.nav-item[data-page="history"]').click();
      await tab.locator('#page-history .page-title').click();
      await tab.evaluate(()=>{
        window.scrollFrames=[];window.sampleScroll=true;
        const sample=()=>{
          if(!window.sampleScroll)return;
          window.scrollFrames.push(Math.max(window.scrollY,document.querySelector('#page-history').scrollTop));
          requestAnimationFrame(sample);
        };sample();
      });
      for(let i=0;i<8;i++) await unicodeKey(' ');
      await tab.waitForTimeout(400);
      const historyMax=await tab.evaluate(()=>{window.sampleScroll=false;return Math.max(...window.scrollFrames)});
      assert(historyMax===0,`History stays at the top during dictated output at ${viewport.width}px (max ${historyMax}px)`);
      const search=tab.locator('#search-input');await search.fill('hello');
      await unicodeKey(' ');await tab.keyboard.type('world');
      assert(await search.inputValue()==='hello world',`Dictated spaces still work in text fields at ${viewport.width}px`);
      await tab.locator('.nav-item[data-page="home"]').click();
      await tab.locator('#live-transcript').click();await tab.keyboard.press('Space');await tab.waitForTimeout(400);
      assert(await tab.evaluate(()=>Math.max(scrollY,document.querySelector('#page-home').scrollTop))>0,`Physical Space still scrolls normally at ${viewport.width}px`);
    } finally { await context.close(); }
  }
  return {passed:checks.length,checks};
}
