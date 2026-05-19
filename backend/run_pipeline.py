import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List
from dotenv import load_dotenv
load_dotenv()

from semantic_fetch import get_topic_results, expand_topic_config, TOPIC_CONFIGS
from llm_service import LLMService



from db_service import (
    upsert_topic,
    upsert_paper,
    upsert_authors,
    upsert_paper_authors,
    upsert_fields_of_study,
    upsert_paper_fields,
    upsert_paper_topic_result,
    upsert_llm_summary,
)


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


RANKING_VERSION = "ranking_v1"


def get_citation_score_for_bucket(paper: Dict[str, Any], bucket_type: str):
    if bucket_type == "emerging":
        return paper.get("citationVelocityScore")

    return paper.get("citationImpactScore")


def get_influential_citation_score_for_bucket(
    paper: Dict[str, Any],
    bucket_type: str,
):
    if bucket_type == "emerging":
        return paper.get("influentialCitationVelocityScore")

    return paper.get("influentialCitationImpactScore")


async def save_paper_metadata(paper: Dict[str, Any]) -> None:
    """
    Saves paper metadata and related many-to-many data.
    """

    await upsert_paper(paper)

    await upsert_authors(paper)
    await upsert_paper_authors(paper)

    await upsert_fields_of_study(paper)
    await upsert_paper_fields(paper)


async def summarize_and_save_paper(
    paper: Dict[str, Any],
    topic_id: str,
    topic_name: str,
    llm_service: LLMService,
) -> None:
    """
    Generates and saves the LLM summary for one paper.
    """

    summary = await llm_service.generate_summary(
        text=paper.get("abstract", ""),
        topic=topic_name,
        title=paper.get("title"),
        allow_chunking=False,
    )

    await upsert_llm_summary(
        paper_id=paper.get("paperId"),
        topic_id=topic_id,
        friendly_title=summary.get("friendly_title"),
        headline=summary.get("headline"),
        simplified_abstract=summary.get("summary"),
        summary_status=summary.get("summary_status"),
        llm_provider=summary.get("provider"),
        model_name=summary.get("model_name"),
        prompt_version=summary.get("prompt_version"),
        generated_at=datetime.now(timezone.utc),
    )


async def process_bucket(
    papers: List[Dict[str, Any]],
    topic_id: str,
    topic_name: str,
    bucket_type: str,
    llm_service: LLMService,
) -> None:
    """
    Saves papers, ranking results, and LLM summaries for one bucket.
    Bucket is either emerging or established.
    """

    logger.info("Processing %s bucket for topic: %s", bucket_type, topic_name)

    for final_rank, paper in enumerate(papers, start=1):
        paper_id = paper.get("paperId")

        if not paper_id:
            logger.warning("Skipping paper with missing paperId")
            continue

        logger.info(
            "Saving %s paper %s: %s",
            bucket_type,
            final_rank,
            paper.get("title"),
        )

        await save_paper_metadata(paper)

        await upsert_paper_topic_result(
            paper_id=paper_id,
            topic_id=topic_id,
            query_used=topic_name,
            days_since_publication=paper.get("daysSincePublication"),
            bucket_type=bucket_type,
            semantic_rank=paper.get("semanticRank"),
            final_rank=final_rank,
            relevance_score=paper.get("relevanceScore"),
            citation_score=get_citation_score_for_bucket(paper, bucket_type),
            influential_citation_score=get_influential_citation_score_for_bucket(
                paper,
                bucket_type,
            ),
            final_score=paper.get("shortlistScore"),
            ranking_version=RANKING_VERSION,
        )

        await summarize_and_save_paper(
            paper=paper,
            topic_id=topic_id,
            topic_name=topic_name,
            llm_service=llm_service,
        )


async def process_topic(
    topic_key: str,
    raw_config: Dict[str, Any],
    llm_service: LLMService,
) -> None:
    """
    Runs the full pipeline for one topic:
    fetch -> rank -> save metadata -> save ranking -> summarize -> save summary
    """

    config = expand_topic_config(raw_config)

    topic_name = config["query"]
    emerging_days = config["emerging_days"]
    established_days = config["established_days"]

    logger.info("Starting topic: %s", topic_name)

    topic_id = await upsert_topic(
        topic_name=topic_name,
        speed_category=config["speed"],
        fields_of_study_filter=config.get("fields_of_study"),
        emerging_min_age_days=emerging_days[0],
        emerging_max_age_days=emerging_days[1],
        established_min_age_days=established_days[0],
        established_max_age_days=established_days[1],
    )

    results = get_topic_results(
        query=topic_name,
        emerging_days=emerging_days,
        established_days=established_days,
        top_k=config.get("top_k", 30),
        target_valid=config.get("target_valid", 100),
        fetch_limit=config.get("fetch_limit", 1000),
        min_abstract_words=config.get("min_abstract_words", 70),
        fields_of_study=config.get("fields_of_study"),
        require_fields_of_study=config.get("require_fields_of_study", True),
    )

    await process_bucket(
        papers=results["emerging"],
        topic_id=topic_id,
        topic_name=topic_name,
        bucket_type="emerging",
        llm_service=llm_service,
    )

    await process_bucket(
        papers=results["established"],
        topic_id=topic_id,
        topic_name=topic_name,
        bucket_type="established",
        llm_service=llm_service,
    )

    logger.info("Finished topic: %s", topic_name)


async def main() -> None:
    llm_service = LLMService(
        provider="groq",
        model_name="llama-3.3-70b-versatile",
    )

    for topic_key, raw_config in TOPIC_CONFIGS.items():
        try:
            await process_topic(
                topic_key=topic_key,
                raw_config=raw_config,
                llm_service=llm_service,
            )

        except Exception as e:
            logger.exception(
                "Pipeline failed for topic %s: %s",
                topic_key,
                e,
            )


if __name__ == "__main__":
    asyncio.run(main())