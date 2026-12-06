import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { BookOpen, Camera, Lightbulb, Microscope, Package, Rocket, Smartphone, TriangleAlert, Wrench, type LucideIcon } from 'lucide-react'
import { usePageMeta } from '../lib/pageMeta'

const sections: { id: string; label: string; icon: LucideIcon }[] = [
  { id: 'whats-in-box',   label: "What's in the Box", icon: Package },
  { id: 'camera-setup',   label: 'Camera Setup',      icon: Camera },
  { id: 'mobile-app',     label: 'Mobile App',        icon: Smartphone },
  { id: 'deployment',     label: 'Start Monitoring',  icon: Rocket },
  { id: 'image-analysis', label: 'Image Annotation',  icon: Microscope },
  { id: 'maintenance',    label: 'Maintenance',       icon: Wrench },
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

function Section({ id, title, icon: Icon, children }: { id: string; title: string; icon: LucideIcon; children: React.ReactNode }) {
  return (
    <section id={id} style={{ marginBottom: '3rem' }}>
      <h2 style={{ fontSize: '1.5rem', marginBottom: '1.25rem', paddingBottom: '0.5rem', borderBottom: '2px solid var(--primary)', display: 'flex', alignItems: 'center', gap: '0.625rem' }}>
        <Icon size={24} color="var(--primary)" aria-hidden="true" />
        {title}
      </h2>
      {children}
    </section>
  )
}

function Step({ n, children }: { n: number; children: React.ReactNode }) {
  return (
    <div style={{ display: 'flex', gap: '1rem', marginBottom: '1rem', alignItems: 'flex-start' }}>
      <span style={{
        minWidth: '2rem', height: '2rem', borderRadius: '50%',
        background: 'var(--primary)', color: 'var(--on-primary)',
        display: 'flex', alignItems: 'center', justifyContent: 'center',
        fontSize: '0.8rem', fontWeight: 700, flexShrink: 0,
      }}>{n}</span>
      <div style={{ paddingTop: '0.2rem', lineHeight: 1.6 }}>{children}</div>
    </div>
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

export function ResourcesPage() {
  usePageMeta({ title: 'Get started', description: 'Set up your Wildlife Watcher camera: what is in the box, batteries and SD card, mounting, the mobile app, your first monitoring session, image annotation, maintenance and troubleshooting.' })
  const { hash } = useLocation()
  const hashId = hash.slice(1)
  const [active, setActive] = useState(() => (sections.some(s => s.id === hashId) ? hashId : 'whats-in-box'))

  // React Router does not scroll to a hash, and the FAQ links here by
  // section (/resources#maintenance, /resources#deployment).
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
          From the box to your first results, in order: what you need, setting up the camera,
          the mobile app, your first monitoring session, reviewing the photos, and keeping the
          camera going. Quick answers are in the <Link to="/faq" style={{ color: 'var(--primary)' }}>FAQ</Link>;
          going further than the defaults is in the <Link to="/guides" style={{ color: 'var(--primary)' }}>guides</Link>.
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

          <Section id="whats-in-box" title="What's in the Box" icon={Package}>
            <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
              The box holds the camera. You bring the batteries, the microSD card and what you mount it with.
            </p>
            <H3>Included in the box</H3>
            <Ul items={['Wildlife Watcher Smart AI camera unit']} />
            <H3>What you will need</H3>
            <Ul items={[
              '4x high-quality AA batteries (non-rechargeable premium alkaline or lithium are recommended).',
              'A FAT32-formatted microSD card, 32–64 GB (Class 10 or higher).',
              'Something to mount it with: straps or screws for a tree or post, or a stand or bracket to hold it facing the ground (see Mounting the camera).',
            ]} />
          </Section>

          <Section id="camera-setup" title="Camera Setup" icon={Camera}>
            <H3>1. Powering the camera</H3>
            <p style={{ lineHeight: 1.7, marginBottom: '0.75rem' }}>
              The Wildlife Watcher currently only supports AA battery power. We have not extensively tested rechargeable batteries, though they should work. In the future, we plan to add solar panels and a proprietary battery pack, but currently, only standard AA batteries are supported.
            </p>

            <H3>2. Inserting the SD card</H3>
            <Step n={1}>Open the cap at the bottom where the batteries are located.</Step>
            <Step n={2}>The microSD slot is in the same place, located on the top part of the enclosure.</Step>
            <Step n={3}>Insert the microSD card with the contacts facing opposite from the batteries.</Step>
            <Step n={4}>Close the cap securely.</Step>

            <H3>3. Mounting the camera</H3>
            <p style={{ lineHeight: 1.7, marginBottom: '0.75rem' }}>Choose your mounting strategy based on the target species and terrain:</p>
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '1rem', marginBottom: '1rem' }}>
              {[
                { title: 'Ground-facing (downward view)', steps: ['Hold the camera facing the ground with a stand or bracket of your own', 'Adjust the angle to cover the desired field of view', 'If you use a platform for animals to visit (not supplied), place it in the camera view; at 30 to 50 cm, refocus the lens (Focusing the camera, below)', 'Set up any bait or attractants'] },
                { title: 'Tree / post mount', steps: ['Attach the camera to a tree trunk or post with straps of your own', 'Or screw it in place through its mounting holes (screws not supplied)', 'Adjust the angle to capture the target zone', 'Ensure the camera is level and stable'] },
              ].map(m => (
                <div key={m.title} style={{ padding: '1rem', background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
                  <strong style={{ display: 'block', marginBottom: '0.5rem', fontSize: '0.9rem' }}>{m.title}</strong>
                  <ul style={{ paddingLeft: '1rem', margin: 0, fontSize: '0.85rem', lineHeight: 1.7 }}>
                    {m.steps.map((s, i) => <li key={i}>{s}</li>)}
                  </ul>
                </div>
              ))}
            </div>
          </Section>

          <Section id="mobile-app" title="Mobile App" icon={Smartphone}>
            <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
              The Wildlife Watcher companion app, for iOS and Android, connects to the camera over Bluetooth
              to start and stop monitoring. To install camera software or an AI model, Prepare SD card on the
              website is faster than Bluetooth: see{' '}
              <Link to="/guides/preparing-an-sd-card" style={{ color: 'var(--primary)' }}>Preparing an SD card</Link>.
            </p>

            <H3>Installing the app</H3>
            <Step n={1}>Open the App Store (iOS) or Google Play (Android) on your phone.</Step>
            <Step n={2}>Search for <strong>Wildlife Watcher</strong> and install the app.</Step>
            <Step n={3}>Open the app and create an account or log in.</Step>

            <H3>Creating an account</H3>
            <Ul items={[
              'Tap "Create Account" on the login screen.',
              'Enter your email address and choose a strong password.',
              'Submit — you will be automatically logged in and taken to the app\'s home screen with instructions on how to use it.',
            ]} />

            <H3>Before your first monitoring session</H3>
            <Ul items={[
              'Check the batteries — ensure fresh premium alkaline or lithium AA batteries are installed.',
              'Check the microSD card has space (the card itself: see What you will need, above).',
              <>
                Put the latest camera software and your project's AI model on the card with Prepare SD
                card on the website. It is faster than Bluetooth: see{' '}
                <Link to="/guides/preparing-an-sd-card" style={{ color: 'var(--primary)' }}>Preparing an SD card</Link>.
              </>,
              'Connect with the app and check what the camera sees with Camera View.',
              <>
                Monitoring a platform 30 to 50 cm away? Turn the lens to refocus at that distance, taking
                another Camera View picture after each turn. See{' '}
                <Link to="/guides/focusing-the-camera" style={{ color: 'var(--primary)' }}>Focusing the camera</Link>.
              </>,
            ]} />
            <Note>Always test the camera before heading into the field to avoid wasted trips.</Note>
          </Section>

          <Section id="deployment" title="Start Monitoring" icon={Rocket}>
            <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
              Monitoring is a camera recording session linked to a specific project and location.
              Every photo is saved to the camera's SD card. You see them after you upload the card's MEDIA
              folder to the website (Image Annotation, below).
            </p>

            <H3>Starting monitoring</H3>
            <Step n={1}>
              <strong>Preparation:</strong> Ensure the camera has batteries and a microSD card installed. Mount the camera in the field.
            </Step>
            <Step n={2}>
              <strong>Connect:</strong> Open the Mobile App. Tap "Search for devices" in the mobile app and physically press the button at the bottom of the device to connect to it.
            </Step>
            <Step n={3}>
              <strong>Configure:</strong> The app opens the Start Monitoring screen. Choose the Project (required). Notes are optional.
            </Step>
            <Step n={4}>
              <strong>Check (optional):</strong> Camera View takes a picture so you see what the camera sees.
              Motion projects add Test Motion Detection, which shows what wakes the camera. Projects that use
              LoRaWAN add LoRaWAN Signal, which checks that a gateway hears the camera (see the{' '}
              <Link to="/guides/lorawan-in-new-zealand" style={{ color: 'var(--primary)' }}>LoRaWAN in New Zealand guide</Link>).
              Site Photo keeps your phone's pictures of the camera in place, so it is easy to find again.
              Advanced settings, at the bottom, holds the Site Name, the Camera Height, battery and SD card
              checks, and Update software when the camera needs it. Update before you head into the field.
            </Step>
            <Step n={5}>
              <strong>Start:</strong> Click Start Monitoring.
            </Step>
            <Step n={6}>
              <strong>Visualize:</strong> The app transitions to a Live Stream of the active monitoring. The display indicates motion detections and shows how long the camera has been running for.
            </Step>
            <Step n={7}>
              <strong>Disconnect:</strong> You may disconnect the app; the camera will continue monitoring independently.
            </Step>

            <H3>Ending monitoring</H3>
            <Step n={1}>
              <strong>Connect:</strong> Tap "Search for devices" in the mobile app and physically press the button at the bottom of the device to connect to it. The app connects and goes directly to the live stream view.
            </Step>
            <Step n={2}>
              <strong>Select Stop:</strong> Once connected, you can stop the monitoring. Below the live stream, tap the Stop Monitoring button.
            </Step>
            <Step n={3}>
              <strong>Confirm:</strong> Add any final notes regarding the monitoring session, then click Confirm Stop.
            </Step>
            <Step n={4}>
              <strong>Data:</strong> All information is stored securely on both the centralized database and the local device.
            </Step>
          </Section>

          <Section id="image-analysis" title="Wildlife Watcher Image Annotation" icon={Microscope}>
            <p style={{ lineHeight: 1.7, marginBottom: '1rem' }}>
              Instead of external software, users analyze images directly through the Wildlife Watcher Website.
            </p>

            <H3>Step-by-step workflow</H3>
            <Step n={1}>Copy the media folder from the SD card to your computer.</Step>
            <Step n={2}>Log in to the Wildlife Watcher web toolkit.</Step>
            <Step n={3}>Drag and drop the entire media folder into the interface. The website automatically understands which photos they are and their source monitoring session.</Step>
            <Step n={4}>The user reviews and annotates the images.</Step>
            <Step n={5}>Once completed, you can visualize all animal observations and data distributions directly on the platform.</Step>

            <Note>
              Images recorded by Wildlife Watchers are standard JPEG files with the deployment, time and location written into each one, so other camera trap software can open them. To share a labelled dataset, download a CamtrapDP package from the Toolkit.
            </Note>
          </Section>

          <Section id="maintenance" title="Maintenance & Troubleshooting" icon={Wrench}>
            <H3>Regular maintenance</H3>
            <Ul items={[
              'Clean the lens and sensor area regularly with a soft, dry cloth.',
              'Once your photos are on the website, format the SD card before the next session.',
              'Firmware updates should be performed before you head into the field.',
              'Inspect your straps or mounts for wear after extended outdoor use.',
            ]} />

            <H3>Troubleshooting common issues</H3>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
              {[
                {
                  issue: 'Camera not turning on',
                  fix: 'Ensure that fresh, premium alkaline or lithium AA batteries are fully and properly installed. Check battery terminals for cleanliness.',
                },
                {
                  issue: 'App not connecting via Bluetooth',
                  fix: 'Press the button at the bottom of the camera and check the blue light is flashing: that is the camera advertising. Make sure Bluetooth is on and the phone is within a few metres. If the app scans and finds nothing, close it completely and reopen it; if that fails, restart both the camera and the phone.',
                },
                {
                  issue: 'Blurred or dark images',
                  fix: 'Clean the lens with a soft cloth. Ensure the camera is mounted securely without vibration. Check that no branches or vegetation are in the field of view.',
                },
                {
                  issue: 'SD card not detected',
                  fix: 'Remove and reinsert the microSD card. Ensure it is formatted as FAT32 and the contacts are facing opposite from the batteries. Try formatting it from the Engineer Console, in the app\'s side menu, then restart the camera. Formatting erases the card, so upload its photos first if you can.',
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

            <H3>Still need help?</H3>
            <p style={{ lineHeight: 1.7 }}>
              Check the <Link to="/faq" style={{ color: 'var(--primary)' }}>FAQ</Link> for quick answers,
              the <Link to="/guides" style={{ color: 'var(--primary)' }}>guides</Link> for going further,
              or contact us at <a href="mailto:contact@wildlife.ai" style={{ color: 'var(--primary)' }}>contact@wildlife.ai</a>.
              Our support team is available Monday to Friday, New Zealand time (UTC+12, UTC+13 in summer).
            </p>
          </Section>

        </div>
      </div>
    </div>
  )
}
