"""gRPC server reflection: a port that says what it serves, for tools of any language.

``grpcurl``, Postman and the rest ask a server for its methods and messages instead of
being given a ``.proto``. ``grpc_server(..., reflection=True)`` answers them, in
``grpc.reflection.v1`` and in the ``v1alpha`` that older tools ask for.

It is off unless asked for, under every profile. What it answers is the contract, whole,
to whoever reaches the port and without authentication, as the protocol has no place for
it: the names of actions and fields that a caller is not allowed, among the rest. Calling
them still takes what it always did.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent import futures
from typing import TYPE_CHECKING, Any, cast

import grpc

from .binding import standard

if TYPE_CHECKING:
    from .binding.protobuf import ProtobufBinding

#: Streams answered at once. Each holds a thread for as long as the tool keeps it
#: open, and not one of those the calls run in.
STREAMS = 4


def reflection_handlers(binding: ProtobufBinding, health: bool) -> list[grpc.GenericRpcHandler]:
    """The reflection of a contract's service, one handler for each version."""
    services = sorted([binding.service, *(['grpc.health.v1.Health'] if health else []),
                       *(f'{package}.ServerReflection'
                         for package in standard.REFLECTION_PACKAGES)])
    threads = futures.ThreadPoolExecutor(STREAMS, thread_name_prefix='remote-reflection')
    return [_handler(package, services, (binding.pool, standard.pool()), threads)
            for package in standard.REFLECTION_PACKAGES]


def _handler(package: str, services: list[str], pools: tuple[Any, ...],
             threads: futures.ThreadPoolExecutor) -> grpc.GenericRpcHandler:
    request_class = standard.message(f'{package}.ServerReflectionRequest')
    response_class = standard.message(f'{package}.ServerReflectionResponse')

    def one(request: Any) -> dict[str, Any]:
        asked = request.WhichOneof('message_request')
        try:
            if asked == 'list_services':
                return {'list_services_response': {
                    'service': [{'name': name} for name in services]}}
            if asked == 'file_by_filename':
                return _files(_find(pools, 'FindFileByName', request.file_by_filename))
            if asked == 'file_containing_symbol':
                return _files(_file_of(pools, request.file_containing_symbol))
            if asked == 'all_extension_numbers_of_type':
                # It has none, being proto3, but it has to exist.
                name = request.all_extension_numbers_of_type
                _find(pools, 'FindMessageTypeByName', name)
                return {'all_extension_numbers_response': {'base_type_name': name}}
            code, text = ((grpc.StatusCode.NOT_FOUND, 'no extensions')
                          if asked == 'file_containing_extension'
                          else (grpc.StatusCode.INVALID_ARGUMENT, 'nothing was asked'))
        except KeyError:
            code, text = (grpc.StatusCode.NOT_FOUND,
                          f'not found: {getattr(request, cast(str, asked))}')
        return {'error_response': {'error_code': code.value[0], 'error_message': text}}

    def info(requests: Iterator[Any], context: grpc.ServicerContext) -> Iterator[Any]:
        for request in requests:
            yield response_class(valid_host=request.host, original_request=request,
                                 **one(request))

    cast(Any, info).experimental_thread_pool = threads
    return grpc.method_handlers_generic_handler(f'{package}.ServerReflection', {
        'ServerReflectionInfo': grpc.stream_stream_rpc_method_handler(
            info, request_deserializer=request_class.FromString,
            response_serializer=lambda message: message.SerializeToString())})


def _find(pools: tuple[Any, ...], by: str, name: str) -> Any:
    for pool in pools:
        find: Callable[[str], Any] = getattr(pool, by)
        try:
            return find(name)
        except KeyError:
            continue
    raise KeyError(name)


def _file_of(pools: tuple[Any, ...], symbol: str) -> Any:
    """The file that declares ``symbol``. Python's pool finds services and messages by
    it, and not the methods and fields that the protocol takes too."""
    for by in ('FindFileContainingSymbol', 'FindFieldByName', 'FindMethodByName'):
        try:
            found = _find(pools, by, symbol)
        except KeyError:
            continue
        if by == 'FindFileContainingSymbol':
            return found
        return (found.containing_service if by == 'FindMethodByName' else found).file
    raise KeyError(symbol)


def _files(file: Any) -> dict[str, Any]:
    """The file and every one it depends on, which saves the tool asking for each."""
    found: dict[str, bytes] = {}
    pending = [file]
    while pending:
        file = pending.pop()
        if file.name not in found:
            found[file.name] = file.serialized_pb
            pending.extend(file.dependencies)
    return {'file_descriptor_response': {'file_descriptor_proto': list(found.values())}}


__all__ = ['reflection_handlers']
