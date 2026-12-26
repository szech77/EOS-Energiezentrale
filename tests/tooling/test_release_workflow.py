"""Anyone with write access starts a release; only a commit whose CI passed is published."""
from pathlib import Path

import pytest
import yaml

from tools import release

ROOT = Path(__file__).resolve().parents[2]
SHA = 'a' * 40
CI = '.github/workflows/ci.yml'


class Runs:
    """GitHub API double: CI runs of one commit and the jobs of each run."""

    def __init__(self, runs, jobs):
        self.runs, self.jobs = runs, jobs
        self.paths = []

    def request(self, path, method='GET', data=None):
        self.paths.append((method, path))
        if path.startswith('/actions/workflows/ci.yml/runs?'):
            return {'workflow_runs': self.runs}
        run = int(path.split('/')[3])
        return {'jobs': self.jobs.get(run, [])}


def run(number, *, branch='main', event='push', sha=SHA, path=CI):
    return {'id': number, 'head_sha': sha, 'head_branch': branch, 'event': event, 'path': path}


def required(conclusion):
    return [{'name': 'Tests', 'conclusion': 'success'}, {'name': 'Required checks', 'conclusion': conclusion}]


@pytest.mark.parametrize('branch, channel', [('main', 'stable'), ('main', 'rc'), ('feature/backup', 'dev'),
                                             ('bug/fix', 'dev'), ('bugfix/x.y', 'dev')])
def test_a_commit_with_passed_required_checks_may_be_released(branch, channel):
    github = Runs([run(7, branch=branch)], {7: required('success')})
    assert release.checked_source(github, SHA, branch, channel) == 7
    assert all(method == 'GET' for method, _ in github.paths)


def test_the_cleanup_dispatch_run_of_a_working_branch_counts():
    github = Runs([run(8, branch='feature/x', event='workflow_dispatch')], {8: required('success')})
    assert release.checked_source(github, SHA, 'feature/x', 'dev') == 8


def test_a_later_passing_run_counts_when_an_earlier_one_failed():
    github = Runs([run(9), run(8)], {9: required('failure'), 8: required('success')})
    assert release.checked_source(github, SHA, 'main', 'stable') == 8


@pytest.mark.parametrize('runs, jobs', [
    ([], {}),
    ([run(1)], {1: required('failure')}),
    ([run(1)], {1: required(None)}),
    ([run(1)], {1: [{'name': 'Tests', 'conclusion': 'success'}]}),
    ([run(1, event='pull_request')], {1: required('success')}),
    ([run(1, event='merge_group')], {1: required('success')}),
    ([run(1, branch='feature/other')], {1: required('success')}),
    ([run(1, sha='b' * 40)], {1: required('success')}),
    ([run(1, path='.github/workflows/codeql.yml')], {1: required('success')}),
    ([{**run(1), 'id': '1'}], {1: required('success')}),
    ([None, 'run'], {}),
], ids=['no_run', 'failed', 'running', 'no_required_job', 'pull_request', 'merge_group', 'other_branch',
        'other_commit', 'other_workflow', 'malformed_id', 'malformed_run'])
def test_without_passed_required_checks_nothing_is_released(runs, jobs):
    with pytest.raises(ValueError, match='required checks'):
        release.checked_source(Runs(runs, jobs), SHA, 'main', 'stable')


@pytest.mark.parametrize('commit, branch, channel', [
    ('a' * 39, 'main', 'stable'), ('A' * 40, 'main', 'stable'),
    (SHA, 'main', 'dev'), (SHA, 'feature/x', 'stable'), (SHA, 'feature/x', 'rc'),
    (SHA, 'other', 'stable'), (SHA, 'feature/', 'dev'), (SHA, 'feature/../main', 'dev'),
    (SHA, 'feature/x y', 'dev'), (SHA, 'v1.0.0', 'stable'), (SHA, 'main', 'beta'), (SHA, None, 'stable'),
], ids=['short_sha', 'upper_sha', 'dev_on_main', 'stable_on_branch', 'rc_on_branch', 'other_branch',
        'empty_name', 'dots', 'space', 'tag_name', 'unknown_kind', 'no_branch'])
def test_an_invalid_source_or_kind_stops_before_any_lookup(commit, branch, channel):
    github = Runs([run(1)], {1: required('success')})
    with pytest.raises(ValueError):
        release.checked_source(github, commit, branch, channel)
    assert github.paths == []


def workflow(name):
    data = yaml.safe_load((ROOT/'.github/workflows'/name).read_text(encoding='utf-8'))
    # PyYAML reads the "on" key as True.
    return data, data[True], data['jobs']


def test_only_a_manual_start_with_write_access_releases():
    data, triggers, jobs = workflow('release.yml')
    # GitHub permits workflow_dispatch only to users with write access.
    assert set(triggers) == {'workflow_dispatch'}
    kind = triggers['workflow_dispatch']['inputs']['kind']
    assert kind['type'] == 'choice' and kind['options'] == list(release.CHANNELS) and kind['required'] is True
    # Without a choice a release candidate is published; stable must be chosen explicitly.
    assert kind['default'] == 'rc'
    # Without a choice only the patch number rises, also for features.
    bump = triggers['workflow_dispatch']['inputs']['bump']
    assert bump['type'] == 'choice' and bump['options'] == list(release.BUMPS) and bump['default'] == 'patch'
    assert data['permissions'] == {'contents': 'read'}
    assert data['concurrency'] == {'group': 'release', 'cancel-in-progress': False}
    # The start itself is the decision; only known dependency advisories need an acceptance.
    assert {key for key, job in jobs.items() if 'environment' in job} == {'dependency_findings'}
    verify = jobs['verify']
    assert verify['if'] == "github.repository == 'Akkudoktor-EOS/EOS-Energiezentrale'"
    assert verify['permissions'] == {'contents': 'read', 'actions': 'read'}
    check = verify['steps'][-1]
    assert 'test "$REF_TYPE" = branch' in check['run'] and 'tools/release.py verify-source' in check['run']
    assert check['env']['COMMIT'] == '${{ github.sha }}' and check['env']['BRANCH'] == '${{ github.ref_name }}'
    assert check['env']['CHANNEL'] == '${{ inputs.kind }}'
    assert 'verify' in jobs['bundle']['needs'] and jobs['publish']['needs'] == ['verify', 'bundle']


def test_the_write_token_job_publishes_the_build_of_the_read_only_bundle_job():
    _, _, jobs = workflow('release.yml')
    bundle, publish = jobs['bundle'], jobs['publish']
    assert 'permissions' not in bundle
    assert any(step.get('run') == 'npm ci --ignore-scripts' for step in bundle['steps'])
    upload = bundle['steps'][-1]
    assert upload['uses'].startswith('actions/upload-artifact@')
    assert upload['with']['name'] == 'release-bundle' and upload['with']['if-no-files-found'] == 'error'
    assert upload['with']['path'].rstrip('/') == release.BUNDLE_DIR
    assert publish['permissions'] == {'contents': 'write'}
    # No package manager or build runs next to the write token.
    assert not any(word in step.get('run', '') + step.get('uses', '')
                   for step in publish['steps'] for word in ('npm', 'setup-node', 'vite'))
    download = next(step for step in publish['steps'] if step.get('uses', '').startswith('actions/download-artifact@'))
    assert download['with'] == {'name': 'release-bundle', 'path': '${{ runner.temp }}/release-bundle'}
    step = next(step for step in publish['steps'] if step.get('id') == 'publish')
    assert '--channel "$CHANNEL" --build "$BUILD" --branch "$BRANCH" --bump "$BUMP"' in step['run']
    assert step['env']['BUMP'] == '${{ inputs.bump }}'
    assert '--bundle-dir "$RUNNER_TEMP/release-bundle"' in step['run']
    assert step['env']['COMMIT'] == '${{ github.sha }}' and step['env']['BUILD'] == '${{ github.run_id }}'
    for job in jobs.values():
        assert job['steps'][0]['with']['persist-credentials'] is False


def test_ci_runs_only_checks_and_never_publishes():
    _, triggers, jobs = workflow('ci.yml')
    assert {'push', 'pull_request', 'merge_group', 'workflow_dispatch', 'schedule'} <= set(triggers)
    assert not {'publish', 'no_release', 'release_decision'} & jobs.keys()
    assert not any('tools/release.py publish' in step.get('run', '')
                   for job in jobs.values() for step in job.get('steps', []))
    # Only the draft cleanup writes, and only to the working branch.
    assert {key for key, job in jobs.items() if (job.get('permissions') or {}).get('contents') == 'write'} == {
        'clean_changelog'}
    assert not any(step.get('uses', '').startswith('actions/upload-artifact@')
                   for step in jobs['frontend']['steps'])
    assert "'stable' || 'dev'" in jobs['release_metadata']['steps'][-1]['env']['CHANNEL']


def test_every_merge_on_main_is_checked_completely():
    concurrency = yaml.safe_load((ROOT/CI).read_text(encoding='utf-8'))['concurrency']
    assert concurrency['group'] == ("ci-${{ github.workflow }}-${{ github.event_name }}-"
                                    "${{ github.ref == 'refs/heads/main' && github.run_id || github.ref }}")
    assert concurrency['cancel-in-progress'] == "${{ github.ref != 'refs/heads/main' }}"


@pytest.mark.parametrize('name', ['ci.yml', 'codeql.yml', 'release.yml'])
def test_workflow_scripts_receive_expressions_only_through_the_environment(name):
    # An expression in run: is pasted into the shell script before it runs (template injection).
    jobs = yaml.safe_load((ROOT/'.github/workflows'/name).read_text(encoding='utf-8'))['jobs']
    for key, job in jobs.items():
        for step in job.get('steps', []):
            assert '${{' not in step.get('run', ''), (key, step.get('name'))
