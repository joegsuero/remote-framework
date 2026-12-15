"""How fast a contract is served and called: the library's own cost, then real sockets.

    python benchmarks/load.py               # about a minute
    python benchmarks/load.py --quick       # seconds; what tests/test_benchmarks.py runs

Each row is one way of reaching the same record: the handler alone (no
network: what the library itself costs), then HTTP and gRPC over loopback,
from one thread and from several, with and without request signing. The
servers run in this process, so client and server share the machine's cores:
the numbers say how the paths compare, and an order of magnitude, not what a
deployment with its own machines would do. Run it where you deploy.

Nothing here needs Django; gRPC rows need the ``grpc`` extra and are skipped
without it.
"""
import argparse
import os
import platform
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from remote_framework import Field, Resource, configure, service
from remote_framework.client import client
from remote_framework.handler import MemoryStore, ResourceHandler
from remote_framework.resilience import NullCircuitBreaker
from remote_framework.serving import signed
from remote_framework.wsgi import wsgi_app

KEY_ID, SECRET = 'bench', 'k' * 32


@service(name='bench', version='v1')
class Bench:
    class Item(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        name: str = Field(max_length=50, filterable=['icontains'])
        price: Decimal = Field(gt=Decimal('0'), orderable=True)
        stock: int = Field(ge=0, filterable=['gt'])


ITEM = Bench.Item.__remote_contract__
ROWS = [{'id': n, 'name': f'item {n}', 'price': Decimal('1.50') + n, 'stock': n % 7}
        for n in range(1, 201)]


class _Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def _measure(call, requests, threads):
    """``(requests per second, [latencies in ms])`` for ``requests`` calls."""
    latencies = []
    lock = threading.Lock()

    def one(_):
        start = time.perf_counter()
        call()
        elapsed = (time.perf_counter() - start) * 1000
        with lock:
            latencies.append(elapsed)
    for _ in range(min(20, requests)):          # warm up: connections, caches
        call()
    began = time.perf_counter()
    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(one, range(requests)))
    return requests / (time.perf_counter() - began), latencies


def _row(name, threads, rate, latencies):
    ordered = sorted(latencies)

    def pct(p):
        return ordered[min(len(ordered) - 1, int(len(ordered) * p))]
    return (f'| {name} | {threads} | {rate:,.0f} | {statistics.median(ordered):.2f} '
            f'| {pct(0.95):.2f} | {pct(0.99):.2f} |')


def _http(authenticate):
    application = wsgi_app(Bench, {'Item': MemoryStore(ITEM, ROWS)},
                           authenticate=authenticate, anonymous=authenticate is None)
    server = make_server('127.0.0.1', 0, application, server_class=_Server,
                         handler_class=_Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f'http://127.0.0.1:{server.server_port}'


def _http_client(url, signing):
    from remote_framework.backends.http import HttpBackend
    options = {}
    if signing:
        from remote_framework.signing import RequestSigner
        options['signer'] = RequestSigner(SECRET, key_id=KEY_ID)
    return client(Bench, backend=HttpBackend(
        base_url=url, auth_method='none', max_retries=0,
        circuit_breaker=NullCircuitBreaker(), **options))


def run(requests, thread_counts):
    configure(REMOTE_MODEL_SECURITY_PROFILE='dev', REMOTE_MODEL_SIGNING_KEYS={KEY_ID: SECRET})
    rows = []

    # The library's own cost: parse the key, read the store, check the
    # record against the contract, build the wire form.
    handler = ResourceHandler(ITEM, MemoryStore(ITEM, ROWS))
    rate, latencies = _measure(lambda: handler.get('42'), requests * 5, 1)
    rows.append(_row('handler.get (no network)', 1, rate, latencies))

    for signing in (False, True):
        server, url = _http(signed() if signing else None)
        remote = _http_client(url, signing)
        label = 'HTTP get, signed' if signing else 'HTTP get'
        for threads in thread_counts:
            rate, latencies = _measure(lambda r=remote: r.Item.get(42), requests, threads)
            rows.append(_row(label, threads, rate, latencies))
        if not signing:
            listing = remote.Item.objects.filter(stock__gt=2).order_by('price')
            rate, latencies = _measure(lambda q=listing: list(q[:50]), requests // 2, 1)
            rows.append(_row('HTTP list, 50 records', 1, rate, latencies))
        server.shutdown()

    try:
        import grpc  # noqa: F401
    except ImportError:
        rows.append('| gRPC | - | skipped: the grpc extra is not installed | | | |')
    else:
        from remote_framework.backends.grpc_backend import GrpcBackend
        from remote_framework.binding.protobuf import make_lock
        from remote_framework.grpc_server import grpc_server
        lock = make_lock(Bench)
        for signing in (False, True):
            server = grpc_server(Bench, {'Item': MemoryStore(ITEM, ROWS)}, '127.0.0.1:0',
                                 lock=lock, authenticate=signed() if signing else None,
                                 anonymous=not signing)
            options = {}
            if signing:
                from remote_framework.signing import RequestSigner
                options['signer'] = RequestSigner(SECRET, key_id=KEY_ID)
            remote = client(Bench, backend=GrpcBackend(
                Bench, base_url=f'grpc://127.0.0.1:{server.port}', lock=lock,
                auth_method='none', max_retries=0, circuit_breaker=NullCircuitBreaker(),
                **options))
            label = 'gRPC get, signed' if signing else 'gRPC get'
            for threads in thread_counts:
                rate, latencies = _measure(lambda r=remote: r.Item.get(42), requests, threads)
                rows.append(_row(label, threads, rate, latencies))
            server.stop(0)
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--quick', action='store_true', help='a few requests per row')
    options = parser.parse_args(argv)
    requests, threads = (40, (1, 2)) if options.quick else (2000, (1, 8))
    print(f'remote-framework benchmark: Python {platform.python_version()}, '
          f'{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs, '
          f'{requests} requests per row\n')
    print('| Path | Threads | Requests/s | p50 ms | p95 ms | p99 ms |')
    print('|:--|--:|--:|--:|--:|--:|')
    for row in run(requests, threads):
        print(row)
    return 0


if __name__ == '__main__':
    sys.exit(main())
