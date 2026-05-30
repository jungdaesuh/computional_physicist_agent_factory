# api.py — Simulator Catalog Management API
#
# This file implements the Simulator Catalog, which manages onboarding, license audits,
# deterministic OCI image builds, smoke tests, and query lookups for simulators.
#
# Use cases:
# 1. Onboarding new simulator manifests.
# 2. Auditing dependency licenses.
# 3. Running simulator builds and smoke tests.
# 4. Listing/retrieving active entries for execution.

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import shutil
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from factory.catalog.errors import (
    CatalogLicenseViolation,
    CatalogLookupError,
    ContainerBuildFailed,
    EntryQuarantined,
    ManifestRegistryDrift,
    ManifestValidationError,
    OnboardingNotApproved,
    SmokeTestFailed,
    StaleMaintenanceSignal,
)
from factory.catalog.events import EVENT_ENTRY_ONBOARDED, emit_event
from factory.catalog.gate_ledger import ONBOARDING_DECISION_ROOT, onboarding_decision

logger = logging.getLogger("factory.catalog.api")

if TYPE_CHECKING:
    from factory.catalog.build import ContainerRuntime
    from factory.catalog.smoke import SmokeRuntime

    # Factory: (simulator_id, manifest, smoke_input_path, sandbox_dir) -> SmokeRuntime.
    # Injected for tests; defaults to the adapter-seam runtime in production.
    SmokeRuntimeFactory = Callable[[str, "SimulatorManifest", Path, Path], "SmokeRuntime"]

# ---------- Type aliases ----------
SimulatorId = str
ManifestHash = str
ImageSha = str
ObservableName = str
DomainName = str
CatalogVersionHash = str


# ---------- Substrate SSOT ----------

# The on-disk root holding the curated, version-controlled real simulator manifests
# (spec 004 §5; "open-source simulator catalog is the substrate"). Each child dir is
# one `<simulator-id>/manifest.yaml` tree with its Dockerfile, license, schemas, and
# smoke fixtures. This is the SINGLE source of truth for which simulators are real and
# live-selectable — `onboard_shipped_manifests` seeds a live catalog from exactly these.
SHIPPED_MANIFEST_ROOT = Path("factory/catalog/manifests")

# Maintenance-recency bound (SPEC.md §5.1, docs/SPEC.md:141): "Last commit ≤ 24 months
# *or* explicit upstream stable-release tag." A manifest whose last_commit_date is older
# than this window — measured against the manifest's own last_observed_at, the documented
# reference instant the schema already carries — must instead pin a latest_stable_tag, or
# onboarding rejects it (StaleMaintenanceSignal). Externally-owned infra value: the
# acceptable staleness of an upstream is an ops/curation policy, not a code decision; it is
# expressed in months because the spec is. 24 months ≈ 730 days (the comparison is in days
# via timedelta, so the exact month-length variance is immaterial at this granularity).
_MAINTENANCE_RECENCY_DAYS: int = 730

# Echo-fixture simulator ids: `ReferenceAdapter`s that echo their control input rather
# than running real physics (factory/adapter/simulators/sim_a.py, sim_b.py). They exist
# ONLY to exercise the orchestrator/selector offline. They are NEVER real-physics
# simulators, so onboarding them into a production (live, no-test-seam) catalog would
# let the selector rank a fake above the real sims and let G4 see a meaningless run.
# `onboard` rejects them on the production path (LOUD); mock/test catalogs keep them.
_ECHO_FIXTURE_SIMULATOR_IDS = frozenset({"sim_a", "sim_b"})


# ---------- License enums ----------


class OsiApprovedLicense(StrEnum):
    MIT = "MIT"
    BSD_2 = "BSD-2-Clause"
    BSD_3 = "BSD-3-Clause"
    APACHE_2 = "Apache-2.0"
    GPL_2 = "GPL-2.0-only"
    GPL_2_PLUS = "GPL-2.0-or-later"
    GPL_3 = "GPL-3.0-only"
    GPL_3_PLUS = "GPL-3.0-or-later"
    LGPL_2_1 = "LGPL-2.1-only"
    LGPL_2_1_PLUS = "LGPL-2.1-or-later"
    LGPL_3 = "LGPL-3.0-only"
    LGPL_3_PLUS = "LGPL-3.0-or-later"
    AGPL_3 = "AGPL-3.0-only"
    AGPL_3_PLUS = "AGPL-3.0-or-later"
    MPL_2 = "MPL-2.0"
    ISC = "ISC"
    EPL_2 = "EPL-2.0"
    EUPL_1_2 = "EUPL-1.2"
    CDDL_1_0 = "CDDL-1.0"


class CarveOutLicense(StrEnum):
    CC0_1_0 = "CC0-1.0"
    CC_BY_4_0 = "CC-BY-4.0"
    PUBLIC_DOMAIN = "Public-Domain"


LicenseId = str


# ---------- Manifest sub-models ----------


class IOSchema(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    input_format: Literal["json", "yaml", "namelist", "toml", "hdf5", "netcdf", "binary-protobuf"]
    input_schema_path: str
    output_format: Literal["json", "yaml", "namelist", "toml", "hdf5", "netcdf", "binary-protobuf"]
    output_schema_path: str
    units_table_path: str | None = None


class ContainerRecipe(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    dockerfile_path: str
    base_image: str
    base_image_sha: ImageSha
    install_steps_hash: str
    smoke_test_target: str
    expected_smoke_runtime_seconds: float
    hermetic: bool = True
    non_hermetic_reason: str | None = None

    @model_validator(mode="after")
    def _hermetic_requires_no_reason(self) -> ContainerRecipe:
        if self.hermetic and self.non_hermetic_reason is not None:
            raise ValueError("non_hermetic_reason must be None when hermetic=True")
        if not self.hermetic and not self.non_hermetic_reason:
            raise ValueError("hermetic=False requires a non-empty non_hermetic_reason")
        return self


# Execution mode literal. A manifest declares HOW its solver process is hosted,
# independent of WHICH physics runs. Kept value-identical to
# factory.adapter.execution.ExecutionMode (W2-EXEC); a Literal alias is the same
# constraint regardless of declaring module, so Pydantic validation is unchanged.
ExecutionMode = Literal["in_process", "subprocess", "container"]


class InProcessRecipe(BaseModel):
    """Solver-callable recipe for the in-process / subprocess execution backends.

    `entrypoint` is a dotted path to the solver callable (e.g.
    "factory.adapter.solvers.quantum_fd:solve") the backend resolves via static
    importlib lookup. `pinned_packages` are (name, exact_version) pairs that
    feed the §2.3 content-hash and pin smoke determinism.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    entrypoint: str
    pinned_packages: tuple[tuple[str, str], ...]


class SubprocessRecipe(BaseModel):
    """Sandbox isolation knobs for the subprocess execution backend.

    Extends the in-process recipe with the genver-sandbox resource floor.
    `import_allowlist_path` is repo-relative and MUST permit numpy/scipy for the
    trusted first-party solver child (distinct from the genver code-gen allowlist).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    sandbox_cpu_seconds: int
    sandbox_address_space_bytes: int
    sandbox_wall_clock_seconds: float
    import_allowlist_path: str


class DependencyNode(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    version: str
    license: str
    # The verbatim upstream LICENSE text. MUST be non-empty: the §5.2 redistributability
    # audit scans this text for non-redistributable phrases, and an empty string passes
    # that scan vacuously ("".lower() matches no phrase) — a soundness hole that would let
    # a dependency carrying a "non-commercial" rider slip through with no license proof at
    # all. An empty/whitespace-only license_text is rejected at manifest LOAD (integrity
    # boundary), forcing the author to supply the real text the auditor can inspect.
    license_text: str
    source_url: str
    is_data_file: bool = False
    redistributable_in_container: bool = True
    notes: str | None = None

    @field_validator("license_text")
    @classmethod
    def _license_text_non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError(
                "license_text must be non-empty: the §5.2 redistributability phrase scan "
                "is vacuous on empty text. Supply the verbatim upstream LICENSE text."
            )
        return value


class DependencyGraph(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    mpi_flavor: Literal["none", "openmpi", "mpich", "intel-mpi-redistributable", "mvapich2"]
    blas_variant: Literal["openblas", "blis", "reference-blas", "none"]
    cuda_version: str | None = None
    compiler: str
    os_family: Literal["debian", "ubuntu", "alpine", "rhel-derivative", "rocky", "alma"]
    nodes: tuple[DependencyNode, ...]
    edges: tuple[tuple[str, str], ...]


class MaintenanceSignal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    upstream_repo_url: str
    last_commit_date: datetime.datetime | None = None
    latest_stable_tag: str | None = None
    last_observed_at: datetime.datetime


class KnownPathology(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    pathology_id: str
    description: str
    affected_regime: str
    detection_hint: str | None = None


class EquivalencePair(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Additive-since-v1 fields dropped from the manifest hash while at their default
    # (None), so adding the distinct `mixed` legs leaves every pre-existing manifest's
    # manifest_hash byte-identical (see compute_manifest_hash). A populated leg DOES
    # re-enter the hash — content identity is preserved, back-compat is not faked.
    _ADDITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"tolerance_relative", "tolerance_absolute"}
    )

    observable: ObservableName
    cross_simulator_id: SimulatorId
    # The single legacy scalar bound. For ``relative``/``absolute`` it IS the bound;
    # for ``mixed`` it is the back-compat fallback used only when the two distinct
    # legs below are both absent (no shipped manifest uses ``mixed`` today).
    tolerance: float
    tolerance_kind: Literal["relative", "absolute", "mixed"]
    # The two distinct ASME V&V 20 legs for ``mixed`` agreement: the comparison uses
    # ``max(tolerance_relative * |primary|, tolerance_absolute)``. Both are populated
    # together for a ``mixed`` pair; both stay None for a single-scalar pair (the
    # cross-runner then degenerates to ``tolerance``). They are additive/optional so a
    # pre-existing manifest or registry row keeps validating unchanged.
    tolerance_relative: float | None = None
    tolerance_absolute: float | None = None
    notes: str | None = None


class SimulatorCapabilities(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    computed_observables: tuple[ObservableName, ...]
    supported_regimes: tuple[str, ...]
    explicit_limits: tuple[str, ...]
    fidelity_levels: tuple[Literal["dry_run", "surrogate", "mid_fidelity", "oracle"], ...]


class SimulatorManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal["1.0"]
    simulator_id: SimulatorId
    display_name: str
    domain: str
    license: str
    license_notice_path: str | None = None
    capabilities: SimulatorCapabilities
    io_schema: IOSchema
    container_recipe: ContainerRecipe
    # execution_mode declares which backend hosts the solver. Defaults to
    # "container" so every spec-004 manifest authored before this field keeps its
    # original behaviour. in_process/subprocess manifests carry the extra recipe(s)
    # below; the container_recipe stays REQUIRED (Phase-B/OCI SSOT, smoke ref lives there).
    execution_mode: ExecutionMode = "container"
    in_process_recipe: InProcessRecipe | None = None
    subprocess_recipe: SubprocessRecipe | None = None
    dependency_graph: DependencyGraph
    maintenance_signal: MaintenanceSignal
    known_pathologies: tuple[KnownPathology, ...] = Field(default_factory=tuple)
    cross_simulator_equivalence_map: tuple[EquivalencePair, ...] = Field(default_factory=tuple)
    manifest_hash: ManifestHash

    @model_validator(mode="after")
    def _enforce_maintenance(self) -> SimulatorManifest:
        """Enforce the §5.1 maintenance bound: a recent commit OR a stable tag.

        Two gates, both keyed off the manifest's own ``last_observed_at`` reference:
        (1) at least one of ``last_commit_date`` / ``latest_stable_tag`` must be present
        (an entry with neither has no maintenance evidence at all); (2) if the only
        evidence is a ``last_commit_date`` older than ``_MAINTENANCE_RECENCY_DAYS``, the
        upstream is stale and MUST instead pin a ``latest_stable_tag`` — a stale commit
        without a release tag rejects loudly (``StaleMaintenanceSignal``). A stable tag
        always satisfies the bound regardless of commit age (the spec's explicit
        "*or* ... stable-release tag" escape for mature, infrequently-committed code).
        """
        ms = self.maintenance_signal
        if ms.last_commit_date is None and not ms.latest_stable_tag:
            raise ValueError("MaintenanceSignal requires last_commit_date or latest_stable_tag")
        if (
            ms.last_commit_date is not None
            and not ms.latest_stable_tag
            and (ms.last_observed_at - ms.last_commit_date)
            > datetime.timedelta(days=_MAINTENANCE_RECENCY_DAYS)
        ):
            raise StaleMaintenanceSignal(
                f"MaintenanceSignal for {self.simulator_id} is stale: last_commit_date "
                f"{ms.last_commit_date.isoformat()} is older than "
                f"{_MAINTENANCE_RECENCY_DAYS} days before last_observed_at "
                f"{ms.last_observed_at.isoformat()} and no latest_stable_tag is pinned. "
                "Pin an upstream stable-release tag or onboard a maintained fork (SPEC §5.1)."
            )
        return self

    @model_validator(mode="after")
    def _enforce_execution_recipe(self) -> SimulatorManifest:
        """A non-container execution_mode must carry the recipe it needs (LOUD)."""
        if self.execution_mode in ("in_process", "subprocess") and self.in_process_recipe is None:
            raise ValueError(
                f"execution_mode={self.execution_mode!r} requires in_process_recipe"
            )
        if self.execution_mode == "subprocess" and self.subprocess_recipe is None:
            raise ValueError("execution_mode='subprocess' requires subprocess_recipe")
        return self


# ---------- Catalog entry (post-onboarding record) ----------


class EntryStatus(StrEnum):
    ACTIVE = "active"
    QUARANTINED = "quarantined"
    DEPRECATED = "deprecated"


class SmokeTestRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    ran_at: datetime.datetime
    image_sha: ImageSha
    reference_path: str
    actual_output_path: str
    diff_path: str | None = None
    max_field_residual: float
    passed: bool
    runtime_seconds: float


class CatalogEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    simulator_id: SimulatorId
    manifest_hash: ManifestHash
    manifest_path: str
    image_sha: ImageSha
    status: EntryStatus
    onboarded_at: datetime.datetime
    last_reverified_at: datetime.datetime | None = None
    last_smoke_test: SmokeTestRecord
    license_audit_report_path: str


# ---------- Reports ----------


class LicenseFinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    node_name: str
    node_version: str
    declared_license: str
    osi_approved: bool
    redistributable_in_container: bool
    is_data_file: bool
    verdict: Literal["allow", "deny"]
    deny_reason: str | None = None


class LicenseAuditReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    simulator_id: SimulatorId
    audited_at: datetime.datetime
    nodes_checked: int
    findings: tuple[LicenseFinding, ...]
    overall_verdict: Literal["allow", "deny"]
    osi_db_snapshot_hash: str


class ReverificationReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    ran_at: datetime.datetime
    entries_checked: int
    entries_passed: tuple[SimulatorId, ...]
    entries_quarantined: tuple[SimulatorId, ...]
    notes: tuple[str, ...]


def compute_manifest_hash(m: SimulatorManifest) -> ManifestHash:
    """Deterministic content hash of a manifest, excluding the ``manifest_hash`` field.

    Additive-since-v1 fields on nested ``EquivalencePair`` entries that still hold
    their default (None) are dropped from the canonical payload, so adding the distinct
    ``mixed`` legs leaves every pre-existing manifest's hash byte-identical while a
    populated leg correctly re-enters the hash (the back-compat primitive — never a
    silent identity change for unmodified content)."""
    payload = m.model_dump(exclude={"manifest_hash"}, mode="json")
    for pair_model, pair_payload in zip(
        m.cross_simulator_equivalence_map,
        payload.get("cross_simulator_equivalence_map", ()),
        strict=True,
    ):
        for field_name in EquivalencePair._ADDITIVE_FIELDS:
            if getattr(pair_model, field_name) is None:
                pair_payload.pop(field_name, None)
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    return ManifestHash(hashlib.sha256(canonical).hexdigest())


def _license_audit_report_path(simulator_id: SimulatorId) -> Path:
    """Canonical on-disk path of the JSON license-audit report for one entry."""
    return Path("runs/catalog") / simulator_id / "audits" / "license_audit_report.json"


def _load_and_verify_manifest(manifest_path: Path) -> SimulatorManifest:
    """Load a manifest and enforce the §5.1-step-3 tamper check (LOUD).

    The manifest MUST carry a `manifest_hash` that matches the canonical-JSON
    recompute over the rest of its content. An absent hash is rejected — minting
    one for arbitrary content would skip drift verification entirely (the G-05
    tamper bypass). A present-but-wrong hash is rejected as drift. This is an
    integrity boundary: both failure paths raise loudly.
    """
    with open(manifest_path, encoding="utf-8") as f:
        try:
            data = yaml.safe_load(f)
        except yaml.YAMLError as e:
            raise ManifestValidationError(f"Invalid YAML content: {e}") from e
    if not isinstance(data, dict):
        raise ManifestValidationError(f"Manifest must be a YAML object: {manifest_path}")
    if "manifest_hash" not in data or not data["manifest_hash"]:
        raise ManifestValidationError(
            f"Manifest {manifest_path} is missing manifest_hash. Author it with "
            "compute_manifest_hash(...) and commit the value; onboarding will not "
            "mint a hash for unverified content."
        )
    try:
        manifest = SimulatorManifest(**data)
    except ValidationError as e:
        raise ManifestValidationError(f"Schema validation failed: {e}") from e
    computed = compute_manifest_hash(manifest)
    if manifest.manifest_hash != computed:
        raise ManifestValidationError(
            f"manifest_hash drift for {manifest.simulator_id}: declared "
            f"{manifest.manifest_hash}, recomputed {computed}"
        )
    return manifest


# ---------- Catalog API ----------


class Catalog:
    """The curated registry of open-source simulators."""

    def __init__(
        self,
        registry_path: Path,
        manifest_root: Path,
        license_db_path: Path,
        builder_backend: Literal["docker-buildx", "podman", "mock"] = "docker-buildx",
        mock_mode: bool = False,
        container_runtime: ContainerRuntime | None = None,
        smoke_runtime_factory: SmokeRuntimeFactory | None = None,
        require_human_approval: bool = False,
    ) -> None:
        """Initializes the Catalog manager.

        `smoke_runtime_factory` injects how a manifest's solver is executed for
        the smoke test. It defaults to the adapter-seam runtime
        (`factory.adapter.load(simulator_id).run(...)`); tests inject a runtime
        that exercises the real solver directly.

        `require_human_approval` arms the §5.4/§5.9 human onboarding gate. When True,
        ``onboard`` refuses to persist an entry ACTIVE unless a standing ``approve``
        decision for the candidate's exact ``manifest_hash`` is present in the
        onboarding-decision ledger (``OnboardingNotApproved`` otherwise). Default False
        preserves the Phase-A shared-path behavior (the audit ledger is read only to
        enrich the emitted event). The live Phase-B/C operator constructs the catalog
        with this True; mock/test catalogs leave it False.
        """
        logger.info("Catalog.__init__(registry_path=%s, mock_mode=%s)", registry_path, mock_mode)
        self.registry_path = Path(registry_path)
        self.manifest_root = Path(manifest_root)
        self.license_db_path = Path(license_db_path)
        self.builder_backend = builder_backend
        self.mock_mode = mock_mode
        self.container_runtime = container_runtime
        self.smoke_runtime_factory = smoke_runtime_factory
        self.require_human_approval = require_human_approval

        # check_same_thread=False: the spec-003 §5.2 orchestrator runs each gate body
        # inside a per-gate-timeout WORKER THREAD, and the live G0/G1.5/G2.5 catalog
        # reads happen on that worker — a different thread than the one that opened
        # this connection. Without this flag sqlite3 raises ProgrammingError on the
        # cross-thread handle use. Gates run STRICTLY SEQUENTIALLY (never concurrently;
        # the orchestrator awaits each gate's future before dispatching the next), so a
        # single connection handed off across threads is safe — but ONLY if no two
        # threads ever touch it at the same instant. ``_db_lock`` enforces (and
        # documents) that invariant: every connection access is serialized through it,
        # turning "sequential by orchestrator convention" into "serialized by
        # construction". This is an integrity boundary, not a defensive add-on.
        self._db_lock = threading.Lock()
        if not mock_mode:
            self.registry_path.parent.mkdir(parents=True, exist_ok=True)
            self._db_conn = sqlite3.connect(self.registry_path, check_same_thread=False)
            # WAL + busy_timeout so the operator's on-demand catalog readers can
            # coexist with a concurrent writer on the same registry file without
            # "database is locked". WAL is a no-op for the in-memory mock DB, so
            # it is only applied to the file-backed connection.
            self._db_conn.execute("PRAGMA journal_mode = WAL;")
            self._db_conn.execute("PRAGMA busy_timeout = 5000;")
        else:
            self._db_conn = sqlite3.connect(":memory:", check_same_thread=False)

        self._db_conn.row_factory = sqlite3.Row
        self._bootstrap_schema()
        self._load_license_db()

    @contextmanager
    def _locked_cursor(self) -> Iterator[sqlite3.Cursor]:
        """Yield a cursor while holding ``_db_lock`` (the cross-thread serializer).

        Every read/write that touches ``_db_conn`` goes through here so the
        connection — opened with ``check_same_thread=False`` for the gate worker
        threads (see ``__init__``) — is never used by two threads at once. The lock
        is held for the whole operation including any enclosing transaction.
        """
        with self._db_lock:
            yield self._db_conn.cursor()

    def _bootstrap_schema(self) -> None:
        """Configures database tables and indices."""
        with self._locked_cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS catalog_entries (
                    simulator_id          TEXT PRIMARY KEY,
                    manifest_hash         TEXT NOT NULL,
                    manifest_path         TEXT NOT NULL,
                    image_sha             TEXT NOT NULL,
                    status                TEXT NOT NULL CHECK (
                        status IN ('active','quarantined','deprecated')
                    ),
                    onboarded_at          TEXT NOT NULL,
                    last_reverified_at    TEXT,
                    last_smoke_test_json  TEXT NOT NULL,
                    license_audit_path    TEXT NOT NULL,
                    domain                TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # Idempotent migration for registries created before the `domain` column
            # (the cross-simulator-coverage SSOT join keys on it). A pre-existing
            # file-backed DB has no `domain` column; add it once. The DEFAULT '' keeps
            # any legacy row valid until its next onboard() re-stamps the real domain.
            existing_columns = {
                str(col["name"])
                for col in cursor.execute("PRAGMA table_info(catalog_entries);").fetchall()
            }
            if "domain" not in existing_columns:
                cursor.execute(
                    "ALTER TABLE catalog_entries ADD COLUMN domain TEXT NOT NULL DEFAULT '';"
                )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS catalog_observables (
                    simulator_id    TEXT NOT NULL,
                    observable      TEXT NOT NULL,
                    PRIMARY KEY (simulator_id, observable),
                    FOREIGN KEY (simulator_id)
                        REFERENCES catalog_entries(simulator_id) ON DELETE CASCADE
                );
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS catalog_equivalence (
                    observable          TEXT NOT NULL,
                    simulator_id_a      TEXT NOT NULL,
                    simulator_id_b      TEXT NOT NULL,
                    tolerance           REAL NOT NULL,
                    tolerance_kind      TEXT NOT NULL CHECK (
                        tolerance_kind IN ('relative','absolute','mixed')
                    ),
                    notes               TEXT,
                    tolerance_relative  REAL,
                    tolerance_absolute  REAL,
                    PRIMARY KEY (observable, simulator_id_a, simulator_id_b),
                    FOREIGN KEY (simulator_id_a)
                        REFERENCES catalog_entries(simulator_id) ON DELETE CASCADE,
                    FOREIGN KEY (simulator_id_b)
                        REFERENCES catalog_entries(simulator_id) ON DELETE CASCADE
                );
                """
            )
            # Idempotent migration for registries created before the distinct ASME V&V 20
            # ``mixed`` legs (mirrors the catalog_entries `domain`-column migration above).
            # A pre-existing file-backed DB has the table without these two columns; add
            # each once. They are NULLABLE, so every legacy single-scalar row stays valid
            # and the cross-runner falls back to the single `tolerance`.
            equivalence_columns = {
                str(col["name"])
                for col in cursor.execute("PRAGMA table_info(catalog_equivalence);").fetchall()
            }
            if "tolerance_relative" not in equivalence_columns:
                cursor.execute(
                    "ALTER TABLE catalog_equivalence ADD COLUMN tolerance_relative REAL;"
                )
            if "tolerance_absolute" not in equivalence_columns:
                cursor.execute(
                    "ALTER TABLE catalog_equivalence ADD COLUMN tolerance_absolute REAL;"
                )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_entries_status ON catalog_entries(status);"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_entries_domain ON catalog_entries(domain);"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_observables_obs "
                "ON catalog_observables(observable);"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_equivalence_obs "
                "ON catalog_equivalence(observable);"
            )
            self._db_conn.commit()

    def _load_license_db(self) -> None:
        """Loads static software license maps and carve-outs."""
        osi_path = self.license_db_path / "licenses-osi.json"
        carveouts_path = self.license_db_path / "redistributable-carveouts.json"

        if osi_path.exists():
            with open(osi_path, encoding="utf-8") as f:
                data = json.load(f)
                self._osi_licenses = frozenset(data.get("licenses", []))
                self._osi_snapshot_hash = data.get("snapshot_hash", "default-hash")
        else:
            self._osi_licenses = frozenset(item.value for item in OsiApprovedLicense)
            self._osi_snapshot_hash = "embedded-default-hash"

        if carveouts_path.exists():
            with open(carveouts_path, encoding="utf-8") as f:
                data = json.load(f)
                self._carveouts = data.get("carve_outs", [])
        else:
            self._carveouts = []

    # --- Onboarding ---

    def _is_test_posture(self) -> bool:
        """True when this catalog is a test/mock instance, not the live substrate.

        The single signal the echo-fixture firewall keys on: the catalog is in mock
        mode OR a test smoke runtime was injected (``smoke_runtime_factory``). The real
        production catalog (``factory.operator.live``) constructs ``mock_mode=False``
        with no injected runtime/factory, so it is NOT a test posture and echo fixtures
        cannot enter it.
        """
        return self.mock_mode or self.smoke_runtime_factory is not None

    def onboard(
        self,
        manifest_path: Path,
        attempt_id: str | None = None,
        *,
        control_root: Path = ONBOARDING_DECISION_ROOT,
    ) -> CatalogEntry:
        """Runs the onboarding validation pipeline for a new manifest.

        ``control_root`` is the catalog-local location holding the append-only
        onboarding-decision ledger. Defaults to the same ``runs/catalog`` root the
        license-audit and smoke artifacts use; the operator points it at its mutation
        runs dir.

        How that ledger is used depends on ``require_human_approval`` (ctor):
        - False (Phase-A shared path, the default): the ledger is consulted only to
          enrich the emitted ``entry_onboarded`` event with the human approver — an
          audit read, never a flow gate.
        - True (live Phase-B/C path): the §5.4/§5.9 human gate. Before any audit/build/
          smoke work, ``onboard`` requires a standing ``approve`` decision for this
          manifest's exact ``manifest_hash``; an absent or ``reject`` latest decision
          raises ``OnboardingNotApproved`` and the entry is never persisted.
        """
        logger.info("onboard(manifest_path=%s, attempt_id=%s) called", manifest_path, attempt_id)
        manifest_path = Path(manifest_path)
        if not manifest_path.exists():
            raise CatalogLookupError(f"Manifest file not found: {manifest_path}")

        # 1. Load + verify manifest hash (LOUD; no headerless placeholder bypass).
        manifest = _load_and_verify_manifest(manifest_path)

        # 1b. Echo-fixture firewall (integrity boundary): an echo-fixture id may only be
        # onboarded into a test/mock catalog, never the live production substrate. A live
        # catalog (mock_mode=False, no injected test smoke seam) that admitted sim_a/sim_b
        # would let the selector rank a control-echoing fake against the real simulators.
        if (
            manifest.simulator_id in _ECHO_FIXTURE_SIMULATOR_IDS
            and not self._is_test_posture()
        ):
            raise ManifestValidationError(
                f"Refusing to onboard echo-fixture simulator {manifest.simulator_id!r} into a "
                "live catalog: echo fixtures (ReferenceAdapters) compute no real physics and are "
                "confined to mock_mode / injected-smoke-seam test catalogs. The live substrate "
                "carries only the real shipped manifests (see onboard_shipped_manifests)."
            )

        # 1c. Human onboarding gate (integrity boundary; §5.4/§5.9). When armed
        # (require_human_approval=True, the live Phase-B/C path), an entry may reach
        # ACTIVE only if a human persisted a standing ``approve`` for THIS manifest_hash.
        # The check precedes the costly license/build/smoke work: an un-approved or
        # rejected manifest is refused loudly before any image is built. Default-off
        # catalogs (Phase-A shared path) skip this and treat the ledger as audit-only.
        if self.require_human_approval:
            gate_decision = onboarding_decision(manifest.manifest_hash, control_root)
            if gate_decision is None or gate_decision.decision == "reject":
                latest = "absent" if gate_decision is None else "reject"
                raise OnboardingNotApproved(
                    f"Refusing to onboard {manifest.simulator_id!r}: the latest human "
                    f"onboarding decision for manifest_hash {manifest.manifest_hash} is "
                    f"{latest}. A standing 'approve' for the exact manifest content is "
                    "required before activation (record one via record_onboarding_decision)."
                )

        # 2. License audit (writes the JSON report; the entry points at the file,
        # not its parent directory — fixes the buggy directory pointer).
        self.audit_license(manifest_path)
        audit_report_path = _license_audit_report_path(manifest.simulator_id)

        # 3. Build reproducible image
        image_sha = self.build(manifest_path, attempt_id)

        # 4. Copy the manifest tree into manifest_root so smoke/reverify resolve it.
        target_dir = self.manifest_root / manifest.simulator_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target_manifest_path = target_dir / "manifest.yaml"
        if target_dir.resolve() != manifest_path.parent.resolve():
            shutil.copytree(manifest_path.parent, target_dir, dirs_exist_ok=True)
        # Re-serialize the verified manifest verbatim (hash already validated).
        with open(target_manifest_path, "w", encoding="utf-8") as f:
            yaml.dump(manifest.model_dump(mode="json"), f, sort_keys=True)

        # 5. Smoke test — runs the manifest's solver via the execution seam and
        # compares to the analytic reference; raises SmokeTestFailed on divergence.
        smoke_record = self.smoke(manifest.simulator_id, attempt_id)

        # 6. Assemble entry and save to DB
        entry = CatalogEntry(
            simulator_id=manifest.simulator_id,
            manifest_hash=manifest.manifest_hash,
            manifest_path=str(target_manifest_path),
            image_sha=image_sha,
            status=EntryStatus.ACTIVE,
            onboarded_at=datetime.datetime.now(datetime.UTC),
            last_reverified_at=None,
            last_smoke_test=smoke_record,
            license_audit_report_path=str(audit_report_path),
        )

        # Hold the cross-thread serializer for the whole persist transaction (the
        # connection is shared across gate worker threads; see __init__).
        try:
            with self._db_lock, self._db_conn:
                cursor = self._db_conn.cursor()
                cursor.execute(
                    """
                    INSERT INTO catalog_entries (
                        simulator_id, manifest_hash, manifest_path, image_sha,
                        status, onboarded_at, last_reverified_at, last_smoke_test_json,
                        license_audit_path, domain
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(simulator_id) DO UPDATE SET
                        manifest_hash=excluded.manifest_hash,
                        manifest_path=excluded.manifest_path,
                        image_sha=excluded.image_sha,
                        status=excluded.status,
                        last_reverified_at=excluded.last_reverified_at,
                        last_smoke_test_json=excluded.last_smoke_test_json,
                        license_audit_path=excluded.license_audit_path,
                        domain=excluded.domain
                    """,
                    (
                        entry.simulator_id,
                        entry.manifest_hash,
                        entry.manifest_path,
                        entry.image_sha,
                        entry.status.value,
                        entry.onboarded_at.isoformat(),
                        None,
                        entry.last_smoke_test.model_dump_json(),
                        entry.license_audit_report_path,
                        manifest.domain,
                    ),
                )

                # Populate observables
                cursor.execute(
                    "DELETE FROM catalog_observables WHERE simulator_id = ?", (entry.simulator_id,)
                )
                for obs in manifest.capabilities.computed_observables:
                    cursor.execute(
                        "INSERT INTO catalog_observables (simulator_id, observable) VALUES (?, ?)",
                        (entry.simulator_id, obs),
                    )

                # Populate equivalence mapping in both directions
                cursor.execute(
                    """
                    DELETE FROM catalog_equivalence
                    WHERE simulator_id_a = ? OR simulator_id_b = ?
                    """,
                    (entry.simulator_id, entry.simulator_id),
                )
                for eq in manifest.cross_simulator_equivalence_map:
                    cursor.execute(
                        "SELECT 1 FROM catalog_entries WHERE simulator_id = ?",
                        (eq.cross_simulator_id,),
                    )
                    exists = (
                        cursor.fetchone() is not None or eq.cross_simulator_id == entry.simulator_id
                    )
                    if exists:
                        cursor.execute(
                            """
                            INSERT OR IGNORE INTO catalog_equivalence (
                                observable,
                                simulator_id_a,
                                simulator_id_b,
                                tolerance,
                                tolerance_kind,
                                notes,
                                tolerance_relative,
                                tolerance_absolute
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                eq.observable,
                                entry.simulator_id,
                                eq.cross_simulator_id,
                                eq.tolerance,
                                eq.tolerance_kind,
                                eq.notes,
                                eq.tolerance_relative,
                                eq.tolerance_absolute,
                            ),
                        )
                        cursor.execute(
                            """
                            INSERT OR IGNORE INTO catalog_equivalence (
                                observable,
                                simulator_id_a,
                                simulator_id_b,
                                tolerance,
                                tolerance_kind,
                                notes,
                                tolerance_relative,
                                tolerance_absolute
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                eq.observable,
                                eq.cross_simulator_id,
                                entry.simulator_id,
                                eq.tolerance,
                                eq.tolerance_kind,
                                eq.notes,
                                eq.tolerance_relative,
                                eq.tolerance_absolute,
                            ),
                        )
        except sqlite3.Error as e:
            raise ManifestRegistryDrift(f"Registry DB persist failed: {e}") from e

        # 7. Atomic-activate point reached (the entry is persisted ACTIVE): emit the
        # durable factory.catalog.entry_onboarded event (spec 004 §5.5 step 7). The
        # approver, if a human persisted an onboarding decision for THIS manifest_hash
        # (gate_ledger), is attached for audit. On the Phase-A shared path
        # (require_human_approval=False) this is a pure read-only enrichment and a
        # decision is the operator's out-of-band audit substrate; on the live path the
        # standing approval was already enforced as a flow gate in step 1c above. Either
        # way the recorded approver is the human who signed off on this manifest_hash.
        # emit_event is a no-op when no telemetry sink is bound (onboarding usually runs
        # outside a cycle).
        decision = onboarding_decision(entry.manifest_hash, control_root)
        emit_event(
            EVENT_ENTRY_ONBOARDED,
            {
                "simulator_id": entry.simulator_id,
                "manifest_hash": entry.manifest_hash,
                "image_sha": entry.image_sha,
                "approver": decision.reviewer_id if decision is not None else None,
            },
        )

        return entry

    # --- Lookup ---

    def get(self, simulator_id: SimulatorId) -> CatalogEntry:
        """Retrieves a catalog entry by simulator ID."""
        with self._locked_cursor() as cursor:
            cursor.execute("SELECT * FROM catalog_entries WHERE simulator_id = ?", (simulator_id,))
            row = cursor.fetchone()
        if not row:
            raise CatalogLookupError(f"Simulator {simulator_id} not found in catalog")

        entry = CatalogEntry(
            simulator_id=row["simulator_id"],
            manifest_hash=row["manifest_hash"],
            manifest_path=row["manifest_path"],
            image_sha=row["image_sha"],
            status=EntryStatus(row["status"]),
            onboarded_at=datetime.datetime.fromisoformat(row["onboarded_at"]),
            last_reverified_at=datetime.datetime.fromisoformat(row["last_reverified_at"])
            if row["last_reverified_at"]
            else None,
            last_smoke_test=SmokeTestRecord.model_validate_json(row["last_smoke_test_json"]),
            license_audit_report_path=row["license_audit_path"],
        )

        if entry.status == EntryStatus.QUARANTINED:
            raise EntryQuarantined(f"Simulator {simulator_id} is quarantined")

        return entry

    def list_entries(self, status: EntryStatus = EntryStatus.ACTIVE) -> list[CatalogEntry]:
        """Lists entries matching a status."""
        with self._locked_cursor() as cursor:
            cursor.execute("SELECT * FROM catalog_entries WHERE status = ?", (status.value,))
            rows = cursor.fetchall()
        entries = []
        for row in rows:
            entries.append(
                CatalogEntry(
                    simulator_id=row["simulator_id"],
                    manifest_hash=row["manifest_hash"],
                    manifest_path=row["manifest_path"],
                    image_sha=row["image_sha"],
                    status=EntryStatus(row["status"]),
                    onboarded_at=datetime.datetime.fromisoformat(row["onboarded_at"]),
                    last_reverified_at=datetime.datetime.fromisoformat(row["last_reverified_at"])
                    if row["last_reverified_at"]
                    else None,
                    last_smoke_test=SmokeTestRecord.model_validate_json(
                        row["last_smoke_test_json"]
                    ),
                    license_audit_report_path=row["license_audit_path"],
                )
            )
        return entries

    def list_for_observable(self, observable: ObservableName) -> list[CatalogEntry]:
        """Lists active entries that compute a specific observable."""
        with self._locked_cursor() as cursor:
            cursor.execute(
                """
                SELECT e.* FROM catalog_entries e
                JOIN catalog_observables o ON e.simulator_id = o.simulator_id
                WHERE o.observable = ? AND e.status = 'active'
                """,
                (observable,),
            )
            rows = cursor.fetchall()
        entries = []
        for row in rows:
            entries.append(
                CatalogEntry(
                    simulator_id=row["simulator_id"],
                    manifest_hash=row["manifest_hash"],
                    manifest_path=row["manifest_path"],
                    image_sha=row["image_sha"],
                    status=EntryStatus(row["status"]),
                    onboarded_at=datetime.datetime.fromisoformat(row["onboarded_at"]),
                    last_reverified_at=datetime.datetime.fromisoformat(row["last_reverified_at"])
                    if row["last_reverified_at"]
                    else None,
                    last_smoke_test=SmokeTestRecord.model_validate_json(
                        row["last_smoke_test_json"]
                    ),
                    license_audit_report_path=row["license_audit_path"],
                )
            )
        return entries

    def equivalence_pairs(self, observable: ObservableName) -> list[EquivalencePair]:
        """Retrieves cross-simulator equivalence mappings for an observable."""
        with self._locked_cursor() as cursor:
            cursor.execute("SELECT * FROM catalog_equivalence WHERE observable = ?", (observable,))
            rows = cursor.fetchall()
        pairs = []
        for row in rows:
            pairs.append(
                EquivalencePair(
                    observable=row["observable"],
                    cross_simulator_id=row["simulator_id_b"],
                    tolerance=row["tolerance"],
                    tolerance_kind=row["tolerance_kind"],
                    tolerance_relative=row["tolerance_relative"],
                    tolerance_absolute=row["tolerance_absolute"],
                    notes=row["notes"],
                )
            )
        return pairs

    def cross_simulator_coverage(self) -> dict[DomainName, tuple[ObservableName, ...]]:
        """Map each active domain to the observables it can cross-validate (SPEC §11 SSOT).

        Returns ``{domain -> observables}`` where each observable is *cross-validatable*
        in that domain: at least two ACTIVE entries that (a) share the same ``domain``,
        (b) both list the observable in ``catalog_observables``, and (c) are bound by a
        BIDIRECTIONAL ``EquivalencePair`` on that observable (both directed rows present
        in ``catalog_equivalence``). A domain with no such observable is OMITTED, so
        ``domain in result`` is exactly "this active domain has cross-simulator
        validation enabled for ≥1 observable" — the SPEC §11 acceptance predicate the
        validation/state-machine layers consume. Observables are sorted; the value tuple
        is the sorted set of cross-validatable observables for that domain.

        Read-only: it reflects current registry state (quarantined entries drop out,
        since their rows are not ``status='active'``).
        """
        with self._locked_cursor() as cursor:
            # A directed equivalence row (O, a, b) is promoted to a cross-validatable
            # finding only when its REVERSE (O, b, a) also exists, both endpoints are
            # active and same-domain, and both list O. a<b deduplicates the symmetric pair.
            cursor.execute(
                """
                SELECT DISTINCT ea.domain AS domain, eq.observable AS observable
                FROM catalog_equivalence eq
                JOIN catalog_equivalence rev
                    ON rev.observable = eq.observable
                    AND rev.simulator_id_a = eq.simulator_id_b
                    AND rev.simulator_id_b = eq.simulator_id_a
                JOIN catalog_entries ea ON ea.simulator_id = eq.simulator_id_a
                JOIN catalog_entries eb ON eb.simulator_id = eq.simulator_id_b
                JOIN catalog_observables oa
                    ON oa.simulator_id = eq.simulator_id_a AND oa.observable = eq.observable
                JOIN catalog_observables ob
                    ON ob.simulator_id = eq.simulator_id_b AND ob.observable = eq.observable
                WHERE eq.simulator_id_a < eq.simulator_id_b
                    AND ea.status = 'active'
                    AND eb.status = 'active'
                    AND ea.domain = eb.domain
                    AND ea.domain != ''
                ORDER BY domain, observable
                """
            )
            rows = cursor.fetchall()
        coverage: dict[DomainName, list[ObservableName]] = {}
        for row in rows:
            coverage.setdefault(row["domain"], []).append(row["observable"])
        return {domain: tuple(observables) for domain, observables in coverage.items()}

    def active_domains(self) -> frozenset[DomainName]:
        """The distinct non-empty domains the catalog currently hosts ACTIVE entries for.

        Read-only registry projection. Used to reconcile an operational
        ``DomainScope.allowed_domains`` against what the catalog actually hosts: an
        allowed domain ABSENT here is an onboarding gap (no simulator at all), while
        one present here but missing from ``cross_simulator_coverage()`` is a
        catalog-growth gap (a single simulator, no cross-validatable sibling).
        """
        with self._locked_cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT domain FROM catalog_entries "
                "WHERE status = 'active' AND domain != ''"
            )
            rows = cursor.fetchall()
        return frozenset(row["domain"] for row in rows)

    def version_hash(self) -> CatalogVersionHash:
        """Stable SHA-256 state signature of the current catalog registry entries."""
        with self._locked_cursor() as cursor:
            cursor.execute(
                "SELECT simulator_id, manifest_hash, status FROM catalog_entries "
                "ORDER BY simulator_id"
            )
            rows = cursor.fetchall()
        payload = []
        for row in rows:
            payload.append((row["simulator_id"], row["manifest_hash"], row["status"]))
        canonical = json.dumps(payload, sort_keys=True).encode()
        return CatalogVersionHash(hashlib.sha256(canonical).hexdigest())

    # --- Maintenance / Internal ---

    def audit_license(self, manifest_path: Path) -> LicenseAuditReport:
        """Audits the licenses of all transitive dependency nodes declared in the manifest."""
        logger.info("audit_license(%s) called", manifest_path)
        from factory.catalog.license import LicensePolicy, audit_manifest_path

        report = audit_manifest_path(
            manifest_path,
            LicensePolicy(
                osi_licenses=self._osi_licenses,
                carveouts=tuple(self._carveouts),
                snapshot_hash=self._osi_snapshot_hash,
            ),
        )

        report_path = _license_audit_report_path(report.simulator_id)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(report.model_dump_json(indent=2))

        if report.overall_verdict == "deny":
            denied_nodes = [
                f"{finding.node_name} ({finding.deny_reason})"
                for finding in report.findings
                if finding.verdict == "deny"
            ]
            raise CatalogLicenseViolation(
                f"License audit failed for {report.simulator_id}. "
                f"Violations: {', '.join(denied_nodes[:3])}"
            )

        return report

    def build(self, manifest_path: Path, attempt_id: str | None = None) -> ImageSha:
        """Triggers reproducible image build."""
        logger.info("build(%s) called", manifest_path)
        from factory.catalog.build import BuildManager, MockContainerRuntime

        runtime = self.container_runtime
        if runtime is None:
            if not self.mock_mode:
                raise ContainerBuildFailed(
                    "Live container builds require an explicit ContainerRuntime"
                )
            runtime = MockContainerRuntime()
        return BuildManager(runtime).build(manifest_path, attempt_id).image_sha

    def smoke(
        self,
        simulator_id: SimulatorId,
        attempt_id: str | None = None,
        *,
        raise_on_failure: bool = True,
    ) -> SmokeTestRecord:
        """Run the simulator's smoke test for real and record the measured residual.

        Executes the manifest's declared solver through the execution seam
        (`factory.adapter.load(simulator_id).run(...)` by default; an injected
        runtime in tests) on `smoke/input.json`, then compares the produced
        observable to the pinned analytic reference under `smoke/tolerance.yaml`.
        `passed` is a function of the residual — there is NO canned verdict and no
        simulator-id substring hack. On divergence: raises SmokeTestFailed when
        `raise_on_failure` (onboarding), else returns a failing record so the
        caller can quarantine (reverification).
        """
        logger.info("smoke(%s, attempt_id=%s) called", simulator_id, attempt_id)
        from factory.catalog.smoke import run_manifest_smoke
        from factory.catalog.smoke_runtime import AdapterSmokeRuntime

        manifest_path = self.manifest_root / simulator_id / "manifest.yaml"
        if not manifest_path.exists():
            raise CatalogLookupError(f"Manifest not found for {simulator_id} at {manifest_path}")
        manifest = _load_and_verify_manifest(manifest_path)

        smoke_dir = manifest_path.parent / "smoke"
        input_path = smoke_dir / "input.json"
        reference_path = smoke_dir / "reference_output.json"
        tolerance_path = smoke_dir / "tolerance.yaml"
        for required in (input_path, reference_path, tolerance_path):
            if not required.exists():
                raise SmokeTestFailed(f"Smoke fixture missing for {simulator_id}: {required}")

        image_sha = self._resolve_smoke_image_sha(simulator_id, manifest_path, attempt_id)
        attempt = attempt_id or "latest"
        sandbox_dir = Path("runs/catalog") / simulator_id / attempt / "smoke"

        if self.smoke_runtime_factory is not None:
            runtime: SmokeRuntime = self.smoke_runtime_factory(
                simulator_id, manifest, input_path, sandbox_dir
            )
        else:
            runtime = AdapterSmokeRuntime(
                simulator_id=simulator_id,
                manifest=manifest,
                smoke_input_path=input_path,
                sandbox_dir=sandbox_dir,
                mock_mode=self.mock_mode,
            )

        return run_manifest_smoke(
            manifest=manifest,
            image_sha=image_sha,
            reference_output_path=reference_path,
            tolerance_path=tolerance_path,
            actual_output_path=sandbox_dir / "actual_output.json",
            diff_path=sandbox_dir / "smoke.diff.json",
            runtime=runtime,
            raise_on_failure=raise_on_failure,
        )

    def _resolve_smoke_image_sha(
        self,
        simulator_id: SimulatorId,
        manifest_path: Path,
        attempt_id: str | None,
    ) -> ImageSha:
        """Return the image SHA to record on the smoke record.

        Reuses the already-onboarded entry's image SHA when present; otherwise
        (re)builds deterministically so the recorded provenance is real, never the
        old `sha256:successful_smoke_test` literal.
        """
        with self._locked_cursor() as cursor:
            cursor.execute(
                "SELECT image_sha FROM catalog_entries WHERE simulator_id = ?", (simulator_id,)
            )
            row = cursor.fetchone()
        if row is not None:
            return ImageSha(row["image_sha"])
        return self.build(manifest_path, attempt_id)

    def reverify_all(self, max_age_days: int = 30) -> ReverificationReport:
        """Re-verify every active entry against drift (spec 004 §5.8 steps 1-4).

        For each active entry, in order: (1) re-resolve the pinned base image by digest
        and quarantine on mismatch (live runtimes only — gated on a non-mock runtime,
        since a mock registry serves exactly the pin); (2) re-run the smoke test and
        quarantine on regression; (3) if the OSI snapshot hash changed since the entry's
        stored audit report, re-run the license audit and quarantine on any NEW deny.
        The first failing check quarantines the entry with its specific reason; remaining
        checks are skipped for that entry. (4) ``last_reverified_at`` is updated for every
        entry that was reverified, passed or quarantined — it is the recency anchor for
        ``max_age_days``. ``max_age_days`` bounds which entries are due; this build
        re-verifies all active entries each call (the bound is documented, not yet a
        scheduling filter). Quarantine never raises here (unlike onboarding).
        """
        logger.info("reverify_all(max_age_days=%d) called", max_age_days)
        ran_at = datetime.datetime.now(datetime.UTC)
        active = self.list_entries(EntryStatus.ACTIVE)
        passed: list[SimulatorId] = []
        quarantined: list[SimulatorId] = []
        notes: list[str] = []

        for entry in active:
            reason = self._reverify_entry(entry)
            if reason is None:
                passed.append(entry.simulator_id)
            else:
                self.quarantine(entry.simulator_id, reason)
                quarantined.append(entry.simulator_id)
                notes.append(f"Quarantined {entry.simulator_id}: {reason}")
            # §5.8 step 4: record the reverification instant regardless of verdict.
            self._update_last_reverified_at(entry.simulator_id, ran_at)

        return ReverificationReport(
            ran_at=ran_at,
            entries_checked=len(active),
            entries_passed=tuple(passed),
            entries_quarantined=tuple(quarantined),
            notes=tuple(notes),
        )

    def _reverify_entry(self, entry: CatalogEntry) -> str | None:
        """Run the §5.8 drift checks for one entry; return a quarantine reason or None.

        Returns None when every applicable check passes. The first failing check short-
        circuits and returns its reason string (the value passed to ``quarantine``). Any
        unexpected exception during reverification is itself a quarantine reason — a probe
        that cannot complete is treated as drift, never silently passed.
        """
        try:
            base_image_reason = self._reverify_base_image(entry)
            if base_image_reason is not None:
                return base_image_reason

            smoke_rec = self.smoke(entry.simulator_id, raise_on_failure=False)
            if not smoke_rec.passed:
                return "smoke regression"

            return self._reverify_license_drift(entry)
        except Exception as e:
            return f"reverification exception: {e}"

    def _reverify_base_image(self, entry: CatalogEntry) -> str | None:
        """§5.8 step 1: re-resolve the pinned base image by digest (live runtimes only).

        Skipped when no live container runtime is configured (mock onboarding has no
        registry to probe; mirrors the live-vs-mock gate in ``build``). When a live
        runtime is present, the manifest's ``container_recipe.base_image_sha`` is
        re-resolved; a served digest that differs from the pin means the upstream tag was
        rewritten — return the quarantine reason. Returns None when the pin still holds or
        the check does not apply on this posture.
        """
        if self.container_runtime is None:
            return None
        manifest_path = self.manifest_root / entry.simulator_id / "manifest.yaml"
        manifest = _load_and_verify_manifest(manifest_path)
        pinned = manifest.container_recipe.base_image_sha
        resolved = self.container_runtime.resolve_base_image(pinned)
        if resolved != pinned:
            return f"base-image SHA drift: pinned {pinned}, registry served {resolved}"
        return None

    def _reverify_license_drift(self, entry: CatalogEntry) -> str | None:
        """§5.8 step 3: re-audit licenses iff the OSI snapshot changed since onboarding.

        Compares the live ``_osi_snapshot_hash`` to the ``osi_db_snapshot_hash`` recorded
        in the entry's stored audit report. When they match, the audit basis is unchanged
        and nothing is re-run (None). When they differ, the OSI list moved under the
        entry, so the license audit is re-run against the manifest; a re-audit that now
        denies returns the quarantine reason (``audit_license`` raises
        ``CatalogLicenseViolation`` on a deny verdict, which the caller maps to a reason).
        Returns None when the re-audit still allows.
        """
        report_path = Path(entry.license_audit_report_path)
        if not report_path.exists():
            # The recorded audit basis is gone; we cannot prove the snapshot is unchanged.
            return f"license audit report missing at {report_path}"
        recorded = LicenseAuditReport.model_validate_json(
            report_path.read_text(encoding="utf-8")
        )
        if recorded.osi_db_snapshot_hash == self._osi_snapshot_hash:
            return None
        manifest_path = self.manifest_root / entry.simulator_id / "manifest.yaml"
        try:
            self.audit_license(manifest_path)
        except CatalogLicenseViolation as e:
            return f"license drift: {e}"
        return None

    def _update_last_reverified_at(
        self, simulator_id: SimulatorId, when: datetime.datetime
    ) -> None:
        """Persist the reverification instant on the entry (§5.8 step 4)."""
        with self._db_lock, self._db_conn:
            cursor = self._db_conn.cursor()
            cursor.execute(
                "UPDATE catalog_entries SET last_reverified_at = ? WHERE simulator_id = ?",
                (when.isoformat(), simulator_id),
            )

    def quarantine(self, simulator_id: SimulatorId, reason: str) -> None:
        """Moves an entry to quarantined status."""
        logger.info("quarantine(%s, reason=%s) called", simulator_id, reason)
        with self._db_lock, self._db_conn:
            cursor = self._db_conn.cursor()
            cursor.execute(
                "UPDATE catalog_entries SET status = 'quarantined' WHERE simulator_id = ?",
                (simulator_id,),
            )

    def reindex(self) -> None:
        """Re-scans manifest root and rebuilds database registry index."""
        logger.info("reindex() called")
        if not self.manifest_root.exists():
            return
        for p in self.manifest_root.rglob("manifest.yaml"):
            try:
                self.onboard(p)
            except Exception as e:
                logger.error("Failed to reindex manifest at %s: %s", p, e)

    def onboard_shipped_manifests(
        self, shipped_root: Path = SHIPPED_MANIFEST_ROOT
    ) -> list[CatalogEntry]:
        """Onboard exactly the real shipped manifests under ``shipped_root`` (SSOT seed).

        This is the canonical way to populate a live catalog's substrate: it onboards
        every `<id>/manifest.yaml` tree shipped in version control (the real numpy/scipy
        simulators), and nothing else. Echo fixtures have no shipped manifest, so they
        are never seeded here — the live selector ranks only real simulators for an
        in-domain hypothesis. Each onboarding runs the full real pipeline (verify →
        license audit → build → smoke → persist); a failing manifest raises LOUD rather
        than being silently skipped (a real-substrate seed must be all-or-nothing).
        Returns the onboarded entries ordered by simulator id.
        """
        logger.info("onboard_shipped_manifests(shipped_root=%s) called", shipped_root)
        shipped_root = Path(shipped_root)
        if not shipped_root.is_dir():
            raise CatalogLookupError(f"Shipped manifest root not found: {shipped_root}")
        manifest_paths = sorted(shipped_root.glob("*/manifest.yaml"))
        if not manifest_paths:
            raise CatalogLookupError(f"No shipped manifests under {shipped_root}")
        return [self.onboard(manifest_path) for manifest_path in manifest_paths]

    @classmethod
    def mock_factory(cls, root: Path) -> Catalog:
        """Creates a mock-configured catalog instance."""
        db_path = root / "registry.sqlite"
        return cls(
            registry_path=db_path,
            manifest_root=root / "manifests",
            license_db_path=root / "data",
            builder_backend="mock",
            mock_mode=True,
        )

    @classmethod
    def from_fixture(cls, name: str) -> Catalog:
        """Retrieves catalog instance configured for a named test fixture."""
        fixture_path = Path("factory/catalog/fixtures") / name
        return cls.mock_factory(fixture_path)
