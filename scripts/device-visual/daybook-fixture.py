"""手账可重复验收：仅回环地址、临时目录、无模型和后台任务。"""
import asyncio
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

home = Path(__file__).resolve().parents[2] / 'aion-chat'
sys.path.insert(0, str(home))
tmp = tempfile.TemporaryDirectory(prefix='daybook-proof-')
root = Path(tmp.name).resolve()
os.environ.update(AIONSHOME_DATA_DIR=str(root/'data'), AIONSHOME_LIFE_DIARY_ROOT=str(root/'diary'),
                  AIONSHOME_STEWARD_ID='proof')
import config
import database
assert all(Path(p).resolve().is_relative_to(root) for p in (config.DATA_DIR, config.DB_PATH, database.DB_PATH))
import daybook
import life_diary
import steward
from routes import capabilities, life_diary as routes

assert life_diary.diary_root().resolve().is_relative_to(root)
asyncio.run(database.init_db())
app = FastAPI()
app.include_router(routes.router)
app.include_router(capabilities.router)
app.mount('/static', StaticFiles(directory=home/'static'))
app.mount('/public', StaticFiles(directory=home.parent/'public'))


@app.get('/chat')
def shell():
    return FileResponse(home/'static'/'chat.html')


async def no_model(*args):
    raise AssertionError('校样禁止调用模型')


life_diary._call_model = no_model
today = date.today()
for i in range(55):
    d = today - timedelta(days=i)
    fields = {'today_keywords': [['冬阳', '旧票根', '红茶'], ['夜雨', '栗子'], ['薄荷']][i % 3],
              '完成': ['早上给窗边的植物浇了水。午后整理书桌，发现去年夹在书里的一张电影票。'],
              '小开心': ['票根背面有一行铅笔字：“散场以后，去吃碗热面。”'],
              '元宝记录': ['元宝把两片银杏叶夹进书里，说要给春天留一封信。'],
              '自由记录': ['窗外的梧桐树落了最后一片叶子。过了很久，风才把它吹到台阶下面。' * 5],
              'exercise_type': [daybook.SPORTS[i % 6], daybook.SPORTS[(i+1) % 6]]}
    path = life_diary.file_for(str(d))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(daybook.update('', str(d), fields), 'utf8')
path = steward.transaction_root()/str(today)[:7]/(str(today)+'.md')
path.parent.mkdir(parents=True)
path.write_text(f'> 今天经期开始 <!-- period:start:{today} --> <!-- source:test -->\n', 'utf8')
uvicorn.run(app, host='127.0.0.1', port=18746, access_log=False)
