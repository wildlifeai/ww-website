# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""An in-memory stand-in for the PostgREST calls the public API makes, for scoping tests.

It evaluates ``select`` with embeds (``name!inner(...)``, nested), filters on the table or on
an embed (``projects.organisation_id``), ``or_`` on the table or (``reference_table``) on an embed, ``not_`` on the table, ``order`` (also
``foreign_table``), ``range``, ``limit`` and ``count="exact"``, as PostgREST does for these
cases: a filter on an embed trims that embed, and drops the parent row only when the embed is
``!inner``. Two timestamps with a zone compare as instants, as ``timestamptz`` does. ``update``
is enough for the API key and job stores, and ``upsert`` takes a row or a list and matches on
``on_conflict`` (``id`` by default); ``insert`` and ``delete`` return the
rows they wrote, as supabase-py asks for by default, and ``insert`` of an ``id`` already there
fails as the primary key does (``23505``). Like PostgREST, a read returns at most
``max_rows`` (1,000) rows, so a read that does not page stops there in a test too. A database
function is ``rpcs[name](params)``, a stand-in the test gives, and each call is kept in ``calls``.

A column the table does not have fails the test, so a query naming a column that is not in
ww-backend's schema is caught here and not in production. ``COLUMNS`` lists the columns of
each table the API reads, from ww-backend dev's supabase/schema.sql (10 Oct 2026; the cluster
and observation provenance columns 25 Oct 2026; ``embedding_runs``, observation_events and
annotation_runs 22 Nov 2026; deployment_moves 26 Nov 2026; media file_name, file_mediatype
and uploaded_by 27 Nov 2026; the observation columns the pipeline steps write and media file_hash
1 Dec 2026; projects is_archived and is_active, deployments latitude and longitude 5 Dec 2026;
annotation_runs gpu_seconds 6 Dec 2026; inat_observations and inat_observation_media 6 Dec 2026;
projects restoration_site 6 Dec 2026; projects record_gps_in_images, deployments altitude and location_changed_at 6 Dec 2026;
media_evidence, 47b_media_evidence.sql, 6 Dec 2026).
``like`` and ``ilike`` take ``%`` and ``_``.
"""

from __future__ import annotations

import copy
import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Callable, Optional

COLUMNS = {
    "projects": {
        "id",
        "name",
        "organisation_id",
        "gbif_dataset_key",
        "is_archived",
        "is_active",
        "restoration_site",
        "record_gps_in_images",
        "deleted_at",
        "created_at",
    },
    "deployments": {
        "id",
        "name",
        "project_id",
        "device_id",
        "device_eui",
        "deployment_status_id",
        "location_name",
        "latitude",
        "longitude",
        "altitude",
        "location_changed_at",
        "deployment_start",
        "deployment_end",
        "deleted_at",
        "created_at",
    },
    "deployment_statuses": {"id", "value"},
    "deployment_moves": {"id", "deployment_id", "from_project_id", "to_project_id", "moved_by", "moved_at"},
    "devices": {"id", "name", "bluetooth_id", "device_eui", "organisation_id", "deleted_at", "created_at"},
    "media": {"id", "deployment_id", "file_path", "file_hash", "file_name", "file_mediatype", "timestamp", "uploaded_by", "deleted_at", "created_at"},
    "observations": {
        "id",
        "deployment_id",
        "media_id",
        "observation_type",
        "scientific_name",
        "vernacular_name",
        "taxon_id",
        "count",
        "life_stage",
        "sex",
        "behavior",
        "classification_method",
        "classification_probability",
        "review_status",
        "source_type",
        "ai_origin",
        "reviewer_id",
        "annotator_id",
        "deleted_at",
        "created_at",
        "updated_at",
        "observation_level",
        "classified_by",
        "classification_timestamp",
        "annotator_id",
        "reviewer_id",
        "confidence",
        "embedding_run_id",
        "cluster_id",
        "observation_event_id",
        # The box and its crop (#449).
        "bbox_x",
        "bbox_y",
        "bbox_w",
        "bbox_h",
        "crop_url",
        # What the pipeline steps write and read back (35_observations.sql, 1 Dec 2026, #531).
        "source_model_version",
        "classifier_category",
        "observation_comments",
    },
    "observation_events": {
        "id",
        "deployment_id",
        "taxon_id",
        "start_time",
        "end_time",
        "event_duration_seconds",
        "media_count",
        "primary_media_id",
        "review_status",
        "confidence",
        "empty_event_score",
        "trigger_type",
        "created_by",
        "validated_by",
        "deleted_at",
        "created_at",
    },
    "annotation_runs": {
        "id",
        "deployment_id",
        "run_type",
        "model_id",
        "config",
        "started_at",
        "completed_at",
        "observation_count",
        "created_by",
        "gpu_seconds",
    },
    "media_embeddings": {
        "media_id",
        "deployment_id",
        "embedding_run_id",
        "cluster_id",
        "cluster_confidence",
        "is_outlier",
        "embedding",
        "embedding_model",
        "created_at",
    },
    # 46_media_assets.sql, 27 Nov 2026 (#449).
    "media_assets": {"media_id", "storage_provider", "storage_key", "thumbnail_url", "preview_url", "animal_crop_url", "created_at"},
    # 47b_media_evidence.sql (6 Dec 2026, #165).
    "media_evidence": {"id", "media_id", "deployment_id", "signal", "value", "value_text", "source", "source_version", "computed_at", "run_id"},
    # 60_label_checks.sql, 27 Nov 2026 (#448).
    "label_checks": {
        "id",
        "observation_id",
        "project_id",
        "kind",
        "score",
        "other_scientific_name",
        "other_taxon_id",
        "reference",
        "embedding_run_id",
        "label_scientific_name",
        "computed_at",
        "checked_by",
        "checked_at",
        "outcome",
    },
    "embedding_runs": {"id", "deployment_id", "model_name", "status", "created_at"},
    "cluster_assignments": {
        "id",
        "deployment_id",
        "embedding_run_id",
        "cluster_id",
        "taxon_id",
        "scientific_name",
        "is_outlier_cluster",
        "image_count",
        "review_state",
        "confirmed_by",
        "confirmed_at",
        "created_at",
    },
    # The lineage columns (rank to species) from 34a_taxa.sql, 27 Nov 2026 (#450).
    "taxa": {
        "id",
        "scientific_name",
        "common_name",
        "rank",
        "kingdom",
        "phylum",
        "class",
        "order_name",
        "family",
        "genus",
        "species",
        "conservation_status",
        "invasive_status",
        "created_at",
    },
    "lorawan_messages": {"id", "device_eui", "device_id", "deployment_id", "raw_payload", "received_at"},
    "lorawan_parsed_messages": {
        "id",
        "lorawan_message_id",
        "device_id",
        "battery_level",
        "battery_mv",
        "sd_free_pct",
        "temperature_c",
        "self_test_bits",
        "last_reset_reason",
        "reset_count",
        "hours_since_reset",
        "ai_failures",
        "model_output",
    },
    "api_keys": {"id", "organisation_id", "name", "key_hash", "key_prefix", "scopes", "expires_at", "last_used_at", "revoked_at", "created_at"},
    "api_jobs": {"id", "status", "job_data", "created_at", "updated_at"},
    # 51_inat_observations.sql and 52_inat_observation_media.sql, 6 Dec 2026 (#123).
    "inat_observations": {
        "id",
        "deployment_id",
        "observation_event_id",
        "user_id",
        "inat_observation_id",
        "inat_uuid",
        "inat_uri",
        "species_guess",
        "geoprivacy",
        "sync_status",
        "quality_grade",
        "community_taxon",
        "community_taxon_id",
        "error_message",
        "last_synced_at",
        "created_at",
        "updated_at",
    },
    "inat_observation_media": {"id", "inat_observation_id", "media_id", "inat_photo_id", "original_filename", "created_at"},
    "user_roles": {"id", "user_id", "role", "scope_type", "scope_id", "expires_at", "is_active", "deleted_at", "created_at"},
}

# (table, embed) -> (embedded table, column on table, column on embedded table, to-one)
RELATIONS = {
    ("deployments", "projects"): ("projects", "project_id", "id", True),
    ("deployments", "devices"): ("devices", "device_id", "id", True),
    ("deployments", "deployment_statuses"): ("deployment_statuses", "deployment_status_id", "id", True),
    ("devices", "deployments"): ("deployments", "id", "device_id", False),
    ("media", "deployments"): ("deployments", "deployment_id", "id", True),
    ("media", "observations"): ("observations", "id", "media_id", False),
    ("media", "media_assets"): ("media_assets", "id", "media_id", True),
    ("observations", "media"): ("media", "media_id", "id", True),
    ("lorawan_messages", "deployments"): ("deployments", "deployment_id", "id", True),
    ("lorawan_messages", "lorawan_parsed_messages"): ("lorawan_parsed_messages", "id", "lorawan_message_id", False),
}

_EMBED = re.compile(r"^(?P<name>\w+)(?P<inner>!inner)?\((?P<inner_select>.*)\)$", re.S)


def _split(select: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in select:
        if ch == "," and depth == 0:
            parts.append(cur.strip())
            cur = ""
            continue
        depth += ch == "("
        depth -= ch == ")"
        cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return parts


def _parse(table: str, select: str) -> dict:
    tree: dict = {"star": False, "cols": [], "embeds": {}}
    for part in _split(select):
        m = _EMBED.match(part)
        if m:
            name = m["name"]
            assert (table, name) in RELATIONS, f"no relation {table} -> {name}"
            child = RELATIONS[(table, name)][0]
            tree["embeds"][name] = (bool(m["inner"]), _parse(child, m["inner_select"]))
        elif part == "*":
            tree["star"] = True
        else:
            _check_column(table, part)
            tree["cols"].append(part)
    return tree


def _check_column(table: str, column: str) -> None:
    assert column in COLUMNS[table], f"{table}.{column} is not in ww-backend's schema"


class Query:
    def __init__(self, db: "FakeDB", table: str):
        self.db, self.table = db, table
        self.tree: Optional[dict] = None
        self.count = False
        self.filters: list[tuple[str, str, Any]] = []
        self.logic: list[Any] = []
        # ``or_`` bodies on an embed, by the embed's name: they trim it as a filter on it does.
        self.embed_logic: dict[str, list[str]] = {}
        self.orders: dict[str, list[tuple[str, bool, Optional[bool]]]] = {}
        self.offset, self.limit_n = 0, None
        self.mode, self.payload = "select", None
        self.negate_next = False

    # ── builders ──
    def select(self, columns: str = "*", count: Optional[str] = None):
        self.tree = _parse(self.table, columns)
        self.count = count == "exact"
        return self

    def update(self, payload: dict, *, returning: Any = None):
        self.mode, self.payload = "update", payload
        return self

    def upsert(self, payload, on_conflict: str = "id"):
        self.mode, self.payload, self.on_conflict = "upsert", payload, on_conflict
        return self

    def insert(self, payload):
        self.mode, self.payload = "insert", payload if isinstance(payload, list) else [payload]
        return self

    def delete(self):
        self.mode = "delete"
        return self

    @property
    def not_(self):
        """Negates the next filter, as postgrest-py's ``not_`` does."""
        self.negate_next = True
        return self

    def _filter(self, path: str, op: str, value: Any):
        if self.negate_next:
            op, self.negate_next = f"not.{op}", False
        self.filters.append((path, op, value))
        return self

    def eq(self, path, value):
        return self._filter(path, "eq", value)

    def is_(self, path, value):
        assert value == "null"
        return self._filter(path, "is", None)

    def in_(self, path, values):
        return self._filter(path, "in", list(values))

    def gte(self, path, value):
        return self._filter(path, "gte", value)

    def lte(self, path, value):
        return self._filter(path, "lte", value)

    def gt(self, path, value):
        return self._filter(path, "gt", value)

    def lt(self, path, value):
        return self._filter(path, "lt", value)

    def like(self, path, pattern):
        return self._filter(path, "like", pattern)

    def ilike(self, path, pattern):
        return self._filter(path, "ilike", pattern)

    def or_(self, filters: str, reference_table: Optional[str] = None):
        """``a.lt.1,and(b.eq.2,c.lt.3)``: PostgREST's logic tree, on the table's own columns, or
        with ``reference_table`` on that embed's."""
        if reference_table:
            self.embed_logic.setdefault(reference_table, []).append(filters)
        else:
            self.logic.append(_logic(self.table, "or", filters))
        return self

    def order(self, column, *, desc=False, nullsfirst=None, foreign_table=None):
        self.orders.setdefault(foreign_table or "", []).append((column, desc, nullsfirst))
        return self

    def range(self, start, end):
        self.offset, self.limit_n = start, end - start + 1
        return self

    def limit(self, n):
        self.limit_n = n
        return self

    # ── evaluation ──
    def _filters_at(self, prefix: str) -> list[tuple[str, str, Any]]:
        """Filters on columns of the resource at ``prefix`` ('' for the table itself)."""
        out = []
        for path, op, value in self.filters:
            if not path.startswith(prefix):
                continue
            rest = path[len(prefix) :]
            if "." not in rest:
                out.append((rest, op, value))
        return out

    def _sort(self, rows: list[dict], key: str) -> list[dict]:
        for column, desc, nullsfirst in reversed(self.orders.get(key, [])):
            present = [r for r in rows if r.get(column) is not None]
            missing = [r for r in rows if r.get(column) is None]
            present.sort(key=lambda r: r[column], reverse=desc)
            first = desc if nullsfirst is None else nullsfirst  # PostgreSQL: NULLs sort as largest
            rows = missing + present if first else present + missing
        return rows

    def _materialize(self, table: str, row: dict, tree: dict, prefix: str) -> Optional[dict]:
        out = dict(row) if tree["star"] else {c: row.get(c) for c in tree["cols"]}
        for name, (inner, sub) in tree["embeds"].items():
            child_table, local, remote, to_one = RELATIONS[(table, name)]
            sub_prefix = f"{prefix}{name}."
            children = []
            for child in self.db.rows(child_table):
                if child.get(remote) != row.get(local) or row.get(local) is None:
                    continue
                if not all(_test(child, child_table, c, op, v) for c, op, v in self._filters_at(sub_prefix)):
                    continue
                if not all(_logic(child_table, "or", body)(child) for body in self.embed_logic.get(sub_prefix[:-1], [])):
                    continue
                built = self._materialize(child_table, child, sub, sub_prefix)
                if built is not None:
                    children.append(built)
            children = self._sort(children, name)
            if inner and not children:
                return None
            out[name] = (children[0] if children else None) if to_one else children
        return out

    def execute(self):
        if self.mode == "upsert":
            # A row matching every ``on_conflict`` column is updated, else one is added.
            rows = self.db.tables.setdefault(self.table, [])
            keys = [k.strip() for k in self.on_conflict.split(",")]
            for item in self.payload if isinstance(self.payload, list) else [self.payload]:
                existing = next((r for r in rows if all(r.get(k) == item.get(k) for k in keys)), None)
                if existing:
                    existing.update(copy.deepcopy(item))
                else:
                    if "id" not in item:
                        self.db.next_id += 1
                        item = {"id": f"new-{self.db.next_id}", **item}
                    rows.append(copy.deepcopy(item))
            return SimpleNamespace(data=self.payload if isinstance(self.payload, list) else [self.payload], count=None)
        if self.mode == "update":
            for column in self.payload:
                _check_column(self.table, column)
            hit = [r for r in self.db.rows(self.table) if all(_test(r, self.table, c, op, v) for c, op, v in self._filters_at(""))]
            for r in hit:
                r.update(self.payload)
            self.db.writes.append(SimpleNamespace(table=self.table, mode="update", rows=len(hit)))
            return SimpleNamespace(data=copy.deepcopy(hit), count=None)
        if self.mode == "insert":
            stored = []
            for row in self.payload:
                for column in row:
                    _check_column(self.table, column)
                if "id" in row and any(r.get("id") == row["id"] for r in self.db.rows(self.table)):
                    from postgrest.exceptions import APIError

                    raise APIError({"code": "23505", "message": f'duplicate key value violates unique constraint "{self.table}_pkey"'})
                self.db.next_id += 1
                stored.append({"id": f"new-{self.db.next_id}", **copy.deepcopy(row)})
            self.db.rows(self.table).extend(stored)
            self.db.writes.append(SimpleNamespace(table=self.table, mode="insert", rows=len(stored)))
            return SimpleNamespace(data=copy.deepcopy(stored), count=None)
        if self.mode == "delete":
            keep, gone = [], []
            for r in self.db.rows(self.table):
                (gone if all(_test(r, self.table, c, op, v) for c, op, v in self._filters_at("")) else keep).append(r)
            self.db.tables[self.table] = keep
            self.db.writes.append(SimpleNamespace(table=self.table, mode="delete", rows=len(gone)))
            return SimpleNamespace(data=copy.deepcopy(gone), count=None)

        tree = self.tree or _parse(self.table, "*")
        for path, _, _ in self.filters:
            node, table = tree, self.table
            *embeds, column = path.split(".")
            for name in embeds:  # PostgREST refuses a filter on a resource the select does not embed
                assert name in node["embeds"], f"filter {path} names {name}, which the select does not embed"
                table, node = RELATIONS[(table, name)][0], node["embeds"][name][1]
            if "->>" not in column:
                _check_column(table, column)
        rows = []
        for row in self.db.rows(self.table):
            if not all(_test(row, self.table, c, op, v) for c, op, v in self._filters_at("")):
                continue
            if not all(matches(row) for matches in self.logic):
                continue
            built = self._materialize(self.table, row, tree, "")
            if built is None:
                continue
            built["__row"] = row
            rows.append(built)
        for column, _, _ in self.orders.get("", []):
            _check_column(self.table, column)
        # Sort on the stored row so a column that is ordered on but not selected still counts.
        keyed = self._sort([{**r["__row"], "__built": r} for r in rows], "")
        rows = [k["__built"] for k in keyed]
        total = len(rows)
        end = None if self.limit_n is None else self.offset + self.limit_n
        page = rows[self.offset : end][: self.db.max_rows]
        self.db.requests.append(SimpleNamespace(table=self.table, filters=list(self.filters), returned=len(page)))
        for r in page:
            r.pop("__row", None)
        return SimpleNamespace(data=copy.deepcopy(page), count=total if self.count else None)


def _logic(table: str, op: str, body: str):
    """A row predicate for one ``or(...)`` or ``and(...)`` body."""
    tests = []
    for part in _split(body):
        nested = re.match(r"^(and|or)\((.*)\)$", part, re.S)
        if nested:
            tests.append(_logic(table, nested[1], nested[2]))
        else:
            column, fop, value = part.split(".", 2)
            tests.append(lambda row, c=column, o=fop, v=value: _test(row, table, c, o, v))
    combine = all if op == "and" else any
    return lambda row: combine(t(row) for t in tests)


def _instants(actual: Any, value: Any) -> tuple[Any, Any]:
    """Two ISO timestamps with a zone compare as instants, as timestamptz does; anything else as given."""
    if isinstance(actual, str) and isinstance(value, str) and "T" in actual and "T" in value:
        try:
            a, b = datetime.fromisoformat(actual), datetime.fromisoformat(value)
        except ValueError:
            return actual, value
        if a.tzinfo and b.tzinfo:
            return a, b
    return actual, value


def _test(row: dict, table: str, column: str, op: str, value: Any) -> bool:
    if op.startswith("not."):
        return not _test(row, table, column, op[4:], value)
    if "->>" in column:  # job_data->>user_id
        col, key = column.split("->>")
        actual = (row.get(col) or {}).get(key)
    else:
        _check_column(table, column)
        actual = row.get(column)
    if op == "is":
        return actual is None
    if op == "in":
        return actual in value
    if actual is None:
        return False
    if op in ("like", "ilike"):  # SQL LIKE: % any run of characters, _ one character; ILIKE ignores case
        pattern = "".join(".*" if c == "%" else "." if c == "_" else re.escape(c) for c in value)
        return re.fullmatch(pattern, str(actual), re.S | (re.I if op == "ilike" else 0)) is not None
    actual, value = _instants(actual, value)
    if op in ("eq", "neq"):  # NULL is neither equal nor unequal, so neq drops it too (above)
        same = actual == value if isinstance(actual, datetime) else str(actual) == str(value)
        return same if op == "eq" else not same
    return {"gte": actual >= value, "lte": actual <= value, "gt": actual > value, "lt": actual < value}[op]


class FakeDB:
    """``create_service_client()`` for tests: ``FakeDB(tables).client``."""

    def __init__(self, tables: dict[str, list[dict]], max_rows: int = 1000, rpcs: Optional[dict[str, Callable[[dict], Any]]] = None):
        self.tables = {name: [dict(r) for r in rows] for name, rows in tables.items()}
        self.requests: list[SimpleNamespace] = []
        self.writes: list[SimpleNamespace] = []
        self.calls: list[tuple[str, dict]] = []
        self.rpcs = rpcs or {}
        self.max_rows = max_rows
        self.next_id = 0

    def rows(self, table: str) -> list[dict]:
        return self.tables.setdefault(table, [])

    def table(self, name: str) -> Query:
        assert name in COLUMNS, f"unknown table {name}"
        return Query(self, name)

    def rpc(self, name: str, params: dict) -> SimpleNamespace:
        """``rpc(name, params).execute()``: what the test's stand-in returns, as PostgREST's body."""
        assert name in self.rpcs, f"no stand-in for the function {name}"
        self.calls.append((name, copy.deepcopy(params)))
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=copy.deepcopy(self.rpcs[name](params)), count=None))

    def client(self) -> "FakeDB":
        return self


# What PostgREST sends for a statement timeout (500): the code in Proxy-Status, as a HEAD answer has no body (#670).
STATEMENT_TIMEOUT = {"Proxy-Status": "PostgREST; error=57014"}


def postgrest_answering(status: int, headers: dict | None = None, content: bytes = b""):
    """A real postgrest client whose PostgREST answers every request with ``status``, ``headers``
    and ``content``: the errors postgrest itself raises for that answer, where FakeDB has none."""
    import httpx
    from postgrest import SyncPostgrestClient

    url = "https://test.supabase.co/rest/v1"
    transport = httpx.MockTransport(lambda request: httpx.Response(status, headers=headers or {}, content=content))
    return SyncPostgrestClient(url, http_client=httpx.Client(base_url=url, transport=transport))
