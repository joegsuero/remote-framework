"""A first contract written from the models a service already has.

Two promises are worth a test each time something changes here: what is
written can be served from the model it came from, as it is; and it is closed
wherever opening it later is compatible. The rest is what each kind of column
becomes.
"""
import dataclasses
import datetime
import enum
import pathlib
import re
import subprocess
import sys
import textwrap
import types
import uuid
from decimal import Decimal

import pytest
import sqlalchemy as sa
from django.db import models
from django.test.utils import isolate_apps, override_settings
from django.utils import translation
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from remote_framework.binding.rest import Query
from remote_framework.cli import main
from remote_framework.contract import FieldSpec
from remote_framework.contract_diff import diff
from remote_framework.contract_draft import MAX_CHOICES, draft
from remote_framework.exceptions import ContractError
from remote_framework.handler import ResourceHandler
from remote_framework.sqlalchemy_store import SQLAlchemyStore
from tests.databases import engine_on
from tests.models import FakeProduct
from tests.serverapp.models import Categoria, Producto

ALL = ['list', 'get', 'create', 'update', 'delete']


def fields(written, resource):
    return {spec.name: spec for spec in written.service.resource(resource).fields}


@pytest.fixture
def one_model():
    """A Django model of its own, with ``columns``, drafted alone."""
    def make(operations=('list', 'get'), **columns):
        with isolate_apps('tests.serverapp'):
            meta = type('Meta', (), {'app_label': 'serverapp'})
            model = type('Thing', (models.Model,),
                         {'__module__': __name__, 'Meta': meta, **columns})
            return draft(model, name='things', operations=operations)
    with override_settings(USE_TZ=True):
        yield make


class TestItIsClosed:
    """Whatever nobody asked for is not there, and adding it breaks no client."""

    def test_a_resource_only_reads_and_nothing_can_be_filtered_or_ordered_by(self):
        for resource in draft(Categoria, Producto, name='tienda').service.resources:
            assert resource.operations == ('list', 'get')
            for spec in resource.fields:
                assert not (spec.lookups or spec.searchable or spec.orderable), spec.name

    @pytest.mark.parametrize('name', ['password', 'api_token', 'client_secret', 'user_pin',
                                      'password_hash', 'card_cvv', 'content_digest'])
    def test_a_column_named_as_a_secret_is_left_out_and_said(self, one_model, name):
        written = one_model(**{name: models.CharField(max_length=128, default='')})

        assert name not in fields(written, 'Thing')
        assert any(line.startswith(f'Thing.{name}: ') for line in written.left_out)
        assert f'# {name} is left out: its name says it is a secret' in written.source

    @pytest.mark.parametrize('name', ['shipping', 'opinion', 'hashtag', 'keyboard'])
    def test_a_name_that_only_contains_one_is_not_a_secret(self, one_model, name):
        assert name in fields(one_model(**{name: models.TextField()}), 'Thing')

    def test_a_record_addressed_by_a_secret_is_no_resource(self):
        table = sa.Table('sessions', sa.MetaData(),
                         sa.Column('token', sa.String(40), primary_key=True))
        with pytest.raises(LookupError, match='the key of a record is in every URL'):
            draft(table, name='auth')

    def test_a_value_the_model_computes_is_read_only(self, one_model):
        written = one_model(ALL, code=models.UUIDField(default=uuid.uuid4),
                            created=models.DateTimeField(auto_now_add=True),
                            hidden=models.IntegerField(default=3, editable=False))
        found = fields(written, 'Thing')

        assert [found[name].read_only for name in ('code', 'created', 'hidden')] == [True] * 3
        assert '# Set by uuid4()' in written.source
        assert '# Set by auto_now_add' in written.source

    def test_opening_what_it_closed_is_compatible(self, one_model):
        # The reason for the direction of every guess above, asked of the judge.
        closed = one_model(code=models.UUIDField(default=uuid.uuid4),
                           title=models.CharField(max_length=20)).service
        resource = closed.resources[0]
        opened = dataclasses.replace(closed, resources=[dataclasses.replace(
            resource, operations=ALL, fields=[
                resource.pk,
                resource.field('code'),
                dataclasses.replace(resource.field('title'), lookups=['exact', 'icontains'],
                                    searchable=True, orderable=True),
                FieldSpec('password', str, write_only=True, nullable=True)])])
        writable = dataclasses.replace(opened, resources=[dataclasses.replace(
            opened.resources[0], fields=[
                dataclasses.replace(spec, read_only=spec.pk, nullable=spec.nullable)
                if spec.name != 'code' else
                dataclasses.replace(spec, read_only=False, default=uuid.UUID(int=0))
                for spec in opened.resources[0].fields])])

        for old, new in ((closed, opened), (opened, writable)):
            result = diff(old, new)
            assert result.changes and not result.breaking, result.breaking

    def test_who_may_call_is_open_and_the_draft_says_what_that_costs(self, one_model):
        written = one_model(title=models.CharField(max_length=20))
        named = dataclasses.replace(written.service, resources=[
            dataclasses.replace(written.service.resources[0], callers=['orders'])])

        assert diff(written.service, named).breaking
        assert 'adding it once there are clients is a breaking' in ' '.join(
            written.source.split())


class TestWhatItWritesIsServedAsItIs:
    @pytest.mark.django_db
    def test_django(self):
        from remote_framework.server import DjangoStore, serve
        with override_settings(USE_TZ=True):
            written = draft(Categoria, Producto, name='tienda', operations=ALL)
            tools = Categoria.objects.create(nombre='tools')
            assert serve(written.service, Categoria=Categoria.objects, Producto=Producto.objects)
            resource = written.service.resource('Producto')
            handler = ResourceHandler(resource, DjangoStore(resource, Producto.objects.all()))
            made = handler.create({'sku': 'A-1', 'nombre': 'Saw', 'precio': '9.50',
                                   'alta': '2026-12-25T10:00:00Z', 'categoria': tools.pk})
            read = handler.get(made['id'])

        assert made['id'] and made['categoria'] == tools.pk
        assert made['activo'] is True and made['estado'] == 'abierto' and made['ratio'] == 0.0
        assert read['precio'] == '9.5000000000'

    def test_sqlalchemy(self):
        class Base(DeclarativeBase):
            pass

        class Channel(enum.Enum):
            WEB = 'web'
            STORE = 'store'

        class Owner(Base):
            __tablename__ = 'owners'
            id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
            name: Mapped[str] = mapped_column(sa.String(40))

        class Account(Base):
            __tablename__ = 'accounts'
            number: Mapped[str] = mapped_column(sa.String(12), primary_key=True)
            owner: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey('owners.id'))
            balance: Mapped[Decimal] = mapped_column(sa.Numeric(12, 2), default=0)
            channel: Mapped[Channel] = mapped_column(default=Channel.WEB)
            kind: Mapped[str] = mapped_column(sa.Enum('current', 'saving', name='kind'), default='current')
            opened: Mapped[datetime.datetime] = mapped_column(server_default=sa.func.now())
            limit: Mapped[int | None]

        written = draft(Base, name='bank', operations=ALL)
        engine = engine_on()
        Base.metadata.create_all(engine)
        stores = {model.__name__: ResourceHandler(
            written.service.resource(model.__name__),
            SQLAlchemyStore(written.service.resource(model.__name__), model.__table__, engine))
            for model in (Owner, Account)}
        owner = stores['Owner'].create({'name': 'Ana'})
        made = stores['Account'].create({'number': 'ES-1', 'owner': str(owner['id'])})

        assert made['channel'] == 'web' and made['kind'] == 'current'
        assert made['balance'] == '0.00'
        assert made['opened'].endswith(('Z', '+00:00'))
        assert [record['number'] for record in stores['Account'].list(Query()).records] \
            == ['ES-1']
        found = fields(written, 'Account')
        assert found['owner'].ref == 'Owner'
        # The column stores WEB, and the contract would send web.
        assert found['channel'].choices == ('web', 'store') and found['channel'].read_only
        assert 'limit is left out: limit is reserved' not in written.source
        assert any(line.startswith('Account.limit: ') and 'reserved' in line
                   for line in written.left_out)

    def test_a_field_named_as_its_type(self, one_model):
        # In a class body, the second annotation would read the first field.
        written = one_model(datetime=models.DateField(), Decimal=models.IntegerField(),
                            price=models.DecimalField(max_digits=5, decimal_places=2),
                            when=models.DateTimeField())
        found = fields(written, 'Thing')

        assert 'from __future__ import annotations' in written.source
        assert (found['datetime'].type, found['price'].type, found['when'].type) \
            == (datetime.date, Decimal, datetime.datetime)


class TestEachColumn:
    def test_what_the_contract_says_of_it(self, one_model):
        found = fields(one_model(
            code=models.SlugField(max_length=30), mail=models.EmailField(null=True),
            units=models.PositiveIntegerField(), body=models.TextField(),
            size=models.CharField(max_length=1, choices=[('s', 'Small'), ('l', 'Large')]),
            tone=models.CharField(max_length=9, blank=True,
                                  choices=[('Warm', [('red', 'Red')]), ('blue', 'Blue')]),
            level=models.IntegerField(choices=[(1, 'One'), (2, 'Two')], null=True)), 'Thing')

        assert found['id'].pk
        assert found['code'].max_length == 30
        assert found['mail'].nullable and found['mail'].max_length == 254
        assert found['units'].ge == 0
        assert found['body'].max_length is None
        assert found['size'].choices == ('s', 'l') and found['size'].max_length is None
        # A row that left it blank holds '', which an enumeration has to admit.
        assert found['tone'].choices == ('red', 'blue', '')
        assert found['level'].choices == (1, 2) and found['level'].nullable

    def test_a_long_list_of_choices_stays_in_the_model(self, one_model):
        many = [(f'c{n}', f'C{n}') for n in range(MAX_CHOICES + 1)]
        written = one_model(country=models.CharField(max_length=3, choices=many))

        assert fields(written, 'Thing')['country'].choices == ()
        assert f'One of {MAX_CHOICES + 1} choices' in written.source

    def test_defaults_are_written_where_a_create_can_use_them(self, one_model):
        columns = {'rate': models.DecimalField(max_digits=5, decimal_places=2, default='1.50'),
                   'on': models.BooleanField(default=False),
                   'memo': models.TextField(blank=True)}
        writing = fields(one_model(ALL, **columns), 'Thing')

        assert writing['rate'].default == Decimal('1.50')
        assert writing['on'].default is False and writing['memo'].default == ''
        assert not any(spec.has_default for spec in fields(one_model(**columns), 'Thing').values())

    @pytest.mark.parametrize('column, reason', [
        (models.JSONField(default=dict), 'a JSON column holds anything'),
        (models.DurationField(), 'it is a DurationField, which has no contract type'),
        (models.GenericIPAddressField(), 'it is a GenericIPAddressField'),
        (models.FileField(), 'it is a FileField'),
    ])
    def test_a_column_with_no_contract_type_is_left_out_with_the_reason(
            self, one_model, column, reason):
        written = one_model(extra=column)

        assert list(fields(written, 'Thing')) == ['id']
        assert written.left_out[0].startswith(f'Thing.extra: {reason}')

    @pytest.mark.parametrize('name, reason', [
        ('format', 'reserved'), ('ordering', 'reserved'), ('class', 'a word of Python')])
    def test_a_name_no_contract_can_use_is_left_out(self, name, reason):
        table = sa.Table('things', sa.MetaData(), sa.Column('id', sa.Integer, primary_key=True),
                         sa.Column(name, sa.String(5)))
        written = draft(table, name='things')

        assert reason in written.left_out[0]

    def test_a_date_time_needs_its_offset(self, one_model):
        with override_settings(USE_TZ=False):
            written = one_model(at=models.DateTimeField())
        assert 'Set USE_TZ=True' in written.left_out[0]

        table = sa.Table('things', sa.MetaData(), sa.Column('id', sa.Integer, primary_key=True),
                         sa.Column('at', sa.DateTime))
        assert 'read as UTC' in draft(table, name='things').source


class TestReferences:
    def test_a_foreign_key_is_a_reference_when_its_model_is_drafted_too(self):
        assert fields(draft(Producto, Categoria, name='tienda'), 'Producto')['categoria'].ref \
            == 'Categoria'

    def test_and_alone_django_cannot_serve_it(self):
        written = draft(Producto, name='tienda')

        assert 'categoria' not in fields(written, 'Producto')
        assert any('sources=' in line for line in written.source.splitlines())
        assert any('it refers to Categoria, which is not in this draft' in line
                   for line in written.left_out)

    def test_a_table_serves_the_plain_key_and_the_draft_says_whose_it_is(self):
        metadata = sa.MetaData()
        table = sa.Table('orders', metadata, sa.Column('id', sa.Integer, primary_key=True),
                         sa.Column('customer', sa.ForeignKey('customers.id'), type_=sa.Integer))
        written = draft(table, name='orders')

        assert fields(written, 'Order')['customer'].ref is None
        assert '# Refers to customers.id, which is not in this draft' in written.source


    def test_a_foreign_key_to_another_column_is_not_a_reference(self):
        # It holds an email, and a reference holds the key its resource is read by.
        metadata = sa.MetaData()
        users = sa.Table('users', metadata, sa.Column('id', sa.Integer, primary_key=True),
                         sa.Column('email', sa.String(50), unique=True, nullable=False))
        notes = sa.Table('notes', metadata, sa.Column('id', sa.Integer, primary_key=True),
                         sa.Column('author', sa.ForeignKey('users.email'), nullable=False))
        found = fields(draft(users, notes, name='notes'), 'Note')

        assert found['author'].type is str and found['author'].ref is None


class TestCreateIsLeftOutWhereItWouldFail:
    """A column the contract cannot show and the database insists on."""

    @pytest.mark.parametrize('column', [
        models.DurationField(), models.IntegerField(editable=False),
        models.ForeignKey(Categoria, on_delete=models.CASCADE)])
    def test_and_the_rest_stays(self, one_model, column):
        written = one_model(ALL, extra=column)

        assert written.service.resource('Thing').operations \
            == ('list', 'get', 'update', 'delete')
        assert '# create is left out: ' in written.source

    @pytest.mark.parametrize('column', [
        models.DurationField(null=True), models.DurationField(default=datetime.timedelta),
        models.IntegerField(editable=False, default=1)])
    def test_not_when_the_model_fills_it(self, one_model, column):
        assert 'create' in one_model(ALL, extra=column).service.resource('Thing').operations


class TestTheKey:
    def test_a_table_whose_key_is_two_columns_is_no_resource(self):
        metadata = sa.MetaData()
        pair = sa.Table('order_tags', metadata, sa.Column('order', sa.Integer, primary_key=True),
                        sa.Column('tag', sa.Integer, primary_key=True))
        order = sa.Table('orders', metadata, sa.Column('id', sa.Integer, primary_key=True))
        written = draft(pair, order, name='orders')

        assert [r.name for r in written.service.resources] == ['Order']
        assert 'no single column of it identifies a record' in written.skipped[0]
        assert '# No resource for OrderTag' in written.source

    def test_a_key_the_client_chooses_says_so(self):
        table = sa.Table('stock', sa.MetaData(), sa.Column('sku', sa.String(9), primary_key=True))
        written = draft(table, name='inventory')

        assert 'sku: str = Field(pk=True, max_length=9, read_only=False)' in written.source

    @isolate_apps('tests.serverapp')
    def test_a_child_model_is_served_by_its_parents_key(self):
        class Place(models.Model):
            name = models.CharField(max_length=10)

            class Meta:
                app_label = 'serverapp'

        class Shop(Place):
            class Meta:
                app_label = 'serverapp'

        assert fields(draft(Shop, name='places'), 'Shop')['id'].pk


class TestWhereItIsServed:
    """The default path is a rule, not English, and moving it later breaks clients."""

    @pytest.mark.parametrize('name, path', [
        ('order_items', 'orderitems'), ('categories', 'categories'), ('orders', 'orders'),
        ('stock', 'stocks')])
    def test_the_path_of_a_table(self, name, path):
        table = sa.Table(name, sa.MetaData(), sa.Column('id', sa.Integer, primary_key=True))
        assert draft(table, name='shop').service.resources[0].path == path


class TestTheTargets:
    def test_it_does_not_change_with_the_language(self, one_model):
        from django.utils.translation import gettext_lazy
        with isolate_apps('tests.serverapp'), override_settings(USE_I18N=True,
                                                                LANGUAGE_CODE='es'):
            meta = type('Meta', (), {'app_label': 'serverapp',
                                     # Django's own words, so that a translation exists.
                                     'verbose_name_plural': gettext_lazy('users')})
            person = type('Person', (models.Model,), {'__module__': __name__, 'Meta': meta})
            with translation.override('es'):
                assert str(meta.verbose_name_plural) == 'usuarios'
                written = draft(person, name='things')

        assert written.service.resource('Person').path == 'users'

    def test_what_is_no_model_is_refused(self):
        for target, reason in [(object, 'is not a Django model'),
                               ('tests.contracts', 'declares no Django model'),
                               ('nowhere.models', 'cannot import'),
                               ('tests.serverapp.models:Nada', 'has no Nada')]:
            with pytest.raises(LookupError, match=reason):
                draft(target, name='x')

    def test_a_remote_model_is_another_services(self):
        with pytest.raises(LookupError, match='has the contract already'):
            draft('tests.models:FakeProduct', name='x')

    @isolate_apps('tests.serverapp')
    def test_a_module_gives_its_own_tables_and_nothing_else(self):
        # An abstract model has no table, a proxy is its parent's, a RemoteModel's
        # records are another service's, and an import belongs where it was declared.
        class Base(models.Model):
            class Meta:
                app_label, abstract = 'serverapp', True

        class Real(Base):
            class Meta:
                app_label = 'serverapp'

        class Proxy(Real):
            class Meta:
                app_label, proxy = 'serverapp', True

        class Remote(FakeProduct):
            class Meta:
                app_label = 'serverapp'

        module = types.ModuleType(__name__)
        vars(module).update(Base=Base, Real=Real, Proxy=Proxy, Remote=Remote,
                            Producto=Producto)

        assert [r.name for r in draft(module, name='x').service.resources] == ['Real']

    def test_the_name_is_the_modules(self):
        assert draft('tests.serverapp.models:Categoria').service.name == 'serverapp'

    def test_a_name_no_service_can_have_is_refused(self):
        with pytest.raises(ContractError):
            draft(Categoria, name='Mi Tienda')


class TestTheCommand:
    @pytest.fixture(autouse=True)
    def keep_the_environment(self, monkeypatch):
        monkeypatch.setenv('DJANGO_SETTINGS_MODULE', 'tests.settings')

    def test_the_draft_goes_out_and_what_it_left_out_beside_it(self, capsys):
        assert main(['contract', 'draft', 'tests.serverapp.models', '--name', 'tienda']) == 0
        out, err = capsys.readouterr()

        assert out.startswith('"""The contract of tienda v1.')
        assert 'remote contract draft tests.serverapp.models' in out
        assert 'tienda v1: 10 resources' in err and 'left out Producto.etiquetas: ' in err
        assert 'no resource for Evento: it is an outbox' in err and 'class Evento' not in out

    def test_an_inbox_is_no_resource_either(self):
        from remote_framework.inbox import inbox_table
        from tests.serverapp.models import Listing, Recibido
        metadata = sa.MetaData()
        sa.Table('notes', metadata, sa.Column('id', sa.Integer, primary_key=True))
        inbox_table(metadata)
        for written in (draft(metadata, name='notes'), draft(Listing, Recibido, name='notes')):
            assert len(written.service.resources) == 1
            assert 'it is an inbox' in written.skipped[0]

    def test_an_outbox_of_sqlalchemy_is_no_resource_either(self):
        from remote_framework.outbox import outbox_table
        metadata = sa.MetaData()
        sa.Table('notes', metadata, sa.Column('id', sa.Integer, primary_key=True))
        outbox_table(metadata)
        written = draft(metadata, name='notes')
        assert [resource.name for resource in written.service.resources] == ['Note']
        assert 'it is an outbox' in written.skipped[0]

    def test_a_file_that_is_there_is_never_written_over(self, tmp_path, capsys):
        target = tmp_path / 'catalog.py'
        command = ['contract', 'draft', 'tests.serverapp.models', '-o', str(target)]
        assert main(command) == 0
        target.write_text('edited', encoding='utf-8')

        assert main(command) == 2
        assert target.read_text(encoding='utf-8') == 'edited'
        assert 'a draft is written once' in capsys.readouterr().err

    def test_what_cannot_be_drafted_is_a_usage_error(self, capsys):
        assert main(['contract', 'draft', 'tests.contracts']) == 2
        assert main(['contract', 'draft', 'tests.serverapp.models', '--operations', 'read']) == 2
        assert "'read' is not an operation" in capsys.readouterr().err

    def test_the_guide_shows_what_it_prints(self, tmp_path):
        # Without Django, from an empty directory, as somebody with a FastAPI service.
        page = (pathlib.Path(__file__).parents[2] / 'docs/guide/contracts.md').read_text(
            encoding='utf-8')
        section = page.split('## From the models you have')[1].split('\n## ')[0]
        model, contract = re.findall(r'^```python\n(.*?)^```', section, re.S | re.M)[:2]
        (tmp_path / 'shop').mkdir()
        (tmp_path / 'shop' / 'models.py').write_text(model, encoding='utf-8')
        command = re.search(r'^remote (contract draft .*?)(?: -o .*)?$', section, re.M).group(1)
        done = subprocess.run(
            [sys.executable, '-m', 'remote_framework', *command.split()], cwd=tmp_path,
            capture_output=True, text=True, timeout=60,
            env={'PATH': '', 'PYTHONPATH': str(pathlib.Path(__file__).parents[2])})

        assert done.returncode == 0, done.stderr
        assert textwrap.dedent(contract).strip() in done.stdout
