"""Disposable finals. Does literary revision still help after carrying forward its own prose?
From the fixture checkout run python tmp/finals-prototype/prototype/finals.py
Keep the two source fixtures, private results and blind bundles local.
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
import screen as s
import trial

OUT = Path('tmp/finals-trial').resolve()
PRIVATE = OUT/'private'
STARTS = (5, 209, 612)
ARMS = ('direct', 'revision')
TITLE = '\nПереведи также первую строку с номером и названием главы.'
DRAFT = trial.BASE.replace('без заголовков','без добавленных заголовков')+'\n'+continuity.RULE+'\n\n'+trial.GUIDANCE
EDIT = '''Отредактируй только отрывок <edit> в русском черновике <draft> по соответствующему отрывку <edit> в китайском <source>. За пределами меток дан контекст главы. Сразу пиши итоговую русскую прозу. На обдумывание отведи до 2000 токенов. Проверь только выделенный отрывок. Исправь утраты и неточности, звучание по-русски, ритм, оформление диалога и голоса. Можно свободно перестраивать фразы. Сохрани мотивы, образы, повторы, намеренную неровность, регистр, двусмысленность и детали. Не добавляй объяснений. Удачный текст можно оставить целиком. Верни только русские абзацы внутри <edit>, без меток и комментариев.\n'''+continuity.RULE+'\n'+trial.BASE.split('\n')[1]


def sections(n):
    match = re.search(rf'(?ms)^第{n:04}章 .*?(?=^第\d{{4}}章 |\Z)',book)
    paras = s.lines(match.group())
    sizes = list(accumulate(map(len,paras)))
    count = max(2,round(sizes[-1]/600))
    ends = [min(range(2,len(paras)),key=lambda j:abs(sizes[j-1]-sizes[-1]*i/count)) for i in range(1,count)]
    cuts = [0,*ends,len(paras)]
    assert all(a<b for a,b in zip(cuts,cuts[1:]))
    print('Chapter',n,'cuts',cuts,flush=True)
    return [paras[a:b] for a,b in zip(cuts,cuts[1:])]


def flatten(parts):
    return list(chain.from_iterable(parts))


def marked(parts,i):
    return '\n'.join(['\n'.join(p) if j!=i else '<edit>\n'+'\n'.join(p)+'\n</edit>' for j,p in enumerate(parts)])


def chapter(n,arm,parts,hist):
    src = '\n'.join(flatten(parts))
    hist['tails'].setdefault(str(n-1),[])
    block,terms,records,tail = continuity.context(hist,n,src,'dialogue')
    prefix = f'{n}-{arm}'
    s.dump(PRIVATE/f'{prefix}-history.json',dict(block=block,terms=terms,records=records,tail=tail))
    ctx = '<glossary>\n'+block+'\n</glossary>\n'
    drafts,probes = [],[]
    for i,part in enumerate(parts):
        prior = '\n'.join(flatten(drafts)[-5:])
        extra = f'<previous>\n{prior}\n</previous>\n' if prior else ''
        prompt = ctx+extra+'<source>\n'+'\n'.join(part)+'\n</source>'
        ru = s.call(n,f'{arm}-draft{i}',s.SMART,DRAFT+(TITLE if i==0 else ''),prompt)
        drafts.append(ru)
        probes.append(checks.submit(s.align,n,f'{arm}-draftcheck{i}',part,ru))
    s.dump(PRIVATE/f'{prefix}-original.json',drafts)
    accepted = drafts
    if arm=='revision':
        jobs = []
        for i in range(len(parts)):
            request = ctx+'<source>\n'+marked(parts,i)+'\n</source>\n<draft>\n'+marked(drafts,i)+'\n</draft>'
            jobs.append(editors.submit(s.call,n,f'{arm}-edit{i}',s.SMART,EDIT+(TITLE if i==0 else ''),request))
        accepted = [job.result() for job in jobs]
    extracts = []
    for i,(cn,ru) in enumerate(zip(parts,accepted)):
        if ru!=drafts[i]:
            probes.append(checks.submit(s.align,n,f'{arm}-editcheck{i}',cn,ru))
        extracts.append(checks.submit(s.memory,n,f'{arm}-memory{i}',cn,ru,ctx))
    for probe in probes:
        probe.result()
    known = {word for _,word,_ in hist['terms']}
    for cn,ru,future in zip(parts,accepted,extracts):
        mem = future.result()
        for term in mem['terms']:
            w = term['cn']
            if w and w in '\n'.join(cn) and w not in known and term['ru'].strip():
                hist['terms'].append([n,w,term['ru']])
                known.add(w)
        hist['records'].extend(s.examples(n,cn,ru,mem))
    hist['tails'][str(n)] = flatten(accepted)
    s.dump(PRIVATE/f'{prefix}-final.json',accepted)
    return flatten(accepted)


def run(first,arm,source):
    hist = deepcopy(seed)
    hist['terms'] = [t for t in hist['terms'] if t[0]<first or t[1]==hist['alias']]
    hist['records'] = [r for r in hist['records'] if r[0]<first]
    hist['tails'] = {}
    return [chapter(n,arm,parts,hist) for n,parts in source.items()]


def bundle(first,source,jobs):
    versions = {arm:job.result() for arm,job in jobs.items()}
    rng = SystemRandom()
    keyfile = PRIVATE/f'{first}-key.json'
    if not keyfile.exists():
        labels = ['candidate_'+letter for letter in rng.sample('ABCDEFGHJKLMNPQRSTUVWXYZ',2)]
        s.dump(keyfile,dict(zip(rng.sample(labels,2),rng.sample(ARMS,2))))
    key = s.load(keyfile)
    folder = OUT/f'chapters-{first}-{first+1}'
    folder.mkdir(exist_ok=True)
    history = [s.load(PRIVATE/f'{first}-{arm}-history.json')['block'] for arm in ARMS]
    assert history[0]==history[1]
    note = '\n\nСправка к началу первой главы для сверки, вне перевода.\n'+history[0] if history[0] else ''
    texts = {k:versions[v] for k,v in key.items()}
    texts['source'] = [flatten(p) for p in source.values()]
    for name,pair in texts.items():
        path = folder/(name+'.txt')
        body = '\n\n'.join('\n'.join(ps) for ps in pair)
        trial.save(path,body+(note if name=='source' else '')+'\n')
        assert path.read_text(encoding='utf-8').removesuffix('\n').removesuffix(note if name=='source' else '')==body
    order = ', затем '.join(k+'.txt' for k in key)
    prompt = f'Сопоставь два русских перевода двух последовательных глав. Сначала прочти {order}. Буквы случайны. Напиши отчёт по-русски. Оцени каждый вариант самостоятельно, затем сравни их по главам и в целом. Совпадающие места равноценны.\n\n'+trial.JUDGE.split('\n\n',1)[1]
    prompt += '\n\nВ каждом варианте отдельно проверь переход между главами, имена и их формы, обращения, титулы, ты и вы, термины, голоса и перекличку реплик. Учитывай справку в конце source.txt как более ранний контекст. Не домысливай события пропущенных глав. Укажи, какие выводы недоступны.'
    trial.save(folder/'prompt.txt',prompt)
    print('Ready',folder,sum(p.stat().st_size for p in folder.iterdir()),'bytes',flush=True)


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
    start = time.monotonic()
    with ThreadPoolExecutor(4) as checks, ThreadPoolExecutor(3) as editors, ThreadPoolExecutor(4) as workers:
        for batch in (STARTS[:2],STARTS[2:]):
            pending = []
            for first in batch:
                source = {n:sections(n) for n in (first,first+1)}
                jobs = {arm:workers.submit(run,first,arm,source) for arm in ARMS}
                pending.append((first,source,jobs))
            for args in pending:
                bundle(*args)
                print('Elapsed',round(time.monotonic()-start,2),flush=True)
