import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { ArrowLeftRight, ArrowRight, BookOpen, Camera, CircleStop, Compass, Eye, GraduationCap, ImagePlus, Lightbulb, ListChecks, MapPin, Microscope, Monitor, Package, Radio, Rocket, Smartphone, Square, TriangleAlert, Wrench, type LucideIcon } from 'lucide-react'
import { StoreBadges } from '../components/common/StoreBadges'
import { guidesByCategory } from '../lib/guides'
import { usePageMeta } from '../lib/pageMeta'

// The six steps carry their number in the title, and the actions inside each
// are numbered within it (2.3 is the third action of step 2), so a tester can say exactly
// where they are stuck. The ids are linked from the FAQ: do not rename them.
const sections: { id: string; label: string; icon: LucideIcon }[] = [
  { id: 'overview',         label: 'Overview',               icon: Compass },
  { id: 'quick-start',      label: 'Quick start',            icon: ListChecks },
  { id: 'before-you-start', label: '1. Before you start',    icon: Package },
  { id: 'setup',            label: '2. Set up and test',     icon: Camera },
  { id: 'deployment',       label: '3. Deploy in the field', icon: Rocket },
  { id: 'realtime',         label: '4. Real-time updates',   icon: Radio },
  { id: 'collect',          label: '5. Stop and collect',    icon: CircleStop },
  { id: 'upload-review',    label: '6. Upload and review',   icon: Microscope },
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
  'Which step were you on? (for example 2.3)',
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
      Stuck on this step? See <Link to={{ hash: 'maintenance' }} onClick={onHelp} style={link}>Troubleshooting</Link> or
      email <a href="mailto:contact@wildlife.ai" style={link}>contact@wildlife.ai</a> with the step number.
    </p>
  )
}


/** One box of the overview diagram: a part of the system and what it does. */
function Part({ icon: Icon, title, children }: { icon: LucideIcon; title: string; children: React.ReactNode }) {
  return (
    <div style={{ flex: '1 1 0', minWidth: 0, padding: '1rem', background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', textAlign: 'center' }}>
      <Icon size={32} color="var(--primary)" aria-hidden="true" />
      <strong style={{ display: 'block', margin: '0.35rem 0' }}>{title}</strong>
      <span style={{ fontSize: '0.85rem', lineHeight: 1.5, display: 'block' }}>{children}</span>
    </div>
  )
}

/** What joins two boxes of the overview diagram. The arrow turns to point down
    when the boxes stack on a phone (.resources-flow in index.css). */
function Connection({ icon: Icon, label }: { icon: LucideIcon; label: string }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: '0.15rem', fontSize: '0.75rem', fontWeight: 600, color: 'var(--primary)', textAlign: 'center', flexShrink: 0 }}>
      <Icon size={22} aria-hidden="true" className="resources-flow-arrow" />
      {label}
    </div>
  )
}

function OverviewSection() {
  return (
    <Section id="overview" title="Overview" icon={Compass}>
      <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
        Wildlife Watcher is a camera-based monitoring solution for animals often missed by camera
        traps, such as small mammals, reptiles, amphibians and insects. It is made by Wildlife.ai, a
        New Zealand charity. It has three parts, connected like this:
      </p>
      <div className="resources-flow" role="group" aria-label="How the mobile app, the camera and this website connect">
        <Part icon={Smartphone} title="The mobile app">
          For iOS and Android. You use it to start and stop monitoring.
        </Part>
        <Connection icon={ArrowLeftRight} label="Bluetooth" />
        <Part icon={Camera} title="The camera">
          Takes photos when it sees motion, identifies the species of interest, and saves the
          photos to a memory card.
        </Part>
        <div style={{ display: 'flex', flexDirection: 'column', justifyContent: 'center', gap: '1rem', flexShrink: 0 }}>
          <Connection icon={ArrowRight} label="Memory card" />
          <Connection icon={ArrowLeftRight} label="LoRaWAN" />
        </div>
        <Part icon={Monitor} title="This website">
          Where you upload photos, label them with the help of AI and citizen scientists, and
          report, graph and map your data.
        </Part>
      </div>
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
        To monitor animals with the Wildlife Watcher, follow these steps:
      </p>
      <Step n="1">Create a free Wildlife Watcher account and a project. <Link to={{ hash: 'before-you-start' }} onClick={() => scrollTo('before-you-start')} style={link}>Before you start</Link></Step>
      <Step n="2">Put the batteries and a memory card in the camera. <Link to={{ hash: 'setup' }} onClick={() => scrollTo('setup')} style={link}>Set up and test</Link></Step>
      <Step n="3">Put the camera in place and use the mobile app to start monitoring. <Link to={{ hash: 'deployment' }} onClick={() => scrollTo('deployment')} style={link}>Deploy in the field</Link></Step>
      <Step n="4">Get LoRaWAN messages from the camera, to follow its monitoring on this website in real time. <Link to={{ hash: 'realtime' }} onClick={() => scrollTo('realtime')} style={link}>Real-time updates</Link></Step>
      <Step n="5">Stop monitoring and take out the memory card. <Link to={{ hash: 'collect' }} onClick={() => scrollTo('collect')} style={link}>Stop and collect</Link></Step>
      <Step n="6">Upload photos to this site, label them and report the data. <Link to={{ hash: 'upload-review' }} onClick={() => scrollTo('upload-review')} style={link}>Upload and review</Link></Step>
    </Section>
  )
}

function BeforeYouStartSection({ scrollTo }: { scrollTo: (id: string) => void }) {
  return (
    <Section id="before-you-start" title="1. Before you start" icon={Package}>
      <Where>At your desk, with your phone</Where>

      <H3>What you need</H3>
      <p style={{ lineHeight: 1.7, marginBottom: '0.5rem' }}>
        The box holds the camera. You bring the rest:
      </p>
      <Checklist>
        <Tick>4 AA batteries. Non-rechargeable premium alkaline or lithium are recommended; rechargeables are untested.</Tick>
        <Tick>A memory card: a microSD card, 32 to 64 GB, Class 10 or higher, formatted FAT32. If the camera does not detect it, see <Link to={{ hash: 'maintenance' }} onClick={() => scrollTo('maintenance')} style={link}>Memory card not detected</Link>.</Tick>
        <Tick>A computer that can read the memory card, to upload the photos afterwards. Use a card reader or adapter if it has no slot.</Tick>
        <Tick>A phone with Bluetooth.</Tick>
        <Tick>Something to mount the camera with: straps or screws for a tree or post, or a stand or bracket to hold it facing the ground.</Tick>
      </Checklist>
      <Figure shows="Everything on the list laid out on a table: the camera, 4 AA batteries, a memory card with its reader, a phone, and straps or a stand." />

      <H3>Create your account and your project</H3>
      <Step n="1.1">
        On your phone, install <strong>Wildlife Watcher</strong> from the App Store (iOS) or Google Play (Android).
        <StoreBadges height={36} style={{ justifyContent: 'flex-start', marginTop: '0.6rem' }} />
      </Step>
      <Step n="1.2">
        Open the app, tap <strong>Create Account</strong>, and enter your email and a strong password.
        The account is free, and the same email and password sign you in to this website.
      </Step>
      <Step n="1.3">
        Create a project, in the app or on this website. On the website, open{' '}
        <Link to="/settings" style={link}>Settings</Link> from your avatar menu and
        click <strong>New project</strong>. Every monitoring session and every upload belongs to a
        project. Its defaults, such as motion or timelapse photos, are the settings your camera
        takes when you start monitoring.
        <Figure shows="App screenshot of creating a project, and a screenshot of the website's Settings page with the New project button circled." />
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
      <Where>At your desk, with the camera and your phone</Where>
      <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
        Always test the camera before heading into the field, to avoid a wasted trip.
      </p>
      <Figure shows="The camera as it comes out of the box, with the lens, the cap, the button and the blue light labelled." />
      <Step n="2.1">
        Open the cap at the bottom of the camera and put in the 4 batteries.
        <Figure shows="The cap open, with the four batteries in place and their + and − ends marked." />
      </Step>
      <Step n="2.2">
        Insert the memory card in its slot, next to the batteries, with its contacts facing away
        from them. Close the cap securely.
        <Figure shows="The memory card half inserted, with an arrow showing which way the contacts face." />
      </Step>
      <Step n="2.3">
        In the app, tap <strong>Search for devices</strong>, then give the button on the bottom of the
        camera one short press. Do not hold it: 10 seconds or more puts the camera into recovery mode.
        <Seen>the blue light flashing, then the app opening the Start Monitoring screen.</Seen>
        <Figure shows="The underside of the camera with the button and the blue light circled, captioned 'short press only'." />
        <Figure shows="App screenshot of the Start Monitoring screen just after the camera connects." />
      </Step>
      <Step n="2.4">
        Tap <strong>Camera View</strong> to take a test picture.
        <Seen>a picture of what the camera sees.</Seen>
        <Figure shows="App screenshot of a Camera View picture." />
      </Step>
      <Step n="2.5">
        Open <strong>Advanced settings</strong>. If it offers <strong>Update software</strong>, tap
        it: the app sends the latest camera software to the camera. Do it here, not in the field.
        <Figure shows="App screenshot of Advanced settings with Update software circled." />
      </Step>
      <Optional title="Optional: monitoring a platform 30 to 50 cm away?">
        Turn the lens to refocus at that distance, taking another Camera View picture after each
        turn. See <Link to="/guides/focusing-the-camera" style={link}>Focusing the camera</Link>.
      </Optional>

      <H3>Before you leave for the field</H3>
      <Checklist>
        <Tick>You have created your project.</Tick>
        <Tick>The camera software is up to date and the test picture worked.</Tick>
        <Tick>Fresh batteries are in the camera.</Tick>
        <Tick>The memory card is in the camera, with room for photos.</Tick>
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
        saved to the memory card.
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
          <><strong>Advanced settings</strong> holds the Site Name, the Camera Height, and battery and memory card checks.</>,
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

function RealtimeSection({ scrollTo }: { scrollTo: (id: string) => void }) {
  return (
    <Section id="realtime" title="4. Real-time updates" icon={Radio}>
      <Where>On this website, while the camera is out. Needs LoRaWAN coverage at your site</Where>
      <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
        LoRaWAN is a long-range radio link. Where a gateway is in range, the camera uses it to send
        short messages to this website while it monitors: detection counts, battery, memory card
        space and health. It never sends photos. LoRaWAN is rolling out in early access, and you can
        skip this step if your site has no coverage.
      </p>
      <Step n="4.1">
        Before you deploy, turn on LoRaWAN for your project. On this website, open{' '}
        <Link to="/settings" style={link}>Settings</Link> from your avatar menu, click the project's
        row, open <strong>Defaults</strong> and set <strong>LoRaWAN</strong> to <strong>On</strong>.
        <Figure shows="Screenshot of the project's Defaults with LoRaWAN set to On." />
      </Step>
      <Step n="4.2">
        When you start monitoring, in step 3, run the <strong>LoRaWAN Signal</strong> check in the
        app. It confirms that a gateway hears the camera.
      </Step>
      <Step n="4.3">
        On this website, open <Link to="/field" style={link}>Realtime</Link> and select your project.
        <Seen>the camera's last check-in, its battery, its health and its detection counts.</Seen>
        <Figure shows="Screenshot of the Realtime page with one camera's last check-in, battery, health and detection counts." />
      </Step>
      <Note>
        The camera checks in as often as your project's check-in period, which starts at 4 hours,
        and sends a short message at once when its AI detects something or its health changes. The
        website shows these messages but does not send you a notification.
      </Note>
      <Optional title="Optional: finding coverage or setting up a gateway">
        Every step, from coverage and a gateway to your first check-in, is in the{' '}
        <Link to="/guides/lorawan-in-new-zealand" style={link}>LoRaWAN in New Zealand guide</Link>.
      </Optional>
      <Stuck onHelp={() => scrollTo('maintenance')} />
    </Section>
  )
}

function CollectSection({ scrollTo }: { scrollTo: (id: string) => void }) {
  return (
    <Section id="collect" title="5. Stop and collect" icon={CircleStop}>
      <Where>In the field, with your phone</Where>
      <Step n="5.1">In the app, tap <strong>Search for devices</strong> and give the camera's button one short press.
        <Seen>the app going straight to the live view.</Seen>
      </Step>
      <Step n="5.2">
        Tap <strong>Stop Monitoring</strong>, add any final notes, then tap <strong>Confirm Stop</strong>.
        <Figure shows="App screenshot of the screen that follows Confirm Stop." />
      </Step>
      <Step n="5.3">Take out the memory card. The session's details are already on the website, but the photos are only on the card until you upload them.</Step>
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
    <Section id="upload-review" title="6. Upload and review" icon={Microscope}>
      <Where>At your computer, with the memory card</Where>
      <Step n="6.1">Copy the <strong>MEDIA</strong> folder from the memory card to your computer.</Step>
      <Step n="6.2">
        Open <Link to="/upload-data" style={link}>Upload</Link> and drop in the whole folder. The
        website reads which session each photo came from.
        <Seen>
          a panel in the corner tracking the upload. Keep the tab open, and keep the card, until
          the panel says every photo is on the server. More in{' '}
          <Link to="/guides/uploading-photos" style={link}>Uploading photos</Link>.
        </Seen>
        <Figure shows="Screenshot of the Upload page with the folder dropped in and the progress panel in the corner." />
      </Step>
      <Step n="6.3">Wait for the labels. The Cloud AI runs twice a day, so they usually appear within a day.</Step>
      <Step n="6.4">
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
            issue: 'Memory card not detected',
            fix: 'Remove and reinsert the memory card. Ensure it is formatted as FAT32 and its contacts face away from the batteries. Try formatting it from the Engineer Console, in the app\'s side menu, then restart the camera. Formatting erases the card, so upload its photos first if you can.',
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
        'Format the memory card from the Engineer Console, in the app\'s side menu. Formatting erases the card, so upload its photos first.',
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
  usePageMeta({ title: 'Get started', description: 'What Wildlife Watcher is and how to get going as a beta tester: a quick start, then account and project, setting up and testing the camera, deploying it, collecting and uploading the photos, and troubleshooting.' })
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

          <RealtimeSection scrollTo={scrollTo} />

          <CollectSection scrollTo={scrollTo} />

          <UploadReviewSection scrollTo={scrollTo} />

          <HelpSection />

          <GoFurtherSection />

        </div>
      </div>
    </div>
  )
}
