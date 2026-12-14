"""The wiki has to be true, and only a check can keep it true.

`.context/` carries the one thing an agent -- or a new maintainer -- cannot
recover from the code: *why* each decision is what it is. That value is
entirely destroyed by staleness, because a state file that is out of date is
worse than no state file at all: it is believed.

This module is what makes it trustworthy. Every assertion here replaced a
piece of documentation that was being maintained by hand and had already
drifted: a file map that listed modules that no longer existed and missed ones
that did, a state file dated three weeks before the code it described, and a
change log whose cumulative numbers were measured from the wrong commit.

The rule these encode: documentation that cannot be checked will eventually
lie, so either a check covers it or it does not belong in a wiki an agent is
told to trust.
"""
import ast
import datetime
import pathlib
import re
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGE = ROOT / 'remote_framework'
CONTEXT = ROOT / '.context'
LOGIC = CONTEXT / 'logic'
STATE = CONTEXT / 'state' / 'STATE.md'
INDEX = CONTEXT / 'INDEX.md'

#: Modules that are deliberately not the subject of a flow document. Each one
#: is a leaf with nothing to explain beyond its own docstring; a flow document
#: for it would be a paraphrase of the code, which is the kind of prose that
#: rots. This list is short on purpose.
NOT_A_FLOW = {
    'remote_framework/logging.py',        # a getLogger() wrapper, and says so
    'remote_framework/utils/serializers.py',   # aliases of codec.py, kept for imports
}

#: Modules that predate the rule that a module explains itself. The list may
#: only ever shrink: a new module without a docstring fails the test below.
#: Tracked as technical debt in STATE.md.
UNDOCUMENTED = {
    'remote_framework/backends/auth/base.py',
    'remote_framework/backends/auth/basic.py',
    'remote_framework/backends/auth/exceptions.py',
    'remote_framework/backends/auth/jwt.py',
    'remote_framework/backends/auth/oauth.py',
    'remote_framework/backends/auth/token.py',
    'remote_framework/backends/base.py',
    'remote_framework/manager.py',
    'remote_framework/models.py',
    'remote_framework/query.py',
    'remote_framework/utils/__init__.py',
}


def modules():
    return sorted(p.relative_to(ROOT).as_posix()
                  for p in PACKAGE.rglob('*.py'))


def logic_files():
    return sorted(LOGIC.glob('*.md'))


def wiki_text():
    return '\n'.join(p.read_text(encoding='utf-8') for p in logic_files())


def git(*args):
    """Run git, or return ``None`` when there is no usable repository."""
    try:
        result = subprocess.run(['git', *args], cwd=ROOT, text=True,
                                capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):  # pragma: no cover
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


class TestEveryModuleIsAccountedFor:
    def test_each_one_is_named_by_a_flow_document(self):
        """A module no flow document mentions is a module nobody can find.

        This is what a hand-maintained file map was for, and the file map was
        wrong within one session of being written -- it is derivable, so it
        should be derived.
        """
        text = wiki_text()
        missing = [module for module in modules()
                   if module not in NOT_A_FLOW
                   and module not in text
                   and pathlib.Path(module).name not in text]

        assert missing == [], (
            'these modules are in no .context/logic document: '
            f'{missing}. Add them to the flow they belong to, or to '
            'NOT_A_FLOW with the reason.')

    def test_the_exemptions_still_exist(self):
        # An exemption for a file that was deleted is how a list like this
        # stops meaning anything.
        gone = [name for name in NOT_A_FLOW | UNDOCUMENTED
                if not (ROOT / name).exists()]

        assert gone == [], f'these exempted files no longer exist: {gone}'


class TestEveryModuleExplainsItself:
    def test_a_new_module_has_a_module_docstring(self):
        """Where a file map used to say what a module is for.

        Beside the code it describes, a docstring cannot drift from it. The
        exemption list is the debt, and it may only shrink.
        """
        silent = [module for module in modules()
                  if module not in UNDOCUMENTED
                  and not ast.get_docstring(
                      ast.parse((ROOT / module).read_text(encoding='utf-8')))]

        assert silent == [], (
            f'these modules have no docstring: {silent}. Say what the module '
            'is for and why it exists.')

    def test_the_debt_list_only_shrinks(self):
        # If a docstring was added, the name has to come off the list, or the
        # list stops being a count of anything.
        fixed = [module for module in sorted(UNDOCUMENTED)
                 if (ROOT / module).exists()
                 and ast.get_docstring(
                     ast.parse((ROOT / module).read_text(encoding='utf-8')))]

        assert fixed == [], (
            f'these modules now have a docstring: {fixed}. Remove them from '
            'UNDOCUMENTED.')


class TestTheWikiIsNavigable:
    def test_every_flow_document_is_listed_in_the_index(self):
        index = INDEX.read_text(encoding='utf-8')
        unlisted = [p.name for p in logic_files() if p.name not in index]

        assert unlisted == [], (
            f'these flow documents are in no index: {unlisted}')

    @pytest.mark.parametrize('field', ['tipo', 'modulo', 'status',
                                       'ultima_sincronizacion'])
    def test_every_flow_document_declares_its_frontmatter(self, field):
        missing = [p.name for p in logic_files()
                   if not re.search(rf'^{field}:', p.read_text(encoding='utf-8'),
                                    re.MULTILINE)]

        assert missing == [], f"these lack '{field}:': {missing}"

    def test_the_index_does_not_point_at_files_that_are_gone(self):
        index = INDEX.read_text(encoding='utf-8')
        broken = [target for target in re.findall(r'\[\[([^\]|]+)\]\]', index)
                  if not (CONTEXT / target).exists()
                  and not (CONTEXT / target.replace('.md', '') ).exists()]

        assert broken == [], f'the index points at nothing: {broken}'


class TestTheStateIsNotOlderThanTheCode:
    """The check that makes the state file worth reading.

    Without it, `ultima_sincronizacion` is a date somebody typed once. With
    it, changing the library without saying what changed fails the build, and
    the fix is one line.
    """

    @staticmethod
    def declared_date():
        match = re.search(r'^ultima_sincronizacion:\s*(\d{4}-\d{2}-\d{2})',
                          STATE.read_text(encoding='utf-8'), re.MULTILINE)
        assert match, 'STATE.md declares no ultima_sincronizacion'
        return datetime.date.fromisoformat(match.group(1))

    def test_it_declares_when_it_was_last_true(self):
        # Not `date.today()`: inside the suite that is TIME_ZONE's date, since
        # django.setup() sets TZ (America/Chicago by default), and for five
        # hours after midnight UTC it is yesterday there. The state file and
        # the commit are dated where their author was. No time zone is more
        # than a day ahead of UTC.
        latest_possible = (datetime.datetime.now(datetime.timezone.utc)
                           + datetime.timedelta(days=1)).date()

        assert self.declared_date() <= latest_possible

    def test_the_library_has_not_changed_since(self):
        # --no-merges: on a pull request CI checks out the merge GitHub made,
        # dated the day the build runs, which says nothing about when the
        # library was last changed.
        last_touched = git('log', '-1', '--no-merges', '--format=%cs', '--',
                           'remote_framework')
        if last_touched is None:
            pytest.skip('no git history for remote_framework/ here '
                        '(a shallow clone, or not a repository)')

        code_date = datetime.date.fromisoformat(last_touched)

        assert self.declared_date() >= code_date, (
            f'remote_framework/ was last changed on {code_date} and STATE.md '
            f'says it was last synchronised on {self.declared_date()}. Say '
            f'what changed, and bump ultima_sincronizacion.')
