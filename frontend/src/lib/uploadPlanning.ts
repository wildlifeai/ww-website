/**
 * Pure batch planning for the upload pipeline.
 *
 * `assigned_deployment_id` is one value per /api/exif/parse request, so a
 * batch that mixed deployments would file part of itself under the wrong
 * one. Files go in the grid's order (selectForUpload, #620), and a batch ends
 * at the size cap *or* at a change of (triage-)assigned deployment, whichever
 * comes first.
 */

export interface SessionAssignment {
  deploymentId: string
  indices: number[]
}

export interface BatchPlanEntry {
  start: number
  end: number
  assigned?: string
}

/**
 * The triage-assigned deployment of each of `count` files, by place in the send order;
 * undefined where a file has none. Empty when there are no assignments, which keeps the
 * common no-triage path allocation-free.
 */
export function assignedPerFile(
  count: number,
  sessionAssignments?: SessionAssignment[],
): (string | undefined)[] {
  if (!sessionAssignments?.length) return []
  const byIndex = new Map<number, string>()
  for (const g of sessionAssignments) for (const i of g.indices) byIndex.set(i, g.deploymentId)
  return Array.from({ length: count }, (_, i) => byIndex.get(i))
}

/**
 * Cut `count` files, in send order, into batches of at most `batchSize` that
 * never span two assigned deployments. With an empty
 * `perFileDeployment` every entry reads as undefined and this reduces to
 * plain fixed-size chunks.
 */
export function planBatches(
  count: number,
  perFileDeployment: (string | undefined)[],
  batchSize: number,
): BatchPlanEntry[] {
  const plan: BatchPlanEntry[] = []
  for (let s = 0; s < count; ) {
    const dep = perFileDeployment[s]
    let e = s + 1
    while (e < count && e - s < batchSize && perFileDeployment[e] === dep) e++
    plan.push({ start: s, end: e, assigned: dep })
    s = e
  }
  return plan
}
