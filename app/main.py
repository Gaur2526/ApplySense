from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path

from app.config import AppConfig
from app.companies.registry import (
    CompanyEntry, load_registry,
    verified_greenhouse_entries, verified_workday_entries,
)
from app.database.connection import (
    initialize_database, make_engine, make_session_factory, validate_database_version,
)
from app.database.models import utc_now
from app.database.repository import JobRepository, NotificationClaimResult
from app.filters.decision import FilterStatus
from app.filters.age_filter import age_days_at, matches_age
from app.filters.evaluation import evaluate_filter_decisions
from app.filters.settings import effective_filter_settings_hash
from app.filters.location_filter import matches_location, preferred_city_rank
from app.diagnostics import format_filter_diagnostics
from app.notifications.telegram import send_jobs, send_summary
from app.scouts.greenhouse import GreenhouseRateLimitedError, GreenhouseScout
from app.scouts.workday import WorkdayScout
from app.utils.logger import configure_logging

LOG = logging.getLogger(__name__)


def _notification_priority(
    job: dict, preferred_cities: list[str], unknown_location_policy: str = "strict"
) -> tuple[int, int, float]:
    location = str(job.get("location") or "")
    is_remote_india_compatible = (
        "remote" in location.casefold()
        and matches_location(job, unknown_location_policy).status is FilterStatus.PASS
    )
    if is_remote_india_compatible:
        category, city_rank = 0, 0
    else:
        city_rank = preferred_city_rank(job, preferred_cities)
        if city_rank < len(preferred_cities):
            category = 1
        else:
            category, city_rank = 2, 0
    timestamp = job.get("posted_at") or job.get("discovered_at")
    try:
        if isinstance(timestamp, str):
            timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if isinstance(timestamp, datetime):
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            newest = timestamp.timestamp()
        else:
            newest = 0.0
    except (TypeError, ValueError, OverflowError):
        newest = 0.0
    return category, city_rank, -newest


def filter_jobs(
    jobs: list[dict], config: AppConfig, *, preserve_workday_context: bool = False,
    run_time: datetime | None = None,
) -> list[dict]:
    filters = config.filters
    selected: list[dict] = []
    preferred_cities = list(dict.fromkeys([*filters.preferred_cities, *filters.locations]))
    for job in jobs:
        _individual, pipeline, _first_rejection = evaluate_filter_decisions(
            job, config, run_time=run_time,
        )
        decisions = list(pipeline.values())
        if any(decision.status is FilterStatus.REJECT for decision in decisions):
            continue
        job["uncertainty_reasons"] = [
            decision.reason for decision in decisions
            if decision.status is FilterStatus.UNCERTAIN
            and not (
                job.get("source") == "greenhouse"
                and decision.reason == "Employment type is not stated."
            )
        ]
        if job.get("experience_requirement") is None:
            job["experience_requirement"] = None
        if not preserve_workday_context:
            job.pop("_workday_location_country", None)
        selected.append(job)
    return sorted(selected, key=lambda job: preferred_city_rank(job, preferred_cities))


def _sqlite_database_exists(database_url: str) -> bool:
    if database_url in {"sqlite://", "sqlite:///:memory:"}:
        return False
    if not database_url.startswith("sqlite:///"):
        return True
    database_path = database_url.removeprefix("sqlite:///")
    if database_path in {":memory:", ""}:
        return False
    return Path(database_path).exists()


def _tenant_run_is_recent(last_finished: datetime | None, interval_seconds: int) -> bool:
    if last_finished is None:
        return False
    if last_finished.tzinfo is None:
        last_finished = last_finished.replace(tzinfo=timezone.utc)
    elapsed = (utc_now() - last_finished).total_seconds()
    return elapsed < interval_seconds


def _local_eligibility_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    local_value = value.astimezone()
    return f"{local_value:%H:%M} on {local_value:%Y-%m-%d} local time"


def _first_resume_offset(scan_states: dict[str, dict]) -> int | None:
    offsets = [
        int(offset)
        for state in scan_states.values()
        for offset in state.get("unreached_offsets", [])
        if isinstance(offset, int) and offset >= 0
    ]
    return min(offsets) if offsets else None


async def _discover_workday(
    config: AppConfig,
    entries: list[CompanyEntry],
    *,
    stats: dict | None,
    include_rejected: bool,
    dry_run: bool,
    force: bool,
    baseline_mode: bool = False,
    run_time: datetime | None = None,
) -> list[dict]:
    engine = None
    factory = None
    if not dry_run or _sqlite_database_exists(config.database_url):
        engine = make_engine(config.database_url)
        if not dry_run:
            initialize_database(engine)
        else:
            try:
                validate_database_version(engine)
            except Exception:
                engine.dispose()
                raise
        factory = make_session_factory(engine)
    scout = WorkdayScout(
        timeout=config.scout.request_timeout_seconds,
        retries=config.scout.retries,
        request_interval_seconds=config.scout.request_interval_seconds,
        retry_backoff_seconds=config.scout.retry_backoff_seconds,
        retry_backoff_cap_seconds=config.scout.retry_backoff_cap_seconds,
        http2=config.workday.http2,
    )
    jobs: list[dict] = []
    try:
        for company in entries:
            tenant = company.workday
            if tenant is None:
                continue
            source_run = None
            known_ids: set[str] = set()
            recent_ids: set[str] = set()
            context = factory() if factory is not None else None
            repo = JobRepository(context) if context is not None else None
            try:
                if repo is not None:
                    cooldown_until = repo.last_tenant_rate_limited_until("workday", tenant.tenant)
                    if cooldown_until is not None:
                        if cooldown_until.tzinfo is None:
                            cooldown_until = cooldown_until.replace(tzinfo=timezone.utc)
                        remaining = (cooldown_until - utc_now()).total_seconds()
                        if remaining > 0 and not force:
                            persisted_pending = repo.workday_pending_details(tenant.tenant)
                            pending = len(persisted_pending) or repo.last_tenant_pending_details("workday", tenant.tenant)
                            scan_states = repo.workday_scan_states(tenant.tenant)
                            cooldown_summary = {
                                "status": "skipped (cooldown)",
                                "retry_after_seconds": remaining,
                                "next_eligible_at": cooldown_until,
                                "pending_details": pending,
                                "pending_detail_titles": [
                                    item.get("title", "Untitled") for item in persisted_pending
                                ],
                                "incomplete_scans": scan_states,
                            }
                            resume_offset = _first_resume_offset(scan_states)
                            if resume_offset is not None:
                                cooldown_summary["resume_offset"] = resume_offset
                            LOG.info(
                                "Skipping Workday tenant %s during rate-limit cooldown (%d seconds remain)",
                                tenant.tenant, int(remaining),
                            )
                            if stats is not None:
                                stats.setdefault("sources", {})[f"workday/{tenant.tenant}"] = cooldown_summary
                                stats["pending_details"] = stats.get("pending_details", 0) + pending
                            continue
                        if remaining > 0 and force:
                            LOG.warning(
                                "--force overriding Workday rate-limit cooldown for tenant %s; further requests risk additional rate limiting",
                                tenant.tenant,
                            )
                    last_tenant_run = repo.last_tenant_run("workday", tenant.tenant)
                    next_tenant_run = None
                    if last_tenant_run is not None:
                        if last_tenant_run.tzinfo is None:
                            last_tenant_run = last_tenant_run.replace(tzinfo=timezone.utc)
                        next_tenant_run = last_tenant_run + timedelta(
                            seconds=tenant.min_interval_seconds
                        )
                    if (
                        not force
                        and next_tenant_run is not None
                        and next_tenant_run > utc_now()
                    ):
                        scan_states = repo.workday_scan_states(tenant.tenant)
                        LOG.info(
                            "Skipping Workday tenant %s because its minimum interval has not elapsed",
                            tenant.tenant,
                        )
                        if stats is not None:
                            persisted_pending = repo.workday_pending_details(tenant.tenant)
                            minimum_interval_summary = {
                                "status": "skipped (minimum interval)",
                                "next_eligible_at": next_tenant_run,
                                "pending_details": len(persisted_pending),
                                "pending_detail_titles": [item.get("title", "Untitled") for item in persisted_pending],
                                "incomplete_scans": scan_states,
                            }
                            resume_offset = _first_resume_offset(scan_states)
                            if resume_offset is not None:
                                minimum_interval_summary["resume_offset"] = resume_offset
                            stats.setdefault("sources", {})[
                                f"workday/{tenant.tenant}"
                            ] = minimum_interval_summary
                            stats["pending_details"] = stats.get("pending_details", 0) + len(persisted_pending)
                        continue
                    known_ids = repo.job_source_ids_for_source("workday")
                    evaluated_ids = repo.evaluated_source_ids_for_source("workday")
                    previous_settings_hashes = repo.evaluation_settings_hashes("workday")
                    active_settings_hash = effective_filter_settings_hash(config)
                    recent_ids = repo.recently_evaluated_source_ids(
                        "workday", evaluated_ids,
                        reevaluate_after_days=tenant.reevaluate_after_days,
                        settings_hash=active_settings_hash,
                    )
                    # Existing passing jobs remain deduped, but after the
                    # evaluation TTL they are fetched again for re-evaluation.
                    stale_evaluations = evaluated_ids - recent_ids
                    stale_evaluations.update(
                        source_id
                        for source_id, saved_hash in previous_settings_hashes.items()
                        if saved_hash != active_settings_hash
                    )
                    known_ids.difference_update(stale_evaluations)
                    if not dry_run:
                        source_run = repo.create_run(source="workday", tenant_key=tenant.tenant)

                resume_offsets = repo.workday_scan_states(tenant.tenant) if repo is not None else {}
                pending_detail_jobs = repo.workday_pending_details(tenant.tenant) if repo is not None else []

                try:
                    fetch_kwargs = {
                        "known_source_ids": known_ids,
                        "recently_evaluated_source_ids": recent_ids,
                        "baseline_mode": baseline_mode,
                        "run_time": run_time,
                    }
                    if resume_offsets:
                        fetch_kwargs["resume_offsets"] = resume_offsets
                    if pending_detail_jobs:
                        fetch_kwargs["pending_detail_jobs"] = pending_detail_jobs
                    evaluations = await scout.fetch_jobs(
                        company.company_name,
                        tenant,
                        config,
                        **fetch_kwargs,
                    )
                except Exception as exc:
                    LOG.error(
                        "Workday tenant %s failed for this run (%s)",
                        tenant.tenant, type(exc).__name__,
                    )
                    if stats is not None:
                        stats["errors"] = stats.get("errors", 0) + 1
                        stats.setdefault("sources", {})[f"workday/{tenant.tenant}"] = {
                            "status": "failed", "pending_details": 0,
                        }
                    if repo is not None and source_run is not None:
                        repo.finish_run(
                            source_run, fetched=0, filtered=0, new=0, notified=0, errors=1
                        )
                    continue

                rate_limited_until = None
                pending_details = getattr(scout, "pending_details_count", 0)
                if getattr(scout, "rate_limited", False):
                    retry_header = getattr(scout, "rate_limit_retry_after", None) or "absent"
                    LOG.warning(
                        "Workday host %s rate limited tenant %s; Retry-After=%s",
                        getattr(scout, "rate_limit_host", None) or tenant.host, tenant.tenant, retry_header,
                    )
                    rate_limited_until = utc_now() + timedelta(
                        seconds=config.scout.rate_limit_cooldown_seconds
                    )
                    status = "rate limited"
                else:
                    status = "ok"
                if stats is not None:
                    source_stats = {
                        "status": status,
                        "retry_after_seconds": config.scout.rate_limit_cooldown_seconds,
                        "pending_details": pending_details,
                        "pending_detail_titles": list(getattr(scout, "pending_detail_titles", [])),
                        "incomplete_scans": dict(getattr(scout, "incomplete_scans", {})),
                        "scan_progress": dict(getattr(scout, "scan_progress", {})),
                        "closed": getattr(scout, "closed_count", 0),
                    }
                    if rate_limited_until is not None:
                        source_stats["next_eligible_at"] = rate_limited_until
                    stats.setdefault("sources", {})[f"workday/{tenant.tenant}"] = source_stats
                    stats["pending_details"] = stats.get("pending_details", 0) + pending_details
                    stats["closed"] = stats.get("closed", 0) + getattr(scout, "closed_count", 0)

                remembered = [item for item in evaluations if item.reached_details or item.remember]
                if baseline_mode and config.filters.baseline_include_recent:
                    remembered = [
                        item for item in remembered
                        if not (
                            item.job is not None
                            and item.decision != FilterStatus.REJECT.value
                            and age_days_at(item.job) is not None
                            and age_days_at(item.job) <= config.filters.max_age_days
                        )
                    ]
                if repo is not None and not dry_run:
                    repo.replace_workday_scan_states(
                        tenant.tenant, getattr(scout, "incomplete_scans", {})
                    )
                    repo.replace_workday_pending_details(
                        tenant.tenant, getattr(scout, "pending_detail_items", [])
                    )
                    repo.record_evaluations([
                        {
                            "source": "workday",
                            "source_id": item.source_id,
                            "decision": item.decision,
                            "reason": item.reason,
                            "settings_hash": effective_filter_settings_hash(config),
                        }
                        for item in remembered
                    ])
                    if source_run is not None:
                        repo.finish_run(
                            source_run,
                            fetched=len(evaluations),
                            filtered=sum(item.decision == FilterStatus.REJECT.value for item in evaluations),
                            new=sum(item.decision != FilterStatus.REJECT.value for item in remembered),
                            notified=0,
                            errors=0,
                            rate_limited_until=rate_limited_until,
                            pending_details=pending_details,
                        )
                if stats is not None:
                    stats["fetched"] = stats.get("fetched", 0) + len(evaluations)
                for item in evaluations:
                    if (
                        item.job is not None
                        and (item.reached_details or include_rejected)
                        and (include_rejected or item.decision != FilterStatus.REJECT.value)
                    ):
                        jobs.append(item.job)
            finally:
                if context is not None:
                    context.close()
    finally:
        await scout.close()
        if engine is not None:
            engine.dispose()
    return jobs


async def discover(
    config: AppConfig,
    *,
    stats: dict | None = None,
    include_rejected: bool = False,
    dry_run: bool = False,
    force: bool = False,
    baseline_mode: bool = False,
    run_time: datetime | None = None,
) -> list[dict]:
    run_time = run_time or datetime.now(timezone.utc)
    companies = verified_greenhouse_entries(load_registry(config.company_registry_path))
    if not companies:
        LOG.info("No verified Greenhouse companies with board identifiers are configured")
    scout = GreenhouseScout(
        timeout=config.scout.request_timeout_seconds,
        retries=config.scout.retries,
        concurrency=config.scout.concurrency,
        retry_backoff_seconds=config.scout.retry_backoff_seconds,
        retry_backoff_cap_seconds=config.scout.retry_backoff_cap_seconds,
    )
    try:
        results = await asyncio.gather(
            *(scout.fetch_jobs(company.board_identifier, run_time=run_time) for company in companies),
            return_exceptions=True,
        )
        jobs: list[dict] = []
        for company, result in zip(companies, results):
            if isinstance(result, Exception):
                if isinstance(result, GreenhouseRateLimitedError):
                    if stats is not None:
                        stats.setdefault("sources", {})[f"greenhouse/{company.company_name}"] = {
                            "status": "rate_limited",
                            "retry_after_seconds": result.retry_after_seconds
                                if result.retry_after_seconds is not None
                                else config.scout.rate_limit_cooldown_seconds,
                            "pending_details": 0,
                        }
                else:
                    LOG.error("Failed to fetch %s Greenhouse board %s: %s", company.company_name, company.board_identifier, result)
                    if stats is not None:
                        stats["errors"] = stats.get("errors", 0) + 1
                        stats.setdefault("sources", {})[f"greenhouse/{company.company_name}"] = {
                            "status": "failed", "pending_details": 0,
                        }
            else:
                if stats is not None:
                    stats.setdefault("sources", {})[f"greenhouse/{company.company_name}"] = {
                        "status": "ok", "pending_details": 0,
                    }
                for job in result:
                    job["company"] = company.company_name
                jobs.extend(result)
        if stats is not None:
            stats["fetched"] = len(jobs)
        workday_entries = verified_workday_entries(load_registry(config.company_registry_path))
        if workday_entries:
            jobs.extend(await _discover_workday(
                config,
                workday_entries,
                stats=stats,
                include_rejected=include_rejected,
                dry_run=dry_run,
                force=force,
                baseline_mode=baseline_mode,
                run_time=run_time,
            ))
        # A role can appear under multiple boards; canonical URLs are the source
        # of identity for both in-memory dry runs and persisted discovery.
        unique: dict[str, dict] = {}
        filtered = filter_jobs(
            jobs, config, preserve_workday_context=include_rejected, run_time=run_time
        )
        if stats is not None:
            stats["filtered"] = len(filtered)
        selected = jobs if include_rejected else filtered
        for job in selected:
            key = job.get("canonical_url") or f"{job.get('source')}:{job.get('source_id')}"
            unique.setdefault(key, job)
        return list(unique.values())
    finally:
        await scout.close()


def baseline(config: AppConfig, *, dry_run: bool = False, limit: int | None = None) -> int:
    return run(config, dry_run=dry_run, baseline_mode=True, limit=limit)


def _log_source_summary(discovery_stats: dict) -> None:
    for source, outcome in sorted(discovery_stats.get("sources", {}).items()):
        status = outcome.get("status", "failed")
        pending = int(outcome.get("pending_details", 0))
        pending_titles = outcome.get("pending_detail_titles") or []
        clean_titles = [" ".join(str(title).split()) for title in pending_titles]
        titles_text = f"; pending titles: {', '.join(clean_titles)}" if clean_titles else ""
        scan_states = outcome.get("incomplete_scans") or {}
        progress = outcome.get("scan_progress") or {
            text: {
                **state,
                "total_jobs": None,
                "complete": False,
                "end_reason": state.get("end_reason") or "unknown (legacy saved state)",
            }
            for text, state in scan_states.items()
        }
        scan_parts = []
        for search_text, state in sorted(progress.items()):
            total_pages = state.get("total_pages")
            total_jobs = state.get("total_jobs")
            pages_text = str(total_pages) if total_pages is not None else "unknown"
            jobs_text = str(total_jobs) if total_jobs is not None else "unknown"
            reason = state.get("end_reason") or "unknown"
            resumed_from = state.get("resumed_from_reason")
            resumed_text = f"; resumed from {resumed_from}" if resumed_from else ""
            scan_parts.append(
                f"pages read {int(state.get('pages_read', 0))} of {pages_text} "
                f"(total {jobs_text}; {reason}{resumed_text}; {search_text})"
            )
        skipped = status in {"skipped (minimum interval)", "skipped (cooldown)"}
        if not scan_parts and source.startswith("workday/") and not skipped:
            reason = "rate limited" if status == "rate limited" else "complete"
            scan_parts.append(f"pages read 0 of unknown (total unknown; {reason})")
        incomplete_text = bool(scan_states) or any(
            not item.get("complete", False) for item in progress.values()
        )
        scan_label = "incomplete scan: " if incomplete_text else ""
        scan_text = f"; {scan_label}{'; '.join(scan_parts)}" if scan_parts else ""
        if status == "rate limited":
            seconds = max(0.0, float(outcome.get("retry_after_seconds", 0)))
            retry_minutes = max(1, ceil(seconds / 60))
            LOG.info(
                "Source %s: rate limited, retry after about %d min; pending details=%d%s%s",
                source, retry_minutes, pending, titles_text, scan_text,
            )
        elif status == "failed":
            LOG.info("Source %s: failed; pending details=%d%s%s", source, pending, titles_text, scan_text)
        elif status == "incomplete scan":
            LOG.info(
                "Source %s: incomplete scan; pending details=%d%s%s",
                source, pending, titles_text, scan_text.replace("; incomplete scan: ", "; "),
            )
        elif status == "ok" and incomplete_text:
            LOG.info(
                "Source %s: incomplete scan; pending details=%d%s%s",
                source, pending, titles_text, scan_text.replace("; incomplete scan: ", "; "),
            )
        elif skipped:
            next_eligible = outcome.get("next_eligible_at")
            eligible_text = (
                _local_eligibility_time(next_eligible)
                if isinstance(next_eligible, datetime)
                else "unknown"
            )
            resume_offset = outcome.get("resume_offset")
            resume_text = (
                f"; will resume at offset {int(resume_offset)}"
                if resume_offset is not None else ""
            )
            LOG.info(
                "Source %s: %s; next eligible %s%s%s%s",
                source, status, eligible_text, resume_text, titles_text, scan_text,
            )
        else:
            LOG.info("Source %s: ok; pending details=%d; closed=%d%s%s",
                     source, pending, int(outcome.get("closed", 0)), titles_text, scan_text)


def run(
    config: AppConfig,
    *,
    mode: str = "discovery",
    baseline_mode: bool = False,
    dry_run: bool = False,
    notify: bool = False,
    limit: int | None = None,
    explain: bool = False,
    force: bool = False,
    _scheduled_check_all_sources: bool = False,
) -> int:
    if mode not in {"discovery", "qualified"}:
        raise ValueError("mode must be discovery or qualified")
    if limit is not None and limit < 0:
        raise ValueError("limit must not be negative")
    if explain and not dry_run:
        raise ValueError("--explain requires --dry-run")
    run_time = datetime.now(timezone.utc)
    workday_entries = verified_workday_entries(load_registry(config.company_registry_path))
    if not dry_run or (workday_entries and _sqlite_database_exists(config.database_url)):
        # Check or create the database before discovery makes any network calls.
        startup_engine = make_engine(config.database_url)
        try:
            if dry_run:
                validate_database_version(startup_engine)
            else:
                initialize_database(startup_engine)
        finally:
            startup_engine.dispose()
    discovery_stats: dict = {"errors": 0, "sources": {}, "pending_details": 0}
    if workday_entries:
        discover_kwargs = {
            "stats": discovery_stats,
            "include_rejected": explain,
            "dry_run": dry_run,
            "force": force,
            "run_time": run_time,
        }
        if baseline_mode:
            discover_kwargs["baseline_mode"] = True
        jobs = asyncio.run(discover(config, **discover_kwargs))
    elif explain:
        jobs = asyncio.run(discover(
            config, stats=discovery_stats, include_rejected=True, run_time=run_time
        ))
    else:
        jobs = asyncio.run(discover(config, stats=discovery_stats, run_time=run_time))
    _log_source_summary(discovery_stats)
    source_outcomes = list(discovery_stats.get("sources", {}).values())
    if (
        _scheduled_check_all_sources
        and source_outcomes
        and all(item.get("status") == "failed" for item in source_outcomes)
    ):
        raise RuntimeError("all configured sources failed")
    if limit is not None:
        jobs = jobs[:limit]
    if dry_run:
        if explain:
            print(format_filter_diagnostics(jobs, config, run_time=run_time))
            return len(jobs)
        LOG.info("Dry-run: %d unique matching jobs fetched; database and Telegram are untouched", len(jobs))
        for job in jobs:
            LOG.info("Job: %s | %s | %s", job["title"], job["company"], job["canonical_url"])
        return len(jobs)

    engine = make_engine(config.database_url)
    initialize_database(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        repo = JobRepository(session)
        run_record = repo.create_run()
        baseline_jobs = jobs
        if baseline_mode and config.filters.baseline_include_recent:
            baseline_jobs = [
                job for job in jobs
                if not (
                    age_days_at(job) is not None
                    and age_days_at(job) <= config.filters.max_age_days
                )
            ]
        inserted = repo.add_many(baseline_jobs, baseline=baseline_mode)
        candidates = [
            ({
                "source": stored.source,
                "source_id": stored.source_id,
                "company": stored.company,
                "title": stored.title,
                "location": stored.location,
                "employment_type": stored.employment_type,
                "description": stored.description,
                "canonical_url": stored.canonical_url,
                "content_hash": stored.content_hash,
                "experience_requirement": stored.experience_requirement,
                "posted_at": stored.posted_at,
                "apply_by": stored.apply_by,
                "age_source": stored.age_source,
                "age_days": stored.age_days,
                "discovered_at": stored.discovered_at,
                "uncertainty_reasons": stored.uncertainty_reasons or [],
            }, stored)
            for stored in repo.unseen()
        ]
        notification_statuses = repo.notification_statuses(stored.id for _job, stored in candidates)
        fresh = [
            job for job, stored in candidates
            if stored.notified_at is None
            and not (
                notification_statuses.get(stored.id)
                and notification_statuses[stored.id].state == "expired"
            )
        ]
        LOG.info("Found %d unsent matching jobs (%d new this run, mode=%s)", len(fresh), inserted, mode)
        if baseline_mode:
            LOG.info("Baseline stored %d new jobs; notifications skipped", inserted)
            repo.finish_run(run_record, fetched=discovery_stats.get("fetched", len(jobs)),
                            filtered=discovery_stats.get("filtered", len(jobs)), new=inserted,
                            notified=0, errors=discovery_stats.get("errors", 0),
                            closed=discovery_stats.get("closed", 0))
            engine.dispose()
            return inserted
        notify_jobs = fresh if mode == "discovery" else [job for job in fresh if not job["uncertainty_reasons"]]
        preferred_cities = list(dict.fromkeys([*config.filters.preferred_cities, *config.filters.locations]))
        notify_jobs.sort(
            key=lambda job: _notification_priority(
                job, preferred_cities, config.filters.unknown_location_policy
            )
        )
        if mode == "qualified":
            LOG.info("%d uncertain jobs remain stored for the later matcher", len(fresh) - len(notify_jobs))
        if not notify or not config.telegram.enabled:
            for job in fresh:
                LOG.info("Job: %s | %s | %s", job["title"], job["company"], job["canonical_url"])
            if notify and not config.telegram.enabled:
                LOG.warning("Telegram is disabled in configuration; no notifications sent")
            repo.finish_run(run_record, fetched=discovery_stats.get("fetched", len(jobs)),
                            filtered=discovery_stats.get("filtered", len(jobs)), new=inserted,
                            notified=0, errors=discovery_stats.get("errors", 0),
                            closed=discovery_stats.get("closed", 0))
            engine.dispose()
            return len(notify_jobs)
        config.require_telegram()
        bot_token = config.telegram.bot_token.get_secret_value()
        chat_id = config.telegram.chat_id
        sent = 0
        errors = discovery_stats.get("errors", 0)
        permanently_failed = 0
        expired_count = 0
        stored_for_job = {id(job): stored for job, stored in candidates}
        statuses = notification_statuses
        terminal_jobs = []
        for job in notify_jobs:
            stored = stored_for_job.get(id(job))
            notification = statuses.get(stored.id) if stored is not None else None
            if notification and notification.state == "failed" and notification.attempt_count >= config.notifications.max_attempts:
                terminal_jobs.append(job)
        for job in terminal_jobs:
            stored = stored_for_job[id(job)]
            claim = repo.claim_notification(
                stored.id,
                lease_seconds=config.notifications.claim_lease_seconds,
                max_attempts=config.notifications.max_attempts,
            )
            if claim is NotificationClaimResult.EXHAUSTED:
                permanently_failed += 1
                LOG.error("Permanently failed notification for job %s", stored.id)
        terminal_ids = {id(job) for job in terminal_jobs}
        notify_jobs = [job for job in notify_jobs if id(job) not in terminal_ids]
        age_eligible_jobs = []
        for job in notify_jobs:
            decision = matches_age(
                job,
                config.filters.max_age_days,
                config.filters.unknown_age_policy,
            )
            if decision.status is FilterStatus.REJECT:
                stored = stored_for_job.get(id(job))
                if stored is not None:
                    repo.mark_notification_expired(stored.id)
                    expired_count += 1
                continue
            age_eligible_jobs.append(job)
        notify_jobs = age_eligible_jobs
        cap = config.notifications.per_run_cap
        batch_jobs = notify_jobs[:cap]
        queued_count = max(0, len(notify_jobs) - len(batch_jobs))
        claimed: list[tuple[dict, int]] = []
        for job in batch_jobs:
            stored = stored_for_job.get(id(job))
            if stored is None:
                continue
            claim = repo.claim_notification(
                stored.id,
                lease_seconds=config.notifications.claim_lease_seconds,
                max_attempts=config.notifications.max_attempts,
            )
            if claim is NotificationClaimResult.EXHAUSTED:
                permanently_failed += 1
                LOG.error("Permanently failed notification for job %s", stored.id)
                continue
            if claim is not NotificationClaimResult.CLAIMED:
                continue
            claimed.append((job, stored.id))
        if claimed:
            results = asyncio.run(send_jobs(bot_token, chat_id,
                                            [job for job, _job_id in claimed]))
            for (_job, job_id), confirmed in zip(claimed, results):
                if confirmed:
                    sent += 1
                    repo.mark_notification_sent(job_id)
                else:
                    errors += 1
                    repo.mark_notification_failed(job_id, "Telegram did not confirm the message")
        summary_parts = []
        if queued_count:
            summary_parts.append(f"{queued_count} more new jobs queued for the next run")
        if expired_count:
            summary_parts.append(f"{expired_count} queued jobs expired")
        if summary_parts:
            summary = "\n".join(summary_parts)
            if not asyncio.run(send_summary(bot_token, chat_id, summary)):
                errors += 1
                LOG.warning("Telegram did not confirm the queued-jobs summary")
        repo.finish_run(run_record, fetched=discovery_stats.get("fetched", len(jobs)),
                        filtered=discovery_stats.get("filtered", len(jobs)), new=inserted,
                        notified=sent, errors=errors, permanently_failed=permanently_failed,
                        expired=expired_count, closed=discovery_stats.get("closed", 0))
    engine.dispose()
    return sent
