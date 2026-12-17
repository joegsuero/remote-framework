"""An action never loses a concurrent write, on any store (ADR-024).

`ResourceHandler.act` used to read the record, run the implementation and
write what it returned, three steps with nothing tying them together. Two
reservations at once read the same value, and the second write erased the
first: a four-service shop sold the last unit thirty times over, and its
`reserved` column read 1 (microservices-demo, HALLAZGOS H-09).

Now the write is conditional on the record being what the implementation
saw, and the cycle runs again when it is not. What every store has to do for
that -- the conditional write, the action run again, thirty reservations at
once -- is in the public suite (``StoreConformance``, ADR-036), which
``test_servers.py`` runs over each store. What is left here is the handler's
side: a store that cannot write conditionally is refused an action.
"""
import pytest

from remote_framework.conformance import PRODUCTO, contar, destino
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import ResourceHandler, Store


def take_one(record, motivo=''):
    if record['stock'] < 1:
        from remote_framework.handler import InvalidInput
        raise InvalidInput({'stock': ['none left']})
    return {'stock': record['stock'] - 1}


class TestAStoreThatCannotWriteConditionally:
    class Plain(Store):
        def update(self, pk, values):
            return None

    def test_it_cannot_serve_an_action(self):
        with pytest.raises(ConfigurationError, match=r'expected.*erase the first'):
            ResourceHandler(PRODUCTO, self.Plain(),
                            actions={'cerrar': take_one, 'destino': destino, 'contar': contar})

    def test_it_still_serves_a_resource_without_actions(self):
        from remote_framework import Field, Resource, contract_of, service

        @service(name='simple', version='v1')
        class Simple:
            class Cosa(Resource):
                id: int = Field(pk=True)

        ResourceHandler(contract_of(Simple).resource('Cosa'), self.Plain())
