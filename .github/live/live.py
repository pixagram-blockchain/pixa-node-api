"""Steps of the live check of the API stack, on the live network.

  reference  a consensus node of the release before (1.31.1), never touched
  operator   the API stack of the release before, upgraded with the README's block pasted into a terminal

The public node is not needed: a node has caught up when its head block is a few seconds old, and what
the upgraded node says is compared with the reference at the same head block.
"""
import datetime, json, os, pty, re, select, subprocess, sys, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor

HOME = os.path.expanduser('~')
SETUPS = {'reference': 'ref_pixacore', 'operator': 'pixacore_container'}
HERE = 'http://localhost'
SUMMARY = os.environ.get('GITHUB_STEP_SUMMARY')


def say(text):
    print(text, flush=True)
    if SUMMARY:
        open(SUMMARY, 'a').write('- ' + text + '\n')


def fail(text):
    say('**FAILED** ' + text)
    sys.exit(1)


def inspect(container, field):
    return subprocess.run(['docker', 'inspect', '-f', field, container], capture_output=True, text=True).stdout.strip()


def rpc(node, method, params=None, timeout=20):
    ip = inspect(SETUPS[node], '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}')
    if not ip:
        raise RuntimeError(f'{node} has no address')
    body = json.dumps({'jsonrpc': '2.0', 'method': method, 'params': {} if params is None else params, 'id': 1}).encode()
    answer = json.load(urllib.request.urlopen(urllib.request.Request(f'http://{ip}:7777', body), timeout=timeout))
    if 'error' in answer:
        raise RuntimeError(f"{node} {method}: {answer['error']['message'][:300]}")
    return answer['result']


def head(node):
    try:
        g = rpc(node, 'database_api.get_dynamic_global_properties', timeout=5)
    except Exception:
        return None
    t = datetime.datetime.fromisoformat(g['time']).replace(tzinfo=datetime.timezone.utc)
    return {'num': g['head_block_number'], 'id': g['head_block_id'], 'irreversible': g['last_irreversible_block_num'],
            'age': (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()}


def restarts(node):
    return inspect(SETUPS[node], '{{.RestartCount}}')


def wait(nodes, minutes=90):
    """until the head block of every node is under 12 seconds old, three times in a row"""
    start, good = time.time(), 0
    while time.time() - start < minutes * 60:
        h = {n: head(n) for n in nodes}
        print(time.strftime('%H:%M:%S', time.gmtime()), ' '.join(f"{n} {x['num']} ({x['age']:.0f} s old)" if x else f'{n} -' for n, x in h.items()), flush=True)
        for n in nodes:
            if restarts(n) not in ('0', ''):
                fail(f'{n} stopped and was restarted {restarts(n)} time(s).')
        good = good + 1 if all(x and x['age'] < 12 for x in h.values()) else 0
        if good == 3:
            say(f"{', '.join(nodes)}: at the head of the chain after {time.time() - start:.0f} seconds, block {max(x['num'] for x in h.values())}.")
            return
        time.sleep(3 if good else 15)
    fail(f"{', '.join(nodes)} did not catch up.")


def readme_block(path):
    text = open(path).read()
    i = text.index('then, for example `https://api.pixagram.com`.')
    b = text.index('```bash\n', i) + 8
    return text[b:text.index('\n```', b)]


def paste(directory, block, minutes=40):
    """types the block into an interactive shell on a terminal, all at once; returns its exit status and output"""
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(directory)
        os.environ.update(PS1='READY> ', TERM='dumb')
        os.execvp('bash', ['bash', '--noprofile', '--norc', '-i'])
    out = b''

    def until(mark, seconds):
        nonlocal out
        end, start = time.time() + seconds, len(out)
        while time.time() < end:
            if select.select([fd], [], [], 1)[0]:
                data = os.read(fd, 65536)
                out += data
                sys.stdout.buffer.write(data); sys.stdout.flush()
                if mark in out[start:]:
                    return
        fail(f'no {mark!r} within {seconds} seconds')

    until(b'READY> ', 20)
    os.write(fd, (block + '\n').encode())
    until(b'READY> ', minutes * 60)      # the prompt comes back once the whole block has ended
    os.write(fd, b'echo "STATUS=$?"\n')
    until(b'READY> ', 20)
    os.write(fd, b'exit\n')
    status = re.findall(rb'STATUS=(\d+)', out)[-1].decode()
    os.waitpid(pid, 0)
    return int(status), out.decode(errors='replace')


def containers():
    out = subprocess.run(['docker', 'ps', '--no-trunc', '--format', '{{.Names}} {{.ID}} {{.Image}}'], capture_output=True, text=True).stdout
    return sorted(x for x in out.splitlines() if not x.startswith(('ref_', 'registry')))


def ask(method, params, timeout=30):
    """as a client: through Caddy and Jussi"""
    body = json.dumps({'jsonrpc': '2.0', 'method': method, 'params': params, 'id': 1}).encode()
    request = urllib.request.Request(HERE, body, {'Content-Type': 'application/json'})
    try:
        return json.load(urllib.request.urlopen(request, timeout=timeout))
    except Exception as e:
        return {'error': {'message': str(e)[:200]}}


def serves_posts():
    r = ask('bridge.get_ranked_posts', {'sort': 'created', 'tag': '', 'limit': 1}, 10).get('result')
    return isinstance(r, list) and len(r) == 1


def step_missing():
    """the images are not on Docker Hub: the block has to end at the pull and leave the old stack alone"""
    before = containers()
    status, _ = paste(f'{HOME}/operator', readme_block(f'{HOME}/operator.new/README.md'))
    after, h = containers(), head('operator')
    print('\n'.join(after))
    if status == 0 or before != after or not h or h['age'] > 30 or not serves_posts():
        fail(f'images missing: status {status}, head {h}, containers before {before}')
    say(f"Images not on Docker Hub: the pasted block ended with status {status}, the old stack kept serving ({len(after)} containers unchanged).")


def questions():
    calls = [('bridge.get_ranked_posts', {'sort': x, 'tag': '', 'limit': 20}) for x in ('created', 'trending', 'hot', 'payout', 'promoted', 'muted')]
    calls += [('bridge.list_communities', {'limit': 100}), ('bridge.get_post', {'author': 'greenmaster', 'permlink': 'guadalajara-4729b5a5'})]
    authors = []
    for x in ('created', 'trending'):
        for p in ask('bridge.get_ranked_posts', {'sort': x, 'tag': '', 'limit': 20}).get('result') or []:
            if p['author'] not in authors:
                authors.append(p['author'])
    for a in authors[:8]:
        calls += [('bridge.get_profile', {'account': a}), ('condenser_api.get_follow_count', [a]), ('bridge.account_notifications', {'account': a, 'limit': 50})]
        calls += [('bridge.get_account_posts', {'sort': x, 'account': a, 'limit': 20}) for x in ('posts', 'comments', 'blog')]
    return calls


def step_record(path):
    """what the old stack answers, kept for the comparison and for the stand-in of the public node"""
    got = [[m, p, ask(m, p)] for m, p in questions()]
    json.dump(got, open(path, 'w'))
    good = sum('result' in a for _, _, a in got)
    print(good, 'of', len(got), 'answers')
    if good < 40:
        fail(f'the old stack answered only {good} of {len(got)} questions')


def step_again(path):
    """the same questions to the upgraded stack; on a live chain some answers move on, so differences are listed"""
    same, other = 0, []
    for m, p, old in json.load(open(path)):
        new = ask(m, p)
        a, b = old.get('result'), new.get('result')
        if a == b and a is not None:
            same += 1
            continue
        label = m + ' ' + json.dumps(p)
        if a is None or b is None:
            other.append(label); print('ERR ', label, str(old.get('error'))[:200], '|', str(new.get('error'))[:200]); continue
        fields = {}
        def walk(x, y, at=''):
            if isinstance(x, dict) and isinstance(y, dict):
                for k in {**x, **y}:
                    walk(x.get(k, '(none)'), y.get(k, '(none)'), at + '.' + k)
            elif isinstance(x, list) and isinstance(y, list):
                if len(x) != len(y):
                    fields.setdefault(at + '#', (len(x), len(y)))
                for i, j in zip(x, y):
                    walk(i, j, at + '[]')
            elif x != y:
                fields.setdefault(at, (str(x)[:60], str(y)[:60]))
        walk(a, b)
        other.append(label); print('DIFF', label, dict(list(fields.items())[:10]))
    say(f'Social answers before and after the upgrade: {same} of {same + len(other)} identical, the others are listed in the log.')


def step_upgrade():
    seen, stop = [], threading.Event()

    def watch():
        while not stop.is_set():
            seen.append((time.time(), bool(head('operator')), serves_posts()))
            time.sleep(5)
    w = threading.Thread(target=watch, daemon=True); w.start()
    start = time.time()
    status, _ = paste(f'{HOME}/operator', readme_block(f'{HOME}/operator.new/README.md'))
    print(f'\nstatus {status}, {time.time() - start:.0f} s')
    if status:
        stop.set(); fail(f'the pasted block ended with status {status}')
    while time.time() - start < 5400 and not (seen[-1][2] and not all(x[2] for x in seen)):
        time.sleep(5)
    stop.set(); w.join()
    ps = subprocess.run(['docker', 'compose', 'ps', '-a'], cwd=f'{HOME}/operator', capture_output=True, text=True).stdout
    print(ps)
    if not seen[-1][2]:
        fail('the social API served no post within 90 minutes')
    node = [t for t, up, _ in seen if not up]; social = [t for t, _, up in seen if not up]
    new = rpc('operator', 'database_api.get_version')
    if new['blockchain_version'] != '1.32.1' or new['hive_revision'] != os.environ['PIXACORE']:
        fail(f'version {new}')
    say(f"Upgrade by the README's block: status 0; the consensus node was away for {node[-1] - node[0]:.0f} seconds, "
        f"the social API for {(social[-1] - social[0]) / 60:.0f} minutes.")


def step_standin(path):
    """answers in place of the public node: the social questions as the old stack answered them, the rest by the reference"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    kept = {(m, json.dumps(p, sort_keys=True)): a for m, p, a in json.load(open(path))} if os.path.exists(path) else {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            q = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            try:
                a = kept.get((q['method'], json.dumps(q['params'], sort_keys=True))) if q['method'].startswith('bridge.') \
                    else {'jsonrpc': '2.0', 'result': rpc('reference', q['method'], q['params']), 'id': 1}
            except Exception as e:
                a = {'error': {'message': str(e)}}
            body = json.dumps(a or {'error': {'message': 'not recorded'}}).encode()
            self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)

        def log_message(self, *a):
            pass
    ThreadingHTTPServer(('127.0.0.1', 9000), Handler).serve_forever()


NEW = {'accounts': {'conversion_power_limit', 'conversion_power_used', 'conversion_power_returns', 'transfer_restricted', 'vote_restricted'},
       'witnesses': {'transfer_blacklist_size', 'vote_blacklist_size'}, 'PXS conversions': {'max_payout'}}
LISTS = [
    ('accounts', 'list_accounts', 'accounts', '', lambda o: o['name'], 'by_name'),
    ('witnesses', 'list_witnesses', 'witnesses', '', lambda o: o['owner'], 'by_name'),
    ('witness votes', 'list_witness_votes', 'votes', ['', ''], lambda o: [o['witness'], o['account']], 'by_witness_account'),
    ('PXS conversions', 'list_pxs_conversion_requests', 'requests', ['1970-01-01T00:00:00', 0], lambda o: [o['conversion_date'], o['id']], 'by_conversion_date'),
    ('PIXA conversions', 'list_collateralized_conversion_requests', 'requests', [''], lambda o: [o['owner'], o['requestid']], 'by_account'),
    ('savings withdrawals', 'list_savings_withdrawals', 'withdrawals', ['1970-01-01T00:00:00', '', 0], lambda o: [o['complete'], o['to'], o['id']], 'by_complete_from_id'),
    ('market orders', 'list_limit_orders', 'orders', ['', 0], lambda o: [o['seller'], o['orderid']], 'by_account'),
    ('escrows', 'list_escrows', 'escrows', ['', 0], lambda o: [o['from'], o['escrow_id']], 'by_from_id'),
]
SINGLE = ['get_dynamic_global_properties', 'get_feed_history', 'get_reward_funds', 'get_witness_schedule', 'get_active_witnesses', 'get_hardfork_properties', 'get_current_price_feed']


def pages(node, method, key, start, nxt, order):
    out = []
    while True:
        got = rpc(node, 'database_api.' + method, {'start': start, 'limit': 1000, 'order': order})[key]
        out += got[1:] if out else got
        if len(got) < 1000:
            return out
        start = nxt(out[-1])


def same_head(nodes, ask):
    """asks both nodes; the answers count only if both had the same head block before and after"""
    for _ in range(60):
        a = [head(n) for n in nodes]
        if all(a) and a[0]['id'] == a[1]['id']:
            with ThreadPoolExecutor(2) as pool:
                got = list(pool.map(ask, nodes))
            b = [head(n) for n in nodes]
            if all(b) and {x['id'] for x in a + b} == {a[0]['id']}:
                return a[0]['num'], got
        time.sleep(.4)
    fail('the two nodes never had the same head block for the length of a question')


def step_compare(node):
    nodes, bad, text = ['reference', node], 0, []
    for name, method, key, start, nxt, order in LISTS:
        num, (a, b) = same_head(nodes, lambda n: pages(n, method, key, start, nxt, order))
        cut = lambda o: {k: v for k, v in o.items() if k not in NEW.get(name, ())}
        diff = [(cut(x), cut(y)) for x, y in zip(a, b) if cut(x) != cut(y)]
        print(f'{name} at block {num}: {len(a)} / {len(b)}, different {len(diff)}')
        fields = {}
        for x, y in diff:
            for k in {**x, **y}:
                if x.get(k) != y.get(k):
                    fields[k] = fields.get(k, 0) + 1
        if diff:
            print('    fields that differ:', fields)
        for x, y in diff[:2]:
            print('   ', {k: (str(x.get(k))[:80], str(y.get(k))[:80]) for k in {**x, **y} if x.get(k) != y.get(k)})
        bad += len(diff) + abs(len(a) - len(b))
        text.append(f'{len(a)} {name}')
    for method in SINGLE:
        num, (a, b) = same_head(nodes, lambda n: rpc(n, 'database_api.' + method))
        print(f'{method} at block {num}:', 'same' if a == b else {k: (a.get(k), b.get(k)) for k in set(a) | set(b) if a.get(k) != b.get(k)})
        bad += a != b
    if not len(text) or text[0].startswith('0 ') or text[1].startswith('0 '):
        fail('nothing was compared')
    if bad:
        fail(f'{node} differs from the reference in {bad} places')
    say(f"State of {node} compared with the 1.31.1 node: {', '.join(text)} and {len(SINGLE)} single answers, all the same.")


globals()['step_' + sys.argv[1]](*[int(x) if x.isdigit() else x for x in sys.argv[2:]]) if sys.argv[1] != 'wait' else wait(sys.argv[2:])
