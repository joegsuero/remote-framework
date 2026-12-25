"""The documentation site says what the code does, and was built from its sources.

``docs/guide/*.md`` is the source; ``docs/build.py`` writes ``docs/site/``
and the settings table from it. None of this needs Markdown installed: the
page carries a digest of what it was built from, and the other outputs are
plain text compared byte for byte. Every ``python run`` block runs, in a
fresh interpreter with no Django settings, as a reader would paste it.
"""
import ast
import contextlib
import hashlib
import importlib.util
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('docs_build', ROOT / 'docs' / 'build.py')
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)

PAGES = [slug for slug, _ in build.PAGES]
REBUILD = 'Run `python docs/build.py` (pip install -e ".[docs]") and commit what it writes.'


def text(slug):
    return (build.GUIDE / f'{slug}.md').read_text(encoding='utf-8')


class TestTheSiteIsCurrent:
    def test_every_guide_page_is_on_the_site(self):
        assert sorted(p.stem for p in build.GUIDE.glob('*.md')) == sorted(PAGES)

    def test_one_build_is_enough_when_the_settings_table_changes(self, tmp_path, monkeypatch):
        # A new setting rewrites reference.md in the same run that builds the
        # page; the page has to count the reference it wrote, not the one it
        # found, or every settings change needs two builds to pass CI.
        pytest.importorskip('markdown')
        import shutil
        guide, site = tmp_path / 'guide', tmp_path / 'site'
        shutil.copytree(build.GUIDE, guide)
        shutil.copytree(build.SITE, site)
        reference = guide / 'reference.md'
        stale = re.sub(r'^\| `REMOTE_MODEL_REDIS_URL` .*\n', '', reference.read_text(), flags=re.M)
        assert stale != reference.read_text()
        reference.write_text(stale, encoding='utf-8')
        monkeypatch.setattr(build, 'GUIDE', guide)
        monkeypatch.setattr(build, 'SITE', site)
        real_version = build.version()
        monkeypatch.setattr(build, 'version', lambda: real_version)
        monkeypatch.setattr(build, 'ROOT', tmp_path)

        build.main([])

        assert build.main(['--check']) == 0

    def test_the_page_was_built_from_these_sources(self):
        page = (build.SITE / 'index.html').read_text(encoding='utf-8')
        match = re.search(r'<meta name="docs-source-digest" content="([0-9a-f]{64})">', page)
        assert match, 'docs/site/index.html carries no source digest'
        assert match.group(1) == build.digest(), (
            f'docs/site/index.html is older than docs/guide/, docs/build.py, '
            f'docs/template.html or remote_framework/config.py. {REBUILD}')

    def test_every_other_output_is_what_the_build_writes(self):
        stale = [str(path.relative_to(ROOT)) for path, expected in
                 build.outputs(with_html=False).items()
                 if not path.exists() or path.read_text(encoding='utf-8') != expected]
        assert not stale, f'Out of date: {", ".join(stale)}. {REBUILD}'

    def test_the_page_names_the_version_being_documented(self):
        page = (build.SITE / 'index.html').read_text(encoding='utf-8')
        assert f'<span class="v">{build.version()}</span>' in page


class TestTheReference:
    def test_the_settings_table_names_every_setting_the_library_reads(self):
        from remote_framework.config import READ_WITH_A_DEFAULT, known_settings
        table = text('reference')
        missing = sorted(name for name in known_settings() - READ_WITH_A_DEFAULT
                         if f'`{name}`' not in table)
        assert not missing, f'not in the settings table: {", ".join(missing)}'

    def test_every_setting_has_a_meaning(self):
        assert [name for name, _, meaning in build.settings_rows() if not meaning] == []


class TestLinks:
    def test_every_link_between_pages_reaches_a_heading(self):
        broken = []
        for slug in PAGES:
            for page, anchor in re.findall(r'\]\(([a-z-]+)\.md(?:#([a-z0-9-]+))?\)', text(slug)):
                if page not in PAGES:
                    broken.append(f'{slug}.md -> {page}.md')
                elif anchor and anchor not in {a for _, _, a in build.headings(text(page))}:
                    broken.append(f'{slug}.md -> {page}.md#{anchor}')
        assert not broken, f'links to nothing: {"; ".join(broken)}'

    def test_every_link_within_a_page_reaches_one_of_its_headings(self):
        broken = [f'{slug}.md#{anchor}' for slug in PAGES
                  for anchor in re.findall(r'\]\(#([a-z0-9-]+)\)', text(slug))
                  if anchor not in {a for _, _, a in build.headings(text(slug))}]
        assert not broken, f'links to nothing: {"; ".join(broken)}'

    def test_every_link_on_the_built_page_reaches_an_element(self):
        page = (build.SITE / 'index.html').read_text(encoding='utf-8')
        ids = set(re.findall(r'id="([^"]+)"', page))
        assert sorted(set(re.findall(r'href="#([^"]+)"', page)) - ids) == []

    def test_no_two_headings_of_a_page_share_an_anchor(self):
        for slug in PAGES:
            anchors = [a for level, _, a in build.headings(text(slug)) if level > 1]
            assert len(anchors) == len(set(anchors)), slug


class TestTheExamples:
    def test_every_python_block_is_python(self):
        # The blocks that cannot run here (they need a database, a Redis or a
        # Django project) are at least parsed: a typo in one is a reader's
        # SyntaxError. Top-level await is allowed: the async examples use it.
        bad = []
        for slug in PAGES:
            for source in re.findall(r'^```python(?: run)?\n(.*?)^```', text(slug), re.S | re.M):
                try:
                    compile(source, slug, 'exec', flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
                except SyntaxError as error:
                    bad.append(f'{slug}: {error}')
        assert not bad, '; '.join(bad)

    @pytest.mark.parametrize('slug', [s for s in PAGES if build.run_blocks(text(s))])
    def test_the_runnable_examples_run_as_written(self, slug, tmp_path):
        # A fresh interpreter, without the suite's Django settings, from an
        # empty directory: what a reader who pastes the blocks in order gets.
        environment = {k: v for k, v in os.environ.items()
                       if k != 'DJANGO_SETTINGS_MODULE' and not k.startswith('REMOTE_')}
        script = tmp_path / f'{slug}.py'
        script.write_text('\n'.join(build.run_blocks(text(slug))), encoding='utf-8')
        done = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=environment,
                              capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr[-3000:]

    def test_the_two_services_of_the_quickstart_talk(self, tmp_path):
        # The files of its last step, as a reader would save them: each block
        # names its own in the first line, and the contract is step 1's.
        page = text('quickstart')
        (tmp_path / 'catalog_contract.py').write_text(build.run_blocks(page)[0],
                                                      encoding='utf-8')
        with socket.socket() as free:
            free.bind(('127.0.0.1', 0))
            port = str(free.getsockname()[1])
        for source in re.findall(r'^```(?:python|toml)\n(# \w+\.\w+\n.*?)^```', page, re.S | re.M):
            name = source.split('\n', 1)[0].removeprefix('# ')
            (tmp_path / name).write_text(source.replace('8001', port), encoding='utf-8')
        environment = {k: v for k, v in os.environ.items()
                       if k != 'DJANGO_SETTINGS_MODULE' and not k.startswith('REMOTE_')}
        environment['SHOP_TO_CATALOG_KEY'] = 'k' * 40
        environment['NO_PROXY'] = '127.0.0.1'
        catalog = subprocess.Popen([sys.executable, 'catalog_app.py'], cwd=tmp_path,
                                   env=environment, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and catalog.poll() is None:
                with contextlib.suppress(OSError):
                    socket.create_connection(('127.0.0.1', int(port)), 1).close()
                    break
                time.sleep(0.05)
            shop = subprocess.run([sys.executable, 'shop.py'], cwd=tmp_path, env=environment,
                                  capture_output=True, text=True, timeout=60)
        finally:
            catalog.kill()
            catalog.wait()
        assert shop.stdout.split() == ['1', '1'], shop.stderr[-3000:]

    def test_the_django_example_leaves_the_probes_unsigned(self):
        # `"/api/"` covered them, and Kubernetes restarted a healthy service.
        prefixes = re.search(r'^REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES = (\[.*?\])',
                             text('serving'), re.M)
        signed = tuple(ast.literal_eval(prefixes.group(1)))

        assert '/api/v1/products/'.startswith(signed)
        assert '/api/v12/products/'.startswith(signed)
        assert not '/api/_health'.startswith(signed)
        assert not '/api/_ready'.startswith(signed)

    def test_the_shared_store_settings_build_working_stores(self, monkeypatch):
        # The four settings the production page gives, exactly as written,
        # against a Redis the test can see: every name in them has to exist.
        fakeredis = pytest.importorskip('fakeredis')
        from decimal import Decimal

        import redis
        from django.test import override_settings

        from remote_framework import Field, Resource, service
        from remote_framework.config import instance_from_setting
        from remote_framework.idempotency import store_for
        from remote_framework.testing import fake

        block = next(source for source in re.findall(r'^```python\n(.*?)^```',
                                                     text('production'), re.S | re.M)
                     if 'REMOTE_MODEL_REDIS_URL' in source)
        settings = {}
        exec(block, settings)
        settings = {k: v for k, v in settings.items() if k.startswith('REMOTE_MODEL_')}
        assert set(settings) == {'REMOTE_MODEL_REDIS_URL', 'REMOTE_MODEL_SIGNATURE_NONCE_STORE',
                                 'REMOTE_MODEL_IDEMPOTENCY_STORE',
                                 'REMOTE_MODEL_IDEMPOTENCY_SECRET'}
        monkeypatch.setenv('REDIS_URL', 'redis://cache:6379/0')
        monkeypatch.setenv('IDEMPOTENCY_SECRET', 'k' * 40)
        server = fakeredis.FakeServer()
        monkeypatch.setattr(redis.Redis, 'from_url', classmethod(
            lambda cls, url, **options: fakeredis.FakeRedis(server=server)))

        with override_settings(**settings):
            nonces = instance_from_setting('REMOTE_MODEL_SIGNATURE_NONCE_STORE')
            idempotency = store_for(True)
        assert nonces.add_if_new('n-1', 300) is True
        assert nonces.add_if_new('n-1', 300) is False

        @service(name='pedidos', version='v1')
        class Pedidos:
            class Pedido(Resource, operations=['list', 'get', 'create']):
                id: int = Field(pk=True)
                total: Decimal = Field(gt=Decimal('0'))

        with override_settings(**settings), fake(Pedidos, idempotency=idempotency) as served:
            pedidos = served.client().Pedido
            first = pedidos.create(total=Decimal('12.50'), idempotency_key='checkout-41')
            again = pedidos.create(total=Decimal('12.50'), idempotency_key='checkout-41')
            assert first.id == again.id
            assert len(list(pedidos.objects.all())) == 1
        # What was kept beside the answer is keyed with the secret.
        kept = [value for key in fakeredis.FakeRedis(server=server).keys()
                for value in [fakeredis.FakeRedis(server=server).get(key)]]
        canonical = b'{"total":"12.50"}'
        assert not any(hashlib.sha256(canonical).hexdigest().encode() in (v or b'')
                       for v in kept)


class TestTheReadme:
    """The README is the package's page on PyPI: its examples run too."""

    def test_its_examples_run(self, tmp_path):
        source = (ROOT / 'README.md').read_text(encoding='utf-8')
        contract, serve, call, test = re.findall(r'^```python\n(.*?)^```', source, re.S | re.M)
        # The client needs a running service; it is compiled, and the fake
        # that follows runs the same calls against the server's code.
        compile(call, 'README.md', 'exec')
        script = tmp_path / 'readme.py'
        script.write_text('\n'.join([
            'from remote_framework import configure',
            "configure(REMOTE_MODEL_SIGNING_KEYS={'orders': 'k' * 32})",
            contract, serve, test]), encoding='utf-8')
        environment = {k: v for k, v in os.environ.items()
                       if k != 'DJANGO_SETTINGS_MODULE' and not k.startswith('REMOTE_')}
        done = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=environment,
                              capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr[-3000:]

    def test_every_link_is_absolute(self):
        # PyPI renders the README away from the repository: a relative link
        # there leads nowhere.
        source = (ROOT / 'README.md').read_text(encoding='utf-8')
        relative = [target for target in re.findall(r'\]\(([^)]+)\)', source)
                    if not target.startswith(('https://', 'http://', '#'))]
        assert relative == []
