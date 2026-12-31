"""Checks the running compose stack, and breaks it on purpose. Only needs Python.

docker compose up --build --detach --wait
python3 deploy/smoke.py http://localhost:8080 --break
"""

import http.client
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

HOST = urlsplit(sys.argv[1]).netloc
failures = 0


def request(method, path, body=None, headers=None):
    conn = http.client.HTTPConnection(HOST, timeout=20)
    data = json.dumps(body) if body is not None else None
    conn.request(method, path, data, {"Content-Type": "application/json"} | (headers or {}))
    r = conn.getresponse()
    text = r.read().decode()
    conn.close()
    return r.status, dict(r.getheaders()), text


def check(name, good, detail=""):
    global failures
    failures += not good
    print("ok  " if good else "FAIL", name, detail, flush=True)


def compose(*args):
    subprocess.run(["docker", "compose", *args], check=True, capture_output=True)


def create(**extra):
    status, _, text = request("POST", "/api/links", {"url": "https://example.com/smoke"} | extra)
    assert status == 201, (status, text)
    return json.loads(text)


def click(code, n):
    with ThreadPoolExecutor(100) as pool:
        return list(pool.map(lambda _: request("GET", f"/{code}"), range(n)))


def total(code, expected, seconds=30):
    """The number of counted clicks, once it reaches `expected` or time is up."""
    deadline = time.time() + seconds
    while True:
        count = json.loads(request("GET", f"/api/links/{code}/stats")[2])["total"]
        if count >= expected or time.time() > deadline:
            return count
        time.sleep(0.5)


link = create()
code = link["code"]
replies = click(code, 1000)
check("1,000 clicks are all redirected", {r[0] for r in replies} == {302})
instances = {r[1]["x-served-by"] for r in replies}
check("by three instances", len(instances) == 3, str(len(instances)))
count = total(code, 1000)
check("and all counted, once", count == 1000, str(count))

if "--break" in sys.argv:
    compose("kill", "worker")
    click(code, 300)
    compose("start", "worker")
    count = total(code, 1300)
    check("clicks made while the worker was killed are counted later", count == 1300, str(count))

    compose("stop", "redis")
    replies = click(code, 50)
    check("without Redis, links still redirect", {r[0] for r in replies} == {302})
    check("straight from the database", {r[1]["x-cache"] for r in replies} == {"BYPASS"})
    doomed = create(alias="made-without-redis")
    check("and can be made", request("GET", "/made-without-redis")[0] == 302)
    auth = {"Authorization": f"Bearer {doomed['manage_token']}"}
    check("and deleted", request("DELETE", "/api/links/made-without-redis", headers=auth)[0] == 204)
    compose("start", "redis")
    time.sleep(5)
    before = total(code, 10**9, seconds=2)
    click(code, 200)
    count = total(code, before + 200, seconds=45)
    check(
        "once Redis is back, clicks are counted again", count == before + 200, f"{before} + {count - before}"
    )

    compose("stop", "postgres")
    status, headers, _ = request("GET", f"/{code}")
    check("without Postgres, cached links redirect", (status, headers.get("x-cache")) == (302, "HIT"))
    status, _, text = request("GET", "/not-in-the-cache")
    check("and others get a page that says so", status == 503 and "try again" in text.lower(), str(status))
    compose("start", "postgres")
    count = total_after = 0
    for _ in range(60):
        try:
            total_after = total(code, before + 201, seconds=1)
            if total_after >= before + 201:
                break
        except (KeyError, OSError, ValueError):
            time.sleep(1)
    check("and that click is counted afterwards", total_after == before + 201, str(total_after - before))

forged = [
    request("POST", "/api/links", {"url": "https://example.com"}, {"X-Forwarded-For": f"6.6.6.{i}"})[0]
    for i in range(30)
]
check("forged addresses don't get around the limit", 429 in forged, f"{forged.count(201)} of 30 made")

status, _, _ = request(
    "DELETE", f"/api/links/{code}", headers={"Authorization": f"Bearer {link['manage_token']}"}
)
gone = {request("GET", f"/{code}")[0] for _ in range(9)}
check("a deleted link is gone on every instance", status == 204 and gone == {404}, str(gone))

print("FAILED" if failures else "all good")
sys.exit(bool(failures))
