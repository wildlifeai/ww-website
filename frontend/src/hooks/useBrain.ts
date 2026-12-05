import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { apiClient } from '../lib/apiClient'
import { reviewInBatches, type ReviewBatchResult } from '../lib/clusterReview'

// ── Types (mirror backend brain router responses) ──────────────────────────

export interface ClusterAssignment {
  id: string
  cluster_id: number
  taxon_id: string | null
  scientific_name: string | null
  is_outlier_cluster: boolean
  image_count: number
  mean_confidence: number | null
  purity_score: number | null
  review_depth: 'bulk' | 'sample' | 'full' | null
  review_state: 'open' | 'locked' | 'confirmed' | 'conflicted'
}

export interface UmapPoint {
  media_id: string
  umap_x: number
  umap_y: number
  cluster_id: number
  is_outlier: boolean
  cluster_purity: 'high' | 'medium' | 'low' | null
}

export interface SimilarHit {
  media_id: string
  score: number
  payload: Record<string, any>
}

// ── Queries ────────────────────────────────────────────────────────────────

/** A deployment's latest grouping. With none yet, `photos` and `crops` count its live photos and
 *  those with an animal crop, for the Clusters page's reason (#652); null once it has one. */
export interface ClusterRun {
  embedding_run_id: string | null
  clusters: ClusterAssignment[]
  photos: number | null
  crops: number | null
}

export function useClusters(deploymentId?: string) {
  return useQuery({
    queryKey: ['brain', 'clusters', deploymentId],
    queryFn: async () => {
      const r = (await apiClient.get(`/api/brain/clusters/${deploymentId}`)) as any
      return r.data as ClusterRun
    },
    enabled: !!deploymentId,
  })
}

/** One species among a cluster's members, by their photo verdicts. */
export interface ClusterLabelCount {
  scientific_name: string
  vernacular_name: string | null
  taxon_id: string | null
  photos: number
  /** Members no person has labelled, which a confirm of the cluster relabels. */
  unreviewed: number
}

export interface ClusterLabels {
  /** The cluster assignment id. */
  id: string
  /** Two of its species are neither the same nor a broader or narrower name of each other. */
  mixed: boolean
  labels: ClusterLabelCount[]
}

/** The route's cap on clusters per request. */
export const CLUSTER_LABELS_MAX = 50

/**
 * The species each listed cluster's members carry, and whether they mix (#450). Kept under the
 * clusters key, so a confirm or a review, which invalidate it, reads them again.
 */
export function useClusterLabels(deploymentId: string | undefined, clusterIds: readonly string[]) {
  const ids = clusterIds.toSorted().slice(0, CLUSTER_LABELS_MAX)
  return useQuery({
    queryKey: ['brain', 'clusters', deploymentId, 'labels', ids],
    queryFn: async () => {
      const query = ids.map(id => `ids=${encodeURIComponent(id)}`).join('&')
      const r = (await apiClient.get(`/api/brain/clusters/${deploymentId}/labels?${query}`)) as { data: { clusters: ClusterLabels[] } }
      return Object.fromEntries(r.data.clusters.map(c => [c.id, c])) as Record<string, ClusterLabels | undefined>
    },
    enabled: !!deploymentId && ids.length > 0,
  })
}

export function useUmapCoords(deploymentId?: string) {
  return useQuery({
    queryKey: ['brain', 'umap', deploymentId],
    queryFn: async () => {
      const r = (await apiClient.get(`/api/brain/umap/${deploymentId}`)) as any
      return r.data as { points: UmapPoint[]; count: number }
    },
    enabled: !!deploymentId,
  })
}

export function useSimilarImages(mediaId: string | null, n = 20) {
  return useQuery({
    queryKey: ['brain', 'similar', mediaId, n],
    queryFn: async () => {
      const r = (await apiClient.get(`/api/brain/similar/${mediaId}?n=${n}`)) as any
      return r.data as { media_id: string; results: SimilarHit[] }
    },
    enabled: !!mediaId,
  })
}

// ── Mutations ──────────────────────────────────────────────────────────────

export function useConfirmCluster(deploymentId?: string) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (args: {
      id: string
      taxon: { taxon_id?: string; scientific_name?: string; vernacular_name?: string }
    }) => {
      const r = (await apiClient.post(`/api/brain/clusters/${args.id}/confirm`, args.taxon)) as any
      return r.data as {
        cluster_assignment_id: string
        observations_created: number
        observation_ids: string[]
        /** Members a person had already labelled, left as they were. */
        skipped: number
      }
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['brain', 'clusters', deploymentId] })
    },
  })
}

/** Undo a cluster confirm: its human rows go and the cluster reopens. */
export function useUnconfirmCluster(deploymentId?: string) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (id: string) => {
      const r = await apiClient.post(`/api/brain/clusters/${id}/unconfirm`)
      return r.data as { cluster_assignment_id: string; observations_deleted: number; kept: number }
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['brain', 'clusters', deploymentId] })
    },
  })
}

export interface MultiClusterResult {
  clusters: (ClusterAssignment & { model_name?: string })[]
  /** media_id → cluster_id for the page's photos that sit in a cluster (drives grid grouping). */
  media_clusters: Record<string, number>
  /** The page's photos among the outliers. */
  outlier_media_ids: string[]
  model_groups: { model_name: string; deployment_ids: string[] }[]
}

/**
 * The deployments' clusters, and where each of `mediaIds`, the grid's page, sits: the answer
 * grows with the page, not with the deployments (#474). The API takes 1,000 ids at most.
 */
export async function fetchMultiClusters(deploymentIds: string[], mediaIds: string[], minConfidence = 0) {
  const body = { deployment_ids: deploymentIds, media_ids: mediaIds, min_confidence: minConfidence }
  return (await apiClient.post('/api/brain/clusters/multi', body)).data as MultiClusterResult
}

export function useMultiClusters(deploymentIds: string[], mediaIds: string[], minConfidence = 0) {
  return useQuery({
    queryKey: ['brain', 'clusters-multi', deploymentIds.toSorted(), mediaIds.toSorted(), minConfidence],
    queryFn: () => fetchMultiClusters(deploymentIds, mediaIds, minConfidence),
    enabled: deploymentIds.length > 0 && mediaIds.length > 0,
  })
}

/**
 * Reassign photos to a species, or flag them for an expert, through `/api/brain/review/batch`:
 * one request per 500 photos, each photo keeping one human row (03 #18). `skipped` counts the
 * photos the backend left alone (no write access, or gone).
 */
export function useBulkReview(deploymentId?: string) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (args: {
      mediaIds: string[]
      decision: 'reassign' | 'expert'
      taxon?: { taxon_id: string | null; scientific_name: string; vernacular_name: string | null }
    }) => {
      const body = args.decision === 'reassign' ? { decision: args.decision, ...args.taxon } : { decision: args.decision }
      return reviewInBatches(args.mediaIds, async ids =>
        (await apiClient.post('/api/brain/review/batch', { ...body, media_ids: ids })).data as ReviewBatchResult)
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['brain', 'clusters', deploymentId] })
    },
  })
}
