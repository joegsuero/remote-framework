"""The typed client: a module written from the contract, and the same client.

``client(Catalog)`` answers any name, so a type checker accepted six wrong lines
out of six. What the written module promises is checked by mypy in
``tests/test_typing.py``; here, that every name in it is there when it runs, and
that the types are what the client really takes and gives.
"""
from __future__ import annotations

import ast
import datetime
import enum
import inspect
import pathlib
import sys
import types
import uuid
from decimal import Decimal
from typing import Annotated, Literal, Optional

import pytest

import remote_framework.typed as typed
from remote_framework import Field, Message, Resource, action, contract_of, service
from remote_framework.cli import main
from remote_framework.client import ServiceClient, backend_for, client
from remote_framework.client_export import client_name, to_client
from remote_framework.exceptions import ConfigurationError
from remote_framework.testing import fake
from remote_framework.typed import TypedClient
from tests.typecheck import typed_contract

TYPECHECK = pathlib.Path(__file__).parent.parent / 'typecheck'


class Part(Message):
    code: str
    weight: Decimal


class Size(enum.Enum):
    SMALL = 's'
    LARGE = 'l'


@service(name='spare_parts', version='v1')
class SpareParts:
    class Piece(Resource, operations=['list', 'get', 'create', 'update', 'delete']):
        id: uuid.UUID = Field(pk=True, filterable=['in'])
        name: str = Field(filterable=['exact', 'in'], searchable=True, orderable=True)
        price: Decimal = Field(filterable=['lt'])
        stock: Optional[int] = Field(default=None, filterable=['exact', 'isnull'])
        size: Size
        secret: str = Field(write_only=True)
        parts: list[Part] = Field(default=[])
        made: datetime.date = Field(read_only=True)

        @action(batch=5)
        def split(self, into: Annotated[int, Field(ge=2)], names: list[str]) -> SpareParts.Piece: ...

        @action(on='collection')
        def weigh(self, parts: list[Part]) -> Part: ...

    class Log(Resource, operations=['list']):
        id: int = Field(pk=True)
        level: Literal['info', 'error']


@service(name='odd', version='v2')
class Odd:
    class Backup(Resource, operations=['get']):
        id: int = Field(pk=True)

        @action()
        def refresh(self) -> None: ...


def written(declaration):
    """The class bodies of the written module: name -> {member: its source}."""
    tree = ast.parse(to_client(declaration))
    checked = next(node for node in tree.body if isinstance(node, ast.If))
    return {node.name: {member.name if hasattr(member, 'name') else member.target.id:
                        ast.unparse(member) for member in node.body
                        if not isinstance(member, ast.Expr)}
            for node in checked.body if isinstance(node, ast.ClassDef)}


@pytest.fixture
def parts():
    return written(SpareParts)


class TestTheTypes:
    def test_a_create_takes_what_the_contract_requires_and_offers_the_rest(self, parts):
        create = parts['PieceResource']['create']

        assert 'name: str,' in create and 'price: Decimal | int,' in create
        assert "size: Literal['s', 'l']," in create      # an enumeration is its values
        assert 'secret: str,' in create
        assert 'stock: int | None=...' in create and 'parts: Sequence[Part]=...' in create
        assert 'made' not in create and ' id:' not in create

    def test_an_update_requires_the_key_and_nothing_else(self, parts):
        update = parts['PieceResource']['update']

        assert update.startswith('def update(self, pk: uuid.UUID, *, name: str=...')
        assert 'idempotency_key' not in update
        assert 'if_unchanged: Mapping[str, object] | None=...' in update

    def test_a_queryset_writes_many_with_the_fields_a_write_takes(self, parts):
        query = parts['PieceQuery']

        assert query['update'].startswith('def update(self, *, name: str=...')
        assert query['update'].endswith('-> int:\n    ...') and 'made' not in query['update']
        assert "fields: Iterable[Literal['name'," in query['bulk_update']
        assert query['adelete'] == 'async def adelete(self) -> int:\n    ...'
        assert not {'update', 'bulk_update', 'delete'} & set(parts['LogQuery'])

    def test_a_query_loads_what_the_contract_refers_to(self, parts):
        query = written(typed_contract.Orders)['OrderQuery']

        assert query['with_related'] == (
            'def with_related(self, *, lines__product: RelatedSource=...) -> Self:\n    ...')
        assert 'with_related' not in parts['PieceQuery']       # it refers to nothing

    def test_filters_are_the_ones_the_contract_allows_with_their_types(self, parts):
        assert parts['PieceQuery']['filter'] == (
            'def filter(self, *, id__in: Collection[uuid.UUID]=..., name: str=..., '
            'name__in: list[str] | tuple[str, ...] | set[str]=..., '
            'price__lt: Decimal | int=..., stock: int | None=..., '
            'stock__isnull: bool=...) -> Self:\n    ...')
        assert "Literal['name', '-name']" in parts['PieceQuery']['order_by']
        assert 'search' in parts['PieceQuery']
        assert not {'order_by', 'search'} & set(parts['LogQuery'])

    def test_a_record_says_what_comes_back_where_the_annotation_does_not(self, parts):
        record = parts['PieceRecord']

        assert record['size'] == "size: Literal['s', 'l']" and record['secret'] == 'secret: None'
        assert 'name' not in record            # the declaration already says it
        assert 'level' not in parts['LogRecord']

    def test_an_operation_the_contract_does_not_allow_is_not_there(self, parts):
        assert set(parts['LogResource']) == {'objects'}

    def test_an_action_takes_a_key_on_a_record_and_none_on_the_collection(self, parts):
        assert parts['PieceResource']['split'].startswith('def split(self, pk: uuid.UUID, *, into')
        assert parts['PieceResource']['weigh'].startswith('def weigh(self, *, parts')
        assert parts['PieceRecord']['split'].startswith('def split(self, *, into')
        assert 'weigh' not in parts['PieceRecord']

    def test_an_action_that_takes_a_batch_has_its_many(self, parts):
        for name in ('bulk_split', 'abulk_split'):
            many = parts['PieceResource'][name]
            assert 'items: Iterable[Mapping[str, Any]]' in many
            assert '-> list[PieceRecord]' in many
        assert 'bulk_weigh' not in parts['PieceResource']
        assert 'bulk_split' not in parts['PieceRecord']

    def test_a_record_the_client_leaves_plain_offers_no_save(self):
        text = to_client(Odd)

        assert 'class BackupRecord(Odd.Backup):' in text
        assert 'def refresh(' in text.split('class BackupResource')[1]


class TestTheNamesAreThere:
    """What a type checker is told exists has to exist."""

    def test_every_member_the_module_writes_answers_at_run_time(self, parts):
        c = fake(SpareParts, seed={'Piece': [{
            'id': uuid.uuid4(), 'name': 'a', 'price': Decimal(1), 'stock': None, 'size': 's',
            'secret': 'x', 'parts': [], 'made': datetime.date(2026, 1, 1)}]},
            generate={'Piece': {'made': datetime.date.today}},
            actions={'Piece': {'split': print, 'weigh': print}}).client()
        record = c.Piece.objects.first()
        for holder, name in ((c.Piece, 'PieceResource'), (c.Piece.objects, 'PieceQuery'),
                             (record, 'PieceRecord')):
            missing = [member for member in parts[name] if not hasattr(holder, member)]
            assert missing == [], name

    @pytest.mark.parametrize('name', ['Query', 'Record', 'DeletableRecord', 'TypedClient',
                                      'TypedResource'])
    def test_every_member_of_the_bases_answers_at_run_time(self, name):
        from remote_framework.client import ContractQuerySet, ResourceClient
        from remote_framework.remote_model import RemoteModel
        tree = ast.parse(pathlib.Path(typed.__file__).read_text(encoding='utf-8'))
        declared = next(node for node in ast.walk(tree)
                        if isinstance(node, ast.ClassDef) and node.name == name)
        runtime = {'Query': ContractQuerySet, 'Record': RemoteModel,
                   'DeletableRecord': RemoteModel, 'TypedClient': ServiceClient,
                   'TypedResource': ResourceClient}[name]
        for member in declared.body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                real = getattr(runtime, member.name)
                if not isinstance(real, property) and member.name != '__init_subclass__' \
                        and not member.name.startswith('__'):
                    taken = set(inspect.signature(real).parameters)
                    assert {a.arg for a in member.args.args} <= taken, member.name


@pytest.fixture
def module(monkeypatch):
    """The written module, imported."""
    built = types.ModuleType('spare_parts_client')
    monkeypatch.setitem(sys.modules, built.__name__, built)
    exec(compile(to_client(SpareParts), 'spare_parts_client.py', 'exec'), built.__dict__)
    return built


class TestTheClient:
    def test_it_is_the_same_client_with_types(self, module):
        running = fake(SpareParts, generate={'Piece': {'made': datetime.date.today}},
                       actions={'Piece': {'split': print, 'weigh': print}})
        typed_client = running.client(module.SparePartsClient)

        assert type(typed_client) is module.SparePartsClient
        assert isinstance(typed_client, ServiceClient)
        assert list(typed_client.Piece.objects.filter(name='a')) == []
        assert type(running.async_client(module.SparePartsClient)) is module.SparePartsClient

    def test_the_class_stands_for_its_service(self, module):
        assert contract_of(module.SparePartsClient) is contract_of(SpareParts)
        assert client(module.SparePartsClient, backend=object()).spec.name == 'spare_parts'

    def test_a_client_of_another_contract_is_refused_by_a_fake(self, module):
        with pytest.raises(TypeError, match='client of another contract than odd v2'):
            fake(Odd, actions={'Backup': {'refresh': print}}).client(module.SparePartsClient)

    def test_a_client_of_no_service_is_refused(self):
        with pytest.raises(TypeError, match='client of no service'):
            client(ServiceClient, backend=object())
        with pytest.raises(TypeError, match='client of no service'):
            backend_for(ServiceClient)
        with pytest.raises(TypeError, match='takes the class decorated with'):
            class Wrong(TypedClient, service=SpareParts.Piece):
                pass


class TestWriting:
    TARGET = 'tests.typecheck.typed_contract:Orders'

    def test_the_committed_one_is_what_the_command_writes(self, capsys):
        # The one mypy reads in tests/test_typing.py.
        assert main(['export', '--client', self.TARGET, '--check',
                     '-o', str(TYPECHECK / 'orders_client.py')]) == 0
        assert 'up to date' in capsys.readouterr().out

    def test_check_fails_on_a_file_that_is_behind_or_missing_and_writes_nothing(
            self, tmp_path, capsys):
        path = tmp_path / 'orders_client.py'
        assert main(['export', '--client', self.TARGET, '--check', '-o', str(path)]) == 1
        assert not path.exists()
        assert f'remote export --client {self.TARGET} -o {path}' in capsys.readouterr().err

        path.write_text('# old\n', encoding='utf-8')
        assert main(['export', '--client', self.TARGET, '--check', '-o', str(path)]) == 1
        assert path.read_text(encoding='utf-8') == '# old\n'

    def test_check_reads_a_checkout_with_the_platforms_line_endings(self, tmp_path):
        path = tmp_path / 'openapi.json'
        assert main(['export', '--openapi', self.TARGET, '-o', str(path)]) == 0
        path.write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))
        assert main(['export', '--openapi', self.TARGET, '--check', '-o', str(path)]) == 0

    def test_check_with_no_file_to_compare_is_a_mistake_in_the_command(self, capsys):
        assert main(['export', '--client', self.TARGET, '--check']) == 2
        assert '--output' in capsys.readouterr().err

    def test_it_is_the_same_text_every_time(self):
        assert to_client(SpareParts) == to_client(SpareParts)
        assert client_name(contract_of(SpareParts)) == 'SparePartsClient'

    def test_a_contract_no_module_can_import_is_refused(self):
        @service(name='inner', version='v1')
        class Inner:
            class A(Resource):
                id: int = Field(pk=True)
        with pytest.raises(ConfigurationError, match='declared inside a function'):
            to_client(Inner)
        with pytest.raises(TypeError, match='is a resource'):
            to_client(SpareParts.Piece)
