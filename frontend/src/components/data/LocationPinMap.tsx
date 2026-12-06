// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// LocationPinMap: the point EditLocationDialog is correcting (#582), as a pin to drag or a map to
// click. The dialog loads it lazily, so Leaflet stays out of the chunks that open the dialog. Once
// the pin leaves the saved point, the saved point stays on the map as a grey ring.
import { useEffect, useRef } from 'react'
import { MapContainer, Marker, TileLayer, useMap, useMapEvents } from 'react-leaflet'
import 'leaflet/dist/leaflet.css'
import L from 'leaflet'
import type { Point } from '../../lib/deploymentLocation'

interface Props {
  /** The form's point; null while it has none, when a click places it. */
  point: Point | null
  /** The stored point. */
  saved: Point | null
  /** Where to look when there is no point yet, such as the phone's fix. */
  fallback: Point | null
  onChange: (point: Point) => void
}

const PIN = L.divIcon({
  className: 'ww-pin-marker',
  html: '<span style="display:block;width:18px;height:18px;border-radius:50%;background:var(--primary, #2563eb);border:3px solid #fff;box-shadow:0 1px 4px rgba(0,0,0,.45)"></span>',
  iconSize: [24, 24],
  iconAnchor: [12, 12],
})
const SAVED = L.divIcon({
  className: 'ww-pin-marker',
  html: '<span style="display:block;width:12px;height:12px;border-radius:50%;border:2px solid #6b7280;background:rgba(255,255,255,.6)"></span>',
  iconSize: [16, 16],
  iconAnchor: [8, 8],
})

const CLOSE_ZOOM = 16
const toPoint = (ll: L.LatLng): Point => {
  const w = ll.wrap()
  return { latitude: w.lat, longitude: w.lng }
}

/** A click on the map moves the pin there. */
function ClickToPlace({ onChange }: { onChange: (point: Point) => void }) {
  useMapEvents({ click: e => onChange(toPoint(e.latlng)) })
  return null
}

/** A typed point the map cannot show brings the map to it; a drag or a click leaves it alone. */
function Follow({ point }: { point: Point | null }) {
  const map = useMap()
  const hadPoint = useRef(point != null)
  const lat = point?.latitude
  const lon = point?.longitude
  useEffect(() => {
    if (lat == null || lon == null) { hadPoint.current = false; return }
    const at = L.latLng(lat, lon)
    if (!hadPoint.current) map.setView(at, Math.max(map.getZoom(), CLOSE_ZOOM))
    else if (!map.getBounds().contains(at)) map.panTo(at)
    hadPoint.current = true
  }, [map, lat, lon])
  return null
}

export function LocationPinMap({ point, saved, fallback, onChange }: Props) {
  const start = point ?? saved ?? fallback
  const moved = !!point && !!saved && (point.latitude !== saved.latitude || point.longitude !== saved.longitude)
  return (
    // `isolation: isolate` keeps Leaflet's layers under the dialog's own stacking, as on DeploymentMap.
    <div style={{ borderRadius: 'var(--radius)', overflow: 'hidden', border: '1px solid var(--border)', isolation: 'isolate' }}>
      <style>{'.ww-pin-marker { background: none; border: none; }'}</style>
      <MapContainer
        center={start ? [start.latitude, start.longitude] : [0, 0]}
        zoom={start ? CLOSE_ZOOM : 2}
        style={{ height: '260px', width: '100%' }}
        scrollWheelZoom
      >
        <TileLayer
          attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
          url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
        />
        <ClickToPlace onChange={onChange} />
        <Follow point={point} />
        {moved && saved && <Marker position={[saved.latitude, saved.longitude]} icon={SAVED} interactive={false} />}
        {point && (
          <Marker
            position={[point.latitude, point.longitude]}
            icon={PIN}
            draggable
            title="Drag to the camera's position"
            eventHandlers={{ dragend: e => onChange(toPoint((e.target as L.Marker).getLatLng())) }}
          />
        )}
      </MapContainer>
    </div>
  )
}
