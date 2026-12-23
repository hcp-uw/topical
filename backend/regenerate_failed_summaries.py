import os
import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from supabase import create_client, Client

from llm_service import LLMService


load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

logger = logging.getLogger(__name__)


SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
    raise ValueError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY in .env")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)


BATCH_SIZE = 10
SLEEP_BETWEEN_SUMMARIES_SECONDS = 20
MAX_TOTAL_TO_PROCESS: Optional[int] = None
MIN_ABSTRACT_WORDS = 70


def abstract_word_count(text: Optional[str]) -> int:
    return len(text.strip().split()) if text else 0


def is_empty(value: Optional[str]) -> bool:
    return value is None or str(value).strip() == ""


def fetch_bad_summary_rows(limit: int = BATCH_SIZE) -> List[Dict[str, Any]]:
    """
    Fetch rows from llm_summaries that are failed or have empty summary fields.

    Includes joined paper title/abstract and topic_name.
    """

    response = (
        supabase.table("llm_summaries")
        .select(
            """
            summary_id,
            paper_id,
            topic_id,
            friendly_title,
            headline,
            simplified_abstract,
            summary_status,
            prompt_version,
            papers (
                title,
                abstract
            ),
            topics (
                topic_name
            )
            """
        )
        .or_(
            "summary_status.eq.failed,"
            "summary_status.eq.verification_failed,"
            "friendly_title.is.null,"
            "headline.is.null,"
            "simplified_abstract.is.null,"
            "friendly_title.eq.,"
            "headline.eq.,"
            "simplified_abstract.eq."
        )
        .limit(limit)
        .execute()
    )

    return response.data or []


def update_summary_success(summary_id: str, summary: Dict[str, Any]) -> None:
    """
    Update an existing llm_summaries row only after successful regeneration.
    """

    data = {
        "friendly_title": summary.get("friendly_title"),
        "headline": summary.get("headline"),
        "simplified_abstract": summary.get("summary"),
        "summary_status": "generated",
        "llm_provider": summary.get("provider"),
        "model_name": summary.get("model_name"),
        "prompt_version": summary.get("prompt_version"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    supabase.table("llm_summaries").update(data).eq(
        "summary_id",
        summary_id,
    ).execute()


def mark_unfixable_summary(summary_id: str, status: str) -> None:
    """
    Optional: mark rows that cannot be regenerated because the source paper
    is missing an abstract or has too-short abstract.

    This prevents the overnight script from retrying impossible rows forever.
    """

    supabase.table("llm_summaries").update(
        {
            "summary_status": status,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    ).eq("summary_id", summary_id).execute()


async def regenerate_one_summary(
    row: Dict[str, Any],
    llm_service: LLMService,
) -> bool:
    summary_id = row["summary_id"]
    paper_id = row["paper_id"]

    paper = row.get("papers") or {}
    topic = row.get("topics") or {}

    title = paper.get("title")
    abstract = paper.get("abstract")
    topic_name = topic.get("topic_name")

    if not abstract:
        logger.warning("Skipping paper_id=%s because abstract is missing", paper_id)
        mark_unfixable_summary(summary_id, "skipped_missing_abstract")
        return False

    if abstract_word_count(abstract) < MIN_ABSTRACT_WORDS:
        logger.warning("Skipping paper_id=%s because abstract is too short", paper_id)
        mark_unfixable_summary(summary_id, "skipped_short_abstract")
        return False

    logger.info("Regenerating paper_id=%s | title=%s", paper_id, title)

    try:
        summary = await llm_service.generate_summary(
            text=abstract,
            topic=topic_name,
            title=title,
            allow_chunking=False,
        )

        if summary.get("summary_status") != "generated":
            logger.warning(
                "Regeneration did not succeed for paper_id=%s | status=%s",
                paper_id,
                summary.get("summary_status"),
            )
            return False

        if (
            is_empty(summary.get("friendly_title"))
            or is_empty(summary.get("headline"))
            or is_empty(summary.get("summary"))
        ):
            logger.warning(
                "Generated summary still has empty fields for paper_id=%s",
                paper_id,
            )
            return False

        update_summary_success(summary_id, summary)

        logger.info("Updated summary_id=%s for paper_id=%s", summary_id, paper_id)
        return True

    except Exception as e:
        logger.exception("Failed regenerating paper_id=%s: %s", paper_id, e)
        return False


async def main() -> None:
    llm_service = LLMService(
        provider="groq",
        model_name="llama-3.3-70b-versatile",
    )

    total_seen = 0
    total_updated = 0
    total_failed = 0

    while True:
        if MAX_TOTAL_TO_PROCESS is not None and total_seen >= MAX_TOTAL_TO_PROCESS:
            logger.info("Reached MAX_TOTAL_TO_PROCESS=%s", MAX_TOTAL_TO_PROCESS)
            break

        rows = fetch_bad_summary_rows(limit=BATCH_SIZE)

        if not rows:
            logger.info("No failed/empty summaries left to regenerate.")
            break

        logger.info("Fetched %s bad summary rows", len(rows))

        for row in rows:
            if MAX_TOTAL_TO_PROCESS is not None and total_seen >= MAX_TOTAL_TO_PROCESS:
                break

            total_seen += 1

            success = await regenerate_one_summary(row, llm_service)

            if success:
                total_updated += 1
            else:
                total_failed += 1

            await asyncio.sleep(SLEEP_BETWEEN_SUMMARIES_SECONDS)

        logger.info(
            "Progress: seen=%s | updated=%s | failed_or_skipped=%s",
            total_seen,
            total_updated,
            total_failed,
        )

    logger.info(
        "Done. Final counts: seen=%s | updated=%s | failed_or_skipped=%s",
        total_seen,
        total_updated,
        total_failed,
    )


if __name__ == "__main__":
    asyncio.run(main())