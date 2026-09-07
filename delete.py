import sqlite3
c1 = sqlite3.connect("data/access.db")
c1.execute("DELETE FROM users WHERE chat_id = 610667954")
c1.commit()
print("users deleted:", c1.total_changes)
c2 = sqlite3.connect("data/watches.db")
c2.execute("DELETE FROM watches WHERE owner_chat_id = 7676349613")
c2.commit()
print("watches deleted:", c2.total_changes)