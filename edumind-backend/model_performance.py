"""Standalone model performance benchmark for EduMind.

Evaluates the AI models configured in EduMind (local Ollama LLM and embedding
models, plus optional Gemini / Hugging Face endpoints) using only the Python
standard library so it can run even before backend dependencies are installed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


BACKEND_DIR = Path(__file__).resolve().parent
VECTOR_STORE_DIR = BACKEND_DIR / "vector_store"
ENV_FILE = BACKEND_DIR / ".env"

FALLBACK_STUDY_TEXT = (
    "Propositional Logic deals with propositions, which are declarative "
    "statements that are either true or false, but not both. Basic logical "
    "operators include Conjunction (AND, A ^ B: true only when both are true), "
    "Disjunction (OR, A v B: false only when both are false), Negation (NOT, ~A), "
    "and Implication (A -> B: false only when A is true and B is false). "
    "A tautology is a compound statement that is always true, a contradiction "
    "is always false, and a contingency depends on the truth values of its parts."
)


@dataclass
class TaskResult:
    """Measured result for a single benchmark task."""

    provider: str
    model: str
    task: str
    passed: bool
    latency_sec: float
    output_tokens: int | None
    tokens_per_sec: float | None
    schema_valid: bool | None
    detail: str


@dataclass
class EmbeddingResult:
    """Measured result for the embedding model benchmark."""

    model: str
    passed: bool
    latency_sec: float
    dimensions: int | None
    relevant_similarity: float | None
    unrelated_similarity: float | None
    detail: str


def load_local_env(env_path: Path) -> None:
    """Load simple KEY=VALUE pairs from .env without overriding existing env vars."""
    if not env_path.is_file():
        return

    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_sample_study_text() -> tuple[str, str]:
    """Load a real chunk from vector_store if present, otherwise use fallback text."""
    if VECTOR_STORE_DIR.is_dir():
        for chunks_file in sorted(VECTOR_STORE_DIR.glob("*/chunks.json")):
            try:
                chunks = json.loads(chunks_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(chunks, list):
                for chunk in chunks:
                    text = str(chunk).strip()
                    if len(text) >= 200:
                        return text[:1500], str(chunks_file.relative_to(BACKEND_DIR))

    return FALLBACK_STUDY_TEXT, "built-in sample"


def http_json_request(
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Send an HTTP GET/POST request and parse the JSON response."""
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    method = "POST" if payload is not None else "GET"
    request = Request(url, data=data, headers=req_headers, method=method)

    with urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8")
    return json.loads(body)


def check_ollama_status(base_url: str, timeout: float = 3.0) -> tuple[bool, list[str], str]:
    """Check whether the local Ollama server is reachable and list installed models."""
    tags_url = f"{base_url.rstrip('/')}/api/tags"
    try:
        data = http_json_request(tags_url, timeout=timeout)
    except (URLError, TimeoutError, OSError) as exc:
        return False, [], f"not reachable at {base_url} ({exc})"
    except json.JSONDecodeError:
        return False, [], f"Ollama returned invalid JSON at {tags_url}"

    models = [
        str(item.get("name", "")).strip()
        for item in data.get("models", [])
        if isinstance(item, dict) and item.get("name")
    ]
    return True, models, "Online"


def clean_json_text(text: str) -> str:
    """Strip optional Markdown code fences from model JSON output."""
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*(.*?)```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    return cleaned


def validate_quiz_json(raw_text: str) -> tuple[bool, str]:
    """Verify EduMind quiz MCQ JSON shape: question + 4 non-empty distinct options."""
    try:
        obj = json.loads(clean_json_text(raw_text))
    except json.JSONDecodeError as exc:
        return False, f"Invalid JSON ({exc.msg})"

    if not isinstance(obj, dict):
        return False, "Output is not a JSON object"

    question = str(obj.get("question", "")).strip()
    options = obj.get("options")
    if not question:
        return False, "Missing 'question' text"
    if not isinstance(options, list) or len(options) != 4:
        return False, "Expected 'options' list with 4 items"

    cleaned_options = [str(opt).strip() for opt in options]
    if any(not opt for opt in cleaned_options):
        return False, "Contains empty option"
    if len({opt.lower() for opt in cleaned_options}) != 4:
        return False, "Contains duplicate options"

    return True, "Valid 4-option MCQ JSON"


def validate_flashcard_json(raw_text: str) -> tuple[bool, str]:
    """Verify EduMind flashcard JSON shape: non-empty front and back strings."""
    try:
        obj = json.loads(clean_json_text(raw_text))
    except json.JSONDecodeError as exc:
        return False, f"Invalid JSON ({exc.msg})"

    if not isinstance(obj, dict):
        return False, "Output is not a JSON object"

    front = obj.get("front")
    back = obj.get("back")
    if not isinstance(front, str) or not front.strip():
        return False, "Missing or invalid 'front' string"
    if not isinstance(back, str) or not back.strip():
        return False, "Missing or invalid 'back' string"

    return True, "Valid flashcard JSON"


def build_benchmark_tasks(study_text: str) -> list[dict[str, Any]]:
    """Create the standard set of EduMind AI benchmark prompts."""
    return [
        {
            "name": "summary",
            "json_mode": False,
            "prompt": (
                "You are EduMind, an AI study assistant. Summarize the study material "
                "below in 3 concise bullet points using only facts from the text.\n\n"
                f"STUDY MATERIAL:\n{study_text}"
            ),
            "validator": lambda txt: (
                len(txt.strip()) >= 40,
                f"{len(txt.split())} words generated" if len(txt.strip()) >= 40 else "Summary too short",
            ),
        },
        {
            "name": "tutor_qa",
            "json_mode": False,
            "prompt": (
                "You are EduMind AI Tutor. Using ONLY the document context below, "
                "answer the student's question in 2-3 clear sentences.\n\n"
                f"DOCUMENT CONTEXT:\n{study_text}\n\n"
                "QUESTION: What is a key difference or rule explained in this material?"
            ),
            "validator": lambda txt: (
                len(txt.strip()) >= 30,
                f"{len(txt.split())} words generated" if len(txt.strip()) >= 30 else "Answer too short",
            ),
        },
        {
            "name": "quiz_json",
            "json_mode": True,
            "prompt": (
                "Create ONE multiple-choice question from ONLY the study material below.\n"
                'Return ONLY valid JSON: {"question": "...", "options": ["A", "B", "C", "D"]}\n\n'
                f"STUDY MATERIAL:\n{study_text}"
            ),
            "validator": validate_quiz_json,
        },
        {
            "name": "flashcard_json",
            "json_mode": True,
            "prompt": (
                "Create ONE study flashcard from ONLY the study material below.\n"
                'Return ONLY valid JSON: {"front": "...", "back": "..."}\n\n'
                f"STUDY MATERIAL:\n{study_text}"
            ),
            "validator": validate_flashcard_json,
        },
    ]


def run_ollama_task(
    base_url: str,
    model: str,
    task: dict[str, Any],
    timeout: float = 120.0,
) -> TaskResult:
    """Execute one benchmark task against local Ollama /api/generate."""
    url = f"{base_url.rstrip('/')}/api/generate"
    payload: dict[str, Any] = {
        "model": model,
        "prompt": task["prompt"],
        "stream": False,
        "options": {"temperature": 0.2, "num_predict": 512},
    }
    if task["json_mode"]:
        payload["format"] = "json"

    start = time.perf_counter()
    try:
        res = http_json_request(url, payload=payload, timeout=timeout)
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        elapsed = time.perf_counter() - start
        return TaskResult(
            provider="ollama",
            model=model,
            task=task["name"],
            passed=False,
            latency_sec=round(elapsed, 3),
            output_tokens=None,
            tokens_per_sec=None,
            schema_valid=False if task["json_mode"] else None,
            detail=f"Request failed: {exc}",
        )

    elapsed = time.perf_counter() - start
    text = str(res.get("response", "")).strip()
    eval_count = res.get("eval_count")
    eval_duration_ns = res.get("eval_duration")

    tps: float | None = None
    if isinstance(eval_count, int) and isinstance(eval_duration_ns, int) and eval_duration_ns > 0:
        tps = round(eval_count / (eval_duration_ns / 1e9), 2)

    valid, detail = task["validator"](text)
    return TaskResult(
        provider="ollama",
        model=model,
        task=task["name"],
        passed=valid,
        latency_sec=round(elapsed, 3),
        output_tokens=eval_count if isinstance(eval_count, int) else None,
        tokens_per_sec=tps,
        schema_valid=valid if task["json_mode"] else None,
        detail=detail,
    )


def run_gemini_task(
    api_key: str,
    model: str,
    task: dict[str, Any],
    timeout: float = 60.0,
) -> TaskResult:
    """Execute one benchmark task against the Gemini REST API."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    gen_config: dict[str, Any] = {"temperature": 0.2, "maxOutputTokens": 512}
    if task["json_mode"]:
        gen_config["responseMimeType"] = "application/json"

    payload = {
        "contents": [{"parts": [{"text": task["prompt"]}]}],
        "generationConfig": gen_config,
    }

    start = time.perf_counter()
    try:
        res = http_json_request(url, payload=payload, timeout=timeout)
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        elapsed = time.perf_counter() - start
        return TaskResult(
            provider="gemini",
            model=model,
            task=task["name"],
            passed=False,
            latency_sec=round(elapsed, 3),
            output_tokens=None,
            tokens_per_sec=None,
            schema_valid=False if task["json_mode"] else None,
            detail=f"Request failed: {exc}",
        )

    elapsed = time.perf_counter() - start
    candidates = res.get("candidates") or []
    parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
    text = "".join(str(part.get("text", "")) for part in parts).strip()

    usage = res.get("usageMetadata") or {}
    out_tokens = usage.get("candidatesTokenCount")
    tps = round(out_tokens / elapsed, 2) if isinstance(out_tokens, int) and elapsed > 0 else None

    valid, detail = task["validator"](text)
    return TaskResult(
        provider="gemini",
        model=model,
        task=task["name"],
        passed=valid,
        latency_sec=round(elapsed, 3),
        output_tokens=out_tokens if isinstance(out_tokens, int) else None,
        tokens_per_sec=tps,
        schema_valid=valid if task["json_mode"] else None,
        detail=detail,
    )


def run_huggingface_task(
    token: str,
    provider: str,
    model: str,
    task: dict[str, Any],
    timeout: float = 60.0,
) -> TaskResult:
    """Execute one benchmark task against Hugging Face Inference Router."""
    base = f"https://router.huggingface.co/{provider}/v1/chat/completions" if provider else "https://router.huggingface.co/v1/chat/completions"
    prompt = task["prompt"]
    if task["json_mode"]:
        prompt += "\nReturn ONLY valid JSON without Markdown fences."

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "max_tokens": 512,
    }
    headers = {"Authorization": f"Bearer {token}"}

    start = time.perf_counter()
    try:
        res = http_json_request(base, payload=payload, headers=headers, timeout=timeout)
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        elapsed = time.perf_counter() - start
        return TaskResult(
            provider="huggingface",
            model=model,
            task=task["name"],
            passed=False,
            latency_sec=round(elapsed, 3),
            output_tokens=None,
            tokens_per_sec=None,
            schema_valid=False if task["json_mode"] else None,
            detail=f"Request failed: {exc}",
        )

    elapsed = time.perf_counter() - start
    choices = res.get("choices") or []
    text = str(choices[0].get("message", {}).get("content", "")).strip() if choices else ""
    out_tokens = (res.get("usage") or {}).get("completion_tokens")
    tps = round(out_tokens / elapsed, 2) if isinstance(out_tokens, int) and elapsed > 0 else None

    valid, detail = task["validator"](text)
    return TaskResult(
        provider="huggingface",
        model=model,
        task=task["name"],
        passed=valid,
        latency_sec=round(elapsed, 3),
        output_tokens=out_tokens if isinstance(out_tokens, int) else None,
        tokens_per_sec=tps,
        schema_valid=valid if task["json_mode"] else None,
        detail=detail,
    )


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def run_ollama_embedding_check(
    base_url: str,
    embed_model: str,
    study_text: str,
    timeout: float = 60.0,
) -> EmbeddingResult:
    """Measure embedding latency, dimension, and basic semantic separation."""
    url = f"{base_url.rstrip('/')}/api/embed"
    inputs = [
        "Explain logical operators, conjunction, and propositional logic.",
        study_text[:600],
        "Classic Italian pasta recipe with tomatoes, basil, and olive oil.",
    ]

    start = time.perf_counter()
    try:
        res = http_json_request(
            url,
            payload={"model": embed_model, "input": inputs},
            timeout=timeout,
        )
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        elapsed = time.perf_counter() - start
        return EmbeddingResult(
            model=embed_model,
            passed=False,
            latency_sec=round(elapsed, 3),
            dimensions=None,
            relevant_similarity=None,
            unrelated_similarity=None,
            detail=f"Embedding request failed: {exc}",
        )

    elapsed = time.perf_counter() - start
    embeddings = res.get("embeddings") or []
    if len(embeddings) != 3 or not embeddings[0]:
        return EmbeddingResult(
            model=embed_model,
            passed=False,
            latency_sec=round(elapsed, 3),
            dimensions=None,
            relevant_similarity=None,
            unrelated_similarity=None,
            detail="Unexpected embedding response shape",
        )

    rel_sim = round(cosine_similarity(embeddings[0], embeddings[1]), 4)
    unrel_sim = round(cosine_similarity(embeddings[0], embeddings[2]), 4)
    passed = rel_sim > unrel_sim

    return EmbeddingResult(
        model=embed_model,
        passed=passed,
        latency_sec=round(elapsed, 3),
        dimensions=len(embeddings[0]),
        relevant_similarity=rel_sim,
        unrelated_similarity=unrel_sim,
        detail="Relevant chunk ranked above unrelated text" if passed else "Semantic ordering failed",
    )


def summarize_results(results: list[TaskResult]) -> dict[str, Any]:
    """Compute aggregate pass rate, latency, and throughput summary."""
    if not results:
        return {"tasks_run": 0, "pass_rate_pct": 0.0}

    latencies = [r.latency_sec for r in results]
    tps_values = [r.tokens_per_sec for r in results if r.tokens_per_sec is not None]
    json_tasks = [r for r in results if r.schema_valid is not None]
    passed_count = sum(1 for r in results if r.passed)
    json_passed = sum(1 for r in json_tasks if r.schema_valid)

    return {
        "tasks_run": len(results),
        "tasks_passed": passed_count,
        "pass_rate_pct": round((passed_count / len(results)) * 100, 1),
        "json_validity_pct": round((json_passed / len(json_tasks)) * 100, 1) if json_tasks else None,
        "avg_latency_sec": round(statistics.mean(latencies), 3),
        "min_latency_sec": round(min(latencies), 3),
        "max_latency_sec": round(max(latencies), 3),
        "avg_tokens_per_sec": round(statistics.mean(tps_values), 2) if tps_values else None,
    }


def print_report(
    provider_status: dict[str, str],
    context_source: str,
    results: list[TaskResult],
    embed_result: EmbeddingResult | None,
) -> None:
    """Print a concise human-readable model performance table."""
    print("=" * 72)
    print("EduMind Model Performance Report")
    print("=" * 72)
    print(f"Study context source: {context_source}")
    print("\nProvider Availability:")
    col_width = max((len(name) for name in provider_status), default=28)
    for name, status in provider_status.items():
        print(f"  - {name:<{col_width}}  {status}")

    if results:
        print("\nLLM Task Benchmarks:")
        header = f"  {'Provider':<12} {'Model':<24} {'Task':<15} {'Status':<6} {'Latency':<8} {'Tok/s':<7} Detail"
        print(header)
        print("  " + "-" * (len(header) + 12))
        for r in results:
            status = "PASS" if r.passed else "FAIL"
            tps_str = f"{r.tokens_per_sec:.1f}" if r.tokens_per_sec is not None else "n/a"
            print(
                f"  {r.provider:<12} {r.model[:24]:<24} {r.task:<15} "
                f"{status:<6} {r.latency_sec:>6.2f}s {tps_str:>7} {r.detail}"
            )

        summary = summarize_results(results)
        print("\nOverall LLM Summary:")
        print(f"  Pass rate       : {summary['tasks_passed']}/{summary['tasks_run']} ({summary['pass_rate_pct']}%)")
        if summary["json_validity_pct"] is not None:
            print(f"  JSON compliance : {summary['json_validity_pct']}%")
        print(
            f"  Latency (s)     : avg={summary['avg_latency_sec']} "
            f"(min={summary['min_latency_sec']}, max={summary['max_latency_sec']})"
        )
        if summary["avg_tokens_per_sec"] is not None:
            print(f"  Avg throughput  : {summary['avg_tokens_per_sec']} tok/s")
    else:
        print("\nNo live AI providers were reachable or configured to benchmark.")
        print("To run local model benchmarks with Ollama:")
        print("  1. Start Ollama:          ollama serve")
        print("  2. Pull LLM model:        ollama pull llama3.2:3b")
        print("  3. Pull embedding model:  ollama pull nomic-embed-text")
        print("  4. Re-run this script:    python edumind-backend/model_performance.py")

    if embed_result is not None:
        print("\nEmbedding Model Check:")
        status = "PASS" if embed_result.passed else "FAIL"
        print(
            f"  Model={embed_result.model} | Status={status} | "
            f"Latency={embed_result.latency_sec}s | Dim={embed_result.dimensions}"
        )
        if embed_result.relevant_similarity is not None:
            print(
                f"  Cosine similarity -> relevant={embed_result.relevant_similarity}, "
                f"unrelated={embed_result.unrelated_similarity} ({embed_result.detail})"
            )
        else:
            print(f"  Detail: {embed_result.detail}")
    print("=" * 72)


def main() -> int:
    load_local_env(ENV_FILE)

    parser = argparse.ArgumentParser(description="Benchmark EduMind AI model performance.")
    parser.add_argument(
        "--provider",
        choices=["auto", "ollama", "gemini", "huggingface"],
        default="auto",
        help="Provider to benchmark (default: auto-detect available providers).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print structured JSON output instead of the text table.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 if no provider is reachable or any benchmark task fails.",
    )
    args = parser.parse_args()

    ollama_base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").strip()
    ollama_model = os.getenv("OLLAMA_MODEL", "llama3.2:3b").strip()
    embed_model = os.getenv("EMBEDDING_MODEL", "nomic-embed-text").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.6-flash").strip()
    hf_token = os.getenv("HF_TOKEN", "").strip()
    hf_provider = os.getenv("HF_PROVIDER", "nscale").strip()
    hf_model = os.getenv("HF_MODEL", "Qwen/Qwen3-4B-Instruct-2507").strip()

    study_text, context_source = load_sample_study_text()
    tasks = build_benchmark_tasks(study_text)

    provider_status: dict[str, str] = {}
    results: list[TaskResult] = []
    embed_result: EmbeddingResult | None = None

    if args.provider in ("auto", "ollama"):
        ollama_ok, installed_models, ollama_msg = check_ollama_status(ollama_base)
        if ollama_ok:
            model_present = any(m == ollama_model or m.startswith(f"{ollama_model}:") for m in installed_models)
            embed_present = any(m == embed_model or m.startswith(f"{embed_model}:") for m in installed_models)
            provider_status[f"Ollama ({ollama_model})"] = (
                "Online" if model_present else f"Online (model '{ollama_model}' not pulled)"
            )
            provider_status[f"Ollama Embed ({embed_model})"] = (
                "Online" if embed_present else f"Online (model '{embed_model}' not pulled)"
            )
            if model_present:
                for task in tasks:
                    results.append(run_ollama_task(ollama_base, ollama_model, task))
            if embed_present:
                embed_result = run_ollama_embedding_check(ollama_base, embed_model, study_text)
        else:
            provider_status[f"Ollama ({ollama_model})"] = f"Offline ({ollama_msg})"

    if args.provider in ("auto", "gemini"):
        if gemini_key:
            provider_status[f"Gemini ({gemini_model})"] = "Configured"
            for task in tasks:
                results.append(run_gemini_task(gemini_key, gemini_model, task))
        else:
            provider_status[f"Gemini ({gemini_model})"] = "Skipped (GEMINI_API_KEY not set)"

    if args.provider in ("auto", "huggingface"):
        if hf_token:
            provider_status[f"HuggingFace ({hf_model})"] = "Configured"
            for task in tasks:
                results.append(run_huggingface_task(hf_token, hf_provider, hf_model, task))
        else:
            provider_status[f"HuggingFace ({hf_model})"] = "Skipped (HF_TOKEN not set)"

    if args.json_output:
        payload = {
            "context_source": context_source,
            "provider_status": provider_status,
            "summary": summarize_results(results),
            "llm_results": [asdict(r) for r in results],
            "embedding_result": asdict(embed_result) if embed_result else None,
        }
        print(json.dumps(payload, indent=2))
    else:
        print_report(provider_status, context_source, results, embed_result)

    if args.strict:
        if not results or any(not r.passed for r in results):
            return 1
        if embed_result is not None and not embed_result.passed:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
