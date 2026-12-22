import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { ArrowLeftRight, ArrowRight, BookOpen, Camera, CircleStop, Compass, Eye, GraduationCap, ImagePlus, Lightbulb, ListChecks, Microscope, Monitor, Package, Radio, Rocket, Smartphone, Square, TriangleAlert, Wrench, type LucideIcon } from 'lucide-react'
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
  'Which camera: the name at the top of the Start Monitoring screen, for example WILD-AB12.',
  'Which step you were on, for example 2.3.',
  'What you did, and what happened.',
  'Your phone model.',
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
    // App screenshots are tall phone screens, so they stay narrow; device photos get more room.
    const width = src.includes('/app-') ? '280px' : '480px'
    return <img src={src} alt={shows} loading="lazy" style={{ display: 'block', width, maxWidth: '100%', height: 'auto', borderRadius: 'var(--radius)', border: '1px solid var(--border)', margin: '0.6rem 0' }} />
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
      <Step n="4">Follow the monitoring on this site (if LoRaWAN enabled). <Link to={{ hash: 'realtime' }} onClick={() => scrollTo('realtime')} style={link}>Real-time updates</Link></Step>
      <Step n="5">Stop monitoring and take out the memory card. <Link to={{ hash: 'collect' }} onClick={() => scrollTo('collect')} style={link}>Stop and collect</Link></Step>
      <Step n="6">Upload photos to this site, label them and report the data. <Link to={{ hash: 'upload-review' }} onClick={() => scrollTo('upload-review')} style={link}>Upload and review</Link></Step>
    </Section>
  )
}

function BeforeYouStartSection() {
  return (
    <Section id="before-you-start" title="1. Before you start" icon={Package}>
      <H3>What you need</H3>
      <Checklist>
        <Tick>The camera.</Tick>
        <Tick>4 AA batteries, non-rechargeable alkaline or lithium.</Tick>
        <Tick>A memory card: a microSD card, 32 to 64 GB, Class 10 or higher, formatted FAT32.</Tick>
        <Tick>A phone with Bluetooth.</Tick>
        <Tick>A computer that can read the memory card.</Tick>
        <Tick>Straps, screws or a stand to hold the camera in place.</Tick>
      </Checklist>
      <Figure src="/guides/img/get-started/device-kit.jpg" shows="The camera seen from the front, with four AA batteries and a memory card below it." />

      <H3>Create your account and your project</H3>
      <Step n="1.1">
        On your phone, install <strong>Wildlife Watcher</strong>.
        <StoreBadges height={36} style={{ justifyContent: 'flex-start', marginTop: '0.6rem' }} />
      </Step>
      <Step n="1.2">
        Open the app and tap <strong>Register</strong>. Sign up with your name, email and a
        password, then click the link in the confirmation email. Or tap{' '}
        <strong>Continue with Google</strong>.
        <Figure src="/guides/img/get-started/app-sign-in.jpg" shows="The app's sign-in screen, with the Register link under the Login button." />
      </Step>
      <Step n="1.3">
        In the app, open the <strong>Projects</strong> tab, tap <strong>New Project</strong>, type
        a name and tap <strong>Create Project</strong>. You can also create it on this website:
        open <Link to="/settings" style={link}>Settings</Link> and click <strong>New project</strong>.
        <Figure src="/guides/img/get-started/app-create-project.jpg" shows="The app's Create Project form with a project name typed in and the Create Project button at the bottom." />
      </Step>
    </Section>
  )
}

function SetupSection() {
  return (
    <Section id="setup" title="2. Set up and test" icon={Camera}>
      <Figure src="/guides/img/get-started/device-battery-tray-out.jpg" shows="The camera with its cap off and the battery tray pulled out of the bottom, next to four AA batteries and a memory card." />
      <Step n="2.1">
        Open the cap at the bottom of the camera and put in the 4 batteries.
        <Figure src="/guides/img/get-started/device-batteries-in.jpg" shows="The batteries sitting in the tray at the bottom of the camera, with the cap beside it." />
      </Step>
      <Step n="2.2">
        Insert the memory card next to the batteries, with its contacts facing away from them.
        Close the cap.
        <Figure src="/guides/img/get-started/device-memory-card.jpg" shows="A close look into the bottom of the camera, with the memory card in its slot next to the battery tray." />
      </Step>
      <Step n="2.3">
        In the app, tap <strong>Search for Devices</strong> and allow Bluetooth and location if
        the phone asks. Then press the button on the middle of the camera once. Do not hold it down.
        <Seen>the blue light flashing, then the Start Monitoring screen with the camera's name at the top, for example WILD-AB12.</Seen>
        <Figure src="/guides/img/get-started/app-search-for-devices.jpg" shows="The app's Scanner tab with the Search for Devices button." />
        <Figure src="/guides/img/get-started/app-start-monitoring.jpg" shows="The Start Monitoring screen with the camera's name, WILD-RKDD, at the top, and the Project, Camera View and Test Motion Detection controls." />
        <Figure src="/guides/img/get-started/device-button-blue-light.jpg" shows="The front of the camera with the round button in the middle and the blue light lit just above it." />
      </Step>
      <Step n="2.4">
        If an orange <strong>Software update available</strong> banner shows, tap{' '}
        <strong>Update software</strong> and keep the phone near the camera until it finishes.
        If there is no banner, skip this step.
        <Figure src="/guides/img/get-started/app-software-update.jpg" shows="The orange Software update available banner with its Update software button." />
      </Step>
      <Step n="2.5">Choose the project you just created in the <strong>Project</strong> list.</Step>
      <Step n="2.6">
        If you want, check the set-up:
        <ul style={{ paddingLeft: '1.25rem', margin: '0.5rem 0', lineHeight: 1.7 }}>
          <li>Tap <strong>Camera View</strong> to preview what the camera sees.</li>
          <li>Tap <strong>Test Motion Detection</strong> to test the motion trigger.</li>
          <li>Type anything worth remembering in <strong>Notes</strong>.</li>
        </ul>
        <Figure src="/guides/img/get-started/app-camera-view.jpg" shows="The Camera View pop-up showing a test picture, with Take Another and Close under it." />
      </Step>

      <H3>Before you leave for the field</H3>
      <Checklist>
        <Tick>Your project is created.</Tick>
        <Tick>The camera connects to the app.</Tick>
        <Tick>Fresh batteries and the memory card are in the camera.</Tick>
        <Tick>Your phone is charged and the app is signed in.</Tick>
        <Tick>Your straps, screws or stand are packed.</Tick>
      </Checklist>
    </Section>
  )
}

function DeploySection() {
  return (
    <Section id="deployment" title="3. Deploy in the field" icon={Rocket}>
      <Step n="3.1">
        Put the camera in place, level and stable. Keep moving grass and leaves out of its view.
      </Step>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))', gap: '1rem', marginBottom: '1rem' }}>
        {[
          { title: 'Facing the ground', text: 'Hold the camera above the ground with a stand or bracket.', src: '/guides/img/get-started/device-mount-facing-ground.jpg', shows: 'A camera on a bracket fixed to a low wooden wall, facing down at a round board on the ground.' },
          { title: 'On a tree or post', text: 'Strap the camera to a trunk or post, or screw it on through its mounting holes.', src: '/guides/img/get-started/device-mount-tree.jpg', shows: 'A camera tied to a tree trunk with a cord, tilted towards the ground.' },
        ].map(m => (
          <div key={m.title} style={{ padding: '1rem', background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
            <strong style={{ display: 'block', marginBottom: '0.35rem', fontSize: '0.9rem' }}>{m.title}</strong>
            <span style={{ fontSize: '0.85rem', lineHeight: 1.6 }}>{m.text}</span>
            <Figure src={m.src} shows={m.shows} />
          </div>
        ))}
      </div>
      <Step n="3.2">
        In the app, tap <strong>Search for Devices</strong> and press the camera's button once.
        <Seen>the blue light flashing, then the Start Monitoring screen in the app.</Seen>
      </Step>
      <Step n="3.3">
        Check your project shows in the <strong>Project</strong> list. If you want, tap{' '}
        <strong>Camera View</strong> to check what the camera sees from its place.
      </Step>
      <Step n="3.4">
        Once you are happy with the set-up, tap <strong>Start Monitoring</strong>. If a map asks <strong>Where is the camera?</strong>,
        drag the pin to the camera and tap <strong>Use this location</strong>.
        <Seen>the live view, with the Monitoring Time counting up.</Seen>
        <Figure src="/guides/img/get-started/app-live-view.jpg" shows="The live view: counts of photos, motion and stored pictures, the Monitoring Time, and the Disconnect &amp; Continue Monitoring and Stop Monitoring buttons." />
      </Step>
      <Step n="3.5">Tap <strong>Disconnect &amp; Continue Monitoring</strong>. The camera keeps monitoring on its own.</Step>
    </Section>
  )
}

function RealtimeSection() {
  return (
    <Section id="realtime" title="4. Real-time updates" icon={Radio}>
      <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
        Only if your project uses LoRaWAN. The camera then sends short status messages to this
        site while it monitors. It never sends photos.
      </p>
      <Step n="4.1">
        Before you deploy, open <Link to="/settings" style={link}>Settings</Link>, click your
        project, open <strong>Defaults</strong> and set <strong>LoRaWAN</strong> to <strong>On</strong>.
        <Figure shows="Screenshot of the project's Defaults with LoRaWAN set to On." />
      </Step>
      <Step n="4.2">
        When you start monitoring, tap <strong>LoRaWAN Signal</strong> in the app to check the
        camera is heard.
      </Step>
      <Step n="4.3">
        On this site, open <Link to="/field" style={link}>Realtime</Link> and select your project.
        <Seen>the camera's last check-in, battery, health and detection counts.</Seen>
        <Figure shows="Screenshot of the Realtime page with one camera's last check-in, battery, health and detection counts." />
      </Step>
    </Section>
  )
}

function CollectSection() {
  return (
    <Section id="collect" title="5. Stop and collect" icon={CircleStop}>
      <Step n="5.1">
        In the app, tap <strong>Search for Devices</strong> and press the camera's button once.
        <Seen>the live view in the app.</Seen>
      </Step>
      <Step n="5.2">
        Tap <strong>Stop Monitoring</strong>, then <strong>Confirm Stop</strong>.
        <Figure src="/guides/img/get-started/app-confirm-stop.jpg" shows="The Notes box that opens after Stop Monitoring, with Cancel and Confirm Stop at the bottom." />
      </Step>
      <Step n="5.3">Take out the memory card.</Step>
    </Section>
  )
}

function UploadReviewSection() {
  return (
    <Section id="upload-review" title="6. Upload and review" icon={Microscope}>
      <Step n="6.1">Copy the <strong>MEDIA</strong> folder from the memory card to your computer.</Step>
      <Step n="6.2">
        Open <Link to="/upload-data" style={link}>Upload</Link> and drop in the whole folder.
        <Seen>a panel tracking the upload. Keep the page open until it says every photo is on the server.</Seen>
        <Figure shows="Screenshot of the Upload page with the folder dropped in and the progress panel in the corner." />
      </Step>
      <Step n="6.3">Wait for the AI's labels. They usually appear within a day.</Step>
      <Step n="6.4">
        In <Link to="/annotations" style={link}>Media</Link>, check each label and correct it.
        <Figure shows="Screenshot of Media with one AI label and one confirmed label, the green tick circled." />
      </Step>
      <Step n="6.5">
        Report your data: see graphs and maps in <Link to="/insights" style={link}>Insights</Link>,
        and export from the <Link to="/toolkit" style={link}>Toolkit</Link>.
      </Step>
    </Section>
  )
}

function HelpSection() {
  return (
    <Section id="maintenance" title="Troubleshooting and help" icon={Wrench}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
        {[
          {
            issue: 'Camera not turning on',
            fix: 'Put in fresh alkaline or lithium AA batteries and check they are the right way round.',
          },
          {
            issue: 'App not connecting via Bluetooth',
            fix: 'Press the camera\'s button once and check the blue light flashes. Turn Bluetooth on and keep the phone within a few metres. If the app still finds nothing, close and reopen it, then restart the camera and the phone.',
          },
          {
            issue: 'Blurred or dark images',
            fix: 'Clean the lens with a soft, dry cloth. Check the camera is held firmly and nothing is in front of it.',
          },
          {
            issue: 'Memory card not detected',
            fix: 'Take the memory card out and put it back, with its contacts facing away from the batteries. If that fails, format it as FAT32 on a computer. Formatting erases the card, so upload its photos first.',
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
        'Start each session with fresh batteries and an empty memory card.',
        'Only ever press the button briefly. Holding it for 10 seconds puts the camera into recovery mode.',
      ]} />

      <H3>Still need help, or have feedback?</H3>
      <p style={{ lineHeight: 1.7 }}>
        Check the <Link to="/faq" style={link}>FAQ</Link>, or{' '}
        <a href={FEEDBACK_MAILTO} style={link}>email contact@wildlife.ai</a> and tell us:
      </p>
      <Ul items={FEEDBACK_QUESTIONS} />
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

          <BeforeYouStartSection />

          <SetupSection />

          <DeploySection />

          <RealtimeSection />

          <CollectSection />

          <UploadReviewSection />

          <HelpSection />

          <GoFurtherSection />

        </div>
      </div>
    </div>
  )
}
