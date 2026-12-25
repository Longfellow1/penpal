"""Source-neutral private fixture proof structures; not read credentials."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from penpal.store.native_graph_v46 import Authority,Edge,Node


@dataclass(frozen=True,repr=False)
class MaterialStamp:
    node: str
    source: str
    source_locator: str
    external_id: str
    evidence_locator: str
    evidence_line: int|None
    content_hash: str
    evidence_hash: str
    bucket: str


@dataclass(frozen=True,repr=False)
class VisibilityWitness:
    """Explicit independent fixture authorization for intermediate structure.

    A captured bucket or a visible material anchor is not such a witness.
    """
    grant_id: int
    scope_key: str
    generation: str
    structural_nodes: frozenset[str]
    edges: frozenset[tuple[str,str,str]]


@dataclass(frozen=True,repr=False)
class SourceReadProof:
    authority: Authority
    nodes: tuple[Node,...]
    edges: tuple[Edge,...]
    material: tuple[MaterialStamp,...]
    visibility: VisibilityWitness


class FixtureReadOracle(ABC):
    """Source-neutral internal fixture contract, not external authority."""
    @abstractmethod
    def __call__(self,conn,grant) -> SourceReadProof|None:
        ...
