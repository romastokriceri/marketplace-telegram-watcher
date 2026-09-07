import sqlite3
c1 = sqlite3.connect("data/access.db")
print("USERS:")
for row in c1.execute("SELECT chat_id, username, role, active FROM users"):
    print(row)
c2 = sqlite3.connect("data/watches.db")
print("WATCHES BY OWNER:")
for row in c2.execute("SELECT owner_chat_id, COUNT(*) FROM watches GROUP BY owner_chat_id ORDER BY 2 DESC"):
    print(row)
print("KLEINANZEIGEN URLS:")
for row in c2.execute("SELECT id, url FROM watches WHERE platform=" + chr(39) + "kleinanzeigen" + chr(39)):
    print(row)
