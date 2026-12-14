"""Disposable coverage probe. Run python <path>/coverage.py tmp/coverage-... after trial.py."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import sys
import time
import trial

CHECK = '''Сверь каждый китайский абзац с переводом по смыслу. Метки S и T нумеруют абзацы независимо. Найди все абзацы T, где передан смысл каждого S. Допустимы разбиение, объединение и перестройка. Не считай изменение абзацных границ потерей. Для каждого S по порядку верни source (его номер), target (список номеров T, пустой при полном пропуске), missing (дословный фрагмент китайского оригинала, смысл которого отсутствует, весь абзац при полном пропуске или пустая строка без потерь). Проверяй короткие реплики и детали внутри абзацев. Сделай один вызов yield с полным объектом data с полем rows, без отдельных секций.'''
SCHEMA = {'type':'object', 'required':['rows'], 'additionalProperties':False, 'properties':{
    'rows':{'type':'array', 'items':{'type':'object', 'required':['source','target','missing'],
        'additionalProperties':False, 'properties':{'source':{'type':'integer'},
        'target':{'type':'array','items':{'type':'integer'}}, 'missing':{'type':'string'}}}}}}


def check(job):
    name, scene, lines = job
    source = list(passages[scene].values())
    prompt = '\n'.join(f'{tag}{i} {p}' for tag, paras in [('S', source), ('T', lines)] for i,p in enumerate(paras, 1))
    result = trial.private/(name+'.alignment')
    if not result.exists():
        response = trial.worker(name,'source coverage','opencode-go/hy4-flash',CHECK,prompt,SCHEMA)
        trial.save(result, json.dumps(response, ensure_ascii=False, indent=2))
    response = json.loads(result.read_text(encoding='utf-8'))
    assert set(response)=={'rows'} and isinstance(response['rows'], list)
    rows = response['rows']
    assert len(rows)==len(source)
    for i, row in enumerate(rows, 1):
        assert set(row)=={'source','target','missing'} and type(row['source']) is int and row['source']==i
        assert isinstance(row['missing'],str) and isinstance(row['target'],list)
        assert all(type(t) is int and 1<=t<=len(lines) for t in row['target'])
    print(name, 'matches', [r['target'] for r in rows], 'flags', [r['source'] for r in rows if r['missing']], flush=True)


def probe():
    jobs = []
    for scene, passage in enumerate(passages):
        for arm in ('marked','plain'):
            text = (trial.private/f'{arm}-{scene+1}.txt').read_text(encoding='utf-8')
            if arm=='plain':
                lines = [p.strip() for p in text.splitlines() if p.strip()]
            else:
                blocks = trial.parse(text,passage)
                lines = [p for b in blocks for p in b['paragraphs']]
                print('scene',scene+1,'span sizes',[(b['id'],len(b['paragraphs'])) for b in blocks])
            jobs.append((f'check-{arm}-{scene+1}',scene,lines))
    return jobs


def variants(scene, first, last, change):
    passage = passages[scene]
    blocks = json.loads((trial.private/f'marked-{scene+1}.spans').read_text(encoding='utf-8'))
    assert [b['id'] for b in blocks]==list(passage)
    a, b = blocks[first-1], blocks[last-1]
    if change=='continuation':
        assert len(a['paragraphs'])>1
        a['paragraphs'].pop()
    elif change=='whole':
        del blocks[first-1]
    else:
        assert last==first+1
        a['id'] = a['id'][:-1]+'-'+b['id'].split('_')[1]
        if change=='merge':
            a['paragraphs'][-1] += ' '+b['paragraphs'][0]
            a['paragraphs'].extend(b['paragraphs'][1:])
        del blocks[last-1]
    altered = '\n'.join(block['id']+' '+'\n'.join(block['paragraphs']) for block in blocks)
    try:
        trial.parse(altered, passage)
    except ValueError:
        assert change=='whole'
        print(change,'rejected by IDs')
    else:
        assert change!='whole'
        print(change,'accepted by IDs')
    lines = [p for block in blocks for p in block['paragraphs']]
    return 'check-'+change, scene, lines


if __name__=='__main__':
    trial.private = Path(sys.argv[1]).resolve()/'private'
    trial.overlay = trial.private/'overlay.yml'
    passages = trial.read_passages()
    jobs = probe()
    if len(sys.argv)>2:
        jobs = [variants(0,int(sys.argv[2]),int(sys.argv[2]),'continuation'),variants(1,8,8,'whole'),
                variants(2,1,2,'merge'),variants(2,1,2,'loss-in-range')]
    random.SystemRandom().shuffle(jobs)
    start = time.monotonic()
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(check,jobs))
    print('Coverage wall seconds', round(time.monotonic()-start,2))
