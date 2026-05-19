"""
LLM Service for generating source-grounded academic summaries.

Designed for the current pipeline:
Semantic Scholar API -> filter/rank papers -> summarize selected abstracts -> store summaries

Supports:
- Groq API
- Ollama local models

Main design choices:
- Abstract-first summarization
- Chunking disabled by default
- Structured output: friendly_title, headline, summary
- Summary status tracking
- Prompt versioning
- Optional verification pass
"""

import os
import re
import httpx
import asyncio
import logging
from enum import Enum
from typing import Optional, List, Dict, Tuple

logger = logging.getLogger("uvicorn")


class APIProvider(str, Enum):
    """Supported LLM providers."""

    OLLAMA = "ollama"
    GROQ = "groq"


class SummaryStatus(str, Enum):
    """Possible summary outcomes."""

    GENERATED = "generated"
    SKIPPED_MISSING_ABSTRACT = "skipped_missing_abstract"
    SKIPPED_SHORT_ABSTRACT = "skipped_short_abstract"
    FAILED = "failed"
    VERIFICATION_FAILED = "verification_failed"


PROMPT_VERSION = "abstract_summary_v1"
MIN_ABSTRACT_WORDS = 70


SYSTEM_PROMPT = """You are an academic summarization assistant.

Your ONLY job is to summarize the provided source text.

Rules:
1. Use ONLY information explicitly stated in the source text.
2. NEVER add background knowledge, speculation, assumptions, or outside facts.
3. NEVER infer missing methods, datasets, results, conclusions, or significance.
4. Academic abstracts may be incomplete; do not fill in missing details.
5. If something is unclear, incomplete, or ambiguous, say so instead of guessing.
6. Use simple, accessible language for non-experts.
7. Preserve the meaning, nuance, and uncertainty of the original text.
8. Do not exaggerate the impact, novelty, or importance of the work.
9. Avoid sensational wording.
"""


USER_PROMPT_TEMPLATE = """Summarize this academic abstract for a non-expert audience.

Use ONLY information explicitly stated in the title and source text below.
Do not add outside knowledge.
Do not infer methods, findings, limitations, or conclusions unless they are clearly stated.
If results or conclusions are missing, summarize the stated goal, topic, or contribution instead.
Avoid repeating the same wording across sections.
Do not use markdown, bullet points, or extra sections.

{topic_line}{title_line}Source text:
\"\"\"
{text}
\"\"\"

Respond in EXACTLY this format and keep the labels:

FRIENDLY_TITLE: [A short, clear, plain-English title understandable to non-experts. Max 12 words. Avoid sensational wording.]
HEADLINE: [One sentence, max 30 words, describing the main contribution, finding, or purpose stated in the source.]
SUMMARY: [3-5 sentences, max 140 words, explaining the abstract in simple language. Include methods, findings, limitations, or conclusions only if clearly stated.]
"""


COMBINE_PROMPT_TEMPLATE = """Below are summaries of consecutive sections from a single document.
Combine them into one coherent source-grounded summary.

Use ONLY information present in the section summaries.
Do not add outside knowledge.
Do not infer missing details.
Avoid repeating the same wording across sections.
Do not use markdown, bullet points, or extra sections.

{topic_line}{title_line}Section summaries:
\"\"\"
{combined_summaries}
\"\"\"

Respond in EXACTLY this format and keep the labels:

FRIENDLY_TITLE: [A short, clear, plain-English title understandable to non-experts. Max 12 words.]
HEADLINE: [One sentence, max 30 words, describing the main contribution, finding, or purpose stated in the summaries.]
SUMMARY: [3-5 sentences, max 140 words, synthesizing the section summaries into one overview.]
"""


VERIFY_SYSTEM_PROMPT = """You are a fact-checking assistant.

Your job is to compare a generated summary against its source text.
Identify any claims in the summary that are not explicitly supported by the source.
Do not judge writing quality. Only check factual support.
"""


VERIFY_USER_PROMPT_TEMPLATE = """Compare the following summary against its source text.

List any claims in the summary that are NOT explicitly supported by the source.
If all claims are supported, respond with exactly: VERIFIED

Source text:
\"\"\"
{source}
\"\"\"

Summary:
\"\"\"
{summary}
\"\"\"

Unsupported claims, or VERIFIED:
"""


class LLMService:
    """
    Service for generating source-grounded summaries.

    Current intended use:
    - Summarize selected Semantic Scholar abstracts after filtering/ranking.
    - Do not summarize every fetched paper.
    - Do not chunk abstracts by default.

    Future use:
    - allow_chunking=True can be used for full-text papers or long documents.
    """

    def __init__(
        self,
        model_name: str = "llama-3.3-70b-versatile",
        provider: str = "groq",
        min_abstract_words: int = MIN_ABSTRACT_WORDS,
    ):
        self.model_name = model_name
        self.provider = APIProvider(provider.lower())
        self.min_abstract_words = min_abstract_words

        self.ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")

        self.verify_summaries = os.getenv(
            "TOPICAL_VERIFY_SUMMARIES", "0"
        ).lower() in ("1", "true", "yes")

        if self.provider == APIProvider.GROQ:
            self.api_key = os.getenv("GROQ_API_KEY")
            self.api_base_url = "https://api.groq.com/openai/v1"

            if not self.api_key:
                raise ValueError(
                    "GROQ_API_KEY environment variable not set. "
                    "Get a key from the Groq console."
                )
        else:
            self.api_key = None
            self.api_base_url = None

    def get_model_name(self) -> str:
        return self.model_name

    async def generate_summary(
        self,
        text: str,
        topic: Optional[str] = None,
        title: Optional[str] = None,
        chunk_size: Optional[int] = None,
        allow_chunking: bool = False,
    ) -> Dict[str, str]:
        """
        Generate a structured summary.

        For your current MVP, use:
            allow_chunking=False

        Args:
            text: Academic abstract or source text.
            topic: Optional topic/category name.
            title: Optional paper title.
            chunk_size: Max characters per chunk if chunking is enabled.
            allow_chunking: Whether to chunk long text.

        Returns:
            {
                "friendly_title": str,
                "headline": str,
                "summary": str,
                "summary_status": str,
                "provider": str,
                "model_name": str,
                "prompt_version": str,
            }
        """

        text = self._clean_text(text)

        is_valid, status = self._validate_abstract(text)
        if not is_valid:
            return self._empty_response(status)

        if chunk_size is None:
            chunk_size = 8000 if self.provider == APIProvider.GROQ else 3000

        try:
            if allow_chunking and len(text) > chunk_size:
                raw = await self._generate_summary_chunked(
                    text=text,
                    topic=topic,
                    chunk_size=chunk_size,
                    title=title,
                )
            else:
                raw = await self._summarize_with_retries(
                    text=text,
                    topic=topic,
                    title=title,
                )

            if self.verify_summaries:
                raw = await self._verify_and_fix(
                    source_text=text,
                    summary=raw,
                    topic=topic,
                    title=title,
                )

            parsed = self._parse_response(raw)
            parsed.update(
                {
                    "summary_status": SummaryStatus.GENERATED.value,
                    "provider": self.provider.value,
                    "model_name": self.model_name,
                    "prompt_version": PROMPT_VERSION,
                }
            )
            return parsed

        except Exception as e:
            logger.error(f"Summary generation failed: {e}")
            return self._empty_response(
                SummaryStatus.FAILED.value,
                error_message=str(e),
            )

    def _clean_text(self, text: Optional[str]) -> str:
        """Normalize whitespace from API abstracts."""
        if not text:
            return ""
        return " ".join(text.split())

    def _validate_abstract(self, text: str) -> Tuple[bool, str]:
        """
        Defensive validation.

        Your upstream pipeline already filters min_abstract_words=70,
        but this protects the service if reused elsewhere.
        """

        if not text:
            return False, SummaryStatus.SKIPPED_MISSING_ABSTRACT.value

        word_count = len(text.split())
        if word_count < self.min_abstract_words:
            return False, SummaryStatus.SKIPPED_SHORT_ABSTRACT.value

        return True, SummaryStatus.GENERATED.value

    def _empty_response(
        self,
        status: str,
        error_message: Optional[str] = None,
    ) -> Dict[str, str]:
        response = {
            "friendly_title": "",
            "headline": "",
            "summary": "",
            "summary_status": status,
            "provider": self.provider.value,
            "model_name": self.model_name,
            "prompt_version": PROMPT_VERSION,
        }

        if error_message:
            response["error_message"] = error_message

        return response

    @staticmethod
    def _parse_response(raw: str) -> Dict[str, str]:
        """
        Parse the structured LLM response.

        Expected format:
            FRIENDLY_TITLE: ...
            HEADLINE: ...
            SUMMARY: ...

        Unlike the old implementation, this keeps headline separate
        instead of merging it into summary.
        """

        friendly_title = ""
        headline = ""
        summary = ""

        ft_match = re.search(
            r"FRIENDLY_TITLE:\s*(.+?)(?=\nHEADLINE:|\Z)",
            raw,
            re.DOTALL,
        )
        hl_match = re.search(
            r"HEADLINE:\s*(.+?)(?=\nSUMMARY:|\Z)",
            raw,
            re.DOTALL,
        )
        sm_match = re.search(
            r"SUMMARY:\s*(.+)",
            raw,
            re.DOTALL,
        )

        if ft_match:
            friendly_title = ft_match.group(1).strip().strip("[]")
        if hl_match:
            headline = hl_match.group(1).strip().strip("[]")
        if sm_match:
            summary = sm_match.group(1).strip().strip("[]")

        if not friendly_title and not headline and not summary:
            summary = raw.strip()

        return {
            "friendly_title": friendly_title,
            "headline": headline,
            "summary": summary,
        }

    async def _summarize_single(
        self,
        text: str,
        topic: Optional[str] = None,
        title: Optional[str] = None,
    ) -> str:
        topic_line = f"Topic/category: {topic}\n\n" if topic else ""
        title_line = f"Original paper title: {title}\n\n" if title else ""

        user_prompt = USER_PROMPT_TEMPLATE.format(
            topic_line=topic_line,
            title_line=title_line,
            text=text,
        )

        if self.provider == APIProvider.OLLAMA:
            return await self._generate_with_ollama(user_prompt)
        return await self._generate_with_groq(user_prompt)

    async def _summarize_with_retries(
        self,
        text: str,
        topic: Optional[str] = None,
        title: Optional[str] = None,
        max_retries: int = 3,
    ) -> str:
        for attempt in range(max_retries):
            try:
                return await self._summarize_single(text, topic, title)

            except Exception as e:
                error_str = str(e).lower()
                is_rate_limit = "rate limit" in error_str or "429" in error_str

                if is_rate_limit and attempt < max_retries - 1:
                    wait_time = 2 * (attempt + 1)
                    logger.warning(
                        f"Rate limit hit. Retrying in {wait_time}s..."
                    )
                    await asyncio.sleep(wait_time)
                    continue

                raise

    def _chunk_text(
        self,
        text: str,
        chunk_size: int,
        overlap: int = 200,
    ) -> List[str]:
        """
        Split long text into chunks.

        This is mainly for future full-text/PDF summarization.
        For abstracts, allow_chunking should stay False.
        """

        chunks = []
        start = 0
        text_length = len(text)

        while start < text_length:
            end = min(start + chunk_size, text_length)

            if end < text_length:
                search_start = max(start + chunk_size - 500, start)

                for i in range(end - 1, search_start, -1):
                    if text[i] in ".!?\n":
                        end = i + 1
                        break

            chunk = text[start:end].strip()
            if chunk:
                chunks.append(chunk)

            if end >= text_length:
                break

            start = max(end - overlap, 0)

            if start >= text_length:
                break

        return chunks

    async def _generate_summary_chunked(
        self,
        text: str,
        topic: Optional[str] = None,
        chunk_size: int = 3000,
        title: Optional[str] = None,
    ) -> str:
        """
        Summarize long text by chunks, then combine.

        Not recommended for your current abstract MVP unless you later
        summarize full papers.
        """

        chunks = self._chunk_text(text, chunk_size)
        logger.info(f"Text chunked into {len(chunks)} parts")

        if not chunks:
            return "No content to summarize."

        chunk_summaries = []

        for i, chunk in enumerate(chunks):
            try:
                logger.info(
                    f"Processing chunk {i + 1}/{len(chunks)} "
                    f"({len(chunk)} chars)"
                )

                if i > 0 and self.provider == APIProvider.GROQ:
                    delay = 15.0
                    logger.info(f"Waiting {delay}s for Groq rate limits...")
                    await asyncio.sleep(delay)

                raw = await self._summarize_with_retries(
                    text=chunk,
                    topic=topic,
                    title=title,
                )
                parsed = self._parse_response(raw)

                chunk_summary = " ".join(
                    part
                    for part in [
                        parsed.get("headline", ""),
                        parsed.get("summary", ""),
                    ]
                    if part
                )

                chunk_summaries.append(chunk_summary)
                logger.info(f"Chunk {i + 1} completed")

            except Exception as e:
                logger.error(f"Chunk {i + 1} failed: {e}")
                chunk_summaries.append(
                    f"[Chunk {i + 1} summary unavailable.]"
                )

        combined_summaries = "\n\n".join(chunk_summaries)

        if len(chunks) == 1:
            return combined_summaries

        topic_line = f"Topic/category: {topic}\n\n" if topic else ""
        title_line = f"Original paper title: {title}\n\n" if title else ""

        combine_prompt = COMBINE_PROMPT_TEMPLATE.format(
            topic_line=topic_line,
            title_line=title_line,
            combined_summaries=combined_summaries,
        )

        if self.provider == APIProvider.OLLAMA:
            return await self._generate_with_ollama(combine_prompt)
        return await self._generate_with_groq(combine_prompt)

    async def _verify_and_fix(
        self,
        source_text: str,
        summary: str,
        topic: Optional[str] = None,
        title: Optional[str] = None,
    ) -> str:
        """
        Optional second-pass verification.

        Recommended OFF for MVP because it doubles LLM calls.
        Enable later for public/high-value summaries.
        """

        try:
            verify_prompt = VERIFY_USER_PROMPT_TEMPLATE.format(
                source=source_text[:6000],
                summary=summary,
            )

            if self.provider == APIProvider.OLLAMA:
                result = await self._generate_with_ollama(
                    verify_prompt,
                    system_prompt=VERIFY_SYSTEM_PROMPT,
                )
            else:
                result = await self._generate_with_groq(
                    verify_prompt,
                    system_prompt=VERIFY_SYSTEM_PROMPT,
                )

            if result.strip().upper() == "VERIFIED":
                logger.info("Summary verification passed")
                return summary

            logger.warning(f"Verification flagged unsupported claims: {result[:300]}")

            stricter_text = (
                "[IMPORTANT: A previous summary may have contained unsupported "
                "claims. Summarize again using ONLY explicit source information.]\n\n"
                f"{source_text}"
            )

            return await self._summarize_single(
                text=stricter_text,
                topic=topic,
                title=title,
            )

        except Exception as e:
            logger.warning(f"Verification failed; returning original summary: {e}")
            return summary

    async def _generate_with_ollama(
        self,
        user_prompt: str,
        system_prompt: str = SYSTEM_PROMPT,
    ) -> str:
        """Generate using local Ollama."""

        full_prompt = f"{system_prompt}\n\n{user_prompt}"

        async with httpx.AsyncClient(timeout=300.0) as client:
            try:
                response = await client.post(
                    f"{self.ollama_base_url}/api/generate",
                    json={
                        "model": self.model_name,
                        "prompt": full_prompt,
                        "stream": False,
                        "options": {
                            "temperature": 0.2,
                            "num_predict": 2000,
                        },
                    },
                )

                response.raise_for_status()
                result = response.json()

                response_text = result.get("response", "").strip()
                if not response_text:
                    raise Exception("Ollama returned an empty response.")

                return response_text

            except httpx.ConnectError:
                raise Exception(
                    f"Could not connect to Ollama at {self.ollama_base_url}. "
                    "Make sure Ollama is running."
                )

            except httpx.TimeoutException:
                raise Exception(
                    "Request to Ollama timed out after 300 seconds."
                )

            except httpx.HTTPStatusError as e:
                error_text = e.response.text if e.response else str(e)
                raise Exception(
                    f"Ollama API error "
                    f"(status {e.response.status_code}): {error_text}"
                )

    async def _generate_with_groq(
        self,
        user_prompt: str,
        system_prompt: str = SYSTEM_PROMPT,
    ) -> str:
        """Generate using Groq's OpenAI-compatible API."""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=120.0) as client:
            try:
                response = await client.post(
                    f"{self.api_base_url}/chat/completions",
                    headers=headers,
                    json={
                        "model": self.model_name,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "max_tokens": 2000,
                        "temperature": 0.2,
                    },
                )

                response.raise_for_status()
                result = response.json()

                return result["choices"][0]["message"]["content"].strip()

            except httpx.HTTPStatusError as e:
                error_text = e.response.text if e.response else str(e)

                if e.response is not None and e.response.status_code == 429:
                    raise Exception(f"Rate limit exceeded: {error_text}")

                status_code = e.response.status_code if e.response else "unknown"
                raise Exception(
                    f"Groq API error "
                    f"(status {status_code}): {error_text}"
                )

            except httpx.TimeoutException:
                raise Exception("Request to Groq timed out after 120 seconds.")