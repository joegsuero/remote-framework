"""A recording instrumentation sink, shared by the observability tests.

It lives outside ``tests/core`` on purpose: ``REMOTE_MODEL_INSTRUMENTATION``
takes a dotted path, and the test modules themselves are imported by pytest
under their bare names, so importing one by path would build a *second* copy of
the class and every ``isinstance`` check would fail.
"""

from remote_framework.observability import Instrumentation


class SpyInstrumentation(Instrumentation):
    """Records everything instead of dropping it.

    Trace propagation is inherited unchanged -- what is under test is what the
    library *emits*, not a different propagation scheme.
    """

    def __init__(self):
        self.spans = []
        self.counters = []
        self.histograms = []

    def start_span(self, name, attributes=None):
        span = super().start_span(name, attributes)
        self.spans.append(span)
        return span

    def counter(self, name, value=1, attributes=None):
        self.counters.append((name, value, dict(attributes or {})))

    def histogram(self, name, value, attributes=None):
        self.histograms.append((name, value, dict(attributes or {})))

    # --- QUERIES ---

    def counter_values(self, name):
        return [value for recorded, value, _ in self.counters
                if recorded == name]

    def histogram_values(self, name):
        return [value for recorded, value, _ in self.histograms
                if recorded == name]

    def attributes_of(self, name):
        """Attributes of the first recorded metric called ``name``."""
        for recorded, _, attributes in self.counters + self.histograms:
            if recorded == name:
                return attributes
        return None
