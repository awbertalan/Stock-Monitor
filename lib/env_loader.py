import os


def load_env():
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
        os.path.join(here, '.env'),                 # alongside this module
        os.path.join(os.path.dirname(here), '.env') # one level up (project root when env_loader is in lib/)
    ):
        if os.path.exists(candidate):
            env_path = candidate
            break
    else:
        return
    with open(env_path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def scrub(text):
    """`text` as a string with the Millistream token removed. Use it on anything
    that leaves the process: an HTTP response, a state file a page renders.

    urllib's own errors do not quote the URL, but http.client's InvalidURL does:
    its message is the whole request path, token included. The fetchers used to
    hand `str(e)` straight back to the browser, so one malformed `insref` on
    /trades returned the token to whoever asked."""
    s = str(text)
    token = os.environ.get("MILLISTREAM_TOKEN") or ""
    return s.replace(token, "<token>") if len(token) >= 8 else s
