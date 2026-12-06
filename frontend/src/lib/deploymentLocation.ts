// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Correct a deployment's location (#288, #582). Location lives on each deployments row; there is
// no locations table. The save goes through PATCH /api/deployments/{id}/location, which calls
// set_deployment_location as the signed-in user (any project member; ww-backend#416), recomputes
// the time zone from the coordinates, and answers who changed it and when. On a database without
// that function it falls back to a table UPDATE that only the creator or a project admin may make.
import type { SupabaseClient } from '@supabase/supabase-js'
import { apiClient } from './apiClient'
import { withOptionalColumns } from './optionalColumns'

export interface DeploymentLocation {
  id: string
  project_id: string
  location_name: string
  location_description: string | null
  latitude: number | null
  longitude: number | null
  altitude: number | null
  accuracy: number | null
  timezone: string | null
  /** The app's raw fix at Start Monitoring (``GPSLocation``), kept as it was. */
  location_data?: unknown
  /** The last correction (ww-backend#416); absent on a database without those columns. */
  location_changed_by?: string | null
  location_changed_at?: string | null
}

export const LOCATION_COLUMNS =
  'id, project_id, location_name, location_description, latitude, longitude, altitude, accuracy, timezone, location_data'
/** Read only where the database has them: production before the ww-backend promotion does not. */
export const CHANGE_COLUMNS = 'location_changed_by, location_changed_at'

/** What the save answers: the location as stored, and whether this correction is the one that stands. */
export interface SavedLocation extends Omit<DeploymentLocation, 'project_id' | 'location_data'> {
  /** False when a later correction (made in the app) already stands; the fields are that one. */
  applied: boolean
}

/** A point on the map, in degrees. */
export interface Point { latitude: number; longitude: number }

/** The app's first fix, from ``location_data``. */
export interface PhoneFix extends Point { altitude: number | null; accuracy: number | null }

/** Beyond this from the saved point, a "correction" is more likely a camera that was moved. */
export const FAR_METRES = 500

/** The form holds what the user typed; numbers are parsed only to validate and save. */
export interface LocationForm {
  name: string
  description: string
  latitude: string
  longitude: string
  altitude: string
  accuracy: string
}

export type LocationErrors = Partial<Record<keyof LocationForm, string>>

/** What the endpoint takes: every field, so a blank clears the column. */
export interface LocationPayload {
  location_name: string
  location_description: string | null
  latitude: number | null
  longitude: number | null
  altitude: number | null
  accuracy: number | null
}

const text = (n: number | null) => (n == null ? '' : String(n))

export function formFromLocation(loc: DeploymentLocation): LocationForm {
  return {
    name: loc.location_name ?? '',
    description: loc.location_description ?? '',
    latitude: text(loc.latitude),
    longitude: text(loc.longitude),
    altitude: text(loc.altitude),
    accuracy: text(loc.accuracy),
  }
}

/** Blank is null, a number is that number, anything else is NaN. */
export function parseOptionalNumber(raw: string): number | null {
  const s = raw.trim()
  if (s === '') return null
  const n = Number(s)
  return Number.isFinite(n) ? n : NaN
}

export function validateLocation(form: LocationForm): LocationErrors {
  const errors: LocationErrors = {}
  if (!form.name.trim()) errors.name = 'A location name is required.'

  const lat = parseOptionalNumber(form.latitude)
  const lon = parseOptionalNumber(form.longitude)
  if (Number.isNaN(lat) || (lat != null && (lat < -90 || lat > 90))) errors.latitude = 'Latitude is a number from -90 to 90.'
  if (Number.isNaN(lon) || (lon != null && (lon < -180 || lon > 180))) errors.longitude = 'Longitude is a number from -180 to 180.'
  if (!errors.latitude && !errors.longitude && (lat == null) !== (lon == null)) {
    errors[lat == null ? 'latitude' : 'longitude'] = 'Give both latitude and longitude, or neither.'
  }

  if (Number.isNaN(parseOptionalNumber(form.altitude))) errors.altitude = 'Altitude is a number of metres.'
  const acc = parseOptionalNumber(form.accuracy)
  if (Number.isNaN(acc) || (acc != null && acc < 0)) errors.accuracy = 'Accuracy is a number of metres, 0 or more.'
  return errors
}

/** True when the form's point differs from the stored one. */
export function coordinatesMoved(form: LocationForm, stored: DeploymentLocation): boolean {
  return parseOptionalNumber(form.latitude) !== stored.latitude
    || parseOptionalNumber(form.longitude) !== stored.longitude
}

/**
 * True when the form keeps an accuracy that described the stored point, not the new one: the point
 * moved and the accuracy was left as it was. Back at the phone's fix, the fix's accuracy is right.
 */
export function accuracyIsStale(form: LocationForm, stored: DeploymentLocation): boolean {
  const accuracy = parseOptionalNumber(form.accuracy)
  if (accuracy == null || !coordinatesMoved(form, stored) || accuracy !== stored.accuracy) return false
  const fix = phoneFix(stored.location_data)
  const atFix = !!fix && fix.accuracy === accuracy
    && parseOptionalNumber(form.latitude) === fix.latitude && parseOptionalNumber(form.longitude) === fix.longitude
  return !atFix
}

/** The payload for a valid form, with a stale accuracy cleared rather than carried over. */
export function buildLocationPayload(form: LocationForm, stored: DeploymentLocation): LocationPayload {
  const accuracy = parseOptionalNumber(form.accuracy)
  const staleAccuracy = accuracyIsStale(form, stored)
  return {
    location_name: form.name.trim(),
    location_description: form.description.trim() || null,
    latitude: parseOptionalNumber(form.latitude),
    longitude: parseOptionalNumber(form.longitude),
    altitude: parseOptionalNumber(form.altitude),
    accuracy: staleAccuracy ? null : accuracy,
  }
}

/** The form with the point set from the map, to the ~0.1 m a WW500's EXIF keeps. */
export function formWithPoint(form: LocationForm, point: Point): LocationForm {
  return { ...form, latitude: point.latitude.toFixed(6).replace(/\.?0+$/, ''), longitude: point.longitude.toFixed(6).replace(/\.?0+$/, '') }
}

/** The form's point, or null while it has none or an invalid one. */
export function formPoint(form: LocationForm): Point | null {
  const latitude = parseOptionalNumber(form.latitude)
  const longitude = parseOptionalNumber(form.longitude)
  if (latitude == null || longitude == null || Number.isNaN(latitude) || Number.isNaN(longitude)) return null
  if (latitude < -90 || latitude > 90 || longitude < -180 || longitude > 180) return null
  return { latitude, longitude }
}

/** The stored point, or null. */
export function storedPoint(loc: DeploymentLocation): Point | null {
  return loc.latitude != null && loc.longitude != null ? { latitude: loc.latitude, longitude: loc.longitude } : null
}

/** Great-circle distance in metres. */
export function distanceMetres(a: Point, b: Point): number {
  const rad = Math.PI / 180
  const dLat = (b.latitude - a.latitude) * rad
  const dLon = (b.longitude - a.longitude) * rad
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(a.latitude * rad) * Math.cos(b.latitude * rad) * Math.sin(dLon / 2) ** 2
  return 2 * 6371008.8 * Math.asin(Math.min(1, Math.sqrt(h)))
}

/** True when the form's point is more than FAR_METRES from the saved one. */
export function farFromSaved(form: LocationForm, stored: DeploymentLocation): boolean {
  const from = storedPoint(stored)
  const to = formPoint(form)
  return !!from && !!to && distanceMetres(from, to) > FAR_METRES
}

const finite = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)

/**
 * The app's fix from ``location_data``: the app's ``GPSLocation`` (latitude, longitude, altitude,
 * accuracy), stored as an object or as its JSON text, or a ``coords`` object as expo-location
 * gives it. Null when there is no usable point.
 */
export function phoneFix(locationData: unknown): PhoneFix | null {
  let raw = locationData
  if (typeof raw === 'string') {
    try { raw = JSON.parse(raw) } catch { return null }
  }
  if (!raw || typeof raw !== 'object') return null
  const obj = raw as Record<string, unknown>
  const src = (obj.coords && typeof obj.coords === 'object' ? obj.coords : obj) as Record<string, unknown>
  const latitude = finite(src.latitude)
  const longitude = finite(src.longitude)
  if (latitude == null || longitude == null || Math.abs(latitude) > 90 || Math.abs(longitude) > 180) return null
  if (latitude === 0 && longitude === 0) return null
  return { latitude, longitude, altitude: finite(src.altitude), accuracy: finite(src.accuracy) }
}

/** The form filled from the phone's fix as the app recorded it, keeping the name and description. */
export function formFromPhoneFix(form: LocationForm, fix: PhoneFix): LocationForm {
  return {
    ...form,
    latitude: String(fix.latitude),
    longitude: String(fix.longitude),
    altitude: text(fix.altitude),
    accuracy: text(fix.accuracy),
  }
}

/** "Changed by Ana Smith on 6 Dec 2026", or without the name when it is not known. */
export function changedLabel(changedAt: string | null | undefined, name: string | null): string | null {
  if (!changedAt) return null
  const when = new Date(changedAt)
  if (Number.isNaN(when.getTime())) return null
  const date = when.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })
  return name ? `Changed by ${name} on ${date}` : `Changed on ${date}`
}

/** Read the location as the signed-in user; null when they cannot see the deployment. The change
 * columns are read only where the database has them (`withOptionalColumns`, key `location_change`). */
export async function fetchDeploymentLocation(db: SupabaseClient, id: string): Promise<DeploymentLocation | null> {
  const { data, error } = await withOptionalColumns('location_change', (withColumns) =>
    db.from('deployments')
      .select(withColumns ? `${LOCATION_COLUMNS}, ${CHANGE_COLUMNS}` : LOCATION_COLUMNS)
      .eq('id', id).is('deleted_at', null).maybeSingle())
  if (error) throw new Error(error.message)
  return data as DeploymentLocation | null
}

export async function saveDeploymentLocation(id: string, payload: LocationPayload): Promise<SavedLocation> {
  const body = await apiClient.patch(`/api/deployments/${id}/location`, payload)
  const data = (body?.data ?? {}) as Partial<SavedLocation>
  return { ...(data as SavedLocation), applied: data.applied !== false }
}
