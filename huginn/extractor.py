"""
Huginn Extractor — Structured data extraction with a language model.

The /v1/extract endpoint engine. Uses LLM providers to extract structured data
from web pages based on:
- A JSON schema (user-defined)
- A predefined template (product, article, job, etc.)
- A free-form prompt

Key improvements over v0:
1. JSON repair: a wrapped answer, or one with a trailing comma, is still read
2. Template system: 10 schemas with field guides
3. Schema-guided retry: each retry gets better context about what failed
4. Field-level validation reporting: know exactly which fields failed
"""

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple, Type, Union

import httpx
from pydantic import BaseModel, ValidationError

from .browser import BrowserManager
from .errors import HuginnValueError
from .llm import ask_model, fenced
from .models import ErrorCode, OutputFormat, ScrapeData
from .scraper import Scraper
from .utils import UnreadablePageError, require_page
from .web_address import own_words, shown

logger = logging.getLogger(__name__)


_JSON_TYPES: Dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
    "null": type(None),
}

# Where JSON can begin. A bracket in a sentence, such as "[see below]", is none.
_JSON_START = re.compile(
    r'\{\s*(?:["}]|//|\Z)|\[\s*(?:["\[{\]]|//|(?:true|false|null)\b|-?[\d.]+(?:[eE][+-]?\d+)?\s*(?:,|\]|\Z)|\Z)'
)
# What fits when the schema names no type. A list of numbers is a citation then.
_NO_TYPE = {"type": ["object", "array"], "items": {"type": ["object", "string"]}}

_JSON_SYSTEM = (
    "You are a precise data extraction engine. You extract structured data "
    "from web pages and return it as valid JSON. Never add markdown formatting, "
    "never wrap in ```json blocks. Raw JSON output only."
)
_TEXT_SYSTEM = "You are a precise data extraction engine. You answer from the given web pages only, in plain text."


def _types(schema: Dict[str, Any]) -> List[str]:
    """The types a schema allows. Empty when it names none."""
    types = schema.get("type") or (["object"] if schema.get("properties") else [])
    return [types] if isinstance(types, str) else types


def fits_type(value: Any, schema: Dict[str, Any]) -> bool:
    """Whether a value has a type that the schema allows. What is inside it is not looked at."""
    known = tuple(_JSON_TYPES[t] for t in _types(schema) if t in _JSON_TYPES)
    # True is an int in Python, and no number in JSON.
    return not known or (isinstance(value, known) and (not isinstance(value, bool) or bool in known))


def _whole_values(text: str) -> List[Any]:
    """Each JSON object and list in a text, in order. Raises JSONDecodeError when one of them is not whole."""
    decoder = json.JSONDecoder(strict=False)  # Models leave line breaks inside strings.
    values, end = [], 0
    while start := _JSON_START.search(text, end):
        value, end = decoder.raw_decode(text, start.start())
        values.append(value)
    return values


def _is_empty(value: Any) -> bool:
    if isinstance(value, (dict, list)):
        return all(_is_empty(inner) for inner in (value.values() if isinstance(value, dict) else value))
    return value in (None, "")


def _fault(data: Any, schema: Dict[str, Any]) -> Optional[str]:
    """Why an answer is of no use at all. None when it holds something of what the schema asks for."""
    if not fits_type(data, schema):
        return f"The model gave {'a list' if isinstance(data, list) else 'an object'} and not what the schema asks for"
    if isinstance(data, dict):
        if any(data.get(name) is not None for name in schema.get("required", [])):
            return None  # An empty list is an answer too, where the field has to be there.
        names = schema.get("properties") or data
        data = [value for name, value in data.items() if name in names]
    elif isinstance(data, list) and data and isinstance(schema.get("items"), dict):
        if not all(fits_type(item, schema["items"]) for item in data):
            return "The model gave a list of other things than the schema asks for"
        faults = [_fault(item, schema["items"]) for item in data]
        return None if None in faults else faults[0]
    return "The model found nothing of what was asked for" if _is_empty(data) else None


class ExtractionResult:
    """Result of a structured extraction attempt."""

    def __init__(
        self,
        data: Dict[str, Any],
        confidence: float,
        attempts: int,
        validation_errors: Optional[List[str]] = None,
        error: Optional[str] = None,
    ):
        self.data = data
        self.confidence = confidence
        self.attempts = attempts
        self.validation_errors = validation_errors or []
        # Set only when no attempt produced any output (every LLM call raised).
        self.error = error


class Extractor:
    """Extract structured data from web pages with a language model."""

    def __init__(
        self,
        browser: BrowserManager,
        llm_provider: str = "openai",
        llm_model: Optional[str] = None,
        max_retries: int = 3,
        mental_model: bool = True,
        http_client: Optional[httpx.AsyncClient] = None,
    ):
        self.browser = browser
        self.scraper = Scraper(browser)
        self.llm_provider = llm_provider
        self.llm_model = llm_model
        self.max_retries = max_retries
        self.mental_model = mental_model
        self._http_client = http_client

    async def read_page(self, url: str) -> Union[ScrapeData, UnreadablePageError]:
        """A page with text, or why there is none."""
        try:
            page = await self.scraper.scrape(url=url, formats=[OutputFormat.MARKDOWN])
            require_page(page)
        except UnreadablePageError as problem:
            return problem
        except Exception as exc:
            logger.error("Failed to scrape %s: %s", shown(url), own_words(exc))
            return UnreadablePageError.because(exc, url)
        return page if page.markdown else UnreadablePageError("page returned no content", ErrorCode.EMPTY_CONTENT)

    async def extract(
        self,
        urls: List[str],
        prompt: Optional[str] = None,
        schema: Optional[Dict[str, Any]] = None,
        system_prompt: Optional[str] = None,
        output_format: str = "json",
        template: Optional[Any] = None,
        include_raw: bool = False,
        examples: Optional[List[Dict[str, Any]]] = None,
        pydantic_model: Optional[Type[BaseModel]] = None,
        pages: Optional[Sequence[Union[ScrapeData, UnreadablePageError]]] = None,
    ) -> Dict[str, Any]:
        """
        Extract structured data from one or more URLs.

        Args:
            urls: URLs to scrape and extract from
            prompt: Free-form extraction instruction
            schema: JSON schema dict for structured output
            system_prompt: Override system prompt for LLM
            output_format: "text" without a schema gives {"text": the answer}.
                Everything else gives a JSON object
            template: Optional ExtractTemplate for predefined schemas
            include_raw: Whether to include raw LLM response in output
            examples: Optional list of example extraction results to guide the LLM
            pages: What read_page() gave for each of the URLs, when they were read before

        Returns:
            Dict with "data", "confidence", "attempts", "sources", "success",
            and optionally "validation_errors", "raw_response", and "error"
            (set when nothing was scraped or no attempt gave a usable answer).
            A source that could not be read has an "error", and one that was cut
            to fit the model has "truncated".
        """
        all_texts: List[str] = []
        page_metadata: List[Dict] = []
        scrape_errors: Dict[str, str] = {}

        if pages is None:
            pages = await asyncio.gather(*(self.read_page(url) for url in urls))

        for url, page in zip(urls, pages):
            if isinstance(page, UnreadablePageError):
                scrape_errors[url] = str(page)
                continue
            all_texts.append(page.markdown)
            page_metadata.append({
                "url": url,
                "title": page.metadata.get("title", "") if page.metadata else "",
                "length": len(page.markdown),
            })

        if not all_texts:
            return {
                "error": "No content could be extracted from any URL",
                "success": False,
                "sources": [{"url": u, "error": scrape_errors[u]} for u in urls],
            }

        # Concatenate with page markers
        combined_text = self._concatenate_pages(all_texts, page_metadata, template)

        # Determine effective schema/system prompt from template if provided
        effective_schema, effective_system, fields_guide = self._resolve_template(
            template, schema, system_prompt
        )

        # Build extraction prompt
        extraction_prompt = self._build_prompt(
            combined_text, prompt, effective_schema, output_format, fields_guide, examples=examples
        )

        # Extract with guaranteed JSON + retry
        result = await self._extract_with_llm(
            extraction_prompt,
            effective_schema,
            effective_system,
            as_text=output_format == "text",
            pydantic_model=pydantic_model,
        )

        response: Dict[str, Any] = {
            "data": result.data,
            "confidence": result.confidence,
            "attempts": result.attempts,
            "sources": page_metadata + [{"url": u, "error": scrape_errors[u]} for u in urls if u in scrape_errors],
            "success": result.confidence >= 0.3,
        }
        if result.validation_errors:
            response["validation_errors"] = result.validation_errors
        if result.error:
            response["error"] = result.error
        if include_raw and hasattr(result, "_raw_response"):
            response["raw_response"] = getattr(result, "_raw_response")

        return response

    def _concatenate_pages(
        self,
        texts: List[str],
        metadata: List[Dict],
        template: Optional[Any],
    ) -> str:
        """The page texts between markers, each cut to the limits of the template."""
        max_chars = 50_000
        if template and hasattr(template, "max_page_chars"):
            max_chars = getattr(template, "max_page_chars")

        parts: List[str] = []
        left = 120_000  # Hard cap across all pages

        for text, meta in zip(texts, metadata):
            head = f"Title: {meta['title']}\nURL: {meta['url']}\n\n"
            page_text = text[: max(min(max_chars, left - len(head)), 0)]
            if len(page_text) < len(text):
                meta["truncated"] = True
            if page_text:
                parts.append(head + page_text)
                left -= len(parts[-1])

        return fenced(*parts)

    def _resolve_template(
        self,
        template: Optional[Any],
        schema: Optional[Dict[str, Any]],
        system_prompt: Optional[str],
    ) -> Tuple[Optional[Dict], Optional[str], Optional[Dict[str, str]]]:
        """Resolve template-provided schema/system prompt vs user overrides."""
        if template is None:
            return schema, system_prompt, None

        # Template attributes ( ExtractTemplate or duck-typed)
        t_schema = getattr(template, "schema", None)
        t_system = getattr(template, "system_prompt", None)
        t_guide = getattr(template, "fields_guide", None)

        # User overrides take priority
        effective_schema = schema or t_schema
        effective_system = system_prompt or t_system
        return effective_schema, effective_system, t_guide

    def _build_prompt(
        self,
        text: str,
        prompt: Optional[str],
        schema: Optional[Dict[str, Any]],
        output_format: str,
        fields_guide: Optional[Dict[str, str]] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """Build the LLM extraction prompt with schema and field guides."""
        parts: List[str] = []

        # Task description
        if prompt:
            parts.append(f"Extract the following information from web page content:\n\nTask: {prompt}\n")
        else:
            parts.append("Extract all relevant structured information from the following web page content.\n")

        # Schema block
        if schema:
            parts.append(f"\n📋 OUTPUT SCHEMA (return valid JSON matching this exactly):\n```json\n{json.dumps(schema, indent=2)}\n```\n")

        # Field guides: LLM performance improves when given hints about where to find data
        if fields_guide:
            parts.append("\n🔍 FIELD GUIDES (where to find each piece of data on the page):\n")
            for field, guide in fields_guide.items():
                parts.append(f"  • {field}: {guide}\n")

        # Examples: show the LLM what correct output looks like
        if examples:
            parts.append("\n📋 EXAMPLES (output must have this form):\n")
            for i, ex in enumerate(examples[:3]):  # Cap at 3 examples to avoid bloat
                parts.append(f"\nExample {i + 1}:\n```json\n{json.dumps(ex, indent=2)}\n```\n")

        # Constraints based on output format
        parts.append("\n⚠️ RULES:\n")
        if output_format == "text" and not schema:
            parts.append("  1. Return your extraction as plain text.\n")
            parts.append("  2. Do NOT use JSON formatting.\n")
            parts.append("  3. Do NOT invent data that is not on the page.\n")
        elif output_format == "json" or schema:
            kind = "a JSON array" if schema and schema.get("type") == "array" else "a JSON object"
            parts.append(f"  1. Return ONLY {kind}. No markdown code blocks, no commentary.\n")
            parts.append("  2. If a field is not found on the page, use null (not empty string).\n")
            parts.append("  3. For arrays, return [] if no items found.\n")
            parts.append("  4. Do NOT invent data that is not on the page.\n")
            if schema and "required" in schema:
                parts.append(f"  5. Required fields: {', '.join(schema['required'])}\n")
        else:
            parts.append("  1. Return your extraction as a JSON object.\n")
            parts.append("  2. Do NOT invent data that is not on the page.\n")

        parts.append(f"\n{text}\n")

        return "".join(parts)

    async def extract_from_prompt(self, prompt: str, schema: Dict[str, Any], system_prompt: str) -> ExtractionResult:
        """The JSON answer to a prompt that already holds everything the model needs."""
        return await self._extract_with_llm(prompt, schema, system_prompt)

    async def answer(self, prompt: str) -> str:
        """The plain text answer to a prompt. Raises when the model gives none."""
        return (await self._call_llm(prompt, None, _TEXT_SYSTEM, force_json=False))[1].strip()

    async def _extract_with_llm(
        self,
        prompt: str,
        schema: Optional[Dict[str, Any]],
        system_prompt: Optional[str],
        as_text: bool = False,
        pydantic_model: Optional[Type[BaseModel]] = None,
    ) -> ExtractionResult:
        """Ask the model until an answer fits, and return the best one."""

        beliefs: Dict[str, Any] = {}
        best_data: Dict[str, Any] = {}
        best_confidence = 0.0
        best_errors: List[str] = []
        last_raw_response = ""
        last_error: Optional[str] = None
        any_answer = False
        as_text = as_text and not schema and pydantic_model is None
        sys_msg = system_prompt or (_TEXT_SYSTEM if as_text else _JSON_SYSTEM)
        wanted = pydantic_model.model_json_schema() if pydantic_model else schema
        # No retries still means one question.
        attempts = max(self.max_retries, 1)

        for attempt in range(1, attempts + 1):
            try:
                # Build context from previous failures
                belief_context = ""
                if self.mental_model and beliefs:
                    belief_context = "\n\n📚 PREVIOUS ATTEMPTS:\n"
                    for key, value in beliefs.items():
                        if not key.startswith("attempt_"):
                            belief_context += f"  • {key}: {value}\n"
                    if best_errors:
                        belief_context += f"\n  Previous validation errors: {', '.join(best_errors[:3])}\n"
                    belief_context += "\nUse this context to improve your extraction.\n"

                full_prompt = prompt + belief_context
                if attempt > 1:
                    full_prompt += (
                        f"\n\n⚠️ ATTEMPT {attempt}/{attempts}: "
                        f"The previous response had issues. Focus on fixing: "
                        f"{', '.join(best_errors[:3]) or last_error or 'JSON validity'}\n"
                    )

                result_data, raw_response = await self._call_llm(
                    full_prompt, wanted, sys_msg, force_json=not as_text
                )
                last_raw_response = raw_response
                any_answer = True

                # Validate
                if pydantic_model is not None:
                    validated = self._validate_with_pydantic(result_data, pydantic_model)
                    confidence = validated["confidence"]
                    errors = validated.get("validation_errors", [])
                    result_data = validated["data"]
                elif schema:
                    validated = self._validate_schema(result_data, schema)
                    confidence = validated["confidence"]
                    errors = validated.get("validation_errors", [])
                    result_data = validated["data"]
                else:
                    confidence = 0.8
                    errors = []

                # Update beliefs
                if self.mental_model:
                    self._update_beliefs(beliefs, result_data, attempt, confidence, errors)

                # Track best
                if confidence > best_confidence or not best_data:
                    best_data = result_data
                    best_confidence = confidence
                    best_errors = errors

                # Success threshold
                if confidence >= 0.75 and not errors:
                    result = ExtractionResult(result_data, confidence, attempt, errors)
                    result._raw_response = raw_response  # type: ignore
                    return result

                # Early exit if we hit max confidence with minor errors
                if confidence >= 0.85:
                    result = ExtractionResult(result_data, confidence, attempt, errors)
                    result._raw_response = raw_response  # type: ignore
                    return result

            except Exception as e:
                last_error = own_words(e)
                logger.warning("Extraction attempt %d failed: %s", attempt, last_error)
                if self.mental_model:
                    beliefs[f"attempt_{attempt}_error"] = last_error[:200]

        # Return best result even if below threshold. If no attempt got an
        # answer at all, carry the last exception so callers can report *why*
        # instead of a bare "failed" that only the server log explains.
        error = None
        if not any_answer:
            error = f"All {attempts} extraction attempts failed. Last error: {last_error}"
        result = ExtractionResult(
            best_data if any_answer else {"error": "All extraction attempts failed"},
            best_confidence,
            attempts,
            best_errors,
            error=error,
        )
        result._raw_response = last_raw_response  # type: ignore
        return result

    async def _call_llm(
        self,
        prompt: str,
        schema: Optional[Dict[str, Any]],
        system_prompt: Optional[str],
        force_json: bool = True,
    ) -> Tuple[Any, str]:
        """Call the configured LLM provider. Returns (parsed_data, raw_response)."""
        raw = await ask_model(
            prompt,
            system=system_prompt or _JSON_SYSTEM,
            provider=self.llm_provider,
            model=self.llm_model,
            as_json=force_json and {*_types(schema or {})} - {"null"} != {"array"},  # JSON mode of the providers gives objects only.
            client=self._http_client,
        )
        return (self._parse_json_response(raw, schema) if force_json else {"text": raw.strip()}), raw

    def _parse_json_response(self, content: str, schema: Optional[Dict[str, Any]] = None) -> Any:
        """The JSON in an answer that fits the schema, also with words around it or small errors.

        Raises HuginnValueError when none fits, and when any JSON in it was cut off:
        what stands before that is an example or a citation as often as an answer.
        """
        text = self._strip_markdown(content)
        for candidate in (text, self._repair_json(text)):
            try:
                values = _whole_values(candidate)
                break
            except json.JSONDecodeError:
                continue
        else:
            values = []
        if not values:
            raise HuginnValueError("The model's answer held no complete JSON")
        return self._best_fit(values, schema or {})

    def _best_fit(self, values: List[Any], schema: Dict[str, Any]) -> Any:
        """The last value without any error, or else the last one that is of some use."""
        if not _types(schema):
            schema = {**_NO_TYPE, **schema}
        useful = [value for value in values if not _fault(value, schema)]
        if not useful:
            raise HuginnValueError(_fault(values[-1], schema))
        sound = [value for value in useful if "validation_errors" not in self._validate_schema(value, schema)]
        return (sound or useful)[-1]

    @staticmethod
    def _strip_markdown(content: str) -> str:
        """Remove markdown code block wrappers."""
        return re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())

    @staticmethod
    def _repair_json(content: str) -> str:
        """Take out comments on lines of their own and commas before a closing bracket."""
        content = re.sub(r"^\s*//.*$", "", content, flags=re.MULTILINE)
        return re.sub(r",\s*([}\]])", r"\1", content)

    def _validate_schema(
        self,
        data: Any,
        schema: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Validate extracted data against JSON schema with detailed error reporting.

        Returns dict with "data", "confidence", and optional "validation_errors".
        """
        errors: List[str] = []
        self._check_value(data, schema, "", errors)
        if not isinstance(data, dict):
            return self._judged(data, 0.9 - min(len(errors) * 0.12, 0.5), errors)

        properties = schema.get("properties", {})
        required = schema.get("required", [])
        filled = {name for name, value in data.items() if value not in (None, "", [], {})}
        given = sum(1 for name in required if data.get(name) is not None)
        optional = properties.keys() - set(required)
        req_ratio = given / len(required) if required else 1.0
        opt_ratio = len(filled & optional) / max(len(optional), 1)
        return self._judged(data, req_ratio * 0.75 + opt_ratio * 0.15 - min(len(errors) * 0.12, 0.5), errors)

    @staticmethod
    def _judged(data: Any, confidence: float, errors: List[str]) -> Dict[str, Any]:
        result: Dict[str, Any] = {"data": data, "confidence": min(max(confidence, 0.0), 1.0)}
        if errors:
            result["validation_errors"] = errors
        return result

    def _check_value(self, value: Any, schema: Dict[str, Any], path: str, errors: List[str]) -> None:
        """Add to *errors* where a value and the values inside it do not fit the schema."""
        if value is None and path:
            return  # Said once, as a missing field, when it is required.
        if not fits_type(value, schema):
            errors.append(f"Field '{path}' has type {type(value).__name__}, expected {' or '.join(_types(schema))}")
            return
        if isinstance(value, dict):
            prefix = f"{path}." if path else ""
            for name in schema.get("required", []):
                if value.get(name) is None:
                    errors.append(f"Missing required field: '{prefix}{name}'")
            for name, inner in schema.get("properties", {}).items():
                if name in value and isinstance(inner, dict):  # It can be true too, for anything.
                    self._check_value(value[name], inner, prefix + name, errors)
        elif isinstance(value, list) and isinstance(schema.get("items"), dict):
            for index, item in enumerate(value):
                self._check_value(item, schema["items"], f"{path}[{index}]", errors)

    def _validate_with_pydantic(
        self,
        data: Any,
        model: Type[BaseModel],
    ) -> Dict[str, Any]:
        """Validate extracted data against a Pydantic model with detailed errors.

        Returns dict with "data", "confidence", and optional "validation_errors".
        """
        try:
            validated = model.model_validate(data)
            return {
                "data": validated.model_dump(),
                "confidence": 1.0,
            }
        except ValidationError as e:
            errors = [f"{err['loc']}: {err['msg']}" for err in e.errors()]
            # Still return the data so retry can fix it
            return {**self._validate_schema(data, model.model_json_schema()), "validation_errors": errors}

    def _update_beliefs(
        self,
        beliefs: Dict,
        result: Any,
        attempt: int,
        confidence: float,
        errors: List[str],
    ) -> None:
        """Update mental model beliefs after an extraction attempt."""
        if isinstance(result, dict):
            for key, value in result.items():
                if value is not None and value != "" and value != []:
                    beliefs[f"field_{key}_present"] = True
                else:
                    beliefs[f"field_{key}_present"] = False
            beliefs["last_confidence"] = confidence
            beliefs["attempt"] = attempt
            if errors:
                beliefs["last_errors"] = errors[:5]
