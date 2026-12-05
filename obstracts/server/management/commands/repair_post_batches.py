"""Plan and execute a stored-content repair in bounded, resumable batches."""

import json
import os
from itertools import groupby, islice
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from uuid import UUID, uuid4, uuid5

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from obstracts.cjob.tasks import create_reprocessing_job
from obstracts.server.models import (
    FeedProfile, Job, JobState, JobType, Profile, h4f_models,
    posts_with_stored_reprocess_content,
)


# Shared PostgreSQL advisory lock for admitting one repair batch across CLI processes.
REPAIR_ADMISSION_LOCK = 266054315092
ACTIVE_STATES = (JobState.QUEUED, JobState.PROCESSING, JobState.RETRIEVING, JobState.CANCELLING)


class Command(BaseCommand):
    help = (
        "Plan stored-content repairs across feeds, then run the saved plan one job "
        "at a time. Rerun the same plan to resume."
    )

    def add_arguments(self, parser):
        actions = parser.add_subparsers(dest="action", required=True)
        plan = actions.add_parser("plan")
        plan.add_argument("manifest", type=Path)
        plan.add_argument("--profile-id", type=UUID, required=True)
        plan.add_argument("--feed-id", type=UUID, action="append", help="Defaults to all feeds")
        plan.add_argument("--batch-size", type=int, default=25, help="1 to 100 posts per job")
        plan.add_argument("--limit", type=int, help="Maximum number of posts to plan")
        plan.add_argument("--include-visible", action="store_true", help="Include already published posts")
        run = actions.add_parser("run")
        run.add_argument("manifest", type=Path)
        run.add_argument("--wait-seconds", type=int, default=1800)
        run.add_argument(
            "--through-batch", type=int,
            help="Stop after this manifest batch number. Raise the limit on a later run to continue.",
        )

    def handle(self, *args, **options):
        path = options["manifest"]
        try:
            if options["action"] == "plan":
                self.plan(path, options)
            else:
                wait_seconds, through_batch = options["wait_seconds"], options["through_batch"]
                if wait_seconds < 1 or (through_batch is not None and through_batch < 1):
                    raise CommandError("--wait-seconds and --through-batch must be positive")
                self.run(path, wait_seconds, through_batch)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise CommandError(str(error)) from error

    def plan(self, path, options):
        profile_id = options["profile_id"]
        batch_size = options["batch_size"]
        limit = options["limit"]
        if not 1 <= batch_size <= 100:
            raise CommandError("--batch-size must be between 1 and 100")
        if limit is not None and limit < 1:
            raise CommandError("--limit must be positive")
        if not Profile.objects.filter(pk=profile_id).exists():
            raise CommandError("Repair profile does not exist")
        posts = h4f_models.Post.objects.filter(feed__obstracts_feed__isnull=False)
        if options["feed_id"]:
            posts = posts.filter(feed_id__in=options["feed_id"])
        posts = posts_with_stored_reprocess_content(posts)
        if not options["include_visible"]:
            posts = posts.exclude(obstracts_post__processed=True)
        rows = posts.order_by("feed_id", "pubdate", "pk").values_list("feed_id", "pk")
        if limit is not None:
            rows = rows[:limit]
        metadata = {
            "version": 1,
            "campaign": str(uuid4()),
            "profile": str(profile_id),
            "include_visible": options["include_visible"],
        }
        post_count = batch_count = 0
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            temporary_path = Path(output.name)
            try:
                output.write(json.dumps(metadata) + "\n")
                for feed_id, group in groupby(rows.iterator(chunk_size=1000), key=lambda row: row[0]):
                    while batch := [str(post) for _, post in islice(group, batch_size)]:
                        output.write(json.dumps({"feed": str(feed_id), "posts": batch}) + "\n")
                        post_count += len(batch)
                        batch_count += 1
                output.flush()
                os.link(temporary_path, path)
            finally:
                temporary_path.unlink()
        self.stdout.write(f"Planned {post_count} posts in {batch_count} batches in {path}")

    def run(self, path, wait_seconds, through_batch):
        with path.open() as manifest:
            metadata = json.loads(manifest.readline())
            if metadata["version"] != 1 or not isinstance(metadata["include_visible"], bool):
                raise CommandError("Unsupported repair manifest version")
            campaign = UUID(metadata["campaign"])
            profile = UUID(metadata["profile"])
            if not Profile.objects.filter(pk=profile).exists():
                raise CommandError("Repair profile no longer exists")
            for batch_number, line in enumerate(islice(manifest, through_batch), start=1):
                batch = json.loads(line)
                feed = UUID(batch["feed"])
                post_ids = [str(UUID(value)) for value in batch["posts"]]
                if not 1 <= len(post_ids) <= 100 or len(set(post_ids)) != len(post_ids):
                    raise CommandError(f"Invalid post list in batch {batch_number}")
                job = self.admit(
                    campaign, batch_number, profile, feed, post_ids, metadata["include_visible"]
                )
                if job is None:
                    self.stdout.write(f"Batch {batch_number}: no posts still eligible")
                    continue
                self.stdout.write(f"Batch {batch_number}: job {job.pk}")
                self.wait(job, wait_seconds)

    @transaction.atomic
    def admit(self, campaign, number, profile, feed_id, post_ids, include_visible):
        job_id = uuid5(campaign, str(number))
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [REPAIR_ADMISSION_LOCK])
        existing = Job.objects.filter(pk=job_id).first()
        if existing is not None:
            if (
                existing.type != JobType.REPROCESS_POSTS
                or existing.feed_id != feed_id
                or existing.profile_id != profile
                or (existing.extra or {}).get("repair_batch_posts") != post_ids
                or (existing.extra or {}).get("repair_include_visible") != include_visible
            ):
                raise CommandError(f"Saved batch differs from job {job_id}")
            return existing
        active = Job.objects.filter(
            type=JobType.REPROCESS_POSTS, state__in=ACTIVE_STATES,
            extra__repair_campaign__isnull=False,
        ).first()
        if active:
            raise CommandError(f"Repair job {active.pk} is still active. Resume this manifest later.")
        posts = posts_with_stored_reprocess_content(
            h4f_models.Post.objects.filter(feed_id=feed_id, pk__in=post_ids)
        )
        if not include_visible:
            posts = posts.exclude(obstracts_post__processed=True)
        eligible = {str(post.pk): post for post in posts}
        if not eligible:
            return None
        return create_reprocessing_job(
            FeedProfile.objects.get(pk=feed_id),
            [eligible[post_id] for post_id in post_ids if post_id in eligible],
            options={
                "profile_id": str(profile),
                "skip_extraction": False,
                "reuse_markdown": True,
                "resume_missing_stages": True,
                "repair_campaign": str(campaign),
                "repair_batch_posts": post_ids,
                "repair_include_visible": include_visible,
            },
            job_id=job_id,
        )

    def wait(self, job, wait_seconds):
        deadline = monotonic() + wait_seconds
        while job.state in ACTIVE_STATES:
            if monotonic() >= deadline:
                raise CommandError(f"Job {job.pk} is still active. Rerun the same manifest to resume.")
            sleep(2)
            job.refresh_from_db(fields=["state", "processed_items", "failed_processes"])
        if job.state != JobState.PROCESSED or job.failed_processes:
            raise CommandError(
                f"Job {job.pk} finished as {job.state} with {job.failed_processes} failures. "
                "Review the job before planning another repair."
            )
        self.stdout.write(f"Processed {job.processed_items} posts")
