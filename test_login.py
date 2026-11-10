from agent_env import load_agent_secret
import getpass, json, os, urllib.request
email = input("Vinted email: ")
pw = getpass.getpass("Vinted password: ")
secret = os.environ.get("MAC_AGENT_SECRET") or load_agent_secret()
body = json.dumps({"account_id": "test1", "domain": "vinted.fr", "email": email, "password": pw}).encode()
req = urllib.request.Request(
    f"http://127.0.0.1:{os.environ.get('MAC_AGENT_PORT', '43128')}/v1/login", data=body,
    headers={"Content-Type": "application/json", "X-Mac-Agent-Secret": secret})
print(json.load(urllib.request.urlopen(req, timeout=300)))
