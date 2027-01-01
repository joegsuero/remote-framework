"""The gRPC messages every language already knows, built in memory like the contract's.

- ``google.rpc.Status`` and its details, which a server sends in the trailing metadata
  ``grpc-status-details-bin`` and the gRPC library of any language reads:
  ``BadRequest`` with each field refused, ``ErrorInfo`` with the code and the values of
  a declared business error, ``RetryInfo`` with the time to wait.
- ``grpc.health.v1``, and ``grpc.reflection`` in its two versions.

Written out here, and not taken from ``googleapis-common-protos``, ``grpcio-status`` or
``grpcio-reflection``: they are a few messages that no longer change, and each of those
packages asks for a protobuf of its own. They live in a pool of their own, so a service
that has those packages too meets no message declared twice.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from typing import Any

from google.protobuf import (
    any_pb2,
    descriptor_pb2,
    descriptor_pool,
    duration_pb2,
    message_factory,
)

#: Where the gRPC library of every language looks for a ``google.rpc.Status``.
DETAILS_METADATA = 'grpc-status-details-bin'

_F = descriptor_pb2.FieldDescriptorProto
_TYPES = {'string': _F.TYPE_STRING, 'bytes': _F.TYPE_BYTES, 'int32': _F.TYPE_INT32}

#: Each message with its fields, as ``name: type = number``. ``*`` is repeated, and a
#: type with a dot is another message.
_Fields = dict[str, tuple[str, int]]

_STATUS: dict[str, _Fields] = {
    'Status': {'code': ('int32', 1), 'message': ('string', 2),
               'details': ('*.google.protobuf.Any', 3)}}

_DETAILS: dict[str, _Fields] = {
    'RetryInfo': {'retry_delay': ('.google.protobuf.Duration', 1)},
    'BadRequest': {'field_violations': ('*.google.rpc.BadRequest.FieldViolation', 1)},
    'BadRequest.FieldViolation': {'field': ('string', 1), 'description': ('string', 2)},
    'ErrorInfo': {'reason': ('string', 1), 'domain': ('string', 2),
                  'metadata': ('*.google.rpc.ErrorInfo.MetadataEntry', 3)},
    # How a map<string, string> is declared.
    'ErrorInfo.MetadataEntry': {'key': ('string', 1), 'value': ('string', 2)}}

_REFLECTION: dict[str, _Fields] = {
    'ServerReflectionRequest': {
        'host': ('string', 1), 'file_by_filename': ('string', 3),
        'file_containing_symbol': ('string', 4),
        'file_containing_extension': ('.{package}.ExtensionRequest', 5),
        'all_extension_numbers_of_type': ('string', 6), 'list_services': ('string', 7)},
    'ExtensionRequest': {'containing_type': ('string', 1), 'extension_number': ('int32', 2)},
    'ServerReflectionResponse': {
        'valid_host': ('string', 1),
        'original_request': ('.{package}.ServerReflectionRequest', 2),
        'file_descriptor_response': ('.{package}.FileDescriptorResponse', 4),
        'all_extension_numbers_response': ('.{package}.ExtensionNumberResponse', 5),
        'list_services_response': ('.{package}.ListServiceResponse', 6),
        'error_response': ('.{package}.ErrorResponse', 7)},
    'FileDescriptorResponse': {'file_descriptor_proto': ('*bytes', 1)},
    'ExtensionNumberResponse': {'base_type_name': ('string', 1),
                                'extension_number': ('*int32', 2)},
    'ListServiceResponse': {'service': ('*.{package}.ServiceResponse', 1)},
    'ServiceResponse': {'name': ('string', 1)},
    'ErrorResponse': {'error_code': ('int32', 1), 'error_message': ('string', 2)}}

#: The fields of a message of which only one is sent, by the name of the choice.
_CHOICES = {'ServerReflectionRequest': ('message_request', 3),
            'ServerReflectionResponse': ('message_response', 4)}

REFLECTION_PACKAGES = ('grpc.reflection.v1', 'grpc.reflection.v1alpha')


def _file(name: str, package: str, messages: Mapping[str, _Fields],
          dependency: tuple[str, ...] = ()) -> descriptor_pb2.FileDescriptorProto:
    built = descriptor_pb2.FileDescriptorProto(name=name, package=package, syntax='proto3',
                                               dependency=dependency)
    made: dict[str, Any] = {}
    for message, fields in messages.items():
        outer, _, inner = message.rpartition('.')
        described = made[message] = (made[outer].nested_type if outer
                                     else built.message_type).add(name=inner)
        described.options.map_entry = message.endswith('Entry')
        if not described.options.map_entry:
            described.ClearField('options')
        choice, first = _CHOICES.get(message, ('', 0))
        if choice:
            described.oneof_decl.add(name=choice)
        for field, (kind, number) in fields.items():
            added = described.field.add(name=field, number=number, label=(
                _F.LABEL_REPEATED if kind.startswith('*') else _F.LABEL_OPTIONAL))
            kind = kind.lstrip('*').format(package=package)
            if kind.startswith('.'):
                added.type, added.type_name = _F.TYPE_MESSAGE, kind
            else:
                added.type = _TYPES[kind]
            if choice and number >= first:
                added.oneof_index = 0
    return built


def _health() -> descriptor_pb2.FileDescriptorProto:
    built = _file('grpc/health/v1/health.proto', 'grpc.health.v1', {
        'HealthCheckRequest': {'service': ('string', 1)}, 'HealthCheckResponse': {}})
    answer = built.message_type[1]
    status = answer.enum_type.add(name='ServingStatus')
    for number, name in enumerate(('UNKNOWN', 'SERVING', 'NOT_SERVING', 'SERVICE_UNKNOWN')):
        status.value.add(name=name, number=number)
    answer.field.add(name='status', number=1, type=_F.TYPE_ENUM, label=_F.LABEL_OPTIONAL,
                     type_name='.grpc.health.v1.HealthCheckResponse.ServingStatus')
    built.service.add(name='Health').method.add(
        name='Check', input_type='.grpc.health.v1.HealthCheckRequest',
        output_type='.grpc.health.v1.HealthCheckResponse')
    return built


def _reflection(package: str) -> descriptor_pb2.FileDescriptorProto:
    built = _file(f'{package.replace(".", "/")}/reflection.proto', package, _REFLECTION)
    built.service.add(name='ServerReflection').method.add(
        name='ServerReflectionInfo', input_type=f'.{package}.ServerReflectionRequest',
        output_type=f'.{package}.ServerReflectionResponse',
        client_streaming=True, server_streaming=True)
    return built


@functools.cache
def pool() -> Any:
    """The standard messages, in a pool of their own."""
    made = descriptor_pool.DescriptorPool()
    for known in (any_pb2, duration_pb2):
        made.AddSerializedFile(known.DESCRIPTOR.serialized_pb)
    made.Add(_file('google/rpc/status.proto', 'google.rpc', _STATUS,
                   ('google/protobuf/any.proto',)))
    made.Add(_file('google/rpc/error_details.proto', 'google.rpc', _DETAILS,
                   ('google/protobuf/duration.proto',)))
    made.Add(_health())
    for package in REFLECTION_PACKAGES:
        made.Add(_reflection(package))
    return made


@functools.cache
def message(name: str) -> Any:
    """The class of a standard message, by its full name."""
    return message_factory.GetMessageClass(pool().FindMessageTypeByName(name))


# --- THE DETAILS OF AN ERROR ----------------------------------------------------------

def bad_request(errors: Mapping[str, Any]) -> Any:
    """``{field: [what is wrong with it]}`` as a ``google.rpc.BadRequest``."""
    return message('google.rpc.BadRequest')(field_violations=[
        # An error of no field in particular is one of the whole request.
        {'field': '' if field == 'non_field_errors' else field, 'description': str(text)}
        for field, texts in errors.items()
        for text in (texts if isinstance(texts, (list, tuple)) else [texts])])


def error_info(reason: str, domain: str, data: Mapping[str, Any]) -> Any:
    """A declared business error: its code as the reason, its values as text."""
    return message('google.rpc.ErrorInfo')(reason=reason, domain=domain, metadata={
        name: value if isinstance(value, str) else json.dumps(value, default=str)
        for name, value in data.items()})


def retry_info(seconds: float) -> Any:
    info = message('google.rpc.RetryInfo')()
    info.retry_delay.FromNanoseconds(int(seconds * 1e9))
    return info


def status(code: int, text: str, details: list[Any]) -> bytes:
    """A ``google.rpc.Status``, as :data:`DETAILS_METADATA` carries it."""
    return bytes(message('google.rpc.Status')(code=code, message=text, details=[
        {'type_url': f'type.googleapis.com/{detail.DESCRIPTOR.full_name}',
         'value': detail.SerializeToString()} for detail in details]).SerializeToString())


__all__ = ['DETAILS_METADATA', 'REFLECTION_PACKAGES', 'bad_request', 'error_info', 'message',
           'pool', 'retry_info', 'status']
