"""The example end to end: both services as real processes, on loopback.

What ``docker compose up`` runs, without Docker: the Django catalog under
uvicorn (ASGI) and the FastAPI orders service, each signing its calls to the
other, each exporting its spans as JSON lines on stdout. Then the walk-through
in ``smoke.py``, and a look at the spans: one trace, crossing both services in
both directions, each call under the span of the service that made it.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

pytest.importorskip('django')
pytest.importorskip('fastapi')
pytest.importorskip('uvicorn')
pytest.importorskip('sqlalchemy')
pytest.importorskip('opentelemetry.sdk')

HERE = Path(__file__).resolve().parent.parent

KEYS = {
    'ORDERS_TO_CATALOG_KEY': 'example-orders-to-catalog-key-change-me',
    'CATALOG_TO_ORDERS_KEY': 'example-catalog-to-orders-key-change-me',
    'SHOP_TO_CATALOG_KEY': 'example-shop-to-catalog-key-change-me',
    'SHOP_TO_ORDERS_KEY': 'example-shop-to-orders-key-change-me',
}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return int(probe.getsockname()[1])


def wait_until_healthy(url: str, process: subprocess.Popen[bytes], log: Path) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f'{url} exited:\n{log.read_text()}')
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    raise AssertionError(f'{url} never answered:\n{log.read_text()}')


class Services:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.catalog_port, self.orders_port = free_port(), free_port()
        self.catalog_url = f'http://127.0.0.1:{self.catalog_port}/api'
        self.orders_url = f'http://127.0.0.1:{self.orders_port}/api'
        self.logs = {'catalog': tmp / 'catalog.log', 'orders': tmp / 'orders.log'}
        self.processes: list[subprocess.Popen[bytes]] = []

    def env(self, service: str, **extra: str) -> dict[str, str]:
        env = {**os.environ, **KEYS, **extra}
        env['PYTHONPATH'] = os.pathsep.join([str(HERE / 'shared'), str(HERE / service)])
        env['PYTHONUNBUFFERED'] = '1'
        # Loopback is what these processes talk over; only the dev profile
        # lets a client call it. Compose runs them under `internal`.
        env['REMOTE_MODEL_SECURITY_PROFILE'] = 'dev'
        env['REMOTE_MODEL_INSTRUMENTATION'] = 'remote_framework.otel.OpenTelemetryInstrumentation'
        env['OTEL_TRACES_EXPORTER'] = 'console'
        env.pop('OTEL_EXPORTER_OTLP_ENDPOINT', None)
        env.pop('DJANGO_SETTINGS_MODULE', None)
        return env

    def start(self) -> None:
        catalog_env = self.env('catalog', CATALOG_DATABASE=str(self.tmp / 'catalog.sqlite3'),
                               REMOTE_SERVICES__ORDERS__URL=self.orders_url)
        subprocess.run([sys.executable, 'manage.py', 'migrate', '--verbosity', '0'],
                       cwd=HERE / 'catalog', env=catalog_env, check=True)
        orders_env = self.env(
            'orders', ORDERS_DATABASE_URL=f'sqlite:///{self.tmp / "orders.sqlite3"}',
            REMOTE_SERVICES__CATALOG__URL=self.catalog_url)
        for service, app, port, env in (
                ('catalog', 'catalog_site.asgi:application', self.catalog_port, catalog_env),
                ('orders', 'orders_app.main:app', self.orders_port, orders_env)):
            log = self.logs[service].open('wb')
            self.processes.append(subprocess.Popen(
                [sys.executable, '-m', 'uvicorn', app, '--host', '127.0.0.1',
                 '--port', str(port), '--lifespan', 'auto'],
                cwd=HERE / service, env=env, stdout=log, stderr=subprocess.STDOUT))
        for (service, url), process in zip(
                (('catalog', self.catalog_url), ('orders', self.orders_url)), self.processes,
                strict=True):
            wait_until_healthy(f'{url}/_health', process, self.logs[service])

    def stop(self) -> None:
        for process in self.processes:
            process.terminate()
        for process in self.processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()

    def spans(self, service: str) -> list[dict]:
        spans = []
        for line in self.logs[service].read_text().splitlines():
            if line.startswith('{'):
                try:
                    span = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if 'context' in span:
                    span['service'] = service
                    spans.append(span)
        return spans


@pytest.fixture(scope='module')
def services(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Services]:
    running = Services(tmp_path_factory.mktemp('shop'))
    try:
        running.start()
        yield running
    finally:
        running.stop()


@pytest.fixture(scope='module')
def walked(services: Services) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HERE / 'smoke.py')], capture_output=True, text=True,
        env={**os.environ, **KEYS, 'CATALOG_URL': services.catalog_url,
             'ORDERS_URL': services.orders_url},
        timeout=60)


def test_the_walk_through_does_what_it_says(walked: subprocess.CompletedProcess[str]) -> None:
    assert walked.returncode == 0, walked.stdout + walked.stderr
    assert 'All steps passed' in walked.stdout


def test_each_service_is_one_server_span_per_request_named_by_its_route(
        services: Services, walked: subprocess.CompletedProcess[str]) -> None:
    orders = [s for s in services.spans('orders') if s['kind'] == 'SpanKind.SERVER']
    names = {s['name'] for s in orders}
    assert 'POST /v1/orders/' in names or 'POST /api/v1/orders/' in names, names
    assert 'POST' not in names, 'a server span the middleware never named'
    catalog = [s for s in services.spans('catalog') if s['kind'] == 'SpanKind.SERVER']
    assert any(s['name'].startswith('POST /api/v1/products/') for s in catalog)


def test_one_trace_crosses_both_services_each_call_under_its_callers_span(
        services: Services, walked: subprocess.CompletedProcess[str]) -> None:
    spans = services.spans('catalog') + services.spans('orders')
    by_id = {s['context']['span_id']: s for s in spans}

    def ancestors(span: dict) -> Iterator[dict]:
        while span.get('parent_id') in by_id:
            span = by_id[span['parent_id']]
            yield span

    # Orders reserving stock: the catalog serves it under the call orders made,
    # which hangs off the span of the order orders was serving.
    reserve = next(s for s in spans if s['service'] == 'catalog'
                   and s['kind'] == 'SpanKind.SERVER' and s['name'].endswith('/reserve/'))
    up = list(ancestors(reserve))
    assert [s['service'] for s in up[:2]] == ['orders', 'orders'], up
    assert up[0]['kind'] == 'SpanKind.CLIENT'
    assert up[1]['kind'] == 'SpanKind.SERVER' and 'orders' in up[1]['name']

    # The catalog asking orders whether a product still has orders, the other way.
    asked = [s for s in spans if s['service'] == 'orders' and s['kind'] == 'SpanKind.SERVER'
             and s['name'].endswith('/v1/orders/') and s['name'].startswith('GET')]
    assert asked, 'the catalog never called orders'
    up = list(ancestors(asked[0]))
    assert up[0]['service'] == 'catalog' and up[0]['kind'] == 'SpanKind.CLIENT', up
    assert up[1]['service'] == 'catalog' and up[1]['kind'] == 'SpanKind.SERVER', up

    assert len({s['context']['trace_id'] for s in [reserve, *ancestors(reserve)]}) == 1
