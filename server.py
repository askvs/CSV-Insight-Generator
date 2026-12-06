import base64
import io
import json
import math
import os
import pickle
import queue
import re
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime
from typing import Any

# Ensure UTF-8 on Windows consoles
_reconfigure = getattr(sys.stdout, "reconfigure", None)
if callable(_reconfigure):
    try:
        _reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

import numpy as np
import pandas as pd
from flask import Flask, Response, jsonify, render_template, request, send_file

try:
    import plotly.express as px
    import plotly.graph_objects as go
    import plotly.io as pio
except ImportError:
    px = None
    go = None
    pio = None

from src.agent import DEFAULT_MODELS, CSVInsightAgent
from src.notebook import generate_jupyter_notebook
from src.profiler import (
    load_multiple_files,
    profile_datasets,
)
from src.reporter import _generate_fallback_chart, generate_pdf_report
from src.sandbox import create_namespace

app = Flask(__name__, template_folder="templates", static_folder="static")
app.config["MAX_CONTENT_LENGTH"] = 250 * 1024 * 1024  # 250 MB max upload limit

# Session Store with Disk Persistence
# Maps session_id -> dict with session state
SESSION_STORE: dict[str, dict[str, Any]] = {}
SESSION_LOCK = threading.Lock()
SESSIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".sessions")
os.makedirs(SESSIONS_DIR, exist_ok=True)

# Session utilities
def _get_session_path(session_id: str) -> str:
    safe_name = "".join(c for c in session_id if c.isalnum() or c in ("-", "_"))
    return os.path.join(SESSIONS_DIR, f"{safe_name}.pkl")


def _restore_session_from_disk(path: str, disk_mtime_ns: int | None = None) -> dict[str, Any]:
    """Load a persisted session and rebuild its in-process runtime pieces."""
    with open(path, "rb") as f:
        loaded_data = pickle.load(f)
    loaded_data["last_accessed"] = time.time()
    # Reconstruct sandbox namespace and agent instance if missing
    if loaded_data.get("dfs") and not loaded_data.get("namespace"):
        try:
            loaded_data["namespace"] = create_namespace(loaded_data["dfs"])
        except Exception:
            loaded_data["namespace"] = None
    if not loaded_data.get("agent"):
        try:
            loaded_data["agent"] = CSVInsightAgent()
        except Exception:
            loaded_data["agent"] = None

    # Initialize threading cancel event for running agent tasks
    if not loaded_data.get("cancel_event"):
        loaded_data["cancel_event"] = threading.Event()

    # Track which on-disk version this copy came from so a newer save by
    # another worker process can be detected later.
    loaded_data["_saved_mtime_ns"] = (
        disk_mtime_ns if disk_mtime_ns is not None else os.stat(path).st_mtime_ns
    )
    return loaded_data


def save_session(session_id: str) -> None:
    if not session_id:
        return
    with SESSION_LOCK:
        sess = SESSION_STORE.get(session_id)
        if not sess:
            return

        # Convert live Matplotlib figures to PNG bytes before pickling
        safe_raw_charts = []
        for rc in sess.get("raw_charts", []):
            if hasattr(rc, "savefig") and callable(rc.savefig):
                try:
                    buf = io.BytesIO()
                    rc.savefig(buf, format="png", bbox_inches="tight", dpi=100)
                    safe_raw_charts.append(buf.getvalue())
                except Exception:
                    pass
            else:
                safe_raw_charts.append(rc)

        data_to_save = {
            "dfs": sess.get("dfs", {}),
            "df": sess.get("df"),
            "dataset_names": sess.get("dataset_names", []),
            "dataset_name": sess.get("dataset_name", ""),
            "profile": sess.get("profile"),
            "history": sess.get("history"),
            "chat_log": sess.get("chat_log", []),
            "raw_charts": safe_raw_charts,
            "is_truncated": sess.get("is_truncated", False),
            "created_at": sess.get("created_at", time.time()),
            "last_accessed": sess.get("last_accessed", time.time()),
        }

    path = _get_session_path(session_id)
    tmp_path = path + f".tmp_{os.getpid()}_{int(time.time()*1000)}"
    try:
        with open(tmp_path, "wb") as f:
            pickle.dump(data_to_save, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp_path, path)
    except Exception as e:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        print(f"[Warning] Failed to persist session {session_id} to disk: {e}", file=sys.stderr)
        return

    # Remember the version this process now has, so get_session() does not
    # needlessly reload our own write.
    try:
        saved_mtime_ns = os.stat(path).st_mtime_ns
    except OSError:
        return
    with SESSION_LOCK:
        current = SESSION_STORE.get(session_id)
        if current is not None:
            current["_saved_mtime_ns"] = saved_mtime_ns


def get_session(session_id: str) -> dict[str, Any]:
    """Retrieve an active session from RAM, or restore it from disk cache.

    The disk cache is authoritative across processes: when the app runs under
    multiple worker processes (e.g. Gunicorn), a page load can cache an empty
    session in one worker while the upload populates another. A newer on-disk
    snapshot must therefore replace a stale in-memory copy.
    """
    with SESSION_LOCK:
        path = _get_session_path(session_id)
        try:
            disk_mtime_ns = os.stat(path).st_mtime_ns
        except OSError:
            disk_mtime_ns = None

        if session_id in SESSION_STORE:
            sess = SESSION_STORE[session_id]
            cached_mtime_ns = sess.get("_saved_mtime_ns") or 0
            if disk_mtime_ns is not None and disk_mtime_ns > cached_mtime_ns:
                try:
                    loaded_data = _restore_session_from_disk(path, disk_mtime_ns)
                    SESSION_STORE[session_id] = loaded_data
                    return loaded_data
                except Exception as e:
                    print(f"[Warning] Could not restore session {session_id} from disk: {e}", file=sys.stderr)
                    # Do not retry the same unreadable snapshot on every request.
                    sess["_saved_mtime_ns"] = disk_mtime_ns
            sess["last_accessed"] = time.time()
            return sess

        # Attempt to restore cached session from disk
        if disk_mtime_ns is not None:
            try:
                loaded_data = _restore_session_from_disk(path, disk_mtime_ns)
                SESSION_STORE[session_id] = loaded_data
                return loaded_data
            except Exception as e:
                print(f"[Warning] Could not restore session {session_id} from disk: {e}", file=sys.stderr)

        SESSION_STORE[session_id] = {
            "dfs": {},
            "df": None,
            "dataset_names": [],
            "dataset_name": "",
            "profile": None,
            "namespace": None,
            "agent": None,
            "history": None,
            "chat_log": [],  # list of message dicts
            "raw_charts": [],  # list of native chart objects for exports
            "is_truncated": False,
            "cancel_event": threading.Event(),
            "created_at": time.time(),
            "last_accessed": time.time(),
            "_saved_mtime_ns": disk_mtime_ns or 0,
        }
        return SESSION_STORE[session_id]


# Extract session identifier from request headers, cookies, or query parameters
def get_session_id_from_request() -> str:
    s_id = (
        request.headers.get("X-Session-ID")
        or request.args.get("session_id")
        or request.cookies.get("session_id")
    )
    if not s_id:
        s_id = str(uuid.uuid4())
    return s_id


class NamedBytesIO(io.BytesIO):
    """BytesIO buffer that preserves the original filename attribute for loaders."""

    def __init__(self, initial_bytes: bytes, filename: str):
        super().__init__(initial_bytes)
        self.name = filename


# Helper functions for data cleaning and serialization
def _clean_plotly_dict(obj: Any) -> Any:
    # Recursively convert binary buffers, NaNs, and NumPy types into JSON-safe data
    if isinstance(obj, dict):
        if "bdata" in obj and "dtype" in obj:
            try:
                raw_bytes = base64.b64decode(obj["bdata"])
                dtype_str = obj.get("dtype")
                arr = np.frombuffer(raw_bytes, dtype=dtype_str)
                shape = obj.get("shape")
                if shape:
                    arr = arr.reshape(shape)
                return _clean_plotly_dict(arr.tolist())
            except Exception:
                return []
        return {k: _clean_plotly_dict(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple)):
        return [_clean_plotly_dict(v) for v in obj]
    elif isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    elif hasattr(obj, "tolist") and callable(obj.tolist):
        return _clean_plotly_dict(obj.tolist())
    elif hasattr(obj, "item") and callable(obj.item):
        try:
            val = obj.item()
            if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
                return None
            return val
        except Exception:
            return str(obj)
    return obj


def _safe_json_dumps(obj: Any) -> str:
    """Robust JSON serializer that handles NumPy ndarrays, pandas Series/Timestamp, NaNs, and unknown objects."""
    cleaned = _clean_plotly_dict(obj)

    def _default_encoder(o):
        if hasattr(o, "tolist") and callable(o.tolist):
            return o.tolist()
        if hasattr(o, "to_dict") and callable(o.to_dict):
            return o.to_dict()
        if hasattr(o, "isoformat") and callable(o.isoformat):
            return o.isoformat()
        if isinstance(o, (pd.Timestamp, datetime)):
            return o.strftime("%Y-%m-%d %H:%M:%S")
        if hasattr(o, "item") and callable(o.item):
            try:
                val = o.item()
                if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
                    return None
                return val
            except Exception:
                pass
        return str(o)

    try:
        return json.dumps(cleaned, default=_default_encoder, allow_nan=False)
    except Exception:
        return json.dumps(cleaned, default=_default_encoder)


def _serialize_chart_for_client(chart_obj: Any) -> dict[str, Any]:
    """Serializes a chart object (Plotly Figure, Matplotlib Figure, or PNG bytes) to client-friendly JSON."""
    if chart_obj is None:
        return {"type": "unknown"}

    # 1. Matplotlib Figure instance (has savefig)
    if hasattr(chart_obj, "savefig") and callable(chart_obj.savefig):
        try:
            buf = io.BytesIO()
            chart_obj.savefig(buf, format="png", bbox_inches="tight", dpi=100)
            b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
            return {"type": "image", "data": f"data:image/png;base64,{b64}"}
        except Exception:
            pass

    # 2. Raw PNG image bytes
    if isinstance(chart_obj, bytes):
        b64 = base64.b64encode(chart_obj).decode("utf-8")
        return {"type": "image", "data": f"data:image/png;base64,{b64}"}

    # 3. String that is already a data URI or image URL
    if isinstance(chart_obj, str) and (chart_obj.startswith("data:image/") or chart_obj.startswith("http")):
        return {"type": "image", "data": chart_obj}

    # 4. Plotly Figure
    clean_dict = None
    # Try to_dict() first with bdata cleaning
    if hasattr(chart_obj, "to_dict") and callable(chart_obj.to_dict):
        try:
            raw_dict = chart_obj.to_dict()
            clean_dict = _clean_plotly_dict(raw_dict)
        except Exception:
            clean_dict = None

    # Try to_json()
    if clean_dict is None and hasattr(chart_obj, "to_json") and callable(chart_obj.to_json):
        try:
            parsed = json.loads(chart_obj.to_json())
            clean_dict = _clean_plotly_dict(parsed)
        except Exception:
            clean_dict = None

    # Try pio.to_json()
    if clean_dict is None and pio is not None and hasattr(chart_obj, "data"):
        try:
            parsed = json.loads(pio.to_json(chart_obj))
            clean_dict = _clean_plotly_dict(parsed)
        except Exception:
            clean_dict = None

    # If already a dict
    if clean_dict is None and isinstance(chart_obj, dict):
        if chart_obj.get("type") in ("plotly", "image"):
            return _clean_plotly_dict(chart_obj)
        if "data" in chart_obj:
            clean_dict = _clean_plotly_dict(chart_obj)

    if clean_dict is not None:
        # Check if pre-cached PNG bytes exist or can be rendered
        png_b64 = None
        if hasattr(chart_obj, "_png_bytes") and getattr(chart_obj, "_png_bytes"):
            png_b64 = base64.b64encode(getattr(chart_obj, "_png_bytes")).decode("utf-8")
        elif hasattr(chart_obj, "to_image") and callable(chart_obj.to_image):
            try:
                img_bytes = chart_obj.to_image(format="png", width=900, height=450)
                if img_bytes:
                    png_b64 = base64.b64encode(img_bytes).decode("utf-8")
            except Exception:
                pass

        result = {"type": "plotly", "figure": clean_dict}
        if png_b64:
            result["image"] = f"data:image/png;base64,{png_b64}"
        return result

    # 5. Last fallback: check _png_bytes or to_image on the object
    if hasattr(chart_obj, "_png_bytes") and getattr(chart_obj, "_png_bytes"):
        b64 = base64.b64encode(getattr(chart_obj, "_png_bytes")).decode("utf-8")
        return {"type": "image", "data": f"data:image/png;base64,{b64}"}

    if hasattr(chart_obj, "to_image") and callable(chart_obj.to_image):
        try:
            img_bytes = chart_obj.to_image(format="png", width=900, height=450)
            if img_bytes:
                b64 = base64.b64encode(img_bytes).decode("utf-8")
                return {"type": "image", "data": f"data:image/png;base64,{b64}"}
        except Exception:
            pass

    return {"type": "unknown"}


def _create_fallback_visualization(df: pd.DataFrame | None) -> Any:
    """Creates a high-clarity empirical visualization (Plotly or Matplotlib) when no turn chart was generated."""
    if df is None or len(df) == 0:
        return None
    try:
        if px is not None:
            num_cols = df.select_dtypes(include=["number"]).columns.tolist()
            cat_cols = []
            for c in df.select_dtypes(include=["object", "category", "string"]).columns:
                if str(c).lower().endswith("id"):
                    continue
                try:
                    if df[c].nunique() > 1:
                        cat_cols.append(c)
                except TypeError:
                    continue

            if cat_cols and num_cols:
                cat = cat_cols[0]
                num = num_cols[0]
                top_cats = df[cat].value_counts().head(8).index
                sub = df[df[cat].isin(top_cats)]
                avg = sub.groupby(cat, as_index=False)[num].mean().sort_values(by=num, ascending=False)
                fig = px.bar(
                    avg,
                    x=cat,
                    y=num,
                    title=f"Empirical Baseline: Average {num} by {cat}",
                    color=num,
                    color_continuous_scale="Blues",
                )
                try:
                    fig._png_bytes = fig.to_image(format="png", width=900, height=450)
                except Exception:
                    pass
                return fig
            elif len(num_cols) >= 2:
                subset_cols = num_cols[:5]
                means = df[subset_cols].mean().reset_index()
                means.columns = ["Metric", "Mean_Value"]
                fig = px.bar(
                    means,
                    x="Metric",
                    y="Mean_Value",
                    title="Dataset Numeric Baseline Averages",
                    color="Mean_Value",
                    color_continuous_scale="Blues",
                )
                try:
                    fig._png_bytes = fig.to_image(format="png", width=900, height=450)
                except Exception:
                    pass
                return fig
    except Exception:
        pass

    # Matplotlib PNG bytes fallback
    try:
        return _generate_fallback_chart(df)
    except Exception:
        return None


def _is_substantive_report(content: str) -> bool:
    """Checks if response is an executive report rather than intermediate error."""
    return bool(content and len(content.strip()) > 40 and not content.strip().startswith("⚠️"))


# ────────────────────────────────────────────────────────────
# Web & API Routes
# ────────────────────────────────────────────────────────────
@app.route("/")
def index():
    """Serves the main single-page web interface."""
    return render_template("index.html")


@app.route("/api/session", methods=["GET"])
def get_session_state():
    """Returns the current state, loaded tables info, and chat log for the session."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)

    dfs = sess.get("dfs") or {}
    loaded = len(dfs) > 0
    profile = sess.get("profile") or {}

    tables_summary = []
    for name, d in dfs.items():
        mem_mb = round(d.memory_usage(deep=True).sum() / 1_048_576, 2)
        tables_summary.append({
            "name": name,
            "rows": len(d),
            "columns": len(d.columns),
            "columns_list": list(d.columns),
            "memory_mb": mem_mb,
        })

    # Return client-safe chat log with cleaned charts
    client_chat_log = []
    for entry in sess.get("chat_log", []):
        raw_cc = entry.get("client_charts", [])
        cleaned_cc = []
        if raw_cc:
            for c in raw_cc:
                clean_item = _clean_plotly_dict(c)
                if isinstance(clean_item, dict) and clean_item.get("type") != "unknown":
                    cleaned_cc.append(clean_item)

        client_chat_log.append({
            "role": entry.get("role"),
            "content": entry.get("content"),
            "charts": cleaned_cc,
            "code": entry.get("code", []),
            "timestamp": entry.get("timestamp", ""),
        })

    return jsonify({
        "session_id": session_id,
        "loaded": loaded,
        "is_multi_dataset": profile.get("is_multi_dataset", len(dfs) > 1),
        "dataset_names": sess.get("dataset_names", []),
        "tables": tables_summary,
        "profile": profile,
        "is_truncated": sess.get("is_truncated", False),
        "chat_log": client_chat_log,
    })


# ---------------------------------------------------------------------------
# Dataset-aware suggested questions
# ---------------------------------------------------------------------------

_SUGGESTION_LINE_PREFIX = re.compile(r"^\s*(?:[-*•]|\d+\s*[.)])\s*")


# Remove numbering, bullets and stray quotes from free-form model output
def _parse_suggestion_lines(raw: str) -> list[str]:
    if not raw:
        return []

    text = str(raw).strip()
    lines = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            lines = [str(item) for item in parsed]
        elif isinstance(parsed, dict) and isinstance(parsed.get("questions"), list):
            lines = [str(item) for item in parsed["questions"]]
    except Exception:
        lines = None
    if lines is None:
        lines = text.splitlines()

    questions = []
    seen = set()
    for line in lines:
        clean = _SUGGESTION_LINE_PREFIX.sub("", str(line).strip())
        clean = clean.strip().strip('"').strip("'").strip()
        clean = re.sub(r"\s+", " ", clean)
        if len(clean) < 10 or len(clean) > 240:
            continue
        lowered = clean.lower()
        if lowered.startswith(("question", "here are", "suggestions")):
            continue
        if not clean.endswith("?"):
            clean = clean.rstrip(".") + "?"
        if lowered in seen:
            continue
        seen.add(lowered)
        questions.append(clean)
    return questions


# Pick a fitting icon based on the intent of the generated question
def _suggestion_icon(question: str) -> str:
    q = question.lower()
    if any(w in q for w in ("missing", "null", "duplicate", "data quality", "clean", "invalid")):
        return "🧹"
    if any(w in q for w in ("trend", "over time", "month", "year", "quarter", "growth", "changed", "evolved")):
        return "📈"
    if any(w in q for w in ("outlier", "distribution", "anomal", "extreme", "skew")):
        return "🔍"
    if any(w in q for w in ("correlation", "relationship", " vs ", "versus", "drive", "affect")):
        return "🔗"
    if any(w in q for w in ("compare", "segment", "across", "combination", "rank", "top", "share")):
        return "📊"
    return "✨"


# Convert raw question strings into chip-ready items
def _format_suggestion_items(questions: list[str]) -> list[dict]:
    items = []
    seen = set()
    for question in questions or []:
        text = str(question).strip()
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        label = text if len(text) <= 80 else text[:77].rstrip() + "..."
        items.append({"icon": _suggestion_icon(text), "label": label, "prompt": text})
        if len(items) >= 6:
            break
    return items


# Build a compact, privacy-safe profile summary for the model (no raw rows)
def _build_suggestion_prompt(sess: dict, dataset_name: str) -> str:
    dfs = sess.get("dfs") or {}
    df = dfs.get(dataset_name)
    profile = sess.get("profile") or {}
    table_profile = (profile.get("datasets") or {}).get(dataset_name) or profile
    columns = table_profile.get("columns") or {}

    lines = []
    for col_name, info in list(columns.items())[:40]:
        info = info or {}
        detail = [
            str(info.get("dtype", "")),
            f"{info.get('n_unique', '?')} unique",
            f"{info.get('null_pct', 0)}% missing",
        ]
        stats = info.get("stats") or {}
        if stats:
            stat_bits = []
            if "min" in stats and "max" in stats:
                stat_bits.append(f"range {stats['min']} to {stats['max']}")
            if "mean" in stats:
                stat_bits.append(f"mean {stats['mean']}")
            if stat_bits:
                detail.append(", ".join(stat_bits))
        top = info.get("categories") or list((info.get("top_values_by_row_count") or {}).keys())
        if top:
            detail.append("values: " + ", ".join(str(v) for v in top[:6]))
        lines.append(f"- {col_name}: " + " | ".join(detail))

    shape = table_profile.get("shape") or {}
    rows = shape.get("rows", len(df) if df is not None else "?")
    cols_count = shape.get("columns", len(df.columns) if df is not None else "?")

    return (
        f"DATASET: {dataset_name}\n"
        f"SHAPE: {rows} rows x {cols_count} columns\n"
        f"COLUMNS:\n" + "\n".join(lines) + "\n"
    )


# Ask the configured model for dataset-specific questions; raises on total failure
def _generate_llm_questions(prompt: str) -> list[str]:
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        return []

    from groq import Groq

    client = Groq(api_key=api_key)
    system_prompt = (
        "You are a senior data analyst. Given a dataset profile, write questions that a real "
        "user of this data would ask to get value from it. Use the exact column names. Be specific "
        "to this dataset's domain and observed values. Vary the intent: segment rankings, time "
        "trends, relationships, outliers, and data quality. Never write generic questions. "
        "Return one question per line, no numbering, no bullets, no quotes, under 120 characters."
    )

    last_error = None
    for model in DEFAULT_MODELS:
        try:
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.5,
                max_tokens=400,
            )
            content = ""
            if response.choices:
                content = response.choices[0].message.content or ""
            questions = _parse_suggestion_lines(content)
            if questions:
                return questions
        except Exception as exc:  # try the next model
            last_error = exc

    if last_error is not None:
        raise last_error
    return []


@app.route("/api/suggestions", methods=["POST"])
def api_suggestions():
    """Generate (and cache) dataset-specific question suggestions via the model."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)

    payload = request.get_json(silent=True) or {}
    dataset_name = payload.get("dataset") or sess.get("dataset_name") or ""

    dfs = sess.get("dfs") or {}
    if not dfs:
        return jsonify({"questions": [], "cached": False})
    if dataset_name not in dfs:
        dataset_name = next(iter(dfs))

    df = dfs[dataset_name]
    signature = "|".join([
        str(dataset_name),
        str(len(df)),
        str(len(df.columns)),
        ",".join(sorted(str(c) for c in df.columns)),
    ])

    with SESSION_LOCK:
        cache = sess.get("suggestions_cache")
        if not isinstance(cache, dict):
            cache = {}
            sess["suggestions_cache"] = cache
        if signature in cache:
            return jsonify({"questions": cache[signature], "cached": True})
        if sess.get("suggestions_pending") == signature:
            return jsonify({"questions": [], "cached": False})
        sess["suggestions_pending"] = signature

    try:
        prompt = _build_suggestion_prompt(sess, dataset_name)
        raw_questions = _generate_llm_questions(prompt)
        questions = _format_suggestion_items(raw_questions)
        if questions:
            with SESSION_LOCK:
                sess.setdefault("suggestions_cache", {})[signature] = questions
        return jsonify({"questions": questions, "cached": False})
    except Exception as exc:
        print(f"[Warning] Suggested question generation failed: {exc}", file=sys.stderr)
        return jsonify({"questions": [], "cached": False})
    finally:
        with SESSION_LOCK:
            if sess.get("suggestions_pending") == signature:
                sess["suggestions_pending"] = None


@app.route("/api/upload", methods=["POST"])
def upload_datasets():
    """Handles multi-file dataset upload and profiling."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)

    uploaded_files = request.files.getlist("files")
    if not uploaded_files:
        return jsonify({"error": "No files provided in upload request."}), 400

    buffers = []
    for f in uploaded_files:
        if not f.filename:
            continue
        content = f.read()
        buffers.append(NamedBytesIO(content, f.filename))

    if not buffers:
        return jsonify({"error": "Uploaded files were empty."}), 400

    try:
        loaded_dict = load_multiple_files(buffers)
        dfs = {name: pair[0] for name, pair in loaded_dict.items()}
        truncations = {name: pair[1] for name, pair in loaded_dict.items()}

        if not dfs:
            return jsonify({"error": "Could not parse any dataset tables from uploaded files."}), 400

        profile = profile_datasets(dfs, truncations)
        namespace = create_namespace(dfs)
        agent = CSVInsightAgent()

        with SESSION_LOCK:
            # Signal any running agent thread to abort — data is being replaced
            old_cancel = sess.get("cancel_event")
            if old_cancel and isinstance(old_cancel, threading.Event):
                old_cancel.set()

            sess["dfs"] = dfs
            sess["df"] = next(iter(dfs.values())) if dfs else None
            sess["dataset_names"] = list(dfs.keys())
            sess["dataset_name"] = (
                ", ".join(dfs.keys()) if len(dfs) > 1 else next(iter(dfs.keys()))
            )
            sess["profile"] = profile
            sess["namespace"] = namespace
            sess["agent"] = agent
            sess["history"] = None
            sess["chat_log"] = []
            sess["raw_charts"] = []
            sess["is_truncated"] = any(truncations.values())
            # Fresh cancel event for the new data context
            sess["cancel_event"] = threading.Event()

        save_session(session_id)

        tables_summary = []
        for name, d in dfs.items():
            mem_mb = round(d.memory_usage(deep=True).sum() / 1_048_576, 2)
            # Sample preview up to 50 rows
            sample_slice = d.head(50).copy()
            for col in sample_slice.select_dtypes(include=["category"]).columns:
                sample_slice[col] = sample_slice[col].astype(str)
            sample_df = sample_slice.fillna("")
            tables_summary.append({
                "name": name,
                "rows": len(d),
                "columns": len(d.columns),
                "columns_list": list(d.columns),
                "memory_mb": mem_mb,
                "preview_rows": sample_df.to_dict(orient="records"),
            })

        return jsonify({
            "success": True,
            "session_id": session_id,
            "dataset_names": sess["dataset_names"],
            "tables": tables_summary,
            "profile": profile,
            "is_multi_dataset": profile.get("is_multi_dataset", len(dfs) > 1),
            "is_truncated": sess["is_truncated"],
        })

    except Exception as e:
        return jsonify({"error": f"Failed to load datasets: {e!s}"}), 500


@app.route("/api/dataset/<path:table_name>", methods=["DELETE"])
def delete_dataset(table_name: str):
    """Deletes a specific dataset table from the session."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)

    dfs = sess.get("dfs") or {}
    if table_name not in dfs:
        return jsonify({"error": f"Table '{table_name}' not found."}), 404

    with SESSION_LOCK:
        del dfs[table_name]
        if not dfs:
            # All tables deleted - full clear
            sess["dfs"] = {}
            sess["df"] = None
            sess["dataset_names"] = []
            sess["dataset_name"] = ""
            sess["profile"] = {}
            sess["namespace"] = None
            sess["is_truncated"] = False
        else:
            sess["dfs"] = dfs
            sess["df"] = next(iter(dfs.values()))
            sess["dataset_names"] = list(dfs.keys())
            sess["dataset_name"] = (
                ", ".join(dfs.keys()) if len(dfs) > 1 else next(iter(dfs.keys()))
            )
            # Re-profile remaining tables
            sess["profile"] = profile_datasets(dfs, {})
            sess["namespace"] = create_namespace(dfs)

    save_session(session_id)

    # Summarize remaining tables
    tables_summary = []
    for name, d in dfs.items():
        mem_mb = round(d.memory_usage(deep=True).sum() / 1_048_576, 2)
        tables_summary.append({
            "name": name,
            "rows": len(d),
            "columns": len(d.columns),
            "columns_list": list(d.columns),
            "memory_mb": mem_mb,
        })

    return jsonify({
        "success": True,
        "remaining_count": len(dfs),
        "tables": tables_summary,
        "profile": sess.get("profile", {}),
        "is_multi_dataset": sess.get("profile", {}).get("is_multi_dataset", len(dfs) > 1) if dfs else False,
    })


def _filter_table_df(df: pd.DataFrame, search: str) -> pd.DataFrame:
    """Case-insensitive, any-column substring filter shared by the explorer and CSV export."""
    if not search:
        return df
    mask = df.astype(str).apply(lambda row: row.str.lower().str.contains(search, regex=False)).any(axis=1)
    return df[mask]


@app.route("/api/table/<path:table_name>", methods=["GET"])
def get_table_data(table_name: str):
    """Returns paginated preview rows and stats for a specific loaded dataset."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)

    dfs = sess.get("dfs") or {}
    if table_name not in dfs:
        return jsonify({"error": f"Table '{table_name}' not found in active session."}), 404

    df = dfs[table_name]
    page = max(1, int(request.args.get("page", 1)))
    page_size = min(100, max(5, int(request.args.get("page_size", 25))))
    search = request.args.get("search", "").strip().lower()

    filtered_df = _filter_table_df(df, search)

    total_filtered = len(filtered_df)
    total_pages = max(1, (total_filtered + page_size - 1) // page_size)
    page = min(page, total_pages)

    start_idx = (page - 1) * page_size
    end_idx = start_idx + page_size
    page_slice = filtered_df.iloc[start_idx:end_idx].copy()
    for col in page_slice.select_dtypes(include=["category"]).columns:
        page_slice[col] = page_slice[col].astype(str)
    page_slice = page_slice.fillna("")

    return jsonify({
        "table_name": table_name,
        "total_rows": len(df),
        "total_filtered": total_filtered,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "columns": list(df.columns),
        "dtypes": {col: str(dtype) for col, dtype in df.dtypes.items()},
        "rows": page_slice.to_dict(orient="records"),
    })


@app.route("/api/export/table-csv", methods=["GET"])
def export_table_csv():
    """Downloads the currently filtered table as a UTF-8 CSV file (Excel-friendly BOM)."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)

    table_name = request.args.get("table", "").strip()
    if not table_name:
        return jsonify({"error": "No table specified for CSV export."}), 400

    dfs = sess.get("dfs") or {}
    if table_name not in dfs:
        return jsonify({"error": f"Table '{table_name}' not found in active session."}), 404

    df = dfs[table_name]
    search = request.args.get("search", "").strip().lower()

    try:
        filtered_df = _filter_table_df(df, search)
        # utf-8-sig adds a BOM so Excel opens unicode CSVs correctly
        csv_bytes = filtered_df.to_csv(index=False).encode("utf-8-sig")
        base = os.path.splitext(table_name)[0] or "dataset"
        filename = f"{base}_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        return Response(
            csv_bytes,
            mimetype="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    except Exception as e:
        return jsonify({"error": f"Failed to export CSV: {e!s}"}), 500


@app.route("/api/chat", methods=["POST"])
def chat_stream():
    """
    Server-Sent Events (SSE) streaming endpoint for agent questions.
    Streams live steps: reasoning -> code generated -> execution -> synthesis -> final answer & charts.
    """
    session_id = get_session_id_from_request()
    sess = get_session(session_id)

    if not sess.get("dfs") or not sess.get("agent"):
        return jsonify({"error": "No datasets loaded. Please upload a dataset first."}), 400

    data = request.get_json(silent=True) or {}
    user_question = data.get("question", "").strip()
    if not user_question:
        return jsonify({"error": "No question provided."}), 400

    # Record user message in chat log
    user_entry = {
        "role": "user",
        "content": user_question,
        "timestamp": datetime.now().strftime("%I:%M %p"),
    }
    sess["chat_log"].append(user_entry)

    event_queue: queue.Queue = queue.Queue()
    # Snapshot cancellation event and execution context for thread safety
    cancel_event: threading.Event = sess.get("cancel_event") or threading.Event()
    snapshot_namespace = sess.get("namespace")
    snapshot_profile = sess.get("profile")
    snapshot_history = sess.get("history")
    snapshot_agent: CSVInsightAgent | None = sess.get("agent")

    def agent_worker():
        def on_agent_status(event: str, d: dict):
            # Check if this analysis has been cancelled by a new upload
            if cancel_event.is_set():
                return

            step = d.get("step", 1)
            phase = d.get("phase", "planning")
            is_retry = d.get("is_retry", False)
            model = d.get("model", "")
            short_model = model.split("/")[-1] if model else ""

            if event == "model_calling":
                if is_retry:
                    msg = f"Switching to fallback model: {short_model} (Step {step})..."
                elif phase == "synthesis":
                    msg = f"Synthesizing Executive Report (Step {step})..."
                else:
                    msg = f"Reasoning & Planning Analysis with {short_model} (Step {step})..."
                event_queue.put({"type": "status", "stage": "reasoning", "message": msg, "step": step, "model": short_model})

            elif event == "code_generated":
                code = d.get("code", "")
                event_queue.put({
                    "type": "code",
                    "step": step,
                    "code": code,
                    "message": f"Generated Python script for Step {step}",
                })

            elif event == "code_executing":
                event_queue.put({
                    "type": "status",
                    "stage": "executing",
                    "message": f"Executing Step {step} script in isolated sandbox...",
                    "step": step,
                })

            elif event == "code_executed":
                success = d.get("success", False)
                stdout = d.get("stdout", "")
                has_chart = d.get("has_chart", False)
                is_plotly = d.get("is_plotly", False)
                err = d.get("error", "")
                event_queue.put({
                    "type": "execution",
                    "step": step,
                    "success": success,
                    "stdout": stdout[:800] if stdout else "",
                    "has_chart": has_chart,
                    "is_plotly": is_plotly,
                    "error": err[:300] if err else None,
                })

            elif event == "synthesis_start":
                event_queue.put({
                    "type": "status",
                    "stage": "synthesis",
                    "message": "Formulating 5-section executive intelligence briefing...",
                })

            elif event == "completed":
                event_queue.put({
                    "type": "status",
                    "stage": "completed",
                    "message": "Analysis complete!",
                })

        try:
            # Check cancellation before starting
            if cancel_event.is_set():
                event_queue.put({"type": "error", "error": "Analysis cancelled — new dataset was uploaded."})
                event_queue.put(None)
                return

            agent = snapshot_agent
            if agent is None:
                event_queue.put({"type": "error", "error": "No agent available. Please re-upload the dataset."})
                event_queue.put(None)
                return

            result = agent.run_turn(
                user_question=user_question,
                profile_dict=snapshot_profile,
                namespace=snapshot_namespace,
                history=snapshot_history,
                status_callback=on_agent_status,
                cancel_event=cancel_event,
            )

            # Check cancellation after agent finishes — discard stale results
            if cancel_event.is_set():
                event_queue.put({"type": "error", "error": "Analysis stopped by user."})
                event_queue.put(None)
                return

            sess["history"] = result.get("history")

            raw_charts = result.get("charts", [])

            # Fallback visualization: If no chart was generated during this turn, generate an empirical
            # exploratory visualization from the dataset so the web app and PDF report maintain 100% parity!
            if not raw_charts:
                target_df = sess.get("df")
                if target_df is None and sess.get("dfs"):
                    target_df = next(iter(sess["dfs"].values()), None)
                if target_df is not None and len(target_df) > 0:
                    fb_chart = _create_fallback_visualization(target_df)
                    if fb_chart is not None:
                        raw_charts = [fb_chart]

            # Final cancellation check before writing results to session
            if cancel_event.is_set():
                event_queue.put({"type": "error", "error": "Analysis stopped by user."})
                event_queue.put(None)
                return

            client_charts = [_serialize_chart_for_client(c) for c in raw_charts]
            client_charts = [c for c in client_charts if c.get("type") != "unknown"]
            sess["raw_charts"].extend(raw_charts)

            agent_entry = {
                "role": "agent",
                "content": result.get("answer", ""),
                "client_charts": client_charts,
                "code": result.get("executed_code", []),
                "timestamp": datetime.now().strftime("%I:%M %p"),
            }
            sess["chat_log"].append(agent_entry)

            event_queue.put({
                "type": "final_answer",
                "answer": result.get("answer", ""),
                "charts": client_charts,
                "code": result.get("executed_code", []),
            })

        except Exception as e:
            err_msg = f"Analysis error: {e!s}"
            traceback.print_exc()
            sess["chat_log"].append({
                "role": "agent",
                "content": f"⚠️ {err_msg}",
                "client_charts": [],
                "code": [],
                "timestamp": datetime.now().strftime("%I:%M %p"),
            })
            event_queue.put({"type": "error", "error": err_msg})

        finally:
            save_session(session_id)
            event_queue.put(None)

    threading.Thread(target=agent_worker, daemon=True).start()

    def generate_events():
        while True:
            try:
                item = event_queue.get(timeout=45)
                if item is None:
                    yield f"data: {_safe_json_dumps({'type': 'done'})}\n\n"
                    break
                try:
                    payload = _safe_json_dumps(item)
                    yield f"data: {payload}\n\n"
                except Exception as ser_err:
                    print(f"Error serializing SSE event: {ser_err}")
                    if isinstance(item, dict) and item.get("type") == "final_answer":
                        safe_item = {
                            "type": "final_answer",
                            "answer": item.get("answer", ""),
                            "charts": [],
                            "code": item.get("code", []),
                        }
                        yield f"data: {_safe_json_dumps(safe_item)}\n\n"
                    else:
                        yield f"data: {_safe_json_dumps({'type': 'error', 'error': 'Serialization error'})}\n\n"
            except queue.Empty:
                yield ": keepalive\n\n"

    return Response(
        generate_events(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/chat/stop", methods=["POST"])
def chat_stop():
    """Signals the active agent worker thread to stop execution."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)
    with SESSION_LOCK:
        cancel_event = sess.get("cancel_event")
        if cancel_event and isinstance(cancel_event, threading.Event):
            cancel_event.set()
    return jsonify({"success": True, "message": "Execution stopped."})


@app.route("/api/export/check", methods=["GET"])
def export_check():
    """Validates whether a session has dataset/analysis data ready for export."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)
    export_type = request.args.get("type", "pdf")

    dfs = sess.get("dfs") or {}
    chat_log = sess.get("chat_log", [])
    valid_responses = [
        e for e in chat_log
        if e.get("role") in ("agent", "assistant") and _is_substantive_report(e.get("content", ""))
    ]

    if not dfs and not valid_responses:
        return jsonify({
            "ok": False,
            "error": "No dataset or completed intelligence analysis available for export. Please upload a dataset first.",
        }), 400

    return jsonify({
        "ok": True,
        "type": export_type,
        "dataset_name": sess.get("dataset_name") or "dataset.csv",
        "has_analysis": bool(valid_responses),
    })


@app.route("/api/export/pdf", methods=["POST", "GET"])
def export_pdf():
    """Generates and downloads the formal 5-section executive PDF report."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)

    chat_log = sess.get("chat_log", [])
    valid_responses = [
        e for e in chat_log
        if e.get("role") in ("agent", "assistant") and _is_substantive_report(e.get("content", ""))
    ]

    all_questions = []
    agent_answers = []
    all_code = []

    if not valid_responses:
        if not sess.get("dfs"):
            return jsonify({"error": "No completed intelligence analysis or dataset available to generate a PDF report."}), 400
        combined_question = "Comprehensive Dataset Profile & Baseline Audit"
        full_answer = f"# Dataset Baseline Audit\n\nAutomatically audited schemas and baseline feature distributions for {sess.get('dataset_name', 'dataset')}."
    else:
        for entry in chat_log:
            if entry.get("role") == "user":
                all_questions.append(entry.get("content", ""))
            elif entry.get("role") in ("agent", "assistant"):
                if _is_substantive_report(entry.get("content", "")):
                    agent_answers.append(entry.get("content", ""))
                if entry.get("code"):
                    all_code.extend(entry.get("code"))

        combined_question = " | ".join(all_questions) if all_questions else "Comprehensive Dataset Analysis"

        if len(agent_answers) > 1 and len(all_questions) == len(agent_answers):
            parts = [f"# Investigation Part {idx}: {q}\n\n{ans}" for idx, (q, ans) in enumerate(zip(all_questions, agent_answers), 1)]
            full_answer = "\n\n---\n\n".join(parts)
        elif agent_answers:
            full_answer = "\n\n---\n\n".join(agent_answers)
        else:
            full_answer = valid_responses[-1].get("content", "")

    try:
        pdf_bytes = generate_pdf_report(
            dataset_name=sess.get("dataset_name") or "dataset.csv",
            profile_dict=sess.get("profile") or {},
            user_question=combined_question,
            agent_answer=full_answer,
            charts=sess.get("raw_charts") if sess.get("raw_charts") else None,
            executed_code=all_code if all_code else None,
            df=sess.get("df"),
        )

        filename = f"csv_insight_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
        resp = send_file(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
        )
        resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        resp.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
        return resp
    except Exception as e:
        return jsonify({"error": f"Failed to generate PDF: {e!s}"}), 500


@app.route("/api/export/notebook", methods=["POST", "GET"])
def export_notebook():
    """Generates and downloads the reproducible Jupyter Notebook (.ipynb)."""
    session_id = get_session_id_from_request()
    sess = get_session(session_id)

    dfs = sess.get("dfs") or {}
    if not dfs:
        return jsonify({"error": "No dataset loaded to export into a notebook."}), 400

    chat_log = sess.get("chat_log", [])

    try:
        target_names = sess.get("dataset_names") or [sess.get("dataset_name") or "dataset.csv"]
        nb_chat_log = []
        for e in chat_log:
            entry_copy = dict(e)
            if e.get("role") in ("agent", "assistant"):
                entry_copy["charts"] = sess.get("raw_charts", [])
            nb_chat_log.append(entry_copy)

        nb_json = generate_jupyter_notebook(
            dataset_names=target_names,
            chat_log=nb_chat_log,
            profile_dict=sess.get("profile"),
        )

        filename = f"csv_insight_notebook_{datetime.now().strftime('%Y%m%d_%H%M%S')}.ipynb"
        return Response(
            nb_json,
            mimetype="application/x-ipynb+json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    except Exception as e:
        return jsonify({"error": f"Failed to prepare notebook: {e!s}"}), 500


@app.route("/api/reset", methods=["POST"])
def reset_session():
    """Clears active session memory, dataframes, and history."""
    session_id = get_session_id_from_request()
    with SESSION_LOCK:
        if session_id in SESSION_STORE:
            del SESSION_STORE[session_id]

    # Delete disk cache file
    path = _get_session_path(session_id)
    if os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass

    return jsonify({"success": True, "message": "Session reset successfully."})


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", 5000))
    print(f"\n=======================================================")
    print(f"🚀 CSV Insight Agent Web Server running at:")
    print(f"👉 http://{host}:{port}")
    print(f"=======================================================\n")
    app.run(host=host, port=port, debug=True)
