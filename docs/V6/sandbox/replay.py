"""Offline V6 design experiment. Run with the repository virtualenv."""
import gzip, json, sqlite3, sys
from pathlib import Path
from urllib.parse import urlsplit, urljoin
from xml.etree import ElementTree
from bs4 import BeautifulSoup

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root.parents[2] / 'backend'))
from services.crawler.extractors import DeterministicExtractor

def read(name):
    return gzip.open(root / (name + '.gz'), 'rt').read()

def verify(rows, scope, *, total=None, more=False, empty=False, previous=0):
    unique = {}
    for url, title in rows:
        if not title.strip() or not url.startswith(scope) or not urlsplit(url).hostname:
            return 'INVALID'
        if unique.setdefault(url, title) != title:
            return 'INVALID'
    n = len(unique)
    if empty and not n and total in (None, 0):
        return 'CONFIRMED_EMPTY'
    if empty or not n or (total is not None and total < n):
        return 'INVALID'
    if more or (total is not None and total > n):
        return 'PARTIAL'
    if previous and n < previous / 2:
        return 'INVALID'
    return 'COMPLETE'

def check(label, actual, expected):
    if actual != expected:
        raise AssertionError((label, actual, expected))
    print('PASS', label, actual)

m = json.loads(read('mozilla.json'))
extract = DeterministicExtractor()
jobs = [extract._extract_greenhouse(x, '') for x in m['jobs']]
rows = [(j.canonical_url, j.title) for j in jobs]
scope = 'https://job-boards.greenhouse.io/mozilla/jobs/'
check('Mozilla unique mapped IDs', len({j.source_job_id for j in jobs}), 129)
check('Mozilla total', verify(rows, scope, total=m['meta']['total']), 'COMPLETE')
check('Duplicate replay', verify(rows+rows, scope, total=129), 'COMPLETE')
for label, sample, options in [
    ('Missing title', [(rows[0][0], '')], {}),
    ('Wrong board', [('https://example.org/jobs/1','Engineer')], {}),
    ('Contradictory empty', rows, {'empty':True}),
    ('Conflicting total', rows, {'total':128}),
    ('Unexplained drop', rows[:3], {'previous':129}),
    ('Conflicting titles', rows+[(rows[0][0],'Other')], {})]:
    check(label, verify(sample, scope, **options), 'INVALID')

py = 'https://www.python.org/jobs/'
html = BeautifulSoup(read('python.html'), 'html.parser')
cards = [(urljoin(py,a['href']),a.get_text(strip=True)) for a in html.select('.listing-company-name a')]
feed = [(x.findtext('link'),x.findtext('title')) for x in ElementTree.fromstring(read('python.rss')).iter('item')]
check('Python HTML and RSS counts', (len(cards),len(feed)), (17,20))
check('RSS-only IDs', sorted(u.split('/')[-2] for u in set(dict(feed))-set(dict(cards))), ['8135','8136','8139'])
check('Recent feed', verify(feed,py,more=True), 'PARTIAL')
check('HTML without independent coverage evidence', verify(cards,py,more=True), 'PARTIAL')
empty = BeautifulSoup(read('empty.html'),'html.parser')
check('37signals', verify([], 'https://37signals.com/', empty='we don’t have any job openings right now' in empty.get_text() and not empty.select('a[href*="/jobs/"]:not([href="/jobs/"])')), 'CONFIRMED_EMPTY')
shell = BeautifulSoup(read('spotify.html'),'html.parser')
check('Spotify loading shell', '0 jobs' in shell.get_text() and 'getting the latest stats' in shell.get_text(), True)
check('Spotify before rendering', verify([], 'https://www.lifeatspotify.com/'), 'INVALID')
check('Lever bare array', verify(json.loads(read('lever.json')), 'https://jobs.lever.co/lever/'), 'INVALID')

pages = [json.loads(read(f'page{i}.json')) for i in range(1,4)]
db = sqlite3.connect(':memory:')
db.executescript('create table stage(run,version,url,title,primary key(run,url)); create table checkpoint(run primary key,version,next);')
def batch(i):
    page = pages[i-1]
    with db:
        db.executemany('insert or ignore into stage values(1,1,?,?)', [(x['url'],x['title']) for x in page['data']])
        db.execute('insert or replace into checkpoint values(1,1,?)',(page['links']['next'],))
batch(1)
saved = db.serialize()
db.close()
db = sqlite3.connect(':memory:')
db.deserialize(saved)
for i in (2,3):
    check('Resume page',db.execute('select next from checkpoint where run=1 and version=1').fetchone()[0], f'https://www.arbeitnow.com/api/job-board-api?page={i}')
    batch(i)
batch(3)
staged = db.execute('select url,title from stage').fetchall()
check('Uninterrupted vs restored IDs', set(dict(staged)) == {x['url'] for p in pages for x in p['data']}, True)
check('Unique after replay',len(staged),900)
check('Arbeitnow single-host scope',verify(staged,'https://www.arbeitnow.com/jobs/',more=True),'INVALID')
regional = tuple('https://www.arbeitnow.' + suffix + '/jobs/' for suffix in ['com','co.uk','fr','ch','nl'])
check('Arbeitnow page 4 still pending',verify(staged,regional,more=bool(pages[-1]['links']['next'])), 'PARTIAL')

def reconcile(active, baseline, outcome, sample):
    if outcome == 'COMPLETE':
        return set(dict(sample)), len(dict(sample))
    if outcome == 'PARTIAL':
        return active | set(dict(sample)), baseline
    return active, baseline

old = set(dict(rows[:-1])) | {'previous'}
for outcome,sample in [('PARTIAL',rows[-1:]),('INVALID',rows[:1]),('CONFIRMED_EMPTY',[]),('COMPLETE',rows)]:
    state = reconcile(old,129,outcome,sample)
    expected = {'COMPLETE':set(dict(rows)), 'PARTIAL':old | {rows[-1][0]}}.get(outcome,old)
    check(outcome+' inventory and baseline',state == (expected,129),True)
    check(outcome+' replay',reconcile(*state,outcome,sample)==state,True)

# Negative control. A unique job key alone cannot protect checkpoint progress.
before = db.execute('select next from checkpoint').fetchone()[0]
batch(2)
after = db.execute('select next from checkpoint').fetchone()[0]
print('FAIL stale continuation must preserve checkpoint' if before != after else 'PASS stale continuation', before, '->', after)
db.close()
