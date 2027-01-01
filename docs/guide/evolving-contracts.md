# Evolving contracts

A contract with clients is a promise. The library makes a broken promise a
CI failure instead of an incident.

## The rule

Within one version (`v1`), only **compatible** changes. A breaking change
means a new version (`v2`), served alongside `v1` until its clients move.

| Compatible | Breaking |
|:--|:--|
| Adding a resource, an operation, an action, a field a write does not require | Removing any of them |
| Adding a lookup, an ordering, a search | Removing one |
| Loosening a bound, a longer `max_length` | Tightening what a written field accepts |
| Making a read-only field writable | Making a writable field read-only, or newly required |
| Renaming a `Message` (the wire carries no name) | Changing a type, letting a field become null, changing the key |
| Taking batches, or bigger ones (`batch=`, on a resource or an action) | Taking smaller ones, or none |
| Any change of `cache=`, though a longer one means older reads | |
| Adding a caller to `callers=`, or dropping `callers=` | Removing a caller, or restricting an operation that was open |
| Answering one more [business error](contracts.md#business-errors), or one less | Changing an error's status, or removing a value it carries |
| Sending one more [event](contracts.md#events); in one, a field with a default or that can be null | Removing an event or changing its `type=`; in one, [the rest](#events) |

Compatible means **the service first, then its clients**. An answer may bring
a field an older client does not know, and it is left out. A write may not: a
field, a parameter or a filter the service does not declare is a 400 that names
it, over HTTP and gRPC, because a value ignored is a value lost without an
error.

Changing an error's `code` is removing one and adding another: compatible for
`contract diff`, since a client that does not know the new code still gets an
error with its status, but its `except OutOfStock` stops matching. Keep the
code.

Removing a field, or an event, that was never deprecated fails **even across a major
version**: deprecate first (`Field(deprecated="use price_net")`), so clients
of the old version are warned before it goes. `remote contract usage
contracts.catalog:Catalog` says [which of them still use
it](production.md#who-still-uses-what-is-deprecated).

### Events

An event is read both ways. A consumer with the old contract reads what is sent
from today, and one that has the new contract reads what was written yesterday
and still waits in the outbox or the queue. So more breaks it than an answer:

| In an event | Breaks? | Because |
|:--|:--|:--|
| A field more, with a default or `Optional` | No | One written before is read with the default, or `None` |
| A field more, with neither | Yes | One written before is refused |
| A field that can be null now | Yes | An old consumer counts on a value |
| A field that can no longer be null | Yes | One written before may hold a null |
| A field less, or of another type | Yes | An old consumer reads it |
| Another limit, pattern or list of choices, either way | No | They are checked when it is written, not when it is read. A consumer may meet a choice it does not know |

A new version is a new type, `orders.v2.OrderPlaced`, so nobody who reads `v1`
is sent `v2`. Send both until the last consumer has moved. An event with a
`type=` of its own has to change it: a breaking change under the same type fails
even in a new version.

## In CI

Commit what the contract exported last time, and compare against it on every
change:

```bash
remote export --openapi contracts.catalog:Catalog -o contracts/catalog.v1.json   # commit this
remote contract diff contracts/catalog.v1.json contracts.catalog:Catalog          # exits 1 on breaking
remote contract lock --check contracts.catalog:Catalog                             # gRPC field numbers
remote export --client contracts.catalog:Catalog -o contracts/catalog_client.py --check   # the typed client
```

A breaking change within `v1` prints what breaks and why:

```text
catalog v1 -> v1: 1 breaking change, 1 compatible

  BREAKING    Product.name
              accepts at most 60 characters instead of at most 100 characters:
              a longer value that was valid is refused
  compatible  Product.brand
              was added

Breaking changes within v1: every client built against v1 breaks when this is
deployed. Undo them, or publish the contract as v2 and keep serving v1 until
its clients have moved.
```

`--json` gives the same for a machine. The comparison also works between two
declarations (`module:OldClass module:NewClass`) or two exported files.

## A new major version

Declare `v2` as a new `@service` class (it may reuse `Message` classes), and
serve both: two routers, two WSGI mounts, two `serve()` includes. Announce the
end of the old one:

```python
@service(name="catalog", version="v1", deprecated="use v2", sunset="2027-06-30")
class CatalogV1:
    ...
```

Every answer from `v1` then carries `Deprecation` and `Sunset` headers, and
every client logs a warning once per host. To see from the service who still
calls it, use [`remote contract
usage`](production.md#who-still-uses-what-is-deprecated).

## gRPC field numbers

A protobuf field is identified on the wire by its number, not its name. The
lock file (`<name>.<version>.lock.json`, next to the contract's module) fixes
every number: a number never changes, a new field gets the next free one, and
a removed field's number is reserved for good, so an old client can never read
a new field's data as an old one's. Run `remote contract lock` after changing
the contract and commit the result; `--check` in CI fails when someone forgot.

## Other languages, and contracts you receive

```bash
remote export --openapi contracts.catalog:Catalog   # OpenAPI 3.1, byte-stable, for any HTTP client
remote export --proto contracts.catalog:Catalog     # a .proto, for gRPC clients in other languages
```

`remote_framework.openapi.from_openapi(document)` reads an exported document
back into the same contract, so a service can depend on another's published
`openapi.json` instead of its Python package. It reads documents this library
exported (they carry `x-remote-*` extensions), not arbitrary OpenAPI.
