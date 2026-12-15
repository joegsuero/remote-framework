# Security policy

remote-framework sits between services: it signs and verifies requests, holds
their credentials and decides which destinations a process may reach. A flaw in
it is a flaw in every service that uses it, so reports are welcome and handled
first.

## Supported versions

| Version | Security fixes |
|:--|:--|
| 0.5.x (beta) | Yes |
| Anything older | No: those versions were never published to PyPI |

During the beta, a fix ships in a new patch release of the latest minor
version. From 1.0 on, the latest minor version and the one before it get fixes.

## Reporting a vulnerability

**Please do not open a public issue.** Report it privately through GitHub:
<https://github.com/joegsuero/remote-framework/security/advisories/new>.

A useful report says:

- the version, and the security profile in use (`public`, `internal`, `dev`);
- what an attacker needs: network position, a valid key or token, a
  compromised service;
- what they get: a request accepted that should be refused, a secret read, a
  destination reached that should be blocked;
- the smallest code or configuration that shows it.

You will get an answer within five working days. Once the problem is
confirmed, the fix is prepared privately, released, and then disclosed in a
GitHub security advisory and in the changelog's **Security** section,
crediting you unless you prefer otherwise.

## What is already known

These are documented choices, not vulnerabilities, unless you find a way past
what the documentation says:

- the `dev` profile turns off protections on purpose, and `remote doctor`
  reports it;
- traffic through a proxy is not pinned to the validated address, because the
  proxy resolves the name, and under `internal` a proxy is refused unless
  `REMOTE_MODEL_TRUST_ENV_PROXIES = True`;
- per-process nonce and idempotency stores do not protect a deployment with
  several workers until a shared store is configured, and `remote doctor`
  warns about it.

The full list is the
[production guide's known limits](https://joegsuero.github.io/remote-framework/#production-known-limits).
