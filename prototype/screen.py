"""Disposable prototype. Does either edit earn its cost against one frozen draft?
From the fixture checkout run python <path>/screen.py tmp/workflow-trial.
Use the continuity trial's private seed. Keep all results outside the worktree.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
from secrets import SystemRandom
from statistics import median
import subprocess
import sys
import time

import continuity
import coverage
import trial

FOCUS = {4:(1,14), 50:(1,13), 180:(12,19), 208:(4,11), 478:(1,11)}
CUTS = {1:[14,24,33],2:[11,23,33],3:[13,28,41]}
SMART = trial.SELECTOR
CHEAP = 'opencode-go/hy4-flash'
SINGLE = ' Сделай ровно один вызов yield, передай полный объект data без секций.'
MEMORY = '''Запиши краткое содержание (summary), факты и изменения отношений (facts), присутствующих лиц (people), расхождения со справкой (conflicts). В terms дай важные имена, прозвища, места, титулы и устойчивые термины с точным написанием cn из оригинала и русским ru из перевода в начальной форме, псевдонимы пометь alias. В dialogue выбери характерные реплики для сохранения голоса, дистанции между собеседниками и обращений в будущих главах. Для каждого короткого обмена дай включительные номера first и last русских абзацев T с репликами и список forms из одного или двух китайских имён собеседников из S, по которым можно будет найти разговор. Не заполняй пробелы догадками. Не добавляй сведения из будущего.'''
FLAGS = ''' Также в issues перечисли конкретные смысловые ошибки перевода, укажи номер исходного абзаца source, тип kind, важность severity и причину reason. Ищи пропуски, пересказ, непереведённый текст, обрыв, домыслы, подмену смысла или говорящего, искажение имён, обращений и терминов. Не предлагай стилистические улучшения. Если ошибок нет, верни пустой список issues.'''
REPAIR = '''Сверь указанное замечание с оригиналом, справкой и контекстом. Исправь лишь подтверждённый дефект и необходимую для него формулировку. Сохрани голос, ритм, оформление прямой речи и все остальные детали. Решение action: KEEP, если исправлять нечего, ESCALATE при неопределённости, REPLACE для замены всего указанного диапазона T. В replacement верни только новые абзацы без меток, каждый с новой строки. Для KEEP и ESCALATE верни пустую строку. Не включай соседний контекст. Если диапазон пуст, вставь недостающий текст.'''
EDITOR = '''Сверь весь русский перевод <draft> с китайским <source>. Дай законченную литературную редакцию. Внимательно проверь полноту деталей, действующих лиц, мотивы, образы, паузы, недосказанность, повторы, дистанцию и обращения. Исправь смысловые ошибки и русскую речь там, где это нужно. Перестраивай деревянные фразы свободно, сохраняя стиль автора, темп сцены, намеренную неловкость, различие голосов, регистр и силу выражений. Не придумывай подробностей и пояснений. Удачные места оставляй как есть. Можно оставить всё без изменений. Проверь про себя звучание, ритм, переходы между репликой и повествованием, русскую пунктуацию и границы абзацев. Верни весь окончательный текст без разбора, меток и комментариев.'''


def obj(**fields):
    return dict(type='object',properties=fields,required=list(fields),additionalProperties=False)


def array(item):
    return dict(type='array',items=item)


string, integer = dict(type='string'), dict(type='integer')
fields = dict(summary=string,facts=array(string),people=array(string),conflicts=array(string),
              terms=array(obj(cn=string,ru=string,alias=dict(type='boolean'))),
              dialogue=array(obj(first=integer,last=integer,forms=array(string))))
issues = array(obj(source=integer,kind=string,severity=string,reason=string))
repair_schema = obj(action=dict(type='string',enum=['KEEP','REPLACE','ESCALATE']), replacement=string)


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def dump(path,data):
    trial.save(path,json.dumps(data,ensure_ascii=False,indent=2))


def lines(text):
    return [p.strip() for p in text.splitlines() if p.strip()]


def validate(schema,data):
    kind = schema['type']
    if kind=='object':
        assert isinstance(data,dict) and data.keys()==schema['properties'].keys()
        for k,v in data.items():
            validate(schema['properties'][k],v)
    elif kind=='array':
        assert isinstance(data,list)
        for v in data:
            validate(schema['items'],v)
    else:
        assert type(data) is {'integer':int,'string':str,'boolean':bool}[kind]
        if 'enum' in schema:
            assert data in schema['enum']


def call(n,role,model,system,prompt,schema=None,check=None):
    name = f'{n}-{role}'
    accepted = private/(name+'.accepted')
    if accepted.exists():
        return load(accepted)
    invalid = 0
    for attempt in range(1,9):
        job = f'{name}-{attempt}'
        if (private/(job+'.json')).exists():
            continue
        print('Start',job,flush=True)
        try:
            result = trial.worker(job,role,model,system+(SINGLE if schema else ''),prompt,schema)
            if schema:
                validate(schema,result)
            else:
                assert not re.search(r'\[C\d|</?(source|glossary|draft|edit)>',result)
                result = lines(result)
            if check:
                check(result)
        except (AssertionError,ValueError,KeyError) as error:
            meta = load(private/(job+'.json'))
            if 'error' in meta['stops'] and not any('ECONNRESET' in (e or '') for e in meta['errors']):
                raise
            if not meta['served'] or 'aborted' in meta['stops']:
                raise
            print('Rejected',job,type(error).__name__,meta['stops'],flush=True)
            if 'error' not in meta['stops']:
                invalid += 1
                if invalid==3:
                    raise
            continue
        dump(accepted,result)
        print('Accepted',job,flush=True)
        return result
    raise ValueError('Attempt limit '+name)


def numbered(src,ru,s=1,t=1):
    return '\n'.join(f'{tag}{i} {p}' for tag,paras,start in [('S',src,s),('T',ru,t)] for i,p in enumerate(paras,start))


def align(n,role,src,ru):
    def check(data):
        assert [r['source'] for r in data['rows']]==list(range(1,len(src)+1))
        for r in data['rows']:
            assert all(1<=t<=len(ru) for t in r['target'])
            assert r['target'] or r['missing'].strip()
    return call(n,role,CHEAP,coverage.CHECK,numbered(src,ru),coverage.SCHEMA,check)['rows']


def memory(n,role,src,ru,ctx,scan=False):
    def check(data):
        assert all(1<=r['first']<=r['last']<=len(ru) for r in data['dialogue'])
        assert all(1<=r['source']<=len(src) for r in data.get('issues',[]))
    path = private/f'{n}-{role}.accepted'
    if path.exists():
        return load(path)
    system = MEMORY+(FLAGS if scan else '')+' Пиши кратко. Достаточно одного предложения для summary, до трёх коротких фактов и до двух примеров диалога. Не цитируй текст в пояснениях. Не повторяй одинаковые записи.'
    schema = obj(**fields,issues=issues) if scan else obj(**fields)
    if (n>3 and not (n==4 and scan)) or role=='seed':
        return call(n,role,CHEAP,system,ctx+numbered(src,ru),schema,check)
    kind = {'revision-memory':'revision-check','repair-memory':'repair-check'}.get(role,'check')
    rows = load(private/f'{n}-{kind}.accepted')['rows']
    data = {k:[] for k in schema['properties']}
    s = 0
    ends = [7,len(src)] if n==4 else [c+1 for c in CUTS[n]]+[len(src)]
    for i,end in enumerate(ends,1):
        ts = [t for r in rows[s:end] for t in r['target']]
        t,last = min(ts)-1,max(ts)
        def local(d):
            assert all(1<=r['first']<=r['last']<=last-t for r in d['dialogue'])
            assert all(1<=r['source']<=end-s for r in d.get('issues',[]))
        part = call(n,f'{role}-part{i}',CHEAP,system,ctx+numbered(src[s:end],ru[t:last]),schema,local)
        for r in part['dialogue']:
            r['first'] += t
            r['last'] += t
        for r in part.get('issues',[]):
            r['source'] += s
        for k,v in part.items():
            data[k].extend([v] if k=='summary' else v)
        s = end
    data['summary'] = ' '.join(data['summary'])
    check(data)
    dump(path,data)
    return data


def examples(n,src,ru,mem):
    text = '\n'.join(src)
    return [[n,r['first'],r['last'],r['forms'],'\n'.join(ru[r['first']-1:r['last']])]
            for r in mem['dialogue'] if r['forms'] and all(w and w in text for w in r['forms'])]


def repair(n,src,ru,ctx,rows,scan):
    flags = scan['issues'] + [dict(source=r['source'],reason='Пропуск '+r['missing']) for r in rows if r['missing']]
    spans = []
    for s in sorted({f['source'] for f in flags}):
        a=b=s
        ts = set(rows[s-1]['target'])
        while ts:
            related = [r['source'] for r in rows if ts.intersection(r['target'])]
            a,b = min(related),max(related)
            more = {t for row in rows[a-1:b] for t in row['target']}
            if more==ts:
                break
            ts = more
        if spans and a<=spans[-1][1]+1:
            spans[-1][1] = max(b,spans[-1][1])
        else:
            spans.append([a,b])
    changes = []
    queue = spans[3:]
    for i,(a,b) in enumerate(spans[:3],1):
        ts = sorted({t for r in rows[a-1:b] for t in r['target']})
        if ts:
            start,end = ts[0],ts[-1]
            if len(ts)!=end-start+1 or any(start<=t<=end for r in rows if not a<=r['source']<=b for t in r['target']):
                queue.append([a,b])
                continue
        else:
            end = max((t for r in rows[:a-1] for t in r['target']),default=0)
            start = end+1
        sl,sr = max(1,a-2),min(len(src),b+2)
        nearby = [t for r in rows[sl-1:sr] for t in r['target']]
        tl,tr = min([start]+nearby),max([end]+nearby)
        notes = [f for f in flags if a<=f['source']<=b]
        scope = f'T{start}–T{end}' if ts else f'пусто, вставка после T{end}'
        prompt = ctx+numbered(src[sl-1:sr],ru[tl-1:tr],sl,tl)+f'\nS{a}–S{b}, {scope}\n'+json.dumps(notes,ensure_ascii=False)
        def check(d):
            assert bool(d['replacement'].strip())==(d['action']=='REPLACE')
            assert not re.search(r'(?m)^\s*[TS]\d+',d['replacement'])
        d = call(n,f'repair{i}',SMART,REPAIR,prompt,repair_schema,check)
        if d['action']=='REPLACE':
            changes.append((start-1,end,lines(d['replacement'])))
        elif d['action']=='ESCALATE':
            queue.append([a,b])
    dump(private/f'{n}-repair-plan.json',dict(flags=flags,spans=spans,queue=queue,changes=changes))
    result = ru.copy()
    for a,b,new in reversed(changes):
        result[a:b] = new
    return result


def revised(n,src,ru,ctx,prompt,title):
    system = EDITOR+'\n'+continuity.RULE+'\n'+trial.BASE.split('\n')[1]+'\nВнутреннюю проверку проведи кратко, не перебирай варианты без необходимости.'
    if n<=3:
        system += '\nВся глава дана для контекста. Редактируй и верни ТОЛЬКО часть внутри <edit> без самих меток. Остальное не выводи.'
        result = []
        t = 0
        s = 0
        for i,end in enumerate([c+1 for c in CUTS[n]]+[len(src)],1):
            last = t+len(load(private/f'{n}-draft{i}.accepted'))
            def mark(ps,a,b):
                return '\n'.join([*ps[:a],'<edit>',*ps[a:b],'</edit>',*ps[b:]])
            request = ctx+'<source>\n'+mark(src,s,end)+'\n</source>\n<draft>\n'+mark(ru,t,last)+'\n</draft>'
            role = f'revision-part{i}'
            if n in (1,3):
                role = f'revision-focused{i}'
                system = ('Отредактируй только отрывок <edit> в русском черновике <draft> по соответствующему отрывку <edit> в китайском <source>. За пределами меток дан контекст главы. Сразу пиши итоговую русскую прозу. На обдумывание отведи до 2000 токенов. Проверь только выделенный отрывок. Исправь утраты и неточности, звучание по-русски, ритм, оформление диалога и голоса. Можно свободно перестраивать фразы. Сохрани мотивы, образы, повторы, намеренную неровность, регистр, двусмысленность и детали. Не добавляй объяснений. Удачный текст можно оставить целиком. Верни только русские абзацы внутри <edit>, без меток и комментариев.\\n'+continuity.RULE+'\\n'+trial.BASE.split('\n')[1])
            part = call(n,role,SMART,system.replace('\\n','\n')+(title if i==1 else ''),request)
            result.extend(part)
            s,t = end,last
        dump(private/f'{n}-revision.accepted',result)
    else:
        result = call(n,'revision',SMART,system,prompt+'\n<draft>\n'+'\n'.join(ru)+'\n</draft>')
    if result!=ru:
        align(n,'revision-check',src,result)
        memory(n,'revision-memory',src,result,ctx)
    return result


def targeted(n,src,ru,ctx,rows):
    scan = memory(n,'scan',src,ru,ctx,True)
    result = repair(n,src,ru,ctx,rows,scan)
    if result!=ru:
        align(n,'repair-check',src,result)
        memory(n,'repair-memory',src,result,ctx)
    dump(private/f'{n}-targeted.accepted',result)
    return result


def scene(n,history):
    src = sources[n]
    text = '\n'.join(src)
    history['tails'].setdefault(str(n-1),[])
    block,terms,records,tail = continuity.context(history,n,text,'dialogue')
    dump(private/f'{n}-history.json',dict(block=block,terms=terms,records=records,tail=tail))
    ctx = f'<glossary>\n{block}\n</glossary>\n'
    prompt = ctx+f'<source>\n{text}\n</source>'
    title = '\nПереведи также первую строку с номером и названием главы.' if n<=3 else ''
    cuts = CUTS.get(n,[])
    ru = []
    begin = 0
    for i,end in enumerate([c+1 for c in cuts]+[len(src)]):
        part = '\n'.join(src[begin:end])
        prior = '\n'.join(ru[-5:])
        extra = f'<previous>\n{prior}\n</previous>\n' if prior else ''
        system = trial.BASE.replace('без заголовков','без добавленных заголовков')+'\n'+continuity.RULE+(title if i==0 else '')+'\n\n'+trial.GUIDANCE
        ru.extend(call(n,f'draft{i+1}',SMART,system,ctx+extra+f'<source>\n{part}\n</source>'))
        begin = end
    dump(private/f'{n}-draft.accepted',ru)
    review = pool.submit(revised,n,src,ru,ctx,prompt,title)
    rows = align(n,'check',src,ru)
    mem = memory(n,'memory',src,ru,ctx)
    edit = pool.submit(targeted,n,src,ru,ctx,rows)
    history['tails'][str(n)] = ru
    known = {w for _,w,_ in history['terms']}
    for t in mem['terms']:
        w = t['cn']
        if w and w in text and w not in known and t['ru'].strip():
            history['terms'].append([n,w,t['ru']])
            known.add(w)
    history['records'].extend(examples(n,src,ru,mem))
    return ru,edit,review


def seed_record(record):
    n,a,b,_,ru = record
    src = chapters[n][a:b+1]
    mem = memory(n,'seed',src,lines(ru),'')
    return examples(n,src,lines(ru),mem)


def bundle(name,results):
    folder = out/name
    folder.mkdir(exist_ok=True)
    rng = SystemRandom()
    keys = private/(name+'-key.json')
    if not keys.exists():
        labels = ['candidate_'+c for c in rng.sample('ABCDEFGHJKLMNPQRSTUVWXYZ',3)]
        rng.shuffle(labels)
        dump(keys,dict(zip(labels,rng.sample(range(3),3))))
    key = load(keys)
    files = {k:[] for k in key}
    original,notes = [],[]
    for i,(n,versions) in enumerate(results.items(),1):
        header = f'Текст {i} (глава {n})\n'
        original.append(header+'\n'.join(sources[n]))
        if name=='focus':
            note = load(private/f'{n}-history.json')['block']
            if n!=4:
                note = '\n'.join(load(private/f'{n}-history.json')['terms'])
                note += '\n'+'\n'.join(f'Ранее, глава {p}\n{ru}' for p,a,b,words,ru in seed['records'] if p<n and all(w in '\n'.join(sources[n]) for w in words))
                if str(n-1) in seed['tails']:
                    note += '\nКонец предыдущей главы\n'+'\n'.join(seed['tails'][str(n-1)])
            notes.append(header+note)
        seen = {}
        for label,j in key.items():
            text = '\n'.join(versions[j])
            if text in seen:
                body = 'Совпадает целиком с '+seen[text]+'.txt в этом разделе.'
            else:
                body = text
                seen[text] = label
            files[label].append(header+body)
    if notes:
        original += ['Справка для сверки. Это не часть задания на перевод.',*notes]
    files['source'] = original
    for k,parts in files.items():
        trial.save(folder/(k+'.txt'),'\n\n'.join(parts)+'\n')
    order = ', '.join(k+'.txt' for k in key)
    prompt = f'Сравни три русских перевода. Порядок чтения — {order}. Буквы случайны. Напиши отчёт по-русски. Оцени варианты независимо, затем сравни по каждому тексту. Явные ссылки на совпадения означают один и тот же перевод. Считай их ничьей в этом разделе.\n\n'+trial.JUDGE.split('\n\n',1)[1]
    if notes:
        prompt += '\n\nОтрывки раздельны. Не домысливай пропущенные главы. Используй справку только для соответствующего отрывка. Проверь повторённые реплики, титулы, ты и вы, изменение обращения и написание имени даже при паузе с учётом склонения. Укажи, какие выводы недоступны.'
    trial.save(folder/'prompt.txt',prompt)
    print('Ready',folder,sum(p.stat().st_size for p in folder.iterdir()),'bytes',flush=True)


if __name__=='__main__':
    out = Path(sys.argv[1]).resolve()
    trial.private = private = out/'private'
    private.mkdir(parents=True,exist_ok=True)
    trial.overlay = private/'overlay.yml'
    trial.save(trial.overlay,json.dumps(trial.SETTINGS))
    config = json.loads(subprocess.check_output([trial.OMP,'config','list','--json','--config',str(trial.overlay)],cwd=private))
    for group,values in trial.SETTINGS.items():
        if isinstance(values,dict):
            for k,v in values.items():
                assert config[group+'.'+k]['value']==v
    seed = load(Path('tmp/continuity-seed.json'))
    book = Path('tmp/witch-cn-full.txt').read_text(encoding='gb18030')
    chapters = {int(n):lines(text) for n,text in re.findall(r'(?ms)^第(\d{4})章 (.*?)(?=^第\d{4}章 |\Z)',book) if int(n) in {*FOCUS,1,2,3,21,37,56,141}}
    sources = {n:[f'第{n:04}章 '+chapters[n][0],*chapters[n][1:]] for n in (1,2,3)}
    assert sum(sources.values(),[])==lines(trial.SOURCE.read_text(encoding='utf-8-sig'))
    sources.update({n:chapters[n][a:b+1] for n,(a,b) in FOCUS.items()})
    start = time.monotonic()
    history = dict(terms=[],alias=seed['alias'],records=[],tails={})
    with ThreadPoolExecutor(3) as pool:
        for name,selection in [('screen',[1,2,3]),('focus',FOCUS)]:
            if name=='focus':
                seeds = [r for r in seed['records'] if r[0]<478]
                records = sum(pool.map(seed_record,seeds),[])
            results = {}
            for n in selection:
                if n>4:
                    history = dict(terms=list(seed['terms']),alias=seed['alias'],records=list(records),tails=dict(seed['tails']))
                results[n] = scene(n,history)
            ready = {n:(ru,edit.result(),rev.result()) for n,(ru,edit,rev) in results.items()}
            bundle(name,ready)
            ratios = []
            for n,variants in ready.items():
                size = lambda ps: len(''.join(''.join(ps).split()))
                values = [size(v)/size(sources[n]) for v in variants]
                print('Ratios',n,values,'baseline',median(ratios) if ratios else None,flush=True)
                if name=='screen':
                    ratios.append(values[0])
            print('Elapsed',round(time.monotonic()-start,2),flush=True)
