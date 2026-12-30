"""CI runs each web framework in a job of its own; these keep the split honest.

The FastAPI and Flask jobs pick their tests with ``-m fastapi`` and
``-m flask``, and the Django job takes the rest. Two things can make that lie
without any job failing. A FastAPI test nobody marked runs in the Django job,
against whatever FastAPI pip picked there, and the FastAPI job reports green
without it. And a job that stops testing the floor its extra declares
(``fastapi>=0.100``) lets that promise go untested while every check stays
green -- which is how the floor already stood broken: FastAPI 0.100's own
test client cannot run on the httpx pip installs beside it today.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / '.github' / 'workflows' / 'ci.yml'

#: The marker each framework's tests carry, and the imports that say a test
#: file needs that framework. Starlette is FastAPI's: it moves with it.
FRAMEWORKS = {
    'fastapi': re.compile(
        r"^\s*(from|import) (fastapi|starlette)\b|importorskip\('(fastapi|starlette)'\)",
        re.MULTILINE),
    'flask': re.compile(r"^\s*(from|import) flask\b|importorskip\('flask'\)", re.MULTILINE),
}


def _test_files():
    return sorted(path for path in (ROOT / 'tests').rglob('test_*.py') if path.name != 'test_ci.py')


def _jobs():
    yaml = pytest.importorskip('yaml')
    return yaml.safe_load(WORKFLOW.read_text(encoding='utf-8'))['jobs']


def _floor(extra, package):
    """The lowest version of ``package`` the ``extra`` of pyproject.toml accepts."""
    text = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    block = re.search(rf'^{extra} = \[(.*?)\]', text, re.MULTILINE | re.DOTALL)
    assert block, f'no [{extra}] extra in pyproject.toml'
    found = re.search(rf'"{package}>=([0-9.]+)"', block.group(1))
    assert found, f'the [{extra}] extra declares no floor for {package}'
    return found.group(1)


def _markers_of(job):
    return [step['with']['markers'] for step in job['steps']
            if step.get('uses') == './.github/actions/pytest']


@pytest.mark.parametrize('framework', sorted(FRAMEWORKS))
def test_a_test_file_that_needs_a_framework_carries_its_marker(framework):
    # A file-level check: a file that imports FastAPI and marks only some of
    # its tests still passes. What it catches is the new test file written
    # without the mark at all, which is the likely way to get this wrong.
    unmarked = [path.relative_to(ROOT).as_posix() for path in _test_files()
                if FRAMEWORKS[framework].search(path.read_text(encoding='utf-8'))
                and f'mark.{framework}' not in path.read_text(encoding='utf-8')]
    assert unmarked == [], (
        f'these need {framework} but carry no pytest.mark.{framework}, so the '
        f'{framework} job of CI does not run them: {unmarked}')


def test_the_markers_the_jobs_select_are_the_ones_pyproject_registers():
    text = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    registered = set(re.findall(r'^\s*"(\w+): ', text, re.MULTILINE))
    assert registered == set(FRAMEWORKS)


def test_every_test_runs_in_exactly_one_job():
    # The Django job's expression has to be the complement of the others: a
    # test outside all three would run nowhere, and one inside two would be
    # reported twice under different names.
    jobs = _jobs()
    assert _markers_of(jobs['fastapi']) == ['fastapi']
    assert _markers_of(jobs['flask']) == ['flask']
    assert _markers_of(jobs['django']) == ['not fastapi and not flask']


def test_a_job_runs_every_test_again_on_postgresql():
    # The suite is green on SQLite with the variable missing or misspelt, so
    # the job would be too, having tried nothing: both ends of it are held here.
    from tests import databases
    job = _jobs()['postgresql']
    assert _markers_of(job) == ['']
    assert job['env'].keys() == {'REMOTE_TEST_POSTGRES_URL'}
    assert "os.environ.get('REMOTE_TEST_POSTGRES_URL'" in Path(databases.__file__).read_text(
        encoding='utf-8')
    assert job['services']['postgresql']['image'].startswith('postgres:')


@pytest.mark.parametrize('extra, package, job, key', [
    ('fastapi', 'fastapi', 'fastapi', 'fastapi'),
    ('flask', 'flask', 'flask', 'flask'),
])
def test_each_framework_job_tests_the_floor_its_extra_promises(extra, package, job, key):
    floor = _floor(extra, package)
    tested = [entry[key] for entry in _jobs()[job]['strategy']['matrix']['include']]
    assert floor in tested, (
        f'the [{extra}] extra accepts {package}>={floor}, and CI tests {tested}: '
        f'raise the floor, or test it')


@pytest.mark.parametrize('job, key', [('fastapi', 'fastapi'), ('flask', 'flask')])
def test_each_pinned_version_is_the_one_its_requirements_ask_for(job, key):
    # The label is what a reader sees; the requirements are what pip installs.
    # The job checks the installed version against the label, but only once it
    # runs: this catches a line edited in one place and not the other first.
    for entry in _jobs()[job]['strategy']['matrix']['include']:
        if entry[key] == 'latest':
            continue
        assert f'{key}~={entry[key]}.0' in entry['requirements'].split(), entry


def test_the_mixed_example_is_started_by_a_job_of_its_own():
    # The example is the proof that a Django and a FastAPI service talk
    # through the framework. An example nobody runs stops working
    # without anyone noticing; this keeps CI starting it both ways.
    runs = [step.get('run', '') for step in _jobs()['example']['steps']]
    assert any('pytest examples/django-fastapi/tests' in run for run in runs)
    assert any('docker compose up' in run for run in runs)
    assert any('smoke.py' in run for run in runs)
