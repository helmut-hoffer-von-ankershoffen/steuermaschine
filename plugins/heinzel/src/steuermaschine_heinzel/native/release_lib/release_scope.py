"""Semantic validator for the generated Core release commit: only version edits and changelog prose may differ from its base.

`validate` takes immutable blobs from its caller, `validate_generated_release` reads them from a clone. Nothing here
executes candidate Python or interprets the changelog.
"""

import ast
from copy import deepcopy
import json
import re
import tomllib

from ..queue_lib import core_policy

# [0-9], not \d: \d matches any Unicode digit; ASCII-only like Core scripts/release_candidate.py
VERSION = re.compile(r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:rc[1-9][0-9]*)?')  # NOSONAR
"""A Core release version: the final X.Y.Z or its release candidate X.Y.ZrcN (N from 1, no leading zero), as Core's."""
# [0-9], not \d: \d matches any Unicode digit; ASCII-only like Core scripts/release_candidate.py
FINAL = re.compile(r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)')  # NOSONAR
PLUGIN = 'agent-skills/.claude-plugin/plugin.json'
ACCEPTANCE = 'scripts/acceptance/run_acceptance.py'
SCOPE = frozenset({'CHANGELOG.md', PLUGIN, 'copier.yml', 'pyproject.toml', ACCEPTANCE, 'uv.lock'})


def order(version):
    """PEP 440 order of a canonical version: X.Y.ZrcN sorts before its final X.Y.Z, rc numbers ascend."""
    # [0-9], not \d: \d matches any Unicode digit; ASCII-only like Core scripts/release_candidate.py
    major, minor, patch, rc = re.fullmatch(r'([0-9]+)\.([0-9]+)\.([0-9]+)(?:rc([0-9]+))?', version).groups()  # NOSONAR
    return int(major), int(minor), int(patch), 0 if rc else 1, int(rc or 0)


class ReleaseScopeError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ReleaseScopeError(message)


def paths_from_diff(raw):
    records = raw.split(b'\0')
    require(records[-1] == b'' and len(records) % 2 == 1, 'invalid release diff records')
    paths = set()
    for header, path in zip(records[:-1:2], records[1:-1:2], strict=True):
        require(re.fullmatch(rb':(100644|100755) \1 [0-9a-f]{40} [0-9a-f]{40} M', header),
                'release diff must modify existing regular files with their original modes')
        name = path.decode()
        require(name in SCOPE and name not in paths, 'release diff contains an unsupported path')
        paths.add(name)
    require({'pyproject.toml', 'uv.lock'} <= paths, 'release diff needs project and root lock version updates')
    return paths


def same_value(old, new):
    """Compare parsed values without treating booleans, integers and floats alike."""
    if type(old) is not type(new):
        return False
    if isinstance(old, dict):
        return old.keys() == new.keys() and all(same_value(old[key], new[key]) for key in old)
    if isinstance(old, list):
        return len(old) == len(new) and all(same_value(a, b) for a, b in zip(old, new, strict=True))
    return old == new


def version_metadata(read, version):
    before = tomllib.loads(read('base', 'pyproject.toml').decode())
    after = tomllib.loads(read('head', 'pyproject.toml').decode())
    expected = deepcopy(before)
    project, bump = expected['project'], expected['tool']['bumpversion']
    old = project['version']
    require(project['name'] == 'heinzel' and isinstance(old, str) and VERSION.fullmatch(old)
            and bump['current_version'] == old and old != version, 'protected main release versions disagree')
    require(order(version) > order(old), 'release version does not move forward from protected main')
    project['version'] = bump['current_version'] = version
    require(same_value(expected, after), 'pyproject changed beyond its Core version fields')
    lock = tomllib.loads(read('base', 'uv.lock').decode())
    roots = [package for package in lock['package'] if package['name'] == 'heinzel']
    require(len(roots) == 1 and roots[0]['version'] == old, 'protected main root lock version disagrees')
    roots[0]['version'] = version
    require(same_value(lock, tomllib.loads(read('head', 'uv.lock').decode())),
            'uv.lock changed beyond the Core root version')
    return old


def _unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), 'duplicate plugin metadata keys')
    return result


def _foreground(source):
    module = ast.parse(source)
    policies = [node.value for node in module.body if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == 'FOREGROUND_UI' for target in node.targets)]
    require(len(policies) == 1 and isinstance(policies[0], ast.Dict), 'unsupported acceptance foreground policy')
    return policies[0]


def _row(policy, version, *, optional=False):
    keys = [index for index, key in enumerate(policy.keys) if isinstance(key, ast.Constant) and key.value == version]
    if optional and not keys:
        return None
    require(len(keys) == 1 and ast.dump(policy.values[keys[0]]) == ast.dump(ast.parse('("ui", "serve")', mode='eval').body),
            'acceptance version needs the supported explicit foreground row')
    return policy.keys[keys[0]]


def generated_metadata(read, old, version):
    plugin = json.loads(read('base', PLUGIN), object_pairs_hook=_unique_object)
    require(isinstance(plugin, dict) and plugin.get('version') == old, 'protected main plugin version disagrees')
    plugin['version'] = version
    require(same_value(plugin, json.loads(read('head', PLUGIN), object_pairs_hook=_unique_object)),
            'plugin metadata changed beyond its version')

    def copier_row(value):
        return (f'heinzel_version:\n  type: str\n  default: "{value}" # bumped by the release process\n'
                '  when: false').encode()

    # New plugin templates name the last FINAL release: an rc leaves the default alone, the next final bumps it
    # (the release driver's own rule, release_lib/runner.py _verify_release_generated_files).
    previous_copier = read('base', 'copier.yml')
    copier_from = old
    if not FINAL.fullmatch(old):
        found = re.findall(rb'heinzel_version:\n  type: str\n  default: "([^"\n]*)" # bumped by the release process\n  when: false',
                           previous_copier)
        require(len(found) == 1 and FINAL.fullmatch(found[0].decode()), 'copier needs one final Core version default')
        copier_from = found[0].decode()
    copier_to = version if FINAL.fullmatch(version) else copier_from
    require(previous_copier.count(copier_row(copier_from)) == 1
            and previous_copier.replace(copier_row(copier_from), copier_row(copier_to), 1) == read('head', 'copier.yml'),
            'copier changed beyond its generated Core version')

    before, after = (read(side, ACCEPTANCE) for side in ('base', 'head'))
    old_policy, new_policy = _foreground(before), _foreground(after)
    _row(old_policy, old)
    old_row = _row(old_policy, version, optional=True)
    new_row = _row(new_policy, version)
    if old_row is not None:
        require(before == after, 'acceptance source changed despite an existing supported row')
        return
    # A byte comparison outside the generated literal row also keeps comments,
    # encoding and script metadata out of the release-only edit.
    lines = after.splitlines(keepends=True)
    index = new_row.lineno - 1
    require(lines[index].rstrip(b'\r\n') == f'    "{version}": ("ui", "serve"),'.encode()
            and b''.join(lines[:index] + lines[index + 1:]) == before,
            'acceptance source changed beyond its generated foreground row')


def validate(read, raw, version):
    """Return the previous version and exact modified paths after semantic validation."""
    require(isinstance(version, str) and VERSION.fullmatch(version), 'expected a canonical Core release version')
    paths = paths_from_diff(raw)
    try:
        old = version_metadata(read, version)
        generated_metadata(read, old, version)
    except (KeyError, TypeError, SyntaxError, tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
        raise ReleaseScopeError('invalid generated release metadata') from exc
    return old, paths


def validate_generated_release(clone: str, base: str, head: str, version: str) -> None:
    """Only generated version edits and changelog prose may differ from the trusted base."""
    metadata = {side: core_policy.blobs_at(clone, commit, set(SCOPE))
                for side, commit in (("base", base), ("head", head))}
    raw = core_policy.git_read(clone, "diff", "--raw", "--no-abbrev", "--no-renames", "--ignore-submodules=none", "-z", base, head, "--")
    validate(lambda side, path: metadata[side][path], raw, version)
