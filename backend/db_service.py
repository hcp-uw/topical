import os
import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from semantic_fetch import parse_publication_date
from supabase import create_client, Client


SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise ValueError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def stable_author_id(author_name: str) -> str:
    """
    Fallback author_id if Semantic Scholar does not provide one.
    """
    clean_name = author_name.strip().lower()
    return "generated_" + hashlib.sha1(clean_name.encode("utf-8")).hexdigest()


def normalize_datetime(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return value


async def upsert_topic(
    topic_name: str,
    speed_category: str,
    fields_of_study_filter: Optional[str],
    emerging_min_age_days: int,
    emerging_max_age_days: int,
    established_min_age_days: int,
    established_max_age_days: int,
) -> str:
    data = {
        "topic_name": topic_name,
        "speed_category": speed_category,
        "fields_of_study_filter": fields_of_study_filter,
        "emerging_min_age_days": emerging_min_age_days,
        "emerging_max_age_days": emerging_max_age_days,
        "established_min_age_days": established_min_age_days,
        "established_max_age_days": established_max_age_days,
    }

    response = (
        supabase.table("topics")
        .upsert(data, on_conflict="topic_name")
        .execute()
    )

    if not response.data:
        raise RuntimeError(f"Failed to upsert topic: {topic_name}")

    return response.data[0]["topic_id"]


async def upsert_paper(paper: Dict[str, Any]) -> None:
    paper_id = paper.get("paperId")

    if not paper_id:
        return

    parsed_date = parse_publication_date(
        paper.get("publicationDate")
    )

    publication_date = (
        parsed_date.date().isoformat()
        if parsed_date
        else None
    )

    data = {
        "paper_id": paper_id,
        "title": paper.get("title"),
        "abstract": paper.get("abstract"),
        "year": paper.get("year"),
        "url": paper.get("url"),
        "venue": paper.get("venue"),
        "citation_count": paper.get("citationCount", 0) or 0,
        "influential_citation_count": paper.get("influentialCitationCount", 0) or 0,
        "publication_date": publication_date,
        "fetch_at": now_iso(),
        "updated_at": now_iso(),
    }

    supabase.table("papers").upsert(
        data,
        on_conflict="paper_id"
    ).execute()


async def upsert_authors(paper: Dict[str, Any]) -> None:
    authors = paper.get("authors", [])

    for author in authors:
        author_name = author.get("name")

        if not author_name:
            continue

        author_id = author.get("authorId") or stable_author_id(author_name)

        data = {
            "author_id": author_id,
            "author_name": author_name,
        }

        supabase.table("authors").upsert(data, on_conflict="author_id").execute()


async def upsert_paper_authors(paper: Dict[str, Any]) -> None:
    paper_id = paper.get("paperId")
    authors = paper.get("authors", [])

    if not paper_id:
        return

    for idx, author in enumerate(authors):
        author_name = author.get("name")

        if not author_name:
            continue

        author_id = author.get("authorId") or stable_author_id(author_name)

        data = {
            "paper_id": paper_id,
            "author_id": author_id,
            "author_order": idx + 1,
        }

        supabase.table("paper_authors").upsert(
            data,
            on_conflict="paper_id,author_id",
        ).execute()


async def get_or_create_field_id(field_name: str) -> str:
    existing = (
        supabase.table("fields_of_study")
        .select("field_id")
        .eq("field_name", field_name)
        .execute()
    )

    if existing.data:
        return existing.data[0]["field_id"]

    inserted = (
        supabase.table("fields_of_study")
        .insert({"field_name": field_name})
        .execute()
    )

    if not inserted.data:
        raise RuntimeError(f"Failed to insert field: {field_name}")

    return inserted.data[0]["field_id"]


async def upsert_fields_of_study(paper: Dict[str, Any]) -> None:
    fields = paper.get("fieldsOfStudy", [])

    for field_name in fields:
        if field_name:
            await get_or_create_field_id(field_name)


async def upsert_paper_fields(paper: Dict[str, Any]) -> None:
    paper_id = paper.get("paperId")
    fields = paper.get("fieldsOfStudy", [])

    if not paper_id:
        return

    for field_name in fields:
        if not field_name:
            continue

        field_id = await get_or_create_field_id(field_name)

        data = {
            "paper_id": paper_id,
            "field_id": field_id,
        }

        supabase.table("paper_fields").upsert(
            data,
            on_conflict="paper_id,field_id",
        ).execute()


async def upsert_paper_topic_result(
    paper_id: str,
    topic_id: str,
    bucket_type: str,
    semantic_rank: Optional[int],
    final_rank: int,
    relevance_score: Optional[float],
    citation_score: Optional[float],
    influential_citation_score: Optional[float],
    final_score: Optional[float],
    ranking_version: str,
    query_used: str,
    days_since_publication: Optional[int],
) -> None:
    data = {
        "paper_id": paper_id,
        "topic_id": topic_id,
        "bucket_type": bucket_type,
        "semantic_rank": semantic_rank,
        "final_rank": final_rank,
        "relevance_score": relevance_score,
        "citation_score": citation_score,
        "influential_citation_score": influential_citation_score,
        "final_score": final_score,
        "ranking_version": ranking_version,
        "query_used": query_used,
        "days_since_publication": days_since_publication,
        "fetched_at": now_iso(),
    }

    supabase.table("paper_topic_results").upsert(
        data,
        on_conflict="paper_id,topic_id,bucket_type,ranking_version",
    ).execute()


async def upsert_llm_summary(
    paper_id: str,
    topic_id: str,
    friendly_title: Optional[str],
    headline: Optional[str],
    simplified_abstract: Optional[str],
    summary_status: str,
    llm_provider: Optional[str],
    model_name: Optional[str],
    prompt_version: Optional[str],
    generated_at,
) -> None:
    data = {
        "paper_id": paper_id,
        "topic_id": topic_id,
        "friendly_title": friendly_title,
        "headline": headline,
        "simplified_abstract": simplified_abstract,
        "summary_status": summary_status,
        "llm_provider": llm_provider,
        "model_name": model_name,
        "prompt_version": prompt_version or "prompt_v1",
        "generated_at": normalize_datetime(generated_at),
    }

    supabase.table("llm_summaries").upsert(
        data,
        on_conflict="paper_id,topic_id,prompt_version",
    ).execute()