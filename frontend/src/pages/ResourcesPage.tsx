import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { BookOpen, Camera, CircleStop, Compass, Eye, GraduationCap, ImagePlus, Lightbulb, ListChecks, MapPin, Microscope, Package, Rocket, Square, TriangleAlert, Wrench, type LucideIcon } from 'lucide-react'
import { StoreBadges } from '../components/common/StoreBadges'
import { guidesByCategory } from '../lib/guides'
import { usePageMeta } from '../lib/pageMeta'

// The five stages carry their number in the title, and their steps are numbered
// within them (2.3 is the third step of stage 2), so a tester can say exactly
// where they are stuck. The ids are linked from the FAQ: do not rename them.
const sections: { id: string; label: string; icon: LucideIcon }[] = [
  { id: 'overview',         label: 'Overview',               icon: Compass },
  { id: 'quick-start',      label: 'Quick start',            icon: ListChecks },
  { id: 'before-you-start', label: '1. Before you start',    icon: Package },
  { id: 'setup',            label: '2. Set up and test',     icon: Camera },
  { id: 'deployment',       label: '3. Deploy in the field', icon: Rocket },
  { id: 'collect',          label: '4. Stop and collect',    icon: CircleStop },
  { id: 'upload-review',    label: '5. Upload and review',   icon: Microscope },
  { id: 'maintenance',      label: 'Troubleshooting',        icon: Wrench },
  { id: 'go-further',       label: 'Go further',             icon: GraduationCap },
]

function SidebarLink({ label, icon: Icon, active, onClick }: { id: string; label: string; icon: LucideIcon; active: boolean; onClick: () => void }) {
  return (
    <button
      onClick={onClick}
      className="resources-toc-link"
      style={{
        padding: '0.6rem 1rem', border: 'none', borderRadius: 'var(--radius)',
        background: active ? 'var(--primary)' : 'transparent',
        color: active ? 'var(--on-primary)' : 'var(--text-color)',
        cursor: 'pointer', fontSize: '0.875rem', fontWeight: active ? 600 : 400,
        transition: 'background 0.15s',
        display: 'inline-flex', alignItems: 'center', gap: '0.5rem',
      }}
    >
      <Icon size={15} aria-hidden="true" />
      {label}
    </button>
  )
}

// scrollMarginTop keeps a section's heading clear of the 56px sticky site header
// when a contents link or a #hash scrolls to it.
function Section({ id, title, icon: Icon, children }: { id: string; title: string; icon: LucideIcon; children: React.ReactNode }) {
  return (
    <section id={id} style={{ marginBottom: '3rem', scrollMarginTop: '72px' }}>
      <h2 style={{ fontSize: '1.5rem', marginBottom: '1.25rem', paddingBottom: '0.5rem', borderBottom: '2px solid var(--primary)', display: 'flex', alignItems: 'center', gap: '0.625rem' }}>
        <Icon size={24} color="var(--primary)" aria-hidden="true" />
        {title}
      </h2>
      {children}
    </section>
  )
}

function Note({ children }: { children: React.ReactNode }) {
  return (
    <div style={{
      padding: '0.75rem 1rem', borderLeft: '3px solid var(--primary)',
      background: 'var(--surface)', borderRadius: '0 var(--radius) var(--radius) 0',
      fontSize: '0.875rem', margin: '1rem 0', lineHeight: 1.6,
      display: 'flex', gap: '0.625rem', alignItems: 'flex-start',
    }}>
      <Lightbulb size={18} color="var(--primary)" aria-hidden="true" style={{ flexShrink: 0, marginTop: '0.1rem' }} />
      <div>{children}</div>
    </div>
  )
}

function H3({ children }: { children: React.ReactNode }) {
  return <h3 style={{ fontSize: '1.1rem', marginTop: '1.5rem', marginBottom: '0.75rem' }}>{children}</h3>
}

function Ul({ items }: { items: React.ReactNode[] }) {
  return (
    <ul style={{ paddingLeft: '1.25rem', margin: '0.5rem 0 1rem', display: 'flex', flexDirection: 'column', gap: '0.35rem' }}>
      {items.map((item, i) => <li key={i} style={{ lineHeight: 1.6 }}>{item}</li>)}
    </ul>
  )
}
const link = { color: 'var(--primary)' }

// What we need to act on a tester's report, used for the list on the page and
// for the body of the email the feedback link starts.
const FEEDBACK_QUESTIONS = [
  'Which camera? (its name in the app, if you can see it)',
  'Which step were you on? (for example 2.5)',
  'What did you do?',
  'What did you expect to happen?',
  'What happened instead?',
  'Your phone model and the app version, if the problem is in the app.',
]
const FEEDBACK_MAILTO = `mailto:contact@wildlife.ai?subject=${encodeURIComponent('Wildlife Watcher beta feedback')}&body=${encodeURIComponent(FEEDBACK_QUESTIONS.join('\n\n') + '\n\n')}`

function Step({ n, children }: { n: string; children: React.ReactNode }) {
  return (
    <div style={{ display: 'flex', gap: '1rem', marginBottom: '1rem', alignItems: 'flex-start' }}>
      <span style={{
        minWidth: '2.5rem', height: '2rem', padding: '0 0.5rem', borderRadius: '1rem',
        background: 'var(--primary)', color: 'var(--on-primary)',
        display: 'flex', alignItems: 'center', justifyContent: 'center',
        fontSize: '0.8rem', fontWeight: 700, flexShrink: 0,
      }}>{n}</span>
      <div style={{ paddingTop: '0.2rem', lineHeight: 1.6, minWidth: 0, flex: 1 }}>{children}</div>
    </div>
  )
}

/** Where a stage happens and what to have in hand, under the stage's title. */
function Where({ children }: { children: React.ReactNode }) {
  return (
    <p style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', fontSize: '0.875rem', fontWeight: 600, color: 'var(--text-muted)', margin: '-0.5rem 0 1rem' }}>
      <MapPin size={15} aria-hidden="true" style={{ flexShrink: 0 }} />
      {children}
    </p>
  )
}

/** What a step looks like when it worked, so a silent failure is noticed at once. */
function Seen({ children }: { children: React.ReactNode }) {
  return (
    <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'flex-start', fontSize: '0.875rem', marginTop: '0.4rem' }}>
      <Eye size={16} color="var(--primary)" aria-hidden="true" style={{ flexShrink: 0, marginTop: '0.2rem' }} />
      <div><strong>You should see:</strong> {children}</div>
    </div>
  )
}

/**
 * A photo or screenshot inside a step. Until its file exists it draws a dashed
 * box that says what the picture should show. To fill one in, save the image in
 * frontend/public/guides/img/get-started/ and pass its path as `src`.
 */
function Figure({ src, shows }: { src?: string; shows: string }) {
  if (src) {
    return <img src={src} alt={shows} loading="lazy" style={{ display: 'block', maxWidth: '100%', height: 'auto', borderRadius: 'var(--radius)', border: '1px solid var(--border)', margin: '0.6rem 0' }} />
  }
  return (
    <div style={{
      display: 'flex', gap: '0.5rem', alignItems: 'flex-start', margin: '0.6rem 0', padding: '0.75rem 1rem',
      border: '2px dashed var(--border)', borderRadius: 'var(--radius)', color: 'var(--text-muted)', fontSize: '0.8125rem', lineHeight: 1.5,
    }}>
      <ImagePlus size={16} aria-hidden="true" style={{ flexShrink: 0, marginTop: '0.15rem' }} />
      <div><strong>Picture to add:</strong> {shows}</div>
    </div>
  )
}

/** Detail a first deployment does not need, folded away from the main steps. */
function Optional({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <details style={{ margin: '0.5rem 0 1rem', padding: '0.6rem 1rem', background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', fontSize: '0.9rem', lineHeight: 1.6 }}>
      <summary style={{ cursor: 'pointer', fontWeight: 600 }}>{title}</summary>
      <div style={{ marginTop: '0.5rem' }}>{children}</div>
    </details>
  )
}

/** A list to tick off by eye: what to have, or what to check before leaving. */
function Checklist({ children }: { children: React.ReactNode }) {
  return <ul style={{ listStyle: 'none', padding: 0, margin: '0.5rem 0 1rem', display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>{children}</ul>
}

function Tick({ children }: { children: React.ReactNode }) {
  return (
    <li style={{ display: 'flex', gap: '0.6rem', alignItems: 'flex-start', lineHeight: 1.6 }}>
      <Square size={16} color="var(--primary)" aria-hidden="true" style={{ flexShrink: 0, marginTop: '0.3rem' }} />
      <span>{children}</span>
    </li>
  )
}

/** The way out at the end of each stage. */
function Stuck({ onHelp }: { onHelp: () => void }) {
  return (
    <p style={{ fontSize: '0.875rem', color: 'var(--text-muted)', marginTop: '1rem' }}>
      Stuck on this stage? See <Link to={{ hash: 'maintenance' }} onClick={onHelp} style={link}>Troubleshooting</Link> or
      email <a href="mailto:contact@wildlife.ai" style={link}>contact@wildlife.ai</a> with the step number.
    </p>
  )
}


function OverviewSection() {
  return (
    <Section id="overview" title="Overview" icon={Compass}>
      <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
        Wildlife Watcher is a small AI camera for the animals ordinary camera traps miss: insects,
        skinks, frogs and other small, cold-blooded animals. It is made by Wildlife.ai, a New Zealand
        charity, and is open source from the hardware to this website. It has three parts:
      </p>
      <Ul items={[
        <><strong>The camera</strong> takes photos when it sees motion, or at set intervals, and saves them to a microSD card. It runs for about a month on 4 AA batteries.</>,
        <><strong>The mobile app</strong>, for iOS and Android, connects to the camera over Bluetooth to start and stop monitoring.</>,
        <><strong>This website</strong> is where you upload the photos, check the AI's labels, see charts and maps, and export your data.</>,
      ]} />
      <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
        Photos stay on the SD card until you upload them. Nothing is sent from the field unless
        your project uses LoRaWAN, and even then only short check-ins, never photos.
      </p>
      <Note>
        You are a beta tester. The camera is a prototype, so expect rough edges, and tell us what goes
        wrong at <a href="mailto:contact@wildlife.ai" style={link}>contact@wildlife.ai</a>. Your feedback shapes the next version.
      </Note>
    </Section>
  )
}

function QuickStartSection({ scrollTo }: { scrollTo: (id: string) => void }) {
  return (
    <Section id="quick-start" title="Quick start" icon={ListChecks}>
      <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
        Your first deployment in five stages. Each stage below has the same number, and its
        steps are numbered inside it, so step 2.3 is the third step of stage 2.
      </p>
      <Step n="1">Create an account in the app, then a project on this website. <em>At your desk.</em> <Link to={{ hash: 'before-you-start' }} onClick={() => scrollTo('before-you-start')} style={link}>Before you start</Link></Step>
      <Step n="2">Put the camera software on the SD card, put in the batteries and the card, and take a test picture. <em>At your desk.</em> <Link to={{ hash: 'setup' }} onClick={() => scrollTo('setup')} style={link}>Set up and test</Link></Step>
      <Step n="3">Mount the camera, connect with the app and tap Start Monitoring. <em>In the field.</em> <Link to={{ hash: 'deployment' }} onClick={() => scrollTo('deployment')} style={link}>Deploy in the field</Link></Step>
      <Step n="4">Come back, connect, tap Stop Monitoring and take out the card. <em>In the field.</em> <Link to={{ hash: 'collect' }} onClick={() => scrollTo('collect')} style={link}>Stop and collect</Link></Step>
      <Step n="5">Upload the card's MEDIA folder and check the AI's labels. <em>At your computer.</em> <Link to={{ hash: 'upload-review' }} onClick={() => scrollTo('upload-review')} style={link}>Upload and review</Link></Step>
    </Section>
  )
}

function BeforeYouStartSection({ scrollTo }: { scrollTo: (id: string) => void }) {
  return (
    <Section id="before-you-start" title="1. Before you start" icon={Package}>
      <Where>At your desk, with your phone and a computer</Where>

      <H3>What you need</H3>
      <p style={{ lineHeight: 1.7, marginBottom: '0.5rem' }}>
        The box holds the camera. You bring the rest:
      </p>
      <Checklist>
        <Tick>4 AA batteries. Non-rechargeable premium alkaline or lithium are recommended; rechargeables are untested.</Tick>
        <Tick>A microSD card, 32 to 64 GB, Class 10 or higher, formatted FAT32. If the camera does not detect it, see <Link to={{ hash: 'maintenance' }} onClick={() => scrollTo('maintenance')} style={link}>SD card not detected</Link>.</Tick>
        <Tick>A computer that can read the microSD card, with a card reader or adapter if it has no slot.</Tick>
        <Tick>A phone with Bluetooth.</Tick>
        <Tick>Something to mount the camera with: straps or screws for a tree or post, or a stand or bracket to hold it facing the ground.</Tick>
      </Checklist>
      <Figure shows="Everything on the list laid out on a table: the camera, 4 AA batteries, a microSD card with its reader, a phone, and straps or a stand." />

      <H3>Create your account and your project</H3>
      <Step n="1.1">
        On your phone, install <strong>Wildlife Watcher</strong> from the App Store (iOS) or Google Play (Android).
        <StoreBadges height={36} style={{ justifyContent: 'flex-start', marginTop: '0.6rem' }} />
      </Step>
      <Step n="1.2">Open the app, tap <strong>Create Account</strong>, and enter your email and a strong password.</Step>
      <Step n="1.3">On your computer, sign in to this website with the same email and password.</Step>
      <Step n="1.4">
        Open <Link to="/settings" style={link}>Settings</Link> from your avatar menu and
        click <strong>New project</strong>. Every monitoring session and every upload belongs to a
        project. Its defaults, such as motion or timelapse photos, are the settings your camera
        takes when you start monitoring.
        <Figure shows="Screenshot of the Settings page with the New project button circled." />
      </Step>
      <Optional title="Optional: working with colleagues">
        Each of them signs up first, then you add them on the project's Members tab. There is no
        email invite yet. See{' '}
        <Link to="/guides/project-settings" style={link}>Project settings and roles</Link>.
      </Optional>
      <Stuck onHelp={() => scrollTo('maintenance')} />
    </Section>
  )
}

function SetupSection({ scrollTo }: { scrollTo: (id: string) => void }) {
  return (
    <Section id="setup" title="2. Set up and test" icon={Camera}>
      <Where>At your desk, with the camera, your phone and your computer</Where>
      <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
        Always test the camera before heading into the field, to avoid a wasted trip.
      </p>
      <Figure shows="The camera as it comes out of the box, with the lens, the cap, the button and the blue light labelled." />
      <Step n="2.1">
        Put the microSD card in your computer. On this website, open{' '}
        <Link to="/manifest" style={link}>Prepare SD card</Link>, choose your project and download
        the setup folder. It holds the latest camera software.
        <Figure shows="Screenshot of the Prepare SD card page with the project chosen and the download button circled." />
      </Step>
      <Step n="2.2">
        Unzip the download and copy the <strong>MANIFEST</strong> folder, as it is, to the top level
        of the card. Then eject the card.
        <Figure shows="Screenshot of the card open in a file window, with the MANIFEST folder at the top level." />
      </Step>
      <Step n="2.3">
        Open the cap at the bottom of the camera and put in the 4 batteries.
        <Figure shows="The cap open, with the four batteries in place and their + and − ends marked." />
      </Step>
      <Step n="2.4">
        Insert the card in its slot, next to the batteries, with its contacts facing away from them.
        Close the cap securely. The camera installs the software from the card when it starts.
        <Figure shows="The microSD card half inserted, with an arrow showing which way the contacts face." />
      </Step>
      <Step n="2.5">
        In the app, tap <strong>Search for devices</strong>, then give the button on the bottom of the
        camera one short press. Do not hold it: 10 seconds or more puts the camera into recovery mode.
        <Seen>the blue light flashing, then the app opening the Start Monitoring screen.</Seen>
        <Figure shows="The underside of the camera with the button and the blue light circled, captioned 'short press only'." />
        <Figure shows="App screenshot of the Start Monitoring screen just after the camera connects." />
      </Step>
      <Step n="2.6">
        Tap <strong>Camera View</strong> to take a test picture.
        <Seen>a picture of what the camera sees.</Seen>
        <Figure shows="App screenshot of a Camera View picture." />
      </Step>
      <Step n="2.7">
        Open <strong>Advanced settings</strong>. The card normally brings the camera up to date, but
        if you still see <strong>Update software</strong>, run it now. It goes over Bluetooth and is
        slow, so do it here, not in the field.
      </Step>
      <Optional title="Optional: no card reader, or want to know more about the setup folder?">
        The app can also update the camera over Bluetooth, from Advanced settings, but it takes much
        longer. What the setup folder holds is in{' '}
        <Link to="/guides/preparing-an-sd-card" style={link}>Preparing an SD card</Link>.
      </Optional>
      <Optional title="Optional: monitoring a platform 30 to 50 cm away?">
        Turn the lens to refocus at that distance, taking another Camera View picture after each
        turn. See <Link to="/guides/focusing-the-camera" style={link}>Focusing the camera</Link>.
      </Optional>

      <H3>Before you leave for the field</H3>
      <Checklist>
        <Tick>Your project exists on the website.</Tick>
        <Tick>The camera software is up to date and the test picture worked.</Tick>
        <Tick>Fresh batteries are in the camera.</Tick>
        <Tick>The SD card is in the camera, with room for photos.</Tick>
        <Tick>Your phone is charged, and you have opened the app while online and signed in, so your project is on the phone. The app works without internet in the field.</Tick>
        <Tick>Your straps, screws or stand are packed.</Tick>
      </Checklist>
      <Stuck onHelp={() => scrollTo('maintenance')} />
    </Section>
  )
}

function DeploySection({ scrollTo }: { scrollTo: (id: string) => void }) {
  return (
    <Section id="deployment" title="3. Deploy in the field" icon={Rocket}>
      <Where>In the field, with the camera, your phone and your mounting gear</Where>
      <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
        A monitoring session links the camera to your project and to one place. Every photo is
        saved to the SD card.
      </p>
      <Step n="3.1">
        Mount the camera, level and stable, in one of these two ways. Keep moving grass, leaves
        and shadows out of view: they wake the camera for nothing and fill the card.
      </Step>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))', gap: '1rem', marginBottom: '1rem' }}>
        {[
          { title: 'Ground-facing (downward view)', shows: 'A camera held facing the ground on a stand or bracket, with the area it covers marked.', steps: ['Hold the camera facing the ground with a stand or bracket of your own', 'Adjust the angle to cover the area you want', 'Set up any bait or attractants'] },
          { title: 'Tree / post mount', shows: 'A camera strapped to a tree trunk, level, with the straps through its mounting points.', steps: ['Attach the camera to a tree trunk or post with straps of your own', 'Or screw it in place through its mounting holes (screws not supplied)', 'Adjust the angle to capture the target zone'] },
        ].map(m => (
          <div key={m.title} style={{ padding: '1rem', background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
            <strong style={{ display: 'block', marginBottom: '0.5rem', fontSize: '0.9rem' }}>{m.title}</strong>
            <ul style={{ paddingLeft: '1rem', margin: 0, fontSize: '0.85rem', lineHeight: 1.7 }}>
              {m.steps.map((s, i) => <li key={i}>{s}</li>)}
            </ul>
            <Figure shows={m.shows} />
          </div>
        ))}
      </div>
      <Step n="3.2">In the app, tap <strong>Search for devices</strong> and give the button on the bottom of the camera one short press.
        <Seen>the blue light flashing, then the app opening the Start Monitoring screen.</Seen>
      </Step>
      <Step n="3.3">Choose your <strong>Project</strong>. Notes are optional.</Step>
      <Step n="3.4">
        Tap <strong>Start Monitoring</strong>.
        <Seen>the live view, with motion detections and how long the camera has been running.</Seen>
        <Figure shows="App screenshot of the live view just after monitoring starts." />
      </Step>
      <Step n="3.5">Close the app whenever you like: the camera keeps monitoring on its own.</Step>
      <Optional title="Optional: checks you can run before you tap Start Monitoring">
        <Ul items={[
          <><strong>Camera View</strong> takes a picture so you can frame the shot.</>,
          <><strong>Test Motion Detection</strong>, in motion projects, shows what wakes the camera. See <Link to="/guides/tuning-motion-detection" style={link}>Tuning motion detection</Link>.</>,
          <><strong>Site Photo</strong> keeps your phone's pictures of the camera in place, so it is easy to find again.</>,
          <><strong>LoRaWAN Signal</strong>, in projects that use LoRaWAN (a long-range radio link for short check-ins), checks that a gateway hears the camera. See the <Link to="/guides/lorawan-in-new-zealand" style={link}>LoRaWAN in New Zealand guide</Link>.</>,
          <><strong>Advanced settings</strong> holds the Site Name, the Camera Height, and battery and SD card checks.</>,
        ]} />
      </Optional>
      <Optional title="Optional: using a platform for animals to visit?">
        Place the platform (not supplied) in view and refocus the lens for its distance. See{' '}
        <Link to="/guides/focusing-the-camera" style={link}>Focusing the camera</Link>.
      </Optional>
      <Stuck onHelp={() => scrollTo('maintenance')} />
    </Section>
  )
}

function CollectSection({ scrollTo }: { scrollTo: (id: string) => void }) {
  return (
    <Section id="collect" title="4. Stop and collect" icon={CircleStop}>
      <Where>In the field, with your phone</Where>
      <Step n="4.1">In the app, tap <strong>Search for devices</strong> and give the camera's button one short press.
        <Seen>the app going straight to the live view.</Seen>
      </Step>
      <Step n="4.2">
        Tap <strong>Stop Monitoring</strong>, add any final notes, then tap <strong>Confirm Stop</strong>.
        <Figure shows="App screenshot of the screen that follows Confirm Stop." />
      </Step>
      <Step n="4.3">Take out the SD card. The session's details are already on the website, but the photos are only on the card until you upload them.</Step>
      <Note>
        Before the next session, put in fresh batteries and an empty card, or format this one once
        its photos are uploaded.
      </Note>
      <Stuck onHelp={() => scrollTo('maintenance')} />
    </Section>
  )
}

function UploadReviewSection({ scrollTo }: { scrollTo: (id: string) => void }) {
  return (
    <Section id="upload-review" title="5. Upload and review" icon={Microscope}>
      <Where>At your computer, with the SD card</Where>
      <Step n="5.1">Copy the <strong>MEDIA</strong> folder from the SD card to your computer.</Step>
      <Step n="5.2">
        Open <Link to="/upload-data" style={link}>Upload</Link> and drop in the whole folder. The
        website reads which session each photo came from.
        <Seen>
          a panel in the corner tracking the upload. Keep the tab open, and keep the card, until
          the panel says every photo is on the server. More in{' '}
          <Link to="/guides/uploading-photos" style={link}>Uploading photos</Link>.
        </Seen>
        <Figure shows="Screenshot of the Upload page with the folder dropped in and the progress panel in the corner." />
      </Step>
      <Step n="5.3">Wait for the labels. The Cloud AI runs twice a day, so they usually appear within a day.</Step>
      <Step n="5.4">
        In <Link to="/annotations" style={link}>Media</Link>, check each label and correct it. A green
        tick means a person has confirmed it; until then the AI's label is a suggestion.
        <Figure shows="Screenshot of Media with one AI label and one confirmed label, the green tick circled." />
      </Step>
      <Optional title="Optional: what you can do next">
        <Ul items={[
          <>Explore charts, maps and tables in <Link to="/insights" style={link}>Insights</Link>.</>,
          <>Export your data from the <Link to="/toolkit" style={link}>Toolkit</Link> as a CamtrapDP package, the standard format for camera trap data, to use in R or share with GBIF.</>,
          <>Read <Link to="/guides/camera-ai-and-cloud-ai" style={link}>How the AIs work together</Link>.</>,
          'Open the photos in other camera trap software: they are standard JPEG files with the deployment, time and location written into each one.',
        ]} />
      </Optional>
      <Stuck onHelp={() => scrollTo('maintenance')} />
    </Section>
  )
}

function HelpSection() {
  return (
    <Section id="maintenance" title="Troubleshooting and help" icon={Wrench}>
      <H3>Troubleshooting common issues</H3>
      <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
        {[
          {
            issue: 'Camera not turning on',
            fix: 'Ensure that fresh, premium alkaline or lithium AA batteries are fully and properly installed. Check battery terminals for cleanliness.',
          },
          {
            issue: 'App not connecting via Bluetooth',
            fix: 'Give the button at the bottom of the camera one short press and check the blue light is flashing: that means the camera is ready to connect. Make sure Bluetooth is on and the phone is within a few metres. If the app scans and finds nothing, close it completely and reopen it; if that fails, restart both the camera and the phone.',
          },
          {
            issue: 'Blurred or dark images',
            fix: 'Clean the lens with a soft, dry cloth. Ensure the camera is mounted securely without vibration. Check that no branches or vegetation are in the field of view.',
          },
          {
            issue: 'SD card not detected',
            fix: 'Remove and reinsert the microSD card. Ensure it is formatted as FAT32 and its contacts face away from the batteries. Try formatting it from the Engineer Console, in the app\'s side menu, then restart the camera. Formatting erases the card, so upload its photos first if you can.',
          },
        ].map(({ issue, fix }) => (
          <div key={issue} style={{ padding: '1rem', background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
            <strong style={{ color: 'var(--primary)', display: 'flex', alignItems: 'center', gap: '0.4rem', marginBottom: '0.35rem' }}>
              <TriangleAlert size={16} aria-hidden="true" />{issue}
            </strong>
            <span style={{ fontSize: '0.875rem', lineHeight: 1.6 }}>{fix}</span>
          </div>
        ))}
      </div>

      <H3>Looking after the camera</H3>
      <Ul items={[
        'Clean the lens with a soft, dry cloth.',
        'Update the camera software at your desk, before you head into the field.',
        'Format the SD card from the Engineer Console, in the app\'s side menu. Formatting erases the card, so upload its photos first.',
        'Check your straps or mounts for wear after long outdoor use.',
        'Only ever give the button a short press. Holding it 10 seconds or more puts the camera into recovery mode.',
      ]} />

      <H3>Still need help, or have feedback?</H3>
      <p style={{ lineHeight: 1.7 }}>
        Check the <Link to="/faq" style={link}>FAQ</Link> for quick answers, or{' '}
        <a href={FEEDBACK_MAILTO} style={link}>email contact@wildlife.ai</a>. That link starts an
        email with these questions in it. If you write your own, please answer them:
      </p>
      <Ul items={FEEDBACK_QUESTIONS} />
      <p style={{ lineHeight: 1.7 }}>
        Attach a screenshot or a photo if you can. We are available Monday to Friday, New Zealand time.
      </p>
    </Section>
  )
}

function GoFurtherSection() {
  return (
    <Section id="go-further" title="Go further" icon={GraduationCap}>
      <p style={{ lineHeight: 1.7, marginBottom: '0.5rem' }}>
        When you are ready for more than the defaults, the <Link to="/guides" style={link}>guides</Link> go deeper:
      </p>
      {[...guidesByCategory()].map(([category, list]) => (
        <div key={category}>
          <H3>{category}</H3>
          <Ul items={list.map(g => (
            <><Link to={`/guides/${g.slug}`} style={link}>{g.title}</Link>: {g.description}</>
          ))} />
        </div>
      ))}
    </Section>
  )
}

export function ResourcesPage() {
  usePageMeta({ title: 'Get started', description: 'What Wildlife Watcher is and how to get going as a beta tester: a five-stage quick start, then account and project, setting up and testing the camera, deploying it, collecting and uploading the photos, and troubleshooting.' })
  const { hash } = useLocation()
  const hashId = hash.slice(1)
  const [active, setActive] = useState(() => (sections.some(s => s.id === hashId) ? hashId : 'overview'))

  // React Router does not scroll to a hash, and the FAQ links here by
  // section (/resources#before-you-start, /resources#deployment, /resources#maintenance).
  useEffect(() => {
    if (!hashId) return
    document.getElementById(hashId)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }, [hashId])

  const scrollTo = (id: string) => {
    setActive(id)
    document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  return (
    <div>
      <div style={{ marginBottom: '2rem' }}>
        <h1 style={{ fontSize: '2rem', marginBottom: '0.5rem', display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
          <BookOpen size={32} color="var(--primary)" aria-hidden="true" />
          Get started with your Wildlife Watcher
        </h1>
        <p style={{ color: 'var(--text-muted)', maxWidth: '640px', lineHeight: 1.6 }}>
          The big picture first, then a five-stage quick start, then each stage step by step. Quick
          answers are in the <Link to="/faq" style={link}>FAQ</Link>; going further than the
          defaults is in the <Link to="/guides" style={link}>guides</Link>.
        </p>
      </div>

      {/* Two columns on a desktop, the contents list above the text on a phone:
          the breakpoint and the chip layout live in index.css (.resources-*). */}
      <div className="resources-layout">

        {/* Sidebar */}
        <aside className="resources-toc" aria-label="Contents" style={{
          background: 'var(--surface)', border: '1px solid var(--border)',
          borderRadius: 'var(--radius)', padding: '0.75rem',
        }}>
          <div className="resources-toc-title" style={{ fontSize: '0.7rem', fontWeight: 700, color: 'var(--text-muted)', padding: '0.25rem 1rem 0.5rem', textTransform: 'uppercase', letterSpacing: '0.05em' }}>Contents</div>
          {sections.map(s => (
            <SidebarLink key={s.id} id={s.id} label={s.label} icon={s.icon} active={active === s.id} onClick={() => scrollTo(s.id)} />
          ))}
        </aside>

        {/* Content */}
        <div style={{ minWidth: 0 }}>

          <OverviewSection />

          <QuickStartSection scrollTo={scrollTo} />

          <BeforeYouStartSection scrollTo={scrollTo} />

          <SetupSection scrollTo={scrollTo} />

          <DeploySection scrollTo={scrollTo} />

          <CollectSection scrollTo={scrollTo} />

          <UploadReviewSection scrollTo={scrollTo} />

          <HelpSection />

          <GoFurtherSection />

        </div>
      </div>
    </div>
  )
}
