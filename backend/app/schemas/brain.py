# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pydantic schemas for the Wildlife Brain (DINOv3 embeddings / clustering)."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

# Photos per POST /api/brain/review/batch request.
REVIEW_BATCH_MAX = 500


class EmbedRequest(BaseModel):
    """Request to embed + cluster a deployment (a GPU embedding job)."""

    model_name: Optional[str] = Field(default=None, description="Embedding variant (defaults to server config)")


class ConfirmClusterRequest(BaseModel):
    """Confirm an HDBSCAN cluster as a taxon (bulk-labels its member media)."""

    taxon_id: Optional[str] = Field(None, description="Taxon UUID (preferred)")
    scientific_name: Optional[str] = Field(None, description="Denormalised name when taxon_id unknown")
    vernacular_name: Optional[str] = None


class ReprocessRequest(BaseModel):
    """Re-embed a deployment/project with an (optional) different model."""

    model_name: Optional[str] = Field(default=None, description="Embedding variant (defaults to server config)")


class ReprocessAllRequest(BaseModel):
    """Platform-wide re-embed. Dry-run (default) returns a cost estimate only."""

    model_name: Optional[str] = None
    dry_run: bool = Field(default=True, description="Estimate cost without executing")
    confirm: bool = Field(default=False, description="Must be true to actually run a global re-embed")


class ReviewDecisionRequest(BaseModel):
    """A reviewer's decision on a single media item (Review Queue)."""

    decision: Literal["approve", "reassign", "expert"] = "approve"
    scientific_name: Optional[str] = Field(None, description="Confirmed species (AI label for approve; new name for reassign)")
    vernacular_name: Optional[str] = None
    taxon_id: Optional[str] = None


class ReviewBatchRequest(BaseModel):
    """One reviewer decision on many photos (Cluster Review's Reassign and Flag for expert)."""

    media_ids: list[str] = Field(..., min_length=1, max_length=REVIEW_BATCH_MAX, description="Photos to review, at most 500 a request")
    decision: Literal["reassign", "expert"]
    taxon_id: Optional[str] = Field(None, description="Taxon UUID (preferred)")
    scientific_name: Optional[str] = Field(None, description="The species; reassign needs it or taxon_id")
    vernacular_name: Optional[str] = None

    @model_validator(mode="after")
    def _reassign_names_a_species(self):
        if self.decision == "reassign" and not (self.taxon_id or self.scientific_name):
            raise ValueError("reassign needs a taxon_id or a scientific_name")
        return self


# The most photos one clusters/multi request places: a grid page is 100.
MULTI_CLUSTER_MAX_MEDIA = 1000
# Deployments in one clusters/multi request: the access check and the reads list them (#791).
MULTI_CLUSTER_MAX_DEPLOYMENTS = 1000


class MultiClusterRequest(BaseModel):
    """Request to aggregate clusters across multiple deployments.

    Only deployments that share the same embedding model variant can be
    meaningfully clustered together (ViT-H and ViT-S are different vector spaces).
    """

    deployment_ids: list[str] = Field(
        ..., max_length=MULTI_CLUSTER_MAX_DEPLOYMENTS, description="Deployment UUIDs to aggregate clusters for, at most 1000"
    )
    media_ids: list[str] = Field(
        default_factory=list,
        max_length=MULTI_CLUSTER_MAX_MEDIA,
        description="The photos to place, the grid's page: media_clusters and outlier_media_ids cover these only (#474)",
    )
    min_confidence: float = Field(0.0, ge=0.0, le=1.0, description="Minimum cluster_confidence to include an image")
