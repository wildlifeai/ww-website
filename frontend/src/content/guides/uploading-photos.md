---
title: Uploading photos from a camera
description: How the Upload page matches photos to deployments, and what capture sessions are
category: Analysis
order: 5
updated: 2026-12-03
---

Open **Upload** and drop in the `MEDIA` folder from a Wildlife Watcher SD card, or a CamtrapDP package (`.zip`) from another camera-trap tool. You can upload to projects where you are a member or an admin; viewers can look but not add.

## How photos find their deployment

Each camera writes its deployment id into every photo, and the page reads that first. Photos without one (raw `.bmp` frames) go by their card folder, which is named after the first eight characters of the id. Test photos, taken before a deployment was set on the camera, are left out.

Before you upload, **Where these photos will go** lists each deployment the photos claim:

- **matched**: uploads as it is.
- **not in the database** or **no deployment info**: you choose where the photos go.
- **in a project you cannot access** or **can't upload to**: these photos are left out, because the account you are signed in with, named under the list, is not a member or admin of that project.

Each line has a tick box and **Details**. Untick a line to leave its photos out of this upload, for example a test deployment or one you will upload later; they stay on the card. **Details** shows what is known about that deployment: its project, name, location, start date and id, when the photos on the card were taken, and a link that opens the deployment's photos already in Media in a new tab, which helps when two lines have the same name.

To upload photos that were left out, either **Log out** from the account menu and sign in with an account that is a member of the project, such as the one that deployed the camera, or ask an admin of the project to make you a member, then select the folder again.

## Photos already uploaded

When some of the photos you picked are already in your library, the summary says how many, for example "6,738 of 6,738 photos are already uploaded", with **Skip them** ticked, so only the new photos are sent. When none are, you see nothing extra. Untick it to send them all anyway; the ones already there are still not saved twice.

## Capture sessions

Photos that match no deployment are grouped into capture sessions: the same camera id or card folder, with no gap over six hours. For each session, assign an existing deployment, create a new one from the photos (under the camera's id, so the phone app's copy lines up), or skip it. Skipped photos are not uploaded.

With many sessions, **Assign all** puts every undecided session into one deployment, and **Create one deployment per session** makes one each (sessions with the same camera id share one).

## After you press Upload

Your original photos are kept in long-term storage, and **Run AI analysis after upload** (on by default, off for CamtrapDP) runs species detection and identification, which usually takes less than a day, since the AI runs in batches twice a day. Photos are sent newest first, the order Media shows them in, so its first page fills first, and their thumbnails follow as each batch is saved, also while the AI waits for the next GPU run. With it off, the photos get no labels; run the AI on them later from Media: select them, then **Actions**, **Run AI again**. The site opens **Media** on the uploaded deployments while a panel in the corner tracks the upload. **Uploaded** counts the photos the website has received, and **Saved to storage** the ones it has filed for good. Keep the tab open, and the SD card, until the panel says every photo is on the server and you can remove the card: a photo that arrived but failed to save is not kept, so the card may hold its only copy until then. Photos already in your library are skipped and count as saved. When the server asks the website to slow down, the panel waits and sends the batch again; if photos are still not sent, the panel says how many: upload the same photos again, and the ones already in your library are skipped. The panel also says where the AI is: running, waiting for the next GPU run (and how long until it), or not run, with the reason, such as being switched off for this upload. **Processing history**, in the account menu, keeps each job's log for 90 days after the job finishes.
