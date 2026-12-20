"""``sims4-tc-mcp`` FastMCP server.

Exposes 15 strongly-typed tools for building, inspecting, packaging and
debugging The Sims 4 script mods and total conversions.

Run with ``sims4-tc-mcp`` (stdio transport) or
``uv run mcp dev src/sims4_mcp/server.py``.

For a remote (LAN) setup, run the HTTP transport on the game machine::

    SIMS4_MCP_TRANSPORT=streamable-http \\
    SIMS4_MCP_HOST=0.0.0.0 SIMS4_MCP_PORT=7348 \\
    SIMS4_MCP_AUTH_TOKEN=<secret> uv run sims4-tc-mcp

Clients then connect with ``Authorization: Bearer <secret>``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Literal, Optional

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field

from . import config, setup as _setup_mod
from .bridge_builder import build_all as _build_st_artifacts
from .catalog.patcher import batch_create_catalog_overrides as _batch_overrides
from .catalog.patcher import inspect_catalog_resource
from .crypto.fnv import format_hash
from .dbpf.package import PackageError, parse_package, read_package
from .dbpf.retail import (
    COMPRESSION_DELETED as _COMPRESSION_DELETED,
    decompress_payload as _retail_decompress,
    parse_retail_stbl_v5 as _parse_retail_stbl,
    read_retail_index as _read_retail_index,
)
from .live_bridge.bridge import bridge_command as _bridge_command
from .live_bridge.diagnostics import analyze_last_exception as _analyze
from .live_bridge.session_client import get_bridge_client
from .models import TGI, TYPE_CASP, TYPE_COBJ, TYPE_OBJD, TYPE_SIMDATA, TYPE_STBL
from .project import compile_tuning as _compile_tuning
from .project import build_project, write_project_package
from .pyengine import astindex, injector, packager
from .pyengine.gatekeeper import check_source
from .roleplay.cards import build_cas_blueprint, find_character_card
from .simdata.simdata import parse_simdata
from .stbl.dictionary import create_dictionary
from .stbl.stbl import parse_stbl
from .tdesc import tdesc as _tdesc_mod
from .tuning import catalog, indexer
from .tuning.indexer import build_index as _build_tuning_index

mcp = MCPServer(
    "sims4-tc-mcp",
    instructions=(
        "Tools for The Sims 4 script mods and total conversions: FNV "
        "hashing, DBPF .package I/O, TDESC schemas, SimData compilation, "
        "vanilla tuning search + dependency graph, game Python API search, "
        "Python 3.7 validation/packaging, catalog flag patching, live "
        "bridge and crash diagnostics."),
    version="0.1.0",
)

# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------

_JSON_TYPES = (dict, list, str, int, float, bool, type(None))


def _dumps(value) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def _entry_summary(entry, decode: bool = True) -> dict:
    tgi = entry.tgi
    info: dict = {
        "tgi": str(tgi),
        "type": tgi.type_name,
        "compressed_size": entry.compressed_size,
        "file_size": entry.file_size,
        "compressed": entry.compressed_size != entry.file_size,
        "name": entry.name,
    }
    if not decode:
        return info
    try:
        if tgi.type == TYPE_STBL:
            try:
                stbl = parse_stbl(entry.data)
                info["stbl_language"] = stbl.language
                info["stbl_strings"] = len(stbl.entries)
                sample = stbl.entries[0].text if stbl.entries else ""
                info["stbl_sample"] = sample[:80]
            except Exception:  # noqa: BLE001 - fall back to retail STBL v5
                stbl_v5 = _parse_retail_stbl(entry.data)
                info["stbl_version"] = 5
                info["stbl_strings"] = len(stbl_v5)
                sample = next(iter(stbl_v5.values()), "")
                info["stbl_sample"] = sample[:80]
        elif tgi.is_tuning:
            from lxml import etree
            root = etree.fromstring(entry.data)
            info["tuning_class"] = etree.QName(root).localname
            info["tuning_name"] = root.get("n")
            info["string_key"] = root.get("s")
        elif tgi.type in (TYPE_CASP, TYPE_COBJ, TYPE_OBJD):
            info["catalog"] = inspect_catalog_resource(entry.data, tgi.type)
    except Exception as e:  # noqa: BLE001 - summaries are best-effort
        info["decode_error"] = f"{type(e).__name__}: {e}"
    return info


def _decode_resource(tgi: TGI, data: bytes) -> dict:
    """Return a JSON-safe, human-readable payload for one resource."""
    if tgi.type == TYPE_STBL:
        try:
            stbl = parse_stbl(data)
            return {"format": "STBL", "language": stbl.language,
                    "strings": stbl.as_dict()}
        except Exception:  # noqa: BLE001 - fall back to retail STBL v5
            stbl_v5 = _parse_retail_stbl(data)
            return {"format": "STBL", "version": 5,
                    "strings": {f"0x{k:08X}": v for k, v in stbl_v5.items()}}
    if tgi.type == TYPE_SIMDATA:
        sim = parse_simdata(data)
        return {"format": "SimData",
                "tables": [t.as_dict() for t in sim.tables]}
    if tgi.type in (TYPE_CASP, TYPE_COBJ, TYPE_OBJD):
        if tgi.type == TYPE_CASP:
            try:
                from ts4_extract.casp import parse_casp_metadata  # type: ignore[import-not-found]
                return {"format": "CASP", "data": parse_casp_metadata(data)}
            except Exception:
                pass
        try:
            return {"format": "Catalog",
                    "data": inspect_catalog_resource(data, tgi.type)}
        except Exception as exc:  # noqa: BLE001 - fall back to raw preview
            preview = base64.b64encode(data[:256]).decode("ascii")
            return {"format": "Binary", "size": len(data),
                    "base64_preview": preview,
                    "decode_error": f"{type(exc).__name__}: {exc}"}
    if tgi.is_tuning:
        try:
            return {"format": "TuningXML",
                    "xml": data.decode("utf-8", errors="replace")}
        except UnicodeDecodeError:
            pass
    if data.lstrip().startswith(b"<"):
        return {"format": "XML", "xml": data.decode("utf-8",
                                                    errors="replace")}
    preview = base64.b64encode(data[:256]).decode("ascii")
    return {"format": "Binary", "size": len(data),
            "base64_preview": preview}


# ---------------------------------------------------------------------------
# 1. hash_fnv
# ---------------------------------------------------------------------------

@mcp.tool()
def hash_fnv(text: str, bits: Literal[24, 32, 64] = 64,
             high_bit: bool = True) -> dict:
    """Hash a string with FNV-1 (Sims 4 resource/tuning convention).

    Returns decimal, hex and TGI-instance representations.  STBL keys use
    bits=32, high_bit=True; custom tuning instances use bits=64.
    """
    return format_hash(text, bits, high_bit).as_dict()


# ---------------------------------------------------------------------------
# 2. inspect_package
# ---------------------------------------------------------------------------

@mcp.tool()
def inspect_package(package_path: str,
                    resource_type: Optional[str] = None,
                    limit: int = 200) -> dict:
    """List TGI entries in a .package with optional type filter & limit."""
    pkg = read_package(package_path)
    entries = []
    rt_filter = resource_type.strip().lower() if resource_type else None
    matched = 0
    for e in pkg.entries:
        if rt_filter:
            tname = e.tgi.type_name.lower()
            thex = f"0x{e.tgi.type:08x}"
            norm_rt = rt_filter.removeprefix("0x").zfill(8)
            if rt_filter not in tname and rt_filter != thex and norm_rt != thex[2:]:
                continue
        matched += 1
        if limit <= 0 or len(entries) < limit:
            entries.append(_entry_summary(e))
    return {"package": package_path, "index_version": pkg.index_version,
            "entry_count": len(pkg.entries), "matched_count": matched,
            "entries": entries}


# ---------------------------------------------------------------------------
# 3. extract_package_resource
# ---------------------------------------------------------------------------

@mcp.tool()
def extract_package_resource(package_path: str, tgi: str,
                             output_path: Optional[str] = None) -> dict:
    """Extract one resource by TGI and decode it (XML/STBL/SimData/catalog)."""
    key = TGI.from_string(tgi)
    raw_data: Optional[bytes] = None
    available: list[str] = []
    try:
        pkg = read_package(package_path)
        entry = pkg.find(key)
        if entry is None:
            return {"found": False, "tgi": str(key),
                    "available": [str(e.tgi) for e in pkg.entries[:50]]}
        raw_data = entry.data
    except Exception:
        from .dbpf.retail import (
            COMPRESSION_DELETED,
            decompress_payload,
            read_retail_index,
        )
        entries = read_retail_index(package_path)
        hit = None
        for e in entries:
            if e.compression == COMPRESSION_DELETED:
                continue
            if len(available) < 50:
                available.append(str(e.tgi))
            if e.tgi == key:
                hit = e
                break
        if hit is None:
            return {"found": False, "tgi": str(key), "available": available}
        with Path(package_path).open("rb") as fh:
            fh.seek(hit.position)
            stored = fh.read(hit.size)
        raw_data = decompress_payload(stored, hit.compression, hit.size_decompressed)

    decoded = _decode_resource(key, raw_data)
    result = {"found": True, "tgi": str(key), "type": key.type_name,
              "size": len(raw_data), "decoded": decoded}
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(decoded.get("xml"), str):
            out.write_text(decoded["xml"], encoding="utf-8")
        else:
            out.write_bytes(raw_data)
        result["output_path"] = str(out)
    return result


# ---------------------------------------------------------------------------
# 4. build_package
# ---------------------------------------------------------------------------

@mcp.tool()
def build_package(output_package_path: str, project_dir: str) -> dict:
    """Compile a project dir (XML + .stbl.json + .bin/.tgi) into a package.

    Tuning XML gets companion SimData automatically when its class needs
    client-binary data.
    """
    report = write_project_package(project_dir, output_package_path)
    result = report.as_dict()
    result["output_package"] = output_package_path
    result["size"] = Path(output_package_path).stat().st_size
    return result


# ---------------------------------------------------------------------------
# 5. create_stbl_dictionary
# ---------------------------------------------------------------------------

@mcp.tool()
def create_stbl_dictionary(strings: list[dict], base_name: str,
                           generate_all_locales: bool = True,
                           output_dir: Optional[str] = None) -> dict:
    """Hash string references and write STBL resources (all 18 locales).

    Each item: {"key": "mod:thing.name", "text": "Display Name",
    "locale": "en_us"} (locale optional).
    """
    return create_dictionary(strings, base_name, generate_all_locales,
                             output_dir)


# ---------------------------------------------------------------------------
# 6. query_tdesc_schema
# ---------------------------------------------------------------------------

@mcp.tool()
def query_tdesc_schema(class_name: str) -> dict:
    """Return the tunable schema + starter XML for a tuning class."""
    schema = _tdesc_mod.query_class(class_name)
    if schema is None:
        return {"found": False, "class": class_name,
                "hint": "Set SIMS4_TDESC_DIR and run the index, or use a "
                        "bundled class: Trait, Buff, SuperInteraction, "
                        "LootActions, TestSetInstance"}
    return {"found": True, "schema": schema,
            "xml_skeleton": _tdesc_mod.xml_skeleton(class_name)}


# ---------------------------------------------------------------------------
# 7-9. Tuning index tools
# ---------------------------------------------------------------------------

@mcp.tool()
def search_vanilla_tuning(query: str,
                          class_filter: Optional[str] = None,
                          limit: int = 20) -> dict:
    """Full-text search over the indexed Maxis tuning XML database."""
    status = indexer.index_status()
    results = indexer.search(query, class_filter, limit)
    return {"index": status, "query": query, "results": results,
            "count": len(results)}


@mcp.tool()
def read_vanilla_tuning(instance_id: int) -> dict:
    """Return the complete XML of an indexed vanilla tuning."""
    result = indexer.read_tuning(instance_id)
    if result is None:
        return {"found": False, "instance": f"0x{instance_id:016X}",
                "hint": "Build the index with search_vanilla_tuning first "
                        "or check the instance id"}
    result["found"] = True
    return result


@mcp.tool()
def get_tuning_dependency_graph(
        instance_id: int,
        direction: Literal["incoming", "outgoing", "both"] = "both",
        depth: int = 2) -> dict:
    """Cross-tuning reference graph (what depends on / is used by a tuning)."""
    graph = indexer.dependency_graph(instance_id, direction, depth)
    graph["direction"] = direction
    return graph


# ---------------------------------------------------------------------------
# 10. compile_tuning_with_simdata
# ---------------------------------------------------------------------------

@mcp.tool()
def compile_tuning_with_simdata(xml_content: str,
                                output_dir: str) -> dict:
    """Validate tuning XML and compile matching 0x545AC67A SimData."""
    report = _compile_tuning(xml_content.encode("utf-8"))
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    tuning_info = report.tuning[0]
    xml_path = out / f"{tuning_info.name or format(tuning_info.instance, '016X')}.xml"
    xml_path.write_text(xml_content, encoding="utf-8")
    written.append({"kind": "tuning", "tgi": str(tuning_info.tgi),
                    "path": str(xml_path)})
    for entry in report.entries[1:]:
        bin_path = out / f"{entry.tgi.instance:016X}_{entry.tgi.type:08X}.bin"
        bin_path.write_bytes(entry.data)
        sidecar = bin_path.with_suffix(".tgi")
        sidecar.write_text(str(entry.tgi), encoding="utf-8")
        written.append({"kind": "simdata", "tgi": str(entry.tgi),
                        "path": str(bin_path)})
    return {"tuning": {"class": tuning_info.class_name,
                       "tgi": str(tuning_info.tgi),
                       "instance": f"0x{tuning_info.instance:016X}"},
            "simdata_tables": report.simdata_tables,
            "files": written, "warnings": report.warnings}


# ---------------------------------------------------------------------------
# 11. search_game_python_api
# ---------------------------------------------------------------------------

@mcp.tool()
def search_game_python_api(query: str, limit: int = 25) -> dict:
    """Search decompiled Maxis Python classes, methods and docstrings."""
    res = astindex.search(query, limit)
    res["query"] = query
    res["status"] = ("ok" if config.decompiled_scripts_dir()
                     else "unconfigured")
    return res


@mcp.tool()
def read_game_python_source(
    module_or_path: str,
    symbol: Optional[str] = None,
    max_lines: int = 200,
) -> dict:
    """Read decompiled Sims 4 Python source for a module (e.g. ui.ui_dialog_notification) or symbol."""
    return astindex.read_source(module_or_path, symbol=symbol, max_lines=max_lines)


@mcp.tool()
def decompile_game_scripts(
    game_dir: Optional[str] = None,
    output_dir: Optional[str] = None,
    backend: Literal["auto", "rust", "builtin", "pycdc", "uncompyle6"] = "auto",
    jobs: int = 4,
    force: bool = False,
    auto_index: bool = True,
    background: bool = True,
) -> dict:
    """Decompile Sims 4 Python 3.7 archives (base/core/simulation/generated.zip) and index APIs."""
    cmd_base = _setup_mod.extractor_command()
    if cmd_base is None:
        return {
            "ok": False,
            "error": "ts4-extract not found",
            "hint": "Install ts4-extract or set TS4_EXTRACT_DIR",
        }

    dest = Path(output_dir).expanduser().resolve() if output_dir else (
        Path.home() / "sims4" / "decompiled"
    )
    cmd = list(cmd_base) + [
        "--only", "scripts",
        "--decompiled-dir", str(dest),
        "--decompile-backend", backend,
        "--jobs", str(max(1, jobs)),
        "--json",
    ]
    if game_dir:
        cmd += ["--game-dir", game_dir]
    if force:
        cmd.append("--force")

    def _work() -> dict:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode not in (0, 1):
            return {
                "ok": False,
                "returncode": proc.returncode,
                "stderr": proc.stderr[-500:],
            }
        try:
            res = json.loads(proc.stdout)
        except json.JSONDecodeError:
            res = {"ok": True, "raw": proc.stdout[-500:]}
        if auto_index and dest.is_dir():
            import os
            os.environ["SIMS4_DECOMPILED_SCRIPTS_DIR"] = str(dest)
            res["python_api_index"] = astindex.build_index(force=force)
        return res

    if background:
        return _start_index_job("decompile_game_scripts", _work)
    return _work()


# ---------------------------------------------------------------------------
# 12. generate_runtime_tuning_hook
# ---------------------------------------------------------------------------

@mcp.tool()
def generate_runtime_tuning_hook(hook_type: str,
                                 config_json: str) -> dict:
    """Generate Python 3.7 injection/stripping code for runtime hooks.

    hook_type: add_interaction | remove_interaction |
    add_autonomy_commodity | start_buff | filter_super_affordances.
    """
    source = injector.generate_hook_module(hook_type, config_json)
    check = check_source(source)
    return {"hook_type": hook_type, "compatible": check.compatible,
            "issues": check.as_dict()["issues"], "source": source}


# ---------------------------------------------------------------------------
# 13. validate_and_build_ts4script
# ---------------------------------------------------------------------------

@mcp.tool()
def validate_and_build_ts4script(source_dir: str, output_path: str,
                                 module_name: str = "mod",
                                 strict: bool = True,
                                 emit_py37_loader: bool = True) -> dict:
    """Run the Python 3.7 AST gatekeeper then bundle a .ts4script zip."""
    result = packager.build_ts4script(source_dir, output_path,
                                      module_name=module_name,
                                      strict=strict,
                                      emit_py37_loader=emit_py37_loader)
    return result.as_dict()


# ---------------------------------------------------------------------------
# 14. batch_create_catalog_overrides
# ---------------------------------------------------------------------------

@mcp.tool()
def batch_create_catalog_overrides(
        resource_type: Literal["casp", "cobj", "objd"],
        filter_query: str,
        disable_random_spawn: bool,
        output_package: str,
        source_packages: Optional[list[str]] = None,
        source_dir: Optional[str] = None,
        hide_items: bool = False) -> dict:
    """Bulk-patch CASP/COBJ/OBJD catalog flags into an override package.

    When no sources are given, ``SIMS4_MODS_DIR`` is scanned.
    """
    if not source_packages and not source_dir:
        src = config.mods_dir()
        if src is None:
            return {"error": "no source_packages/source_dir given and "
                             "SIMS4_MODS_DIR is not configured"}
        source_dir = str(src)
    result = _batch_overrides(
        resource_type=resource_type, filter_query=filter_query,
        disable_random_spawn=disable_random_spawn,
        output_package=output_package,
        source_packages=source_packages, source_dir=source_dir,
        hide_items=hide_items)
    return result.as_dict()


# ---------------------------------------------------------------------------
# 15. analyze_last_exception
# ---------------------------------------------------------------------------

@mcp.tool()
def analyze_last_exception(sims4_docs_dir: Optional[str] = None) -> dict:
    """Parse the newest lastException/lastUIException/lastCrash file and
    cross-reference it with the game Python and tuning indexes."""
    return _analyze(sims4_docs_dir)


# ---------------------------------------------------------------------------
# Extra: live bridge + index maintenance
# ---------------------------------------------------------------------------

@mcp.tool()
def bridge_send_command(host: str, port: int, command: str,
                        args_json: str = "{}", token: str = "",
                        allow_exec: bool = False) -> dict:
    """Send a command to a running game via the live bridge .ts4script."""
    args = json.loads(args_json) if args_json else {}
    return _bridge_command(host, port, command, args, token=token,
                           allow_exec=allow_exec).as_dict()


_INDEX_JOBS: dict[str, dict] = {}
_INDEX_LOCK = threading.Lock()


def _update_index_job_progress(job_id: str, progress: dict) -> None:
    with _INDEX_LOCK:
        job = _INDEX_JOBS.get(job_id)
        if job is not None:
            job["progress"] = dict(progress)
            job["updated_at"] = time.time()


def _run_index_job(job_id: str, fn, *, pass_progress: bool = False) -> None:
    with _INDEX_LOCK:
        _INDEX_JOBS[job_id]["status"] = "running"
        _INDEX_JOBS[job_id]["started_at"] = time.time()
    try:
        if pass_progress:
            res = fn(lambda p: _update_index_job_progress(job_id, p))
        else:
            res = fn()
        with _INDEX_LOCK:
            _INDEX_JOBS[job_id]["status"] = "done"
            _INDEX_JOBS[job_id]["finished_at"] = time.time()
            _INDEX_JOBS[job_id]["result"] = res
    except Exception as exc:  # noqa: BLE001
        with _INDEX_LOCK:
            _INDEX_JOBS[job_id]["status"] = "error"
            _INDEX_JOBS[job_id]["finished_at"] = time.time()
            _INDEX_JOBS[job_id]["error"] = f"{type(exc).__name__}: {exc}"


def _start_index_job(kind: str, fn, *, pass_progress: bool = False) -> dict:
    with _INDEX_LOCK:
        for existing_id, existing in _INDEX_JOBS.items():
            if existing.get("kind") == kind and existing.get("status") in ("queued", "running"):
                return {
                    "status": "already_running",
                    "job_id": existing_id,
                    "kind": kind,
                }
        job_id = uuid.uuid4().hex[:10]
        _INDEX_JOBS[job_id] = {
            "job_id": job_id,
            "kind": kind,
            "status": "queued",
            "created_at": time.time(),
        }
    t = threading.Thread(
        target=_run_index_job,
        args=(job_id, fn),
        kwargs={"pass_progress": pass_progress},
        daemon=True,
    )
    t.start()
    return {"status": "started", "job_id": job_id, "kind": kind}


@mcp.tool()
def rebuild_indexes(tuning: bool = True, python_api: bool = True,
                    tdesc: bool = True, force: bool = False,
                    catalog_index: bool = False,
                    background: bool = False) -> dict:
    """(Re)build the vanilla tuning, game Python, TDESC, and semantic catalog indexes."""
    def _work(progress_cb=None) -> dict:
        result: dict = {}
        if tuning:
            if progress_cb is not None:
                progress_cb({"phase": "tuning"})
            result["tuning"] = _build_tuning_index(force=force)
        if python_api:
            if progress_cb is not None:
                progress_cb({"phase": "python_api"})
            result["python_api"] = astindex.build_index(force=force)
        if tdesc:
            if progress_cb is not None:
                progress_cb({"phase": "tdesc"})
            result["tdesc"] = {"classes": _tdesc_mod.build_index(force=force)}
        if catalog_index:
            if progress_cb is not None:
                progress_cb({"phase": "catalog"})
            result["catalog"] = catalog.build_catalog_index(force=force, progress_cb=progress_cb)
        return result

    if background:
        return _start_index_job("rebuild_indexes", _work, pass_progress=True)
    return _work()


@mcp.tool()
def get_index_job_status(job_id: Optional[str] = None) -> dict:
    """Inspect status of background index-building jobs."""
    with _INDEX_LOCK:
        if job_id:
            job = _INDEX_JOBS.get(job_id)
            return dict(job) if job else {"found": False, "job_id": job_id}
        jobs = [dict(v) for v in _INDEX_JOBS.values()]
    return {"jobs": jobs[-10:], "count": len(jobs)}


# ---------------------------------------------------------------------------
# Sims 4-ST Live Roleplay, Game-PC Exploration & Artifact Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def search_game_catalog(
    query: str,
    kind: Optional[Literal[
        "interaction", "buff", "trait", "rel_track", "animation", "posture", "casp"
    ]] = None,
    target_type: Optional[str] = None,
    source: Optional[str] = None,
    body_type: Optional[int] = None,
    body_type_name: Optional[str] = None,
    outfit_category: Optional[str] = None,
    color: Optional[str] = None,
    age_gender: Optional[int] = None,
    limit: int = 8,
) -> dict:
    """Token-efficient FTS5 search across vanilla + Mods/ tunings and CASP parts."""
    return catalog.search_catalog(
        query=query,
        kind=kind,
        target_type=target_type,
        source=source,
        body_type=body_type,
        body_type_name=body_type_name,
        outfit_category=outfit_category,
        color=color,
        age_gender=age_gender,
        limit=limit,
    )


@mcp.tool()
def rebuild_catalog_index(
    tuning_dir: Optional[str] = None,
    mods_dir: Optional[str] = None,
    game_dir: Optional[str] = None,
    catalog_jsonl: Optional[str] = None,
    run_extractor: bool = False,
    include_vanilla: bool = True,
    seed_fallback: bool = False,
    force: bool = False,
    background: bool = False,
) -> dict:
    """Build or refresh the Sims 4-ST semantic Action/Buff/Trait/CAS catalog index."""
    def _work(progress_cb=None) -> dict:
        res = catalog.build_catalog_index(
            tuning_dir=tuning_dir,
            mods_dir=mods_dir,
            game_dir=game_dir,
            catalog_jsonl=catalog_jsonl,
            run_extractor=run_extractor,
            include_vanilla=include_vanilla,
            force=force,
            progress_cb=progress_cb,
        )
        if seed_fallback:
            res["seed_added"] = catalog.seed_builtin_fallback_catalog()
            res["total_items"] = catalog.catalog_status()["items"]
        return res

    if background:
        return _start_index_job("rebuild_catalog_index", _work, pass_progress=True)
    return _work()


@mcp.tool()
def list_installed_mods(
    subdir: Optional[str] = None,
    pattern: str = "*",
    limit: int = 200,
) -> dict:
    """List installed .package and .ts4script files in SIMS4_MODS_DIR and detect known script mods."""
    root = config.mods_dir()
    if root is None or not root.is_dir():
        return {"ok": False, "error": "SIMS4_MODS_DIR is not configured or missing"}
    resolved_root = root.resolve()
    target = (resolved_root / subdir).resolve() if subdir else resolved_root
    if not target.is_relative_to(resolved_root) or not target.is_dir():
        return {"ok": False, "error": f"invalid subdir {subdir!r}"}

    packages: list[dict] = []
    scripts: list[dict] = []
    detected: set[str] = set()
    known_markers = {
        "wickedwhims": "wickedwhims",
        "mc_cmd_center": "mccc",
        "mc_control": "mccc",
        "basemental": "basemental",
        "xml_injector": "xml_injector",
        "sims4communitylib": "s4cl",
        "lot51_core": "lot51_core",
        "sims4st": "sims4_st",
    }

    for p in sorted(target.rglob(pattern)):
        if not p.is_file():
            continue
        suf = p.suffix.lower()
        if suf not in (".package", ".ts4script"):
            continue
        rel = p.relative_to(resolved_root).as_posix()
        lower = rel.lower().replace("-", "_")
        for marker, mod_name in known_markers.items():
            if marker in lower:
                detected.add(mod_name)
        item = {"path": rel, "size": p.stat().st_size}
        if suf == ".package" and len(packages) < limit:
            packages.append(item)
        elif suf == ".ts4script" and len(scripts) < limit:
            scripts.append(item)

    return {
        "ok": True,
        "mods_dir": str(root),
        "detected_script_mods": sorted(detected),
        "package_count": len(packages),
        "script_count": len(scripts),
        "packages": packages,
        "scripts": scripts,
    }


def _parse_int_filter(value: Optional[str]) -> tuple[Optional[int], Optional[str]]:
    if not value:
        return None, None
    s = value.strip().lower()
    try:
        if s.startswith("0x"):
            return int(s, 16), None
        if any(ch in "abcdef" for ch in s):
            return int(s, 16), None
        return int(s, 10), None
    except ValueError:
        return None, f"invalid integer/hex filter {value!r}"


@mcp.tool()
def inspect_retail_package(
    package_path: str,
    limit: int = 100,
    type_filter: Optional[str] = None,
    group_filter: Optional[str] = None,
) -> dict:
    """Inspect a retail Sims 4 DBPF 2.1 (v7.3 / RefPack / STBL v5) .package file."""
    p = Path(package_path)
    if not p.is_file():
        return {"ok": False, "error": f"file not found: {package_path}"}
    tf, tf_err = _parse_int_filter(type_filter)
    if tf_err:
        return {"ok": False, "error": tf_err}
    gf, gf_err = _parse_int_filter(group_filter)
    if gf_err:
        return {"ok": False, "error": gf_err}
    entries = _read_retail_index(p)
    items: list[dict] = []
    with p.open("rb") as fh:
        for e in entries:
            if e.compression == _COMPRESSION_DELETED:
                continue
            if tf is not None and e.tgi.type != tf:
                continue
            if gf is not None and e.tgi.group != gf:
                continue
            row: dict = {
                "tgi": str(e.tgi),
                "type": e.tgi.type_name,
                "size": e.size,
                "size_decompressed": e.size_decompressed,
                "compression": f"0x{e.compression:04X}",
            }
            if len(items) < 20:
                try:
                    fh.seek(e.position)
                    raw = _retail_decompress(fh.read(e.size), e.compression, e.size_decompressed)
                    if e.tgi.type == TYPE_STBL:
                        stbl = _parse_retail_stbl(raw)
                        row["stbl_count"] = len(stbl)
                        row["stbl_sample"] = list(stbl.values())[:3]
                    elif raw.lstrip().startswith(b"<"):
                        from lxml import etree
                        root = etree.fromstring(raw)
                        row["tuning_class"] = root.get("c") or etree.QName(root).localname
                        row["tuning_name"] = root.get("n")
                except Exception:  # noqa: BLE001
                    pass
            items.append(row)
            if len(items) >= limit:
                break
    return {
        "ok": True,
        "package": str(p),
        "total_entries": len(entries),
        "returned": len(items),
        "entries": items,
    }


@mcp.tool()
def build_sims4_st_artifacts(
    output_dir: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = 45792,
    token: str = "",
    reply_ui_mode: Literal["hud", "notification", "modal"] = "hud",
) -> dict:
    """Validate & build Sims4ST_Bridge.ts4script and sims4_st_bridge.json (and remove any stale Sims4ST_PieMenu.package)."""
    dest = output_dir
    if not dest:
        mods = config.mods_dir()
        if mods is None:
            return {"ok": False, "error": "pass output_dir or configure SIMS4_MODS_DIR"}
        dest = str(mods / "Sims4ST")
    return _build_st_artifacts(
        dest, host=host, port=port, token=token, reply_ui_mode=reply_ui_mode
    )


@mcp.tool()
def get_scene_context(
    actor_sim_id: Optional[int] = None,
    target_sim_id: Optional[int] = None,
    radius: float = 12.0,
) -> dict:
    """Fetch live lot, Sim states, moods, relationships, nearby objects, and adapters."""
    return get_bridge_client().call_sync(
        "get_scene_context",
        {"actor_sim_id": actor_sim_id, "target_sim_id": target_sim_id, "radius": radius},
    )


@mcp.tool()
def execute_sim_actions(actions: list[dict]) -> dict:
    """Dispatch resolved Tuning IDs / animations to Persona Sim and/or Character Sim(s)."""
    return get_bridge_client().call_sync("execute_sim_actions", {"actions": actions})


@mcp.tool()
def mutate_game_state(
    sim_id: int,
    target_sim_id: Optional[int] = None,
    relationship_deltas: Optional[dict] = None,
    add_buffs: Optional[list[int]] = None,
    remove_buffs: Optional[list[int]] = None,
    add_traits: Optional[list[int]] = None,
    remove_traits: Optional[list[int]] = None,
    add_rel_bits: Optional[list[int]] = None,
    remove_rel_bits: Optional[list[int]] = None,
    add_sentiments: Optional[list[dict]] = None,
    apply_loot_ids: Optional[list[int]] = None,
    buff_duration_minutes: Optional[float] = None,
    outfit_category: Optional[str] = None,
    hold_autonomy: Optional[bool] = None,
    mood: Optional[str] = None,
) -> dict:
    """Update relationship tracks/bits/sentiments, loot, buffs, mood, traits, outfits, or autonomy hold."""
    return get_bridge_client().call_sync(
        "mutate_game_state",
        {
            "sim_id": sim_id,
            "target_sim_id": target_sim_id,
            "relationship_deltas": relationship_deltas or {},
            "add_buffs": add_buffs or [],
            "remove_buffs": remove_buffs or [],
            "add_traits": add_traits or [],
            "remove_traits": remove_traits or [],
            "add_rel_bits": add_rel_bits or [],
            "remove_rel_bits": remove_rel_bits or [],
            "add_sentiments": add_sentiments or [],
            "apply_loot_ids": apply_loot_ids or [],
            "buff_duration_minutes": buff_duration_minutes,
            "outfit_category": outfit_category,
            "hold_autonomy": hold_autonomy,
            "mood": mood,
        },
    )


@mcp.tool()
def generate_sim_from_card(
    card_id: str,
    mode: Literal["spawn", "edit_existing"] = "spawn",
    target_sim_id: Optional[int] = None,
    spawn_on_lot: bool = True,
    force_new: bool = False,
) -> dict:
    """Resolve a Character Card into saved look / CASP / Trait IDs and spawn or edit a Sim."""
    try:
        card = find_character_card(card_id)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    blueprint = build_cas_blueprint(
        card,
        mode=mode,
        target_sim_id=target_sim_id,
        spawn_on_lot=spawn_on_lot,
        force_new=force_new,
    )
    res = get_bridge_client().call_sync("generate_sim_from_card", blueprint)
    if not res.get("ok"):
        res["blueprint"] = blueprint
    return res


@mcp.tool()
def capture_sim_look(
    sim_id: int,
    card_id: Optional[str] = None,
) -> dict:
    """Capture a Sim's exact visual appearance (face, body, sliders, skin, outfits, voice) and optionally save it to a Character Card."""
    from .roleplay import facial
    from .roleplay.cards import save_character_look, summarize_character_look

    res = get_bridge_client().call_sync("capture_sim_appearance", {"sim_id": sim_id})
    if not isinstance(res, dict) or not res.get("ok"):
        return res if isinstance(res, dict) else {"ok": False, "error": "capture_failed"}
    appearance = dict(res.get("appearance") or {})
    if appearance.get("facial_attributes_b64") and not appearance.get("facial_sliders"):
        try:
            appearance["facial_sliders"] = facial.decode_facial_attributes(appearance["facial_attributes_b64"])
        except ValueError:
            pass
    if not card_id:
        res = dict(res)
        res["appearance"] = appearance
        return res
    try:
        card = find_character_card(card_id)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    look_payload = {
        **appearance,
        "source_sim_id": int(res.get("sim_id") or sim_id),
        "source_name": str(res.get("full_name") or ""),
        "outfit_count": int(res.get("outfit_count") or 0),
    }
    look_path = save_character_look(
        card.card_id,
        look_payload,
        look_file=card.sidecar.look_file,
    )
    return {
        "ok": True,
        "card_id": card.card_id,
        "sim_id": int(res.get("sim_id") or sim_id),
        "source_name": look_payload["source_name"],
        "outfit_count": look_payload["outfit_count"],
        "look_path": str(look_path),
        "has_outfits": bool(appearance.get("outfits_b64")),
        "has_facial_attributes": bool(appearance.get("facial_attributes_b64")),
        "has_facial_sliders": bool(appearance.get("facial_sliders")),
        "outfit_categories": sorted((appearance.get("outfits_by_category") or {}).keys()),
        "outfits_bytes_b64": len(appearance.get("outfits_b64") or ""),
        "facial_attributes_bytes_b64": len(appearance.get("facial_attributes_b64") or ""),
        "summary": summarize_character_look(card),
    }


@mcp.tool()
def apply_card_look(
    card_id: str,
    sim_id: int,
    outfit_category: Optional[str] = None,
    switch_to_outfit: Optional[str] = None,
) -> dict:
    """Apply a Character Card's saved look, facial sliders, and multi-outfit CAS overrides onto an existing Sim."""
    try:
        card = find_character_card(card_id)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    bp = build_cas_blueprint(card, mode="edit_existing", target_sim_id=sim_id)
    if (
        not bp.get("appearance")
        and not bp.get("cas_parts_by_slot")
        and not bp.get("outfits_by_category")
        and not bp.get("facial_sliders")
    ):
        return {"ok": False, "error": f"No saved look or CAS overrides found for card {card_id!r}"}
    payload: dict = {
        "sim_id": sim_id,
        "appearance": bp.get("appearance") or {},
        "cas_parts_by_slot": bp.get("cas_parts_by_slot") or {},
        "outfits_by_category": bp.get("outfits_by_category") or {},
        "facial_sliders": bp.get("facial_sliders") or {},
    }
    if outfit_category:
        payload["outfit_category"] = outfit_category
    if switch_to_outfit:
        payload["switch_to_outfit"] = switch_to_outfit
    return get_bridge_client().call_sync("apply_sim_appearance", payload)


@mcp.tool()
def read_card_look(
    card_id: str,
    include_blobs: bool = False,
) -> dict:
    """Read a Character Card's description, tags, sidecar, and editable look JSON (token-efficient by default)."""
    from .roleplay.cards import describe_card_look_for_ai

    try:
        card = find_character_card(card_id)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    return describe_card_look_for_ai(card, include_blobs=include_blobs)


@mcp.tool()
def edit_card_look(
    card_id: str,
    appearance: Optional[dict] = None,
    cas_parts_by_slot: Optional[dict] = None,
    outfits_by_category: Optional[dict] = None,
    facial_sliders: Optional[dict] = None,
    replace: bool = False,
    apply_to_sim_id: Optional[int] = None,
    switch_to_outfit: Optional[str] = None,
) -> dict:
    """Edit ``<card_id>.sims4.look.json`` (multi-outfit CASP slots, appearance, facial sliders) and optionally apply live."""
    from .roleplay.cards import summarize_character_look, update_character_look

    try:
        card = find_character_card(card_id)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    look_path, updated = update_character_look(
        card,
        appearance=appearance,
        cas_parts_by_slot=cas_parts_by_slot,
        outfits_by_category=outfits_by_category,
        facial_sliders=facial_sliders,
        replace=replace,
    )
    out: dict = {
        "ok": True,
        "card_id": card.card_id,
        "look_path": str(look_path),
        "summary": summarize_character_look(card),
        "cas_parts_by_slot": updated.get("cas_parts_by_slot") or {},
        "outfits_by_category": updated.get("outfits_by_category") or {},
        "facial_sliders": updated.get("facial_sliders") or {},
    }
    if apply_to_sim_id:
        out["applied"] = apply_card_look(
            card.card_id,
            int(apply_to_sim_id),
            switch_to_outfit=switch_to_outfit,
        )
    return out


@mcp.tool()
def auto_generate_card_look(
    card_id: str,
    style_prompt: str = "",
    replace: bool = False,
    apply_to_sim_id: Optional[int] = None,
    switch_to_outfit: Optional[str] = None,
) -> dict:
    """Use the active roleplay LLM + indexed CASP catalog to generate and save a Character Card look."""
    import asyncio
    from .roleplay.cas_generator import auto_generate_card_look as _auto_generate
    from .roleplay.config import load_config as _load_rp_config
    from .roleplay.config import load_env_file as _load_rp_env
    from .roleplay.llm_client import DryRunLLMClient, OpenAICompatClient

    try:
        card = find_character_card(card_id)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}

    _load_rp_env()
    rp_cfg = _load_rp_config()
    llm_client = DryRunLLMClient() if rp_cfg.active_profile == "dry_run" else OpenAICompatClient()
    res = asyncio.run(
        _auto_generate(
            card,
            config=rp_cfg,
            llm=llm_client,
            style_prompt=style_prompt,
            replace=replace,
        )
    )
    if res.get("ok") and apply_to_sim_id:
        res["applied"] = apply_card_look(
            card.card_id,
            int(apply_to_sim_id),
            switch_to_outfit=switch_to_outfit,
        )
    return res


@mcp.tool()
def inspect_world_map() -> dict:
    """Inspect playable Sims 4 worlds, neighborhoods, lots, and workspace worldbooks for story adaptation."""
    from .roleplay.card_adapter import resolve_available_world_map

    live_wm: dict | None = None
    try:
        raw_wm = get_bridge_client().call_sync("get_world_map", {}, timeout=4.0)
        if isinstance(raw_wm, dict) and raw_wm.get("ok") is not False:
            live_wm = raw_wm
    except Exception:  # noqa: BLE001 - fall back to tuning index / base atlas
        live_wm = None
    return resolve_available_world_map(live_world_map=live_wm)


@mcp.tool()
def adapt_character_card(
    card_id: Optional[str] = None,
    source_path: Optional[str] = None,
    format_style: Literal["plist_alichat", "jed_prose", "compact_plist"] = "plist_alichat",
    target_world: str = "auto",
    story_mode: Literal["preserve_reground", "slice_of_life", "current_lot"] = "preserve_reground",
    custom_instructions: str = "",
    generate_look: bool = False,
    save: bool = True,
    backup: bool = True,
    dry_run: bool = False,
) -> dict:
    """Repair a V2 Character Card, switch it to dynamic appearance macros, optimize RP format (PList+Ali:Chat / JED / PList), and ground its story in the Sims 4 world map."""
    import asyncio
    from .roleplay.card_adapter import adapt_character_card as _adapt_card
    from .roleplay.cards import import_character_card_file
    from .roleplay.config import load_config as _load_rp_config
    from .roleplay.config import load_env_file as _load_rp_env
    from .roleplay.llm_client import DryRunLLMClient, OpenAICompatClient

    _load_rp_env()
    rp_cfg = _load_rp_config()

    effective_card_id = card_id
    if source_path:
        try:
            imported, _dest = import_character_card_file(source_path, card_id=card_id)
            effective_card_id = imported.card_id
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    if not effective_card_id:
        effective_card_id = rp_cfg.active_character

    live_wm: dict | None = None
    try:
        raw_wm = get_bridge_client().call_sync("get_world_map", {}, timeout=4.0)
        if isinstance(raw_wm, dict) and raw_wm.get("ok") is not False:
            live_wm = raw_wm
    except Exception:  # noqa: BLE001
        live_wm = None

    llm_client = DryRunLLMClient() if (dry_run or rp_cfg.active_profile == "dry_run") else OpenAICompatClient()
    try:
        return asyncio.run(
            _adapt_card(
                effective_card_id,
                config=rp_cfg,
                llm=llm_client,
                format_style=format_style,
                target_world=target_world,
                story_mode=story_mode,
                live_world_map=live_wm,
                custom_instructions=custom_instructions,
                save=save,
                backup=backup,
                generate_look=generate_look,
                dry_run=dry_run,
            )
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@mcp.tool()
def list_tray_presets(tray_dir: Optional[str] = None) -> dict:
    """List household & Sim presets available under ``The Sims 4/Tray/``."""
    from .roleplay.tray import list_tray_households

    return list_tray_households(tray_dir=tray_dir)


@mcp.tool()
def import_tray_preset(
    tray_id_or_path: str,
    card_id: str,
    sim_index: int = 0,
    sim_name: Optional[str] = None,
    tray_dir: Optional[str] = None,
    apply_to_sim_id: Optional[int] = None,
    debug: bool = False,
) -> dict:
    """Import a Sim base face/body/outfits from ``The Sims 4/Tray/`` into ``<card_id>.sims4.look.json``."""
    from .roleplay.tray import apply_tray_preset_to_card

    res = apply_tray_preset_to_card(
        tray_id_or_path,
        card_id,
        sim_index=sim_index,
        sim_name=sim_name,
        tray_dir=tray_dir,
        debug=debug,
    )
    if not res.get("ok"):
        return res
    if apply_to_sim_id:
        res["applied"] = apply_card_look(res["card_id"], int(apply_to_sim_id))
    # Omit huge raw b64 blobs from MCP response while reporting decoded structure
    look = res.pop("look", None)
    if isinstance(look, dict):
        res["has_outfits"] = bool(look.get("outfits_b64"))
        res["has_facial_attributes"] = bool(look.get("facial_attributes_b64"))
        res["has_facial_sliders"] = bool(look.get("facial_sliders"))
        res["outfit_categories"] = sorted((look.get("outfits_by_category") or {}).keys())
        res["cas_parts_by_slot"] = look.get("cas_parts_by_slot") or {}
    return res


@mcp.tool()
def open_sim_in_cas(sim_id: int, full_edit: bool = True) -> dict:
    """Open an existing Sim in native Create-a-Sim (with cas.fulleditmode enabled by default)."""
    return get_bridge_client().call_sync(
        "open_sim_in_cas",
        {"sim_id": sim_id, "full_edit": full_edit},
    )


@mcp.tool()
def invoke_mod_adapter(
    adapter: str,
    action: str,
    params_json: str = "{}",
) -> dict:
    """Invoke a loaded script-mod adapter (e.g. wickedwhims) cleanly."""
    params = json.loads(params_json) if params_json else {}
    return get_bridge_client().call_sync(
        "invoke_mod_adapter",
        {"adapter": adapter, "action": action, "params": params},
    )


def _control_target() -> tuple[str, int, str]:
    from .live_bridge.session_client import (
        DEFAULT_BRIDGE_HOST,
        DEFAULT_CONTROL_PORT,
    )
    from .roleplay.config import load_config, resolve_home

    try:
        bridge = load_config(resolve_home()).bridge
        return (
            str(bridge.host or DEFAULT_BRIDGE_HOST),
            int(bridge.control_port or DEFAULT_CONTROL_PORT),
            str(bridge.token or ""),
        )
    except Exception:  # noqa: BLE001
        return DEFAULT_BRIDGE_HOST, DEFAULT_CONTROL_PORT, ""


@mcp.tool()
def diagnose_bridge() -> dict:
    """Inspect Mods/Sims4ST files, bridge log, Options.ini ScriptMods flag, and live daemon status."""
    import zipfile
    from .live_bridge.session_client import send_control_request

    user_dir = config.sims4_user_dir()
    mods = config.mods_dir()
    sims4st_dir = (mods / "Sims4ST") if mods is not None else None

    files: list[dict] = []
    ts4script_entries: list[str] = []
    bridge_cfg: dict | None = None
    log_tail: list[str] | None = None
    disconnects_omitted = 0

    if sims4st_dir is not None and sims4st_dir.is_dir():
        for entry in sorted(sims4st_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_file():
                files.append({"name": entry.name, "size": entry.stat().st_size})
        script_path = sims4st_dir / "Sims4ST_Bridge.ts4script"
        if script_path.is_file():
            try:
                with zipfile.ZipFile(script_path) as zf:
                    ts4script_entries = sorted(zf.namelist())
            except Exception as exc:  # noqa: BLE001
                ts4script_entries = [f"<zip error: {exc}>"]
        cfg_path = sims4st_dir / "sims4_st_bridge.json"
        if cfg_path.is_file():
            try:
                bridge_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                bridge_cfg = None
        log_path = sims4st_dir / "sims4_st_bridge.log"
        if log_path.is_file():
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            non_disc = [
                ln for ln in lines
                if "IPC disconnected" not in ln and "reconnecting in" not in ln
            ]
            disconnects_omitted = len(lines) - len(non_disc)
            log_tail = non_disc[-50:] if non_disc else lines[-50:]

    options_info: dict[str, str] = {}
    if user_dir is not None:
        opt_path = user_dir / "Options.ini"
        if opt_path.is_file():
            for line in opt_path.read_text(encoding="utf-8", errors="replace").splitlines():
                low = line.strip().lower()
                if low.startswith(("scriptmodsenabled", "modsdisabled")):
                    k, _, v = line.partition("=")
                    options_info[k.strip().lower()] = v.strip()

    ctrl_host, ctrl_port, ctrl_token = _control_target()
    daemon_status = send_control_request(
        "daemon.status",
        {},
        host=ctrl_host,
        port=ctrl_port,
        token=ctrl_token,
        timeout=2.0,
    )

    from .roleplay.config import resolve_home

    daemon_log_tail: list[str] | None = None
    daemon_log_path = resolve_home() / "daemon.log"
    if daemon_log_path.is_file():
        d_lines = daemon_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        daemon_log_tail = d_lines[-50:]

    return {
        "ok": True,
        "user_dir": str(user_dir) if user_dir is not None else None,
        "mods_dir": str(mods) if mods is not None else None,
        "sims4st_dir": str(sims4st_dir) if sims4st_dir is not None else None,
        "sims4st_files": files,
        "ts4script_entries": ts4script_entries,
        "bridge_config": bridge_cfg,
        "bridge_log_tail": log_tail,
        "bridge_log_disconnects_omitted": disconnects_omitted,
        "options_ini": options_info,
        "daemon_status": daemon_status,
        "daemon_log_tail": daemon_log_tail,
    }


@mcp.tool()
def get_roleplay_history(
    card_id: str | None = None,
    persona_id: str | None = None,
    limit: int = 20,
) -> dict:
    """Return recent roleplay chat turns and rolling memory summary (live daemon or disk fallback)."""
    from .live_bridge.session_client import send_control_request
    from .roleplay.config import load_config, resolve_home
    from .roleplay.memory import SessionStore

    home = resolve_home()
    req_params: dict = {"limit": int(limit)}
    if card_id:
        req_params["card_id"] = card_id
    if persona_id:
        req_params["persona_id"] = persona_id

    ctrl_host, ctrl_port, ctrl_token = _control_target()
    daemon_res = send_control_request(
        "daemon.history",
        req_params,
        host=ctrl_host,
        port=ctrl_port,
        token=ctrl_token,
        timeout=2.0,
    )
    if isinstance(daemon_res, dict) and daemon_res.get("ok"):
        cid = str(daemon_res.get("character") or card_id or "")
        pid = str(daemon_res.get("persona") or persona_id or "")
        mem_summary = ""
        if cid and pid:
            try:
                mem_summary = SessionStore(f"{pid}__{cid}", home).load_memory().rolling_summary
            except Exception:  # noqa: BLE001
                mem_summary = ""
        return {
            **daemon_res,
            "source": "daemon",
            "rolling_summary": mem_summary,
        }

    cfg = load_config(home)
    cid = str(card_id or cfg.active_character or "")
    pid = str(persona_id or cfg.active_persona or "default")
    store = SessionStore(f"{pid}__{cid}", home)
    turns = store.recent_turns(int(limit))
    mem = store.load_memory()
    return {
        "ok": True,
        "source": "disk",
        "character": cid,
        "persona": pid,
        "rolling_summary": mem.rolling_summary,
        "turns": [t.model_dump() for t in turns],
    }


# ---------------------------------------------------------------------------
# Resources & prompt
# ---------------------------------------------------------------------------

@mcp.resource("sims4://config")
def config_resource() -> str:
    """Resolved environment paths and cache locations."""
    return _dumps(config.status())


@mcp.resource("sims4://indexes")
def indexes_resource() -> str:
    """Status of the tuning, semantic catalog, and game-Python indexes."""
    with _INDEX_LOCK:
        jobs = [dict(v) for v in _INDEX_JOBS.values()][-5:]
    return _dumps({
        "tuning": indexer.index_status(),
        "catalog": catalog.catalog_status(),
        "python_api_dir": str(config.decompiled_scripts_dir()
                              or "unconfigured"),
        "tdesc_dir": str(config.tdesc_dir() or "unconfigured"),
        "index_jobs": jobs,
    })


@mcp.prompt()
def total_conversion_workflow(mod_name: str, creator: str = "creator") -> str:
    """Guide an agent through a total-conversion build."""
    return (
        f"Build the Sims 4 total conversion '{mod_name}' by {creator}.\n\n"
        "1. query_tdesc_schema for every tuning class you plan to use; note "
        "which need client SimData.\n"
        "2. search_vanilla_tuning to find vanilla analogues; "
        "get_tuning_dependency_graph before removing anything.\n"
        "3. Write tuning XML under <project>/tuning/. Use "
        "compile_tuning_with_simdata to validate each file.\n"
        "4. create_stbl_dictionary for UI strings; reference the returned "
        "0x keys in the XML.\n"
        "5. Put binary resources under <project>/bin/ with .tgi sidecars.\n"
        "6. build_package(<out.package>, <project>) and verify with "
        "inspect_package.\n"
        "7. For scripts: generate_runtime_tuning_hook, write modules into "
        "<src>/, then validate_and_build_ts4script.\n"
        "8. If the game errors, analyze_last_exception and correlate with "
        "search_game_python_api.\n"
    )


# ---------------------------------------------------------------------------
# Network transport (streamable-http + bearer token)
# ---------------------------------------------------------------------------


def _bearer_middleware(app, token: str):
    """Wrap a Starlette app so every request needs ``Authorization: Bearer``."""
    from starlette.responses import PlainTextResponse
    from starlette.types import ASGIApp, Receive, Scope, Send

    digest = hashlib.sha256(token.encode("utf-8")).digest()

    class BearerAuth:
        def __init__(self, inner: ASGIApp) -> None:
            self._inner = inner

        async def __call__(self, scope: Scope, receive: Receive,
                           send: Send) -> None:
            if scope["type"] not in ("http", "websocket"):
                await self._inner(scope, receive, send)
                return
            headers = dict(scope.get("headers") or [])
            raw = headers.get(b"authorization", b"").decode("latin-1")
            scheme, _, value = raw.partition(" ")
            ok = scheme.lower() == "bearer" and hmac.compare_digest(
                hashlib.sha256(value.encode("utf-8")).digest(), digest)
            if not ok:
                response = PlainTextResponse("Unauthorized", status_code=401,
                                             headers={"WWW-Authenticate":
                                                      "Bearer"})
                await response(scope, receive, send)
                return
            await self._inner(scope, receive, send)

    return BearerAuth(app)


def _build_transport_security(host: str):
    from mcp.server.transport_security import TransportSecuritySettings

    if host in ("127.0.0.1", "localhost", "::1"):
        # Loopback: keep DNS-rebinding protection with a local allow-list.
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"{host}:*", "127.0.0.1:*", "localhost:*",
                           "[::1]:*"],
            allowed_origins=[f"http://{host}:*", "http://127.0.0.1:*",
                             "http://localhost:*", "http://[::1]:*"],
        )
    # LAN bind: Host headers vary (IP, mDNS name); the bearer token is
    # the real gate, and requires_auth() refuses token-less LAN binds.
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


def run_http() -> None:
    """Serve MCP over streamable-http for remote clients (e.g. OpenCode on
    another machine)."""
    host = config.http_host()
    port = config.http_port()
    token = config.auth_token()
    require = config.requires_auth(host)
    if require and not token:
        raise RuntimeError("auth required but SIMS4_MCP_AUTH_TOKEN is unset")

    security = _build_transport_security(host)
    app = mcp.streamable_http_app(host=host, transport_security=security)
    if require:
        app = _bearer_middleware(app, token)
    print(f"sims4-tc-mcp: streamable-http on {host}:{port}/mcp "
          f"(auth={'bearer' if require else 'none'})", flush=True)
    import uvicorn
    uvicorn.run(app, host=host, port=port,
                log_level=mcp.settings.log_level.lower())


def run_sse() -> None:
    """Serve MCP over SSE with bearer-token enforcement matching streamable-http."""
    host = config.http_host()
    port = config.http_port()
    token = config.auth_token()
    require = config.requires_auth(host)
    if require and not token:
        raise RuntimeError("auth required but SIMS4_MCP_AUTH_TOKEN is unset")

    security = _build_transport_security(host)
    app = mcp.sse_app(host=host, transport_security=security)
    if require:
        app = _bearer_middleware(app, token)
    print(f"sims4-tc-mcp: sse on {host}:{port} "
          f"(auth={'bearer' if require else 'none'})", flush=True)
    import uvicorn
    uvicorn.run(app, host=host, port=port,
                log_level=mcp.settings.log_level.lower())


def main() -> None:
    transport = config.transport()
    if transport == "streamable-http":
        run_http()
    elif transport == "sse":
        run_sse()
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
