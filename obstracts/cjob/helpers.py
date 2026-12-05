import time
from dogesec_commons.objects.helpers import ArangoDBHelper
from obstracts.server.models import FeedProfile, Job
from dogesec_commons.objects.kb_sync import sync


def run_on_collections(job: Job, knowledgebase):
    update_time = time.time()
    feeds = FeedProfile.objects.all()
    if job:
        job.extra = job.extra or {}
        job.extra.update(
            feeds=len(feeds),
            processed_feeds=0,
            unique_objects=0,
        )
        job.save(update_fields=['extra'])
    for feed in feeds:
        collection_name = feed.vertex_collection
        print(f"Processing {collection_name}")
        processed_count, updated_count = sync.run_on_kb_and_collection(collection_name, knowledgebase, update_time=update_time)
        if job:
            job.processed_items += updated_count
            job.extra['processed_feeds'] += 1
            job.extra['unique_objects'] += processed_count
            job.save(update_fields=["processed_items", "extra"])


def graph_matches_saved_report(file, profile, markdown):
    """Confirm an existing graph belongs to the selected source and profile."""
    db = ArangoDBHelper(None, None).db
    collection = file.feed.vertex_collection
    if not db.has_collection(collection):
        return False

    matches = db.aql.execute(
        """
        FOR report IN @@collection
            FILTER report.id == @report_id
            FILTER report._obstracts_post_id == @post_id
            FILTER report.description == @markdown
            FOR reference IN NOT_NULL(report.external_references, [])
                FILTER reference.source_name == "obstracts_profile_id"
                FILTER reference.external_id == @profile_id
                LIMIT 1
                RETURN true
        """,
        bind_vars={
            "@collection": collection,
            "report_id": file.report_id,
            "post_id": str(file.post_id),
            "profile_id": str(profile.pk),
            "markdown": markdown,
        },
    )
    return next(iter(matches), False)
