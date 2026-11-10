from agent_env import load_agent_secret
import getpass, json, urllib.request, uuid

url = input("Vinted item URL: ").strip()
secret = load_agent_secret()
body = json.dumps({"request_id": uuid.uuid4().hex, "item_url": url}).encode()
req = urllib.request.Request(
    "http://127.0.0.1:43128/v1/prepare", data=body, method="POST",
    headers={"Content-Type": "application/json", "X-Mac-Agent-Secret": secret},
)
print(json.dumps(json.load(urllib.request.urlopen(req, timeout=300)), indent=2, ensure_ascii=False))
