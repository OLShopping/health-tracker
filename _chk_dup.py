import sqlite3
conn = sqlite3.connect('/data/health.db')
print('--- medicine_photos 全表 ---')
for r in conn.execute('SELECT id, medicine_id, filename FROM medicine_photos ORDER BY id'):
    print(r)
print('--- 唯一索引是否存在 ---')
idx = conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='medicine_photos'").fetchall()
print(idx)
