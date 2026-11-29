import sqlite3
from contextlib import closing, contextmanager


@contextmanager
def connection(path):
    # 打开 SQLite 连接并按列名读取结果。正常退出时提交，异常时回滚，最后释放连接。
    with closing(sqlite3.connect(path)) as database, database:
        database.row_factory = sqlite3.Row
        yield database
