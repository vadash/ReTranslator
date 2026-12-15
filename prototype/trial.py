"""Disposable. From the fixture repo run python <path>/trial.py tmp/guidance-aliases.json.
Supply a private JSON object mapping source forms to Russian spellings. Keep tmp local.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
from secrets import SystemRandom
import shutil
import subprocess
import sys
import tempfile
import time

SOURCE = Path('tmp/witch-cn-chapters-0001-0003.txt')
SPANS = [(2, 69, 78), (3, 89, 97), (3, 108, 115)]
SELECTOR = 'opencode-go/deepseek-v4.1-flash'
EFFORTS = {
    'opencode-go/deepseek-v4.1-flash':'high',
    'opencode-go/hy4-flash':'high',
    'opencode-go/muse-ember-1.1-free':'max',
}
OMP = shutil.which('omp')
SETTINGS = {
    'retry': {'enabled': False, 'modelFallback': False, 'usageAwareFallback': False},
    'contextPromotion': {'enabled': False}, 'advisor': {'enabled': False},
    'features': {'unexpectedStopDetection': 'none'}, 'secrets': {'enabled': 'off'},
    'compaction': {'enabled': False}, 'autolearn': {'autoContinue': False},
    'disabledProviders': ['ollama', 'claude-plugins', 'codex', 'claude'],
}
BASE = '''Переведи художественный отрывок с китайского на естественный литературный русский. Передай смысл, все детали, образы, голос автора и персонажей, тон, неоднозначность и намеренные повторы. Сохрани силу грубых выражений. Не добавляй сведений, пояснений или оценок от себя. Идиомы передавай по смыслу. Можно перестраивать предложения без потерь.
Оформляй прямую речь по правилам русской пунктуации. В диалоге ставь длинное тире, для цитат используй «ёлочки» и вложенные „лапки“. Пиши ё последовательно. Выбирай обращения, титулы, ты и вы по отношениям, положению и речи персонажей. Соблюдай словарь с учётом склонения. Для китайских имён используй систему Палладия, для западных имён в фэнтези восстанавливай правдоподобное звучание.
Переводи только содержимое <source>. Сохраняй порядок изложения. Деление на абзацы должно быть естественным для русской прозы. Можно разбивать исходный абзац или объединять соседние. Реплику после самостоятельного повествовательного текста начинай с нового абзаца. Каждый русский абзац начинай с новой строки. Верни только перевод без заголовков и комментариев.'''
MARKS = '''Перед переводом каждого исходного абзаца сохрани его метку. Она относится ко всем строкам до следующей метки. Если объединяешь соседние исходные абзацы в один, вместо их меток поставь одну метку диапазона, например [C0001_P001-P002]. Не повторяй метку при разбиении абзаца.'''
GUIDANCE = '''Проверь про себя, как фраза звучит по-русски. Освободи её от калек и канцелярита, если они чужды говорящему. В обычной речи «он кивнул» звучит естественнее, чем «он произвёл кивок», а в указе «настоящим повелеваю» уместно. Сохраняй ритм и нарочитые шероховатости. Испуганное «Я… я не знаю» не приглаживай до «Не знаю». Следи за интонацией реплик и дистанцией между собеседниками. Не меняй имя на «юношу» ради разнообразия и не объясняй намёк за автора.'''
JUDGE = '''Сопоставь два русских перевода трёх отдельных отрывков. Сначала прочти {first}, затем {second}. Напиши отчёт по-русски. Буквы условны. Оцени каждый текст самостоятельно, затем сравни их по каждому отрывку. Совпадающие фрагменты считай равноценными. Не додумывай события между отрывками.

Сначала оцени русскую прозу без опоры на оригинал. Насколько естественны синтаксис, ритм и диалог? Как звучат рассказчик и разные персонажи? Убедительны ли обращения, переходы между регистрами и повторы? Где прерывается погружение? Приведи точные цитаты удачных и слабых мест, укажи букву и отрывок. Сама по себе буквальность, длина или красочность преимущества не даёт.

Проверь, где кончается повествование и начинается реплика. Сохранились ли паузы и смены говорящего? Отметь удачные и неудачные границы абзацев. Проследи, кто совершает действие, что его вызывает и в каком порядке следуют слова и жесты. Укажи, где текст допускает несколько толкований. Оцени обращения в каждой сцене с учётом отношений конкретных собеседников.

Затем независимо сверь каждый вариант с source.txt. Проверь каждый исходный абзац, включая места, где меняется деление на абзацы. Проверь детали, пропуски, домыслы, объяснения от переводчика, смену говорящего, неоднозначность, повторы, образы, термины и связность. Укажи китайскую цитату, её смысл по-русски, соответствующую русскую цитату или место пропуска, суть расхождения и его последствия. Если чтение спорно, укажи альтернативу. Допустимую перестройку фразы и личный вкус отдели от фактической ошибки.

Критическая ошибка меняет смысл на противоположный, добавляет событие, теряет сцену или преждевременно раскрывает личность. Крупная ошибка меняет мотивацию, говорящего, существенную деталь или систематически искажает голос. Мелкая ошибка затрагивает отдельную формулировку, точность или пунктуацию. Обоснуй тяжесть каждого замечания примерами. В конце дай аргументированное попарное сравнение, общий порядок с возможностью ничьей, степень уверенности и причины, по которым даже лучший вариант может оказаться непригодным. Обойдись без баллов.'''


def save(path, value):
    path.write_text(value, encoding='utf-8', newline='\n')


def read_passages():
    lines = SOURCE.read_text(encoding='utf-8-sig').splitlines()
    passages = []
    for chapter, start, end in SPANS:
        heading = next(i for i, line in enumerate(lines, 1) if line.startswith(f'第{chapter:04}章'))
        passages.append({f'[C{chapter:04}_P{i-heading:03}]': lines[i-1].strip() for i in range(start, end+1)})
    return passages


def parse(text, passage):
    spans = []
    ids = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        marker = re.match(r'\[(C\d{4})_P(\d{3})(?:-P(\d{3}))?\]', line)
        if marker:
            chapter, start, end = marker.groups()
            if end and end <= start:
                raise ValueError('Invalid range')
            ids.extend(f'[{chapter}_P{i:03}]' for i in range(int(start), int(end or start)+1))
            spans.append({'id':marker[0], 'paragraphs':[]})
            line = line[marker.end():].strip()
        if not spans or '[' in line or ']' in line:
            raise ValueError('Unexpected text or marker')
        if line:
            spans[-1]['paragraphs'].append(line)
    if ids != list(passage) or not all(s['paragraphs'] for s in spans):
        raise ValueError('Missing, duplicate, reordered or empty source span')
    return spans


def worker(name, role, selector, instructions, prompt, schema=None):
    assert prompt.strip()
    effort = EFFORTS[selector]
    row = dict(role=role, selector=selector, effort=effort)
    with tempfile.TemporaryDirectory() as cwd:
        system = Path(cwd, 'system.txt')
        save(system, instructions)
        args = [OMP, '-p', '--mode', 'json', '--model', selector, '--thinking', effort,
                '--no-tools', '--no-session', '--no-rules', '--no-context-files', '--no-skills',
                '--no-title', '--no-prewalk', '--offline', '--no-extensions', '--cwd', cwd,
                '--config', str(overlay), '--system-prompt', str(system),
                '--append-system-prompt', '', '--max-time', '1200']
        if schema:
            contract = Path(cwd, 'schema.json')
            save(contract, json.dumps(schema))
            args += ['--output-schema', str(contract), '--output-schema-mode', 'strict']
        start = time.monotonic()
        run = subprocess.run(args, cwd=cwd, input=prompt.encode(), capture_output=True, timeout=1260)
        row.update(seconds=round(time.monotonic()-start, 2), exit=run.returncode)
    events = [json.loads(line) for line in run.stdout.split(b'\n') if line.strip()]
    types = [e['type'] for e in events]
    messages = [e['message'] for e in events if e['type']=='message_end' and e['message']['role']=='assistant']
    row.update(served=[m['provider']+'/'+m['model'] for m in messages], stops=[m.get('stopReason') for m in messages],
               terminal=[e.get('isTerminal') for e in events if e['type']=='agent_end'],
               changes=[t for t in types if 'fallback' in t or 'retry' in t or 'model_change' in t],
               usage=[{k:m.get('usage', {}).get(k) for k in ('input','output','cacheRead','cacheWrite','totalTokens')} for m in messages])
    row['errors'] = [m.get('errorMessage') for m in messages if m.get('stopReason')=='error']
    save(private/(name+'.json'), json.dumps(row))
    if row['changes'] or any(s != selector for s in row['served']):
        raise RuntimeError('Unexpected worker identity or retry event')
    assert run.returncode==0 and row['terminal']==[True] and types.count('agent_start')==1, name
    assert messages and all(s in ('stop','toolUse') for s in row['stops']), name
    tools = [e for e in events if e['type']=='tool_execution_end']
    if schema:
        tool, = tools
        d = tool['result']['details']
        assert tool['toolName']=='yield' and tool['isError'] is False and d['status']=='success'
        assert not d.get('schemaOverridden') and d.get('type') in (None,'result')
        return d['data']
    assert not tools and row['stops']==['stop'], name
    text = ''.join(p['text'] for p in messages[0]['content'] if p['type']=='text').strip()
    assert text and re.search('[а-яё]', text, re.I)
    return text


def translate(job):
    arm, scene = job
    passage = passages[scene]
    marked = arm == 'marked'
    source = '\n'.join(f'{tag} {text}' if marked else text for tag, text in passage.items())
    glossary = '\n'.join(f'{cn} — {ru}' for cn, ru in aliases.items() if cn in source)
    prompt = f'<glossary>\n{glossary}\n</glossary>\n<source>\n{source}\n</source>'
    assert all(passage.values())
    name = f'{arm}-{scene+1}'
    path = private/(name+'.txt')
    if not path.exists():
        save(path, worker(name, 'translation', SELECTOR, BASE + ('\n'+MARKS if marked else '') + '\n\n' + GUIDANCE, prompt))
    text = path.read_text(encoding='utf-8')
    if marked:
        spans = parse(text, passage)
        save(private/(name+'.spans'),json.dumps(spans, ensure_ascii=False, indent=2))
        clean = [line for span in spans for line in span['paragraphs']]
        assert clean == [s.strip() for s in re.sub(r'\[C[^]]+\]', '', text).splitlines() if s.strip()]
    else:
        clean = [line.strip() for line in text.splitlines() if line.strip()]
    assert not re.search(r'\[C\d|</?source>', '\n'.join(clean))
    print(f'Accepted scene {scene+1}', flush=True)
    return job, clean


def bundle(folder, scenes):
    folder.mkdir()
    for key, extracts in scenes.items():
        content = '\n\n'.join(f'Отрывок {i}\n'+ '\n'.join(lines) for i, lines in enumerate(extracts, 1))
        save(folder/(key+'.txt'), content+'\n')
    first, second = list(scenes)[1:]
    save(folder/'prompt.txt', JUDGE.format(first=first+'.txt', second=second+'.txt'))
    return sum(p.stat().st_size for p in folder.iterdir())


if __name__ == '__main__':
    passages = read_passages()
    aliases = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8-sig'))
    out = Path(sys.argv[2] if len(sys.argv)>2 else tempfile.mkdtemp(prefix='coverage-', dir='tmp')).resolve()
    private = out/'private'
    private.mkdir(exist_ok=True)
    print(out, flush=True)
    overlay = private/'overlay.yml'
    save(overlay, json.dumps(SETTINGS))
    config = json.loads(subprocess.check_output([OMP, 'config', 'list', '--json', '--config', str(overlay)], cwd=private))
    for group, values in SETTINGS.items():
        if isinstance(values, dict):
            for k,v in values.items():
                assert config[group+'.'+k]['value']==v
    rng = SystemRandom()
    arms = ['marked', 'plain']
    jobs = [(arm, i) for arm in arms for i in range(3)]
    rng.shuffle(jobs)
    start = time.monotonic()
    with ThreadPoolExecutor(3) as pool:
        drafts = dict(pool.map(translate, jobs))
    print('Worker wall seconds', round(time.monotonic()-start, 2))
    key = dict(zip(('candidate_'+c for c in rng.sample('ABCDEFGHJLNPQRSTUVWXYZ', 2)), arms))
    scenes = {'source':[list(p.values()) for p in passages]}
    for label in rng.sample(list(key), 2):
        scenes[label] = [drafts[key[label],i] for i in range(3)]
    print('review', bundle(out/'review', scenes), 'bytes')
    save(private/'key.json', json.dumps(key))
