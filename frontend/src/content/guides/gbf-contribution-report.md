---
title: Reporting your contribution to the GBF targets
description: How the GBF contribution report counts invasive and threatened species, monitoring effort, participation and protected and restored areas, and what it does not claim
category: Analysis
order: 40
updated: 2026-12-06
---

The GBF contribution report shows funders and councils what your projects add to the [Kunming-Montreal Global Biodiversity Framework](https://www.cbd.int/gbf/targets) (GBF). Open **Toolkit**, pick your projects in the header, choose a period (it starts at the last 12 months) and select **Calculate**. **Download CSV** gives one figure per row, and **Download JSON** gives the whole report as the website computed it.

> The figures are site-level evidence from wherever your cameras are. They count towards the targets, but they are not the GBF's national indicators, which each country reports for itself.

## What each tile shows

| Target | Figures |
|---|---|
| 6, invasive alien species | For each invasive species: detections, the rate, the sites with it out of the sites monitored, a monthly trend, and the sites where it was detected for the first time |
| 4, threatened species | The same for each threatened species, and how many were recorded |
| 20, monitoring effort | Cameras, sites, camera-nights, photos taken, photos checked by AI and photos reviewed by people |
| 21, open data | For each project, its GBIF dataset: the records it publishes and when it was last published, beside the project's reviewed detections in the period |
| 22, participation | How many people reviewed photos, as a count, never names |
| 3, protected areas | The sites inside a protected area, their camera-nights and photos, and the invasive and threatened species detected there |
| 2, restoration | The same for the projects marked as restoration sites, with each species' monthly trend |

A tile shows the three species with the highest rate; the downloads have them all. Each tile's title links to the target's text.

## How it's calculated

- **Period.** Whole days in UTC, the last day included. A photo counts in the period it was taken, and a photo with no date counts in none.
- **Photo verdict.** Each photo counts once, with the label its card shows on the Media page, so a person's label wins over the AI's. Empty photos, and deleted photos and labels, don't count.
- **Detection.** One visit by a species, not one photo. Photos of the same species at the same deployment, each taken no more than 30 minutes after the one before, count as one detection.
- **Camera-nights.** For each deployment, the days between its start and its end (or now, while it is still out) that fall in the period, added up. This assumes the camera worked the whole time, so a flat battery or a full card makes the effort look bigger than it was.
- **Rate.** Detections per 100 camera-nights, so periods and projects of different sizes compare fairly. The monthly trend divides each month's detections by that month's camera-nights.
- **Sites.** A site is a deployment. It is monitored when the deployment overlaps the period or has photos in it. The sites with a species are the deployments with at least one detection of it.
- **First detections.** Deployments where the species was detected in the period and in no earlier photo at that deployment.
- **Invasive and threatened.** From the website's species list. Invasive means introduced or invasive in New Zealand; the list covers New Zealand only. Threatened means Vulnerable, Endangered or Critically Endangered on the IUCN Red List. A species can be both, and then it counts under both targets.
- **Open data.** Records come from the [GBIF](https://www.gbif.org) dataset linked to the project, read from GBIF at most once a day. A project with no linked dataset shows "Not published". For comparison, reviewed detections are the detections counted from the photos a person reviewed.
- **Reviewed photos and people.** A photo is reviewed when a person added or confirmed a label on it. The people are the different reviewers of the period's photos.
- **Protected areas.** A deployment is inside one when its location falls in an area of the Department of Conservation's Public Conservation Land, so this covers New Zealand only. A deployment with no location is in none. The sites and camera-nights are those of the deployments inside that took photos in the period, so a camera there that recorded nothing is left out.
- **Restoration sites.** Every deployment of a project its admins mark as a restoration site. This is what the project says, not a map, and it covers the whole project, not single cameras.

The protected areas are sourced from the Department of Conservation and licensed for reuse under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

The report carries a method version (`gbf-1`), so a downloaded report says how it was computed.

## Linking a project to its GBIF dataset

A project admin opens **Settings**, clicks the project and, in **Details**, pastes the dataset's key or its gbif.org link under **GBIF dataset**, then selects **Save**. The website checks the dataset with GBIF before saving it. Clear the box and save to unlink it.

## Marking a project as a restoration site

A project admin opens **Settings**, clicks the project and, in **Details**, ticks **Restoration site** when the project monitors an area under ecological restoration. It saves straight away. Untick it to take the project out of Target 2.

## Reading the CSV

The first rows give the report, the period, the projects, the method version and the caveat above. The table under them has five columns: `target`, `subject` (the species' scientific name, or the project for Targets 21 and 2, empty for a figure about the whole report), `metric`, `month` (empty for the whole period) and `value`. Rates are the `rate_per_100_camera_nights` rows.
