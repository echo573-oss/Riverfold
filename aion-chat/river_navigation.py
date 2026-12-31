"""《河》旧版目录文件 river_navigation.json 的读写格式。

目录的权威来源已经是数据库（narrative/store.py 的卷与主题表）；这里只供一次性迁入
（narrative/legacy.py）读取旧文件，以及从手稿 Markdown 解析卷目与回声索引，不再被页面或续写读取。
"""
import json
import os
import re
import tempfile
from pathlib import Path


CHAPTER_KEY = r"(?:RAW-\d+|\d+|DIGEST)-RIVER-\d+"
VOLUME = re.compile(r"^#\s+(第[^｜]+卷｜.+)$")
HEADING = re.compile(rf"^##\s+({CHAPTER_KEY})\s*[｜|]", re.I)
ECHO = re.compile(rf"^\s*-\s+\[\[[^#\]\n]+#({CHAPTER_KEY})\s*[｜|]\s*(.+?)\]\]\s*$", re.I)


def extract_navigation(book: str, echo: str) -> dict:
    volumes = []
    seen = set()
    for line in book.splitlines():
        if match := VOLUME.fullmatch(line):
            volumes.append({"title": match[1].strip(), "keys": []})
        elif volumes and (match := HEADING.match(line)):
            key = match[1].upper()
            if key in seen:
                raise ValueError(f"卷目出现重复手稿编号：{key}")
            seen.add(key)
            volumes[-1]["keys"].append(key)
    themes = []
    for line in echo.splitlines():
        if line.startswith("## "):
            themes.append({"title": line[3:].strip(), "entries": []})
        elif themes and (match := ECHO.fullmatch(line)):
            themes[-1]["entries"].append({"key": match[1].upper(), "title": match[2]})
        elif themes and line.lstrip().startswith("- [["):
            raise ValueError(f"无法识别回声链接：{line.strip()}")
    if not volumes or not all(v["keys"] for v in volumes) or not themes or not all(t["entries"] for t in themes):
        raise ValueError("卷目或回声索引缺少可识别条目；未更新现有导航")
    return {"volumes": volumes, "themes": themes}


def load_navigation(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"volumes": [], "themes": []}
    if not isinstance(data, dict) or not all(isinstance(data.get(k), list) for k in ("volumes", "themes")):
        raise ValueError("《河》导航文件格式不正确")
    def valid_group(group, field):
        return (isinstance(group, dict) and isinstance(group.get("title"), str)
                and isinstance(group.get(field), list))
    if not all(valid_group(v, "keys") and all(isinstance(key, str) for key in v["keys"]) for v in data["volumes"]):
        raise ValueError("《河》卷目格式不正确")
    if not all(valid_group(t, "entries") and all(
        isinstance(e, dict) and isinstance(e.get("key"), str) and isinstance(e.get("title"), str)
        for e in t["entries"]
    ) for t in data["themes"]):
        raise ValueError("《河》回声索引格式不正确")
    return data


def write_navigation(path: Path, data: dict) -> None:
    # 先完整写好再替换，避免读到半份索引。
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
