"""Підключає тестовий акаунт до oauth_server.py (бекап + перевірка, що кожна заміна знайшла 1 місце)."""
import shutil
import sys
from pathlib import Path

p = Path("oauth_server.py")
s = p.read_text(encoding="utf-8")
if "test_account_ui" in s:
    print("Уже встановлено")
    sys.exit(0)

anchor = '@app.get("/")'
link_old = '<p class="hint">Якщо є 2FA/капча'
link_new = ('<p class="hint"><a href="/vinted/test-account?token={html.escape(token)}">'
            'Тестовий акаунт (збереження для запуску на Mac)</a></p>\n' + link_old)
for label, old in (("anchor", anchor), ("link", link_old)):
    if s.count(old) != 1:
        print(f"FAIL {label}: збігів {s.count(old)}, очікувався 1")
        sys.exit(1)

reg = ('import test_account_ui as _tui\n'
       '_tui.register(app, page=_page, verify_token=verify_token, config=config, domain_hosts=DOMAIN_HOSTS)\n\n\n')
s = s.replace(anchor, reg + anchor).replace(link_old, link_new)
shutil.copy2(p, "oauth_server.py.bak_testacct")
p.write_text(s, encoding="utf-8")
print("OK. Перезапустіть oauth-сервіс.")
