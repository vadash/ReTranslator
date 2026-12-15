"""Disposable cheap-role trial for the independently revised workflow.
From the fixture checkout run python tmp/cheap-prototype/prototype/cheap.py
Keep source fixtures, private results and blind bundles local.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from itertools import accumulate, chain
import json
from pathlib import Path
import re
from secrets import SystemRandom
import subprocess
import time

import continuity
import coverage
import screen as s
import trial

OUT = Path('tmp/cheap-trial').resolve()
PRIVATE = OUT/'private'
EXCERPTS = [(33,2,27),(74,2,18),(100,5,34),(500,2,33)]
DOWNSTREAM = (123,17,37)
SMART = 'opencode-go/deepseek-v4.1-flash'
HY4 = 'opencode-go/hy4-flash'
MUSE = 'opencode-go/muse-ember-1.1-free'
MODELS = {'smart':SMART,'hy4':HY4,'muse':MUSE}
DRAFT = trial.BASE.replace('без заголовков','без добавленных заголовков')+'\n'+continuity.RULE+'\n\n'+trial.GUIDANCE
EDIT = '''Отредактируй только отрывок <edit> в русском черновике <draft> по соответствующему отрывку <edit> в китайском <source>. За пределами меток дан контекст главы. Сразу пиши итоговую русскую прозу. На обдумывание отведи до 2000 токенов. Проверь только выделенный отрывок. Исправь утраты и неточности, звучание по-русски, ритм, оформление диалога и голоса. Можно свободно перестраивать фразы. Сохрани мотивы, образы, повторы, намеренную неровность, регистр, двусмысленность и детали. Не добавляй объяснений. Удачный текст можно оставить целиком. Верни только русские абзацы внутри <edit>, без меток и комментариев.\n'''+continuity.RULE+'\n'+trial.BASE.split('\n')[1]
MEMORY = s.MEMORY+' Пиши кратко. Достаточно одного предложения для summary, до трёх коротких фактов и до двух примеров диалога. Не цитируй текст в пояснениях. Не повторяй одинаковые записи.'


def excerpt(chapters,n,a,b):
    paras = chapters[n][a-1:b]
    assert len(paras)==b-a+1 and all(paras)
    return paras


def sectionize(paras):
    sizes = list(accumulate(map(len,paras)))
    count = max(1,round(sizes[-1]/600))
    if count==1:
        return [paras]
    ends = [min(range(1,len(paras)),key=lambda j:abs(sizes[j-1]-sizes[-1]*i/count)) for i in range(1,count)]
    cuts = [0,*ends,len(paras)]
    assert all(a<b for a,b in zip(cuts,cuts[1:]))
    return [paras[a:b] for a,b in zip(cuts,cuts[1:])]


def flatten(parts):
    return list(chain.from_iterable(parts))


def marked(parts,i):
    return '\n'.join(['\n'.join(p) if j!=i else '<edit>\n'+'\n'.join(p)+'\n</edit>' for j,p in enumerate(parts)])


def context_of(hist,n,src):
    hist.setdefault('tails',{}).setdefault(str(n-1),[])
    return continuity.context(hist,n,'\n'.join(src),'dialogue')


def context(seed,n,src):
    hist = deepcopy(seed)
    hist['terms'] = [t for t in hist['terms'] if t[0]<n or t[1]==hist['alias']]
    hist['records'] = [r for r in hist['records'] if r[0]<n]
    hist['tails'] = {}
    block,terms,records,tail = context_of(hist,n,src)
    return block,hist


def prompt_context(block):
    return '<glossary>\n'+block+'\n</glossary>\n'


def draft_section(n,tag,i,part,prior,block):
    extra = f'<previous>\n{prior}\n</previous>\n' if prior else ''
    prompt = prompt_context(block)+extra+'<source>\n'+'\n'.join(part)+'\n</source>'
    return s.call(n,f'draft-{tag}-s{i}',MODELS[tag],DRAFT,prompt)


def draft_excerpt(n,tag,parts,block):
    done,prior = [],[]
    for i,part in enumerate(parts):
        try:
            lines = draft_section(n,tag,i,part,'\n'.join(prior[-5:]),block)
        except Exception as error:
            return dict(ok=False,error=f'{type(error).__name__}: {error}',sections=done)
        done.append(lines)
        prior.extend(lines)
    return dict(ok=True,sections=done)


def edit_section(n,tag,i,src_parts,draft_parts,block):
    request = prompt_context(block)+'<source>\n'+marked(src_parts,i)+'\n</source>\n<draft>\n'+marked(draft_parts,i)+'\n</draft>'
    return s.call(n,f'edit-{tag}-s{i}',MODELS[tag],EDIT,request)


def edit_excerpt(n,tag,src_parts,draft_parts,block):
    done = []
    for i in range(len(src_parts)):
        try:
            done.append(edit_section(n,tag,i,src_parts,draft_parts,block))
        except Exception as error:
            return dict(ok=False,error=f'{type(error).__name__}: {error}',sections=done)
    return dict(ok=True,sections=done)


def memory(n,tag,src,block,ru):
    def check(data):
        assert all(1<=r['first']<=r['last']<=len(ru) for r in data['dialogue'])
    return s.call(n,f'mem-{tag}',MODELS[tag],MEMORY,prompt_context(block)+s.numbered(src,ru),s.obj(**s.fields),check)


def align(n,tag,src,ru):
    def check(data):
        assert [r['source'] for r in data['rows']]==list(range(1,len(src)+1))
        for r in data['rows']:
            assert all(1<=t<=len(ru) for t in r['target'])
            assert r['target'] or r['missing'].strip()
    return s.call(n,f'align-{tag}',MODELS[tag],coverage.CHECK,s.numbered(src,ru),coverage.SCHEMA,check)['rows']


def history_from(mems,sources,accepted,seed):
    hist = {'terms':[],'alias':seed['alias'],'records':[],'tails':{}}
    for n,_,_ in EXCERPTS:
        mem,src,ru = mems[n],sources[n],accepted[n]
        text = '\n'.join(src)
        known = {w for _,w,_ in hist['terms']}
        for term in mem['terms']:
            w = term['cn']
            if w and w in text and w not in known and term['ru'].strip():
                hist['terms'].append([n,w,term['ru']])
                known.add(w)
        hist['records'].extend(s.examples(n,src,ru,mem))
    return hist


def draft_downstream(tag,parts,block):
    done,prior = [],[]
    for i,part in enumerate(parts):
        extra = f'<previous>\n'+'\n'.join(prior[-5:])+'\n</previous>\n' if prior else ''
        prompt = prompt_context(block)+extra+'<source>\n'+'\n'.join(part)+'\n</source>'
        done.append(s.call(DOWNSTREAM[0],f'down-{tag}-s{i}',SMART,DRAFT,prompt))
        prior.extend(done[-1])
    return done


def bundle(folder,sections,versions,head,rng):
    folder.mkdir(exist_ok=True)
    tags = list(versions)
    keyfile = PRIVATE/(folder.name+'-key.json')
    if not keyfile.exists():
        labels = ['candidate_'+c for c in rng.sample('ABCDEFGHJKLMNPQRSTUVWXYZ',len(tags))]
        s.dump(keyfile,dict(zip(rng.sample(labels,len(tags)),rng.sample(tags,len(tags)))))
    key = s.load(keyfile)
    source_parts = [f'Отрывок {i} (глава {n})\n'+'\n'.join(ps) for i,(n,ps) in enumerate(sections,1)]
    trial.save(folder/'source.txt','\n\n'.join(source_parts)+'\n')
    for label,tag in key.items():
        parts = [f'Отрывок {i} (глава {n})\n'+'\n'.join(versions[tag][i-1]) for i,(n,_) in enumerate(sections,1)]
        trial.save(folder/(label+'.txt'),'\n\n'.join(parts)+'\n')
    order = ', затем '.join(k+'.txt' for k in key)
    prompt = head.format(order=order)+'\n\n'+trial.JUDGE.split('\n\n',1)[1]
    trial.save(folder/'prompt.txt',prompt)
    size = sum(p.stat().st_size for p in folder.iterdir())
    assert size<300_000
    print('Ready',folder,size,'bytes',flush=True)


def summarize(start):
    prefixes = {}
    for path in sorted(PRIVATE.glob('*.json')):
        match = re.match(r'^(.+)-(\d+)\.json$',path.name)
        if not match:
            continue
        meta = s.load(path)
        prefix = match.group(1)
        accepted = (PRIVATE/(prefix+'.accepted')).exists()
        info = prefixes.setdefault(prefix,{'accepted':accepted,'attempts':0,'key':(meta['role'],meta['selector'],meta['effort'])})
        info['attempts'] += 1
    groups = {}
    for prefix,info in prefixes.items():
        group = groups.setdefault(info['key'],dict(accepted=0,rejected=0,input=0,cache=0,output=0,seconds=0.0))
        group['accepted'] += int(info['accepted'])
        group['rejected'] += info['attempts'] - int(info['accepted'])
        for path in sorted(PRIVATE.glob(prefix+'-*.json')):
            if not re.match(r'^'+re.escape(prefix)+r'-\d+\.json$',path.name):
                continue
            meta = s.load(path)
            group['seconds'] += meta.get('seconds',0)
            for usage in meta.get('usage',[]):
                group['input'] += usage.get('input') or 0
                group['cache'] += usage.get('cacheRead') or 0
                group['output'] += usage.get('output') or 0
    summary = dict(wall_seconds=round(time.monotonic()-start,2),groups=[
        dict(role=key[0],selector=key[1],effort=key[2],**value) for key,value in sorted(groups.items())
    ])
    s.dump(PRIVATE/'summary.json',summary)
    print(json.dumps(summary,ensure_ascii=False,indent=2),flush=True)


if __name__=='__main__':
    PRIVATE.mkdir(parents=True,exist_ok=True)
    s.private = trial.private = PRIVATE
    trial.overlay = PRIVATE/'overlay.yml'
    trial.save(trial.overlay,json.dumps(trial.SETTINGS))
    config = json.loads(subprocess.check_output([trial.OMP,'config','list','--json','--config',str(trial.overlay)],cwd=PRIVATE))
    for group,values in trial.SETTINGS.items():
        if isinstance(values,dict):
            for k,v in values.items():
                assert config[group+'.'+k]['value']==v
    seed = s.load(Path('tmp/continuity-seed.json'))
    book = Path('tmp/witch-cn-full.txt').read_text(encoding='gb18030')
    chapters = {int(n):s.lines(text) for n,text in re.findall(r'(?ms)^第(\d{4})章 (.*?)(?=^第\d{4}章 |\Z)',book)}
    sources = {n:excerpt(chapters,n,a,b) for n,a,b in EXCERPTS}
    down = excerpt(chapters,*DOWNSTREAM)
    sections = {n:sectionize(src) for n,src in sources.items()}
    down_sections = sectionize(down)
    for n,parts in sections.items():
        print('Excerpt',n,'paras',len(sources[n]),'chars',sum(map(len,sources[n])),'sections',[sum(map(len,p)) for p in parts],flush=True)
    print('Downstream',DOWNSTREAM,'sections',[sum(map(len,p)) for p in down_sections],flush=True)
    blocks = {}
    for n,src in sources.items():
        block,_ = context(seed,n,src)
        blocks[n] = block
        s.dump(PRIVATE/f'{n}-history.json',dict(block=block))
    rng = SystemRandom()
    start = time.monotonic()
    drafts,edits,mems,aligns,defects = {},{},{},{},{}
    with ThreadPoolExecutor(4) as workers:
        jobs = {(n,tag):workers.submit(draft_excerpt,n,tag,sections[n],blocks[n]) for n in sources for tag in ('smart','muse')}
        for n in sources:
            drafts[n] = {tag:jobs[n,tag].result() for tag in ('smart','muse')}
            s.dump(PRIVATE/f'{n}-drafts.json',drafts[n])
        print('Drafts done',round(time.monotonic()-start,2),flush=True)
        missing = [f'{n}-{tag}' for n in sources for tag in ('smart','muse') if not drafts[n][tag]['ok']]
        print('Draft failures',missing,flush=True)
        jobs = {(n,tag):workers.submit(edit_excerpt,n,tag,sections[n],drafts[n]['smart']['sections'],blocks[n])
                for n in sources for tag in ('smart','muse') if drafts[n]['smart']['ok']}
        for n in sources:
            edits[n] = {tag:jobs[n,tag].result() for tag in ('smart','muse')} if drafts[n]['smart']['ok'] else {}
            s.dump(PRIVATE/f'{n}-edits.json',edits[n])
        print('Edits done',round(time.monotonic()-start,2),flush=True)
        jobs = {n:workers.submit(edit_section,n,'hy4',0,sections[n],drafts[n]['smart']['sections'],blocks[n])
                for n in sources if drafts[n]['smart']['ok']}
        hy4_edit = {}
        for n,job in jobs.items():
            try:
                hy4_edit[n] = dict(ok=True,section=job.result())
            except Exception as error:
                hy4_edit[n] = dict(ok=False,error=f'{type(error).__name__}: {error}')
        s.dump(PRIVATE/'hy4-edit-probes.json',hy4_edit)
        print('HY4 edit probes done',round(time.monotonic()-start,2),flush=True)
        accepted = {n:flatten(edits[n]['smart']['sections']) for n in sources if edits.get(n,{}).get('smart',{}).get('ok')}
        jobs = {}
        for n in accepted:
            for tag in ('hy4','muse'):
                jobs[(n,tag)] = workers.submit(memory,n,tag,sources[n],blocks[n],accepted[n])
        for n in sources:
            if n in accepted:
                try:
                    mems[n] = {tag:jobs[(n,tag)].result() for tag in ('hy4','muse')}
                except Exception as error:
                    mems[n] = dict(error=f'{type(error).__name__}: {error}')
                s.dump(PRIVATE/f'{n}-mems.json',mems[n])
        print('Memory done',round(time.monotonic()-start,2),flush=True)
        downstream = {}
        if len(mems)==len(sources) and all('error' not in m for m in mems.values()):
            for tag in ('hy4','muse'):
                hist = history_from({n:mems[n][tag] for n in sources},sources,accepted,seed)
                block,terms,records,tail = context_of(hist,DOWNSTREAM[0],down)
                downstream[tag] = block
                s.dump(PRIVATE/f'downstream-{tag}-history.json',dict(block=block,terms=terms,records=records,tail=tail,history=hist))
            jobs = {tag:workers.submit(draft_downstream,tag,down_sections,downstream[tag]) for tag in ('hy4','muse')}
            down_drafts = {tag:jobs[tag].result() for tag in ('hy4','muse')}
            s.dump(PRIVATE/'downstream-drafts.json',down_drafts)
        else:
            print('Memory incomplete; downstream skipped',flush=True)
        print('Downstream done',round(time.monotonic()-start,2),flush=True)
        jobs = {}
        for n in accepted:
            for tag in ('hy4','muse'):
                jobs[(n,tag)] = workers.submit(align,n,tag,sources[n],accepted[n])
        for n in sources:
            if n in accepted:
                aligns[n] = {}
                for tag in ('hy4','muse'):
                    try:
                        aligns[n][tag] = jobs[(n,tag)].result()
                    except Exception as error:
                        aligns[n][tag] = dict(error=f'{type(error).__name__}: {error}')
        defect_jobs = {}
        for n in (33,100):
            if n in accepted:
                damaged = accepted[n].copy()
                dropped = damaged.pop()
                for tag in ('hy4','muse'):
                    defect_jobs[(n,tag)] = (damaged,dropped,workers.submit(align,f'{n}drop',tag,sources[n],damaged))
        for (n,tag),(damaged,dropped,job) in defect_jobs.items():
            try:
                defects[f'{n}-{tag}'] = dict(rows=job.result(),dropped=dropped,source_paras=len(sources[n]),russian_paras=len(damaged))
            except Exception as error:
                defects[f'{n}-{tag}'] = dict(error=f'{type(error).__name__}: {error}',dropped=dropped)
        s.dump(PRIVATE/'alignment.json',dict(aligns=aligns,defects=defects))
        print('Alignment done',round(time.monotonic()-start,2),flush=True)
    sections_list = [(n,sources[n]) for n,_,_ in EXCERPTS]
    draft_head = 'Сопоставь два русских перевода четырёх отдельных отрывков. Читай в порядке {order}. Напиши отчёт по-русски. Буквы условны. Оцени каждый текст самостоятельно, затем сравни их по каждому отрывку. Совпадающие фрагменты считай равноценными. Не додумывай события между отрывками.'
    edit_head = 'Сопоставь три русских перевода четырёх отдельных отрывков. Читай в порядке {order}. Напиши отчёт по-русски. Буквы условны. Оцени каждый текст самостоятельно, затем сравни их по каждому отрывку. Совпадающие фрагменты считай равноценными. Не додумывай события между отрывками.'
    down_head = 'Сопоставь два русских перевода одного отрывка. Читай в порядке {order}. Напиши отчёт по-русски. Буквы условны. Оцени каждый текст самостоятельно, затем сравни их. Совпадающие фрагменты считай равноценными. Не додумывай события.'
    def full(n,d):
        return flatten(d['sections'])
    if all(drafts[n]['smart']['ok'] and drafts[n]['muse']['ok'] for n in sources):
        bundle(OUT/'drafts',sections_list,{tag:[full(n,drafts[n][tag]) for n in sources] for tag in ('smart','muse')},draft_head,rng)
    if all(edits.get(n,{}).get(tag,{}).get('ok') for n in sources for tag in ('smart','muse')):
        versions = {tag:[full(n,edits[n][tag]) for n in sources] for tag in ('smart','muse')}
        versions['control'] = [full(n,drafts[n]['smart']) for n in sources]
        bundle(OUT/'edits',sections_list,versions,edit_head,rng)
    if 'down_drafts' in locals() and all(len(v)==len(down_sections) for v in down_drafts.values()):
        bundle(OUT/'downstream',[(DOWNSTREAM[0],down)],{tag:[flatten(down_drafts[tag])] for tag in ('hy4','muse')},down_head,rng)
    summarize(start)
