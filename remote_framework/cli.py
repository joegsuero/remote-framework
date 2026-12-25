"""``remote`` -- the command line side of the library.

``doctor`` audits a configuration, ``call`` makes one call to a service,
``export`` writes a contract's schema, ``contract draft`` writes a first contract
from models, ``contract diff`` fails on a breaking change, ``contract lock`` keeps
protobuf's field numbers, ``contract usage`` says who still uses what is
deprecated, ``contract map`` writes a page with every service, ``reconcile`` runs
the undos nobody ran and ``relay`` sends the events of an outbox.

``doctor`` audits the configuration a process would start with, so it has to
build it first. A Django project names its settings module: ``--settings``,
or ``DJANGO_SETTINGS_MODULE`` in the environment. Any other process names
what its own startup reads: ``--config remote.toml`` and ``--env``
for the sources ``configure()`` would read, or ``--app package.module`` to
import the module that calls ``configure()`` -- and with ``:name``, call the
function or app factory that does. With none of these it still runs, against
the library's own defaults, and says so -- that is useful for checking what a
bare install would do, and misleading if you thought you were auditing your
project, so the header always names what it read.
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import os
import sys
import textwrap
from collections.abc import Callable, Sequence
from types import ModuleType
from typing import TYPE_CHECKING, Any

from . import doctor

if TYPE_CHECKING:
    from .contract import ServiceSpec
    from .contract_diff import Diff
    from .usage import Use

    Painter = Callable[[str, str | None], str]

#: ANSI, applied only to a terminal. A report redirected to a file or a CI log
#: has to stay readable, and escape codes in a pasted issue do not.
_COLORS = {
    doctor.CRITICAL: '\033[31;1m',
    doctor.WARNING: '\033[33;1m',
    doctor.NOTE: '\033[2m',
}
_RESET = '\033[0m'
_BOLD = '\033[1m'
_DIM = '\033[2m'

WIDTH = 78


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Returns the process exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 2
    return args.handler(args)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='remote',
        description='Tools for remote-framework.')
    subcommands = parser.add_subparsers(dest='command')

    audit = subcommands.add_parser(
        'doctor',
        help='audit the configuration and report what is unsafe',
        description=(
            'Check the configuration and report what is unsafe, missing, or '
            'quietly doing nothing. Exits 1 when something critical is found, '
            'so it can gate a deploy.'))
    audit.add_argument(
        '--settings', metavar='MODULE',
        help='Django settings module (default: $DJANGO_SETTINGS_MODULE)')
    audit.add_argument(
        '--config', metavar='FILE', action='append', default=[],
        help='a TOML file of settings -- remote.toml, or a pyproject.toml with '
             '[tool.remote_framework]; repeat it to layer files, later ones win')
    audit.add_argument(
        '--env', action='store_true', dest='from_env',
        help='read the settings present in the environment, after any --config, '
             'as configure(from_env=True) does')
    audit.add_argument(
        '--app', metavar='MODULE[:NAME]',
        help='import the module whose startup calls configure(); with :NAME, '
             'also call that function or app factory with no arguments')
    audit.add_argument(
        '--online', action='store_true',
        help='allow DNS: resolve the base URL and classify its addresses')
    audit.add_argument(
        '--no-read-secrets', action='store_false', dest='read_secrets',
        help='do not read the variables and files secrets point at -- for '
             'CI, where production secrets are not present')
    audit.add_argument(
        '--strict', action='store_true',
        help='exit 1 on warnings too, not only on critical findings')
    audit.add_argument(
        '--json', action='store_true', dest='as_json',
        help='machine-readable output')
    audit.add_argument(
        '--no-color', action='store_true',
        help='never emit ANSI colour')
    audit.set_defaults(handler=_doctor_command)

    export = subcommands.add_parser(
        'export',
        help="write a contract's schema",
        description=(
            'Write the schema of a service declared with @service. TARGET is '
            'the decorated class as module:Class, imported from the working '
            'directory. The output is the same, byte for byte, for the same '
            'contract, so it can be committed and its diff reviewed.'))
    export.add_argument(
        'target', metavar='TARGET',
        help='the service class, such as contracts.catalog:Catalog')
    formats = export.add_mutually_exclusive_group(required=True)
    formats.add_argument(
        '--openapi', action='store_const', const='openapi', dest='format',
        help='OpenAPI 3.1, as JSON')
    formats.add_argument(
        '--proto', action='store_const', const='proto', dest='format',
        help='a .proto file for gRPC consumers in other languages; needs the '
             "contract's protobuf lock (remote contract lock)")
    formats.add_argument(
        '--client', action='store_const', const='client', dest='format',
        help='a Python module with the typed client, client(CatalogClient), '
             'for a type checker and an editor')
    export.add_argument(
        '--check', action='store_true',
        help='write nothing, and exit 1 if --output is not what would be '
             'written: for CI')
    export.add_argument(
        '-o', '--output', metavar='FILE',
        help='write to FILE instead of standard output')
    export.set_defaults(handler=_export_command)

    call = subcommands.add_parser(
        'call',
        help='call a service, signed, and print its answer',
        description=(
            'One call to a service, through the client of its contract and the '
            'configuration your process would use: signed, over HTTP or gRPC. '
            'The answer goes to standard output as JSON. With TARGET alone, ask '
            'the service whether it is up. A create, an update, a delete or an '
            'action happens for real, on the service the configuration names.'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent('''\
            examples:
              remote call contracts.catalog:Catalog --config remote.toml
              remote call contracts.catalog:Catalog Product get 7
              remote call contracts.catalog:Catalog Product list price__lt=10 ordering=-price limit=5
              remote call contracts.catalog:Catalog Product count status=open
              remote call contracts.catalog:Catalog Product update 7 price=9.99 tags=steel,m8
              remote call contracts.catalog:Catalog Product update 7 stock:=null address:='{"street": "Sol 1"}'
              remote call contracts.inventory:Inventory Stock reserve TRN-1 quantity=2

            exit codes:
              0 it answered; 1 it refused, or was not reached; 2 nothing was sent'''))
    call.add_argument(
        'target', metavar='TARGET',
        help='the service class, such as contracts.catalog:Catalog, or an exported .json')
    call.add_argument(
        'words', metavar='WORD', nargs='*',
        help='RESOURCE OPERATION [KEY] [NAME=VALUE ...]: an operation or an action of '
             'the contract, the key of the record when it is on one, and its filters, '
             'fields or parameters. NAME:=JSON for null, a message or a list of them')
    call.add_argument(
        '--url', help="call this address instead of the configured one, with the "
                      "service's own keys and timeouts")
    call.add_argument('--user', metavar='ID', help='the user the call is made for')
    call.add_argument('--tenant', metavar='ID', help='the tenant the call is made for')
    call.add_argument(
        '--idempotency-key', metavar='KEY',
        help='makes a create or an action safe to send again')
    call.add_argument(
        '--settings', metavar='MODULE',
        help='Django settings module (default: $DJANGO_SETTINGS_MODULE)')
    call.add_argument(
        '--config', metavar='FILE', action='append', default=[],
        help='a TOML file of settings; repeat it to layer files, later ones win')
    call.add_argument(
        '--env', action='store_true', dest='from_env',
        help='read the settings present in the environment, after any --config')
    call.add_argument(
        '--app', metavar='MODULE[:NAME]',
        help='import the module whose startup calls configure(); with :NAME, '
             'also call that function with no arguments')
    call.set_defaults(handler=_call_command)

    contract = subcommands.add_parser(
        'contract', help='work with contracts declared with @service',
        description='Work with contracts declared with @service.')
    contract.set_defaults(handler=lambda args: _usage(contract))
    contract_commands = contract.add_subparsers(dest='contract_command')
    drafted = contract_commands.add_parser(
        'draft',
        help='write a first contract from Django models or SQLAlchemy tables',
        description=(
            'Write a first contract from the models a service already has, for a '
            'person to edit. It is closed wherever opening it later breaks no '
            'client: resources only read, nothing can be filtered by, and a column '
            'whose name says it is a secret is left out, with the reason in a '
            'comment. What it writes can be served from those models as it is.'))
    drafted.add_argument(
        'targets', metavar='TARGET', nargs='+',
        help='a module of models, such as shop.models, or one of them, as '
             'shop.models:Product. A Table and a MetaData are named the same way')
    drafted.add_argument('--name', help="the service's name (default: the module's)")
    drafted.add_argument('--version', default='v1', help='its version (default: v1)')
    drafted.add_argument(
        '--operations', metavar='LIST', default='list,get',
        help='what every resource allows, separated by commas (default: list,get)')
    drafted.add_argument(
        '--settings', metavar='MODULE',
        help='Django settings module (default: $DJANGO_SETTINGS_MODULE)')
    drafted.add_argument(
        '-o', '--output', metavar='FILE',
        help='write to FILE, which must not exist, instead of standard output')
    drafted.set_defaults(handler=_contract_draft_command)
    compare = contract_commands.add_parser(
        'diff',
        help='compare two versions of a contract, failing on a breaking change',
        description=(
            'Compare two versions of a contract and sort every difference into '
            'breaking or compatible, for a client built against OLD. Exits 1 '
            'on a breaking change within one version, which is what a CI step '
            'wants; across a new major version breaking changes are expected '
            'and reported without failing. Exits 2 when the two cannot be '
            'compared.'))
    compare.add_argument(
        'old', metavar='OLD',
        help='the contract as it was: an exported .json, or module:Class')
    compare.add_argument(
        'new', metavar='NEW',
        help='the contract as it is: module:Class, or an exported .json')
    compare.add_argument(
        '--json', action='store_true', dest='as_json',
        help='machine-readable output')
    compare.set_defaults(handler=_contract_diff_command)
    mapped = contract_commands.add_parser(
        'map',
        help='write a page with every service, what it offers and who may call it',
        description=(
            'Write one Markdown page from the contracts of a system: a diagram of '
            'which service may call which, what each caller may call, and what each '
            'service offers. GitHub and GitLab show it as it is. The same contracts '
            'give the same text, so it can be committed and checked in CI.'))
    mapped.add_argument(
        'targets', metavar='TARGET', nargs='+',
        help='a service class, such as contracts.catalog:Catalog, an exported .json, '
             'a module, or a package, whose modules are all read')
    mapped.add_argument(
        '--check', action='store_true',
        help='write nothing, and exit 1 if --output is not what would be '
             'written: for CI')
    mapped.add_argument(
        '-o', '--output', metavar='FILE',
        help='write to FILE instead of standard output')
    mapped.set_defaults(handler=_contract_map_command)
    lock = contract_commands.add_parser(
        'lock',
        help="write or check the contract's protobuf field numbers",
        description=(
            'Write <name>.<version>.lock.json next to the module that declares '
            'the service: the number of every protobuf field, which is its '
            'identity on the wire. Numbers already in the lock never change; '
            "a new field gets the next free one; a removed field's number is "
            'reserved for good. It also records which actions are idempotent, '
            'and refuses an action that stops being so within a version. '
            'Commit the file. With --check, change nothing '
            'and exit 1 if the lock is missing or behind the contract, for CI.'))
    lock.add_argument(
        'target', metavar='TARGET',
        help='the service class, such as contracts.catalog:Catalog')
    lock.add_argument('--check', action='store_true',
                      help='exit 1 if the lock is missing or out of date; write nothing')
    lock.add_argument('-o', '--output', metavar='FILE',
                      help='the lock file, if not next to the module')
    lock.set_defaults(handler=_contract_lock_command)

    usage = contract_commands.add_parser(
        'usage',
        help='say which callers still use what the contract is retiring',
        description=(
            'For each deprecated field, parameter or version of the contract, which '
            'callers used it, how, and when last, from the table that '
            'REMOTE_MODEL_USAGE_STORE names. Exits 1 while anything is in use, or '
            'cannot be known not to be, so a script can wait for it before removing '
            'the field.'))
    usage.add_argument(
        'target', metavar='TARGET',
        help='the service class, such as contracts.catalog:Catalog, or an exported .json')
    usage.add_argument('--days', type=float, default=30, metavar='N',
                       help='how far back counts as still using it (default: 30)')
    usage.add_argument(
        '--settings', metavar='MODULE',
        help='Django settings module (default: $DJANGO_SETTINGS_MODULE)')
    usage.add_argument(
        '--config', metavar='FILE', action='append', default=[],
        help='a TOML file of settings; repeat it to layer files, later ones win')
    usage.add_argument(
        '--env', action='store_true', dest='from_env',
        help='read the settings present in the environment, after any --config')
    usage.add_argument(
        '--app', metavar='MODULE[:NAME]',
        help='import the module whose startup calls configure(); with :NAME, '
             'also call that function with no arguments')
    usage.add_argument('--json', action='store_true', dest='as_json',
                       help='machine-readable output')
    usage.set_defaults(handler=_contract_usage_command)

    reconcile = subcommands.add_parser(
        'reconcile',
        help='run the undos that failed writes left recorded',
        description=(
            'Run the undos serving hooks recorded with undo_later() and nobody '
            'ran: the process died, or the undo failed. Each one runs only when '
            'its undo_step still_needed() says so. Run it on a schedule, against '
            'the journal every process writes to. Exits 1 when an undo failed.'))
    reconcile.add_argument(
        '--import', metavar='MODULE', action='append', default=[], dest='imports',
        help='a module that registers undo steps with @undo_step; repeat it')
    reconcile.add_argument(
        '--older-than', metavar='SECONDS', type=float, default=None,
        help='only undos recorded at least this long ago '
             '(default: REMOTE_MODEL_UNDO_AFTER, 300)')
    reconcile.add_argument(
        '--dry-run', action='store_true',
        help='count what is waiting and run nothing')
    reconcile.add_argument(
        '--settings', metavar='MODULE',
        help='Django settings module (default: $DJANGO_SETTINGS_MODULE)')
    reconcile.add_argument(
        '--config', metavar='FILE', action='append', default=[],
        help='a TOML file of settings; repeat it to layer files, later ones win')
    reconcile.add_argument(
        '--env', action='store_true', dest='from_env',
        help='read the settings present in the environment, after any --config')
    reconcile.add_argument(
        '--app', metavar='MODULE[:NAME]',
        help='import the module whose startup calls configure(); with :NAME, '
             'also call that function with no arguments')
    reconcile.add_argument(
        '--json', action='store_true', dest='as_json',
        help='machine-readable output')
    reconcile.set_defaults(handler=_reconcile_command)

    relay = subcommands.add_parser(
        'relay',
        help='send the events of an outbox to your queue',
        description=(
            'Send the events a service wrote with its records to the queue its '
            'outbox sends to, the oldest first, and keep doing it until told to '
            'stop (SIGTERM, Ctrl-C). An event is deleted once it is sent, so one '
            'can be sent twice and none is lost. Several may run at once.'))
    relay.add_argument(
        'target', metavar='TARGET',
        help='the outbox, as module:name, such as orders.events:outbox')
    relay.add_argument(
        '--once', action='store_true',
        help='send what is waiting and end, for a schedule; exits 1 when an event '
             'could not be sent')
    relay.add_argument('--every', type=float, default=1.0, metavar='SECONDS',
                       help='how often to look when nothing was waiting (default: 1)')
    relay.add_argument('--batch', type=int, default=100, metavar='N',
                       help='how many events a transaction takes (default: 100)')
    relay.add_argument(
        '--settings', metavar='MODULE',
        help='Django settings module (default: $DJANGO_SETTINGS_MODULE)')
    relay.add_argument(
        '--config', metavar='FILE', action='append', default=[],
        help='a TOML file of settings; repeat it to layer files, later ones win')
    relay.add_argument(
        '--env', action='store_true', dest='from_env',
        help='read the settings present in the environment, after any --config')
    relay.add_argument(
        '--app', metavar='MODULE[:NAME]',
        help='import the module whose startup calls configure(); with :NAME, '
             'also call that function with no arguments')
    relay.set_defaults(handler=_relay_command)

    return parser


def _configured(args: argparse.Namespace) -> str | None:
    """Read the configuration the options name. Returns an error string, or ``None``."""
    if not (args.config or args.from_env or args.app):
        return _setup_django(args.settings)
    if args.settings:
        return ('--settings reads a Django settings module; --config, --env and --app '
                'build a configuration without Django. Give one or the other.')
    return _configure_without_django(args.config, args.from_env, args.app)


def _call_command(args: argparse.Namespace) -> int:
    from .exceptions import ContractError

    error = _configured(args)
    if error:
        print(error, file=sys.stderr)
        return 2
    try:
        spec = _contract_from(args.target)
        # The class when there is one: its lock is next to its module.
        service = _import_target(args.target) if ':' in args.target else spec
    except (LookupError, ContractError) as problem:
        print(problem, file=sys.stderr)
        return 2
    from .call import run
    return run(service, spec, args.words, url=args.url, user=args.user, tenant=args.tenant,
               idempotency_key=args.idempotency_key)


def _reconcile_command(args: argparse.Namespace) -> int:
    from . import saga
    from .handler import HandlerError

    error = _configured(args)
    if error:
        print(error, file=sys.stderr)
        return 2
    for module in args.imports:
        error = _import_app(module)
        if error:
            print(error, file=sys.stderr)
            return 2
    try:
        if saga.asynchronous_steps():
            # An `async def` undo needs a loop to be awaited on.
            import asyncio
            result = asyncio.run(saga.areconcile(older_than=args.older_than,
                                                 dry_run=args.dry_run))
        else:
            result = saga.reconcile(older_than=args.older_than, dry_run=args.dry_run)
    except HandlerError as error:
        print(f'The undo journal could not be read: {error}', file=sys.stderr)
        return 1
    if args.as_json:
        _write(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    else:
        _write(f'undone: {result.undone}, not needed: {result.not_needed}, '
               f'failed: {result.failed}, waiting: {result.waiting}')
    return 1 if result.failed else 0


def _doctor_command(args: argparse.Namespace) -> int:
    without_django = bool(args.config or args.from_env or args.app)
    if without_django and args.settings:
        print('--settings audits a Django settings module; --config, --env and '
              '--app build a configuration without Django. A process has one or '
              'the other: configure() refuses to run where Django settings are '
              'configured.', file=sys.stderr)
        return 2
    if without_django:
        error = _configure_without_django(args.config, args.from_env, args.app)
    else:
        error = _setup_django(args.settings)
    if error:
        print(error, file=sys.stderr)
        return 2

    report = doctor.run(online=args.online, read_secrets=args.read_secrets)

    if args.as_json:
        _write(json.dumps(report.as_dict(), indent=2, sort_keys=True))
    else:
        color = not args.no_color and sys.stdout.isatty()
        _write(render(report, color=color))

    return 1 if report.failed(strict=args.strict) else 0


def _usage(parser: argparse.ArgumentParser) -> int:
    parser.print_help()
    return 2


def _export_command(args: argparse.Namespace) -> int:
    from . import openapi
    from .exceptions import ContractError

    try:
        spec = _service_from_target(args.target)
    except ContractError as error:
        # The contract was imported and refused itself: the declaration is
        # wrong, not the command line.
        print(error, file=sys.stderr)
        return 1
    except LookupError as error:
        print(error, file=sys.stderr)
        return 2

    if args.format == 'proto':
        from .binding import protobuf
        from .exceptions import ConfigurationError
        try:
            text = protobuf.to_proto(_import_target(args.target))
        except ConfigurationError as error:
            print(error, file=sys.stderr)
            return 1
    elif args.format == 'client':
        from .client_export import to_client
        from .exceptions import ConfigurationError
        try:
            text = to_client(_import_target(args.target), args.target)
        except ConfigurationError as error:
            print(error, file=sys.stderr)
            return 1
    else:
        text = openapi.dumps(spec)
    if args.check:
        return _check_output(
            args, text, f'{args.target} says',
            f'remote export --{args.format} {args.target} -o {args.output}')
    if args.output:
        # Written as UTF-8 with \n line endings everywhere, so the file a
        # Windows machine commits is the file a Linux CI compares it with.
        with open(args.output, 'w', encoding='utf-8', newline='\n') as out:
            out.write(text)
    else:
        _write(text.rstrip('\n'))
    return 0


def _check_output(args: argparse.Namespace, text: str, what: str, command: str) -> int:
    """Whether ``--output`` holds ``text``: 0, or 1 saying how to write it again."""
    if not args.output:
        print('--check compares with a file: name it with --output', file=sys.stderr)
        return 2
    try:
        with open(args.output, encoding='utf-8', newline='') as written:
            # A checkout may turn line endings into the platform's own.
            same = written.read().replace('\r\n', '\n') == text
    except FileNotFoundError:
        same = False
    if same:
        _write(f'{args.output} is up to date')
        return 0
    print(f'{args.output} is not what {what} now. Write it again: {command}', file=sys.stderr)
    return 1


def _contract_draft_command(args: argparse.Namespace) -> int:
    from .contract_draft import draft
    from .exceptions import ContractError

    if args.output and os.path.exists(args.output):
        # Whatever is there was read and edited by somebody: that is what a draft is for.
        print(f'{args.output} exists, and a draft is written once. Delete it first, or '
              f'write this one somewhere else and compare', file=sys.stderr)
        return 2
    error = _setup_django(args.settings)
    if error:
        print(error, file=sys.stderr)
        return 2
    _make_working_directory_importable()
    command = ' '.join(['remote contract draft', *args.targets])
    try:
        written = draft(*args.targets, name=args.name, version=args.version,
                        operations=[o.strip() for o in args.operations.split(',') if o.strip()],
                        command=command)
    except (LookupError, ContractError) as problem:
        print(problem, file=sys.stderr)
        return 2
    if args.output:
        with open(args.output, 'w', encoding='utf-8', newline='\n') as out:
            out.write(written.source)
    else:
        _write(written.source.rstrip('\n'))
    # On standard error, so that a draft sent to a file by the shell is only the draft.
    fields = sum(len(resource.fields) for resource in written.service.resources)
    print(f'{written.service.name} {written.service.version}: '
          f'{_count(len(written.service.resources), "resource")}, {_count(fields, "field")}'
          + (f', written to {args.output}' if args.output else ''), file=sys.stderr)
    for line in [*(f'no resource for {reason}' for reason in written.skipped),
                 *(f'left out {reason}' for reason in written.left_out)]:
        print(f'  {line}', file=sys.stderr)
    return 0


def _contract_map_command(args: argparse.Namespace) -> int:
    from .contract_map import contracts_in, service_map
    from .exceptions import ContractError

    command = ' '.join(['remote contract map', *args.targets,
                        *(['-o', args.output] if args.output else [])])
    try:
        services = []
        for target in args.targets:
            if ':' in target or target.endswith('.json') or os.path.isfile(target):
                services.append(_contract_from(target))
                continue
            declared = contracts_in(_import_module(target))
            if not declared:
                raise LookupError(f'{target} declares no @service')
            services += declared
        text = service_map(services, command)
    except (LookupError, ContractError) as problem:
        print(problem, file=sys.stderr)
        return 2
    if args.check:
        return _check_output(args, text, 'the contracts say', command)
    if args.output:
        with open(args.output, 'w', encoding='utf-8', newline='\n') as out:
            out.write(text)
    else:
        _write(text.rstrip('\n'))
    return 0


def _contract_diff_command(args: argparse.Namespace) -> int:
    from .contract_diff import diff
    from .exceptions import ContractError

    try:
        old = _contract_from(args.old)
        new = _contract_from(args.new)
        result = diff(old, new)
    except (ContractError, LookupError, ValueError) as error:
        # 2, not 1, even for a contract that refuses itself: in CI, 1 has to
        # mean "a breaking change", and nothing was compared here.
        print(error, file=sys.stderr)
        return 2

    if args.as_json:
        _write(json.dumps(result.as_dict(), indent=2))
    else:
        _write(render_diff(result))
    return 1 if result.fails else 0


def _contract_lock_command(args: argparse.Namespace) -> int:
    from .binding import protobuf
    from .exceptions import ContractError

    try:
        declared = _import_target(args.target)
        spec = _service_from_target(args.target)
    except ContractError as error:
        print(error, file=sys.stderr)
        return 1
    except LookupError as error:
        print(error, file=sys.stderr)
        return 2
    where = args.output or protobuf.lock_path(declared)
    if where is None:
        # A class with no source file (built at runtime, or from a module
        # with no __file__) has no "next to it" to write the lock to.
        print(f'{spec.name} {spec.version}: cannot tell where its lock goes, because '
              f'{args.target} has no source file. Pass --output with the path of the '
              f'lock, the one the service loads it from.', file=sys.stderr)
        return 2
    previous = None
    if os.path.exists(where):
        with open(where, encoding='utf-8') as handle:
            previous = json.load(handle)
    if args.check:
        if previous is None:
            print(f'{spec.name} {spec.version}: no lock at {where}. Run `remote contract '
                  f'lock {args.target}` and commit it.', file=sys.stderr)
            return 1
        problems = (protobuf.broken_promises(spec, previous)
                    + protobuf.lock_problems(spec, previous)
                    + protobuf.unrecorded_promises(spec, previous))
        if problems:
            print(f'{spec.name} {spec.version}: the lock is behind the contract: '
                  + '; '.join(problems), file=sys.stderr)
            return 1
        _write(f'{spec.name} {spec.version}: the lock covers the contract')
        return 0
    broken = protobuf.broken_promises(spec, previous) if previous else []
    if broken:
        following = f'v{int(spec.version[1:]) + 1}'
        print(f'{spec.name} {spec.version}: ' + '; '.join(broken) + '. The lock is left '
              f'as it was: keep the action idempotent, or publish the contract as '
              f'{following}.', file=sys.stderr)
        return 1
    text = protobuf.dump_lock(protobuf.make_lock(spec, previous))
    with open(where, 'w', encoding='utf-8', newline='\n') as out:
        out.write(text)
    _write(f'{spec.name} {spec.version}: wrote {where}')
    return 0


def _contract_usage_command(args: argparse.Namespace) -> int:
    from .exceptions import ConfigurationError, ContractError
    from .handler import HandlerError
    from .usage import NOBODY, report

    error = _configured(args)
    if error:
        print(error, file=sys.stderr)
        return 2
    try:
        spec = _contract_from(args.target)
        found = report(spec, days=args.days)
    except (LookupError, ContractError, ConfigurationError, HandlerError) as problem:
        print(problem, file=sys.stderr)
        return 2
    if args.as_json:
        _write(json.dumps({'service': spec.name, 'version': spec.version, 'days': args.days,
                           'deprecated': [use.as_dict() for use in found]}, indent=2))
    else:
        _write(render_usage(spec, found, args.days))
    return 0 if all(use.state == NOBODY for use in found) else 1


def render_usage(service: ServiceSpec, found: Sequence[Use], days: float) -> str:
    """Who uses what is deprecated, as text for a terminal."""
    import datetime

    def day(when: float) -> str:
        return datetime.datetime.fromtimestamp(when, datetime.timezone.utc).date().isoformat()

    title = f'{service.name} {service.version}'
    if not found:
        return f'{title} retires nothing: no field, parameter or version is deprecated.'
    lines = [f'{title}, the last {days:g} days', '']
    wide = max(len(use.item.name) for use in found)
    for use in found:
        lines.append(f'  {use.item.name:<{wide}}  {use.state.upper():<9}'
                     f'{use.item.reason}'.rstrip())
        callers = max((len(caller or _NOBODY_NAMED) for _, caller, _ in use.uses), default=0)
        lines += [f'      {how:<9}{caller or _NOBODY_NAMED:<{callers}}  {day(last)}'
                  for how, caller, last in use.uses]
        for doubt in use.doubts:
            lines += _wrap(f'not known: {doubt}', first=' ' * 6, rest=' ' * 8)
    lines.append('')
    waiting = [use.item.name for use in found if use.state != 'nobody']
    lines += _wrap('Nobody uses any of it.' if not waiting else
                   f'Not to be removed yet: {", ".join(waiting)}.', first='', rest='')
    return '\n'.join(lines)


_NOBODY_NAMED = '(not identified)'


def render_diff(result: Diff) -> str:
    """The diff as text for a terminal or a CI log."""
    old, new = result.old, result.new
    lines = [f'{new.name} {old.version} -> {new.version}: '
             f'{_count(len(result.breaking), "breaking change")}, '
             f'{len(result.compatible)} compatible', '']
    for change in result.changes:
        label = 'BREAKING' if change.breaking else 'compatible'
        lines.append(f'  {label:<11} {change.where}')
        lines += _wrap(change.what, first=' ' * 14, rest=' ' * 14)
    if result.changes:
        lines.append('')

    if result.fails:
        following = f'v{int(old.version[1:]) + 1}'
        lines += _wrap(
            f'Breaking changes within {old.version}: every client built '
            f'against {old.version} breaks when this is deployed. Undo them, '
            f'or publish the contract as {following} and keep serving '
            f'{old.version} until its clients have moved.', first='', rest='')
    elif result.breaking:
        lines += _wrap(
            f'{new.version} is a new version, so its breaking changes are '
            f'expected. Clients of {old.version} need it served until they '
            f'move.', first='', rest='')
    elif result.new_version:
        lines += _wrap(
            f'{new.version} breaks nothing in {old.version}. A compatible '
            f'change can keep the version, and clients only move when they '
            f'have to.', first='', rest='')
    elif not result.changes:
        lines.append('No changes.')
    else:
        lines.append('Nothing breaks.')
    return '\n'.join(lines)


def _count(number: int, noun: str) -> str:
    return f'{number} {noun}' + ('' if number == 1 else 's')


def _relay_command(args: argparse.Namespace) -> int:
    import logging

    from .outbox import Outbox, Passed

    error = _configured(args)
    if error is None and (args.batch < 1 or not args.every > 0):
        error = '--batch and --every are greater than zero'
    if error:
        print(error, file=sys.stderr)
        return 2
    try:
        outbox = _import_target(args.target)
    except LookupError as problem:
        print(problem, file=sys.stderr)
        return 2
    if not isinstance(outbox, Outbox):
        print(f'{args.target} is not an outbox: name the SQLAlchemyOutbox or the '
              f'DjangoOutbox of the service', file=sys.stderr)
        return 2
    if args.once:
        done = Passed()
        while True:
            passed = outbox.relay(args.batch)
            done = Passed(done.sent + passed.sent, passed.failed)
            if passed.sent < args.batch:
                break
        _write(f'sent: {done.sent}, failed: {done.failed}, waiting: {outbox.waiting()}')
        return 1 if done.failed else 0

    import signal
    import threading
    if not logging.getLogger().handlers:
        # The application configures its own; with none, what is sent would show nowhere.
        logging.basicConfig(level=logging.INFO)
    stop = threading.Event()
    before = {which: signal.signal(which, lambda *_: stop.set())
              for which in (signal.SIGTERM, signal.SIGINT)}
    logging.getLogger('remote_framework.outbox').info('sending the events of %s', args.target)
    try:
        outbox.run(stop, every=args.every, batch=args.batch)
    finally:
        for which, handler in before.items():
            signal.signal(which, handler)
    return 0


def _contract_from(target: str) -> ServiceSpec:
    """A ServiceSpec from an exported .json file or from module:Class."""
    from . import openapi

    if target.endswith('.json') or os.path.isfile(target):
        try:
            with open(target, encoding='utf-8') as source:
                text = source.read()
        except OSError as error:
            raise LookupError(f'Cannot read {target}: {error.strerror}') from None
        try:
            return openapi.loads(text)
        except json.JSONDecodeError as error:
            raise LookupError(f'{target} is not JSON: {error}') from None
    return _service_from_target(target)


def _service_from_target(target: str) -> ServiceSpec:
    """Import module:Class and return its ServiceSpec.

    ``LookupError`` for a target that does not name a service; a contract that
    refuses itself raises its own ``ContractError``.
    """
    from .contract import ServiceSpec, contract_of

    try:
        spec = contract_of(_import_target(target))
    except TypeError as error:
        raise LookupError(str(error)) from None
    if not isinstance(spec, ServiceSpec):
        raise LookupError(f'{target} is a resource. Name the service that '
                          f'holds it, the class decorated with @service.')
    return spec


def _import_target(target: str) -> Any:
    """Import ``module:Attribute`` and return the attribute.

    Raises ``LookupError`` with a message for whoever typed it when the
    module or the attribute is not there.
    """
    module_name, colon, attribute = target.partition(':')
    if not colon or not module_name or not attribute:
        raise LookupError(
            f"{target!r} is not a target. Name the class as module:Class, "
            f"such as contracts.catalog:Catalog")

    value: Any = _import_module(module_name)
    for part in attribute.split('.'):
        try:
            value = getattr(value, part)
        except AttributeError:
            raise LookupError(
                f'{module_name} has no {attribute}') from None
    return value


def _import_module(module_name: str) -> ModuleType:
    """Import a module from the working directory, or ``LookupError``."""
    if not all(part.isidentifier() for part in module_name.split('.')):
        raise LookupError(f'{module_name!r} is not the name of a module, such as '
                          f'contracts.catalog')
    _make_working_directory_importable()
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as error:
        # Only when it is the target itself that is missing. A module the
        # target imports being missing is a bug in the target, and its
        # traceback says more than this message could.
        missing = error.name or ''
        if not (module_name == missing
                or module_name.startswith(missing + '.')):
            raise
        raise LookupError(
            f"Cannot import {module_name!r} from {os.getcwd()}: {error}. "
            f"Run the command from the directory the module is importable "
            f"from") from None


def _make_working_directory_importable() -> None:
    # The `remote` console script runs with its own directory first on the
    # path, not the working directory, which is where a project's modules
    # live. `python -m` would put it there; the script has to do it itself.
    if '' not in sys.path and os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())


def _write(text: str) -> None:
    """Print, surviving a console that cannot encode what is in the report.

    Findings quote hostnames and paths, which need not be ASCII, and a Windows
    console is cp1252. Losing a character beats losing the report.
    """
    encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode(encoding, 'replace').decode(encoding))


def _configure_without_django(files: Sequence[str], from_env: bool,
                              app: str | None) -> str | None:
    """Build the configuration a FastAPI, Flask or plain process starts with.

    Returns an error string, or ``None``. Files first, then the environment,
    then the application's own startup, which is the order a service calling
    ``configure(FileSource(...), from_env=True)`` at import time reads them
    in, and the one in which a later value wins.
    """
    from .config import FileSource, configure
    from .exceptions import ConfigurationError

    try:
        if files or from_env:
            configure(*[FileSource(path) for path in files], from_env=from_env)
    except ConfigurationError as error:
        return f'The configuration was refused, as it would be at startup: {error}'
    if app:
        return _import_app(app)
    return None


def _import_app(target: str) -> str | None:
    """Import ``module[:name]`` and call ``name``, so its configure() runs.

    ``name`` may also be the app itself, as gunicorn and uvicorn take it:
    whatever it was built with was configured by the import.
    """
    _make_working_directory_importable()
    module_name, _, attribute = target.partition(':')
    try:
        module = importlib.import_module(module_name)
    except Exception as e:  # its own startup failed: that is what to report
        return (f"Could not import '{module_name}': {type(e).__name__}: {e}. "
                f'A service that cannot import cannot start either.')
    if not attribute:
        return None
    found = getattr(module, attribute, None)
    if not callable(found):
        return (f"'{module_name}' has no function '{attribute}'. --app takes "
                f'module:function, the function that configures the library or '
                f'builds the app, called with no arguments.')
    if _is_an_app(found):
        return None
    try:
        found()
    except Exception as e:
        return f"{target}() failed: {type(e).__name__}: {e}"
    return None


def _is_an_app(found: Callable[..., Any]) -> bool:
    """Whether ``found`` is a WSGI or ASGI app already built, and not what builds one.

    An app is called with a request, so an object that cannot be called with
    nothing is one. A function that cannot is a factory missing an argument,
    and calling it says which.
    """
    if inspect.isroutine(found) or inspect.isclass(found):
        return False
    try:
        inspect.signature(found).bind()
    except TypeError:
        return True
    except ValueError:      # no signature to read
        pass
    return False


def _setup_django(settings_module: str | None = None) -> str | None:
    """Configure Django when there is something to configure.

    Returns an error string, or ``None``. Running with no settings module at
    all is not an error: the checks that need Django skip themselves, and the
    header says the audit was against library defaults.
    """
    if settings_module:
        os.environ['DJANGO_SETTINGS_MODULE'] = settings_module
    elif not os.environ.get('DJANGO_SETTINGS_MODULE'):
        return None

    module = os.environ['DJANGO_SETTINGS_MODULE']
    # The settings module usually lives in the project directory, which is the
    # working directory but not necessarily on the path.
    _make_working_directory_importable()

    # Two separate try blocks on purpose: `django.setup()` raises
    # ModuleNotFoundError -- an ImportError -- when the *settings* module is
    # missing, and reporting that as "Django is not installed" sends whoever
    # ran this looking in the wrong place entirely.
    try:
        import django
        import django.conf
    except ImportError:
        return ('Django is not installed, so a settings module cannot be '
                'read. Install it, or run without --settings to check the '
                'library defaults.')

    # Django reads its settings module once. Called from inside a process
    # that is already configured -- a management command, a script, a test --
    # `--settings` would be accepted and quietly ignored, and the report would
    # describe a configuration nobody asked about. Auditing the wrong settings
    # is worse than refusing to audit at all.
    # `configured` is checked first on purpose: reading any attribute off an
    # unconfigured settings object imports the module, which is the very thing
    # the try block below is here to report on.
    if django.conf.settings.configured:
        already = _loaded_settings_module(django.conf.settings)
        if already != module:
            source = (f"with '{already}'" if already else
                      'by settings.configure(), not from a settings module')
            return (f"Django is already configured {source}, so '{module}' "
                    f'cannot be loaded in this process. Run `remote doctor` '
                    f'as its own process.')

    try:
        django.setup()
    except Exception as e:
        return (f"Could not load the settings module '{module}': "
                f'{type(e).__name__}: {e}')
    return None


def _loaded_settings_module(settings: Any) -> str | None:
    """The settings module Django actually loaded, or ``None``.

    ``override_settings`` -- and pytest-django's ``settings`` fixture --
    wrap the real settings in a ``UserSettingsHolder``, which declares
    ``SETTINGS_MODULE = None`` as a class attribute. Reading the attribute off
    the top of the stack would say "no module" for every overridden
    configuration and refuse to audit the very settings that are loaded. The
    module is on whatever is at the bottom of the ``default_settings`` chain.
    """
    holder = getattr(settings, '_wrapped', settings)
    while getattr(holder, 'SETTINGS_MODULE', None) is None:
        holder = getattr(holder, 'default_settings', None)
        if holder is None:
            return None
    return holder.SETTINGS_MODULE


# --- RENDERING --------------------------------------------------------------

def render(report: doctor.Report, color: bool = False) -> str:
    """The whole report as text."""
    paint = _painter(color)
    lines = [
        paint(f"remote doctor  |  remote-framework "
              f"{report.summary['version']}", _BOLD),
        '',
    ]
    lines.extend(_render_summary(report.summary, paint))
    lines.append('')

    if not report.findings:
        lines.append(paint('Nothing to report.', _BOLD))
    for finding in report.findings:
        lines.extend(_render_finding(finding, paint))

    lines.append('')
    lines.append(_render_tally(report, paint))
    return '\n'.join(lines)


def _painter(color: bool) -> Painter:
    if not color:
        def plain(text: str, _code: str | None = None) -> str:
            return text
        return plain

    def paint(text: str, code: str | None = None) -> str:
        return f'{code}{text}{_RESET}' if code else text
    return paint


def _render_summary(summary: dict[str, Any], paint: Painter) -> list[str]:
    rows = [
        ('profile', summary['profile']),
        ('base url', summary['base_url']),
        ('auth', summary['auth']),
        ('tls', summary['tls']),
        ('token', summary['token']),
        ('signing', summary['signing']),
        ('secrets', summary['secrets']),
        ('settings', _describe_sources(summary)),
        ('dns', 'resolved' if summary['online'] else 'not used (offline)'),
    ]
    return [f'  {paint(label.ljust(9), _DIM)} {value}' for label, value in rows]


def _describe_sources(summary: dict[str, Any]) -> str:
    sources = summary.get('sources') or []
    if summary['django'] == 'configured' and not sources:
        return 'django'
    if sources:
        return ', '.join(sources)
    return 'library defaults (no Django settings module, nothing configured)'


def _render_finding(finding: doctor.Finding, paint: Painter) -> list[str]:
    label = paint(finding.level.upper().ljust(8), _COLORS[finding.level])
    lines = [f'{label}  {paint(finding.code, _BOLD)}',
             *_wrap(finding.summary)]
    if finding.detail:
        lines.extend(_wrap(finding.detail))
    if finding.fix:
        lines.extend(_wrap(finding.fix, first='  -> ', rest='     '))
    lines.append('')
    return lines


def _wrap(text: str, first: str = '  ', rest: str = '  ') -> list[str]:
    return textwrap.wrap(text, width=WIDTH, initial_indent=first,
                         subsequent_indent=rest) or [first.rstrip()]


def _render_tally(report: doctor.Report, paint: Painter) -> str:
    parts = [f'{report.checked} checks']
    for level, count, code in ((doctor.CRITICAL, report.critical,
                                _COLORS[doctor.CRITICAL]),
                               (doctor.WARNING, report.warnings,
                                _COLORS[doctor.WARNING]),
                               (doctor.NOTE, report.notes, None)):
        if count:
            # 'critical' is an adjective; 'criticals' is not a word.
            noun = level if level == doctor.CRITICAL or count == 1 else level + 's'
            parts.append(paint(f'{count} {noun}', code))
    if len(parts) == 1:
        parts.append(paint('all clear', _BOLD))
    return '  |  '.join(parts)


if __name__ == '__main__':  # pragma: no cover - exercised through __main__.py
    sys.exit(main())
