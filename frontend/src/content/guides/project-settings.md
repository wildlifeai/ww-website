---
title: Project settings and roles
description: What each project role can change on the Settings page, and how defaults, notifications and members work.
category: Setup
order: 30
updated: 2026-12-06
---

Open **Settings** from your avatar menu. Click a project's row to see its settings in a panel on
the right; click its number of deployments to go to the project's deployments instead.

## Who can change what

Every project member is a **Member** or an **Admin**. The panel shows only what your role can
use; the demo account can look but not change anything.

| Tab | Member | Admin |
|---|---|---|
| Details (name, description, website) and Delete | | Change |
| Archive and unarchive | | Change |
| Members | See | See, invite, change roles and remove |
| Defaults | See | Change |
| Notifications | Change your own | Change your own |
| Usage | | See |

If a default needs changing and you are not an admin, ask one of the project's admins; the
Members tab shows who they are.

An admin changes someone's role by clicking it in the Members tab. Nobody changes their own role
there; ask another admin.

**New project** appears for anyone in an organisation. Every account belongs to General, so most
people can create one there. If you belong to more than one organisation, you choose which one
the project goes in.

## Archiving a project

Archive a project you have finished with to put it out of the way without deleting anything. An
archived project leaves the project picker at the top of the page and the list on Home, and takes
no new uploads or AI runs. All its photos and detections are kept.

1. In **Settings**, tick the projects in the **Projects** list. The tick boxes show only if you
   are an admin of at least one project.
2. Click **Archive**. The dialog lists the projects and how many cameras are still deployed in
   each.
3. Click **Archive** again to confirm. **Undo**, in the message that follows, reverses it.

To see archived projects, tick **Show archived** above the list; each carries an **Archived** tag.
Tick them and click **Unarchive** to bring them back.

> A camera still deployed in an archived project keeps recording to its SD card, but its photos
> cannot be uploaded until you unarchive the project.

AI analysis that was still waiting to run when you archived ends without running. Projects you
ticked but are not an admin of stay as they were, and the message names them. A project archived
in the Wildlife Watcher app shows here as archived, and one you unarchive here comes back in the
app the next time it syncs.

## Defaults

Defaults are the settings a camera takes when it is next deployed in the project: the triggering
method, the AI model, photos per trigger and the time between them, the detection threshold, the
capture flash, and LoRaWAN. Cameras pick up a change at their next deployment, not straight away.
Each change saves as soon as you make it.

**LoRaWAN** on sends the camera's check-ins over LoRaWAN, and **Check-in every** sets how often:
4, 6, 8, 12 or 24 hours, 4 to start with. The app's **LoRaWAN Required** tickbox is the same
setting. Setting up the network, and why nothing shorter than 4 hours, is in the
[LoRaWAN guide](/guides/lorawan-in-new-zealand).

## Notifications

Notifications are yours alone; nobody else in the project sees or changes them. Tick a channel
for each event you want to hear about. The website sends in-app notifications for
**Species detections**, and, where the server supports them, for **Camera went silent** (no
message for three check-in periods, from a camera deployed with its check-in period recorded)
and **Camera fault** (a camera's health gets worse, to Warning or to Fault, as described in the
[LoRaWAN guide](/guides/lorawan-in-new-zealand)). **Upload finished** is not sent yet. Email
starts once an email provider is set up for the site, and mobile notifications are sent by the
Wildlife Watcher app.
For species detections you can type part of a species name, for example "rat", to hear only
about matching detections.

## Usage

The **Usage** tab shows, for a month, what each person in the project used: photos uploaded in
the month, gigabytes of original photos held at the month's end, and minutes of GPU time spent on
the AI runs they or their uploads started. Months are UTC: in New Zealand a month starts at 1 pm
on the 1st in summer, noon in winter. GPU time is recorded from December 2026, so earlier months
show none.

System admins see every project's usage, and the month's hosting costs shared out by it, under
**Usage** in the avatar menu.

## Your password

Change your password under **Account** on the same page. The emailed reset link is only for when
you cannot sign in.
