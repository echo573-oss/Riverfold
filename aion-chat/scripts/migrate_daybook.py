"""只生成原样备份和候选目录，绝不原地切换。"""
import argparse
import hashlib
import json
import re
import shutil
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import daybook
import life_diary_format as fmt


def inventory(root):
    result = {}
    for path in root.rglob('*'):
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError('源目录含链接，需先核对')
        if path.is_file():
            with path.open('rb') as f:
                result[path.relative_to(root).as_posix()] = hashlib.file_digest(f, 'sha256').hexdigest()
    return result


def convert(text, day):
    before = daybook.parse(text, day)
    front, body = fmt.split_frontmatter(text.lstrip('\ufeff').splitlines())
    if not front or not any(line.startswith('date:') for line in front):
        raise ValueError('缺少日期，需核对')
    # 移除旧应用的量化字段，保留附件、手写正文、未知键和经期原始证据。
    omit = {'mood', 'energy', 'anxiety', 'sleep_start', 'sleep_end', 'sleep_quality',
            'exercise_location', 'exercise_class', 'weight', 'eat_out_note'}
    stripped = []
    skipping = False
    for line in front:
        if not line.startswith((' ', '\t', '-')):
            skipping = line.partition(':')[0] in omit
        if not skipping:
            stripped.append(line)
    out = '\n'.join(['---', *stripped, '---', *body]) + '\n'
    out = daybook.update(out, day, {'外出就餐': before['fields']['外出就餐']})
    after = daybook.parse(out, day)
    if before['fields'] != after['fields'] or before['period'] != after['period']:
        raise ValueError('转换前后内容不一致')
    return out


def stage(root, output):
    roots = [root, root.with_name(root.name + '-事务')]
    if not root.is_dir() or any(output.resolve().is_relative_to(p.resolve()) for p in roots):
        raise ValueError('请使用独立的新目录')
    output.mkdir(parents=True, exist_ok=False)
    manifest = {}
    for src in roots:
        if not src.exists():
            manifest[src.name] = None
            continue
        original = output / 'original' / src.name
        manifest[src.name] = inventory(src)
        shutil.copytree(src, original)
        if inventory(original) != manifest[src.name]:
            raise ValueError('备份校验失败')
    (output / 'original.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), 'utf8')
    candidate = output / 'candidate'
    shutil.copytree(output / 'original', candidate)
    count = 0
    for path in (candidate / root.name).rglob('*.md'):
        if not re.fullmatch(r'\d{4}-\d\d-\d\d', path.stem):
            continue
        day = date.fromisoformat(path.stem).isoformat()
        if path.parent != candidate / root.name / day[:7]:
            raise ValueError(f'{day} 不在对应月份目录')
        text = convert(path.read_text('utf8'), day)
        if convert(text, day) != text:
            raise ValueError(f'{day} 重放不一致')
        path.write_text(text, 'utf8', newline='\n')
        count += 1
    if not count or any((inventory(p) if p.exists() else None) != manifest[p.name] for p in roots):
        raise ValueError('没有找到日记或迁移时源目录发生变化')
    (output / 'verified.json').write_text(json.dumps(dict(days=count, files=inventory(candidate)),
                                                      ensure_ascii=False, indent=2), 'utf8')
    return count


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print('模拟转换并验证完成，日记天数：', stage(args.root, args.output))
