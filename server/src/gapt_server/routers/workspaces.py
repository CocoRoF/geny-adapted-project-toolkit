"""Workspace lifecycle endpoints.

- `POST   /_gapt/api/projects/{pid}/workspaces`  — create (boots sandbox)
- `GET    /_gapt/api/projects/{pid}/workspaces`  — list (member only)
- `GET    /_gapt/api/workspaces/{wid}`           — fetch
- `POST   /_gapt/api/workspaces/{wid}/stop`      — stop sandbox (≥ editor)
- `POST   /_gapt/api/workspaces/{wid}/start`     — restart sandbox (≥ editor)
- `DELETE /_gapt/api/workspaces/{wid}`           — archive + tear down (≥ admin)
- `GET    /_gapt/api/workspaces/{wid}/tree`      — list directory contents
- `GET    /_gapt/api/workspaces/{wid}/file`      — read file contents
- `PUT    /_gapt/api/workspaces/{wid}/file`      — write/overwrite a file
- `DELETE /_gapt/api/workspaces/{wid}/file`      — delete a file or empty dir
"""

from __future__ import annotations

import asyncio
from datetime import datetime  # noqa: TC003  — pydantic runtime introspection
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from gapt_server.container import (
    AppContainer,
    get_app_settings,
    get_audit_sink,
    get_container,
    get_db_session,
    get_sandbox_backend,
)
from gapt_server.db import enums, models
from gapt_server.domains.audit.sink import AuditSink  # noqa: TC001
from gapt_server.domains.auth import AdminPrincipal
from gapt_server.domains.projects.service import ProjectError, fetch_project_for
from gapt_server.domains.sandbox import (
    SandboxBackend,
    SandboxRef,
)
from gapt_server.domains.secrets.vault import SecretVault, SecretVaultError
from gapt_server.domains.workspaces import diff as diff_svc
from gapt_server.domains.workspaces import files as fs
from gapt_server.domains.workspaces.service import (
    WorkspaceError,
    WorkspaceService,
    WorkspaceView,
)
from gapt_server.routers.auth import get_current_user
from gapt_server.routers.projects import http_from_project_error
from gapt_server.routers.secrets import get_vault

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from gapt_server.settings import Settings

from sqlalchemy import select


def get_workspace_service(
    settings: Settings = Depends(get_app_settings),  # noqa: B008
    sandbox: SandboxBackend = Depends(get_sandbox_backend),  # noqa: B008
    audit_sink: AuditSink = Depends(get_audit_sink),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
    vault: SecretVault = Depends(get_vault),  # noqa: B008
) -> WorkspaceService:
    session_factory = container.session_factory
    admin_id = settings.admin_id

    async def resolve_credentials(actor_id: str, _project_id: str) -> dict[str, str]:
        """Read all admin-scoped secrets and surface them to the service
        as a flat `{key_name: plaintext}` map. The service then mirrors
        the map into sandbox env + the host-side clone runner."""
        if session_factory is None:
            return {}
        async with session_factory() as db:
            try:
                metadata = await vault.list(
                    db, scope=enums.SecretOwnerScope.SYSTEM, owner_id=admin_id
                )
            except SecretVaultError:
                return {}
            resolved: dict[str, str] = {}
            for md in metadata:
                try:
                    resolved[md.key_name] = await vault.read(
                        db,
                        secret_id=md.id,
                        purpose="workspace.boot",
                        actor_id=actor_id,
                    )
                except SecretVaultError:
                    continue
        return resolved

    return WorkspaceService(
        sandbox_backend=sandbox,
        sandbox_image=settings.sandbox_image_tag,
        audit_sink=audit_sink,
        session_factory=session_factory,
        credentials_resolver=resolve_credentials,
        workspace_sandbox=container.workspace_sandbox,
        max_active_sandboxes=settings.max_active_sandboxes,
        workspace_bare_root=settings.workspace_bare_root,
    )


by_project = APIRouter(prefix="/_gapt/api/projects", tags=["workspaces"])
by_id = APIRouter(prefix="/_gapt/api/workspaces", tags=["workspaces"])


# ──────────────────────────────────────────────────────── DTOs ──


class WorkspaceRepoSelectionRequest(BaseModel):
    """Phase N.5 — one (repo, branch) pair at workspace-create time.

    ``repository_id`` MUST be a non-archived ``ProjectRepository``
    belonging to the same project; the service validates this and
    returns ``workspace.unknown_repository`` (400) otherwise.
    ``branch`` is empty string when the project repo has no remote
    (empty / git-init candidate) — the clone path then skips that
    entry and just makes sure the subdir exists.
    """

    repository_id: str = Field(min_length=1, max_length=26)
    branch: str = Field(default="", max_length=255)


class CreateWorkspaceRequest(BaseModel):
    """Phase N.5 — workspace identity is now ``name``.

    ``selections`` is optional: when None / omitted the service falls
    back to "every project repo at its default_branch" which keeps
    the trivial single-repo case a one-field request. Multi-repo
    operators pass an explicit list with per-repo branch picks.
    """

    name: str = Field(min_length=1, max_length=255)
    selections: list[WorkspaceRepoSelectionRequest] | None = None
    worktree_path: str | None = Field(default=None, min_length=1, max_length=4096)
    # Workspace generalization: 'worktree' (default, GAPT-owned clone dir)
    # or 'bind' (caller-owned host dir — requires worktree_path under
    # GAPT_BIND_WORKSPACE_ROOTS; no repos/clones; never deleted by GAPT).
    kind: Literal["worktree", "bind"] = "worktree"


class WorkspaceSelectionResponse(BaseModel):
    """Phase N.5 — one entry in the workspace's repo selection. Mirrors
    ``WorkspaceSelectionView`` so the UI can render per-repo chips on
    the workspace card (and the GitPanel repo selector) directly from
    the workspace response, without a separate join lookup."""

    repository_id: str | None
    subpath: str
    display_name: str
    branch: str
    git_remote_url: str | None


class WorkspaceResponse(BaseModel):
    id: str
    project_id: str
    name: str
    worktree_path: str
    kind: str = "worktree"
    sandbox_id: str | None
    status: enums.WorkspaceStatus
    last_activity_at: datetime
    created_at: datetime
    selections: list[WorkspaceSelectionResponse] = Field(default_factory=list)

    @classmethod
    def from_view(cls, v: WorkspaceView) -> WorkspaceResponse:
        return cls(
            id=v.id,
            project_id=v.project_id,
            name=v.name,
            worktree_path=v.worktree_path,
            kind=getattr(v, "kind", "worktree"),
            sandbox_id=v.sandbox_id,
            status=v.status,
            last_activity_at=v.last_activity_at,
            created_at=v.created_at,
            selections=[
                WorkspaceSelectionResponse(
                    repository_id=s.repository_id,
                    subpath=s.subpath,
                    display_name=s.display_name,
                    branch=s.branch,
                    git_remote_url=s.git_remote_url,
                )
                for s in v.selections
            ],
        )


class WorkspaceStatsResponse(BaseModel):
    """Phase C.2.d — surface "X of Y workspaces are live" to the UI
    so it can warn before the operator hits the cap."""

    active: int
    cap: int | None


def _http_from_workspace_error(exc: WorkspaceError) -> HTTPException:
    if exc.code == "workspace.not_found":
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.code, "reason": str(exc)},
        )
    if exc.code == "workspace.cap_reached":
        # Phase C.2.d — 429 communicates "load shedding" (operator
        # needs to free up capacity), distinct from a 409 (conflict
        # with current state).
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": exc.code, "reason": str(exc)},
        )
    if exc.code in {
        "workspace.sandbox_boot_failed",
        "workspace.sandbox_action_failed",
        "workspace.no_sandbox",
    }:
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "reason": str(exc)},
        )
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"code": exc.code, "reason": str(exc)},
    )


# ────────────────────────────────────────────────── endpoints ──


@by_project.post(
    "/{project_id}/workspaces",
    response_model=WorkspaceResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_workspace(
    project_id: str,
    payload: CreateWorkspaceRequest,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    svc: WorkspaceService = Depends(get_workspace_service),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> WorkspaceResponse:
    try:
        from gapt_server.domains.workspaces.service import (  # noqa: PLC0415
            WorkspaceRepoSelectionInput,
        )

        selections: list[WorkspaceRepoSelectionInput] | None = None
        if payload.selections and len(payload.selections) > 0:
            selections = [
                WorkspaceRepoSelectionInput(
                    repository_id=s.repository_id,
                    branch=s.branch,
                )
                for s in payload.selections
            ]
        view = await svc.create(
            db,
            actor=user,
            project_id=project_id,
            name=payload.name,
            selections=selections,
            worktree_path=payload.worktree_path,
            kind=payload.kind,
        )
        await db.commit()
    except ProjectError as exc:
        raise http_from_project_error(exc) from exc
    except WorkspaceError as exc:
        # The sandbox failure path already flipped the row to FAILED and
        # committed an audit row — surface a 409 so the caller can
        # diagnose without us swallowing the cause.
        await db.commit()
        raise _http_from_workspace_error(exc) from exc
    return WorkspaceResponse.from_view(view)


@by_project.get("/{project_id}/workspaces", response_model=list[WorkspaceResponse])
async def list_workspaces(
    project_id: str,
    include_archived: bool = False,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    svc: WorkspaceService = Depends(get_workspace_service),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> list[WorkspaceResponse]:
    try:
        views = await svc.list_for_project(
            db,
            actor=user,
            project_id=project_id,
            include_archived=include_archived,
        )
    except ProjectError as exc:
        raise http_from_project_error(exc) from exc
    return [WorkspaceResponse.from_view(v) for v in views]


@by_id.get("", response_model=list[WorkspaceResponse])
async def list_all_active_workspaces(
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    svc: WorkspaceService = Depends(get_workspace_service),  # noqa: B008
    _user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> list[WorkspaceResponse]:
    """Phase C.2.a — every non-archived workspace across every
    project. The projects index page uses this to surface "what
    am I working on right now" with cross-project visibility."""
    views = await svc.list_all_active(db)
    return [WorkspaceResponse.from_view(v) for v in views]


@by_id.get("/stats", response_model=WorkspaceStatsResponse)
async def workspace_stats(
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    svc: WorkspaceService = Depends(get_workspace_service),  # noqa: B008
    _user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> WorkspaceStatsResponse:
    """Phase C.2.d — cap-aware stats. UI shows a banner once
    `active / cap >= 0.8`."""
    active, cap = await svc.active_stats(db)
    return WorkspaceStatsResponse(active=active, cap=cap)


@by_id.get("/{workspace_id}", response_model=WorkspaceResponse)
async def get_workspace(
    workspace_id: str,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    svc: WorkspaceService = Depends(get_workspace_service),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> WorkspaceResponse:
    try:
        view = await svc.get(db, actor=user, workspace_id=workspace_id)
    except WorkspaceError as exc:
        raise _http_from_workspace_error(exc) from exc
    except ProjectError as exc:
        raise http_from_project_error(exc) from exc
    return WorkspaceResponse.from_view(view)


@by_id.get("/{workspace_id}/clone-log")
async def get_workspace_clone_log(
    workspace_id: str,
    tail_bytes: int = 16384,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> PlainTextResponse:
    """Return the live `git clone` log for a workspace.

    The clone runner streams stdout+stderr (with `--progress`
    enabled) to `{worktree}/.gapt-clone.log`. This endpoint reads the
    file's tail (default last 16KB) so the UI can poll for updates
    cheaply. Membership-gated; returns 404 when the worktree dir or
    log file doesn't exist (no leak about other projects)."""
    row = (
        await db.execute(select(models.Workspace).where(models.Workspace.id == workspace_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "workspace.not_found", "reason": workspace_id},
        )
    try:
        await fetch_project_for(db, actor=user, project_id=row.project_id)
    except ProjectError as exc:
        raise http_from_project_error(exc) from exc

    text = await asyncio.to_thread(
        _read_clone_log_tail, row.worktree_path, max(tail_bytes, 1024)
    )
    return PlainTextResponse(text, status_code=200)


def _read_clone_log_tail(worktree_path: str, tail_bytes: int) -> str:
    """Sync helper — async handler delegates to a thread so the
    blocking file IO doesn't sit on the event loop."""
    import os  # noqa: PLC0415

    from gapt_server.domains.workspaces.service import clone_log_path  # noqa: PLC0415

    log_path = clone_log_path(worktree_path)
    if not os.path.isfile(log_path):
        return ""
    try:
        size = os.path.getsize(log_path)
        offset = max(0, size - tail_bytes)
        with open(log_path, "rb") as fh:
            fh.seek(offset)
            data = fh.read()
        text = data.decode("utf-8", errors="replace")
        if offset > 0 and "\n" in text:
            text = text.split("\n", 1)[1]
        return text
    except OSError as exc:
        return f"<failed to read clone log: {exc}>"


@by_id.post("/{workspace_id}/stop", response_model=WorkspaceResponse)
async def stop_workspace(
    workspace_id: str,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    svc: WorkspaceService = Depends(get_workspace_service),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> WorkspaceResponse:
    try:
        view = await svc.stop(db, actor=user, workspace_id=workspace_id)
        await db.commit()
    except WorkspaceError as exc:
        raise _http_from_workspace_error(exc) from exc
    except ProjectError as exc:
        raise http_from_project_error(exc) from exc
    return WorkspaceResponse.from_view(view)


@by_id.post("/{workspace_id}/start", response_model=WorkspaceResponse)
async def start_workspace(
    workspace_id: str,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    svc: WorkspaceService = Depends(get_workspace_service),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> WorkspaceResponse:
    try:
        view = await svc.start(db, actor=user, workspace_id=workspace_id)
        await db.commit()
    except WorkspaceError as exc:
        raise _http_from_workspace_error(exc) from exc
    except ProjectError as exc:
        raise http_from_project_error(exc) from exc
    return WorkspaceResponse.from_view(view)


class RehydrateResponse(BaseModel):
    workspace: WorkspaceResponse
    outcome: str
    detail: str | None = None


@by_id.post("/{workspace_id}/rehydrate", response_model=RehydrateResponse)
async def rehydrate_workspace(
    workspace_id: str,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    svc: WorkspaceService = Depends(get_workspace_service),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> RehydrateResponse:
    """Phase N.4 — re-clone any missing project repositories into the
    existing workspace's worktree. Recovery action for the case where
    the operator added a repo to the project AFTER the workspace was
    created, so the worktree subdir is missing its ``.git`` marker.
    Idempotent — repos already on disk are skipped."""
    try:
        view, outcome, detail = await svc.rehydrate(
            db, actor=user, workspace_id=workspace_id
        )
        await db.commit()
    except WorkspaceError as exc:
        raise _http_from_workspace_error(exc) from exc
    except ProjectError as exc:
        raise http_from_project_error(exc) from exc
    return RehydrateResponse(
        workspace=WorkspaceResponse.from_view(view),
        outcome=outcome,
        detail=detail,
    )


@by_id.delete("/{workspace_id}", response_model=WorkspaceResponse)
async def delete_workspace(
    workspace_id: str,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    svc: WorkspaceService = Depends(get_workspace_service),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
) -> WorkspaceResponse:
    try:
        view = await svc.delete(db, actor=user, workspace_id=workspace_id)
        await db.commit()
    except WorkspaceError as exc:
        raise _http_from_workspace_error(exc) from exc
    except ProjectError as exc:
        raise http_from_project_error(exc) from exc
    # Tear down the workspace's docker sandbox container too — any
    # terminals / services were running inside it; the user is
    # archiving the workspace so we shouldn't leave the container
    # hanging.
    try:
        await container.workspace_sandbox.stop(workspace_id)
    except Exception:
        # Best-effort — the workspace row is already archived; a
        # dangling container can be cleaned up via `docker rm`.
        pass
    # And the Caddy preview routes its exposed services registered —
    # without this every archived workspace leaves a -dev/-asset/
    # -cookie route family behind on the apex forever, growing the
    # fallback-matching pool (and the hijack surface) with dead
    # upstreams. Best-effort, same rationale as the container stop.
    try:
        from gapt_server.routers.services import (  # noqa: PLC0415 — avoid module cycle
            _build_subdomain_manager,
            _workspace_slug,
        )
        from gapt_server.settings import get_settings  # noqa: PLC0415

        manager = _build_subdomain_manager(get_settings())
        if manager is not None:
            for svc_entry in await container.services.list(workspace_id):
                await manager.unregister(
                    _workspace_slug(workspace_id, svc_entry.label)
                )
    except Exception:
        # Dangling routes are recoverable via re-expose/unexpose or
        # the admin API; never block the archive on routing cleanup.
        pass
    return WorkspaceResponse.from_view(view)


# ───────────────────────────────────────────── workspace file API ──


class TreeEntryResponse(BaseModel):
    name: str
    path: str
    kind: str  # "file" | "dir"
    size: int | None = None


class FileContentResponse(BaseModel):
    path: str
    encoding: str
    text: str


class WriteFileRequest(BaseModel):
    content: str = Field(default="", max_length=2_000_000)
    encoding: str = Field(default="utf-8", pattern="^(utf-8|base64)$")


def _http_from_fs_error(exc: fs.WorkspaceFileError) -> HTTPException:
    code = exc.code
    if code in {"workspace.path.invalid", "workspace.path.traversal"}:
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": code, "reason": str(exc)},
        )
    if code == "workspace.fs.not_found":
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": code, "reason": str(exc)},
        )
    if code == "workspace.fs.too_large":
        return HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={"code": code, "reason": str(exc)},
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={"code": code, "reason": str(exc)},
    )


# Container-side worktree path. `WorkspaceSandbox` always bind-mounts
# the host worktree at `/workspace` (see
# `domains/workspace_sandbox/manager.py`), so every file op running
# inside the `gapt-ws-<wid>` container operates against this prefix
# — never the host-side `models.Workspace.worktree_path`, which is
# only meaningful on the host filesystem.
_CONTAINER_WORKTREE = "/workspace"


async def _workspace_for_fs(
    db: AsyncSession,
    *,
    container: AppContainer,
    user: AdminPrincipal,
    workspace_id: str,
) -> tuple[models.Workspace, SandboxRef]:
    row = (
        await db.execute(select(models.Workspace).where(models.Workspace.id == workspace_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "workspace.not_found", "reason": workspace_id},
        )
    try:
        await fetch_project_for(db, actor=user, project_id=row.project_id)
    except ProjectError as exc:
        raise http_from_project_error(exc) from exc
    if row.status != enums.WorkspaceStatus.RUNNING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "workspace.fs.not_running",
                "reason": f"workspace {workspace_id} is {row.status.value} — start it first",
            },
        )
    # File ops run inside the long-lived **workspace** container
    # (`gapt-ws-<wid>`) — the one with the cloned repo, npm, git, etc.
    # The `sandboxes` row's `container_id` points at the agent-runtime
    # sandbox which is short-lived; we deliberately ignore it here.
    #
    # We `ensure()` the workspace container before every fs op so:
    #   * First navigation to the IDE (right after workspace create)
    #     doesn't 404 because no one's booted the container yet.
    #   * Server restarts that didn't run the recovery sweep don't
    #     leave the user staring at an empty file tree.
    # `ensure()` is idempotent — when the container's already up it
    # short-circuits on a single `docker inspect`.
    ws_sandbox = container.workspace_sandbox.get(workspace_id, row.worktree_path)
    try:
        await ws_sandbox.ensure()
    except Exception as exc:  # noqa: BLE001 — surface as 409 to the UI
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "workspace.fs.sandbox_boot_failed",
                "reason": f"could not start workspace container: {exc}",
            },
        ) from exc
    ref = SandboxRef(
        id=row.sandbox_id or workspace_id,
        container_id=ws_sandbox.container_name,
        backend="sysbox",
    )
    return row, ref


@by_id.get("/{workspace_id}/tree", response_model=list[TreeEntryResponse])
async def tree(
    workspace_id: str,
    path: str = "/",
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    sandbox: SandboxBackend = Depends(get_sandbox_backend),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> list[TreeEntryResponse]:
    _, ref = await _workspace_for_fs(
        db, container=container, user=user, workspace_id=workspace_id
    )
    try:
        entries = await fs.list_tree(
            sandbox, ref, worktree_path=_CONTAINER_WORKTREE, path=path
        )
    except fs.WorkspaceFileError as exc:
        raise _http_from_fs_error(exc) from exc
    # Hide GAPT's runtime scratch dir from the file explorer. It holds
    # service log tails + session caches and the user never edits
    # there; surfacing it just makes their repo look noisier than it
    # is. Same predicate the git router uses for status/diff so the
    # two surfaces agree. Tree entries arrive with a leading `/`
    # (e.g. `/.gapt`) — strip before comparing.
    def _is_gapt(p: str) -> bool:
        stripped = p.lstrip("/")
        return stripped == ".gapt" or stripped.startswith(".gapt/")
    entries = [e for e in entries if not _is_gapt(e.path)]
    return [TreeEntryResponse(**vars(e)) for e in entries]


@by_id.get("/{workspace_id}/file", response_model=FileContentResponse)
async def read_workspace_file(
    workspace_id: str,
    path: str,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    sandbox: SandboxBackend = Depends(get_sandbox_backend),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> FileContentResponse:
    _, ref = await _workspace_for_fs(
        db, container=container, user=user, workspace_id=workspace_id
    )
    try:
        content = await fs.read_file(sandbox, ref, worktree_path=_CONTAINER_WORKTREE, path=path)
    except fs.WorkspaceFileError as exc:
        raise _http_from_fs_error(exc) from exc
    return FileContentResponse(**vars(content))


@by_id.put("/{workspace_id}/file", response_model=FileContentResponse)
async def write_workspace_file(
    workspace_id: str,
    path: str,
    payload: WriteFileRequest,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    sandbox: SandboxBackend = Depends(get_sandbox_backend),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> FileContentResponse:
    _, ref = await _workspace_for_fs(
        db, container=container, user=user, workspace_id=workspace_id
    )
    try:
        await fs.write_file(
            sandbox,
            ref,
            worktree_path=_CONTAINER_WORKTREE,
            path=path,
            content=payload.content,
            encoding=payload.encoding,
        )
    except fs.WorkspaceFileError as exc:
        raise _http_from_fs_error(exc) from exc
    return FileContentResponse(path=path, encoding=payload.encoding, text=payload.content)


@by_id.delete(
    "/{workspace_id}/file",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_workspace_path(
    workspace_id: str,
    path: str,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    sandbox: SandboxBackend = Depends(get_sandbox_backend),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> None:
    _, ref = await _workspace_for_fs(
        db, container=container, user=user, workspace_id=workspace_id
    )
    try:
        await fs.delete_path(sandbox, ref, worktree_path=_CONTAINER_WORKTREE, path=path)
    except fs.WorkspaceFileError as exc:
        raise _http_from_fs_error(exc) from exc


# ───────────────────────────────────────────── workspace diff API ──


class DiffFileResponse(BaseModel):
    path: str
    status: str
    additions: int
    deletions: int


class DiffResponse(BaseModel):
    files: list[DiffFileResponse]
    unified: str
    truncated: bool


@by_id.get("/{workspace_id}/diff", response_model=DiffResponse)
async def workspace_diff(
    workspace_id: str,
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    sandbox: SandboxBackend = Depends(get_sandbox_backend),  # noqa: B008
    container: AppContainer = Depends(get_container),  # noqa: B008
    user: AdminPrincipal = Depends(get_current_user),  # noqa: B008
) -> DiffResponse:
    """Working-tree-vs-HEAD diff for the workspace. Empty payload when
    the worktree is not a git repo (or HEAD has not been set yet)."""
    _, ref = await _workspace_for_fs(
        db, container=container, user=user, workspace_id=workspace_id
    )
    try:
        result = await diff_svc.working_tree_diff(
            sandbox, ref, worktree_path=_CONTAINER_WORKTREE
        )
    except diff_svc.WorkspaceDiffError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": exc.code, "reason": str(exc)},
        ) from exc
    return DiffResponse(
        files=[DiffFileResponse(**vars(f)) for f in result.files],
        unified=result.unified,
        truncated=result.truncated,
    )
