---
id: ADR-b1d679c8
title: 'No backups: the database is treated as disposable and re-derivable from sources'
status: approved
created_at: '2026-12-05T19:59:40.399033+00:00'
authors:
- Renalias, Oscar
description: Postgres data loss is accepted; articles are re-fetched from feeds, no
  backup or restore process
accepted_at: '2026-12-05T20:01:47.044565+00:00'
superseded_at: null
superseded_by: null
supersedes: []
tags:
- database
- deployment
related_specs: []
related_beads: []
review_after: null
---

# No backups: the database is treated as disposable and re-derivable from sources

## Summary

In the context of a single-host personal deployment with one user, facing a Postgres database whose contents are almost entirely derived from configured feeds, we decided to treat the database as disposable and re-derivable — no backups, no restore process, no restore runbook — to achieve zero backup/restore operational overhead, accepting that derived history (articles, threads, briefs, podcasts) and non-feed-derivable state (interaction flags, interest profile) are lost on failure.

## Context

Postgres runs in a single volume on one arm64 Raspberry Pi (ADR-cf96d328); there is no redundancy and a Pi failure is an outage (ADR-cf96d328 Negative). Retention (ADR-68d3ed6a) already purges everything older than a window, so no long-lived historical dataset exists to protect. Articles, threads, briefs, and podcast episodes are all derived from source feeds and are re-fetched and re-derived by the pipeline on the next run. The user's only truly non-re-derivable content is the interest profile and, to a lesser extent, interaction state (read/save/viewed flags) — the operator accepted losing these on a catastrophic failure.

Related: ADR-cf96d328 acknowledges the outage risk; this ADR is narrow and explicit about the absence of backup and restore as a deliberate choice, not an oversight.

## Decision Drivers

* One user, single host; no redundancy budget (ADR-cf96d328).
* No long-lived history: retention purges old data anyway (ADR-68d3ed6a).
* Derived state can be re-fetched from feeds at low cost.
* Backups and restore tooling cost operational time and add moving parts.

## Considered Options

### Option A — No backups; database is disposable, re-derivable

* Good: zero backup/restore tooling, zero restore runbook, no extra operational overhead.
* Good: keeps the stack to one Pi and one volume with nothing else to operate.
* Bad: catastrophic loss means full re-fetch and re-processing; derived history (threads, briefs, episode scripts) is gone.
* Bad: interest profile and interaction flags (read/save/last_viewed) are lost and must be re-entered; they cannot be re-fetched from feeds.

### Option B — Scheduled pg_dump + off-host copy + restore runbook

* Good: full fidelity recovery of all state.
* Bad: adds tooling (dump scheduling, off-host storage, restore testing) for a dataset that is almost entirely derived and already age-purged.
* Bad: restore procedure is rarely tested and drifts from reality within a year.

### Option C — Managed/replicated Postgres

* Good: redundancy and handled recovery.
* Bad: recurring cost and external exposure, conflicting with ADR-b073f408 and the single-host decision (ADR-cf96d328).

## Decision

The database MUST NOT be backed up, replicated, or exported on any schedule, and there MUST NOT be a documented restore procedure. If the database is lost, it is re-created from schema migrations and the pipeline re-fetches articles from their sources; derived history is accepted as lost. The interest profile is the one user-authored field worth noting: it is configuration, not history, and on a catastrophic loss it is re-entered by the operator rather than restored.

## Consequences

### Positive

* No backup/restore machinery to run, test, or forget to run.
* Nothing extra to keep in sync with releases or Pi churn.

### Negative

* Pi failure means a full re-fetch and re-processing run; derived history (threads, merge state, briefs, podcast episodes) is lost by design.
* Interest profile and interaction flags are not re-derivable from sources and are lost on catastrophic failure — the operator must re-enter them.
* Any document claiming otherwise (runbooks, dashboards) must be reconciled with this decision.
