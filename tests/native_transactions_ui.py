import csv
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from playwright.sync_api import sync_playwright, expect


def run(binary, out):
    out.mkdir(parents=True,exist_ok=True)
    records, scroll_checks, fixtures, overlap_checks = [], [], [], []
    scans = {}
    scanner = None
    if os.environ.get('UISHOT_ENGINE'):
        spec=importlib.util.spec_from_file_location('uishot_engine',os.environ['UISHOT_ENGINE'])
        scanner=importlib.util.module_from_spec(spec); spec.loader.exec_module(scanner)
    with tempfile.TemporaryDirectory(prefix='transaction-ui-') as tmp, sync_playwright() as pw:
        for kind in [pw.chromium,pw.webkit]:
            browser=kind.launch(**({'args':['--disable-lcd-text']} if kind.name=='chromium' else {}))
            try:
                for width,height in [(390,844),(440,956),(1280,900)]:
                    for theme in ['light','dark']:
                        prefix=f'{kind.name}-{width}-{theme}'
                        root=Path(tmp)/prefix
                        root.mkdir()
                        env={k:v for k,v in os.environ.items() if not k.startswith('MONEYHUB_')}
                        env.update(MONEYHUB_DATA_DIR=str(root/'hub'),MONEYHUB_BANK_DB=str(root/'bank.sqlite'),MONEYHUB_NO_AUTH='1',MONEYHUB_TODAY='2030-06-15',MONEYHUB_NOTIFIER='none',MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1]/'moneyhub_oss/static'))
                        subprocess.run([str(binary),'fixture',env['MONEYHUB_BANK_DB'],'--as-of','2030-06-15'],env=env,check=True,stdout=subprocess.DEVNULL)
                        with socket.socket() as sock:
                            sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
                        base=f'http://127.0.0.1:{port}'
                        def api(path, body=None):
                            req=urllib.request.Request(base+path,data=json.dumps(body).encode() if body is not None else None,method='PATCH' if body is not None else 'GET',headers={'Content-Type':'application/json','Origin':base})
                            with urllib.request.urlopen(req) as response: return json.load(response)
                        with (out/f'{prefix}-server.log').open('w') as log:
                            proc=subprocess.Popen([str(binary),'serve','--bind','127.0.0.1','--port',str(port)],env=env,stdout=log,stderr=log)
                        ctx=None
                        try:
                            for _ in range(100):
                                try:
                                    items=api('/api/transactions')['items']; break
                                except OSError: time.sleep(.1)
                            target=next(t for t in items if t['spend'] and not t['split_of'] and not t['pending'])
                            tid,amount=target['id'],target['amount_cents']
                            pending=next(t for t in items if t['pending'] and not t['split_of'])
                            initial=api('/api/transactions/'+tid)
                            assert initial['tags']==[] and not initial['note']
                            assert initial['recurring'] and initial['recurring']['series_key']
                            fixtures.append(dict(engine=kind.name,width=width,theme=theme,isolated=True,initial_tags=[],initial_note=initial['note']))
                            ctx=browser.new_context(viewport=dict(width=width,height=height),device_scale_factor=3,color_scheme=theme,service_workers='block',accept_downloads=True)
                            ctx.add_init_script(f"localStorage.setItem('mh-theme',JSON.stringify('{theme}'))")
                            page=ctx.new_page()
                            errors,network=[],[]
                            current={'state':'startup'}
                            page.on('pageerror',lambda error: errors.append(str(error)))
                            page.on('requestfailed',lambda request: network.append(dict(url=request.url,error=request.failure,**current)))
                            def shot(state):
                                current['state']=state
                                page.wait_for_timeout(300)
                                # Measure a settled sheet: wait for finite animations (open, slide) to end.
                                page.wait_for_function("() => document.getAnimations().every((a) => a.playState !== 'running' || a.effect.getComputedTiming().endTime === Infinity)")
                                # WebKit calls an animation finished before it paints the last frame. Until then the sheet is still a few pixels
                                # low and a 56px row reads 55.99994, so wait for two frames.
                                page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
                                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'),state
                                assert prefix not in page.locator('body').inner_text()
                                if page.locator('#split-form').count(): assert page.locator('[data-split-add]').bounding_box()['height']<=64
                                active=page.locator('#layer-root .sheet') if page.locator('#layer-root').count() else page.locator('#sheet-root .sheet')
                                geometry=None
                                if active.count():
                                    assert not page.locator('#toast').evaluate('el=>el.classList.contains("show")'),state
                                    conflicts=active.evaluate('''el=>{const visible=x=>x.getClientRects().length&&getComputedStyle(x).visibility!=='hidden';const notices=[...el.querySelectorAll('.sheet-notice,[data-form-error]:not([hidden])')].filter(visible),controls=[...el.querySelectorAll('input,textarea,button,.txn-facts')].filter(visible);return notices.flatMap(n=>{const a=n.getBoundingClientRect();return controls.filter(c=>!n.contains(c)).filter(c=>{const b=c.getBoundingClientRect();return Math.min(a.right,b.right)-Math.max(a.left,b.left)>1&&Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1}).map(c=>c.id||c.getAttribute('data-act')||c.tagName)})}''')
                                    assert not conflicts,(state,conflicts)
                                    overlap_checks.append(dict(engine=kind.name,width=width,theme=theme,state=state,conflicts=conflicts))
                                    geometry=active.evaluate('''el=>{const box=x=>{const b=x.getBoundingClientRect();return {left:b.left,top:b.top,width:b.width,height:b.height}};return {...box(el),radius:getComputedStyle(el).borderTopLeftRadius,header:el.querySelector('.sheet-head')?box(el.querySelector('.sheet-head')):null,footer:[...el.querySelectorAll('.tag-footer button')].map(box),rows:[...el.querySelectorAll('.tag-option,.txn-actions .tbtn')].map(box)}}''')
                                    if active.evaluate('el=>el.classList.contains("tag-sheet")'):
                                        assert geometry['radius']=='20px' and geometry['header']['height']>=48  # sheets use --r-sheet
                                        assert all(r['height']>=56 for r in geometry['rows'])
                                        assert abs(geometry['footer'][0]['left']-geometry['left']-24)<=1
                                        assert geometry['footer'][0]['top']+geometry['footer'][0]['height']<=height-16
                                file=out/f'{prefix}-{state}.png'
                                page.screenshot(path=str(file),full_page=False)
                                records.append(dict(engine=kind.name,width=width,theme=theme,state=state,file=file.name,sha256=hashlib.sha256(file.read_bytes()).hexdigest(),geometry=geometry))
                                if scanner:
                                    scan=page.evaluate(scanner._scanner_js())
                                    scan.update(_vp=f'{width}x{height}-{theme}-{kind.name}',_state=state,_viewport_png=str(file),_crops={})
                                    scans[file.name]=scan
                                if state in ['filtered','empty']:
                                    scroll=page.locator('.chips').evaluate('''el=>{const old=el.scrollLeft;el.scrollLeft=el.scrollWidth;const last=el.lastElementChild,r=last.getBoundingClientRect(),c=el.getBoundingClientRect(),hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);const result={max:el.scrollWidth-el.clientWidth,lastRight:r.right,containerRight:c.right,reachable:hit===last||last.contains(hit)};el.scrollLeft=old;return result}''')
                                    assert scroll['reachable'] and scroll['lastRight']<=scroll['containerRight']+1
                                    scroll_checks.append(dict(engine=kind.name,width=width,theme=theme,state=state,**scroll))
                            def detail(ident=tid):
                                page.wait_for_load_state('networkidle')
                                page.goto(base+'/#/transactions',wait_until='networkidle')
                                page.reload(wait_until='networkidle')
                                page.locator(f'.tx[data-id="{ident}"]').click()
                                expect(page.locator('.txn-actions [data-act="t-tags"]')).to_be_visible()
                            def close():
                                page.locator('#layer-root .close' if page.locator('#layer-root').count() else '#sheet-root .close').click()
                            def undo():
                                with page.expect_response(lambda r:r.url==base+'/api/transactions/'+tid and r.request.method=='GET') as response:
                                    page.locator('.sheet-notice [data-act="undo"]').click()
                                assert response.value.json()['id']==tid
                                page.wait_for_load_state('networkidle')
                            def tags(): page.locator('.txn-actions [data-act="t-tags"]').click()
                            def split(mode):
                                page.locator('[data-act="t-split"]').click()
                                expect(page.locator('.split-choice')).to_be_visible()
                                page.locator(f'[data-split-choice="{mode}"]').click()
                                expect(page.locator('#split-form')).to_be_visible()
                            page.goto(base+'/#/transactions?txn='+pending['id'],wait_until='networkidle')
                            expect(page.locator('.pending-pill')).to_be_visible()
                            assert page.evaluate('document.activeElement.classList.contains("sheet")')
                            shot('pending-detail')
                            split('amount'); expect(page.locator('.pending-notice')).to_be_visible(); shot('pending-split')
                            close(); detail(); shot('detail')
                            page.locator('.txn-facts').scroll_into_view_if_needed(); shot('detail-facts'); detail()
                            recurring_before=page.locator('[data-act="t-recurring"] .txn-value').text_content()
                            page.locator('[data-act="t-recurring"]').click(); shot('recurring')
                            page.locator('[data-target="series"][data-action="not_bill"]').click()
                            expect(page.locator('[data-act="t-recurring"]')).to_contain_text('Not a bill'); shot('recurring-saved')
                            undo(); expect(page.locator('[data-act="t-recurring"] .txn-value')).to_have_text(recurring_before)
                            page.locator('[data-act="t-ignore"]').click(); shot('ignore')
                            page.locator('[data-ignore="ignore"]').click()
                            expect(page.locator('[data-act="t-ignore"]')).to_contain_text('Ignored'); shot('ignored')
                            assert api('/api/transactions/'+tid)['spend'] is False
                            undo(); expect(page.locator('[data-act="t-ignore"]')).to_contain_text("Don't ignore")
                            page.locator('[data-act="t-pick"]').click(); shot('category'); close()
                            category_before=page.locator('.txn-hero .cat-line .chip').text_content()
                            page.locator('[data-act="t-pick"]').click()
                            if page.locator('#scope-this').count(): page.locator('#scope-this').check()
                            page.locator('#sheet-root .cs-row.tree[data-cat="groceries"]').click()
                            expect(page.locator('.txn-hero .chip')).to_contain_text('Groceries'); shot('category-saved')
                            undo(); expect(page.locator('.txn-hero .chip')).to_have_text(category_before)
                            page.locator('[data-act="t-rename"]').click()
                            expect(page.locator('#rename-form input')).to_be_visible()
                            expect(page.locator('.sheet-notice')).to_have_count(0); shot('rename')
                            page.locator('#rename-form input').fill('Cedar Market')
                            page.locator('#rename-form button[type=submit]').click()
                            expect(page.locator('.txn-hero h2')).to_have_text('Cedar Market')
                            detail(); expect(page.locator('.txn-hero h2')).to_have_text('Cedar Market')
                            tags(); expect(page.locator('#tag-options .tag-option')).to_have_count(0)
                            expect(page.locator('#tag-new')).to_be_visible(); shot('tags-empty')
                            page.locator('#tag-new').click(); page.locator('#tag-name').fill('Household')
                            assert page.locator('#tag-create-form button').bounding_box()['height']<=64
                            shot('tags-create')
                            page.locator('#tag-create-form button').click()
                            expect(page.get_by_label('Household',exact=True)).to_be_checked(); expect(page.get_by_label('Household',exact=True)).to_be_focused(); shot('tags-staged')
                            close(); expect(page.locator('.txn-actions [data-act="t-tags"]')).to_be_focused()
                            assert api('/api/transactions/'+tid)['tags']==[]
                            other=next(t for t in items if t['id']!=tid and not t['split_of'] and not t['pending'])
                            api('/api/transactions/'+other['id'],{'tags':['Travel','Annual','Personal']})
                            tags()
                            for name in ['Household','Shared','Tax documents']:
                                page.locator('#tag-search').fill(name); page.locator('#tag-create').click(); expect(page.get_by_label(name,exact=True)).to_be_focused()
                            page.locator('#tag-apply').click()
                            expect(page.locator('.txn-tags')).to_contain_text('+1')
                            expect(page.locator('.txn-tags .txn-tag')).to_have_count(3)
                            assert page.locator('.txn-tags').bounding_box()['height']<=44
                            detail(); tags(); expect(page.locator('#tag-options input:checked')).to_have_count(3); shot('tags-filled')
                            page.locator('#tag-search').fill('Weekend')
                            expect(page.locator('#tag-create')).to_be_visible(); shot('tags-search-empty')
                            close(); detail(); page.locator('[data-act="t-note"]').click()
                            note='Monthly payment with café receipt'
                            page.locator('#txn-note').fill(note); shot('note')
                            page.route('**/api/feedback',lambda route:route.fulfill(status=500,content_type='application/json',body='{"error":"Could not save your note. Try again."}'))
                            page.locator('#note-form button').click()
                            expect(page.locator('#note-form [role="alert"]')).to_contain_text('Try again')
                            expect(page.locator('#txn-note')).to_have_value(note); shot('note-error')
                            page.unroute('**/api/feedback'); page.locator('#note-form button').click()
                            expect(page.locator('[data-act="t-note"]')).to_contain_text('Edit note')
                            detail(); page.locator('[data-act="t-note"]').click(); expect(page.locator('#txn-note')).to_have_value(note)
                            close(); detail()
                            page.locator('[data-act="t-rule"]').click()
                            page.locator('#txn-rule-form [data-cat-field]').click()
                            page.locator('#layer-root .cs-row.tree[data-cat="groceries"]').click(); shot('rule')
                            close(); expect(page.locator('[data-act="t-rule"]')).to_be_visible()
                            page.locator('[data-act="t-rule"]').click()
                            page.locator('#txn-rule-form [data-cat-field]').click()
                            page.locator('#layer-root .cs-row.tree[data-cat="groceries"]').click()
                            page.locator('#txn-rule-form button[type=submit]').click()
                            expect(page.locator('.txn-hero .chip')).to_contain_text('Groceries')
                            undo(); expect(page.locator('.txn-hero .chip')).to_have_text(category_before)
                            page.locator('[data-act="t-split"]').click(); shot('split-choice')
                            page.locator('[data-split-choice="equal"]').click()
                            page.locator('#split-mode-open').click(); shot('split-mode-list')
                            page.locator('[data-split-mode="amount"]').click(); shot('split'); close()
                            for mode,parts in [('amount',2),('equal',3),('percent',3)]:
                                detail(); split(mode)
                                if mode=='equal':
                                    page.locator('[data-split-add]').click()
                                    values=page.locator('#parts input[name=amt]').evaluate_all('els=>els.map(el=>Math.round(Number(el.value)*100))')
                                    assert len(values)==3 and sum(values)==abs(amount) and max(values)-min(values)<=1
                                if mode=='percent':
                                    page.locator('[data-split-add]').click()
                                    page.locator('#parts input[name=amt]').nth(0).fill('33.32')
                                    page.locator('#parts input[name=amt]').nth(1).fill('33.33')
                                    page.locator('#parts input[name=amt]').nth(2).fill('33.34')
                                    page.locator('#split-form button[type=submit]').click()
                                    expect(page.locator('#split-form [role="alert"]')).to_contain_text('100%'); shot('split-percent-error')
                                    page.locator('#parts input[name=amt]').nth(0).fill('33.33')
                                    expect(page.locator('#split-form [role="alert"]')).to_be_hidden()
                                    expect(page.locator('#split-left')).to_have_text('adds up')
                                if mode!='amount': shot('split-'+mode)
                                page.locator('#split-form button[type=submit]').click()
                                expect(page.locator('[data-action="unsplit"]')).to_be_visible()
                                shot('split-applied' if mode=='amount' else 'split-'+mode+'-applied')
                                rows=[t for t in api('/api/transactions?limit=500')['items'] if t['split_of']==tid]
                                assert len(rows)==parts and sum(t['amount_cents'] for t in rows)==amount
                                undo(); expect(page.locator('[data-act="t-split"]')).to_be_visible()
                            detail()
                            reviewed=page.locator('[data-act="t-review"]').get_attribute('aria-checked')
                            page.locator('[data-act="t-review"]').click()
                            expect(page.locator('[data-act="t-review"]')).to_have_attribute('aria-checked','false' if reviewed=='true' else 'true')
                            detail(); shot('reviewed')
                            expect(page.locator('[data-act="t-review"]')).to_have_attribute('aria-checked','false' if reviewed=='true' else 'true')
                            close(); page.goto(base+'/#/transactions',wait_until='networkidle')
                            page.locator('[data-pick="tags"]').click(); page.get_by_label('Household',exact=True).check()
                            page.locator('#tag-apply').click(); expect(page.locator('#csv-scope')).to_have_text('All 1 match'); shot('filtered')
                            with page.expect_download() as download: page.get_by_text('Export CSV',exact=True).click()
                            download.value.save_as(str(out/f'{prefix}.csv'))
                            assert len(list(csv.reader((out/f'{prefix}.csv').open(newline='')))) == 2, 'the file holds the one match under its heading'
                            page.locator('#q').fill('No matching transaction')
                            expect(page.locator('.empty')).to_contain_text('Nothing matches'); shot('empty')
                            expect(page.locator('.search-clear')).to_have_count(1)
                            page.locator('.search-clear').click()
                            expect(page.locator('#q')).to_have_value('')
                            expect(page.locator('[data-pick="tags"]')).to_have_text('Tags')
                            page.wait_for_load_state('networkidle')
                            # WebKit logs a load that navigation cancelled as "... due to access control checks.", and
                            # Playwright reports that log as a page error. A same-origin request cannot fail an access check,
                            # so drop only that WebKit line for this server; any other page error still fails.
                            errors[:]=[e for e in errors if not (kind.name=='webkit' and e.endswith(' due to access control checks.') and f'127.0.0.1:{port}/' in e)]
                            assert not errors,errors
                        finally:
                            if ctx:
                                (out/f'{prefix}-errors.json').write_text(json.dumps(errors))
                                (out/f'{prefix}-network.json').write_text(json.dumps(network,indent=2))
                                ctx.close()
                            proc.terminate(); proc.wait(timeout=10)
            finally: browser.close()
    (out/'manifest.json').write_text(json.dumps(dict(binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),captures=records,filter_scroll_checks=scroll_checks,fixture_cells=fixtures,overlap_checks=overlap_checks),indent=2))
    if scanner:
        (out/'uishot.json').write_text(json.dumps(dict(findings=scanner._build_findings(scans),scans=scans),indent=2))
    print(json.dumps(dict(captures=len(records),engines=2,sizes=3,themes=2,errors=0)))


if __name__=='__main__':
    run(Path(sys.argv[1]).resolve(),Path(sys.argv[2]).resolve())
