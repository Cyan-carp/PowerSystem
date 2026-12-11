"""Release guards that compare two inventories of the same tree.

Pure functions: no git, no Docker, no filesystem. `build-worker.py` feeds the
expected inventory (generated locally by `tree.py`) and the derived snapshot's
manifest; `test_guards.py` exercises the classification offline.

Why split by `must_match`: the snapshot is derived from the previous batch plus a
few reviewed overlays, so a sentence like "this snapshot equals commit X" is false
for the whole tree and will stay false for a while. What must be true is narrower —
every file that reaches the produced artifact has to match. Everything else stays
visible as drift without blocking, so the check can be strict where it matters
today and tighten later.
"""
import re

# Only these paths can change the frontend artifact. Anything outside is deploy
# tooling, tests or documents: they ride along in the snapshot but never enter the
# image, so a mismatch there is recorded instead of blocking the release.
DEFAULT_MUST_MATCH = (
    'stages/04-frontend/src/',
    'stages/04-frontend/public/',
    'stages/04-frontend/index.html',
    'stages/04-frontend/package.json',
    'stages/04-frontend/package-lock.json',
    'stages/04-frontend/vite.config.',
    'stages/04-frontend/tsconfig',
    'stages/04-frontend/postcss.config.',
    'stages/04-frontend/deploy/nginx.conf',
    'stages/04-frontend/Dockerfile',
    'stages/04-frontend/.dockerignore',
)

DIGEST = re.compile(r'^[a-f0-9]{64}$')

# What can reach each service's artifact. Frontend is narrowed because the final image
# only receives `dist`: `deploy/`, tests and docs ride in the build context but never
# land in what nginx serves. The Go and Python stages are taken whole — everything in
# them compiles or is imported, so a coarse guard is the safe one there.
TARGET_GUARDS = {
    'frontend': DEFAULT_MUST_MATCH,
    'api': ('stages/02-backend/',),
    'gateway': ('stages/02-backend/',),
    'agent-rag': ('stages/08-agent-rag/',),
    # Ops imports contracts from 08 and 10, and its build context is the whole snapshot.
    'ops-agent': ('stages/09-ops-agent/', 'stages/08-agent-rag/', 'stages/10-security-agent/'),
    'security-agent': ('stages/10-security-agent/',),
}


def default_must_match(services):
    """Guard exactly the trees that build the services this batch replaces."""
    entries = []
    for service in sorted(services or ()):
        entries.extend(TARGET_GUARDS.get(service, ()))
    return tuple(sorted(set(entries) or set(DEFAULT_MUST_MATCH)))


def guarded(path, must_match=DEFAULT_MUST_MATCH):
    """True when a change to this path can change what the image serves."""
    return any(path == entry or path.startswith(entry) for entry in must_match)


def _row(path, expected, actual):
    if expected is None:
        kind = 'extra'
    elif actual is None:
        kind = 'missing'
    else:
        kind = 'changed'
    return {'path': path, 'kind': kind, 'expected': expected, 'actual': actual}


def classify(expected, actual, must_match=DEFAULT_MUST_MATCH, accepted=None):
    """Split the differences into blocking, accepted and informational.

    expected/actual map ``path -> sha256``. ``accepted`` maps a path to the reason
    a known difference is tolerated; an accepted path still has to be guarded, and
    an acceptance whose difference has disappeared is reported as stale so it can
    be pruned instead of quietly protecting nothing.
    """
    accepted = dict(accepted or {})
    blocking, tolerated, informational = [], [], []
    for path in sorted(set(expected) | set(actual)):
        want, got = expected.get(path), actual.get(path)
        if want == got:
            continue
        row = _row(path, want, got)
        if accepted and path in accepted and guarded(path, must_match):
            row['reason'] = accepted[path]
            tolerated.append(row)
        elif guarded(path, must_match):
            blocking.append(row)
        else:
            informational.append(row)
    drifting = {row['path'] for row in tolerated + blocking + informational}
    stale = [{'path': path, 'reason': reason}
             for path, reason in sorted(accepted.items()) if path not in drifting]
    report = {
        'ok': not blocking,
        'blocking': blocking,
        'accepted': tolerated,
        'informational': informational,
        'stale_acceptance': stale,
        'counts': {
            'expected': len(expected),
            'actual': len(actual),
            'blocking': len(blocking),
            'accepted': len(tolerated),
            'informational': len(informational),
        },
    }
    bad = [p for p, digest in list(expected.items()) + list(actual.items())
           if not isinstance(digest, str) or not DIGEST.fullmatch(digest)]
    if bad:
        report['ok'] = False
        report['blocking'].append({'path': sorted(bad)[0], 'kind': 'invalid_digest',
                                   'expected': None, 'actual': None})
        report['counts']['blocking'] += 1
    return report


def describe(report, limit=8):
    """One line per report, for status files and stdout."""
    counts = report['counts']
    parts = ['expected=%d actual=%d' % (counts['expected'], counts['actual']),
             'blocking=%d accepted=%d informational=%d'
             % (counts['blocking'], counts['accepted'], counts['informational'])]
    if report['blocking']:
        parts.append('drift: ' + ', '.join(
            '%s:%s' % (row['kind'], row['path']) for row in report['blocking'][:limit]))
    if report['stale_acceptance']:
        parts.append('stale_acceptance=%d' % len(report['stale_acceptance']))
    return ' '.join(parts)
