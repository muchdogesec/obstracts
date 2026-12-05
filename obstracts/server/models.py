from collections import defaultdict
from datetime import UTC, datetime
import itertools
import json
import logging
import os
from types import SimpleNamespace
import typing
from django.conf import settings
from django.db import connections, models
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Lower, Upper
from django.utils.text import slugify
from pgvector.django import CosineDistance
import txt2stix, txt2stix.extractions
from django.core.exceptions import ValidationError
from dogesec_commons.stixifier.models import Profile
import stix2
from django.utils import timezone
from django.db import transaction
from django.contrib.postgres.search import SearchVectorField

from django.db.models.signals import post_delete
from django.dispatch import receiver
from dogesec_commons.objects.helpers import ArangoDBHelper
from history4feed.app import models as h4f_models
from history4feed.app.models import JobState as H4FState
from django.db.models.signals import post_save
from django.contrib.postgres.fields import ArrayField
from stix2arango.stix2arango import Stix2Arango
from dogesec_commons.objects.db_view_creator import link_one_collection
from sklearn.metrics.pairwise import cosine_similarity

from obstracts.classifier.models import Cluster, DocumentEmbedding
from obstracts.classifier.tasks import create_embedding_text, compute_embedding_for_document
from obstracts.server.values.filters import DictFirstValue
from django.contrib.postgres import indexes as pg_indexes

# Create your models here.
if typing.TYPE_CHECKING:
    from .. import settings


def validate_extractor(types, name):
    extractors = txt2stix.extractions.parse_extraction_config(
        txt2stix.txt2stix.INCLUDES_PATH
    ).values()
    for extractor in extractors:
        if name == extractor.slug and extractor.type in types:
            return True
    raise ValidationError(f"{name} does not exist", 400)


def upload_to_func(instance: "File|FileImage", filename: str):
    if isinstance(instance, FileImage):
        instance = instance.report
    name_part, ext_part = os.path.splitext(filename)
    if ext_part and name_part:
        name_part = slugify(name_part)[:32]
        filename = f"{name_part}{ext_part}"
    filename = str(instance.post_id) + "_" + filename
    return os.path.join(str(instance.feed.id), "posts", str(instance.post_id), filename)


class JobState(models.TextChoices):
    RETRIEVING = "retrieving"
    QUEUED = "in-queue"
    PROCESSING = "processing"
    PROCESSED = "processed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    PROCESS_FAILED = "processing_failed"
    RETRIEVE_FAILED = "retrieve_failed"


class JobType(models.TextChoices):
    FEED_INDEX = "feed_index"
    PDF_INDEX = "pdf_index"
    SYNC_KNOWLEDGEBASE = "sync-knowledgebase"
    REPROCESS_POSTS = "reprocess-posts"
    BUILD_EMBEDDINGS = "build-embeddings"
    BUILD_CLUSTERS = "build-clusters"


def posts_with_stored_reprocess_content(posts):
    return posts.filter(
        (models.Q(is_full_text=True) & ~models.Q(description=""))
        | models.Q(obstracts_post__markdown_file__gt=""),
        deleted_manually=False,
    )


class PDFCookieConsentMode(models.TextChoices):
    disable_all_js = "disable_all_js"
    remove_cookie_elements = "remove_cookie_elements"


class AdmiraltySourceReliability(models.TextChoices):
    A = "A", "A - Completely reliable"
    B = "B", "B - Usually reliable"
    C = "C", "C - Fairly reliable"
    D = "D", "D - Not usually reliable"
    E = "E", "E - Unreliable"
    F = "F", "F - Reliability cannot be judged"


class AdmiraltyInformationCredibility(models.TextChoices):
    ONE = "1", "1 - Confirmed by other sources"
    TWO = "2", "2 - Probably true"
    THREE = "3", "3 - Possibly true"
    FOUR = "4", "4 - Doubtful"
    FIVE = "5", "5 - Improbable"
    SIX = "6", "6 - Truth cannot be judged"


class FeedProfile(models.Model):
    feed = models.OneToOneField(
        h4f_models.Feed,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="obstracts_feed",
    )
    collection_name = models.CharField(max_length=200)
    last_run = models.DateTimeField(null=True)
    profile = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True)
    pdfshift_cookie_settings = models.CharField(
        choices=PDFCookieConsentMode.choices,
        default=PDFCookieConsentMode.disable_all_js,
    )
    admiralty_source_reliability = models.CharField(
        choices=AdmiraltySourceReliability.choices,
        max_length=1,
        null=True,
        default=None,
    )

    def save(self, *args, **kwargs) -> None:
        self.collection_name = self.generate_collection_name()
        return super().save(*args, **kwargs)

    def ensure_post_graph_indexes(self, database):
        for name in (self.vertex_collection, self.edge_collection):
            database.collection(name).add_index({
                "type": "persistent",
                "name": "by_obstracts_post_id",
                "fields": ["_obstracts_post_id"],
                "sparse": True,
                "inBackground": True,
            })

    def visible_posts_count(self):
        return self.feed.posts.filter(
            deleted_manually=False, obstracts_post__processed=True
        ).count()

    def generate_collection_name(self):
        if self.collection_name:
            return self.collection_name
        title = self.title.strip() or "blog"
        slug = slugify(title).replace("-", "_")
        slug = slug[:32]
        name = f"{slug}_{self.id}".strip("_").replace("-", "")
        if not name[0].isalpha():
            name = "obs_" + name
        return name

    @property
    def edge_collection(self):
        return self.collection_name + "_edge_collection"

    @property
    def vertex_collection(self):
        return self.collection_name + "_vertex_collection"

    @property
    def id(self):
        return self.feed.id

    @property
    def title(self) -> str:
        return h4f_models.title_as_string(self.feed.title)

    @property
    def identity(self):
        return stix2.Identity(
            type="identity",
            spec_version="2.1",
            id=f"identity--{self.id}",
            created_by_ref=f"identity--{settings.STIXIFIER_NAMESPACE}",
            created=self.feed.datetime_added,
            modified=self.feed.datetime_modified or self.feed.datetime_added,
            name=h4f_models.title_as_string(self.feed.title or ""),
            description=h4f_models.title_as_string(self.feed.description or ""),
            contact_information=self.feed.url,
        )

    @property
    def identity_dict(self):
        return json.loads(self.identity.serialize())


@receiver(post_save, sender=h4f_models.Feed)
def auto_create_feed(sender, instance: h4f_models.Feed, **kwargs):
    feed, created = FeedProfile.objects.update_or_create(feed=instance)
    if created:
        create_collection(feed)


@receiver(post_save, sender=h4f_models.Feed)
def auto_update_identity(sender, instance: h4f_models.Feed, created, **kwargs):
    if not created:
        feed: FeedProfile = instance.obstracts_feed
        update_identities(feed)


def create_collection(feed: FeedProfile):
    s2a = Stix2Arango(
        database=settings.ARANGODB_DATABASE,
        collection=feed.collection_name,
        file="",
        host_url=settings.ARANGODB_HOST_URL,
        create_collection=True,
    )
    s2a.run(
        data=dict(
            type="bundle", id="bundle--" + str(feed.id), objects=[feed.identity_dict]
        )
    )
    feed.ensure_post_graph_indexes(s2a.arango.db)
    link_one_collection(
        s2a.arango.db, settings.ARANGODB_DATABASE_VIEW, feed.vertex_collection
    )
    link_one_collection(
        s2a.arango.db, settings.ARANGODB_DATABASE_VIEW, feed.edge_collection
    )


def update_identities(feed: FeedProfile):
    identity = feed.identity_dict
    query = """
    LET identity_fields = ATTRIBUTES(@identity)
    FOR doc IN @@vertex_collection
    FILTER doc.id == @identity.id
    FILTER KEEP(doc, identity_fields) != @identity
    UPDATE doc WITH MERGE(@identity, { _record_modified: @record_modified }) IN @@vertex_collection
    RETURN doc._key
    """
    binds = {
        "@vertex_collection": feed.vertex_collection,
        "identity": identity,
        "record_modified": timezone.now().isoformat().replace("+00:00", "Z"),
    }

    from django.http.request import HttpRequest
    from rest_framework.request import Request

    helper = ArangoDBHelper(settings.VIEW_NAME, Request(HttpRequest()))
    try:
        updated_keys = helper.execute_query(query, bind_vars=binds, paginate=False)
        logging.info(f"updated {len(updated_keys)} identities for {feed.id}")
    except Exception as e:
        logging.exception("could not update identities")


@receiver(post_save, sender=h4f_models.Job)
def start_job(sender, instance: h4f_models.Job, **kwargs):
    from ..cjob import tasks

    if instance.state not in [H4FState.SUCCESS, H4FState.FAILED]:
        return
    job: Job = instance.obstracts_job
    if job.state != JobState.RETRIEVING:
        return

    job.has_h4f_failures = instance.has_failures
    changed_fields = ["has_h4f_failures"]
    if instance.state == H4FState.SUCCESS:
        job.resume_after = timezone.now() + tasks.DISPATCH_RECOVERY_DELAY
        changed_fields.append("resume_after")
    job.save(update_fields=changed_fields)
    if instance.state == H4FState.FAILED:
        job.update_state(JobState.RETRIEVE_FAILED)
    elif instance.state == H4FState.SUCCESS:
        queue = tasks.job_queue(JobType.FEED_INDEX, instance.extra_data)
        transaction.on_commit(
            lambda: tasks.start_processing.apply_async((instance.id,), queue=queue),
            using=instance._state.db,
        )



class File(models.Model):
    feed = models.ForeignKey(
        FeedProfile, on_delete=models.CASCADE, default=None, null=True
    )
    text_search = SearchVectorField(null=True)
    post = models.OneToOneField(
        h4f_models.Post,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="obstracts_post",
    )
    processed = models.BooleanField(default=False)

    markdown_file = models.FileField(
        upload_to=upload_to_func, null=True, max_length=1024
    )
    pdf_file = models.FileField(upload_to=upload_to_func, null=True, max_length=1024)
    summary = models.CharField(max_length=65535, null=True)
    profile = models.ForeignKey(
        Profile, on_delete=models.PROTECT, default=None, null=True
    )

    # describe incident
    ai_describes_incident = models.BooleanField(default=None, null=True)
    ai_incident_summary = models.CharField(default=None, max_length=65535, null=True)
    ai_incident_classification = ArrayField(
        base_field=models.CharField(default=None, max_length=256, null=True),
        null=True,
        blank=True,
    )

    txt2stix_data = models.JSONField(default=None, null=True)
    repair_checkpoint = models.JSONField(default=None, null=True, editable=False)
    embedding = models.ForeignKey(DocumentEmbedding, on_delete=models.SET_NULL, null=True, related_name="file")

    class Meta:
        indexes = [
            pg_indexes.GinIndex(fields=['text_search'], name='obstracts_file_text_search_idx'),
            models.Index(fields=['feed_id', 'post_id'], name='obstracts_file_feed_id_idx'),
            models.Index(fields=["processed", "ai_describes_incident", "post_id"], name="obstracts_file_processed_idx"),
        ]
    def save(self, *args, **kwargs):
        self.post.save()  # update datetime_updated
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"File(feed_id={self.feed_id}, post_id={self.post_id})"

    def delete(self, *args, **kwargs):
        self._deleted_directly = True
        return super().delete(*args, **kwargs)

    @property
    def report_id(self):
        return "report--" + str(self.post_id)

    def set_txt2stix_data(self, txt2stix_data):
        from txt2stix.txt2stix import Txt2StixData
        if txt2stix_data is None:
            return

        assert isinstance(txt2stix_data, Txt2StixData), "txt2stix_data must be an instance of Txt2StixData, got " + str(type(txt2stix_data))
        self.txt2stix_data = txt2stix_data.model_dump(
            mode="json", exclude_unset=True, exclude_none=True
        )
        if txt2stix_data.content_check:
            self.ai_describes_incident = txt2stix_data.content_check.describes_incident
            self.ai_incident_summary = txt2stix_data.content_check.explanation
            self.ai_incident_classification = (
                txt2stix_data.content_check.incident_classification
            )
            self.summary = txt2stix_data.content_check.summary

        self.save(
            update_fields=[
                "txt2stix_data",
                "ai_describes_incident",
                "ai_incident_summary",
                "ai_incident_classification",
                "summary",
            ]
        )

    @property
    def similar_posts(file):
        if not file.embedding:
            return []

        files_qs = (
                File.objects.exclude(pk=file.pk).filter(embedding__isnull=False).select_related("embedding", "post")
            )
        # get top 5 most similar posts based on embedding similarity, excluding self
        similar_files = files_qs.annotate(
            distance=CosineDistance("embedding__embedding", file.embedding.embedding)
        ).order_by("distance")[:5]
        results = []
        for sfile in similar_files:
            similarity_score = cosine_similarity(file.embedding.embedding.reshape(1, -1), sfile.embedding.embedding.reshape(1, -1))[0][0]
            shared_topics = list(
                set(file.embedding.clusters.values_list("id", flat=True))
                & set(sfile.embedding.clusters.values_list("id", flat=True))
            )
            results.append(
                {
                    "post_id": sfile.post_id,
                    "post_title": sfile.post.title,  # or get from related post
                    "similarity_score": similarity_score,
                    "shared_topics": list(Cluster.objects.filter(id__in=shared_topics).values_list("label", flat=True))[:3],
                    "feed_id": sfile.feed_id,
                    "pubdate": sfile.post.pubdate,
                }
            )
        return results

    def embedding_text(file):
        return create_embedding_text(file.post.title, file.summary, file.ai_incident_summary)

    def embedding_matches_current_text(file):
        return bool(file.embedding) and file.embedding.text == file.embedding_text()

    def create_embedding(file, force=False, include_non_incident=False, *, refresh_if_stale=False):
        should_embed = file.ai_describes_incident or include_non_incident
        needs_embedding = (
            not file.embedding_matches_current_text()
            if refresh_if_stale else file.embedding is None
        )
        if force or (needs_embedding and should_embed):
            text = file.embedding_text()
            logging.info(f"creating embedding for post {file.post_id}")
            if refresh_if_stale:
                document, _ = DocumentEmbedding.objects.get_or_create(
                    id=file.pk, defaults={"text": text}
                )
                if force or not document or document.text != text:
                    document.text = text
                    compute_embedding_for_document(document, update_text=True)
                file.embedding = document
            else:
                file.embedding, _ = DocumentEmbedding.objects.get_or_create(
                    text=text, id=file.pk
                )
                compute_embedding_for_document(file.embedding)
            logging.info(f"created embedding for post {file.post_id}")
            file.save(update_fields=["embedding"])


@receiver(post_delete, sender=FeedProfile)
def delete_collections(sender, instance: FeedProfile, **kwargs):
    db = ArangoDBHelper(instance.collection_name, None).db
    try:
        graph = db.graph(db.name.split("_database")[0] + "_graph")
        graph.delete_edge_definition(
            instance.collection_name + "_edge_collection", purge=True
        )
        graph.delete_vertex_collection(
            instance.collection_name + "_vertex_collection", purge=True
        )
    except Exception as e:
        logging.error(f"cannot delete collection `{instance.collection_name}`: {e}")


class FileImage(models.Model):
    report = models.ForeignKey(File, related_name="images", on_delete=models.CASCADE)
    file = models.ImageField(upload_to=upload_to_func, max_length=1024)
    name = models.CharField(max_length=256)

    @property
    def post_id(self):
        return self.report.post_id

class ObjectValue(models.Model):
    """
    Stores extracted values from STIX objects for efficient querying and filtering.
    """
    stix_id = models.CharField(max_length=256, db_index=True)
    type = models.CharField(max_length=256)
    knowledgebase = models.CharField(max_length=64, null=True, blank=True)
    values = models.JSONField()
    file = models.ForeignKey(File, on_delete=models.CASCADE, related_name='object_values')
    created = models.DateTimeField(default=None, null=True)
    modified = models.DateTimeField(default=None, null=True)
    is_dupe = models.BooleanField(default=False)
    values_concat = models.GeneratedField(
        expression=Lower(models.Func(models.F("values"), function="jsonb_values_concat")),
        output_field=models.TextField(),
        db_persist=True,
        null=True, blank=True,
    )
    values_list = models.GeneratedField(
        expression=models.Func(models.F("values"), function="jsonb_values_list"),
        output_field=ArrayField(base_field=models.TextField()),
        db_persist=True, null=True, blank=True,
    )
    values_sort = models.GeneratedField(
        expression=models.Func(models.F("values"), models.functions.Cast(models.F('id'), models.TextField()), function="jsonb_sort_value"),
        output_field=models.CharField(max_length=48),
        db_persist=True, null=True, blank=True,
    )

    class Meta:
        indexes = [
            models.Index(fields=['type', 'stix_id'], name='obstracts_ov_type_stix_idx', condition=models.Q(is_dupe=False)),
            models.Index(fields=["stix_id"], name="obstracts_ov_canon_stix_idx", condition=models.Q(is_dupe=False)),
            models.Index(fields=['created', 'id', 'knowledgebase'], name='obstracts_ov_kbase_c_idx', condition=models.Q(is_dupe=False)),
            models.Index(fields=['modified', 'id', 'knowledgebase'], name='obstracts_ov_kbase_m_idx', condition=models.Q(is_dupe=False)),
            models.Index(fields=['created', 'id', 'type'], name='obstracts_ov_created_type_idx', condition=models.Q(is_dupe=False)),
            models.Index(fields=['modified', 'id', 'type'], name='obstracts_ov_modified_type_idx', condition=models.Q(is_dupe=False)),
            models.Index(KeyTextTransform('kb_type', 'values'), 'type', name='obstracts_ov_kb_type_idx', condition=models.Q(is_dupe=False)),
            models.Index('created', 'id', Upper(KeyTextTransform('kb_id', 'values')), 'type', name='obstracts_ov_kb_id_cidx', condition=models.Q(is_dupe=False)),
            models.Index('modified', 'id', Upper(KeyTextTransform('kb_id', 'values')), 'type', name='obstracts_ov_kb_id_midx', condition=models.Q(is_dupe=False)),
            models.Index('values_sort', 'type', name='obstracts_ov_values_concat_idx', condition=models.Q(is_dupe=False)),
            models.Index('values_sort', 'knowledgebase', name='obstracts_ov_values_c_kbidx', condition=models.Q(is_dupe=False)),
            models.Index('file_id', 'knowledgebase', name='obstracts_kb_stats'),
        ]
        unique_together = [['stix_id', 'file']]

    def __str__(self):
        return f'ObjectValue(stix_id={self.stix_id}, knowledgebase={self.knowledgebase})'
    
    @property
    def value(self):
        return self.values_sort

class Job(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    history4feed_job = models.OneToOneField(
        h4f_models.Job,
        on_delete=models.CASCADE,
        related_name="obstracts_job",
        related_query_name="job_id",
        unique=True,
        null=True,
    )
    created = models.DateTimeField(auto_now_add=True)
    state = models.CharField(
        choices=JobState.choices, max_length=20, default=JobState.RETRIEVING
    )
    processed_items = models.IntegerField(default=0)
    failed_processes = models.IntegerField(default=0)
    feed = models.ForeignKey(FeedProfile, on_delete=models.CASCADE, null=True)
    profile = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True)
    type = models.CharField(
        choices=JobType.choices, max_length=64, default=JobType.FEED_INDEX
    )
    extra = models.JSONField(default=None, null=True)
    errors = ArrayField(base_field=models.CharField(max_length=1024), default=list)
    processing_plan = models.JSONField(null=True, editable=False)
    next_post_index = models.PositiveIntegerField(default=0, db_default=0, editable=False)
    post_recovery_attempts = models.PositiveSmallIntegerField(default=0, db_default=0, editable=False)
    active_post_task_id = models.CharField(max_length=255, null=True, editable=False)
    resume_after = models.DateTimeField(null=True, editable=False, db_index=True)
    completion_time = models.DateTimeField(default=None, null=True)
    has_h4f_failures = models.BooleanField(default=False)

    def is_cancelled(self):
        obj = Job.objects.only("state", "history4feed_job").get(pk=self.pk)
        if obj.history4feed_job and obj.history4feed_job.is_cancelled():
            self.cancel()
            return True
        return obj.state in [JobState.CANCELLED, JobState.CANCELLING]

    def cancel(self):
        if self.history4feed_job and not self.history4feed_job.is_cancelled():
            self.history4feed_job.cancel()
        self.update_state(JobState.CANCELLING)

    @transaction.atomic
    def update_state(self, state):
        obj = self.__class__.objects.select_for_update().get(pk=self.pk)
        if state in [
            JobState.CANCELLED,
            JobState.PROCESS_FAILED,
            JobState.RETRIEVE_FAILED,
            JobState.PROCESSED,
        ]:
            obj.completion_time = datetime.now(UTC)
        if obj.state == JobState.CANCELLING and state == JobState.CANCELLED:
            pass
        elif obj.state not in [
            JobState.RETRIEVING,
            JobState.PROCESSING,
            JobState.QUEUED,
        ]:
            return obj.state
        obj.state = state
        obj.save()
        self.refresh_from_db()
        return obj.state

    @property
    def feed_id(self):
        if not self.feed:
            return None
        return self.feed.id

    @property
    def item_count(self):
        return self.processed_items + self.failed_processes

    @property
    def history4feed_status(self) -> H4FState:
        return self.history4feed_job.state


@receiver(post_save, sender=h4f_models.Job)
def cancel_obstracts_job(sender, instance: h4f_models.Job, **kwargs):
    if instance.is_cancelled():
        job: Job = instance.obstracts_job
        if job.state not in [JobState.CANCELLED, JobState.CANCELLING]:
            job.cancel()
            job.save()
