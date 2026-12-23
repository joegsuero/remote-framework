"""``remote call``: a signed call from a terminal, read by the contract's types."""
import json
import os
import subprocess
import sys
import threading
import wsgiref.simple_server

import pytest

from remote_framework.cli import main
from remote_framework.conformance import ACTIONS, PRODUCT, Catalog, rows
from remote_framework.handler import MemoryStore
from remote_framework.serving import signed
from remote_framework.testing import fake
from remote_framework.wsgi import wsgi_app

TARGET = 'remote_framework.conformance:Catalog'


@pytest.fixture
def catalog(monkeypatch):
    with fake(Catalog, seed={'Product': rows()}, actions=ACTIONS) as served:
        import remote_framework.call
        monkeypatch.setattr(remote_framework.call, 'backend_for',
                            lambda service, config=None: served.client().backend)
        yield served


@pytest.fixture
def call(catalog, capsys):
    """``(exit code, the JSON it printed or None, what it said)`` of a command."""
    def run(*words):
        code = main(['call', TARGET, *words])
        printed = capsys.readouterr()
        return code, json.loads(printed.out) if printed.out else None, printed.err
    return run


class TestReading:
    def test_one_record_as_json_with_every_type(self, call):
        code, record, said = call('Product', 'get', '1')

        assert (code, said) == (0, '')
        assert record == {
            'id': 1, 'sku': 'A-1', 'name': 'Screw', 'price': '9.99', 'stock': 10, 'active': True,
            'created': '2024-01-01T10:00:00+00:00', 'status': 'closed', 'tags': ['steel', 'm8'],
            'address': {'street': '1 Main St', 'zip': '28001'}}

    @pytest.mark.parametrize('words, skus', [
        (['price__lt=0.5', 'ordering=price'], ['C-1', 'B-1']),
        (['id__in=1,4', 'ordering=-id'], ['B-2', 'A-1']),
        (['active=false', 'ordering=id'], ['A-2', 'C-1']),
        (['stock__isnull=true'], ['A-2']),
        (['stock:=null'], ['A-2']),
        (['exclude__stock__gt=5', 'ordering=id', 'limit=5'], ['A-2', 'B-1', 'B-2']),
        (['search=nut', 'ordering=id'], ['A-2', 'B-2']),
        (['ordering=id', 'offset=1', 'limit=3'], ['A-2', 'B-1', 'B-2']),
        (['created__gte=2024-01-04T00:00:00Z', 'ordering=id'], ['B-2', 'C-1']),
        (['sku__in:=["A-1"]'], ['A-1']),
    ])
    def test_filters_are_read_by_their_types(self, call, words, skus):
        code, records, _ = call('Product', 'list', *words)

        assert code == 0
        assert [record['sku'] for record in records] == skus

    def test_a_list_is_one_page_and_says_how_much_there_is(self, call, catalog):
        code, records, said = call('Product', 'list', 'ordering=id')

        assert [r['sku'] for r in records] == ['A-1', 'A-2']
        assert said.startswith('2 of 5.')
        assert len(catalog.calls) == 1
        assert call('Product', 'list', 'limit=5')[2] == ''

    def test_count(self, call):
        assert call('product', 'count', 'active=true') == (0, 3, '')

    def test_with_the_target_alone_it_asks_whether_the_service_is_up(self, call):
        code, answer, _ = call()

        assert code == 0 and answer['status'] == 'ok'


class TestWriting:
    def test_a_create_an_update_and_a_delete(self, call, catalog):
        code, record, _ = call(
            'Product', 'create', 'sku=007', 'name=true', 'price=1.50', 'tags=a,b',
            'created=2024-05-01T00:00:00Z', 'address:={"street": "Sol 1"}')
        assert code == 0
        # Text stays text: the contract says so, whatever it looks like.
        assert (record['id'], record['sku'], record['name']) == (6, '007', 'true')
        assert (record['tags'], record['address']['street']) == (['a', 'b'], 'Sol 1')

        assert call('Product', 'update', '6', 'tags=', 'address:=null')[1]['address'] is None
        assert catalog.Product.records()[-1]['tags'] == []
        assert call('Product', 'delete', '6') == (0, None, '')
        assert call('Product', 'get', '6')[0] == 1

    def test_an_action_with_its_message_and_one_on_the_collection(self, call):
        assert call('Product', 'close', '4', 'reason=broken')[1]['status'] == 'closed'
        assert call('Product', 'destination', '1')[1]['street'] == '1 Main St'
        assert call('Product', 'tally', 'skus=A-1,B-1')[1] == {'lines': 2}

    def test_the_key_and_whom_it_is_for_travel(self, call, catalog):
        main(['call', TARGET, 'Product', 'sell', '1', 'units=1', '--user', 'ana',
              '--tenant', 'acme', '--idempotency-key', 'k-1'])

        headers = {name.lower(): value for name, value in catalog.calls[-1].headers.items()}
        assert (headers['idempotency-key'], headers['x-user-id'], headers['x-tenant-id']) == (
            'k-1', 'ana', 'acme')


class TestWhatWentWrong:
    def test_a_refusal_of_the_service_is_its_whole_body_and_a_1(self, call):
        code, printed, said = call('Product', 'sell', '4', 'units=99')

        assert (code, printed) == (1, None)
        status, _, body = said.partition('\n')
        assert status == '409 OutOfStock'
        assert json.loads(body)['data']['available'] == 3

    @pytest.mark.parametrize('words, why', [
        (['Produt', 'get', '1'], "no resource 'Produt'. It has Product"),
        (['Product'], 'Product has list, get, create, update, delete, count, close'),
        (['Product', 'cancel', '1'], "no 'cancel'. It has"),
        (['Product', 'get'], 'on one Product: give its id'),
        (['Product', 'get', 'x'], 'id=x: not a valid'),
        (['Product', 'get', '1', '2'], 'takes the key and nothing else'),
        (['Product', 'list', 'name=x'], 'name: not a filter of Product'),
        (['Product', 'list', 'price__lt=x'], 'price__lt=x: not a valid'),
        (['Product', 'list', 'limit=x'], 'limit=x: a whole number'),
        (['Product', 'list', 'stock__isnull=1'], 'true or false'),
        (['Product', 'list', 'nut'], "'nut': a value goes as name=value"),
        (['Product', 'count', 'limit=3'], 'limit= is for a list'),
        (['Product', 'update', '1', 'colour=red'], 'colour (not a field of Product)'),
        (['Product', 'update', '1', 'id=2'], 'id is set by the service'),
        (['Product', 'update', '1', 'stock=1', 'stock=2'], 'given twice'),
        (['Product', 'update', '1', 'stock=-1'], 'less than its minimum of 0'),
        (['Product', 'update', '1', 'status=lost'], 'status=lost: not one of open, closed'),
        (['Product', 'update', '1', 'address=Sol'], "address:='...'"),
        (['Product', 'update', '1', 'address:={x'], 'not JSON'),
        (['Product', 'sell', '1'], 'missing: units'),
    ])
    def test_a_mistake_sends_nothing_and_is_a_2(self, call, catalog, words, why):
        code, printed, said = call(*words)

        assert (code, printed) == (2, None)
        assert why in said
        assert catalog.calls == []

    def test_a_key_where_it_means_nothing_is_said(self, call, capsys):
        assert main(['call', TARGET, 'Product', 'get', '1', '--idempotency-key', 'k']) == 2
        assert 'for a create or an action' in capsys.readouterr().err


# --- for real: a signed service, over a socket, from another process -----------------


@pytest.fixture
def signed_service():
    app = wsgi_app(Catalog, {'Product': MemoryStore(PRODUCT, rows())}, actions=ACTIONS,
                   authenticate=signed({'cli': 's3cret-of-the-command-line'}))

    class Quiet(wsgiref.simple_server.WSGIRequestHandler):
        def log_message(self, *args):
            pass

    server = wsgiref.simple_server.make_server('127.0.0.1', 0, app, handler_class=Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown()
    server.server_close()


def command(tmp_path, *words, target=TARGET, **settings):
    config = tmp_path / 'remote.toml'
    config.write_text('REMOTE_MODEL_SECURITY_PROFILE = "dev"\n[REMOTE_SERVICES.catalog]\n'
                      + ''.join(f'{name} = {json.dumps(value)}\n' for name, value in settings.items()))
    # Not this test run's Django settings: a process of its own.
    env = {name: value for name, value in os.environ.items() if name != 'DJANGO_SETTINGS_MODULE'}
    env['PYTHONPATH'] = os.pathsep.join(path for path in sys.path if path)
    done = subprocess.run([sys.executable, '-m', 'remote_framework', 'call', target, *words,
                           '--config', str(config)], capture_output=True, text=True, env=env,
                          cwd=tmp_path, timeout=60)
    return done.returncode, done.stdout, done.stderr


def test_a_signed_service_answers_it(signed_service, tmp_path):
    keys = {'signing_key': 's3cret-of-the-command-line', 'signing_key_id': 'cli'}

    code, out, err = command(tmp_path, 'Product', 'get', '1', url=signed_service, **keys)
    assert (code, err) == (0, '')
    assert json.loads(out)['sku'] == 'A-1'

    # Elsewhere, with the same key; and a contract read from its document.
    from remote_framework.openapi import dumps
    document = tmp_path / 'catalog.json'
    document.write_text(dumps(PRODUCT_SERVICE))
    code, out, _ = command(tmp_path, 'Product', 'count', '--url', signed_service,
                           target=str(document), url='http://127.0.0.1:1', **keys)
    assert (code, out.strip()) == (0, '5')


def test_without_its_key_it_is_a_401_and_with_nobody_there_a_1(signed_service, tmp_path):
    code, out, err = command(tmp_path, 'Product', 'get', '1', url=signed_service)
    assert (code, out) == (1, '')
    assert '401 RemoteAuthenticationError' in err and 'not signed' in err

    code, _, err = command(tmp_path, url='http://127.0.0.1:1', max_retries=0)
    assert code == 1 and 'RemoteConnectionError' in err


PRODUCT_SERVICE = Catalog.__remote_contract__
