"""The page with every service: what it offers and who may call it."""
import dataclasses
import sys
import textwrap

import pytest

from remote_framework import Field, Message, Resource, action, contract_of, service
from remote_framework.cli import main
from remote_framework.contract_map import service_map
from remote_framework.openapi import dumps


class Line(Message):
    product: int = Field(ref='catalog.Product')


class Basket(Message):
    lines: list[Line]


@service(name='catalog', version='v1')
class Catalog:
    class Product(Resource, operations=['list', 'get', 'create'],
                  callers={'list': ['web', 'orders'], 'get': ['web', 'orders'],
                           'create': ['web'], 'actions': ['orders']}):
        id: int = Field(pk=True)
        name: str
        label: str = Field(default='', deprecated='use `name` | <soon>')

        @action()
        def retire(self) -> 'Catalog.Product': ...

        @action(callers=['web'])
        def restore(self) -> 'Catalog.Product': ...


@service(name='orders', version='v9', deprecated='use v10', sunset='2027-06-30')
class OldOrders:
    class Order(Resource, operations=['list', 'get']):
        id: int = Field(pk=True)


@service(name='orders', version='v10')
class Orders:
    class Order(Resource, operations=['get'], callers=['web']):
        id: int = Field(pk=True)
        product: int = Field(ref='catalog.Product')
        basket: Basket = Field(read_only=True)


EVERY = [contract_of(each) for each in (Orders, Catalog, OldOrders)]


def section(page, title):
    return page.split(f'\n## {title}\n')[1].split('\n## ')[0].strip().splitlines()


class TestThePage:
    def test_what_each_caller_may_call(self):
        assert section(service_map(EVERY), 'Who may call whom')[2:] == [
            '| `orders` | [catalog v1](#catalog-v1) | `Product`: `list`, `get`, `retire()` |',
            '| `web` | [catalog v1](#catalog-v1) | '
            '`Product`: `list`, `get`, `create`, `restore()` |',
            '| `web` | [orders v10](#orders-v10) | `Order`: `get` |',
            '| any caller the service admits | [orders v9](#orders-v9) | `Order`: `list`, `get` |']

    def test_what_each_service_offers_and_to_whom(self):
        page = service_map(EVERY)
        assert section(page, 'catalog v1')[2:] == [
            '| `Product` | `list`, `get` | `orders`, `web` |',
            '| `Product` | `create`, `restore()` | `web` |',
            '| `Product` | `retire()` | `orders` |', '',
            r"- `Product`: `id`, `name`, `label` (deprecated: use \`name\` \| &lt;soon>)"]
        assert section(page, 'orders v10')[-1] == (
            '- `Order`: `id`, `product` (refers to `catalog.Product`), '
            '`basket` (`product` refers to `catalog.Product`)')
        old = section(page, 'orders v9')
        assert old[0] == '**Deprecated**, until 2027-06-30: use v10'
        assert old[-3] == '| `Order` | `list`, `get` | any caller the service admits |'

    def test_the_diagram_has_one_box_a_service_and_one_arrow_a_caller(self):
        page = service_map(EVERY)
        assert page.split('```mermaid\n')[1].split('```')[0] == textwrap.dedent('''\
            flowchart LR
                n0["catalog v1"]
                n1["orders v9, v10"]
                n2(["web"])
                anyone(["any caller the service admits"])
                n1 --> n0
                n2 --> n0
                n2 --> n1
                anyone -.-> n1
            ''')

    def test_a_caller_is_whatever_its_key_is_called(self):
        name = 'spiffe://corp/"a"|`b`'
        order = dataclasses.replace(contract_of(Orders).resources[0], callers=[name])
        page = service_map([dataclasses.replace(contract_of(Orders), resources=[order])])
        assert 'anyone' not in page
        assert '(["spiffe://corp/&quot;a&quot;|`b`"])' in page
        assert r'| `spiffe://corp/"a"\|' + "'b'` |" in page

    def test_the_order_they_are_named_in_changes_nothing(self):
        assert service_map(EVERY) == service_map([*reversed(EVERY), EVERY[0]])

    def test_an_exported_contract_says_the_same(self):
        from remote_framework.openapi import loads
        assert service_map([loads(dumps(spec)) for spec in EVERY]) == service_map(EVERY)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A package of contracts that import each other, as real ones do."""
    package = tmp_path / 'mapped'
    (package / 'sales').mkdir(parents=True)
    (package / '__init__.py').write_text('')
    (package / 'sales' / '__init__.py').write_text('')
    (package / 'catalog.py').write_text(textwrap.dedent('''
        from remote_framework import Field, Resource, service

        @service(name='catalog', version='v1')
        class Catalog:
            class Product(Resource, operations=['get'], callers=['orders']):
                id: int = Field(pk=True)
        '''))
    (package / 'sales' / 'orders.py').write_text(textwrap.dedent('''
        from remote_framework import Field, Resource, service
        from ..catalog import Catalog

        @service(name='orders', version='v1')
        class Orders:
            class Order(Resource, operations=['get']):
                id: int = Field(pk=True)
        '''))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'path', [str(tmp_path), *sys.path])
    yield tmp_path
    for name in [name for name in sys.modules if name.split('.')[0] == 'mapped']:
        del sys.modules[name]


class TestTheCommand:
    def test_a_package_is_every_contract_in_it(self, project, capsys):
        assert main(['contract', 'map', 'mapped']) == 0
        out = capsys.readouterr().out
        assert '## catalog v1' in out and '## orders v1' in out
        assert '<!-- Written by `remote contract map mapped`.' in out

    def test_a_module_a_class_and_a_file(self, project, capsys):
        assert main(['export', '--openapi', 'mapped.sales.orders:Orders', '-o', 'o.json']) == 0
        assert main(['contract', 'map', 'mapped.catalog', 'o.json']) == 0
        first = capsys.readouterr().out.splitlines()
        assert main(['contract', 'map', 'mapped.catalog:Catalog', 'mapped.sales.orders']) == 0
        assert capsys.readouterr().out.splitlines()[3:] == first[3:]

    def test_check_says_when_the_page_is_old(self, project, capsys):
        write = ['contract', 'map', 'mapped', '-o', 'services.md']
        assert main([*write, '--check']) == 1
        assert main(write) == 0
        assert main([*write, '--check']) == 0
        page = project / 'services.md'
        page.write_text(page.read_text().replace('`orders`', '`web`'))
        capsys.readouterr()
        assert main([*write, '--check']) == 1
        assert ('services.md is not what the contracts say now. Write it again: '
                'remote contract map mapped -o services.md') in capsys.readouterr().err

    @pytest.mark.parametrize('target, said', [
        ('mapped.sales', None),
        ('mapped.nothing', "Cannot import 'mapped.nothing'"),
        ('../mapped', "'../mapped' is not the name of a module"),
        ('json', 'json declares no @service'),
        ('mapped.catalog:Nothing', 'mapped.catalog has no Nothing')])
    def test_a_target_that_is_none_is_said(self, project, capsys, target, said):
        assert main(['contract', 'map', target]) == (2 if said else 0)
        assert (said or '') in capsys.readouterr().err

    def test_two_systems_are_not_one_map(self, project, capsys):
        text = (project / 'mapped' / 'catalog.py').read_text()
        (project / 'mapped' / 'other.py').write_text(text.replace("['orders']", "['web']"))
        assert main(['contract', 'map', 'mapped']) == 2
        assert 'catalog v1 is declared twice, and not alike' in capsys.readouterr().err
