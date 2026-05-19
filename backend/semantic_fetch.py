import math
import os
import time
import requests
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

API_KEY = os.getenv("SEMANTIC_SCHOLAR_API_KEY")
BASE_URL_SEARCH = "https://api.semanticscholar.org/graph/v1/paper/search"

SEARCH_FIELDS = ",".join([
    "paperId",
    "title",
    "abstract",
    "year",
    "authors",
    "url",
    "venue",
    "citationCount",
    "influentialCitationCount",
    "publicationDate",
    "fieldsOfStudy",
])

HEADERS = {"x-api-key": API_KEY} if API_KEY else {}

MIN_INTERVAL = 1.2
LAST_REQUEST_TIME = 0.0


# -----------------------------
# API / utility helpers
# -----------------------------

def rate_limited_get(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 30,
    max_retries: int = 5,
) -> requests.Response:
    global LAST_REQUEST_TIME
    last_response = None

    for attempt in range(max_retries):
        now = time.perf_counter()
        elapsed = now - LAST_REQUEST_TIME

        if elapsed < MIN_INTERVAL:
            time.sleep(MIN_INTERVAL - elapsed)

        response = requests.get(url, params=params, headers=headers, timeout=timeout)
        LAST_REQUEST_TIME = time.perf_counter()
        last_response = response

        if response.status_code == 200:
            return response

        if response.status_code in (429, 500, 502, 503, 504):
            wait_time = max(2, 2 ** attempt)
            time.sleep(wait_time)
            continue

        return response

    return last_response


def abstract_word_count(text: Optional[str]) -> int:
    return len(text.strip().split()) if text else 0


def parse_publication_date(date_str: Optional[str]) -> Optional[datetime]:
    if not date_str:
        return None

    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            return datetime.strptime(date_str, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    return None


def days_since_publication(date_str: Optional[str]) -> Optional[int]:
    pub_date = parse_publication_date(date_str)

    if pub_date is None:
        return None

    return (datetime.now(timezone.utc) - pub_date).days


def min_max_normalize(values: List[float]) -> List[float]:
    if not values:
        return []

    vmin = min(values)
    vmax = max(values)

    if math.isclose(vmin, vmax):
        return [1.0 for _ in values]

    return [(v - vmin) / (vmax - vmin) for v in values]


# -----------------------------
# Fetch relevance-ranked papers
# -----------------------------

def search_relevance_ranked_papers(
    query: str,
    total_limit: int = 1000,
    fields_of_study: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Fetch relevance-ranked papers from Semantic Scholar /paper/search.
    The raw order matters because we use index order as a relevance proxy.
    """
    papers: List[Dict[str, Any]] = []
    offset = 0
    page_size = 100
    total_limit = min(total_limit, 1000)

    while len(papers) < total_limit:
        batch_size = min(page_size, total_limit - len(papers))

        params: Dict[str, Any] = {
            "query": query,
            "limit": batch_size,
            "offset": offset,
            "fields": SEARCH_FIELDS,
        }

        # Field of study filter is default to None. This filter should be apply for broad topics. 
        if fields_of_study:
            params["fieldsOfStudy"] = fields_of_study

        response = rate_limited_get(
            BASE_URL_SEARCH,
            params=params,
            headers=HEADERS,
            timeout=30,
        )

        if response.status_code != 200:
            raise RuntimeError(
                f"Semantic Scholar search failed: "
                f"{response.status_code} {response.text[:300]}"
            )

        if "application/json" not in response.headers.get("Content-Type", "").lower():
            raise RuntimeError(f"Expected JSON response, got: {response.text[:300]}")

        payload = response.json()
        batch = payload.get("data", [])

        if not batch:
            break

        papers.extend(batch)
        offset += len(batch)

        if len(batch) < batch_size:
            break

    return papers


# -----------------------------
# Shared validation
# -----------------------------

def paper_is_valid_for_bucket(
    paper: Dict[str, Any],
    min_days_old: int,
    max_days_old: int,
    min_abstract_words: int = 70,
    require_fields_of_study: bool = True,
) -> bool:
    """
    Shared quality + age-window filter for both emerging and established papers.
    Field of study is default to True. 
    """
    if not paper.get("paperId"):
        return False

    if not paper.get("title"):
        return False

    if not paper.get("abstract"):
        return False

    if abstract_word_count(paper["abstract"]) <= min_abstract_words:
        return False

    if paper.get("year") is None:
        return False

    if not paper.get("authors"):
        return False

    if not paper.get("url"):
        return False

    if paper.get("citationCount") is None:
        return False

    if paper.get("influentialCitationCount") is None:
        paper["influentialCitationCount"] = 0

    if not paper.get("publicationDate"):
        return False

    days_old = days_since_publication(paper["publicationDate"])

    if days_old is None:
        return False

    if days_old < min_days_old or days_old > max_days_old:
        return False

    if require_fields_of_study and not paper.get("fieldsOfStudy"):
        return False

    return True


def collect_valid_papers_for_bucket(
    raw_papers: List[Dict[str, Any]],
    target_valid: int,
    min_days_old: int,
    max_days_old: int,
    min_abstract_words: int = 70,
    require_fields_of_study: bool = False,
) -> List[Dict[str, Any]]:
    valid_papers: List[Dict[str, Any]] = []
    seen_paper_ids: set[str] = set()

    for paper in raw_papers:
        paper_id = paper.get("paperId")

        if paper_id and paper_id in seen_paper_ids:
            continue

        if paper_id:
            seen_paper_ids.add(paper_id)

        if paper_is_valid_for_bucket(
            paper=paper,
            min_days_old=min_days_old,
            max_days_old=max_days_old,
            min_abstract_words=min_abstract_words,
            require_fields_of_study=require_fields_of_study,
        ):
            valid_papers.append(paper)

        if len(valid_papers) >= target_valid:
            break

    return valid_papers


# -----------------------------
# Scoring
# -----------------------------

def score_emerging_papers(valid_papers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Emerging score:
    - relevance = (total_valid_paper - api_idx) / total_valid_paper)
    - citation velocity = ln(1+citation_count) / sqrt(day_since_publication + 30) 
    - influential citation velocity matters = ln(1+influencial_citation_count) / sqrt(day_since_publication + 30) 

    score = 0.50 * relevance
          + 0.35 * citation_velocity
          + 0.15 * influential_citation_velocity
    """
    if not valid_papers:
        return []

    n = len(valid_papers)

    relevance_raw: List[float] = []
    citation_velocity_raw: List[float] = []
    influential_velocity_raw: List[float] = []

    for idx, paper in enumerate(valid_papers):
        relevance_raw.append((n - idx) / n)

        days_old = days_since_publication(paper.get("publicationDate")) or 99999
        citation_count = paper.get("citationCount", 0) or 0
        influential_count = paper.get("influentialCitationCount", 0) or 0

        age_factor = math.sqrt(days_old + 30)

        citation_velocity_raw.append(math.log1p(citation_count) / age_factor)
        influential_velocity_raw.append(math.log1p(influential_count) / age_factor)

    relevance_norm = min_max_normalize(relevance_raw)
    citation_velocity_norm = min_max_normalize(citation_velocity_raw)
    influential_velocity_norm = min_max_normalize(influential_velocity_raw)

    scored: List[Dict[str, Any]] = []

    for i, paper in enumerate(valid_papers):
        final_score = (
            0.50 * relevance_norm[i]
            + 0.35 * citation_velocity_norm[i]
            + 0.15 * influential_velocity_norm[i]
        )

        enriched = dict(paper)
        enriched["bucket"] = "emerging"
        enriched["semanticRank"] = i + 1
        enriched["daysSincePublication"] = days_since_publication(paper.get("publicationDate"))
        enriched["relevanceScore"] = round(relevance_norm[i], 6)
        enriched["citationVelocityScore"] = round(citation_velocity_norm[i], 6)
        enriched["influentialCitationVelocityScore"] = round(influential_velocity_norm[i], 6)
        enriched["shortlistScore"] = round(final_score, 6)

        scored.append(enriched)

    scored.sort(key=lambda p: p["shortlistScore"], reverse=True)
    return scored


def score_established_papers(valid_papers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Established score:
    - relevance = (total_valid_paper - api_idx) / total_valid_paper)
    - citation impact = ln(1+citation_count)
    - influential citation impact = ln(1+influencial_citation_count)

    score = 0.50 * relevance
          + 0.35 * citation_impact
          + 0.15 * influential_citation_impact
    """
    if not valid_papers:
        return []

    n = len(valid_papers)

    relevance_raw: List[float] = []
    citation_impact_raw: List[float] = []
    influential_impact_raw: List[float] = []

    for idx, paper in enumerate(valid_papers):
        relevance_raw.append((n - idx) / n)

        citation_count = paper.get("citationCount", 0) or 0
        influential_count = paper.get("influentialCitationCount", 0) or 0

        citation_impact_raw.append(math.log1p(citation_count))
        influential_impact_raw.append(math.log1p(influential_count))

    relevance_norm = min_max_normalize(relevance_raw)
    citation_impact_norm = min_max_normalize(citation_impact_raw)
    influential_impact_norm = min_max_normalize(influential_impact_raw)

    scored: List[Dict[str, Any]] = []

    for i, paper in enumerate(valid_papers):
        final_score = (
            0.50 * relevance_norm[i]
            + 0.35 * citation_impact_norm[i]
            + 0.15 * influential_impact_norm[i]
        )

        enriched = dict(paper)
        enriched["bucket"] = "established"
        enriched["semanticRank"] = i + 1
        enriched["daysSincePublication"] = days_since_publication(paper.get("publicationDate"))
        enriched["relevanceScore"] = round(relevance_norm[i], 6)
        enriched["citationImpactScore"] = round(citation_impact_norm[i], 6)
        enriched["influentialCitationImpactScore"] = round(influential_impact_norm[i], 6)
        enriched["shortlistScore"] = round(final_score, 6)

        scored.append(enriched)

    scored.sort(key=lambda p: p["shortlistScore"], reverse=True)
    return scored


# -----------------------------
# Main reusable bucket function
# -----------------------------

def get_top_papers_for_bucket(
    query: str,
    bucket: str,
    min_days_old: int,
    max_days_old: int,
    top_k: int = 30,
    target_valid: int = 100,
    fetch_limit: int = 1000,
    min_abstract_words: int = 70,
    fields_of_study: Optional[str] = None,
    require_fields_of_study: bool = True,
) -> List[Dict[str, Any]]:
    """
    Main reusable function for both emerging and established papers.
    """
    if bucket not in {"emerging", "established"}:
        raise ValueError("bucket must be either 'emerging' or 'established'")

    raw_papers = search_relevance_ranked_papers(
        query=query,
        total_limit=fetch_limit,
        fields_of_study=fields_of_study,
    )

    valid_papers = collect_valid_papers_for_bucket(
        raw_papers=raw_papers,
        target_valid=target_valid,
        min_days_old=min_days_old,
        max_days_old=max_days_old,
        min_abstract_words=min_abstract_words,
        require_fields_of_study=require_fields_of_study,
    )

    if bucket == "emerging":
        scored = score_emerging_papers(valid_papers)
    else:
        scored = score_established_papers(valid_papers)

    return scored[:top_k]


def get_topic_results(
    query: str,
    emerging_days: Tuple[int, int],
    established_days: Tuple[int, int],
    top_k: int = 30,
    target_valid: int = 100,
    fetch_limit: int = 1000,
    min_abstract_words: int = 70,
    fields_of_study: Optional[str] = None,
    require_fields_of_study: bool = True,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Returns both buckets for one topic.
    """
    emerging_min_days, emerging_max_days = emerging_days
    established_min_days, established_max_days = established_days

    emerging = get_top_papers_for_bucket(
        query=query,
        bucket="emerging",
        min_days_old=emerging_min_days,
        max_days_old=emerging_max_days,
        top_k=top_k,
        target_valid=target_valid,
        fetch_limit=fetch_limit,
        min_abstract_words=min_abstract_words,
        fields_of_study=fields_of_study,
        require_fields_of_study=require_fields_of_study,
    )

    established = get_top_papers_for_bucket(
        query=query,
        bucket="established",
        min_days_old=established_min_days,
        max_days_old=established_max_days,
        top_k=top_k,
        target_valid=target_valid,
        fetch_limit=fetch_limit,
        min_abstract_words=min_abstract_words,
        fields_of_study=fields_of_study,
        require_fields_of_study=require_fields_of_study,
    )

    return {
        "emerging": emerging,
        "established": established,
    }


# -----------------------------
# Output shaping
# -----------------------------

def slim_paper(paper: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "paperId": paper.get("paperId"),
        "bucket": paper.get("bucket"),
        "title": paper.get("title"),
        "abstract": paper.get("abstract"),
        "publicationDate": paper.get("publicationDate"),
        "daysSincePublication": paper.get("daysSincePublication"),
        "authors": [a.get("name") for a in paper.get("authors", []) if a.get("name")],
        "venue": paper.get("venue"),
        "fieldsOfStudy": paper.get("fieldsOfStudy"),
        "citationCount": paper.get("citationCount"),
        "influentialCitationCount": paper.get("influentialCitationCount"),
        "relevanceScore": paper.get("relevanceScore"),
        "citationVelocityScore": paper.get("citationVelocityScore"),
        "influentialCitationVelocityScore": paper.get("influentialCitationVelocityScore"),
        "citationImpactScore": paper.get("citationImpactScore"),
        "influentialCitationImpactScore": paper.get("influentialCitationImpactScore"),
        "shortlistScore": paper.get("shortlistScore"),
        "url": paper.get("url"),
    }


def get_all_topic_results(topic_configs: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
    all_results = {}

    for topic_name, raw_config in topic_configs.items():
        config = expand_topic_config(raw_config)

        results = get_topic_results(
            query=config["query"],
            emerging_days=config["emerging_days"],
            established_days=config["established_days"],
            top_k=config.get("top_k", 30),
            target_valid=config.get("target_valid", 100),
            fetch_limit=config.get("fetch_limit", 1000),
            min_abstract_words=config.get("min_abstract_words", 70),
            fields_of_study=config.get("fields_of_study"),
            require_fields_of_study=config.get("require_fields_of_study", True),
        )

        all_results[topic_name] = {
            "emerging": [slim_paper(p) for p in results["emerging"]],
            "established": [slim_paper(p) for p in results["established"]],
        }

    return all_results


# -----------------------------
# Example topic configs
# -----------------------------

SPEED_WINDOWS = {
    "very_fast": {
        "emerging_days": (30, 365),
        "established_days": (366, 1460),
    },
    "fast": {
        "emerging_days": (90, 730),
        "established_days": (731, 2555),
    },
    "medium": {
        "emerging_days": (180, 1460),
        "established_days": (1461, 4380),
    },
    "slow": {
        "emerging_days": (365, 1825),
        "established_days": (1826, 5475),
    },
    "very_slow": {
        "emerging_days": (730, 2555),
        "established_days": (2556, 5475),
    },
}


TOPIC_CONFIGS = {

    "retrieval_augmented_generation": {
        "query": "retrieval augmented generation",
        "speed": "very_fast",
        "fields_of_study": None,
        "require_fields_of_study": True,
    },

    "robot_learning": {
        "query": "robot learning",
        "speed": "fast",
        "fields_of_study": None,
        "require_fields_of_study": True,
    },

    "cancer_immunotherapy": {
        "query": "cancer immunotherapy",
        "speed": "medium",
        "fields_of_study": None,
        "require_fields_of_study": True,
    },
    "optimization_theory": {
        "query": "optimization theory",
        "speed": "very_slow",
        "fields_of_study": None,
        "require_fields_of_study": True,
    },

    "computational_neuroscience": {
        "query": "computational neuroscience",
        "speed": "slow",
        "fields_of_study": None,
        "require_fields_of_study": True,
    },


}

def expand_topic_config(config):
    speed = config["speed"]
    windows = SPEED_WINDOWS[speed]

    return {
        **config,
        "emerging_days": windows["emerging_days"],
        "established_days": windows["established_days"],
    }

def main():
    results = get_all_topic_results(TOPIC_CONFIGS)

    for topic_name, topic_results in results.items():
        print("\n" + "=" * 80)
        print(topic_name)
        print("=" * 80)

        print("\nEmerging:")
        for i, paper in enumerate(topic_results["emerging"], 1):
            print(f"{i}. {paper['title']} | score={paper['shortlistScore']}")

        print("\nEstablished:")
        for i, paper in enumerate(topic_results["established"], 1):
            print(f"{i}. {paper['title']} | score={paper['shortlistScore']}")

    return results


if __name__ == "__main__":
    main()