"""一日一页：两个 Markdown 目录的主人视图；居民读取仍只走 life_diary。"""
import hashlib
import re
from datetime import date, timedelta

import life_diary_format as fmt

SPORTS = ('普拉提', '瑜伽', '力量训练', '综合体能', '网球', '其他')
FIELDS = (*fmt.ALLOWED_FIELDS, *fmt.WRITABLE_BLOCKS)
SINGLE_LINE_FIELDS = (*fmt.ALLOWED_FIELDS, '完成')
PERIOD_MAX_SPAN_DAYS = 14
PERIOD = re.compile(r' <!-- period:(start|end):(\d{4}-\d\d-\d\d) -->')
SOURCE = re.compile(r' <!-- source:([^<>\r\n]+) -->$')


def normalize_items(key, items):
    out = []
    single = key in SINGLE_LINE_FIELDS
    for raw in items:
        if single:
            for line in raw.splitlines():
                if line.strip():
                    out.append(line.strip())
        else:
            para = []
            for line in raw.splitlines():
                if line.strip():
                    para.append(line)
                elif para:
                    out.append('\n'.join(para))
                    para = []
            if para:
                out.append('\n'.join(para))
    return out


def revision(text):
    return hashlib.sha256(text.encode()).hexdigest()


def callouts(lines):
    # 旧文件区块间可能没有空行。只认连续引用行，不把后面的手写正文吞进区块。
    pos = 0
    while pos < len(lines):
        if not fmt.CALLOUT_RE.match(lines[pos]):
            pos += 1
            continue
        end = pos + 1
        while end < len(lines) and lines[end].startswith('>') and not fmt.CALLOUT_RE.match(lines[end]):
            end += 1
        yield pos, end, lines[pos:end]
        pos = end


def parse(text, day):
    lines = text.lstrip('\ufeff').splitlines()
    front, body = fmt.split_frontmatter(lines)
    if lines and lines[0].strip() == '---' and body is lines:
        raise ValueError('日记头部不完整')
    entries = fmt.parse_frontmatter(front)
    values = {}
    for entry in entries:
        key, value = entry['key'], entry['value']
        if key in values and key in (*fmt.ALLOWED_FIELDS, 'date', 'eat_out_note'):
            raise ValueError('日记字段重复')
        values[key] = value.get('items', [value.get('value', '')])
    if values.get('date', [day]) != [day]:
        raise ValueError('日记日期与文件名不一致')
    fields = {k: list(filter(None, values.get(k, []))) for k in fmt.ALLOWED_FIELDS}
    for name in fmt.WRITABLE_BLOCKS:
        fields[name] = []
    for _, _, chunk in callouts(body):
        block = fmt.parse_callout(chunk)
        if not block:
            continue
        name = fmt._block_name_for(block)
        if name not in fmt.WRITABLE_BLOCKS:
            continue
        for para in block['paragraphs']:
            if name == '完成':
                fields[name].extend(re.sub(r'^\d+[.)]\s+', '', line) for line in para)
            elif para:
                fields[name].append('\n'.join(para))
    old = list(filter(None, values.get('eat_out_note', [])))
    if old and ', '.join(old) not in fields['外出就餐']:
        fields['外出就餐'] += [x for x in old if x not in fields['外出就餐']]
    period = ('recorded' if 'menstrual' in values.get('period_status', []) else
              'legacy' if '经期' in values.get('period_phase', []) else '')
    return dict(fields=fields, period=period, revision=revision(text))


def update(text, day, changes):
    """只替换有改动的键和区块，其他行（含未知属性、附件、手写正文）不参与重排。"""
    original = parse(text, day)['fields']
    lines = (text or fmt.new_document(day, {}, [])).lstrip('\ufeff').splitlines()
    if not lines or lines[0] != '---':
        lines = ['---', 'date: ' + day, '---', '', *lines]
    normalized = {}
    for key, items in changes.items():
        if key not in FIELDS or not isinstance(items, list) or not all(
                isinstance(i, str) and i.strip() and len(i) <= 50000 and '\x00' not in i for i in items):
            raise ValueError('栏目内容不正确')
        items = normalize_items(key, items)
        normalized[key] = items
        if original[key] == items:
            continue
        if key in fmt.ALLOWED_FIELDS or key == '外出就餐':
            field = 'eat_out_note' if key == '外出就餐' else key
            stop = lines.index('---', 1)
            pos = next((i for i in range(1, stop) if lines[i].startswith(field + ':')), stop)
            end = pos
            if pos < stop:
                end += 1
                while end < stop and lines[end].lstrip().startswith('- '):
                    end += 1
            lines[pos:end] = fmt._render_value_lines(key, items, 'inline') if items and field == key else []
            if field == key:
                continue
        header = fmt._callout_header(key)
        insert = len(lines)
        for pos, end, chunk in reversed(list(callouts(lines))):
            if chunk[0].strip() != header:
                continue
            del lines[pos:end]
            insert = pos
        if items:
            kind, title, style = fmt.BLOCK_TYPES[key]
            block = dict(kind=kind, title=title, paragraphs=[])
            for item in items:
                fmt._append_item(block, style, item)
            lines[insert:insert] = ([''] if insert and lines[insert-1] else []) + fmt.render_callout(block)
    result = '\n'.join(lines).rstrip('\n') + '\n'
    if parse(result, day)['fields'] != {**original, **normalized}:
        raise ValueError('无法无损保存，请检查换行或原文件格式')
    return result


def append(text, day, fields, blocks):
    current = parse(text, day)['fields']
    changes = {}
    for key, values in [*fields.items(), *((b['kind'], [b['text']]) for b in blocks)]:
        merged = changes.setdefault(key, current[key].copy())
        for item in normalize_items(key, values):
            if item not in merged:
                merged.append(item)
    return update(text, day, changes)


def period_mark(fact, sent):
    """仅接受明确、肯定的本人起止陈述；相对日期以来源消息为准。"""
    if not fact or re.search('没|不|还未|可能|估计|应该|预计|好像|如果|她|朋友|妈妈|女儿|上次|上周|上个|前几天', fact):
        return ''
    fact = re.sub(r'来(月经|大姨妈|例假)了', r'\1来了', fact)
    match = re.fullmatch(
        r'(?:我(?:的)?)?(?P<before>今天|昨天|前天|(?:\d{4}[年-])?\d{1,2}[月-]\d{1,2}[日号]?)?'
        r'(?:我的?)?(?:经期|月经|大姨妈|例假)(?P<after>今天|昨天|前天|(?:\d{4}[年-])?\d{1,2}[月-]\d{1,2}[日号]?)?'
        r'(?P<event>开始|来了|来|第一天|结束|走了|干净|完了)了?[。！!]?', fact.strip())
    if not match or (match['before'] and match['after']):
        return ''
    day = date.fromisoformat(sent)
    when = match['before'] or match['after'] or '今天'
    if when in ('今天', '昨天', '前天'):
        day -= timedelta(days=('今天', '昨天', '前天').index(when))
    else:
        nums = list(map(int, re.findall(r'\d+', when)))
        try:
            explicit = date(*nums) if len(nums) == 3 else date(day.year, *nums)
            if explicit > day and len(nums) == 2:
                explicit = explicit.replace(year=day.year-1)
            if explicit > day:
                return ''
            day = explicit
        except ValueError:
            return ''
    event = 'start' if match['event'] in ('开始', '来了', '来', '第一天') else 'end'
    return f' <!-- period:{event}:{day} -->'


def transaction_lines(path):
    for line in path.read_text('utf8').splitlines():
        if line.startswith('> ') and (source := SOURCE.search(line)):
            yield source[1], line[2:source.start()]


def read_range(start, end, root, steward_root, *, calendar=True, originals=None):
    result = {}
    pattern = f'{start[:7]}/{start}.md' if start == end else '????-??/????-??-??.md'
    for path in root.glob(pattern):
        day = path.stem
        if start <= day <= end and path.parent.name == day[:7] and path.resolve().is_relative_to(root.resolve()):
            result[day] = parse(path.read_text('utf8'), day)
    if not steward_root:
        return result
    events = set()
    pattern = '????-??/????-??-??.md' if calendar else f'{start[:7]}/{start}.md'
    for path in steward_root.glob(pattern):
        if not path.resolve().is_relative_to(steward_root.resolve()):
            continue
        for message_id, fact in transaction_lines(path):
            marker = PERIOD.search(fact)
            if marker and marker.end() == len(fact) and period_mark(fact[:marker.start()], path.stem) == marker[0]:
                events.add((marker[2], marker[1]))
                fact = fact[:marker.start()]
            if start <= path.stem <= end:
                entry = result.setdefault(path.stem, {})
                facts = entry.setdefault('facts', [])
                if originals and message_id in originals:
                    entry.setdefault('originals', {})[str(len(facts))] = originals[message_id]
                facts.append(fact)
    opened = None
    for day, event in sorted(events, key=lambda pair: (pair[0], pair[1] == 'end')):
        if event == 'start':
            opened = day
        elif opened and (date.fromisoformat(day) - date.fromisoformat(opened)).days > PERIOD_MAX_SPAN_DAYS:
            opened = None
        cursor = date.fromisoformat(max(start, opened or day))
        while cursor.isoformat() <= min(end, day):
            result.setdefault(cursor.isoformat(), {})['period'] = 'steward'
            cursor += timedelta(days=1)
        if event == 'end':
            opened = None
    return result
