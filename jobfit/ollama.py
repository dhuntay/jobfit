import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from pydantic import ValidationError

from .guardrails import apply_known_boundaries
from .schemas import Assessment, Profile
from .service import validate_assessment

DEFAULT_OLLAMA_MODEL = "qwen3:8b"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_CONTEXT = 8192
DEFAULT_OLLAMA_MAX_OUTPUT = 1400
DEFAULT_OLLAMA_TIMEOUT = 300
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class OllamaError(Exception):
    """A local Ollama connection or model error."""


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class OllamaEvaluator:
    def __init__(
        self,
        model: str,
        base_url: str = DEFAULT_OLLAMA_URL,
        timeout: int = DEFAULT_OLLAMA_TIMEOUT,
        context: int = DEFAULT_OLLAMA_CONTEXT,
        max_output: int = DEFAULT_OLLAMA_MAX_OUTPUT,
    ) -> None:
        parsed = urlsplit(base_url)
        if (parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or parsed.username is not None or parsed.password is not None):
            raise ValueError("Ollama URL must be a local HTTP address, such as http://127.0.0.1:11434.")
        # Accessing port also validates its range and syntax.
        _ = parsed.port
        model = model.strip()
        if (not model or any(letter.isspace() for letter in model)
                or model.lower().endswith((":cloud", "-cloud"))):
            raise ValueError("Choose a downloaded local Ollama model, such as qwen3:8b.")
        if timeout < 1 or context < 1 or max_output < 1:
            raise ValueError("Ollama timeout, context and output limit must be positive integers.")
        self.model_name = model
        self.model = f"ollama/{model}"  # Distinguish new records without a DB migration.
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.context = context
        self.max_output = max_output
        self.opener = build_opener(ProxyHandler({}), NoRedirects())

    def request(self, path: str, payload: dict | None = None) -> dict:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(
            self.base_url + path,
            data=body,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            with exc:
                if exc.code == 404 and path == "/api/chat":
                    raise OllamaError(
                        f"Ollama could not load {self.model_name}. "
                        f"Check the model name and run: ollama pull {self.model_name}"
                    ) from exc
                raise OllamaError(
                    f"Ollama returned HTTP {exc.code} for {path}. "
                    "Check the Ollama logs and confirm your version supports structured output."
                ) from exc
        except (TimeoutError, URLError) as exc:
            if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
                raise OllamaError(
                    f"Ollama timed out after {self.timeout}s. "
                    "Increase OLLAMA_TIMEOUT_SECONDS or use a smaller model."
                ) from exc
            raise OllamaError(
                f"Cannot reach Ollama at {self.base_url}. Start Ollama and check the local URL."
            ) from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise OllamaError("Ollama returned a response larger than 4 MiB.")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise OllamaError(f"Ollama returned invalid JSON for {path}.") from exc
        if not isinstance(result, dict):
            raise OllamaError(f"Ollama returned an unexpected response for {path}.")
        return result

    def check(self) -> None:
        models = self.request("/api/tags").get("models")
        if not isinstance(models, list):
            raise OllamaError("Ollama returned an unexpected installed models list.")
        names = {entry[key] for entry in models if isinstance(entry, dict)
                 for key in ("name", "model") if isinstance(entry.get(key), str)}
        tag = self.model_name
        # Ollama uses latest when no tag is specified.
        if tag not in names and (":" in tag.rsplit("/", 1)[-1] or f"{tag}:latest" not in names):
            raise OllamaError(
                f"Ollama is reachable, but {tag} is unavailable. Run: ollama pull {tag}"
            )

    def evaluate(self, posting: str, profile: Profile) -> Assessment:
        from .agent import INSTRUCTIONS, evaluation_input

        messages = [
            {"role": "system", "content": INSTRUCTIONS},
            {"role": "user", "content": evaluation_input(posting, profile)},
        ]
        # One correction is permitted for *semantic* validator failures. Never
        # relax the validator or silently change the model's qualifications.
        for attempt in range(2):
            result = self.request("/api/chat", {
                "model": self.model_name,
                "messages": messages,
                "stream": False,
                "think": False,
                "format": Assessment.model_json_schema(),
                "options": {"temperature": 0, "num_ctx": self.context, "num_predict": self.max_output},
            })
            if result.get("done_reason") == "length":
                raise OllamaError(
                    "Ollama stopped at the context or output limit. "
                    "Increase OLLAMA_NUM_CTX or shorten the posting."
                )
            message = result.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if result.get("done") is not True or not isinstance(content, str) or not content.strip():
                raise OllamaError("Ollama did not return a complete assessment.")
            try:
                assessment = Assessment.model_validate_json(content)
            except ValidationError as exc:
                raise OllamaError(
                    "The local model did not produce a valid assessment. "
                    "Try a newer Ollama version or a different local model."
                ) from exc

            # Explicit, conservative corrections for two *known* false claims.
            # This never upgrades skills and is disclosed in assessment.summary.
            assessment = apply_known_boundaries(assessment, profile)
            try:
                validate_assessment(assessment, posting, profile)
            except ValueError as exc:
                if attempt:
                    raise OllamaError(
                        "Ollama returned an inconsistent assessment after one "
                        f"correction attempt: {exc}"
                    ) from exc
                messages.extend([
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": (
                        "The previous assessment failed deterministic validation: "
                        f"{exc} Return the COMPLETE corrected JSON assessment "
                        "using the supplied schema. For status 'gap', evidence_ids "
                        "MUST be an empty array. For 'supported' and 'partial', "
                        "cite directly relevant evidence IDs from candidate_evidence. "
                        "Use 'partial' rather than 'gap' only when the cited "
                        "records actually document part of the criterion. "
                        "Do not invent evidence IDs, claims, or posting quotes. "
                        "Preserve exactly one assessment for EACH item in "
                        "expected_bullet_requirements, in the same order; never "
                        "combine bullets or change their stated priority. "
                        "Never claim NVIDIA GPU Operator expertise without direct "
                        "evidence or active CKA without a current expiration date. "
                        "Keep quotes verbatim from job_description, and include "
                        "a follow_up for every non-supported criterion."
                    )},
                ])
                continue
            return assessment

        raise AssertionError("Unreachable: correction attempts exhausted")
