"""The Django field each contract field implies (ADR-031)."""
import datetime
import uuid
from decimal import Decimal
from typing import Literal, Optional

import pytest
from django.db import models
from django.db.migrations.writer import MigrationWriter

from remote_framework import Field, Message, Resource, contract_of
from remote_framework.model_fields import ContractDecimalField, ListDefault, django_field


class Punto(Message):
    x: int
    y: int = Field(default=0)


class Muestra(Resource, operations=['list', 'get', 'create', 'update']):
    id: int = Field(pk=True)
    activo: bool = Field(default=True)
    cantidad: int = Field(ge=0)
    ratio: float
    precio: Decimal = Field(gt=Decimal('0'))
    nombre: str = Field(max_length=40)
    notas: Optional[str]
    dia: Optional[datetime.date]
    alta: datetime.datetime = Field(read_only=True)
    lote: Optional[uuid.UUID]
    estado: Literal['abierto', 'cerrado'] = Field(default='abierto')
    etiquetas: list[str] = Field(default=[])
    medidas: list[int] = Field(default=[3, 5])
    origen: Optional[Punto] = Field(default=None)
    viejo: Optional[str] = Field(deprecated='use nombre')


RESOURCE = contract_of(Muestra)


def made(name):
    return django_field(RESOURCE.field(name))


@pytest.mark.parametrize('name, kind', [
    ('activo', models.BooleanField),
    ('cantidad', models.BigIntegerField),
    ('ratio', models.FloatField),
    ('precio', ContractDecimalField),
    ('nombre', models.CharField),
    ('notas', models.TextField),
    ('dia', models.DateField),
    ('alta', models.DateTimeField),
    ('lote', models.UUIDField),
    ('etiquetas', models.JSONField),
    ('origen', models.JSONField),
])
def test_each_type_has_its_django_field(name, kind):
    assert type(made(name)) is kind


def test_an_int_is_big_because_the_contract_sets_no_32_bit_limit():
    # A key past two thousand million would be refused by an IntegerField's form.
    assert made('cantidad').formfield().clean('3000000000') == 3000000000


def test_a_text_with_a_length_is_a_char_field_of_that_length():
    assert made('nombre').max_length == 40


class TestWhatAFormMayLeaveOut:
    def test_a_field_a_create_needs_is_required(self):
        assert not made('cantidad').blank and not made('cantidad').null

    def test_a_nullable_field_may_be_empty(self):
        assert made('notas').blank and made('notas').null

    def test_a_field_with_a_default_may_be_left_out(self):
        assert made('activo').blank and made('activo').default is True

    def test_a_read_only_field_is_not_edited(self):
        assert not made('alta').editable

    def test_a_read_only_key_may_be_empty_since_a_new_record_has_none(self):
        key = made('id')
        assert key.null and key.blank and not key.editable


def test_choices_are_the_contracts():
    assert made('estado').choices == [('abierto', 'abierto'), ('cerrado', 'cerrado')]
    assert made('estado').default == 'abierto'


def test_a_deprecated_field_says_so_in_its_help_text():
    assert made('viejo').help_text == 'Deprecated: use nombre'


class TestJsonDefaults:
    def test_an_empty_list_default_is_a_fresh_list(self):
        assert made('etiquetas').default is list

    def test_a_list_default_is_a_fresh_copy_each_time(self):
        default = made('medidas').default
        first = default()
        first.append(9)
        assert default() == [3, 5]

    def test_a_message_defaults_to_null(self):
        assert made('origen').default is None


class Precio(models.Model):
    precio = django_field(RESOURCE.field('precio'))

    class Meta:
        app_label = 'tests'
        managed = False


class TestADecimalHasNoInventedPrecision:
    def test_it_passes_djangos_checks_without_max_digits(self, monkeypatch):
        # Whether a DecimalField may go without precision is the database's
        # question: MySQL and Oracle say no, and so does every database before
        # Django 5. A remote model has no column to ask about.
        from django.db import connection
        monkeypatch.setattr(connection.features, 'supports_no_precision_decimalfield',
                            False, raising=False)
        plain = models.DecimalField(max_digits=None, decimal_places=None)
        plain.set_attributes_from_name('plain')
        plain.model = Precio
        assert plain.check(databases=['default'])          # the setting bites
        assert Precio._meta.get_field('precio').check(databases=['default']) == []

    def test_it_keeps_every_digit_the_contract_allows(self):
        value = '12345678901234567890.123456789'
        assert made('precio').to_python(value) == Decimal(value)
        assert made('precio').formfield().clean(value) == Decimal(value)


def test_every_field_can_be_written_into_a_migration():
    # makemigrations writes an unmanaged model's fields too: a field that
    # cannot be serialised would stop every migration of the project.
    for spec in RESOURCE.fields:
        field = django_field(spec)
        field.set_attributes_from_name(spec.name)
        MigrationWriter.serialize(field)


def test_a_list_default_survives_a_migration_round_trip():
    text, imports = MigrationWriter.serialize(ListDefault([3, 5]))
    namespace = {}
    exec('\n'.join(sorted(imports)) + f'\nvalue = {text}', namespace)
    assert namespace['value'] == ListDefault([3, 5]) and namespace['value']() == [3, 5]
