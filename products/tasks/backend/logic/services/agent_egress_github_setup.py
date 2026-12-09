import re
import json
from pathlib import Path

GITHUB_READ_HELPER_PATH = "/run/posthog/github-read.py"
_OPERATIONS = frozenset(("pull_request_get", "pull_request_list"))


def github_read_helper(*, relay_name: str, capability_path: str, repositories: dict[str, tuple[str, ...]]) -> str:
    if not re.fullmatch(r"egress-relay-[0-9a-f]{32}", relay_name):
        raise ValueError("Invalid GitHub read relay name")
    if not Path(capability_path).is_absolute():
        raise ValueError("Invalid GitHub read capability path")
    scopes: dict[str, list[str]] = {}
    for repository, operations in repositories.items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("Invalid GitHub read repository")
        if not operations or not set(operations) <= _OPERATIONS:
            raise ValueError("Invalid GitHub read operations")
        scopes[repository.lower()] = sorted(set(operations))
    config = json.dumps(
        {"host": relay_name, "capability": capability_path, "repositories": scopes}, separators=(",", ":")
    )
    return f"""import argparse,json,http.client,signal,sys,time
from pathlib import Path
config=json.loads({config!r})
def fail(code,retry_after=None):
    error={{"error":code}}
    if retry_after is not None:
        error["retry_after"]=retry_after
    sys.stderr.write(json.dumps(error,separators=(",",":"))+"\\n")
    raise SystemExit(1)
class QuietParser(argparse.ArgumentParser):
    def error(self,message):
        fail("invalid_request")
def timeout(signum,frame):
    fail("unavailable")
previous_handler=signal.signal(signal.SIGALRM,timeout)
deadline=time.monotonic()+10
signal.setitimer(signal.ITIMER_REAL,10)
try:
    parser=QuietParser(add_help=False)
    parser.add_argument("operation",choices=("pull_request_get","pull_request_list"))
    parser.add_argument("repository")
    parser.add_argument("number",nargs="?",type=int)
    parser.add_argument("--state",choices=("open","closed","all"),default="all")
    parser.add_argument("--page",type=int,default=1)
    parser.add_argument("--per-page",type=int,default=30)
    args=parser.parse_args()
    repository=args.repository.lower()
    if repository not in config["repositories"] or args.operation not in config["repositories"][repository]:
        fail("denied")
    if args.operation=="pull_request_get":
        if args.number is None or args.number<1 or args.number>=2**31:
            fail("invalid_request")
        request={{"operation":args.operation,"repository":repository,"pull_number":args.number}}
    else:
        if args.number is not None or not 1<=args.page<=100 or not 1<=args.per_page<=100:
            fail("invalid_request")
        request={{"operation":args.operation,"repository":repository,"state":args.state,"page":args.page,"per_page":args.per_page}}
    with Path(config["capability"]).open("rb") as source:
        capability=source.read(8193)
    if not capability or len(capability)>8192 or any(byte<=32 or byte>=127 for byte in capability):
        fail("unavailable")
    body=json.dumps(request,separators=(",",":" )).encode()
    if len(body)>4096:
        fail("invalid_request")
    connection=http.client.HTTPConnection(config["host"],8080,timeout=10)
    try:
        connection.connect()
        if connection.sock is not None:
            connection.sock.settimeout(max(0.001,deadline-time.monotonic()))
        connection.request("POST","/v1/github/read",body=body,headers={{"Authorization":"Bearer "+capability.decode("ascii"),"Content-Type":"application/json","Accept":"application/json"}})
        if connection.sock is not None:
            remaining=deadline-time.monotonic()
            if remaining<=0:
                fail("unavailable")
            connection.sock.settimeout(remaining)
        response=connection.getresponse()
        if response.status==429:
            retry_after=response.getheader("Retry-After")
            if retry_after is None or len(retry_after)>4 or not retry_after.isascii() or not retry_after.isdigit() or int(retry_after)>3600:
                fail("unavailable")
            fail("rate_limited",int(retry_after))
        if response.status!=200:
            fail("unavailable")
        chunks=[]
        size=0
        while True:
            if connection.sock is not None:
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    fail("unavailable")
                connection.sock.settimeout(remaining)
            chunk=response.read1(min(65536,2097153-size))
            if not chunk:
                break
            size+=len(chunk)
            if size>2097152 or time.monotonic()>=deadline:
                fail("unavailable")
            chunks.append(chunk)
    finally:
        connection.close()
    result=json.loads(b"".join(chunks))
    output={{"items":result["items"],"next_page":result.get("next_page"),"incomplete":result["incomplete"]}}
    encoded=json.dumps(output,separators=(",",":" ),ensure_ascii=False).encode("utf-8")
    if len(encoded)>2097152:
        fail("unavailable")
    sys.stdout.write(encoded.decode("utf-8")+"\\n")
except SystemExit:
    raise
except Exception:
    fail("unavailable")
finally:
    signal.setitimer(signal.ITIMER_REAL,0)
    signal.signal(signal.SIGALRM,previous_handler)
"""
