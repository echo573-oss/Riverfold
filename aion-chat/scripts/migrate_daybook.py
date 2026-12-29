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
        # 新格式只是读写视图。检验真实解析路径，不重新序列化历史 Markdown。
        text = path.read_text('utf8')
        front, _ = fmt.split_frontmatter(text.lstrip('\ufeff').splitlines())
        if not any(line.startswith('date:') for line in front):
            raise ValueError(f'{day} 缺少日期，需核对')
        daybook.parse(text, day)
        count += 1
    if not count:
        raise ValueError('没有找到日记')
    files = {}
    for src in roots:
        expected = manifest[src.name]
        if (inventory(src) if src.exists() else None) != expected:
            raise ValueError('校验时源目录发生变化')
        if expected is not None:
            if inventory(candidate / src.name) != expected:
                raise ValueError('候选文件与原件不一致')
            files.update({f'{src.name}/{key}': value for key, value in expected.items()})
    (output / 'verified.json').write_text(json.dumps(dict(days=count, files=files),
                                                      ensure_ascii=False, indent=2), 'utf8')
    return count


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print('原样备份及兼容性校验完成，日记天数：', stage(args.root, args.output))
