import io
import logging
import uuid
from datetime import timedelta
from functools import partial
from hashlib import sha256
from importlib.metadata import version
from concurrent.futures import ThreadPoolExecutor, as_completed
from celery import shared_task, chain, current_task, Task as CeleryTask
from celery.worker.request import Request
from django.db import transaction
from django.db.models import Q
import typing
from celery.exceptions import Ignore, SoftTimeLimitExceeded, TimeLimitExceeded
from django.utils import timezone

from dogesec_commons.stixifier.stixifier import StixifyProcessor, ReportProperties
from txt2stix.txt2stix import Txt2StixData
import requests

from obstracts.cjob import helpers
from obstracts.classifier.models import DocumentEmbedding
import obstracts.classifier.tasks as classifier_tasks
from obstracts.server.values.values import collect_post_object_values, replace_post_object_values
from obstracts.server.statistics import build_data_and_add_to_cache
from ..server.models import Job
from ..server import models
from django.core.cache import cache
from history4feed.app import models as h4f_models

from django.core.files.base import File
from django.conf import settings

if typing.TYPE_CHECKING:
    from .. import settings

POLL_INTERVAL = 30
LOCK_EXPIRE = 60 * 10
POST_BATCH_SIZE = 16
DISPATCH_RECOVERY_DELAY = timedelta(minutes=5)
RECOVERY_BATCH_SIZE = 32
MAX_POST_RECOVERY_ATTEMPTS = 2
PDFSHIFT_HTTP_TIMEOUT = (5, 45)
PDF_TASK_SOFT_LIMIT = 60
REPROCESS_QUEUE = "obstracts-reprocess"
AUXILIARY_QUEUE = "obstracts-auxiliary"


def job_queue(job_type, retrieval_metadata=None):
    if settings.ISOLATE_JOB_QUEUES and (
        job_type == models.JobType.REPROCESS_POSTS
        or (retrieval_metadata or {}).get("worker_queue") == REPROCESS_QUEUE
    ):
        return REPROCESS_QUEUE
    return None


def processing_queue(job):
    retrieval = job.history4feed_job if job.history4feed_job_id else None
    return job_queue(job.type, retrieval.extra_data if retrieval else None)


def auxiliary_queue():
    return AUXILIARY_QUEUE if settings.ISOLATE_JOB_QUEUES else None


def get_lock_id(job: Job):
    return f"feed-lock-{job.feed_id}"


def extraction_lock_owner(job: Job):
    return {"feed_id": str(job.feed_id), "job_id": str(job.id), "stage": "extraction"}


def extraction_lock_timeout():
    # Leave time for the next dispatch after a worker reaches its hard limit.
    return max(LOCK_EXPIRE, settings.PROCESSING_TIMEOUT_SECONDS + 80)


def queue_lock(job: Job):
    return cache.add(
        get_lock_id(job), extraction_lock_owner(job), timeout=extraction_lock_timeout()
    )


def renew_extraction_lock(job: Job):
    return cache.change_lock(
        get_lock_id(job), extraction_lock_owner(job), timeout=extraction_lock_timeout()
    )


class ShouldRetry(Exception):
    pass


class CancelledJob(Exception):
    pass


@shared_task
def job_completed_with_error(job_id, require_complete=False):
    job = Job.objects.get(pk=job_id)
    if (
        job.state == models.JobState.CANCELLING
        and job.active_post_task_id
        and job.resume_after > timezone.now()
    ):
        return
    if (
        require_complete
        and job.state == models.JobState.PROCESSING
        and job.next_post_index < len(job.processing_plan or [])
    ):
        return
    if job.state in [models.JobState.CANCELLING, models.JobState.CANCELLED]:
        job.update_state(models.JobState.CANCELLED)
    elif job.processed_items == 0 and job.failed_processes > 0:
        job.update_state(models.JobState.PROCESS_FAILED)
    else:
        job.update_state(models.JobState.PROCESSED)

    if job.feed_id and job.type in (
        models.JobType.FEED_INDEX, models.JobType.REPROCESS_POSTS
    ):
        cache.change_lock(get_lock_id(job), extraction_lock_owner(job))


def create_job_entry(h4f_job: h4f_models.Job, profile_id, *, skip_pdf=False, **extra):
    job = Job.objects.create(
        id=h4f_job.id,
        history4feed_job=h4f_job,
        feed_id=h4f_job.feed_id,
        profile_id=profile_id,
        type=models.JobType.FEED_INDEX,
        extra={"skip_pdf": True} if skip_pdf else None,
    )
    feed_fields = [
        "pdfshift_cookie_settings",
        "admiralty_source_reliability",
    ]
    update_fields = [f for f in feed_fields if extra.get(f)]
    if update_fields:
        for field in update_fields:
            setattr(job.feed, field, extra[field])
        job.feed.save()
    return job


def create_pdf_reindex_job(feed, files):
    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.PDF_INDEX,
        feed_id=feed.id,
        state=models.JobState.QUEUED,
    )

    pdf_tasks = [reindex_pdf_for_post.si(job.id, f.post_id) for f in files]
    pdf_tasks.append(job_completed_with_error.si(job.id).set(queue=auxiliary_queue()))
    chain(pdf_tasks).apply_async()

    return job


def create_reprocessing_job(
    feed, posts: list[models.h4f_models.Post], options: dict | None = None, *, job_id=None
):
    options = dict(options or {})
    profile_id = options.pop("profile_id", None)
    plan = []
    for post in posts:
        existing_file = (
            getattr(post, "obstracts_post", None)
            if options.get("skip_extraction")
            else None
        )
        override = existing_file.profile_id if existing_file else None
        plan.append([str(post.id), str(override) if override else None])

    job = models.Job.objects.create(
        id=job_id or uuid.uuid4(),
        type=models.JobType.REPROCESS_POSTS,
        feed_id=feed.id,
        profile_id=profile_id,
        state=models.JobState.QUEUED,
        extra=options,
        processing_plan=plan,
        resume_after=timezone.now() + DISPATCH_RECOVERY_DELAY,
    )
    # The recovery task can republish the saved plan if the broker is unavailable.
    transaction.on_commit(
        lambda: extraction_chain(job.id, job.type).apply_async(), robust=True
    )
    return job


def extraction_chain(job_id, job_type=None, *, retrieval_metadata=None):
    queue = job_queue(job_type, retrieval_metadata)
    workflow = chain(
        wait_in_queue.si(job_id=job_id).set(queue=queue),
        process_post_batch.s(job_id=job_id).set(queue=queue),
    )
    workflow.stamp(obstracts_id=str(job_id))
    return workflow


@shared_task(bind=True)
def process_post_batch(self, admitted, job_id, index=0):
    if not admitted:
        return
    job = Job.objects.select_related("history4feed_job").only(
        "state", "type", "processing_plan", "history4feed_job__extra_data"
    ).get(pk=job_id)
    queue = processing_queue(job)
    if job.state == models.JobState.CANCELLING:
        return self.replace(job_completed_with_error.si(job_id=job_id).set(queue=queue))
    if job.state != models.JobState.PROCESSING:
        return

    plan = job.processing_plan or []
    batch = plan[index : index + POST_BATCH_SIZE]
    tasks = [
        process_post.si(
            job_id=job_id,
            post_id=post_id,
            profile_id=profile_id,
            post_index=post_index,
        )
        for post_index, (post_id, profile_id) in enumerate(batch, start=index)
    ]
    next_index = index + len(batch)
    if next_index < len(plan):
        tasks.append(process_post_batch.si(True, job_id, next_index))
    else:
        tasks.append(job_completed_with_error.si(job_id=job_id, require_complete=True))

    workflow = chain([task.set(queue=queue) for task in tasks])
    workflow.stamp(obstracts_id=str(job_id))
    return self.replace(workflow)


def process_posts_from_index(job_id, post_ids, index, profile_ids=None):
    """Resume messages queued by a worker that embedded the whole plan."""
    post_ids = [str(post_id) for post_id in post_ids]
    profile_ids = profile_ids or [None] * len(post_ids)
    tasks = [
        process_post.si(
            job_id=job_id,
            post_id=post_id,
            profile_id=profile_ids[post_index],
            post_ids=post_ids,
            post_index=post_index,
            profile_ids=profile_ids,
        )
        for post_index, post_id in enumerate(post_ids[index:], start=index)
    ]
    tasks.append(job_completed_with_error.si(job_id=job_id))
    processing_chain = chain(tasks)
    processing_chain.stamp(obstracts_id=str(job_id))
    return processing_chain


@shared_task(bind=True)
def start_processing(self, job_id):
    job = Job.objects.get(pk=job_id)
    logging.info(
        f"processing {job_id=}, {job.feed_id=}, {current_task.request.root_id=}"
    )
    post_ids = (
        h4f_models.FulltextJob.objects.filter(
            job_id=job.history4feed_job_id, status=h4f_models.FullTextState.RETRIEVED
        )
        .order_by("pk")
        .values_list("post_id", flat=True)
    )
    plan = [[str(post_id), None] for post_id in post_ids]
    Job.objects.filter(pk=job.id, processing_plan__isnull=True).update(
        processing_plan=plan, resume_after=timezone.now() + DISPATCH_RECOVERY_DELAY
    )

    logging.info("processing %d posts for job %s", len(plan), job_id)
    return self.replace(
        extraction_chain(job.id, job.type, retrieval_metadata=job.history4feed_job.extra_data)
    )


@shared_task(bind=True, default_retry_delay=10)
def wait_in_queue(self: CeleryTask, job_id):
    logging.info("job with id %s waiting in queue", job_id)
    job = Job.objects.get(pk=job_id)
    if job.is_cancelled():
        job.errors.append("job cancelled while in queue")
        job.save(update_fields=["errors"])
        job.update_state(models.JobState.CANCELLED)
        return False
    if job.state not in (models.JobState.RETRIEVING, models.JobState.QUEUED):
        return False
    if not queue_lock(job):
        if job.processing_plan is not None:
            Job.objects.filter(
                pk=job.id, state__in=[models.JobState.RETRIEVING, models.JobState.QUEUED]
            ).update(resume_after=timezone.now() + DISPATCH_RECOVERY_DELAY)
        return self.retry(max_retries=300)
    with transaction.atomic():
        state = job.update_state(models.JobState.PROCESSING)
        if state != models.JobState.PROCESSING:
            # This job was cancelled between the preflight and acquisition.
            cache.change_lock(get_lock_id(job), extraction_lock_owner(job))
            return False
        if job.processing_plan is not None:
            job.resume_after = timezone.now() + DISPATCH_RECOVERY_DELAY
            job.save(update_fields=["resume_after"])
    return True


def download_pdf(url, is_demo=False, cookie_consent_mode=None):
    params = {
        "source": url,
        "timeout": 30,
        "delay": 1000,
        "css": "div.cookie-banner, .cookie-consent, #cookie-consent, .cc-window { display: none !important; }",
    }
    if cookie_consent_mode == models.PDFCookieConsentMode.disable_all_js:
        params.update(disable_javascript=True)
    else:
        params.update(
            javascript='document.querySelectorAll(".cookie-banner, .cookie-consent, #cookie-consent").forEach(e => e.remove());'
        )
    if is_demo:
        params.update(sandbox=True)
    response = requests.post(
        "https://api.pdfshift.io/v3/convert/pdf",
        headers={"X-API-Key": settings.PDFSHIFT_API_KEY},
        json=params,
        timeout=PDFSHIFT_HTTP_TIMEOUT,
    )
    response.raise_for_status()
    return response.content

@shared_task(queue=auxiliary_queue())
def update_knowledgebase(job_id):
    job = models.Job.objects.get(pk=job_id)
    state = models.JobState.PROCESSED
    try:
        helpers.run_on_collections(job, job.extra['knowledgebase'])
    except Exception as e:
        job.errors.append(str(e))
        job.save(update_fields=["errors"])
        state = models.JobState.PROCESS_FAILED
    job.update_state(state)


def _build_topic_embedding_for_post(post_file, force=False, include_non_incident=False):
    try:
        post_file.create_embedding(
            force=force,
            include_non_incident=include_non_incident,
        )
        if post_file.embedding_id:
            return "processed", None
        return "failed", f"embedding not created for post {post_file.post_id}"
    except Exception:
        logging.exception("embedding build failed for post %s", post_file.post_id)
        return "failed", f"embedding build failed for post {post_file.post_id}"


def run_topic_embeddings_job(
    job_id,
    force=False,
    workers=settings.CLASSIFIER_CONCURRENCY,
    include_non_incident=False,
):
    job = models.Job.objects.get(pk=job_id)
    try:
        qs = models.File.objects.filter(processed=True)
        if not include_non_incident:
            qs = qs.filter(ai_describes_incident=True)

        if not force:
            qs = qs.filter(embedding__isnull=True)

        if not qs.count():
            job.update_state(models.JobState.PROCESSED)
            return

        cancelled = False

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    _build_topic_embedding_for_post,
                    post_file,
                    force,
                    include_non_incident,
                ): post_file.pk
                for post_file in qs
            }
            for future in as_completed(futures):
                status, msg = future.result()
                if job.is_cancelled():
                    cancelled = True
                    pool.shutdown(wait=False, cancel_futures=True)
                if status == "processed":
                    job.processed_items += 1
                elif status == "failed":
                    job.failed_processes += 1
                    if msg:
                        job.errors.append(msg)
                else:
                    logging.error("unexpected status %s for post %s", status, futures[future])
                job.save(update_fields=["errors", "processed_items", "failed_processes"])
        if cancelled:
            job.update_state(models.JobState.CANCELLED)
        elif job.failed_processes and job.processed_items == 0:
            job.update_state(models.JobState.PROCESS_FAILED)
        else:
            job.update_state(models.JobState.PROCESSED)
    except Exception as e:
        logging.exception("topic embedding task failed")
        job.errors.append(str(e))
        job.save(update_fields=["errors"])
        job.update_state(models.JobState.PROCESS_FAILED)
    finally:
        job.save(update_fields=["errors", "processed_items", "failed_processes"])


def run_topic_clusters_job(job_id, force=False):
    job = models.Job.objects.get(pk=job_id)
    try:
        if job.is_cancelled():
            job.update_state(models.JobState.CANCELLED)
            return

        classifier_tasks.run_clustering(
            force=force,
            workers=settings.CLASSIFIER_CONCURRENCY,
            should_cancel=lambda: models.Job.objects.get(pk=job_id).is_cancelled(),
        )
        if job.is_cancelled():
            job.update_state(models.JobState.CANCELLED)
            return
        job.processed_items += 1
        job.update_state(models.JobState.PROCESSED)
    except classifier_tasks.ClusteringCancelled:
        job.update_state(models.JobState.CANCELLED)
    except Exception as e:
        logging.exception("topic cluster task failed")
        job.failed_processes += 1
        job.errors.append(str(e))
        job.update_state(models.JobState.PROCESS_FAILED)
    finally:
        job.save(update_fields=["errors", "processed_items", "failed_processes"])


@shared_task(queue=auxiliary_queue())
def build_topic_clusters(job_id, force=False):
    run_topic_clusters_job(job_id, force=force)

@shared_task(queue=auxiliary_queue(), soft_time_limit=PDF_TASK_SOFT_LIMIT)
def add_pdf_to_post(job_id, post_id):
    post_file = models.File.objects.get(pk=post_id)
    feedp = models.FeedProfile.objects.get(feed_id=post_file.feed_id)
    try:
        pdf_bytes = download_pdf(
            post_file.post.link, cookie_consent_mode=feedp.pdfshift_cookie_settings
        )
        post_file.pdf_file.save(
            f"{post_file.post.title}.pdf", io.BytesIO(pdf_bytes), save=False
        )
        post_file.save(update_fields=["pdf_file"])
    except Exception as exc:
        logging.exception("process file to pdf failed for %s", post_id)
        record_post_result(
            job_id, error=f"process file to pdf failed for {post_id}: {exc}"
        )


def claim_post(job_id, index, task_id):
    with transaction.atomic():
        job = Job.objects.select_for_update().only(
            "state", "next_post_index", "active_post_task_id", "resume_after"
        ).get(pk=job_id)
        now = timezone.now()
        if (
            job.state != models.JobState.PROCESSING
            or job.next_post_index != index
            or job.active_post_task_id
        ):
            return False
        job.active_post_task_id = task_id
        job.resume_after = now + timedelta(seconds=settings.PROCESSING_TIMEOUT_SECONDS + 80)
        job.save(update_fields=["active_post_task_id", "resume_after"])
        return True


def record_post_result(job_id, *, processed=0, failed=0, error=None, claim=None):
    with transaction.atomic():
        job = Job.objects.select_for_update().only(
            "processed_items", "failed_processes", "errors",
            "next_post_index", "active_post_task_id", "resume_after",
            "post_recovery_attempts",
        ).get(pk=job_id)
        fields = ["processed_items", "failed_processes", "errors"]
        if claim is not None:
            index, task_id = claim
            if job.next_post_index != index or job.active_post_task_id != task_id:
                return False
            job.next_post_index += 1
            job.post_recovery_attempts = 0
            job.active_post_task_id = None
            job.resume_after = timezone.now() + DISPATCH_RECOVERY_DELAY
            fields.extend([
                "next_post_index", "active_post_task_id", "resume_after",
                "post_recovery_attempts",
            ])
        job.processed_items += processed
        job.failed_processes += failed
        if error:
            job.errors.append(error[:1024])
        job.save(update_fields=fields)
        return True


@shared_task
def recover_stalled_extraction_jobs():
    now = timezone.now()
    admission_states = (models.JobState.RETRIEVING, models.JobState.QUEUED)
    with transaction.atomic():
        stalled = (
            Job.objects.filter(
                Q(processing_plan__isnull=False)
                | Q(state=models.JobState.RETRIEVING, history4feed_job__state=h4f_models.JobState.SUCCESS),
                state__in=(*admission_states, models.JobState.PROCESSING, models.JobState.CANCELLING),
                resume_after__lte=now,
            )
            .select_for_update(skip_locked=True, of=("self",))
            .defer("processing_plan")
            .order_by("resume_after", "pk")[:RECOVERY_BATCH_SIZE]
        )
        for job in stalled:
            fields = ["active_post_task_id", "resume_after"]
            if job.state == models.JobState.PROCESSING and job.active_post_task_id:
                job.post_recovery_attempts += 1
                fields.append("post_recovery_attempts")
                if job.post_recovery_attempts > MAX_POST_RECOVERY_ATTEMPTS:
                    job.errors.append(
                        f"post at index {job.next_post_index} repeatedly lost its worker"
                    )
                    job.failed_processes += 1
                    job.next_post_index += 1
                    job.post_recovery_attempts = 0
                    fields.extend(["errors", "failed_processes", "next_post_index"])

            job.active_post_task_id = None
            job.resume_after = now + DISPATCH_RECOVERY_DELAY
            job.save(update_fields=fields)
            queue = processing_queue(job)
            if job.state == models.JobState.RETRIEVING and job.processing_plan is None:
                dispatch = partial(start_processing.apply_async, (str(job.id),), queue=queue)
            elif job.state in admission_states:
                retrieval = job.history4feed_job if job.history4feed_job_id else None
                dispatch = extraction_chain(
                    job.id, job.type, retrieval_metadata=retrieval.extra_data if retrieval else None
                ).apply_async
            elif job.failed_processes > settings.MAX_FAILED_PROCESSES:
                dispatch = partial(job_completed_with_error.apply_async, (str(job.id),), queue=queue)
            else:
                dispatch = partial(
                    process_post_batch.apply_async, (True, str(job.id), job.next_post_index), queue=queue
                )
            transaction.on_commit(dispatch, robust=True)


@shared_task
def process_post_hard_timeout(
    job_id,
    post_id,
    timeout,
    failed_task_id,
    post_ids=None,
    post_index=None,
    profile_ids=None,
):
    """Record a hard timeout and resume after the post whose process was killed."""
    msg = f"task hard timed out for post {post_id} after {timeout} seconds"
    logging.error(msg)

    if post_index is not None and post_ids is None:
        if not record_post_result(job_id, failed=1, error=msg, claim=(post_index, failed_task_id)):
            return
        job = Job.objects.defer("processing_plan").get(pk=job_id)
        queue = processing_queue(job)
        if job.failed_processes <= settings.MAX_FAILED_PROCESSES:
            process_post_batch.apply_async((True, str(job_id), post_index + 1), queue=queue)
        else:
            job_completed_with_error.apply_async((job_id,), queue=queue)
        return

    with transaction.atomic():
        job = Job.objects.select_for_update().get(pk=job_id)
        errors = list(job.errors or [])
        if msg not in errors:
            errors.append(msg)
            job.errors = errors
            job.failed_processes += 1
            job.save(update_fields=["errors", "failed_processes"])
        can_continue = job.failed_processes <= settings.MAX_FAILED_PROCESSES

    if can_continue and post_ids is not None and post_index is not None:
        continuation = process_posts_from_index(
            job_id,
            post_ids,
            post_index + 1,
            profile_ids=profile_ids,
        )
        continuation.apply_async(task_id=failed_task_id)
    else:
        job_completed_with_error.delay(job_id=job_id)


class ProcessPostRequest(Request):
    """Handle hard limits in the main worker, which survives the SIGKILL."""

    def on_timeout(self, soft, timeout):
        super().on_timeout(soft, timeout)
        if soft:
            return

        try:
            job_id = self.kwargs["job_id"]
            post_id = self.kwargs["post_id"]
            post_ids = self.kwargs.get("post_ids")
            post_index = self.kwargs.get("post_index")
            profile_ids = self.kwargs.get("profile_ids")
            process_post_hard_timeout.apply_async(
                kwargs=dict(
                    job_id=job_id,
                    post_id=post_id,
                    timeout=timeout,
                    failed_task_id=self.id,
                    post_ids=post_ids,
                    post_index=post_index,
                    profile_ids=profile_ids,
                ),
                queue=self.delivery_info.get("routing_key"),
            )
        except Exception:
            logging.exception(
                "failed to schedule hard-timeout handling for task %s", self.id
            )


class ProcessPostTask(CeleryTask):
    Request = ProcessPostRequest


@shared_task(
    bind=True,
    base=ProcessPostTask,
    soft_time_limit=settings.PROCESSING_TIMEOUT_SECONDS,
    time_limit=settings.PROCESSING_TIMEOUT_SECONDS + 20,
)
def process_post(
    self,
    job_id,
    post_id,
    profile_id=None,
    post_ids=None,
    post_index=None,
    profile_ids=None,
    *args,
):
    from obstracts.server.views import PostOnlyView

    job = Job.objects.defer("processing_plan").get(pk=job_id)
    claim = None
    if post_index is not None and post_ids is None and not job.is_cancelled():
        claim = (post_index, self.request.id)
        if not claim_post(job_id, *claim):
            raise Ignore()

    try:
        if job.is_cancelled():
            raise CancelledJob()
        if claim is not None and not (renew_extraction_lock(job) or queue_lock(job)):
            record_post_result(
                job_id, failed=1, error=f"feed lock lost before processing post {post_id}",
                claim=claim,
            )
            job.update_state(models.JobState.PROCESS_FAILED)
            return job_id
        post = h4f_models.Post.objects.get(pk=post_id)
        profile = job.profile
        if profile_id:
            profile = models.Profile.objects.get(pk=profile_id)
        file, _ = models.File.objects.get_or_create(
            post_id=post_id,
            defaults=dict(feed_id=job.feed.id, profile_id=profile.id),
        )

        is_reprocess = job.type == models.JobType.REPROCESS_POSTS
        options = job.extra if is_reprocess else {}
        reuse_markdown = options.get("reuse_markdown", False)
        if reuse_markdown and post.deleted_manually:
            raise ValueError("Cannot retry extraction for a manually deleted post")
        saved_markdown = None
        if reuse_markdown and file.markdown_file:
            try:
                with file.markdown_file.open() as markdown:
                    saved_markdown = markdown.read().decode()
            except FileNotFoundError:
                logging.info("Saved Markdown unavailable for post %s", post_id)

        if reuse_markdown and not saved_markdown and not (post.is_full_text and post.description):
            raise ValueError("No saved Markdown or full-text HTML to retry extraction")

        if (
            not reuse_markdown
            and not (job.extra or {}).get("skip_pdf", False)
            and profile.generate_pdf
            and (not is_reprocess or not file.pdf_file)
        ):
            add_pdf_to_post.delay(job_id, post_id)

        checkpoint_key = None
        graph_published = False
        if options.get("resume_missing_stages"):
            source = saved_markdown if saved_markdown else post.description
            checkpoint_key = {
                "source_digest": sha256(source.encode()).hexdigest(),
                "source_type": "markdown" if saved_markdown else "html",
                "profile_id": str(profile.pk),
                "txt2stix_version": version("txt2stix"),
            }
            has_versioned_checkpoint = file.repair_checkpoint is not None
            checkpoint = file.repair_checkpoint or {}
            if checkpoint.get("key") != checkpoint_key:
                checkpoint = {}
            has_published_extraction = file.txt2stix_data is not None and (
                checkpoint.get("graph_published") or (
                    not has_versioned_checkpoint and file.profile_id == profile.pk
                )
            )
            if saved_markdown and has_published_extraction:
                graph_published = helpers.graph_matches_saved_report(file, profile, saved_markdown)
                if checkpoint.get("graph_published") and not graph_published:
                    # The versioned marker still identifies compatible extracted data.
                    checkpoint["extraction"] = file.txt2stix_data

        if graph_published and "pending_object_values" not in checkpoint:
            should_embed = file.ai_describes_incident or settings.CREATE_EMBEDDING_INCLUDE_NON_INCIDENT
            if (
                file.processed
                and file.profile_id == profile.pk
                and (not should_embed or file.embedding_matches_current_text())
            ):
                record_post_result(job_id, processed=1, claim=claim)
                return job_id

        # History4feed already selected the article body when saving full text.
        mode = "html" if post.is_full_text else "html_article"
        stream = io.BytesIO((post.description or "").encode())
        stream.name = f"post-{post_id}.html"

        processor = StixifyProcessor(
            stream,
            profile,
            job_id=f"{post.id}+{job.id}",
            file2txt_mode=mode,
            report_id=post_id,
            base_url=post.link,
        )
        if graph_published:
            if job.is_cancelled():
                raise CancelledJob()
            if "pending_object_values" in checkpoint:
                with processor.timed_stage("object_values"):
                    _publish_post_object_values(file, checkpoint)
            _finish_post_processing(file, profile, processor, refresh_embedding=True)
            record_post_result(job_id, processed=1, claim=claim)
            return job_id

        processor.collection_name = job.feed.collection_name
        properties = ReportProperties(
            name=post.title,
            identity=file.feed.identity,
            tlp_level="clear",
            confidence=None,
            labels=[f"tag.{cat.name}" for cat in post.categories.all()],
            created=file.post.pubdate,
            kwargs=dict(
                external_references=[
                    dict(source_name="post_link", url=post.link),
                    dict(source_name="obstracts_feed_id", external_id=str(job.feed.id)),
                    dict(
                        source_name="obstracts_profile_id",
                        external_id=str(profile.id),
                    ),
                ],
                admiralty_source_reliability=job.feed.admiralty_source_reliability,
            ),
        )
        processor.setup(
            properties,
            dict(_obstracts_feed_id=str(job.feed.id), _obstracts_post_id=post_id),
        )
        txt2stix_data = None
        if options.get("skip_extraction"):
            if not file.txt2stix_data:
                raise ValueError("no existing extraction data to use for reprocess with skip_extraction=true")
            with file.markdown_file.open() as markdown:
                processor.output_md = markdown.read().decode()
            txt2stix_data = Txt2StixData.model_validate(file.txt2stix_data)
        elif saved_markdown:
            processor.output_md = saved_markdown
        else:
            with processor.timed_stage("conversion"):
                processor.file2txt()
            if checkpoint_key is not None:
                if job.is_cancelled():
                    raise CancelledJob()
                with transaction.atomic():
                    _save_post_markdown(file, processor)
                    file.save(update_fields=["markdown_file"])
                saved_markdown = processor.output_md
                checkpoint_key = {
                    **checkpoint_key,
                    "source_digest": sha256(saved_markdown.encode()).hexdigest(),
                    "source_type": "markdown",
                }

        if checkpoint_key is not None and "extraction" in checkpoint:
            txt2stix_data = Txt2StixData.model_validate(checkpoint["extraction"])

        with processor.timed_stage("extraction"):
            bundler = processor.txt2stix(txt2stix_data, strict=True)
        if checkpoint_key is not None:
            checkpoint = {
                "key": checkpoint_key,
                "extraction": processor.txt2stix_data.model_dump(
                    mode="json", exclude_unset=True, exclude_none=True
                ),
            }
            models.File.objects.filter(pk=file.pk).update(repair_checkpoint=checkpoint)
        with processor.timed_stage("bundle_write"):
            processor.write_bundle(bundler)
        if job.is_cancelled():
            raise CancelledJob()
        if checkpoint_key is None and file.repair_checkpoint is not None:
            models.File.objects.filter(pk=file.pk).update(repair_checkpoint=None)
        with collect_post_object_values(post_id) as object_values:
            with processor.timed_stage("graph_upload"):
                processor.upload_to_arango(
                    before_upload=partial(PostOnlyView.remove_graph_objects, file),
                )

        if not saved_markdown and getattr(processor, "md_file", None):
            _save_post_markdown(file, processor)

        if checkpoint_key is None:
            with transaction.atomic():
                with processor.timed_stage("object_values"):
                    replace_post_object_values(file, object_values)
                file.set_txt2stix_data(processor.txt2stix_data)
            file.repair_checkpoint = None
        else:
            # Persist the publication marker beside the corresponding metadata.
            with transaction.atomic():
                file.set_txt2stix_data(processor.txt2stix_data)
                file.repair_checkpoint = {
                    "key": checkpoint_key,
                    "graph_published": True,
                    "pending_object_values": object_values,
                }
                file.save(update_fields=["markdown_file", "repair_checkpoint"])
            with processor.timed_stage("object_values"):
                _publish_post_object_values(file, file.repair_checkpoint)

        _finish_post_processing(
            file, profile, processor, refresh_embedding=checkpoint_key is not None
        )
    except CancelledJob:
        msg = f"job cancelled by user for post {post_id}"
        logging.error(msg, exc_info=True)
        record_post_result(job_id, error=msg, claim=claim)
    except (SoftTimeLimitExceeded, TimeLimitExceeded) as exc:
        msg = f"task timed out for post {post_id}: {exc}"
        logging.error(msg, exc_info=True)
        record_post_result(job_id, failed=1, error=msg, claim=claim)
    except Exception:
        msg = f"processing failed for post {post_id}"
        logging.error(msg, exc_info=True)
        record_post_result(job_id, failed=1, error=msg, claim=claim)
    else:
        record_post_result(job_id, processed=1, claim=claim)
    return job_id


@transaction.atomic
def _publish_post_object_values(file, checkpoint):
    replace_post_object_values(file, checkpoint["pending_object_values"])
    file.repair_checkpoint = {
        "key": checkpoint["key"], "graph_published": True,
    }
    file.save(update_fields=["repair_checkpoint"])


def _save_post_markdown(file, processor):
    with processor.md_file.open() as markdown:
        file.markdown_file.save("markdown.md", markdown, save=False)
    models.FileImage.objects.filter(report=file).delete()
    for image in processor.md_images:
        models.FileImage.objects.create(
            report=file, file=File(image, image.name), name=image.name
        )


def _finish_post_processing(file, profile, processor, *, refresh_embedding):
    embedding_options = {"include_non_incident": settings.CREATE_EMBEDDING_INCLUDE_NON_INCIDENT}
    if refresh_embedding:
        embedding_options["refresh_if_stale"] = True
    with processor.timed_stage("embedding"):
        file.create_embedding(**embedding_options)

    file.processed = True
    file.profile = profile
    file.save(update_fields=["processed", "markdown_file", "profile", "repair_checkpoint"])


@shared_task(queue=auxiliary_queue(), soft_time_limit=PDF_TASK_SOFT_LIMIT)
def reindex_pdf_for_post(job_id, post_id):
    post_file = models.File.objects.get(pk=post_id)
    error_msg = None
    success = False
    job = Job.objects.get(pk=job_id)
    if job.is_cancelled():
        return
    job.update_state(models.JobState.PROCESSING)
    feedp = models.FeedProfile.objects.get(feed_id=post_file.feed_id)
    try:
        if not (post_file.profile and post_file.profile.generate_pdf):
            error_msg = f"cannot generate pdf for file {post_id}"
        else:
            pdf_bytes = download_pdf(
                post_file.post.link, cookie_consent_mode=feedp.pdfshift_cookie_settings
            )
            post_file.pdf_file.save(
                f"{post_file.post.title}.pdf", io.BytesIO(pdf_bytes), save=False
            )
            post_file.save(update_fields=["pdf_file"])
            success = True
    except Exception:
        logging.exception(f"process file to pdf failed for {post_file.pk}")
        error_msg = f"process file to pdf failed for {post_file.pk}"

    record_post_result(
        job_id, processed=int(success), failed=int(not success), error=error_msg
    )


@shared_task(queue=auxiliary_queue())
def auto_refresh_statistics_data():
    build_data_and_add_to_cache(timezone.now())
