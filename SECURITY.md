# Security Policy

Kapi dispatches coding agents, runs verification commands and manages budgets on your machine. We take issues that could bypass verification, escape write scopes, leak credentials or defeat budget caps seriously.

## Reporting a vulnerability

Please **do not** open a public issue. Use GitHub's private vulnerability reporting ("Report a vulnerability" under the repository's Security tab). Include affected version, reproduction steps and impact.

We aim to acknowledge reports within 3 business days and to agree on a fix and disclosure timeline with you.

## Scope

In scope: verification bypass, write-scope or protected-path escape, budget/ledger under-accounting, credential exposure, unsafe defaults in shipped plugins or configuration.

Out of scope: vulnerabilities in third-party agents or model providers themselves, and issues requiring an already-compromised local account.
