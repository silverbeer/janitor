"""Kubernetes / k3s models."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

from janitor.models.common import HealthStatus

__all__ = [
    "BuildCache",
    "K3sImage",
    "K3sMaintainResult",
    "K3sNode",
    "K3sPod",
    "K3sStatus",
    "K3sVersion",
    "K3sVersionCheck",
]


class K3sNode(BaseModel):
    """A cluster node."""

    name: str
    ready: bool
    roles: str = ""
    version: str = ""


class K3sPod(BaseModel):
    """A pod and its health summary."""

    namespace: str
    name: str
    phase: str
    ready: bool = False
    restarts: int = 0

    @property
    def healthy(self) -> bool:
        """True when the pod is Running/Succeeded and ready."""
        return self.phase in {"Running", "Succeeded"} and (self.ready or self.phase == "Succeeded")


class K3sStatus(BaseModel):
    """Aggregate cluster status."""

    available: bool
    context: str | None = None
    nodes: list[K3sNode] = Field(default_factory=list)
    pods: list[K3sPod] = Field(default_factory=list)

    @property
    def failed_pods(self) -> list[K3sPod]:
        """Pods that are neither healthy nor completed."""
        return [p for p in self.pods if not p.healthy]


class K3sImage(BaseModel):
    """One image in the cluster runtime, as the CRI (``crictl``) groups it.

    containerd keeps several names per image (``repo:tag``, ``repo@sha256:…`` and a
    bare ``sha256:<id>``); ``nerdctl images`` lists each name as a row, so a bare-id
    row looks "dangling" while its content is still tagged. The CRI view has one
    entry per image with all its names, which is the unit that can be removed.
    """

    id: str
    tags: list[str] = Field(default_factory=list)
    digests: list[str] = Field(default_factory=list)
    size: int = 0
    """Bytes as the CRI reports them (compressed content). The disk freed is larger:
    the unpacked snapshot is removed too."""
    pinned: bool = False
    in_use: bool = False
    """Named by a workload spec, used by a container (any state), or pinned."""
    stale: bool = False
    """Tagged and unused while another image of the same repository is in use."""

    @property
    def dangling(self) -> bool:
        """No tag points at this image any more (an old pull or rebuild)."""
        return not self.tags

    @property
    def short_id(self) -> str:
        return self.id.removeprefix("sha256:")[:12]

    @property
    def reference(self) -> str:
        """The most readable name: first tag, else first digest, else the id."""
        if self.tags:
            return self.tags[0]
        if self.digests:
            repo, _, digest = self.digests[0].partition("@")
            return f"{repo}@{digest.removeprefix('sha256:')[:12]}"
        return self.short_id

    @property
    def repositories(self) -> set[str]:
        return {repository_of(ref) for ref in self.tags + self.digests}

    def prunable(self, *, stale: bool) -> bool:
        """Safe tier: unused and dangling. ``stale`` adds superseded tagged images."""
        if self.in_use:
            return False
        return self.dangling or (stale and self.stale)


class BuildCache(BaseModel):
    """BuildKit's build cache on the node (``buildctl du``).

    Local image builds (``nerdctl build``) leave their layers here, in the
    ``buildkit`` containerd namespace — invisible to the CRI, so image pruning
    never touches it. On 2026-11-11 it had grown to 54 GB (SB-1631).
    """

    records: int = 0
    total: int = 0
    """Bytes held by every cache record."""
    reclaimable: int = 0
    """Bytes in records no running build is using — what ``prune`` frees."""


class K3sMaintainResult(BaseModel):
    """Outcome of one `jt k3s maintain` run, also persisted for `jt doctor`."""

    ran_at: str
    dry_run: bool = False
    images_removed: int = 0
    image_bytes: int = 0
    """Compressed size of removed images (the disk freed is larger)."""
    build_cache_freed: int = 0
    trim: str = ""
    """``fstrim -v`` output: what the VM gave back to the host."""
    failures: list[str] = Field(default_factory=list)


class K3sVersion(BaseModel):
    """A cluster's server version (``kubectl version -o json`` -> ``serverVersion``)."""

    major: int
    minor: int
    git_version: str = ""
    """e.g. ``v1.36.6+k3s1``; may be empty."""

    @property
    def release(self) -> str:
        """``1.36.6`` from ``v1.36.6+k3s1``; ``1.36`` when there is no patch."""
        match = re.match(r"v?(\d+\.\d+\.\d+)", self.git_version)
        return match.group(1) if match else f"{self.major}.{self.minor}"


class K3sVersionCheck(BaseModel):
    """Local cluster's Kubernetes version against the reference (prod) cluster.

    Rancher Desktop sat on 1.32 while prod LKE moved to 1.36 and nothing said so
    (SB-1833). Never ERROR: a lagging dev cluster is drift, not an outage.
    """

    status: HealthStatus
    detail: str
    local: K3sVersion | None = None
    reference: K3sVersion | None = None


def repository_of(ref: str) -> str:
    """``docker.io/library/trd:latest`` -> ``docker.io/library/trd`` (digests too)."""
    name = ref.split("@", 1)[0]
    slash = name.rfind("/")
    colon = name.rfind(":")
    return name[:colon] if colon > slash else name
