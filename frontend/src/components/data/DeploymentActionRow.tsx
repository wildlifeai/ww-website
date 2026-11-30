// Copyright (c) 2024
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The shared deployment-table row type. (The old per-row DeploymentActionRow and
// OverflowMenu components were retired when the Deployments table moved to row
// selection and a bulk-action dropdown, see DeploymentBulkActions.)

export interface DeploymentRow {
  id: string
  project_id: string
  project_name?: string
  device_name?: string
  location_name: string | null
  latitude: number | null
  longitude: number | null
  deployment_start: string | null
  deployment_end: string | null
  created_at: string
  observation_count?: number
}
