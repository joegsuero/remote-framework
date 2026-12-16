"""The manager: one backend cache per model, never one per process."""
import responses
from django.db import models
from django.test import override_settings

from remote_framework.django import RemoteModel
from tests.models import FakeProduct, RemoteUser

BASE = 'https://catalog.test/api'


class Alpha(RemoteModel):
    name = models.CharField(max_length=10)
    remote_endpoint = 'alpha/'
    remote_auth_method = 'token'
    remote_auth_config = {'token': 'alpha-token'}

    class Meta:
        app_label = 'tests'
        managed = False


class Beta(RemoteModel):
    name = models.CharField(max_length=10)
    remote_endpoint = 'beta/'
    remote_auth_method = 'token'
    remote_auth_config = {'token': 'beta-token'}

    class Meta:
        app_label = 'tests'
        managed = False


class TestEachModelHasItsOwnCache:
    def test_two_models_do_not_share_the_cache(self):
        assert FakeProduct.objects._backends is not RemoteUser.objects._backends

    def test_nor_the_lock(self):
        assert FakeProduct.objects._backends_lock is not RemoteUser.objects._backends_lock

    @responses.activate
    def test_each_model_sends_its_own_credential(self, monkeypatch):
        # The consequence of a shared cache: the first model to build a
        # backend lent it, with its token, to every other remote model.
        import ipaddress
        monkeypatch.setattr(
            'remote_framework.security.resolve_hostname',
            lambda hostname, use_cache=True: [ipaddress.ip_address('93.184.216.34')])
        responses.add(responses.GET, f'{BASE}/alpha/', json={'count': 0, 'results': []})
        responses.add(responses.GET, f'{BASE}/beta/', json={'count': 0, 'results': []})

        with override_settings(REMOTE_MODEL_BASE_URL=BASE, REMOTE_MODEL_MAX_RETRIES=0):
            for model in (Alpha, Beta):
                model.objects.reset_backend()
            list(Alpha.objects.all())
            list(Beta.objects.all())

        sent = {call.request.url.rsplit('/', 2)[-2]: call.request.headers['Authorization']
                for call in responses.calls}
        assert sent == {'alpha': 'Token alpha-token', 'beta': 'Token beta-token'}
